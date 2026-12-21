#!/usr/bin/env python3
"""Run private interpreter/script policies through Codex's native hook protocol.

The private config owns script paths and exact tool aliases. No personal scripts or
machine paths belong in this module. Shell-based file reads are never labeled Read.
Public helpers: load_config(path), normalize_payload(payload, config), and
run_policy(policy, payload, config). The last helper also writes a content-free
coverage record. CLI stdout contains only the native hook response.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import re
import signal
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

MAX_OUTPUT = 64 * 1024
MAX_TOTAL_SECONDS = 25.0
MAX_POLICY_SECONDS = 120.0
EVENT_NAMES = (
    "PreToolUse", "PostToolUse", "PermissionRequest", "SessionStart", "SessionEnd",
    "UserPromptSubmit", "Stop", "SubagentStart", "SubagentStop", "PreCompact",
    "PostCompact", "Interrupt", "PreModelRequest", "PostModelRequest",
)
EVENT_LOOKUP = {re.sub(r"[^a-z]", "", name.lower()): name for name in EVENT_NAMES}
_spec = importlib.util.spec_from_file_location("_workflow_codex_adapter", Path(__file__).with_name("adapter.py"))
assert _spec and _spec.loader
_adapter = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_adapter)


class ConfigError(ValueError):
    """An invalid private policy configuration; never echo its raw values."""


def load_config(path: str | Path) -> dict:
    """Load and validate private config v1 without running or writing anything."""
    with open(path, encoding="utf-8") as stream:
        config = json.load(stream)
    if not isinstance(config, dict) or type(config.get("version")) is not int or config["version"] != 1:
        raise ConfigError("unsupported config")
    if not isinstance(config.get("state_dir"), str) or not os.path.isabs(config["state_dir"]):
        raise ConfigError("state_dir must be absolute")
    total = config.get("total_timeout_seconds", MAX_TOTAL_SECONDS)
    if isinstance(total, bool) or not isinstance(total, (int, float)) or not math.isfinite(total) or not 0 < total <= MAX_POLICY_SECONDS:
        raise ConfigError("invalid total timeout")
    aliases = config.get("tool_aliases", {})
    if not isinstance(aliases, dict) or any(
        not isinstance(k, str) or not isinstance(v, str) or not k or not v
        for k, v in aliases.items()
    ):
        raise ConfigError("invalid tool aliases")
    policies = config.get("policies")
    if not isinstance(policies, list):
        raise ConfigError("policies must be a list")
    seen = set()
    for policy in policies:
        if not isinstance(policy, dict):
            raise ConfigError("invalid policy")
        name = policy.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", name) or name in seen:
            raise ConfigError("invalid or duplicate policy name")
        seen.add(name)
        events = policy.get("events")
        if not isinstance(events, list) or not events or any(e not in EVENT_NAMES for e in events):
            raise ConfigError("invalid policy events")
        matcher = policy.get("matcher", ".*")
        if not isinstance(matcher, str):
            raise ConfigError("invalid matcher")
        re.compile(matcher)
        command = policy.get("command")
        if not isinstance(command, list) or not command or any(
            not isinstance(arg, str) or "\0" in arg for arg in command
        ) or not os.path.isabs(command[0]):
            raise ConfigError("command must be explicit argv with an absolute executable")
        timeout = policy.get("timeout_seconds", 8)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or not 0 < timeout <= MAX_POLICY_SECONDS:
            raise ConfigError("invalid timeout")
        env = policy.get("env", {})
        if not isinstance(env, dict) or any(
            not isinstance(k, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k)
            or not isinstance(v, str) or "\0" in v for k, v in env.items()
        ):
            raise ConfigError("invalid environment")
    return config


def normalize_payload(payload: dict, config: dict) -> dict:
    """Normalize an exact native alias; keep response and lifecycle fields intact.

    This deliberately does not inspect arbitrary code in functions.exec or infer
    Read/Write operations from shell text. Those paths require separate coverage.
    """
    if not isinstance(payload, dict):
        raise TypeError("hook payload must be an object")
    result = dict(payload)
    event = payload.get("hook_event_name", payload.get("event", ""))
    if not isinstance(event, str):
        raise TypeError("invalid event")
    event = EVENT_LOOKUP.get(re.sub(r"[^a-z]", "", event.lower()), "Unknown")
    if event == "Unknown":
        raise ValueError("unrecognized event")
    result.update(hook_event_name=event, event=event, ai="codex")
    native_tool = payload.get("native_tool_name", payload.get("tool_name", ""))
    if not isinstance(native_tool, str):
        raise TypeError("invalid tool name")
    tool = config.get("tool_aliases", {}).get(native_tool, native_tool)
    result.update(tool_name=tool, native_tool_name=payload.get("native_tool_name", native_tool))
    tool_input = payload.get("tool_input", payload.get("arguments", {}))
    if isinstance(tool_input, str):
        if tool == "apply_patch":
            tool_input = {"command": tool_input}
        else:
            tool_input = json.loads(tool_input)
    if not isinstance(tool_input, dict):
        raise TypeError("invalid tool input")
    tool_input = dict(tool_input)
    if tool == "Bash" and "command" not in tool_input and isinstance(tool_input.get("cmd"), str):
        tool_input["command"] = tool_input["cmd"]
    if tool == "apply_patch" and "command" not in tool_input:
        for key in ("patch", "input"):
            if isinstance(tool_input.get(key), str):
                tool_input["command"] = tool_input[key]
                break
    if tool in ("Bash", "apply_patch") and not isinstance(tool_input.get("command"), str):
        raise ValueError("missing native command")
    result["tool_input"] = tool_input
    if "tool_response" not in result:
        for key in ("tool_output", "tool_result", "response", "result"):
            if key in payload:
                result["tool_response"] = payload[key]
                break
    return result


def _coverage(config: dict, payload: dict, policy: str, outcome: str) -> None:
    """Append content-free, exact-session coverage, refusing symlink sink files."""
    tool = payload.get("native_tool_name", payload.get("tool_name", ""))
    if not isinstance(tool, str) or not re.fullmatch(r"[A-Za-z0-9_.:/-]{0,256}", tool):
        tool = "invalid"
    def native_id(value: object) -> str | None:
        return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}", value) else None

    record = {"event": payload.get("hook_event_name", "Unknown"), "tool": tool,
              "policy": policy, "outcome": outcome,
              "session_id": native_id(payload.get("session_id")),
              "observed_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")}
    turn_id = native_id(payload.get("turn_id"))
    if turn_id is not None:
        record["turn_id"] = turn_id
    state = Path(config["state_dir"])
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = os.open(state, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open("coverage.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                     0o600, dir_fd=directory)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("coverage sink is not a regular file")
            os.fchmod(fd, 0o600)
            os.write(fd, (json.dumps(record, ensure_ascii=True) + "\n").encode("utf-8"))
        finally:
            os.close(fd)
    finally:
        os.close(directory)


def _deny(reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                   "permissionDecision": "deny", "permissionDecisionReason": reason}}


def _execute(policy: dict, event: dict, timeout: float) -> tuple[int, str]:
    env = dict(os.environ)
    env.update(policy.get("env", {}))
    env.update(AGENT="codex", AGENT_SESSION_ID=str(event.get("session_id") or ""),
               AGENT_FRAMEWORK_ROOT=str(Path(__file__).resolve().parents[2]))
    cwd = event.get("cwd")
    proc = subprocess.Popen(policy["command"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                            cwd=cwd if isinstance(cwd, str) and os.path.isdir(cwd) else None,
                            env=env, start_new_session=True)
    try:
        stdout, _ = proc.communicate(json.dumps(event), timeout=timeout)
    except subprocess.TimeoutExpired:
        # Kill only the process group this call created, including a guard's children.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.communicate()
        return 124, ""
    return proc.returncode, stdout


def run_policy(policy: dict, payload: dict, config: dict, *, deadline: float | None = None) -> dict | None:
    """Run one configured policy; PreToolUse fails closed, observations do not block."""
    payload = normalize_payload(payload, config)
    event = payload["hook_event_name"]
    name = policy["name"]
    if event not in policy["events"] or not re.search(policy.get("matcher", ".*"), payload["tool_name"]):
        _coverage(config, payload, name, "skipped")
        return None
    is_pre = event == "PreToolUse"
    end = time.monotonic() + policy.get("timeout_seconds", 8)
    if deadline is not None:
        end = min(end, deadline)
    contexts = []
    denied = None
    outcome = "allow"
    try:
        events = _adapter.translate_native(payload)
        if is_pre and not events:
            raise ValueError("uncheckable patch")
        for item in events:
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("policy budget exhausted")
            rc, stdout = _execute(policy, item, remaining)
            if rc or len(stdout) > MAX_OUTPUT:
                raise ValueError("policy execution failed")
            # Unlike the legacy last-line parser, extra debug stdout is not accepted.
            output = json.loads(stdout) if stdout.strip() else {}
            if not isinstance(output, dict):
                raise TypeError("invalid policy output")
            if is_pre and output and "hookSpecificOutput" not in output:
                raise ValueError("unsupported policy response")
            specific = output.get("hookSpecificOutput") or {}
            if not isinstance(specific, dict):
                raise TypeError("invalid policy response")
            decision = specific.get("permissionDecision")
            if is_pre:
                if decision not in (None, "allow", "deny", "ask"):
                    raise ValueError("unsupported decision")
                if decision in ("deny", "ask"):
                    reason = specific.get("permissionDecisionReason")
                    reason = reason if isinstance(reason, str) else "Policy denied the action."
                    if decision == "ask":
                        reason = "This action needs explicit user approval; Codex hooks cannot approve it. " + reason
                    denied = denied or reason
            context = specific.get("additionalContext")
            if isinstance(context, str) and context:
                contexts.append(context)
        if denied is not None:
            outcome = "deny"
            result = _deny(denied)
        elif contexts:
            outcome = "advisory"
            result = {"hookSpecificOutput": {"hookEventName": event,
                                             "additionalContext": "\n".join(contexts)}}
        else:
            result = None
    except Exception:  # noqa: BLE001 — every guard failure must remain fail-closed
        # Never echo guard stderr, invalid stdout, command arguments, or payloads.
        outcome = "error"
        result = _deny(f"Workflow policy {name} could not complete; blocked fail-closed.") if is_pre else None
    _coverage(config, payload, name, outcome)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--policy")
    args = parser.parse_args(argv)
    raw = sys.stdin.read()
    payload = {}
    result = None
    try:
        payload = json.loads(raw)
        config = load_config(args.config)
        payload = normalize_payload(payload, config)
        policies = config["policies"]
        if args.policy:
            policies = [p for p in policies if p["name"] == args.policy]
            if not policies:
                raise ConfigError("unknown policy")
        # One native handler per policy preserves that policy's source budget.
        # Its host hook timeout must include extra time to serialize a denial.
        budget = policies[0].get("timeout_seconds", 8) if args.policy else config.get("total_timeout_seconds", MAX_TOTAL_SECONDS)
        end = time.monotonic() + budget
        contexts = []
        for policy in policies:
            output = run_policy(policy, payload, config, deadline=end)
            if output and output["hookSpecificOutput"].get("permissionDecision") == "deny":
                result = output
                break
            if output:
                contexts.append(output["hookSpecificOutput"]["additionalContext"])
        if result is None and contexts:
            result = {"hookSpecificOutput": {"hookEventName": payload["hook_event_name"],
                                             "additionalContext": "\n".join(contexts)}}
    except Exception:  # noqa: BLE001 — hook faults must never leak payloads or bypass PreToolUse
        event = payload.get("hook_event_name", payload.get("event", "")) if isinstance(payload, dict) else ""
        # Unknown/malformed envelopes must not turn a covered tool into an unchecked call.
        if EVENT_LOOKUP.get(re.sub(r"[^a-z]", "", str(event).lower())) in (None, "PreToolUse"):
            result = _deny("Workflow hook configuration or input is invalid; blocked fail-closed.")
    if result:
        json.dump(result, sys.stdout, ensure_ascii=True)
        sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
