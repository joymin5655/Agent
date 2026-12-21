#!/usr/bin/env python3
"""A local, explicit CLI over configured continuity providers.

No configuration, registry, board, or cache is written by a query. Personal
provider paths belong in the user's configuration, never in this repository.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from continuity_store import ContinuityError, ContinuityStore, now_iso

PRUNE_DAYS = 7
PRUNE_INTERVAL_SECONDS = 24 * 60 * 60
PRUNE_MARKER = "prune-last.json"


def load_config(path: str | os.PathLike[str] | None = None) -> dict[str, object]:
    candidate = Path(path or os.environ.get("CONTINUITY_CONFIG", Path.home() / ".config/agent-continuity/config.json"))
    if path is not None and not candidate.is_file():
        raise ValueError("explicit continuity configuration is unavailable")
    config = json.loads(candidate.read_text()) if candidate.is_file() else {}
    if not isinstance(config, dict):
        raise TypeError("continuity configuration must be an object")
    config.setdefault("state_dir", str(Path.home() / ".agent/continuity"))
    config["config_path"] = str(candidate)
    return config


def prune_due(state_dir: str | os.PathLike[str]) -> bool:
    """Whether the daily automatic prune has not started within the interval."""
    try:
        return time.time() - (Path(state_dir) / PRUNE_MARKER).stat().st_mtime >= PRUNE_INTERVAL_SECONDS
    except FileNotFoundError:
        return True


def write_prune_marker(state_dir: str | os.PathLike[str], row: dict[str, object]) -> None:
    """Whole-file marker: its mtime gates the next automatic prune, its body is the last result."""
    folder = Path(state_dir)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(prefix=".prune-", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(row, out, ensure_ascii=False)
        os.replace(name, folder / PRUNE_MARKER)
    finally:
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass


def project_root(cwd: str | os.PathLike[str]) -> str:
    try:
        run = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                             capture_output=True, text=True, timeout=3, check=False)
        if run.returncode == 0 and Path(run.stdout.strip()).name == ".git":
            return str(Path(run.stdout.strip()).parent.resolve())
    except (OSError, subprocess.TimeoutExpired):
        pass
    return str(Path(cwd).resolve())


def external_sessions(config: dict[str, object],
                      errors: list[dict[str, str]] | None = None) -> list[dict[str, object]]:
    """Existing providers are evidence sources, not imported mutation owners."""
    rows, seen = [], set()
    for pattern in config.get("session_globs", []):
        for filename in glob.glob(str(Path(pattern).expanduser())):
            try:
                row = json.loads(Path(filename).read_text())
                if not isinstance(row, dict):
                    raise TypeError("registry entry is not an object")
                native_id = row.get("sessionId") or row.get("session_id") or row.get("sid")
                if not native_id or native_id in seen:
                    continue
                seen.add(native_id)
                pid = row.get("pid", 0)
                # Reuse the backend's conservative process-evidence checker.
                from continuity_store import process_liveness
                live = process_liveness(pid, row.get("procStart"))
                rows.append({"runtime": "claude", "native_id": native_id, "pid": pid,
                             "checkout": row.get("cwd0") or row.get("cwd"),
                             "proc_start": row.get("procStart"), "liveness": live,
                             "source": filename, "source_kind": "legacy_registry",
                             "instance_id": None})
            except (OSError, ValueError, TypeError) as exc:
                if errors is not None:
                    errors.append({"source": filename, "error": type(exc).__name__})
                continue
    return rows


def advisory_feed(config: dict[str, object], project: str | None = None) -> list[dict[str, object]]:
    """Bounded legacy change notices; never a task or lock authority."""
    configured = config.get("coord_feed")
    if not configured:
        return []
    try:
        with Path(configured).expanduser().open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(max(0, size - 65536))
            lines = stream.read().decode("utf-8", "replace").splitlines()
            if size > 65536:
                lines = lines[1:]
    except FileNotFoundError:
        return []
    result = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        path = row.get("path")
        if project and (not isinstance(path, str) or not Path(path).is_relative_to(project)):
            continue
        result.append({**{k: row.get(k) for k in ("ts", "sid8", "profile", "path", "tool")},
                       "source_kind": "legacy_coord_advisory", "authoritative": False})
    return result[-5:]


def view(config: dict[str, object], store: ContinuityStore, project: str | None = None, *,
         cache_write: bool = False) -> dict[str, object]:
    from continuity_tasks import Tasks
    data = store.status()
    owned = {(r["runtime"], r["native_id"]) for r in data["sessions"]
             if r["state"] != "ended" and r["liveness"] != "dead"}
    data["provider_errors"] = []
    data["legacy_sessions"] = [r for r in external_sessions(config, data["provider_errors"])
                               if (r["runtime"], r["native_id"]) not in owned]
    if config.get("handoff_dir"):
        try:
            recent = []
            data["tasks"] = Tasks(config, store).list(
                project=project, cache_write=cache_write, project_activity=recent)
            if recent:
                data["unlinked_project_activity"] = recent
        except (ContinuityError, OSError, ValueError) as exc:
            data["tasks"] = []
            data["provider_errors"].append({"source": "handoff", "error": type(exc).__name__})
    else:
        data["tasks"] = []
        data["provider_errors"].append({"source": "handoff", "error": "unconfigured"})
    data["coverage"] = config.get("coverage", {"native_hooks": "unverified"})
    data["advisory_feed"] = advisory_feed(config, project)
    return data


def live_view(config: dict[str, object], data: dict[str, object],
              project: str | None) -> dict[str, object]:
    """Narrow a status view to the sessions that may still be working, for reading at task start.

    Ended sessions, sessions whose process is gone and, with a project, other projects' sessions
    are hidden; `omitted` counts what was left out. A project is matched as the hook matches it
    (repository root, aliases, or a checkout inside it). A claim stays while it can still refuse
    a claim here: its owner is kept, the store no longer holds its owner, or its owner may still
    run and holds a shared name or a checkout above this project. The default view is unchanged:
    sweepers and movers read it as a full liveness map.
    """
    aliases = config.get("artifact_aliases", {})
    root = Path(project_root(Path(project).expanduser())) if project else None
    scope = aliases.get(str(root), str(root)) if root else None
    # The project's folders: its scope and every alias of it, whichever one was asked for.
    places = ([Path(scope)] + [Path(key) for key, value in aliases.items() if value == scope]
              if root else [])

    def active(row: dict[str, object]) -> bool:
        return row.get("state") != "ended" and row.get("liveness") != "dead"

    def here(row: dict[str, object]) -> bool:
        if root is None:
            return True
        if aliases.get(row.get("project_root"), row.get("project_root")) == scope:
            return True
        # Legacy registry rows carry an unresolved working folder and no project root.
        checkout = row.get("checkout")
        return isinstance(checkout, str) and any(
            Path(checkout).resolve().is_relative_to(place) for place in places)

    sessions = [row for row in data["sessions"] if active(row) and here(row)]
    kept = {row["instance_id"] for row in sessions}
    owners = {row["instance_id"]: row for row in data["sessions"]}
    # A checkout above any of these refuses claims in it, worktrees kept outside included.
    claimable = places + [Path(row["checkout"]) for row in sessions]

    def refuses_here(key: str, claim: dict[str, object]) -> bool:
        owner = owners.get(claim.get("owner_instance_id"))
        if owner is None or owner["instance_id"] in kept:
            return True
        if root is None or not active(owner):
            return False
        if key.startswith("shared:"):
            return True
        held = Path(key[len("checkout:"):])
        return any(place.is_relative_to(held) for place in claimable)

    claims = {key: claim for key, claim in data["claims"].items() if refuses_here(key, claim)}
    legacy = [row for row in data["legacy_sessions"] if active(row) and here(row)]
    overlaps = [row for row in data["overlaps"] if set(row["instances"]) <= kept]
    return {**data, "sessions": sessions, "claims": claims, "legacy_sessions": legacy,
            "overlaps": overlaps,
            "omitted": {"sessions": len(data["sessions"]) - len(sessions),
                        "claims": len(data["claims"]) - len(claims),
                        "legacy_sessions": len(data["legacy_sessions"]) - len(legacy),
                        "overlaps": len(data["overlaps"]) - len(overlaps)},
            "full_view": "the same command without --live"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config")
    parser.add_argument("--json", action="store_true", help="JSON is also the default output")
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("status", "tasks", "search"):
        p = sub.add_parser(command)
        p.add_argument("--project")
        if command == "status":
            p.add_argument("--live", action="store_true",
                           help="only sessions that may still be working (and their claims)")
        if command == "search":
            p.add_argument("query")
    p = sub.add_parser("register")
    p.add_argument("--runtime", choices=("claude", "codex"), required=True)
    p.add_argument("--session", required=True)
    p.add_argument("--cwd")  # resolved only by register: other commands must still run when the working folder is unreadable
    p.add_argument("--project")
    p.add_argument("--pid", type=int)
    p.add_argument("--proc-start")
    p.add_argument("--instance")
    p.add_argument("--parent-id")
    for command in ("checkpoint", "claim", "release", "close", "resolve"):
        p = sub.add_parser(command)
        p.add_argument("--instance", required=True)
        if command in ("claim", "release"):
            p.add_argument("resource", nargs="?")
        if command in ("checkpoint", "resolve"):
            p.add_argument("--task")
            p.add_argument("--evidence", action="append", default=[])
        if command == "resolve":
            p.add_argument("--project")
            p.add_argument("--card")
            p.add_argument("--orphan", action="store_true",
                           help="complete a work item whose owner process has ended (PID gone or reused)")
        if command == "checkpoint":
            p.add_argument("--title")
            p.add_argument("--summary", default="")
            p.add_argument("--next", dest="next_action", default="")
            p.add_argument("--state", default="in_progress",
                           choices=("pending", "in_progress", "blocked", "reviewing", "completed"))
    p = sub.add_parser("handoff")
    p.add_argument("action", choices=("offer", "accept"))
    p.add_argument("--instance", required=True)
    p.add_argument("--task", required=True)
    p.add_argument("--to-runtime", choices=("claude", "codex"))
    p.add_argument("--to-session")
    sub.add_parser("refresh")
    p = sub.add_parser("prune", help="archive stopped instances inactive for --days")
    p.add_argument("--days", type=int, default=PRUNE_DAYS)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--auto", action="store_true", help="record the result as the daily prune marker")
    p = sub.add_parser("capture")
    p.add_argument("--runtime", choices=("claude", "codex"), required=True)
    p.add_argument("--session", required=True)
    p.add_argument("--transcript", required=True)
    p.add_argument("--instance")
    p = sub.add_parser("hook")
    p.add_argument("--runtime", choices=("claude", "codex"), required=True)
    p = sub.add_parser("notice-worker", help=argparse.SUPPRESS)  # notice computation spawned by the hook
    p.add_argument("--lock", required=True)
    p.add_argument("--cwd", required=True)
    p.add_argument("--instance-id", required=True)
    args = parser.parse_args(argv)
    config, payload = {}, {}
    if args.command == "notice-worker":
        from continuity_hook import run_notice_worker
        return run_notice_worker(args.lock, args.cwd, args.instance_id)
    try:
        # Read the event before configuration so a broken ownership provider can
        # still return a native PreToolUse denial rather than an advisory allow.
        if args.command == "hook":
            payload = json.load(sys.stdin)
            if not isinstance(payload, dict):
                raise TypeError("hook payload must be an object")
        config = load_config(args.config)
        store = ContinuityStore(Path(config["state_dir"]))
        if args.command == "hook":
            from continuity_hook import handle
            result = handle(config, args.runtime, payload)
            if result:
                print(json.dumps(result, ensure_ascii=False))
            return 0
        from continuity_tasks import Tasks
        tasks = Tasks(config, store) if args.command in {
            "tasks", "search", "checkpoint", "resolve", "handoff", "refresh"
        } else None
        if args.command == "status":
            result = view(config, store, args.project)
            if args.live:
                result = live_view(config, result, args.project)
        elif args.command == "tasks":
            result = tasks.list(args.project)
        elif args.command == "search":
            result = tasks.search(args.query, args.project)
        elif args.command == "register":
            cwd = args.cwd or os.getcwd()
            result = store.register(args.runtime, args.session, cwd,
                                    project_root=args.project or project_root(cwd), pid=args.pid,
                                    proc_start=args.proc_start, instance_id=args.instance,
                                    parent_id=args.parent_id)
        elif args.command == "checkpoint":
            if args.task or args.title:
                result = tasks.checkpoint(args.instance, args.title, args.task, args.state,
                                          args.summary, args.next_action, args.evidence)
            else:
                result = store.checkpoint(args.instance, summary=args.summary,
                                          next_action=args.next_action, evidence=args.evidence)
        elif args.command == "claim":
            result = store.claim(args.instance, args.resource)
        elif args.command == "release":
            result = store.release(args.instance, args.resource)
        elif args.command == "close":
            result = store.close(args.instance)
        elif args.command == "resolve":
            if not args.task:
                raise ValueError("resolve requires --task")
            result = tasks.resolve(args.instance, args.task, args.evidence, args.project, args.card,
                                   orphan=args.orphan)
        elif args.command == "handoff":
            if args.action == "offer":
                if not args.to_runtime or not args.to_session:
                    raise ValueError("handoff offer requires --to-runtime and --to-session")
                result = tasks.offer(args.instance, args.task, args.to_runtime, args.to_session)
            else:
                result = tasks.accept(args.instance, args.task)
        elif args.command == "refresh":
            result = tasks.refresh()
        elif args.command == "prune":
            # The marker records the last real automatic run; a preview never moves it.
            record = args.auto and not args.dry_run
            try:
                result = Tasks(config, store).prune_instances(args.days, dry_run=args.dry_run)
            except Exception as exc:
                if record:
                    try:  # the original error matters more than a failed marker write
                        write_prune_marker(config["state_dir"], {"finished_at": now_iso(),
                                                                 "error": type(exc).__name__})
                    except OSError:
                        pass
                raise
            if record:
                write_prune_marker(config["state_dir"], {"finished_at": now_iso(), **result})
        elif args.command == "capture":
            from continuity_capture import capture
            if args.instance:
                owner = store.read()["instances"].get(args.instance)
                if not owner or owner["runtime"] != args.runtime or owner["native_id"] != args.session:
                    raise ValueError("capture instance does not match runtime/native session identity")
            result = capture(config, args.runtime, args.session, args.transcript, args.instance)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (ContinuityError, ValueError, OSError, RuntimeError, TypeError, KeyError) as exc:
        if args.command == "hook":
            event = (payload.get("hook_event_name") or payload.get("event")) if isinstance(payload, dict) else None
            if event == "PreToolUse":
                from continuity_hook import _deny
                print(json.dumps(_deny("[continuity] Ownership verification is unavailable; protected edit denied.")))
            else:
                print(json.dumps({"systemMessage": "[continuity] Provider unavailable (" + type(exc).__name__ + "). Shared state is unverified."}))
            return 0
        # Do not echo source lines or full payloads which may contain credentials.
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
