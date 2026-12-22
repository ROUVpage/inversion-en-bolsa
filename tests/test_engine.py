import unittest

from fastapi import HTTPException

from app.main import CalculateRequest, OrderRequest, PreviewRequest, calculate, calculate_asset, order_submit, _preview


class DecisionEngineTests(unittest.TestCase):
    def test_real_consensus_and_inclusive_qld_entry(self):
        result = calculate(CalculateRequest(indicators={
                    "cpi_pce_actual_pp": -0.1,
                    "cpi_pce_consensus_pp": 0,
                    "taiwan_exports_surprise_pct": 5,
                    "korea_chip_exports_yoy_pct": 10,
                    "qld_change_pct": 0.16,
                    "us10y_micro_bps": 2,
                    "wti_change_pct": 0,
                }))
        self.assertEqual(result["assets"]["QLD"]["score_total"], 60)
        self.assertEqual(result["assets"]["QLD"]["state"], "Operable")
        self.assertEqual(result["recommended"], "QLD")

    def test_inflation_veto_wins_at_inclusive_boundary(self):
        result = calculate(CalculateRequest(indicators={"cpi_pce_actual_pp": 0.2, "cpi_pce_consensus_pp": 0}))
        self.assertEqual(result["assets"]["QLD"]["score_total"], -100)
        self.assertEqual(result["assets"]["QLD"]["state"], "En Veto")

    def test_us_conflict_forces_zero_and_liquidity(self):
        result = calculate(CalculateRequest(indicators={"macro_us_favorable": True, "macro_us_adverse": True}))
        qld = result["assets"]["QLD"]
        self.assertEqual(qld["score_total"], 0)
        self.assertEqual(qld["state"], "Liquidez")

    def test_uso_spread_boundary_is_inclusive(self):
        result = calculate(CalculateRequest(indicators={
                    "crude_inventory_actual_m": -3,
                    "crude_inventory_consensus_m": 0,
                    "uso_above_vwap": True,
                    "uso_spread_pct": 0.03,
                }))
        uso = result["assets"]["USO"]
        self.assertEqual(uso["score_total"], 45)
        self.assertEqual(uso["microstructure_failures"], [])

    def test_kre_microstructure_veto_sets_minus_100(self):
        kre = calculate_asset("KRE", {"us10y_change_bps": 15.01})
        self.assertEqual(kre["score_total"], -100)
        self.assertEqual(kre["state"], "En Veto")

    def test_position_size_uses_stop_risk_and_order_confirmation(self):
        request = PreviewRequest(ticker="QLD", account_capital_usd=10000, risk_pct=1, entry_price=100)
        preview = _preview(request)
        self.assertEqual(preview["shares"], 33)
        self.assertEqual(preview["estimated_max_loss_usd"], 99)
        self.assertEqual(preview["limit_price"], 100.05)

        with self.assertRaises(HTTPException) as rejected:
            order_submit(OrderRequest(**request.model_dump()))
        self.assertEqual(rejected.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main()
