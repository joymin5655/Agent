#!/usr/bin/env python3
"""Native event translation tests; policy text remains in its owning source."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("workflow_audit", ROOT / "adapters/codex/workflow_audit.py")
audit = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(audit)


class AuditTests(unittest.TestCase):
    def call(self, name: str, args: object) -> dict[str, str]:
        return {"role": "tool", "kind": "call", "text": json.dumps({"name": name, "input": args})}

    def test_patch_expands_each_changed_file(self) -> None:
        patch = "*** Begin Patch\n*** Add File: a.py\n+x=1\n*** Update File: b.py\n@@\n-x=1\n+x=2\n*** End Patch"
        events, unknown = audit.events_of([self.call("functions.apply_patch", patch)], "/tmp")
        self.assertEqual([name for name, _ in events], ["Write", "Edit"])
        self.assertFalse(unknown)

    def test_shell_read_remains_bash(self) -> None:
        events, _ = audit.events_of([self.call("functions.exec_command", '{"cmd":"cat a.py"}')], "/tmp")
        self.assertEqual(events, [("Bash", {"cmd": "cat a.py", "command": "cat a.py"})])

    def test_code_mode_does_not_fabricate_nested_execution(self) -> None:
        entries = [self.call("functions.exec", 'text("pytest passed")')]
        events, unknown = audit.events_of(entries, "/tmp")
        self.assertEqual(events, [])
        self.assertTrue(unknown)

    def test_turn_boundary_uses_latest_user(self) -> None:
        entries = [{"role": "user", "key": "first"}, self.call("Bash", {"command": "pytest"}),
                   {"role": "user", "key": "second"}, {"role": "assistant", "text": "done"}]
        turn = audit.current_turn(entries)
        self.assertEqual(turn[0]["key"], "second")

    def test_native_question_is_recognized(self) -> None:
        events, unknown = audit.events_of([self.call("functions.request_user_input", {})], "/tmp")
        self.assertEqual(events[0][0], "AskUserQuestion")
        self.assertFalse(unknown)


class NativePipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="workflow-native-audit-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = {"state_dir": str(self.root / "state"),
                       "continuity_code": os.environ.get("WORKFLOW_TEST_CONTINUITY_CODE", str(ROOT / "core/infra")),
                       "audit_modules": {}}
        sources = {
            "choice": "import os\nASK_TOOLS=('AskUserQuestion','ExitPlanMode')\ndef get_mode(): return os.environ.get('FIXTURE_CHOICE_MODE','enforce')\ndef ask_window(): return 2\ndef enabled_rules(): return True,True\ndef evaluate_text(text,**kw): return {'fired':'CHOOSE' in text}\n",
            "completion": "def get_mode(): return 'enforce'\ndef analyze_turn(events): return {'n_changes':sum(n in ('Write','Edit') for n,a in events),'verify_kind':'none'}\ndef find_claim(cg,text): return ('done','') if 'DONE' in text else (None,'')\n",
            "evidence": "def code_fact_signal(text): return ('CODE' in text,False)\ndef evidence_kind(name,args): return name=='Read'\n",
            "user_action": "import re\n_OPEN_CMD=re.compile(r'(^|;)\\s*open ')\n_ASIDE_CMD=re.compile(r'(^|;)\\s*aside ')\ndef get_mode(): return 'enforce'\ndef evaluate_text(cg,text): return {'fired':'USERACTION' in text}\n",
        }
        for name, source in sources.items():
            p = self.root / (name + ".py")
            p.write_text(source)
            self.config["audit_modules"][name] = str(p)
        self.payload = {"hook_event_name": "Stop", "session_id": "fixture-native-full-id",
                        "transcript_path": str(self.root / "rollout.jsonl"), "cwd": str(self.root)}
        self.rollout([])

    def rollout(self, calls: list[tuple[str, object]]) -> None:
        rows = [{"type": "session_meta", "payload": {"id": self.payload["session_id"]}},
                {"type": "response_item", "payload": {"type": "message", "role": "user",
                  "content": [{"type": "input_text", "text": "fixture task"}]}}]
        rows += [{"type": "response_item", "payload": ({"type": "custom_tool_call", "name": name,
                  "input": args} if isinstance(args, str) else {"type": "function_call", "name": name,
                  "arguments": json.dumps(args)})} for name, args in calls]
        Path(self.payload["transcript_path"]).write_text("".join(json.dumps(r) + "\n" for r in rows))

    def test_old_question_does_not_suppress_new_material_choice(self) -> None:
        self.rollout([("functions.request_user_input", {}), ("Bash", {"command": "printf 1"}),
                      ("Bash", {"command": "printf 2"})])
        self.payload["last_assistant_message"] = "CHOOSE"
        self.assertTrue(audit.analyze(self.config, self.payload)["blocking"])

    def test_recent_question_still_suppresses_duplicate_choice(self) -> None:
        self.rollout([("functions.request_user_input", {})])
        self.payload["last_assistant_message"] = "CHOOSE"
        self.assertFalse(audit.analyze(self.config, self.payload)["blocking"])

    def test_unrelated_mcp_does_not_count_as_browser_preparation(self) -> None:
        self.rollout([("mcp__fixture__read_document", {})])
        self.payload["last_assistant_message"] = "USERACTION"
        self.assertTrue(audit.analyze(self.config, self.payload)["blocking"])

    def test_native_patch_completion_is_evaluated(self) -> None:
        self.rollout([("functions.apply_patch", "*** Begin Patch\n*** Add File: a.py\n+x=1\n*** End Patch")])
        self.payload["last_assistant_message"] = "DONE"
        result = audit.analyze(self.config, self.payload)
        self.assertTrue(result["blocking"])
        self.assertIn({"policy": "completion", "outcome": "flag", "mode": "enforce"}, result["checks"])

    def test_unobserved_nested_verification_is_not_reported_as_missing(self) -> None:
        self.rollout([("functions.apply_patch", "*** Begin Patch\n*** Add File: a.py\n+x=1\n*** End Patch"),
                      ("functions.exec", "await tools.exec_command({cmd:'pytest'})")])
        self.payload["last_assistant_message"] = "DONE USERACTION"
        result = audit.analyze(self.config, self.payload)
        self.assertFalse(result["blocking"])
        for name in ("completion", "user-action"):
            self.assertIn({"policy": name, "outcome": "unverified", "mode": "enforce"}, result["checks"])

    def test_prior_nested_read_keeps_session_evidence_unverified(self) -> None:
        self.rollout([("functions.exec", "await tools.exec_command({cmd:'cat a.py'})")])
        source = Path(self.payload["transcript_path"])
        with source.open("a") as stream:
            stream.write(json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user",
                         "content": [{"type": "input_text", "text": "fixture followup"}]}}) + "\n")
        self.payload["last_assistant_message"] = "CODE"
        result = audit.analyze(self.config, self.payload)
        self.assertIn({"policy": "evidence", "outcome": "unverified", "mode": "advisory"}, result["checks"])
        self.assertFalse(result["messages"])

    def test_shadow_dedup_does_not_consume_enforce_notification(self) -> None:
        self.payload["last_assistant_message"] = "CHOOSE"
        with patch.dict(os.environ, {"FIXTURE_CHOICE_MODE": "shadow"}):
            first = audit.analyze(self.config, self.payload)
        self.assertFalse(audit._persist(self.config, self.payload, first))
        with patch.dict(os.environ, {"FIXTURE_CHOICE_MODE": "enforce"}):
            second = audit.analyze(self.config, self.payload)
        self.assertFalse(audit._persist(self.config, self.payload, second))
        self.assertTrue(audit._persist(self.config, self.payload, second))

    def test_fifo_audit_state_never_hangs_stop(self) -> None:
        directory = self.root / "state/audit"
        directory.mkdir(parents=True)
        os.mkfifo(directory / (self.payload["session_id"] + ".json"))
        self.payload["last_assistant_message"] = "CHOOSE"
        config = self.root / "workflow.json"
        config.write_text(json.dumps(self.config))
        p = subprocess.run([sys.executable, "-B", str(ROOT / "adapters/codex/workflow_audit.py"),
                            "--config", str(config)], input=json.dumps(self.payload), capture_output=True,
                           text=True, timeout=2, check=False)
        self.assertEqual(p.returncode, 0)
        self.assertNotEqual(json.loads(p.stdout).get("decision"), "block")


if __name__ == "__main__":
    unittest.main()
