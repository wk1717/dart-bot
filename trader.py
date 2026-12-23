"""자동매매 봇 (한국투자증권). KIS_MODE=real이면 실전 계좌, 없으면 모의 계좌
두 계좌가 같은 신호로 따로 삼. 장부(trades)와 잔고(account)는 계좌별로 나눔

python3 trader.py buy    08:40 실행. 전 거래일 공시 종목을 시세 +10% 지정가로 매수 → 09:00 시가 체결
                         09:05에 한 번 더 실행. 08:40 주문이 거절된 것만 다시 삼 (산 건 trades에 있어서 건너뜀)
                         끝에 체결된 매수가를 buy_price에, 계좌 잔고를 account에 저장 (화면용)
python3 trader.py intraday 장중(09:00~15:20) 공시 수집 직후 실행. 이번 수집에 새로 들어온 오늘 공시를 바로 삼 (주문은 아침과 같은 +10% 지정가)
                         첫 실행(09:10 전)은 장 전에 올라온 오늘 공시까지. 산 건 아침에 산 것과 같은 날 팖 (공시 당일 매수)
                         백테스트(intraday.py, 최근 1년 278건): 공시 10분 뒤 매수가 다음 날 시가보다 평균 +2.47%p
                         15:40까지 하나도 안 체결된 건 장부에서 지움 → 다음 날 아침 평소대로 삼
python3 trader.py evening 16:30·17:30 실행. 그날 공시 종목을 시간외 단일가(16:00~18:00, 10분마다 체결)로 매수
                         상한(종가 +10%)으로 내서 체결가로 삼. 18:00까지 하나도 안 체결된 건 다음 날 08:40 매수가 지우고 평소대로 삼
                         이렇게 산 건 아침에 산 것과 같은 날 팖 (하루 더 들고 있음)
python3 trader.py sell   15:20 실행. 산 날 포함 3거래일째인 종목을 시장가 매도 → 종가 체결
python3 trader.py settle 15:40 실행. 매도 체결가로 수익률 계산해서 알림 (15:20엔 아직 체결 전)
                         끝에 장부(trades)와 KIS 잔고를 맞춰보고 어긋나면 알림 (reconcile만 따로도 됨)

규칙은 analyze.py, buyback.py 결과 기준
- 자사주취득 3일 평균 +1.76%
- 매입 비율(취득예정 주식 / 상장주식) 1% 미만은 효과 없음(-0.14%, p 0.726) → 안 삼. 큰 것부터 삼
- 자사주신탁(자기주식취득 신탁계약): 매입 비율(계약금액 / 시총) 2% 이상만, 5거래일째 매도. 자사주와 비율로 같이 줄 세움
  백테스트 자사주만 +84.0% → 신탁 2%·5일 추가 +219.7%, 최대낙폭 -4.4% → -4.0% (비용 후, 2023-11~2026-12)
- 무상증자: 8거래일째 매도, 권리락이 먼저 오면 그 전날 매도. 자리는 자사주 다음
  백테스트 자사주만 +81.1% → 무상증자 8일 추가 +128.0% (비용 후, 2023-11~2026-11)
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

import bot
import prices

MODE = os.environ.get("KIS_MODE", "mock")  # .env로는 안 바뀜 (import 때 읽음). 실행할 때 직접 줌
_CONF = {
    "mock": {"base": "https://openapivts.koreainvestment.com:29443", "env": "KIS_", "label": "모의투자",
             "budget": 1_000_000, "account_id": 1, "token": "kis_token.json", "bonus": True,
             "evening": False,  # 모의투자는 시간외 주문유형을 안 받음 (40970000)
             "tr": {"balance": "VTTC8434R", "buy": "VTTC0012U", "sell": "VTTC0011U", "fill": "VTTC8001R", "psbl": "VTTC8908R"}},
    "real": {"base": "https://openapi.koreainvestment.com:9443", "env": "KIS_REAL_", "label": "실전",
             "budget": 0.33, "account_id": 2, "token": "kis_token_real.json", "bonus": True,
             "evening": False,  # 시간외 단일가 폐지(APBK3060). 애프터마켓 주문코드 확인되면 다시 켬
             "tr": {"balance": "TTTC8434R", "buy": "TTTC0012U", "sell": "TTTC0011U", "fill": "TTTC0081R", "psbl": "TTTC8908R"}},
}
if MODE not in _CONF:
    sys.exit(f"KIS_MODE는 mock 또는 real: {MODE}")
CONF = _CONF[MODE]
BASE = CONF["base"]
TOKEN_PATH = bot.ROOT / "data" / CONF["token"]  # 모의 토큰을 실전 서버에 보내지 않게 따로
TR = CONF["tr"]
CATEGORY = "자사주취득"
TRUST = "자사주신탁"
BUDGET = CONF["budget"]  # 종목당. 1보다 작으면 총자산(현금+주식) 비율 → 번 만큼 같이 커짐
MAX_HOLD = 10
HOLD_DAYS = 3        # 산 날 포함
BONUS_HOLD = 8       # 무상증자
MIN_RATIO = 0.01     # 매입 비율 하한
TRUST_MIN = 0.02     # 신탁은 1~2%가 약함 (3일 +0.65%)
TRUST_HOLD = 5       # 4~6일이 비슷하게 좋음, 8일부터 낙폭 커짐
ENV_KEYS = [CONF["env"] + k for k in ("APP_KEY", "APP_SECRET", "ACCOUNT")]


def env(name):
    return os.environ[CONF["env"] + name]


def book(q):
    """이 계좌 장부만"""
    return f"trades?mode=eq.{MODE}&{q}"


def check_env():
    bot.check_env()
    missing = [k for k in ENV_KEYS if not os.environ.get(k)]
    if missing:
        sys.exit(f"환경변수 없음: {', '.join(missing)}")


# --- KIS API ---

class Rejected(RuntimeError):
    """KIS가 받아서 거절함 (rt_cd != 0). 이건 주문이 안 나간 게 확실함. 타임아웃·5xx는 나갔는지 모름"""


def _http(method, path, headers, body=None):
    req = urllib.request.Request(BASE + path, json.dumps(body).encode() if body else None,
                                 {"content-type": "application/json", **headers}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"KIS {e.code} {path.split('?')[0]}: {e.read()[:300].decode(errors='replace')}")  # 쿼리에 계좌번호 있음


def token():
    # 토큰은 24시간짜리, 자주 새로 받으면 막힘 → 파일에 두고 재사용 (Actions는 매번 새로 받음)
    if TOKEN_PATH.exists():
        t = json.loads(TOKEN_PATH.read_text())
        if t["expires"] > time.time() + 600:
            return t["token"]
    res = _http("POST", "/oauth2/tokenP", {}, {"grant_type": "client_credentials",
                                              "appkey": env("APP_KEY"),
                                              "appsecret": env("APP_SECRET")})
    TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_PATH.write_text(json.dumps({"token": res["access_token"], "expires": time.time() + res["expires_in"]}))
    return res["access_token"]


def kis(method, path, tr_id, params=None, body=None):
    time.sleep(1)  # 모의투자는 초당 호출 제한이 빡빡함 (0.5초는 EGW00201 걸림)
    if params:
        path += "?" + urllib.parse.urlencode(params)
    headers = {"authorization": f"Bearer {token()}", "appkey": env("APP_KEY"),
               "appsecret": env("APP_SECRET"), "tr_id": tr_id, "custtype": "P"}
    try:
        res = _http(method, path, headers, body)
    except RuntimeError as e:
        # 장 시작 직후엔 처음 부르는 조회도 초당 건수 초과로 막힐 때가 있음 → 조회만 한 번 더. 주문은 두 번 나가면 안 돼서 안 함
        if method != "GET" or not any(c in str(e) for c in ("EGW00215", "EGW00201")):
            raise
        time.sleep(2)
        res = _http(method, path, headers, body)
    if res.get("rt_cd") != "0":
        raise Rejected(f"KIS {tr_id} {res.get('msg_cd')}: {res.get('msg1', '').strip()}")
    return res


def account():
    cano, prdt = env("ACCOUNT").split("-")
    return {"CANO": cano, "ACNT_PRDT_CD": prdt}


def quote(code):
    """(현재가, 상장주식수). 장 전에는 전일 종가"""
    res = kis("GET", "/uapi/domestic-stock/v1/quotations/inquire-price", "FHKST01010100",
              {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code})
    return int(res["output"]["stck_prpr"]), int(res["output"]["lstn_stcn"])


def max_buy_qty(code, price=0):
    """(미수 없이 살 수 있는 주 수, 그 금액). 시장가(price 0)는 상한가(+30%) 기준으로 계산해서 현금보다 적게 나옴
    max_buy_qty는 미수(증거금)까지 쳐서 모의에선 현금의 5배가 나옴 → nrcvb(미수 없는) 값을 씀"""
    res = kis("GET", "/uapi/domestic-stock/v1/trading/inquire-psbl-order", TR["psbl"],
              {**account(), "PDNO": code, "ORD_UNPR": str(price), "ORD_DVSN": "00" if price else "01",
               "CMA_EVLU_AMT_ICLD_YN": "N", "OVRS_ICLD_YN": "N"})
    return int(res["output"]["nrcvb_buy_qty"]), int(res["output"]["nrcvb_buy_amt"])


TICKS = [(2_000, 1), (5_000, 5), (20_000, 10), (50_000, 50), (200_000, 100), (500_000, 500)]  # 그 밖은 1,000원


def evening_limit(code, today):
    """시간외 단일가로 낼 수 있는 가장 높은 값: 오늘 KRX 종가 +10%, 그날 상한가 안 넘게, 호가단위로 내림
    KIS 시간외 현재가 API(FHPST02300000)는 16시 넘어도 상한가가 0으로 옴
    현재가(stck_prpr)는 장 마감 뒤에도 NXT 거래로 바뀌어서 일별 시세의 종가를 씀. 오늘 시세가 없으면 0"""
    day = kis("GET", "/uapi/domestic-stock/v1/quotations/inquire-daily-price", "FHKST01010400",
              {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code, "FID_PERIOD_DIV_CODE": "D", "FID_ORG_ADJ_PRC": "1"})["output"][0]
    if day["stck_bsop_date"] != today:
        return 0
    upper = kis("GET", "/uapi/domestic-stock/v1/quotations/inquire-price", "FHKST01010100",
                {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code})["output"]["stck_mxpr"]
    return tick_floor(min(int(day["stck_clpr"]) * 11 // 10, int(upper)))


def tick_floor(px):
    """호가단위로 내림"""
    tick = next((t for limit, t in TICKS if px < limit), 1_000)
    return px // tick * tick


def dart_list(api, corp_code, bgn, end):
    q = urllib.parse.urlencode({"crtfc_key": os.environ["DART_API_KEY"], "corp_code": corp_code,
                                "bgn_de": bgn, "end_de": end})
    res = bot.http_json(f"https://opendart.fss.or.kr/api/{api}.json?{q}")
    if res["status"] == "013":
        return []
    if res["status"] != "000":
        raise RuntimeError(f"DART {res['status']} {res.get('message')}")
    return res["list"]


TENDER = "공개매수"


def dart_buyback(corp_code, bgn, end):
    """DART 자기주식 취득 결정 상세 → {접수번호: 취득예정 보통주 수(문자열)}
    공개매수는 수 대신 "공개매수": 공시 당일 공개매수가 근처까지 오르고 일부만 사 줘서
    다음 날 사면 손해 (2023-11~ 11건 3일 평균 -3.36%, 장내 매수 414건 +2.34%)"""
    return {r["rcept_no"]: TENDER if TENDER in r.get("aq_mth", "") else r["aqpln_stk_ostk"]
            for r in dart_list("tsstkAqDecsn", corp_code, bgn, end)}


def dart_trust(corp_code, bgn, end):
    """DART 자기주식취득 신탁계약 체결 결정 상세 → {접수번호: 계약금액(문자열)}"""
    return {r["rcept_no"]: r["ctr_prc"] for r in dart_list("tsstkAqTrctrCnsDecsn", corp_code, bgn, end)}


def same_filing(detail, rcept_no):
    # 공시 목록과 상세의 접수번호가 다를 때가 있음 (같은 날 다시 낸 것) → 같은 날짜 것으로
    key = rcept_no if rcept_no in detail else next((k for k in detail if k[:8] == rcept_no[:8]), None)
    return detail.get(key)


def buyback_qty(detail, rcept_no):
    v = (same_filing(detail, rcept_no) or "").replace(",", "")
    return int(v) if v.isdigit() else None


def dart_bonus(corp_code, bgn, end):
    """DART 무상증자 결정 상세 → {접수번호: 신주배정기준일 YYYYMMDD}"""
    return {r["rcept_no"]: "".join(c for c in r["nstk_asstd"] if c.isdigit())
            for r in dart_list("fricDecsn", corp_code, bgn, end)}


def is_bonus(r):
    # 유무상증자·자회사 무상증자는 뺌 (백테스트에 없던 것)
    return r["category"] == "무상증자" and "유무상" not in r["report_nm"] and "회사" not in r["report_nm"]


def ex_rights_soon(today, base):
    """오늘 안 팔면 권리락을 넘기는지. 권리락 = 기준일 전 거래일 → 오늘과 기준일 사이 평일이 2일 이하면 팖
    ponytail: 휴장일은 모름. 평일로 세서 하루 일찍 팔 수는 있어도, 이틀 넘게 연달아 쉬는 연휴에만 늦을 수 있음"""
    d, n = datetime.strptime(today, "%Y%m%d"), 0
    while (d := d + timedelta(days=1)).strftime("%Y%m%d") < base:
        n += d.weekday() < 5
    return n <= 2


def balance():
    return kis("GET", "/uapi/domestic-stock/v1/trading/inquire-balance", TR["balance"], {
        **account(), "AFHR_FLPR_YN": "N", "OFL_YN": "", "INQR_DVSN": "02", "UNPR_DVSN": "01",
        "FUND_STTL_ICLD_YN": "N", "FNCG_AMT_AUTO_RDPT_YN": "N", "PRCS_DVSN": "00",
        "CTX_AREA_FK100": "", "CTX_AREA_NK100": ""})


def holdings():
    return {r["pdno"]: int(r["hldg_qty"]) for r in balance()["output1"] if int(r["hldg_qty"]) > 0}


def budget():
    if BUDGET >= 1:
        return BUDGET
    return int(int(balance()["output2"][0]["tot_evlu_amt"]) * BUDGET)


def save_cash():
    """화면용 계좌 잔고. 예수금은 D+2 기준 (결제 전 매매까지 반영)"""
    o = balance()["output2"][0]
    bot.sb("POST", "account", {"id": CONF["account_id"], "cash": int(o["prvs_rcdl_excc_amt"]), "total": int(o["tot_evlu_amt"]),
                               "updated_at": f"{datetime.now():%Y-%m-%d %H:%M}"}, "resolution=merge-duplicates")


def order(side, code, qty, dvsn="01", price=0):
    """dvsn 01 = 시장가, 07 = 시간외 단일가 (price까지 삼)"""
    tr_id = TR[side]
    res = kis("POST", "/uapi/domestic-stock/v1/trading/order-cash", tr_id, body={
        **account(), "PDNO": code, "ORD_DVSN": dvsn, "ORD_QTY": str(qty), "ORD_UNPR": str(price)})
    return res["output"]["ODNO"]


def fill(code, side, day):
    """그날 그 종목 매수(매도) 체결 (수량, 평균가). 없으면 None
    모의투자는 주문별 목록(output1)이 늘 비어 옴 → 종목·매수매도·날짜로 좁힌 합계(output2)를 씀"""
    res = kis("GET", "/uapi/domestic-stock/v1/trading/inquire-daily-ccld", TR["fill"], {
        **account(), "INQR_STRT_DT": day, "INQR_END_DT": day, "SLL_BUY_DVSN_CD": {"sell": "01", "buy": "02"}[side],
        "INQR_DVSN": "00", "PDNO": code, "CCLD_DVSN": "01", "ORD_GNO_BRNO": "", "ODNO": "", "INQR_DVSN_3": "00",
        "INQR_DVSN_1": "", "CTX_AREA_FK100": "", "CTX_AREA_NK100": ""})  # CCLD_DVSN 01 = 체결된 것만
    qty = int(res["output2"]["tot_ccld_qty"] or 0)
    return (qty, int(res["output2"]["tot_ccld_amt"]) / qty) if qty else None


# --- 규칙 ---

def trading_days(today):
    # 코스피 일봉 날짜 = 거래일. 오늘 것은 장중이라 뺌
    return [r[0] for r in prices.fetch_chart("KOSPI", 10) if r[0] < today]


def pick_signals(rows, days, done, held):
    """오늘이 '공시 다음 거래일'인 공시만. 놓친 날 것은 늦게 사지 않음"""
    prev2, prev = days[-2], days[-1]
    out, seen = [], set(held)
    for r in sorted(rows, key=lambda r: r["rcept_no"]):
        if not prev2 < r["rcept_dt"] <= prev or "정정" in r["report_nm"]:
            continue
        if r["rcept_no"] in done or r["stock_code"] in seen:
            continue
        seen.add(r["stock_code"])
        out.append(r)
    return out


def is_evening(t):
    """공시 당일에 산 거래(장중·시간외). 접수번호 앞 8자리 = 공시일. 하루 더 들고 있음"""
    return t["rcept_no"][:8] == t["buy_date"]


def drop_unfilled(day, only_same_day=True):
    """그날 주문 중 하나도 안 체결된 건 장부에서 지움 (당일 주문이라 증권사에선 이미 사라짐)
    공시 당일 매수(장중·시간외)는 지우면 다음 날 아침에 평소대로 다시 삼. 아침 매수는 시가가 주문가(+10%)를 넘은 것, 다시 안 삼
    아침 매수 때(only_same_day): 전날 시간외만. 15:40 정산 때: 오늘 것 전부"""
    lines = []
    for t in bot.sb("GET", book(f"select=rcept_no,stock_code,corp_name,buy_date&buy_date=eq.{day}&sell_date=is.null")):
        same_day = is_evening(t)
        if only_same_day and not same_day:
            continue
        try:
            if fill(t["stock_code"], "buy", day):
                continue
        except Exception as e:  # 모르면 남겨둠 (두 번 사는 것보다 놓치는 게 나음)
            lines.append(f"확인 필요 {t['corp_name']}: 체결 조회 {e}")
            continue
        bot.sb("DELETE", book(f"rcept_no=eq.{t['rcept_no']}"))
        lines.append(f"다음 아침에 삼 {t['corp_name']}: 공시 당일 미체결" if same_day else f"취소 {t['corp_name']}: 오늘 미체결")
    return lines


def due_to_sell(buy_date, days, hold=HOLD_DAYS):
    # 산 날과 오늘 사이에 거래일이 hold-2개 있으면 오늘이 hold번째
    return sum(buy_date < d for d in days) >= hold - 2


def sell_day(t, category):
    """화면용 매도 예정일 date. 주말만 빼고 셈 → 사이에 공휴일 있으면 실제는 하루씩 늦음. 무상증자 권리락 전날 매도는 반영 안 함"""
    hold = {TRUST: TRUST_HOLD, "무상증자": BONUS_HOLD}.get(category, HOLD_DAYS) + is_evening(t)
    d = datetime.strptime(t["buy_date"], "%Y%m%d").date()
    for _ in range(hold - 1):
        d += timedelta(days=3 if d.weekday() == 4 else 1)
    return d


def settle_lines(trades, filled, closed):
    """(DB에 쓸 값, 알림 줄). filled = {접수번호: (매수 체결, 매도 체결)}, closed = 이미 정산된 거래 (누적 계산용)"""
    updates, lines, done = [], [], list(closed)
    for t in trades:
        b, s = filled.get(t["rcept_no"], (None, None))
        if not b or not s:
            lines.append(f"확인 안 됨 {t['corp_name']}: 체결 내역 없음")
            continue
        row = {"buy_price": b[1], "sell_price": s[1], "sell_qty": s[0]}
        updates.append((t["rcept_no"], row))
        done.append(row)
        ret = s[1] / b[1] - 1
        lines.append(f"{t['corp_name']} {s[0]}주 {ret:+.2%} ({(s[1] - b[1]) * s[0]:+,.0f}원)")
    if updates:
        rets = [d["sell_price"] / d["buy_price"] - 1 for d in done]
        pnl = sum((d["sell_price"] - d["buy_price"]) * d["sell_qty"] for d in done)
        lines.append(f"누적 {len(done)}종목 평균 {sum(rets) / len(rets):+.2%}, {pnl:+,.0f}원 (수수료·세금 전)")
    return updates, lines


def fill_buy_prices():
    """보유 중인 거래의 매수 체결가·수량을 매번 다시 채움 (부분 체결 뒤 더 체결될 수 있음). 체결 없으면 다음에"""
    for t in bot.sb("GET", book("select=rcept_no,stock_code,corp_name,buy_date&sell_date=is.null")):
        try:
            b = fill(t["stock_code"], "buy", t["buy_date"])
            if b:
                bot.sb("PATCH", book(f"rcept_no=eq.{t['rcept_no']}"), {"qty": b[0], "buy_price": b[1]})
        except Exception as e:  # 화면용이라 실패해도 정산·잔고 저장은 계속
            bot.alert_error(f"매수가 채우기 {t['corp_name']}: {type(e).__name__}: {e}", title=f"{CONF['label']} 매수가 기록 실패")


def is_retry(evening):
    """두 번째 실행인지 (아침 08:40 → 09:05, 저녁 16:30 → 17:30)"""
    return datetime.now().hour >= (17 if evening else 9)


RETRY_MIN = 30  # 장중 매수가 상세 늦게 뜬 공시를 다시 보는 시간


def intraday_since(now):
    """장중 매수가 볼 공시의 saved_at 하한. 장 밖이면 None
    첫 실행(09:10 전)은 장 전 공시까지 → 오늘 0시. 그 뒤엔 방금 수집이 새로 넣은 것만 (건너뜀 알림이 10분마다 반복되지 않게)"""
    if not "0900" <= f"{now:%H%M}" < "1520":
        return None
    if f"{now:%H%M}" < "0910":
        return f"{now:%Y-%m-%d}T00:00"
    run = bot.sb("GET", "runs?select=started_at&ok=eq.1&order=started_at.desc&limit=1")
    return run[0]["started_at"] if run else None


def buy(today=None, evening=False, intraday=False):
    check_env()
    if evening and not CONF["evening"]:
        print(f"{CONF['label']}는 시간외 매수 안 함")
        return
    today = today or date.today().strftime("%Y%m%d")
    cats = f"in.({CATEGORY},{TRUST}" + (",무상증자)" if CONF["bonus"] else ")")
    query = (f"disclosures?select=rcept_no,rcept_dt,corp_code,stock_code,corp_name,corp_cls,report_nm,category,saved_at"
             f"&category={cats}&corp_cls=in.({','.join(bot.LISTED)})")
    quiet = set()  # 장중 재시도라 건너뜀 알림 안 보낼 회사
    if intraday:  # 10분마다 돌아서 공시 없으면 KIS·네이버 안 부르고 끝냄
        now = datetime.now()
        since = intraday_since(now)
        # DART 상세는 목록보다 몇 분 늦게 채워짐 (12/21 메타바이오메드 3~8분) → 30분 안 된 공시는 다시 봄
        retry = f"{now - timedelta(minutes=RETRY_MIN):%Y-%m-%dT%H:%M:%S}"
        rows = bot.sb("GET", f"{query}&rcept_dt=eq.{today}&saved_at=gte.{min(since, retry)}") if since else []
        quiet = {r["corp_name"] for r in rows if r["saved_at"] < since}
        if not rows:
            print("장중 매수 대상 없음" if since else "장 시간 아님")
            return
    days = trading_days(today)
    if intraday and prices.fetch_chart("KOSPI", 1)[-1][0] != today:
        print("오늘 휴장")
        return
    # 공시 당일 매수(장중·저녁)엔 오늘 공시, 아침엔 전 거래일 공시
    same_day = evening or intraday
    lines = [] if same_day else drop_unfilled(days[-1])
    if same_day:
        days = days + [today]
    if not intraday:
        rows = bot.sb("GET", f"{query}&rcept_dt=gt.{days[-2]}")
    rows = [r for r in rows if r["category"] in (CATEGORY, TRUST) or is_bonus(r)]
    trades = bot.sb("GET", book("select=rcept_no,stock_code,sell_date"))
    open_ = [t for t in trades if not t["sell_date"]]
    signals = pick_signals(rows, days, {t["rcept_no"] for t in trades}, {t["stock_code"] for t in open_})
    if intraday and not signals:
        print("장중 매수 대상 없음 (이미 샀거나 보유 중)")
        return
    in_account = holdings()  # 장부엔 없는데 계좌에 있는 종목은 안 삼 (장부 쓰기가 실패했던 경우 등)
    ranked = []
    for r in signals:
        if r["category"] == "무상증자":  # 자리는 자사주 다음 (비율 0)
            try:
                base = same_filing(dart_bonus(r["corp_code"], r["rcept_dt"], r["rcept_dt"]), r["rcept_no"])
                px, _ = quote(r["stock_code"])
            except Exception as e:
                lines.append(f"실패 {r['corp_name']}: {e}")
                continue
            if not base or ex_rights_soon(today, base):
                lines.append(f"건너뜀 {r['corp_name']}: 무상증자 기준일 {base or '모름'}")
            else:
                ranked.append((0, px, r))
            continue
        trust = r["category"] == TRUST
        try:
            fetch = dart_trust if trust else dart_buyback
            detail = fetch(r["corp_code"], r["rcept_dt"], r["rcept_dt"])
            qty = buyback_qty(detail, r["rcept_no"])  # 신탁은 금액
            px, shares = quote(r["stock_code"])
        except Exception as e:
            lines.append(f"실패 {r['corp_name']}: {e}")
            continue
        ratio = qty / (px * shares if trust else shares) if qty else 0
        low = TRUST_MIN if trust else MIN_RATIO
        if same_filing(detail, r["rcept_no"]) == TENDER:
            lines.append(f"건너뜀 {r['corp_name']}: 공개매수")
        elif not qty:
            lines.append(f"건너뜀 {r['corp_name']}: 매입 규모 모름" + (f", {RETRY_MIN}분 동안 다시 확인" if intraday else ""))
        elif ratio < low:
            lines.append(f"건너뜀 {r['corp_name']}: {'신탁 ' if trust else ''}매입 비율 {ratio:.2%} ({low:.0%} 미만)")
        else:
            ranked.append((ratio, px, r))
    ranked.sort(key=lambda x: -x[0])  # 크게 사는 것부터
    each = budget() if ranked else 0  # 하루 한 번 정함. 앞 종목 사고 나면 총자산은 그대로라 같은 금액
    for ratio, px, r in ranked[:max(0, MAX_HOLD - len(open_))]:
        if evening:
            try:
                px = evening_limit(r["stock_code"], today)
            except Exception as e:
                lines.append(f"실패 {r['corp_name']}: 시간외 시세 {e}")
                continue
            if not px:
                lines.append(f"건너뜀 {r['corp_name']}: 시간외 상한가 없음")
                continue
        qty = each // px
        if qty == 0:
            lines.append(f"건너뜀 {r['corp_name']}: 1주가 {each:,}원 넘음")
            continue
        if r["stock_code"] in in_account:
            lines.append(f"건너뜀 {r['corp_name']}: 장부에 없는데 계좌에 있음")
            continue
        want = qty
        # 시장가는 상한가(+30%)만큼 현금을 잡아둬서 08:40엔 다른 종목 살 돈이 묶임 → 시세 +10% 지정가. 시가에 체결
        # 시가가 전일 종가 +10%를 넘는 건 7% (자사주·무상증자 600건) → 그땐 장중에 내려오면 체결
        dvsn, price = ("07", px) if evening else ("00", tick_floor(px * 11 // 10))
        try:
            cap, _ = max_buy_qty(r["stock_code"], price)
            qty = min(qty, cap)  # 현금이 모자라면 살 수 있는 만큼만
        except Exception as e:
            lines.append(f"실패 {r['corp_name']}: 매수가능 조회 {e}")
            continue
        if qty == 0:
            lines.append(f"건너뜀 {r['corp_name']}: 현금 부족 ({want}주 사려 했음)")
            continue
        # 장부에 먼저 쓰고 주문 → 주문 뒤 장부 쓰기가 실패해도 09:05 재실행이 같은 주문을 또 내지 않음
        key = book(f"rcept_no=eq.{r['rcept_no']}")
        try:
            bot.sb("POST", "trades", {"mode": MODE, "rcept_no": r["rcept_no"], "stock_code": r["stock_code"],
                                      "corp_name": r["corp_name"], "qty": qty, "buy_date": today})
        except Exception as e:  # 장부에 못 쓰면 주문도 안 냄
            lines.append(f"실패 {r['corp_name']}: 장부 쓰기 {e}")
            continue
        try:
            odno = order("buy", r["stock_code"], qty, dvsn, price)
        except Rejected as e:  # 확실히 안 나감 → 지움. 휴장일이면 다음 거래일에 다시 시도
            bot.sb("DELETE", key)
            lines.append(f"실패 {r['corp_name']}: {e}")
            continue
        except Exception as e:  # 나갔는지 모름 → 장부에 남겨서 다시 안 삼. 정산 때 대사에서 걸림
            lines.append(f"확인 필요 {r['corp_name']}: 주문 결과 모름 ({e})")
            continue
        bot.sb("PATCH", key, {"buy_odno": odno})
        lines.append(f"매수 {r['corp_name']}({r['stock_code']}) {qty}주, " + (f"{'신탁 ' if r['category'] == TRUST else ''}매입 비율 {ratio:.2%}" if ratio else "무상증자")
                     + (f" ⚠️ 현금 부족, {want}주 중" if qty < want else ""))
    lines = [l for l in lines if not any(l.startswith(f"건너뜀 {n}:") for n in quiet)]
    if not intraday and is_retry(evening):  # 건너뜀은 첫 실행 때 이미 알림
        print("\n".join(l for l in lines if l.startswith("건너뜀")))
        lines = [l for l in lines if not l.startswith("건너뜀")]
    report("장중 매수" if intraday else "시간외 매수" if evening else "매수", lines)
    fill_buy_prices()
    save_cash()


def sell(today=None):
    check_env()
    today = today or date.today().strftime("%Y%m%d")
    days = trading_days(today)
    held = holdings()
    lines = []
    open_ = bot.sb("GET", book("select=rcept_no,stock_code,corp_name,buy_date&sell_date=is.null"))
    disc = {r["rcept_no"]: r for r in bot.sb("GET", "disclosures?select=rcept_no,corp_code,category,report_nm"
                                                    f"&rcept_no=in.({','.join(t['rcept_no'] for t in open_)})")} if open_ else {}
    for t in open_:
        r = disc.get(t["rcept_no"])
        if r and is_bonus(r):
            try:
                base = same_filing(dart_bonus(r["corp_code"], t["rcept_no"][:8], t["rcept_no"][:8]), t["rcept_no"])
            except Exception:
                base = None  # 기준일 모르면 권리락 넘기지 않게 바로 팖
            due = not base or ex_rights_soon(today, base) or due_to_sell(t["buy_date"], days, BONUS_HOLD + is_evening(t))
        else:
            hold = TRUST_HOLD if r and r["category"] == TRUST else HOLD_DAYS
            due = due_to_sell(t["buy_date"], days, hold + is_evening(t))
        if not due:
            continue
        qty = held.get(t["stock_code"], 0)  # 부분 체결도 있으니 실제 잔고 기준
        try:
            odno = order("sell", t["stock_code"], qty) if qty else None
        except Exception as e:
            lines.append(f"실패 {t['corp_name']}: {e}")
            continue
        bot.sb("PATCH", book(f"rcept_no=eq.{t['rcept_no']}"), {"sell_date": today, "sell_odno": odno})
        lines.append(f"매도 {t['corp_name']}({t['stock_code']}) {qty}주" if qty else f"정리 {t['corp_name']}: 잔고 없음")
    lines += sell_leftovers(open_, held, days)
    report("매도", lines)


def sell_leftovers(open_, held, days):
    """최근 판 종목인데 잔고가 남았으면(시장가 매도가 덜 체결됨) 남은 만큼 다시 팖. 또 덜 팔리면 다음 날 또
    봇이 판 적 있는 종목만 → 직접 산 다른 주식은 안 건드림"""
    lines, open_codes = [], {t["stock_code"] for t in open_}
    sold = {t["stock_code"]: t["corp_name"] for t in bot.sb("GET", book(f"select=stock_code,corp_name&sell_date=gte.{days[0]}"))}
    for code, name in sold.items():
        qty = held.get(code, 0)
        if not qty or code in open_codes:
            continue
        try:
            order("sell", code, qty)
        except Exception as e:
            lines.append(f"실패 {name}: 남은 {qty}주 {e}")
            continue
        lines.append(f"남은 주식 매도 {name}({code}) {qty}주 (지난 매도 덜 체결)")
    return lines


def settle(today=None):
    check_env()
    today = today or date.today().strftime("%Y%m%d")
    fill_buy_prices()  # 09:05 뒤 재시도·추가 체결분
    unfilled = drop_unfilled(today, only_same_day=False)  # 안 지우면 매도일까지 자리만 차지
    if unfilled:
        report("미체결 정리", unfilled)
    trades = bot.sb("GET", book("select=rcept_no,corp_name,stock_code,buy_date,sell_date"
                           "&sell_odno=not.is.null&sell_price=is.null"))
    if trades:
        closed = bot.sb("GET", book("select=buy_price,sell_price,sell_qty&sell_price=not.is.null"))
        filled, ok, failed = {}, [], []
        for t in trades:  # 한 종목 조회가 실패해도 나머지는 정산. 실패한 건 내일 다시
            try:
                filled[t["rcept_no"]] = (fill(t["stock_code"], "buy", t["buy_date"]),
                                         fill(t["stock_code"], "sell", t["sell_date"]))
                ok.append(t)
            except Exception as e:
                failed.append(f"실패 {t['corp_name']}: {e}")
        updates, lines = settle_lines(ok, filled, closed)
        for rcept_no, row in updates:
            bot.sb("PATCH", book(f"rcept_no=eq.{rcept_no}"), row)
        report("수익", failed + lines)
    else:
        print("정산할 거래 없음")
    save_cash()  # 정산 끝난 뒤에. 잔고 저장이 실패해도 정산은 됨
    reconcile()


def reconcile():
    """장부(trades 보유 중)와 KIS 잔고의 종목·수량 비교. 어긋나면 알림. 매도 체결(15:30) 뒤에 돌려야 맞음"""
    check_env()
    ledger = {t["stock_code"]: (t["corp_name"], t["qty"] or 0)
              for t in bot.sb("GET", book("select=stock_code,corp_name,qty&sell_date=is.null"))}
    real = holdings()
    lines = []
    for code in sorted(set(ledger) | set(real)):
        name, want = ledger.get(code, (code, 0))
        if want != real.get(code, 0):
            lines.append(f"{name}({code}) 장부 {want:,}주 · 계좌 {real.get(code, 0):,}주")
    if lines:
        report("대사 불일치", lines)
    else:
        print(f"대사 일치: {len(ledger)}종목")


def report(kind, lines):
    text = f"{ {'매수': '📈', '장중 매수': '⚡', '시간외 매수': '🌙', '매도': '📉', '대사 불일치': '⚠️', '미체결 정리': '⚠️'}.get(kind, '💰')} {datetime.now():%m/%d} {CONF['label']} {kind}\n" + ("\n".join(lines) or "대상 없음")
    print(text)
    if lines:
        bot.send_telegram(text)


if __name__ == "__main__":
    cmd = sys.argv[1:2]
    run = {"buy": buy, "intraday": lambda: buy(intraday=True), "evening": lambda: buy(evening=True), "sell": sell, "settle": settle, "reconcile": reconcile}.get(cmd[0] if cmd else "")
    if not run:
        sys.exit(__doc__)
    try:
        run()
    except Exception as e:
        name = {"buy": "매수", "intraday": "장중 매수", "evening": "시간외 매수", "sell": "매도", "settle": "정산", "reconcile": "대사"}[cmd[0]]
        bot.alert_error(f"trader {MODE} {cmd[0]}: {type(e).__name__}: {e}", title=f"{CONF['label']} {name} 실패")
        sys.exit(f"실패: {type(e).__name__}: {e}")
