#!/usr/bin/env python3
"""Multi-agent session coordinator — Tier 2 thin Saver/Checkpointer interface.

Backend abstraction over .agent/locks/active-sessions.json + work-feed.jsonl.
Pattern adapted from LangGraph BaseCheckpointSaver. Anthropic Agent Teams
vocabulary (task_state: pending/in_progress/blocked/reviewing/completed). Swarm
Result(...) shape for handoff event payload. Continue-style schema_version on
every event.

Pure stdlib, no external deps. Atomic write via tmp + os.replace + fcntl.flock.

Used by core/infra/agent-session.sh (Tier 2 commands: broadcast, dashboard,
peek, update, tail-feed, subscribe). Backward-compatible with existing JSON
schema (new fields are optional).
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from continuity_store import ContinuityError, ContinuityStore, process_liveness

SCHEMA_VERSION = "1.0.0"
TASK_STATES = ("pending", "in_progress", "blocked", "reviewing", "completed")
EVENT_TYPES = (
    "started", "intent", "decision", "committed",
    "pr_opened", "blocked", "handoff", "done",
)
ROTATE_DAYS = 30


def _canonical_root() -> Path:
    """Resolve git common dir to find the canonical repo root (matches
    agent-session.sh resolve_canonical_root). Worktrees and main share one root."""
    try:
        common_dir = subprocess.check_output(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            stderr=subprocess.DEVNULL, text=True,
        ).strip()
        if Path(common_dir).name == ".git":
            return Path(common_dir).parent.resolve()
    except subprocess.CalledProcessError:
        pass
    return Path.cwd().resolve()


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _omc_tmux_sessions() -> list[str]:
    """Return tmux session names with the OMC team prefix (`omc-team-*`).

    Visibility-only — surfaces oh-my-claudecode tmux workers (third-party tool)
    in the dashboard. Silent fallback to [] when tmux missing or no server running.
    """
    try:
        out = subprocess.run(
            ["tmux", "ls", "-F", "#{session_name}"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, timeout=2, check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return []
    if out.returncode != 0:
        return []
    return [
        name for name in (out.stdout or "").splitlines()
        if name.startswith("omc-team-")
    ]


class SessionStore:
    """JSON + jsonl backend. Future SQLite/Postgres = swap this class only."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = root or _canonical_root()
        self.lock_dir = self.root / ".agent" / "locks"
        self.lock_file = self.lock_dir / "active-sessions.json"
        self.feed_file = self.lock_dir / "work-feed.jsonl"
        self.archive_dir = self.lock_dir / "archive"
        # Keep the old path as a compatibility attribute, but never create or
        # remove it: older processes may still hold the former mkdir mutex.
        self.mutex_dir = self.lock_dir / ".mutex.d"
        self.transaction_lock = self.lock_dir / ".state.lock"

    # ---------- atomic JSON read/write ----------

    def _read(self) -> dict[str, Any]:
        if not self.lock_file.exists():
            return {"sessions": [], "shared_resource_locks": {}}
        try:
            data = json.loads(self.lock_file.read_text())
        except json.JSONDecodeError as exc:
            raise ValueError("invalid legacy session state; refusing to discard ownership") from exc
        if (not isinstance(data, dict) or not isinstance(data.get("sessions"), list)
                or not isinstance(data.get("shared_resource_locks"), dict)):
            raise TypeError("invalid legacy session state collections")
        return data

    def _write(self, data: dict[str, Any]) -> None:
        fd, tmp = tempfile.mkstemp(prefix=".active-sessions-", dir=self.lock_dir)
        try:
            with os.fdopen(fd, "w") as f:
                os.fchmod(f.fileno(), 0o600)
                json.dump(data, f, indent=2)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.lock_file)
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass

    def _make_lock_dir(self) -> None:
        self.lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            # The hooks write here in every checkout they run in, and the entries hold local paths and
            # session ids, so the folder ignores itself. "x" also refuses a planted link.
            with (self.lock_dir / ".gitignore").open("x") as f:
                f.write("*\n")
        except FileExistsError:
            pass

    @contextmanager
    def transaction(self) -> Iterator[dict[str, Any]]:
        """Both the shell facade and Python API use this stable lock inode."""
        self._make_lock_dir()
        fd = os.open(
            self.transaction_lock,
            os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
            0o600,
        )
        with os.fdopen(fd, "r+") as lock:
            if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
                raise ValueError("legacy transaction lock is not a regular file")
            os.fchmod(lock.fileno(), 0o600)
            timeout = float(os.environ.get("AGENT_SESSION_MUTEX_TIMEOUT", "10"))
            deadline = time.monotonic() + max(0, timeout)
            while True:
                try:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("legacy session transaction lock timed out") from None
                    time.sleep(0.02)
            data = self._read()
            yield data
            self._write(data)

    def ensure(self) -> None:
        with self.transaction():
            pass

    def jq_update(self, args: list[str]) -> None:
        """Apply the existing shell filter inside the same transaction as Python."""
        with self.transaction() as data:
            result = subprocess.run(
                ["jq", *args], input=json.dumps(data), capture_output=True,
                text=True, check=False,
            )
            if result.returncode != 0:
                raise ValueError("legacy session JSON transformation failed")
            updated = json.loads(result.stdout)
            if not isinstance(updated, dict):
                raise TypeError("legacy session transformation must return one object")
            data.clear()
            data.update(updated)

    # ---------- session entry API ----------

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        for s in self._read().get("sessions", []):
            if s.get("session_id") == session_id:
                return s
        return None

    def list_active(self) -> list[dict[str, Any]]:
        """Preserve live or unverifiable owners even if their checkout is absent."""
        sessions = []
        for session in self._read().get("sessions", []):
            liveness = process_liveness(session.get("pid"), session.get("proc_start") or session.get("procStart"))
            if liveness != "dead":
                sessions.append({**session, "liveness": liveness})
        return sessions

    def gc(self) -> int:
        """Drop only owners whose process is demonstrably gone or reused."""
        with self.transaction() as data:
            before = data.get("sessions", [])
            # Freshness and an absent checkout do not prove process termination.
            kept = [s for s in before if process_liveness(
                s.get("pid"), s.get("proc_start") or s.get("procStart"),
            ) != "dead"]
            removed_ids = {s.get("session_id") for s in before if s not in kept}
            data["sessions"] = kept
            data["shared_resource_locks"] = {
                key: claim for key, claim in data.get("shared_resource_locks", {}).items()
                if (claim.get("owner") or claim.get("session_id")) not in removed_ids
            }
            return len(before) - len(kept)

    def update_session(self, session_id: str, patch: dict[str, Any]) -> bool:
        """Patch one session entry. Optional Tier 2 fields:
          task_state (pending/in_progress/blocked/reviewing/completed)
          current_intent (str), last_summary (str), last_updated_at (iso)
        Returns True if matched and updated."""
        if "task_state" in patch and patch["task_state"] not in TASK_STATES:
            raise ValueError(f"invalid task_state: {patch['task_state']!r}")
        with self.transaction() as data:
            for s in data.get("sessions", []):
                if s.get("session_id") == session_id:
                    s.update(patch)
                    s["last_updated_at"] = _now_iso()
                    return True
            return False

    # ---------- resource mutex API ----------

    def _bridge(self) -> ContinuityStore | None:
        configured = os.environ.get("CONTINUITY_CONFIG")
        config_file = Path(configured).expanduser() if configured else Path.home() / ".config/agent-continuity/config.json"
        if not config_file.exists():
            if configured:
                raise ValueError("explicit continuity configuration is missing")
            return None
        config = json.loads(config_file.read_text())
        managed = [Path(p).expanduser().resolve() for p in config.get("managed_roots", [])]
        root = self.root.resolve()
        if not any(root == boundary or boundary in root.parents for boundary in managed):
            return None
        if not config.get("state_dir"):
            raise ValueError("managed continuity configuration lacks state_dir")
        return ContinuityStore(config["state_dir"])

    def _bridge_instance(
        self, bridge: ContinuityStore, state: dict[str, Any], owner: str,
        *, create: bool, runtime: str | None = None, explicit: bool = True,
        pid: int | None = None, proc_start: str | None = None,
    ) -> dict[str, Any] | None:
        runtime = runtime or os.environ.get("AGENT") or "legacy"
        runtime = {"claude-code": "claude"}.get(runtime, runtime)
        supplied = os.environ.get("CONTINUITY_INSTANCE_ID") if explicit else None
        if supplied:
            instance = bridge.require_instance(state, supplied)
            if (instance["native_id"] != owner or instance["runtime"] != runtime
                    or instance["project_root"] != str(self.root.resolve())):
                raise ContinuityError("legacy actor does not match the supplied continuity instance")
            return instance
        matches = [s for s in state["instances"].values()
                   if s.get("native_id") == owner and s.get("runtime") == runtime
                   and s.get("project_root") == str(self.root.resolve())
                   and s.get("state") == "active"]
        if len(matches) > 1:
            raise ContinuityError("ambiguous legacy actor; supply CONTINUITY_INSTANCE_ID")
        if matches:
            return bridge.require_instance(state, matches[0]["instance_id"])
        if not create:
            return None
        return bridge.register_in_transaction(state, runtime, owner, self.root, project_root=self.root,
                                              pid=pid, proc_start=proc_start)

    def _legacy_import_key(self, resource: str) -> str:
        return hashlib.sha256(json.dumps([str(self.root.resolve()), resource]).encode()).hexdigest()

    @staticmethod
    def _legacy_fingerprint(claim: dict[str, Any]) -> str:
        return hashlib.sha256(json.dumps(claim, sort_keys=True).encode()).hexdigest()

    def _import_resources(self, bridge: ContinuityStore, state: dict[str, Any]) -> None:
        legacy = self._read()
        imports = state.setdefault("legacy_imports", {})
        sessions = {s.get("session_id"): s for s in legacy.get("sessions", [])}
        for resource, claim in legacy.get("shared_resource_locks", {}).items():
            marker = self._legacy_import_key(resource)
            fingerprint = self._legacy_fingerprint(claim)
            if imports.get(marker, {}).get("fingerprint") == fingerprint:
                continue
            owner = claim.get("owner") or claim.get("session_id")
            if not owner:
                raise ContinuityError("legacy resource has no verifiable owner")
            recorded = sessions.get(owner, {})
            runtime = recorded.get("agent") or "legacy"
            pid = recorded.get("pid")
            pid = pid if type(pid) is int and pid > 0 else None
            start = recorded.get("proc_start") or recorded.get("procStart")
            start = start if isinstance(start, str) and start.strip() else None
            instance = self._bridge_instance(bridge, state, owner, create=True,
                                             runtime=runtime, explicit=False, pid=pid, proc_start=start)
            if process_liveness(instance.get("pid"), instance.get("proc_start")) == "dead":
                # The legacy bytes stay intact, but a proved-ended owner cannot
                # freeze the canonical resource or be resurrected by a reread.
                imports[marker] = {"fingerprint": fingerprint, "owner": owner}
                continue
            canonical = bridge.claim_in_transaction(state, instance["instance_id"], resource)
            if claim.get("claimed_at"):
                state["claims"][canonical["resource"]]["claimed_at"] = claim["claimed_at"]
            imports[marker] = {"fingerprint": fingerprint, "owner": owner}

    def _resource_view(self, name: str, legacy: dict[str, Any] | None,
                       state: dict[str, Any]) -> dict[str, Any] | None:
        marker = state.get("legacy_imports", {}).get(self._legacy_import_key(name))
        if legacy and marker and marker.get("fingerprint") == self._legacy_fingerprint(legacy):
            legacy = None
        key = name if name.startswith(("shared:", "checkout:")) else "shared:" + name
        canonical = state["claims"].get(key)
        if not canonical:
            return legacy
        instance = state["instances"].get(canonical.get("owner_instance_id"), {})
        native = instance.get("native_id") or "unverified-owner-instance"
        old_owner = (legacy.get("owner") or legacy.get("session_id")) if legacy else None
        if old_owner and old_owner != native:
            return {"owner": "unverified-conflicting-owners", "session_id": "unverified-conflicting-owners",
                    "conflict": True, "claimed_at": canonical.get("claimed_at"),
                    "canonical_owner": native, "legacy_owner": old_owner}
        return {**canonical, "owner": native, "session_id": native,
                "agent": instance.get("runtime", "unknown"), "source": "continuity"}

    def get_resource(self, name: str) -> dict[str, Any] | None:
        """Read the shared authority without importing, refreshing, or writing."""
        legacy = self._read().get("shared_resource_locks", {}).get(name)
        bridge = self._bridge()
        return legacy if bridge is None else self._resource_view(name, legacy, bridge.read())

    def snapshot(self) -> dict[str, Any]:
        """Expose canonical and unimported legacy claims without mutating either."""
        legacy = self._read()
        bridge = self._bridge()
        if bridge is None:
            return legacy
        state = bridge.read()
        old_locks = legacy.get("shared_resource_locks", {})
        names = set(old_locks) | {key[len("shared:"):] for key in state["claims"] if key.startswith("shared:")}
        locks = {}
        for name in sorted(names):
            view = self._resource_view(name, old_locks.get(name), state)
            if view is not None:
                locks[name] = view
        return {**legacy, "shared_resource_locks": locks}

    def claim_resource(self, name: str, owner: str) -> bool:
        if not name or not owner:
            raise ValueError("resource name and owner are required")
        bridge = self._bridge()
        if bridge is not None:
            try:
                with bridge.transaction() as state:
                    self._import_resources(bridge, state)
                    instance = self._bridge_instance(bridge, state, owner, create=True)
                    bridge.claim_in_transaction(state, instance["instance_id"], name)
                return True
            except ContinuityError:
                return False
        with self.transaction() as data:
            locks = data.setdefault("shared_resource_locks", {})
            existing = locks.get(name)
            held_by = (existing.get("owner") or existing.get("session_id")) if existing else None
            if existing and held_by != owner:
                return False
            locks[name] = {"owner": owner, "session_id": owner, "claimed_at": _now_iso()}
            return True

    def release_resource(self, name: str, owner: str) -> bool:
        if not name or not owner:
            raise ValueError("resource name and expected owner are required")
        bridge = self._bridge()
        if bridge is not None:
            try:
                with bridge.transaction() as state:
                    self._import_resources(bridge, state)
                    instance = self._bridge_instance(bridge, state, owner, create=False)
                    if instance is None:
                        return False
                    key = bridge.resource_key(instance, name)
                    claim = state["claims"].get(key)
                    if not claim or claim.get("owner_instance_id") != instance["instance_id"]:
                        return False
                    del state["claims"][key]
                return True
            except ContinuityError:
                return False
        with self.transaction() as data:
            existing = data.get("shared_resource_locks", {}).get(name)
            if not existing or (existing.get("owner") or existing.get("session_id")) != owner:
                return False
            del data["shared_resource_locks"][name]
            return True

    # ---------- work feed (append-only jsonl) ----------

    def append_event(self, event: dict[str, Any]) -> None:
        """Append a typed event to work-feed.jsonl. Required: event, session_id.
        Always stamped with schema_version + ts (server-side)."""
        if event.get("event") not in EVENT_TYPES:
            raise ValueError(f"unknown event type: {event.get('event')!r} (expected {EVENT_TYPES})")
        if not event.get("session_id"):
            raise ValueError("session_id is required")
        self._make_lock_dir()
        self.archive_feed_if_due()
        record = {"schema_version": SCHEMA_VERSION, "ts": _now_iso(), **event}
        with self.feed_file.open("a") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    def tail_feed(self, n: int = 20, session_id: str | None = None) -> list[dict[str, Any]]:
        if not self.feed_file.exists():
            return []
        rows: list[dict[str, Any]] = []
        with self.feed_file.open() as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if session_id and row.get("session_id") != session_id:
                    continue
                rows.append(row)
        return rows[-n:]

    def archive_feed_if_due(self) -> bool:
        """Rotate work-feed.jsonl if mtime is at least ROTATE_DAYS old."""
        if not self.feed_file.exists():
            return False
        age_seconds = time.time() - self.feed_file.stat().st_mtime
        if age_seconds < ROTATE_DAYS * 86400:
            return False
        archive_name = f"work-feed-{datetime.now(timezone.utc).strftime('%Y-%m')}.jsonl"
        self.archive_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        archive_path = self.archive_dir / archive_name
        if archive_path.exists():
            with self.feed_file.open() as src, archive_path.open("a") as dst:
                fcntl.flock(dst.fileno(), fcntl.LOCK_EX)
                dst.write(src.read())
            self.feed_file.unlink()
        else:
            self.feed_file.rename(archive_path)
        return True

    # ---------- composite views ----------

    def peek(self, session_id: str, n: int = 20) -> dict[str, Any]:
        return {
            "session": self.get_session(session_id),
            "events": self.tail_feed(n=n, session_id=session_id),
        }

    def dashboard(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "now": _now_iso(),
            "sessions": self.list_active(),
            "shared_resource_locks": self.snapshot().get("shared_resource_locks", {}),
            "recent_events": self.tail_feed(n=20),
            "omc_tmux_sessions": _omc_tmux_sessions(),
        }

    def dashboard_summary(self) -> str:
        """5-line text summary (token-slim default for SessionStart)."""
        sessions = self.list_active()
        locks = self.snapshot().get("shared_resource_locks", {})
        recent_all = self.tail_feed(n=20)

        cutoff_ts = time.time() - 86400
        last_24h: list[dict[str, Any]] = []
        for ev in recent_all:
            ts_str = ev.get("ts", "")
            try:
                ts_epoch = datetime.strptime(
                    ts_str, "%Y-%m-%dT%H:%M:%SZ"
                ).replace(tzinfo=timezone.utc).timestamp()
            except (ValueError, TypeError):
                continue
            if ts_epoch >= cutoff_ts:
                last_24h.append(ev)

        sids = [s.get("session_id", "?") for s in sessions]
        sids_show = ", ".join(sids[:3])
        if len(sids) > 3:
            sids_show += f", +{len(sids) - 3} more"
        l1 = f"sessions: {len(sessions)} active ({sids_show or 'none'})"

        lock_names = list(locks.keys())
        lock_show = ", ".join(lock_names[:3])
        if len(lock_names) > 3:
            lock_show += f", +{len(lock_names) - 3} more"
        l2 = f"locks: {len(locks)} shared resources held ({lock_show or 'none'})"

        if last_24h:
            last_ev = last_24h[-1]
            l3 = (
                f"recent: {len(last_24h)} events in last 24h "
                f"(last: {last_ev.get('event', '?')} @ {last_ev.get('ts', '?')})"
            )
        else:
            l3 = "recent: 0 events in last 24h"

        last3 = [ev.get("event", "?") for ev in recent_all[-3:]]
        l4 = f"events: {' -> '.join(last3) if last3 else 'none'} (last 3)"

        oldest_ts: float | None = None
        for s in sessions:
            started = s.get("started_at", "")
            try:
                t = datetime.strptime(
                    started, "%Y-%m-%dT%H:%M:%SZ"
                ).replace(tzinfo=timezone.utc).timestamp()
            except (ValueError, TypeError):
                continue
            if oldest_ts is None or t < oldest_ts:
                oldest_ts = t
        if oldest_ts is not None:
            age_seconds = max(0, int(time.time() - oldest_ts))
            hours, rem = divmod(age_seconds, 3600)
            minutes, _ = divmod(rem, 60)
            if hours >= 24:
                days, hours = divmod(hours, 24)
                age_str = f"{days}d{hours}h"
            elif hours > 0:
                age_str = f"{hours}h{minutes}m"
            else:
                age_str = f"{minutes}m"
            l5 = f"uptime: oldest active session {age_str}"
        else:
            l5 = "uptime: no active sessions"

        lines = [l1, l2, l3, l4, l5]

        omc = _omc_tmux_sessions()
        if omc:
            shown = ", ".join(omc[:3])
            if len(omc) > 3:
                shown += f", +{len(omc) - 3} more"
            lines.append(f"omc-tmux: {len(omc)} workers ({shown})")

        return "\n".join(lines)


