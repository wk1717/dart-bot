import html
import re
import time
import urllib.parse
from datetime import datetime
from zoneinfo import ZoneInfo

import altair as alt
import pandas as pd
import streamlit as st

import analyze
import backtest
import bot
import prices
import rag
import trader

st.set_page_config(page_title="dart-bot", layout="wide")
bot.check_env()


def load_stats(name="event_stats.csv"):  # 작은 파일이라 캐시 안 함 → 분석 다시 돌리면 바로 반영
    p = bot.ROOT / "data" / name
    return pd.read_csv(p) if p.exists() else None


@st.cache_data(ttl=600)
def load_recent(days):
    since = (pd.Timestamp.today() - pd.Timedelta(days=days)).strftime("%Y%m%d")
    rows, offset = [], 0
    while True:
        page = bot.sb("GET", "disclosures?select=rcept_dt,category&category=not.is.null"
                             f"&rcept_dt=gte.{since}&order=rcept_no&limit=1000&offset={offset}")
        if not page:
            return pd.DataFrame(rows, columns=["rcept_dt", "category"])
        rows += page
        offset += 1000


@st.cache_data(ttl=60)
def load_trades(mode):
    return pd.DataFrame(bot.sb("GET", f"trades?select=*&mode=eq.{mode}&order=buy_date.desc"))


@st.cache_data(ttl=60)
def load_cash(mode):
    """봇이 매수·정산 때 저장한 예수금. 현금은 사고팔 때만 바뀜"""
    rows = bot.sb("GET", f"account?select=cash&id=eq.{trader._CONF[mode]['account_id']}")
    return rows[0]["cash"] if rows else None


@st.cache_data(max_entries=20)
def load_now(codes, slot):
    """slot이 바뀔 때만 새로 받음"""
    return prices.fetch_now(codes)


UP, DOWN = "#f04452", "#3182f6"  # 이익 빨강, 손실 파랑


def color_of(v):
    return UP if v > 0 else DOWN if v < 0 else "gray"


def pct(v, digits=2):
    # 수익률 칸: 부호 따라 빨강/파랑
    return f'<span style="color:{color_of(v)}">{v:+.{digits}f}%</span>'


def list_html(df, right=()):
    """토스증권 웹 목록처럼 표 테두리 없이. 값은 문자열(HTML 가능), right에 든 칸은 오른쪽 정렬, 첫 칸은 굵게"""
    cell = "border:none;padding:14px 12px;"
    th = (cell + "padding-top:8px;padding-bottom:8px;border-bottom:1px solid rgba(128,128,128,.2);"
          "background:none;font-weight:400;opacity:.55;font-size:.8rem;")
    align = lambda c: f'text-align:{"right" if c in right else "left"};'
    head = f'<th style="{th}width:32px"></th>' + "".join(f'<th style="{th}{align(c)}">{c}</th>' for c in df.columns)
    body = "".join(
        f'<tr style="border:none"><td style="{cell}color:{DOWN}">{i}</td>'
        + "".join(f'<td style="{cell}{align(c)}{"font-weight:600" if j == 0 else ""}">{v}</td>'
                  for j, (c, v) in enumerate(row.items()))
        + "</tr>"
        for i, (_, row) in enumerate(df.iterrows(), 1))
    return (f'<table style="width:100%;border:none;border-collapse:collapse;font-size:.9rem">'
            f'<thead><tr style="border:none">{head}</tr></thead><tbody>{body}</tbody></table>')


