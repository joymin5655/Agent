#!/usr/bin/env python3
"""Preview-first installation transactions, independent of runtime profiles.

Callers own the installation coordinator lock and profile rendering. Engine
callbacks run in that coordinator's process and return commit evidence separately
from advisory review state. Recovery never guesses ownership of an unknown commit.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any


class InstallError(ValueError):
    """A failed precondition or installation requiring explicit recovery."""


Sync = Callable[[str, bool], dict[str, Any]]
HASH = re.compile(r"[a-f0-9]{64}\Z")
VERSION = 2


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def jbytes(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode()


def _absolute(path: Path) -> Path:
    path = Path(path)
    if not path.is_absolute() or path.parent.resolve() != path.parent:
        raise InstallError(f"installation path has a noncanonical parent: {path}")
    return path


def read(path: Path) -> bytes | None:
    path = _absolute(path)
    if path.is_symlink():
        raise InstallError(f"configuration target is a symlink: {path}")
    if not path.exists():
        return None
    if not path.is_file():
        raise InstallError(f"configuration target is not a regular file: {path}")
    return path.read_bytes()


def json_read(path: Path, fallback: object = None) -> object:
    body = read(path)
    return json.loads(body) if body is not None else fallback


def _relative(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise InstallError("invalid snapshot path")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or path.as_posix() != value or value == ".":
        raise InstallError("snapshot path escaped its root")
    return value


def _rows(rows: object) -> list[dict[str, Any]]:
    if not isinstance(rows, list):
        raise InstallError("snapshot inventory must be a list")
    names: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise InstallError("invalid snapshot entry")
        name = _relative(row.get("path"))
        if name == ".release-manifest.json" or name in names:
            raise InstallError("duplicate or reserved snapshot entry")
        kind = row.get("kind")
        if kind == "file":
            if (not isinstance(row.get("mode"), int) or isinstance(row["mode"], bool)
                    or not 0 <= row["mode"] <= 0o777 or not HASH.fullmatch(str(row.get("sha256")))):
                raise InstallError("invalid snapshot file metadata")
        elif kind == "link":
            if not isinstance(row.get("target"), str) or not row["target"]:
                raise InstallError("invalid snapshot link")
            if PurePosixPath(row["target"]).is_absolute():
                raise InstallError("snapshot links must be relative")
        else:
            raise InstallError("invalid snapshot object kind")
        names[name] = kind
    for name in names:
        if any(names.get(str(p)) == "link" for p in PurePosixPath(name).parents):
            raise InstallError("snapshot file traverses a link")
    return rows


def source_inventory(source: Path, required: Iterable[str] = ()) -> tuple[str, list[dict[str, Any]]]:
    source = _absolute(source)
    if source.is_symlink() or not source.is_dir():
        raise InstallError("runtime source must be a real directory")
    for name in required:
        if not (source / _relative(name)).is_file():
            raise InstallError(f"required runtime source is missing: {name}")
    result = subprocess.run(["git", "-C", str(source), "ls-files", "--cached", "--others",
                             "--exclude-standard", "-z"], capture_output=True, check=False)
    if result.returncode:
        raise InstallError("runtime source must be a reviewed Git checkout")
    rows = []
    excluded = {".git", ".agent", ".worktrees", "__pycache__", ".ruff_cache"}
    for name in sorted({os.fsdecode(n) for n in result.stdout.split(b"\0") if n}):
        if excluded.intersection(PurePosixPath(name).parts):
            continue
        path = source / _relative(name)
        if not os.path.lexists(path):
            continue
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            resolved = path.resolve()
            if not resolved.is_relative_to(source):
                raise InstallError(f"runtime snapshot contains an external symlink: {name}")
            rows.append({"path": name, "kind": "link", "target": os.path.relpath(resolved, path.parent)})
        elif stat.S_ISREG(mode):
            rows.append({"path": name, "kind": "file", "mode": stat.S_IMODE(mode),
                         "sha256": digest(path.read_bytes())})
        else:
            raise InstallError(f"unsupported runtime source object: {name}")
    _rows(rows)
    return digest(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()), rows


def verify_release(release: Path, rows: list[dict[str, Any]]) -> None:
    release = _absolute(release)
    _rows(rows)
    if release.is_symlink() or not release.is_dir():
        raise InstallError("immutable release is not a real directory")
    if json_read(release / ".release-manifest.json") != rows:
        raise InstallError("existing release manifest differs from its content hash")
    expected = {row["path"] for row in rows} | {".release-manifest.json"}
    expected_dirs = {str(p) for row in rows for p in PurePosixPath(row["path"]).parents if str(p) != "."}
    actual, directories = set(), set()
    for directory, subdirectories, files in os.walk(release, followlinks=False):
        parent = Path(directory)
        for name in list(subdirectories):
            path = parent / name
            if path.is_symlink():
                actual.add(str(path.relative_to(release)))
                subdirectories.remove(name)
            else:
                directories.add(str(path.relative_to(release)))
        actual.update(str((parent / name).relative_to(release)) for name in files)
    if actual != expected or directories != expected_dirs:
        raise InstallError("immutable release contains missing or unreviewed objects")
    if any(stat.S_IMODE(p.stat().st_mode) & 0o222 for p in [release, *(release / p for p in directories)]):
        raise InstallError("immutable release directories became writable")
    if stat.S_IMODE((release / ".release-manifest.json").stat().st_mode) != 0o444:
        raise InstallError("immutable release manifest became writable")
    for row in rows:
        path = release / row["path"]
        if row["kind"] == "link":
            if (not path.is_symlink() or os.readlink(path) != row["target"]
                    or not path.resolve().is_relative_to(release)):
                raise InstallError("immutable release link changed or escaped")
        elif (path.is_symlink() or not path.is_file() or digest(path.read_bytes()) != row["sha256"]
              or stat.S_IMODE(path.stat().st_mode) != row["mode"] & ~0o222):
            raise InstallError("immutable release file changed")


def _remove_temporary(path: Path) -> None:
    if not path.exists():
        return
    for directory, _, _ in os.walk(path, followlinks=False):
        Path(directory).chmod(0o700)
    shutil.rmtree(path)


def materialize_release(source: Path, release: Path, rows: list[dict[str, Any]]) -> None:
    source, release = _absolute(source), _absolute(release)
    _rows(rows)
    if os.path.lexists(release):
        verify_release(release, rows)
        return
    release.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = Path(tempfile.mkdtemp(prefix=".release-", dir=release.parent))
    try:
        for row in rows:
            target_path, origin = temporary / row["path"], source / row["path"]
            target_path.parent.mkdir(parents=True, exist_ok=True)
            if row["kind"] == "link":
                if (not origin.is_symlink() or not origin.resolve().is_relative_to(source)
                        or os.path.relpath(origin.resolve(), origin.parent) != row["target"]):
                    raise InstallError("runtime source changed during snapshot preparation")
                target_path.symlink_to(row["target"])
                if not target_path.resolve().is_relative_to(temporary):
                    raise InstallError("snapshot link escaped its root")
            else:
                if origin.is_symlink() or stat.S_IMODE(origin.stat().st_mode) != row["mode"]:
                    raise InstallError("runtime source type or mode changed during snapshot preparation")
                body = origin.read_bytes()
                if digest(body) != row["sha256"]:
                    raise InstallError("runtime source changed during snapshot preparation")
                target_path.write_bytes(body)
                target_path.chmod(row["mode"] & ~0o222)
        (temporary / ".release-manifest.json").write_bytes(jbytes(rows))
        (temporary / ".release-manifest.json").chmod(0o444)
        directories = [Path(d) for d, _, _ in os.walk(temporary, followlinks=False)]
        for directory in sorted(directories, key=lambda p: len(p.parts), reverse=True):
            directory.chmod(0o555)
        verify_release(temporary, rows)
        if os.path.lexists(release):
            verify_release(release, rows)
        else:
            os.rename(temporary, release)
    finally:
        _remove_temporary(temporary)


@dataclass
class Target:
    path: Path
    before: bytes | None
    after: bytes
    mode: int

    @property
    def changed(self) -> bool:
        return self.before != self.after


def target(path: Path, after: bytes, mode: int = 0o600) -> Target:
    before = read(path)
    if before is not None:
        mode = stat.S_IMODE(path.stat().st_mode)
    return Target(path, before, after, mode)


def atomic(path: Path, body: bytes, mode: int, expected: bytes | None) -> None:
    path = _absolute(path)
    if read(path) != expected:
        raise InstallError(f"concurrent edit detected: {path}")
    if expected is not None and stat.S_IMODE(path.stat().st_mode) != mode:
        raise InstallError(f"concurrent permission change detected: {path}")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(prefix=".install-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        if read(path) != expected:
            raise InstallError(f"concurrent edit detected immediately before replace: {path}")
        if expected is not None and stat.S_IMODE(path.stat().st_mode) != mode:
            raise InstallError(f"concurrent permission change detected before replace: {path}")
        os.replace(name, path)
    finally:
        if os.path.lexists(name):
            os.unlink(name)


@dataclass
class Plan:
    source: Path
    release: Path
    rows: list[dict[str, Any]]
    targets: list[Target]
    private: Path
    reviewed_source: Path | None
    required: tuple[str, ...] = ()
    engine_manifest: Path | None = None
    context: dict[str, Any] = field(default_factory=dict)


def _validate_plan(plan: Plan, *, reviewed: bool) -> None:
    _absolute(plan.private)
    _absolute(plan.release)
    if not plan.release.is_relative_to(plan.private / "releases"):
        raise InstallError("release escaped its installation directory")
    identity, rows = source_inventory(plan.source, plan.required)
    if identity != plan.release.name or rows != plan.rows:
        raise InstallError("runtime source changed after preparation")
    if reviewed:
        expected = {"source": str(plan.source), "content_hash": identity, "files": rows}
        if plan.reviewed_source is None or json_read(plan.reviewed_source) != expected:
            raise InstallError("apply requires an exact reviewed source inventory")
    seen = set()
    for entry in plan.targets:
        _absolute(entry.path)
        if (entry.path in seen or not isinstance(entry.after, bytes)
                or not isinstance(entry.mode, int) or not 0 <= entry.mode <= 0o777):
            raise InstallError("invalid or duplicate installation target")
        seen.add(entry.path)
        if read(entry.path) != entry.before:
            raise InstallError(f"configuration changed during preparation: {entry.path}")
        if entry.before is not None and stat.S_IMODE(entry.path.stat().st_mode) != entry.mode:
            raise InstallError(f"configuration permissions changed during preparation: {entry.path}")
    if plan.engine_manifest is not None:
        _absolute(plan.engine_manifest)
        if plan.engine_manifest in seen:
            raise InstallError("engine manifest cannot also be a configuration target")


def preview(plan: Plan, *, require_review: bool = False) -> dict[str, Any]:
    _validate_plan(plan, reviewed=require_review)
    changed = [str(t.path) for t in plan.targets if t.changed]
    return {"status": "ready" if changed else "current", "changed": changed,
            "release": str(plan.release), "context": plan.context}


def _state(path: Path | None) -> dict[str, Any] | None:
    if path is None:
        return None
    body = read(path)
    data = json.loads(body) if body is not None else {}
    if not isinstance(data, dict):
        raise InstallError("engine manifest must be an object")
    if data.get("transaction_id") is not None and not isinstance(data["transaction_id"], str):
        raise InstallError("engine transaction identity must be text")
    return {"hash": digest(body) if body is not None else None,
            "transaction_id": data.get("transaction_id")}


def _save(path: Path, data: dict[str, Any], expected: bytes) -> bytes:
    body = jbytes(data)
    atomic(path, body, 0o600, expected)
    return body


def _load(manifest_path: Path) -> tuple[dict[str, Any], bytes]:
    manifest_path = _absolute(manifest_path)
    raw = read(manifest_path)
    data = json.loads(raw) if raw is not None else None
    if (not isinstance(data, dict) or data.get("version") != VERSION
            or manifest_path.name != "manifest.json"
            or manifest_path.parent.parent.name != "install-backups"
            or not isinstance(data.get("targets"), list)
            or not isinstance(data.get("transaction_id"), str)
            or not re.fullmatch(r"[a-f0-9]{32}", data["transaction_id"])
            or data["transaction_id"] != manifest_path.parent.name
            or data.get("status") not in {"prepared", "applied", "rolled_back",
                                          "recovery_required", "rollback_partial", "rolling_back"}
            or not isinstance(data.get("engine_changed"), bool)
            or data.get("engine_phase") not in {"not_started", "started", "finished", "rolled_back"}
            or not isinstance(data.get("context"), dict)):
        raise InstallError("invalid installation manifest")
    private = manifest_path.parent.parent.parent
    release = _absolute(Path(data.get("release", "")))
    if not release.is_relative_to(private / "releases") or not HASH.fullmatch(release.name):
        raise InstallError("recorded release escaped its installation")
    seen = set()
    for index, row in enumerate(data["targets"]):
        if not isinstance(row, dict):
            raise InstallError("invalid installation target record")
        path = _absolute(Path(row.get("path", "")))
        if path in seen or not HASH.fullmatch(str(row.get("after"))):
            raise InstallError("duplicate target or invalid target hash")
        seen.add(path)
        if not isinstance(row.get("mode"), int) or not 0 <= row["mode"] <= 0o777:
            raise InstallError("invalid target mode")
        if row.get("before") is None:
            if row.get("backup") is not None:
                raise InstallError("missing target cannot have a backup")
        else:
            backup = manifest_path.parent / f"{index:03d}.before"
            if row.get("backup") != str(backup) or not HASH.fullmatch(str(row["before"])):
                raise InstallError("configuration backup escaped its transaction")
            body = read(backup)
            if body is None or digest(body) != row["before"]:
                raise InstallError("configuration backup changed")
    if data.get("engine_manifest") is not None:
        _absolute(Path(data["engine_manifest"]))
    for key in ("engine_before", "engine_after"):
        state = data.get(key)
        if state is not None and (not isinstance(state, dict)
                                  or state.get("hash") is not None and not HASH.fullmatch(str(state["hash"]))
                                  or state.get("transaction_id") is not None
                                  and not isinstance(state["transaction_id"], str)):
            raise InstallError("invalid recorded engine state")
    return data, raw


def _conflicts(data: dict[str, Any]) -> tuple[list[str], bool]:
    conflicts = []
    for row in data["targets"]:
        path = Path(row["path"])
        current = read(path)
        current_hash = digest(current) if current is not None else None
        if (current_hash not in {row["before"], row["after"]}
                or current is not None and stat.S_IMODE(path.stat().st_mode) != row["mode"]):
            conflicts.append(str(path))
    engine_path = Path(data["engine_manifest"]) if data.get("engine_manifest") else None
    current = _state(engine_path)
    before, after = data.get("engine_before"), data.get("engine_after")
    needs_engine = False
    if data.get("engine_changed"):
        if current == after:
            needs_engine = True
        elif current != before:
            conflicts.append(str(engine_path))
    elif current != before:
        # A crash may have happened before a callback returned commit evidence.
        # A changed file alone cannot authorize rolling back that engine.
        conflicts.append(str(engine_path))
    return conflicts, needs_engine


def inspect(manifest_path: Path) -> dict[str, Any]:
    data, raw = _load(manifest_path)
    conflicts, _ = _conflicts(data)
    status = data["status"] if data["status"] in {"applied", "rolled_back"} else "recovery_required"
    if conflicts:
        status = "recovery_required"
    return {"status": status, "journal_status": data["status"], "paths": conflicts,
            "transaction_id": data["transaction_id"], "context": data.get("context", {}),
            "manifest_hash": digest(raw)}


def apply(plan: Plan, *, sync: Sync | None = None,
          validate_release: Callable[[Path], None] | None = None,
          after_sync: Callable[[], None] | None = None) -> Path | None:
    _validate_plan(plan, reviewed=True)
    if sync is not None and plan.engine_manifest is None:
        raise InstallError("engine callback requires its explicit manifest path")
    backup_root = plan.private / "install-backups"
    _absolute(backup_root)
    if backup_root.is_symlink():
        raise InstallError("installation backups cannot be a symlink")
    for existing in backup_root.glob("*/manifest.json"):
        old = json_read(existing)
        if (isinstance(old, dict) and old.get("version") == VERSION
                and old.get("status") not in {"applied", "rolled_back"}):
            raise InstallError(f"unfinished installation requires recovery: {existing}")
    materialize_release(plan.source, plan.release, plan.rows)
    if validate_release is not None:
        validate_release(plan.release)
    changed = [entry for entry in plan.targets if entry.changed]
    if not changed:
        check = sync("check", True) if sync is not None else {"status": "current"}
        if check.get("status") == "current":
            return None
    transaction_id = uuid.uuid4().hex
    backup = backup_root / transaction_id
    backup.mkdir(parents=True, mode=0o700)
    manifest_path = backup / "manifest.json"
    data = {"version": VERSION, "status": "prepared", "transaction_id": transaction_id,
            "release": str(plan.release), "context": plan.context, "targets": [],
            "engine_manifest": str(plan.engine_manifest) if plan.engine_manifest else None,
            "engine_before": _state(plan.engine_manifest), "engine_after": None,
            "engine_changed": False, "engine_phase": "not_started", "sync_result": None}
    for index, entry in enumerate(changed):
        prior = backup / f"{index:03d}.before"
        if entry.before is not None:
            atomic(prior, entry.before, 0o600, None)
        data["targets"].append({"path": str(entry.path),
                                "before": digest(entry.before) if entry.before is not None else None,
                                "after": digest(entry.after), "mode": entry.mode,
                                "backup": str(prior) if entry.before is not None else None})
    raw = jbytes(data)
    atomic(manifest_path, raw, 0o600, None)
    try:
        for entry in changed:
            atomic(entry.path, entry.after, entry.mode, entry.before)
        if sync is not None:
            data["engine_phase"] = "started"
            raw = _save(manifest_path, data, raw)
            result = sync("sync", False)
            after = _state(plan.engine_manifest)
            committed = result.get("committed", False)
            if not isinstance(committed, bool):
                raise InstallError("engine committed field must be boolean")
            if committed:
                if (after == data["engine_before"] or not after or not after["transaction_id"]
                        or result.get("transaction_id") != after["transaction_id"]
                        or result.get("manifest_hash") != after["hash"]):
                    raise InstallError("engine commit evidence does not match its manifest")
            elif after != data["engine_before"]:
                raise InstallError("engine manifest changed without commit evidence")
            data.update(engine_after=after, engine_changed=committed,
                        engine_phase="finished", sync_result=result)
            raw = _save(manifest_path, data, raw)
            if (result.get("status") not in {"current", "updated", "review_required"}
                    or result.get("errors") or result.get("conflicts")):
                raise InstallError("engine synchronization failed")
        if after_sync is not None:
            after_sync()
        data["status"] = "applied"
        _save(manifest_path, data, raw)
    except Exception:
        if read(manifest_path) != raw:
            raise InstallError(f"installation journal changed; explicit recovery required: {manifest_path}") from None
        outcome = recover(manifest_path, True, sync=sync)
        if outcome["status"] != "rolled_back":
            current, expected = _load(manifest_path)
            current["status"] = "recovery_required"
            _save(manifest_path, current, expected)
            raise InstallError(f"installation needs recovery: {manifest_path}") from None
        raise
    return manifest_path


def _restore(manifest_path: Path, mutate: bool, sync: Sync | None,
             *, recovering: bool, expected_manifest_hash: str | None = None) -> dict[str, Any]:
    data, raw = _load(manifest_path)
    if expected_manifest_hash is not None and digest(raw) != expected_manifest_hash:
        raise InstallError("installation journal changed after ownership validation")
    if data["status"] == "rolled_back":
        return {"status": "rolled_back", "targets": len(data["targets"])}
    if not recovering and data["status"] != "applied":
        raise InstallError("rollback requires a completed installer manifest; use recover")
    conflicts, needs_engine = _conflicts(data)
    conflict_status = "recovery_required" if recovering else "conflict"
    if conflicts:
        return {"status": conflict_status, "paths": conflicts, "manifest": str(manifest_path)}
    if data.get("engine_manifest") and data["engine_phase"] != "not_started" and not needs_engine:
        # Pointer publication or rollback may be interrupted before the engine
        # manifest changes. Equal manifest bytes are not proof of no effects.
        if sync is None:
            return {"status": "recovery_required", "paths": [data["engine_manifest"]],
                    "reason": "engine verification callback is required"}
        checked = sync("check", True)
        if (not isinstance(checked, dict)
                or checked.get("status") not in {"current", "outdated", "review_required", "ready"}
                or checked.get("errors") or checked.get("conflicts")):
            return {"status": "recovery_required", "paths": [data["engine_manifest"]],
                    "reason": "recover pending engine work before configuration rollback"}
        if _state(Path(data["engine_manifest"])) != data["engine_before"]:
            return {"status": conflict_status, "paths": [data["engine_manifest"]]}
    if mutate:
        data["status"] = "rolling_back"
        raw = _save(manifest_path, data, raw)
    if needs_engine:
        if sync is None:
            return {"status": "recovery_required", "paths": [data["engine_manifest"]],
                    "reason": "engine rollback callback is required"}
        if _state(Path(data["engine_manifest"])) != data["engine_after"]:
            return {"status": conflict_status, "paths": [data["engine_manifest"]]}
        result = sync("rollback", not mutate)
        if result.get("status") not in {"outdated", "ready", "rolled_back"} or result.get("errors") or result.get("conflicts"):
            raise InstallError("engine rollback requires recovery")
        if mutate:
            if _state(Path(data["engine_manifest"])) != data["engine_before"]:
                raise InstallError("engine rollback did not restore the recorded manifest")
            data["engine_phase"] = "rolled_back"
            raw = _save(manifest_path, data, raw)
    if not mutate:
        return {"status": "ready", "targets": len(data["targets"])}
    restored = []
    for row in reversed(data["targets"]):
        path = Path(row["path"])
        current = read(path)
        current_hash = digest(current) if current is not None else None
        if current_hash == row["before"]:
            continue
        if current_hash != row["after"] or stat.S_IMODE(path.stat().st_mode) != row["mode"]:
            conflicts.append(str(path))
            break
        try:
            if row["backup"] is not None:
                body = read(Path(row["backup"]))
                if body is None or digest(body) != row["before"]:
                    raise InstallError("configuration backup changed before restore")
                atomic(path, body, row["mode"], current)
            else:
                if read(path) != current:
                    raise InstallError("created configuration changed before removal")
                path.unlink()
            restored.append(str(path))
        except (OSError, InstallError):
            conflicts.append(str(path))
            break
    data["status"] = "rollback_partial" if conflicts else "rolled_back"
    data["rollback_attempt"] = {"restored": restored, "conflicts": conflicts}
    _save(manifest_path, data, raw)
    return {"status": "recovery_required" if conflicts else "rolled_back",
            "paths": conflicts, "restored": restored, "targets": len(data["targets"])}


def rollback(manifest_path: Path, mutate: bool = False, *, sync: Sync | None = None,
             expected_manifest_hash: str | None = None) -> dict[str, Any]:
    return _restore(manifest_path, mutate, sync, recovering=False, expected_manifest_hash=expected_manifest_hash)


def recover(manifest_path: Path, mutate: bool = False, *, sync: Sync | None = None,
            expected_manifest_hash: str | None = None) -> dict[str, Any]:
    return _restore(manifest_path, mutate, sync, recovering=True, expected_manifest_hash=expected_manifest_hash)
