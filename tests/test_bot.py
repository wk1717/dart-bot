"""오프라인 테스트. DART 응답은 가짜 픽스처, Supabase는 FakeSB로 대체"""
import io
import json
import os
import tempfile
import unittest
import urllib.error
import urllib.parse
from datetime import date, datetime
from pathlib import Path
from unittest import mock

import analyze
import backfill
import backtest
import bot
import prices
import rag
import trader

TODAY = date.today().strftime("%Y%m%d")
_raw = json.loads((Path(__file__).parent / "fixtures" / "list_page1.json").read_text())
# 요약이 오늘 날짜 기준이라 접수일을 오늘로 바꿔둠
FIXTURE = {**_raw, "list": [{**i, "rcept_dt": TODAY} for i in _raw["list"]]}
ENV = {k: "x" for k in bot.ENV_KEYS}


class BuyTestCase(unittest.TestCase):
    def setUp(self):
        # 테스트 도는 시각에 따라 재실행(건너뜀 알림 안 함)으로 잡히지 않게. TraderModeTest가 trader를 reload해서 테스트마다
        p = mock.patch("trader.is_retry", return_value=False)
        p.start()
        self.addCleanup(p.stop)


class FakeSB:
    """bot.sb에서 쓰는 요청만 흉내"""

    def __init__(self):
        self.disclosures, self.runs, self.alerts = {}, [], {}

    def __call__(self, method, path, body=None, prefer=None, count=False):
        table, _, q = path.partition("?")
        p = dict(urllib.parse.parse_qsl(q))
        if method == "POST" and table == "disclosures":
            assert "ignore-duplicates" in prefer
            new = [r for r in body if r["rcept_no"] not in self.disclosures]
            self.disclosures.update((r["rcept_no"], r) for r in new)
            return [{"rcept_no": r["rcept_no"]} for r in new]
        if method == "POST" and table == "runs":
            self.runs.append(body)
            return None
        if method == "POST" and table == "alerts":
            self.alerts[body["key"]] = body
            return None
        if table == "disclosures":
            rows = [r for r in self.disclosures.values() if r["rcept_dt"] == p["rcept_dt"][3:]]
            if "category" in p:
                rows = [r for r in rows if r["category"]]
            return len(rows) if count else rows
        if table == "runs":
            prefix = p["started_at"].removeprefix("like.").removesuffix("*")
            return [r for r in reversed(self.runs) if r["started_at"].startswith(prefix)]
        if table == "alerts":
            r = self.alerts.get(p["key"][3:])
            return [r] if r else []
        raise AssertionError(f"예상 못 한 요청 {method} {path}")


class ClassifyTest(unittest.TestCase):
    def test_categories(self):
        self.assertEqual(bot.classify("주요사항보고서(유상증자결정)"), "유상증자")
        self.assertEqual(bot.classify("[기재정정]최대주주변경"), "최대주주변경")
        self.assertEqual(bot.classify("단일판매ㆍ공급계약체결"), "공급계약")
        self.assertEqual(bot.classify("임원ㆍ주요주주특정증권등소유상황보고서"), "임원·주요주주")
        self.assertIsNone(bot.classify("임원ㆍ주요주주특정증권등거래계획보고서"))
        self.assertEqual(bot.classify("주식소각결정"), "주식소각")
        self.assertEqual(bot.classify("주요사항보고서(타법인주식및출자증권양수결정)"), "타법인 취득")
        self.assertIsNone(bot.classify("타법인주식및출자증권처분결정"))
        self.assertIsNone(bot.classify("현금ㆍ현물배당을위한주주명부폐쇄(기준일)결정"))
        self.assertEqual(bot.classify("자기주식취득신탁계약체결결정"), "자사주신탁")
        self.assertIsNone(bot.classify("자기주식취득신탁계약해지결정"))
        self.assertIsNone(bot.classify("주요사항보고서(자기주식취득결정)(자회사의 주요경영사항)"))


class SupabaseUrlTest(unittest.TestCase):
    def test_accepts_url_with_or_without_rest_v1(self):
        for base in ["https://a.supabase.co", "https://a.supabase.co/", "https://a.supabase.co/rest/v1/"]:
            with mock.patch.dict(os.environ, {**ENV, "SUPABASE_URL": base}), \
                 mock.patch("bot.urllib.request.urlopen") as op:
                op.return_value.__enter__.return_value.read.return_value = b"[]"
                bot.sb("GET", "runs?select=ok")
            self.assertEqual(op.call_args.args[0].full_url, "https://a.supabase.co/rest/v1/runs?select=ok")

    def test_encodes_korean_query(self):
        with mock.patch.dict(os.environ, {**ENV, "SUPABASE_URL": "https://a.supabase.co"}), \
             mock.patch("bot.urllib.request.urlopen") as op:
            op.return_value.__enter__.return_value.read.return_value = b"[]"
            bot.sb("GET", "trades?category=eq.자사주취득&name=ilike.%2A삼성%2A&code=in.(Y,K)")
        self.assertEqual(op.call_args.args[0].full_url, "https://a.supabase.co/rest/v1/trades?category=eq.%EC%9E%90%EC%82%AC%EC%A3%BC%EC%B7%A8%EB%93%9D"
                         "&name=ilike.%2A%EC%82%BC%EC%84%B1%2A&code=in.(Y,K)")


@mock.patch.dict(os.environ, ENV)
class HttpRetryTest(unittest.TestCase):
    def test_get_retries_once_and_names_host(self):
        ok = mock.MagicMock()
        ok.__enter__.return_value = io.BytesIO(b'{"status": "000"}')
        slow = urllib.error.URLError("timed out")
        with mock.patch("time.sleep"), mock.patch("urllib.request.urlopen", side_effect=[slow, ok]) as u:
            self.assertEqual(bot.http_json("https://opendart.fss.or.kr/api/list.json?crtfc_key=k"), {"status": "000"})
        self.assertEqual(u.call_count, 2)
        with mock.patch("time.sleep"), mock.patch("urllib.request.urlopen", side_effect=[slow, slow]), \
             self.assertRaisesRegex(RuntimeError, "^opendart.fss.or.kr: ") as cm:
            bot.http_json("https://opendart.fss.or.kr/api/list.json?crtfc_key=k")
        self.assertNotIn("crtfc_key", str(cm.exception))

    def test_post_not_retried(self):
        with mock.patch("time.sleep"), mock.patch("urllib.request.urlopen", side_effect=TimeoutError("x")) as u, \
             self.assertRaisesRegex(RuntimeError, "^api.telegram.org: "):
            bot.http_json("https://api.telegram.org/botT/sendMessage", {"text": "hi"})
        self.assertEqual(u.call_count, 1)  # 알림이 두 번 가면 안 됨