def history_html(trades, start, end):
    """토스 거래내역처럼 날짜별로 구매·판매를 묶어서. 최근 날짜가 위. start~end(YYYYMMDD) 안의 것만"""
    events = []
    for t in trades.to_dict("records"):
        name = html.escape(t["corp_name"])
        events.append((t["buy_date"], 0, name, "구매", t["qty"], t["buy_price"], None))
        if pd.notna(t["sell_date"]):
            ret = t["sell_price"] / t["buy_price"] - 1 if pd.notna(t["sell_price"]) and pd.notna(t["buy_price"]) else None
            events.append((t["sell_date"], 1, name, "판매", t["sell_qty"] if pd.notna(t["sell_qty"]) else t["qty"],
                           t["sell_price"], ret))
    events = [e for e in events if start <= e[0] <= end]
    if not events:
        return '<div style="opacity:.5;padding:16px 0">이 기간 거래 없음</div>'
    events.sort(key=lambda e: (e[0], e[1]), reverse=True)  # 같은 날은 판매가 위
    out, day = [], None
    for d, _, name, kind, qty, price, ret in events:
        if d != day:
            day = d
            dt = pd.to_datetime(d)
            out.append(f'<div style="opacity:.55;font-size:.8rem;margin:22px 0 4px">'
                       f'{dt.month}월 {dt.day}일 {"월화수목금토일"[dt.weekday()]}요일</div>')
        qty = int(qty or 0)
        if pd.isna(price):
            right = '<span style="opacity:.5">체결 대기</span>' if kind == "구매" else '<span style="opacity:.5">정산 대기</span>'
            sub = ""
        else:
            right = f"{price * qty:,.0f}원"
            sub = f"{pct(ret * 100)}" if ret is not None else f"1주 {price:,.0f}원"
        out.append(f'<div style="display:flex;justify-content:space-between;padding:10px 0">'
                   f'<div><div style="font-weight:600">{name}</div>'
                   f'<div style="opacity:.55;font-size:.8rem;color:{UP if kind == "구매" else DOWN}">{kind} {qty:,}주</div></div>'
                   f'<div style="text-align:right"><div>{right}</div><div style="font-size:.8rem">{sub}</div></div></div>')
    return "".join(out)


def show(df, right=()):
    st.markdown(list_html(df, right), unsafe_allow_html=True)


STAT_NUM = ["표본", "평균", "중앙값", "하락 비율", "p값"]


def stats_view(view, *keep):
    """유형별·그룹별 결과 표 문자열로"""
    return pd.DataFrame({
        **{k: view[k] for k in keep},
        "표본": view["표본"].map("{:,}".format),
        "평균": view["평균"].map(pct),
        "중앙값": view["중앙값"].map(pct),
        "하락 비율": view["하락 비율"].map("{:.0f}%".format),
        "p값": view["p값"].map("{:.3f}".format),
        "판단": view["판단"],
    })


PERIODS = {"1개월": 1, "3개월": 3, "6개월": 6, "1년": 12, "전체": None}


def history_period(mode):
    """기간 버튼 한 줄. 기본 1개월. (시작, 끝) YYYYMMDD"""
    today = pd.Timestamp.today().normalize()
    pick = st.pills("기간", list(PERIODS), default="1개월", key=f"period_{mode}",
                    label_visibility="collapsed") or "1개월"
    start = today - pd.DateOffset(months=PERIODS[pick]) if PERIODS[pick] else pd.Timestamp("2000-01-01")
    return f"{start:%Y%m%d}", f"{today:%Y%m%d}"


@st.cache_data(ttl=3600)
def load_ohlc(code):
    """일봉 {날짜: (시가, 종가)}. 최근 1년치"""
    return {d: (int(o), int(c)) for d, o, _, _, c, _ in prices.fetch_chart(code, 250)}


