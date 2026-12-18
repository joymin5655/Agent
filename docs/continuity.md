# Local cross-runtime continuity

`core/infra/continuity.py` is an optional stdlib CLI over existing user-owned
knowledge and handoff providers. It creates no database, daemon, cloud mirror,
task scheduler, or automatic agent assignment. Personal paths stay in a private
JSON configuration selected by `--config` or `CONTINUITY_CONFIG`.

## Sources of truth

The existing handoff directory remains the task authority. New UUID work items
live in its `work-items/` metadata; legacy cards and their historical resolution
ledger remain intact. A configured private Node adapter can expose the original
card module's pure board view. New legacy completions are qualified by project,
source card and original item ID. A generated board is a view, never an editable
task source. The optional adapter overlay keeps native board refreshes compatible.
An optional `coord_feed` path exposes the existing change feed as five bounded,
read-only advisory notices. Those notices never grant task or resource ownership.

The continuity state directory holds runtime instances and resource claims only.
Native conversation IDs are preserved in full, while a random execution-instance
ID owns mutations. All claim checks and updates share a stable `flock` file.
Liveness (`alive`, `dead`, `unknown`) is separate from heartbeat freshness.
Neither an old heartbeat nor missing process evidence releases a live/unknown
owner. Different physical worktrees are independent; logical file overlap is
advisory. Named shared resources are explicit `shared:<name>` claims.

## CLI

Invoke the configured launcher or `python3 core/infra/continuity.py --config FILE`.

- `status [--project PATH]`, `tasks [--project PATH]`, `search QUERY`: pure reads.
- `register --runtime codex --session FULL_ID --cwd CHECKOUT`: create an instance.
- `claim --instance UUID [RESOURCE]`: begin a writing phase; omit the resource for
  the instance's physical checkout. `release` accepts the same arguments.
- `checkpoint --instance UUID --title TITLE --summary TEXT --next ACTION`: create
  an authoritative work item. Subsequent checkpoints use `--task TASK_UUID`.
- `handoff offer --instance UUID --task TASK_UUID --to-runtime claude --to-session
  FULL_ID`: propose a transfer; `handoff accept --instance RECEIVER --task TASK_UUID`
  changes the owner only after the intended receiver successfully claims it.
- `resolve --instance UUID --task TASK_UUID --evidence REFERENCE`: complete work
  with verification evidence. Legacy `h:` IDs require unambiguous project/card
  scope via `--project` and `--card`.
- `capture --runtime codex --session FULL_ID --transcript EXACT_PATH`: capture
  only the source whose metadata matches the full native thread ID.
- `refresh`: explicitly regenerate the board; `close --instance UUID`: close only
  that instance and release its claims. A stopped turn does neither.

## Native lifecycle and coverage

Configure command hooks using `continuity.py --config FILE hook --runtime codex`
or `--runtime claude`. Runtime hook envelopes provide `session_id`, `cwd`, event
and exact transcript path; no selection by latest mtime or cwd is performed.
Session start/prompt events deliver bounded relevant state. Tool events update
observations. Stop records an idle checkpoint. Stop and PreCompact can capture configured runtimes;
PreCompact keeps the turn active and does not complete work or release ownership.

`observe_all_sessions` defaults to `false`: sessions outside `managed_roots` are
ignored unless they target a managed path. Set it to `true` to observe lifecycle
and capture home-directory chats too. This does not expand checkout protection:
only checkouts within `managed_roots` can be claimed by structured edit hooks;
a parent Git checkout outside those roots is never acquired implicitly.

With `guard_checkouts: true`, structured edit/patch hooks atomically acquire the
physical checkout. Arbitrary shell effects cannot be inferred safely: shell
writes require an explicit `claim` before execution. `guard_shell_commands: true`
is an optional coarse guard that also serializes shell readers; it defaults off.
External editors and unsupported tool paths are outside this cooperative guard.

Codex shared-host SessionEnd events lack an execution generation token. Automatic
release requires an explicit `continuity_instance_id`; otherwise keep ownership
and use explicit `close`. A unique verified Claude CLI process can close its own
registration. Parent/subagent relationships never grant mutation ownership.

Installations must preserve existing hooks and user guidance, back up narrow
changes, and verify fresh sessions. Codex non-managed hooks must be trusted through
the native hook browser. Do not manufacture trust hashes or bypass review. Record
observed coverage separately from configured coverage.

## Capture and knowledge boundaries

Capture has separate Claude/Codex parsers, verifies native identity, omits private
reasoning, and masks content before any artifact is written. A configured legacy
redactor is reused; its failure aborts capture. Transcript/digest/index writes are
idempotent, locked, and recoverable after interruption. Knowledge search reads the
configured index first; it does not promote raw material into a curated wiki.

## Validation

Run `core/tests/continuity-*-test.sh`, adapter parity and native-hook regressions,
Ruff and sanitize audit. Fixtures cover simultaneous claims/acceptance, peer
release, process uncertainty, scoped legacy completions, pure reads, masking,
incremental capture, and Stop versus completion. Fresh native CLI canaries are
required before claiming end-to-end hook coverage.
