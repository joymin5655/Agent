#!/usr/bin/env python3
"""Consumer-root and delayed-native-end regressions, entirely in fixtures."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.repo = Path(self.temp.name)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.native = "native-full-session-without-worktree-name"
        self.env = {**os.environ, "AGENT": "codex", "AGENT_SESSION_ID": self.native}

    def tearDown(self):
        self.temp.cleanup()

    def hook(self, name, event):
        result = subprocess.run(["bash", str(ROOT / "core/hooks" / name)], cwd=self.repo,
                                env=self.env, input=json.dumps({"hook_event_name": event,
                                "session_id": self.native, "cwd": str(self.repo)}),
                                text=True, capture_output=True, timeout=15, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def test_start_and_heartbeat_in_consumer_without_core_directory(self):
        self.hook("agent-session-start.sh", "SessionStart")
        state = self.repo / ".agent/locks/active-sessions.json"
        before = json.loads(state.read_text())
        self.assertEqual([row["session_id"] for row in before["sessions"]], [self.native])
        self.hook("agent-session-heartbeat.sh", "UserPromptSubmit")
        after = json.loads(state.read_text())
        self.assertEqual(len(after["sessions"]), 1)

    def test_delayed_end_does_not_delete_newer_native_registration(self):
        state = self.repo / ".agent/locks/active-sessions.json"
        state.parent.mkdir(parents=True)
        expected = {"sessions": [{"session_id": self.native, "worktree": str(self.repo),
                                   "pid": 0, "instance_id": "new-execution"}],
                    "shared_resource_locks": {"fixture": {"owner": self.native}}}
        state.write_text(json.dumps(expected))
        self.hook("session-close.sh", "SessionEnd")
        self.assertEqual(json.loads(state.read_text()), expected)

    def test_codex_legacy_adapter_passes_full_native_identity(self):
        sys.path.insert(0, str(ROOT / "adapters/codex"))
        from adapter import _run_hook
        script = self.repo / "probe.sh"
        script.write_text('#!/bin/sh\nprintf "%s|%s" "$AGENT" "$AGENT_SESSION_ID"\n')
        script.chmod(0o700)
        code, out, _ = _run_hook(str(script), {"cwd": str(self.repo), "session_id": self.native})
        self.assertEqual((code, out), (0, "codex|" + self.native))

    def test_resource_guard_checks_canonical_instance_not_only_native_id(self):
        sys.path.insert(0, str(ROOT / "core/infra"))
        from continuity_store import ContinuityStore
        config = self.repo / "continuity.json"
        config.write_text(json.dumps({"state_dir": str(self.repo / "common"),
                                       "managed_roots": [str(self.repo)]}))
        store = ContinuityStore(self.repo / "common")
        owner = store.register("codex", self.native, str(self.repo))
        store.claim(owner["instance_id"], "production-db")
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                   "session_id": self.native, "cwd": str(self.repo),
                   "tool_input": {"command": "supabase db push"}}
        command = ["bash", str(ROOT / "core/hooks/r4-mutex-check.sh")]
        env = {**self.env, "CONTINUITY_CONFIG": str(config)}
        result = subprocess.run(command, input=json.dumps(payload), cwd=self.repo, env=env,
                                text=True, capture_output=True, check=False)
        self.assertEqual(json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"], "ask")
        result = subprocess.run(command, input=json.dumps(payload), cwd=self.repo,
                                env={**env, "CONTINUITY_INSTANCE_ID": owner["instance_id"]},
                                text=True, capture_output=True, check=False)
        self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main()
