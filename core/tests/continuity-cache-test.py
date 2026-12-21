#!/usr/bin/env python3
"""Legacy list cache equivalence, invalidation and fallback regressions."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "infra"))
from continuity_hook import handle
from continuity_store import ContinuityStore
from continuity_tasks import TaskError, Tasks

ADAPTER = """import json, os, pathlib, re, subprocess, sys
r = json.load(sys.stdin)
counter = pathlib.Path(__file__).with_suffix('.calls')
with counter.open('a') as stream:
    stream.write(r['operation'] + '\\n')
if r['operation'] != 'list':
    print(json.dumps({'operation': r['operation']}))
else:
    live = set()
    sessions = pathlib.Path(os.environ['CLAUDE_SESSIONS_DIR'])
    for filename in sessions.iterdir():
        if not re.fullmatch(r'[0-9]+[.]json', filename.name):
            continue
        try:
            if not filename.is_file():
                continue
            record = json.loads(filename.read_text(encoding='utf-8', errors='replace'))
            if not isinstance(record, dict) or not record.get('sessionId'):
                continue
            pid = record.get('pid')
            if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
                continue
            os.kill(pid, 0)
            expected = ' '.join(str(record.get('procStart') or '').split())
            if expected:
                observed = subprocess.run(['ps', '-p', str(pid), '-o', 'lstart='],
                                          capture_output=True, text=True,
                                          env={**os.environ, 'LC_ALL': 'C', 'TZ': 'UTC'})
                got = ' '.join(observed.stdout.split())
                if got and got != expected:
                    continue
            live.add(record['sessionId'])
        except (OSError, ValueError, OverflowError):
            continue
    rows = []
    handoff = pathlib.Path(r['handoff_dir'])
    for directory in [handoff, handoff / 'archive', handoff / 'work-items']:
        for filename in sorted(directory.glob('*.row')):
            row = json.loads(filename.read_text())
            if row.get('hide_if_live') in live:
                continue
            if 'updated' in row:
                age = int(os.environ['CACHE_TEST_TIME_MS']) - row['updated']
                row.update(age_ms=max(0, age), stale=age > 30 * 86400000)
            rows.append(row)
    groups = {}
    for filename in sorted(handoff.glob('*.md')):
        match = re.search(r'^cwd: (.*)$', filename.read_text(), re.MULTILINE)
        if match:
            cwd = json.loads(match[1])
            group = cwd if pathlib.Path(cwd).exists() else 'unmapped'
            groups[group] = {'id': 'candidate', 'cwd': cwd, 'project': group}
    rows.extend(groups.values())
    if rows and all('age_ms' in row for row in rows):
        rows.sort(key=lambda row: row['age_ms'])
    print(json.dumps(rows))
