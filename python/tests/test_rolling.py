"""Offline quarter-hour replay of the published Nord Pool LV curve."""
import json
import unittest
from pathlib import Path
from datetime import datetime, timedelta, timezone

from solax_optimizer.optimizer import QUARTER
from solax_optimizer.rolling import BATTERY, LIMITS, rolling_plan, rolling_schedule
from solax_optimizer.solax_control import _scheduled_windows
from tests.test_optimizer import curve
from tests.test_window_bridge import LV_2026_12_10, RIGA

# Nord Pool LV via Elering; 11 Dec 2026 Riga local day, EUR/MWh at 15-min resolution.
LV_2026_12_11 = [
    69.44, 90.88, 74.89, 99.01, 150, 123.11, 99.01, 66.48,
    154.49, 123.11, 123.11, 123.11, 99.02, 123.11, 131, 128.01,
    127.01, 128.01, 99.01, 99.02, 139.01, 129.01, 123.11, 146.8,
    83.01, 99.01, 150, 191.33, 107.23, 119.42, 139.02, 168.01,
    131.67, 149.99, 184, 168.01, 244.6, 244.6, 244.6, 217.48,
    158.3, 177.63, 158.3, 187.24, 190.83, 191.81, 175.95, 176.22,
    176.96, 189.43, 244.6, 244.61, 228, 244.61, 244.61, 301.01,
    133.01, 155.09, 177.32, 172.19, 202.25, 211.87, 235.45, 198.99,
    174.59, 198, 236.99, 190.99, 197.82, 199.46, 244.61, 203.99,
    193.94, 244.6, 206.03, 213.39, 181.61, 182.52, 192.8, 192.8,
    213.33, 244.6, 178.09, 174.6, 213.89, 209.25, 206.19, 206.73,
    210.63, 209.29, 162.09, 162.09, 213.5, 211.62, 213.28, 207.48,
]

DAY = datetime(2026, 12, 11, tzinfo=RIGA)
PREVIOUS = DAY - QUARTER
ROWS = curve(LV_2026_12_10[-1:] + LV_2026_12_11, PREVIOUS)
EMPTY = {"charge": ["00:00"] * 2, "discharge": ["00:00"] * 2}
CLEAR = {**EMPTY, "period2": {"enabled": False, **EMPTY}}


def executable(schedule, now, end):
    return _scheduled_windows(schedule, now, end, RIGA.key)


class RollingTest(unittest.TestCase):
    def test_forecast_uses_both_days_but_registers_only_two_windows_per_action(self):
        before_midnight = PREVIOUS - QUARTER
        rows = curve(LV_2026_12_10 + LV_2026_12_11, DAY - timedelta(days=1))
        plan = rolling_plan(rows, before_midnight, 10)
        self.assertEqual(len(plan["slots"]), 97)
        self.assertEqual(plan["slots"][-1]["end"], rows[-1].end.astimezone(
            timezone.utc).isoformat())
        midnight_plan = rolling_plan(ROWS, PREVIOUS, 10)
        self.assertGreater(sum(w["action"] == "CHARGE" for w in midnight_plan["windows"]), 2)
        self.assertGreater(sum(w["action"] == "DISCHARGE" for w in midnight_plan["windows"]), 2)
        target = rolling_schedule(ROWS, PREVIOUS, 10, CLEAR)
        self.assertEqual(target["charge"], ["00:00", "00:45"])
        self.assertEqual(target["period2"]["charge"], ["01:45", "02:00"])
        self.assertEqual(midnight_plan["slots"][4]["action"], "HOLD")  # 01:00, €150/MWh

    def test_quarter_hour_replay_reuses_registers_after_missed_cycle(self):
        live, soc, last_write = CLEAR, 10, None
        activity, writes = [], []
        for i in range(-1, 96):
            now = DAY + i * QUARTER
            active_or_imminent = executable(live, now, now + timedelta(minutes=5, seconds=1))
            cooling_down = last_write is not None and now - last_write < QUARTER
            # The first window has just ended at 00:45, but this poll fails;
            # 01:00 is a free slot at which the register can be recycled.
            if i != 3 and not active_or_imminent and not cooling_down:
                new = rolling_schedule(ROWS, now, soc, live)
                if new and new != live:
                    self.assertFalse(executable(new, now, now + timedelta(minutes=5, seconds=1)))
                    installed = executable(new, now, now + timedelta(hours=24))
                    for action in ("charge", "discharge"):
                        self.assertLessEqual(sum(w[0] == action for w in installed), 2)
                    writes.append(now)
                    last_write, live = now, new
            windows = executable(live, now, now + QUARTER)
            self.assertLessEqual(len(windows), 1)
            action = windows[0][0] if windows else "hold"
            activity.append(action)
            # Example readback with lower charging power than the planning bound.
            if action == "charge":
                soc = min(90, soc + 12)
            if action == "discharge":
                soc = max(10, soc - 12)
            self.assertTrue(10 <= soc <= 90)
        self.assertEqual(activity[1], "charge")  # midnight, written previous day
        self.assertEqual(activity[5], "hold")    # 01:00 peak
        self.assertEqual(activity[8], "charge")  # cheap 01:45 survives missing poll
        self.assertIn(DAY + timedelta(hours=1), writes)
        self.assertGreater(sum(a == "charge" and prev != a
                               for prev, a in zip(activity, activity[1:])), 2)
        self.assertGreater(sum(a == "discharge" and prev != a
                               for prev, a in zip(activity, activity[1:])), 2)
        self.assertEqual(soc, 10)

    def test_never_installs_a_daily_register_a_day_too_early(self):
        now = DAY - timedelta(minutes=30)
        rows = curve([200] * 97 + [20, 350], PREVIOUS)
        # Only the later day has eligible cheap supply/expensive use.
        target = rolling_schedule(rows, now, 10, CLEAR)
        self.assertEqual(target, CLEAR)

    def test_no_splicing_across_missing_prices(self):
        self.assertIsNone(rolling_schedule(ROWS[2:], PREVIOUS, 10, CLEAR))
        gapped = ROWS[:2] + ROWS[3:]
        self.assertEqual(len(rolling_plan(gapped, PREVIOUS, 10)["slots"]), 1)


