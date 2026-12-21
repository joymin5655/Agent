#!/usr/bin/env python3
"""Existing handoff and knowledge stores behind a shared continuity interface.

Work-item JSON files are hook-owned metadata in the existing handoff directory.
They are the only task authority; the session registry stores no task copies.
Legacy cards stay unchanged and scoped completions use their own append-only
ledger so an identical sentence in another project is never completed by mistake.
"""
from __future__ import annotations

import glob
import hashlib
import json
import math
import os
import re
import stat
import subprocess
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from continuity_store import (ContinuityError, ContinuityStore, _aware_time, _same_process_predecessor, now_iso,
                              process_evidence, process_evidence_many)

TASK_STATES = {"pending", "in_progress", "blocked", "reviewing", "completed"}
LEGACY_STALE_MS = 30 * 86400000
ORPHAN_INACTIVE_DAYS = 14


class TaskError(ContinuityError):
    """Invalid task input, unreadable evidence, or a rejected ownership change."""


def _idle_days(*stamps: object) -> int | None:
    """Whole days since the newest timestamp; None unless every stamp is timezone-aware ISO."""
    parsed = [_aware_time(stamp) for stamp in stamps]
    if not parsed or any(stamp is None for stamp in parsed):
        return None
    return (datetime.now(timezone.utc) - max(parsed)) // timedelta(days=1)


def _may_still_work(instance: dict[str, Any]) -> bool:
    """Whether an instance could still be doing its conversation's work (dead PID: no)."""
    observed = process_evidence(instance.get("pid"), instance.get("proc_start"))
    if observed["liveness"] == "dead":
        return False
    if observed["liveness"] == "alive" and instance.get("runtime") != "codex":
        return True
    idle = _idle_days(instance.get("last_seen_at"))
    return idle is None or idle < ORPHAN_INACTIVE_DAYS


def _adopt_from_predecessor(state: dict[str, Any], task: dict[str, Any],
                            instance: dict[str, Any]) -> bool:
    """Move `task` to `instance` when its owner is an earlier idle session of the same process.

    Claude Code's automatic /clear continues in the same OS process under a new session ID,
    so the earlier instance stops acting while its process keeps running. The test is the
    one the checkout claim uses (continuity_store._same_process_predecessor), plus the same
    project, as `accept` requires: anything it does not prove leaves the task where it is.
    The caller writes the task.
    """
    owner = state["instances"].get(task.get("owner_instance_id"))
    if not isinstance(owner, dict) or task.get("project_root") != instance.get("project_root"):
        return False
    liveness = process_evidence(owner.get("pid"), owner.get("proc_start"))["liveness"]
    if not _same_process_predecessor(owner, instance, liveness):
        return False
    previous = task["owner_instance_id"]
    task.update(owner_instance_id=instance["instance_id"], owner_runtime=instance["runtime"],
                owner_native_id=instance["native_id"])
    task.setdefault("handoffs", []).append({"from": previous, "to": instance["instance_id"],
                                             "accepted_at": now_iso(),
                                             "via": "same_process_predecessor"})
    return True


def _required(value: object, label: str, limit: int = 10000) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise TaskError(f"{label} must be nonempty and at most {limit} characters")
    if "\x00" in value:
        raise TaskError(f"{label} contains a null byte")
    return value.strip()


def _evidence(value: object) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not value or len(value) > 30:
        raise TaskError("at least one evidence reference is required")
    return [_required(item, "evidence", 4000) for item in value]


def _atomic_json(target: Path, value: dict[str, Any], *, sort_keys: bool = True) -> None:
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if target.is_symlink():
        raise TaskError("refusing a symlink task record")
    fd, name = tempfile.mkstemp(prefix=".work-item-", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(value, stream, ensure_ascii=False, indent=2, sort_keys=sort_keys)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, target)
    finally:
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass


def legacy_key(row: dict[str, Any]) -> str:
    key = json.dumps([row.get("project"), row.get("card"), row.get("id")],
                     ensure_ascii=False, separators=(",", ":"))
    return "legacy:" + hashlib.sha256(key.encode()).hexdigest()[:24]


def _matches_project(row: dict[str, Any], project: str | None) -> bool:
    if not project:
        return True
    if project in {row.get("project"), row.get("project_root")}:
        return True
    requested = str(Path(project).expanduser().resolve())
    for value in (row.get("project_root"), row.get("cwd"), row.get("checkout")):
        if not value:
            continue
        actual = str(Path(value).expanduser().resolve()).split("/.worktrees/", 1)[0]
        if actual == requested:
            return True
    # Legacy project labels can omit the workspace prefix.
    label = row.get("project")
    return bool(label and not str(label).startswith("/")
                and requested.endswith("/" + str(label)))


