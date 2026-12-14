"""공시 원문 검색 (RAG)

python3 rag.py ingest [N]     최근 N건(기본 200) 원문을 잘라 임베딩해 chunks에 저장. 이미 넣은 건 건너뜀
python3 rag.py search "질문"   비슷한 조각 5개
python3 rag.py ask "질문"      그 조각만 보고 Claude(Haiku)가 답함. ANTHROPIC_API_KEY 필요
python3 rag.py eval            tests/rag_eval.json 질문 20개로 검색 적중·답 정확도 채점

임베딩은 Voyage voyage-4 (1024차원). 결제 수단 없으면 분당 3회·1만 토큰 제한이라 천천히 보냄
"""
import html
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import zipfile

import bot

VOYAGE_URL = "https://api.voyageai.com/v1/embeddings"
DART_DOC_URL = "https://opendart.fss.or.kr/api/document.xml"
TYPES = ("자사주취득", "자사주신탁", "무상증자")
SIZE, OVERLAP = 800, 100  # 글자
TPM, GAP = 9000, 21  # 무료 한도(1만 토큰·3회/분)보다 살짝 낮게
RETRY_WAITS = (60, 60, 120)  # 429면 쉬고 다시. 대시보드는 ()로 바로 실패
BATCH = 8  # 요청 하나에 조각 8개(6400자). 긴 공시도 한 번에 1만 토큰을 안 넘게


def doc_text(rcept_no):
    """DART 원문 zip 안 XML들에서 태그 빼고 글자만"""
    url = f"{DART_DOC_URL}?crtfc_key={os.environ['DART_API_KEY']}&rcept_no={rcept_no}"
    with urllib.request.urlopen(url, timeout=30) as r:
        raw = r.read()
    if not raw.startswith(b"PK"):  # 에러면 zip 대신 XML 상태 메시지가 옴
        raise RuntimeError(f"DART 원문 {rcept_no}: {raw[:200].decode(errors='replace')}")
    texts = []
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        for n in z.namelist():
            x = re.sub(r"<[^>]+>", " ", z.read(n).decode("utf-8", "replace"))
            texts.append(re.sub(r"\s+", " ", html.unescape(x)).strip())
    return " ".join(texts)


def split(text, head):
    """SIZE 글자씩, 앞뒤 OVERLAP 겹치게. 조각마다 회사·제목을 붙여 조각만 봐도 무슨 공시인지 알게"""
    step = SIZE - OVERLAP
    return [f"{head}\n{text[i:i + SIZE]}" for i in range(0, max(len(text) - OVERLAP, 1), step)]


def embed(texts, kind):
    """kind: document(저장) / query(질문). (벡터들, 쓴 토큰) 반환"""
    body = json.dumps({"input": texts, "model": "voyage-4", "input_type": kind}).encode()
    headers = {"Authorization": f"Bearer {os.environ['VOYAGE_API_KEY']}", "Content-Type": "application/json"}
    for wait in (*RETRY_WAITS, None):
        try:
            with urllib.request.urlopen(urllib.request.Request(VOYAGE_URL, body, headers), timeout=60) as r:
                d = json.load(r)
            return [e["embedding"] for e in d["data"]], d["usage"]["total_tokens"]
        except urllib.error.HTTPError as e:
            if e.code != 429 or wait is None:
                raise RuntimeError(f"Voyage {e.code}: {e.read()[:300].decode(errors='replace')}")
            print(f"  한도 걸림, {wait}초 쉼")
            time.sleep(wait)


def todo(n):
    """최근 n건 중 아직 chunks에 없는 공시"""
    rows = bot.sb("GET", f"disclosures?select=rcept_no,corp_name,report_nm,rcept_dt"
                         f"&category=in.({','.join(TYPES)})&order=rcept_dt.desc,rcept_no.desc&limit={n}")
    done = set()
    for i in range(0, len(rows), 100):  # URL 길이 때문에 나눠서
        nos = ",".join(r["rcept_no"] for r in rows[i:i + 100])
        done |= {c["rcept_no"] for c in bot.sb("GET", f"chunks?select=rcept_no&seq=eq.0&rcept_no=in.({nos})")}
    return [r for r in rows if r["rcept_no"] not in done]


