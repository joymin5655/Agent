#!/usr/bin/env python3
"""Audit native Codex turns using configured, side-effect-free policy functions.

Never impersonate a Claude session or feed Codex JSONL to a Claude parser. Policy
sources stay private; only their pure text/event evaluators are reused here.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import stat
import sys
import time
import types
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import adapter  # noqa: E402
from workflow_hook import normalize_payload  # noqa: E402

ALIASES = {
    "exec_command": "Bash", "functions.exec_command": "Bash",
    "shell_command": "Bash", "shell": "Bash",
    "functions.apply_patch": "apply_patch",
    "functions.request_user_input": "AskUserQuestion",
    "request_user_input": "AskUserQuestion",
    "functions.request_user_input_async": "AskUserQuestion",
    "functions.spawn_agent": "Agent", "spawn_agent": "Agent",
    "collaboration.spawn_agent": "Agent",
}


def _load(path: str, name: str) -> types.ModuleType:
    source = Path(path)
    if not source.is_absolute() or not source.is_file():
        raise ValueError("policy source is unavailable")
    spec = importlib.util.spec_from_file_location(name, source)
    if spec is None:
        raise ValueError("policy source cannot be imported")
    module = importlib.util.module_from_spec(spec)
    # Read source directly, without executing a cached bytecode replacement.
    exec(compile(source.read_bytes(), str(source), "exec"), module.__dict__)  # noqa: S102 — explicitly configured trusted local policy source
    return module


def current_turn(entries: list[dict]) -> list[dict]:
    boundary = next((i for i in range(len(entries) - 1, -1, -1)
                     if entries[i].get("role") == "user"), 0)
    return entries[boundary:]


def events_of(entries: list[dict], cwd: str) -> tuple[list[tuple[str, dict]], bool]:
    events = []
    unknown = False
    for entry in entries:
        if entry.get("role") != "tool" or entry.get("kind") != "call":
            continue
        try:
            call = json.loads(entry["text"])
            name = call.get("name", "")
            args = call.get("input", {})
            if name in ("functions.exec", "exec", "js_exec", "functions.js_exec"):
                # Text inside an orchestration tool is not proof a nested tool ran.
                unknown = True
                continue
            payload = normalize_payload({"hook_event_name": "PreToolUse", "tool_name": name,
                "tool_input": args, "cwd": cwd}, {"tool_aliases": ALIASES})
            if payload["tool_name"] == "apply_patch":
                events.extend((e["tool_name"], e["tool_input"]) for e in adapter.translate_native(payload))
            else:
                events.append((payload["tool_name"], payload["tool_input"]))
        except (ValueError, TypeError, KeyError):
            unknown = True
    return events, unknown


def recent_question(entries: list[dict], choice: object) -> bool:
    """Use the source policy's tool-call window; patch files are one native call."""
    window = getattr(choice, "ask_window", lambda: 2)()
    names = getattr(choice, "ASK_TOOLS", ("AskUserQuestion", "ExitPlanMode"))
    after = 0
    for entry in reversed(entries):
        if entry.get("role") != "tool" or entry.get("kind") != "call":
            continue
        try:
            name = json.loads(entry["text"]).get("name", "")
        except (ValueError, TypeError, KeyError, AttributeError):
            after += 1
            continue
        if ALIASES.get(name, name) in names:
            return window is None or after < window
        after += 1
    return False


