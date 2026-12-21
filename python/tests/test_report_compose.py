import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("docker"), "Docker Compose CLI is optional for unit tests")
class ReportComposeTests(unittest.TestCase):
    def test_stack_has_no_published_ports_secrets_or_control_in_report(self):
        root = Path(__file__).resolve().parents[2]
        result = subprocess.run(["docker", "compose", "-f", str(root/"compose.report.yaml"),
                                 "config", "--format", "json"], capture_output=True, text=True,
                                env=dict(os.environ, TAILSCALE_AUTHKEY="config-check-only",
                                         REPORT_ALLOWED_USERS="owner@example.test"), timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        services = json.loads(result.stdout)["services"]
        for name, service in services.items():
            self.assertFalse(service.get("ports"), name)
            self.assertFalse(service.get("privileged"), name)
            self.assertFalse(service.get("devices"), name)
            self.assertFalse(service.get("cap_add"), name)
            self.assertNotEqual(service.get("user"), "0:0", name)
        self.assertNotIn("init-volumes", services)
        self.assertEqual(services["api"]["network_mode"], "service:tailscale")
        for name in ("api", "scheduler"):
            env = services[name]["environment"]
            self.assertEqual(env["SOLAX_CONTROL_ENABLED"], "0")
            self.assertFalse(set(env) & {"SOLAX_USERNAME", "SOLAX_PASSWORD", "SOLAX_CDP_URL", "TS_AUTHKEY"})
            self.assertEqual({v["target"] for v in services[name]["volumes"]}, {"/app/state"})
        self.assertEqual(services["tailscale"]["environment"]["TS_USERSPACE"], "true")
        serve = json.loads((root/"deploy/tailscale/serve.json").read_text())
        self.assertTrue(all(value is False for value in serve["AllowFunnel"].values()))