class CollectTest(unittest.TestCase):
    def setUp(self):
        self.sb = FakeSB()
        for patcher in [mock.patch("bot.sb", self.sb), mock.patch.dict(os.environ, ENV)]:  # CI엔 .env가 없음
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_saves_all_listed_once_without_alerts(self):
        with mock.patch("bot.http_json", return_value=FIXTURE), \
             mock.patch("bot.send_telegram") as send:
            self.assertEqual(bot.collect(TODAY), 4)  # 비상장 1건 빠짐
            self.assertEqual(bot.collect(TODAY), 0)  # 두 번째는 다 중복
        send.assert_not_called()  # 공시별 알림 없음
        self.assertEqual(sum(r["category"] is None for r in self.sb.disclosures.values()), 1)
        self.assertEqual([(r["ok"], r["saved"]) for r in self.sb.runs], [(1, 4), (1, 0)])

    def test_default_range_is_yesterday_to_today(self):
        with mock.patch("bot.http_json", return_value=FIXTURE) as h:
            bot.collect(None)
        url = h.call_args.args[0]
        self.assertIn(f"end_de={TODAY}", url)
        self.assertNotIn(f"bgn_de={TODAY}", url)

    def test_failure_records_run_and_alerts_once(self):
        with mock.patch("bot.http_json", side_effect=OSError("timeout")), \
             mock.patch("bot.send_telegram") as send:
            for _ in range(2):
                with self.assertRaises(OSError):
                    bot.collect(TODAY)
        self.assertEqual(send.call_count, 1)  # 1시간 안엔 한 번만
        self.assertIn("OSError: timeout", send.call_args.args[0])
        self.assertEqual([(r["ok"], r["error"]) for r in self.sb.runs], [(0, "OSError: timeout")] * 2)

    def test_same_error_alerts_again_after_interval(self):
        with mock.patch("bot.send_telegram") as send:
            self.assertTrue(bot.alert_error("E", now=1000))
            self.assertFalse(bot.alert_error("E", now=1000 + 3599))
            self.assertTrue(bot.alert_error("E", now=1000 + 3600))
            self.assertTrue(bot.alert_error("다른 에러", now=1000 + 3601))
        self.assertEqual(send.call_count, 3)

    def test_alert_title(self):
        with mock.patch("bot.sb", return_value=[]), mock.patch("bot.send_telegram") as send:
            bot.alert_error("E", now=1000)
            bot.alert_error("F", now=1000, title="실전 매수 실패")
        self.assertEqual([c.args[0] for c in send.call_args_list], ["❌ dart-bot 수집 실패\nE", "❌ 실전 매수 실패\nF"])

    def test_alert_still_sent_when_supabase_down(self):
        with mock.patch("bot.sb", side_effect=RuntimeError("Supabase 503")), \
             mock.patch("bot.send_telegram") as send:
            self.assertTrue(bot.alert_error("E", now=1000))
        send.assert_called_once()

    def test_pagination(self):
        p1 = {**FIXTURE, "total_page": 2}
        p2 = {**FIXTURE, "page_no": 2, "list": []}
        with mock.patch("bot.http_json", side_effect=[p1, p2]) as h:
            items = bot.fetch_disclosures("k", TODAY, TODAY)
        self.assertEqual(h.call_count, 2)
        self.assertEqual(len(items), 5)

    def test_no_data_day(self):
        with mock.patch("bot.http_json", return_value={"status": "013", "message": "조회된 데이타가 없습니다."}):
            self.assertEqual(bot.collect(TODAY), 0)

    def test_summary_day_survives_cron_delay(self):
        self.assertEqual(bot.summary_day(datetime(2026, 11, 18, 19, 5)), "20261118")
        self.assertEqual(bot.summary_day(datetime(2026, 11, 19, 3, 47)), "20261118")  # 밀린 실행

    def test_summary_ok(self):
        with mock.patch("bot.http_json", return_value=FIXTURE):
            bot.collect(TODAY)
        with mock.patch("bot.send_telegram") as send:
            text = bot.summary(TODAY)
        send.assert_called_once()
        self.assertTrue(text.startswith("✅"))
        self.assertIn("공시 4건 저장", text)
        self.assertIn("유상증자 1", text)
        self.assertIn("실행 1회 중 성공 1회", text)

    def test_summary_warns_on_failure_or_no_runs(self):
        with mock.patch("bot.send_telegram"):
            self.assertIn("⚠️", bot.summary(TODAY))  # 실행 기록 없음
            with mock.patch("bot.http_json", side_effect=OSError("x")), self.assertRaises(OSError):
                bot.collect(TODAY)
            text = bot.summary(TODAY)
        self.assertIn("실행 1회 중 성공 0회", text)
        self.assertIn("마지막 에러: OSError: x", text)


@mock.patch.dict(os.environ, ENV)
class BackfillTest(unittest.TestCase):
    def setUp(self):
        self.sb = FakeSB()
        patcher = mock.patch("bot.sb", self.sb)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.done = Path(tempfile.mkdtemp()) / "done.txt"

    @staticmethod
    def by_cls(url):
        cls = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["corp_cls"][0]
        return {**FIXTURE, "list": [i for i in FIXTURE["list"] if i["corp_cls"] == cls]}

    def test_saves_only_classified_and_resumes(self):
        with mock.patch("bot.http_json", side_effect=self.by_cls) as h:
            self.assertEqual(backfill.backfill("20261112", "20261113", self.done), 3)
            self.assertEqual(h.call_count, 4)  # 2일 x 유가/코스닥
            backfill.backfill("20261112", "20261113", self.done)
            self.assertEqual(h.call_count, 4)  # 끝난 날은 다시 안 부름
        self.assertTrue(all(r["category"] for r in self.sb.disclosures.values()))
        self.assertEqual(self.done.read_text().split(), ["20261112", "20261113"])

    def test_stops_on_daily_limit_without_marking_day(self):
        limit = {"status": "020", "message": "요청 제한을 초과하였습니다."}
        with mock.patch("bot.http_json", side_effect=[self.by_cls("?corp_cls=Y"), self.by_cls("?corp_cls=K"), limit]):
            backfill.backfill("20261112", "20261113", self.done)
        self.assertEqual(self.done.read_text().split(), ["20261112"])


class PriceTest(unittest.TestCase):
    def test_parse_chart(self):
        xml = """<chartdata symbol="005930" name="삼성전자">
	<item data="20261112|208500|214000|206000|206500|19721557" />
	<item data="20261113|214000|216000|205000|209000|12829515" />
</chartdata>"""
        self.assertEqual(prices.parse_chart(xml), [
            ["20261112", "208500", "214000", "206000", "206500", "19721557"],
            ["20261113", "214000", "216000", "205000", "209000", "12829515"],
        ])
        self.assertEqual(prices.parse_chart("<chartdata></chartdata>"), [])

    def test_empty_chart_keeps_old_file(self):
        d = Path(tempfile.mkdtemp())
        (d / "X.csv").write_text("old")
        with mock.patch("prices.PRICE_DIR", d), mock.patch("prices.INDEXES", ["X"]), \
             mock.patch("prices.stock_codes", return_value=[]), mock.patch("prices.fresh", return_value=False), \
             mock.patch("prices.fetch_chart", return_value=[]), mock.patch("bot.check_env"):
            prices.main()
        self.assertEqual((d / "X.csv").read_text(), "old")