"""


class CacheTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.handoff = self.root / "handoff"
        self.handoff.mkdir()
        self.adapter = self.root / "adapter.py"
        self.adapter.write_text(ADAPTER)
        self.module = self.root / "module.js"
        self.module.write_text("fixture module")
        self.store = ContinuityStore(self.root / "state")
        self.config = {"node": sys.executable, "state_dir": str(self.store.root),
                       "handoff_dir": str(self.handoff),
                       "handoff_adapter": str(self.adapter), "handoff_module": str(self.module)}
        self.tasks = Tasks(self.config, self.store)
        self.cache = self.store.root / "legacy-list-cache.json"
        self.sessions = self.root / "sessions"
        self.sessions.mkdir()
        self.logs = self.root / "logs"
        self.logs.mkdir()
        environment = {"CLAUDE_SESSIONS_DIR": str(self.sessions),
                       "CLAUDE_SESSIONS_GLOB": str(self.root / "sessions-*"),
                       "HANDOFF_LOG_DIR": str(self.logs), "CACHE_TEST_TIME_MS": "10000000000"}
        self.env = mock.patch.dict(os.environ, environment)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.clock = mock.patch("continuity_tasks.time.time", return_value=10000000)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.card = self.handoff / "a.row"
        self.card.write_text(json.dumps({"id": "one", "updated": 10000000000}))

    def calls(self) -> int:
        filename = self.adapter.with_suffix(".calls")
        return len(filename.read_text().splitlines()) if filename.exists() else 0

    def fresh(self) -> list:
        result = subprocess.run(
            [sys.executable, str(self.adapter)],
            input=json.dumps({"module": str(self.module), "handoff_dir": str(self.handoff),
                              "operation": "list"}),
            text=True, capture_output=True, check=True,
        )
        return json.loads(result.stdout)

    def test_hit_skips_child_and_matches_fresh_rows(self) -> None:
        original = self.tasks._adapter(cache_write=True)
        self.assertEqual(self.calls(), 1)
        self.assertEqual(self.tasks._adapter(cache_write=True), original)
        self.assertEqual(json.dumps(self.tasks._adapter(cache_write=True)), json.dumps(original))
        self.assertEqual(self.calls(), 1)
        self.assertEqual(self.tasks._adapter(cache_write=True), self.fresh())
        self.assertEqual(self.cache.stat().st_mode & 0o777, 0o600)
        self.assertFalse(list(self.store.root.glob(".work-item-*")))

    def test_age_and_stale_follow_clock_without_child(self) -> None:
        self.tasks._adapter(cache_write=True)
        for age in (0, 1, 30 * 86400000, 30 * 86400000 + 1):
            with self.subTest(age=age):
                at = 10000000000 + age
                os.environ["CACHE_TEST_TIME_MS"] = str(at)
                with mock.patch("continuity_tasks.time.time", return_value=at / 1000):
                    before = self.calls()
                    hit = self.tasks._adapter(cache_write=True)
                    self.assertEqual(self.calls(), before)
                    self.assertEqual(hit, self.fresh())

    def test_backward_clock_uses_fresh_adapter(self) -> None:
        self.tasks._adapter(cache_write=True)
        os.environ["CACHE_TEST_TIME_MS"] = "9999999999"
        with mock.patch("continuity_tasks.time.time", return_value=9999999.999):
            before = self.calls()
            self.assertEqual(self.tasks._adapter(cache_write=True), self.fresh())
            self.assertEqual(self.calls(), before + 2)

    def test_future_rows_keep_current_adapter_order(self) -> None:
        self.card.write_text(json.dumps({"id": "near", "updated": 10000000005}))
        (self.handoff / "b.row").write_text(json.dumps({"id": "far", "updated": 10000000010}))
        self.assertEqual([r["id"] for r in self.tasks._adapter(cache_write=True)], ["near", "far"])
        os.environ["CACHE_TEST_TIME_MS"] = "10000000006"
        with mock.patch("continuity_tasks.time.time", return_value=10000000.006):
            before = self.calls()
            rows = self.tasks._adapter(cache_write=True)
            self.assertEqual(self.calls(), before)
            self.assertEqual([r["id"] for r in rows], ["far", "near"])
            self.assertEqual(rows, self.fresh())

    def test_create_modify_delete_each_read_directory_invalidates(self) -> None:
        self.tasks._adapter(cache_write=True)
        for directory in (self.handoff, self.handoff / "archive", self.handoff / "work-items"):
            directory.mkdir(exist_ok=True)
            filename = directory / "new.row"
            for action in ("create", "modify", "delete"):
                with self.subTest(directory=directory.name, action=action):
                    if action == "delete":
                        filename.unlink()
                    else:
                        filename.write_text(json.dumps({"id": action, "text": action}))
                    before = self.calls()
                    rows = self.tasks._adapter(cache_write=True)
                    self.assertEqual(self.calls(), before + 1)
                    self.assertEqual(rows, self.fresh())

    def test_ledgers_injection_log_and_source_code_invalidate(self) -> None:
        self.tasks._adapter(cache_write=True)
        for filename in (self.handoff / "resolved.jsonl", self.handoff / "continuity-resolved.jsonl",
                         self.logs / "handoff.jsonl", self.module, self.adapter):
            with self.subTest(filename=filename.name):
                with filename.open("a") as stream:
                    stream.write("\n")
                before = self.calls()
                self.assertEqual(self.tasks._adapter(cache_write=True), self.fresh())
                self.assertEqual(self.calls(), before + 2)

    def test_session_registry_and_process_changes_invalidate(self) -> None:
        record = self.sessions / "123.json"
        record.write_text(json.dumps({"sessionId": "native", "pid": 123, "procStart": "start"}))
        with mock.patch("continuity_store.process_evidence_many", return_value=[{"liveness": "alive"}]), \
                mock.patch("continuity_tasks.process_evidence_many",
                           return_value=[{"liveness": "alive"}], create=True):
            self.tasks._adapter(cache_write=True)
            self.tasks._adapter(cache_write=True)
            self.assertEqual(self.calls(), 1)
        with mock.patch("continuity_store.process_evidence_many", return_value=[{"liveness": "dead"}]), \
                mock.patch("continuity_tasks.process_evidence_many",
                           return_value=[{"liveness": "dead"}], create=True):
            self.tasks._adapter(cache_write=True)
            self.assertEqual(self.calls(), 2)
            record.unlink()
            self.tasks._adapter(cache_write=True)
            self.assertEqual(self.calls(), 3)

    def test_empty_environment_values_use_default_inputs(self) -> None:
        home = self.root / "home"
        sessions = home / ".claude/sessions"
        sessions.mkdir(parents=True)
        logs = home / ".claude/logs"
        logs.mkdir()
        empty = {key: "" for key in ("CLAUDE_CONFIG_DIR", "CLAUDE_SESSIONS_DIR",
                                    "CLAUDE_SESSIONS_GLOB", "HANDOFF_LOG_DIR")}
        with mock.patch.dict(os.environ, empty), mock.patch("pathlib.Path.home", return_value=home):
            self.tasks._adapter(cache_write=True)
            self.tasks._adapter(cache_write=True)
            self.assertEqual(self.calls(), 1)
            (logs / "handoff.jsonl").write_text("{}\n")
            self.tasks._adapter(cache_write=True)
            self.assertEqual(self.calls(), 2)
            (sessions / "123.json").write_text(json.dumps({"sessionId": "new", "pid": os.getpid()}))
            self.tasks._adapter(cache_write=True)
            self.assertEqual(self.calls(), 3)

    def test_hidden_deduplicated_cwd_creation_invalidates(self) -> None:
        self.card.unlink()
        hidden = self.root / "missing-a"
        visible = self.root / "missing-b"
        for name, cwd in (("a.md", hidden), ("b.md", visible)):
            (self.handoff / name).write_text("---\ncwd: " + json.dumps(str(cwd)) + "\n---\n")
        rows = self.tasks._adapter(cache_write=True)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["cwd"], str(visible))
        self.tasks._adapter(cache_write=True)
        self.assertEqual(self.calls(), 1)
        hidden.mkdir()
        rows = self.tasks._adapter(cache_write=True)
        self.assertEqual(self.calls(), 2)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows, self.fresh())

    def test_cwd_changed_during_adapter_call_is_not_cached(self) -> None:
        self.card.unlink()
        candidate = self.root / "appearing-cwd"
        (self.handoff / "candidate.md").write_text(
            "---\ncwd: " + json.dumps(str(candidate)) + "\n---\n")
        run = subprocess.run

        def changing_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
            result = run(*args, **kwargs)
            candidate.mkdir()
            return result

        with mock.patch("continuity_tasks.subprocess.run", side_effect=changing_run):
            self.assertEqual(self.tasks._adapter(cache_write=True)[0]["project"], "unmapped")
        self.assertFalse(self.cache.exists())
        self.assertEqual(self.tasks._adapter(cache_write=True), self.fresh())
        self.assertTrue(self.cache.exists())

    def test_cwd_deleted_and_recreated_before_cache_save_is_not_cached(self) -> None:
        self.card.unlink()
        candidate = self.root / "reappearing-cwd"
        candidate.mkdir()
        (self.handoff / "candidate.md").write_text(
            "---\ncwd: " + json.dumps(str(candidate)) + "\n---\n")
        run = subprocess.run
        signature = self.tasks._adapter_signature
        signatures = 0

        def changing_run(command: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
            if command[:2] == [sys.executable, str(self.adapter)]:
                candidate.rmdir()
            return run(command, *args, **kwargs)

        def restoring_signature(*args: object, **kwargs: object) -> object:
            nonlocal signatures
            signatures += 1
            if signatures == 2:
                candidate.mkdir()
            return signature(*args, **kwargs)

        with mock.patch("continuity_tasks.subprocess.run", side_effect=changing_run), \
                mock.patch.object(self.tasks, "_adapter_signature", side_effect=restoring_signature):
            self.assertEqual(self.tasks._adapter(cache_write=True)[0]["project"], "unmapped")
        self.assertTrue(candidate.is_dir())
        self.assertFalse(self.cache.exists())
        self.assertEqual(self.tasks._adapter(cache_write=True), self.fresh())
        self.assertTrue(self.cache.exists())

    def test_oversized_registry_pid_uses_uncached_adapter(self) -> None:
        (self.sessions / "123.json").write_text(
            json.dumps({"sessionId": "native", "pid": 10 ** 100}))
        self.assertEqual(self.tasks._adapter(cache_write=True), self.fresh())
        self.assertFalse(self.cache.exists())

    def test_nonstandard_registry_numbers_disable_cache(self) -> None:
        limit = sys.get_int_max_str_digits()
        self.addCleanup(sys.set_int_max_str_digits, limit)
        sys.set_int_max_str_digits(4300)
        for number in ("NaN", "Infinity", "-Infinity", "9" * 5000):
            with self.subTest(number=number[:20]):
                self.cache.unlink(missing_ok=True)
                (self.sessions / "123.json").write_text(
                    '{"sessionId":"native-live","pid":' + str(os.getpid())
                    + ',"note":' + number + '}')
                self.assertEqual(self.tasks._adapter(cache_write=True), self.fresh())
                self.assertFalse(self.cache.exists())

    def test_timezone_change_invalidates(self) -> None:
        self.tasks._adapter(cache_write=True)
        with mock.patch.dict(os.environ, {"TZ": "Etc/GMT+3"}):
            self.tasks._adapter(cache_write=True)
        self.assertEqual(self.calls(), 2)

    def test_session_glob_treats_question_and_brackets_as_literals(self) -> None:
        for name in ("sessions[1]", "sessions?"):
            with self.subTest(name=name):
                directory = self.root / name
                directory.mkdir()
                with mock.patch.dict(os.environ, {"CLAUDE_SESSIONS_GLOB": str(directory)}):
                    self.tasks._adapter(cache_write=True)
                    before = self.calls()
                    (directory / "123.json").write_text(json.dumps({"sessionId": "new", "pid": os.getpid()}))
                    self.tasks._adapter(cache_write=True)
                    self.assertEqual(self.calls(), before + 1)

    def test_corrupt_cache_falls_back_to_adapter(self) -> None:
        self.tasks._adapter(cache_write=True)
        signature = json.loads(self.cache.read_text())["signature"]
        for payload in ("{broken", "[]", "[" * 2000 + "]" * 2000,
                        json.dumps({"signature": signature, "rows": [7]}),
                        json.dumps({"signature": signature, "rows": [{"age_ms": 1, "updated": None}]})):
            with self.subTest(payload=payload):
                self.cache.write_text(payload)
                before = self.calls()
                self.assertEqual(self.tasks._adapter(cache_write=True), self.fresh())
                self.assertEqual(self.calls(), before + 2)

    def test_signature_failure_uses_adapter_without_cache(self) -> None:
        with mock.patch("continuity_tasks.os.scandir", side_effect=PermissionError("blocked")):
            self.assertEqual(self.tasks._adapter(cache_write=True), self.fresh())
            self.assertFalse(self.cache.exists())
        self.module.unlink()
        self.tasks._adapter(cache_write=True)
        self.assertFalse(self.cache.exists())

    def test_cache_read_runtime_error_uses_fresh_adapter(self) -> None:
        self.tasks._adapter(cache_write=True)
        for error in (RuntimeError("unreadable cache"), RecursionError("nested JSON")):
            with self.subTest(error=type(error).__name__), \
                    mock.patch("continuity_tasks.json.load", side_effect=error):
                before = self.calls()
                self.assertEqual(self.tasks._adapter(cache_write=True), self.fresh())
                self.assertEqual(self.calls(), before + 2)

    def test_cache_write_failure_preserves_result(self) -> None:
        for error in (TaskError("unwritable"), OverflowError("unrepresentable cache"),
                      RuntimeError("cache unavailable")):
            with self.subTest(error=type(error).__name__), \
                    mock.patch("continuity_tasks._atomic_json", side_effect=error):
                self.assertEqual(self.tasks._adapter(cache_write=True), self.fresh())
            self.assertFalse(self.cache.exists())

    def test_other_operations_never_use_or_update_cache(self) -> None:
        self.tasks._adapter(cache_write=True)
        before = self.cache.read_bytes(), self.cache.stat().st_mtime_ns
        calls = self.calls()
        for _ in range(2):
            self.assertEqual(self.tasks._adapter("resolve", cache_write=True), {"operation": "resolve"})
        self.assertEqual(self.calls(), calls + 2)
        self.assertEqual((self.cache.read_bytes(), self.cache.stat().st_mtime_ns), before)

    def test_non_list_results_are_not_cached(self) -> None:
        result = SimpleNamespace(returncode=0, stdout='{"not":"rows"}', stderr="")
        with mock.patch("continuity_tasks.subprocess.run", return_value=result):
            self.assertEqual(self.tasks._adapter(cache_write=True), {"not": "rows"})
        self.assertFalse(self.cache.exists())

    def test_busy_idle_registry_rewrites_hit_and_match_fresh_adapter(self) -> None:
        filename = self.sessions / f"{os.getpid()}.json"
        record = {"sessionId": "native-live", "pid": os.getpid(), "procStart": None,
                  "status": "busy", "updatedAt": 1, "statusUpdatedAt": 1}
        filename.write_text(json.dumps(record))
        self.card.write_text(json.dumps({"id": "live-card", "hide_if_live": "native-live"}))
        self.assertEqual(self.tasks._adapter(cache_write=True), [])
        saved = self.cache.read_bytes(), self.cache.stat().st_mtime_ns
        for status in ("idle", "busy"):
            record.update(status=status, updatedAt=record["updatedAt"] + 1,
                          statusUpdatedAt=record["statusUpdatedAt"] + 1)
            filename.write_text(json.dumps(record))
            before = self.calls()
            hit = self.tasks._adapter(cache_write=True)
            self.assertEqual(self.calls(), before)
            self.assertEqual(hit, self.fresh())
            self.assertEqual((self.cache.read_bytes(), self.cache.stat().st_mtime_ns), saved)

    def test_registry_identity_mutations_invalidate_and_match_fresh_adapter(self) -> None:
        filename = self.sessions / f"{os.getpid()}.json"
        record = {"sessionId": "native-live", "pid": os.getpid(), "procStart": None}
        self.card.write_text(json.dumps({"id": "live-card", "hide_if_live": "native-live"}))
        self.tasks._adapter(cache_write=True)
        mutations = (
            record,
            {**record, "sessionId": "other-native"},
            {**record, "pid": 2147483647},
            {**record, "procStart": "different process start"},
            None,
        )
        for changed in mutations:
            with self.subTest(record=changed):
                if changed is None:
                    filename.unlink()
                else:
                    filename.write_text(json.dumps(changed))
                before = self.calls()
                rows = self.tasks._adapter(cache_write=True)
                self.assertEqual(self.calls(), before + 1)
                self.assertEqual(rows, self.fresh())

    def test_registry_process_exit_invalidates_without_file_change(self) -> None:
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            filename = self.sessions / f"{child.pid}.json"
            filename.write_text(json.dumps({"sessionId": "owned-child", "pid": child.pid}))
            self.card.write_text(json.dumps({"id": "child-card", "hide_if_live": "owned-child"}))
            self.assertEqual(self.tasks._adapter(cache_write=True), [])
            before = self.calls()
            self.assertEqual(self.tasks._adapter(cache_write=True), [])
            self.assertEqual(self.calls(), before)
            child.terminate()
            child.wait(timeout=5)
            rows = self.tasks._adapter(cache_write=True)
            self.assertEqual(self.calls(), before + 1)
            self.assertEqual([row["id"] for row in rows], ["child-card"])
            self.assertEqual(rows, self.fresh())
        finally:
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=5)

    def test_symlink_registry_retarget_invalidates(self) -> None:
        live = self.root / "live.json"
        live.write_text(json.dumps({"sessionId": "native-live", "pid": os.getpid()}))
        ended = self.root / "ended.json"
        ended.write_text(json.dumps({"sessionId": "other-session", "pid": os.getpid()}))
        link = self.sessions / "123.json"
        link.symlink_to(live)
        self.card.write_text(json.dumps({"id": "live-card", "hide_if_live": "native-live"}))
        self.assertEqual(self.tasks._adapter(cache_write=True), [])
        before = self.calls()
        link.unlink()
        link.symlink_to(ended)
        rows = self.tasks._adapter(cache_write=True)
        self.assertEqual(self.calls(), before + 1)
        self.assertEqual(rows, self.fresh())

    def test_invalid_utf8_registry_identity_change_invalidates(self) -> None:
        filename = self.sessions / "123.json"
        record = {"sessionId": "native-live", "pid": os.getpid(), "status": "invalid-byte"}
        filename.write_bytes(json.dumps(record).encode().replace(b"invalid-byte", b"\xff"))
        self.card.write_text(json.dumps({"id": "live-card", "hide_if_live": "native-live"}))
        self.assertEqual(self.tasks._adapter(cache_write=True), [])
        before = self.calls()
        filename.write_bytes(filename.read_bytes().replace(b"native-live", b"other-native"))
        rows = self.tasks._adapter(cache_write=True)
        self.assertEqual(self.calls(), before + 1)
        self.assertEqual(rows, self.fresh())

    def test_registry_rewrite_during_adapter_call_is_not_cached(self) -> None:
        filename = self.sessions / "123.json"
        content = json.dumps({"sessionId": "native-live", "pid": os.getpid()})
        self.card.write_text(json.dumps({"id": "live-card", "hide_if_live": "native-live"}))
        run = subprocess.run
        for partial in ("", '{"sessionId":'):
            with self.subTest(partial=partial):
                self.cache.unlink(missing_ok=True)
                filename.write_text(content)
                initial = filename.stat()

                def changing_run(command: list[str], *args: object, partial: str = partial,
                        initial: os.stat_result = initial, **kwargs: object) -> subprocess.CompletedProcess[str]:
                    if command[:2] != [sys.executable, str(self.adapter)]:
                        return run(command, *args, **kwargs)
                    filename.write_text(partial)
                    result = run(command, *args, **kwargs)
                    filename.write_text(content)
                    os.utime(filename, ns=(initial.st_atime_ns, initial.st_mtime_ns + 1000000))
                    return result

                with mock.patch("continuity_tasks.subprocess.run", side_effect=changing_run):
                    self.assertEqual(self.tasks._adapter(cache_write=True)[0]["id"], "live-card")
                self.assertFalse(self.cache.exists())
                self.assertEqual(self.tasks._adapter(cache_write=True), self.fresh())
                self.assertEqual(self.tasks._adapter(cache_write=True), [])

    def test_registry_noise_nonregular_and_unreadable_entries_are_ignored(self) -> None:
        self.tasks._adapter(cache_write=True)
        before = self.calls()
        (self.sessions / "secret.key").write_text("ignored")
        (self.sessions / "1.json").mkdir()
        (self.sessions / "2.json").symlink_to(self.card)
        (self.sessions / "3.json").write_text("invalid JSON")
        (self.sessions / "4.json").write_text("[]")
        (self.sessions / "5.json").write_text(json.dumps({"pid": os.getpid()}))
        blocked = self.sessions / "6.json"
        blocked.write_text(json.dumps({"sessionId": "unreadable", "pid": os.getpid()}))
        real_open = os.open

        def guarded_open(path: str | os.PathLike[str], *args: object, **kwargs: object) -> int:
            if Path(path) == blocked:
                raise PermissionError("fixture unreadable registry")
            return real_open(path, *args, **kwargs)

        with mock.patch("continuity_tasks.os.open", side_effect=guarded_open):
            rows = self.tasks._adapter(cache_write=True)
        self.assertEqual(self.calls(), before)
        blocked.unlink()
        self.assertEqual(rows, self.fresh())

    def test_noninteger_registry_pid_disables_cache(self) -> None:
        for pid in ("123", 1.5, True):
            with self.subTest(pid=pid):
                (self.sessions / "123.json").write_text(json.dumps({"sessionId": "native", "pid": pid}))
                self.assertEqual(self.tasks._adapter(cache_write=True), self.fresh())
                self.assertFalse(self.cache.exists())

    def test_fifo_registry_never_blocks_cold_or_warm_cache(self) -> None:
        fifo = self.sessions / "123.json"
        os.mkfifo(fifo)
        code = (
            "import json,sys; from pathlib import Path; "
            "from unittest import mock; "
            "sys.path.insert(0,sys.argv[1]); "
            "from continuity_store import ContinuityStore; from continuity_tasks import Tasks; "
            "mock.patch('continuity_tasks.time.time',return_value=10000000).start(); "
            "c=json.loads(sys.argv[2]); "
            "print(json.dumps(Tasks(c,ContinuityStore(c['state_dir']))._adapter(cache_write=True)))"
        )
        for phase in ("cold", "warm"):
            with self.subTest(phase=phase):
                try:
                    result = subprocess.run(
                        [sys.executable, "-B", "-c", code, str(Path(__file__).resolve().parents[1] / "infra"),
                         json.dumps(self.config)],
                        capture_output=True, text=True, timeout=5, check=False,
                    )
                except subprocess.TimeoutExpired:
                    self.fail("numeric registry FIFO blocked the signature")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), self.fresh())
                self.assertTrue(self.cache.exists())

    def state_snapshot(self) -> dict:
        if not self.store.root.exists():
            return {}
        result = {".": self.store.root.stat().st_mtime_ns}
        for path in self.store.root.rglob("*"):
            relative = str(path.relative_to(self.store.root))
            result[relative] = (path.read_bytes() if path.is_file() else None,
                                path.stat().st_mtime_ns)
        return result

    def test_configured_adapter_queries_never_create_or_rewrite_cache(self) -> None:
        config = self.root / "config.json"
        config.write_text(json.dumps(self.config))
        cli = Path(__file__).resolve().parents[1] / "infra" / "continuity.py"
        instance = self.store.register("codex", "fixture-query-session", str(self.root))
        for cache_state in ("absent", "valid", "corrupt", "stale"):
            with self.subTest(cache_state=cache_state):
                self.tasks.ledger.unlink(missing_ok=True)
                if cache_state == "valid":
                    self.tasks._adapter(cache_write=True)
                elif cache_state == "corrupt":
                    self.cache.write_text("invalid cache JSON")
                elif cache_state == "stale":
                    self.tasks._adapter(cache_write=True)
                    self.card.write_text(json.dumps({"id": "changed", "updated": 10000000000}))
                before = self.state_snapshot()
                for command in (("status",), ("tasks",), ("search", "fixture")):
                    result = subprocess.run(
                        [sys.executable, "-B", str(cli), "--config", str(config), *command],
                        capture_output=True, text=True, timeout=5, check=False,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(self.state_snapshot(), before)
                cache_before = before.get(self.cache.name)
                task = self.tasks.list()[0]
                result = subprocess.run(
                    [sys.executable, "-B", str(cli), "--config", str(config), "resolve",
                     "--instance", instance["instance_id"], "--task", task["task_id"],
                     "--evidence", "fixture verified"],
                    capture_output=True, text=True, timeout=5, check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(self.tasks.ledger.is_file())
                self.assertEqual(self.state_snapshot().get(self.cache.name), cache_before)

    def test_list_and_view_defaults_are_read_only_but_hooks_populate_cache(self) -> None:
        from continuity import view

        self.tasks.list()
        view(self.config, self.store)
        self.assertFalse(self.cache.exists())
        payload = {"hook_event_name": "SessionStart", "session_id": "fixture-hook",
                   "cwd": str(self.root)}
        with mock.patch("continuity_hook.process_identity", return_value=(None, None)), \
                mock.patch("continuity_hook.checkout_root", return_value=self.root), \
                mock.patch("continuity.project_root", return_value=str(self.root)):
            handle(self.config, "codex", payload)
            self.assertTrue(self.cache.exists())
            saved = self.cache.read_bytes(), self.cache.stat().st_mtime_ns
            before = self.calls()
            payload["hook_event_name"] = "UserPromptSubmit"
            handle(self.config, "codex", payload)
            self.assertEqual(self.calls(), before)
            self.assertEqual((self.cache.read_bytes(), self.cache.stat().st_mtime_ns), saved)

    def test_timezone_constants_and_localtime_target_invalidate(self) -> None:
        import time

        self.tasks._adapter(cache_write=True)
        for field, value in (("timezone", time.timezone + 3600),
                             ("altzone", time.altzone + 3600),
                             ("daylight", 1 - time.daylight),
                             ("tzname", ("fixture-standard", "fixture-daylight"))):
            with self.subTest(field=field), mock.patch("continuity_tasks.time." + field, value):
                before = self.calls()
                self.assertEqual(self.tasks._adapter(cache_write=True), self.fresh())
                self.assertEqual(self.calls(), before + 2)
            self.tasks._adapter(cache_write=True)
        realpath = os.path.realpath

        def localtime_target(path: str, *args: object, **kwargs: object) -> str:
            if os.fspath(path) == "/etc/localtime":
                return "/fixture/another-zone"
            return realpath(path, *args, **kwargs)

        with mock.patch("continuity_tasks.os.path.realpath", side_effect=localtime_target):
            before = self.calls()
            self.tasks._adapter(cache_write=True)
            self.assertEqual(self.calls(), before + 1)

    def test_home_resolution_runtime_error_falls_back_without_cache(self) -> None:
        with mock.patch("pathlib.Path.home", side_effect=RuntimeError("home unavailable")):
            self.assertEqual(self.tasks._adapter(cache_write=True), self.fresh())
        self.assertFalse(self.cache.exists())

    def test_cache_miss_scans_card_cwd_body_once(self) -> None:
        filename = self.handoff / "candidate.md"
        filename.write_text("---\ncwd: " + json.dumps(str(self.root)) + "\n---\n")
        read_text = Path.read_text
        reads = []

        def counted_read(path: Path, *args: object, **kwargs: object) -> str:
            if path == filename:
                reads.append(path)
            return read_text(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", counted_read):
            self.tasks._adapter(cache_write=True)
        self.assertEqual(reads, [filename])


class RealAdapterCacheTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # Optional local integration; no installed path is assumed or written.
        adapter = os.environ.get("CONTINUITY_TEST_HANDOFF_ADAPTER")
        module = os.environ.get("CONTINUITY_TEST_HANDOFF_MODULE")
        node = shutil.which("node")
        if not adapter or not module or not node:
            raise unittest.SkipTest("real adapter/module environment or node unavailable")
        cls.adapter = Path(adapter).resolve()
        cls.module = Path(module).resolve()
        if not cls.adapter.is_file() or not cls.module.is_file():
            raise unittest.SkipTest("configured real adapter/module unavailable")
        cls.node = node

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.handoff = self.root / "handoff"
        self.handoff.mkdir()
        self.sessions = self.root / "sessions"
        self.sessions.mkdir()
        self.config = {"node": self.node, "handoff_dir": str(self.handoff),
                       "handoff_adapter": str(self.adapter), "handoff_module": str(self.module)}
        self.store = ContinuityStore(self.root / "state")
        self.tasks = Tasks(self.config, self.store)
        self.cache = self.store.root / "legacy-list-cache.json"
        environment = {"CLAUDE_CONFIG_DIR": str(self.root / "profile"),
                       "CLAUDE_SESSIONS_DIR": str(self.sessions),
                       "CLAUDE_SESSIONS_GLOB": str(self.root / "unused-sessions-*"),
                       "HANDOFF_LOG_DIR": str(self.root / "logs"),
                       "RECORD_STATE_DIR": str(self.root / "record"),
                       "CLAUDE_PROJECTS_DIR": str(self.root / "projects"),
                       "HANDOFF_BOARD_OUT": str(self.root / "board.md")}
        environment_patch = mock.patch.dict(os.environ, environment)
        environment_patch.start()
        self.addCleanup(environment_patch.stop)
        (self.handoff / "fixture.md").write_text(
            "---\nsession_id: native-live\ncwd: " + json.dumps(str(self.root))
            + "\nupdated: 2999-01-01T00:00:00Z\nstatus: open\n---\n"
            "## 잔여\n- Verify registry cache freshness\n", encoding="utf-8")
        self.registry = self.sessions / "123.json"
        self.record = {"sessionId": "native-live", "pid": os.getpid(), "status": "busy"}

    def fresh(self) -> list:
        result = subprocess.run(
            [self.node, str(self.adapter)],
            input=json.dumps({"module": str(self.module), "handoff_dir": str(self.handoff),
                              "operation": "list"}),
            capture_output=True, text=True, timeout=20, check=True,
        )
        return json.loads(result.stdout)

    def checked_rows(self, tag: str, *, hit: bool = False) -> list:
        with mock.patch("continuity_tasks.subprocess.run", wraps=subprocess.run) as run:
            rows = self.tasks._adapter(cache_write=True)
        calls = [call for call in run.call_args_list
                 if call.args[0][:2] == [self.node, str(self.adapter)]]
        self.assertEqual(len(calls), 0 if hit else 1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["tag"], tag)
        self.assertEqual(rows, self.fresh())
        return rows

    def test_symlink_registry_retarget_matches_real_adapter(self) -> None:
        target = self.root / "live.json"
        target.write_text(json.dumps(self.record))
        self.registry.symlink_to(target)
        self.checked_rows("LIVE")
        self.checked_rows("LIVE", hit=True)
        ended = self.root / "ended.json"
        ended.write_text(json.dumps({**self.record, "sessionId": "other-session"}))
        self.registry.unlink()
        self.registry.symlink_to(ended)
        self.checked_rows("ENDED")

    def test_invalid_utf8_registry_matches_real_adapter(self) -> None:
        payload = json.dumps({**self.record, "note": "invalid-byte"}).encode()
        self.registry.write_bytes(payload.replace(b"invalid-byte", b"\xff"))
        self.checked_rows("LIVE")
        self.checked_rows("LIVE", hit=True)
        self.registry.write_bytes(self.registry.read_bytes().replace(b"native-live", b"other-native"))
        self.checked_rows("ENDED")

    def test_empty_registry_matches_real_adapter(self) -> None:
        self.registry.write_bytes(b"")
        self.checked_rows("ENDED")
        self.checked_rows("ENDED", hit=True)
        self.registry.write_text(json.dumps(self.record))
        self.checked_rows("LIVE")

    def test_noninteger_registry_pid_bypasses_cache(self) -> None:
        for pid in (str(os.getpid()), 1.5, True):
            with self.subTest(pid=pid):
                self.registry.write_text(json.dumps({**self.record, "pid": pid}))
                rows = self.tasks._adapter(cache_write=True)
                self.assertEqual(rows, self.fresh())
                self.assertFalse(self.cache.exists())

    def test_nan_registry_bypasses_real_adapter_cache(self) -> None:
        self.registry.write_text(json.dumps(self.record))
        self.checked_rows("LIVE")
        self.checked_rows("LIVE", hit=True)
        self.registry.write_text(json.dumps(self.record)[:-1] + ', "note": NaN}')
        self.checked_rows("ENDED")
        self.checked_rows("ENDED")

    def test_status_only_rewrites_hit_real_adapter_cache(self) -> None:
        self.registry.write_text(json.dumps(self.record))
        self.checked_rows("LIVE")
        saved = self.cache.read_bytes(), self.cache.stat().st_mtime_ns
        for status in ("idle", "busy"):
            self.registry.write_text(json.dumps({**self.record, "status": status,
                                               "updatedAt": status, "statusUpdatedAt": status}))
            self.checked_rows("LIVE", hit=True)
            self.assertEqual((self.cache.read_bytes(), self.cache.stat().st_mtime_ns), saved)

    def test_registry_rewrite_during_real_adapter_is_not_cached(self) -> None:
        content = json.dumps(self.record)
        self.registry.write_text(content)
        initial = self.registry.stat()
        run = subprocess.run

        def changing_run(command: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
            if command[:2] != [self.node, str(self.adapter)]:
                return run(command, *args, **kwargs)
            self.registry.write_bytes(b"")
            result = run(command, *args, **kwargs)
            self.registry.write_text(content)
            os.utime(self.registry, ns=(initial.st_atime_ns, initial.st_mtime_ns + 1000000))
            return result

        with mock.patch("continuity_tasks.subprocess.run", side_effect=changing_run):
            self.assertEqual(self.tasks._adapter(cache_write=True)[0]["tag"], "ENDED")
        self.assertFalse(self.cache.exists())
        self.checked_rows("LIVE")
        self.checked_rows("LIVE", hit=True)


if __name__ == "__main__":
    unittest.main()
