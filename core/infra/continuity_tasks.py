#!/usr/bin/env python3
"""Existing handoff and knowledge stores behind a shared continuity interface.

Work-item JSON files are hook-owned metadata in the existing handoff directory.
They are the only task authority; the session registry stores no task copies.
Legacy cards stay unchanged and scoped completions use their own append-only
ledger so an identical sentence in another project is never completed by mistake.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Any

from continuity_store import ContinuityError, now_iso

TASK_STATES = {"pending", "in_progress", "blocked", "reviewing", "completed"}


class TaskError(ContinuityError):
    """Invalid task input, unreadable evidence, or a rejected ownership change."""


def _required(value: Any, label: str, limit: int = 10000) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise TaskError(f"{label} must be nonempty and at most {limit} characters")
    if "\x00" in value:
        raise TaskError(f"{label} contains a null byte")
    return value.strip()


def _evidence(value: Any) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not value or len(value) > 30:
        raise TaskError("at least one evidence reference is required")
    return [_required(item, "evidence", 4000) for item in value]


def _atomic_json(target: Path, value: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if target.is_symlink():
        raise TaskError("refusing a symlink task record")
    fd, name = tempfile.mkstemp(prefix=".work-item-", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(value, stream, ensure_ascii=False, indent=2, sort_keys=True)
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


class Tasks:
    def __init__(self, config: dict[str, Any], store: Any) -> None:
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

    def _adapter(self, operation: str = "list", **options: Any) -> Any:
        adapter = self.config.get("handoff_adapter")
        module = self.config.get("handoff_module")
        if not adapter or not module:
            raise TaskError("both handoff_adapter and handoff_module must be configured")
        request = {"module": str(Path(module).expanduser().resolve()),
                   "handoff_dir": str(self.handoff_dir), "operation": operation, **options}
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
            return json.loads(result.stdout)
        except ValueError as exc:
            raise TaskError("invalid legacy handoff adapter output") from exc

    def _legacy_rows(self) -> list[dict[str, Any]]:
        if not self.config.get("handoff_adapter") and not self.config.get("handoff_module"):
            return []
        rows = self._adapter()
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

    def list(self, project: str | None = None) -> list[dict[str, Any]]:
        """Pure view: no board refresh, cache update, registry write or mkdir."""
        done = self._resolutions()
        records = []
        for task in self._records():
            if task["status"] != "completed" and _matches_project(task, project):
                records.append({**task, "source_kind": "work_item",
                                "source_card": str(self._task_path(task["task_id"]))})
        for row in self._legacy_rows():
            task_id = legacy_key(row)
            if task_id in done or not _matches_project(row, project):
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
            if task_id:
                task = self._read_task(task_id)
                if task["owner_instance_id"] != instance_id:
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
            return task

    def offer(
        self, instance_id: str, task_id: str, to_runtime: str, to_native_id: str,
    ) -> dict[str, Any]:
        recipient = {"runtime": _required(to_runtime, "recipient runtime", 40),
                     "native_id": _required(to_native_id, "recipient native id", 500)}
        with self.store.transaction() as state:
            self.store.require_instance(state, instance_id)
            task = self._read_task(task_id)
            if task["owner_instance_id"] != instance_id:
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

    def resolve(
        self, instance_id: str, task_id: str, evidence: list[str] | str,
        project: str | None = None, card: str | None = None,
    ) -> dict[str, Any]:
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
            self.store.require_instance(state, instance_id)
            task = self._read_task(task_id)
            if task["owner_instance_id"] != instance_id:
                raise TaskError("only the current task owner can resolve")
            if task["status"] == "completed":
                raise TaskError("task has already been completed")
            task.update(status="completed", pending_transfer=None, updated_at=now_iso(),
                        completed_at=now_iso())
            task["evidence"] = list(dict.fromkeys(task.get("evidence", []) + references))
            _atomic_json(self._task_path(task_id), task)
            return task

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