# Published Nord Pool LV quarter-hour prices (EUR/MWh), calendar days in Riga.
NEW_LV = json.loads((Path(__file__).parent / "fixtures" /
                     "lv-quarter-prices-2026-12-12--15.json").read_text())


def december_curve(first, last=None):
    start = datetime(2026, 12, first, tzinfo=RIGA)
    return curve([p for day in range(first, (last or first) + 1) for p in NEW_LV[str(day)]], start)


class WholeChargeReplayTest(unittest.TestCase):
    def test_december_14_top_up_is_not_encoded_with_or_without_tomorrow(self):
        now = datetime(2026, 12, 14, 13, 45, 50, tzinfo=RIGA)
        previous = {"charge": ["00:00", "00:00"], "discharge": ["15:45", "16:00"],
                    "period2": {"enabled": True, "charge": ["00:00", "00:00"],
                                "discharge": ["16:45", "18:00"]}}
        for last in (14, 15):
            rows = december_curve(14, last)
            with self.subTest(last=last):
                plan = rolling_plan(rows, now, 89)
                slot = plan["slots"][0]
                self.assertEqual(datetime.fromisoformat(slot["start"]).astimezone(RIGA).hour, 14)
                self.assertEqual(slot["action"], "HOLD")
                schedule = rolling_schedule(rows, now, 89, previous)
                windows = executable(schedule, now, now + 3 * QUARTER)
                self.assertFalse(any(action == "charge" for action, _, _ in windows))

    def test_real_winter_prices_keep_cheap_charging_and_pay_for_every_full_window(self):
        for day, hour, minute, soc in ((12, 0, 0, 29), (13, 4, 30, 77), (14, 5, 0, 37)):
            now = datetime(2026, 12, day, hour, minute, tzinfo=RIGA)
            with self.subTest(day=day):
                plan = rolling_plan(december_curve(day), now, soc)
                charge = [s for s in plan["slots"] if s["action"] == "CHARGE"]
                if day in (12, 14):
                    self.assertTrue(charge)
                else:
                    self.assertFalse(charge)  # afternoon peaks already covered at 77%
                for s in charge:
                    self.assertAlmostEqual(s["charge_from_grid_kwh"], LIMITS.max_grid_charge_kw / 4)
                    self.assertLessEqual(s["soc_end_percent"], BATTERY.max_soc_percent)
                    self.assertLess(datetime.fromisoformat(s["start"]).astimezone(RIGA).hour, 8)

    def test_grid_headroom_rounds_up_instead_of_granting_a_partial_charge(self):
        now = datetime(2026, 12, 14, 13, 45, tzinfo=RIGA)
        rows = curve([-300, 600], now + QUARTER)
        boundary = BATTERY.max_soc_percent - 15
        allowed = rolling_plan(rows, now, boundary)["slots"][0]
        self.assertEqual(allowed["action"], "CHARGE")
        self.assertAlmostEqual(allowed["charge_from_grid_kwh"], 1.625)
        self.assertEqual(allowed["soc_end_percent"], BATTERY.max_soc_percent)
        self.assertEqual(rolling_plan(rows, now, boundary + 1)["slots"][0]["action"], "HOLD")
