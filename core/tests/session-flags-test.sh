#!/usr/bin/env bash
# Session approval and lifecycle regressions. Every flag and subprocess is isolated.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
python3 -B - "$ROOT" <<'PY'
import importlib.util
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

SOURCE = Path(sys.argv.pop())


class SessionFlags(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="session-flags-")
        self.root = Path(self.tmp.name)
        self.hooks = self.root / "core/hooks"
        shutil.copytree(SOURCE / "core/hooks", self.hooks)
        self.flag = self.root / "approval"
        # Readers deliberately share the writer's fixed path; relocate that seam
        # in fixture copies, never the real /tmp state or a production override.
        for name in ("spec-gate.py", "plan-scope-allow.py"):
            p = self.hooks / name
            text = p.read_text()
            before = 'PLAN_FLAG = "/tmp/agent-plan-approved"'
            self.assertEqual(text.count(before), 1)
            p.write_text(text.replace(before, "PLAN_FLAG = " + repr(str(self.flag))))
        self.env = {**os.environ, "HOME": str(self.root),
                    "AGENT_PLAN_FLAG": str(self.flag), "PYTHONDONTWRITEBYTECODE": "1",
                    "AGENT_SPEC_GATE_MODE": "block", "AGENT_PLAN_ALLOW_MODE": "on",
                    "AGENT_PROJECT_DIR": str(self.root), "AGENT_SESSION_ID": "",
                    "AGENT_SPEC_GATE_DRYRUN_SINK": str(self.root / "spec.jsonl"),
                    "AGENT_PLAN_ALLOW_SINK": str(self.root / "allow.jsonl"),
                    "AGENT_TRUST_FILE": str(self.root / "no-trust")}

    def tearDown(self):
        self.tmp.cleanup()

    def invoke(self, name, event):
        command = (["bash", str(self.hooks / name)] if name.endswith(".sh") else
                   [sys.executable, "-B", str(self.hooks / name)])
        result = subprocess.run(command,
                                input=json.dumps(event), text=True, capture_output=True,
                                cwd=self.root, env=self.env, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout) if result.stdout.strip() else {}

    def write(self, sid):
        return self.invoke("plan-gate.py", {"event": "PostToolUse", "session_id": sid,
                           "tool_name": "ExitPlanMode", "tool_input": {}})

    def edit(self, sid, name="spec-gate.py"):
        event = {"event": "PreToolUse", "session_id": sid, "tool_name": "Write",
                 "cwd": str(self.root), "tool_input": {"file_path": str(self.root / "src/x.ts")}}
        return self.invoke(name, event).get("hookSpecificOutput", {}).get("permissionDecision")

    def namespace(self, sid):
        return Path(str(self.flag) + ".approved.d") / sid

    def test_peer_cannot_use_approval(self):
        self.write("session-A")
        self.assertEqual(self.edit("session-A"), None)
        self.assertEqual(self.edit("session-B"), "ask")
        self.assertEqual(self.edit("session-B", "plan-scope-allow.py"), None)

    def test_simultaneous_approvals_do_not_overwrite(self):
        processes = []
        for sid in ("session-A", "session-B"):
            p = subprocess.Popen([sys.executable, "-B", str(self.hooks / "plan-gate.py")],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True, cwd=self.root, env=self.env)
            processes.append((sid, p))
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [(p, pool.submit(p.communicate, json.dumps({
                "event": "PostToolUse", "session_id": sid,
                "tool_name": "ExitPlanMode", "tool_input": {}}), timeout=5))
                for sid, p in processes]
            for p, future in futures:
                _, err = future.result()
                self.assertEqual(p.returncode, 0, err)
        self.assertTrue(self.namespace("session-A").is_file())
        self.assertTrue(self.namespace("session-B").is_file())
        self.assertFalse(self.flag.exists(), "new approvals must not overwrite the legacy slot")
        for sid in ("session-A", "session-B"):
            self.assertIsNone(self.edit(sid))
            self.assertEqual(self.edit(sid, "plan-scope-allow.py"), "allow")

    def test_legacy_is_owner_aware_and_requires_identity(self):
        self.flag.write_text("approved at 2026-01-01T00:00:00 session=session-A")
        self.env["AGENT_SESSION_ID"] = "session-A"
        self.assertIsNone(self.edit("session-A"))
        self.assertEqual(self.edit("session-B"), "ask")
        self.assertEqual(self.edit(""), "ask")
        self.assertIsNone(self.edit("session-B", "plan-scope-allow.py"))
        self.assertIsNone(self.edit("", "plan-scope-allow.py"))
        self.assertIn("session=session-A", self.flag.read_text())
        missing = {"event": "PreToolUse", "tool_name": "Write",
                   "tool_input": {"file_path": "src/x.ts"}}
        self.assertEqual(self.invoke("spec-gate.py", missing)["hookSpecificOutput"]["permissionDecision"], "ask")
        self.assertEqual(self.invoke("plan-scope-allow.py", missing), {})

    def test_unknown_and_malformed_sessions_never_approve(self):
        for sid in ("", None, 12, "../escape", "a/b", "a b"):
            with self.subTest(sid=sid):
                self.write(sid)
                self.assertFalse(self.flag.exists())
                self.assertEqual(self.edit(sid), "ask")
        self.assertFalse((self.root / "escape").exists())

    def test_unowned_or_malformed_legacy_is_not_approval(self):
        for body in ("", "approved", "session=session-A", "approved at bad session=session-A",
                     "approved at 2026-01-01T00:00:00 session=session-A extra"):
            self.flag.write_text(body)
            self.assertEqual(self.edit("session-A"), "ask", body)
            self.assertIsNone(self.edit("session-A", "plan-scope-allow.py"), body)

    def test_withhold_revokes_only_own_approval(self):
        self.write("session-A")
        self.write("session-B")
        self.invoke("plan-gate.py", {"event": "PostToolUse", "session_id": "session-A",
                    "tool_name": "ExitPlanMode", "tool_input": {"plan": "I recall that it works."}})
        self.assertEqual(self.edit("session-A"), "ask")
        self.assertIsNone(self.edit("session-B"))
        self.assertTrue(self.namespace("session-B").exists())

    def test_withheld_legacy_approval_is_ignored_without_deleting_shared_state(self):
        body = "approved at 2026-01-01T00:00:00 session=session-A"
        self.flag.write_text(body)
        self.invoke("plan-gate.py", {"event": "PostToolUse", "session_id": "session-A",
                    "tool_name": "ExitPlanMode", "tool_input": {"plan": "I recall that it works."}})
        self.assertEqual(self.flag.read_text(), body)
        self.assertEqual(self.edit("session-A"), "ask")
        self.assertIsNone(self.edit("session-A", "plan-scope-allow.py"))

    def test_untrusted_namespace_directory_modes_never_approve(self):
        folder = self.namespace("session-A").parent
        folder.mkdir(mode=0o700)
        self.namespace("session-A").write_text("approved at 2026-01-01T00:00:00 session=session-A")
        folder.chmod(0o777)
        self.assertEqual(self.edit("session-A"), "ask")
        self.assertIsNone(self.edit("session-A", "plan-scope-allow.py"))
        self.write("session-B")
        self.assertFalse(self.namespace("session-B").exists())

    def test_both_withhold_marker_failures_do_not_leave_legacy_approval_active(self):
        body = "approved at 2026-01-01T00:00:00 session=session-A"
        self.flag.write_text(body)
        marker_dir = Path(str(self.flag) + ".withheld.d")
        marker_dir.write_text("not a directory")
        victim = self.root / "marker-victim"
        victim.write_text("must not be overwritten")
        Path(str(self.flag) + ".withheld").symlink_to(victim)
        self.invoke("plan-gate.py", {"event": "PostToolUse", "session_id": "session-A",
                    "tool_name": "ExitPlanMode", "tool_input": {"plan": "I recall that it works."}})
        self.assertEqual(self.edit("session-A"), "ask")
        self.assertIsNone(self.edit("session-A", "plan-scope-allow.py"))
        self.assertEqual(self.flag.read_text(), body)
        self.assertEqual(victim.read_text(), "must not be overwritten")

    def test_unsafe_scoped_withhold_slot_and_failed_fallback_deny_legacy(self):
        self.flag.write_text("approved at 2026-01-01T00:00:00 session=session-A")
        marker_dir = Path(str(self.flag) + ".withheld.d")
        marker_dir.mkdir(mode=0o700)
        victim = self.root / "marker-victim"
        victim.write_text("must not be overwritten")
        (marker_dir / "session-A").symlink_to(victim)
        self.root.chmod(0o500)
        try:
            self.invoke("plan-gate.py", {"event": "PostToolUse", "session_id": "session-A",
                        "tool_name": "ExitPlanMode", "tool_input": {"plan": "I recall that it works."}})
            self.assertEqual(self.edit("session-A"), "ask")
            self.assertIsNone(self.edit("session-A", "plan-scope-allow.py"))
            self.assertEqual(victim.read_text(), "must not be overwritten")
        finally:
            self.root.chmod(0o700)

    def test_unsafe_legacy_objects_never_approve_or_block(self):
        target = self.root / "victim"
        target.write_text("approved at 2026-01-01T00:00:00 session=session-A")
        for kind in ("symlink", "fifo", "hardlink"):
            with self.subTest(kind=kind):
                if kind == "symlink": self.flag.symlink_to(target)
                elif kind == "fifo": os.mkfifo(self.flag)
                else: os.link(target, self.flag)
                self.assertEqual(self.edit("session-A"), "ask")
                self.assertIsNone(self.edit("session-A", "plan-scope-allow.py"))
                self.flag.unlink()
        self.assertEqual(target.read_text(), "approved at 2026-01-01T00:00:00 session=session-A")

    def test_namespace_symlink_does_not_redirect_writer(self):
        victim = self.root / "victim"
        victim.mkdir()
        Path(str(self.flag) + ".approved.d").symlink_to(victim, target_is_directory=True)
        self.write("session-A")
        self.assertEqual(list(victim.iterdir()), [])
        self.assertFalse(self.flag.exists())
        self.assertEqual(self.edit("session-A"), "ask")

    def test_namespace_file_attacks_are_preserved(self):
        folder = self.namespace("session-A").parent
        folder.mkdir(mode=0o700)
        victim = self.root / "victim"
        victim.write_text("precious")
        for kind in ("symlink", "fifo", "hardlink"):
            with self.subTest(kind=kind):
                p = self.namespace("session-A")
                if kind == "symlink": p.symlink_to(victim)
                elif kind == "fifo": os.mkfifo(p)
                else: os.link(victim, p)
                try:
                    self.write("session-A")
                    self.assertEqual(victim.read_text(), "precious")
                    self.assertEqual(self.edit("session-A"), "ask")
                    self.assertIsNone(self.edit("session-A", "plan-scope-allow.py"))
                finally:
                    p.unlink()

    def lifecycle_fixture(self):
        flags = self.root / "flags"
        flags.mkdir()
        names = ("agent-intent-feature", "agent-plan-approved", "agent-harness-mode",
                 "agent-required-agents", "agent-dispatched-agents", "agent-dept-peer",
                 "agent-harness-checked", "agent-importance-checked", "agent-purpose-declared",
                 "agent-harness-bypass", "agent-build-error", "agent-advisor-consulted",
                 "agent-review-model", "agent-supervisor-analysis.json")
        for name in names: (flags / name).write_text("peer-owned session=peer")
        (flags / "agent-intent-feature").write_text("")
        (flags / "agent-review-model").write_text("malformed legacy state")
        victim = self.root / "flag-victim"
        victim.write_text("preserve this user data")
        for name, kind in (("agent-harness-mode", "fifo"),
                           ("agent-required-agents", "symlink"),
                           ("agent-dispatched-agents", "hardlink")):
            p = flags / name
            p.unlink()
            if kind == "fifo": os.mkfifo(p)
            elif kind == "symlink": p.symlink_to(victim)
            else: os.link(victim, p)
        self.flag_snapshot = {name: self.flag_signature(flags / name) for name in names}
        for name in ("session-init.py", "agent-session-start.sh", "session-close.sh"):
            p = self.hooks / name
            p.write_text(p.read_text().replace("/tmp/agent-", str(flags / "agent-")))
        bindir = self.root / "bin"
        bindir.mkdir()
        (self.root / ".git").mkdir()
        infra = self.root / "core/infra"
        infra.mkdir()
        marker = self.root / "calls"
        (infra / "agent-session.sh").write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "' + str(marker) + '"\n')
        (infra / "agent-session.sh").chmod(0o700)
        (bindir / "git").write_text('#!/bin/sh\ncase "$*" in\n*--git-common-dir*) echo "' + str(self.root / ".git") + '";;\n*--show-toplevel*) echo "' + str(self.root) + '";;\n*"worktree prune"*) echo prune >> "' + str(marker) + '";;\n*) exit 1;;\nesac\n')
        (bindir / "osascript").write_text("#!/bin/sh\nexit 0\n")
        for p in bindir.iterdir(): p.chmod(0o700)
        self.env["PATH"] = str(bindir) + os.pathsep + self.env["PATH"]
        return flags, names, marker

    @staticmethod
    def flag_signature(path):
        info = path.lstat()
        content = (os.readlink(path) if stat.S_ISLNK(info.st_mode) else
                   path.read_bytes() if stat.S_ISREG(info.st_mode) else None)
        return info.st_dev, info.st_ino, info.st_mode, info.st_nlink, content

    def assert_flags_unchanged(self, flags, names):
        self.assertEqual({name: self.flag_signature(flags / name) for name in names},
                         self.flag_snapshot)

    def test_session_init_preserves_unknown_and_peer_flags(self):
        flags, names, _ = self.lifecycle_fixture()
        spec = importlib.util.spec_from_file_location("session_init_fixture", self.hooks / "session-init.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.cleanup_flags()
        self.assert_flags_unchanged(flags, names)

    def test_startup_preserves_flags_and_does_not_prune_worktrees(self):
        flags, names, marker = self.lifecycle_fixture()
        self.invoke("agent-session-start.sh", {"event": "SessionStart", "session_id": "session-A"})
        self.assert_flags_unchanged(flags, names)
        self.assertNotIn("prune", marker.read_text())
        self.assertNotIn("\ngc\n", "\n" + marker.read_text())

    def test_stop_preserves_flags_and_does_not_claim_completion(self):
        flags, names, marker = self.lifecycle_fixture()
        self.invoke("session-close.sh", {"event": "Stop", "session_id": "session-A"})
        self.assert_flags_unchanged(flags, names)
        self.assertNotIn("broadcast done", marker.read_text())

    def test_tokenless_session_end_does_not_release_a_new_execution(self):
        flags, names, marker = self.lifecycle_fixture()
        self.invoke("session-close.sh", {"event": "SessionEnd", "session_id": "session-A"})
        self.assert_flags_unchanged(flags, names)
        self.assertFalse(marker.exists(), "conversation identity alone cannot release an execution")


unittest.main(verbosity=2)
PY
