#!/usr/bin/env python3
"""Behavioral tests for the private-config Codex skill projection boundary."""
from __future__ import annotations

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
MODULE = ROOT / "adapters/codex/workflow_sync.py"
spec = importlib.util.spec_from_file_location("workflow_sync", MODULE)
workflow = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = workflow
spec.loader.exec_module(workflow)


class WorkflowSyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.source = self.base / "harness/skills/demo"
        self.source.mkdir(parents=True)
        (self.source / "SKILL.md").write_text(
            "---\nname: demo\ndescription: |\n  A useful skill.\nlicense: MIT\n---\n\n"
            "Run ${CLAUDE_PLUGIN_ROOT}/core/check.py and ${AGENT_HARNESS_ROOT}/verify.\n",
            encoding="utf-8",
        )
        (self.source / "references").mkdir()
        (self.source / "references/guide.md").write_text("Original reference.\n")
        self.config = {
            "skills_dir": str(self.base / "installed"),
            "state_dir": str(self.base / "state"),
            "harness_root": str(self.base / "harness"),
            "skills": [{"name": "demo", "source": str(self.source),
                        "package_root": str(self.base / "harness")}],
        }

    def target(self, name="demo"):
        return Path(self.config["skills_dir"]) / name

    def run_mode(self, mode="sync", **kwargs):
        return workflow.run(self.config, mode=mode, **kwargs)

    def test_check_and_dry_run_do_not_create_any_install_state(self):
        before = workflow.fingerprint(self.base)
        self.assertEqual(self.run_mode("check")["status"], "outdated")
        self.assertEqual(self.run_mode(dry_run=True)["status"], "outdated")
        self.assertEqual(workflow.fingerprint(self.base), before)

    def test_package_roots_frontmatter_and_resources(self):
        result = self.run_mode()
        self.assertEqual(result["status"], "updated")
        text = (self.target() / "SKILL.md").read_text()
        self.assertIn('description: "A useful skill.\\n"\nlicense: MIT', text)
        self.assertIn(str(self.base / "harness/core/check.py"), text)
        self.assertNotIn("${CLAUDE_PLUGIN_ROOT}", text)
        self.assertEqual((self.target() / "references/guide.md").read_text(),
                         "Original reference.\n")
        self.assertTrue((self.target() / "references").is_symlink())
        manifest = json.loads((self.base / "state/manifest.json").read_text())
        self.assertIn("source_hash", manifest["skills"]["demo"])
        self.assertIn("render_hash", manifest["skills"]["demo"])

    def test_core_and_extras_have_distinct_package_roots(self):
        extra = self.base / "harness/extras/skills/extra"
        extra.mkdir(parents=True)
        (extra / "SKILL.md").write_text(
            "---\nname: extra\ndescription: Extra.\n---\n"
            "${CLAUDE_PLUGIN_ROOT}/scripts/helper.sh\n"
        )
        self.config["skills"].append({"name": "extra", "source": str(extra),
                                      "package_root": str(extra.parents[1])})
        self.run_mode()
        self.assertIn(str(self.base / "harness/extras/scripts/helper.sh"),
                      (self.target("extra") / "SKILL.md").read_text())

    def test_second_sync_is_byte_identical_and_source_edit_refreshes(self):
        self.run_mode()
        before = workflow.fingerprint(self.base / "state")
        link = os.readlink(self.target())
        self.assertEqual(self.run_mode()["status"], "current")
        self.assertEqual(before, workflow.fingerprint(self.base / "state"))
        with (self.source / "SKILL.md").open("a") as stream:
            stream.write("New source instruction.\n")
        self.assertEqual(self.run_mode("doctor")["status"], "outdated")
        self.assertEqual(self.run_mode()["status"], "updated")
        self.assertNotEqual(link, os.readlink(self.target()))
        self.assertIn("New source instruction.", (self.target() / "SKILL.md").read_text())

    def test_user_directory_is_never_overwritten(self):
        self.target().mkdir(parents=True)
        (self.target() / "mine.txt").write_text("Keep this.")
        before = workflow.fingerprint(self.target())
        self.assertEqual(self.run_mode()["status"], "conflict")
        self.assertEqual(workflow.fingerprint(self.target()), before)
        self.assertFalse((self.base / "state/manifest.json").exists())

    def test_unknown_target_symlink_is_not_followed(self):
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "SKILL.md").write_text("Unrelated.")
        self.target().parent.mkdir()
        self.target().symlink_to(outside, target_is_directory=True)
        before = workflow.fingerprint(outside)
        self.assertEqual(self.run_mode()["status"], "conflict")
        self.assertEqual(workflow.fingerprint(outside), before)
        self.assertEqual(self.target().resolve(), outside)

    def test_adoption_requires_exact_fingerprint_and_rollback_restores_original(self):
        self.target().parent.mkdir()
        self.target().symlink_to(self.source, target_is_directory=True)
        original = workflow.fingerprint(self.target())
        self.config["adopt_paths"] = {str(self.target()): "sha256:wrong"}
        self.assertEqual(self.run_mode()["status"], "conflict")
        self.config["adopt_paths"][str(self.target())] = original
        self.assertEqual(self.run_mode()["status"], "updated")
        self.assertNotEqual(self.target().resolve(), self.source)
        self.assertEqual(self.run_mode("rollback")["status"], "rolled_back")
        self.assertEqual(workflow.fingerprint(self.target()), original)

    def test_manually_edited_managed_generation_is_preserved(self):
        self.run_mode()
        (self.target() / "SKILL.md").write_text("User edit.\n")
        before = workflow.fingerprint(self.target().resolve())
        self.assertEqual(self.run_mode()["status"], "conflict")
        self.assertEqual(workflow.fingerprint(self.target().resolve()), before)

    def test_bad_second_source_leaves_last_good_install_untouched(self):
        self.run_mode()
        before = workflow.fingerprint(self.base / "state")
        original = os.readlink(self.target())
        self.config["skills"].append({"name": "broken", "source": str(self.base / "gone"),
                                      "package_root": str(self.base / "harness")})
        self.assertEqual(self.run_mode()["status"], "error")
        self.assertEqual(os.readlink(self.target()), original)
        self.assertEqual(workflow.fingerprint(self.base / "state"), before)

    def test_override_description_tools_and_implicit_policy(self):
        override = self.base / "override.md"
        override.write_text("Use Agent tool at ${CLAUDE_PLUGIN_ROOT}.\n")
        (self.source / "agents").mkdir()
        (self.source / "agents/openai.yaml").write_text(
            'interface:\n  display_name: "Demo"\npolicy:\n  allow_implicit_invocation: true\n'
        )
        self.config["skills"][0].update({
            "body_override": str(override), "description": "Specific: Codex description.",
            "prefix": "Runtime prefix.", "suffix": "Runtime suffix.", "implicit": False,
        })
        self.config["replacements"] = {"Agent tool": "native spawn tool"}
        self.assertEqual(self.run_mode()["status"], "updated")
        text = (self.target() / "SKILL.md").read_text()
        self.assertIn('description: "Specific: Codex description."', text)
        self.assertIn("native spawn tool", text)
        self.assertNotIn("Run ", text)
        self.assertIn("Runtime prefix.", text)
        self.assertIn("Runtime suffix.", text)
        metadata = (self.target() / "agents/openai.yaml").read_text()
        self.assertIn('display_name: "Demo"', metadata)
        self.assertIn("allow_implicit_invocation: false", metadata)
        self.assertEqual(metadata.count("allow_implicit_invocation"), 1)

    def test_symlinked_install_root_is_rejected_without_touching_outside(self):
        outside = self.base / "outside"
        outside.mkdir()
        Path(self.config["skills_dir"]).symlink_to(outside, target_is_directory=True)
        self.assertEqual(self.run_mode()["status"], "error")
        self.assertEqual(list(outside.iterdir()), [])

    def test_skill_name_cannot_escape_install_directory(self):
        self.config["skills"][0]["name"] = "../escape"
        self.assertEqual(self.run_mode()["status"], "error")
        self.assertFalse((self.base / "state").exists())

    def test_removed_skill_is_removed_only_when_owned_and_can_be_rolled_back(self):
        self.run_mode()
        self.config["skills"] = []
        self.assertEqual(self.run_mode()["status"], "updated")
        self.assertFalse(self.target().exists())
        self.assertEqual(self.run_mode("rollback")["status"], "rolled_back")
        self.assertTrue((self.target() / "SKILL.md").exists())

    def test_failure_during_pointer_update_restores_all_old_pointers(self):
        self.run_mode()
        before = os.readlink(self.target())
        (self.source / "SKILL.md").write_text(
            "---\nname: demo\ndescription: New.\n---\nChanged.\n"
        )
        real_atomic = workflow._atomic_json

        def fail_manifest_once(path, data):
            if path.name == "manifest.json" and data["skills"]["demo"]["render_hash"] != "fail":
                raise OSError("Injected manifest failure")
            return real_atomic(path, data)

        with patch.object(workflow, "_atomic_json", side_effect=fail_manifest_once):
            self.assertEqual(self.run_mode()["status"], "error")
        self.assertEqual(os.readlink(self.target()), before)
        self.assertEqual(self.run_mode("doctor")["status"], "outdated")

    def test_cli_hook_emits_only_valid_context_when_needed(self):
        config_path = self.base / "config.json"
        config_path.write_text(json.dumps(self.config))
        argv = [sys.executable, str(MODULE), "sync", "--config", str(config_path), "--hook"]
        first = subprocess.run(argv, capture_output=True, text=True, check=False)
        self.assertEqual(first.returncode, 0, first.stderr)
        payload = json.loads(first.stdout)
        self.assertEqual(payload["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertIn("additionalContext", payload["hookSpecificOutput"])
        second = subprocess.run(argv, capture_output=True, text=True, check=False)
        self.assertEqual(second.returncode, 0)
        self.assertEqual(json.loads(second.stdout), {})

    def test_crash_recovery_restores_then_installs_without_following_foreign_paths(self):
        self.run_mode()
        original = os.readlink(self.target())
        with (self.source / "SKILL.md").open("a") as stream:
            stream.write("Updated before interruption.\n")
        real_pointer = workflow._pointer

        def crash_after_pointer(*args):
            real_pointer(*args)
            raise KeyboardInterrupt()

        with patch.object(workflow, "_pointer", side_effect=crash_after_pointer), self.assertRaises(KeyboardInterrupt):
            self.run_mode()
        self.assertNotEqual(os.readlink(self.target()), original)
        before = workflow.fingerprint(self.base / "state")
        self.assertEqual(self.run_mode("doctor")["status"], "error")
        self.assertEqual(workflow.fingerprint(self.base / "state"), before)
        self.assertEqual(self.run_mode()["status"], "updated")
        self.assertFalse((self.base / "state/pending.json").exists())
        self.assertIn("Updated before interruption.", (self.target() / "SKILL.md").read_text())

    def test_tampered_adopted_backup_is_not_restored(self):
        self.target().mkdir(parents=True)
        (self.target() / "mine.md").write_text("Original.\n")
        self.config["adopt_paths"] = {str(self.target()): workflow.fingerprint(self.target())}
        self.run_mode()
        manifest = json.loads((self.base / "state/manifest.json").read_text())
        saved = Path(manifest["last_backup"]) / "adopted/demo/mine.md"
        saved.write_text("Tampered.\n")
        before = os.readlink(self.target())
        self.assertEqual(self.run_mode("rollback")["status"], "error")
        self.assertEqual(os.readlink(self.target()), before)

    def test_parallel_syncs_share_one_lock_and_one_generation(self):
        path = self.base / "config.json"
        path.write_text(json.dumps(self.config))
        argv = [sys.executable, str(MODULE), "sync", "--config", str(path)]
        processes = [subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                     for _ in range(2)]
        results = []
        for process in processes:
            stdout, stderr = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 0, stderr)
            results.append(json.loads(stdout)["status"])
        self.assertCountEqual(results, ["updated", "current"])
        self.assertEqual(len(list((self.base / "state/backups").iterdir())), 1)

    def test_override_can_choose_its_own_relative_resource_directory(self):
        resources = self.base / "override"
        resources.mkdir()
        (resources / "support.md").write_text("Override resource.\n")
        (resources / "body.md").write_text("Read [support](support.md).\n")
        self.config["skills"][0].update({"body_override": str(resources / "body.md"),
                                          "resources_dir": str(resources)})
        self.run_mode()
        self.assertEqual((self.target() / "support.md").read_text(), "Override resource.\n")

    def test_explicit_alias_changes_name_but_keeps_trigger_description(self):
        self.config["skills"][0]["name"] = "portable-name"
        self.run_mode()
        text = (self.target("portable-name") / "SKILL.md").read_text()
        self.assertIn('name: "portable-name"', text)
        self.assertIn('description: "A useful skill.\\n"', text)

    def test_interrupted_rollback_can_be_resumed_without_rolling_back_twice(self):
        self.run_mode()
        first = os.readlink(self.target())
        with (self.source / "SKILL.md").open("a") as stream:
            stream.write("Second generation.\n")
        self.run_mode()
        real_atomic = workflow._atomic_json

        def fail_manifest(path, data):
            if path.name == "manifest.json":
                raise OSError("Injected rollback failure")
            return real_atomic(path, data)

        with patch.object(workflow, "_atomic_json", side_effect=fail_manifest):
            failed = self.run_mode("rollback")
        self.assertEqual(failed["status"], "error")
        self.assertFalse(failed["last_good_preserved"])
        result = self.run_mode("rollback")
        self.assertEqual(result["status"], "rolled_back")
        self.assertTrue(result["recovered"])
        self.assertEqual(os.readlink(self.target()), first)
        self.assertFalse((self.base / "state/pending.json").exists())

    def dynamic_roots(self):
        self.config["source_roots"] = [{"path": str(self.source.parent),
                                        "package_root": str(self.base / "harness"),
                                        "defaults": {"prefix": "Source: ${SKILL_SOURCE}", "implicit": True}}]

    def test_dynamic_root_new_skill_is_discovered_and_deleted_skill_is_removed(self):
        self.dynamic_roots()
        self.run_mode()
        added = self.source.parent / "new-skill"
        added.mkdir()
        (added / "SKILL.md").write_text("---\nname: new-skill\ndescription: Newly added.\n---\nNew source.\n")
        self.assertEqual(self.run_mode()["status"], "updated")
        self.assertTrue((self.target("new-skill") / "SKILL.md").is_file())
        (self.source / "SKILL.md").unlink()
        self.assertEqual(self.run_mode()["status"], "updated")
        self.assertFalse(self.target().exists())
        self.assertTrue((self.target("new-skill") / "SKILL.md").is_file())

    def test_dynamic_symlink_retarget_refreshes_body_resources_and_binding(self):
        self.dynamic_roots()
        alias = self.source.parent / "alias"
        alias.symlink_to(self.source, target_is_directory=True)
        self.config["skills"] = []
        self.run_mode()
        replacement = self.base / "replacement"
        replacement.mkdir()
        (replacement / "SKILL.md").write_text("---\nname: alias\ndescription: Changed target.\n---\nNew target body.\n")
        (replacement / "asset.txt").write_text("New target resource.\n")
        alias.unlink()
        alias.symlink_to(replacement, target_is_directory=True)
        self.assertEqual(self.run_mode()["status"], "updated")
        text = (self.target("alias") / "SKILL.md").read_text()
        self.assertIn("New target body.", text)
        self.assertIn(str(replacement / "SKILL.md"), text)
        self.assertEqual((self.target("alias") / "asset.txt").read_text(), "New target resource.\n")

    def test_dynamic_duplicate_names_preserve_last_good_install(self):
        self.dynamic_roots()
        self.run_mode()
        original = os.readlink(self.target())
        other = self.base / "other"
        (other / "demo").mkdir(parents=True)
        (other / "demo/SKILL.md").write_text("---\nname: demo\ndescription: Ambiguous.\n---\nOther.\n")
        self.config["source_roots"].append({"path": str(other), "package_root": None})
        self.assertEqual(self.run_mode()["status"], "error")
        self.assertEqual(os.readlink(self.target()), original)

    def test_dynamic_explicit_runtime_overrides_do_not_pin_old_source_bindings(self):
        self.dynamic_roots()
        self.config["skills"][0]["source"] = str(self.base / "stale-source/SKILL.md")
        self.config["skills"][0]["resources_dir"] = str(self.base / "stale-source")
        self.config["skills"][0]["implicit"] = False
        self.config["skill_overrides"] = {"demo": {"description": "Runtime description."}}
        self.assertEqual(self.run_mode()["status"], "updated")
        self.assertIn('description: "Runtime description."', (self.target() / "SKILL.md").read_text())
        self.assertEqual((self.target() / "references/guide.md").read_text(), "Original reference.\n")
        self.assertIn("allow_implicit_invocation: false", (self.target() / "agents/openai.yaml").read_text())

    def test_interpolated_package_paths_reject_shell_metacharacters_without_mutation(self):
        self.run_mode()
        original = os.readlink(self.target())
        before = workflow.fingerprint(self.base / "state")
        for char in ['"', '`', '$', '\\', '\n']:
            with self.subTest(character=repr(char)):
                package = self.base / ("unsafe" + char + "package")
                package.mkdir()
                self.config["skills"][0]["package_root"] = str(package)
                self.assertEqual(self.run_mode()["status"], "error")
                self.assertEqual(os.readlink(self.target()), original)
                self.assertEqual(workflow.fingerprint(self.base / "state"), before)

    def test_dynamic_symlink_target_with_unsafe_binding_is_refused(self):
        self.dynamic_roots()
        self.run_mode()
        original = os.readlink(self.target())
        replacement = self.base / 'unsafe$source'
        replacement.mkdir()
        (replacement / "SKILL.md").write_text("---\nname: alias\ndescription: Unsafe path.\n---\nBody.\n")
        (self.source.parent / "alias").symlink_to(replacement, target_is_directory=True)
        self.assertEqual(self.run_mode()["status"], "error")
        self.assertEqual(os.readlink(self.target()), original)
        self.assertFalse(self.target("alias").exists())

    def test_interpolated_paths_keep_spaces_and_unicode_supported(self):
        package = self.base / "안전한 패키지"
        package.mkdir()
        self.config["skills"][0]["package_root"] = str(package)
        self.assertEqual(self.run_mode()["status"], "updated")
        self.assertIn(str(package), (self.target() / "SKILL.md").read_text())

    def test_source_description_is_normalized_without_losing_inner_apostrophes(self):
        source = ("---\nname: demo\ndescription: 'Read the 'next action' first.'\n"
                  "metadata:\n  version: 2\nlicense: MIT\n---\n\nPreserve this procedure.\n")
        (self.source / "SKILL.md").write_text(source)
        self.assertEqual(self.run_mode()["status"], "updated")
        text = (self.target() / "SKILL.md").read_text()
        self.assertIn('name: "demo"', text)
        self.assertIn('description: "Read the \'next action\' first."', text)
        self.assertIn("metadata:\n  version: 2\nlicense: MIT", text)
        self.assertIn("Preserve this procedure.", text)
        try:
            import yaml
        except ImportError:
            yaml = None
        if yaml:
            self.assertEqual(yaml.safe_load(text.split("---", 2)[1])["description"],
                             "Read the 'next action' first.")
        self.assertEqual((self.source / "SKILL.md").read_text(), source)

    def test_description_inline_and_block_scalars_keep_their_meaning(self):
        cases = [
            ('"Use \\"quoted\\" words."', 'Use "quoted" words.'),
            ("'Use ''quoted'' words.'", "Use 'quoted' words."),
            ("|\n  First line.\n  Second line.", "First line.\nSecond line.\n"),
            (">-\n  First line.\n  Second line.", "First line. Second line."),
            ("Plain unquoted description.", "Plain unquoted description."),
        ]
        for scalar, expected in cases:
            with self.subTest(scalar=scalar):
                (self.source / "SKILL.md").write_text(
                    f"---\nname: demo\ndescription: {scalar}\nlicense: MIT\n---\nProcedure.\n"
                )
                self.assertEqual(self.run_mode()["status"], "updated")
                text = (self.target() / "SKILL.md").read_text()
                line = next(line for line in text.splitlines() if line.startswith("description:"))
                self.assertEqual(json.loads(line.split(":", 1)[1]), expected)

    def test_package_and_vcs_controls_are_not_exposed_as_skill_resources(self):
        for directory in [".git", ".hg", ".svn", ".github", ".claude-plugin", ".codex-plugin", ".agents", "hooks"]:
            target = self.source / directory
            target.mkdir()
            (target / "plugin.json").write_text('{"name":"unintended-plugin"}')
        for name in ["plugin.json", ".mcp.json", "mcp.json", "hooks.json"]:
            (self.source / name).write_text('{"fixture":"package control"}')
        (self.source / "LICENSE").write_text("MIT fixture.\n")
        (self.source / "SOURCE.md").write_text("Origin.\n")
        (self.source / "scripts").mkdir()
        (self.source / "scripts/check.py").write_text("# ordinary skill helper\n")
        self.assertEqual(self.run_mode()["status"], "updated")
        for name in [".git", ".hg", ".svn", ".github", ".claude-plugin", ".codex-plugin", ".agents", "hooks",
                     "plugin.json", ".mcp.json", "mcp.json", "hooks.json"]:
            self.assertFalse(os.path.lexists(self.target() / name), name)
        self.assertEqual((self.target() / "LICENSE").read_text(), "MIT fixture.\n")
        self.assertEqual((self.target() / "SOURCE.md").read_text(), "Origin.\n")
        self.assertTrue((self.target() / "scripts/check.py").is_file())

    def test_legacy_frontmatter_hints_move_to_body_without_losing_tool_contract(self):
        original = ("---\nname: demo\ndescription: Native-compatible fixture.\n"
                    "tools: Read, Grep, Glob, Agent\nwhen_to_use: |\n"
                    "  Only when a panel is requested.\n  Keep every review independent.\n"
                    "metadata:\n  version: 3\nlicense: MIT\n---\nOriginal procedure remains.\n")
        (self.source / "SKILL.md").write_text(original)
        for override in [False, True]:
            with self.subTest(body_override=override):
                if override:
                    path = self.base / "runtime-body.md"
                    path.write_text("Adapted native procedure remains.\n")
                    self.config["skills"][0]["body_override"] = str(path)
                self.assertEqual(self.run_mode()["status"], "updated")
                text = (self.target() / "SKILL.md").read_text()
                header, body = text.split("---", 2)[1:]
                self.assertNotIn("\ntools:", "\n" + header)
                self.assertNotIn("\nwhen_to_use:", "\n" + header)
                self.assertIn("metadata:\n  version: 3\nlicense: MIT", header)
                self.assertIn("tools: Read, Grep, Glob, Agent", body)
                self.assertIn("when_to_use: |\n  Only when a panel is requested.\n  Keep every review independent.", body)
                self.assertIn("do not configure a sandbox", body)
                self.assertIn("Adapted native procedure remains." if override else "Original procedure remains.", body)
                self.assertEqual((self.source / "SKILL.md").read_text(), original)

    def test_source_request_only_flag_overrides_generic_implicit_default(self):
        for flag, allowed in [("true", False), ("false", True)]:
            with self.subTest(source_flag=flag):
                original = f"---\nname: demo\ndescription: Request-only fixture.\ndisable-model-invocation: {flag}\n---\nOriginal procedure.\n"
                (self.source / "SKILL.md").write_text(original)
                self.config["skills"][0]["implicit"] = True
                self.assertEqual(self.run_mode()["status"], "updated")
                text = (self.target() / "SKILL.md").read_text()
                header, body = text.split("---", 2)[1:]
                self.assertNotIn("disable-model-invocation", header)
                self.assertIn("disable-model-invocation: " + flag, body)
                self.assertIn("allow_implicit_invocation: " + str(allowed).lower(),
                              (self.target() / "agents/openai.yaml").read_text())
                self.assertEqual((self.source / "SKILL.md").read_text(), original)

    def test_source_version_moves_into_metadata_without_overwriting_existing_metadata(self):
        cases = [("", '  version: "3.2"'),
                 ('metadata:\n  author: writer\n  version: "1.0"\n', '  source_version: "3.2"')]
        for metadata, expected in cases:
            with self.subTest(metadata=metadata):
                original = ('---\nname: demo\ndescription: Version fixture.\nversion: "3.2"\n' +
                            metadata + 'license: MIT\n---\nOriginal procedure.\n')
                (self.source / "SKILL.md").write_text(original)
                self.assertEqual(self.run_mode()["status"], "updated")
                text = (self.target() / "SKILL.md").read_text()
                header, body = text.split("---", 2)[1:]
                self.assertNotIn('\nversion:', header)
                self.assertIn(expected, header)
                if metadata:
                    self.assertIn('  author: writer\n  version: "1.0"', header)
                self.assertIn('version: "3.2"', body)
                self.assertEqual((self.source / "SKILL.md").read_text(), original)

    def test_description_angle_characters_change_only_routing_and_preserve_source_text(self):
        original_description = "Read <path> when count > 2; preserve a < b."
        (self.source / "SKILL.md").write_text(
            f"---\nname: demo\ndescription: {original_description}\n---\nOriginal procedure.\n"
        )
        self.assertEqual(self.run_mode()["status"], "updated")
        text = (self.target() / "SKILL.md").read_text()
        header, body = text.split("---", 2)[1:]
        self.assertNotIn("<", header)
        self.assertNotIn(">", header)
        self.assertIn("Read ‹path› when count › 2; preserve a ‹ b.", header)
        self.assertIn(original_description, body)
        self.assertIn("Original procedure.", body)


if __name__ == "__main__":
    unittest.main()