def analyze(config: dict, payload: dict) -> dict:
    event = payload.get("hook_event_name", payload.get("event"))
    if event != "Stop" or payload.get("stop_hook_active") or payload.get("permission_mode") == "plan":
        return {"checks": [], "messages": [], "blocking": False}
    infra = Path(config["continuity_code"])
    sys.path.insert(0, str(infra))
    try:
        capture = _load(str(infra / "continuity_capture.py"), "_workflow_capture")
        parsed = capture.parse_transcript(payload["transcript_path"], "codex", payload["session_id"])
    finally:
        sys.path.remove(str(infra))
    entries = parsed["entries"]
    turn = current_turn(entries)
    message = payload.get("last_assistant_message")
    if not isinstance(message, str) or not message.strip():
        message = next((e["text"] for e in reversed(turn) if e.get("role") == "assistant"), "")
    modules = {name: _load(path, "_workflow_" + name)
               for name, path in config["audit_modules"].items()}
    choice, completion = modules["choice"], modules["completion"]
    evidence, user_action = modules["evidence"], modules["user_action"]
    events, unknown = events_of(turn, payload.get("cwd", os.getcwd()))
    all_events, historical_unknown = events_of(entries, payload.get("cwd", os.getcwd()))
    asked = recent_question(turn, choice)
    checks, messages, blocking = [], [], False

    def record(name: str, fired: object, mode: str, instruction: str, *, unverified: bool = False) -> None:
        nonlocal blocking
        outcome = "unverified" if unverified else "flag" if fired else "clear"
        checks.append({"policy": name, "outcome": outcome, "mode": mode})
        if unverified:
            return
        if fired and mode == "enforce":
            messages.append(instruction)
            blocking = True
        elif fired and mode == "advisory":
            messages.append(instruction)

    mode = choice.get_mode()
    tail_rule, pending_rule = getattr(choice, "enabled_rules", lambda: (True, True))()
    hit = choice.evaluate_text(message, pending_rule=pending_rule, tail_rule=tail_rule)
    record("choice", hit["fired"] and not asked and mode != "off", mode,
           "A material decision was left in the final response. Ask it with the native question tool before stopping.")
    info = completion.analyze_turn(events)
    cue, _ = completion.find_claim(choice, message)
    record("completion", bool(cue) and info["n_changes"] > 0 and info["verify_kind"] == "none",
           completion.get_mode(), "Verify the changed work and report its result before claiming completion.",
           unverified=unknown)
    path_signal, _ = evidence.code_fact_signal(message)
    reads = any(evidence.evidence_kind(name, args) for name, args in all_events)
    record("evidence", path_signal and not reads, "advisory",
           "Code claims lack an observed source read. Verify the source or label the claim unverified.",
           unverified=path_signal and not reads and historical_unknown)
    action = user_action.evaluate_text(choice, message)
    browser_tools = set(config.get("audit_browser_tools", []))
    tried = any(name.startswith("mcp__aside__") or name in browser_tools or name == "Bash" and
                any(pattern.search(str(args.get("command", ""))) for pattern in
                    (user_action._OPEN_CMD, user_action._ASIDE_CMD))
                for name, args in events)
    record("user-action", action["fired"] and not tried, user_action.get_mode(),
           "Complete tool-accessible preparation before handing work back; identify any actual user-only step.",
           unverified=unknown)
    if historical_unknown:
        checks.append({"policy": "nested-tools", "outcome": "unverified", "mode": "advisory"})
    return {"checks": checks, "messages": messages, "blocking": blocking,
            "turn_key": turn[0].get("key", "empty") if turn else "empty",
            "message_hash": hashlib.sha256(message.encode()).hexdigest()}


def _persist(config: dict, payload: dict, result: dict) -> bool:
    """Content-free, per-turn dedup; never write into the Claude policy state."""
    sid = payload["session_id"]
    if not isinstance(sid, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}", sid):
        raise ValueError("invalid native session identity")
    directory = Path(config["state_dir"]) / "audit"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(sid + ".json", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                     0o600, dir_fd=parent)
    finally:
        os.close(parent)
    with os.fdopen(fd, "r+") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("audit state is not a regular file")
        os.fchmod(stream.fileno(), 0o600)
        end = time.monotonic() + 1
        while True:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    raise TimeoutError("audit state is busy") from None
                time.sleep(0.02)
        try:
            previous = json.load(stream)
        except ValueError:
            previous = {}
        # Shadow checks must never consume a later enforce notification.
        checks_hash = hashlib.sha256(json.dumps(result["checks"], sort_keys=True).encode()).hexdigest()
        key = result.get("turn_key"), result.get("message_hash"), checks_hash
        duplicate = previous.get("key") == list(key)
        stream.seek(0)
        json.dump({"session_id": sid, "key": key, "checks": result["checks"]}, stream)
        stream.truncate()
        return duplicate


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    args = parser.parse_args(argv)
    try:
        config = json.loads(Path(args.config).read_text())
        payload = json.load(sys.stdin)
        result = analyze(config, payload)
        if result["checks"] and not _persist(config, payload, result) and result["messages"]:
            message = "[workflow audit] " + " ".join(result["messages"])
            output = {"decision": "block", "reason": message} if result["blocking"] else {"systemMessage": message}
            print(json.dumps(output))
        return 0
    except (Exception, SystemExit) as exc:
        if isinstance(exc, SystemExit):
            raise
        print(json.dumps({"systemMessage": "[workflow audit] Native audit unavailable ("
                          + type(exc).__name__ + "); no successful audit is claimed."}))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
