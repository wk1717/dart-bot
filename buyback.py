"""봇이 사는 유형(자사주취득·자사주신탁·무상증자)을 규모별로 셋으로 나눠 초과수익률 비교

python3 buyback.py

규모
- 자사주취득: 취득예정 보통주 수 / 상장주식수
- 자사주신탁: 계약금액 / (공시일 종가 × 상장주식수)
- 무상증자: 1주당 새로 주는 주식 수
DART 상세와 상장주식수(KIS 현재가 조회)는 data/에 캐시. 결과는 data/size_stats.csv (app.py에서 읽음)
"""
import csv
import json
from datetime import date

import analyze
import bot
import trader

DETAIL_PATH = bot.ROOT / "data" / "buyback_detail.json"
TRUST_PATH = bot.ROOT / "data" / "trust_detail.json"
BONUS_PATH = bot.ROOT / "data" / "bonus_size.json"
SHARES_PATH = bot.ROOT / "data" / "shares.json"
STATS_PATH = bot.ROOT / "data" / "size_stats.csv"
H = 3  # 자사주취득 보유일 (backtest.py도 씀)
# 유형: (규모 이름, 몇 거래일 수익률). 봇 보유일에 맞춤. 무상증자는 8일인데 5일까지만 계산함
KINDS = {"자사주취득": ("매입 비율", H), "자사주신탁": ("매입 비율", 5), "무상증자": ("1주당 배정", 5)}


def since_start(fetch):
    return lambda corp_code: fetch(corp_code, "20231101", date.today().strftime("%Y%m%d"))


def bonus_size(corp_code, bgn, end):
    return {r["rcept_no"]: r["nstk_ascnt_ps_ostk"] for r in trader.dart_list("fricDecsn", corp_code, bgn, end)}


def listed_shares(code):
    # 지금 상장주식수라 3년 전 공시는 그 사이 증자·감자만큼 어긋남. 정확히 하려면 DART 주식총수현황
    return trader.quote(code)[1]


def number(detail, rcept_no):
    v = (trader.same_filing(detail or {}, rcept_no) or "").replace(",", "")
    try:
        return float(v) or None
    except ValueError:
        return None


def main():
    trader.check_env()
    all_events = analyze.load_events()
    events = {k: [e for e in all_events if e["category"] == k and (k != "무상증자" or trader.is_bonus(e))] for k in KINDS}
    corps = lambda k: sorted({e["corp_code"] for e in events[k]})
    fetch = lambda k, path, f: analyze.cached(path, corps(k), since_start(f), analyze.latest_by(events[k]))
    detail = {"자사주취득": fetch("자사주취득", DETAIL_PATH, trader.dart_buyback),
              "자사주신탁": fetch("자사주신탁", TRUST_PATH, trader.dart_trust),
              "무상증자": fetch("무상증자", BONUS_PATH, bonus_size)}
    shares = analyze.cached(SHARES_PATH, sorted({e["stock_code"] for k in ["자사주취득", "자사주신탁"] for e in events[k]}),
                            listed_shares)
    index = {cls: {d: (o, c) for d, o, c in analyze.load_prices(s)} for cls, s in [("Y", "KOSPI"), ("K", "KOSDAQ")]}

    out = []
    for kind, (label, h) in KINDS.items():
        rows, missing = [], 0
        for e in events[kind]:
            stock = analyze.load_prices(e["stock_code"])
            ret, reason = analyze.event_returns(e, stock, index[e["corp_cls"]])
            if reason:
                continue
            size = number(detail[kind].get(e["corp_code"]), e["rcept_no"])
            if size and kind != "무상증자":
                close = dict((d, c) for d, _, c in stock).get(e["rcept_dt"])
                total = shares.get(e["stock_code"])
                size = size / total * (1 / close if kind == "자사주신탁" else 1) if total and close else None
            if not size:
                missing += 1
                continue
            rows.append((size, ret[h]))
        rows.sort()
        n = len(rows)
        print(f"\n{kind} {n}건 (규모 모름 {missing}건 제외), {h}일 초과수익률")
        for name, part in [("하위", rows[:n // 3]), ("중간", rows[n // 3:2 * n // 3]), ("상위", rows[2 * n // 3:])]:
            s = analyze.summarize([r for _, r in part])
            print(f"  {name} {part[0][0]:.4g} ~ {part[-1][0]:.4g}  {s['n']}건  평균 {s['mean']:+.2%}  "
                  f"중앙값 {s['median']:+.2%}  p {s['p']:.3f}")
            out.append({"category": kind, "label": label, "days": h, "missing": missing, "group": name,
                        "size_min": part[0][0], "size_max": part[-1][0], **s})
    with STATS_PATH.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(out[0]))
        w.writeheader()
        w.writerows(out)


if __name__ == "__main__":
    main()
