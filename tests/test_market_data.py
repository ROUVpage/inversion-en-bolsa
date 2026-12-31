import asyncio
import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from app.alpaca_client import AlpacaGateway, _MarketTimeoutAdapter
from app.market_data import MarketData


ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 23, 10, 0, tzinfo=ET)
SYMBOLS = ["QLD", "USO", "KRE", "TLT"]
PREVIOUS_DAY = NOW.date() - timedelta(days=1)


def stock_snapshot(now=NOW, bid=99.99, ask=100):
    return SimpleNamespace(
        latest_trade=SimpleNamespace(price=100.25, timestamp=now - timedelta(seconds=2)),
        latest_quote=SimpleNamespace(bid_price=bid, ask_price=ask, timestamp=now - timedelta(seconds=1)),
        daily_bar=SimpleNamespace(close=100, timestamp=now.replace(hour=0)),
        previous_daily_bar=SimpleNamespace(close=98, timestamp=now.replace(day=22, hour=0)),
    )


def bars():
    def bar(hour, minute, high, low, volume, vwap):
        return SimpleNamespace(
            timestamp=NOW.replace(hour=hour, minute=minute), high=high, low=low,
            volume=volume, vwap=vwap, open=100, close=101,
        )

    return [
        bar(9, 30, 101, 98, 1, 100),
        *[bar(9, minute, 101, 98, 1, 100) for minute in range(31, 44)],
        bar(9, 44, 105, 95, 3, 102),
        bar(9, 45, 999, 1, 2, 104),
        bar(9, 59, 110, 97, 4, 106),
        bar(10, 0, 1000, 1, 100, 1000),
    ]


class MarketDataTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.gateway = AlpacaGateway({"safety": {"paper_trading_default": True}})
        self.client = MagicMock()
        self.client.get_stock_snapshot.side_effect = lambda request: {
            request.symbol_or_symbols: stock_snapshot()
        }
        self.client.get_stock_bars.side_effect = lambda request: SimpleNamespace(
            data={request.symbol_or_symbols: bars()}
        )
        self.client_patch = patch.object(self.gateway, "_market_data_client", return_value=self.client)
        self.client_patch.start()
        self.addCleanup(self.client_patch.stop)
        self.market = MarketData(self.gateway, SYMBOLS, 0.08)

    async def test_updates_all_etfs_from_alpaca_with_intraday_vwap_and_opening_range(self):
        await self.market.refresh(NOW, PREVIOUS_DAY)
        snapshot = self.market.snapshot(NOW)
        self.assertIsNone(snapshot["error"])
        self.assertEqual(self.client.get_stock_snapshot.call_count, 4)
        self.assertEqual(self.client.get_stock_bars.call_count, 4)
        for ticker in SYMBOLS:
            with self.subTest(ticker=ticker):
                item = snapshot["symbols"][ticker]
                self.assertEqual(item["last_price"], 100.25)
                self.assertEqual(item["bid"], 99.99)
                self.assertEqual(item["ask"], 100)
                self.assertAlmostEqual(item["spread_pct"], 0.01)
                self.assertAlmostEqual(item["score_vwap"], 2338 / 23)
                self.assertAlmostEqual(item["vwap"], 2338 / 23)
                self.assertEqual((item["OR_High"], item["OR_Low"]), (105, 95))
                self.assertEqual(item["previous_close"], 98)
                self.assertTrue(item["or_complete"])
                self.assertEqual((item["open_0930"], item["close_0945"]), (100, 101))
                self.assertTrue(item["trend_15m_bullish"])
                self.assertFalse(item["price_above_vwap"])
                self.assertEqual(item["errors"], {})
                self.assertTrue(self.market.eligible(ticker, NOW))
        for call in self.client.get_stock_bars.call_args_list:
            request = call.args[0]
            self.assertEqual(request.start.replace(tzinfo=timezone.utc).astimezone(ET), NOW.replace(hour=9, minute=30))
            self.assertEqual(request.end.replace(tzinfo=timezone.utc).astimezone(ET), NOW)

    async def test_partial_failures_null_only_missing_data_and_do_not_reuse_old_quotes(self):
        await self.market.refresh(NOW, PREVIOUS_DAY)

        def snapshots(request):
            ticker = request.symbol_or_symbols
            if ticker == "KRE":
                raise RuntimeError("error de Alpaca")
            return {ticker: stock_snapshot(bid=None if ticker == "QLD" else 99.8)}

        def session_bars(request):
            if request.symbol_or_symbols == "USO":
                raise RuntimeError("barras no disponibles")
            return SimpleNamespace(data={request.symbol_or_symbols: bars()})

        self.client.get_stock_snapshot.side_effect = snapshots
        self.client.get_stock_bars.side_effect = session_bars
        await self.market.refresh(NOW, PREVIOUS_DAY)
        symbols = self.market.snapshot(NOW)["symbols"]
        self.assertIsNone(symbols["QLD"]["bid"])
        self.assertEqual(symbols["QLD"]["ask"], 100)
        self.assertIsNone(symbols["QLD"]["spread_pct"])
        self.assertIsNone(symbols["KRE"]["last_price"])
        self.assertIsNone(symbols["KRE"]["spread_pct"])
        self.assertEqual(symbols["KRE"]["OR_High"], 105)
        self.assertIsNone(symbols["USO"]["vwap"])
        self.assertIn("barras no disponibles", symbols["USO"]["errors"]["bars"])
        self.assertFalse(self.market.eligible("QLD", NOW))
        self.assertFalse(self.market.eligible("KRE", NOW))
        self.assertFalse(self.market.eligible("TLT", NOW))
        self.assertGreater(symbols["TLT"]["spread_pct"], 0.08)

        self.client.get_stock_snapshot.side_effect = lambda request: {request.symbol_or_symbols: stock_snapshot()}
        self.client.get_stock_bars.side_effect = lambda request: SimpleNamespace(
            data={request.symbol_or_symbols: bars()}
        )
        await self.market.refresh(NOW, PREVIOUS_DAY)
        self.assertTrue(self.market.eligible("KRE", NOW))

    async def test_stale_snapshot_and_invalid_quotes_are_safe(self):
        self.client.get_stock_snapshot.side_effect = lambda request: {
            request.symbol_or_symbols: stock_snapshot(bid=101, ask=100)
        }
        await self.market.refresh(NOW, PREVIOUS_DAY)
        self.assertIsNone(self.market.snapshot(NOW)["symbols"]["QLD"]["spread_pct"])
        self.assertFalse(self.market.eligible("QLD", NOW))
        expired = self.market.snapshot(NOW + timedelta(seconds=31))
        self.assertIn("caducado", expired["error"])
        for item in expired["symbols"].values():
            self.assertIsNone(item["last_price"])
            self.assertIsNone(item["spread_pct"])
            self.assertIsNone(item["vwap"])
            self.assertIsNone(item["OR_High"])
        displayed = self.market.snapshot(NOW + timedelta(seconds=31), display=True)["symbols"]["QLD"]
        self.assertEqual(displayed["last_price"], 100.25)
        self.assertEqual(displayed["price_age_seconds"], 33)
        self.assertFalse(displayed["entry_price_fresh"])
        self.assertFalse(self.market.item_eligible(displayed))

    async def test_stale_quote_is_rejected_even_after_a_new_refresh(self):
        def stale(request):
            result = stock_snapshot()
            result.latest_quote.timestamp = NOW - timedelta(seconds=31)
            return {request.symbol_or_symbols: result}

        self.client.get_stock_snapshot.side_effect = stale
        await self.market.refresh(NOW, PREVIOUS_DAY)
        item = self.market.snapshot(NOW)["symbols"]["QLD"]
        self.assertEqual(item["last_price"], 100.25)
        self.assertIsNone(item["spread_pct"])
        self.assertFalse(self.market.eligible("QLD", NOW))

    async def test_price_age_limits_are_separate_for_entry_and_display(self):
        from app.main import _orb_candidates

        await self.market.refresh(NOW, PREVIOUS_DAY)
        indicators = {"cpi_pce_actual_pp": 0.2, "hy_spread_change_bps": 0,
                      "us10y_fred_change_bps": 0}
        for seconds, entry_ok, display_ok in ((90, True, True), (91, False, True),
                                               (180, False, True), (181, False, False)):
            with self.subTest(seconds=seconds):
                item = self.market.state["symbols"]["QLD"]
                item["last_price"] = 103
                item["trade_at"] = (NOW - timedelta(seconds=seconds)).isoformat()
                market = self.market.snapshot(NOW)
                entry = market["symbols"]["QLD"]
                display = self.market.snapshot(NOW, display=True)["symbols"]["QLD"]
                self.assertEqual(entry["last_price"] is not None, entry_ok)
                self.assertEqual(display["last_price"] is not None, display_ok)
                self.assertEqual(display["price_age_seconds"], seconds)
                self.assertEqual(self.market.item_eligible(entry), entry_ok)
                self.assertEqual(self.market.item_eligible(display), entry_ok)
                with patch("app.main.MARKET", self.market), self.assertLogs("uvicorn.error") as logs:
                    candidates, waiting = _orb_candidates(indicators, market, {}, ["QLD"])
                self.assertEqual("QLD" in candidates, entry_ok)
                self.assertEqual("QLD" in waiting, not entry_ok)
                self.assertIn(f"'price_age_seconds': {float(seconds)}", "\n".join(logs.output))

    async def test_trade_diagnostics_distinguish_missing_invalid_and_stale(self):
        def snapshots(request):
            ticker = request.symbol_or_symbols
            result = stock_snapshot()
            if ticker == "QLD":
                result.latest_trade = None
            elif ticker == "USO":
                result.latest_trade.timestamp = NOW.replace(tzinfo=None)
            elif ticker == "KRE":
                result.latest_trade.timestamp = NOW - timedelta(seconds=181)
            return {ticker: result}

        self.client.get_stock_snapshot.side_effect = snapshots
        await self.market.refresh(NOW, PREVIOUS_DAY)
        symbols = self.market.snapshot(NOW)["symbols"]
        self.assertIn("sin precio", symbols["QLD"]["errors"]["trade"])
        self.assertIn("sin fecha", symbols["USO"]["errors"]["trade"])
        self.assertIn("caducada", symbols["KRE"]["errors"]["trade"])
        self.assertIn("máximo 180", symbols["KRE"]["errors"]["trade"])
        self.assertIsNone(symbols["KRE"]["last_price"])
        self.assertIsNotNone(symbols["TLT"]["last_price"])

    async def test_paused_market_cannot_use_an_otherwise_fresh_snapshot(self):
        await self.market.refresh(NOW, PREVIOUS_DAY)
        self.market.pause("Fuera de sesión")
        snapshot = self.market.snapshot(NOW)
        self.assertFalse(snapshot["active"])
        self.assertEqual(snapshot["error"], "Fuera de sesión")
        self.assertIsNone(snapshot["symbols"]["QLD"]["spread_pct"])
        self.assertFalse(self.market.eligible("QLD", NOW))

    async def test_premarket_has_no_fabricated_regular_session_values(self):
        now = NOW.replace(hour=8, minute=32)
        self.client.get_stock_snapshot.side_effect = lambda request: {
            request.symbol_or_symbols: stock_snapshot(now)
        }
        premarket_bars = [
            SimpleNamespace(timestamp=now.replace(hour=4, minute=0), high=101, low=99, volume=1, vwap=100),
            SimpleNamespace(timestamp=now.replace(minute=31), high=103, low=100, volume=3, vwap=102),
            SimpleNamespace(timestamp=now, high=999, low=1, volume=99, vwap=999),
        ]
        self.client.get_stock_bars.side_effect = lambda request: SimpleNamespace(
            data={request.symbol_or_symbols: premarket_bars}
        )
        await self.market.refresh(now, PREVIOUS_DAY)
        self.assertEqual(self.client.get_stock_bars.call_count, 4)
        request = self.client.get_stock_bars.call_args.args[0]
        self.assertEqual(request.start.replace(tzinfo=timezone.utc).astimezone(ET), now.replace(hour=4, minute=0))
        item = self.market.snapshot(now)["symbols"]["QLD"]
        self.assertAlmostEqual(item["vwap"], 101.5)
        self.assertAlmostEqual(item["score_vwap"], 101.5)
        self.assertIsNone(item["OR_High"])
        self.assertFalse(item["or_complete"])

    async def test_previous_close_must_match_the_official_previous_session(self):
        await self.market.refresh(NOW, NOW.date() - timedelta(days=2))
        item = self.market.snapshot(NOW)["symbols"]["QLD"]
        self.assertIsNone(item["previous_close"])
        self.assertIn("previous_close", item["errors"])

    async def test_missing_bar_vwap_does_not_discard_opening_range(self):
        incomplete = bars()
        incomplete[0].vwap = None
        self.client.get_stock_bars.side_effect = lambda request: SimpleNamespace(
            data={request.symbol_or_symbols: incomplete}
        )
        await self.market.refresh(NOW, PREVIOUS_DAY)
        item = self.market.snapshot(NOW)["symbols"]["QLD"]
        self.assertIsNone(item["vwap"])
        self.assertEqual((item["OR_High"], item["OR_Low"]), (105, 95))
        self.assertIn("VWAP", item["errors"]["bars"])

    async def test_missing_opening_segment_or_invalid_open_blocks_trend(self):
        for incomplete in (bars()[2:], bars()):
            if len(incomplete) == len(bars()):
                incomplete[0].open = None
            self.client.get_stock_bars.side_effect = lambda request: SimpleNamespace(
                data={request.symbol_or_symbols: incomplete}
            )
            await self.market.refresh(NOW, PREVIOUS_DAY)
            item = self.market.snapshot(NOW)["symbols"]["QLD"]
            self.assertIsNone(item["trend_15m_bullish"])
            self.assertIsNone(item["open_0930"])
            self.assertIn("trend", item["errors"])

    async def test_trend_tolerates_empty_minutes_within_minimums(self):
        def at_minutes(*minutes):
            return [bar for bar in bars()
                    if bar.timestamp.hour != 9 or bar.timestamp.minute >= 45 or bar.timestamp.minute in minutes]

        cases = [
            ((31, 33, 35, 36, 38, 39, 40, 42), "8/15", True),
            ((30, 35, 40, 44), "4/15", None),
            ((32, 35, 38, 40, 44), "5/15", None),
            ((30, 33, 35, 38, 41), "5/15", None),
        ]
        for minutes, count, trend in cases:
            with self.subTest(minutes=minutes):
                self.client.get_stock_bars.side_effect = lambda request: SimpleNamespace(
                    data={request.symbol_or_symbols: at_minutes(*minutes)}
                )
                await self.market.refresh(NOW, PREVIOUS_DAY)
                item = self.market.snapshot(NOW)["symbols"]["QLD"]
                self.assertEqual(item["barras_15m"], count)
                self.assertEqual(item["trend_15m_bullish"], trend)
                self.assertEqual("trend" in item["errors"], trend is None)

    async def test_regular_vwap_tolerates_at_most_three_minutes_of_lag(self):
        now = NOW.replace(hour=9, minute=48)
        self.client.get_stock_snapshot.side_effect = lambda request: {
            request.symbol_or_symbols: stock_snapshot(now)
        }
        for last_minute, lag in ((44, 3), (43, None)):
            with self.subTest(last_minute=last_minute):
                available = [bar for bar in bars() if bar.timestamp.hour == 9 and bar.timestamp.minute <= last_minute]
                self.client.get_stock_bars.side_effect = lambda request: SimpleNamespace(
                    data={request.symbol_or_symbols: available}
                )
                await self.market.refresh(now, PREVIOUS_DAY)
                item = self.market.snapshot(now)["symbols"]["QLD"]
                self.assertEqual(item["vwap_lag_min"], lag)
                self.assertEqual(item["vwap"] is None, lag is None)

    async def test_regular_vwap_requires_recent_bar(self):
        incomplete = [bar for bar in bars() if bar.timestamp.minute != 59]
        self.client.get_stock_bars.side_effect = lambda request: SimpleNamespace(
            data={request.symbol_or_symbols: incomplete}
        )
        await self.market.refresh(NOW, PREVIOUS_DAY)
        item = self.market.snapshot(NOW)["symbols"]["QLD"]
        self.assertIsNone(item["vwap"])
        self.assertIsNotNone(item["score_vwap"])
        self.assertIn("vwap", item["errors"])

    async def test_cached_regular_vwap_expires_past_maximum_lag(self):
        now = NOW.replace(second=50)
        self.client.get_stock_snapshot.side_effect = lambda request: {
            request.symbol_or_symbols: stock_snapshot(now)
        }
        await self.market.refresh(now, PREVIOUS_DAY)
        self.assertIsNotNone(self.market.snapshot(now)["symbols"]["QLD"]["vwap"])
        self.market.state["symbols"]["QLD"]["vwap_through_et"] = (
            now.replace(second=0) - timedelta(minutes=4)).isoformat()
        item = self.market.snapshot(now)["symbols"]["QLD"]
        self.assertIsNone(item["vwap"])
        self.assertIsNone(item["price_above_vwap"])
        self.assertIn("vwap", item["errors"])

    async def test_spread_limit_is_inclusive(self):
        self.client.get_stock_snapshot.side_effect = lambda request: {
            request.symbol_or_symbols: stock_snapshot(bid=0.9992, ask=1)
        }
        await self.market.refresh(NOW, PREVIOUS_DAY)
        self.assertTrue(self.market.eligible("QLD", NOW))
        self.client.get_stock_snapshot.side_effect = lambda request: {
            request.symbol_or_symbols: stock_snapshot(bid=0.9991999, ask=1)
        }
        await self.market.refresh(NOW, PREVIOUS_DAY)
        self.assertFalse(self.market.eligible("QLD", NOW))

    async def test_live_analysis_blocks_missing_spread_without_new_network_requests(self):
        from app.main import AUTOMATIC, live_analysis

        self.client.get_stock_snapshot.side_effect = lambda request: {
            request.symbol_or_symbols: stock_snapshot(bid=None if request.symbol_or_symbols == "QLD" else 99.99)
        }
        await self.market.refresh(NOW, PREVIOUS_DAY)
        for item in self.market.state["symbols"].values():
            item["vwap"] = 100.0
        market = self.market.snapshot(NOW)
        with Path("auto_indicators.example.json").open(encoding="utf-8") as file:
            indicators = json.load(file)["indicators"]
        indicators["wti_fred_change_pct"] = 0.1
        payload = {"indicators": indicators, "updated_at_et": NOW.isoformat(), "veto_breaking_news": False,
                   "indicator_observation_dates": {"cpi_pce_actual_pp": "2026-11-01"}}
        report = {"updated_at_et": NOW.isoformat(), "veto_breaking_news": False,
                  "rss_warnings": [], "alpaca_warning": None}

        def asset(ticker, live_indicators):
            self.assertAlmostEqual(live_indicators["qld_change_pct"], (100.25 / 98 - 1) * 100)
            self.assertAlmostEqual(live_indicators["kre_change_pct"], (100.25 / 98 - 1) * 100)
            self.assertAlmostEqual(live_indicators["uso_spread_pct"], 0.01)
            self.assertFalse(live_indicators["uso_above_vwap"])
            return {"ticker": ticker, "priority": SYMBOLS.index(ticker), "state": "Operable",
                    "score_total": {"QLD": 99, "USO": 85, "KRE": 70, "TLT": 80}[ticker],
                    "microstructure_failures": []}

        with patch("app.main.MARKET", self.market), \
             patch("app.main.EXECUTION._now_et", return_value=NOW), \
             patch("app.main.EXECUTION.recovery_checked", True), \
        patch("app.main.EXECUTION.recovery_error", None), \
             patch("app.main._require_entry_state"), \
             patch.object(AUTOMATIC, "_read_local_payload", return_value=payload), \
             patch("app.main.COLLECTOR.report_result", return_value=report), \
             patch("app.main.calculate_asset", side_effect=asset), \
             patch("app.main.GATEWAY") as gateway:
            result = live_analysis()
        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(result["assets"]["QLD"]["state"], "Liquidez")
        self.assertEqual(result["recommended"], "USO")
        self.assertEqual(result["market"], market)
        self.assertEqual(result["indicator_observation_dates"]["cpi_pce_actual_pp"], "2026-11-01")
        gateway.latest_quotes.assert_not_called()
        self.assertEqual(self.client.get_stock_snapshot.call_count, 4)

    async def test_live_analysis_shows_indicative_midpoint_but_never_allows_entry_without_trade(self):
        from app.main import AUTOMATIC, live_analysis

        def snapshots(request):
            item = stock_snapshot()
            if request.symbol_or_symbols == "USO":
                item.latest_trade.timestamp = NOW - timedelta(seconds=91)
            return {request.symbol_or_symbols: item}

        self.client.get_stock_snapshot.side_effect = snapshots
        await self.market.refresh(NOW, PREVIOUS_DAY)
        with Path("auto_indicators.example.json").open(encoding="utf-8") as file:
            indicators = json.load(file)["indicators"]
        indicators["wti_fred_change_pct"] = 0.1
        payload = {"indicators": indicators, "updated_at_et": NOW.isoformat(),
                   "macro_complete": True, "veto_breaking_news": False}
        report = {"updated_at_et": NOW.isoformat(), "veto_breaking_news": False,
                  "rss_warnings": [], "alpaca_warning": None}
        with patch("app.main.MARKET", self.market), \
             patch("app.main.EXECUTION._now_et", return_value=NOW), \
             patch("app.main.EXECUTION.recovery_checked", True), \
        patch("app.main.EXECUTION.recovery_error", None), \
             patch("app.main._require_entry_state"), \
             patch.object(AUTOMATIC, "_read_local_payload", return_value=payload), \
             patch.dict(AUTOMATIC.state, {"breaking_veto": False}), \
             patch("app.main.COLLECTOR.report_result", return_value=report), \
             patch("app.main.GATEWAY") as gateway:
            result = live_analysis()
        self.assertTrue(result["ok"])
        self.assertEqual(set(result["assets"]), set(SYMBOLS))
        self.assertTrue(result["assets"]["USO"]["score_indicative"])
        self.assertAlmostEqual(result["assets"]["USO"]["score_price"], 99.995)
        self.assertEqual(result["quotes"]["USO"]["last_price"], 100.25)
        self.assertEqual(result["quotes"]["USO"]["price_age_seconds"], 91)
        self.assertFalse(result["quotes"]["USO"]["entry_price_fresh"])
        self.assertIsNone(result["quotes"]["USO"]["price_above_vwap"])
        self.assertEqual(datetime.fromisoformat(result["score_expires_at_et"]["USO"]), NOW + timedelta(seconds=29))
        self.assertNotEqual(result["recommended"], "USO")
        self.assertNotEqual(result["assets"]["USO"]["state"], "Operable")
        self.assertGreater(datetime.fromisoformat(result["score_expires_at_et"]["QLD"]), NOW)
        gateway.latest_quotes.assert_not_called()

    async def test_midpoint_score_is_absent_for_stale_wide_or_crossed_quote_or_non_iex_feed(self):
        from app.main import AUTOMATIC, live_analysis

        with Path("auto_indicators.example.json").open(encoding="utf-8") as file:
            indicators = json.load(file)["indicators"]
        indicators["wti_fred_change_pct"] = 0.1
        payload = {"indicators": indicators, "updated_at_et": NOW.isoformat(),
                   "macro_complete": True, "veto_breaking_news": False}
        report = {"updated_at_et": NOW.isoformat(), "veto_breaking_news": False,
                  "rss_warnings": [], "alpaca_warning": None}
        for case in ("wide", "stale", "crossed", "sip"):
            with self.subTest(case=case):
                def snapshots(request):
                    item = stock_snapshot()
                    if request.symbol_or_symbols == "USO":
                        item.latest_trade = None
                        if case == "wide":
                            item.latest_quote.bid_price = 99
                        elif case == "stale":
                            item.latest_quote.timestamp = NOW - timedelta(seconds=31)
                        elif case == "crossed":
                            item.latest_quote.bid_price = 101
                    return {request.symbol_or_symbols: item}

                self.client.get_stock_snapshot.side_effect = snapshots
                with patch.object(self.gateway, "data_feed", "sip" if case == "sip" else "iex"):
                    await self.market.refresh(NOW, PREVIOUS_DAY)
                    with patch("app.main.MARKET", self.market), \
                         patch("app.main.EXECUTION._now_et", return_value=NOW), \
                         patch("app.main.EXECUTION.recovery_checked", True), \
                    patch("app.main.EXECUTION.recovery_error", None), \
                         patch("app.main._require_entry_state"), \
                         patch.object(AUTOMATIC, "_read_local_payload", return_value=payload), \
                         patch.dict(AUTOMATIC.state, {"breaking_veto": False}), \
                         patch("app.main.COLLECTOR.report_result", return_value=report):
                        result = live_analysis()
                self.assertNotIn("USO", result["assets"])
                self.assertIn("USO", result["unavailable"])
                self.assertNotEqual(result["recommended"], "USO")

    async def test_missing_one_context_only_hides_its_asset(self):
        from app.main import AUTOMATIC, live_analysis

        await self.market.refresh(NOW, PREVIOUS_DAY)
        with Path("auto_indicators.example.json").open(encoding="utf-8") as file:
            indicators = json.load(file)["indicators"]
        indicators["wti_fred_change_pct"] = 0.1
        indicators["hy_spread_change_bps"] = None
        payload = {"indicators": indicators, "updated_at_et": NOW.isoformat(),
                   "macro_complete": True, "veto_breaking_news": False}
        report = {"updated_at_et": NOW.isoformat(), "veto_breaking_news": False,
                  "rss_warnings": [], "alpaca_warning": None}
        with patch("app.main.MARKET", self.market), \
             patch("app.main.EXECUTION._now_et", return_value=NOW), \
             patch("app.main.EXECUTION.recovery_checked", True), \
        patch("app.main.EXECUTION.recovery_error", None), \
             patch("app.main._require_entry_state"), \
             patch.object(AUTOMATIC, "_read_local_payload", return_value=payload), \
             patch.dict(AUTOMATIC.state, {"breaking_veto": False}), \
             patch("app.main.COLLECTOR.report_result", return_value=report):
            result = live_analysis()
        self.assertTrue(result["ok"])
        self.assertEqual(set(result["assets"]), {"TLT"})
        for ticker in ("QLD", "USO", "KRE"):
            self.assertEqual(result["unavailable"][ticker], ["hy_spread_change_bps"])
        self.assertIsNone(result["recommended"])

    async def test_stale_snapshot_hides_every_score_and_veto_keeps_entries_blocked(self):
        from app.main import AUTOMATIC, live_analysis

        await self.market.refresh(NOW, PREVIOUS_DAY)
        with Path("auto_indicators.example.json").open(encoding="utf-8") as file:
            indicators = json.load(file)["indicators"]
        indicators["wti_fred_change_pct"] = 0.1
        payload = {"indicators": indicators, "updated_at_et": NOW.isoformat(),
                   "macro_complete": True, "veto_breaking_news": True}
        with patch("app.main.MARKET", self.market), \
             patch("app.main.EXECUTION._now_et", return_value=NOW + timedelta(seconds=31)), \
             patch("app.main.EXECUTION.recovery_checked", True), \
             patch("app.main.EXECUTION.recovery_error", None), \
             patch("app.main._require_entry_state"), \
             patch.object(AUTOMATIC, "_read_local_payload", return_value=payload):
            result = live_analysis()
        self.assertTrue(result["ok"])
        self.assertEqual(result["assets"], {})
        self.assertEqual(set(result["unavailable"]), set(SYMBOLS))
        self.assertEqual(result["score_expires_at_et"], {})
        self.assertIsNone(result["recommended"])
        self.assertIn("Veto", result["blocked_reason"])

    async def test_market_loop_recovers_after_a_refresh_error(self):
        from app.main import AutomaticManager

        manager = AutomaticManager()
        with patch("app.main.EXECUTION._now_et", return_value=NOW), \
             patch("app.main.GATEWAY.market_close_et", return_value=NOW.replace(hour=16)), \
             patch("app.main.GATEWAY.previous_trading_day", return_value=PREVIOUS_DAY), \
             patch("app.main.MARKET.refresh", side_effect=[RuntimeError("fallo"), None]) as refresh, \
             patch.object(manager, "_tick") as tick, \
             patch("app.main.asyncio.sleep", side_effect=[None, asyncio.CancelledError]):
            with self.assertRaises(asyncio.CancelledError):
                await manager.run()
        self.assertEqual(refresh.await_count, 2)
        tick.assert_called_once()

    async def test_missing_spread_blocks_both_paper_entry_phases(self):
        from app.main import ExecutionManager

        self.client.get_stock_snapshot.side_effect = lambda request: {
            request.symbol_or_symbols: stock_snapshot(bid=None)
        }
        await self.market.refresh(NOW, PREVIOUS_DAY)
        manager = ExecutionManager()
        manager.state = {
            "ticker": "QLD", "phase1": {}, "phase2": {}, "entry_orders": [],
            "position_qty": 0, "phase2_processed": False,
        }
        with patch("app.main.MARKET", self.market), \
             patch.object(manager, "_now_et", return_value=NOW), \
             patch.object(manager, "_submit_buy") as submit:
            manager._paper_phase1()
            self.assertEqual(manager.state["phase1"]["status"], "PENDING")
            manager._paper_phase2(NOW)
        self.assertEqual(manager.state["phase2"]["status"], "WAITING_DATA")
        submit.assert_not_called()

    async def test_market_loop_stops_at_early_session_cutoff(self):
        from app.main import AutomaticManager

        now = NOW.replace(hour=12, minute=52)
        manager = AutomaticManager()
        with patch("app.main.EXECUTION._now_et", return_value=now), \
             patch("app.main.GATEWAY.market_close_et", return_value=now.replace(hour=13, minute=0)), \
             patch("app.main.GATEWAY.previous_trading_day", return_value=PREVIOUS_DAY), \
             patch("app.main.MARKET.refresh") as refresh, \
             patch("app.main.asyncio.sleep", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await manager.run()
        refresh.assert_not_called()
        self.assertEqual(manager.state["last_status"], "LIQUIDEZ")


class MarketTransportTests(unittest.TestCase):
    def test_live_indicators_use_etf_prices_and_premarket_vwap_without_rounding_thresholds(self):
        from app.main import _with_live_indicators

        symbols = {
            ticker: {"last_price": price, "previous_close": 100, "score_vwap": 100, "spread_pct": 0.02}
            for ticker, price in (("QLD", 100.15), ("KRE", 100.2), ("USO", 100.1), ("TLT", 99.9))
        }
        indicators = _with_live_indicators({"indicators": {}}, {"symbols": symbols})["indicators"]
        self.assertEqual(indicators["qld_change_pct"], 0.15)
        self.assertEqual(indicators["kre_change_pct"], 0.2)
        self.assertTrue(indicators["uso_above_vwap"])
        self.assertFalse(indicators["tlt_above_vwap"])
        symbols["USO"]["score_vwap"] = None
        self.assertIsNone(_with_live_indicators({}, {"symbols": symbols})["uso_above_vwap"])

    def test_market_transport_uses_a_bounded_timeout(self):
        adapter = _MarketTimeoutAdapter()
        with patch("requests.adapters.HTTPAdapter.send") as send:
            adapter.send(object(), timeout=None)
            self.assertEqual(send.call_args.kwargs["timeout"], (2, 2))
            adapter.send(object(), timeout=8)
            self.assertEqual(send.call_args.kwargs["timeout"], 8)


if __name__ == "__main__":
    unittest.main()