class AnalyzeTest(unittest.TestCase):
    STOCK = [("20261102", 100, 100), ("20261103", 100, 110), ("20261104", 110, 99),
             ("20261105", 99, 120), ("20261106", 120, 121), ("20261109", 121, 130)]
    INDEX = {d: (1000, 1010) for d, _, _ in STOCK}

    def test_abnormal_return_from_next_day_open(self):
        e = {"rcept_dt": "20261102", "category": "유상증자"}
        ret, reason = analyze.event_returns(e, self.STOCK, self.INDEX)
        self.assertIsNone(reason)
        # 기준가 = 11/03 시가 100, 지수는 1000 → 그날 종가 1010
        self.assertAlmostEqual(ret[1], 0.10 - 0.01)
        self.assertAlmostEqual(ret[3], 0.20 - 0.01)
        self.assertAlmostEqual(ret[5], 0.30 - 0.01)

    def test_insider_split_by_net_change(self):
        ev = lambda c, d: {"category": "임원·주요주주", "corp_code": c, "rcept_dt": d}
        detail = {"A": [["20261102", 100], ["20261102", -30]], "B": [["20261102", -5]], "C": [["20261103", 9]]}
        with mock.patch("analyze.cached", return_value=detail):
            out = analyze.split_insider([ev("A", "20261102"), ev("B", "20261102"), ev("C", "20261102"),
                                         {"category": "감자", "corp_code": "A", "rcept_dt": "20261102"}])
        self.assertEqual([e["category"] for e in out], ["임원 매수", "임원 매도", "감자"])

    def test_long_gap_is_trading_halt(self):
        stock = [("20261102", 100, 100)] + [(f"202611{d}", 100, 100) for d in range(20, 26)]
        ret, reason = analyze.event_returns({"rcept_dt": "20261102", "category": "감자"}, stock,
                                            {d: (1, 1) for d, _, _ in stock})
        self.assertEqual(reason, "거래정지")

    def test_zero_volume_days_are_dropped(self):
        csv_text = "date,open,high,low,close,volume\n20261102,100,1,1,100,5\n20261103,100,1,1,100,0\n"
        d = Path(tempfile.mkdtemp())
        (d / "X.csv").write_text(csv_text)
        with mock.patch("prices.PRICE_DIR", d):
            self.assertEqual(analyze.load_prices("X"), [("20261102", 100.0, 100.0)])


