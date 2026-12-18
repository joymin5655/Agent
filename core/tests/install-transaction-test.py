#!/usr/bin/env python3
"""Installation transaction regressions using disposable directories only."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True
MODULE = Path(__file__).resolve().parents[1] / "infra/install_transaction.py"
spec = importlib.util.spec_from_file_location("install_transaction", MODULE)
tx = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = tx
spec.loader.exec_module(tx)


class Engine:
    def __init__(self, path: Path):
        self.path = path
        self.before = tx.jbytes({"transaction_id": "initial", "value": "old"})
        path.write_bytes(self.before)

    def run(self, mode: str, dry_run: bool) -> dict:
        if mode == "check":
            return {"status": "outdated", "committed": False}
        if mode == "rollback":
            if not dry_run:
                self.path.write_bytes(self.before)
            return {"status": "outdated" if dry_run else "rolled_back", "committed": not dry_run}
        self.path.write_bytes(tx.jbytes({"transaction_id": "skill-update", "value": "new"}))
        return {"status": "review_required", "held": [{"name": "adapted"}],
                "committed": True, "transaction_id": "skill-update",
                "manifest_hash": tx.digest(self.path.read_bytes())}


class TransactionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.source, self.private = self.base / "source", self.base / "private"
        self.source.mkdir()
        self.private.mkdir()
        (self.source / "entry.py").write_text("# reviewed fixture\n")
        subprocess.run(["git", "init", "-q", str(self.source)], check=True)
        self.first, self.second = self.base / "config-one", self.base / "config-two"
        self.first.write_bytes(b"original one\n")
        self.second.write_bytes(b"original two\n")
        self.review = self.private / "review.json"
        self.refresh_review()

    def refresh_review(self):
        self.identity, self.rows = tx.source_inventory(self.source, required=("entry.py",))
        self.review.write_bytes(tx.jbytes({"source": str(self.source),
                                          "content_hash": self.identity, "files": self.rows}))

    def plan(self, engine: Engine | None = None):
        return tx.Plan(self.source, self.private / "releases" / self.identity,
                       self.rows, [tx.target(self.first, b"installed one\n"),
                                   tx.target(self.second, b"installed two\n"),
                                   tx.target(self.base / "created", b"new file\n")],
                       self.private, self.review, required=("entry.py",),
                       engine_manifest=engine.path if engine else None,
                       context={"profile": "fixture"})

    def files(self):
        return {str(p.relative_to(self.base)): p.read_bytes()
                for p in self.base.rglob("*") if p.is_file() and not p.is_symlink()}

    def test_preview_does_not_write_state(self):
        before = self.files()
        result = tx.preview(self.plan())
        self.assertEqual(result["status"], "ready")
        self.assertEqual(len(result["changed"]), 3)
        self.assertEqual(before, self.files())

    def test_apply_is_idempotent_and_rollback_restores_bytes(self):
        manifest = tx.apply(self.plan())
        self.assertIsInstance(manifest, Path)
        self.assertIsNone(tx.apply(self.plan()))
        before = self.files()
        self.assertEqual(tx.rollback(manifest)["status"], "ready")
        self.assertEqual(before, self.files())
        self.assertEqual(tx.rollback(manifest, True)["status"], "rolled_back")
        self.assertEqual(self.first.read_bytes(), b"original one\n")
        self.assertFalse((self.base / "created").exists())
        self.assertEqual(tx.rollback(manifest, True)["status"], "rolled_back")

    def test_source_change_after_review_prevents_writes(self):
        plan = self.plan()
        (self.source / "entry.py").write_text("# changed after review\n")
        before = self.files()
        with self.assertRaises(tx.InstallError):
            tx.apply(plan)
        self.assertEqual(before, self.files())

    def test_config_race_prevents_all_writes(self):
        plan = self.plan()
        self.second.write_bytes(b"peer instructions\n")
        before = self.files()
        with self.assertRaises(tx.InstallError):
            tx.apply(plan)
        self.assertEqual(before, self.files())

    def test_partial_write_failure_restores_only_known_outputs(self):
        real_atomic = tx.atomic
        def failing(path, body, mode, expected):
            if path == self.second and body == b"installed two\n":
                raise OSError("injected second target failure")
            return real_atomic(path, body, mode, expected)
        with patch.object(tx, "atomic", side_effect=failing), self.assertRaises(OSError):
            tx.apply(self.plan())
        self.assertEqual(self.first.read_bytes(), b"original one\n")
        self.assertEqual(self.second.read_bytes(), b"original two\n")

    def test_peer_change_during_failure_is_preserved(self):
        real_atomic = tx.atomic
        def failing(path, body, mode, expected):
            if path == self.second and body == b"installed two\n":
                self.first.write_bytes(b"peer changed installed target\n")
                raise OSError("injected peer race")
            return real_atomic(path, body, mode, expected)
        with patch.object(tx, "atomic", side_effect=failing), self.assertRaises(tx.InstallError):
            tx.apply(self.plan())
        self.assertEqual(self.first.read_bytes(), b"peer changed installed target\n")
        manifest = next((self.private / "install-backups").glob("*/manifest.json"))
        self.assertEqual(tx.inspect(manifest)["status"], "recovery_required")

    def test_changed_journal_is_not_reinterpreted_as_rollback_authority(self):
        def changed_journal():
            manifest = next((self.private / "install-backups").glob("*/manifest.json"))
            data = json.loads(manifest.read_bytes())
            data["context"]["peer_note"] = "a concurrent journal edit"
            manifest.write_bytes(tx.jbytes(data))
            raise RuntimeError("failure after journal changed")
        with self.assertRaises(tx.InstallError):
            tx.apply(self.plan(), after_sync=changed_journal)
        self.assertEqual(self.first.read_bytes(), b"installed one\n")
        manifest = next((self.private / "install-backups").glob("*/manifest.json"))
        self.assertEqual(json.loads(manifest.read_bytes())["context"]["peer_note"],
                         "a concurrent journal edit")

    def test_review_required_is_not_a_failed_commit(self):
        engine = Engine(self.private / "engine.json")
        manifest = tx.apply(self.plan(engine), sync=engine.run)
        journal = json.loads(manifest.read_bytes())
        self.assertTrue(journal["engine_changed"])
        self.assertEqual(journal["sync_result"]["status"], "review_required")
        self.assertEqual(journal["engine_after"]["transaction_id"], "skill-update")
        self.assertEqual(tx.rollback(manifest, True, sync=engine.run)["status"], "rolled_back")
        self.assertEqual(engine.path.read_bytes(), engine.before)

    def test_failure_after_partial_skill_commit_restores_engine_and_config(self):
        engine = Engine(self.private / "engine.json")
        def failing():
            raise RuntimeError("failure after review-required commit")
        with self.assertRaises(RuntimeError):
            tx.apply(self.plan(engine), sync=engine.run, after_sync=failing)
        self.assertEqual(engine.path.read_bytes(), engine.before)
        self.assertEqual(self.first.read_bytes(), b"original one\n")

    def test_prepared_crash_recovery_restores_known_partial_writes(self):
        real_atomic = tx.atomic
        def crashing(path, body, mode, expected):
            if path == self.second and body == b"installed two\n":
                raise SystemExit("process ended between writes")
            return real_atomic(path, body, mode, expected)
        with patch.object(tx, "atomic", side_effect=crashing), self.assertRaises(SystemExit):
            tx.apply(self.plan())
        manifest = next((self.private / "install-backups").glob("*/manifest.json"))
        self.assertEqual(tx.inspect(manifest)["status"], "recovery_required")
        self.assertEqual(tx.recover(manifest)["status"], "ready")
        self.assertEqual(tx.recover(manifest, True)["status"], "rolled_back")
        self.assertEqual(self.first.read_bytes(), b"original one\n")

    def test_crash_after_engine_commit_recovers_from_commit_evidence(self):
        engine = Engine(self.private / "engine.json")
        def crashing():
            raise SystemExit("process ended after engine commit")
        with self.assertRaises(SystemExit):
            tx.apply(self.plan(engine), sync=engine.run, after_sync=crashing)
        manifest = next((self.private / "install-backups").glob("*/manifest.json"))
        self.assertEqual(tx.recover(manifest, True, sync=engine.run)["status"], "rolled_back")
        self.assertEqual(engine.path.read_bytes(), engine.before)
        self.assertEqual(self.first.read_bytes(), b"original one\n")

    def test_rollback_refuses_peer_changes_before_touching_engine_or_config(self):
        engine = Engine(self.private / "engine.json")
        manifest = tx.apply(self.plan(engine), sync=engine.run)
        self.second.write_bytes(b"peer file\n")
        before = self.files()
        self.assertEqual(tx.rollback(manifest, True, sync=engine.run)["status"], "conflict")
        self.assertEqual(before, self.files())

    def test_unknown_engine_change_after_crash_is_not_guessed(self):
        engine = Engine(self.private / "engine.json")
        def crashing(mode, dry_run):
            if mode == "sync":
                engine.path.write_bytes(tx.jbytes({"transaction_id": "unrecorded", "value": "unknown"}))
                raise SystemExit("engine ended without returning commit evidence")
            return engine.run(mode, dry_run)
        with self.assertRaises(SystemExit):
            tx.apply(self.plan(engine), sync=crashing)
        manifest = next((self.private / "install-backups").glob("*/manifest.json"))
        before = self.files()
        self.assertEqual(tx.recover(manifest, True, sync=engine.run)["status"], "recovery_required")
        self.assertEqual(before, self.files())

    def test_snapshot_has_exact_objects_and_preserves_executable_bit(self):
        script = self.source / "run.sh"
        script.write_text("#!/bin/sh\nexit 0\n")
        script.chmod(0o755)
        (self.source / "alias").symlink_to("run.sh")
        self.refresh_review()
        plan = self.plan()
        tx.materialize_release(plan.source, plan.release, plan.rows)
        tx.verify_release(plan.release, plan.rows)
        self.assertEqual((plan.release / "run.sh").stat().st_mode & 0o777, 0o555)
        self.assertEqual((plan.release / "alias").read_bytes(), script.read_bytes())
        (plan.release / "run.sh").chmod(0o600)
        (plan.release / "run.sh").write_bytes(b"tampered")
        with self.assertRaises(tx.InstallError):
            tx.apply(plan)

    def test_snapshot_rejects_external_symlink_and_traversal_rows(self):
        (self.source / "outside").symlink_to(self.first)
        with self.assertRaises(tx.InstallError):
            tx.source_inventory(self.source)
        with self.assertRaises(tx.InstallError):
            tx.materialize_release(self.source, self.private / "releases/bad",
                                   [{"path": "../escape", "kind": "file", "mode": 0o600,
                                     "sha256": tx.digest(b"x")}])
        self.assertFalse((self.private / "escape").exists())

    def test_backup_tampering_and_path_escape_are_rejected(self):
        manifest = tx.apply(self.plan())
        data = json.loads(manifest.read_bytes())
        backup = Path(data["targets"][0]["backup"])
        backup.write_bytes(b"forged original")
        with self.assertRaises(tx.InstallError):
            tx.rollback(manifest, True)
        data["targets"][0]["backup"] = str(self.first)
        manifest.write_bytes(tx.jbytes(data))
        with self.assertRaises(tx.InstallError):
            tx.recover(manifest, True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
