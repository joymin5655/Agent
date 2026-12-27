#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

INFRA = Path(__file__).resolve().parents[1] / "infra"
sys.path.insert(0, str(INFRA))
from continuity_hook import handle  # noqa: E402
from continuity_store import ContinuityStore  # noqa: E402


class HookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.config = {"state_dir": str(self.root / "state"), "managed_roots": [str(self.repo)],
                       "handoff_dir": str(self.root / "handoff"), "guard_checkouts": True}

    def tearDown(self) -> None:
        self.temp.cleanup()

    def event(self, event: str, sid: str = "native-one", **extra: object) -> dict[str, object]:
        return {"hook_event_name": event, "session_id": sid, "cwd": str(self.repo), **extra}

    def test_outside_session_is_ignored_by_default(self) -> None:
        event = self.event("SessionStart", cwd=str(self.root))
        self.assertEqual(handle(self.config, "codex", event), {})
        self.assertFalse((self.root / "state").exists())

    def test_opt_in_observes_home_lifecycle_without_claiming_home(self) -> None:
        self.config["observe_all_sessions"] = True
        for event in ("SessionStart", "UserPromptSubmit", "Stop"):
            handle(self.config, "codex", self.event(event, cwd=str(self.root)))
        state = ContinuityStore(self.root / "state").read()
        self.assertEqual(len(state["instances"]), 1)
        instance = next(iter(state["instances"].values()))
        self.assertEqual(instance["checkout"], str(self.root))
        self.assertEqual(instance["turn_state"], "idle")
        self.assertFalse(state["claims"])

    def test_event_log_keeps_one_previous_generation_at_the_limit(self) -> None:
        from continuity_hook import EVENT_LOG_LIMIT_BYTES, _record
        state = self.root / "state"
        state.mkdir()
        log = state / "hook-events.jsonl"
        with log.open("wb") as out:
            out.truncate(EVENT_LOG_LIMIT_BYTES)
        _record(self.config, "codex", "n", "i", "Stop", "observed")
        self.assertEqual((state / "hook-events.jsonl.1").stat().st_size, EVENT_LOG_LIMIT_BYTES)
        self.assertEqual(len(log.read_text().splitlines()), 1)
        _record(self.config, "codex", "n", "i", "Stop", "observed")
        self.assertEqual(len(log.read_text().splitlines()), 2)

    def test_session_start_runs_the_daily_prune_in_the_background(self) -> None:
        source = self.root / "config.json"
        self.config.update(observe_all_sessions=True, config_path=str(source))
        (self.root / "handoff").mkdir()
        source.write_text(json.dumps(self.config))
        marker = self.root / "state" / "prune-last.json"
        handle(self.config, "codex", self.event("SessionStart"))
        deadline = time.time() + 20
        while time.time() < deadline and "finished_at" not in json.loads(marker.read_text()):
            time.sleep(0.2)
        row = json.loads(marker.read_text())
        self.assertEqual(row.get("archived"), 0, row)
        stamp = marker.stat().st_mtime_ns
        handle(self.config, "codex", self.event("SessionStart", sid="native-two"))
        self.assertEqual(stamp, marker.stat().st_mtime_ns)  # once per interval

    def test_simultaneous_session_starts_start_one_prune(self) -> None:
        import threading

        import continuity
        from continuity_hook import _start_prune
        source = self.root / "config.json"
        source.write_text("{}")
        self.config["config_path"] = str(source)
        real_due = continuity.prune_due

        def slow_due(folder: str | os.PathLike[str]) -> bool:  # widen the window between the check and the stamp
            due = real_due(folder)
            time.sleep(0.3)
            return due
        errors = []

        def start() -> None:
            try:
                _start_prune(self.config)
            except Exception as error:  # surfaced below; a thread would swallow it
                errors.append(error)
        with patch.object(continuity, "prune_due", side_effect=slow_due), \
                patch("continuity_hook.subprocess.Popen") as popen:
            threads = [threading.Thread(target=start) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(popen.call_count, 1)

    def test_daily_prune_is_skipped_when_disabled_or_unconfigured(self) -> None:
        self.config["observe_all_sessions"] = True
        handle(self.config, "codex", self.event("SessionStart"))  # no config_path
        source = self.root / "config.json"
        source.write_text("{}")
        self.config.update(config_path=str(source), auto_prune=False)
        handle(self.config, "codex", self.event("SessionStart", sid="native-two"))
        self.assertFalse((self.root / "state" / "prune-last.json").exists())

    def test_home_chat_managed_edit_still_checks_peer_claim(self) -> None:
        store = ContinuityStore(self.root / "state")
        peer = store.register("claude", "other", str(self.repo))
        store.claim(peer["instance_id"])
        for observe in (False, True):
            self.config["observe_all_sessions"] = observe
            out = handle(self.config, "codex", self.event("PreToolUse", cwd=str(self.root),
                         tool_name="Edit", tool_input={"file_path": str(self.repo / "file.py")}))
            self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(set(store.read()["claims"]), {"checkout:" + str(self.repo)})

    def test_outside_edit_and_shell_do_not_acquire_home_checkout(self) -> None:
        self.config.update(observe_all_sessions=True, guard_shell_commands=True)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        for tool, args in (("Edit", {"file_path": str(self.root / "outside.py")}),
                           ("Bash", {"command": "touch outside.py", "workdir": str(self.root)})):
            handle(self.config, "codex", self.event("PreToolUse", cwd=str(self.root),
                   tool_name=tool, tool_input=args))
        self.assertFalse(ContinuityStore(self.root / "state").read()["claims"])

    def test_managed_subdirectory_never_claims_parent_git_checkout(self) -> None:
        self.config["observe_all_sessions"] = True
        managed = self.root / "managed"
        managed.mkdir()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        self.config["managed_roots"] = [str(managed)]
        handle(self.config, "codex", self.event("PreToolUse", cwd=str(self.root),
               tool_name="Edit", tool_input={"file_path": str(managed / "file.py")}))
        self.assertFalse(ContinuityStore(self.root / "state").read()["claims"])

    def test_precompact_captures_home_session_without_ending_turn(self) -> None:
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

    def test_capture_failure_reports_unverified_without_raw_outputs(self) -> None:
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

    def test_missing_native_id_does_not_invent_identity(self) -> None:
        handle(self.config, "codex", {"hook_event_name": "SessionStart", "cwd": str(self.repo)})
        self.assertFalse((self.root / "state").exists())

    def test_stop_is_checkpoint_not_completed_or_ended(self) -> None:
        handle(self.config, "codex", self.event("SessionStart"))
        handle(self.config, "codex", self.event("Stop"))
        rows = ContinuityStore(self.root / "state").read()["instances"]
        self.assertEqual(len(rows), 1)
        item = next(iter(rows.values()))
        self.assertNotEqual(item["state"], "ended")
        self.assertEqual(item["turn_state"], "idle")

    def test_competing_physical_checkout_blocks_write(self) -> None:
        store = ContinuityStore(self.root / "state")
        other = store.register("claude", "other", str(self.repo))
        store.claim(other["instance_id"])
        out = handle(self.config, "codex", self.event("PreToolUse", tool_name="Edit",
                     tool_input={"file_path": str(self.repo / "file.py")}))
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_different_worktree_remains_independent(self) -> None:
        store = ContinuityStore(self.root / "state")
        sibling = self.root / "sibling"
        sibling.mkdir()
        other = store.register("claude", "other", str(sibling), project_root=str(self.repo))
        store.claim(other["instance_id"])
        out = handle(self.config, "codex", self.event("PreToolUse", tool_name="Edit",
                     tool_input={"file_path": str(self.repo / "file.py")}))
        self.assertNotEqual(out.get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

    def test_add_under_missing_parent_still_checks_checkout(self) -> None:
        store = ContinuityStore(self.root / "state")
        other = store.register("claude", "other", str(self.repo))
        store.claim(other["instance_id"])
        target = self.repo / "missing" / "nested" / "new.py"
        out = handle(self.config, "codex", self.event("PreToolUse", tool_name="apply_patch",
                     tool_input={"command": "*** Begin Patch\n*** Add File: " + str(target)
                                 + "\n+print('fixture')\n*** End Patch"}))
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_unknown_end_does_not_release_current_owner(self) -> None:
        handle(self.config, "codex", self.event("SessionStart"))
        store = ContinuityStore(self.root / "state")
        current = next(iter(store.read()["instances"].values()))
        store.claim(current["instance_id"])
        handle(self.config, "codex", self.event("SessionEnd"))
        self.assertTrue(store.read()["claims"])

    def test_shell_read_does_not_acquire_checkout(self) -> None:
        handle(self.config, "codex", self.event("PreToolUse", tool_name="Bash",
                                               tool_input={"command": "git status --short"}))
        self.assertFalse(ContinuityStore(self.root / "state").read()["claims"])

    def test_explicit_end_token_closes_named_instance(self) -> None:
        with patch("continuity_hook.process_identity", return_value=(None, None)):
            # Unknown processes deliberately cannot prove a clear is same run.
            handle(self.config, "codex", self.event("SessionStart", source="startup"))
        store = ContinuityStore(self.root / "state")
        iid = next(iter(store.read()["instances"]))
        handle(self.config, "codex", self.event("SessionEnd", continuity_instance_id=iid))
        self.assertEqual(store.read()["instances"][iid]["state"], "ended")

    def test_verified_process_reuses_instance_on_clear(self) -> None:
        with patch("continuity_hook.process_identity", return_value=(1234, "fixture-start")), \
             patch("continuity_store.process_evidence", return_value={"liveness": "unknown"}):
            handle(self.config, "codex", self.event("SessionStart", source="startup"))
            handle(self.config, "codex", self.event("SessionStart", source="clear"))
        self.assertEqual(len(ContinuityStore(self.root / "state").read()["instances"]), 1)


CONTINUITY = INFRA / "continuity.py"
SLOW_SHIM = (
    "import os, signal, time\n"
    "_real = os.path.exists\n"
    "def _slow(path, *a, **k):\n"
    "    flag = os.environ.get('CNTC_SLOW_FLAG')\n"
    "    if flag and 'slowvol' in str(path) and not _real(flag):\n"
    "        open(flag, 'w').close()  # only the first caller is slow\n"
    "        if os.environ.get('CNTC_BLOCK_SIGNALS'):  # stand-in for an uninterruptible kernel wait\n"
    "            signal.pthread_sigmask(signal.SIG_BLOCK, set(signal.Signals) - {signal.SIGKILL, signal.SIGSTOP})\n"
    "        time.sleep(8)\n"
    "    return _real(path, *a, **k)\n"
    "os.path.exists = _slow\n"
)


class NoticeBudgetTests(unittest.TestCase):
    """Real hook processes with a time budget; nothing under the real home is read or written."""

    BUDGET = 1.0
    SLACK = 2.0

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="cntc-")
        self.root = Path(self.temp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.state = self.root / "state"
        self.handoff = self.root / "handoff"
        self.handoff.mkdir()
        (self.handoff / "a.md").write_text("cwd: " + str(self.root / "slowvol" / "proj") + "\n")
        (self.root / "module.js").write_text("// fixture\n")
        (self.root / "sessions").mkdir()
        (self.root / "home").mkdir()
        self.adapter = self.root / "adapter.py"
        self.adapter.write_text("import sys\nsys.stdin.read()\nprint('[]')\n")
        slow = self.root / "slow-node.sh"
        slow.write_text("#!/bin/sh\nsleep 8\necho '[]'\n")
        slow.chmod(0o755)
        self.slow_node = str(slow)
        shim = self.root / "shim"
        shim.mkdir()
        (shim / "sitecustomize.py").write_text(SLOW_SHIM)
        self.shim = str(shim)
        self.env = {**os.environ, "HOME": str(self.root / "home"),
                    "CLAUDE_SESSIONS_DIR": str(self.root / "sessions"),
                    "HANDOFF_LOG_DIR": str(self.root / "logs"), "CNTC_SLOW_FLAG": str(self.root / "slow-flag"),
                    "PYTHONDONTWRITEBYTECODE": "1"}
        self.env.pop("CLAUDE_SESSIONS_GLOB", None)
        self.env.pop("CONTINUITY_CONFIG", None)

    def tearDown(self) -> None:
        # A worker left running past its turn must finish before the folder goes away.
        deadline = time.time() + 30
        while time.time() < deadline and self.processes():
            time.sleep(0.3)
        self.temp.cleanup()

    def processes(self) -> list[str]:
        out = subprocess.run(["ps", "-axo", "command="], capture_output=True, text=True).stdout
        return [line for line in out.splitlines() if str(self.root) in line]

    def workers(self) -> list[str]:
        return [p for p in self.processes() if " notice-worker " in p and "continuity.py" in p]

    def configure(self, node: str, **extra: object) -> Path:
        config = {"state_dir": str(self.state), "managed_roots": [str(self.repo)],
                  "handoff_dir": str(self.handoff), "handoff_adapter": str(self.adapter),
                  "handoff_module": str(self.root / "module.js"), "node": node,
                  "notice_budget_seconds": self.BUDGET, **extra}
        path = self.root / "config.json"
        path.write_text(json.dumps(config))
        return path

    def hook(self, config: Path, event: str = "UserPromptSubmit",
             shim: str | None = None) -> tuple[subprocess.CompletedProcess[str], float]:
        env = dict(self.env)
        if shim:
            env["PYTHONPATH"] = self.shim
            if shim == "block":
                env["CNTC_BLOCK_SIGNALS"] = "1"
        payload = {"hook_event_name": event, "session_id": "native-budget", "cwd": str(self.repo)}
        started = time.monotonic()
        run = subprocess.run([sys.executable, "-B", str(CONTINUITY), "--config", str(config), "hook",
                              "--runtime", "codex"], input=json.dumps(payload), capture_output=True,
                             text=True, env=env, timeout=40)
        return run, time.monotonic() - started

    def events(self) -> list[dict[str, object]]:
        path = self.state / "hook-events.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def outcomes(self) -> list[object]:
        return [e["outcome"] for e in self.events()]

    def wait_for_cache(self, seconds: int = 20) -> bool:
        cache = self.state / "legacy-list-cache.json"
        deadline = time.time() + seconds
        while time.time() < deadline and not cache.exists():
            time.sleep(0.2)
        return cache.exists()

    def wait_for_no_worker(self, seconds: int = 20) -> bool:
        deadline = time.time() + seconds
        while time.time() < deadline and self.workers():
            time.sleep(0.2)
        return not self.workers()

    def assert_clean(self) -> None:
        self.assertEqual([p.name for p in self.state.glob(".state-*")], [])
        self.assertEqual([p.name for p in self.state.glob(".work-item-*")], [])
        self.assertEqual([p.name for p in self.state.glob(".notice-lock-*")], [])
        self.assertEqual([p.name for p in self.root.rglob("__pycache__")], [])

    def assert_budget_cycle(self, config: Path, shim: str | None) -> None:
        run, elapsed = self.hook(config, shim=shim)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertLess(elapsed, self.BUDGET + self.SLACK)
        # The hook prints nothing for an empty result, which hosts read as `{}`.
        self.assertIn(run.stdout.strip(), ("", "{}"))
        self.assertIn("notice_budget_exceeded", self.outcomes())
        self.assertTrue(self.wait_for_cache(), "worker did not fill the cache")
        self.assertTrue(self.wait_for_no_worker())
        # The worker must not mark an undelivered notice as delivered.
        self.assertFalse((self.state / "delivery").exists())
        self.assertFalse((self.state / "notice-worker.lock").exists())
        run, elapsed = self.hook(config, shim=shim)
        self.assertLess(elapsed, 4.0)
        self.assertIn("[continuity] Shared state is evidence", run.stdout)
        self.assert_clean()

    def test_slow_adapter_is_cut_off_and_next_turn_uses_cache(self) -> None:
        self.assert_budget_cycle(self.configure(self.slow_node), shim=None)

    def test_slow_folder_check_is_cut_off_and_next_turn_uses_cache(self) -> None:
        self.assert_budget_cycle(self.configure(sys.executable), shim="slow")

    def test_signal_blocked_folder_check_does_not_hold_the_hook(self) -> None:
        # The wait that never yields: the hook process must not be the one stuck in it.
        self.assert_budget_cycle(self.configure(sys.executable), shim="block")

    def test_fast_path_delivers_as_before(self) -> None:
        config = self.configure(sys.executable, notice_budget_seconds=30)
        run, _ = self.hook(config)
        self.assertIn("[continuity] Shared state is evidence", run.stdout)
        out = json.loads(run.stdout)
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertNotIn("notice_budget_exceeded", self.outcomes())
        self.assertTrue((self.state / "delivery").exists())
        self.assertFalse((self.state / "notice-worker.lock").exists())
        # Same notice is not delivered twice.
        run, _ = self.hook(config)
        self.assertEqual(run.stdout.strip(), "")
        self.assertTrue(self.wait_for_no_worker())
        self.assert_clean()

    def test_overlapping_workers_are_not_started(self) -> None:
        config = self.configure(self.slow_node)
        for count in range(3):
            run, elapsed = self.hook(config)
            self.assertEqual(run.returncode, 0)
            if count:
                self.assertLess(elapsed, self.BUDGET + self.SLACK)
        self.assertEqual(len(self.workers()), 1, self.workers())
        self.assertEqual(self.outcomes().count("notice_budget_exceeded"), 1)
        self.assertEqual(self.outcomes().count("notice_worker_busy"), 2)
        self.assertTrue(self.wait_for_cache())
        self.assertTrue(self.wait_for_no_worker())

    def test_turn_waits_for_a_short_lived_holder_and_still_gets_its_notice(self) -> None:
        # Two sessions submitting at once: the later one waits within its budget, not drops.
        self.state.mkdir()
        import threading
        holder = subprocess.Popen(["sleep", "0.5"])
        reaper = threading.Thread(target=holder.wait)  # reap at once: a zombie still looks alive
        reaper.start()
        (self.state / "notice-worker.lock").write_text(json.dumps({"pid": holder.pid}))
        try:
            run, elapsed = self.hook(self.configure(sys.executable, notice_budget_seconds=5))
        finally:
            reaper.join()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("[continuity] Shared state is evidence", run.stdout)
        self.assertEqual(self.outcomes().count("notice_worker_busy"), 0)
        self.assertLess(elapsed, 5 + self.SLACK)
        self.assertFalse((self.state / "notice-worker.lock").exists())
        self.assertTrue(self.wait_for_no_worker())
        self.assert_clean()

    def test_live_holder_is_kept_even_when_lock_is_old(self) -> None:
        self.state.mkdir()
        lock = self.state / "notice-worker.lock"
        lock.write_text(json.dumps({"pid": os.getpid()}))
        old = time.time() - 3600
        os.utime(lock, (old, old))
        run, elapsed = self.hook(self.configure(sys.executable))
        self.assertEqual(run.stdout.strip(), "")
        self.assertLess(elapsed, self.BUDGET + self.SLACK)
        self.assertEqual(self.outcomes().count("notice_worker_busy"), 1)
        self.assertTrue(lock.exists())
        self.assertEqual(self.workers(), [])

    def test_dead_or_unreadable_lock_is_taken_over(self) -> None:
        dead = subprocess.Popen(["true"])
        dead.wait()
        for content in (json.dumps({"pid": dead.pid}), "not json", ""):
            self.state.mkdir(exist_ok=True)
            (self.state / "notice-worker.lock").write_text(content)
            run, _ = self.hook(self.configure(sys.executable, notice_budget_seconds=30))
            self.assertEqual(self.outcomes().count("notice_worker_busy"), 0, content)
            self.assertFalse((self.state / "notice-worker.lock").exists(), content)
            for stale in (self.state / "delivery").glob("*"):
                stale.unlink()
        self.assertTrue(self.wait_for_no_worker())
        self.assert_clean()

    def test_worker_failure_frees_the_lock_and_reports_unavailable(self) -> None:
        run, _ = self.hook(self.configure(sys.executable, notice_budget_seconds=30, session_globs=5))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("Provider unavailable", run.stdout)
        self.assertFalse((self.state / "notice-worker.lock").exists())
        self.assertTrue(self.wait_for_no_worker())
        self.assert_clean()

    def test_worker_frees_the_lock_on_every_error_path(self) -> None:
        import continuity_hook
        lock = self.root / "lock"
        for value in (None, "{not json"):
            lock.write_text(json.dumps({"pid": os.getpid()}))
            written = []
            env = {k: v for k, v in os.environ.items() if k != "CONTINUITY_NOTICE_CONFIG"}
            if value:
                env["CONTINUITY_NOTICE_CONFIG"] = value
            with patch.dict(os.environ, env, clear=True), \
                 patch.object(continuity_hook.os, "write", side_effect=lambda fd, data: written.append(data) or len(data)):
                self.assertEqual(continuity_hook.run_notice_worker(str(lock), str(self.repo), "i"), 0)
            self.assertFalse(lock.exists())
            self.assertIn(b'"error"', b"".join(written))
        # A lock that names another holder is left alone.
        lock.write_text(json.dumps({"pid": 1}))
        continuity_hook._release(lock, os.getpid())
        self.assertTrue(lock.exists())

    def test_budget_values(self) -> None:
        from continuity_hook import _budget
        for bad in ("x", "Infinity", float("inf"), "nan", float("nan"), None, -1, 0, "-1"):
            self.assertEqual(_budget({"notice_budget_seconds": bad}), 3.0, bad)
        self.assertEqual(_budget({}), 3.0)
        self.assertEqual(_budget({"notice_budget_seconds": "2.5"}), 2.5)
        self.assertEqual(_budget({"notice_budget_seconds": 1e9}), 10.0)
        self.assertEqual(_budget({"notice_budget_seconds": 10}), 10.0)

    def test_infinite_budget_in_config_still_runs(self) -> None:
        config = self.configure(sys.executable, notice_budget_seconds="Infinity")
        run, _ = self.hook(config)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("[continuity] Shared state is evidence", run.stdout)
        self.assertTrue(self.wait_for_no_worker())


class SlimNoticeTests(unittest.TestCase):
    """The notice is re-sent only when the work changes, and stays short."""

    def setUp(self) -> None:
        from continuity_tasks import Tasks
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.config = {"state_dir": str(self.root / "state"), "managed_roots": [str(self.repo)],
                       "handoff_dir": str(self.root / "handoff")}
        self.store = ContinuityStore(self.config["state_dir"])
        self.tasks = Tasks(self.config, self.store)
        self.me = self.store.register("claude", "me", self.repo, project_root=self.repo)["instance_id"]
        self.peer = self.store.register("codex", "peer", self.repo, project_root=self.repo)["instance_id"]

    def tearDown(self) -> None:
        self.temp.cleanup()

    def compute(self) -> tuple[dict[str, object], str]:
        from continuity_hook import _compute
        return _compute(self.config, self.me, self.repo)

    def test_peer_turn_state_does_not_resend_the_notice(self) -> None:
        _, before = self.compute()
        self.store.checkpoint(self.peer, turn_state="running")
        compact, after = self.compute()
        self.assertEqual(before, after)
        for session in compact["sessions"]:
            self.assertNotIn("turn_state", session)
            self.assertNotIn("liveness", session)

    def test_tasks_carry_title_and_next_action_only(self) -> None:
        row = self.tasks.checkpoint(self.peer, title="ship it", next_action="run tests",
                                    summary="long summary " * 50, evidence=[str(self.repo / "plan.md")])
        compact, before = self.compute()
        self.assertEqual(compact["tasks"], [{"task_id": row["task_id"], "title": "ship it",
                                             "status": "in_progress", "next_action": "run tests"}])
        self.tasks.checkpoint(self.peer, task_id=row["task_id"], next_action="merge")
        _, after = self.compute()
        self.assertNotEqual(before, after)

    def test_warnings_come_before_long_lists_so_the_cap_keeps_them(self) -> None:
        compact, _ = self.compute()
        keys = list(compact)
        for short in ("provider_errors", "claims"):
            self.assertLess(keys.index(short), keys.index("sessions"))
            self.assertLess(keys.index(short), keys.index("tasks"))
        # The legacy feed is advisory only: it goes last so it never pushes the task list out.
        self.assertEqual(keys[-1], "advisory_feed")

    def test_own_edits_are_left_out_of_the_feed_and_do_not_resend(self) -> None:
        import continuity
        real_view = continuity.view

        def view_with(feed: list[dict[str, str]]) -> Callable[..., dict[str, object]]:
            def fake(*a: object, **k: object) -> dict[str, object]:
                data = real_view(*a, **k)
                data["advisory_feed"] = feed
                return data
            return fake

        peer_edit = {"ts": "t1", "sid8": "peer0000", "path": "/x", "tool": "Edit"}
        with patch("continuity.view", view_with([peer_edit])):
            _, before = self.compute()
        own = [{"ts": "t2", "sid8": "me", "path": "/y", "tool": "Edit"}]
        with patch("continuity.view", view_with([peer_edit] + own)):
            compact, after = self.compute()
        self.assertEqual(compact["advisory_feed"], [peer_edit])
        self.assertEqual(before, after)

    def test_delivered_text_is_capped(self) -> None:
        from continuity_hook import _deliver
        compact = {"tasks": [{"title": "x" * 5000}]}
        out = _deliver(self.config, {"instance_id": self.me}, "UserPromptSubmit", compact, "d1")
        text = out["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(len(text), 1600)
        self.assertIn("[View truncated", text)


class LauncherTests(unittest.TestCase):
    """An installed launcher sources continuity-launcher.sh; a stand-in interpreter shows what gets through."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve() / "with space"
        self.root.mkdir()
        self.calls = 0
        python = self.root / "python"
        python.write_text("""#!/bin/sh
d=$(dirname "$0")
echo started >> "$d/starts"
printf '%s\\n' "$@" > "$d/args"
printf '%s' "$PYTHONPYCACHEPREFIX" > "$d/cache"
cat > "$d/stdin"
""")
        python.chmod(0o700)
        self.launcher = self.root / "continuity"
        self.launcher.write_text(f"""#!/bin/sh
python='{python}'
infra='{INFRA}'
config='{self.root}/c.json'
cache='{self.root}/pyc'
. "$infra/continuity-launcher.sh"
""")
        self.launcher.chmod(0o700)

    def started(self, *args: str, text: str = "") -> bool:
        """Run the launcher; True when it started the interpreter."""
        run = subprocess.run([str(self.launcher), *args], input=text, capture_output=True, text=True,
                             timeout=30, check=False)
        self.assertEqual((run.returncode, run.stdout, run.stderr), (0, "", ""))
        starts = self.root / "starts"
        before, self.calls = self.calls, len(starts.read_text().splitlines()) if starts.exists() else 0
        return self.calls > before

    def test_only_claude_post_shell_events_end_without_an_interpreter(self) -> None:
        # A file body that quotes the skipped event, and characters a shell could expand.
        body = '"hook_event_name":"PostToolUse","tool_name":"Bash" $HOME `id` $(id) \\n'
        for runtime, event, tool, expected in (
                ("claude", "PostToolUse", "Bash", False), ("claude", "PostToolUse", "Edit", True),
                ("claude", "PreToolUse", "Edit", True), ("claude", "PreToolUse", "Bash", True),
                ("claude", "Stop", "", True), ("codex", "PostToolUse", "Bash", True)):
            with self.subTest(runtime=runtime, event=event, tool=tool):
                text = json.dumps({"session_id": "s", "cwd": "/x", "hook_event_name": event, "tool_name": tool,
                                   "tool_input": {"new_string": body}}, separators=(",", ":"))
                self.assertEqual(self.started("hook", "--runtime", runtime, text=text), expected)
                if expected:
                    self.assertEqual((self.root / "stdin").read_text(), text + "\n")
                    self.assertEqual((self.root / "args").read_text().splitlines(),
                                     [str(INFRA / "continuity.py"), "--config", f"{self.root}/c.json",
                                      "hook", "--runtime", runtime])

    def test_other_commands_pass_through(self) -> None:
        self.assertTrue(self.started("search", "two words"))
        self.assertEqual((self.root / "args").read_text().splitlines()[-2:], ["search", "two words"])
        self.assertEqual((self.root / "cache").read_text(), f"{self.root}/pyc")


if __name__ == "__main__":
    unittest.main()
