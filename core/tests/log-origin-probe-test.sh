#!/usr/bin/env bash
# Verify the compact origin probe without running the full security battery.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
python3 - "$REPO_ROOT" <<'PY'
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(sys.argv[1])
BATTERY = ROOT / "core/tests/pre-tool-guard-test.sh"


class OriginProbeTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="log-origin-probe-")
        self.addCleanup(self.temporary.cleanup)
        self.work = pathlib.Path(self.temporary.name)
        for name in ("home", "tmp", "project", "sink"):
            (self.work / name).mkdir()
        # Stop before any full-battery case if a requested compact/invalid mode
        # falls through. This makes the pre-fix failure fast and bounded too.
        startup = self.work / "boundary.sh"
        startup.write_text('''_origin_probe_boundary() {
  case "$1" in
    *'existing rules (regression)'*)
      printf '%s\\n' 'compact request entered the full battery' >&2
      exit 97 ;;
  esac
}
trap '_origin_probe_boundary "$BASH_COMMAND"' DEBUG
''', encoding="utf-8")
        self.env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.work / "home"), "TMPDIR": str(self.work / "tmp"),
            "BASH_ENV": str(startup),
            "AGENT_PROJECT_DIR": str(self.work / "project"),
            "AGENT_GATE_SINK_DIR": str(self.work / "sink"),
            "AGENT_LOG_ORIGIN": "test",
        }

    def run_battery(self, args, script=BATTERY):
        process = subprocess.Popen(
            ["/bin/bash", str(script), *args], env=self.env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, start_new_session=True,
        )
        try:
            stdout, stderr = process.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
            self.fail("compact/invalid-mode fixture exceeded 20 seconds")
        return process.returncode, stdout, stderr

    def records(self):
        path = self.work / "sink/security-violations.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def test_probe_runs_same_case_assertions_and_real_writer(self):
        rc, stdout, stderr = self.run_battery(["--log-origin-probe"])
        self.assertEqual(rc, 0, stdout + stderr)
        self.assertIn("log-origin-probe-secrets", stdout)
        self.assertIn("WHY+FIX present", stdout)
        self.assertNotIn("existing rules (regression)", stdout)
        records = self.records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["origin"], "test")
        self.assertEqual(records[0]["decision"], "deny")

    def test_probe_preserves_writer_origin_sanitization(self):
        self.env["AGENT_LOG_ORIGIN"] = 'te"st\\\n'
        rc, stdout, stderr = self.run_battery(["--log-origin-probe"])
        self.assertEqual(rc, 0, stdout + stderr)
        self.assertEqual(self.records()[0]["origin"], "test")

    def test_unknown_argument_is_rejected_before_full_cases(self):
        rc, stdout, stderr = self.run_battery(["--unknown-probe"])
        self.assertEqual(rc, 2, stdout + stderr)
        self.assertIn("Usage:", stderr)
        self.assertEqual(stdout, "")
        self.assertFalse((self.work / "sink/security-violations.jsonl").exists())

    def test_extra_argument_is_rejected(self):
        rc, stdout, stderr = self.run_battery(["--log-origin-probe", "extra"])
        self.assertEqual(rc, 2, stdout + stderr)
        self.assertIn("Usage:", stderr)
        self.assertEqual(stdout, "")

    def test_guard_failure_keeps_probe_red(self):
        fixture = self.work / "broken-framework"
        tests = fixture / "core/tests"
        hooks = fixture / "core/hooks"
        tests.mkdir(parents=True)
        hooks.mkdir(parents=True)
        shutil.copy2(BATTERY, tests / BATTERY.name)
        # A wrong allow result cannot satisfy the shared run_case deny assertion.
        (hooks / "pre-tool-guard.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        rc, stdout, stderr = self.run_battery(
            ["--log-origin-probe"], script=tests / BATTERY.name,
        )
        self.assertEqual(rc, 1, stdout + stderr)
        self.assertIn("expected=deny got=allow", stdout)

    def test_origin_battery_uses_compact_mode(self):
        rc, stdout, stderr = self.run_battery([], script=ROOT / "core/tests/log-origin-test.sh")
        self.assertEqual(rc, 0, stdout + stderr)
        self.assertIn("pre-tool-guard-log-origin-probe-exit-0", stdout)
        self.assertNotIn("compact request entered the full battery", stderr)


suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
result = unittest.TextTestRunner(verbosity=2).run(suite)
raise SystemExit(0 if result.wasSuccessful() else 1)
PY