def backtest_gap(trades):
    """정산된 거래가 백테스트 가정보다 얼마나 좋았나(나빴나)"""
    done = trades.dropna(subset=["sell_price", "buy_price"]) if len(trades) else trades
    if done.empty:
        return
    try:
        ohlc = {c: load_ohlc(c) for c in done["stock_code"].unique()}
    except Exception:  # 네이버가 막히면 이 칸만 숨김
        return
    rows = backtest.vs_actual(done.to_dict("records"), ohlc)
    if not rows:
        return
    avg = lambda i: sum(r[i] for r in rows) / len(rows) * 100
    st.markdown('<div style="margin-top:28px;font-weight:600">백테스트와 차이</div>'
                f'<div>거래당 {pct(avg(3))}p<span style="opacity:.55;margin-left:8px">'
                f'살 때 {pct(avg(1))}, 팔 때 {pct(avg(2))}, {len(rows)}건</span></div>'
                '<div style="opacity:.5;font-size:.8rem;margin:4px 0 8px">백테스트는 산 날 시가에 사고 판 날 종가에 판다고 계산함. '
                '+면 실제가 더 유리. 수수료·세금 전</div>', unsafe_allow_html=True)
    show(pd.DataFrame({
        "종목": [t["corp_name"] for t, *_ in rows],
        "매수 시가 → 체결": [f'{ohlc[t["stock_code"]][t["buy_date"]][0]:,} → {t["buy_price"]:,.0f}원' for t, *_ in rows],
        "매도 종가 → 체결": [f'{ohlc[t["stock_code"]][t["sell_date"]][1]:,} → {t["sell_price"]:,.0f}원' for t, *_ in rows],
        "차이": [f"{pct(r * 100)}p" for *_, r in rows],
    }), right=["매수 시가 → 체결", "매도 종가 → 체결", "차이"])


@st.cache_data(ttl=600)
def load_categories(rcepts):
    rows = bot.sb("GET", f"disclosures?select=rcept_no,category&rcept_no=in.({','.join(rcepts)})")
    return {r["rcept_no"]: r["category"] for r in rows}


def sell_day_text(t, category):
    d = trader.sell_day(t, category)
    return "오늘" if d == datetime.now(ZoneInfo("Asia/Seoul")).date() else f'{d.month}/{d.day} ({"월화수목금토일"[d.weekday()]})'


def price_slot():
    # 장중(평일 09:00~15:35)엔 10초마다 새 값, 그 밖엔 하루 한 번
    now = datetime.now(ZoneInfo("Asia/Seoul"))
    if now.weekday() < 5 and "0900" <= f"{now:%H%M}" <= "1535":
        return int(time.time() // 10)
    return f"{now:%Y%m%d}"


@st.cache_data(ttl=600)
def search(name):
    q = urllib.parse.quote(f"*{name}*")
    rows = bot.sb("GET", "disclosures?select=rcept_dt,corp_name,stock_code,report_nm,category"
                         f"&corp_name=ilike.{q}&order=rcept_dt.desc&limit=200")
    return pd.DataFrame(rows)


rag.RETRY_WAITS = ()  # Voyage 무료 한도(분당 3회)에 걸리면 기다리지 않고 바로 알림
ASK_LIMIT = 50  # 하루 Claude 답변 수. Haiku라 1회 1~2원


@st.cache_data(ttl=3600, show_spinner=False)
def rag_search(q):
    """조각 10개 → (공시별 가장 비슷한 조각 하나씩 = 카드, 그 공시들의 조각 전부 = 답변 근거)"""
    hits, docs = rag.search(q, 10), {}
    for h in hits:
        docs.setdefault(h["rcept_no"], h)
    best = max((h["similarity"] for h in docs.values()), default=0)
    # 1등보다 한참 덜 비슷한 건 뺌 (회사 이름을 콕 집어 물으면 다른 회사 공시는 잡음)
    cards = [h for h in docs.values() if h["similarity"] >= best - 0.1][:5]
    keep = {h["rcept_no"] for h in cards}
    return cards, [h for h in hits if h["rcept_no"] in keep]


EXAMPLES = ["한미반도체 신탁 계약금액은?", "피스피스스튜디오는 자사주를 왜 취득했어?", "가장 최근 무상증자 공시는?"]
NOTICE = "자사주취득·자사주신탁·무상증자 공시 원문만 보고 답해요. 투자 판단 근거로 쓰지 마세요."


def dart_url(rcept_no):
    return f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}"


