"""공시 유형별 초과수익률 (이벤트 스터디)

python3 analyze.py

기준가: 공시 다음 거래일 시가
수익률: 1·3·5거래일째 종가 / 기준가 - 1
초과수익률: 종목 수익률 - 같은 기간 지수 수익률 (유가→코스피, 코스닥→코스닥)
결과는 data/event_stats.csv
"""
import csv
import json
import math
import statistics
from collections import Counter, defaultdict
import os
import urllib.parse
from datetime import datetime

import bot
import prices

HORIZONS = [1, 3, 5]
MAX_GAP_DAYS = 7      # 공시 후 첫 거래일이 이보다 늦으면 거래정지로 보고 제외
DELIST_CHECK = 60     # 상장폐지 공시 후 이 거래일 넘게 계속 거래되면 이전상장으로 보고 제외
MIN_SAMPLE = 30
INSIDER = "임원·주요주주"
INSIDER_PATH = bot.ROOT / "data" / "insider_detail.json"


def load_prices(symbol):
    p = prices.PRICE_DIR / f"{symbol}.csv"
    if not p.exists():
        return []
    # 네이버는 거래정지·상폐 종목도 마지막 가격을 복사해 날짜를 채움 → 거래량 0인 날은 버림
    return [(r["date"], float(r["open"]), float(r["close"])) for r in csv.DictReader(p.open())
            if int(r["volume"]) > 0 and float(r["open"]) > 0]


def load_events():
    rows, offset = [], 0
    while True:
        page = bot.sb("GET", "disclosures?select=rcept_no,rcept_dt,corp_code,stock_code,corp_cls,report_nm,category"
                             f"&category=not.is.null&order=rcept_no&limit=1000&offset={offset}")
        if not page:
            break
        rows += page
        offset += 1000
    # 정정공시 빼고, 같은 날 같은 종목 같은 유형은 하나로
    seen, events = set(), []
    for r in rows:
        key = (r["stock_code"], r["category"], r["rcept_dt"])
        if "정정" in r["report_nm"] or key in seen:
            continue
        seen.add(key)
        events.append(r)
    return events


def latest_by(events, key="corp_code"):
    """{회사: 가장 최근 공시일} → cached의 latest"""
    out = {}
    for e in events:
        out[e[key]] = max(out.get(e[key], ""), e["rcept_dt"])
    return out


def cached(path, keys, fetch, latest=None):
    """키별 조회 결과를 path에 쌓아 둠. 없는 키만 받음
    latest({키: 최근 공시일})를 주면 지난번 저장(_until) 이후 새 공시가 나온 키도 다시 받음.
    회사별 상세는 회사 단위라, 이게 없으면 이미 받은 회사의 새 공시가 안 들어감"""
    data = json.loads(path.read_text()) if path.exists() else {}
    until = data.get("_until")  # 없으면 처음 쌓는 중 → 없는 키만 (끊겨도 받은 만큼 이어감)
    redo = {k for k, d in latest.items() if d >= until} if latest and until else set()
    for n, k in enumerate(k for k in keys if k not in data or k in redo):
        try:
            data[k] = fetch(k)
        except Exception as e:
            print(f"건너뜀 {k}: {e}")
            data[k] = None
        if n % 50 == 49:
            path.write_text(json.dumps(data))  # 끊겨도 이어서
    if latest:
        data["_until"] = max(latest.values())  # 다 받은 뒤에만 → 중간에 끊기면 다음에 다시
    path.write_text(json.dumps(data))
    return data


def insider_detail(corp_code):
    """회사의 임원·주요주주 소유 보고 전부 → [[날짜, 증감 주식수], ...]"""
    res = bot.http_json("https://opendart.fss.or.kr/api/elestock.json?" + urllib.parse.urlencode(
        {"crtfc_key": os.environ["DART_API_KEY"], "corp_code": corp_code}))
    if res["status"] == "013":
        return []
    if res["status"] != "000":
        raise RuntimeError(f"DART 오류 {res['status']}: {res.get('message')}")
    num = lambda v: int(v.replace(",", "")) if v.strip("-").replace(",", "").isdigit() else 0
    # ponytail: 증감 = 보유 전체면 새로 임원·주주가 된 첫 보고로 보고 뺌 (그날 처음 산 사람도 같이 빠짐)
    return [[r["rcept_dt"].replace("-", ""), num(r["sp_stock_lmp_irds_cnt"])] for r in res["list"]
            if num(r["sp_stock_lmp_irds_cnt"]) != num(r["sp_stock_lmp_cnt"])]