def ingest(n=200):
    rows = todo(n)
    print(f"새로 넣을 공시 {len(rows)}건")
    total_chunks = total_tokens = 0
    for i, r in enumerate(rows, 1):
        try:
            chunks = split(doc_text(r["rcept_no"]), f"[{r['rcept_dt']}] {r['corp_name']} {r['report_nm']}")
        except Exception as e:
            print(f"  건너뜀 {r['corp_name']} {r['rcept_no']}: {e}")
            continue
        vecs, tokens = [], 0
        for j in range(0, len(chunks), BATCH):
            started = time.time()
            v, t = embed(chunks[j:j + BATCH], "document")
            vecs += v
            tokens += t
            # 다음 요청까지 쉬는 시간: 3회/분, 그리고 이번에 쓴 토큰만큼
            time.sleep(max(0, max(GAP, t / TPM * 60) - (time.time() - started)))
        bot.sb("POST", "chunks?on_conflict=rcept_no,seq",
               [{"rcept_no": r["rcept_no"], "seq": s, "text": t, "embedding": v}
                for s, (t, v) in enumerate(zip(chunks, vecs))],
               prefer="resolution=ignore-duplicates")
        total_chunks += len(chunks)
        total_tokens += tokens
        print(f"{i}/{len(rows)} {r['corp_name']} 조각 {len(chunks)} 토큰 {tokens}", flush=True)
    print(f"끝: 조각 {total_chunks}개, 토큰 {total_tokens}")


def search(q, k=5):
    vec, _ = embed([q], "query")
    return bot.sb("POST", "rpc/match_chunks", {"q": vec[0], "k": k})


SYSTEM = """너는 한국 상장사 공시를 읽어 주는 도우미다.
<공시> 안의 조각만 근거로 한국어로 짧게 답한다. 조각에 없는 내용은 추측하지 말고 "공시에서 찾을 수 없음"이라고 한다.
"답변:" 같은 머리말 없이 바로 답한다. 문장마다 근거 조각의 접수번호를 [20261211000363]처럼 붙인다. 투자 추천이나 매수·매도 의견은 말하지 않는다."""


def _request(q, hits):
    docs = "\n\n".join(f'<조각 접수번호="{h["rcept_no"]}">\n{h["text"]}\n</조각>' for h in hits)
    return dict(
        model="claude-haiku-5-5",
        max_tokens=1024,
        output_config={"effort": "low"},  # 조각 요약이라 깊게 생각할 일 없음
        system=SYSTEM,
        messages=[{"role": "user", "content": f"<공시>\n{docs}\n</공시>\n\n질문: {q}"}],
    )


def ask(q, k=5, hits=None):
    """비슷한 조각 k개를 찾아 Claude(Haiku)가 그것만 보고 답함. (답, 근거 조각들) 반환
    hits를 주면 다시 검색 안 함 (대시보드: 화면에 보인 근거로 답하고, Voyage 호출도 아낌)"""
    import anthropic  # 대시보드·수집만 돌릴 땐 필요 없어서 여기서

    hits = hits or search(q, k)
    msg = anthropic.Anthropic().messages.create(**_request(q, hits))
    if msg.stop_reason == "refusal":
        return "답변이 거절됐어요.", hits
    return "".join(b.text for b in msg.content if b.type == "text"), hits


def ask_stream(q, hits):
    """ask와 같은데 답을 글자 나오는 대로 넘김 (대시보드 채팅)"""
    import anthropic

    with anthropic.Anthropic().messages.stream(**_request(q, hits)) as s:
        yield from s.text_stream
        if s.get_final_message().stop_reason == "refusal":
            yield "\n\n(답변이 거절됐어요.)"


def grade(case, answer, hits):
    """(검색 적중, 답 맞음). 답이 공시에 없는 질문은 검색 적중을 None으로"""
    hit = None if case["rcept_no"] is None else case["rcept_no"] in {h["rcept_no"] for h in hits}
    flat = re.sub(r"\s+", " ", answer)
    return hit, any(e in flat for e in case["expect"])


def evaluate(path=bot.ROOT / "tests" / "rag_eval.json"):
    cases = json.loads(path.read_text())
    hits_ok = answers_ok = searched = 0
    for i, c in enumerate(cases, 1):
        started = time.time()
        answer, hits = ask(c["q"])
        hit, ok = grade(c, answer, hits)
        searched += hit is not None
        hits_ok += bool(hit)
        answers_ok += ok
        print(f"{i:2}. {'✅' if ok else '❌'} 검색 {'-' if hit is None else '✅' if hit else '❌'} {c['q']}\n    → {answer[:200]!r}", flush=True)
        time.sleep(max(0, GAP - (time.time() - started)))  # Voyage 분당 3회
    print(f"\n검색 적중(top5) {hits_ok}/{searched}, 답 맞음 {answers_ok}/{len(cases)}")


if __name__ == "__main__":
    bot.load_env(bot.ROOT / ".env")
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "ingest":
        ingest(int(sys.argv[2]) if len(sys.argv) > 2 else 200)
    elif cmd == "search" and len(sys.argv) > 2:
        for h in search(" ".join(sys.argv[2:])):
            print(f"{h['similarity']:.3f} {h['rcept_no']} {h['text'][:150]!r}")
    elif cmd == "ask" and len(sys.argv) > 2:
        answer, hits = ask(" ".join(sys.argv[2:]))
        print(answer, "\n\n근거:")
        for h in hits:
            print(f"  {h['similarity']:.3f} {h['rcept_no']} {h['text'].split(chr(10))[0]}")
    elif cmd == "eval":
        evaluate()
    else:
        sys.exit(__doc__)
