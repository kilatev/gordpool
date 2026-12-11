"""Offline quarter-hour replay of the published Nord Pool LV curve."""
import unittest
from datetime import datetime, timedelta, timezone

from solax_optimizer.optimizer import QUARTER
from solax_optimizer.rolling import rolling_plan, rolling_schedule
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
        self.assertEqual(target["period2"]["charge"], ["01:30", "02:00"])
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
            # Same nominal 1%-grid model as the planner: 5 kW DC for 15 min.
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
