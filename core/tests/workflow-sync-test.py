#!/usr/bin/env python3
"""Behavioral tests for the private-config Codex skill projection boundary."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import unquote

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

    def approve(self, name="demo"):
        held = next(item for item in self.run_mode("check")["held"] if item["name"] == name)
        evidence = self.base / "review.txt"
        evidence.write_text("Compared canonical procedure and native adaptation.\n")
        return workflow.review(self.config, skill=name, source_hash=held["source_hash"],
                               override_hash=held["override_hash"], evidence=evidence)

    def adapted(self):
        override = self.base / "override.md"
        override.write_text("Use ${SKILL_ROOT}/references/guide.md; source ${SKILL_SOURCE}.\n")
        self.config["skills"][0]["body_override"] = str(override)
        return override

    def legacy_install(self):
        config = workflow.load_config(self.config)
        render = workflow._legacy_render(config["skills"][0], config)
        with workflow._lock(config, write=True):
            entry = workflow._stage(config, render)
            workflow._pointer(self.target(), entry["generation"])
            workflow._atomic_json(self.base / "state/manifest.json",
                                  {"version": 1, "skills_dir": config["skills_dir"], "skills": {"demo": entry}})
        return entry

    def test_new_override_needs_review_and_approval_does_not_publish(self):
        self.adapted()
        result = self.run_mode()
        self.assertEqual(result["status"], "review_required")
        self.assertFalse(result["committed"])
        self.assertEqual(result["held"][0]["reason"], "unreviewed")
        self.assertFalse(self.target().exists())
        approval = self.approve()
        self.assertEqual(approval["status"], "reviewed")
        self.assertFalse(self.target().exists())
        installed = self.run_mode()
        self.assertEqual(installed["status"], "updated")
        self.assertTrue(installed["committed"])
        manifest_path = self.base / "state/manifest.json"
        manifest = json.loads(manifest_path.read_text())
        self.assertEqual(installed["transaction_id"], manifest["transaction_id"])
        import hashlib
        self.assertEqual(installed["manifest_hash"], hashlib.sha256(manifest_path.read_bytes()).hexdigest())

    def test_changed_override_is_held_while_ordinary_skill_updates(self):
        override = self.adapted()
        ordinary = self.source.parent / "ordinary"
        ordinary.mkdir()
        (ordinary / "SKILL.md").write_text("---\nname: ordinary\ndescription: Plain.\n---\nFirst.\n")
        self.config["skills"].append({"name": "ordinary", "source": str(ordinary),
                                      "package_root": str(self.base / "harness")})
        self.approve()
        self.run_mode()
        before = os.readlink(self.target())
        frozen_reference = (self.target() / "references/guide.md").read_text()
        override.write_text("Changed native procedure.\n")
        (self.source / "references/guide.md").write_text("Changed resource.\n")
        (ordinary / "SKILL.md").write_text("---\nname: ordinary\ndescription: Plain.\n---\nSecond.\n")
        result = self.run_mode()
        self.assertEqual(result["status"], "review_required")
        self.assertTrue(result["committed"])
        self.assertEqual(result["changed"], ["ordinary"])
        self.assertEqual([item["name"] for item in result["held"]], ["demo"])
        self.assertEqual(os.readlink(self.target()), before)
        self.assertEqual((self.target() / "references/guide.md").read_text(), frozen_reference)
        self.assertIn("Second.", (self.target("ordinary") / "SKILL.md").read_text())
        self.approve()
        self.assertEqual(os.readlink(self.target()), before)
        self.assertEqual(self.run_mode()["status"], "updated")
        self.assertIn("Changed native procedure.", (self.target() / "SKILL.md").read_text())

    def test_review_refuses_stale_hashes_without_changing_state(self):
        override = self.adapted()
        held = self.run_mode("check")["held"][0]
        evidence = self.base / "review.txt"
        evidence.write_text("Reviewed initial input pair.\n")
        override.write_text("Unreviewed concurrent replacement.\n")
        before = workflow.fingerprint(self.base)
        result = workflow.review(self.config, skill="demo", source_hash=held["source_hash"],
                                 override_hash=held["override_hash"], evidence=evidence)
        self.assertEqual(result["status"], "error")
        self.assertEqual(workflow.fingerprint(self.base), before)

    def test_deleted_dynamic_adapted_source_is_held_not_removed(self):
        self.adapted()
        self.dynamic_roots()
        self.approve()
        self.run_mode()
        before = os.readlink(self.target())
        (self.source / "SKILL.md").unlink()
        result = self.run_mode()
        self.assertEqual(result["status"], "review_required")
        self.assertEqual(result["held"][0]["reason"], "source_unavailable")
        self.assertEqual(result["removed"], [])
        self.assertEqual(os.readlink(self.target()), before)

    def test_review_required_cli_and_hook_have_distinct_exit_contracts(self):
        self.adapted()
        config_path = self.base / "config.json"
        config_path.write_text(json.dumps(self.config))
        argv = [sys.executable, str(MODULE), "sync", "--config", str(config_path)]
        result = subprocess.run(argv, capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "review_required")
        hook = subprocess.run([*argv, "--hook"], capture_output=True, text=True, check=False)
        self.assertEqual(hook.returncode, 0, hook.stderr)
        self.assertIn("demo", json.loads(hook.stdout)["hookSpecificOutput"]["additionalContext"])

    def test_matching_v1_install_is_promoted_without_inventing_review(self):
        self.adapted()
        legacy = self.legacy_install()
        result = self.run_mode()
        self.assertEqual(result["status"], "updated")
        manifest = json.loads((self.base / "state/manifest.json").read_text())
        provenance = manifest["skills"]["demo"]["provenance"]
        self.assertEqual(provenance["approval"]["kind"], "legacy_matching_install")
        self.assertEqual(provenance["approval"]["previous_render_hash"], legacy["render_hash"])
        (self.source / "references/guide.md").write_text("Later upstream change.\n")
        held = self.run_mode()["held"][0]
        self.assertTrue(held["last_good_content_verified"])
        self.assertEqual((self.target() / "references/guide.md").read_text(), "Original reference.\n")

    def test_changed_v1_install_cannot_claim_preserved_resource_bytes(self):
        self.adapted()
        self.legacy_install()
        old_pointer = os.readlink(self.target())
        (self.source / "references/guide.md").write_text("Changed before migration.\n")
        before = workflow.fingerprint(self.base / "state")
        result = self.run_mode()
        self.assertEqual(result["status"], "review_required")
        self.assertEqual(result["held"][0]["reason"], "baseline_unverified")
        self.assertFalse(result["held"][0]["last_good_content_verified"])
        self.assertEqual(os.readlink(self.target()), old_pointer)
        self.assertEqual(workflow.fingerprint(self.base / "state"), before)
        self.approve()
        self.assertEqual(self.run_mode()["status"], "updated")

    def test_adapted_binary_executable_and_internal_symlink_resources_are_frozen(self):
        self.adapted()
        script = self.source / "tool.bin"
        script.write_bytes(b"original\x00\xff")
        script.chmod(0o755)
        (self.source / "alias.bin").symlink_to("tool.bin")
        self.approve()
        self.run_mode()
        script.write_bytes(b"replacement\x00")
        result = self.run_mode()
        self.assertEqual(result["status"], "review_required")
        self.assertEqual((self.target() / "tool.bin").read_bytes(), b"original\x00\xff")
        self.assertEqual((self.target() / "alias.bin").read_bytes(), b"original\x00\xff")
        self.assertTrue((self.target() / "tool.bin").stat().st_mode & 0o111)

    def test_modified_reviewed_bundle_is_an_ownership_conflict(self):
        self.adapted()
        self.approve()
        self.run_mode()
        reference = self.target() / "references/guide.md"
        reference.chmod(0o600)
        reference.write_text("Unowned manual edit.\n")
        result = self.run_mode()
        self.assertEqual(result["status"], "conflict")
        self.assertIn("reviewed resource bundle changed", " ".join(result["conflicts"]))
        self.assertEqual(reference.read_text(), "Unowned manual edit.\n")

    def test_external_resource_alias_is_reported_and_not_implicitly_imported(self):
        self.adapted()
        outside = self.base / "outside.txt"
        outside.write_text("Do not silently import this external file.\n")
        (self.source / "external.txt").symlink_to(outside)
        self.legacy_install()
        before = os.readlink(self.target())
        held = self.run_mode()["held"][0]
        self.assertEqual(held["reason"], "external_dependency")
        self.assertFalse(held["last_good_content_verified"])
        self.assertTrue(held["external_dependencies"])
        self.approve()
        self.assertEqual(self.run_mode()["status"], "review_required")
        self.assertEqual(os.readlink(self.target()), before)
        self.assertFalse((self.base / "state/bundles").exists())
        closed = self.base / "closed-resources"
        closed.mkdir()
        (closed / "external.txt").write_text("Explicitly supplied replacement.\n")
        self.config["skills"][0]["resources_dir"] = str(closed)
        self.approve()
        self.assertEqual(self.run_mode()["status"], "updated")
        self.assertEqual((self.target() / "external.txt").read_text(), "Explicitly supplied replacement.\n")

    def test_partial_held_commit_rollback_restores_other_skill_and_keeps_reviewed_one(self):
        self.adapted()
        ordinary = self.source.parent / "ordinary"
        ordinary.mkdir()
        (ordinary / "SKILL.md").write_text("---\nname: ordinary\ndescription: Plain.\n---\nFirst.\n")
        self.config["skills"].append({"name": "ordinary", "source": str(ordinary),
                                      "package_root": str(self.base / "harness")})
        self.approve()
        self.run_mode()
        original = {name: os.readlink(self.target(name)) for name in ["demo", "ordinary"]}
        (self.source / "SKILL.md").write_text("---\nname: demo\ndescription: New upstream.\n---\nNew policy.\n")
        (ordinary / "SKILL.md").write_text("---\nname: ordinary\ndescription: Plain.\n---\nSecond.\n")
        self.assertTrue(self.run_mode()["committed"])
        rolled = self.run_mode("rollback")
        self.assertEqual(rolled["status"], "rolled_back")
        self.assertTrue(rolled["committed"])
        self.assertEqual({name: os.readlink(self.target(name)) for name in original}, original)
        self.assertEqual(self.run_mode("check")["status"], "review_required")

    def test_review_store_survives_publication_rollback_without_claiming_source_pin(self):
        override = self.adapted()
        self.approve()
        self.run_mode()
        override.write_text("Second reviewed adaptation.\n")
        self.approve()
        self.run_mode()
        self.run_mode("rollback")
        self.assertNotIn("Second reviewed", (self.target() / "SKILL.md").read_text())
        self.assertEqual(self.run_mode()["status"], "updated")
        self.assertIn("Second reviewed", (self.target() / "SKILL.md").read_text())

    def test_removing_override_does_not_silently_reenable_canonical_host_tools(self):
        self.adapted()
        self.approve()
        self.run_mode()
        before = os.readlink(self.target())
        self.config["skills"][0].pop("body_override")
        result = self.run_mode()
        self.assertEqual(result["status"], "review_required")
        self.assertEqual(result["held"][0]["reason"], "adaptation_removed")
        self.assertEqual(os.readlink(self.target()), before)

    def test_managed_mutators_take_install_lock_before_skill_lock(self):
        home = self.base / "codex"
        home.mkdir()
        (home / "agent-harness-installation.json").write_text("{}")
        self.config.update({"codex_home": str(home), "installation_id": "fixture-owner",
                            "installation_manifest": str(self.base / "owner.json")})
        events = []

        @contextmanager
        def installation_lock(path):
            self.assertEqual(path, str(home))
            events.append("install_enter")
            yield 123
            events.append("install_exit")

        def preflight(path, **kwargs):
            self.assertEqual(kwargs["installation_id"], "fixture-owner")
            events.append("preflight")

        real_lock = workflow._lock

        @contextmanager
        def skill_lock(config, *, write):
            events.append("skill_enter")
            with real_lock(config, write=write):
                yield

        module = SimpleNamespace(installation_lock=installation_lock, preflight=preflight)
        with patch.dict(sys.modules, {"install_ownership": module}), patch.object(workflow, "_lock", skill_lock):
            self.assertEqual(self.run_mode("check")["status"], "outdated")
            self.assertNotIn("install_enter", events)
            events.clear()
            self.assertEqual(self.run_mode()["status"], "updated")
        self.assertEqual(events[:2], ["install_enter", "preflight"])
        self.assertEqual(events[-1], "install_exit")
        self.assertGreater(events.index("skill_enter"), events.index("preflight"))

    def test_invalid_managed_receipt_blocks_sync_before_skill_writes(self):
        home = self.base / "codex"
        home.mkdir()
        (home / "agent-harness-installation.json").write_text("{}")
        self.config["codex_home"] = str(home)
        result = self.run_mode()
        self.assertEqual(result["status"], "error")
        self.assertFalse(self.target().exists())
        self.assertFalse((self.base / "state/manifest.json").exists())

    def test_corrupt_provenance_is_reported_without_a_native_traceback(self):
        self.run_mode()
        path = self.base / "state/manifest.json"
        manifest = json.loads(path.read_text())
        manifest["skills"]["demo"]["provenance"] = ["not", "a", "mapping"]
        path.write_text(json.dumps(manifest))
        result = self.run_mode()
        self.assertEqual(result["status"], "error")
        self.assertIn("provenance", " ".join(result["errors"]))

    def test_retargeted_adapted_alias_is_held_until_its_new_origin_is_reviewed(self):
        self.adapted()
        self.dynamic_roots()
        original = self.source
        alias = self.source.parent / "alias"
        alias.symlink_to(original, target_is_directory=True)
        self.config["skill_overrides"] = {"alias": {"body_override": self.config["skills"][0]["body_override"]}}
        self.approve()
        self.approve("alias")
        self.run_mode()
        before = os.readlink(self.target("alias"))
        replacement = self.base / "replacement"
        replacement.mkdir()
        (replacement / "SKILL.md").write_text((original / "SKILL.md").read_text())
        alias.unlink()
        alias.symlink_to(replacement, target_is_directory=True)
        held = self.run_mode()["held"]
        self.assertEqual([item["name"] for item in held], ["alias"])
        self.assertEqual(os.readlink(self.target("alias")), before)
        self.approve("alias")
        self.assertEqual(self.run_mode()["status"], "updated")
        self.assertNotEqual(os.readlink(self.target("alias")), before)

    def test_broken_adapted_alias_does_not_block_unaffected_skill_updates(self):
        self.dynamic_roots()
        alias = self.source.parent / "alias"
        replacement = self.base / "replacement"
        replacement.mkdir()
        (replacement / "SKILL.md").write_text("---\nname: alias\ndescription: Native.\n---\nSource.\n")
        alias.symlink_to(replacement, target_is_directory=True)
        override = self.base / "alias-override.md"
        override.write_text("Native alias procedure.\n")
        self.config["skill_overrides"] = {"alias": {"body_override": str(override)}}
        self.approve("alias")
        self.run_mode()
        (replacement / "SKILL.md").unlink()
        replacement.rmdir()
        (self.source / "SKILL.md").write_text("---\nname: demo\ndescription: Updated.\n---\nUnblocked.\n")
        result = self.run_mode()
        self.assertEqual(result["status"], "review_required")
        self.assertEqual(result["changed"], ["demo"])
        self.assertTrue(result["committed"])
        self.assertEqual(result["held"][0]["reason"], "source_unavailable")
        self.assertIn("Unblocked.", (self.target() / "SKILL.md").read_text())

    def test_review_rechecks_static_alias_origin_inside_its_lock(self):
        self.adapted()
        alias = self.base / "source-alias"
        alias.symlink_to(self.source, target_is_directory=True)
        self.config["skills"][0]["source"] = str(alias)
        held = self.run_mode("check")["held"][0]
        replacement = self.base / "replacement"
        replacement.mkdir()
        (replacement / "SKILL.md").write_text((self.source / "SKILL.md").read_text())
        evidence = self.base / "review.txt"
        evidence.write_text("Reviewed old alias origin.\n")
        real_lock = workflow._lock

        @contextmanager
        def retarget_before_lock(config, *, write):
            if write:
                alias.unlink()
                alias.symlink_to(replacement, target_is_directory=True)
            with real_lock(config, write=write):
                yield

        with patch.object(workflow, "_lock", retarget_before_lock):
            result = workflow.review(self.config, skill="demo", source_hash=held["source_hash"],
                                     override_hash=held["override_hash"], evidence=evidence)
        self.assertEqual(result["status"], "error")
        self.assertFalse((self.base / "state/reviews.json").exists())
        self.assertFalse(self.target().exists())

    def test_recovery_rejects_a_transaction_identity_mismatch(self):
        self.run_mode()
        with (self.source / "SKILL.md").open("a") as stream:
            stream.write("Second generation.\n")
        real_atomic = workflow._atomic_json

        def interrupt_after_manifest(path, data):
            real_atomic(path, data)
            if path.name == "manifest.json":
                raise KeyboardInterrupt("Simulated process interruption after publication")

        with patch.object(workflow, "_atomic_json", interrupt_after_manifest), self.assertRaises(KeyboardInterrupt):
            self.run_mode()
        pending = self.base / "state/pending.json"
        journal = json.loads(pending.read_text())
        manifest = json.loads((self.base / "state/manifest.json").read_text())
        self.assertEqual(journal["transaction_id"], manifest["transaction_id"])
        journal["transaction_id"] = "0" * 32
        pending.write_text(json.dumps(journal))
        before = os.readlink(self.target())
        result = self.run_mode()
        self.assertEqual(result["status"], "error")
        self.assertFalse(result["last_good_preserved"])
        self.assertEqual(os.readlink(self.target()), before)
        self.assertTrue(pending.exists())

    def test_source_edit_between_render_and_snapshot_never_claims_current(self):
        override = self.adapted()
        self.approve()
        self.run_mode()
        before = os.readlink(self.target())
        real_inputs = workflow._adapted_inputs

        def mutate_after_capture(item, config):
            result = real_inputs(item, config)
            override.write_text("Concurrent unreviewed replacement.\n")
            return result

        with patch.object(workflow, "_adapted_inputs", mutate_after_capture):
            result = self.run_mode("check")
        self.assertEqual(result["status"], "review_required")
        self.assertEqual(result["held"][0]["reason"], "source_unavailable")
        self.assertEqual(os.readlink(self.target()), before)

    def test_rollback_rejects_tampered_inactive_reviewed_bundle_before_publication(self):
        override = self.adapted()
        self.approve()
        self.run_mode()
        inactive = self.target().resolve() / "references/guide.md"
        override.write_text("Second reviewed adaptation.\n")
        self.approve()
        self.run_mode()
        before = os.readlink(self.target())
        manifest_before = (self.base / "state/manifest.json").read_bytes()
        inactive.chmod(0o600)
        inactive.write_text("Tampered inactive bundle.\n")
        result = self.run_mode("rollback")
        self.assertIn(result["status"], {"conflict", "error"})
        self.assertFalse(result["committed"])
        self.assertEqual(os.readlink(self.target()), before)
        self.assertEqual((self.base / "state/manifest.json").read_bytes(), manifest_before)

    def test_rollback_recovery_rejects_tampered_inactive_reviewed_bundle(self):
        override = self.adapted()
        self.approve()
        self.run_mode()
        inactive = self.target().resolve() / "references/guide.md"
        override.write_text("Second reviewed adaptation.\n")
        self.approve()
        self.run_mode()
        before = os.readlink(self.target())
        with patch.object(workflow, "_restore", side_effect=KeyboardInterrupt("Before pointer restore")), self.assertRaises(KeyboardInterrupt):
            self.run_mode("rollback")
        inactive.chmod(0o600)
        inactive.write_text("Tampered during interruption.\n")
        result = self.run_mode("rollback")
        self.assertEqual(result["status"], "error")
        self.assertFalse(result["committed"])
        self.assertEqual(os.readlink(self.target()), before)
        self.assertTrue((self.base / "state/pending.json").exists())

    def test_escaped_source_origin_links_open_the_frozen_reviewed_resource(self):
        for label in ["package%source", "package#source", "package space", "package한국%# space"]:
            with self.subTest(label=label):
                case = self.base / label
                source = case / "harness/skills/demo"
                source.mkdir(parents=True)
                (source / "SKILL.md").write_text("---\nname: demo\ndescription: Encoded source.\n---\nCanonical.\n")
                guide = source / "guide.md"
                guide.write_text("Reviewed resource.\n")
                override = source / "native.md"
                override.write_text('Read [guide](../demo/guide.md#section "A title").\n')
                config = {"skills_dir": str(case / "installed"), "state_dir": str(case / "state"),
                          "skills": [{"name": "demo", "source": str(source),
                                      "package_root": str(case / "harness"), "body_override": str(override)}]}
                held = workflow.run(config, "check")["held"][0]
                evidence = case / "review.txt"
                evidence.write_text("Reviewed local reference binding.\n")
                self.assertEqual(workflow.review(config, skill="demo", source_hash=held["source_hash"],
                                                override_hash=held["override_hash"], evidence=evidence)["status"], "reviewed")
                self.assertEqual(workflow.run(config, "sync")["status"], "updated")
                text = (case / "installed/demo/SKILL.md").read_text()
                match = re.search(r'\[guide\]\(<([^>]+)> "A title"\)', text)
                self.assertIsNotNone(match, text)
                href, fragment = match[1].split("#", 1)
                target = Path(unquote(href))
                self.assertTrue(target.is_relative_to(case / "state/bundles"), str(target))
                self.assertEqual(fragment, "section")
                guide.write_text("Changed unreviewed resource.\n")
                self.assertEqual(workflow.run(config, "sync")["status"], "review_required")
                self.assertEqual(target.read_text(), "Reviewed resource.\n")

    def test_config_replaced_while_waiting_for_install_lock_is_not_published(self):
        self.config["skills"][0]["prefix"] = "OLD configuration prefix."
        path = self.base / "workflow.json"
        path.write_text(json.dumps(self.config))

        @contextmanager
        def replace_config_on_lock(config, *, write):
            current = json.loads(path.read_text())
            current["skills"][0]["prefix"] = "NEW configuration prefix."
            path.write_text(json.dumps(current))
            yield

        with patch.object(workflow, "_installation_guard", replace_config_on_lock):
            result = workflow.run(path, "sync")
        self.assertEqual(result["status"], "error")
        self.assertFalse(result["committed"])
        self.assertFalse(self.target().exists())
        self.assertIn("NEW configuration", path.read_text())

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
        self.approve()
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
        self.approve()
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

    def test_description_template_tracks_current_source_after_sync(self):
        self.dynamic_roots()
        self.config["skill_overrides"] = {
            "demo": {"description": "Read the skill first. ${SOURCE_DESCRIPTION}"}}
        for description in ('First trigger.', 'New trigger with "quotes".'):
            (self.source / "SKILL.md").write_text(
                "---\nname: demo\ndescription: " + json.dumps(description) + "\n---\nOriginal procedure.\n")
            self.assertEqual(self.run_mode()["status"], "updated")
            text = (self.target() / "SKILL.md").read_text()
            line = next(line for line in text.splitlines() if line.startswith("description:"))
            self.assertEqual(json.loads(line.removeprefix("description: ")),
                             "Read the skill first. " + description)
            self.assertIn("Original procedure.", text)

    def test_description_token_is_literal_without_runtime_override(self):
        description = "Literal ${SOURCE_DESCRIPTION} marker."
        (self.source / "SKILL.md").write_text(
            "---\nname: demo\ndescription: " + json.dumps(description) + "\n---\nProcedure.\n")
        self.assertEqual(self.run_mode()["status"], "updated")
        line = next(line for line in (self.target() / "SKILL.md").read_text().splitlines()
                    if line.startswith("description:"))
        self.assertEqual(json.loads(line.removeprefix("description: ")), description)

    def test_parent_markdown_reference_opens_canonical_sibling(self):
        sibling = self.source.parent / "sibling 再"
        sibling.mkdir()
        guide = sibling / "saved guide.md"
        guide.write_text("Canonical sibling evidence.\n")
        source = self.source / "SKILL.md"
        source.write_text('---\nname: demo\ndescription: Sibling reference.\n---\n'
                          '[guide](<../sibling 再/saved guide.md#intro> "Guide title")\n')
        original = source.read_bytes()
        self.assertEqual(self.run_mode()["status"], "updated")
        rendered = (self.target() / "SKILL.md").read_text()
        link = re.search(r'\[guide\]\(<([^>]+)> "Guide title"\)', rendered)
        self.assertIsNotNone(link)
        self.assertEqual(link.group(1), str(guide.resolve()) + "#intro")
        self.assertEqual(Path(link.group(1).split("#", 1)[0]).read_text(), guide.read_text())
        self.assertEqual(source.read_bytes(), original)

    def test_parent_link_binding_preserves_code_remote_and_missing_targets(self):
        guide = self.source.parent / "guide.md"
        guide.write_text("Guide.\n")
        examples = ('`[inline](../guide.md)`\n'
                    '    [indented](../guide.md)\n'
                    '````markdown\n[fenced](../guide.md)\n````\n'
                    '~~~markdown\n[tilde](../guide.md)\n~~~\n'
                    '[remote](https://example.test/../guide.md)\n'
                    '[missing](../absent.md)\ncd ../sibling\n')
        (self.source / "SKILL.md").write_text(
            '---\nname: demo\ndescription: References.\n---\n' + examples + '[real](../guide.md)\n')
        self.assertEqual(self.run_mode()["status"], "updated")
        text = (self.target() / "SKILL.md").read_text()
        self.assertIn(examples, text)
        self.assertIn('[real](<' + str(guide.resolve()) + '>)', text)

    def test_parent_reference_in_override_uses_override_origin(self):
        native = self.base / "native"
        native.mkdir()
        reference = self.base / "native-guide.md"
        reference.write_text("Native guidance.\n")
        override = native / "procedure.md"
        override.write_text('[native](../native-guide.md)\n')
        self.config["skills"][0]["body_override"] = str(override)
        self.approve()
        self.assertEqual(self.run_mode()["status"], "updated")
        self.assertIn('[native](<' + str(reference.resolve()) + '>)',
                      (self.target() / "SKILL.md").read_text())

    def test_parent_link_binding_preserves_matching_multitick_code_spans(self):
        guide = self.source.parent / "guide.md"
        guide.write_text("Guide.\n")
        examples = ('``code ` [literal](../guide.md)``\n'
                    '``multiline\n[also literal](../guide.md)``\n'
                    r'\[escaped](../guide.md)' + '\n')
        (self.source / "SKILL.md").write_text(
            '---\nname: demo\ndescription: Code spans.\n---\n' + examples + '[real](../guide.md)\n')
        self.assertEqual(self.run_mode()["status"], "updated")
        text = (self.target() / "SKILL.md").read_text()
        self.assertIn(examples, text)
        self.assertIn('[real](<' + str(guide.resolve()) + '>)', text)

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
                    self.approve()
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
