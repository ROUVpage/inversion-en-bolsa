import asyncio
import json
import unittest
import urllib.error
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from app.macro_daily_report import MacroDailyReport
from app.main import IndicatorCollector, app, collector_delay, lifespan


ET = ZoneInfo("America/New_York")


def et(hour, minute, second=0):
    return datetime(2026, 12, 23, hour, minute, second, tzinfo=ET)


class CollectorScheduleTests(unittest.TestCase):
    def test_intervals_and_window_boundaries(self):
        self.assertEqual(collector_delay(et(8, 20), None), 0)
        self.assertEqual(collector_delay(et(8, 21), et(8, 20)), 240)
        self.assertEqual(collector_delay(et(8, 27, 50), et(8, 27)), 10)
        self.assertEqual(collector_delay(et(8, 28), et(8, 27)), 0)
        self.assertEqual(collector_delay(et(8, 28, 10), et(8, 28)), 20)
        self.assertEqual(collector_delay(et(8, 34, 50), et(8, 34, 30)), 10)
        self.assertEqual(collector_delay(et(8, 35), et(8, 34, 30)), 270)

    def test_only_new_unique_headlines_are_counted(self):
        with TemporaryDirectory() as directory:
            report = MacroDailyReport(Path(directory), None, {})
            rss = [{"url": "rss-1"}, {"url": "rss-1"}]
            alpaca = [{"id": "a-1"}]
            with patch.object(report, "_load_source", return_value={"value": 1}), \
                 patch.object(report, "_load_rss", side_effect=lambda: (rss, [])), \
                 patch.object(report, "_alpaca_news", side_effect=lambda: (alpaca, None)):
                first = report.run()
                self.assertEqual((first["rss_new"], first["alpaca_new"]), (1, 1))
                rss.append({"url": "rss-2"})
                second = report.run()
                self.assertEqual((second["rss_new"], second["alpaca_new"]), (1, 0))
                self.assertEqual(json.loads(report.output_path.read_text(encoding="utf-8"))["indicators"], {"value": 1})

    def test_unavailable_alpaca_is_not_reported_as_zero(self):
        with TemporaryDirectory() as directory:
            report = MacroDailyReport(Path(directory), None, {})
            with patch.object(report, "_load_source", return_value={"value": 1}), \
                 patch.object(report, "_load_rss", return_value=([], [])), \
                 patch.object(report, "_alpaca_news", return_value=([], "Sin credenciales")):
                result = report.run()
            self.assertIsNone(result["alpaca_new"])
            self.assertEqual(result["alpaca_warning"], "Sin credenciales")

    def test_failed_rss_keeps_other_feeds_and_enables_veto(self):
        with TemporaryDirectory() as directory:
            report = MacroDailyReport(Path(directory), None, {
                "macro_sources": {"rss_urls": ["https://example.com/fail", "https://example.com/good"]}
            })
            response = unittest.mock.MagicMock()
            response.__enter__.return_value.read.return_value = b"<rss><channel><item><title>Headline</title><link>https://example.com/article</link></item></channel></rss>"
            with patch.object(report, "_load_source", return_value={"value": 1}), \
                 patch.object(report, "_alpaca_news", return_value=([], None)), \
                 patch("app.macro_daily_report.urllib.request.urlopen", side_effect=[OSError("fallo"), response]):
                result = report.run()
            self.assertEqual(result["rss_new"], 1)
            self.assertEqual(len(result["rss_warnings"]), 1)
            self.assertTrue(result["veto_breaking_news"])

    def test_rss_headers_use_configured_agent_and_descriptive_fallback(self):
        response = unittest.mock.MagicMock()
        response.__enter__.return_value.read.return_value = b"<rss><channel/></rss>"
        cases = [
            ("RSS-client/1.0", "SEC-client/1.0", "RSS-client/1.0"),
            ("  ", "SEC-client/1.0", "SEC-client/1.0"),
            ("", "", "MacroPaperDashboard/1.0 (personal-research@localhost)"),
        ]
        for rss_agent, sec_agent, expected in cases:
            with self.subTest(expected=expected), TemporaryDirectory() as directory:
                report = MacroDailyReport(Path(directory), None, {
                    "macro_sources": {"rss_urls": ["https://example.test/rss"]}
                })
                with patch.dict("os.environ", {"RSS_USER_AGENT": rss_agent, "SEC_USER_AGENT": sec_agent}), \
                     patch("app.macro_daily_report.urllib.request.urlopen", return_value=response) as urlopen:
                    self.assertEqual(report._load_rss(), ([], []))
                request = urlopen.call_args.args[0]
                self.assertEqual(request.get_header("User-agent"), expected)
                self.assertEqual(request.get_header("Accept"), "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8")
                self.assertEqual(request.get_header("Accept-language"), "en-US,en;q=0.9")
                self.assertEqual(urlopen.call_args.kwargs["timeout"], 15)

    def test_radar_continues_with_fed_and_alpaca_when_bls_and_eia_return_403(self):
        fed = "https://www.federalreserve.gov/feeds/press_monetary.xml"
        bls = "https://www.bls.gov/feed/bls_latest.rss"
        eia = "https://www.eia.gov/rss/todayinenergy.xml"
        with TemporaryDirectory() as directory:
            report = MacroDailyReport(Path(directory), None, {
                "macro_sources": {"rss_urls": [fed, bls, eia]}
            })
            response = unittest.mock.MagicMock()
            response.__enter__.return_value.read.return_value = b"<rss><channel><item><title>FOMC update</title><link>https://example.test/fed</link></item></channel></rss>"
            forbidden = lambda url: urllib.error.HTTPError(url, 403, "Forbidden", {}, None)
            alpaca_news = [{"id": "news-1", "headline": "CPI data released"}]
            with patch("app.macro_daily_report.urllib.request.urlopen", side_effect=[response, forbidden(bls), forbidden(eia)]), \
                 patch.object(report, "_alpaca_news", return_value=(alpaca_news, None)), \
                 self.assertLogs("app.macro_daily_report", level="WARNING") as logs:
                result = report.run_radar()
            self.assertEqual((result["rss_new"], result["alpaca_new"]), (1, 1))
            self.assertEqual(len(result["rss_warnings"]), 2)
            self.assertTrue(all("403" in warning for warning in result["rss_warnings"]))
            self.assertEqual(len(logs.output), 2)
            self.assertTrue(result["veto_breaking_news"])
            payload = json.loads(report.output_path.read_text(encoding="utf-8"))
            self.assertEqual(len(payload["breaking_news"]), 2)
            self.assertIn(fed, payload["sources_ok"])
            self.assertIn("Alpaca News", payload["sources_ok"])

    def test_extreme_headline_veto_persists_for_session(self):
        with TemporaryDirectory() as directory:
            report = MacroDailyReport(Path(directory), None, {})
            news = [{"headline": "Missile attack reported"}]
            with patch.object(report, "_load_source", return_value={"value": 1}), \
                 patch.object(report, "_load_rss", side_effect=lambda: (news, [])), \
                 patch.object(report, "_alpaca_news", return_value=([], None)):
                self.assertTrue(report.run()["veto_breaking_news"])
                news.clear()
                self.assertTrue(report.run()["veto_breaking_news"])
            payload = json.loads(report.output_path.read_text(encoding="utf-8"))
            self.assertTrue(payload["veto_breaking_news"])

    def test_radar_does_not_refresh_stale_macro_indicators(self):
        with TemporaryDirectory() as directory:
            report = MacroDailyReport(Path(directory), None, {})
            report.output_path.write_text(json.dumps({
                "updated_at_et": "2020-01-01T10:00:00-05:00",
                "indicators": {"value": 1},
            }), encoding="utf-8")
            with patch.object(report, "_load_source", side_effect=AssertionError("El radar no debe leer la fuente macro")), \
                 patch.object(report, "_load_rss", return_value=([{"headline": "Iran"}], [])), \
                 patch.object(report, "_alpaca_news", return_value=([], None)):
                self.assertTrue(report.run_radar()["veto_breaking_news"])
            payload = json.loads(report.output_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["indicators_updated_at_et"], "2020-01-01T10:00:00-05:00")
            self.assertNotEqual(payload["updated_at_et"], payload["indicators_updated_at_et"])

    def test_radar_operates_without_macro_file(self):
        with TemporaryDirectory() as directory:
            report = MacroDailyReport(Path(directory), None, {})
            with patch.object(report, "_load_rss", return_value=([{"headline": "Oil"}], [])), \
                 patch.object(report, "_alpaca_news", return_value=([], None)):
                report.run_radar()
            payload = json.loads(report.output_path.read_text(encoding="utf-8"))
            self.assertIsNone(payload["indicators_updated_at_et"])
            self.assertEqual(payload["indicators"], {})
            self.assertEqual(len(payload["breaking_news"]), 1)

    def test_energy_tariffs_are_recorded_and_vetoed(self):
        with TemporaryDirectory() as directory:
            report = MacroDailyReport(Path(directory), None, {})
            with patch.object(report, "_load_rss", return_value=([{"headline": "New tariffs on energy"}], [])), \
                 patch.object(report, "_alpaca_news", return_value=([], None)):
                self.assertTrue(report.run_radar()["veto_breaking_news"])
            payload = json.loads(report.output_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["breaking_news"][0]["headline"], "New tariffs on energy")


