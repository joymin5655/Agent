#!/usr/bin/env python3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

INFRA = Path(__file__).resolve().parents[1] / "infra"
sys.path.insert(0, str(INFRA))
from continuity_hook import handle
from continuity_store import ContinuityStore


class HookTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.config = {"state_dir": str(self.root / "state"), "managed_roots": [str(self.repo)],
                       "handoff_dir": str(self.root / "handoff"), "guard_checkouts": True}

    def tearDown(self):
        self.temp.cleanup()

    def event(self, event, sid="native-one", **extra):
        return {"hook_event_name": event, "session_id": sid, "cwd": str(self.repo), **extra}

    def test_missing_native_id_does_not_invent_identity(self):
        handle(self.config, "codex", {"hook_event_name": "SessionStart", "cwd": str(self.repo)})
        self.assertFalse((self.root / "state").exists())

    def test_stop_is_checkpoint_not_completed_or_ended(self):
        handle(self.config, "codex", self.event("SessionStart"))
        handle(self.config, "codex", self.event("Stop"))
        rows = ContinuityStore(self.root / "state").read()["instances"]
        self.assertEqual(len(rows), 1)
        item = next(iter(rows.values()))
        self.assertNotEqual(item["state"], "ended")
        self.assertEqual(item["turn_state"], "idle")

    def test_competing_physical_checkout_blocks_write(self):
        store = ContinuityStore(self.root / "state")
        other = store.register("claude", "other", str(self.repo))
        store.claim(other["instance_id"])
        out = handle(self.config, "codex", self.event("PreToolUse", tool_name="Edit",
                     tool_input={"file_path": str(self.repo / "file.py")}))
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_different_worktree_remains_independent(self):
        store = ContinuityStore(self.root / "state")
        sibling = self.root / "sibling"
        sibling.mkdir()
        other = store.register("claude", "other", str(sibling), project_root=str(self.repo))
        store.claim(other["instance_id"])
        out = handle(self.config, "codex", self.event("PreToolUse", tool_name="Edit",
                     tool_input={"file_path": str(self.repo / "file.py")}))
        self.assertNotEqual(out.get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

    def test_add_under_missing_parent_still_checks_checkout(self):
        store = ContinuityStore(self.root / "state")
        other = store.register("claude", "other", str(self.repo))
        store.claim(other["instance_id"])
        target = self.repo / "missing" / "nested" / "new.py"
        out = handle(self.config, "codex", self.event("PreToolUse", tool_name="apply_patch",
                     tool_input={"command": "*** Begin Patch\n*** Add File: " + str(target)
                                 + "\n+print('fixture')\n*** End Patch"}))
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_unknown_end_does_not_release_current_owner(self):
        handle(self.config, "codex", self.event("SessionStart"))
        store = ContinuityStore(self.root / "state")
        current = next(iter(store.read()["instances"].values()))
        store.claim(current["instance_id"])
        handle(self.config, "codex", self.event("SessionEnd"))
        self.assertTrue(store.read()["claims"])

    def test_shell_read_does_not_acquire_checkout(self):
        handle(self.config, "codex", self.event("PreToolUse", tool_name="Bash",
                                               tool_input={"command": "git status --short"}))
        self.assertFalse(ContinuityStore(self.root / "state").read()["claims"])

    def test_explicit_end_token_closes_named_instance(self):
        with patch("continuity_hook.process_identity", return_value=(None, None)):
            # Unknown processes deliberately cannot prove a clear is same run.
            handle(self.config, "codex", self.event("SessionStart", source="startup"))
        store = ContinuityStore(self.root / "state")
        iid = next(iter(store.read()["instances"]))
        handle(self.config, "codex", self.event("SessionEnd", continuity_instance_id=iid))
        self.assertEqual(store.read()["instances"][iid]["state"], "ended")

    def test_verified_process_reuses_instance_on_clear(self):
        with patch("continuity_hook.process_identity", return_value=(1234, "fixture-start")), \
             patch("continuity_store.process_evidence", return_value={"liveness": "unknown"}):
            handle(self.config, "codex", self.event("SessionStart", source="startup"))
            handle(self.config, "codex", self.event("SessionStart", source="clear"))
        self.assertEqual(len(ContinuityStore(self.root / "state").read()["instances"]), 1)


if __name__ == "__main__":
    unittest.main()
