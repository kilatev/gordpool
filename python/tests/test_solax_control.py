import unittest
from datetime import datetime
from unittest.mock import patch

from solax_optimizer.optimizer import Battery, UTC
from solax_optimizer import solax_control as control
from solax_optimizer.solax_control import best_periods, forecast_soc
from tests.test_optimizer import T, curve
from solax_optimizer.optimizer import optimize_periods
from solax_optimizer.periods import PeriodLimits


def at(hour):
    return datetime(2026, 12, 5, hour, tzinfo=UTC)


class TwoPeriodTests(unittest.TestCase):
    def test_second_period_selected_only_for_economic_opportunity(self):
        empty = ("00:00", "00:00")
        saved = {"charge": empty, "discharge": empty,
                 "period2": {"enabled": False, "charge": empty, "discharge": empty}}
        profitable = curve([10]*4 + [400]*4 + [10]*4 + [400]*4)
        plan = control.plan_from_forecast(profitable, 10, saved, T, "UTC")
        self.assertNotEqual(best_periods(plan, "UTC", 2), (empty, empty))
        single = optimize_periods(profitable, Battery(), T,
                                  PeriodLimits(max_charge_windows=1, max_discharge_windows=1))
        self.assertGreater(plan["summary"]["objective_benefit_eur"], single["summary"]["objective_benefit_eur"])
        for prices in ([100]*16, [100, 105]*8, [10]*8+[400]*8):
            plan = control.plan_from_forecast(curve(prices), 10, saved, T, "UTC")
            self.assertEqual(best_periods(plan, "UTC", 2), (empty, empty))

    def test_planner_considers_two_windows_even_when_disabled(self):
        for enabled, count in ((True, 2), (False, 2)):
            saved = {"charge": ("00:00", "00:00"), "discharge": ("00:00", "00:00"),
                     "period2": {"enabled": enabled, "charge": ("00:00", "00:00"),
                                 "discharge": ("00:00", "00:00")}}
            with patch.object(control, "optimize_periods", return_value={"windows": []}) as optimizer:
                control.plan_from_forecast([], 20, saved, at(0), "UTC")
                limits = optimizer.call_args.args[3]
                self.assertEqual((limits.max_charge_windows, limits.max_discharge_windows), (count, count))

    def test_controller_clears_unused_second_windows_and_verifies_both(self):
        empty = ("00:00", "00:00")
        saved = {"charge": empty, "discharge": empty,
                 "period2": {"enabled": True, "charge": empty, "discharge": empty}}
        plan = {"windows": [], "slots": [], "soc_forecast": {
            "at": at(0).isoformat(), "measured_soc_percent": 20, "projected_soc_percent": 20,
            "considered_periods": [], "power_assumption": "test"}}
        with patch.object(control, "read_soc", return_value=20), \
                patch.object(control, "read_periods", side_effect=[saved, {**saved, "period2": {**saved["period2"], "enabled": False}}]), \
                patch.object(control, "plan_from_forecast", return_value=plan), \
                patch.object(control, "record"), patch.object(control.subprocess, "run") as run:
            control.apply_best_plan([], "test-sn", timezone="UTC")
            self.assertEqual(run.call_count, 2)
            self.assertEqual([c.args[0][c.args[0].index("--period")+1] for c in run.call_args_list], ["1", "2"])

    def test_final_readback_mismatch_fails(self):
        empty = ("00:00", "00:00")
        saved = {"charge": empty, "discharge": empty, "period2": {"enabled": False}}
        actual = {**saved, "charge": ("12:00", "13:00")}
        plan = {"windows": [], "slots": [], "soc_forecast": {
            "at": at(0).isoformat(), "measured_soc_percent": 20, "projected_soc_percent": 20,
            "considered_periods": [], "power_assumption": "test"}}
        with patch.object(control, "read_soc", return_value=20), \
                patch.object(control, "read_periods", side_effect=[saved, actual]), \
                patch.object(control, "plan_from_forecast", return_value=plan), \
                patch.object(control, "record"), patch.object(control.subprocess, "run"):
            with self.assertRaises(RuntimeError):
                control.apply_best_plan([], "test-sn", timezone="UTC")

    def test_selects_second_windows_and_clears_unused(self):
        plan = {"windows": [
            {"action": "CHARGE", "start": at(1).isoformat(), "end": at(2).isoformat()},
            {"action": "DISCHARGE", "start": at(3).isoformat(), "end": at(4).isoformat()},
            {"action": "CHARGE", "start": at(5).isoformat(), "end": at(6).isoformat()},
        ]}
        self.assertEqual(best_periods(plan, "UTC"), (("01:00", "02:00"), ("03:00", "04:00")))
        self.assertEqual(best_periods(plan, "UTC", 2), (("05:00", "06:00"), ("00:00", "00:00")))
        with self.assertRaises(ValueError):
            best_periods(plan, "UTC", 3)

    def test_forecast_includes_only_enabled_second_period(self):
        saved = {"charge": ("00:00", "00:00"), "discharge": ("00:00", "00:00"),
                 "period2": {"enabled": True, "charge": ("01:00", "02:00"),
                             "discharge": ("00:00", "00:00")}}
        soc, considered = forecast_soc(20, saved, at(0), at(3), Battery(), "UTC")
        self.assertGreater(soc, 20)
        self.assertEqual(len(considered), 1)
        saved["period2"]["enabled"] = False
        self.assertEqual(forecast_soc(20, saved, at(0), at(3), Battery(), "UTC"), (20, []))

    def test_overlap_between_periods_rejected(self):
        saved = {"charge": ("01:00", "03:00"), "discharge": ("00:00", "00:00"),
                 "period2": {"enabled": True, "charge": ("00:00", "00:00"),
                             "discharge": ("02:00", "04:00")}}
        with self.assertRaises(ValueError):
            forecast_soc(20, saved, at(0), at(5), Battery(), "UTC")
