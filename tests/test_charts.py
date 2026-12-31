import unittest
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import patch

from app.charts import ET, build_series, chart_range


def at(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=ET)


SESSIONS = [(date(2026, 12, 28), at(28, 16)), (date(2026, 12, 29), at(29, 16))]


class ChartTests(unittest.TestCase):
    def test_chart_endpoint_keeps_market_and_health_views_separate(self):
        from app import main

        with patch.object(main.CHARTS, "snapshot", return_value={"symbols": {"QLD": []}}) as markets, \
             patch.object(main.HEALTH_CHARTS, "snapshot", return_value={"symbols": {"LLY": []}}) as health:
            self.assertEqual(main.market_charts()["symbols"], {"QLD": []})
            self.assertEqual(main.market_charts("health")["symbols"], {"LLY": []})
            markets.assert_called_once()
            health.assert_called_once()
            self.assertEqual(main.HEALTH_CHARTS.symbols, ["LLY", "ABBV", "MRK", "UNH", "JNJ"])

    def test_range_follows_the_decisive_window(self):
        cases = [
            (at(29, 9, 29), ("session", at(28, 9, 30), at(28, 16))),
            (at(29, 9, 30), ("live", at(29, 9, 30), at(29, 9, 50))),
            (at(29, 9, 50), ("window", at(29, 9, 30), at(29, 9, 50))),
            (at(29, 16), ("session", at(29, 9, 30), at(29, 16))),
            (at(31, 12), ("session", at(29, 9, 30), at(29, 16))),
        ]
        for now, expected in cases:
            with self.subTest(now=now):
                self.assertEqual(chart_range(now, SESSIONS), expected)

    def test_series_has_cumulative_vwap_and_excludes_out_of_range_bars(self):
        bar = lambda minute, vwap, volume: SimpleNamespace(
            timestamp=at(29, 9, minute), open=10, close=vwap, vwap=vwap, volume=volume)
        points = build_series([bar(31, 13, 300), bar(29, 99, 1), bar(30, 9, 100), bar(32, 99, 1)],
                              at(29, 9, 30), at(29, 9, 32))
        self.assertEqual([point["vwap"] for point in points], [9, 12])


if __name__ == "__main__":
    unittest.main()
