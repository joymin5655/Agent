#!/usr/bin/env python3
"""Exact-session plan approval storage shared by the writer and readers.

New approvals never overwrite the legacy shared slot. Legacy approvals are read
only when their recorded owner matches the event's exact session identity.
Unknown identities and unsafe filesystem objects are never approval evidence.
"""
from __future__ import annotations

import os
import re
import stat
from datetime import datetime, timezone
from pathlib import Path

SESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
NOFOLLOW = os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)


def valid_session(value: object) -> bool:
    return isinstance(value, str) and bool(SESSION.fullmatch(value)) and ".." not in value


def event_session(event: object) -> str:
    """The event is authoritative; missing/malformed identity cannot inherit a peer's env."""
    value = event.get("session_id") if isinstance(event, dict) else None
    return value if valid_session(value) else ""


def approval_path(session: str, base: str | Path) -> Path:
    if not valid_session(session):
        raise ValueError("approval requires an exact filename-safe session identity")
    return Path(str(base) + ".approved.d") / session


def _directory(path: Path, create: bool = False, *, private: bool = True) -> int:
    if create:
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            pass
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or info.st_mode & (0o077 if private else 0o022):
        os.close(fd)
        raise OSError("approval directory has no exclusive user ownership")
    return fd


def _regular(name: str | Path, flags: int, directory: int | None = None,
             *, single_link: bool = True) -> int:
    fd = os.open(name, flags | NOFOLLOW, 0o600, dir_fd=directory)
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or (single_link and info.st_nlink != 1)
            or (single_link and info.st_mode & 0o022)):
        os.close(fd)
        raise OSError("approval is not an owned regular single-link file")
    return fd


def _read(name: str | Path, directory: int | None = None,
          *, single_link: bool = True) -> tuple[str, os.stat_result] | None:
    try:
        fd = _regular(name, os.O_RDONLY, directory, single_link=single_link)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        data = os.read(fd, 4097)
        if len(data) > 4096:
            return None
        return data.decode("utf-8").strip(), info
    except (OSError, UnicodeError):
        return None
    finally:
        os.close(fd)


def _owner(content: str) -> str:
    match = re.fullmatch(r"approved at (\S+) session=(\S+)", content)
    if match is None or not valid_session(match[2]):
        return ""
    try:
        datetime.fromisoformat(match[1])
    except ValueError:
        return ""
    return match[2]


def _withheld(session: str, base: Path) -> bool:
    # Keep the existing writer's per-session, legacy and interrupted-claim
    # defenses effective even when an approval could not be removed.
    directory = Path(str(base) + ".withheld.d")
    try:
        fd = _directory(directory, private=False)
    except OSError as error:
        # Unreadable/corrupt withheld state cannot establish that approval is
        # still usable. A failed marker write must not revive a legacy approval.
        if not isinstance(error, FileNotFoundError):
            return True
        fd = None
    if fd is not None:
        try:
            if _read(session, fd, single_link=False) is not None:
                return True
            try:
                os.stat(session, dir_fd=fd, follow_symlinks=False)
                return True
            except FileNotFoundError:
                pass
            except OSError:
                return True
        finally:
            os.close(fd)
    legacy = Path(str(base) + ".withheld")
    record = _read(legacy, single_link=False)
    if record is not None and record[0] == session:
        return True
    if record is None:
        try:
            legacy.lstat()
            return True
        except FileNotFoundError:
            pass
        except OSError:
            return True
    try:
        for claim in legacy.parent.glob(legacy.name + ".claim.*"):
            record = _read(claim, single_link=False)
            if record is not None and record[0] == session:
                return True
    except OSError:
        pass
    return False


def approved(session: str, base: str | Path) -> bool:
    if not valid_session(session):
        return False
    base = Path(base)
    if _withheld(session, base):
        return False
    path = approval_path(session, base)
    try:
        directory = _directory(path.parent)
    except OSError:
        directory = None
    if directory is not None:
        try:
            record = _read(path.name, directory)
        finally:
            os.close(directory)
        if record is not None and _owner(record[0]) == session:
            return True
    legacy = _read(base)
    return legacy is not None and _owner(legacy[0]) == session


def write(session: str, base: str | Path) -> bool:
    if not valid_session(session):
        return False
    path = approval_path(session, base)
    try:
        directory = _directory(path.parent, True)
    except OSError:
        return False
    try:
        fd = _regular(path.name, os.O_WRONLY | os.O_CREAT, directory)
        try:
            info = os.fstat(fd)
            data = f"approved at {datetime.now(timezone.utc).isoformat()} session={session}".encode()
            # Validate ownership/type/link count before truncating an existing slot.
            os.ftruncate(fd, 0)
            while data:
                count = os.write(fd, data)
                if count <= 0:
                    raise OSError("short approval write")
                data = data[count:]
        except OSError:
            _unlink_same(path.name, info, directory)
            return False
        finally:
            os.close(fd)
        record = _read(path.name, directory)
        return record is not None and _owner(record[0]) == session
    except OSError:
        return False
    finally:
        os.close(directory)


def _unlink_same(name: str | Path, info: os.stat_result, directory: int | None = None) -> None:
    try:
        current = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if (current.st_dev, current.st_ino) == (info.st_dev, info.st_ino):
            os.unlink(name, dir_fd=directory)
    except OSError:
        pass


def revoke(session: str, base: str | Path) -> None:
    """Revoke this session's namespaced record; preserve the legacy shared slot.

    The writer's withheld marker makes its old legacy approval ineffective too.
    Keeping the shared slot avoids deleting a peer's concurrent replacement.
    """
    if not valid_session(session):
        return
    base = Path(base)
    path = approval_path(session, base)
    try:
        directory = _directory(path.parent)
    except OSError:
        directory = None
    if directory is not None:
        try:
            record = _read(path.name, directory)
            if record is not None and _owner(record[0]) == session:
                _unlink_same(path.name, record[1], directory)
        finally:
            os.close(directory)