def make_handoff_event(
    *, from_session: str, to_session: str, intent: str,
    context_files: list[str] | None = None, rationale: str = "",
) -> dict[str, Any]:
    """Construct a handoff event payload (Swarm Result(...) shape)."""
    return {
        "event": "handoff",
        "session_id": from_session,
        "to": to_session,
        "intent": intent,
        "context_files": context_files or [],
        "rationale": rationale,
    }


def _print_json(obj: Any) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False))


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Tier 2 session store CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("ensure")
    sub.add_parser("snapshot")
    p_json = sub.add_parser("update-json")
    p_json.add_argument("jq_args", nargs=argparse.REMAINDER)
    for name in ("claim", "release"):
        p_resource = sub.add_parser(name)
        p_resource.add_argument("resource")
        p_resource.add_argument("--owner", required=True)
    p_owner = sub.add_parser("resource-owner")
    p_owner.add_argument("resource")

    p_dashboard = sub.add_parser("dashboard")
    p_dashboard.add_argument(
        "--format", choices=("summary", "json"), default="json",
        help="json (default, full payload) | summary (5-line text)",
    )
    sub.add_parser("gc")
    p_peek = sub.add_parser("peek")
    p_peek.add_argument("session_id")
    p_peek.add_argument("--n", type=int, default=20)
    p_tail = sub.add_parser("tail-feed")
    p_tail.add_argument("--n", type=int, default=20)
    p_tail.add_argument("--session-id", default=None)
    p_update = sub.add_parser("update")
    p_update.add_argument("session_id")
    p_update.add_argument("--task-state", default=None)
    p_update.add_argument("--current-intent", default=None)
    p_update.add_argument("--last-summary", default=None)
    p_broadcast = sub.add_parser("broadcast")
    p_broadcast.add_argument("event", choices=EVENT_TYPES)
    p_broadcast.add_argument("message")
    p_broadcast.add_argument("--session-id", required=True)
    p_broadcast.add_argument("--to", default=None)
    p_broadcast.add_argument("--files", default=None, help="comma-separated paths")
    p_broadcast.add_argument("--rationale", default="")
    sub.add_parser("rotate-if-due")

    args = parser.parse_args(argv)
    store = SessionStore()

    if args.cmd == "snapshot":
        _print_json(store.snapshot())
        return 0

    if args.cmd == "ensure":
        store.ensure()
        return 0
    if args.cmd == "update-json":
        jq_args = args.jq_args[1:] if args.jq_args[:1] == ["--"] else args.jq_args
        store.jq_update(jq_args)
        return 0
    if args.cmd == "claim":
        ok = store.claim_resource(args.resource, args.owner)
        if not ok:
            print("resource is owned by another session", file=sys.stderr)
        return 0 if ok else 1
    if args.cmd == "resource-owner":
        _print_json(store.get_resource(args.resource))
        return 0
    if args.cmd == "release":
        ok = store.release_resource(args.resource, args.owner)
        if not ok:
            print("resource is not held by the expected owner", file=sys.stderr)
        return 0 if ok else 1

    if args.cmd == "dashboard":
        if args.format == "json":
            _print_json(store.dashboard())
        else:
            print(store.dashboard_summary())
        return 0
    if args.cmd == "gc":
        removed = store.gc()
        print(f"gc: removed {removed} session(s) with verified ended processes")
        return 0
    if args.cmd == "peek":
        _print_json(store.peek(args.session_id, n=args.n))
        return 0
    if args.cmd == "tail-feed":
        _print_json(store.tail_feed(n=args.n, session_id=args.session_id))
        return 0
    if args.cmd == "update":
        patch: dict[str, Any] = {}
        if args.task_state:
            patch["task_state"] = args.task_state
        if args.current_intent:
            patch["current_intent"] = args.current_intent
        if args.last_summary:
            patch["last_summary"] = args.last_summary
        if not patch:
            print("update: nothing to patch (provide --task-state / --current-intent / --last-summary)", file=sys.stderr)
            return 2
        ok = store.update_session(args.session_id, patch)
        print("ok" if ok else "session not found", file=sys.stderr if not ok else sys.stdout)
        return 0 if ok else 1
    if args.cmd == "broadcast":
        if args.event == "handoff":
            if not args.to:
                print("handoff event requires --to <session_id>", file=sys.stderr)
                return 2
            event = make_handoff_event(
                from_session=args.session_id, to_session=args.to,
                intent=args.message,
                context_files=args.files.split(",") if args.files else None,
                rationale=args.rationale,
            )
        else:
            event = {"event": args.event, "session_id": args.session_id, "message": args.message}
            if args.to:
                event["to"] = args.to
            if args.files:
                event["files"] = args.files.split(",")
        store.append_event(event)
        return 0
    if args.cmd == "rotate-if-due":
        rotated = store.archive_feed_if_due()
        print("rotated" if rotated else "not-due")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