class TraderTest(BuyTestCase):
    DAYS = ["20261113", "20261116", "20261117"]  # 금, 월, 화 → 오늘은 수 20261118

    def row(self, no, dt, code, nm="주요사항보고서(자기주식취득결정)"):
        return {"rcept_no": no, "rcept_dt": dt, "stock_code": code, "report_nm": nm}

    def test_pick_only_previous_trading_day(self):
        rows = [self.row("1", "20261116", "A"),          # 월요일 공시 → 화요일에 샀어야 함
                self.row("2", "20261117", "B"),          # 화요일 공시 → 오늘 매수
                self.row("3", "20261117", "C", "[기재정정]주요사항보고서(자기주식취득결정)"),
                self.row("4", "20261117", "D"),          # 이미 보유
                self.row("5", "20261117", "E"),          # 이미 처리
                self.row("6", "20261117", "B")]          # 같은 종목 두 번
        got = trader.pick_signals(rows, self.DAYS, done={"5"}, held={"D"})
        self.assertEqual([r["rcept_no"] for r in got], ["2"])

    def test_sell_on_third_trading_day(self):
        self.assertFalse(trader.due_to_sell("20261117", self.DAYS))  # 화 매수, 오늘 수 = 2일째
        self.assertTrue(trader.due_to_sell("20261116", self.DAYS))   # 월 매수, 오늘 수 = 3일째
        self.assertTrue(trader.due_to_sell("20261113", self.DAYS))   # 놓쳤으면 바로 팜

    def test_buyback_qty_matches_same_day(self):
        detail = {"20231117000309": "654,665", "20260226004558": "-"}
        self.assertEqual(trader.buyback_qty(detail, "20231117000309"), 654665)
        self.assertEqual(trader.buyback_qty(detail, "20231117000243"), 654665)  # 같은 날 다시 낸 공시
        self.assertIsNone(trader.buyback_qty(detail, "20260226004558"))        # 수량 "-"
        self.assertIsNone(trader.buyback_qty(detail, "20250101000001"))

    def test_buy_skips_small_and_buys_bigger_first(self):
        rows = [{"rcept_no": n, "rcept_dt": "20261117", "corp_code": n, "stock_code": n, "corp_name": n,
                 "report_nm": "주요사항보고서(자기주식취득결정)", "category": "자사주취득"} for n in ["small", "mid", "big"]]
        size = {"small": "500", "mid": "2000", "big": "5000"}  # 상장주식 10만주 → 0.5%, 2%, 5%
        sb_calls = []

        def sb(method, path, body=None, *a, **k):
            sb_calls.append((method, path, body))
            return rows if path.startswith("disclosures") else []

        with mock.patch.object(trader, "MAX_HOLD", 1), mock.patch("trader.check_env"), \
             mock.patch("trader.trading_days", return_value=self.DAYS), mock.patch("bot.sb", sb), \
             mock.patch("trader.dart_buyback", side_effect=lambda c, b, e: {c: size[c]}), \
             mock.patch("trader.quote", return_value=(10000, 100000)), mock.patch("trader.max_buy_qty", return_value=(10**9, 10**9)), mock.patch("trader.holdings", return_value={}), \
             mock.patch("trader.order", return_value="1") as order, mock.patch("bot.send_telegram") as send, \
             mock.patch("trader.save_cash"):
            trader.buy("20261118")
        order.assert_called_once_with("buy", "big", 100, "00", 11000)  # 자리 1개 → 제일 큰 것
        text = send.call_args.args[0]
        self.assertIn("건너뜀 small: 매입 비율 0.50%", text)
        self.assertIn("매수 big(big) 100주, 매입 비율 5.00%", text)

    def test_tender_offer_skipped(self):
        rows = [{"rcept_no": "r1", "rcept_dt": "20261117", "corp_code": "c", "stock_code": "M", "corp_name": "메타",
                 "report_nm": "주요사항보고서(자기주식취득결정)", "category": "자사주취득"}]
        dart = [{"rcept_no": "r1", "aq_mth": "공개매수", "aqpln_stk_ostk": "3,200,000"}]

        def sb(method, path, body=None, *a, **k):
            return rows if path.startswith("disclosures") else []

        with mock.patch("trader.check_env"), mock.patch("trader.trading_days", return_value=self.DAYS), \
             mock.patch("bot.sb", sb), mock.patch("trader.dart_list", return_value=dart), \
             mock.patch("trader.quote", return_value=(10000, 100000)), mock.patch("trader.holdings", return_value={}), \
             mock.patch("trader.order") as order, mock.patch("bot.send_telegram") as send, mock.patch("trader.save_cash"):
            trader.buy("20261118")
        order.assert_not_called()
        self.assertIn("건너뜀 메타: 공개매수", send.call_args.args[0])

    def test_trust_ratio_by_market_cap(self):
        rows = [{"rcept_no": n, "rcept_dt": "20261117", "corp_code": n, "stock_code": n, "corp_name": n,
                 "report_nm": "주요사항보고서(자기주식취득신탁계약체결결정)", "category": "자사주신탁"} for n in ["s", "b"]]
        amount = {"s": "15,000,000", "b": "30,000,000"}  # 시총 10억 → 1.5%, 3%

        def sb(method, path, body=None, *a, **k):
            return rows if path.startswith("disclosures") else []

        with mock.patch("trader.check_env"), mock.patch("trader.trading_days", return_value=self.DAYS), \
             mock.patch("bot.sb", sb), mock.patch("trader.dart_trust", side_effect=lambda c, b, e: {c: amount[c]}), \
             mock.patch("trader.dart_buyback") as buyback, \
             mock.patch("trader.quote", return_value=(10000, 100000)), mock.patch("trader.max_buy_qty", return_value=(10**9, 10**9)), \
             mock.patch("trader.holdings", return_value={}), mock.patch("trader.order", return_value="1") as order, \
             mock.patch("bot.send_telegram") as send, mock.patch("trader.fill_buy_prices"), mock.patch("trader.save_cash"):
            trader.buy("20261118")
        buyback.assert_not_called()
        order.assert_called_once_with("buy", "b", 100, "00", 11000)
        text = send.call_args.args[0]
        self.assertIn("건너뜀 s: 신탁 매입 비율 1.50% (2% 미만)", text)
        self.assertIn("매수 b(b) 100주, 신탁 매입 비율 3.00%", text)

    def test_trust_sold_on_fifth_day(self):
        trade = {"rcept_no": "t1", "stock_code": "T", "corp_name": "티", "buy_date": "20261113"}
        disc = {"rcept_no": "t1", "corp_code": "c", "category": "자사주신탁", "report_nm": "자기주식취득신탁계약체결결정"}
        # days는 오늘 전 거래일까지. 금 매수 → 오늘 수 18일 = 4일째, 목 19일 = 5일째
        for days, sold in [(["20261113", "20261116", "20261117"], False),
                           (["20261113", "20261116", "20261117", "20261118"], True)]:
            with mock.patch("trader.check_env"), mock.patch("trader.trading_days", return_value=days), \
                 mock.patch("bot.sb", lambda m, p, *a, **k: [disc] if p.startswith("disclosures") else ([trade] if m == "GET" else None)), \
                 mock.patch("trader.holdings", return_value={"T": 10}), mock.patch("trader.order", return_value="9") as order, \
                 mock.patch("bot.send_telegram"):
                trader.sell("x")
            self.assertEqual(order.called, sold)

    def test_sell_leftover_from_partial_fill(self):
        sold = [{"stock_code": "L", "corp_name": "남음"}, {"stock_code": "Z", "corp_name": "다팜"},
                {"stock_code": "O", "corp_name": "보유중"}]
        open_ = [{"stock_code": "O"}]
        held = {"L": 121, "O": 5, "M": 7}  # M은 봇이 판 적 없는 종목
        with mock.patch("bot.sb", return_value=sold) as sb, mock.patch("trader.order", return_value="9") as order:
            lines = trader.sell_leftovers(open_, held, self.DAYS)
        self.assertIn("sell_date=gte.20261113", sb.call_args.args[1])
        order.assert_called_once_with("sell", "L", 121)
        self.assertEqual(lines, ["남은 주식 매도 남음(L) 121주 (지난 매도 덜 체결)"])

    def test_sell_day_skips_weekend(self):
        t = {"rcept_no": "20261209000001", "buy_date": "20261210"}  # 목요일 매수
        self.assertEqual(trader.sell_day(t, "자사주취득"), date(2026, 12, 14))  # 3거래일째 = 월
        self.assertEqual(trader.sell_day(t, trader.TRUST), date(2026, 12, 16))  # 5거래일째 = 수
        self.assertEqual(trader.sell_day({**t, "rcept_no": "20261210000001"}, "자사주취득"), date(2026, 12, 15))  # 시간외 +1

    def test_mock_skips_evening(self):
        with mock.patch.dict(trader.CONF, evening=False), mock.patch("trader.check_env"), \
             mock.patch("bot.sb") as sb, mock.patch("trader.order") as order:
            trader.buy("20261118", evening=True)
        sb.assert_not_called()
        order.assert_not_called()

    def test_retry_run_does_not_repeat_skips(self):
        rows = [{"rcept_no": "s", "rcept_dt": "20261117", "corp_code": "s", "stock_code": "s", "corp_name": "s",
                 "report_nm": "주요사항보고서(자기주식취득결정)", "category": "자사주취득"}]
        for retry, sent in [(False, True), (True, False)]:
            with mock.patch("trader.is_retry", return_value=retry), mock.patch("trader.check_env"), \
                 mock.patch("trader.trading_days", return_value=self.DAYS), \
                 mock.patch("bot.sb", lambda m, p, *a, **k: rows if p.startswith("disclosures") else []), \
                 mock.patch("trader.dart_buyback", return_value={"s": "500"}), mock.patch("trader.quote", return_value=(10000, 100000)), \
                 mock.patch("trader.holdings", return_value={}), mock.patch("bot.send_telegram") as send, \
                 mock.patch("trader.fill_buy_prices"), mock.patch("trader.save_cash"):
                trader.buy("20261118")
            self.assertEqual(send.called, sent)

    def test_settle_returns(self):
        trades = [{"rcept_no": "1", "corp_name": "가"}, {"rcept_no": "2", "corp_name": "나"}]
        filled = {"1": ((10, 10000.0), (10, 10500.0)), "2": ((10, 10000.0), None)}  # 나는 매도 아직 체결 안 됨
        closed = [{"buy_price": 100.0, "sell_price": 90.0, "sell_qty": 10}]  # 예전 거래 -10%, -100원
        updates, lines = trader.settle_lines(trades, filled, closed)
        self.assertEqual(updates, [("1", {"buy_price": 10000.0, "sell_price": 10500.0, "sell_qty": 10})])
        self.assertEqual(lines[0], "가 10주 +5.00% (+5,000원)")
        self.assertIn("확인 안 됨 나", lines[1])
        self.assertEqual(lines[2], "누적 2종목 평균 -2.50%, +4,900원 (수수료·세금 전)")

    def test_fill_buy_prices(self):
        trades = [{"rcept_no": "0", "stock_code": "X", "corp_name": "엑스", "buy_date": "20261119"},  # 조회 실패
                  {"rcept_no": "1", "stock_code": "A", "corp_name": "에이", "buy_date": "20261120"},
                  {"rcept_no": "2", "stock_code": "B", "corp_name": "비", "buy_date": "20261123"}]  # 아직 체결 안 됨

        def fill(c, s, d):
            if c == "X":
                raise RuntimeError("KIS 500")
            return (10, 9870.0) if c == "A" else None

        with mock.patch("bot.sb", return_value=trades) as sb, mock.patch("trader.fill", side_effect=fill), \
             mock.patch("bot.alert_error") as alert:
            trader.fill_buy_prices()
        self.assertIn("sell_date=is.null", sb.call_args_list[0].args[1])  # buy_price 있어도 보유 중이면 다시 채움
        sb.assert_called_with("PATCH", "trades?mode=eq.mock&rcept_no=eq.1", {"qty": 10, "buy_price": 9870.0})
        self.assertEqual(sb.call_count, 2)  # GET 1번 + PATCH 1번
        self.assertIn("엑스", alert.call_args.args[0])

    def test_settle_skips_failed_lookup(self):
        trades = [{"rcept_no": "1", "corp_name": "가", "stock_code": "A", "buy_date": "20261118", "sell_date": "20261120",
                   "buy_odno": "11", "sell_odno": "21"},
                  {"rcept_no": "2", "corp_name": "나", "stock_code": "B", "buy_date": "20261118", "sell_date": "20261120",
                   "buy_odno": "12", "sell_odno": "22"}]

        def sb(method, path, body=None, *a, **k):
            return trades if "sell_odno=not.is.null" in path else []

        def fill(c, side, d):
            if c == "B":
                raise RuntimeError("KIS 500")
            return (10, 10000.0) if side == "buy" else (10, 10500.0)

        with mock.patch("trader.check_env"), mock.patch("bot.sb", side_effect=sb) as sbm, \
             mock.patch("trader.fill", side_effect=fill), mock.patch("trader.fill_buy_prices"), \
             mock.patch("trader.save_cash") as save, mock.patch("trader.reconcile"), mock.patch("bot.send_telegram") as send:
            trader.settle("20261120")
        sbm.assert_any_call("PATCH", "trades?mode=eq.mock&rcept_no=eq.1", {"buy_price": 10000.0, "sell_price": 10500.0, "sell_qty": 10})
        text = send.call_args.args[0]
        self.assertIn("실패 나: KIS 500", text)
        self.assertIn("가 10주 +5.00%", text)
        save.assert_called_once()

    def test_fill_uses_summary(self):
        res = {"output1": [], "output2": {"tot_ccld_qty": "312", "tot_ccld_amt": "1001520"}}
        with mock.patch("trader.kis", return_value=res) as kis, mock.patch("trader.account", return_value={}):
            self.assertEqual(trader.fill("223250", "buy", "20261120"), (312, 3210.0))
        self.assertEqual(kis.call_args.args[3]["SLL_BUY_DVSN_CD"], "02")
        with mock.patch("trader.kis", return_value={"output2": {"tot_ccld_qty": "0", "tot_ccld_amt": "0"}}), \
             mock.patch("trader.account", return_value={}):
            self.assertIsNone(trader.fill("223250", "sell", "20261120"))

    def test_save_cash(self):
        res = {"output1": [], "output2": [{"prvs_rcdl_excc_amt": "8007200", "tot_evlu_amt": "9992960"}]}
        with mock.patch("trader.balance", return_value=res), mock.patch("bot.sb") as sb:
            trader.save_cash()
        body = sb.call_args.args[2]
        self.assertEqual((body["id"], body["cash"], body["total"]), (1, 8007200, 9992960))


