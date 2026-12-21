"""공시 당일에 샀으면 어땠나: 공시 10분 뒤 매수 vs 다음 거래일 시가 매수(지금 봇)

KIS_MODE=real python3 intraday.py   (분봉은 실전 API만, 최근 1년치만 나옴. buyback.py 캐시 씀)
공시 시각은 DART 웹 '오늘의 공시'에서 (OpenAPI엔 시각이 없음). 장 마감 뒤 공시는 당일에 못 사니 뺌
A = 공시 10분 뒤 가격 (장 전 공시면 그날 시가), B = 다음 거래일 시가. 파는 건 둘 다 봇 규칙대로 B 기준 N거래일째 종가
"""
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

import analyze
import bot
import buyback
import prices
import trader

START = "20251210"  # 분봉이 이 즈음부터 나옴
TIMES_PATH = bot.ROOT / "data" / "dart_times.json"
BARS_PATH = bot.ROOT / "data" / "minute_bars.json"
LAST = "1509"  # 10분 뒤가 15:19 (장중 연속매매 끝 15:20)


def dart_times(day, want):
    """그날 DART 공시 목록을 넘기며 {접수번호: 'HHMM'}. want를 다 찾으면 멈춤"""
    found = {}
    for page in range(1, 30):
        body = urllib.parse.urlencode({"selectDate": f"{day[:4]}.{day[4:6]}.{day[6:]}", "currentPage": page,
                                       "maxResults": 100, "pageGrouping": "A", "mdayCnt": 0}).encode()
        req = urllib.request.Request("https://dart.fss.or.kr/dsac001/search.ax", body, {"User-Agent": "Mozilla/5.0"})
        text = urllib.request.urlopen(req, timeout=20).read().decode()
        rows = re.findall(r"(\d{2}):(\d{2})\s*</td>.*?rcpNo=(\d{14})", text, re.S)
        found.update((r, h + m) for h, m, r in rows)
        time.sleep(0.5)
        if not rows or want <= found.keys():
            return found
    return found


def bars(code, day, hhmmss, cache):
    """그날 hhmmss까지 1분봉 최대 120개 [(시각, 시가, 종가)] 오래된 순"""
    key = f"{code}-{day}-{hhmmss}"
    if key not in cache:
        res = trader.kis("GET", "/uapi/domestic-stock/v1/quotations/inquire-time-dailychartprice", "FHKST03010230",
                         {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code, "FID_INPUT_HOUR_1": hhmmss,
                          "FID_INPUT_DATE_1": day, "FID_PW_DATA_INCU_YN": "N", "FID_FAKE_TICK_INCU_YN": ""})
        cache[key] = sorted((b["stck_cntg_hour"], int(b["stck_oprc"]), int(b["stck_prpr"]))
                            for b in res.get("output2") or [] if b["stck_bsop_date"] == day)
    return cache[key]


def open_price(code, day, cache):
    b = [x for x in bars(code, day, "091000", cache) if x[0] >= "090000"]
    return b[0][1] if b else None


def price_after(code, day, hhmm, cache):
    """hhmm 이후 첫 체결가. 장중 중요 공시는 30분 매매정지라 그 뒤 첫 체결이 될 수 있음"""
    end = min(datetime.strptime(hhmm, "%H%M") + timedelta(minutes=119), datetime.strptime("1530", "%H%M"))
    b = [x for x in bars(code, day, f"{end:%H%M}00", cache) if hhmm + "00" <= x[0] <= "153000"]
    return b[0][2] if b else None


def close_price(code, day, cache):
    b = [x for x in bars(code, day, "153000", cache) if "090000" <= x[0] <= "153000"]
    return b[-1][2] if b else None