def _artifact_activity(records: list[dict[str, Any]], project: str | None,
                       views: dict[str, Any] | None,
                       project_activity: list[dict[str, Any]] | None,
                       projects: list[str]) -> None:
    """Decorate query copies only. Never infer ownership or approval from file times."""
    if not project or not views:
        return
    base = Path(project).resolve()
    spec = views.get(str(base))
    if not spec:
        return
    local = [r for r in records if r.get("project_root") in projects
             and r.get("source_kind") == "work_item"]
    folders = [""] + [f for f in spec["folders"] if f and Path(f).name == f and f != ".."]
    allowed = {".txt", ".md", ".html", ".png", ".jpg", ".wav", ".mp3", ".mp4", ".srt", ".json"}
    recent = []
    for name in spec["roots"]:
        root = base / name
        if not root.is_relative_to(base) or ".." in root.parts or root.resolve() != root:
            continue
        try:
            groups = sorted(root.iterdir())
        except OSError:
            continue
        for group in groups:
            if group.name.startswith(".") or group.is_symlink() or not group.is_dir():
                continue
            owners = [r for r in local if any(Path(e).is_relative_to(group) and ".." not in Path(e).parts
                                               for e in r.get("evidence", []))]
            latest = clip = (0, "")
            for folder in folders:
                directory = group / folder
                if directory.is_symlink():
                    continue
                try:
                    with os.scandir(directory) as entries:
                        for entry in entries:
                            if (not entry.name.startswith(".") and Path(entry.name).suffix.lower() in allowed
                                    and entry.is_file(follow_symlinks=False)):
                                info = entry.stat(follow_symlinks=False)
                                if info.st_size:
                                    latest = max(latest, (info.st_mtime, entry.path))
                                    if entry.name.lower().endswith(".mp4"):
                                        clip = max(clip, (info.st_mtime, entry.path))
                except OSError:
                    continue
            stamp, filename = latest
            if not filename:
                continue
            item = {"file": str(Path(filename).relative_to(base))[:240],
                    "modified": datetime.fromtimestamp(stamp, timezone.utc).isoformat()}
            if clip[1] and clip != latest:
                item["latest_mp4"] = str(Path(clip[1]).relative_to(base))[:240]
                item["mp4_modified"] = datetime.fromtimestamp(clip[0], timezone.utc).isoformat()
            if not owners and stamp >= time.time() - 86400:
                recent.append(item)
            for row in owners:
                if item["modified"] > row.get("artifact_activity", {}).get("modified", ""):
                    row["artifact_activity"] = dict(item, newer_than_checkpoint=(
                        stamp > datetime.fromisoformat(row["updated_at"]).timestamp()))
    if project_activity is not None:
        project_activity.extend(sorted(recent, key=lambda x: x["modified"], reverse=True)[:3])
    records.sort(key=lambda r: (r.get("project_root") not in projects,
                                "artifact_activity" not in r))


