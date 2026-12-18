#!/usr/bin/env python3
import json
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
        self.root = Path(self.temp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.config = {"state_dir": str(self.root / "state"), "managed_roots": [str(self.repo)],
                       "handoff_dir": str(self.root / "handoff"), "guard_checkouts": True}

    def tearDown(self):
        self.temp.cleanup()

    def event(self, event, sid="native-one", **extra):
        return {"hook_event_name": event, "session_id": sid, "cwd": str(self.repo), **extra}

    def test_outside_session_is_ignored_by_default(self):
        event = self.event("SessionStart", cwd=str(self.root))
        self.assertEqual(handle(self.config, "codex", event), {})
        self.assertFalse((self.root / "state").exists())

    def test_opt_in_observes_home_lifecycle_without_claiming_home(self):
        self.config["observe_all_sessions"] = True
        for event in ("SessionStart", "UserPromptSubmit", "Stop"):
            handle(self.config, "codex", self.event(event, cwd=str(self.root)))
        state = ContinuityStore(self.root / "state").read()
        self.assertEqual(len(state["instances"]), 1)
        instance = next(iter(state["instances"].values()))
        self.assertEqual(instance["checkout"], str(self.root))
        self.assertEqual(instance["turn_state"], "idle")
        self.assertFalse(state["claims"])

    def test_home_chat_managed_edit_still_checks_peer_claim(self):
        store = ContinuityStore(self.root / "state")
        peer = store.register("claude", "other", str(self.repo))
        store.claim(peer["instance_id"])
        for observe in (False, True):
            self.config["observe_all_sessions"] = observe
            out = handle(self.config, "codex", self.event("PreToolUse", cwd=str(self.root),
                         tool_name="Edit", tool_input={"file_path": str(self.repo / "file.py")}))
            self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(set(store.read()["claims"]), {"checkout:" + str(self.repo)})

    def test_outside_edit_and_shell_do_not_acquire_home_checkout(self):
        self.config.update(observe_all_sessions=True, guard_shell_commands=True)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        for tool, args in (("Edit", {"file_path": str(self.root / "outside.py")}),
                           ("Bash", {"command": "touch outside.py", "workdir": str(self.root)})):
            handle(self.config, "codex", self.event("PreToolUse", cwd=str(self.root),
                   tool_name=tool, tool_input=args))
        self.assertFalse(ContinuityStore(self.root / "state").read()["claims"])

    def test_managed_subdirectory_never_claims_parent_git_checkout(self):
        self.config["observe_all_sessions"] = True
        managed = self.root / "managed"
        managed.mkdir()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        self.config["managed_roots"] = [str(managed)]
        handle(self.config, "codex", self.event("PreToolUse", cwd=str(self.root),
               tool_name="Edit", tool_input={"file_path": str(managed / "file.py")}))
        self.assertFalse(ContinuityStore(self.root / "state").read()["claims"])

    def test_precompact_captures_home_session_without_ending_turn(self):
        self.config.update(observe_all_sessions=True, auto_capture=True,
                           brain_dir=str(self.root / "brain"),
                           capture_state_dir=str(self.root / "capture-state"))
        transcript = self.root / "rollout.jsonl"
        rows = [{"type": "session_meta", "payload": {"id": "native-one"}},
                {"type": "response_item", "payload": {"type": "message", "role": "user",
                 "content": [{"type": "input_text", "text": "Before compaction Bearer fixture-secret-value"}]}}]
        transcript.write_text("".join(json.dumps(row) + "\n" for row in rows))
        before = transcript.read_bytes()
        handle(self.config, "codex", self.event("PreCompact", cwd=str(self.root),
               transcript_path=str(transcript)))
        state = ContinuityStore(self.root / "state").read()
        instance = next(iter(state["instances"].values()))
        self.assertEqual(instance["turn_state"], "running")
        self.assertEqual(instance["state"], "active")
        self.assertFalse(state["claims"])
        captures = list((self.root / "brain/raw/transcripts").rglob("*.md"))
        self.assertTrue(captures)
        text = "".join(path.read_text() for path in captures)
        self.assertIn("Before compaction", text)
        self.assertNotIn("fixture-secret-value", text)
        self.assertIn("[REDACTED:authorization]", text)
        self.assertEqual(transcript.read_bytes(), before)

    def test_capture_failure_reports_unverified_without_raw_outputs(self):
        self.config.update(observe_all_sessions=True, auto_capture=True,
                           brain_dir=str(self.root / "brain"),
                           redact_module=str(self.root / "missing-redactor.py"))
        transcript = self.root / "rollout.jsonl"
        transcript.write_text('{"type":"session_meta","payload":{"id":"native-one"}}\n')
        for event in ("Stop", "PreCompact"):
            out = handle(self.config, "codex", self.event(event, cwd=str(self.root),
                         transcript_path=str(transcript)))
            self.assertIn("No successful capture is claimed", str(out))
        self.assertFalse((self.root / "brain").exists())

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