class FetchNowTest(unittest.TestCase):
    def test_parses_comma_price(self):
        body = io.BytesIO(json.dumps({"datas": [{"itemCode": "005930", "closePrice": "175,700"},
                                                {"itemCode": "002450", "closePrice": "991"}]}).encode())
        with mock.patch("urllib.request.urlopen", return_value=body) as urlopen:
            self.assertEqual(prices.fetch_now(("005930", "002450")), {"005930": 175700, "002450": 991})
        self.assertTrue(urlopen.call_args.args[0].full_url.endswith("/005930,002450"))


if __name__ == "__main__":
    unittest.main()


class BacktestTest(unittest.TestCase):
    def test_simulate_follows_bot_rules(self):
        days = ["d1", "d2", "d3", "d4"]
        prices = {"A": {d: (1000, 1100, 1000) for d in days},
                  "B": {"d1": (500, 500, 500), "d2": (500, 500, 500), "d4": (500, 600, 500)}}  # B는 d3 거래정지
        signals = {"d1": [(0.02, "A", "a"), (0.005, "C", "c"), (0.03, "B", "b")]}  # C는 1% 미만
        equity, trades = backtest.simulate(signals, days, prices, fee=0, tax=0)
        self.assertEqual([(t["code"], t["sell_date"]) for t in trades], [("A", "d3"), ("B", "d4")])
        self.assertEqual(trades[0]["qty"], 1000)  # 100만원 / 전날 종가 1000
        self.assertAlmostEqual(trades[0]["ret"], 0.1)
        self.assertEqual(equity[-1][1], backtest.START_CASH + 1000 * 100 + 2000 * 100)


class VsActualTest(unittest.TestCase):
    def test_gap_against_open_close(self):
        t = {"rcept_no": "20261130000001", "stock_code": "A", "buy_date": "20261201", "sell_date": "20261203",
             "buy_price": 1010, "sell_price": 1090}
        evening = {**t, "rcept_no": "20261201000001"}  # 공시 당일 시간외 매수
        ohlc = {"A": {"20261201": (1000, 0), "20261203": (0, 1100)}}
        [(row, buy, sell, ret)] = backtest.vs_actual([t, evening, {**t, "stock_code": "B"}], ohlc)
        self.assertAlmostEqual(buy, 1000 / 1010 - 1)   # 시가보다 비싸게 삼 → -
        self.assertAlmostEqual(sell, 1090 / 1100 - 1)  # 종가보다 싸게 팜 → -
        self.assertAlmostEqual(ret, 1090 / 1010 - 1100 / 1000)


