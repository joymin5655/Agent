#!/usr/bin/env python3
"""Regression tests for shared handoff ownership and pure memory views."""
from __future__ import annotations

import json
import multiprocessing
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "infra"))
from continuity_store import ContinuityError, ContinuityStore
from continuity_tasks import TaskError, Tasks, legacy_key


def snapshot(root: Path) -> dict:
    return {str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns)
            for p in root.rglob("*") if p.is_file()}


def accept_worker(config: dict, state_root: str, instance_id: str, task_id: str, queue) -> None:
    try:
        task = Tasks(config, ContinuityStore(state_root)).accept(instance_id, task_id)
        queue.put((True, task["owner_instance_id"]))
    except ContinuityError:
        queue.put((False, instance_id))


class TasksTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = ContinuityStore(self.root / "state")
        self.config = {"handoff_dir": str(self.root / "handoff")}
        self.tasks = Tasks(self.config, self.store)
        self.project = self.root / "project"
        self.sender = self.store.register("claude", "native-source", self.project,
                                          project_root=self.project)["instance_id"]
        self.receiver = self.store.register("codex", "native-recipient", self.root / "other-checkout",
                                            project_root=self.project)["instance_id"]

    def tearDown(self) -> None:
        self.temp.cleanup()

    def fixture_legacy(self) -> None:
        handoff = Path(self.config["handoff_dir"])
        handoff.mkdir()
        adapter = self.root / "legacy-adapter.py"
        adapter.write_text(
            "import json,pathlib,sys\n"
            "r=json.load(sys.stdin)\n"
            "print((pathlib.Path(r['handoff_dir'])/'fixture-rows.json').read_text())\n"
        )
        rows = [
            {"id": "h:12345678", "text": "same remaining work", "project": "project-a",
             "card": "a.md", "cwd": str(self.root / "project-a")},
            {"id": "h:12345678", "text": "same remaining work", "project": "project-b",
             "card": "b.md", "cwd": str(self.root / "project-b")},
        ]
        (handoff / "fixture-rows.json").write_text(json.dumps(rows))
        (handoff / "a.md").write_text("immutable source a")
        (handoff / "b.md").write_text("immutable source b")
        self.config.update(node=sys.executable, handoff_adapter=str(adapter),
                           handoff_module=str(self.root / "module.js"))

    def test_empty_list_creates_nothing(self) -> None:
        before = snapshot(self.root)
        self.assertEqual(self.tasks.list(), [])
        self.assertEqual(snapshot(self.root), before)
        self.assertFalse(self.tasks.handoff_dir.exists())

    def test_checkpoint_uuid_is_preserved_without_copy_in_registry(self) -> None:
        row = self.tasks.checkpoint(self.sender, title="initial intent", next_action="verify")
        updated = self.tasks.checkpoint(self.sender, task_id=row["task_id"], title="refined intent")
        self.assertEqual(updated["task_id"], row["task_id"])
        self.assertEqual(len(self.tasks._records()), 1)
        self.assertNotIn("refined intent", json.dumps(self.store.read()))

    def test_peer_checkpoint_and_resolution_are_rejected(self) -> None:
        row = self.tasks.checkpoint(self.sender, title="owner work")
        with self.assertRaises(TaskError):
            self.tasks.checkpoint(self.receiver, task_id=row["task_id"], summary="overwrite")
        with self.assertRaises(TaskError):
            self.tasks.resolve(self.receiver, row["task_id"], ["test passed"])

    def test_offer_preserves_owner_until_intended_recipient_accepts(self) -> None:
        row = self.tasks.checkpoint(self.sender, title="handoff work", summary="tests pending")
        offered = self.tasks.offer(self.sender, row["task_id"], "codex", "native-recipient")
        self.assertEqual(offered["owner_instance_id"], self.sender)
        accepted = self.tasks.accept(self.receiver, row["task_id"])
        self.assertEqual(accepted["owner_instance_id"], self.receiver)
        self.assertEqual(accepted["summary"], "tests pending")
        self.assertIsNone(accepted["pending_transfer"])
        self.assertEqual(len(self.tasks._records()), 1)
        with self.assertRaises(TaskError):
            self.tasks.accept(self.receiver, row["task_id"])
        with self.assertRaises(TaskError):
            self.tasks.checkpoint(self.sender, task_id=row["task_id"], summary="late source")

    def test_handoff_supports_reverse_runtime_direction(self) -> None:
        row = self.tasks.checkpoint(self.receiver, title="return review")
        self.tasks.offer(self.receiver, row["task_id"], "claude", "native-source")
        accepted = self.tasks.accept(self.sender, row["task_id"])
        self.assertEqual(accepted["owner_runtime"], "claude")

    def test_concurrent_accept_has_exactly_one_owner(self) -> None:
        other = self.store.register("codex", "native-recipient", self.root / "third-checkout",
                                    project_root=self.project)["instance_id"]
        row = self.tasks.checkpoint(self.sender, title="concurrent handoff")
        self.tasks.offer(self.sender, row["task_id"], "codex", "native-recipient")
        context = multiprocessing.get_context("fork")
        queue = context.Queue()
        workers = [context.Process(target=accept_worker,
                                   args=(self.config, str(self.store.root), target,
                                         row["task_id"], queue))
                   for target in (self.receiver, other)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(10)
            self.assertEqual(worker.exitcode, 0)
        results = [queue.get(timeout=2) for _ in workers]
        self.assertEqual(sum(success for success, _ in results), 1)
        winner = next(owner for success, owner in results if success)
        self.assertEqual(self.tasks._read_task(row["task_id"])["owner_instance_id"], winner)

    def test_wrong_recipient_does_not_acquire_claim_or_change_task(self) -> None:
        row = self.tasks.checkpoint(self.sender, title="directed handoff")
        self.tasks.offer(self.sender, row["task_id"], "codex", "another-session")
        before = snapshot(self.root)
        with self.assertRaises(TaskError):
            self.tasks.accept(self.receiver, row["task_id"])
        self.assertEqual(before, snapshot(self.root))

    def test_failed_checkout_claim_preserves_source_owner(self) -> None:
        blocker = self.store.register("claude", "blocker", self.root / "other-checkout",
                                       project_root=self.project)["instance_id"]
        self.store.claim(blocker)
        row = self.tasks.checkpoint(self.sender, title="blocked handoff")
        self.tasks.offer(self.sender, row["task_id"], "codex", "native-recipient")
        with self.assertRaises(ContinuityError):
            self.tasks.accept(self.receiver, row["task_id"])
        self.assertEqual(self.tasks._read_task(row["task_id"])["owner_instance_id"], self.sender)

    def test_cross_project_accept_is_rejected(self) -> None:
        foreign = self.store.register("codex", "native-foreign", self.root / "foreign")["instance_id"]
        row = self.tasks.checkpoint(self.sender, title="project-specific work")
        self.tasks.offer(self.sender, row["task_id"], "codex", "native-foreign")
        with self.assertRaises(TaskError):
            self.tasks.accept(foreign, row["task_id"])

    def test_evidence_required_and_completed_cannot_reopen(self) -> None:
        row = self.tasks.checkpoint(self.sender, title="verified work")
        for evidence in ([], "", None):
            with self.assertRaises(TaskError):
                self.tasks.resolve(self.sender, row["task_id"], evidence)
        with self.assertRaises(TaskError):
            self.tasks.checkpoint(self.sender, task_id=row["task_id"], status="completed")
        done = self.tasks.resolve(self.sender, row["task_id"], ["tests: 3 passed; artifact: report.txt"])
        self.assertEqual(done["status"], "completed")
        self.assertEqual(self.tasks.list(), [])
        with self.assertRaises(TaskError):
            self.tasks.checkpoint(self.sender, task_id=row["task_id"], summary="reopen")

    def test_legacy_completion_is_scoped_and_preserves_cards(self) -> None:
        self.fixture_legacy()
        originals = {p.name: p.read_bytes() for p in self.tasks.handoff_dir.glob("*.md")}
        with self.assertRaises(TaskError):
            self.tasks.resolve(self.sender, "h:12345678", ["ambiguous"])
        self.tasks.resolve(self.sender, "h:12345678", ["checked project a"],
                           project="project-a", card="a.md")
        rows = self.tasks.list()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["project"], "project-b")
        self.assertEqual(originals,
                         {p.name: p.read_bytes() for p in self.tasks.handoff_dir.glob("*.md")})
        self.assertFalse((self.tasks.handoff_dir / "resolved.jsonl").exists())

    def test_legacy_pure_list_does_not_refresh_or_cache(self) -> None:
        self.fixture_legacy()
        before = snapshot(self.root)
        rows = self.tasks.list(project="project-b")
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["task_id"].startswith("legacy:"))
        self.assertEqual(before, snapshot(self.root))

    def test_refresh_is_explicit_generated_union(self) -> None:
        self.fixture_legacy()
        self.tasks.checkpoint(self.sender, title="new cross-runtime work")
        target = self.root / "brain/raw/projects/REMAINING.md"
        self.config["board_out"] = str(target)
        self.assertFalse(target.exists())
        refreshed = self.tasks.refresh()
        self.assertEqual(refreshed["items"], 3)
        self.assertIn("generated: true", target.read_text())
        self.assertIn("new cross-runtime work", target.read_text())
        self.assertIn("same remaining work", target.read_text())

    def test_optional_refresh_calls_explicit_legacy_renderer(self) -> None:
        self.fixture_legacy()
        adapter = Path(self.config["handoff_adapter"])
        adapter.write_text(
            "import json,pathlib,sys\n"
            "r=json.load(sys.stdin)\n"
            "if r['operation']=='refresh':\n"
            " assert r.get('allow_write') is True\n"
            " pathlib.Path(r['board_out']).write_text('# Existing renderer\\n')\n"
            " print(json.dumps({'path':r['board_out'],'items':2}))\n"
            "else: print((pathlib.Path(r['handoff_dir'])/'fixture-rows.json').read_text())\n"
        )
        output = self.root / "REMAINING.md"
        self.config.update(board_refresh_via_adapter=True, board_out=str(output))
        self.tasks.list()
        self.assertFalse(output.exists())
        refreshed = self.tasks.refresh()
        self.assertEqual(refreshed["items"], 2)
        self.assertEqual(output.read_text(), "# Existing renderer\n")

    def test_search_reads_catalog_and_bounded_evidence_without_writing(self) -> None:
        brain = self.root / "brain"
        (brain / "wiki").mkdir(parents=True)
        (brain / "index.md").write_text("[[concept-atomic-update]]\n")
        page = brain / "wiki/concept-atomic-update.md"
        page.write_text("atomic update\ntransaction evidence\n")
        self.config["brain_dir"] = str(brain)
        before = snapshot(self.root)
        found = self.tasks.search("atomic update")
        self.assertEqual(found[0]["path"], str(page.resolve()))
        self.assertEqual(found[0]["line"], 1)
        self.assertEqual(snapshot(self.root), before)

    def test_search_refuses_wiki_without_catalog(self) -> None:
        self.config["brain_dir"] = str(self.root / "missing")
        with self.assertRaises(TaskError):
            self.tasks.search("find this")
        self.assertFalse((self.root / "missing").exists())

    def test_legacy_key_includes_source_project(self) -> None:
        self.assertNotEqual(legacy_key({"project": "a", "card": "same.md", "id": "h:1"}),
                            legacy_key({"project": "b", "card": "same.md", "id": "h:1"}))

    def test_malformed_task_is_visible_as_error_and_not_silently_lost(self) -> None:
        row = self.tasks.checkpoint(self.sender, title="keep visible")
        self.tasks._task_path(row["task_id"]).write_text("{broken")
        with self.assertRaises(TaskError):
            self.tasks.list()


if __name__ == "__main__":
    unittest.main()
