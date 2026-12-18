#!/usr/bin/env bash
# Adapter/config fixtures only: no model call or native Claude failure canary.
# onFailure:block needs Claude Code >=2.1.295. It does not affect Stop,
# SubagentStop, or background hooks; those registrations stay unchanged.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

python3 - "$REPO_ROOT" <<'PY'
import copy
import json
import pathlib
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(sys.argv[1])
ENFORCING = {
    "pre-tool-guard.sh", "loop-write-guard.py", "floor-guard.py",
    "r4-mutex-check.sh", "context-mode-guard.sh", "check-hardcoding.py",
    "secret-content-scan.py", "r4-file-mutex-check.sh", "tdd-guard.py",
    "spec-gate.py", "supervisor.py", "council-escalation-gate.py",
}
NONBLOCKING_PRE = {"model-routing-advisor.py", "plan-scope-allow.py"}
MANIFESTS = (
    ROOT / "hooks/hooks.json",
    ROOT / "adapters/claude-code/settings.json.template",
)
EVENT = json.dumps({
    "hook_event_name": "PreToolUse", "tool_name": "Bash",
    "tool_input": {"command": "true"}, "session_id": "fixture-session",
})


def policy_errors(document):
    errors = []
    enforced = 0
    for event, groups in document["hooks"].items():
        for group in groups:
            for handler in group.get("hooks", []):
                name = pathlib.Path(shlex.split(handler["command"])[-1]).name
                label = f"{event}:{group.get('matcher', '*')}:{name}"
                required = event == "PreToolUse" and name in ENFORCING
                if event == "PreToolUse" and name not in ENFORCING | NONBLOCKING_PRE:
                    errors.append(f"{label}: unclassified failure policy")
                if required:
                    enforced += 1
                    if handler.get("onFailure") != "block":
                        errors.append(f"{label}: missing onFailure:block")
                    if handler.get("async") or handler.get("asyncRewake"):
                        errors.append(f"{label}: enforcement cannot run in background")
                elif "onFailure" in handler:
                    errors.append(f"{label}: observer/allow-only event must retain its default")
    if enforced != 15:
        errors.append(f"expected 15 enforcing registrations, found {enforced}")
    return errors


class AdapterFailureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix="claude-hook-failure-")
        cls.fixture = pathlib.Path(cls.temporary.name)
        cls.hooks = cls.fixture / "core/hooks"
        cls.hooks.mkdir(parents=True)
        cls.adapter = cls.fixture / "adapters/claude-code/adapter.sh"
        cls.adapter.parent.mkdir(parents=True)
        shutil.copy2(ROOT / "adapters/claude-code/adapter.sh", cls.adapter)

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def hook(self, name, body, executable=True):
        target = self.hooks / name
        target.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        target.chmod(0o700 if executable else 0o600)
        return name

    def run_hook(self, name, event=EVENT, timeout=3):
        return subprocess.run(
            ["/bin/bash", str(self.adapter), name], input=event,
            capture_output=True, text=True, timeout=timeout, check=False,
        )

    def test_missing_target_reports_error_instead_of_success(self):
        result = self.run_hook("missing-required.sh")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("missing-required.sh", result.stderr)
        self.assertIn("missing or not executable", result.stderr)

    def test_nonexecutable_target_reports_error(self):
        name = self.hook("not-executable.sh", "exit 0\n", executable=False)
        result = self.run_hook(name)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("missing or not executable", result.stderr)

    def test_success_preserves_stdin_and_stdout(self):
        result = self.run_hook(self.hook("echo.sh", "cat\n"))
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, EVENT, ""))

    def test_process_failure_reaches_native_failure_policy(self):
        result = self.run_hook(self.hook("crash.sh", "echo fixture-error >&2\nexit 7\n"))
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.stdout, "")
        self.assertIn("fixture-error", result.stderr)

    def test_invalid_json_reaches_native_output_validation(self):
        result = self.run_hook(self.hook("invalid.sh", "printf '{'\n"))
        self.assertEqual((result.returncode, result.stdout), (0, "{"))
        with self.assertRaises(json.JSONDecodeError):
            json.loads(result.stdout)

    def test_timeout_is_not_converted_to_success(self):
        name = self.hook("slow.sh", "exec /bin/sleep 5\n")
        with self.assertRaises(subprocess.TimeoutExpired):
            self.run_hook(name, timeout=0.2)

    def test_observer_error_is_not_synthesized_as_a_block_decision(self):
        result = self.run_hook("missing-observer.sh", '{"hook_event_name":"Stop"}')
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("missing-observer.sh", result.stderr)

    def test_intentional_exit_two_is_preserved(self):
        result = self.run_hook(self.hook("deny.sh", "echo fixture-deny >&2\nexit 2\n"))
        self.assertEqual(result.returncode, 2)
        self.assertIn("fixture-deny", result.stderr)


class RegistrationPolicyTest(unittest.TestCase):
    def test_both_delivery_paths_classify_failures(self):
        for manifest in MANIFESTS:
            with self.subTest(manifest=manifest.relative_to(ROOT)):
                errors = policy_errors(json.loads(manifest.read_text(encoding="utf-8")))
                self.assertEqual(errors, [])

    def test_removing_required_policy_is_detected(self):
        document = json.loads(MANIFESTS[0].read_text(encoding="utf-8"))
        document["hooks"]["PreToolUse"][0]["hooks"][0].pop("onFailure", None)
        self.assertTrue(any("missing onFailure" in error for error in policy_errors(document)))

    def test_advisory_allow_only_and_stop_mutants_are_rejected(self):
        original = json.loads(MANIFESTS[0].read_text(encoding="utf-8"))
        for event, name in (
            ("PreToolUse", "model-routing-advisor.py"),
            ("PreToolUse", "plan-scope-allow.py"),
            ("Stop", "session-quality-gate.py"),
            ("SubagentStop", "model-routing-observer.py"),
        ):
            with self.subTest(event=event, name=name):
                document = copy.deepcopy(original)
                for group in document["hooks"][event]:
                    for handler in group["hooks"]:
                        if handler["command"].endswith(" " + name):
                            handler["onFailure"] = "block"
                self.assertTrue(any("retain its default" in error
                                    for error in policy_errors(document)))

    def test_background_enforcement_mutants_are_rejected(self):
        original = json.loads(MANIFESTS[0].read_text(encoding="utf-8"))
        for field in ("async", "asyncRewake"):
            with self.subTest(field=field):
                document = copy.deepcopy(original)
                document["hooks"]["PreToolUse"][0]["hooks"][0][field] = True
                self.assertTrue(any("background" in error for error in policy_errors(document)))


suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
result = unittest.TextTestRunner(verbosity=2).run(suite)
print("Scope: adapter/config fixtures; native Claude onFailure canary remains unverified.")
raise SystemExit(0 if result.wasSuccessful() else 1)
PY