class TraderLedgerTest(BuyTestCase):
    """주문 전에 장부부터 쓰고, 끝나면 장부와 계좌를 맞춰봄"""
    ROW = {"rcept_no": "r1", "rcept_dt": "20261117", "corp_code": "c", "stock_code": "A", "corp_name": "에이",
           "report_nm": "주요사항보고서(자기주식취득결정)", "category": "자사주취득"}

    def run_buy(self, order, in_account=(), cap=10**9, cash=10**9):
        calls = []

        def sb(method, path, body=None, *a, **k):
            calls.append((method, path.split("?")[0]))
            return [self.ROW] if path.startswith("disclosures") else []

        with mock.patch("trader.check_env"), mock.patch("trader.trading_days", return_value=TraderTest.DAYS), \
             mock.patch("bot.sb", sb), mock.patch("trader.dart_buyback", return_value={"r1": "5000"}), \
             mock.patch("trader.quote", return_value=(10000, 100000)), \
             mock.patch("trader.max_buy_qty", return_value=(cap, cash)) as m, mock.patch("trader.holdings", return_value={c: 1 for c in in_account}), \
             mock.patch("trader.order", side_effect=order) as o, mock.patch("bot.send_telegram") as send, \
             mock.patch("trader.fill_buy_prices"), mock.patch("trader.save_cash"):
            trader.buy("20261118")
        self.max_buy_calls = m.call_args_list
        return calls, o, send.call_args.args[0]

    def test_ledger_written_before_order(self):
        calls, _, _ = self.run_buy(lambda *a: "77")
        self.assertEqual([c for c in calls if c[1] == "trades" and c[0] != "GET"], [("POST", "trades"), ("PATCH", "trades")])

    def test_evening_buys_today_at_overtime_limit(self):
        row = {**self.ROW, "rcept_dt": "20261118"}  # 오늘 공시
        orders = []

        def sb(method, path, body=None, *a, **k):
            return [row] if path.startswith("disclosures") else []

        with mock.patch.dict(trader.CONF, evening=True), mock.patch("trader.check_env"), mock.patch("trader.trading_days", return_value=TraderTest.DAYS), \
             mock.patch("bot.sb", sb), mock.patch("trader.dart_buyback", return_value={"r1": "5000"}), \
             mock.patch("trader.quote", return_value=(10000, 100000)), mock.patch("trader.evening_limit", return_value=11000), \
             mock.patch("trader.max_buy_qty", return_value=(10**9, 10**9)) as cap, mock.patch("trader.holdings", return_value={}), \
             mock.patch("trader.order", side_effect=lambda *a: orders.append(a) or "1"), mock.patch("bot.send_telegram") as send, \
             mock.patch("trader.fill_buy_prices"), mock.patch("trader.save_cash"):
            trader.buy("20261118", evening=True)
        self.assertEqual(orders, [("buy", "A", 90, "07", 11000)])  # 100만원 / 상한 11,000원
        cap.assert_called_once_with("A", 11000)
        self.assertIn("시간외 매수", send.call_args.args[0])

    def test_intraday_buys_today_at_morning_limit(self):
        row = {**self.ROW, "rcept_dt": "20261118", "saved_at": "2026-11-18T10:20:30"}  # 오늘 장중 공시
        orders, queries = [], []

        def sb(method, path, body=None, *a, **k):
            queries.append(path)
            return [row] if path.startswith("disclosures") else []

        with mock.patch("trader.check_env"), mock.patch("trader.trading_days", return_value=TraderTest.DAYS), \
             mock.patch("trader.intraday_since", return_value="2026-11-18T10:20:00"), \
             mock.patch("prices.fetch_chart", return_value=[["20261118", "1", "1", "1", "1", "1"]]), \
             mock.patch("bot.sb", sb), mock.patch("trader.dart_buyback", return_value={"r1": "5000"}), \
             mock.patch("trader.quote", return_value=(10000, 100000)), \
             mock.patch("trader.max_buy_qty", return_value=(10**9, 10**9)), mock.patch("trader.holdings", return_value={}), \
             mock.patch("trader.order", side_effect=lambda *a: orders.append(a) or "1"), mock.patch("bot.send_telegram") as send, \
             mock.patch("trader.fill_buy_prices"), mock.patch("trader.save_cash"):
            trader.buy("20261118", intraday=True)
        self.assertEqual(orders, [("buy", "A", 100, "00", 11000)])  # 아침과 같은 +10% 지정가
        self.assertIn("rcept_dt=eq.20261118&saved_at=gte.2026-11-18T10:20:00", queries[0])  # 방금 수집된 오늘 공시만
        self.assertIn("장중 매수", send.call_args.args[0])
        # 장중에 산 건 아침 매수와 같은 날 팖 (공시 당일 매수 → 하루 더)
        self.assertTrue(trader.is_evening({"rcept_no": "20261118000001", "buy_date": "20261118"}))

    def test_intraday_retries_missing_detail_quietly(self):
        # 10:10에 수집됐지만 DART 상세가 늦게 떠서 못 산 공시 → 10:31 실행이 조용히 다시 봄
        row = {**self.ROW, "rcept_dt": "20261118", "saved_at": "2026-11-18T10:10:00"}
        queries = []

        def sb(method, path, body=None, *a, **k):
            queries.append(path)
            return [row] if path.startswith("disclosures") else []

        class Now(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 11, 18, 10, 31)

        def run(detail):
            with mock.patch("trader.datetime", Now), mock.patch("trader.check_env"), \
                 mock.patch("trader.trading_days", return_value=TraderTest.DAYS), \
                 mock.patch("trader.intraday_since", return_value="2026-11-18T10:30:00"), \
                 mock.patch("prices.fetch_chart", return_value=[["20261118", "1", "1", "1", "1", "1"]]), \
                 mock.patch("bot.sb", sb), mock.patch("trader.dart_buyback", return_value=detail), \
                 mock.patch("trader.quote", return_value=(10000, 100000)), \
                 mock.patch("trader.max_buy_qty", return_value=(10**9, 10**9)), mock.patch("trader.holdings", return_value={}), \
                 mock.patch("trader.order", return_value="1") as order, mock.patch("bot.send_telegram") as send, \
                 mock.patch("trader.fill_buy_prices"), mock.patch("trader.save_cash"):
                trader.buy("20261118", intraday=True)
            return order, send

        order, send = run({})  # 아직 상세 없음
        self.assertIn("saved_at=gte.2026-11-18T10:01:00", queries[0])  # 30분 전 공시까지
        order.assert_not_called(), send.assert_not_called()  # 건너뜀 알림 반복 안 함
        order, send = run({"r1": "5000"})  # 상세 뜸 → 삼
        order.assert_called_once()
        self.assertIn("매수", send.call_args.args[0])

    def test_intraday_quiet_without_new_disclosure(self):
        with mock.patch("trader.check_env"), mock.patch("trader.intraday_since", return_value=None), \
             mock.patch("bot.sb") as sb, mock.patch("trader.trading_days") as days, mock.patch("trader.kis") as kis:
            trader.buy("20261118", intraday=True)  # 장 밖
        sb.assert_not_called(), days.assert_not_called(), kis.assert_not_called()
        with mock.patch("trader.check_env"), mock.patch("trader.intraday_since", return_value="x"), \
             mock.patch("bot.sb", return_value=[]), mock.patch("trader.trading_days") as days, mock.patch("trader.kis") as kis:
            trader.buy("20261118", intraday=True)  # 새 공시 없음
        days.assert_not_called(), kis.assert_not_called()

    def test_intraday_since(self):
        self.assertIsNone(trader.intraday_since(datetime(2026, 11, 18, 8, 50)))
        self.assertIsNone(trader.intraday_since(datetime(2026, 11, 18, 15, 20)))
        self.assertEqual(trader.intraday_since(datetime(2026, 11, 18, 9, 1)), "2026-11-18T00:00")  # 장 전 공시까지
        with mock.patch("bot.sb", return_value=[{"started_at": "2026-11-18T10:20:03"}]):
            self.assertEqual(trader.intraday_since(datetime(2026, 11, 18, 10, 21)), "2026-11-18T10:20:03")

    def test_evening_limit_rounds_down_to_tick(self):
        for close, upper, want in [(182200, 243000, 200000),  # 200,420 → 500원 단위
                                   (19500, 25000, 21450),     # 21,450 → 50원 단위
                                   (10000, 10500, 10500)]:    # 그날 상한가가 더 낮음
            res = [{"output": [{"stck_bsop_date": "20261118", "stck_clpr": str(close)}]}, {"output": {"stck_mxpr": str(upper)}}]
            with mock.patch("trader.kis", side_effect=res):
                self.assertEqual(trader.evening_limit("A", "20261118"), want)
        with mock.patch("trader.kis", return_value={"output": [{"stck_bsop_date": "20261117", "stck_clpr": "1"}]}):
            self.assertEqual(trader.evening_limit("A", "20261118"), 0)  # 오늘 시세 없음 (휴장)

    def test_unfilled_evening_order_rebought_next_morning(self):
        trades = [{"rcept_no": "20261117000001", "stock_code": "A", "corp_name": "에이", "buy_date": "20261117"},
                  {"rcept_no": "20261117000002", "stock_code": "B", "corp_name": "비", "buy_date": "20261117"},
                  {"rcept_no": "20261116000003", "stock_code": "C", "corp_name": "씨", "buy_date": "20261117"}]  # 아침 매수
        deleted = []

        def sb(method, path, body=None, *a, **k):
            if method == "DELETE":
                deleted.append(path)
            return trades if method == "GET" else None

        with mock.patch("bot.sb", sb), mock.patch("trader.fill", side_effect=lambda c, *a: (5, 100.0) if c == "B" else None):
            lines = trader.drop_unfilled("20261117")
        self.assertEqual(deleted, ["trades?mode=eq.mock&rcept_no=eq.20261117000001"])
        self.assertEqual(lines, ["다음 아침에 삼 에이: 공시 당일 미체결"])

        deleted.clear()  # 같은 장부, 15:40 정산: 공시 당일 매수·아침 매수 전부 대상
        with mock.patch("bot.sb", sb), mock.patch("trader.fill", return_value=None):
            lines = trader.drop_unfilled("20261117", only_same_day=False)
        self.assertEqual(len(deleted), 3)
        self.assertEqual(lines[2], "취소 씨: 오늘 미체결")

    def test_evening_trade_sold_same_day_as_morning_trade(self):
        days = ["20261116", "20261117", "20261118"]  # 오늘 19일
        self.assertTrue(trader.is_evening({"rcept_no": "20261116000001", "buy_date": "20261116"}))
        self.assertFalse(trader.due_to_sell("20261117", days, trader.HOLD_DAYS + 1))  # 17일 저녁 매수 → 20일 매도
        self.assertTrue(trader.due_to_sell("20261116", days, trader.HOLD_DAYS + 1))   # 16일 저녁 = 17일 아침 매수 → 19일 매도
        self.assertTrue(trader.due_to_sell("20261117", days))

    def test_rejected_order_removed_from_ledger(self):
        def order(*a):
            raise trader.Rejected("KIS VTTC0012U 40580000: 장운영일자가 아닙니다")
        calls, _, text = self.run_buy(order)
        self.assertIn(("DELETE", "trades"), calls)  # 지워야 다음 거래일에 다시 삼
        self.assertIn("실패 에이", text)

    def test_unknown_order_stays_in_ledger(self):
        def order(*a):
            raise TimeoutError("timed out")
        calls, _, text = self.run_buy(order)
        self.assertNotIn(("DELETE", "trades"), calls)  # 남겨야 09:05에 또 안 삼
        self.assertIn("확인 필요 에이: 주문 결과 모름", text)

    def test_rate_limit_retries_get_only(self):
        busy = RuntimeError('KIS 500 /x: {"rt_cd":"1","msg_cd":"EGW00215"}')
        env = {"KIS_APP_KEY": "k", "KIS_APP_SECRET": "s"}
        with mock.patch.dict(os.environ, env), mock.patch("trader.token", return_value="t"), \
             mock.patch("time.sleep"), mock.patch("trader._http", side_effect=[busy, {"rt_cd": "0"}]) as h:
            trader.kis("GET", "/x", "T")
        self.assertEqual(h.call_count, 2)
        with mock.patch.dict(os.environ, env), mock.patch("trader.token", return_value="t"), \
             mock.patch("time.sleep"), mock.patch("trader._http", side_effect=[busy]) as h:
            self.assertRaises(RuntimeError, trader.kis, "POST", "/x", "T")  # 주문은 다시 안 냄
        self.assertEqual(h.call_count, 1)

    def test_skip_when_already_in_account(self):
        calls, order, text = self.run_buy(lambda *a: "77", in_account=["A"])
        order.assert_not_called()
        self.assertIn("건너뜀 에이: 장부에 없는데 계좌에 있음", text)

    def test_buy_with_limit_ten_percent_up(self):
        _, order, _ = self.run_buy(lambda *a: "77", cap=6)
        self.assertEqual(self.max_buy_calls[-1].args, ("A", 11000))   # 시세 1만원 +10%로 계산
        order.assert_called_once_with("buy", "A", 6, "00", 11000)

    def test_buy_capped_by_cash(self):
        _, order, text = self.run_buy(lambda *a: "77", cap=7)  # 100만원 ÷ 1만원 = 100주인데 현금으로는 7주까지
        order.assert_called_once_with("buy", "A", 7, "00", 11000)
        self.assertIn("7주, 매입 비율 5.00% ⚠️ 현금 부족, 100주 중", text)
        _, order, text = self.run_buy(lambda *a: "77", cap=0)
        order.assert_not_called()
        self.assertIn("건너뜀 에이: 현금 부족 (100주 사려 했음)", text)

    def test_reconcile(self):
        book = [{"stock_code": "A", "corp_name": "에이", "qty": 10}, {"stock_code": "B", "corp_name": "비", "qty": 5}]
        with mock.patch("trader.check_env"), mock.patch("bot.sb", return_value=book), mock.patch("bot.send_telegram") as send, \
             mock.patch("trader.holdings", return_value={"A": 10, "B": 3, "C": 7}):
            trader.reconcile()
        text = send.call_args.args[0]
        self.assertNotIn("에이", text)
        self.assertIn("비(B) 장부 5주 · 계좌 3주", text)
        self.assertIn("C(C) 장부 0주 · 계좌 7주", text)
        with mock.patch("trader.check_env"), mock.patch("bot.sb", return_value=book[:1]), mock.patch("bot.send_telegram") as send, \
             mock.patch("trader.holdings", return_value={"A": 10}):
            trader.reconcile()
        send.assert_not_called()  # 맞으면 조용히

    def test_no_order_when_ledger_write_fails(self):
        def sb(method, path, body=None, *a, **k):
            if method == "POST":
                raise RuntimeError("Supabase 503 trades")
            return [self.ROW] if path.startswith("disclosures") else []

        with mock.patch("trader.check_env"), mock.patch("trader.trading_days", return_value=TraderTest.DAYS), \
             mock.patch("bot.sb", sb), mock.patch("trader.dart_buyback", return_value={"r1": "5000"}), \
             mock.patch("trader.quote", return_value=(10000, 100000)), mock.patch("trader.max_buy_qty", return_value=(10**9, 10**9)), mock.patch("trader.holdings", return_value={}), \
             mock.patch("trader.order") as order, mock.patch("bot.send_telegram") as send, \
             mock.patch("trader.fill_buy_prices"), mock.patch("trader.save_cash"):
            trader.buy("20261118")
        order.assert_not_called()
        self.assertIn("실패 에이: 장부 쓰기", send.call_args.args[0])


