#!/usr/bin/env python3
"""Regression tests for shared handoff ownership and pure memory views."""
from __future__ import annotations

import json
import multiprocessing
import sys
import tempfile
import unittest
from collections.abc import Callable
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from multiprocessing.queues import Queue
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "infra"))
from continuity_store import ContinuityError, ContinuityStore
from continuity_tasks import TaskError, Tasks, legacy_key


def snapshot(root: Path) -> dict:
    return {str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns)
            for p in root.rglob("*") if p.is_file()}


def accept_worker(config: dict, state_root: str, instance_id: str, task_id: str, queue: Queue[object]) -> None:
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

    def test_artifacts_are_observations_not_checkpoints(self) -> None:
        import os
        project = str(self.project.resolve())
        root = Path(project) / "outputs"
        episode = root / "sample"
        episode.mkdir(parents=True)
        self.config["artifact_views"] = {project: {"roots": ["outputs"], "folders": ["img"]}}
        task = self.tasks.checkpoint(self.sender, "waiting", evidence=[str(episode / "plan")])
        image = episode / "img" / "frame.png"
        image.parent.mkdir()
        image.write_bytes(b"data")
        future = datetime.now().timestamp() + 10
        os.utime(image, (future, future))
        clip = episode / "clip.mp4"
        clip.write_bytes(b"data")
        (root / "alias").symlink_to(episode)
        (episode / "alias.png").symlink_to(image)
        other = root / "other"
        other.mkdir()
        (other / "draft.txt").write_text("fixture-body-omitted")
        before = snapshot(self.root)
        activity = []
        row = self.tasks.list(project, project_activity=activity)[0]
        self.assertEqual(row["title"], "waiting")
        self.assertEqual(row["task_id"], task["task_id"])
        self.assertEqual(row["artifact_activity"]["file"], "outputs/sample/img/frame.png")
        self.assertEqual(row["artifact_activity"]["latest_mp4"], "outputs/sample/clip.mp4")
        self.assertTrue(row["artifact_activity"]["newer_than_checkpoint"])
        self.assertEqual(activity[0]["file"], "outputs/other/draft.txt")
        self.assertNotIn("fixture-body-omitted", json.dumps(row))
        self.config["artifact_aliases"] = {str(root): project}
        self.assertEqual(self.tasks.list(str(root))[0]["artifact_activity"], row["artifact_activity"])
        self.assertEqual(snapshot(self.root), before)
        self.assertEqual(self.tasks.list(str(self.root / "elsewhere")), [])
        clip.rename(clip.with_suffix(".tmp"))
        os.utime(image, (1, 1))
        self.assertFalse(self.tasks.list(project)[0]["artifact_activity"]["newer_than_checkpoint"])
        image.rename(image.with_suffix(".tmp"))
        self.assertNotIn("artifact_activity", self.tasks.list(project)[0])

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

    def assert_candidate_cwd_failure_falls_back(self, error: Exception) -> None:
        self.fixture_legacy()
        before = snapshot(self.root)
        expected = json.loads((self.tasks.handoff_dir / "fixture-rows.json").read_text())
        with patch.object(self.tasks, "_adapter_signature", return_value="fixture-signature"), \
                patch.object(self.tasks, "_adapter_cwd_state", side_effect=error) as inspect_cwds:
            rows = self.tasks._adapter(cache_write=True)
        inspect_cwds.assert_called_once_with([])
        self.assertEqual(rows, expected)
        self.assertEqual(snapshot(self.root), before)
        self.assertFalse((self.store.root / "legacy-list-cache.json").exists())

    def test_candidate_cwd_overflow_falls_back_to_uncached_adapter(self) -> None:
        self.assert_candidate_cwd_failure_falls_back(OverflowError("candidate cwd overflow"))

    def test_candidate_cwd_runtime_error_falls_back_to_uncached_adapter(self) -> None:
        self.assert_candidate_cwd_failure_falls_back(RuntimeError("candidate cwd loop"))

    def test_checkpoint_uuid_is_preserved_without_copy_in_registry(self) -> None:
        row = self.tasks.checkpoint(self.sender, title="initial intent", next_action="verify")
        updated = self.tasks.checkpoint(self.sender, task_id=row["task_id"], title="refined intent")
        self.assertEqual(updated["task_id"], row["task_id"])
        self.assertEqual(len(self.tasks._records()), 1)
        self.assertNotIn("refined intent", json.dumps(self.store.read()))

    def test_checkpoint_without_task_reuses_single_open_same_title(self) -> None:
        first = self.tasks.checkpoint(self.sender, title="goal")
        again = self.tasks.checkpoint(self.sender, title="  goal ", summary="s2")
        self.assertEqual(again["task_id"], first["task_id"])
        self.assertTrue(again["reused"])
        self.assertNotIn("reused", self.tasks._read_task(first["task_id"]))
        self.assertEqual(len(self.tasks._records()), 1)

    def test_checkpoint_without_task_creates_new_when_no_match(self) -> None:
        done = self.tasks.checkpoint(self.sender, title="goal")
        self.tasks.resolve(self.sender, done["task_id"], ["ev"])
        other_owner = self.tasks.checkpoint(self.receiver, title="goal")
        diff = self.tasks.checkpoint(self.sender, title="Goal")
        new = self.tasks.checkpoint(self.sender, title="goal")
        ids = {done["task_id"], other_owner["task_id"], diff["task_id"], new["task_id"]}
        self.assertEqual(len(ids), 4)
        self.assertNotIn("reused", new)
        pending = self.tasks.checkpoint(self.sender, title="handing")
        self.tasks.offer(self.sender, pending["task_id"], "codex", "native-recipient")
        again = self.tasks.checkpoint(self.sender, title="handing")
        self.assertNotEqual(again["task_id"], pending["task_id"])

    def test_checkpoint_without_task_rejects_ambiguous_match(self) -> None:
        a = self.tasks.checkpoint(self.sender, title="dup")
        b_id = "00000000-0000-4000-8000-000000000001"
        rec = self.tasks._read_task(a["task_id"])
        rec["task_id"] = b_id
        self.tasks._task_path(b_id).write_text(json.dumps(rec))
        with self.assertRaises(TaskError) as ctx:
            self.tasks.checkpoint(self.sender, title="dup")
        self.assertIn(a["task_id"], str(ctx.exception))
        self.assertIn(b_id, str(ctx.exception))

    def test_checkpoint_with_task_keeps_original_behavior(self) -> None:
        first = self.tasks.checkpoint(self.sender, title="goal")
        other = self.tasks.checkpoint(self.sender, title="goal", task_id=first["task_id"],
                                      summary="x")
        self.assertEqual(other["task_id"], first["task_id"])
        self.assertNotIn("reused", other)
        with self.assertRaises(TaskError):
            self.tasks.checkpoint(self.sender)

    def test_peer_checkpoint_and_resolution_are_rejected(self) -> None:
        row = self.tasks.checkpoint(self.sender, title="owner work")
        with self.assertRaises(TaskError):
            self.tasks.checkpoint(self.receiver, task_id=row["task_id"], summary="overwrite")
        with self.assertRaises(TaskError):
            self.tasks.resolve(self.receiver, row["task_id"], ["test passed"])

    def test_orphan_resolution_needs_flag_evidence_and_a_dead_owner(self) -> None:
        row = self.tasks.checkpoint(self.sender, title="abandoned work")
        # Registered without a PID, the owner's liveness is unknown: refuse even with --orphan.
        with self.assertRaisesRegex(TaskError, "live or unverifiable"):
            self.tasks.resolve(self.receiver, row["task_id"], ["checked"], orphan=True)
        alive = {"liveness": "alive", "proc_start": "x", "reason": "start_matches"}
        with patch("continuity_tasks.process_evidence", return_value=alive), \
                self.assertRaisesRegex(TaskError, "live or unverifiable"):
            self.tasks.resolve(self.receiver, row["task_id"], ["checked"], orphan=True)
        self.assertEqual(self.tasks._read_task(row["task_id"])["status"], "in_progress")
        dead = {"liveness": "dead", "proc_start": None, "reason": "pid_absent"}
        with patch("continuity_tasks.process_evidence", return_value=dead):
            # An ended owner still needs the explicit flag.
            with self.assertRaisesRegex(TaskError, "pass --orphan"):
                self.tasks.resolve(self.receiver, row["task_id"], ["checked"])
            for evidence in ([], "", None):
                with self.assertRaises(TaskError):
                    self.tasks.resolve(self.receiver, row["task_id"], evidence, orphan=True)
            done = self.tasks.resolve(self.receiver, row["task_id"], ["log line 12"], orphan=True)
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["owner_instance_id"], self.sender)  # ownership is not transferred
        self.assertEqual(done["orphan_resolution"]["by_instance_id"], self.receiver)
        self.assertEqual(done["orphan_resolution"]["previous_owner_instance_id"], self.sender)
        self.assertEqual(done["orphan_resolution"]["owner_reason"], "pid_absent")
        self.assertEqual(done["orphan_resolution"]["by_runtime"], "codex")
        self.assertEqual(done["orphan_resolution"]["by_native_id"], "native-recipient")
        self.assertEqual(done["orphan_resolution"]["evidence"], ["log line 12"])
        self.assertIn("by_liveness", done["orphan_resolution"])
        self.assertEqual(self.tasks.list(), [])
        with self.assertRaises(TaskError):
            self.tasks.resolve(self.receiver, row["task_id"], ["again"], orphan=True)

    ALIVE = {"liveness": "alive", "proc_start": "x", "reason": "start_matches"}

    def test_closed_owner_with_live_process_is_not_orphaned_by_a_third_party(self) -> None:
        row = self.tasks.checkpoint(self.sender, title="live owner closed by someone else")
        self.store.close(self.sender)
        with patch("continuity_tasks.process_evidence", return_value=self.ALIVE), \
                self.assertRaisesRegex(TaskError, "live or unverifiable"):
            self.tasks.resolve(self.receiver, row["task_id"], ["verified"], orphan=True)
        self.assertEqual(self.tasks._read_task(row["task_id"])["status"], "in_progress")

    def _process_alive(self, owner_evidence: dict | None = None) -> ExitStack:
        stack = ExitStack()
        stack.enter_context(patch("continuity_store.process_evidence", return_value=self.ALIVE))
        stack.enter_context(patch("continuity_tasks.process_evidence",
                                  return_value=owner_evidence or self.ALIVE))
        return stack

    def _clear_pair(self, *, close_owner: bool = True, successor_patch: dict | None = None,
                    **owner_patch: object) -> tuple[str, str, dict]:
        """An owner with an open task, then the instance Claude's /clear starts in its process."""
        start = "Mon Jan  1 00:00:00 2001"
        owner = self.store.register("claude", "native-old", self.root / "c1", project_root=self.project,
                                    pid=12345, proc_start=start)["instance_id"]
        with patch("continuity_store.process_evidence", return_value=self.ALIVE):
            row = self.tasks.checkpoint(owner, title="work before /clear")
        if close_owner:
            self.store.close(owner)
        successor = self.store.register("claude", "native-new", self.root / "c1",
                                        project_root=self.project, pid=12345,
                                        proc_start=start)["instance_id"]
        with self.store.transaction() as data:
            data["instances"][owner]["created_at"] = "2026-11-27T00:00:00+00:00"
            data["instances"][owner].update(owner_patch)
            data["instances"][successor]["created_at"] = "2026-11-27T00:05:00+00:00"
            data["instances"][successor].update(successor_patch or {})
        return owner, successor, row

    def test_same_process_successor_takes_over_on_checkpoint(self) -> None:
        for close_owner in (True, False):
            with self.subTest(close_owner=close_owner):
                self.tearDown()
                self.setUp()
                owner, successor, row = self._clear_pair(close_owner=close_owner)
                with self._process_alive():
                    moved = self.tasks.checkpoint(successor, task_id=row["task_id"],
                                                  summary="continued after /clear")
                    self.assertEqual(moved["owner_instance_id"], successor)
                    self.assertEqual(moved["owner_native_id"], "native-new")
                    self.assertEqual(moved["summary"], "continued after /clear")
                    self.assertEqual(moved["handoffs"][-1]["from"], owner)
                    self.assertEqual(moved["handoffs"][-1]["to"], successor)
                    self.assertEqual(moved["handoffs"][-1]["via"], "same_process_predecessor")
                    self.assertEqual(self.tasks._read_task(row["task_id"])["owner_instance_id"],
                                     successor)
                    if not close_owner:
                        # The newer session is never the older one's predecessor.
                        with self.assertRaisesRegex(TaskError, "only the current task owner"):
                            self.tasks.checkpoint(owner, task_id=row["task_id"], summary="late")

    def test_same_process_successor_takes_over_on_offer(self) -> None:
        _, successor, row = self._clear_pair()
        with self._process_alive():
            offered = self.tasks.offer(successor, row["task_id"], "codex", "native-recipient")
        self.assertEqual(offered["owner_instance_id"], successor)
        self.assertEqual(offered["pending_transfer"]["offered_by"], successor)
        self.assertEqual(self.tasks._read_task(row["task_id"])["owner_instance_id"], successor)

    def test_same_process_successor_takes_over_on_resolve(self) -> None:
        owner, successor, row = self._clear_pair()
        with self._process_alive():
            done = self.tasks.resolve(successor, row["task_id"], ["verified"])
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["owner_instance_id"], successor)
        self.assertEqual(done["handoffs"][-1]["from"], owner)
        self.assertNotIn("orphan_resolution", done)

    def test_same_process_successor_waits_for_a_running_predecessor(self) -> None:
        for state in ("running", "blocked"):
            with self.subTest(turn_state=state):
                self.tearDown()
                self.setUp()
                # A turn still in progress may be a concurrent teammate in that process.
                owner, successor, row = self._clear_pair(close_owner=False, turn_state=state)
                with self._process_alive():
                    with self.assertRaisesRegex(TaskError, "only the current task owner"):
                        self.tasks.checkpoint(successor, task_id=row["task_id"], summary="x")
                    with self.assertRaisesRegex(TaskError, "only the current task owner"):
                        self.tasks.offer(successor, row["task_id"], "codex", "native-recipient")
                    with self.assertRaisesRegex(TaskError, "retry after its process exits"):
                        self.tasks.resolve(successor, row["task_id"], ["verified"], orphan=True)
                task = self.tasks._read_task(row["task_id"])
                self.assertEqual(task["owner_instance_id"], owner)
                self.assertEqual(task["status"], "in_progress")

    def test_successor_takeover_needs_the_full_same_process_proof(self) -> None:
        unknown = {"liveness": "unknown", "proc_start": None, "reason": "ps_timeout"}
        cases = {
            "codex owner": ({"runtime": "codex"}, {}, None),
            "codex successor": ({}, {"runtime": "codex"}, None),
            "same-second created_at": ({"created_at": "2026-11-27T00:05:00+00:00"}, {}, None),
            "another process": ({"pid": 12346}, {}, None),
            "owner without pid": ({"pid": None}, {}, None),
            "different start": ({"proc_start": "Tue Jan 2 00:00:00 2001"}, {}, None),
            "owner without start": ({"proc_start": None}, {}, None),
            "same native session": ({"native_id": "native-new"}, {}, None),
            "another project": ({}, {"project_root": str(self.root / "elsewhere")}, None),
            "unconfirmed liveness": ({}, {}, unknown),
        }
        for name, (owner_patch, successor_patch, owner_evidence) in cases.items():
            with self.subTest(name):
                self.tearDown()
                self.setUp()
                owner, successor, row = self._clear_pair(successor_patch=successor_patch,
                                                         **owner_patch)
                with self._process_alive(owner_evidence), \
                        self.assertRaisesRegex(TaskError, "only the current task owner"):
                    self.tasks.checkpoint(successor, task_id=row["task_id"], summary="x")
                self.assertEqual(self.tasks._read_task(row["task_id"])["owner_instance_id"], owner)

    def test_successor_cannot_take_over_from_an_unregistered_owner(self) -> None:
        owner, successor, row = self._clear_pair()
        with self.store.transaction() as data:
            del data["instances"][owner]
        with self._process_alive(), \
                self.assertRaisesRegex(TaskError, "only the current task owner"):
            self.tasks.checkpoint(successor, task_id=row["task_id"], summary="x")
        self.assertEqual(self.tasks._read_task(row["task_id"])["owner_instance_id"], owner)

    def test_successor_takeover_of_completed_task_writes_nothing(self) -> None:
        owner, successor, row = self._clear_pair(close_owner=False)
        with self._process_alive():
            self.tasks.resolve(owner, row["task_id"], ["done before /clear"])
            before = self.tasks._task_path(row["task_id"]).read_bytes()
            with self.assertRaisesRegex(TaskError, "cannot be reopened"):
                self.tasks.checkpoint(successor, task_id=row["task_id"], summary="x")
            with self.assertRaisesRegex(TaskError, "cannot be handed off"):
                self.tasks.offer(successor, row["task_id"], "codex", "native-recipient")
            with self.assertRaisesRegex(TaskError, "already been completed"):
                self.tasks.resolve(successor, row["task_id"], ["again"])
        self.assertEqual(self.tasks._task_path(row["task_id"]).read_bytes(), before)

    def test_closed_owner_without_pid_is_unverifiable(self) -> None:
        row = self.tasks.checkpoint(self.sender, title="pid-less closed owner")
        self.store.close(self.sender)
        with self.assertRaisesRegex(TaskError, "live or unverifiable") as refused:
            self.tasks.resolve(self.receiver, row["task_id"], ["verified"], orphan=True)
        # Only inactivity can change the verdict for an owner registered without a PID.
        self.assertIn("retry after 14 days without activity", str(refused.exception))
        self.assertNotIn("process exits", str(refused.exception))

    def age(self, task_id: str, owner_id: str, task_days: float, owner_days: float) -> None:
        """Backdate the task's updated_at and its owner instance's last_seen_at."""
        def stamp(days: float) -> str:
            return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        path = self.tasks._task_path(task_id)
        record = json.loads(path.read_text())
        record["updated_at"] = stamp(task_days)
        path.write_text(json.dumps(record))
        with self.store.transaction() as state:
            state["instances"][owner_id]["last_seen_at"] = stamp(owner_days)

    def test_unverifiable_owner_is_orphaned_only_after_14_inactive_days(self) -> None:
        row = self.tasks.checkpoint(self.sender, title="pid-less abandoned work")
        # The task is old but the owner was seen recently: refuse.
        self.age(row["task_id"], self.sender, task_days=30, owner_days=2)
        with self.assertRaisesRegex(TaskError, "14 days without activity"):
            self.tasks.resolve(self.receiver, row["task_id"], ["checked"], orphan=True)
        # The owner is quiet but the task moved 13 days ago: refuse.
        self.age(row["task_id"], self.sender, task_days=13, owner_days=30)
        with self.assertRaisesRegex(TaskError, "live or unverifiable"):
            self.tasks.resolve(self.receiver, row["task_id"], ["checked"], orphan=True)
        self.assertEqual(self.tasks._read_task(row["task_id"])["status"], "in_progress")
        # The flag is still required once the owner qualifies.
        self.age(row["task_id"], self.sender, task_days=15, owner_days=20)
        with self.assertRaisesRegex(TaskError, "pass --orphan"):
            self.tasks.resolve(self.receiver, row["task_id"], ["checked"])
        done = self.tasks.resolve(self.receiver, row["task_id"], ["stalled 15d"], orphan=True)
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["owner_instance_id"], self.sender)
        self.assertEqual(done["orphan_resolution"]["owner_reason"], "inactive_15d:pid_unavailable")

    def test_unparsable_activity_time_keeps_an_unverifiable_owner(self) -> None:
        row = self.tasks.checkpoint(self.sender, title="owner with broken clock")
        self.age(row["task_id"], self.sender, task_days=40, owner_days=40)
        with self.store.transaction() as state:
            state["instances"][self.sender]["last_seen_at"] = "2026-01-01T00:00:00"  # naive
        with self.assertRaisesRegex(TaskError, "live or unverifiable"):
            self.tasks.resolve(self.receiver, row["task_id"], ["checked"], orphan=True)
        self.assertEqual(self.tasks._read_task(row["task_id"])["status"], "in_progress")

    def test_idle_boundary_is_exact(self) -> None:
        row = self.tasks.checkpoint(self.sender, title="boundary work")
        just_under = 13 + 23 / 24 + 59 / 1440
        self.age(row["task_id"], self.sender, task_days=just_under, owner_days=just_under)
        with self.assertRaisesRegex(TaskError, "live or unverifiable"):
            self.tasks.resolve(self.receiver, row["task_id"], ["checked"], orphan=True)
        self.age(row["task_id"], self.sender, task_days=14 + 5 / 86400, owner_days=14 + 5 / 86400)
        done = self.tasks.resolve(self.receiver, row["task_id"], ["14d"], orphan=True)
        self.assertEqual(done["status"], "completed")

    def test_naive_task_updated_at_keeps_the_owner(self) -> None:
        row = self.tasks.checkpoint(self.sender, title="naive task stamp")
        self.age(row["task_id"], self.sender, task_days=40, owner_days=40)
        path = self.tasks._task_path(row["task_id"])
        record = json.loads(path.read_text())
        record["updated_at"] = "2026-01-01T00:00:00"
        path.write_text(json.dumps(record))
        with self.assertRaisesRegex(TaskError, "live or unverifiable"):
            self.tasks.resolve(self.receiver, row["task_id"], ["checked"], orphan=True)

    def test_future_timestamps_keep_the_owner(self) -> None:
        row = self.tasks.checkpoint(self.sender, title="clock skew")
        self.age(row["task_id"], self.sender, task_days=-1, owner_days=-1)
        with self.assertRaisesRegex(TaskError, "live or unverifiable"):
            self.tasks.resolve(self.receiver, row["task_id"], ["checked"], orphan=True)

    def test_same_conversation_in_another_instance_counts_as_activity(self) -> None:
        row = self.tasks.checkpoint(self.sender, title="moved conversation")
        moved = self.store.register("claude", "native-source", self.root / "moved-checkout",
                                    project_root=self.project)["instance_id"]
        self.assertNotEqual(moved, self.sender)
        self.age(row["task_id"], self.sender, task_days=30, owner_days=30)
        with self.store.transaction() as state:
            state["instances"][moved]["last_seen_at"] = (
                datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        with self.assertRaisesRegex(TaskError, "live or unverifiable"):
            self.tasks.resolve(self.receiver, row["task_id"], ["checked"], orphan=True)
        self.age(row["task_id"], moved, task_days=30, owner_days=30)
        done = self.tasks.resolve(self.receiver, row["task_id"], ["stalled"], orphan=True)
        self.assertEqual(done["status"], "completed")

    def test_dead_owner_waits_for_its_resumed_conversation(self) -> None:
        owner = self.store.register("claude", "native-resumed", self.root / "r1",
                                    project_root=self.project, pid=111,
                                    proc_start="a")["instance_id"]
        with patch("continuity_store.process_evidence", return_value=self.ALIVE):
            row = self.tasks.checkpoint(owner, title="work continued after resume")
        resumed = self.store.register("claude", "native-resumed", self.root / "r2",
                                      project_root=self.project, pid=222,
                                      proc_start="b")["instance_id"]
        self.assertNotEqual(resumed, owner)
        dead = {"liveness": "dead", "proc_start": None, "reason": "pid_absent"}
        def by_pid(live: set[int]) -> Callable[[int, str | None], dict[str, object]]:
            def probe(pid: int, start: str | None) -> dict[str, object]:
                return self.ALIVE if pid in live else dead
            return probe
        with patch("continuity_tasks.process_evidence", side_effect=by_pid({222})), \
                self.assertRaisesRegex(TaskError, "live or unverifiable in another instance"):
            self.tasks.resolve(self.receiver, row["task_id"], ["checked"], orphan=True)
        self.assertEqual(self.tasks._read_task(row["task_id"])["status"], "in_progress")
        # A dead resumed instance cannot be doing the work, however recently it was seen.
        with patch("continuity_tasks.process_evidence", side_effect=by_pid(set())):
            done = self.tasks.resolve(self.receiver, row["task_id"], ["both ended"], orphan=True)
        self.assertEqual(done["orphan_resolution"]["owner_reason"], "pid_absent")

    def test_resumed_conversation_closes_its_own_work(self) -> None:
        owner = self.store.register("claude", "native-self", self.root / "s1",
                                    project_root=self.project, pid=111,
                                    proc_start="a")["instance_id"]
        with patch("continuity_store.process_evidence", return_value=self.ALIVE):
            row = self.tasks.checkpoint(owner, title="work resumed in a new process")
            resumed = self.store.register("claude", "native-self", self.root / "s2",
                                          project_root=self.project, pid=222,
                                          proc_start="b")["instance_id"]
            third = self.store.register("claude", "native-self", self.root / "s3",
                                        project_root=self.project, pid=333,
                                        proc_start="c")["instance_id"]
        dead = {"liveness": "dead", "proc_start": None, "reason": "pid_absent"}
        def by_pid(live: set[int]) -> Callable[[int, str | None], dict[str, object]]:
            def probe(pid: int, start: str | None) -> dict[str, object]:
                return self.ALIVE if pid in live else dead
            return probe
        evidence = patch("continuity_store.process_evidence", return_value=self.ALIVE)
        # The resolver is not "another instance", but a third live one still is.
        with evidence, patch("continuity_tasks.process_evidence", side_effect=by_pid({222, 333})), \
                self.assertRaisesRegex(TaskError, "live or unverifiable in another instance"):
            self.tasks.resolve(resumed, row["task_id"], ["checked"], orphan=True)
        self.assertNotEqual(third, resumed)
        with evidence, patch("continuity_tasks.process_evidence", side_effect=by_pid({222})):
            done = self.tasks.resolve(resumed, row["task_id"], ["finished after resume"],
                                      orphan=True)
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["orphan_resolution"]["by_instance_id"], resumed)

    def test_blank_session_ids_are_not_one_conversation(self) -> None:
        owner = self.store.register("claude", "native-blank-a", self.root / "b1",
                                    project_root=self.project, pid=111,
                                    proc_start="a")["instance_id"]
        with patch("continuity_store.process_evidence", return_value=self.ALIVE):
            row = self.tasks.checkpoint(owner, title="owner with a damaged record")
        other = self.store.register("claude", "native-blank-b", self.root / "b2",
                                    project_root=self.project)["instance_id"]
        with self.store.transaction() as state:
            state["instances"][owner]["native_id"] = ""
            state["instances"][other]["native_id"] = ""
        dead = {"liveness": "dead", "proc_start": None, "reason": "pid_absent"}
        with patch("continuity_tasks.process_evidence",
                   side_effect=lambda pid, start: dead if pid == 111 else self.ALIVE):
            done = self.tasks.resolve(self.receiver, row["task_id"], ["checked"], orphan=True)
        self.assertEqual(done["status"], "completed")

    def test_codex_host_alive_is_not_conversation_evidence(self) -> None:
        row = self.tasks.checkpoint(self.receiver, title="codex conversation")
        with self.store.transaction() as state:
            self.assertEqual(state["instances"][self.receiver]["runtime"], "codex")
        with patch("continuity_tasks.process_evidence", return_value=self.ALIVE):
            with self.assertRaisesRegex(TaskError, "14 days without activity"):
                self.tasks.resolve(self.sender, row["task_id"], ["checked"], orphan=True)
            self.age(row["task_id"], self.receiver, task_days=20, owner_days=20)
            done = self.tasks.resolve(self.sender, row["task_id"], ["stalled 20d"], orphan=True)
        self.assertEqual(done["orphan_resolution"]["owner_reason"], "inactive_20d:start_matches")

    def test_live_claude_owner_waits_for_its_process_even_when_inactive(self) -> None:
        row = self.tasks.checkpoint(self.sender, title="idle but running claude")
        self.age(row["task_id"], self.sender, task_days=60, owner_days=60)
        with patch("continuity_tasks.process_evidence", return_value=self.ALIVE), \
                self.assertRaisesRegex(TaskError, "retry after its process exits"):
            self.tasks.resolve(self.receiver, row["task_id"], ["checked"], orphan=True)
        self.assertEqual(self.tasks._read_task(row["task_id"])["status"], "in_progress")

    def test_orphan_resolution_refuses_unregistered_owner(self) -> None:
        lost = self.tasks.checkpoint(self.receiver, title="owner record lost")
        path = self.tasks._task_path(lost["task_id"])
        record = json.loads(path.read_text())
        record["owner_instance_id"] = "missing-instance"
        path.write_text(json.dumps(record))
        with self.assertRaisesRegex(TaskError, "not registered"):
            self.tasks.resolve(self.receiver, lost["task_id"], ["verified"], orphan=True)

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
