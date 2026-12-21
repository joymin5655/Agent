#!/usr/bin/env python3
"""Behavioral checks for installation ownership, setup guards and locking."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("install_ownership", ROOT / "core/infra/install_ownership.py")
ownership = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = ownership
SPEC.loader.exec_module(ownership)


class OwnershipTests(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.base = Path(scratch.name).resolve()
        self.home = self.base / "home"
        self.codex = self.home / ".codex"
        self.codex.mkdir(parents=True)
        self.private = self.base / "private"
        self.private.mkdir()
        self.owner_id = str(uuid.uuid4())
        self.manifest_path = self.private / "installation.json"

    def register(self, components: dict[str, object] | None = None) -> tuple[dict[str, object], dict[str, object]]:
        manifest = ownership.build_manifest(self.owner_id, self.codex, components or {})
        self.manifest_path.write_text(json.dumps(manifest, sort_keys=True))
        receipt = ownership.build_receipt(self.manifest_path, manifest)
        ownership.receipt_path(self.codex).write_text(json.dumps(receipt))
        return manifest, receipt

    def env(self) -> dict[str, str]:
        banned = {"CODEX_HOME", "CODEX_CONFIG", "CODEX_GLOBAL_AGENTS", "CODEX_SKILLS_DIR",
                  "CLAUDE_SETTINGS", "CLAUDE_GLOBAL_INSTRUCTIONS", "AGENT_CODEX_TIERS_FILE",
                  "AGENT_INSTALL_SETUP_WRAPPED", "AGENT_INSTALL_LOCK_FD", "AGENT_INSTALL_LOCK_HOME",
                  "AGENT_INSTALL_LOCK_LEASES"}
        env = {k: v for k, v in os.environ.items() if k not in banned}
        env.update(HOME=str(self.home), CODEX_HOME=str(self.codex), AGENT_SETUP_YES="1",
                   AGENT_SETUP_NO_DOCTOR="1", AGENT_SKIP_CLAUDE_MCP="1")
        return env

    def snapshot(self) -> dict[str, tuple[object, ...]]:
        result = {}
        for path in self.home.rglob("*"):
            key = str(path.relative_to(self.home))
            if path.is_symlink():
                result[key] = ("link", os.readlink(path))
            elif path.is_file():
                result[key] = ("file", path.read_bytes())
            else:
                result[key] = ("dir",)
        return result

    def test_matching_owner_can_prepare_without_whole_file_integrity_claim(self) -> None:
        config = self.codex / "config.toml"
        config.write_text('[hooks.trust]\nchanged="native"\n')
        self.register({"native.config": {"path": str(config), "kind": "managed_fields",
                                         "fingerprint": "sha256:" + "a" * 64}})
        result = ownership.preflight(self.codex, installation_id=self.owner_id,
                                     manifest_path=self.manifest_path)
        self.assertEqual(result["status"], "owned")
        self.assertEqual(result["native_inventory"], "unverified")

    def test_normal_setup_cannot_take_over_managed_installation(self) -> None:
        self.register()
        with self.assertRaisesRegex(ownership.OwnershipError, "existing installation owner"):
            ownership.preflight(self.codex)

    def test_foreign_owner_and_owner_manifest_path_are_rejected(self) -> None:
        self.register()
        for args in [{"installation_id": str(uuid.uuid4())},
                     {"installation_id": self.owner_id, "manifest_path": self.private / "other.json"}]:
            with self.subTest(args=args), self.assertRaises(ownership.OwnershipError):
                ownership.preflight(self.codex, **args)

    def test_tampered_manifest_and_malformed_receipt_fail_closed(self) -> None:
        self.register()
        changed = json.loads(self.manifest_path.read_text())
        changed["components"]["injected"] = {"path": str(self.home / "elsewhere")}
        self.manifest_path.write_text(json.dumps(changed))
        with self.assertRaises(ownership.OwnershipError):
            ownership.preflight(self.codex, installation_id=self.owner_id)
        ownership.receipt_path(self.codex).write_text("{bad")
        with self.assertRaises(ownership.OwnershipError):
            ownership.preflight(self.codex)

    def test_receipt_symlink_is_never_followed(self) -> None:
        self.register()
        receipt = ownership.receipt_path(self.codex)
        copy = self.private / "receipt.json"
        copy.write_bytes(receipt.read_bytes())
        receipt.unlink()
        receipt.symlink_to(copy)
        with self.assertRaises(ownership.OwnershipError):
            ownership.preflight(self.codex)

    def test_malformed_component_path_and_noninteger_version_are_rejected(self) -> None:
        with self.assertRaises(ownership.OwnershipError):
            ownership.build_manifest(self.owner_id, self.codex,
                                     {"bad": {"kind": "file", "path": None}})
        self.register()
        receipt = ownership.receipt_path(self.codex)
        value = json.loads(receipt.read_text())
        value["version"] = True
        receipt.write_text(json.dumps(value))
        with self.assertRaises(ownership.OwnershipError):
            ownership.preflight(self.codex)

    def test_receipt_manifest_cannot_claim_itself(self) -> None:
        with self.assertRaises(ownership.OwnershipError):
            manifest = ownership.build_manifest(self.owner_id, self.codex,
                {"receipt": {"path": str(ownership.receipt_path(self.codex)), "kind": "file"}})
            ownership.build_receipt(self.manifest_path, manifest)

    def test_delegated_skill_manifest_updates_do_not_invalidate_receipt(self) -> None:
        state = self.private / "state.json"
        state.write_text('{"generation":1}')
        self.register({"skills": {"path": str(self.home / ".agents/skills"),
                                    "kind": "delegated", "state_manifest": str(state)}})
        state.write_text('{"generation":2}')
        self.assertEqual(ownership.preflight(self.codex, installation_id=self.owner_id)["status"], "owned")

    def test_enabled_plugin_blocks_new_direct_install_before_writes(self) -> None:
        (self.codex / "config.toml").write_text('[plugins."agent-harness@agent"]\nenabled=true\n')
        before = self.snapshot()
        with self.assertRaisesRegex(ownership.OwnershipError, "plugin"):
            ownership.preflight(self.codex)
        self.assertEqual(before, self.snapshot())

    def test_disabled_plugin_and_other_plugins_are_allowed(self) -> None:
        (self.codex / "config.toml").write_text(
            '[plugins."agent-harness@agent"]\nenabled=false\n[plugins."other@source"]\nenabled=true\n')
        self.assertEqual(ownership.preflight(self.codex)["status"], "unmanaged")

    def test_toml_guard_without_site_packages_preserves_grammar_and_fail_closed(self) -> None:
        prefix = 'private_marker = "CONFIG_MUST_STAY_PRIVATE"\n'
        cases = [
            ("quoted table", '["plugins"."agent\\u002dharness@agent"]\nenabled=true\n', 1),
            ("dotted key", 'plugins."agent-harness@agent".enabled=true\n', 1),
            ("inline table", '[plugins]\n"agent-harness@agent"={enabled=true}\n', 1),
            ("implicit enabled", '[plugins."agent-harness@agent"]\n', 1),
            ("disabled and unrelated TOML",
             ("when = 1979-05-27T07:32:00Z\n"
             "values = [1, 2, 3]\n"
             "note = '''\n"
             '[plugins."agent-harness@agent"]\n'
             "enabled=true\n"
             "'''\n"
             '[plugins."agent-harness@agent"]\n'
              "enabled=false\n"), 0),
            ("duplicate key", '[plugins."agent-harness@agent"]\nenabled=false\nenabled=true\n', 1),
            ("invalid boolean", '[plugins."agent-harness@agent"]\nenabled="true"\n', 1),
            ("malformed unrelated table", '[personal\n', 1),
        ]
        for label, document, expected in cases:
            with self.subTest(label=label):
                (self.codex / "config.toml").write_text(prefix + document)
                before = self.snapshot()
                run = subprocess.run([
                    sys.executable, "-I", "-S", "-B", str(ROOT / "core/infra/install_ownership.py"),
                    "guard", "--codex-home", str(self.codex),
                ], env=self.env(), text=True, capture_output=True, check=False)
                self.assertEqual(run.returncode, expected, run.stdout + run.stderr)
                self.assertEqual(run.stdout, "")
                self.assertNotIn("CONFIG_MUST_STAY_PRIVATE", run.stderr)
                self.assertNotIn("Traceback", run.stderr)
                self.assertEqual(before, self.snapshot())

    def test_native_duplicate_handler_identity_is_root_independent(self) -> None:
        inventory = [
            {"event": "PreToolUse", "matcher": "^Bash$", "source": "user",
             "command": '"/one/adapters/codex/adapter.sh" pre-tool-guard.sh'},
            {"event": "PreToolUse", "matcher": "^Bash$", "source": "plugin",
             "plugin_name": "agent-harness",
             "command": '"/two/adapters/codex/adapter.sh" pre-tool-guard.sh'},
        ]
        with self.assertRaisesRegex(ownership.OwnershipError, "duplicate"):
            ownership.preflight(self.codex, hook_inventory=inventory)

    def test_unrelated_native_adapter_command_is_not_agent_owned(self) -> None:
        inventory = [{"event": "PreToolUse", "source": "plugin", "plugin_name": "other",
                      "command": 'python3 /tmp/adapter.sh unrelated.py'}]
        self.assertEqual(ownership.preflight(self.codex, hook_inventory=inventory)["status"], "unmanaged")

    def test_agent_plugin_provenance_blocks_unrecognized_wrapped_command(self) -> None:
        inventory = [{"event": "PreToolUse", "source": "plugin", "plugin_name": "agent-harness",
                      "command": 'env LABEL=reviewed /some/adapters/codex/adapter.sh guard.py'}]
        with self.assertRaisesRegex(ownership.OwnershipError, "plugin"):
            ownership.preflight(self.codex, hook_inventory=inventory)

    def test_setup_conflict_preserves_all_files_before_first_write(self) -> None:
        for relative, content in [("config.toml", "model='personal'\n"),
                                  ("AGENTS.md", "personal instructions\n"),
                                  ("hooks.json", '{"hooks":{}}\n')]:
            (self.codex / relative).write_text(content)
        skill = self.home / ".agents/skills/spec"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("personal procedure")
        self.register()
        before = self.snapshot()
        run = subprocess.run(["bash", str(ROOT / "setup.sh"), "--codex"],
                             env=self.env(), cwd=self.base, text=True, capture_output=True, check=False)
        self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("existing installation owner", run.stderr)
        self.assertEqual(before, self.snapshot())

    def test_all_mode_checks_codex_conflict_before_claude_or_git_writes(self) -> None:
        self.register()
        before = self.snapshot()
        run = subprocess.run(["bash", str(ROOT / "setup.sh"), "--all"],
                             env=self.env(), cwd=self.base, text=True, capture_output=True, check=False)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("existing installation owner", run.stderr)
        self.assertEqual(before, self.snapshot())

    def test_direct_merge_conflict_preserves_hook_bytes_and_backup(self) -> None:
        hooks = self.codex / "hooks.json"
        hooks.write_text('{"hooks":{},"personal":true}\n')
        self.register()
        before = self.snapshot()
        run = subprocess.run([sys.executable, "-B", str(ROOT / "adapters/codex/merge-hooks.py"),
                              str(ROOT / "adapters/codex/hooks.json.template"), str(ROOT), str(hooks)],
                             env=self.env(), text=True, capture_output=True, check=False)
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(before, self.snapshot())

    def test_installation_lock_is_thread_reentrant_and_serializes_threads(self) -> None:
        events = []
        acquired, release = threading.Event(), threading.Event()
        def first() -> None:
            with ownership.installation_lock(self.codex), ownership.installation_lock(self.codex):
                events.append("first")
                acquired.set()
                release.wait(3)
        def second() -> None:
            acquired.wait(3)
            with ownership.installation_lock(self.codex):
                events.append("second")
        a, b = threading.Thread(target=first), threading.Thread(target=second)
        a.start()
        b.start()
        self.assertTrue(acquired.wait(3))
        time.sleep(0.05)
        self.assertEqual(events, ["first"])
        release.set()
        a.join(3)
        b.join(3)
        self.assertEqual(events, ["first", "second"])

    def test_installation_lock_blocks_other_process_and_rejects_symlink(self) -> None:
        command = [sys.executable, "-B", str(ROOT / "core/infra/install_ownership.py"),
                   "lock-probe", "--codex-home", str(self.codex), "--timeout", "0.05"]
        with ownership.installation_lock(self.codex):
            run = subprocess.run(command, env=self.env(), capture_output=True, text=True, check=False)
        self.assertNotEqual(run.returncode, 0)
        lock = self.codex / ownership.LOCK_NAME
        lock.unlink()
        lock.symlink_to(self.private / "wrong")
        with self.assertRaises(ownership.OwnershipError), ownership.installation_lock(self.codex):
            self.fail("symlink lock accepted")

    def test_locked_setup_wrapper_does_not_deadlock_nested_merge(self) -> None:
        run = subprocess.run(["bash", str(ROOT / "setup.sh"), "--codex"], env=self.env(),
                             cwd=self.base, text=True, capture_output=True, timeout=20, check=False)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertTrue((self.codex / "hooks.json").is_file())
        self.assertTrue((self.codex / "config.toml").is_file())

    def test_replaced_lock_is_rejected_before_protected_body(self) -> None:
        real_flock = ownership.fcntl.flock
        def replace_after_lock(fd: int, mode: int) -> None:
            result = real_flock(fd, mode)
            lock = self.codex / ownership.LOCK_NAME
            lock.unlink()
            lock.write_text("replacement")
            return result
        with patch.object(ownership.fcntl, "flock", side_effect=replace_after_lock), \
                self.assertRaises(ownership.OwnershipError), ownership.installation_lock(self.codex):
            self.fail("replaced coordinator lock accepted")

    def test_config_path_override_does_not_bypass_shared_owner(self) -> None:
        self.register()
        before = self.snapshot()
        env = {**self.env(), "CODEX_CONFIG": str(self.home / "other/config.toml")}
        run = subprocess.run(["bash", str(ROOT / "setup.sh"), "--codex"], env=env,
                             cwd=self.base, text=True, capture_output=True, timeout=20, check=False)
        self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("existing installation owner", run.stderr)
        self.assertEqual(before, self.snapshot())

    def test_instruction_sync_cannot_overwrite_owned_instruction_block(self) -> None:
        self.register()
        before = self.snapshot()
        run = subprocess.run(["bash", str(ROOT / "setup.sh"), "--instructions-only"],
                             env=self.env(), cwd=self.base, text=True, capture_output=True, check=False)
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(before, self.snapshot())

    def test_direct_merge_rejects_final_symlink_and_dangling_symlink(self) -> None:
        self.register()
        managed = self.codex / "hooks.json"
        managed.write_text('{"hooks":{},"private":true}\n')
        alias_dir = self.home / "alias"
        alias_dir.mkdir()
        alias = alias_dir / "hooks.json"
        for destination in [managed, self.codex / "missing.json"]:
            with self.subTest(destination=destination):
                alias.symlink_to(destination)
                before = self.snapshot()
                run = subprocess.run([sys.executable, "-B", str(ROOT / "adapters/codex/merge-hooks.py"),
                                      str(ROOT / "adapters/codex/hooks.json.template"), str(ROOT), str(alias)],
                                     env=self.env(), text=True, capture_output=True, check=False)
                self.assertNotEqual(run.returncode, 0)
                self.assertEqual(before, self.snapshot())
                alias.unlink()

    def test_direct_merge_rejects_backup_symlink_before_writing(self) -> None:
        self.register()
        managed = self.codex / "hooks.json"
        managed.write_text('{"hooks":{},"private":true}\n')
        alias_dir = self.home / "alias"
        alias_dir.mkdir()
        alias = alias_dir / "hooks.json"
        alias.write_text('{"hooks":{},"unmanaged":true}\n')
        alias.with_suffix(".json.bak").symlink_to(managed)
        before = self.snapshot()
        run = subprocess.run([sys.executable, "-B", str(ROOT / "adapters/codex/merge-hooks.py"),
                              str(ROOT / "adapters/codex/hooks.json.template"), str(ROOT), str(alias)],
                             env=self.env(), text=True, capture_output=True, check=False)
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(before, self.snapshot())

    def test_setup_rejects_native_config_symlink_before_any_write(self) -> None:
        managed = self.base / "managed"
        managed.mkdir()
        private_config = managed / "config.toml"
        private_config.write_text("model='personal'\n")
        alias = self.codex / "config.toml"
        for destination in [private_config, managed / "missing.toml"]:
            with self.subTest(destination=destination):
                alias.symlink_to(destination)
                before = self.snapshot()
                run = subprocess.run(["bash", str(ROOT / "setup.sh"), "--codex"], env=self.env(),
                                     cwd=self.base, text=True, capture_output=True, timeout=20, check=False)
                self.assertNotEqual(run.returncode, 0)
                self.assertEqual(before, self.snapshot())
                self.assertEqual(private_config.read_text(), "model='personal'\n")
                self.assertFalse((managed / "missing.toml").exists())
                alias.unlink()

    def test_setup_rejects_secondary_profile_symlink_before_config_write(self) -> None:
        private_config = self.private / "profile.toml"
        private_config.write_text("private profile\n")
        (self.codex / "config.toml").write_text("model='personal'\n")
        (self.codex / "quick.config.toml").symlink_to(private_config)
        before = self.snapshot()
        run = subprocess.run(["bash", str(ROOT / "setup.sh"), "--codex"], env=self.env(),
                             cwd=self.base, text=True, capture_output=True, timeout=20, check=False)
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(private_config.read_text(), "private profile\n")

    def test_custom_config_plugin_enablement_prevents_setup_replacement(self) -> None:
        custom = self.codex / "custom.toml"
        custom.write_text('[plugins."agent-harness@agent"]\nenabled=true\n')
        before = self.snapshot()
        run = subprocess.run(["bash", str(ROOT / "setup.sh"), "--codex"],
                             env={**self.env(), "CODEX_CONFIG": str(custom)}, cwd=self.base,
                             text=True, capture_output=True, timeout=20, check=False)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("plugin", run.stderr)
        self.assertEqual(before, self.snapshot())

    def test_file_fingerprint_frames_bytes_separately_from_directory_rows(self) -> None:
        split = self.private / "split"
        joined = self.private / "joined"
        split.mkdir()
        joined.mkdir()
        (split / "a").write_bytes(b"")
        (split / "b").write_bytes(b"changed payload")
        (joined / "a").write_bytes(ownership.canonical_bytes(["./b", "file", 0o644]) + b"\0changed payload")
        self.assertNotEqual(ownership.fingerprint(split), ownership.fingerprint(joined))

    def test_setup_rejects_hardlinked_config_before_any_write(self) -> None:
        private_config = self.private / "config.toml"
        private_config.write_text("model='private'\n")
        os.link(private_config, self.codex / "config.toml")
        before = self.snapshot()
        run = subprocess.run(["bash", str(ROOT / "setup.sh"), "--codex"], env=self.env(),
                             cwd=self.base, text=True, capture_output=True, timeout=20, check=False)
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(private_config.read_text(), "model='private'\n")

    def test_direct_merge_rejects_hardlink_malformed_and_special_targets(self) -> None:
        managed = self.private / "hooks.json"
        managed.write_text('{"hooks":{},"private":true}\n')
        alias_dir = self.home / "alias"
        alias_dir.mkdir()
        alias = alias_dir / "hooks.json"
        for kind in ("hardlink", "malformed", "fifo"):
            with self.subTest(kind=kind):
                if kind == "hardlink":
                    os.link(managed, alias)
                elif kind == "malformed":
                    alias.write_text("{invalid JSON")
                else:
                    os.mkfifo(alias)
                before = self.snapshot()
                try:
                    run = subprocess.run([sys.executable, "-B", str(ROOT / "adapters/codex/merge-hooks.py"),
                                          str(ROOT / "adapters/codex/hooks.json.template"), str(ROOT), str(alias)],
                                         env=self.env(), text=True, capture_output=True, timeout=3, check=False)
                    self.assertNotEqual(run.returncode, 0)
                    self.assertEqual(before, self.snapshot())
                    self.assertEqual(managed.read_text(), '{"hooks":{},"private":true}\n')
                finally:
                    alias.unlink(missing_ok=True)

    def test_protected_body_oserror_keeps_its_identity(self) -> None:
        failure = OSError("profile callback failed")
        with self.assertRaises(OSError) as caught, ownership.installation_lock(self.codex):
            raise failure
        self.assertIs(caught.exception, failure)

    @unittest.skipUnless(hasattr(os, "fork"), "requires fork")
    def test_fork_child_cannot_reenter_parent_coordinator(self) -> None:
        read_fd, write_fd = os.pipe()
        with ownership.installation_lock(self.codex):
            pid = os.fork()
            if pid == 0:
                os.close(read_fd)
                result = b"entered"
                try:
                    with ownership.installation_lock(self.codex, timeout=0.05):
                        pass
                except ownership.OwnershipError:
                    result = b"blocked"
                os.write(write_fd, result)
                os._exit(0)
            os.close(write_fd)
            result = os.read(read_fd, 100)
            os.close(read_fd)
            os.waitpid(pid, 0)
        self.assertEqual(result, b"blocked")

    @unittest.skipUnless(hasattr(os, "fork"), "requires fork")
    def test_fork_child_closes_exec_lease_before_new_lock_acquisition(self) -> None:
        lock = self.codex / ownership.LOCK_NAME
        inherited = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
        ownership.fcntl.flock(inherited, ownership.fcntl.LOCK_EX)
        go_read, go_write = os.pipe()
        result_read, result_write = os.pipe()
        leases = {"AGENT_INSTALL_LOCK_LEASES": json.dumps({str(self.codex): inherited})}
        with patch.dict(os.environ, leases):
            pid = os.fork()
            if pid == 0:
                os.close(go_write)
                os.close(result_read)
                os.read(go_read, 1)
                result = b"blocked"
                try:
                    with ownership.installation_lock(self.codex, timeout=0.2):
                        result = b"entered"
                except ownership.OwnershipError:
                    pass
                os.write(result_write, result)
                os._exit(0)
            os.close(go_read)
            os.close(result_write)
            os.close(inherited)
            os.write(go_write, b"g")
            os.close(go_write)
            result = os.read(result_read, 100)
            os.close(result_read)
            os.waitpid(pid, 0)
        self.assertEqual(result, b"entered")


if __name__ == "__main__":
    unittest.main(verbosity=2)