class BonusTest(BuyTestCase):
    """무상증자: 자사주 다음 자리, 8거래일째 또는 권리락 전에 팖"""
    BUYBACK = {"rcept_no": "20261117000001", "rcept_dt": "20261117", "corp_code": "c1", "stock_code": "A",
               "corp_name": "에이", "report_nm": "주요사항보고서(자기주식취득결정)", "category": "자사주취득"}
    BONUS = {"rcept_no": "20261117000002", "rcept_dt": "20261117", "corp_code": "c2", "stock_code": "B",
             "corp_name": "비", "report_nm": "주요사항보고서(무상증자결정)", "category": "무상증자"}

    def test_which_bonus_counts(self):
        self.assertTrue(trader.is_bonus(self.BONUS))
        for nm in ["주요사항보고서(유무상증자결정)", "주요사항보고서(무상증자결정)(자회사의 주요경영사항)"]:
            self.assertFalse(trader.is_bonus({**self.BONUS, "report_nm": nm}))

    def test_ex_rights_soon(self):
        # 기준일 목 20261126 → 권리락 수 25일 → 화 24일까지 팔아야 함
        self.assertFalse(trader.ex_rights_soon("20261120", "20261126"))  # 금: 사이 평일 월화수 3일
        self.assertTrue(trader.ex_rights_soon("20261123", "20261126"))   # 월: 화수 2일 → 하루 일찍 팖
        self.assertTrue(trader.ex_rights_soon("20261124", "20261126"))
        self.assertTrue(trader.ex_rights_soon("20261127", "20261126"))   # 이미 지남

    def test_bonus_holds_longer(self):
        days = ["20261110", "20261111", "20261112", "20261113", "20261116", "20261117"]
        self.assertTrue(trader.due_to_sell("20261112", days))                       # 자사주 3일째 넘음
        self.assertFalse(trader.due_to_sell("20261110", days, trader.BONUS_HOLD))   # 무상증자 7일째
        self.assertTrue(trader.due_to_sell("20261110", days + ["20261118"], trader.BONUS_HOLD))

    def test_buy_puts_bonus_after_buyback(self):
        def sb(method, path, body=None, *a, **k):
            return [self.BONUS, self.BUYBACK] if path.startswith("disclosures") else []

        with mock.patch.object(trader, "MAX_HOLD", 1), mock.patch("trader.check_env"), \
             mock.patch("trader.trading_days", return_value=TraderTest.DAYS), mock.patch("bot.sb", sb), \
             mock.patch("trader.dart_buyback", return_value={self.BUYBACK["rcept_no"]: "5000"}), \
             mock.patch("trader.dart_bonus", return_value={self.BONUS["rcept_no"]: "20261215"}), \
             mock.patch("trader.quote", return_value=(10000, 100000)), mock.patch("trader.max_buy_qty", return_value=(10**9, 10**9)), \
             mock.patch("trader.holdings", return_value={}), mock.patch("trader.order", return_value="1") as order, \
             mock.patch("bot.send_telegram"), mock.patch("trader.fill_buy_prices"), mock.patch("trader.save_cash"):
            trader.buy("20261118")
            order.assert_called_once_with("buy", "A", 100, "00", 11000)  # 자리 1개 → 자사주 먼저
            with mock.patch.object(trader, "MAX_HOLD", 2):
                order.reset_mock()
                trader.buy("20261118")
            self.assertEqual([c.args[1] for c in order.call_args_list], ["A", "B"])

    def test_sell_bonus_before_ex_rights(self):
        trade = {"rcept_no": self.BONUS["rcept_no"], "stock_code": "B", "corp_name": "비", "buy_date": "20261118"}
        patched = []

        def sb(method, path, body=None, *a, **k):
            if method == "PATCH":
                patched.append(path)
            return [self.BONUS] if path.startswith("disclosures") else [trade]

        def run(today, base):
            patched.clear()
            with mock.patch("trader.check_env"), mock.patch("trader.trading_days", return_value=["20261118", "20261119"]), \
                 mock.patch("bot.sb", sb), mock.patch("trader.dart_bonus", return_value={trade["rcept_no"]: base}), \
                 mock.patch("trader.holdings", return_value={"B": 10}), mock.patch("trader.order", return_value="9"), \
                 mock.patch("bot.send_telegram"):
                trader.sell(today)
            return bool(patched)

        self.assertFalse(run("20261120", "20261215"))  # 3일째지만 무상증자라 안 팖
        self.assertTrue(run("20261120", "20261125"))   # 권리락(24일) 전 거래일 근처 → 팖


