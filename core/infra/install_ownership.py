#!/usr/bin/env python3
"""Installation ownership receipts and a shared Codex configuration lock.

Receipts identify a writer, not a security or native hook-trust boundary. Managed
component fingerprints describe reviewed fields; transaction code must compare
actual target bytes immediately before writing. Dynamic delegated state is not
hashed into the receipt. The guard never grants hook trust or disables plugins.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

if sys.version_info >= (3, 11):
    import tomllib
else:
    import importlib.util

    # Resolve the bundled package directly for import-by-path callers, too.
    _tomli_spec = importlib.util.spec_from_file_location(
        "_agent_harness_tomli",
        Path(__file__).resolve().parent / "_vendor/tomli/__init__.py")
    if _tomli_spec is None or _tomli_spec.loader is None:
        raise ImportError("bundled TOML parser is unavailable")
    tomllib = importlib.util.module_from_spec(_tomli_spec)
    sys.modules[_tomli_spec.name] = tomllib
    _tomli_spec.loader.exec_module(tomllib)

RECEIPT_NAME = "agent-harness-installation.json"
LOCK_NAME = ".agent-harness-install.lock"
VERSION = 1
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}\Z")
_LEASE_FD = "AGENT_INSTALL_LOCK_FD"
_LEASE_HOME = "AGENT_INSTALL_LOCK_HOME"
_LEASES = "AGENT_INSTALL_LOCK_LEASES"


class OwnershipError(ValueError):
    """Ownership or concurrent installation evidence is incomplete/conflicting."""


# Import-by-path callers use the same module name so in-process sync can reenter
# the install coordinator. Share the registry with a previous alias if necessary.
_previous = sys.modules.get("install_ownership")
_LOCK_STATE = getattr(_previous, "_LOCK_STATE", SimpleNamespace(
    locks={}, registry_lock=threading.Lock(), pid=os.getpid(), fork_registered=False))
sys.modules.setdefault("install_ownership", sys.modules[__name__])


def canonical_bytes(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def _hash(value: object) -> str:
    return "sha256:" + hashlib.sha256(canonical_bytes(value)).hexdigest()


def _absolute(path: str | Path, field: str) -> Path:
    if not isinstance(path, (str, Path)):
        raise OwnershipError(f"{field} must be a canonical absolute path")
    path = Path(path)
    if not path.is_absolute() or str(path) != str(path.resolve()):
        raise OwnershipError(f"{field} must be a canonical absolute path without symlinks")
    return path


def receipt_path(codex_home: str | Path) -> Path:
    return _absolute(codex_home, "codex_home") / RECEIPT_NAME


def fingerprint(path: str | Path) -> str:
    """Bounded object provenance; nested symlink contents are not followed."""
    digest = hashlib.sha256()
    root = Path(path)

    def visit(item: Path, relative: str) -> None:
        mode = item.lstat().st_mode
        if stat.S_ISLNK(mode):
            row = [relative, "link", os.readlink(item)]
        elif stat.S_ISREG(mode):
            content = hashlib.sha256()
            size = 0
            with item.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    content.update(block)
                    size += len(block)
            row = [relative, "file", stat.S_IMODE(mode), size, content.hexdigest()]
        elif stat.S_ISDIR(mode):
            row = [relative, "directory", stat.S_IMODE(mode)]
        else:
            raise OwnershipError("unsupported component filesystem object")
        digest.update(canonical_bytes(row) + b"\0")
        if stat.S_ISDIR(mode):
            for child in sorted(item.iterdir()):
                visit(child, relative + "/" + child.name)

    visit(root, ".")
    return "sha256:" + digest.hexdigest()


def validate_targets(paths: list[str | Path]) -> None:
    """Reject final aliases and special files before a native settings write."""
    for value in paths:
        path = Path(value).absolute()
        if not os.path.lexists(path):
            continue
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OwnershipError("native settings target must be a regular file with exactly one link: " + str(path))


def _read_json(path: Path) -> dict[str, Any]:
    try:
        path = _absolute(path, "registration path")
        mode = path.lstat().st_mode
        if not stat.S_ISREG(mode):
            raise OwnershipError("registration must be a regular file")
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise OwnershipError(f"invalid installation registration: {path.name}") from exc
    if not isinstance(value, dict):
        raise OwnershipError("installation registration must be an object")
    return value


def _uuid(value: object) -> str:
    if not isinstance(value, str):
        raise OwnershipError("installation_id must be a UUID")
    try:
        if str(uuid.UUID(value)) != value:
            raise ValueError("noncanonical UUID")
    except ValueError as exc:
        raise OwnershipError("installation_id must be a canonical UUID") from exc
    return value


def build_manifest(installation_id: str, codex_home: str | Path,
                   components: dict[str, dict[str, Any]], *, delivery: str = "direct") -> dict[str, Any]:
    """Build owner metadata; no target contents, state or trust are modified."""
    home = _absolute(codex_home, "codex_home")
    if delivery != "direct" or not isinstance(components, dict):
        raise OwnershipError("this installation owner supports direct delivery only")
    try:
        copied = json.loads(canonical_bytes(components))
    except (TypeError, ValueError) as exc:
        raise OwnershipError("installation component metadata is not valid JSON") from exc
    for name, component in copied.items():
        if not isinstance(name, str) or not _ID.fullmatch(name) or not isinstance(component, dict):
            raise OwnershipError("invalid stable installation component ID")
        if not isinstance(component.get("kind"), str) or not component["kind"]:
            raise OwnershipError("installation component requires a kind")
        if "path" in component:
            if not isinstance(component["path"], str):
                raise OwnershipError("installation component paths must be strings")
            target = Path(component["path"])
            if not target.is_absolute():
                raise OwnershipError("installation component paths must be absolute")
            if target.resolve() == home / RECEIPT_NAME:
                raise OwnershipError("receipt cannot be a managed component")
    return {"version": VERSION, "installation_id": _uuid(installation_id), "delivery": delivery,
            "codex_home": str(home), "components": copied}


def build_receipt(manifest_path: str | Path, manifest: dict[str, Any]) -> dict[str, Any]:
    """Return a receipt for publication in the same transaction as its manifest."""
    path = _absolute(manifest_path, "owner manifest")
    if not isinstance(manifest, dict):
        raise OwnershipError("owner manifest must be an object")
    expected = build_manifest(manifest.get("installation_id"), manifest.get("codex_home"),
                              manifest.get("components"), delivery=manifest.get("delivery"))
    if canonical_bytes(manifest) != canonical_bytes(expected):
        raise OwnershipError("owner manifest has unsupported metadata")
    if (path == Path(manifest["codex_home"]) / RECEIPT_NAME
            or any(Path(component["path"]).resolve() == path
                   for component in manifest["components"].values() if "path" in component)):
        raise OwnershipError("owner manifest cannot be a managed component")
    return {"version": VERSION, "installation_id": manifest["installation_id"],
            "delivery": manifest["delivery"], "codex_home": manifest["codex_home"],
            "manifest": str(path), "manifest_hash": _hash(manifest)}


def load_registration(codex_home: str | Path) -> dict[str, Any] | None:
    path = receipt_path(codex_home)
    if not os.path.lexists(path):
        return None
    receipt = _read_json(path)
    if (type(receipt.get("version")) is not int or receipt.get("version") != VERSION
            or receipt.get("codex_home") != str(path.parent)):
        raise OwnershipError("installation receipt version or runtime home differs")
    manifest_path = receipt.get("manifest")
    if not isinstance(manifest_path, str):
        raise OwnershipError("installation receipt is missing its owner manifest")
    manifest = _read_json(Path(manifest_path))
    if build_receipt(manifest_path, manifest) != receipt:
        raise OwnershipError("installation receipt and owner manifest do not match")
    return {"receipt": receipt, "manifest": manifest, "manifest_path": manifest_path}


def hook_identity(row: dict[str, Any]) -> tuple[str, str, str] | None:
    """Identify the adapter executable and hook argument, never a substring."""
    command = row.get("command")
    if not isinstance(command, str):
        return None
    try:
        args = shlex.split(command)
    except ValueError:
        return None
    if (len(args) != 2 or not args[0].endswith("/adapters/codex/adapter.sh")
            or Path(args[1]).name != args[1] or not args[1].endswith((".sh", ".py"))):
        return None
    return str(row.get("event", "")), str(row.get("matcher", "")), args[1]


def _plugin_enabled(home: Path, config_target: str | Path | None = None) -> bool:
    paths = {home / "config.toml"}
    if config_target is not None:
        paths.add(Path(config_target).absolute())
    validate_targets(list(paths))
    for path in sorted(paths):
        if not path.exists():
            continue
        try:
            config = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise OwnershipError("cannot inspect native plugin enablement") from exc
        plugins = config.get("plugins", {})
        if not isinstance(plugins, dict):
            raise OwnershipError("invalid native plugins configuration")
        for name, value in plugins.items():
            if name.split("@", 1)[0] == "agent-harness":
                if not isinstance(value, dict) or not isinstance(value.get("enabled", True), bool):
                    raise OwnershipError("invalid Agent plugin enablement")
                if value.get("enabled", True):
                    return True
    return False


def _local_hooks(home: Path) -> list[dict[str, Any]]:
    path = home / "hooks.json"
    validate_targets([path])
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise OwnershipError("cannot inspect native hook definitions") from exc
    if not isinstance(data, dict):
        raise OwnershipError("native hook definitions must be an object")
    if not isinstance(data.get("hooks", {}), dict):
        raise OwnershipError("invalid native hook groups")
    rows = []
    for event, groups in data.get("hooks", {}).items():
        if not isinstance(groups, list):
            raise OwnershipError("invalid native hook group list")
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks", []), list):
                raise OwnershipError("invalid native hook definition")
            for hook in group.get("hooks", []):
                if not isinstance(hook, dict):
                    raise OwnershipError("invalid native hook entry")
                rows.append({**hook, "event": event, "matcher": group.get("matcher", ""),
                             "source": "user"})
    return rows


def preflight(codex_home: str | Path, *, installation_id: str | None = None,
              manifest_path: str | Path | None = None,
              hook_inventory: list[dict[str, Any]] | None = None,
              config_target: str | Path | None = None) -> dict[str, Any]:
    """Read-only caller/duplicate checks; target-byte CAS belongs to transactions."""
    home = _absolute(codex_home, "codex_home")
    registration = load_registration(home)
    if registration is not None:
        receipt = registration["receipt"]
        if installation_id is None:
            raise OwnershipError("managed Codex configuration: use the existing installation owner at "
                                 + registration["manifest_path"])
        if _uuid(installation_id) != receipt["installation_id"]:
            raise OwnershipError("another installation owns this Codex configuration")
        if manifest_path is not None and str(_absolute(manifest_path, "owner manifest")) != receipt["manifest"]:
            raise OwnershipError("caller owner manifest differs from the installation receipt")
    elif installation_id is not None:
        _uuid(installation_id)
    rows = _local_hooks(home) if hook_inventory is None else hook_inventory
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise OwnershipError("native hook inventory must be normalized rows")
    seen: set[tuple[str, str, str]] = set()
    plugin = False
    for row in rows:
        source = row.get("source", "")
        is_plugin = isinstance(source, str) and source.lower() == "plugin"
        plugin = plugin or (is_plugin and row.get("plugin_name") == "agent-harness")
        identity = hook_identity(row)
        if identity is None:
            continue
        if identity in seen:
            raise OwnershipError("duplicate Agent native hook handler: " + "/".join(identity))
        seen.add(identity)
        plugin = plugin or is_plugin
    if plugin or _plugin_enabled(home, config_target):
        raise OwnershipError("Agent plugin hooks are enabled; direct installation would duplicate them")
    return {"status": "owned" if registration else "unmanaged", "registration": registration,
            "native_inventory": "provided" if hook_inventory is not None else "unverified",
            "local_plugin_config": "checked"}


def _assert_fd(fd: int, path: Path) -> None:
    current = os.stat(path, follow_symlinks=False)
    opened = os.fstat(fd)
    if (not stat.S_ISREG(current.st_mode) or not stat.S_ISREG(opened.st_mode)
            or (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)
            or opened.st_uid != os.getuid()):
        raise OwnershipError("installation lock changed or is not an owned regular file")


def _inherited_fd(home: Path) -> int | None:
    leases = os.environ.get(_LEASES)
    if leases is not None:
        try:
            mapping = json.loads(leases)
            if not isinstance(mapping, dict):
                raise TypeError("invalid lease mapping")
            value = mapping.get(str(home))
            return int(value) if value is not None else None
        except (ValueError, TypeError) as exc:
            raise OwnershipError("invalid inherited installation lock leases") from exc
    if os.environ.get(_LEASE_HOME) == str(home):
        try:
            return int(os.environ[_LEASE_FD])
        except (KeyError, ValueError) as exc:
            raise OwnershipError("invalid inherited installation lock lease") from exc
    return None


def _after_fork() -> None:
    # A Python fork is not an intentional setup exec lease. Its cached depth,
    # RLock and open file description must not grant reentry to the child.
    fds = {state["fd"] for state in _LOCK_STATE.locks.values() if state.get("fd") is not None}
    leases: dict[str, Any] = {}
    try:
        supplied = json.loads(os.environ.get(_LEASES, "{}"))
        if isinstance(supplied, dict):
            leases.update(supplied)
    except ValueError:
        pass
    if _LEASE_HOME in os.environ and _LEASE_FD in os.environ:
        leases[os.environ[_LEASE_HOME]] = os.environ[_LEASE_FD]
    for home, descriptor in leases.items():
        try:
            descriptor = int(descriptor)
            _assert_fd(descriptor, Path(home) / LOCK_NAME)
        except (OSError, TypeError, ValueError):
            continue
        fds.add(descriptor)
    for fd in fds:
        try:
            os.close(fd)
        except OSError:
            pass
    _LOCK_STATE.locks.clear()
    _LOCK_STATE.registry_lock = threading.Lock()
    _LOCK_STATE.pid = os.getpid()
    for key in (_LEASE_FD, _LEASE_HOME, _LEASES, "AGENT_INSTALL_SETUP_WRAPPED"):
        os.environ.pop(key, None)


if hasattr(os, "register_at_fork") and not _LOCK_STATE.fork_registered:
    os.register_at_fork(after_in_child=_after_fork)
    _LOCK_STATE.fork_registered = True


@contextmanager
def installation_lock(codex_home: str | Path, timeout: float = 10) -> Iterator[int]:
    """Serialize writers, allowing in-process reentry and verified setup leases."""
    home = _absolute(codex_home, "codex_home")
    key = str(home)
    entry_pid = os.getpid()
    if _LOCK_STATE.pid != entry_pid:
        _after_fork()
    with _LOCK_STATE.registry_lock:
        state = _LOCK_STATE.locks.setdefault(key, {"mutex": threading.RLock(), "depth": 0, "fd": None})
    if not state["mutex"].acquire(timeout=max(0, timeout)):
        raise OwnershipError("installation coordinator is busy")
    owned = False
    fd = None
    try:
        try:
            if state["depth"]:
                fd = state["fd"]
                _assert_fd(fd, home / LOCK_NAME)
            else:
                home.mkdir(parents=True, exist_ok=True, mode=0o700)
                _absolute(home, "codex_home")
                inherited = _inherited_fd(home)
                if inherited is not None:
                    try:
                        fd = int(inherited)
                        _assert_fd(fd, home / LOCK_NAME)
                    except (OSError, ValueError) as exc:
                        raise OwnershipError("invalid inherited installation lock lease") from exc
                else:
                    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
                    fd = os.open(home / LOCK_NAME, flags, 0o600)
                    owned = True
                _assert_fd(fd, home / LOCK_NAME)
                deadline = time.monotonic() + max(0, timeout)
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise OwnershipError("installation coordinator is busy") from None
                        time.sleep(0.01)
                _assert_fd(fd, home / LOCK_NAME)
                state["fd"] = fd
        except OSError as exc:
            raise OwnershipError("cannot use installation coordinator lock") from exc
        state["depth"] += 1
        try:
            yield fd
        finally:
            if os.getpid() == entry_pid:
                state["depth"] -= 1
                if not state["depth"]:
                    state["fd"] = None
    finally:
        if os.getpid() == entry_pid:
            try:
                if owned and fd is not None:
                    os.close(fd)
            finally:
                state["mutex"].release()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("guard", "run", "lock-probe"))
    parser.add_argument("--codex-home", required=True, type=Path)
    parser.add_argument("--timeout", type=float, default=10)
    parser.add_argument("--also-home", type=Path, action="append", default=[])
    parser.add_argument("--config-target", type=Path)
    parser.add_argument("--target", type=Path, action="append", default=[])
    parser.add_argument("--require-lease", action="store_true")
    args, command = parser.parse_known_args(argv)
    try:
        args.codex_home = args.codex_home.absolute().resolve()
        homes = sorted({args.codex_home, *(path.absolute().resolve() for path in args.also_home)})
        validate_targets(args.target)
        if args.require_lease and any(_inherited_fd(home) is None for home in homes):
            raise OwnershipError("setup coordinator requires an inherited installation lock lease")
        if args.mode == "guard":
            if command:
                raise OwnershipError("unexpected ownership guard arguments")
            if args.require_lease:
                with ExitStack() as stack:
                    for home in homes:
                        stack.enter_context(installation_lock(home, timeout=args.timeout))
                        validate_targets(args.target)
                        preflight(home, config_target=args.config_target)
            else:
                for home in homes:
                    preflight(home, config_target=args.config_target)
            return 0
        if args.mode == "lock-probe":
            if command:
                raise OwnershipError("unexpected installation lock arguments")
            with installation_lock(args.codex_home, timeout=args.timeout):
                return 0
        for home in homes:
            preflight(home, config_target=args.config_target)
        if command[:1] == ["--"]:
            command = command[1:]
        if not command:
            raise OwnershipError("setup coordinator is missing its command")
        with ExitStack() as stack:
            leases = {str(home): stack.enter_context(installation_lock(home, timeout=args.timeout))
                      for home in homes}
            for home in homes:
                validate_targets(args.target)
                preflight(home, config_target=args.config_target)
            fd = leases[str(args.codex_home)]
            env = {**os.environ, "AGENT_INSTALL_SETUP_WRAPPED": "1", _LEASE_FD: str(fd),
                   _LEASE_HOME: str(args.codex_home), _LEASES: json.dumps(leases)}
            return subprocess.run(command, env=env, pass_fds=tuple(leases.values()), check=False).returncode
    except (OSError, OwnershipError) as exc:
        sys.stderr.write("installation ownership: " + str(exc) + "\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
