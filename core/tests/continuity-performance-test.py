#!/usr/bin/env python3
"""Process batching and bounded heartbeat persistence without state format changes."""
from __future__ import annotations

import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "infra"))
import continuity_store as backend

START = "Sun Nov 15 01:02:03 2026"


class PerformanceTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = backend.ContinuityStore(Path(temporary.name) / "state")
        self.checkout = Path(temporary.name) / "checkout"
        self.checkout.mkdir()
        self.at = datetime(2026, 11, 15, tzinfo=timezone.utc).timestamp()

    def clock(self, seconds: int):
        return patch("continuity_store.now_iso", return_value=datetime.fromtimestamp(
            self.at + seconds, timezone.utc).isoformat(timespec="seconds"))

    def register(self) -> str:
        with self.clock(0):
            return self.store.register("codex", "native-full-id", self.checkout)["instance_id"]

    def kill(self, pid: int, signal: int) -> None:
        if pid == 9001:
            raise ProcessLookupError()
        if pid == 9002:
            raise PermissionError()

    def ps(self, command, **kwargs):
        if "pid=,lstart=" in command:
            output = f" 41 {START}\n 42 {START}\n"
        else:
            output = START if command[2] in {"41", "42"} else ""
        return subprocess.CompletedProcess(command, 0, output, "")

    def seeded_snapshot(self) -> dict:
        iid = self.register()
        data = self.store.read()
        template = data["instances"].pop(iid)
        cases = [(None, None), (False, None), (-1, None), ("41", None),
                 (9001, START), (9002, START), (41, START), (41, " old start "),
                 (42, None), (41, "  Sun Nov 15 01:02:03 2026  ")]
        for index, (pid, start) in enumerate(cases):
            row = {**template, "instance_id": str(index), "pid": pid, "proc_start": start}
            if index % 2:
                row["state"] = "ended"
            data["instances"][str(index)] = row
        self.store._write(data)
        return data

    def test_batch_status_matches_individual_evidence_on_same_snapshot(self) -> None:
        self.seeded_snapshot()
        # Reproduce the old status path by substituting its per-instance observer.
        with patch.object(backend.os, "kill", side_effect=self.kill), patch.object(
            backend.subprocess, "run", side_effect=self.ps,
        ), patch.object(backend.time, "time", return_value=self.at + 10):
            expected = self.store.status()
            original_many = backend.process_evidence_many
            with patch.object(backend, "process_evidence_many", side_effect=lambda pairs: [
                backend.process_evidence(pid, start) for pid, start in pairs
            ]):
                old = self.store.status()
            self.assertEqual(old, expected)
            with patch.object(backend.subprocess, "run", side_effect=self.ps) as run:
                original_many([(41, START), (42, None), (41, "old")])
                self.assertEqual(run.call_count, 1)
                self.assertEqual(run.call_args.args[0],
                                 ["ps", "-o", "pid=,lstart=", "-p", "41,42"])

    def test_batch_failures_fall_back_to_individual_observer(self) -> None:
        failures = [OSError("blocked"), subprocess.TimeoutExpired("ps", 2),
                    subprocess.CompletedProcess([], 1, "", "failure"),
                    subprocess.CompletedProcess([], 0, "malformed", "")]
        pairs = [(41, START), (42, None), (9001, START), (9002, START), (None, None)]
        for failure in failures:
            with self.subTest(failure=failure), patch.object(backend.os, "kill", side_effect=self.kill):
                def run(command, failure=failure, **kwargs):
                    if "pid=,lstart=" in command:
                        if isinstance(failure, Exception):
                            raise failure
                        return failure
                    return self.ps(command, **kwargs)
                with patch.object(backend.subprocess, "run", side_effect=run):
                    actual = backend.process_evidence_many(pairs)
                    expected = [backend.process_evidence(*pair) for pair in pairs]
                self.assertEqual(expected, actual)

    def test_missing_batch_start_is_unknown_and_empty_candidates_do_not_spawn(self) -> None:
        with patch.object(backend.os, "kill", side_effect=self.kill), patch.object(
            backend.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", ""),
        ) as run:
            self.assertEqual(backend.process_evidence_many([(41, START)])[0],
                             {"liveness": "unknown", "proc_start": None, "reason": "start_unavailable"})
            run.reset_mock()
            backend.process_evidence_many([(9001, START), (None, None)])
            run.assert_not_called()

    def test_heartbeat_window_writes_once_then_after_window(self) -> None:
        iid = self.register()
        with patch.object(self.store, "_write", wraps=self.store._write) as write:
            with self.clock(1), patch.object(backend.time, "time", return_value=self.at + 1):
                self.store.checkpoint(iid, summary="work")
            first = self.store.state_file.read_bytes()
            with self.clock(2), patch.object(backend.time, "time", return_value=self.at + 2):
                returned = self.store.checkpoint(iid, summary="work")
            self.assertEqual(write.call_count, 1)
            self.assertEqual(first, self.store.state_file.read_bytes())
            self.assertEqual(returned["last_seen_at"], datetime.fromtimestamp(
                self.at + 2, timezone.utc).isoformat(timespec="seconds"))
            with self.clock(31), patch.object(backend.time, "time", return_value=self.at + 31):
                self.store.checkpoint(iid, summary="work")
            self.assertEqual(write.call_count, 2)

    def test_non_heartbeat_changes_always_persist(self) -> None:
        iid = self.register()
        with patch.object(self.store, "_write", wraps=self.store._write) as write:
            for seconds, patch_data in enumerate([
                {"summary": "changed"}, {"turn_state": "running"},
                {"changed_paths": ["file.py"]}, {"intent": "new"}, {"evidence": ["test"]},
            ], 1):
                with self.clock(seconds), patch.object(backend.time, "time", return_value=self.at + seconds):
                    self.store.checkpoint(iid, **patch_data)
                stored = self.store.read()["instances"][iid]
                for key, value in patch_data.items():
                    self.assertEqual(stored[key], value)
            self.assertEqual(write.call_count, 5)
            with self.clock(6), patch.object(backend.time, "time", return_value=self.at + 6):
                self.store.claim(iid, "resource")
            self.assertEqual(write.call_count, 6)

    def test_invalid_future_and_exact_boundary_timestamps_write(self) -> None:
        iid = self.register()
        for stored in ["broken", None, "2026-11-15T00:00:00", "2026-11-16T00:00:00+00:00",
                       "2026-11-15T00:00:00+00:00"]:
            data = self.store.read()
            data["instances"][iid]["last_seen_at"] = stored
            self.store._write(data)
            with self.clock(30), patch.object(backend.time, "time", return_value=self.at + 30), patch.object(
                self.store, "_write", wraps=self.store._write,
            ) as write:
                self.store.checkpoint(iid)
            self.assertEqual(write.call_count, 1)

    def test_coalescing_does_not_hide_other_instances_or_top_level_mutations(self) -> None:
        iid = self.register()
        original = self.store.read()
        for mutation in ("claims", "schema_version", "new_instance", "remove_last_seen"):
            self.store._write(original)
            with patch.object(backend.time, "time", return_value=self.at + 2), patch.object(
                self.store, "_write", wraps=self.store._write,
            ) as write, self.store.transaction() as data:
                data["instances"][iid]["last_seen_at"] = "2026-11-15T00:00:02+00:00"
                if mutation == "new_instance":
                    data["instances"]["other"] = copy.deepcopy(data["instances"][iid])
                elif mutation == "remove_last_seen":
                    del data["instances"][iid]["last_seen_at"]
                elif mutation == "claims":
                    data["claims"]["service"] = {"owner_instance_id": iid}
                else:
                    data["schema_version"] = 2
            self.assertEqual(write.call_count, 1)

    def test_recent_heartbeat_freshness_and_liveness_match_uncoalesced(self) -> None:
        iid = self.register()
        for elapsed in (1, 15, 29):
            with self.clock(elapsed), patch.object(backend.time, "time", return_value=self.at + elapsed):
                self.store.checkpoint(iid)
                coalesced = self.store.status()["sessions"][0]
                data = self.store.read()
                data["instances"][iid]["last_seen_at"] = datetime.fromtimestamp(
                    self.at + elapsed, timezone.utc).isoformat(timespec="seconds")
                with patch.object(self.store, "read", return_value=data):
                    uncoalesced = self.store.status()["sessions"][0]
            for key in ("liveness", "reason", "freshness"):
                self.assertEqual(coalesced[key], uncoalesced[key])
            self.assertEqual(coalesced["freshness"], "fresh")
        self.assertEqual(backend.FRESHNESS_SECONDS, 1800)
        with patch.object(backend.time, "time", return_value=self.at + 1800):
            self.assertEqual(self.store.status()["sessions"][0]["freshness"], "fresh")
        with patch.object(backend.time, "time", return_value=self.at + 1830):
            self.assertEqual(self.store.status()["sessions"][0]["freshness"], "stale")

    def test_write_bytes_match_streamed_json_for_same_inputs(self) -> None:
        self.store.root.mkdir()
        for data in ({}, {"한국어": [1, None, True, "line\nbreak", {"b": 2, "a": "é"}]},
                     {"z": 1.25, "schema_version": 1, "instances": {}}):
            previous = io.StringIO()
            json.dump(data, previous, ensure_ascii=False, indent=2, sort_keys=True)
            previous.write("\n")
            with patch.object(backend.os, "fsync", wraps=os.fsync) as sync:
                self.store._write(data)
                sync.assert_called_once()
            self.assertEqual(self.store.state_file.read_bytes(), previous.getvalue().encode("utf-8"))
            self.assertEqual(self.store.state_file.stat().st_mode & 0o777, 0o600)
            self.assertEqual(list(self.store.root.glob(".state-*")), [])

    def test_freshness_boundary_difference_is_bounded_by_heartbeat_window(self) -> None:
        iid = self.register()
        with self.clock(29), patch.object(backend.time, "time", return_value=self.at + 29):
            updated = self.store.checkpoint(iid)
        uncoalesced = self.store.read()
        uncoalesced["instances"][iid] = updated
        for elapsed, expected in ((1801, ("stale", "fresh")), (1830, ("stale", "stale"))):
            with patch.object(backend.time, "time", return_value=self.at + elapsed):
                coalesced = self.store.status()["sessions"][0]
                with patch.object(self.store, "read", return_value=uncoalesced):
                    previous = self.store.status()["sessions"][0]
            self.assertEqual((coalesced["freshness"], previous["freshness"]), expected)
            self.assertEqual(coalesced["liveness"], previous["liveness"])

    def test_failed_replace_cleans_temporary_and_preserves_snapshot(self) -> None:
        self.register()
        before = self.store.state_file.read_bytes()
        with patch.object(backend.os, "replace", side_effect=OSError("replace failed")), self.assertRaises(OSError):
            self.store._write({"changed": True})
        self.assertEqual(before, self.store.state_file.read_bytes())
        self.assertEqual(list(self.store.root.glob(".state-*")), [])


if __name__ == "__main__":
    unittest.main()