class BudgetTest(unittest.TestCase):
    def test_fraction_of_total_assets(self):
        with mock.patch.object(trader, "BUDGET", 0.33), \
             mock.patch("trader.balance", return_value={"output2": [{"tot_evlu_amt": "516778"}]}):
            self.assertEqual(trader.budget(), 170536)
        with mock.patch.object(trader, "BUDGET", 1_000_000), mock.patch("trader.balance") as b:
            self.assertEqual(trader.budget(), 1_000_000)
        b.assert_not_called()  # 고정 금액이면 잔고 조회 안 함


class TraderModeTest(unittest.TestCase):
    def test_real_mode_uses_real_server_keys_and_ledger(self):
        import importlib
        with mock.patch.dict(os.environ, {"KIS_MODE": "real", "KIS_REAL_ACCOUNT": "11112222-01"}):
            real = importlib.reload(trader)
            self.assertIn("openapi.koreainvestment.com:9443", real.BASE)
            self.assertTrue(all(v.startswith("T") for v in real.TR.values()))  # 모의(V) 거래 ID가 섞이면 안 됨
            self.assertEqual(real.ENV_KEYS, ["KIS_REAL_APP_KEY", "KIS_REAL_APP_SECRET", "KIS_REAL_ACCOUNT"])
            self.assertEqual(real.account(), {"CANO": "11112222", "ACNT_PRDT_CD": "01"})
            self.assertEqual(real.book("select=*"), "trades?mode=eq.real&select=*")
            self.assertNotEqual(real.TOKEN_PATH.name, "kis_token.json")
        importlib.reload(trader)  # 다른 테스트는 모의 기준
        self.assertEqual(trader.MODE, "mock")


class RagTest(unittest.TestCase):
    def test_split_overlaps_and_heads(self):
        parts = rag.split("가" * 1500, "[20261211] 회사 제목")
        self.assertEqual(len(parts), 2)  # 0~800, 700~1500
        self.assertTrue(all(p.startswith("[20261211] 회사 제목\n") for p in parts))
        self.assertEqual(len(rag.split("짧음", "h")), 1)

    def test_ingest_skips_done_and_saves_chunks(self):
        rows = [{"rcept_no": "1", "corp_name": "가", "report_nm": "r", "rcept_dt": "20261211"},
                {"rcept_no": "2", "corp_name": "나", "report_nm": "r", "rcept_dt": "20261211"}]
        saved = []

        def sb(method, path, body=None, prefer=None):
            if path.startswith("disclosures"): return rows
            if path.startswith("chunks?select"): return [{"rcept_no": "1"}]  # 1은 이미 넣음
            saved.extend(body)

        with mock.patch("bot.sb", sb), mock.patch("rag.doc_text", return_value="본문" * 500), \
                mock.patch("rag.embed", side_effect=lambda t, k: ([[0.0]] * len(t), 10)), \
                mock.patch("time.sleep"), mock.patch("sys.stdout", io.StringIO()):
            rag.ingest(2)
        self.assertEqual({c["rcept_no"] for c in saved}, {"2"})
        self.assertEqual([c["seq"] for c in saved], [0, 1])

    def test_ask_sends_chunks_and_joins_text(self):
        hits = [{"rcept_no": "20261211000363", "text": "h\n무상수증", "similarity": 0.4}]
        msg = mock.Mock(stop_reason="end_turn", content=[mock.Mock(type="thinking"), mock.Mock(type="text", text="답")])
        fake = mock.Mock()
        fake.Anthropic.return_value.messages.create.return_value = msg
        with mock.patch.dict("sys.modules", anthropic=fake), mock.patch("rag.search", return_value=hits):
            answer, got = rag.ask("질문")
        self.assertEqual((answer, got), ("답", hits))
        sent = fake.Anthropic.return_value.messages.create.call_args.kwargs
        self.assertIn('접수번호="20261211000363"', sent["messages"][0]["content"])
        self.assertEqual(sent["model"], "claude-haiku-5-5")

    def test_grade(self):
        case = {"rcept_no": "1", "expect": ["10억", "1,000,000,000"]}
        self.assertEqual(rag.grade(case, "계약금액은\n10억 원", [{"rcept_no": "1"}]), (True, True))
        self.assertEqual(rag.grade(case, "모름", [{"rcept_no": "2"}]), (False, False))
        self.assertEqual(rag.grade({"rcept_no": None, "expect": ["찾을 수 없"]}, "공시에서 찾을 수 없음", []), (None, True))


class CachedTest(unittest.TestCase):
    def test_refetch_only_corps_with_new_filings(self):
        with tempfile.TemporaryDirectory() as d:
            path, calls = Path(d) / "c.json", []
            fetch = lambda k: calls.append(k) or k.upper()
            analyze.cached(path, ["a", "b"], fetch, {"a": "20261201", "b": "20261205"})
            self.assertEqual(calls, ["a", "b"])
            calls.clear()
            # 다음 주: b만 새 공시(12/12), c는 처음 보는 회사
            data = analyze.cached(path, ["a", "b", "c"], fetch, {"a": "20261201", "b": "20261212", "c": "20261210"})
            self.assertEqual(sorted(calls), ["b", "c"])
            self.assertEqual(data["_until"], "20261212")
            calls.clear()
            analyze.cached(path, ["a", "b", "c"], fetch)  # latest 없으면 예전처럼 없는 키만
            self.assertEqual(calls, [])

    def test_unfinished_cache_continues_missing_only(self):
        # 끊긴 첫 수집(_until 없음)은 받은 건 두고 나머지만 → CI가 시간 제한에 걸려도 다음에 이어감
        with tempfile.TemporaryDirectory() as d:
            path, calls = Path(d) / "c.json", []
            path.write_text(json.dumps({"a": 1}))
            data = analyze.cached(path, ["a", "b"], lambda k: calls.append(k), {"a": "20240101", "b": "20240102"})
            self.assertEqual((calls, data["_until"]), (["b"], "20240102"))
