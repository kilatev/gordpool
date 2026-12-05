import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from solax_optimizer.api import allowed_report_users, create_app
from solax_optimizer.report_runtime import main


class RuntimeTests(unittest.TestCase):
    def test_control_cannot_be_enabled_in_report_container(self):
        for mode in ("api", "scheduler", "init-volumes"):
            with patch.dict(os.environ, {"SOLAX_CONTROL_ENABLED": "1"}), self.assertRaises(SystemExit):
                main([mode])

    def test_api_requires_allowlist_and_binds_loopback(self):
        with patch.dict(os.environ, {"SOLAX_CONTROL_ENABLED": "0"}), patch("os.execvp") as execute:
            with patch.dict(os.environ, {"REPORT_ALLOWED_USERS": ""}), self.assertRaises(ValueError):
                main(["api"])
            with patch.dict(os.environ, {"REPORT_ALLOWED_USERS": "owner@example.test"}):
                main(["api"])
            command = execute.call_args.args[1]
            self.assertEqual(command[command.index("--host")+1], "127.0.0.1")
            self.assertEqual(command[command.index("--port")+1], "8080")

    def test_allowlist_is_explicit(self):
        for value in ("", "*", "*@example.com", "not-a-login"):
            with patch.dict(os.environ, {"REPORT_ALLOWED_USERS": value}), self.assertRaises(ValueError):
                allowed_report_users()
        with patch.dict(os.environ, {"REPORT_ALLOWED_USERS": "Owner@example.test, second@example.test"}):
            self.assertEqual(allowed_report_users(), {"owner@example.test", "second@example.test"})

    def test_scheduler_starts_with_control_off(self):
        with patch.dict(os.environ, {"SOLAX_CONTROL_ENABLED": "0"}), \
                patch("solax_optimizer.scheduler.main") as scheduler:
            main(["scheduler"])
            scheduler.assert_called_once()


class TailnetIdentityTests(unittest.IsolatedAsyncioTestCase):
    async def test_report_and_api_reject_missing_or_other_identity(self):
        with tempfile.TemporaryDirectory() as d, \
                patch.dict(os.environ, {"REPORT_ALLOWED_USERS": "owner@example.test"}):
            app = create_app(Path(d)/"prices.json")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            self.assertEqual((await client.get("/healthz")).status_code, 200)
            for path in ("/", "/docs", "/assets/report.js", "/v1/prices"):
                self.assertEqual((await client.get(path)).status_code, 403)
                self.assertEqual((await client.get(path, headers={"Tailscale-User-Login":"other@example.test"})).status_code, 403)
            self.assertEqual((await client.get("/", headers={"Tailscale-User-Login":"OWNER@example.test"})).status_code, 200)
            self.assertEqual((await client.post("/v1/prices/refresh")).status_code, 403)
            self.assertEqual((await client.post("/v1/plan", json={})).status_code, 403)
