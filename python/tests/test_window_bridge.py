"""Regression for the Riga day-ahead curve and SolaX two-window programming."""
import unittest
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

from solax_optimizer.optimizer import Battery, optimize_periods
from solax_optimizer.periods import PeriodLimits, RIGA_WINTER_IMPORT
from solax_optimizer.solax_control import best_periods
from tests.test_optimizer import curve

RIGA = ZoneInfo("Europe/Riga")
# Nord Pool LV via Elering; local day 2026-12-10, from 00:00 in 15-min EUR/MWh slots.
LV_2026_12_10 = [
    181.63, 168.21, 167.37, 163.44, 212.69, 190.13, 215.07, 214.83,
    215.54, 174.5, 168.12, 163.66, 177.41, 168.94, 161.1, 155.56,
    189.73, 172.03, 150, 141.99, 188.34, 180.65, 187.52, 183.02,
    158.85, 174.61, 174.94, 181.06, 206.88, 187.94, 185.59, 185.59,
    197.54, 210.38, 217.61, 220.43, 214.39, 219.97, 218.9, 210.37,
    225.19, 198.19, 232.67, 181.65, 231.64, 221.42, 217.69, 212.72,
    215.18, 216.3, 217.19, 217.36, 215.43, 208.53, 210.31, 208.55,
    214.92, 207.78, 204.28, 194.85, 210.65, 205.95, 205.8, 187.31,
    209.71, 201.29, 202.78, 208.79, 212.99, 194.99, 220.88, 225.28,
    225.8, 226.23, 227.96, 230.49, 227.22, 226.92, 225.68, 222.61,
    150, 120, 184.23, 173.15, 156.74, 161.99, 161.99, 150.01,
    150, 111.29, 95.54, 74.02, 100, 99.99, 99.02, 94.12,
]


class DischargeBridgeTest(unittest.TestCase):
    def test_solax_does_not_bridge_dec10_dip_with_a_token_discharge(self):
        # The 09:00 cycle had 75% SOC and could first write a window from 09:15.
        now = datetime(2026, 12, 10, 9, 15, tzinfo=RIGA)
        prices = curve(LV_2026_12_10[37:], now)
        battery = Battery(initial_soc_percent=75, stored_energy_value_eur_kwh=0)
        old_limits = PeriodLimits(import_tariff=replace(
            RIGA_WINTER_IMPORT, discharge_bridge_dip_eur_kwh=None))
        old = optimize_periods(prices, battery, now, old_limits)
        self.assertEqual(list(best_periods(old, RIGA.key, 1)[1]), ["10:30", "11:15"])
        self.assertAlmostEqual(old["slots"][6]["potential_use_kwh"], .092195, places=5)

        new = optimize_periods(prices, battery, now, PeriodLimits(import_tariff=RIGA_WINTER_IMPORT))
        self.assertEqual(new["slots"][6]["action"], "HOLD")
        self.assertEqual(best_periods(new, RIGA.key, 1)[1], ("10:30", "10:45"))
        self.assertEqual(best_periods(new, RIGA.key, 2)[1], ("18:15", "19:30"))
        self.assertEqual(new["final_soc_percent"], old["final_soc_percent"])

    def test_deep_dip_is_not_an_absolute_discharge_ban(self):
        now = datetime(2026, 12, 10, 9, tzinfo=RIGA)
        battery = Battery(initial_soc_percent=90, stored_energy_value_eur_kwh=0)
        limits = PeriodLimits(max_discharge_windows=1, import_tariff=RIGA_WINTER_IMPORT)
        plan = optimize_periods(curve([300, 240, 300], now), battery, now, limits)
        self.assertEqual([s["action"] for s in plan["slots"]], ["DISCHARGE"] * 3)
        self.assertAlmostEqual(plan["slots"][1]["potential_use_kwh"],
                               plan["slots"][0]["potential_use_kwh"])

    def test_shallow_dip_does_not_change_dispatch(self):
        now = datetime(2026, 12, 10, 9, tzinfo=RIGA)
        battery = Battery(initial_soc_percent=35, stored_energy_value_eur_kwh=0)
        limits = PeriodLimits(max_discharge_windows=1, import_tariff=RIGA_WINTER_IMPORT)
        plan = optimize_periods(curve([300, 280, 300], now), battery, now, limits)
        self.assertGreater(plan["slots"][1]["potential_use_kwh"], 0)
        self.assertLess(plan["slots"][1]["potential_use_kwh"], .1)

    def test_threshold_validation(self):
        for dip in (0, -0.05, float("nan")):
            tariff = replace(RIGA_WINTER_IMPORT, discharge_bridge_dip_eur_kwh=dip)
            with self.subTest(dip=dip), self.assertRaises(ValueError):
                PeriodLimits(import_tariff=tariff).validate()
