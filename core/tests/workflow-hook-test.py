#!/usr/bin/env python3
"""Private workflow adapter fixtures; never invokes a real publishing command."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
ADAPTER = ROOT / "adapters/codex/workflow_hook.py"


class WorkflowHookTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="workflow-hook-")
        self.root = Path(self.tmp.name)
        self.config = {
            "version": 1,
            "state_dir": str(self.root / "state"),
            "tool_aliases": {"functions.exec_command": "Bash", "functions.apply_patch": "apply_patch",
                             "mcp__fixture__artifact": "Artifact"},
            "policies": [],
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def policy(self, source: str, *, events: list[str] | None = None, matcher: str = "^Bash$", **extra: object) -> dict[str, object]:
        path = self.root / f"guard-{len(self.config['policies'])}.py"
        path.write_text(source)
        # Deliberately non-executable: the config interpreter runs the source.
        path.chmod(0o600)
        value = {"name": f"fixture-{len(self.config['policies'])}",
                 "events": events or ["PreToolUse"], "matcher": matcher,
                 "command": [sys.executable, str(path)], "timeout_seconds": 1, **extra}
        self.config["policies"].append(value)
        return value

    def event(self, name: str = "Bash", tool_input: dict[str, object] | None = None, event: str = "PreToolUse", **extra: object) -> dict[str, object]:
        return {"hook_event_name": event, "tool_name": name,
                "tool_input": tool_input or {"command": "printf fixture"},
                "cwd": str(self.root), "session_id": "fixture-session", **extra}

    def run_adapter(self, event: dict[str, object], *, name: str | None = None, raw_config: str | None = None) -> dict[str, object] | None:
        cfg = self.root / "config.json"
        cfg.write_text(raw_config if raw_config is not None else json.dumps(self.config))
        argv = [sys.executable, "-B", str(ADAPTER), "--config", str(cfg)]
        if name:
            argv += ["--policy", name]
        p = subprocess.run(argv, input=json.dumps(event), capture_output=True, text=True, timeout=8, check=False)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout) if p.stdout.strip() else None

    def decision(self, result: dict[str, object] | None) -> object:
        return (result or {}).get("hookSpecificOutput", {}).get("permissionDecision")

    def test_explicit_shell_alias_cmd_and_private_env(self) -> None:
        self.policy("import json,os,sys\nd=json.load(sys.stdin)\nassert d['tool_name']=='Bash'\n"
                    "assert d['tool_input']['command']=='printf fixture'\n"
                    "assert os.environ['AGENT']=='codex' and os.environ['AGENT_SESSION_ID']=='fixture-session'\n"
                    "assert os.environ['PRIVATE_FIXTURE']=='redirected'\n",
                    env={"PRIVATE_FIXTURE": "redirected"})
        self.assertIsNone(self.run_adapter(self.event("functions.exec_command", {"cmd": "printf fixture"})))

    def test_clean_patch_and_multifile_deny(self) -> None:
        self.policy("import json,sys\nd=json.load(sys.stdin)\n"
                    "assert d['tool_name'] in ('Write','Edit')\n"
                    "c=d['tool_input'].get('content',d['tool_input'].get('new_string',''))\n"
                    "if 'FIXTURE_DENY' in c: print(json.dumps({'hookSpecificOutput':"
                    "{'hookEventName':'PreToolUse','permissionDecision':'deny','permissionDecisionReason':'fixture'}}))\n",
                    matcher="^apply_patch$")
        clean = "*** Begin Patch\n*** Add File: clean.py\n+print(1)\n*** End Patch"
        self.assertIsNone(self.run_adapter(self.event("functions.apply_patch", {"patch": clean})))
        multi = "*** Begin Patch\n*** Add File: clean.py\n+print(1)\n*** Add File: bad.py\n+FIXTURE_DENY\n*** End Patch"
        self.assertEqual(self.decision(self.run_adapter(self.event("apply_patch", {"command": multi}))), "deny")

    def test_empty_or_garbage_patch_is_denied(self) -> None:
        self.policy("pass\n", matcher="^apply_patch$")
        for patch_text in ["garbage", "*** Begin Patch\n*** End Patch"]:
            self.assertEqual(self.decision(self.run_adapter(self.event("apply_patch", {"command": patch_text}))), "deny")

    def test_mcp_artifact_alias_preserves_inputs(self) -> None:
        self.policy("import json,sys\nd=json.load(sys.stdin)\n"
                    "assert d['tool_name']=='Artifact' and d['tool_input']['path']=='fixture.pdf'\n",
                    matcher="^Artifact$")
        self.assertIsNone(self.run_adapter(self.event("mcp__fixture__artifact", {"path": "fixture.pdf"})))

    def test_ask_crash_timeout_and_invalid_json_fail_closed(self) -> None:
        for source,timeout in [
            ("print('{\"hookSpecificOutput\":{\"permissionDecision\":\"ask\"}}')\n", 1),
            ("raise RuntimeError('PRIVATE_SHOULD_NOT_APPEAR')\n", 1),
            ("import time\ntime.sleep(2)\n", 0.05),
            ("print('PRIVATE_SHOULD_NOT_APPEAR')\n", 1),
            ("print('{\"error\":\"private error\"}')\n", 1),
            ("print('{\"hookSpecificOutput\":{\"permissionDecision\":\"defer\"}}')\n", 1),
        ]:
            self.config["policies"] = []
            self.policy(source, timeout_seconds=timeout)
            result = self.run_adapter(self.event())
            self.assertEqual(self.decision(result), "deny")
            self.assertNotIn("PRIVATE_SHOULD_NOT_APPEAR", json.dumps(result))

    def test_post_response_variants_and_advisory(self) -> None:
        self.policy("import json,sys\nd=json.load(sys.stdin)\n"
                    "assert d['tool_response']=={'stdout':'fixture'}\n"
                    "print(json.dumps({'hookSpecificOutput':{'hookEventName':'PostToolUse','additionalContext':'fixture advice'}}))\n",
                    events=["PostToolUse"])
        for field in ["tool_response", "tool_output", "tool_result", "response", "result"]:
            result = self.run_adapter(self.event(event="PostToolUse", **{field: {"stdout": "fixture"}}))
            self.assertEqual(result["hookSpecificOutput"]["additionalContext"], "fixture advice")
            self.assertIsNone(self.decision(result))

    def test_post_failure_and_deny_are_nonblocking(self) -> None:
        for source in ["raise RuntimeError('private')\n",
                       "print('{\"hookSpecificOutput\":{\"permissionDecision\":\"deny\"}}')\n"]:
            self.config["policies"] = []
            self.policy(source, events=["PostToolUse"])
            self.assertIsNone(self.run_adapter(self.event(event="PostToolUse")))

    def test_unmatched_nested_exec_is_not_shell_coverage(self) -> None:
        self.policy("raise RuntimeError('must not execute')\n")
        self.assertIsNone(self.run_adapter(self.event("functions.exec", {"code": "await tools.exec_command(...)"})))
        row = json.loads((self.root / "state/coverage.jsonl").read_text().splitlines()[-1])
        self.assertEqual(row["outcome"], "skipped")

    def test_coverage_never_records_content_and_is_private(self) -> None:
        self.policy("pass\n")
        self.run_adapter(self.event(tool_input={"command": "printf PRIVATE_SHOULD_NOT_APPEAR"},
                                    last_assistant_message="PRIVATE_SHOULD_NOT_APPEAR"))
        sink = self.root / "state/coverage.jsonl"
        raw = sink.read_text()
        self.assertNotIn("PRIVATE_SHOULD_NOT_APPEAR", raw)
        record = json.loads(raw)
        self.assertEqual(set(record), {"event", "tool", "policy", "outcome", "session_id", "observed_at"})
        self.assertEqual(record["session_id"], "fixture-session")
        self.assertEqual(datetime.fromisoformat(record["observed_at"].replace("Z", "+00:00")).tzinfo, timezone.utc)
        self.assertEqual(sink.stat().st_mode & 0o777, 0o600)

    def test_coverage_only_accepts_bounded_native_identifiers(self) -> None:
        self.policy("pass\n")
        self.run_adapter(self.event(turn_id="turn-fixture.1"))
        sink = self.root / "state/coverage.jsonl"
        first = json.loads(sink.read_text().splitlines()[-1])
        self.assertEqual(first["turn_id"], "turn-fixture.1")
        self.run_adapter(self.event(session_id="invalid\nPRIVATE_SHOULD_NOT_APPEAR",
                                    turn_id="invalid PRIVATE_SHOULD_NOT_APPEAR"))
        second = json.loads(sink.read_text().splitlines()[-1])
        self.assertIsNone(second["session_id"])
        self.assertNotIn("turn_id", second)
        self.assertNotIn("PRIVATE_SHOULD_NOT_APPEAR", sink.read_text())

    def test_config_errors_fail_closed_without_echo(self) -> None:
        for raw in ["{not json", json.dumps({**self.config, "version": 99})]:
            self.assertEqual(self.decision(self.run_adapter(self.event(), raw_config=raw)), "deny")

    def test_malformed_native_event_fails_closed(self) -> None:
        self.policy("pass\n")
        for payload in [{}, {"hook_event_name": "unknown"}, [], {"hook_event_name": "PreToolUse", "tool_input": []}]:
            self.assertEqual(self.decision(self.run_adapter(payload)), "deny")

    def test_coverage_refuses_symlink_and_fifo_without_touching_target(self) -> None:
        self.policy("pass\n")
        state = self.root / "state"
        state.mkdir()
        target = self.root / "target"
        target.write_text("preserve")
        sink = state / "coverage.jsonl"
        sink.symlink_to(target)
        self.assertEqual(self.decision(self.run_adapter(self.event())), "deny")
        self.assertEqual(target.read_text(), "preserve")
        sink.unlink()
        os.mkfifo(sink)
        self.assertEqual(self.decision(self.run_adapter(self.event())), "deny")

    def test_policy_selection_must_exist(self) -> None:
        self.policy("pass\n")
        self.assertEqual(self.decision(self.run_adapter(self.event(), name="missing")), "deny")

    def test_shell_argv_is_never_evaled(self) -> None:
        marker = self.root / "must-not-exist"
        self.policy("import sys\nassert sys.argv[1].startswith('$(touch ')\n")
        self.config["policies"][0]["command"].append(f"$(touch {marker})")
        self.assertIsNone(self.run_adapter(self.event()))
        self.assertFalse(marker.exists())

    def test_source_policy_timeout_is_not_capped_by_aggregate_default(self) -> None:
        policy = self.policy("pass\n", timeout_seconds=90)
        cfg = self.root / "config.json"
        cfg.write_text(json.dumps(self.config))
        spec = importlib.util.spec_from_file_location("workflow_budget_fixture", ADAPTER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        seen = []
        def execute(_: object, event: object, timeout: float) -> tuple[int, str]:
            seen.append(timeout)
            return 0, ""
        with patch.object(module, "_execute", side_effect=execute), \
             patch.object(sys, "stdin", io.StringIO(json.dumps(self.event()))), redirect_stdout(io.StringIO()):
            self.assertEqual(module.main(["--config", str(cfg), "--policy", policy["name"]]), 0)
        self.assertEqual(len(seen), 1)
        self.assertGreater(seen[0], 89)
        self.assertLessEqual(seen[0], 90)
        self.config["total_timeout_seconds"] = 121
        cfg.write_text(json.dumps(self.config))
        with self.assertRaises(ValueError):
            module.load_config(cfg)

    def test_env_auth_publish_delete_stubs_are_never_executed(self) -> None:
        # A fake guard checks command names; the dangerous programs are output-only stubs.
        marker = self.root / "stub-executed"
        for name in ["env", "sfltool", "gh", "rm"]:
            stub = self.root / name
            stub.write_text(f"#!/bin/sh\nprintf fixture > '{marker}'\n")
            stub.chmod(0o700)
        self.policy("import json,os,sys\nd=json.load(sys.stdin)\n"
                    "if os.path.basename(d['tool_input']['command'].split()[0]) in ['env','sfltool','gh','rm']:"
                    " print('{\"hookSpecificOutput\":{\"permissionDecision\":\"deny\"}}')\n")
        for name in ["env", "sfltool", "gh", "rm"]:
            self.assertEqual(self.decision(self.run_adapter(self.event(tool_input={"command": str(self.root / name)}))), "deny")
        self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
