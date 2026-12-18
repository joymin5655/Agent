#!/usr/bin/env python3
"""Portable runtime-instance inventory and transactional resource ownership.

The store is coordination metadata, not a task database or an authentication
boundary. Native IDs identify conversations; instance IDs identify registrations
and remain the compare-and-swap owner of their claims.
"""
from __future__ import annotations

import copy
import fcntl
import json
import os
import re
import stat
import subprocess
import tempfile
import time
import unicodedata
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
FRESHNESS_SECONDS = 30 * 60


class ContinuityError(Exception):
    """A rejected operation or unreadable coordination state."""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _text(value: Any, name: str, *, limit: int = 1000) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ContinuityError(f"{name} must be a nonempty string (at most {limit} characters)")
    if any(ord(c) < 32 for c in value):
        raise ContinuityError(f"{name} contains a control character")
    return value.strip()


def _path(value: Any, name: str) -> str:
    return str(Path(_text(str(value), name, limit=8192)).expanduser().resolve())


def _blank() -> dict[str, Any]:
    return {"schema_version": SCHEMA_VERSION, "instances": {}, "claims": {}, "transfers": {}}


def process_evidence(pid: int | None, expected_start: str | None = None) -> dict[str, Any]:
    """Return conservative process evidence; inaccessible evidence stays unknown."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return {"liveness": "unknown", "proc_start": None, "reason": "pid_unavailable"}
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return {"liveness": "dead", "proc_start": None, "reason": "pid_absent"}
    except (PermissionError, OSError):
        return {"liveness": "unknown", "proc_start": None, "reason": "pid_inaccessible"}
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            capture_output=True, text=True, timeout=2, check=False,
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return {"liveness": "unknown", "proc_start": None, "reason": "start_unavailable"}
    observed = " ".join(result.stdout.split())
    if result.returncode != 0 or not observed:
        return {"liveness": "unknown", "proc_start": None, "reason": "start_unavailable"}
    if expected_start and " ".join(expected_start.split()) != observed:
        return {"liveness": "dead", "proc_start": observed, "reason": "pid_reused"}
    # Without a recorded start time this could be a reused PID.
    return {
        "liveness": "alive" if expected_start else "unknown",
        "proc_start": observed,
        "reason": "start_matches" if expected_start else "start_unrecorded",
    }


def process_liveness(pid: int | None, proc_start: str | None = None) -> str:
    """Compatibility entry point for read-only external registry providers."""
    return str(process_evidence(pid, proc_start)["liveness"])


def _git_checkout(path: Path) -> bool:
    """A nested, independently checked-out worktree has its own write boundary."""
    try:
        result = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=2, check=False,
        )
        return result.returncode == 0 and Path(result.stdout.strip()).resolve() == path
    except (OSError, subprocess.TimeoutExpired):
        return False


class ContinuityStore:
    def __init__(self, root: Path | str) -> None:
        self.root = Path(root).expanduser().resolve()
        self.state_file = self.root / "state.json"
        self.lock_file = self.root / ".lock"

    def read(self) -> dict[str, Any]:
        """Read an atomic snapshot without creating directories, files or caches."""
        try:
            fd = os.open(
                self.state_file,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
            )
        except FileNotFoundError:
            return _blank()
        except OSError as exc:
            raise ContinuityError(f"cannot read continuity state: {exc}") from exc
        try:
            with os.fdopen(fd, encoding="utf-8") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ContinuityError("continuity state is not a regular file")
                data = json.load(stream)
        except (OSError, ValueError) as exc:
            raise ContinuityError(f"invalid continuity state: {exc}") from exc
        if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
            raise ContinuityError("unsupported continuity state schema")
        if any(not isinstance(data.get(k), dict) for k in ("instances", "claims", "transfers")):
            raise ContinuityError("invalid continuity state collections")
        return data

    def _write(self, data: dict[str, Any]) -> None:
        fd, name = tempfile.mkstemp(prefix=".state-", dir=self.root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(data, stream, ensure_ascii=False, indent=2, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.state_file)
        finally:
            try:
                os.unlink(name)
            except FileNotFoundError:
                pass

    @contextmanager
    def transaction(self) -> Iterator[dict[str, Any]]:
        """Serialize the entire read/check/change/write using a stable lock inode."""
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            fd = os.open(
                self.lock_file,
                os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
        except OSError as exc:
            raise ContinuityError(f"cannot acquire continuity lock: {exc}") from exc
        with os.fdopen(fd, "r+") as lock:
            if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
                raise ContinuityError("continuity lock is not a regular file")
            os.fchmod(lock.fileno(), 0o600)
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            data = self.read()
            before = copy.deepcopy(data)
            yield data
            if data != before:
                self._write(data)

    def require_instance(
        self, data: dict[str, Any], instance_id: str, *, allow_dead: bool = False,
    ) -> dict[str, Any]:
        instance = data["instances"].get(instance_id)
        if not isinstance(instance, dict):
            raise ContinuityError("unknown session instance")
        if instance.get("state") != "active":
            raise ContinuityError("session instance has ended")
        evidence = process_evidence(instance.get("pid"), instance.get("proc_start"))
        if not allow_dead and evidence["liveness"] == "dead":
            raise ContinuityError("session instance process has ended or its PID was reused")
        return instance

    def register(
        self, runtime: str, native_id: str, checkout: str | Path,
        project_root: str | Path | None = None, pid: int | None = None,
        proc_start: str | None = None, instance_id: str | None = None,
        parent_id: str | None = None,
    ) -> dict[str, Any]:
        with self.transaction() as data:
            return self.register_in_transaction(
                data, runtime, native_id, checkout, project_root, pid, proc_start, instance_id, parent_id,
            )

    def register_in_transaction(
        self, data: dict[str, Any], runtime: str, native_id: str, checkout: str | Path,
        project_root: str | Path | None = None, pid: int | None = None,
        proc_start: str | None = None, instance_id: str | None = None,
        parent_id: str | None = None,
    ) -> dict[str, Any]:
        runtime = _text(runtime, "runtime", limit=80)
        if not re.fullmatch(r"[a-z][a-z0-9_-]*", runtime):
            raise ContinuityError("invalid runtime name")
        native_id = _text(native_id, "native_id", limit=1000)
        checkout = _path(checkout, "checkout")
        project_root = _path(project_root or checkout, "project_root")
        if pid is not None and (not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0):
            raise ContinuityError("pid must be a positive integer")
        if proc_start is not None:
            proc_start = " ".join(_text(proc_start, "proc_start", limit=150).split())
        if parent_id is not None:
            parent_id = _text(parent_id, "parent_id", limit=1000)
        if instance_id is not None:
            current = self.require_instance(data, instance_id)
            for key, value in {
                "runtime": runtime, "native_id": native_id, "checkout": checkout,
                "project_root": project_root,
            }.items():
                if current.get(key) != value:
                    raise ContinuityError(f"registration identity mismatch: {key}")
            if pid is not None and current.get("pid") != pid:
                raise ContinuityError("registration process mismatch")
            if proc_start is not None and current.get("proc_start") != proc_start:
                raise ContinuityError("registration process-start mismatch")
            current["last_seen_at"] = now_iso()
            return copy.deepcopy(current)
        instance_id = str(uuid.uuid4())
        if proc_start is None and pid is not None:
            proc_start = process_evidence(pid).get("proc_start")
        at = now_iso()
        current = {
            "instance_id": instance_id, "runtime": runtime, "native_id": native_id,
            "checkout": checkout, "project_root": project_root,
            "pid": pid, "proc_start": proc_start, "parent_id": parent_id,
            "state": "active", "turn_state": "idle",
            "created_at": at, "last_seen_at": at, "changed_paths": [],
        }
        data["instances"][instance_id] = current
        return copy.deepcopy(current)

    def checkpoint(self, instance_id: str, **patch: Any) -> dict[str, Any]:
        allowed = {"intent", "summary", "next_action", "changed_paths", "turn_state", "task_id", "evidence"}
        if set(patch) - allowed:
            raise ContinuityError("checkpoint cannot change session identity or ownership")
        if patch.get("turn_state", "idle") not in {"idle", "running", "blocked"}:
            raise ContinuityError("invalid turn state")
        with self.transaction() as data:
            instance = self.require_instance(data, instance_id)
            if "changed_paths" in patch:
                values = patch["changed_paths"]
                if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                    raise ContinuityError("changed_paths must be a list of paths")
                paths = set()
                root = Path(instance["checkout"])
                for value in values:
                    candidate = (root / value).resolve()
                    try:
                        relative = candidate.relative_to(root).as_posix()
                    except ValueError as exc:
                        raise ContinuityError("changed path is outside this checkout") from exc
                    paths.add(unicodedata.normalize("NFC", relative))
                patch["changed_paths"] = sorted(paths)
            instance.update(copy.deepcopy(patch))
            instance["last_seen_at"] = now_iso()
            return copy.deepcopy(instance)

    def resource_key(self, instance: dict[str, Any], resource: str | None = None) -> str:
        if resource is None:
            return f"checkout:{instance['checkout']}"
        value = _text(resource, "resource", limit=8192)
        if value.startswith("checkout:"):
            target = _path(value[len("checkout:"):], "checkout resource")
            if target != instance["checkout"]:
                raise ContinuityError("checkout claim must refer to this instance's checkout")
            return f"checkout:{target}"
        return value if value.startswith("shared:") else f"shared:{value}"

    def claim_in_transaction(
        self, data: dict[str, Any], instance_id: str, resource: str | None = None,
    ) -> dict[str, Any]:
        instance = self.require_instance(data, instance_id)
        key = self.resource_key(instance, resource)
        existing = data["claims"].get(key)
        for held_key, held_claim in data["claims"].items():
            overlaps = held_key == key
            if key.startswith("checkout:") and held_key.startswith("checkout:"):
                requested = Path(key[len("checkout:"):])
                held = Path(held_key[len("checkout:"):])
                overlaps = requested.is_relative_to(held) or held.is_relative_to(requested)
                if requested != held and overlaps and _git_checkout(requested) and _git_checkout(held):
                    overlaps = False
            if not overlaps or held_claim.get("owner_instance_id") == instance_id:
                continue
            owner = data["instances"].get(held_claim.get("owner_instance_id"))
            if not owner:
                raise ContinuityError(f"resource owner cannot be verified: {held_key}")
            liveness = process_evidence(owner.get("pid"), owner.get("proc_start"))["liveness"]
            if owner.get("state") != "ended" and liveness != "dead":
                raise ContinuityError(f"resource is owned by another session instance: {held_key}")
        at = now_iso()
        claim = {
            "resource": key, "owner_instance_id": instance_id,
            "claimed_at": existing["claimed_at"] if existing and existing.get("owner_instance_id") == instance_id else at,
            "renewed_at": at,
        }
        data["claims"][key] = claim
        return copy.deepcopy(claim)

    def claim(self, instance_id: str, resource: str | None = None) -> dict[str, Any]:
        with self.transaction() as data:
            instance = self.require_instance(data, instance_id)
            if resource is not None and not resource.startswith("checkout:"):
                # Import only the configured project's old named claims, under
                # this same transaction. Legacy imports use claim_in_transaction
                # and therefore never recurse through this compatibility seam.
                from session_store import SessionStore

                legacy = SessionStore(Path(instance["project_root"]))
                configured = legacy._bridge()
                if configured is not None and configured.root == self.root:
                    legacy._import_resources(self, data)
            return self.claim_in_transaction(data, instance_id, resource)

    def release(self, instance_id: str, resource: str | None = None) -> dict[str, Any]:
        with self.transaction() as data:
            instance = self.require_instance(data, instance_id, allow_dead=True)
            key = self.resource_key(instance, resource)
            existing = data["claims"].get(key)
            if not existing:
                raise ContinuityError("resource is not claimed")
            if existing.get("owner_instance_id") != instance_id:
                raise ContinuityError("resource owner instance does not match")
            del data["claims"][key]
            return {"resource": key, "released_by": instance_id}

    def close(self, instance_id: str) -> dict[str, Any]:
        with self.transaction() as data:
            instance = self.require_instance(data, instance_id, allow_dead=True)
            instance["state"] = "ended"
            instance["turn_state"] = "idle"
            instance["ended_at"] = now_iso()
            for key, claim in list(data["claims"].items()):
                if claim.get("owner_instance_id") == instance_id:
                    del data["claims"][key]
            return copy.deepcopy(instance)

    def status(self) -> dict[str, Any]:
        data = self.read()
        sessions = []
        for instance in data["instances"].values():
            row = copy.deepcopy(instance)
            row.update(process_evidence(row.get("pid"), row.get("proc_start")))
            # Preserve registered process-start; observed evidence is informational.
            row["observed_proc_start"] = row.pop("proc_start", None)
            row["proc_start"] = instance.get("proc_start")
            try:
                age = max(0.0, time.time() - datetime.fromisoformat(row["last_seen_at"]).timestamp())
                row["last_seen_age_seconds"] = int(age)
                row["freshness"] = "fresh" if age <= FRESHNESS_SECONDS else "stale"
            except (KeyError, TypeError, ValueError):
                row["freshness"] = "unknown"
            sessions.append(row)
        overlaps = []
        active = [s for s in sessions if s.get("state") == "active" and s["liveness"] != "dead"]
        for index, left in enumerate(active):
            for right in active[index + 1:]:
                if left["project_root"] != right["project_root"] or left["checkout"] == right["checkout"]:
                    continue
                common = sorted(set(left.get("changed_paths", [])) & set(right.get("changed_paths", [])))
                if common:
                    overlaps.append({
                        "instances": [left["instance_id"], right["instance_id"]],
                        "project_root": left["project_root"], "paths": common,
                        "advisory": True,
                    })
        return {
            "schema_version": SCHEMA_VERSION, "sessions": sessions,
            "claims": data["claims"], "transfers": data["transfers"], "overlaps": overlaps,
        }
