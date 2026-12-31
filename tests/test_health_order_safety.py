import json
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zoneinfo import ZoneInfo

from app.health_data import adapt_health_data
from app.health_scoring import SCORE_RULES
from app.main import AutomaticManager, DailyAutopilot


class HealthOrderSafetyTests(unittest.TestCase):
    def test_selected_health_without_verified_protection_blocks_orders_and_is_audited(self):
        now = datetime(2026, 12, 23, 9, 47, tzinfo=ZoneInfo("America/New_York"))

        def fetcher(ticker, at):
            eligible = ticker == "LLY"
            stamp = at.isoformat()
            market = {
                "price": {"value": 100, "as_of": stamp},
                "spread": {"bid": 99.99, "ask": 100, "as_of": stamp},
                "orb_15m": {"open": 98, "high": 101, "low": 97, "close": 100,
                            "complete": True, "as_of": stamp},
                "vwap": {"value": 99, "as_of": stamp},
                "rvol": {"value": 1.2, "as_of": stamp},
                "pdh": {"value": 105, "as_of": stamp},
                "pdl": {"value": 95, "as_of": stamp},
            }
            names = ("sec_8k", "yahoo_news", "fda", "cms") if ticker == "UNH" else ("sec_8k", "yahoo_news", "fda")
            return adapt_health_data(
                ticker, at, alpaca=market, yahoo={},
                evidence={key: eligible for rules in SCORE_RULES.values() for key in rules},
                evidence_as_of=stamp,
                pe={"current": 15 if eligible else 25, "historical_mean": 20, "current_as_of": stamp},
                veto_sources={name: {"veto": False, "checked_at": stamp, "coverage_hours": 48} for name in names},
                max_spread_pct=0.08,
            )

        with TemporaryDirectory() as directory, \
             patch.dict("os.environ", {"AUTO_TRADE_ENABLED": "true"}), \
             patch("app.main.STATE_ROOT", Path(directory)), \
             patch("app.main.GATEWAY") as gateway, \
             patch("app.main.EXECUTION") as execution:
            automatic = AutomaticManager(health_fetcher=fetcher)
            automatic.state["enabled"] = True
            execution._now_et.return_value = now
            execution._parse_et.side_effect = lambda value: datetime.strptime(value, "%H:%M:%S").time()
            execution.state = {}
            gateway.status.return_value = {"configured": True, "paper": True}
            gateway.is_trading_day.return_value = True

            automatic._tick()
            self.assertEqual(automatic.state["health_priority"]["ticker"], "LLY")
            self.assertTrue(automatic.state["health_evaluations"]["LLY"]["ready"])
            self.assertTrue(automatic.state["health_evaluations"]["LLY"]["trading_safe"])
            self.assertIn("protección inmediata de ejecuciones parciales no verificada",
                          automatic.state["last_error"])
            execution.start.assert_not_called()
            gateway.submit_limit_buy.assert_not_called()
            with patch("app.main.AUTOMATIC", automatic):
                DailyAutopilot().write_phase3_audit(now.replace(hour=16, minute=5))

            records = json.loads((Path(directory) / "data" / "audit_log.json").read_text(encoding="utf-8"))
            self.assertEqual(records[0]["motivo_bloqueo"], automatic.state["last_error"])


if __name__ == "__main__":
    unittest.main()