def signals(days):
    """봇이 샀을 공시: [(공시, 보유일)]. 매입 비율 하한은 봇과 같음"""
    detail = json.loads(buyback.DETAIL_PATH.read_text())
    trust = json.loads(buyback.TRUST_PATH.read_text())
    shares = json.loads(buyback.SHARES_PATH.read_text())
    out = []
    for e in analyze.load_events():
        if e["rcept_dt"] < START or e["corp_cls"] not in bot.LISTED or "정정" in e["report_nm"]:
            continue
        cat = e["category"]
        if cat == "자사주취득":
            qty, total = trader.buyback_qty(detail.get(e["corp_code"]) or {}, e["rcept_no"]), shares.get(e["stock_code"])
            ok, hold = qty and total and qty / total >= trader.MIN_RATIO, trader.HOLD_DAYS
        elif cat == trader.TRUST:
            amount, total = trader.buyback_qty(trust.get(e["corp_code"]) or {}, e["rcept_no"]), shares.get(e["stock_code"])
            close = dict((d, c) for d, _, c in analyze.load_prices(e["stock_code"])).get(e["rcept_dt"])
            ok, hold = amount and total and close and amount / (close * total) >= trader.TRUST_MIN, trader.TRUST_HOLD
        elif cat == "무상증자":
            # ponytail: 권리락 전날 매도는 안 따짐. 둘 다 같은 날 파니 매수가 차이 비교엔 영향 적음
            ok, hold = trader.is_bonus(e), trader.BONUS_HOLD
        else:
            continue
        if ok:
            out.append((e, hold))
    return out


def main():
    bot.check_env()
    if trader.MODE != "real":
        sys.exit("KIS_MODE=real 로 실행 (분봉은 실전 API만)")
    days = sorted(r[0] for r in prices.fetch_chart("KOSPI", 300))
    today = date.today().strftime("%Y%m%d")
    sig = signals(days)
    times = json.loads(TIMES_PATH.read_text()) if TIMES_PATH.exists() else {}
    for day in sorted({e["rcept_dt"] for e, _ in sig}):
        want = {e["rcept_no"] for e, _ in sig if e["rcept_dt"] == day}
        if not want <= times.keys():
            times.update({k: v for k, v in dart_times(day, want).items() if k in want})
            TIMES_PATH.write_text(json.dumps(times))
    cache = json.loads(BARS_PATH.read_text()) if BARS_PATH.exists() else {}
    rows, skipped = [], {"장 마감 뒤": 0, "시각 모름": 0, "가격 없음": 0, "아직 보유 중": 0}
    try:
        for n, (e, hold) in enumerate(sig):
            t = times.get(e["rcept_no"])
            if not t:
                skipped["시각 모름"] += 1
                continue
            if t > LAST:
                skipped["장 마감 뒤"] += 1
                continue
            later = [d for d in days if d > e["rcept_dt"]]
            if len(later) < hold or later[hold - 1] >= today:
                skipped["아직 보유 중"] += 1
                continue
            buy_day, sell_day, code = later[0], later[hold - 1], e["stock_code"]
            after = (datetime.strptime(t, "%H%M") + timedelta(minutes=10)).strftime("%H%M")
            try:
                a = open_price(code, e["rcept_dt"], cache) if t < "0900" else price_after(code, e["rcept_dt"], after, cache)
                b, s = open_price(code, buy_day, cache), close_price(code, sell_day, cache)
            except Exception as ex:
                print(f"실패 {e['rcept_no']}: {ex}")
                continue
            if not (a and b and s):
                skipped["가격 없음"] += 1
                continue
            rows.append({"cat": e["category"], "t": t, "a": a, "b": b, "s": s})
            if n % 20 == 0:
                BARS_PATH.write_text(json.dumps(cache))
    finally:
        BARS_PATH.write_text(json.dumps(cache))
    report(rows, skipped)


def report(rows, skipped):
    print(f"신호 {len(rows)}건 비교, 제외 {skipped}")
    groups = [("전체", rows), ("장 전 공시(그날 시가)", [r for r in rows if r["t"] < "0900"]),
              ("장중 공시(10분 뒤)", [r for r in rows if r["t"] >= "0900"])]
    groups += [(c, [r for r in rows if r["cat"] == c]) for c in ["자사주취득", trader.TRUST, "무상증자"]]
    for name, g in groups:
        if not g:
            continue
        ra = [r["s"] / r["a"] - 1 for r in g]
        rb = [r["s"] / r["b"] - 1 for r in g]
        cheaper = [r["b"] / r["a"] - 1 for r in g]  # +면 당일에 산 게 더 쌌음
        print(f"[{name}] {len(g)}건  당일 매수 평균 {sum(ra) / len(g):+.2%}  다음 날 시가 평균 {sum(rb) / len(g):+.2%}  "
              f"당일이 더 싸게 산 비율 {sum(c > 0 for c in cheaper) / len(g):.0%}  매수가 차이 평균 {sum(cheaper) / len(g):+.2%}")


if __name__ == "__main__":
    main()
