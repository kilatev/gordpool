import argparse
import os
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

from solax_optimizer import solax_charge as charge


class ChargeTests(unittest.TestCase):
    def test_second_period_requires_saved_enable_before_editing(self):
        for initially_enabled, target in ((True, ("12:00", "13:00", "18:00", "19:00")),
                                          (False, ("12:00", "13:00", "18:00", "19:00")),
                                          (True, ("00:00",)*4)):
            with self.subTest(initially_enabled=initially_enabled, target=target):
                state = dict(zip(charge.SECOND_LABELS, ("01:00",)*4))
                state["enabled"] = initially_enabled
                events = []

                def row(_page, label):
                    def textbox(_role, include_hidden=False):
                        if not include_hidden:
                            self.assertTrue(state["enabled"], "time field is hidden")
                        return MagicMock(input_value=lambda: state[label])
                    return MagicMock(get_by_role=textbox)

                def function(_page, _serial, enabled):
                    state["enabled"] = enabled
                    events.append(("Function", enabled))

                def write(_page, label, value):
                    self.assertTrue(state["enabled"])
                    state[label] = value
                    events.append((label, value))
                    return True

                with patch.object(charge, "open_period"), patch.object(charge, "field", side_effect=row), \
                        patch.object(charge, "second_period_enabled", side_effect=lambda p: state["enabled"]), \
                        patch.object(charge, "save_second_function", side_effect=function), \
                        patch.object(charge, "set_time", side_effect=write):
                    charge.apply_second_period(MagicMock(), "test-sn", target)
                    wanted_enabled = target != ("00:00",)*4
                    expected = list(zip(charge.SECOND_LABELS, target))
                    if not initially_enabled:
                        expected.insert(0, ("Function", True))
                    if not wanted_enabled:
                        expected.append(("Function", False))
                    self.assertEqual(events, expected)
                    self.assertEqual(state["enabled"], wanted_enabled)
                    events.clear()
                    charge.apply_second_period(MagicMock(), "test-sn", target)
                    self.assertEqual(events, [])

    def test_second_period_does_not_edit_times_if_enable_save_fails(self):
        with patch.object(charge, "open_period"), \
                patch.object(charge, "second_period_values", return_value=("00:00",)*4), \
                patch.object(charge, "second_period_enabled", return_value=False), \
                patch.object(charge, "save_second_function", side_effect=RuntimeError("Enable failed")) as save, \
                patch.object(charge, "set_time") as write:
            page = MagicMock()
            with self.assertRaisesRegex(RuntimeError, "Enable failed"):
                charge.apply_second_period(page, "test-sn", ("12:00", "13:00", "00:00", "00:00"))
            save.assert_called_once_with(page, "test-sn", True)
            write.assert_not_called()

    def test_clearing_already_disabled_period_does_not_activate_old_times(self):
        with patch.object(charge, "open_period"), \
                patch.object(charge, "second_period_values", return_value=("01:00", "02:00", "00:00", "00:00")), \
                patch.object(charge, "second_period_enabled", return_value=False), \
                patch.object(charge, "save_second_function") as save, patch.object(charge, "set_time") as write:
            with self.assertRaisesRegex(RuntimeError, "without activating"):
                charge.apply_second_period(MagicMock(), "test-sn", ("00:00",)*4)
            save.assert_not_called()
            write.assert_not_called()

    def test_environment_credentials_do_not_access_pass(self):
        page = MagicMock()
        page.locator.return_value.count.return_value = 1
        page.locator.return_value.locator.return_value.count.return_value = 1
        page.locator.return_value.locator.return_value.is_checked.return_value = True
        page.locator.return_value.inner_text.return_value = "Login"
        with patch.dict(os.environ, {"SOLAX_USERNAME": "test-user", "SOLAX_PASSWORD": "test-password"}), \
                patch.object(charge, "pass_field") as password_store:
            charge.login_with_pass(page, "cli", "unused", "email")
        password_store.assert_not_called()
        self.assertIn(unittest.mock.call("test-user"), page.locator.return_value.fill.call_args_list)
        self.assertIn(unittest.mock.call("test-password"), page.locator.return_value.fill.call_args_list)

    def test_incomplete_environment_credentials_stop_before_browser(self):
        page = MagicMock()
        with patch.dict(os.environ, {"SOLAX_USERNAME": "test-user", "SOLAX_PASSWORD": ""}), \
                patch.object(charge, "pass_field") as password_store:
            with self.assertRaises(RuntimeError):
                charge.login_with_pass(page, "cli", "unused", "email")
        page.locator.assert_not_called()
        password_store.assert_not_called()

    def test_times_and_url_selection(self):
        self.assertTrue(charge.is_login_url("https://www.solaxcloud.com/user-center/"))
        self.assertFalse(charge.is_login_url("https://www.solaxcloud.com.evil.test/user-center/"))
        for value in ("00:00", "04:00", "05:00", "23:59"):
            self.assertEqual(charge.time_value(value), value)
        for value in ("4:00", "24:00", "12:60", "04:00\n", "", "-1:00"):
            with self.assertRaises(argparse.ArgumentTypeError):
                charge.time_value(value)
        url = "https://global.solaxcloud.com/green/remoteSetting/#/x3hybridg4basic"
        self.assertTrue(charge.is_settings_url(url))
        self.assertTrue(charge.is_settings_url(url + "?lang=en_US"))
        self.assertFalse(charge.is_settings_url(url.replace("global.solaxcloud.com", "evil.test")))
        self.assertFalse(charge.is_settings_url(url.replace("basic", "set")))

    def test_write_is_verified_before_next_field_and_stops_on_failure(self):
        page = MagicMock()
        events = []
        api = types.ModuleType("playwright.sync_api")
        assertion = MagicMock()
        api.expect = lambda locator: assertion
        assertion.to_have_value.side_effect = lambda value: events.append(("verify", value))
        with patch.dict(sys.modules, {"playwright.sync_api": api}), \
                patch.object(charge, "open_period"), patch.object(charge, "field"), \
                patch.object(charge, "set_time", side_effect=lambda p, label, value: (events.append((label, value)), True)[1]):
            charge.apply_period(page, "test-sn", "04:00", "05:00")
            self.assertEqual(events[:4], [(charge.START, "04:00"), ("verify", "04:00"),
                                          (charge.END, "05:00"), ("verify", "05:00")])
            self.assertEqual(page.reload.call_count, 2)
            events.clear()
            assertion.to_have_value.side_effect = AssertionError("Save did not persist")
            with self.assertRaises(AssertionError):
                charge.apply_period(page, "test-sn", "00:00", "00:00")
            self.assertEqual(events, [(charge.START, "00:00")])

    def test_second_period_dispatches_all_four_times(self):
        page = MagicMock()
        with patch.object(charge, "apply_second_period") as apply:
            charge.apply_period(page, "test-sn", "12:00", "13:00", "18:00", "19:00", 2)
            apply.assert_called_once_with(page, "test-sn", ("12:00", "13:00", "18:00", "19:00"), False)

    def test_dry_run_and_invalid_period_never_save(self):
        page = MagicMock()
        with patch.dict(sys.modules, {"playwright": None, "playwright.sync_api": None}), \
                patch.object(charge, "open_period"), patch.object(charge, "field"), \
                patch.object(charge, "set_time") as saved, \
                patch.object(charge, "second_period_enabled", return_value=False), \
                patch.object(charge, "second_period_values", return_value=("00:00",)*4):
            charge.apply_period(page, "test-sn", "12:00", "13:00", period_number=2, dry_run=True)
            saved.assert_not_called()
            with self.assertRaises(ValueError):
                charge.apply_period(page, "test-sn", "12:00", "13:00", period_number=3)
            with self.assertRaises(ValueError):
                charge.apply_period(page, "test-sn", "12:00", "13:00", "14:00")
            saved.assert_not_called()

    def test_function_state_must_be_known(self):
        page = MagicMock()
        with patch.object(charge, "field") as field:
            for value, expected in (("Enable", True), ("Disable", False)):
                field.return_value.get_by_role.return_value.input_value.return_value = value
                self.assertEqual(charge.second_period_enabled(page), expected)
            field.return_value.get_by_role.return_value.input_value.return_value = ""
            with self.assertRaises(RuntimeError):
                charge.second_period_enabled(page)

    def test_readback_includes_hidden_second_times_when_disabled(self):
        api = types.ModuleType("playwright.sync_api")
        api.sync_playwright = MagicMock()
        page = MagicMock()
        values = {label: f"{i+1:02}:00" for i, label in enumerate(
            (charge.START, charge.END, charge.DISC_START, charge.DISC_END) + charge.SECOND_LABELS)}
        def row(_page, label):
            result = MagicMock()
            result.get_by_role.return_value.input_value.return_value = values[label]
            return result
        for enabled in (True, False):
            with patch.dict(sys.modules, {"playwright.sync_api": api}), \
                    patch.object(charge, "open_user_settings", return_value=page), \
                    patch.object(charge, "open_period"), patch.object(charge, "field", side_effect=row), \
                    patch.object(charge, "second_period_enabled", return_value=enabled), \
                    patch.object(charge, "set_time") as write:
                result = charge.read_periods("http://test", "test-sn")
                self.assertEqual(result["charge"], ("01:00", "02:00"))
                self.assertEqual(result["period2"]["enabled"], enabled)
                self.assertEqual(result["period2"]["charge"], ("05:00", "06:00"))
                self.assertEqual(result["period2"]["discharge"], ("07:00", "08:00"))
                write.assert_not_called()


if __name__ == "__main__":
    unittest.main()
