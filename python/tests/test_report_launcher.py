"""Exercise the local launcher with fake processes, never Chromium or SolaX."""
import os
from pathlib import Path
import subprocess
import tempfile
import textwrap
import unittest


class LauncherTests(unittest.TestCase):
    def test_report_mode_never_requires_browser_or_serial(self):
        recipe = (Path(__file__).resolve().parents[2]/"justfile").read_text().split("run:\n",1)[1]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root/"python").mkdir()
            (root/"bin").mkdir()
            uv = root/"bin/uv"
            uv.write_text('#!/bin/sh\necho "$*" >> "$LAUNCH_LOG"\nsleep 0.1\n')
            uv.chmod(0o755)
            env = dict(os.environ, PATH=f"{root/'bin'}:{os.environ['PATH']}",
                       LAUNCH_LOG=str(root/"calls"), CHROMIUM="absent-browser",
                       SOLAX_CONTROL_ENABLED="0")
            env.pop("SOLAX_SERIAL", None)
            result = subprocess.run(["bash", "-c", textwrap.dedent(recipe)], cwd=root, env=env,
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("control disabled", result.stdout)
            self.assertFalse((root/"python/state/chromium").exists())
            env["SOLAX_CONTROL_ENABLED"] = "1"
            result = subprocess.run(["bash", "-c", textwrap.dedent(recipe)], cwd=root, env=env,
                                    capture_output=True, text=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("SOLAX_SERIAL", result.stderr)