def chunk_card(h):
    """조각 → (날짜, 회사, 유형, 미리보기). 표지(회사 주소·대표이사·전화)는 건너뜀"""
    head, body = h["text"].split("\n", 1)
    day, title = head[1:9], head[11:]  # "[20261211] 회사 주요사항보고서(...)"
    corp = re.split(r"\s*(?:\[[^]]*\])?주요사항보고서", title)[0]
    kind = next((k for w, k in [("신탁", "자사주신탁"), ("자기주식", "자사주취득"), ("무상증자", "무상증자")] if w in title), title)
    kind += " (정정)" if "정정" in title else ""
    body = re.sub(r"^.*?작\s*성\s*책\s*임\s*자.*?\(전\s*화\)\s*[\d-]+\s*", "", body)
    return f"{day[:4]}-{day[4:6]}-{day[6:]}", corp, kind, body


def cite(answer, docs):
    """답 안의 [접수번호]를 근거 카드 번호 [1](DART 링크)로"""
    order = [d["rcept_no"] for d in docs]

    def num(m):
        no = m.group(1)
        if no not in order:
            order.append(no)
        return f"[[{order.index(no) + 1}]]({dart_url(no)})"
    return re.sub(r"\[(\d{14})\]", num, answer)


@st.cache_resource
def ask_count():
    return {}  # ponytail: 앱 재시작하면 0부터. 정확히 막으려면 Supabase에 기록


def size_detail(sz, kind):
    """봇이 사는 유형 하나의 규모별(하위·중간·상위) 결과"""
    g = sz[sz["category"] == kind]
    label, days, missing = g["label"].iloc[0], int(g["days"].iloc[0]), int(g["missing"].iloc[0])
    fmt = (lambda v: f"{v:g}주") if kind == "무상증자" else (lambda v: f"{v:.1%}")
    view = pd.DataFrame({
        "그룹": g["group"],
        label: [f"{fmt(a)} ~ {fmt(b)}" for a, b in zip(g["size_min"], g["size_max"])],
        "표본": g["n"],
        "평균": g["mean"] * 100,
        "중앙값": g["median"] * 100,
        "하락 비율": g["down"] * 100,
        "p값": g["p"],
    })
    view["판단"] = ["유의" if p < 0.05 else "우연일 수 있음" for p in view["p값"]]
    st.markdown(f'<div style="opacity:.6;font-size:.9rem">공시 {int(g["n"].sum()):,}건, {days}거래일 초과수익률'
                f'{f" (규모 모르는 {missing:,}건 제외)" if missing else ""}</div>', unsafe_allow_html=True)
    long = view.melt(id_vars="그룹", value_vars=["평균", "중앙값"], var_name="지표", value_name="초과수익률(%)")
    st.altair_chart(alt.Chart(long).mark_bar().encode(
        x=alt.X("그룹:N", sort=["하위", "중간", "상위"], title=None, axis=alt.Axis(labelAngle=0)),
        xOffset="지표:N",
        y=alt.Y("초과수익률(%):Q"),
        color=alt.Color("지표:N", legend=alt.Legend(orient="top", title=None)),
        tooltip=["그룹", "지표", alt.Tooltip("초과수익률(%):Q", format="+.2f")],
    ), width="stretch")
    show(stats_view(view, "그룹", label), right=STAT_NUM + [label])
    st.caption({"자사주취득": "매입 비율 = 사기로 한 주식 수 ÷ 지금 상장주식수",
                "자사주신탁": "매입 비율 = 신탁 계약금액 ÷ 공시일 시가총액",
                "무상증자": "1주당 배정 = 1주 가진 사람이 공짜로 받는 주식 수"}.get(kind, ""))


st.title("dart-bot")
st.caption("DART 공시 유형별로 공시 뒤 주가가 어떻게 움직였는지")

tab1, tab4, tab5, tab2, tab3, tab6 = st.tabs(["유형별 결과", "규모별 결과", "모의투자", "공시 추이", "회사 검색", "공시 질문"])

