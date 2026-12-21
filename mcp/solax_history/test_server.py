from datetime import date, datetime
from unittest import TestCase

from server import RIGA, is_overview, normalize, period_date


class HistoryTests(TestCase):
    def test_calendar_formats_and_future(self):
        today = date(2026, 12, 10)
        self.assertEqual(period_date("month", "2024-02", today), date(2024, 2, 1))
        for bad in ("2026-2", "2026-13", "2027-01"):
            with self.assertRaises(ValueError):
                period_date("month", bad, today)

    def test_normalize_month_future_missing_sign_and_real_zero(self):
        raw = {
            "labels": list(range(1, 32)),
            "series": [
                ["Solar", ["0"] + [None] * 30],
                ["Consumption", [2] * 31],
                ["Import(-)", [-1] * 31],
            ],
            "pies": {"From Grid": "10.10"},
        }
        got = normalize(raw, "month", date(2026, 12, 1), datetime(2026, 12, 10, 9, tzinfo=RIGA))
        self.assertEqual(got["series"]["solar_kwh"][:2], [0, None])
        self.assertEqual(got["series"]["grid_import_kwh"], [1] * 10 + [None] * 21)
        self.assertEqual(got["portal_energy_breakdown_kwh"]["home_from_grid"], 10.1)
        raw["labels"] = raw["labels"][:-1]
        with self.assertRaises(ValueError):
            normalize(raw, "month", date(2026, 12, 1), datetime(2026, 12, 10, 9, tzinfo=RIGA))

    def test_day_keeps_native_clock_and_does_not_invent_future(self):
        raw = {"labels": ["09:00", "09:05"], "pies": {},
               "series": [["Solar", [100, 0]], ["Consumption", ["2000", None]],
                          ["Export", [-1900, -1800]], ["Battery SOC", [50, 50]]]}
        got = normalize(raw, "day", date(2026, 12, 10), datetime(2026, 12, 10, 9, tzinfo=RIGA))
        self.assertEqual(got["series"]["grid_signed_w"], [-1900, None])
        self.assertEqual(got["series"]["soc_pct"], [50, None])
        self.assertEqual(got["timestamps_local"][0], "2026-12-10T09:00:00")

    def test_known_host_and_read_view(self):
        self.assertEqual(is_overview("https://global.solaxcloud.com/blue/#/overview?siteId=1"), "1")
        self.assertIsNone(is_overview("https://global.solaxcloud.com/blue/remoteSetting/#/overview?siteId=1"))
        self.assertIsNone(is_overview("https://global.solaxcloud.com.evil.test/blue/#/overview?siteId=1"))