def split_insider(events):
    """임원·주요주주 보고를 그날 회사 전체 순증감으로 매수/매도로 나눔. 0이면 뺌"""
    mine = [e for e in events if e["category"] == INSIDER]
    corps = sorted({e["corp_code"] for e in mine})
    detail = cached(INSIDER_PATH, corps, insider_detail, latest_by(mine)) if corps else {}
    out = []
    for e in events:
        if e["category"] == INSIDER:
            net = sum(n for d, n in detail.get(e["corp_code"]) or [] if d == e["rcept_dt"])
            if not net:
                continue
            e = {**e, "category": "임원 매수" if net > 0 else "임원 매도"}
        out.append(e)
    return out


def event_returns(event, stock, index_by_date):
    """(초과수익률 dict, None) 또는 (None, 제외 사유)"""
    i = next((k for k, (d, _, _) in enumerate(stock) if d > event["rcept_dt"]), None)
    if i is None or i + max(HORIZONS) > len(stock):
        return None, "가격 없음"
    gap = (datetime.strptime(stock[i][0], "%Y%m%d") - datetime.strptime(event["rcept_dt"], "%Y%m%d")).days
    if gap > MAX_GAP_DAYS:
        return None, "거래정지"
    if event["category"] == "상장폐지" and i + DELIST_CHECK < len(stock):
        return None, "이전상장 추정"
    base_date, base_open, _ = stock[i]
    if base_date not in index_by_date:
        return None, "지수 없음"
    out = {}
    for h in HORIZONS:
        d, _, close = stock[i + h - 1]
        if d not in index_by_date:
            return None, "지수 없음"
        stock_ret = close / base_open - 1
        index_ret = index_by_date[d][1] / index_by_date[base_date][0] - 1
        out[h] = stock_ret - index_ret
    return out, None


def summarize(values):
    n = len(values)
    mean = statistics.fmean(values)
    sd = statistics.stdev(values) if n > 1 else 0
    t = mean / (sd / math.sqrt(n)) if sd else 0
    p = math.erfc(abs(t) / math.sqrt(2))  # 정규근사 양측 p값
    return {"n": n, "mean": mean, "median": statistics.median(values),
            "down": sum(v < 0 for v in values) / n, "t": t, "p": p}


def main():
    bot.check_env()
    index = {cls: {d: (o, c) for d, o, c in load_prices(sym)} for cls, sym in [("Y", "KOSPI"), ("K", "KOSDAQ")]}
    cache, results, dropped = {}, defaultdict(lambda: defaultdict(list)), defaultdict(Counter)
    events = split_insider(load_events())
    for e in events:
        if e["stock_code"] not in cache:
            cache[e["stock_code"]] = load_prices(e["stock_code"])
        stock = cache[e["stock_code"]]
        ret, reason = event_returns(e, stock, index[e["corp_cls"]])
        if reason:
            dropped[e["category"]][reason] += 1
            continue
        for h, v in ret.items():
            results[e["category"]][h].append(v)

    out = []
    for cat in sorted(results, key=lambda c: -len(results[c][1])):
        row = {"category": cat}
        for h in HORIZONS:
            s = summarize(results[cat][h])
            row.update({f"{k}_{h}d": v for k, v in s.items()})
        row["dropped"] = dict(dropped[cat])
        out.append(row)

    print(f"이벤트 {len(events)}건 (정정·중복 제외 후)\n")
    print(f"{'유형':<8}{'표본':>6}" + "".join(f"{f'{h}일 평균':>10}{'중앙값':>8}" for h in HORIZONS)
          + f"{'5일 하락비율':>10}{'5일 p값':>9}  제외")
    for r in out:
        flag = "" if r["n_1d"] >= MIN_SAMPLE else " (표본 부족)"
        print(f"{r['category']:<8}{r['n_1d']:>6}"
              + "".join(f"{r[f'mean_{h}d']:>+10.2%}{r[f'median_{h}d']:>+8.2%}" for h in HORIZONS)
              + f"{r['down_5d']:>10.0%}{r['p_5d']:>9.3f}  {r['dropped']}{flag}")

    with (bot.ROOT / "data" / "event_stats.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(out[0]))
        w.writeheader()
        w.writerows(out)


if __name__ == "__main__":
    main()