with tab1:
    stats = load_stats()
    if stats is None:
        st.info("data/event_stats.csv가 없음 → python3 analyze.py 먼저 실행")
    else:
        h = st.radio("기간", [1, 3, 5], index=2, horizontal=True, format_func=lambda d: f"{d}거래일")
        view = pd.DataFrame({
            "유형": stats["category"],
            "표본": stats[f"n_{h}d"],
            "평균": stats[f"mean_{h}d"] * 100,
            "중앙값": stats[f"median_{h}d"] * 100,
            "하락 비율": stats[f"down_{h}d"] * 100,
            "p값": stats[f"p_{h}d"],
        })
        view["판단"] = ["표본 부족" if n < analyze.MIN_SAMPLE else ("유의" if p < 0.05 else "우연일 수 있음")
                      for n, p in zip(view["표본"], view["p값"])]
        view = view.sort_values("평균")
        used = int(view["표본"].sum())
        st.markdown(f'<div style="opacity:.6;font-size:.9rem">공시 {used:,}건, {h}거래일 초과수익률</div>',
                    unsafe_allow_html=True)

        # 가로 막대: 유형 이름이 세로로 눕지 않게, 평균 순서대로
        long = view.melt(id_vars="유형", value_vars=["평균", "중앙값"], var_name="지표", value_name="초과수익률(%)")
        st.altair_chart(alt.Chart(long).mark_bar().encode(
            y=alt.Y("유형:N", sort=list(view["유형"]), title=None),
            yOffset="지표:N",
            x=alt.X("초과수익률(%):Q"),
            color=alt.Color("지표:N", legend=alt.Legend(orient="top", title=None)),
            tooltip=["유형", "지표", alt.Tooltip("초과수익률(%):Q", format="+.2f")],
        ), width="stretch")
        table = stats_view(view.sort_values("평균", ascending=False), "유형")
        table["표본"] = [f'{n:,}<span style="opacity:.5;margin-left:6px">{n / used:.0%}</span>'
                       for n in view.sort_values("평균", ascending=False)["표본"]]
        show(table, right=STAT_NUM)

with tab4:
    sz = load_stats("size_stats.csv")
    if sz is None:
        st.info("data/size_stats.csv가 없음 → python3 buyback.py 먼저 실행")
    else:
        st.caption("봇이 사는 유형을 규모(회사 크기 대비 얼마나 사는지, 얼마나 주는지)로 셋으로 나눠 비교")
        kinds = list(dict.fromkeys(sz["category"]))
        for kind, sub in zip(kinds, st.tabs(kinds)):
            with sub:
                size_detail(sz, kind)

