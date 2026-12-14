# Codex workflow adaptation

The workflow adapter reuses canonical skill sources without assuming that Claude
and Codex have identical tools, identities, or lifecycle events. Machine-specific
source paths, policy inventories, backups and installation manifests stay in a
private configuration directory, outside this repository.

## Skill projections

`adapters/codex/workflow_sync.py` provides `check`, `sync`, `doctor`, `review`,
`rollback` and `recover`:

```sh
python3 adapters/codex/workflow_sync.py check --config /opt/private/workflow.json
python3 adapters/codex/workflow_sync.py sync --config /opt/private/workflow.json
```

The JSON configuration specifies separate absolute `skills_dir` and `state_dir`
anchors and a `skills` list. Each item has a name, canonical source SKILL.md (or
directory), and package root. Optional prefix, suffix, body override, resources
directory, description and implicit-invocation policy adapt host-specific steps.
Description overrides can include `${SOURCE_DESCRIPTION}` to retain the current
canonical trigger text while adding a runtime-specific discovery reminder.
Core and extras require different package roots. A single global
`CLAUDE_PLUGIN_ROOT` is insufficient.

Existing parent-relative inline Markdown links in a procedure are bound to the
canonical body origin so sibling references survive the generation layout.
Body overrides use their own origin. Code examples, remote destinations, and
references missing from the canonical source are preserved.

Optional explicit `source_roots` discover new skills and re-resolve source
symlinks on every sync. These roots are authoritative; `skills` entries and
`skill_overrides` supply runtime adaptations without pinning stale source paths.
Duplicate names across roots fail without replacing the last good installation.
Source, skill-root and package-root placeholders are resolved from that inventory.

The synchronizer renders all sources before changing installation pointers.
It keeps content hashes, immutable generations, exact-fingerprint adoption
backups, a transaction journal and a local process lock. Existing unowned skill
directories cause a conflict unless explicitly reviewed for adoption. A source
failure preserves the last good installation. Rollback also refuses concurrent
user changes. It never writes runtime settings or native hook trust.

### Adapted procedures and review holds

Ordinary skills continue to refresh automatically. A skill with `body_override`
uses an independently identified source bundle and adaptation. Its reviewed
source, procedure and declared resources are frozen together; executable local
references resolve against that bundle. The live canonical origin remains audit
data, not an instruction to execute a newer unreviewed procedure.

An upstream or adaptation change holds only that skill while unrelated skills
continue updating. A held skill is not removed when its source is deleted or
retargeted. Inventory ambiguity and ownership conflicts still stop publication.
External helpers and undeclared references are reported as dependency gaps;
freezing a declared bundle does not freeze the whole execution environment.

The read-only check reports candidate source and override hashes. After comparing
the canonical procedure with its adaptation, record a local review artifact and
approve that exact pair:

```sh
python3 adapters/codex/workflow_sync.py review --config /opt/private/workflow.json \
  --skill example --source-hash SOURCE_HASH --override-hash OVERRIDE_HASH \
  --evidence /opt/private/reviews/example.json
python3 adapters/codex/workflow_sync.py sync --config /opt/private/workflow.json
```

Review records bind the input hashes and evidence bytes. Review does not replace
installed pointers, grant native hook trust, or approve later source changes.
The following sync applies only the exact approved pair. Rollback restores a
publication snapshot; it does not revoke reviews or permanently pin upstream
sources, so a subsequent sync can apply an already approved pair again.

Legacy installations gain a baseline only when recorded input/render hashes,
owned generation and declared resources match. Otherwise the adapted skill is
`baseline_unverified`; its old live resource links are not evidence that past
resource bytes were preserved. Resolve those baselines before claiming local
migration complete.

Results distinguish `held` and review state from `committed`, `transaction_id`
and `manifest_hash`. The manifest hash is the bare SHA256 of its serialized bytes.
`review_required` returns exit 3 even when unrelated changes committed. Hook mode
still returns exit 0 with context. Installers must track actual commit evidence
rather than treating every nonzero CLI result as an uncommitted failure.

## Installation ownership

`core/infra/install_transaction.py` owns domain-neutral snapshot, preview,
compare-before-write, backup, rollback and explicit interrupted-install recovery.
Personal source roots, identity rules, external tools, model choices and runtime
adaptations remain in a private profile builder outside the repository.
An explicit owned installation can reuse the canonical operating-contract
renderer to refresh its managed instruction block while preserving personal
text. SessionStart synchronization continues to change skill state only.