class Tasks:
    def __init__(self, config: dict[str, Any], store: ContinuityStore) -> None:
        self.config = config
        self.store = store
        configured = config.get("handoff_dir")
        if not configured:
            raise TaskError("handoff_dir must be configured")
        self.handoff_dir = Path(configured).expanduser().resolve()
        self.items_dir = self.handoff_dir / "work-items"
        self.ledger = self.handoff_dir / "continuity-resolved.jsonl"

    def _task_path(self, task_id: str) -> Path:
        try:
            canonical = str(uuid.UUID(task_id))
        except (ValueError, TypeError, AttributeError) as exc:
            raise TaskError("task_id must be a UUID") from exc
        if canonical != task_id:
            raise TaskError("task_id must be a canonical UUID")
        return self.items_dir / f"{canonical}.json"

    def _read_task(self, task_id: str) -> dict[str, Any]:
        target = self._task_path(task_id)
        try:
            fd = os.open(target, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, encoding="utf-8") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise TaskError("task record is not a regular file")
                record = json.load(stream)
        except (OSError, ValueError) as exc:
            raise TaskError(f"cannot read task {task_id}: {exc}") from exc
        if not isinstance(record, dict) or record.get("task_id") != task_id:
            raise TaskError(f"invalid task record {task_id}")
        if record.get("schema_version") != 1 or record.get("status") not in TASK_STATES:
            raise TaskError(f"unsupported task record {task_id}")
        required = ("owner_instance_id", "title", "project_root", "checkout", "updated_at")
        if any(not isinstance(record.get(k), str) or not record[k] for k in required):
            raise TaskError(f"invalid task metadata {task_id}")
        if not isinstance(record.get("evidence"), list):
            raise TaskError(f"invalid task evidence {task_id}")
        if record.get("pending_transfer") is not None and not isinstance(record["pending_transfer"], dict):
            raise TaskError(f"invalid pending handoff {task_id}")
        return record

    def _records(self) -> list[dict[str, Any]]:
        if not self.items_dir.exists():
            return []
        return [self._read_task(p.stem) for p in sorted(self.items_dir.glob("*.json"))]

    def _adapter(self, operation: str = "list", *, cache_write: bool = False,
                 **options: object) -> dict[str, Any] | list[dict[str, Any]]:
        adapter = self.config.get("handoff_adapter")
        module = self.config.get("handoff_module")
        if not adapter or not module:
            raise TaskError("both handoff_adapter and handoff_module must be configured")
        request = {"module": str(Path(module).expanduser().resolve()),
                   "handoff_dir": str(self.handoff_dir), "operation": operation, **options}
        registry_state: list[Any] = []
        signature = self._adapter_signature(
            adapter, request, registry_state=registry_state,
        ) if operation == "list" else None
        cache = self.store.root / "legacy-list-cache.json"
        if signature is not None:
            try:
                fd = os.open(cache, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
                with os.fdopen(fd, encoding="utf-8") as stream:
                    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                        raise ValueError("cache is not a regular file")
                    saved = json.load(stream)
                at = int(time.time() * 1000)
                if (isinstance(saved, dict) and saved.get("signature") == signature
                        and isinstance(saved.get("generated_at_ms"), int)
                        and at >= saved["generated_at_ms"]
                        and self._cacheable_rows(saved.get("rows"))
                        and self._adapter_cwd_matches(saved.get("cwd_state"))):
                    rows = saved["rows"]
                    for row in rows:
                        if "age_ms" in row:
                            age = at - row["updated"]
                            row.update(age_ms=max(0, age), stale=age > LEGACY_STALE_MS)
                    if rows and all("age_ms" in row for row in rows):
                        rows.sort(key=lambda row: row["age_ms"])
                    return rows
            except (OSError, ValueError, TypeError, OverflowError, RuntimeError):
                pass
        candidate_cwds = None
        if signature is not None and cache_write:
            try:
                candidate_cwds = self._adapter_cwd_state([])
            except (OSError, ValueError, TypeError, OverflowError, RuntimeError):
                signature = None
        try:
            result = subprocess.run(
                [self.config.get("node", "node"), str(Path(adapter).expanduser())],
                input=json.dumps(request), text=True, capture_output=True,
                timeout=20, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise TaskError(f"legacy handoff adapter unavailable: {exc}") from exc
        if result.returncode != 0:
            raise TaskError("legacy handoff adapter failed: " + result.stderr.strip()[:300])
        try:
            rows = json.loads(result.stdout)
        except ValueError as exc:
            raise TaskError("invalid legacy handoff adapter output") from exc
        if signature is not None and cache_write and self._cacheable_rows(rows):
            try:
                observed_cwds = self._adapter_cwd_state(rows, card_cwds=candidate_cwds)
                observed_registry: list[Any] = []
                observed_signature = self._adapter_signature(
                    adapter, request, registry_state=observed_registry,
                )
                if (self._adapter_cwd_matches(candidate_cwds)
                        and all(row in observed_cwds for row in candidate_cwds)
                        and signature == observed_signature
                        and registry_state == observed_registry):
                    _atomic_json(cache, {"signature": signature, "rows": rows,
                                         "cwd_state": observed_cwds,
                                         "generated_at_ms": int(time.time() * 1000)}, sort_keys=False)
            except (OSError, ValueError, TypeError, OverflowError, RuntimeError, TaskError):
                pass
        return rows

    @staticmethod
    def _cacheable_rows(rows: object) -> bool:
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            return False
        try:
            return all("age_ms" not in row or (
                isinstance(row.get("updated"), (int, float))
                and not isinstance(row["updated"], bool)
                and math.isfinite(row["updated"])
                and isinstance(row.get("stale"), bool)
            ) for row in rows)
        except OverflowError:
            return False

    def _adapter_cwd_state(
        self, rows: list[dict[str, Any]], *, card_cwds: list[Any] | None = None,
    ) -> list[Any]:
        # Include deduplicated candidates too; grouping can change when a cwd appears.
        values = [row["cwd"] for row in rows if isinstance(row.get("cwd"), str)]
        directories = (self.handoff_dir, self.handoff_dir / "archive") if card_cwds is None else ()
        for directory in directories:
            for path in directory.glob("*.md"):
                if not path.is_file():
                    continue
                for raw in re.findall(r"^cwd:[ \t]+(.*)$", path.read_text(
                        encoding="utf-8", errors="replace"), re.MULTILINE):
                    value = raw.strip()
                    if value.startswith('"'):
                        try:
                            value = json.loads(value)
                        except ValueError:
                            value = re.sub(r'^"|"$', '', value)
                    elif len(value) >= 2 and value.startswith("'") and value.endswith("'"):
                        value = value[1:-1].replace("''", "'")
                    if not isinstance(value, str):
                        raise TypeError("ambiguous card cwd")
                    values.append(value)
        paths = {re.sub(r"\s+\(.*$", "", value.strip()).rstrip("/") or "/" for value in values}
        if card_cwds is not None:
            paths.update(path for path, _ in card_cwds)
        return [[path, os.path.exists(path)] for path in sorted(paths)]

    @staticmethod
    def _adapter_cwd_matches(saved: object) -> bool:
        return isinstance(saved, list) and all(
            isinstance(row, list) and len(row) == 2 and isinstance(row[0], str)
            and isinstance(row[1], bool) and os.path.exists(row[0]) == row[1] for row in saved
        )

    def _adapter_signature(
        self, adapter: str, request: dict[str, Any], *, registry_state: list[Any] | None = None,
    ) -> str | None:
        """Cover computeBoard's cards, ledgers, injection log and live registries."""
        def metadata(path: Path, *, required: bool = False) -> list[int] | None:
            try:
                info = path.stat()
                return [info.st_mode, info.st_size, info.st_mtime_ns]
            except FileNotFoundError:
                if required:
                    raise
                return None

        def entries(path: Path) -> list[Any]:
            try:
                with os.scandir(path) as scan:
                    return sorted([entry.name, metadata(Path(entry.path), required=True)]
                                  for entry in scan)
            except FileNotFoundError:
                if path.exists():
                    raise
                return []

        def reject_constant(value: str) -> None:
            raise ValueError(f"non-JSON registry constant: {value}")

        try:
            home = Path.home()
            root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude")
            current = Path(os.environ.get("CLAUDE_SESSIONS_DIR") or root / "sessions")
            patterns = os.environ.get("CLAUDE_SESSIONS_GLOB")
            others = patterns.split(os.pathsep) if patterns else (
                [] if os.environ.get("CLAUDE_SESSIONS_DIR") else
                [str(home / ".claude/sessions"), str(home / ".claude-team/sessions"),
                 str(home / ".claude-team-*/sessions")]
            )
            session_dirs = {current.resolve()}
            for pattern in others:
                literal_glob = glob.escape(pattern).replace("[*]", "*")
                session_dirs.update(Path(p).resolve() for p in glob.glob(
                    literal_glob, include_hidden=True) if Path(p).is_dir())
            directories = [self.handoff_dir, self.handoff_dir / "archive", self.items_dir]
            observed = [[str(path), entries(path)] for path in directories]
            processes = []
            for directory in sorted(session_dirs):
                try:
                    with os.scandir(directory) as scan:
                        names = sorted(entry.name for entry in scan)
                except FileNotFoundError:
                    if directory.exists():
                        raise
                    names = []
                files = []
                for name in names:
                    if not re.fullmatch(r"[0-9]+\.json", name):
                        continue
                    path = directory / name
                    try:
                        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
                        with os.fdopen(fd, encoding="utf-8", errors="replace") as stream:
                            info = os.fstat(stream.fileno())
                            if not stat.S_ISREG(info.st_mode):
                                continue
                            # Guard publication races without invalidating status-only hits.
                            if registry_state is not None:
                                registry_state.append([str(path), info.st_mtime_ns,
                                                       info.st_size, info.st_ino])
                            record = json.load(stream, parse_constant=reject_constant)
                    except (OSError, json.JSONDecodeError, UnicodeError):
                        continue
                    if isinstance(record, dict) and record.get("sessionId"):
                        pid = record.get("pid")
                        if not isinstance(pid, int) or isinstance(pid, bool):
                            return None
                        if pid > 0:
                            files.append([name, record["sessionId"], pid, record.get("procStart")])
                            processes.append((pid, str(record.get("procStart") or "") or None))
                observed.append([str(directory), files])
            log = Path(os.environ.get("HANDOFF_LOG_DIR") or home / ".claude/logs") / "handoff.jsonl"
            code = [Path(adapter).expanduser(), Path(request["module"])]
            sibling = code[1].parent / "continuity-handoff-adapter.cjs"
            evidence = process_evidence_many(processes)
            if any(row.get("reason") == "pid_inaccessible" for row in evidence):
                return None
            localtime = os.path.realpath("/etc/localtime") if os.path.exists("/etc/localtime") else None
            signature = [request, self.config.get("node", "node"), str(home), os.environ.get("TZ"),
                         [time.timezone, time.altzone, time.daylight, time.tzname, localtime], observed,
                         [str(log), metadata(log)],
                         [[str(path), metadata(path, required=True)] for path in code],
                         [str(sibling), metadata(sibling)], evidence]
            return hashlib.sha256(json.dumps(signature, sort_keys=True).encode()).hexdigest()
        except (OSError, ValueError, TypeError, OverflowError, RuntimeError):
            return None

    def _legacy_rows(self, *, cache_write: bool = False) -> list[dict[str, Any]]:
        if not self.config.get("handoff_adapter") and not self.config.get("handoff_module"):
            return []
        rows = self._adapter(cache_write=cache_write)
        if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
            raise TaskError("legacy adapter output must be a list of records")
        return rows

    def _resolutions(self) -> set[str]:
        try:
            fd = os.open(self.ledger, os.O_RDONLY | os.O_NONBLOCK
                         | getattr(os, "O_NOFOLLOW", 0))
        except FileNotFoundError:
            return set()
        except OSError as exc:
            raise TaskError(f"cannot read scoped completion ledger: {exc}") from exc
        with os.fdopen(fd, encoding="utf-8") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise TaskError("completion ledger is not a regular file")
            lines = stream.read().splitlines()
        done = set()
        for line in lines:
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except ValueError as exc:
                raise TaskError("invalid scoped completion ledger") from exc
            if isinstance(record, dict) and record.get("task_id"):
                done.add(record["task_id"])
        return done

    def list(
        self, project: str | None = None, *, cache_write: bool = False,
        project_activity: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Queries write nothing; hooks may opt in to one cache file in the state directory."""
        aliases = self.config.get("artifact_aliases", {})
        scope = aliases.get(project, project)
        projects = [scope] + [k for k, v in aliases.items() if v == scope]
        done = self._resolutions()
        records = []
        for task in self._records():
            if task["status"] != "completed" and any(_matches_project(task, p) for p in projects):
                records.append({**task, "source_kind": "work_item",
                                "source_card": str(self._task_path(task["task_id"]))})
        for row in self._legacy_rows(cache_write=cache_write):
            task_id = legacy_key(row)
            if task_id in done or not any(_matches_project(row, p) for p in projects):
                continue
            records.append({
                **row, "task_id": task_id, "legacy_id": row.get("id"),
                "title": row.get("text", ""), "status": "pending",
                "source_kind": "legacy_handoff", "source_card": row.get("card"),
                "source_path": str(self.handoff_dir / str(row.get("card", "")))
                if (self.handoff_dir / str(row.get("card", ""))).is_file()
                else str(self.handoff_dir / "archive" / str(row.get("card", ""))),
                "owner_instance_id": None,
            })
        try:
            _artifact_activity(records, scope, self.config.get("artifact_views"), project_activity, projects)
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError, OverflowError):
            pass  # Optional observations must not suppress the handoff.
        return records

    def checkpoint(
        self, instance_id: str, title: str | None = None, task_id: str | None = None,
        status: str = "in_progress", summary: str = "", next_action: str = "",
        evidence: list[str] | None = None,
    ) -> dict[str, Any]:
        if status not in TASK_STATES:
            raise TaskError("invalid task status")
        if status == "completed":
            raise TaskError("use resolve with evidence to complete a task")
        if not isinstance(summary, str) or not isinstance(next_action, str):
            raise TaskError("summary and next_action must be strings")
        if len(summary) > 20000 or len(next_action) > 10000:
            raise TaskError("checkpoint exceeds size limit")
        checked_evidence = _evidence(evidence) if evidence else []
        with self.store.transaction() as state:
            instance = self.store.require_instance(state, instance_id)
            reused = False
            if not task_id:
                # Reuse the caller's single open task with the exact same title so a
                # repeated checkpoint without --task cannot fork a duplicate.
                wanted = _required(title, "title", 2000)
                matches = [r for r in self._records()
                           if r["owner_instance_id"] == instance_id
                           and r["status"] != "completed"
                           and not r.get("pending_transfer")
                           and isinstance(r.get("title"), str)
                           and r["title"].strip() == wanted.strip()]
                if len(matches) > 1:
                    ids = ", ".join(r["task_id"] for r in matches)
                    raise TaskError("multiple open tasks have this title; "
                                    f"pass --task with one of: {ids}")
                if matches:
                    task_id = matches[0]["task_id"]
                    reused = True
            if task_id:
                task = self._read_task(task_id)
                if (task["owner_instance_id"] != instance_id
                        and not _adopt_from_predecessor(state, task, instance)):
                    raise TaskError("only the current task owner can checkpoint")
                if task["status"] == "completed":
                    raise TaskError("completed tasks cannot be reopened implicitly")
            else:
                task_id = str(uuid.uuid4())
                task = {"schema_version": 1, "task_id": task_id,
                        "title": _required(title, "title", 2000),
                        "owner_instance_id": instance_id,
                        "owner_runtime": instance["runtime"],
                        "owner_native_id": instance["native_id"],
                        "project_root": instance["project_root"],
                        "checkout": instance["checkout"], "created_at": now_iso(),
                        "evidence": [], "pending_transfer": None}
            if title is not None:
                task["title"] = _required(title, "title", 2000)
            task.update(status=status, summary=summary, next_action=next_action,
                        updated_at=now_iso())
            task["evidence"] = list(dict.fromkeys(task.get("evidence", []) + checked_evidence))
            _atomic_json(self._task_path(task_id), task)
            # "reused" is result-only; it is not written to the task record.
            return {**task, "reused": True} if reused else task

    def offer(
        self, instance_id: str, task_id: str, to_runtime: str, to_native_id: str,
    ) -> dict[str, Any]:
        recipient = {"runtime": _required(to_runtime, "recipient runtime", 40),
                     "native_id": _required(to_native_id, "recipient native id", 500)}
        with self.store.transaction() as state:
            instance = self.store.require_instance(state, instance_id)
            task = self._read_task(task_id)
            if (task["owner_instance_id"] != instance_id
                    and not _adopt_from_predecessor(state, task, instance)):
                raise TaskError("only the current task owner can offer a handoff")
            if task["status"] == "completed":
                raise TaskError("completed tasks cannot be handed off")
            task["pending_transfer"] = {**recipient, "offered_by": instance_id,
                                        "offered_at": now_iso()}
            task["updated_at"] = now_iso()
            _atomic_json(self._task_path(task_id), task)
            return task

    def _recipient(self, task: dict[str, Any], instance: dict[str, Any]) -> None:
        pending = task.get("pending_transfer")
        if not pending or (pending.get("runtime"), pending.get("native_id")) != (
                instance["runtime"], instance["native_id"]):
            raise TaskError("there is no handoff addressed to this native session")
        if task["status"] == "completed":
            raise TaskError("completed tasks cannot be accepted")
        if task["project_root"] != instance["project_root"]:
            raise TaskError("handoff recipient must belong to the same project")

    def accept(self, instance_id: str, task_id: str) -> dict[str, Any]:
        # Acquire checkout ownership first. Only the single task record changes
        # at acceptance, avoiding a false claim of cross-file atomic commit.
        with self.store.transaction() as state:
            instance = self.store.require_instance(state, instance_id)
            self._recipient(self._read_task(task_id), instance)
        self.store.claim(instance_id)
        with self.store.transaction() as state:
            instance = self.store.require_instance(state, instance_id)
            task = self._read_task(task_id)
            self._recipient(task, instance)
            key = self.store.resource_key(instance)
            claim = state["claims"].get(key)
            if not claim or claim.get("owner_instance_id") != instance_id:
                raise TaskError("recipient checkout ownership was lost")
            previous = task["owner_instance_id"]
            task.update(owner_instance_id=instance_id, owner_runtime=instance["runtime"],
                        owner_native_id=instance["native_id"], checkout=instance["checkout"],
                        pending_transfer=None, updated_at=now_iso())
            task.setdefault("handoffs", []).append({"from": previous, "to": instance_id,
                                                     "accepted_at": now_iso()})
            _atomic_json(self._task_path(task_id), task)
            return task

    @staticmethod
    def _orphaned_owner(state: dict[str, Any], task: dict[str, Any],
                        resolver_id: str) -> dict[str, Any]:
        """Return why the owner can no longer act; refuse while it may still be doing the work.

        An owner state of "ended" proves nothing: `close` has no caller check, Claude's /clear
        keeps the same process under a new instance, and one Codex host process carries several
        conversations. A dead or reused PID shows that the owner instance has stopped. When the
        process cannot speak for the conversation — no verifiable PID, or a Codex host that
        outlives its conversations — the only remaining evidence is that neither the task nor the
        owner has been active for ORPHAN_INACTIVE_DAYS. A verified live Claude owner (one process
        per conversation) still waits until its process exits. Either way the conversation may
        continue elsewhere: a moved or resumed conversation registers a new instance under the
        same runtime and native session ID, and each such instance other than the resolver
        (a resumed conversation closing its own work) must pass the same test.
        """
        owner_id = task.get("owner_instance_id")
        owner = state["instances"].get(owner_id)
        if not isinstance(owner, dict):
            raise TaskError("task owner instance is not registered, so its end cannot be verified")
        observed = process_evidence(owner.get("pid"), owner.get("proc_start"))
        reason = observed["reason"]
        if observed["liveness"] != "dead":
            process_speaks = observed["liveness"] == "alive" and owner.get("runtime") != "codex"
            idle = _idle_days(task.get("updated_at"), owner.get("last_seen_at"))
            if process_speaks or idle is None or idle < ORPHAN_INACTIVE_DAYS:
                retry = (", or retry after its process exits" if process_speaks else
                         f", or retry after {ORPHAN_INACTIVE_DAYS} days without activity")
                raise TaskError("task owner session is live or unverifiable "
                                f"({reason}); ask it to resolve or hand off{retry}")
            reason = f"inactive_{idle}d:{reason}"
        if owner.get("runtime") and owner.get("native_id") and any(
                _may_still_work(inst) for key, inst in state["instances"].items()
                if key not in (owner_id, resolver_id) and isinstance(inst, dict)
                and inst.get("runtime") == owner.get("runtime")
                and inst.get("native_id") == owner.get("native_id")):
            raise TaskError("task owner's conversation is live or unverifiable in another "
                            "instance; ask it to resolve or hand off, or retry after that "
                            f"instance exits or has been idle for {ORPHAN_INACTIVE_DAYS} days")
        return {"previous_owner_instance_id": owner_id,
                "previous_owner_native_id": task.get("owner_native_id"),
                "owner_reason": reason}

    def resolve(
        self, instance_id: str, task_id: str, evidence: list[str] | str,
        project: str | None = None, card: str | None = None, orphan: bool = False,
    ) -> dict[str, Any]:
        """Owners complete their work; --orphan lets anyone complete work whose owner process has ended.

        A session that replaced the owner in the same process (Claude /clear) takes the task
        over first and completes it as the owner.
        """
        references = _evidence(evidence)
        if task_id.startswith(("h:", "legacy:")):
            matches = [r for r in self.list(project=project)
                       if task_id in {r["task_id"], r.get("legacy_id")}
                       and (card is None or card == r.get("source_card"))]
            if len(matches) != 1:
                raise TaskError("legacy task must identify exactly one project/source card")
            item = matches[0]
            with self.store.transaction() as state:
                self.store.require_instance(state, instance_id)
                if item["task_id"] in self._resolutions():
                    raise TaskError("legacy task has already been resolved")
                record = {"schema_version": 1, "task_id": item["task_id"],
                          "legacy_id": item["legacy_id"], "project": item.get("project"),
                          "card": item.get("source_card"), "evidence": references,
                          "by_instance_id": instance_id, "at": now_iso()}
                self.handoff_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                fd = os.open(self.ledger, os.O_WRONLY | os.O_CREAT | os.O_APPEND
                             | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0), 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as stream:
                    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                        raise TaskError("completion ledger is not a regular file")
                    stream.write(json.dumps(record, ensure_ascii=False) + "\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                return record
        with self.store.transaction() as state:
            resolver = self.store.require_instance(state, instance_id)
            task = self._read_task(task_id)
            orphaned = None
            if (task["owner_instance_id"] != instance_id
                    and not _adopt_from_predecessor(state, task, resolver)):
                if not orphan:
                    raise TaskError("only the current task owner can resolve; "
                                    "if the owner's process has ended, pass --orphan")
                orphaned = self._orphaned_owner(state, task, instance_id)
            if task["status"] == "completed":
                raise TaskError("task has already been completed")
            task.update(status="completed", pending_transfer=None, updated_at=now_iso(),
                        completed_at=now_iso())
            task["evidence"] = list(dict.fromkeys(task.get("evidence", []) + references))
            if orphaned:
                # Ownership is not transferred; the record keeps who completed it and why.
                by_liveness = process_evidence(resolver.get("pid"),
                                               resolver.get("proc_start"))["liveness"]
                task["orphan_resolution"] = {
                    **orphaned, "by_instance_id": instance_id,
                    "by_runtime": resolver.get("runtime"), "by_native_id": resolver.get("native_id"),
                    "by_liveness": by_liveness, "evidence": references, "at": task["completed_at"]}
            _atomic_json(self._task_path(task_id), task)
            return task

    def prune_instances(self, days: int, *, dry_run: bool = False) -> dict[str, Any]:
        """Archive stopped, long-inactive instances that no work item names as owner or offerer.

        Every task record is read (completed ones too); an unreadable record or folder stops the
        prune, because the instances it names cannot be known. `Path.glob` would hide a folder it
        cannot list, so the folder is listed directly."""
        def named() -> set[str]:
            try:
                names = sorted(os.listdir(self.items_dir))
            except FileNotFoundError:
                # No tasks only when the handoff folder is really there and simply has no task
                # folder yet; a missing, moved or unmounted handoff folder must stop the prune.
                try:
                    present = stat.S_ISDIR(os.lstat(self.handoff_dir).st_mode)
                except OSError:
                    present = False
                if not present or os.path.lexists(self.items_dir):
                    raise TaskError("work items unavailable; nothing pruned") from None
                names = []
            except OSError as error:
                raise TaskError(f"work items unreadable; nothing pruned ({type(error).__name__})") from None
            ids = set()
            for name in names:
                if name.startswith(".") or not name.endswith(".json"):
                    continue
                task = self._read_task(name[:-len(".json")])
                ids.add(task["owner_instance_id"])
                pending = task.get("pending_transfer") or {}
                if isinstance(pending.get("offered_by"), str):
                    ids.add(pending["offered_by"])
            return ids
        return self.store.prune(named, days=days, unverified_days=ORPHAN_INACTIVE_DAYS,
                                dry_run=dry_run)

    def refresh(self) -> dict[str, Any]:
        """Explicitly regenerate the board from unchanged cards and metadata."""
        target = self.config.get("board_out")
        if not target:
            if not self.config.get("brain_dir"):
                raise TaskError("board_out or brain_dir must be configured")
            target = str(Path(self.config["brain_dir"]) / "raw/projects/REMAINING.md")
        target_path = Path(target).expanduser().resolve()
        if self.config.get("board_refresh_via_adapter"):
            response = self._adapter("refresh", board_out=str(target_path), allow_write=True)
            if not isinstance(response, dict) or response.get("path") != str(target_path):
                raise TaskError("invalid board refresh adapter response")
            return response
        rows = self.list()
        generated = now_iso()
        lines = ["---", "title: Shared remaining work", "generated: true", "ingest: skip",
                 f"generated_at: {generated}", "source: continuity handoff view", "---", "",
                 "# Remaining work", "", "Generated view; edit tasks through continuity.", ""]
        groups: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            groups.setdefault(row.get("project_root") or row.get("project") or "unmapped", []).append(row)
        for project, items in groups.items():
            lines.extend([f"## {project}", ""])
            for row in items:
                title = " ".join(str(row["title"]).split())
                lines.append(f"- [{row['status']}] {title} · `{row['task_id']}`")
            lines.append("")
        text = "\n".join(lines)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".remaining-", dir=target_path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(text)
            os.replace(name, target_path)
        finally:
            try:
                os.unlink(name)
            except FileNotFoundError:
                pass
        return {"path": str(target_path), "items": len(rows), "generated_at": generated}

    def search(self, query: str, project: str | None = None) -> list[dict[str, Any]]:
        terms = _required(query, "query", 1000).casefold().split()
        results: list[dict[str, Any]] = []
        for row in self.list(project=project):
            text = " ".join(str(row.get(k, "")) for k in ("title", "summary", "next_action"))
            if all(term in text.casefold() for term in terms):
                results.append({"source_kind": row["source_kind"],
                                "path": row.get("source_path", row["source_card"]), "line": 1,
                                "task_id": row["task_id"], "preview": text[:400]})
        brain_value = self.config.get("brain_dir")
        if not brain_value:
            return results[:20]
        brain = Path(brain_value).expanduser().resolve()
        # The catalog is always consulted before opening any wiki page.
        index = brain / "index.md"
        if index.is_file():
            index.read_text(encoding="utf-8")
        else:
            raise TaskError("knowledge index.md must exist before wiki search")
        roots = [(brain / "wiki", "wiki")]
        vaults = self.config.get("project_vaults", {})
        selected = vaults.get(project) if project and isinstance(vaults, dict) else None
        if selected:
            vault = Path(selected).expanduser().resolve()
            (vault / "index.md").read_text(encoding="utf-8")
            roots.append((vault / "wiki", "project_wiki"))
        candidates: list[tuple[Path, str]] = []
        for root, kind in roots:
            if root.exists():
                candidates.extend((p, kind) for p in sorted(root.rglob("*.md"))
                                  if ".graph" not in p.parts and "_templates" not in p.parts)
        transcripts = brain / "raw/transcripts"
        if transcripts.exists():
            digests = sorted(transcripts.rglob("*.digest.md"),
                             key=lambda p: p.stat().st_mtime, reverse=True)[:200]
            candidates.extend((p, "digest") for p in digests)
        for source, kind in candidates:
            if len(results) >= 20:
                break
            if source.stat().st_size > 512 * 1024:
                continue
            content = source.read_text(encoding="utf-8", errors="replace")
            if project and kind == "digest" and project.casefold() not in content.casefold():
                continue
            for line_no, line in enumerate(content.splitlines(), 1):
                if all(term in line.casefold() for term in terms):
                    results.append({"source_kind": kind, "path": str(source),
                                    "line": line_no, "preview": line[:400]})
                    if len(results) >= 20:
                        break
        return results[:20]
