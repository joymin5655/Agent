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
from typing import NoReturn

sys.dont_write_bytecode = True
MODULE = Path(__file__).resolve().parents[1] / "infra/install_transaction.py"
spec = importlib.util.spec_from_file_location("install_transaction", MODULE)
tx = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = tx
spec.loader.exec_module(tx)


class Engine:
    def __init__(self, path: Path) -> None:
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
    def setUp(self) -> None:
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

    def refresh_review(self) -> None:
        self.identity, self.rows = tx.source_inventory(self.source, required=("entry.py",))
        self.review.write_bytes(tx.jbytes({"source": str(self.source),
                                          "content_hash": self.identity, "files": self.rows}))

    def plan(self, engine: Engine | None = None) -> tx.Plan:
        return tx.Plan(self.source, self.private / "releases" / self.identity,
                       self.rows, [tx.target(self.first, b"installed one\n"),
                                   tx.target(self.second, b"installed two\n"),
                                   tx.target(self.base / "created", b"new file\n")],
                       self.private, self.review, required=("entry.py",),
                       engine_manifest=engine.path if engine else None,
                       context={"profile": "fixture"})

    def files(self) -> dict[str, bytes]:
        return {str(p.relative_to(self.base)): p.read_bytes()
                for p in self.base.rglob("*") if p.is_file() and not p.is_symlink()}

    def test_preview_does_not_write_state(self) -> None:
        before = self.files()
        result = tx.preview(self.plan())
        self.assertEqual(result["status"], "ready")
        self.assertEqual(len(result["changed"]), 3)
        self.assertEqual(before, self.files())

    def test_reviewed_preview_rejects_missing_approval_without_creating_state(self) -> None:
        plan = self.plan()
        self.review.unlink()
        before = self.files()
        with self.assertRaises(tx.InstallError):
            tx.preview(plan, require_review=True)
        self.assertEqual(before, self.files())

    def test_recovery_rejects_journal_changed_after_ownership_validation(self) -> None:
        manifest = tx.apply(self.plan())
        expected = tx.inspect(manifest)["manifest_hash"]
        data = json.loads(manifest.read_bytes())
        data["context"]["changed_after_validation"] = True
        manifest.write_bytes(tx.jbytes(data))
        before = self.files()
        with self.assertRaises(tx.InstallError):
            tx.recover(manifest, True, expected_manifest_hash=expected)
        self.assertEqual(before, self.files())

    def test_crash_during_rollback_stays_unfinished_and_can_recover(self) -> None:
        manifest = tx.apply(self.plan())
        real_atomic = tx.atomic
        def crashing(path: Path, body: bytes, mode: int, expected: bytes | None) -> None:
            if path == self.second and body == b"original two\n":
                raise SystemExit("rollback process ended after removing created file")
            return real_atomic(path, body, mode, expected)
        with patch.object(tx, "atomic", side_effect=crashing), self.assertRaises(SystemExit):
            tx.rollback(manifest, True)
        self.assertEqual(tx.inspect(manifest)["status"], "recovery_required")
        with self.assertRaises(tx.InstallError):
            tx.apply(self.plan())
        self.assertEqual(tx.recover(manifest, True)["status"], "rolled_back")
        self.assertEqual(self.first.read_bytes(), b"original one\n")
        self.assertEqual(self.second.read_bytes(), b"original two\n")

    def test_apply_is_idempotent_and_rollback_restores_bytes(self) -> None:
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

    def test_source_change_after_review_prevents_writes(self) -> None:
        plan = self.plan()
        (self.source / "entry.py").write_text("# changed after review\n")
        before = self.files()
        with self.assertRaises(tx.InstallError):
            tx.apply(plan)
        self.assertEqual(before, self.files())

    def test_config_race_prevents_all_writes(self) -> None:
        plan = self.plan()
        self.second.write_bytes(b"peer instructions\n")
        before = self.files()
        with self.assertRaises(tx.InstallError):
            tx.apply(plan)
        self.assertEqual(before, self.files())

    def test_peer_permission_change_after_preparation_is_preserved(self) -> None:
        self.first.chmod(0o644)
        plan = self.plan()
        self.first.chmod(0o600)
        with self.assertRaises(tx.InstallError):
            tx.apply(plan)
        self.assertEqual(self.first.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.first.read_bytes(), b"original one\n")

    def test_atomic_rejects_changed_expected_permissions(self) -> None:
        self.first.chmod(0o600)
        with self.assertRaises(tx.InstallError):
            tx.atomic(self.first, b"new bytes", 0o644, self.first.read_bytes())
        self.assertEqual(self.first.stat().st_mode & 0o777, 0o600)

    def test_partial_write_failure_restores_only_known_outputs(self) -> None:
        real_atomic = tx.atomic
        def failing(path: Path, body: bytes, mode: int, expected: bytes | None) -> None:
            if path == self.second and body == b"installed two\n":
                raise OSError("injected second target failure")
            return real_atomic(path, body, mode, expected)
        with patch.object(tx, "atomic", side_effect=failing), self.assertRaises(OSError):
            tx.apply(self.plan())
        self.assertEqual(self.first.read_bytes(), b"original one\n")
        self.assertEqual(self.second.read_bytes(), b"original two\n")

    def test_peer_change_during_failure_is_preserved(self) -> None:
        real_atomic = tx.atomic
        def failing(path: Path, body: bytes, mode: int, expected: bytes | None) -> None:
            if path == self.second and body == b"installed two\n":
                self.first.write_bytes(b"peer changed installed target\n")
                raise OSError("injected peer race")
            return real_atomic(path, body, mode, expected)
        with patch.object(tx, "atomic", side_effect=failing), self.assertRaises(tx.InstallError):
            tx.apply(self.plan())
        self.assertEqual(self.first.read_bytes(), b"peer changed installed target\n")
        manifest = next((self.private / "install-backups").glob("*/manifest.json"))
        self.assertEqual(tx.inspect(manifest)["status"], "recovery_required")

    def test_changed_journal_is_not_reinterpreted_as_rollback_authority(self) -> None:
        def changed_journal() -> NoReturn:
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

    def test_review_required_is_not_a_failed_commit(self) -> None:
        engine = Engine(self.private / "engine.json")
        manifest = tx.apply(self.plan(engine), sync=engine.run)
        journal = json.loads(manifest.read_bytes())
        self.assertTrue(journal["engine_changed"])
        self.assertEqual(journal["sync_result"]["status"], "review_required")
        self.assertEqual(journal["engine_after"]["transaction_id"], "skill-update")
        self.assertEqual(tx.rollback(manifest, True, sync=engine.run)["status"], "rolled_back")
        self.assertEqual(engine.path.read_bytes(), engine.before)

    def test_failure_after_partial_skill_commit_restores_engine_and_config(self) -> None:
        engine = Engine(self.private / "engine.json")
        def failing() -> NoReturn:
            raise RuntimeError("failure after review-required commit")
        with self.assertRaises(RuntimeError):
            tx.apply(self.plan(engine), sync=engine.run, after_sync=failing)
        self.assertEqual(engine.path.read_bytes(), engine.before)
        self.assertEqual(self.first.read_bytes(), b"original one\n")

    def test_prepared_crash_recovery_restores_known_partial_writes(self) -> None:
        real_atomic = tx.atomic
        def crashing(path: Path, body: bytes, mode: int, expected: bytes | None) -> None:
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

    def test_crash_after_engine_commit_recovers_from_commit_evidence(self) -> None:
        engine = Engine(self.private / "engine.json")
        def crashing() -> NoReturn:
            raise SystemExit("process ended after engine commit")
        with self.assertRaises(SystemExit):
            tx.apply(self.plan(engine), sync=engine.run, after_sync=crashing)
        manifest = next((self.private / "install-backups").glob("*/manifest.json"))
        self.assertEqual(tx.recover(manifest, True, sync=engine.run)["status"], "rolled_back")
        self.assertEqual(engine.path.read_bytes(), engine.before)
        self.assertEqual(self.first.read_bytes(), b"original one\n")

    def test_rollback_refuses_peer_changes_before_touching_engine_or_config(self) -> None:
        engine = Engine(self.private / "engine.json")
        manifest = tx.apply(self.plan(engine), sync=engine.run)
        self.second.write_bytes(b"peer file\n")
        before = self.files()
        self.assertEqual(tx.rollback(manifest, True, sync=engine.run)["status"], "conflict")
        self.assertEqual(before, self.files())

    def test_unknown_engine_change_after_crash_is_not_guessed(self) -> None:
        engine = Engine(self.private / "engine.json")
        def crashing(mode: str, dry_run: bool) -> dict[str, object]:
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

    def test_uncommitted_workflow_pointer_crash_blocks_config_recovery_until_engine_repaired(self) -> None:
        path = MODULE.parents[2] / "adapters/codex/workflow_sync.py"
        spec = importlib.util.spec_from_file_location("transaction_real_workflow", path)
        workflow = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = workflow
        spec.loader.exec_module(workflow)
        skill = self.base / "skills-source/demo"
        skill.mkdir(parents=True)
        source = skill / "SKILL.md"
        source.write_text("---\nname: demo\ndescription: Fixture.\n---\nOld.\n")
        config = {"skills_dir": str(self.base / "skills"), "state_dir": str(self.base / "skill-state"),
                  "harness_root": str(self.source), "skills": [
                      {"name": "demo", "source": str(skill), "package_root": str(self.source)}]}
        self.assertEqual(workflow.run(config, "sync")["status"], "updated")
        engine_path = self.base / "skill-state/manifest.json"
        before_manifest = engine_path.read_bytes()
        pointer = self.base / "skills/demo"
        before_pointer = pointer.readlink()
        source.write_text("---\nname: demo\ndescription: Fixture.\n---\nNew.\n")
        plan = self.plan()
        plan.engine_manifest = engine_path
        atomic_json = workflow._atomic_json

        def crash_before_manifest(path: Path, data: dict[str, object]) -> None:
            if path == engine_path:
                raise SystemExit("interrupted after pointers, before manifest commit")
            return atomic_json(path, data)

        def callback(mode: str, dry_run: bool) -> dict[str, object]:
            return workflow.run(config, mode, dry_run=dry_run)
        with patch.object(workflow, "_atomic_json", side_effect=crash_before_manifest), self.assertRaises(SystemExit):
            tx.apply(plan, sync=callback)
        journal = next((self.private / "install-backups").glob("*/manifest.json"))
        self.assertEqual(engine_path.read_bytes(), before_manifest)
        self.assertNotEqual(pointer.readlink(), before_pointer)
        self.assertTrue((self.base / "skill-state/pending.json").exists())
        self.assertEqual(tx.recover(journal, sync=callback)["status"], "recovery_required")
        self.assertEqual(tx.recover(journal, True, sync=callback)["status"], "recovery_required")
        self.assertNotEqual(json.loads(journal.read_bytes())["status"], "rolled_back")
        self.assertEqual(self.first.read_bytes(), b"installed one\n")
        self.assertEqual(workflow.run(config, "recover")["status"], "recovered")
        self.assertEqual(pointer.readlink(), before_pointer)
        self.assertEqual(engine_path.read_bytes(), before_manifest)
        self.assertEqual(tx.recover(journal, True, sync=callback)["status"], "rolled_back")
        self.assertEqual(self.first.read_bytes(), b"original one\n")
        self.assertFalse((self.base / "skill-state/pending.json").exists())

    def test_snapshot_has_exact_objects_and_preserves_executable_bit(self) -> None:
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

    def test_snapshot_rejects_external_symlink_and_traversal_rows(self) -> None:
        (self.source / "outside").symlink_to(self.first)
        with self.assertRaises(tx.InstallError):
            tx.source_inventory(self.source)
        with self.assertRaises(tx.InstallError):
            tx.materialize_release(self.source, self.private / "releases/bad",
                                   [{"path": "../escape", "kind": "file", "mode": 0o600,
                                     "sha256": tx.digest(b"x")}])
        self.assertFalse((self.private / "escape").exists())

    def test_backup_tampering_and_path_escape_are_rejected(self) -> None:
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
