from datetime import datetime, timedelta, timezone
import unittest

from solax_optimizer.optimizer import Battery, Price, optimize_periods
from solax_optimizer.periods import PeriodLimits, RIGA_WINTER_IMPORT, self_consumption_rates


class HomeImportTariffTests(unittest.TestCase):
    def plan(self, buy, use, soc, tariff=RIGA_WINTER_IMPORT):
        start = datetime(2026, 12, 8, 18, 45, tzinfo=timezone.utc)
        slot = timedelta(minutes=15)
        prices = [Price(start, start + slot, buy),
                  Price(start + slot, start + 2 * slot, use)]
        return optimize_periods(
            prices, Battery(initial_soc_percent=soc, stored_energy_value_eur_kwh=0),
            start, PeriodLimits(import_tariff=tariff)
        )

    def test_bill_and_margin_for_reported_evening_prices(self):
        tariff = RIGA_WINTER_IMPORT
        eta = .85 ** .5
        buy, _ = self_consumption_rates(105.19, tariff, eta, .03)
        _, use = self_consumption_rates(161.34, tariff, eta, .03)
        self.assertAlmostEqual(tariff.import_rate(105.19), .1745837005)
        self.assertAlmostEqual((buy - use) / eta, .00574666, places=7)

    def test_marginal_cycle_is_skipped(self):
        self.assertEqual(self.plan(105.19, 161.34, 10)["windows"][0]["action"], "HOLD")
        self.assertEqual(self.plan(105.19, 161.34, 10, None)["windows"][0]["action"], "CHARGE")

    def test_large_price_spread_still_charges(self):
        plan = self.plan(50, 250, 10)
        self.assertEqual([w["action"] for w in plan["windows"]], ["CHARGE", "DISCHARGE"])
        summary = plan["summary"]
        self.assertAlmostEqual(summary["purchase_cost_eur"], summary["charge_from_grid_kwh"] *
                               RIGA_WINTER_IMPORT.import_rate(50))
        self.assertAlmostEqual(summary["potential_avoided_cost_eur"], summary["potential_use_kwh"] *
                               RIGA_WINTER_IMPORT.import_rate(250))
        self.assertAlmostEqual(summary["potential_cash_benefit_eur"] - summary["objective_benefit_eur"],
                               summary["charge_margin_hurdle_eur"])

    def test_existing_charge_can_serve_the_house(self):
        plan = self.plan(105.19, 161.34, 70)
        self.assertIn("DISCHARGE", [w["action"] for w in plan["windows"]])
        self.assertEqual(plan["summary"]["charge_from_grid_kwh"], 0)
