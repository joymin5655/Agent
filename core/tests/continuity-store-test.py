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
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "infra"))
from continuity_store import ContinuityError, ContinuityStore, process_evidence, process_evidence_many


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

    def test_permission_denied_requires_proven_later_start(self) -> None:
        old = "Wed Dec  2 10:58:31 2026"
        later = "Thu Dec 10 22:15:19 2026"
        for expected, observed, state in (
            (old, later, "dead"), (old, old, "unknown"), (later, old, "unknown"),
            (None, later, "unknown"), ("invalid", later, "unknown"),
            (old, "invalid", "unknown"), (old, "", "unknown"),
        ):
            def ps(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                prefix = "123 " if "pid=,lstart=" in command else ""
                return subprocess.CompletedProcess(command, 0, prefix + observed if observed else "", "")
            with self.subTest(expected=expected, observed=observed), patch(
                "continuity_store.os.kill", side_effect=PermissionError()
            ), patch("continuity_store.subprocess.run", side_effect=ps):
                single = process_evidence(123, expected)
                self.assertEqual(state, single["liveness"])
                self.assertEqual([single], process_evidence_many([(123, expected)]))

    def test_permission_denied_and_ps_failure_keep_claim(self) -> None:
        with patch("continuity_store.os.kill", side_effect=PermissionError()), patch(
            "continuity_store.subprocess.run", side_effect=subprocess.TimeoutExpired("ps", 2),
        ):
            pair = (123, "Wed Dec 2 10:58:31 2026")
            self.assertEqual("unknown", process_evidence(*pair)["liveness"])
            self.assertEqual("unknown", process_evidence_many([pair])[0]["liveness"])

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

    def _predecessor_pair(self, **owner_patch: object) -> tuple[dict, dict]:
        """Old instance holding the checkout claim, plus a newer registration."""
        start = process_evidence(os.getpid())["proc_start"]
        old = self.store.register("claude", "native-old", self.checkout, pid=os.getpid(), proc_start=start)
        self.store.claim(old["instance_id"])
        new = self.store.register("claude", "native-new", self.checkout, pid=os.getpid(), proc_start=start)
        with self.store.transaction() as data:
            data["instances"][old["instance_id"]]["created_at"] = "2026-11-27T00:00:00+00:00"
            data["instances"][old["instance_id"]].update(owner_patch)
            data["instances"][new["instance_id"]]["created_at"] = "2026-11-27T00:05:00+00:00"
        return old, new

    def _claim_with_alive_owner(self, new: dict) -> dict:
        alive = {"liveness": "alive", "proc_start": None, "reason": "start_matches"}
        with patch("continuity_store.process_evidence", return_value=alive):
            return self.store.claim(new["instance_id"])

    def test_same_process_idle_predecessor_hands_over_only_the_checkout_claim(self) -> None:
        old, new = self._predecessor_pair()
        self.store.claim(old["instance_id"], "shared:other")
        claim = self._claim_with_alive_owner(new)
        claims = self.store.read()["claims"]
        self.assertEqual(new["instance_id"], claim["owner_instance_id"])
        self.assertEqual(new["instance_id"], claims[claim["resource"]]["owner_instance_id"])
        self.assertEqual(old["instance_id"], claims["shared:other"]["owner_instance_id"])
        self.assertEqual("active", self.store.read()["instances"][old["instance_id"]]["state"])

    def test_same_process_running_predecessor_keeps_its_claim(self) -> None:
        for state in ("running", "blocked"):
            with self.subTest(turn_state=state):
                self.setUp()
                _, new = self._predecessor_pair(turn_state=state)
                with self.assertRaises(ContinuityError):
                    self._claim_with_alive_owner(new)

    def test_same_pid_different_or_missing_start_keeps_claim(self) -> None:
        for patch_values in ({"proc_start": "Tue Nov 28 00:00:00 2026"}, {"proc_start": None}):
            with self.subTest(patch_values=patch_values):
                self.setUp()
                _, new = self._predecessor_pair(**patch_values)
                with self.assertRaises(ContinuityError):
                    self._claim_with_alive_owner(new)
        self.setUp()
        _, new = self._predecessor_pair()
        with self.store.transaction() as data:
            data["instances"][new["instance_id"]]["proc_start"] = None
        with self.assertRaises(ContinuityError):
            self._claim_with_alive_owner(new)

    def test_other_live_process_keeps_claim(self) -> None:
        _, new = self._predecessor_pair(pid=os.getpid() + 1)
        with self.assertRaises(ContinuityError):
            self._claim_with_alive_owner(new)

    def test_other_runtime_keeps_claim(self) -> None:
        _, new = self._predecessor_pair(runtime="codex")
        with self.assertRaises(ContinuityError):
            self._claim_with_alive_owner(new)

    def test_codex_same_process_is_not_handed_over(self) -> None:
        old, new = self._predecessor_pair()
        with self.store.transaction() as data:
            data["instances"][old["instance_id"]]["runtime"] = "codex"
            data["instances"][new["instance_id"]]["runtime"] = "codex"
        with self.assertRaises(ContinuityError):
            self._claim_with_alive_owner(new)

    def test_overlapping_parent_claim_is_not_handed_over(self) -> None:
        old, _ = self._predecessor_pair()
        child_dir = self.checkout / "nested"
        child_dir.mkdir()
        start = process_evidence(os.getpid())["proc_start"]
        child = self.store.register("claude", "native-child", child_dir, pid=os.getpid(), proc_start=start)
        with self.store.transaction() as data:
            data["instances"][child["instance_id"]]["created_at"] = "2026-11-27T00:10:00+00:00"
        with self.assertRaises(ContinuityError):
            self._claim_with_alive_owner(child)
        self.assertEqual(old["instance_id"], next(iter(self.store.read()["claims"].values()))["owner_instance_id"])

    def test_unconfirmed_liveness_keeps_claim(self) -> None:
        _, new = self._predecessor_pair()
        unknown = {"liveness": "unknown", "proc_start": None, "reason": "ps_timeout"}
        with patch("continuity_store.process_evidence", return_value=unknown):
            with self.assertRaises(ContinuityError):
                self.store.claim(new["instance_id"])

    def test_same_second_or_unparseable_created_at_keeps_claim(self) -> None:
        for owner_created in ("2026-11-27T00:05:00+00:00", "yesterday", "2026-11-27T00:00:00", None):
            with self.subTest(owner_created=owner_created):
                self.setUp()
                _, new = self._predecessor_pair(created_at=owner_created)
                with self.assertRaises(ContinuityError):
                    self._claim_with_alive_owner(new)

    def test_missing_native_session_id_keeps_claim(self) -> None:
        for owner_native in (None, ""):
            with self.subTest(owner_native=owner_native):
                self.setUp()
                _, new = self._predecessor_pair(native_id=owner_native)
                with self.assertRaises(ContinuityError):
                    self._claim_with_alive_owner(new)

    def test_same_native_session_or_newer_owner_keeps_claim(self) -> None:
        _, new = self._predecessor_pair(native_id="native-new")
        with self.assertRaises(ContinuityError):
            self._claim_with_alive_owner(new)
        self.setUp()
        _, new = self._predecessor_pair(created_at="2026-11-27T01:00:00+00:00")
        with self.assertRaises(ContinuityError):
            self._claim_with_alive_owner(new)

    def test_same_instance_reclaim_is_unchanged(self) -> None:
        old, _ = self._predecessor_pair()
        again = self.store.claim(old["instance_id"])
        self.assertEqual(old["instance_id"], again["owner_instance_id"])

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

    # --- prune: archive stopped, long-inactive instances -------------------------------------

    def _aged(self, native: str, days: float, pid: int | None = None, runtime: str = "codex",
              **extra: object) -> str:
        row = self.store.register(runtime, native, self.checkout)
        stamp = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        with self.store.transaction() as data:
            data["instances"][row["instance_id"]].update(pid=pid, last_seen_at=stamp, **extra)
        return row["instance_id"]

    def _prune(self, liveness: dict[int, str], keep: set[str] = frozenset(), **kwargs: object) -> dict:
        def observe(pairs: list[tuple[int | None, str | None]]) -> list[dict[str, object]]:
            return [{"liveness": liveness.get(pid, "unknown"), "proc_start": None, "reason": "test"}
                    for pid, _ in pairs]
        with patch("continuity_store.process_evidence_many", side_effect=observe):
            return self.store.prune(lambda: set(keep), days=7, unverified_days=14, **kwargs)

    def _archived(self) -> list[dict]:
        rows = []
        for path in sorted((self.root / "archive").glob("instances-*.jsonl")):
            rows += [json.loads(line) for line in path.read_text().splitlines()]
        return rows

    def test_prune_archives_only_stopped_unreferenced_instances(self) -> None:
        dead_old = self._aged("dead-old", 8, pid=901)
        dead_recent = self._aged("dead-recent", 3, pid=902)
        live_claude = self._aged("live-claude", 30, pid=903, runtime="claude")
        live_codex_old = self._aged("live-codex-old", 15, pid=904)
        live_codex_young = self._aged("live-codex-young", 10, pid=905)
        unknown_old = self._aged("unknown-old", 15)
        unknown_young = self._aged("unknown-young", 10)
        owner = self._aged("task-owner", 30, pid=906)
        result = self._prune({901: "dead", 902: "dead", 903: "alive", 904: "alive", 905: "alive",
                              906: "dead"}, keep={owner})
        left = set(self.store.read()["instances"])
        archived = {row["instance_id"] for row in self._archived()}
        self.assertEqual({dead_old, live_codex_old, unknown_old}, archived)
        self.assertEqual({dead_recent, live_claude, live_codex_young, unknown_young, owner}, left)
        self.assertEqual(3, result["archived"])
        self.assertEqual(5, result["remaining"])
        self.assertTrue(all(row.get("archived_at") for row in self._archived()))

    def test_prune_keeps_claim_owners_and_parents_of_remaining_instances(self) -> None:
        claimant = self._aged("claimant", 30, pid=911)
        with self.store.transaction() as data:
            data["claims"]["shared:x"] = {"owner_instance_id": claimant, "resource": "shared:x"}
        parent = self._aged("parent-native", 30, pid=912)
        self._aged("child", 1, pid=913, parent_id="parent-native")
        self._prune({911: "dead", 912: "dead", 913: "alive"})
        self.assertIn(claimant, self.store.read()["instances"])
        self.assertIn(parent, self.store.read()["instances"])

    def test_prune_dry_run_changes_nothing(self) -> None:
        self._aged("dead-old", 8, pid=921)
        stale = self.root / ".state-leftover"
        stale.write_text("{}")
        os.utime(stale, (time.time() - 7200, time.time() - 7200))
        before = {p.name: p.read_bytes() for p in self.root.iterdir() if p.is_file()}
        result = self._prune({921: "dead"}, dry_run=True)
        self.assertEqual(1, result["archived"])
        self.assertEqual([".state-leftover"], result["stale_temporaries"])
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.root.iterdir() if p.is_file()})
        self.assertFalse((self.root / "archive").exists())

    def test_prune_removes_only_old_temporaries(self) -> None:
        self.register()
        old, fresh = self.root / ".state-old", self.root / ".notice-lock-fresh"
        marker_temp, other = self.root / ".prune-old", self.root / "keep-me"
        for path in (old, fresh, marker_temp, other):
            path.write_text("x")
        for path in (old, marker_temp, other):
            os.utime(path, (time.time() - 7200, time.time() - 7200))
        result = self._prune({})
        self.assertEqual([".prune-old", ".state-old"], result["stale_temporaries"])
        self.assertFalse(old.exists() or marker_temp.exists())
        self.assertTrue(fresh.exists() and other.exists())

    def test_prune_keeps_instance_seen_again_during_observation(self) -> None:
        moved = self._aged("moved", 30, pid=931)

        def observe(pairs: list[tuple[int | None, str | None]]) -> list[dict[str, object]]:
            with self.store.transaction() as data:
                data["instances"][moved]["last_seen_at"] = datetime.now(timezone.utc).isoformat()
            return [{"liveness": "dead", "proc_start": None, "reason": "test"} for _ in pairs]
        with patch("continuity_store.process_evidence_many", side_effect=observe):
            result = self.store.prune(set, days=7, unverified_days=14)
        self.assertEqual(0, result["archived"])
        self.assertIn(moved, self.store.read()["instances"])

    def test_prune_reads_owners_after_observation_under_the_lock(self) -> None:
        late_owner = self._aged("late-owner", 30, pid=941)
        owners: set[str] = set()

        def observe(pairs: list[tuple[int | None, str | None]]) -> list[dict[str, object]]:  # a task names this instance after the unlocked snapshot was taken
            owners.add(late_owner)
            return [{"liveness": "dead", "proc_start": None, "reason": "test"} for _ in pairs]
        with patch("continuity_store.process_evidence_many", side_effect=observe):
            result = self.store.prune(lambda: set(owners), days=7, unverified_days=14)
        self.assertEqual(0, result["archived"])
        self.assertIn(late_owner, self.store.read()["instances"])

    def test_prune_rejects_nonpositive_thresholds(self) -> None:
        for days, unverified in ((0, 14), (7, 0), (True, 14)):
            with self.subTest(days=days, unverified=unverified), self.assertRaises(ContinuityError):
                self.store.prune(set, days=days, unverified_days=unverified)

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
