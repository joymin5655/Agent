#!/usr/bin/env python3
"""Compatibility tests for the legacy shell/Python coordination facade."""
from __future__ import annotations

import json
import multiprocessing
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

INFRA = Path(__file__).resolve().parents[1] / "infra"
sys.path.insert(0, str(INFRA))
from continuity_store import ContinuityError, ContinuityStore  # noqa: E402
from session_store import SessionStore  # noqa: E402


def claim_worker(root: str, owner: str, shell: bool, barrier: object, queue: object) -> None:
    barrier.wait()
    if shell:
        result = subprocess.run(
            ["bash", str(INFRA / "agent-session.sh"), "claim", "one-resource"],
            cwd=root, env={**os.environ, "AGENT": "codex", "AGENT_SESSION_ID": owner},
            capture_output=True, text=True, check=False,
        )
        queue.put(result.returncode == 0)
    else:
        queue.put(SessionStore(Path(root)).claim_resource("one-resource", owner))


def bridged_worker(root: str, state_dir: str, native: str, instance: str,
                   shell: bool, barrier: object, queue: object) -> None:
    barrier.wait()
    if shell:
        result = subprocess.run(
            ["bash", str(INFRA / "agent-session.sh"), "claim", "one-resource"],
            cwd=root, env={**os.environ, "AGENT": "codex", "AGENT_SESSION_ID": native},
            capture_output=True, text=True, check=False,
        )
        queue.put(result.returncode == 0)
    else:
        try:
            ContinuityStore(state_dir).claim(instance, "one-resource")
            queue.put(True)
        except ContinuityError:
            queue.put(False)


class LegacyStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "repo"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True, capture_output=True)
        self.store = SessionStore(self.root)

    def shell(self, *args: str, native: str = "native-full-id") -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(INFRA / "agent-session.sh"), *args], cwd=self.root,
            env={**os.environ, "AGENT": "codex", "AGENT_SESSION_ID": native},
            capture_output=True, text=True, check=False,
        )

    def test_python_and_shell_queries_leave_nonexistent_store_absent(self) -> None:
        self.assertEqual([], self.store.list_active())
        self.assertEqual({}, self.store.dashboard()["shared_resource_locks"])
        for args in (("list",), ("who-claims", "one-resource"), ("dashboard", "--format=json")):
            result = self.shell(*args)
            self.assertEqual(0, result.returncode, result.stderr)
        self.assertFalse((self.root / ".agent").exists())
        self.assertFalse((self.root / ".worktrees").exists())

    def test_lock_folder_stays_out_of_git_whichever_writer_comes_first(self) -> None:
        writers = {
            "state": lambda store: store.ensure(),
            "feed": lambda store: store.append_event({"event": "started", "session_id": "s-1"}),
        }
        for name, write in writers.items():
            with self.subTest(name):
                root = Path(self.tmp.name) / name
                subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True)
                write(SessionStore(root))
                status = subprocess.run(["git", "status", "--porcelain", "-uall"], cwd=root,
                                        capture_output=True, text=True, check=True)
                self.assertEqual("", status.stdout)

    def test_lock_folder_ignore_file_is_not_written_through_a_link(self) -> None:
        outside = Path(self.tmp.name) / "outside"
        self.store.lock_dir.mkdir(parents=True)
        (self.store.lock_dir / ".gitignore").symlink_to(outside)
        self.store.ensure()
        self.assertFalse(outside.exists())

    def test_mixed_python_shell_claims_have_exactly_one_winner(self) -> None:
        ctx = multiprocessing.get_context("fork")
        barrier, queue = ctx.Barrier(6), ctx.Queue()
        workers = [ctx.Process(target=claim_worker, args=(str(self.root), f"native-{i}", bool(i % 2), barrier, queue)) for i in range(6)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(15)
            self.assertEqual(0, worker.exitcode)
        results = [queue.get(timeout=2) for _ in workers]
        self.assertEqual(1, results.count(True))
        claim = self.store._read()["shared_resource_locks"]["one-resource"]
        self.assertEqual(claim["owner"], claim["session_id"])

    def test_peer_release_is_refused_by_shell_and_python(self) -> None:
        self.assertTrue(self.store.claim_resource("one-resource", "native-owner"))
        self.assertFalse(self.store.release_resource("one-resource", "native-peer"))
        result = self.shell("release", "one-resource", native="native-peer")
        self.assertEqual(1, result.returncode)
        self.assertIn("one-resource", self.store._read()["shared_resource_locks"])
        result = self.shell("release", "one-resource", native="native-owner")
        self.assertEqual(0, result.returncode, result.stderr)

    def test_legacy_owner_wire_shape_is_supported(self) -> None:
        with self.store.transaction() as data:
            data["shared_resource_locks"]["old-resource"] = {"session_id": "native-owner", "claimed_at": "2000-01-01T00:00:00Z"}
        self.assertFalse(self.store.claim_resource("old-resource", "native-peer"))
        self.assertFalse(self.store.release_resource("old-resource", "native-peer"))
        self.assertTrue(self.store.release_resource("old-resource", "native-owner"))

    def test_freshness_does_not_remove_unknown_owners(self) -> None:
        with self.store.transaction() as data:
            data["sessions"] = [{"session_id": "native-owner", "pid": 0,
                                 "worktree": str(self.root / "missing"),
                                 "heartbeat_at": "2000-01-01T00:00:00Z"}]
            data["shared_resource_locks"]["old-resource"] = {"owner": "native-owner", "claimed_at": "2000-01-01T00:00:00Z"}
        self.assertEqual(0, self.store.gc())
        self.assertEqual(1, len(self.store.list_active()))
        result = self.shell("gc")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(1, len(self.store._read()["sessions"]))
        self.assertIn("old-resource", self.store._read()["shared_resource_locks"])

    def test_gc_removes_only_demonstrably_dead_owner_and_its_claim(self) -> None:
        with self.store.transaction() as data:
            data["sessions"] = [{"session_id": "known-dead", "pid": 12345},
                                {"session_id": "unknown", "pid": 0}]
            data["shared_resource_locks"] = {
                "dead-resource": {"owner": "known-dead"},
                "unknown-resource": {"owner": "unknown"},
                "unmapped-resource": {"owner": "not-in-registry"},
            }
        with patch("session_store.process_liveness", side_effect=lambda pid, start=None: "dead" if pid == 12345 else "unknown"):
            self.assertEqual(1, self.store.gc())
        self.assertEqual(["unknown"], [s["session_id"] for s in self.store._read()["sessions"]])
        self.assertEqual({"unknown-resource", "unmapped-resource"}, set(self.store._read()["shared_resource_locks"]))

    def test_native_session_id_is_not_replaced_by_worktree_name(self) -> None:
        worktree = self.root / ".worktrees" / "claude-topic"
        subprocess.run(["git", "worktree", "add", "--orphan", "-b", "fixture-topic", str(worktree)], cwd=self.root, capture_output=True, check=True)
        result = subprocess.run(
            ["bash", str(INFRA / "agent-session.sh"), "register-cwd"], cwd=worktree,
            env={**os.environ, "AGENT": "codex", "AGENT_SESSION_ID": "native-full-stable-id"},
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        row = self.store._read()["sessions"][0]
        self.assertEqual("native-full-stable-id", row["session_id"])
        self.assertEqual("codex", row["agent"])

    def test_jq_and_python_mutations_preserve_each_others_fields(self) -> None:
        with self.store.transaction() as data:
            data["sessions"] = [{"session_id": "native-full-id", "pid": 0}]
        result = self.shell("heartbeat")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertTrue(self.store.update_session("native-full-id", {"last_summary": "retained"}))
        result = self.shell("heartbeat")
        self.assertEqual(0, result.returncode, result.stderr)
        row = self.store._read()["sessions"][0]
        self.assertEqual("retained", row["last_summary"])
        self.assertIn("heartbeat_at", row)

    def test_corrupt_state_is_not_treated_as_empty(self) -> None:
        self.store.ensure()
        self.store.lock_file.write_text("broken")
        with self.assertRaises(ValueError):
            self.store.claim_resource("one-resource", "native-owner")
        self.assertEqual("broken", self.store.lock_file.read_text())

    def test_query_does_not_initialize_or_rotate_feed(self) -> None:
        self.store.ensure()
        self.store.feed_file.write_text(json.dumps({"event": "intent", "session_id": "x"}) + "\n")
        before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.store.lock_dir.iterdir()}
        self.store.dashboard()
        self.store.tail_feed()
        after = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.store.lock_dir.iterdir()}
        self.assertEqual(before, after)
        self.assertFalse(self.store.archive_dir.exists())

    def configure_bridge(self, managed: Path | None = None) -> tuple[Path, ContinuityStore]:
        config = Path(self.tmp.name) / "continuity.json"
        state_dir = Path(self.tmp.name) / "canonical-state"
        config.write_text(json.dumps({"state_dir": str(state_dir),
                                      "managed_roots": [str(managed or self.root)]}))
        return config, ContinuityStore(state_dir)

    def test_canonical_claim_is_seen_by_legacy_and_peer_release_is_refused(self) -> None:
        config, common = self.configure_bridge()
        owner = common.register("codex", "native-owner", self.root)
        peer = common.register("codex", "native-peer", self.root)
        common.claim(owner["instance_id"], "one-resource")
        with patch.dict(os.environ, {"CONTINUITY_CONFIG": str(config), "AGENT": "codex"}):
            self.assertFalse(self.store.claim_resource("one-resource", "native-peer"))
            self.assertFalse(self.store.release_resource("one-resource", "native-peer"))
            self.assertEqual("native-owner", self.store.get_resource("one-resource")["session_id"])
            self.assertEqual(1, self.shell("claim", "one-resource", native="native-peer").returncode)
            self.assertTrue(self.store.release_resource("one-resource", "native-owner"))
            self.assertIsNone(self.store.get_resource("one-resource"))
        self.assertIn(peer["instance_id"], common.read()["instances"])
        self.assertFalse(self.store.lock_file.exists())

    def test_legacy_claim_is_in_the_canonical_authority(self) -> None:
        config, common = self.configure_bridge()
        with patch.dict(os.environ, {"CONTINUITY_CONFIG": str(config), "AGENT": "codex"}):
            self.assertTrue(self.store.claim_resource("one-resource", "native-owner"))
            self.assertEqual("continuity", self.store.get_resource("one-resource")["source"])
        held = common.read()["claims"]["shared:one-resource"]
        self.assertEqual("native-owner", common.read()["instances"][held["owner_instance_id"]]["native_id"])
        self.assertFalse(self.store.lock_file.exists())

    def test_mixed_canonical_and_legacy_contenders_share_one_claim(self) -> None:
        config, common = self.configure_bridge()
        rows = [common.register("codex", f"native-{i}", self.root) for i in range(6)]
        ctx = multiprocessing.get_context("fork")
        barrier, queue = ctx.Barrier(6), ctx.Queue()
        with patch.dict(os.environ, {"CONTINUITY_CONFIG": str(config), "AGENT": "codex"}):
            workers = [ctx.Process(target=bridged_worker, args=(
                str(self.root), str(common.root), row["native_id"], row["instance_id"],
                bool(i % 2), barrier, queue,
            )) for i, row in enumerate(rows)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(15)
                self.assertEqual(0, worker.exitcode)
            self.assertEqual(1, [queue.get(timeout=2) for _ in workers].count(True))
        self.assertEqual(1, len(common.read()["claims"]))
        self.assertFalse(self.store.lock_file.exists())

    def test_imported_legacy_claim_is_not_resurrected_after_release(self) -> None:
        with self.store.transaction() as state:
            state["sessions"] = [{"session_id": "native-owner", "agent": "codex", "pid": 0}]
            state["shared_resource_locks"]["one-resource"] = {
                "session_id": "native-owner", "claimed_at": "2000-01-01T00:00:00Z",
            }
        before = self.store.lock_file.read_bytes()
        config, common = self.configure_bridge()
        with patch.dict(os.environ, {"CONTINUITY_CONFIG": str(config), "AGENT": "codex"}):
            self.assertEqual("native-owner", self.store.get_resource("one-resource")["session_id"])
            self.assertFalse(common.root.exists())
            self.assertTrue(self.store.release_resource("one-resource", "native-owner"))
            self.assertIsNone(self.store.get_resource("one-resource"))
            self.assertTrue(self.store.claim_resource("one-resource", "new-owner"))
            self.assertEqual("new-owner", self.store.get_resource("one-resource")["session_id"])
        self.assertEqual(before, self.store.lock_file.read_bytes())

    def test_bridge_query_does_not_create_state_and_outside_scope_stays_legacy(self) -> None:
        config, common = self.configure_bridge()
        with patch.dict(os.environ, {"CONTINUITY_CONFIG": str(config)}):
            self.assertIsNone(self.store.get_resource("one-resource"))
            self.assertFalse(common.root.exists())
        config.write_text(json.dumps({"state_dir": str(common.root),
                                      "managed_roots": [str(self.root / "elsewhere")]}))
        with patch.dict(os.environ, {"CONTINUITY_CONFIG": str(config)}):
            self.assertTrue(self.store.claim_resource("one-resource", "owner"))
        self.assertFalse(common.root.exists())
        self.assertTrue(self.store.lock_file.exists())

    def test_ambiguous_native_instances_require_explicit_verified_instance(self) -> None:
        config, common = self.configure_bridge()
        first = common.register("codex", "native-owner", self.root)
        common.register("codex", "native-owner", self.root)
        with patch.dict(os.environ, {"CONTINUITY_CONFIG": str(config), "AGENT": "codex"}):
            self.assertFalse(self.store.claim_resource("one-resource", "native-owner"))
            with patch.dict(os.environ, {"CONTINUITY_INSTANCE_ID": first["instance_id"]}):
                self.assertTrue(self.store.claim_resource("one-resource", "native-owner"))
                self.assertFalse(self.store.release_resource("one-resource", "foreign-native"))

    def test_import_preserves_recorded_process_and_allows_later_reclaim(self) -> None:
        with self.store.transaction() as state:
            state["sessions"] = [{"session_id": "old-owner", "agent": "codex",
                                  "pid": 4321, "proc_start": "recorded-start"}]
            state["shared_resource_locks"]["one-resource"] = {"session_id": "old-owner"}
        config, common = self.configure_bridge()
        with patch.dict(os.environ, {"CONTINUITY_CONFIG": str(config), "AGENT": "codex"}), \
             patch("continuity_store.process_evidence", return_value={"liveness": "alive"}):
            self.assertTrue(self.store.claim_resource("one-resource", "old-owner"))
        imported = next(iter(common.read()["instances"].values()))
        self.assertEqual((imported["pid"], imported["proc_start"]), (4321, "recorded-start"))
        peer = common.register("codex", "new-owner", self.root)
        def evidence(pid: int, start: str | None = None) -> dict[str, str]:
            return {"liveness": "dead" if pid == 4321 else "unknown"}
        with patch.dict(os.environ, {"CONTINUITY_CONFIG": str(config)}), \
             patch("continuity_store.process_evidence", side_effect=evidence):
            common.claim(peer["instance_id"], "one-resource")
        self.assertEqual(common.read()["claims"]["shared:one-resource"]["owner_instance_id"], peer["instance_id"])

    def test_initially_dead_legacy_owner_can_be_reclaimed(self) -> None:
        with self.store.transaction() as state:
            state["sessions"] = [{"session_id": "old-owner", "agent": "codex",
                                  "pid": 4321, "procStart": "recorded-start"}]
            state["shared_resource_locks"]["one-resource"] = {"session_id": "old-owner"}
        config, common = self.configure_bridge()
        peer = common.register("codex", "new-owner", self.root)
        def evidence(pid: int, start: str | None = None) -> dict[str, str]:
            return {"liveness": "dead" if pid == 4321 else "unknown"}
        with patch.dict(os.environ, {"CONTINUITY_CONFIG": str(config)}), \
             patch("continuity_store.process_evidence", side_effect=evidence):
            common.claim(peer["instance_id"], "one-resource")
        self.assertEqual(common.read()["claims"]["shared:one-resource"]["owner_instance_id"], peer["instance_id"])

    def test_canonical_claims_are_visible_in_read_only_views(self) -> None:
        config, common = self.configure_bridge()
        owner = common.register("codex", "native-owner", self.root)
        common.claim(owner["instance_id"], "one-resource")
        before = common.state_file.read_bytes(), common.state_file.stat().st_mtime_ns
        with patch.dict(os.environ, {"CONTINUITY_CONFIG": str(config)}):
            self.assertEqual(self.store.snapshot()["shared_resource_locks"]["one-resource"]["session_id"], "native-owner")
            self.assertEqual(self.store.dashboard()["shared_resource_locks"]["one-resource"]["session_id"], "native-owner")
            self.assertIn("locks: 1", self.store.dashboard_summary())
            listed = self.shell("list")
            self.assertEqual(listed.returncode, 0, listed.stderr)
            self.assertIn("one-resource", listed.stdout)
        self.assertEqual(before, (common.state_file.read_bytes(), common.state_file.stat().st_mtime_ns))
        self.assertFalse(self.store.lock_file.exists())

    def test_concurrent_native_registration_is_a_single_upsert(self) -> None:
        env = {**os.environ, "AGENT": "codex", "AGENT_SESSION_ID": "one-native-full-id"}
        processes = [subprocess.Popen(
            ["bash", str(INFRA / "agent-session.sh"), "register-cwd"],
            cwd=self.root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) for _ in range(12)]
        for process in processes:
            _stdout, stderr = process.communicate(timeout=15)
            self.assertEqual(0, process.returncode, stderr.decode())
        self.assertEqual(["one-native-full-id"], [s["session_id"] for s in self.store._read()["sessions"]])


if __name__ == "__main__":
    unittest.main(verbosity=2)