The Codex home directory contains an installation receipt pointing to the private
owner manifest. It binds the installation identity and delivery mode; component
records describe managed blocks and handlers, while the skill manifest retains
authority over generated skills. Unrelated runtime settings and native trust
updates do not become permanent installer-owned file contents.
The ownership guard uses stdlib `tomllib` on Python 3.11+ and a pinned, bundled
Tomli parser on supported Python 3.9/3.10; no site package installation is needed.

`setup.sh` checks ownership before its first Codex write, and direct hook merging
uses the same guard. A conflicting owner or duplicate plugin/direct registration
is reported without removing the other installation. The installer, rollback,
recovery and SessionStart synchronization share a stable installation lock before
the skill lock. An installing coordinator calls sync in process so that its own
lock is not reacquired by a subprocess.
Writable configured Codex homes take that coordinator even before the first
receipt exists, then check ownership after waiting. An unmanaged write attempt
can create the coordinator home/lockfile; protected configuration and skill
state remain unchanged until ownership preflight succeeds.

Only known before/after bytes and matching transaction evidence authorize
restoration. A peer edit or incomplete proof produces `recovery_required`, never
configuration-only rollback after a committed skill update. Registration,
trust, actual execution and client-specific coverage remain separate evidence.

Equal engine-manifest bytes do not prove that no skill pointers changed. Before
configuration recovery, a started engine must pass a read-only check even when
its manifest never committed. Pending or conflicting engine work keeps the
configuration in place and returns `recovery_required`. First inspect and repair
the skill journal with `workflow-sync recover`, then retry installer recovery.
This explicit command recovers only a pending journal; it does not apply new
inputs or roll back an earlier successful publication. With no pending journal,
it reports `recovered: false` and performs no writes.

`sync --hook` emits native SessionStart context only on change or failure.
Register it through the runtime's normal hook trust flow. Installing both the
framework plugin hooks and shell-installed core hooks causes duplicate execution;
choose one core-hook source. Preserve unrelated hook groups and trust records.

## Native runtime and private policies

`workflow_runtime.py` verifies full native session identity against rollout
metadata before capture or checkpoint. It never selects a transcript by cwd,
modification time, or short prefix. Record/finish reuse the existing continuity
parser and redaction sink. Finish does not complete an unfinished task or close
a shared app-server execution. Cross-provider review uses `cross-review`, keeps
all recorded author vendors, and preserves the dispatcher's existing cost gate.

`workflow_hook.py` runs configured absolute interpreter/script argv without shell
evaluation. It translates native shell and patch inputs through the Codex adapter,
including each file in a patch. Pre-tool errors, timeouts and unsupported `ask`
decisions deny; observation failures are nonblocking. Native handler timeouts
must exceed the inner policy budget so a denial can be serialized before the
host terminates the handler. Coverage records contain bounded identities,
event/tool/policy/outcome and time, never prompts, inputs or tool output.

`workflow_audit.py` parses native Codex turns, then calls configured pure policy
functions for evidence, completion and text checks. It does not impersonate a
Claude session or run Claude lifecycle scripts on Codex JSONL. Unknown nested
execution remains unverified; text inside an orchestration tool is not proof
that its embedded command ran. Audit state is separate from Claude policy state.

## Verification boundaries

Use fresh CLI and Desktop sessions independently. Check native skills discovery,
implicit routing, actual hook trust, allowed and denied scratch edits, exact-session
capture, deduplication, source refresh, and delayed SessionEnd handling. Fixture
parity does not prove registration or interception in a running Desktop thread.
An already running thread must not be claimed to have reloaded new instructions.

Forward synchronization publishes manifest schema2. A schema1 installation is
migrated under the same locks even when no skill pointer changes; held inputs
remain held. Cached legacy synchronizers reject schema2 before writes instead of
replacing frozen procedures with their older rendering. Backup, bundle and review
formats retain their existing versions. An explicit rollback restores the exact
recorded manifest, including its older schema: rolling back the migration also
undoes this protection. A later forward sync migrates it again. Start a fresh
session after upgrading; a cached legacy hook can report a schema rejection.
An adapted procedure's review pair includes its package and harness root bindings;
changing an immutable root path requires review even when source and override
bytes are unchanged. Earlier review fingerprints without these bindings need a new
exact-pair approval; an existing frozen publication stays installed meanwhile.

Session observation can include home-directory chats independently of managed
checkout protection. Only checkouts inside configured managed roots can be
implicitly claimed. Tokenless Codex SessionEnd preserves ownership rather than
guessing which app-server generation ended. External editors and arbitrary shell
program effects remain outside native structured-edit protection.

Keep existing account-bound publication and wiki curation rules. A Claude OAuth
identity does not establish the identity of a Codex connector. Connect memory
servers with explicit read-tool allowlists and a validated installed executable;
never use a bootstrap that can select code from the reviewed project's cwd.