with tab5:
    mode = st.radio("계좌", ["mock", "real"], format_func=lambda m: trader._CONF[m]["label"], horizontal=True,
                    label_visibility="collapsed")
    conf = trader._CONF[mode]
    each = f"{conf['budget'] // 10_000:,}만원" if conf["budget"] >= 1 else f"총자산의 {conf['budget']:.0%}"
    bonus = f"  \n**무상증자** 자리 남으면 삼, {trader.BONUS_HOLD}거래일째나 권리락 전날 매도" if conf["bonus"] else ""
    st.markdown(f"**자사주취득** 매입 비율 {trader.MIN_RATIO:.0%} 이상, {trader.HOLD_DAYS}거래일째 매도  \n"
                f"**자사주신탁** 매입 비율 {trader.TRUST_MIN:.0%} 이상, {trader.TRUST_HOLD}거래일째 매도  \n"
                f"**매수** 매입 비율 큰 순으로 시초가에, 종목당 {each}, 최대 {trader.MAX_HOLD}종목{bonus}")

    @st.fragment(run_every="10s")
    def trade_board(mode):
        trades = load_trades(mode)
        held = trades[trades["sell_date"].isna()] if len(trades) else trades
        try:
            now = load_now(tuple(held["stock_code"]), price_slot()) if len(held) else {}
        except Exception:  # 네이버가 막히면 현재가만 비우고 표는 그대로
            now = {}
        if len(held) and all(c in now for c in held["stock_code"]):
            filled = held["buy_price"].notna()  # 08:40 주문 ~ 09:05 사이엔 오늘 산 종목 매수가가 아직 없음
            value_each = held["stock_code"].map(now) * held["qty"]
            cost_each = held["buy_price"] * held["qty"]
            # 요약은 체결된 것만 (매수금액·손익과 맞추려고). 체결 대기는 표에만
            value, cost = int(value_each[filled].sum()), int(cost_each[filled].sum())
            pnl = int((value_each - cost_each)[filled].sum())
            try:
                cash = load_cash(mode)
            except Exception:  # 못 읽으면 총액만 숨김
                cash = None
            total = f"총 {cash + value:,}원" if cash is not None else ""  # 체결 전 주문은 예수금에서 아직 안 빠짐
            change = f'<div style="color:{color_of(pnl)}">{pnl:+,}원 ({abs(pnl / cost):.1%})</div>' if cost else ""
            st.markdown(f'<div style="opacity:.6">내 투자</div>'
                        f'<div style="font-size:2rem;font-weight:700">{value:,}원'
                        f'<span style="font-size:1rem;font-weight:400;opacity:.5;margin-left:10px">{total}</span></div>'
                        f'{change}<div style="opacity:.5;font-size:.85rem;margin:4px 0 20px">매수금액 {cost:,}원</div>',
                        unsafe_allow_html=True)
            try:
                cats = load_categories(tuple(held["rcept_no"]))
            except Exception:  # 못 읽으면 자사주취득 기준으로
                cats = {}
            ret = (value_each / cost_each - 1) * 100
            order = ret.sort_values(ascending=False).index  # 수익률 높은 순, 체결 대기는 맨 뒤
            gray = '<span style="opacity:.5">체결 대기</span>'
            show(pd.DataFrame({
                "종목": held["corp_name"],
                "유형": held["rcept_no"].map(lambda r: cats.get(r, "-")),
                "수량": held["qty"].map("{:,}주".format),
                "매수 평균가": [f"{p:,.0f}원" if f else gray for p, f in zip(held["buy_price"], filled)],
                "현재가": held["stock_code"].map(now).map("{:,}원".format),
                "평가금액": value_each.map("{:,.0f}원".format),
                "수익률": [f'{pct(r)}<div style="color:{color_of(r)};opacity:.7;font-size:.8rem">{v - c:+,.0f}원</div>'
                        if f else '<div style="transform:translateY(50%)">-</div><div style="font-size:.8rem">&nbsp;</div>'  # 두 줄짜리 행과 높이 맞추고 가운데로
                        for r, v, c, f in zip(ret, value_each, cost_each, filled)],
                "매도일": [sell_day_text(t, cats.get(t["rcept_no"])) for t in held.to_dict("records")],
            }, index=held.index).loc[order], right=["수량", "매수 평균가", "현재가", "평가금액", "수익률", "매도일"])
        if trades.empty:
            st.info("아직 거래 없음")
        else:
            st.markdown('<div style="margin-top:28px;font-weight:600">거래 내역</div>', unsafe_allow_html=True)
            left, right = st.columns([1, 3], vertical_alignment="center")
            with left:
                start, end = history_period(mode)
            # 이 기간에 판 것만. 수익률 = 번 돈 / 산 돈 (종목마다 금액이 달라서 단순 평균 안 씀)
            done = trades.dropna(subset=["sell_price", "buy_price"])
            done = done[(done["sell_date"] >= start) & (done["sell_date"] <= end)]
            if len(done):
                qty = done["sell_qty"].fillna(done["qty"])
                cost, pnl = (done["buy_price"] * qty).sum(), ((done["sell_price"] - done["buy_price"]) * qty).sum()
                right.markdown(f'<div>실현 손익 <b style="color:{color_of(pnl)}">{pnl:+,.0f}원</b>'
                               f'<span style="margin-left:8px">{pct(pnl / cost * 100)}</span>'
                               f'<span style="opacity:.5;margin-left:8px">{len(done)}건</span></div>',
                               unsafe_allow_html=True)
            st.markdown(history_html(trades, start, end), unsafe_allow_html=True)

    trade_board(mode)
    backtest_gap(load_trades(mode))

