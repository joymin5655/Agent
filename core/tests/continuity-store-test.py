#!/usr/bin/env python3
"""Behavioral and process-concurrency tests for continuity ownership."""
from __future__ import annotations

import json
import multiprocessing
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "infra"))
from continuity_store import ContinuityError, ContinuityStore, process_evidence


def contend(root: str, instance_id: str, barrier: object, queue: object) -> None:
    store = ContinuityStore(root)
    barrier.wait()
    try:
        store.claim(instance_id)
        queue.put("claimed")
    except ContinuityError:
        queue.put("refused")


class StoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / "store"
        self.store = ContinuityStore(self.root)
        self.checkout = self.base / "repo"
        self.checkout.mkdir()

    def register(self, native: str = "native-a", **kwargs: object) -> dict:
        return self.store.register("codex", native, self.checkout, **kwargs)

    def test_nonexistent_queries_do_not_create_anything(self) -> None:
        self.assertFalse(self.root.exists())
        self.assertEqual({}, self.store.read()["instances"])
        self.assertEqual([], self.store.status()["sessions"])
        self.assertFalse(self.root.exists())

    def test_existing_queries_do_not_change_bytes_or_metadata(self) -> None:
        self.register()
        before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.root.iterdir()}
        self.store.read()
        self.store.status()
        after = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.root.iterdir()}
        self.assertEqual(before, after)

    def test_register_keeps_full_identity_and_parent(self) -> None:
        full = "thread_a_long_full_native_identifier_123456789"
        row = self.store.register("claude", full, self.checkout, parent_id="parent-full-id")
        self.assertEqual(row["native_id"], full)
        self.assertEqual(row["parent_id"], "parent-full-id")
        self.assertEqual(row["runtime"], "claude")
        self.assertEqual(row["state"], "active")

    def test_explicit_registration_reuses_instance_only_for_same_identity(self) -> None:
        row = self.register()
        reused = self.register(instance_id=row["instance_id"])
        self.assertEqual(row["instance_id"], reused["instance_id"])
        with self.assertRaises(ContinuityError):
            self.register("different-native", instance_id=row["instance_id"])
        self.assertEqual(1, len(self.store.read()["instances"]))

    def test_resumed_registration_does_not_erase_live_or_unknown_claims(self) -> None:
        old = self.register()
        self.store.claim(old["instance_id"])
        new = self.register()
        self.assertNotEqual(old["instance_id"], new["instance_id"])
        with self.assertRaises(ContinuityError):
            self.store.claim(new["instance_id"])
        self.assertEqual("active", self.store.read()["instances"][old["instance_id"]]["state"])

    def test_exactly_one_simultaneous_claim_succeeds(self) -> None:
        ids = [self.register(f"native-{i}")["instance_id"] for i in range(6)]
        ctx = multiprocessing.get_context("fork")
        barrier = ctx.Barrier(len(ids))
        queue = ctx.Queue()
        workers = [ctx.Process(target=contend, args=(str(self.root), i, barrier, queue)) for i in ids]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(15)
            self.assertEqual(0, worker.exitcode)
        results = [queue.get(timeout=2) for _ in ids]
        self.assertEqual(1, results.count("claimed"))
        self.assertEqual(5, results.count("refused"))
        self.assertEqual(1, len(self.store.read()["claims"]))

    def test_other_instance_cannot_release_owner_claim(self) -> None:
        left = self.register()
        right = self.register("native-b")
        self.store.claim(left["instance_id"])
        with self.assertRaises(ContinuityError):
            self.store.release(right["instance_id"])
        self.assertEqual(left["instance_id"], next(iter(self.store.read()["claims"].values()))["owner_instance_id"])

    def test_old_instance_cannot_release_new_registration_claim(self) -> None:
        old = self.register()
        self.store.claim(old["instance_id"])
        self.store.release(old["instance_id"])
        self.store.close(old["instance_id"])
        new = self.register()
        self.store.claim(new["instance_id"])
        with self.assertRaises(ContinuityError):
            self.store.release(old["instance_id"])
        with self.assertRaises(ContinuityError):
            self.store.checkpoint(old["instance_id"], summary="stale write")
        self.assertEqual(new["instance_id"], next(iter(self.store.read()["claims"].values()))["owner_instance_id"])

    def test_stale_heartbeat_never_reclaims_unknown_owner(self) -> None:
        left = self.register()
        self.store.claim(left["instance_id"])
        with self.store.transaction() as data:
            data["instances"][left["instance_id"]]["last_seen_at"] = "2000-01-01T00:00:00+00:00"
        right = self.register("native-b")
        with self.assertRaises(ContinuityError):
            self.store.claim(right["instance_id"])
        item = next(s for s in self.store.status()["sessions"] if s["instance_id"] == left["instance_id"])
        self.assertEqual("stale", item["freshness"])
        self.assertEqual("unknown", item["liveness"])

    def test_failed_process_observation_remains_unknown(self) -> None:
        with patch("continuity_store.os.kill", return_value=None), patch(
            "continuity_store.subprocess.run", side_effect=PermissionError("blocked"),
        ):
            self.assertEqual("unknown", process_evidence(123, "old start")["liveness"])

    def test_pid_reuse_is_dead_evidence(self) -> None:
        result = type("Result", (), {"stdout": "Mon Oct 26 00:00:00 2026", "returncode": 0})()
        with patch("continuity_store.os.kill", return_value=None), patch(
            "continuity_store.subprocess.run", return_value=result,
        ):
            self.assertEqual("dead", process_evidence(123, "Sun Oct 25 00:00:00 2026")["liveness"])

    def test_known_dead_owner_can_be_replaced_without_freshness_guess(self) -> None:
        left = self.register()
        self.store.claim(left["instance_id"])
        right = self.register("native-b")
        with self.store.transaction() as data:
            data["instances"][left["instance_id"]]["pid"] = 12345
        with patch("continuity_store.process_evidence", side_effect=lambda pid, expected=None: {
            "liveness": "dead" if pid == 12345 else "unknown", "proc_start": None,
        }):
            self.store.claim(right["instance_id"])
        self.assertEqual(right["instance_id"], next(iter(self.store.read()["claims"].values()))["owner_instance_id"])

    def test_same_logical_path_in_separate_worktrees_is_advisory(self) -> None:
        project = self.base / "project"
        left = self.register(project_root=project)
        other = self.base / "worktree"
        other.mkdir()
        right = self.store.register("claude", "native-b", other, project_root=project)
        self.store.claim(left["instance_id"])
        self.store.claim(right["instance_id"])
        self.store.checkpoint(left["instance_id"], changed_paths=["src/app.py"])
        self.store.checkpoint(right["instance_id"], changed_paths=["src/app.py"])
        status = self.store.status()
        self.assertEqual(2, len(status["claims"]))
        self.assertEqual(["src/app.py"], status["overlaps"][0]["paths"])
        self.assertTrue(status["overlaps"][0]["advisory"])

    def test_physical_symlink_checkout_has_one_claim(self) -> None:
        link = self.base / "alias"
        link.symlink_to(self.checkout, target_is_directory=True)
        left = self.register()
        right = self.store.register("claude", "native-b", link)
        self.store.claim(left["instance_id"])
        with self.assertRaises(ContinuityError):
            self.store.claim(right["instance_id"])

    def test_named_shared_resource_is_global(self) -> None:
        left = self.register()
        right = self.store.register("claude", "native-b", self.base / "other")
        self.store.claim(left["instance_id"], "staging-service")
        with self.assertRaises(ContinuityError):
            self.store.claim(right["instance_id"], "shared:staging-service")

    def test_parent_checkout_claim_blocks_descendant_and_reverse(self) -> None:
        parent = self.register()
        child_dir = self.checkout / "nested"
        child_dir.mkdir()
        child = self.store.register("claude", "native-b", child_dir)
        self.store.claim(parent["instance_id"])
        with self.assertRaises(ContinuityError):
            self.store.claim(child["instance_id"])
        self.store.release(parent["instance_id"])
        self.store.claim(child["instance_id"])
        with self.assertRaises(ContinuityError):
            self.store.claim(parent["instance_id"])

    def test_actual_nested_git_worktree_is_an_independent_checkout(self) -> None:
        subprocess.run(["git", "init", "-q", str(self.checkout)], check=True, capture_output=True)
        child_dir = self.checkout / ".worktrees/topic"
        subprocess.run(
            ["git", "-C", str(self.checkout), "worktree", "add", "--orphan", "-b", "fixture-topic", str(child_dir)],
            check=True, capture_output=True,
        )
        parent = self.register()
        child = self.store.register("claude", "native-b", child_dir, project_root=self.checkout)
        self.store.claim(parent["instance_id"])
        self.store.claim(child["instance_id"])
        self.assertEqual(2, len(self.store.read()["claims"]))

    def test_close_releases_only_own_resources_and_does_not_complete_work(self) -> None:
        left = self.register()
        right = self.register("native-b")
        self.store.claim(left["instance_id"], "left-service")
        self.store.claim(right["instance_id"], "right-service")
        self.store.checkpoint(left["instance_id"], task_id="stable-task", summary="still unfinished")
        self.store.close(left["instance_id"])
        state = self.store.read()
        self.assertEqual(["shared:right-service"], list(state["claims"]))
        self.assertEqual("still unfinished", state["instances"][left["instance_id"]]["summary"])
        self.assertNotIn("completed", state["instances"][left["instance_id"]])
        self.assertEqual("active", state["instances"][right["instance_id"]]["state"])

    def test_checkpoint_cannot_change_identity_or_escape_checkout(self) -> None:
        row = self.register()
        with self.assertRaises(ContinuityError):
            self.store.checkpoint(row["instance_id"], native_id="replaced")
        with self.assertRaises(ContinuityError):
            self.store.checkpoint(row["instance_id"], changed_paths=["../outside.py"])

    def test_failed_transaction_keeps_previous_snapshot(self) -> None:
        self.register()
        before = self.store.state_file.read_bytes()
        with self.assertRaises(RuntimeError), self.store.transaction() as data:
            data["claims"]["test"] = {"owner_instance_id": "bad"}
            raise RuntimeError("cancel")
        self.assertEqual(before, self.store.state_file.read_bytes())

    def test_invalid_json_never_becomes_empty_unlocked_state(self) -> None:
        self.register()
        self.store.state_file.write_text("broken")
        with self.assertRaises(ContinuityError):
            self.store.read()
        with self.assertRaises(ContinuityError):
            self.register("native-b")
        self.assertEqual("broken", self.store.state_file.read_text())

    def test_files_are_private_and_lock_inode_is_stable(self) -> None:
        row = self.register()
        inode = self.store.lock_file.stat().st_ino
        self.store.checkpoint(row["instance_id"], summary="progress")
        self.store.claim(row["instance_id"])
        self.assertEqual(inode, self.store.lock_file.stat().st_ino)
        self.assertEqual(0o600, stat.S_IMODE(self.store.state_file.stat().st_mode))
        self.assertEqual(0o600, stat.S_IMODE(self.store.lock_file.stat().st_mode))

    def test_symlink_or_fifo_state_is_rejected_without_blocking(self) -> None:
        self.root.mkdir()
        source = self.base / "outside.json"
        source.write_text(json.dumps({"schema_version": 1, "instances": {}, "claims": {}, "transfers": {}}))
        self.store.state_file.symlink_to(source)
        with self.assertRaises(ContinuityError):
            self.store.read()
        self.store.state_file.unlink()
        os.mkfifo(self.store.state_file)
        with self.assertRaises(ContinuityError):
            self.store.read()

    def legacy_claim_fixture(self, native: str = "legacy-owner") -> tuple[Path, Path]:
        legacy = self.checkout / ".agent/locks/active-sessions.json"
        legacy.parent.mkdir(parents=True)
        legacy.write_text(json.dumps({
            "sessions": [{"session_id": native, "agent": "codex", "pid": 0}],
            "shared_resource_locks": {"service": {"session_id": native, "claimed_at": "2000-01-01T00:00:00Z"}},
        }))
        config = self.base / "bridge-config.json"
        config.write_text(json.dumps({"state_dir": str(self.root), "managed_roots": [str(self.checkout)]}))
        return legacy, config

    def test_direct_named_claim_cannot_bypass_an_unimported_legacy_owner(self) -> None:
        legacy, config = self.legacy_claim_fixture()
        before = legacy.read_bytes()
        peer = self.register("native-peer")
        with patch.dict(os.environ, {"CONTINUITY_CONFIG": str(config)}), self.assertRaises(ContinuityError):
            self.store.claim(peer["instance_id"], "service")
        self.assertEqual(before, legacy.read_bytes())
        self.assertNotIn("shared:service", self.store.read()["claims"])

    def test_direct_named_claim_imports_matching_legacy_owner_atomically(self) -> None:
        legacy, config = self.legacy_claim_fixture("native-owner")
        before = legacy.read_bytes()
        owner = self.register("native-owner")
        with patch.dict(os.environ, {"CONTINUITY_CONFIG": str(config)}):
            self.store.claim(owner["instance_id"], "service")
        state = self.store.read()
        self.assertEqual(owner["instance_id"], state["claims"]["shared:service"]["owner_instance_id"])
        self.assertTrue(state["legacy_imports"])
        self.assertEqual(before, legacy.read_bytes())

    def test_unrelated_continuity_store_does_not_import_other_configured_state(self) -> None:
        legacy, config = self.legacy_claim_fixture()
        config.write_text(json.dumps({"state_dir": str(self.base / "different-state"),
                                      "managed_roots": [str(self.checkout)]}))
        peer = self.register("native-peer")
        with patch.dict(os.environ, {"CONTINUITY_CONFIG": str(config)}):
            self.store.claim(peer["instance_id"], "service")
        self.assertNotIn("legacy_imports", self.store.read())
        self.assertFalse((self.base / "different-state").exists())
        self.assertTrue(legacy.is_file())


if __name__ == "__main__":
    unittest.main(verbosity=2)
