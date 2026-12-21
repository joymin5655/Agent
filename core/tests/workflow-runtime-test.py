#!/usr/bin/env python3
"""Identity and forwarding tests for the Codex workflow facade."""
import contextlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("workflow_runtime", ROOT / "adapters/codex/workflow_runtime.py")
runtime = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runtime)


class RuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.config = {"codex_home": str(self.home), "harness_root": str(ROOT),
                       "continuity_cli": "/bin/false"}

    def rollout(self, name: str, sid: str) -> Path:
        p = self.home / "sessions" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"type": "session_meta", "payload": {"id": sid, "cwd": str(self.home)}}) + "\n")
        return p

    def test_exact_identity_not_latest_file(self) -> None:
        good = self.rollout("rollout-full-session-id.jsonl", "full-session-id")
        self.rollout("newer-full-session-id.jsonl", "another-session")
        with patch.dict(os.environ, {"CODEX_THREAD_ID": "full-session-id"}, clear=True):
            result = runtime.session_info(self.config)
        self.assertEqual(result["transcript"], str(good.resolve()))

    def test_mismatched_explicit_transcript_refused(self) -> None:
        bad = self.rollout("wrong.jsonl", "another-session")
        with patch.dict(os.environ, {}, clear=True), \
             self.assertRaisesRegex(runtime.WorkflowError, "missing or ambiguous"):
            runtime.session_info(self.config, "full-session-id", str(bad))

    def test_missing_identity_refused(self) -> None:
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(runtime.WorkflowError):
            runtime.session_info(self.config)

    def test_explicit_identity_must_match_current_native_session(self) -> None:
        self.rollout("peer.jsonl", "peer-session")
        with patch.dict(os.environ, {"CODEX_THREAD_ID": "current-session"}, clear=True), \
             patch.object(runtime, "_metadata") as metadata, \
             self.assertRaisesRegex(runtime.WorkflowError, "does not match"):
            runtime.session_info(self.config, "peer-session")
        metadata.assert_not_called()

    def test_conflicting_native_aliases_refused_before_transcript_read(self) -> None:
        with patch.dict(os.environ, {"CODEX_THREAD_ID": "one", "CODEX_SESSION_ID": "two"}, clear=True), \
             patch.object(runtime, "_metadata") as metadata:
            for explicit in (None, "one"):
                with self.assertRaisesRegex(runtime.WorkflowError, "conflict"):
                    runtime.session_info(self.config, explicit)
        metadata.assert_not_called()

    def test_matching_native_aliases_and_external_explicit_identity(self) -> None:
        self.rollout("rollout-matching-session.jsonl", "matching-session")
        for env in ({}, {"CODEX_THREAD_ID": "matching-session", "CODEX_SESSION_ID": "matching-session"}):
            with patch.dict(os.environ, env, clear=True):
                self.assertEqual(runtime.session_info(self.config, "matching-session")["session_id"], "matching-session")

    def test_wrong_explicit_identity_cannot_dispatch_session_operations(self) -> None:
        config = self.home / "workflow.json"
        config.write_text(json.dumps(self.config))
        with patch.dict(os.environ, {"CODEX_THREAD_ID": "current-session"}, clear=True), \
             patch.object(runtime, "_continuity") as continuity, \
             patch.object(runtime, "_instance") as instance, \
             contextlib.redirect_stderr(io.StringIO()):
            for command in ("record", "checkpoint", "finish"):
                self.assertEqual(runtime.main([command, "--config", str(config), "--session", "peer-session"]), 1)
        continuity.assert_not_called()
        instance.assert_not_called()

    def test_duplicate_exact_rollouts_require_explicit_path(self) -> None:
        self.rollout("a-full-session-id.jsonl", "full-session-id")
        self.rollout("b-full-session-id.jsonl", "full-session-id")
        with patch.dict(os.environ, {}, clear=True), \
             self.assertRaisesRegex(runtime.WorkflowError, "missing or ambiguous"):
            runtime.session_info(self.config, "full-session-id")

    def test_review_uses_cross_vendor_role_without_approving_cost(self) -> None:
        with patch.object(runtime.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout="openai\n")):
            cmd, env = runtime.review_command(self.config)
        self.assertEqual(cmd[-1], "cross-review")
        self.assertEqual(env["AGENT_AUTHOR_VENDOR"], "openai")
        self.assertNotIn("AGENT_WORKER_YES", env)

    def test_review_preserves_existing_and_recorded_authors(self) -> None:
        with patch.dict(os.environ, {"AGENT_AUTHOR_VENDOR": "anthropic", "AGENT_WORKER_YES": "1"}), \
             patch.object(runtime.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout="google,openai\n")) as probe:
            _, env = runtime.review_command(self.config, cwd=str(self.home))
        self.assertEqual(env["AGENT_AUTHOR_VENDOR"], "anthropic,google,openai")
        self.assertEqual(env["AGENT_WORKER_YES"], "1")
        self.assertEqual(probe.call_args.kwargs["cwd"], str(self.home))
        self.assertIn("anthropic", probe.call_args.kwargs["env"]["AGENT_AUTHOR_VENDOR"])

    def test_review_unknown_or_failed_author_source_refuses_dispatch(self) -> None:
        for value in [SimpleNamespace(returncode=2, stdout=""),
                      SimpleNamespace(returncode=0, stdout="unknown-vendor\n")]:
            with patch.object(runtime.subprocess, "run", return_value=value), self.assertRaises(runtime.WorkflowError):
                runtime.review_command(self.config)


if __name__ == "__main__":
    unittest.main()
