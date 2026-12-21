#!/usr/bin/env python3
"""Configured CLI integration without touching user registries or knowledge."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CLI = Path(__file__).resolve().parents[1] / "infra/continuity.py"


class CLITests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.config = self.root / "config.json"
        self.settings = {"state_dir": str(self.root / "state"),
                         "handoff_dir": str(self.root / "handoff"),
                         "brain_dir": str(self.root / "brain"), "guard_checkouts": True}
        self.save()

    def save(self) -> None:
        self.config.write_text(json.dumps(self.settings))

    def tearDown(self) -> None:
        self.temp.cleanup()

    def run_cli(self, *args: str, payload: dict[str, object] | None = None,
                expected: int = 0) -> dict[str, object]:
        result = subprocess.run([sys.executable, str(CLI), "--config", str(self.config), *args],
                                input=json.dumps(payload) if payload else None,
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, expected, result.stderr)
        return json.loads(result.stdout if expected == 0 else result.stderr)

    def test_unreadable_working_directory_does_not_break_other_commands(self) -> None:
        """A hook can start in a folder the process may not read; only register needs it."""
        gone = self.root / "gone"
        gone.mkdir()
        script = ("import os, runpy, sys; os.chdir(sys.argv[1]); os.rmdir(sys.argv[1]); "
                  "sys.argv = sys.argv[2:]; sys.path.insert(0, os.path.dirname(sys.argv[0])); "
                  "runpy.run_path(sys.argv[0], run_name='__main__')")
        result = subprocess.run([sys.executable, "-c", script, str(gone), str(CLI),
                                 "--config", str(self.config), "status"],
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("sessions", json.loads(result.stdout))

    def _stop_all(self) -> Path:
        """Make every registered instance a stopped one: no such process, last seen long ago."""
        state_file = self.root / "state" / "state.json"
        state = json.loads(state_file.read_text())
        for row in state["instances"].values():
            row.update(pid=2 ** 22 + 7, proc_start="Thu Jan  1 00:00:00 2026",
                       last_seen_at="2026-01-01T00:00:00+00:00")
        state_file.write_text(json.dumps(state))
        return state_file

    def test_prune_keeps_handoff_offerer_and_refuses_unreadable_work_items(self) -> None:
        owner = self.run_cli("register", "--runtime", "claude", "--session", "owner",
                             "--cwd", str(self.root))["instance_id"]
        offerer = self.run_cli("register", "--runtime", "codex", "--session", "offerer",
                               "--cwd", str(self.root))["instance_id"]
        task = self.run_cli("checkpoint", "--instance", owner, "--title", "offered")
        record = self.root / "handoff" / "work-items" / f"{task['task_id']}.json"
        data = json.loads(record.read_text())
        data["pending_transfer"] = {"runtime": "claude", "native_id": "next",
                                    "offered_by": offerer, "offered_at": data["updated_at"]}
        record.write_text(json.dumps(data))
        state_file = self._stop_all()
        items = record.parent
        items.chmod(0)
        try:
            refused = self.run_cli("prune", "--auto", expected=1)
        finally:
            items.chmod(0o700)
        self.assertIn("work items unreadable", refused["error"])
        self.assertEqual(json.loads((self.root / "state" / "prune-last.json").read_text())["error"],
                         "TaskError")
        self.assertEqual(set(json.loads(state_file.read_text())["instances"]), {owner, offerer})
        self.assertEqual(self.run_cli("prune")["archived"], 0)
        self.assertEqual(set(json.loads(state_file.read_text())["instances"]), {owner, offerer})

    def test_prune_refuses_when_the_handoff_folder_is_missing(self) -> None:
        owner = self.run_cli("register", "--runtime", "claude", "--session", "owner",
                             "--cwd", str(self.root))["instance_id"]
        self.run_cli("checkpoint", "--instance", owner, "--title", "owned")
        state_file = self._stop_all()
        (self.root / "handoff").rename(self.root / "handoff-unmounted")
        refused = self.run_cli("prune", "--auto", expected=1)
        self.assertIn("work items unavailable", refused["error"])
        self.assertEqual(set(json.loads(state_file.read_text())["instances"]), {owner})
        self.assertFalse((self.root / "state" / "archive").exists())

    def test_prune_archives_stopped_instance_but_keeps_task_owner(self) -> None:
        owner = self.run_cli("register", "--runtime", "claude", "--session", "owner",
                             "--cwd", str(self.root))
        task = self.run_cli("checkpoint", "--instance", owner["instance_id"], "--title", "owned")
        gone = self.run_cli("register", "--runtime", "claude", "--session", "gone",
                            "--cwd", str(self.root))
        state_file = self._stop_all()
        preview = self.run_cli("prune", "--dry-run", "--auto")
        self.assertFalse((self.root / "state" / "prune-last.json").exists())
        self.assertEqual((preview["archived"], preview["remaining"]), (1, 1))
        self.assertEqual(set(json.loads(state_file.read_text())["instances"]),
                         {owner["instance_id"], gone["instance_id"]})
        result = self.run_cli("prune", "--auto")
        self.assertEqual(result["archived"], 1)
        self.assertEqual(set(json.loads(state_file.read_text())["instances"]), {owner["instance_id"]})
        self.assertEqual(json.loads((self.root / "state" / "prune-last.json").read_text())["archived"], 1)
        self.assertEqual(self.run_cli("tasks")[0]["task_id"], task["task_id"])

    def test_register_claim_close_dont_require_task_provider(self) -> None:
        del self.settings["handoff_dir"]
        self.save()
        instance = self.run_cli("register", "--runtime", "codex", "--session", "full-native",
                                "--cwd", str(self.root))
        self.run_cli("claim", "--instance", instance["instance_id"])
        self.run_cli("close", "--instance", instance["instance_id"])

    def test_full_workflow_and_queries_leave_bytes_and_mtime_unchanged(self) -> None:
        brain = self.root / "brain"
        brain.mkdir()
        (brain / "index.md").write_text("# Fixture knowledge index\n")
        instance = self.run_cli("register", "--runtime", "claude", "--session", "native-one",
                                "--cwd", str(self.root))
        iid = instance["instance_id"]
        self.run_cli("claim", "--instance", iid)
        task = self.run_cli("checkpoint", "--instance", iid, "--title", "fixture task",
                            "--summary", "verified fixture", "--next", "finish fixture")
        self.assertEqual(len(self.run_cli("tasks")), 1)
        self.run_cli("resolve", "--instance", iid, "--task", task["task_id"],
                     "--evidence", "fixture assertion passed")
        before = {str(p): (p.read_bytes(), p.stat().st_mtime_ns)
                  for p in self.root.rglob("*") if p.is_file()}
        for command in (("status",), ("tasks",), ("search", "fixture")):
            self.run_cli(*command)
        after = {str(p): (p.read_bytes(), p.stat().st_mtime_ns)
                 for p in self.root.rglob("*") if p.is_file()}
        self.assertEqual(before, after)

    def test_orphan_resolve_needs_the_flag_and_a_dead_owner_process(self) -> None:
        (self.root / "other").mkdir()
        owner = self.run_cli("register", "--runtime", "claude", "--session", "native-owner",
                             "--cwd", str(self.root), "--pid", str(os.getpid()))["instance_id"]
        other = self.run_cli("register", "--runtime", "codex", "--session", "native-other",
                             "--cwd", str(self.root / "other"))["instance_id"]
        task = self.run_cli("checkpoint", "--instance", owner, "--title", "abandoned fixture")
        # This test process exists, but with its recorded start falsified to the epoch it is
        # deterministically "pid_reused".
        state_file = self.root / "state" / "state.json"
        state = json.loads(state_file.read_text())
        state["instances"][owner]["proc_start"] = "Thu Jan  1 00:00:00 1970"
        state_file.write_text(json.dumps(state))
        # The common real case: the session-end hook has already closed the owner.
        self.run_cli("close", "--instance", owner)
        resolve = ("resolve", "--instance", other, "--task", task["task_id"],
                   "--evidence", "fixture verified elsewhere")
        self.assertIn("pass --orphan", self.run_cli(*resolve, expected=1)["error"])
        done = self.run_cli(*resolve, "--orphan")
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["orphan_resolution"]["by_instance_id"], other)
        self.assertEqual(done["orphan_resolution"]["owner_reason"], "pid_reused")
        self.assertEqual(self.run_cli("tasks"), [])

    def test_closing_a_pidless_owner_does_not_make_its_work_orphaned(self) -> None:
        (self.root / "other").mkdir()
        owner = self.run_cli("register", "--runtime", "claude", "--session", "native-owner",
                             "--cwd", str(self.root))["instance_id"]
        other = self.run_cli("register", "--runtime", "codex", "--session", "native-other",
                             "--cwd", str(self.root / "other"))["instance_id"]
        task = self.run_cli("checkpoint", "--instance", owner, "--title", "closed by a third party")
        self.run_cli("close", "--instance", owner)
        result = self.run_cli("resolve", "--instance", other, "--task", task["task_id"],
                              "--evidence", "fixture verified elsewhere", "--orphan", expected=1)
        self.assertIn("live or unverifiable", result["error"])

    def test_status_live_keeps_only_sessions_that_may_still_work(self) -> None:
        """--live hides ended, stopped and other-project sessions with their claims; the default
        view (read by sweepers and movers as a full liveness map) stays unfiltered."""
        project, other = self.root / "proj", self.root / "other"
        for folder in (project / "a", project / "b", project / "c", other):
            folder.mkdir(parents=True)

        def register(cwd: Path, *extra: str) -> str:
            return self.run_cli("register", "--runtime", "claude", "--session", cwd.name,
                                "--cwd", str(cwd), *extra)["instance_id"]

        live = register(project / "a", "--project", str(project))
        ended = register(project / "b", "--project", str(project))
        stopped = register(project / "c", "--project", str(project))
        elsewhere = register(other)
        for instance in (live, stopped, elsewhere):
            self.run_cli("claim", "--instance", instance)
        self.run_cli("close", "--instance", ended)
        state_file = self.root / "state" / "state.json"
        state = json.loads(state_file.read_text())
        state["instances"][stopped].update(pid=2 ** 22 + 7, proc_start="Thu Jan  1 00:00:00 2026")
        state_file.write_text(json.dumps(state))

        def ids(data: dict[str, object]) -> set[str]:
            return {row["instance_id"] for row in data["sessions"]}

        full = self.run_cli("status", "--project", str(project))
        self.assertEqual(ids(full), {live, ended, stopped, elsewhere})
        self.assertEqual(len(full["claims"]), 3)
        self.assertNotIn("omitted", full)
        self.assertNotIn("full_view", full)

        scoped = self.run_cli("status", "--project", str(project), "--live")
        self.assertEqual(ids(scoped), {live})
        self.assertEqual(set(scoped["claims"]), {f"checkout:{(project / 'a').resolve()}"})
        self.assertEqual(scoped["omitted"]["sessions"], 3)
        self.assertEqual(scoped["omitted"]["claims"], 2)

        everywhere = self.run_cli("status", "--live")
        self.assertEqual(ids(everywhere), {live, elsewhere})
        self.assertEqual(len(everywhere["claims"]), 2)
        self.assertEqual(everywhere["omitted"]["sessions"], 2)

        # A claim whose owner the store no longer holds still refuses overlapping claims.
        state = json.loads(state_file.read_text())
        del state["instances"][elsewhere]
        state_file.write_text(json.dumps(state))
        orphan = self.run_cli("status", "--project", str(project), "--live")
        self.assertIn(f"checkout:{other.resolve()}", orphan["claims"])

    def test_status_live_project_scope_matches_the_hook_and_keeps_refusing_claims(self) -> None:
        """A project's --live view matches sessions by alias or by a checkout inside it (legacy
        rows through a linked path too), keeps its own overlaps, and keeps other projects' claims
        that still refuse a claim here: a shared name, or a checkout above the project."""
        up = self.root / "up"
        project, mirror, other = up / "proj", self.root / "mirror", self.root / "other"
        for folder in (project / "x", project / "y", mirror, other / "m", other / "n",
                       other / "g", self.root / "z", self.root / "outer" / "tree"):
            folder.mkdir(parents=True)
        worktree = project / ".worktrees" / "w"
        subprocess.run(["git", "init", "-q", str(project)], check=True)
        subprocess.run(["git", "-C", str(project), "worktree", "add", "-q", "--orphan", "-b", "w",
                        str(worktree)], check=True, capture_output=True)
        (self.root / "link").symlink_to(project)
        registry = self.root / "registry"
        registry.mkdir()
        for name, cwd in (("legacy-here", self.root / "link" / "x"), ("legacy-mirror", mirror),
                          ("legacy-away", other)):
            (registry / f"{name}.json").write_text(
                json.dumps({"sessionId": name, "pid": 0, "cwd": str(cwd)}))
        self.settings.update(artifact_aliases={str(mirror.resolve()): str(project.resolve())},
                             session_globs=[str(registry / "*.json")])
        self.save()

        def register(cwd: Path, root: Path) -> str:
            return self.run_cli("register", "--runtime", "claude", "--session", cwd.name,
                                "--cwd", str(cwd), "--project", str(root))["instance_id"]

        inside = register(project / "x", self.root / "z")  # another project root, checkout here
        peer, peer2 = register(project / "y", project), register(project, project)
        aliased = register(self.root / "outer" / "tree", mirror)  # a worktree outside its repo
        above, sharer, away = register(up, up), register(other / "m", other), register(other / "n", other)
        gone, outer = register(other / "g", other), register(self.root / "outer", self.root / "outer")
        self.run_cli("claim", "--instance", above)
        self.run_cli("claim", "--instance", outer)
        self.run_cli("claim", "--instance", sharer, "render-queue")
        self.run_cli("claim", "--instance", gone, "old-queue")
        self.run_cli("claim", "--instance", away)
        state_file = self.root / "state" / "state.json"
        state = json.loads(state_file.read_text())
        for instance in (peer, peer2, sharer, away):
            state["instances"][instance]["changed_paths"] = ["f.py"]
        state["instances"][gone].update(pid=2 ** 22 + 7, proc_start="Thu Jan  1 00:00:00 2026")
        state_file.write_text(json.dumps(state))

        # The same project asked for by its folder, an alias of it or one of its worktrees.
        for query in (project, mirror, worktree):
            view = self.run_cli("status", "--project", str(query), "--live")
            self.assertEqual({row["instance_id"] for row in view["sessions"]},
                             {inside, peer, peer2, aliased}, query)
            self.assertEqual({row["native_id"] for row in view["legacy_sessions"]},
                             {"legacy-here", "legacy-mirror"}, query)
            self.assertEqual(set(view["claims"]),
                             {f"checkout:{up.resolve()}", f"checkout:{(self.root / 'outer').resolve()}",
                              "shared:render-queue"}, query)
            self.assertEqual([set(row["instances"]) for row in view["overlaps"]], [{peer, peer2}])
            self.assertEqual(view["omitted"], {"sessions": 5, "claims": 2, "legacy_sessions": 1,
                                               "overlaps": 1}, query)

    def test_corrupt_provider_is_reported_as_unverified(self) -> None:
        registry = self.root / "registry.json"
        registry.write_text("[]")
        self.settings["session_globs"] = [str(registry)]
        self.save()
        result = self.run_cli("status")
        self.assertTrue(result["provider_errors"])

    def test_legacy_change_feed_is_bounded_and_advisory_only(self) -> None:
        feed = self.root / "feed.jsonl"
        feed.write_text("\n".join(json.dumps({"path": str(self.root / f"file{i}.py"), "ts": str(i)})
                                  for i in range(12)) + "\n")
        self.settings["coord_feed"] = str(feed)
        self.save()
        before = feed.read_bytes(), feed.stat().st_mtime_ns
        data = self.run_cli("status")
        self.assertEqual(len(data["advisory_feed"]), 5)
        self.assertFalse(data["advisory_feed"][0]["authoritative"])
        self.assertEqual((feed.read_bytes(), feed.stat().st_mtime_ns), before)

    def test_unreadable_ownership_fails_closed_as_native_json(self) -> None:
        state = self.root / "state/state.json"
        state.parent.mkdir()
        state.write_text("invalid")
        result = self.run_cli("hook", "--runtime", "codex", payload={
            "hook_event_name": "PreToolUse", "session_id": "native-one",
            "cwd": str(self.root), "tool_name": "Edit",
            "tool_input": {"file_path": str(self.root / "file.py")}})
        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_pretool_bad_or_missing_config_fails_closed(self) -> None:
        payload = {"hook_event_name": "PreToolUse", "session_id": "native-one",
                   "cwd": str(self.root), "tool_name": "Edit",
                   "tool_input": {"file_path": str(self.root / "file.py")}}
        for contents in ("invalid", "[]", '{"state_dir":null}'):
            self.config.write_text(contents)
            out = self.run_cli("hook", "--runtime", "codex", payload=payload)
            self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        self.config.unlink()
        out = self.run_cli("hook", "--runtime", "codex", payload=payload)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertFalse((self.root / "state").exists())

    def test_capture_instance_identity_must_match(self) -> None:
        owner = self.run_cli("register", "--runtime", "claude", "--session", "native-owner",
                            "--cwd", str(self.root))
        result = self.run_cli("capture", "--runtime", "codex", "--session", "another-native",
                              "--instance", owner["instance_id"], "--transcript", str(self.root / "missing"), expected=1)
        self.assertIn("identity", result["error"])
        self.assertFalse((self.root / "brain").exists())


if __name__ == "__main__":
    unittest.main()