with tab2:
    days = st.select_slider("기간", [30, 90, 180, 365], value=90, format_func=lambda d: f"최근 {d}일")
    recent = load_recent(days)
    if recent.empty:
        st.info("데이터 없음")
    else:
        recent["날짜"] = pd.to_datetime(recent["rcept_dt"])
        daily = recent.pivot_table(index="날짜", columns="category", aggfunc="size", fill_value=0)
        st.bar_chart(daily)
        counts = recent["category"].value_counts()
        show(pd.DataFrame({"유형": counts.index, "건수": counts.map("{:,}".format).values}), right=["건수"])

with tab3:
    name = st.text_input("회사 이름")
    if name:
        found = search(name)
        st.write(f"{len(found)}건")
        if len(found):
            show(pd.DataFrame({
                "회사": found["corp_name"].map(html.escape),
                "공시일": pd.to_datetime(found["rcept_dt"]).dt.strftime("%Y-%m-%d"),
                "유형": found["category"].fillna("-"),
                "공시": found["report_nm"].map(html.escape),
            }))

def sources(docs):
    with st.expander(f"근거 공시 {len(docs)}건"):
        for i, h in enumerate(docs, 1):
            day, corp, kind, body = chunk_card(h)
            st.markdown(f"**[{i}] [{corp}]({dart_url(h['rcept_no'])})** · {kind} · {day}")
            st.caption(body[:200] + "…")


def reply(q):
    """질문 하나 → 검색 → 답을 흘려 보여줌. 대화 기록에 남길 dict 반환"""
    today, used = datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y%m%d"), ask_count()
    if used.get(today, 0) >= ASK_LIMIT:
        text = f"오늘 답변 {ASK_LIMIT}번을 다 썼어요. 내일 다시 물어봐 주세요."
        st.markdown(text)
        return {"q": q, "a": text, "docs": []}
    try:
        with st.spinner("공시 찾는 중"):
            docs, chunks = rag_search(q)
    except RuntimeError as e:
        text = "검색이 잠깐 몰렸어요. 1분 뒤에 다시 물어봐 주세요." if "429" in str(e) else f"검색 실패: {e}"
        st.markdown(text)
        return {"q": q, "a": text, "docs": []}
    used[today] = used.get(today, 0) + 1
    box, text = st.empty(), ""
    try:
        for part in rag.ask_stream(q, chunks):
            text += part
            box.markdown(cite(text, docs) + "▌")
    except Exception as e:
        text += f"\n\n(답변 중 오류: {e})"
    box.markdown(cite(text, docs))
    if docs:
        sources(docs)
    return {"q": q, "a": text, "docs": docs}


with tab6:
    chat = st.session_state.setdefault("chat", [])
    picked = None
    if not chat:
        st.markdown("#### 공시에 대해 물어보세요")
        st.caption(NOTICE)
        cols = st.columns(len(EXAMPLES))
        for col, ex in zip(cols, EXAMPLES):
            if col.button(ex, width="stretch"):
                picked = ex
    for turn in chat:
        with st.chat_message("user"):
            st.markdown(turn["q"])
        with st.chat_message("assistant"):
            st.markdown(cite(turn["a"], turn["docs"]))
            if turn["docs"]:
                sources(turn["docs"])
    q = st.chat_input("예) 코리아에프티는 어느 증권사와 신탁계약을 맺었어?", max_chars=200) or picked
    if q:
        with st.chat_message("user"):
            st.markdown(q)
        with st.chat_message("assistant"):
            chat.append(reply(q))
        st.rerun()  # 예시 버튼 치우고 기록에서 다시 그림
    if chat:
        st.caption(NOTICE)