class CollectorLifespanTests(unittest.IsolatedAsyncioTestCase):
    async def test_radar_does_not_poll_on_holidays_or_after_early_close(self):
        for close in (None, et(13, 0)):
            with self.subTest(close=close), TemporaryDirectory() as directory:
                report = MacroDailyReport(Path(directory), None, {})
                collector = IndicatorCollector(report)
                collector.stop_event = asyncio.Event()

                async def stop_waiting(delay):
                    collector.stop_event.set()

                with patch.object(collector, "_now_et", return_value=et(12, 52)), \
                     patch.object(collector, "_market_close_et", return_value=close), \
                     patch.object(collector, "_wait", side_effect=stop_waiting), \
                     patch.object(report, "run_radar") as radar:
                    await collector.run()
                radar.assert_not_called()
                self.assertFalse(collector.snapshot()["active"])

    async def test_lifespan_starts_and_stops_collector(self):
        with TemporaryDirectory() as directory:
            report = MacroDailyReport(Path(directory), None, {})
            collector = IndicatorCollector(report)
            with patch.object(report, "_load_source", return_value={"value": 1}), \
                 patch.object(report, "_load_rss", return_value=([{"url": "rss-1"}], [])), \
                 patch.object(report, "_alpaca_news", return_value=([], "Sin credenciales")), \
                 patch.object(collector, "_now_et", return_value=et(8, 30)), \
                 patch.object(collector, "_market_close_et", return_value=et(16, 0)), \
                 patch("app.main.COLLECTOR", collector), \
                 patch("app.main.AUTOMATIC._save"), \
                 patch("app.main.EXECUTION.start_worker"), \
                 patch("app.main.AUTOMATIC.start_worker"), \
                 patch("app.main.AUTOPILOT.start"), \
                 patch("app.main.SCHEDULER.start"), \
                 patch("app.main.SCHEDULER.stop", new_callable=AsyncMock), \
                 patch("app.main.EXECUTION.stop_worker", new_callable=AsyncMock), \
                 patch("app.main.AUTOMATIC.stop_worker", new_callable=AsyncMock), \
                 patch("app.main.AUTOPILOT.stop", new_callable=AsyncMock):
                async with lifespan(app):
                    for _ in range(100):
                        if collector.snapshot()["active"]:
                            break
                        await asyncio.sleep(0.01)
                    status = collector.snapshot()
                    self.assertTrue(status["active"])
                    self.assertIsNotNone(status["last_read_at"])
                    self.assertEqual(status["rss_new"], 1)
                self.assertFalse(collector.snapshot()["active"])
                self.assertTrue(collector.task.done())

    async def test_failed_collection_is_paused_and_exposes_error(self):
        with TemporaryDirectory() as directory:
            report = MacroDailyReport(Path(directory), None, {})
            collector = IndicatorCollector(report)
            with patch.object(report, "run_radar", side_effect=ValueError("Fuente no disponible")), \
                 patch.object(collector, "_now_et", return_value=et(8, 30)), \
                 patch.object(collector, "_market_close_et", return_value=et(16, 0)), \
                 self.assertLogs("app.main", level="ERROR"):
                collector.start()
                for _ in range(100):
                    if collector.snapshot()["error"]:
                        break
                    await asyncio.sleep(0.01)
                self.assertFalse(collector.snapshot()["active"])
                self.assertIn("Fuente no disponible", collector.snapshot()["error"])
                self.assertIsNone(collector.snapshot()["last_read_at"])
                await collector.stop()


if __name__ == "__main__":
    unittest.main()
