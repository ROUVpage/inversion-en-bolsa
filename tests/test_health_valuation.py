import copy
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import httpx

from app.health_valuation import fetch_historical_pe, historical_pe


UTC = timezone.utc


def timestamp(year, month, day):
    return int(datetime(year, month, day, 15, tzinfo=UTC).timestamp())


class HealthValuationTests(unittest.TestCase):
    def setUp(self):
        self.as_of = datetime(2027, 4, 1, tzinfo=UTC)
        self.facts = {
            "facts": {"us-gaap": {"EarningsPerShareDiluted": {"units": {"USD/shares": [
                {"form": "10-K", "fp": "FY", "start": f"{year}-01-01",
                 "end": f"{year}-12-31", "filed": f"{year + 1}-02-15", "val": year - 2020}
                for year in range(2022, 2027)
            ]}}}}
        }
        self.chart = {"chart": {"result": [{
            "timestamp": [timestamp(year, 12, 1) for year in range(2022, 2027)],
            "indicators": {"quote": [{"close": [20, 45, 80, 125, 180]}]},
            "meta": {"regularMarketPrice": 210, "regularMarketTime": timestamp(2027, 3, 31)},
        }]}}

    def test_five_fiscal_years_and_current_pe(self):
        result = historical_pe(self.facts, self.chart, self.as_of)
        self.assertEqual([item["pe"] for item in result["history"]], [10, 15, 20, 25, 30])
        self.assertEqual(result["historical_mean"], 20)
        self.assertEqual(result["current"], 35)
        self.assertEqual(result["current_eps_fiscal_end"], "2026-12-31")

    def test_missing_or_nonpositive_eps_and_missing_history_raise(self):
        for value in (None, 0, -1):
            with self.subTest(eps=value):
                facts = copy.deepcopy(self.facts)
                facts["facts"]["us-gaap"]["EarningsPerShareDiluted"]["units"]["USD/shares"][-1]["val"] = value
                with self.assertRaises(ValueError):
                    historical_pe(facts, self.chart, self.as_of)
        chart = copy.deepcopy(self.chart)
        chart["chart"]["result"][0]["indicators"]["quote"][0]["close"][0] = None
        chart["chart"]["result"][0]["timestamp"].append(timestamp(2022, 11, 1))
        chart["chart"]["result"][0]["indicators"]["quote"][0]["close"].append(18)
        with self.assertRaises(ValueError):
            historical_pe(self.facts, chart, self.as_of)

    def test_split_blocks_without_assuming_adjustment(self):
        self.chart["chart"]["result"][0]["events"] = {
            "splits": {"split": {"date": timestamp(2025, 6, 1)}}
        }
        with self.assertRaisesRegex(ValueError, "split"):
            historical_pe(self.facts, self.chart, self.as_of)

    def test_amended_eps_and_monthly_close_do_not_use_a_later_month(self):
        facts = self.facts["facts"]["us-gaap"]["EarningsPerShareDiluted"]["units"]["USD/shares"]
        facts[-1]["end"] = "2026-12-27"
        facts.append({**facts[-1], "form": "10-K/A", "filed": "2027-03-01", "val": 7})
        chart = self.chart["chart"]["result"][0]
        chart["timestamp"].append(timestamp(2026, 11, 1))
        chart["indicators"]["quote"][0]["close"].append(140)
        result = historical_pe(self.facts, self.chart, self.as_of)
        self.assertEqual(result["history"][-1]["price_month"], "2026-11-30")
        self.assertEqual(result["history"][-1]["pe"], 20)
        self.assertEqual(result["current"], 30)

    def test_fetch_uses_sec_and_yahoo_and_propagates_http_errors(self):
        def response(url, **kwargs):
            request = httpx.Request("GET", url)
            if "sec.gov" in url:
                self.assertEqual(kwargs["headers"]["User-Agent"], "Test test@example.com")
                return httpx.Response(200, json=self.facts, request=request)
            self.assertEqual(kwargs["params"]["interval"], "1mo")
            return httpx.Response(200, json=self.chart, request=request)

        with patch("app.health_valuation.httpx.get", side_effect=response):
            result = fetch_historical_pe("LLY", "0000059478", "Test test@example.com", self.as_of)
        self.assertEqual(result["historical_mean"], 20)
        failure = httpx.Response(403, request=httpx.Request("GET", "https://example.test/"))
        with patch("app.health_valuation.httpx.get", return_value=failure), self.assertRaises(httpx.HTTPStatusError):
            fetch_historical_pe("LLY", "0000059478", "Test test@example.com", self.as_of)


if __name__ == "__main__":
    unittest.main()
