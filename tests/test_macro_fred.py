import json
import logging
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zoneinfo import ZoneInfo

import httpx

from app.macro_daily_report import FRED_SERIES, MacroDailyReport, _FredLogFilter, _fred_indicators
from app.main import AutomaticManager, CONFIG, _derive_indicators, calculate_asset


ET = ZoneInfo("America/New_York")


def response(payload, status=200):
    return httpx.Response(status, json=payload, request=httpx.Request("GET", "https://example.test/"))


class FredReportTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.report = MacroDailyReport(Path(self.directory.name), None, CONFIG)
        self.today = datetime.now(ET).date()
        latest = (self.today.replace(day=1) - timedelta(days=1)).replace(day=1)
        previous = (latest - timedelta(days=1)).replace(day=1)
        quarter_previous = previous
        for _ in range(2):
            quarter_previous = (quarter_previous - timedelta(days=1)).replace(day=1)
        self.latest = latest.isoformat()
        self.previous = previous.isoformat()
        self.quarter_previous = quarter_previous.isoformat()
        self.observations = [
            {"date": self.latest, "value": "105.5"},
            {"date": self.today.isoformat(), "value": "."},
            {"date": self.previous, "value": "103.0"},
        ]

    def test_reads_fred_series_and_calculates_delta_without_a_calendar_key(self):
        def get(url, **kwargs):
            self.assertIn("stlouisfed.org", url)
            self.assertEqual(kwargs["timeout"], 10.0)
            self.assertIn(kwargs["params"]["series_id"], FRED_SERIES)
            self.assertEqual(kwargs["params"]["sort_order"], "desc")
            observations = [dict(item) for item in self.observations]
            if kwargs["params"]["series_id"] == "GDPC1":
                observations[2]["date"] = self.quarter_previous
            return response({"observations": observations})

        with patch.dict("os.environ", {"FRED_API_KEY": "test-key", "MACRO_API_KEY": ""}), \
             patch("app.macro_daily_report.httpx.get", side_effect=get) as request, \
             patch.object(self.report, "_load_rss", return_value=([], [])), \
             patch.object(self.report, "_alpaca_news", return_value=([], None)):
            self.report.run()
        self.assertEqual(request.call_count, len(FRED_SERIES))
        payload = json.loads(self.report.output_path.read_text(encoding="utf-8"))
        for series in FRED_SERIES:
            with self.subTest(series=series):
                item = payload["fred_series"][series]
                self.assertEqual(item["latest"], 105.5)
                self.assertEqual(item["previous"], 103.0)
                self.assertEqual(item["delta"], 2.5)
                self.assertEqual(item["date"], self.latest)
                self.assertEqual(item["previous_date"], self.quarter_previous if series == "GDPC1" else self.previous)
                self.assertIn(f"FRED {series}", payload["sources_ok"])
        self.assertEqual(payload["source"], "macro_daily_report")
        self.assertIsNone(payload["consensus"])
        self.assertIsNone(payload["indicators"]["nfp_consensus_k"])
        self.assertFalse(any("Indicadores obligatorios" in item for item in payload["sources_failed"]))
        self.assertTrue(payload["macro_complete"])
        with self.assertRaises(ValueError):
            AutomaticManager()._validate_indicators(payload)
        payload["indicators"].update({"qld_change_pct": 0.2, "kre_change_pct": 0.3,
                                      "uso_spread_pct": 0.01, "uso_above_vwap": True})
        AutomaticManager()._validate_indicators(payload)
        with patch.object(self.report, "_load_rss", return_value=([], [])), \
             patch.object(self.report, "_alpaca_news", return_value=([], None)):
            self.report.run_radar()
        after = json.loads(self.report.output_path.read_text(encoding="utf-8"))
        self.assertEqual(after["fred_series"], payload["fred_series"])
        self.assertEqual(after["macro_sources_failed"], payload["macro_sources_failed"])
        self.assertFalse(any("Indicadores obligatorios" in item for item in after["sources_failed"]))

    def test_conversions_dates_and_missing_periods(self):
        def record(latest, previous, latest_date="2026-03-01", previous_date="2026-02-01"):
            return {"latest": latest, "previous": previous, "delta": latest - previous,
                    "date": latest_date, "previous_date": previous_date}

        fred = {series: record(102, 100) for series in FRED_SERIES}
        fred["PAYEMS"] = record(155000, 154850)
        fred["UNRATE"] = record(4.2, 4.1)
        fred["GDPC1"] = record(20200, 20000, "2026-04-01", "2026-01-01")
        fred["BAMLH0A0HYM2"] = record(3.1, 3.2)
        fred["ICSA"] = record(215000, 210000)
        values, dates = _fred_indicators(fred)
        self.assertAlmostEqual(values["cpi_pce_actual_pp"], 2)
        self.assertEqual(values["nfp_actual_k"], 150)
        self.assertAlmostEqual(values["unemployment_change_pp"], 0.1)
        self.assertAlmostEqual(values["ahe_actual_pp"], 2)
        self.assertAlmostEqual(values["retail_actual_pct"], 2)
        self.assertAlmostEqual(values["gdp_actual_pct"], (1.01 ** 4 - 1) * 100)
        self.assertAlmostEqual(values["hy_spread_change_bps"], -10)
        self.assertEqual(values["claims_actual_k"], 215)
        self.assertEqual(dates["gdp_actual_pct"], "2026-04-01")
        fred["CPIAUCSL"] = record(100.3, 100)
        self.assertEqual(_fred_indicators(fred)[0]["cpi_pce_actual_pp"], 0.3)
        fred["PAYEMS"]["previous_date"] = "2026-01-01"
        fred["GDPC1"]["previous_date"] = "2025-10-01"
        values, _ = _fred_indicators(fred)
        self.assertIsNone(values["nfp_actual_k"])
        self.assertIsNone(values["gdp_actual_pct"])

    def test_complete_real_inputs_do_not_require_optional_consensus_or_events(self):
        def series(name, _key, _today):
            latest, previous = (100.2, 100.0)
            if name == "UNRATE":
                latest, previous = 4.1, 4.1
            elif name == "PAYEMS":
                latest, previous = 150100.0, 150000.0
            elif name == "BAMLH0A0HYM2":
                latest, previous = 3.0, 3.1
            previous_date = "2025-12-01" if name == "GDPC1" else "2026-02-01"
            return ({"latest": latest, "previous": previous, "delta": latest - previous,
                     "date": "2026-03-01", "previous_date": previous_date}, None)

        with patch.dict("os.environ", {"FRED_API_KEY": "test-key", "FINNHUB_ECONOMIC_ENABLED": "false"}), \
             patch.object(self.report, "_fred_series", side_effect=series):
            indicators = self.report._load_source()
        self.assertTrue(self.report.macro_data["macro_complete"])
        self.assertIsNone(indicators["nfp_consensus_k"])
        now = datetime(2026, 4, 1, 8, 32, tzinfo=ET)
        market = {"symbols": {
            ticker: {"last_price": 100.3, "previous_close": 100.0,
                     "score_vwap": 100.0, "spread_pct": 0.02}
            for ticker in ("QLD", "USO", "KRE", "TLT")
        }}
        payload = {"macro_complete": True, "veto_breaking_news": False, "indicators": indicators}
        radar = {"updated_at_et": now.isoformat(), "veto_breaking_news": False,
                 "rss_warnings": [], "alpaca_warning": None}
        manager = AutomaticManager()
        with patch.object(manager, "_read_local_payload", return_value=payload), \
             patch("app.main._require_entry_state"), \
             patch("app.main.EXECUTION.recovery_checked", True), \
             patch("app.main.EXECUTION.recovery_error", None), \
             patch("app.main.COLLECTOR.report_result", return_value=radar):
            live = _derive_indicators(manager._entry_indicators(now, market))
        qld = calculate_asset("QLD", live)
        self.assertEqual((qld["macro_score"], qld["score_total"]), (45, 62))
        self.assertEqual(qld["state"], "Operable")
        self.assertTrue(qld["unverified_vetoes"])

    def test_fred_errors_are_isolated_and_do_not_leak_api_keys(self):
        def get(url, **kwargs):
            if kwargs["params"]["series_id"] == "DGS10":
                raise httpx.ConnectError("api_key=secret-test-key")
            if kwargs["params"]["series_id"] == "PAYEMS":
                return response({"error": "forbidden"}, status=403)
            return response({"observations": self.observations})

        with patch.dict("os.environ", {"FRED_API_KEY": "secret-test-key", "MACRO_API_KEY": ""}), \
             patch("app.macro_daily_report.httpx.get", side_effect=get), \
             patch.object(self.report, "_load_rss", return_value=([], [])), \
             patch.object(self.report, "_alpaca_news", return_value=([], None)):
            self.report.run()
        payload = json.loads(self.report.output_path.read_text(encoding="utf-8"))
        self.assertIsNone(payload["fred_series"]["DGS10"]["latest"])
        self.assertIsNone(payload["fred_series"]["PAYEMS"]["latest"])
        self.assertEqual(payload["fred_series"]["UNRATE"]["delta"], 2.5)
        self.assertTrue(any("DGS10" in item for item in payload["sources_failed"]))
        self.assertTrue(any("PAYEMS: HTTP 403" in item for item in payload["sources_failed"]))
        self.assertNotIn("secret-test-key", json.dumps(payload))

    def test_httpx_log_redacts_fred_api_key(self):
        record = logging.LogRecord(
            "httpx", logging.INFO, __file__, 1, "HTTP Request: %s",
            ("https://api.stlouisfed.org/fred/series/observations?api_key=secret-test-key&file_type=json",),
            None,
        )
        self.assertTrue(_FredLogFilter().filter(record))
        self.assertNotIn("secret-test-key", record.getMessage())
        self.assertIn("api_key=[REDACTED]", record.getMessage())

    def test_missing_fred_key_generates_safe_output_without_network(self):
        with patch.dict("os.environ", {"FRED_API_KEY": "", "MACRO_API_KEY": ""}), \
             patch("app.macro_daily_report.httpx.get") as request, \
             patch.object(self.report, "_load_rss", return_value=([], [])), \
             patch.object(self.report, "_alpaca_news", return_value=([], None)):
            self.report.run()
        request.assert_not_called()
        payload = json.loads(self.report.output_path.read_text(encoding="utf-8"))
        self.assertTrue(all(item["latest"] is None for item in payload["fred_series"].values()))
        self.assertTrue(any("FRED_API_KEY" in item for item in payload["sources_failed"]))
        self.assertIn("FRED: no se pudo obtener ninguna serie.", payload["sources_failed"])
        self.assertFalse(payload["macro_complete"])

    def test_incomplete_study_blocks_entry_even_if_values_are_supplied(self):
        manager = AutomaticManager()
        payload = {"macro_complete": False, "veto_breaking_news": False, "indicators": {}}
        with patch.object(manager, "_read_local_payload", return_value=payload), \
             patch("app.main._require_entry_state"), \
             patch("app.main.EXECUTION.recovery_checked", True), \
             patch("app.main.EXECUTION.recovery_error", None), \
             patch("app.main.COLLECTOR") as collector:
            with self.assertRaisesRegex(ValueError, "LIQUIDEZ"):
                manager._entry_indicators(datetime.now(ET))
        collector.report_result.assert_not_called()

    def test_single_valid_observation_is_not_fabricated(self):
        observations = [
            {"date": self.today.isoformat(), "value": "."},
            {"date": self.latest, "value": "3.4"},
            {"date": self.previous, "value": "NaN"},
        ]
        with patch("app.macro_daily_report.httpx.get", return_value=response({"observations": observations})):
            result, error = self.report._fred_series("UNRATE", "key", self.today)
        self.assertEqual(result["latest"], 3.4)
        self.assertIsNone(result["previous"])
        self.assertIsNone(result["delta"])
        self.assertIn("menos de dos", error)

    def test_calendar_keeps_consensus_and_does_not_invent_future_actual(self):
        now = datetime.now(ET).replace(hour=7, minute=45, second=0, microsecond=0)
        events = [
            {"country": "US", "event": "Consumer Price Index", "time": now.replace(hour=8, minute=30).astimezone(timezone.utc).isoformat(),
             "unit": "%", "actual": 2.2, "estimate": 2.1},
            {"country": "US", "event": "Nonfarm Payrolls", "time": now.replace(hour=6).astimezone(timezone.utc).isoformat(),
             "unit": "K", "actual": 150, "estimate": 155},
            {"country": "US", "event": "Federal Funds Rate", "time": now.replace(hour=6).isoformat(),
             "unit": "%", "actual": 4.5, "estimate": 4.5},
            {"country": "CA", "event": "Consumer Price Index", "time": now.isoformat(), "estimate": 3},
            {"country": "US", "event": "CPI", "time": (now + timedelta(days=1)).isoformat(), "estimate": 4},
        ]
        with patch.dict("os.environ", {"FINNHUB_ECONOMIC_ENABLED": "true"}), \
             patch("app.macro_daily_report.httpx.get", return_value=response({"economicCalendar": events})) as get:
            result, ok, failed = self.report._calendar("calendar-key", now)
        self.assertEqual(get.call_args.kwargs["headers"], {"X-Finnhub-Token": "calendar-key"})
        self.assertEqual(get.call_args.kwargs["timeout"], 10.0)
        self.assertEqual(ok, ["Finnhub"])
        self.assertEqual(failed, [])
        self.assertEqual(len(result["inflation"]), 1)
        self.assertIsNone(result["inflation"][0]["actual"])
        self.assertEqual(result["inflation"][0]["consensus"], 2.1)
        self.assertEqual(result["employment"][0]["actual"], 150)
        self.assertEqual(result["employment"][0]["consensus"], 155)
        self.assertEqual(result["interest_rates"][0]["actual"], 4.5)

    def test_calendar_failure_leaves_consensus_null(self):
        with patch.dict("os.environ", {"FINNHUB_ECONOMIC_ENABLED": "true"}), \
             patch("app.macro_daily_report.httpx.get", side_effect=httpx.ConnectError("token=secret")):
            result, ok, failed = self.report._calendar("secret", datetime.now(ET))
        self.assertIsNone(result)
        self.assertEqual(ok, [])
        self.assertNotIn("secret", str(failed))

    def test_no_timezone_does_not_claim_the_event_actual_is_verified(self):
        now = datetime.now(ET)
        event = {"country": "US", "event": "CPI", "time": now.replace(tzinfo=None).isoformat(),
                 "actual": 1.2, "estimate": 1.1}
        with patch.dict("os.environ", {"FINNHUB_ECONOMIC_ENABLED": "true"}), \
             patch("app.macro_daily_report.httpx.get", return_value=response({"economicCalendar": [event]})):
            result, _, failed = self.report._calendar("key", now)
        self.assertFalse(result["inflation"][0]["time_zone_verified"])
        self.assertIsNone(result["inflation"][0]["actual"])
        self.assertEqual(result["inflation"][0]["consensus"], 1.1)
        self.assertTrue(any("zona horaria" in warning for warning in failed))

    def test_calendar_disabled_by_default_does_not_call_finnhub(self):
        for variables in ({}, {"FINNHUB_ECONOMIC_ENABLED": "false"}):
            with self.subTest(variables=variables), \
                 patch.dict("os.environ", variables, clear=True), \
                 patch("app.macro_daily_report.httpx.get") as get:
                result, ok, failed = self.report._calendar("configured-key", datetime.now(ET))
            get.assert_not_called()
            self.assertIsNone(result)
            self.assertEqual((ok, failed), ([], []))
            self.assertEqual(self.report.calendar_status, "disabled")

    def test_403_blocks_other_report_instances_until_next_et_day(self):
        now = datetime.now(ET)
        other = MacroDailyReport(Path(self.directory.name), None, CONFIG)
        with patch.dict("os.environ", {"FINNHUB_ECONOMIC_ENABLED": "true"}), \
             patch("app.macro_daily_report.httpx.get", side_effect=[
                 response({"error": "forbidden"}, status=403),
                 response({"economicCalendar": []}),
             ]) as get:
            result, ok, failed = self.report._calendar("key", now)
            self.assertIsNone(result)
            self.assertEqual((ok, failed), ([], []))
            self.assertEqual(self.report.calendar_status, "blocked_403")
            result, ok, failed = other._calendar("key", now)
            self.assertIsNone(result)
            self.assertEqual((ok, failed), ([], []))
            self.assertEqual(get.call_count, 1)
            result, ok, failed = other._calendar("key", now + timedelta(days=1))
        self.assertEqual(get.call_count, 2)
        self.assertEqual(ok, ["Finnhub"])
        self.assertEqual(failed, [])
        self.assertEqual(other.calendar_status, "ok")
        self.assertNotIn("key", self.report.calendar_block_path.read_text(encoding="utf-8"))

    def test_403_is_status_not_a_failed_source(self):
        record = {"latest": 1.0, "previous": 0.9, "delta": 0.1, "date": self.latest, "previous_date": self.previous}
        with patch.dict("os.environ", {"FINNHUB_ECONOMIC_ENABLED": "true", "FRED_API_KEY": "test-key", "MACRO_API_KEY": "test-key"}), \
             patch.object(self.report, "_fred_series", return_value=(record, None)), \
             patch("app.macro_daily_report.httpx.get", return_value=response({"error": "forbidden"}, status=403)):
            self.report._load_source()
        self.assertIsNone(self.report.macro_data["consensus"])
        self.assertEqual(self.report.macro_data["consensus_status"], "blocked_403")
        self.assertFalse(any("Finnhub" in item for item in self.report.macro_data["macro_sources_failed"]))

    def test_corrupt_calendar_block_fails_closed(self):
        self.report.calendar_block_path.write_text("{", encoding="utf-8")
        with patch.dict("os.environ", {"FINNHUB_ECONOMIC_ENABLED": "true"}), \
             patch("app.macro_daily_report.httpx.get") as get, \
             self.assertRaisesRegex(ValueError, ".finnhub_calendar_block.json"):
            self.report._calendar("key", datetime.now(ET))
        get.assert_not_called()


if __name__ == "__main__":
    unittest.main()
