#!/usr/bin/env python3
"""Native Codex identity, capture, checkpoint, and independent-review facade."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path


class WorkflowError(ValueError):
    """A missing or ambiguous native identity must never be guessed."""


def _metadata(path: Path) -> dict:
    with path.open(encoding="utf-8") as stream:
        for _ in range(12):
            line = stream.readline(1024 * 1024)
            if not line:
                break
            record = json.loads(line)
            if record.get("type") == "session_meta":
                data = record.get("payload", {})
                return data if isinstance(data, dict) else {}
    return {}


def session_info(config: dict, session: str | None = None,
                 transcript: str | None = None) -> dict:
    current = {value for key in ("CODEX_THREAD_ID", "CODEX_SESSION_ID")
               if (value := os.environ.get(key))}
    if len(current) > 1:
        raise WorkflowError("native session environment identities conflict")
    if session and current and session not in current:
        raise WorkflowError("explicit session does not match the current native session")
    sid = session or next(iter(current), None)
    if not sid or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}", sid):
        raise WorkflowError("exact native session identity is required")
    home = Path(config.get("codex_home") or os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    candidates = [Path(transcript).expanduser()] if transcript else list((home / "sessions").rglob(f"*{sid}*.jsonl"))
    matches = []
    for path in candidates:
        try:
            meta = _metadata(path)
        except (OSError, ValueError):
            continue
        if meta.get("id") == sid:
            matches.append((path.resolve(), meta))
    if len(matches) != 1:
        raise WorkflowError("native transcript is missing or ambiguous; supply its exact path")
    path, meta = matches[0]
    return {"session_id": sid, "transcript": str(path), "cwd": meta.get("cwd"),
            "runtime": "codex"}


def review_command(config: dict, cwd: str | None = None) -> tuple[list[str], dict]:
    root = Path(config["harness_root"])
    script = root / "core/infra/call-worker.sh"
    if not script.is_file():
        raise WorkflowError("independent review dispatcher is unavailable")
    env = dict(os.environ)
    # The existing worker policy still owns cost approval and backend availability.
    known = {"anthropic", "google", "openai"}
    authors = set(re.split(r"[\s,]+", env.get("AGENT_AUTHOR_VENDOR", "").strip().lower())) - {""}
    if authors - known:
        raise WorkflowError("existing author vendor is unknown; review refused")
    authors.add("openai")
    env["AGENT_AUTHOR_VENDOR"] = ",".join(sorted(authors))
    evidence = root / "core/infra/review-evidence.py"
    if not evidence.is_file():
        raise WorkflowError("author evidence dispatcher is unavailable")
    source = subprocess.run([sys.executable, "-B", str(evidence), "author-vendor"],
                            cwd=cwd or os.getcwd(), env=env, text=True, capture_output=True,
                            timeout=10, check=False)
    recorded = set(re.split(r"[\s,]+", source.stdout.strip().lower())) - {""}
    if source.returncode or not recorded or recorded - known:
        raise WorkflowError("author evidence is unavailable or invalid; review refused")
    env["AGENT_AUTHOR_VENDOR"] = ",".join(sorted(authors | recorded))
    return ["bash", str(script), "cross-review"], env


def _continuity(config: dict, args: list[str], payload: dict | None = None) -> dict | list:
    command = config.get("continuity_cli")
    if not command or not Path(command).is_file():
        raise WorkflowError("continuity launcher is unavailable")
    result = subprocess.run([command, *args], text=True, capture_output=True,
                            input=json.dumps(payload) if payload is not None else None,
                            timeout=60, check=False)
    if result.returncode:
        raise WorkflowError("continuity command failed; inspect its scoped diagnostic")
    return json.loads(result.stdout or "{}")


def _instance(config: dict, info: dict, cwd: str, explicit: str | None) -> str:
    data = _continuity(config, ["status", "--project", cwd])
    matches = [row for row in data.get("sessions", [])
               if row.get("runtime") == "codex" and row.get("native_id") == info["session_id"]
               and row.get("state") == "active" and row.get("liveness") != "dead"
               and Path(row.get("checkout", "")).resolve() == Path(cwd).resolve()
               and (not explicit or row.get("instance_id") == explicit)]
    if len(matches) != 1:
        raise WorkflowError("execution instance is missing or ambiguous; register or supply its exact identity")
    return matches[0]["instance_id"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("session-info", "record", "checkpoint", "finish", "status", "tasks", "review"))
    parser.add_argument("--config", required=True)
    parser.add_argument("--session")
    parser.add_argument("--transcript")
    parser.add_argument("--instance")
    parser.add_argument("--cwd", default=os.getcwd())
    parser.add_argument("--title")
    parser.add_argument("--task")
    parser.add_argument("--summary", default="")
    parser.add_argument("--next", dest="next_action", default="")
    parser.add_argument("--prompt-file")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        config = json.loads(Path(args.config).read_text())
        if args.command == "review":
            cmd, env = review_command(config, cwd=args.cwd)
            if args.dry_run:
                print(json.dumps({"role": "cross-review", "author_vendor": env["AGENT_AUTHOR_VENDOR"],
                                  "cost_approval_preserved": True}))
                return 0
            prompt = Path(args.prompt_file).read_text() if args.prompt_file else sys.stdin.read()
            return subprocess.run(cmd, input=prompt, text=True, env=env, cwd=args.cwd,
                                  check=False).returncode
        if args.command in ("status", "tasks"):
            result = _continuity(config, [args.command, "--project", args.cwd])
        else:
            info = session_info(config, args.session, args.transcript)
            if args.command == "session-info":
                result = info
            elif args.command == "record":
                capture_args = ["capture", "--runtime", "codex", "--session", info["session_id"],
                                "--transcript", info["transcript"]]
                if args.instance:
                    capture_args += ["--instance", _instance(config, info, args.cwd, args.instance)]
                result = _continuity(config, capture_args)
            else:
                iid = _instance(config, info, args.cwd, args.instance)
                command = ["checkpoint", "--instance", iid, "--summary", args.summary,
                           "--next", args.next_action]
                if args.task:
                    command += ["--task", args.task]
                elif args.title:
                    command += ["--title", args.title]
                else:
                    raise WorkflowError("checkpoint requires the existing task or a new task title")
                result = {"checkpoint": _continuity(config, command)}
                if args.command == "finish":
                    result["capture"] = _continuity(config, ["capture", "--runtime", "codex",
                        "--session", info["session_id"], "--transcript", info["transcript"], "--instance", iid])
                    result["closed"] = False
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
        print(json.dumps({"ok": False, "error": str(exc) if isinstance(exc, WorkflowError)
                          else type(exc).__name__}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
