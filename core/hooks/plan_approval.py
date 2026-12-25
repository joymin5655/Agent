#!/usr/bin/env python3
"""plan_approval.py — where a plan approval is recorded, and who it counts for.

Shared module (same import pattern as hook_config.py). One approval is one file:

    /tmp/agent-plan-approved.d/<session_id>

plan-gate.py writes and withdraws it, spec-gate.py and plan-scope-allow.py ask
is_approved() with the session_id of the event they are judging, and session-init.py
prunes records nobody has used for STALE_SECONDS. A window therefore never passes on
another window's approval. A subagent's tool events carry the session_id of the window
that started it, so an approval covers the agents that window dispatches.

PLAN_FLAG has no env override for the readers: an override would let a reader look at
one path while the writer wrote another. (AGENT_PLAN_FLAG moves only the writing and
pruning side, for tests.)

CLI (for skills; read-only):
    python3 core/hooks/plan_approval.py "$CLAUDE_CODE_SESSION_ID"
    # prints approved|not-approved, exit 0|1
"""

import os
import re
import stat
import sys
import time

PLAN_FLAG = "/tmp/agent-plan-approved"
SAFE_SID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
# 7d so a weekend or overnight pause does not drop a record.
STALE_SECONDS = 7 * 24 * 3600
REFRESH_SECONDS = 24 * 3600


def safe_sid(sid: object) -> bool:
    return isinstance(sid, str) and bool(SAFE_SID.fullmatch(sid)) and ".." not in sid


def is_approved(sid: object, keep_alive: bool = True) -> bool:
    """True if this session's own approval is on record.

    /tmp is world-writable, so the folder must be a real directory that this user owns and
    nobody else can write to, and the record a regular, own, single-link file. lstat, so a
    planted symlink, FIFO or hard link is not approval. keep_alive refreshes the record at
    most once a day, so a window that is still editing is never pruned."""
    if not safe_sid(sid):
        return False
    folder = PLAN_FLAG + ".d"
    record = f"{folder}/{sid}"
    uid = os.geteuid()
    try:
        d = os.lstat(folder)
        if not stat.S_ISDIR(d.st_mode) or d.st_uid != uid or d.st_mode & 0o022:
            return False
        st = os.lstat(record)
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode) or st.st_uid != uid or st.st_nlink != 1:
        return False
    if keep_alive and time.time() - st.st_mtime > REFRESH_SECONDS:
        try:
            os.utime(record, follow_symlinks=False)
        except OSError:
            pass
    return True


def open_private_dir(path: str, create: bool) -> "tuple[int | None, str]":
    """fd of a directory only this user can write to, or (None, reason). '' = merely absent."""
    if create:
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
        except OSError as exc:
            return None, f"mkdir failed: {exc.strerror}"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None, ""
    except OSError as exc:
        return None, f"cannot open (symlink or not a directory?): {exc.strerror}"
    st = os.fstat(fd)
    if st.st_uid != os.geteuid():
        os.close(fd)
        return None, "owned by another user"
    if st.st_mode & 0o022:
        os.close(fd)
        return None, "group/world-writable"
    return fd, ""


def prune_stale(dfd: int, keep: str) -> "list[str]":
    """Drop owned regular session files idle > STALE_SECONDS; never follows links."""
    cutoff = time.time() - STALE_SECONDS
    pruned: "list[str]" = []
    try:
        with os.scandir(dfd) as it:
            names = [e.name for e in it]
    except OSError:
        return pruned
    for name in names:
        if name == keep or not SAFE_SID.fullmatch(name):
            continue
        try:
            st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid()
                    or st.st_mtime >= cutoff):
                continue
            again = os.stat(name, dir_fd=dfd, follow_symlinks=False)  # revived meanwhile?
            if again.st_mtime >= cutoff or (again.st_ino, again.st_dev) != (st.st_ino, st.st_dev):
                continue
            os.unlink(name, dir_fd=dfd)
            pruned.append(name)
        except OSError:
            pass
    return pruned


def main() -> int:
    approved = is_approved(sys.argv[1] if len(sys.argv) > 1 else "", keep_alive=False)
    print("approved" if approved else "not-approved")
    return 0 if approved else 1


if __name__ == "__main__":
    sys.exit(main())
