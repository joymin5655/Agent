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
For resource claims, neither an old heartbeat nor missing process evidence releases
a live/unknown owner (task orphan resolution has its own 14-day inactivity rule, see
`resolve`). Different physical worktrees are independent; logical file overlap is
advisory. Named shared resources are explicit `shared:<name>` claims.

## CLI

Invoke the configured launcher or `python3 core/infra/continuity.py --config FILE`.

- `status [--project PATH]`, `tasks [--project PATH]`, `search QUERY`: pure reads.
  `status` lists every registered instance and claim (a full liveness map for tools).
  `status --live` keeps only sessions that may still be working (not ended, process not
  gone; with `--project`, only that project's, matched by repository root, alias or a
  checkout inside it) and the claims that can still refuse a claim there, including another
  project's shared names and checkouts above the project. It counts the rest in `omitted` —
  the form to read at task start. A folder inside a repository widens to the repository for
  sessions and claims; `tasks` keeps the folder as given.
- `register --runtime codex --session FULL_ID --cwd CHECKOUT`: create an instance.
- `claim --instance UUID [RESOURCE]`: begin a writing phase; omit the resource for
  the instance's physical checkout. `release` accepts the same arguments.
- `checkpoint --instance UUID --title TITLE --summary TEXT --next ACTION`: create
  an authoritative work item. Subsequent checkpoints use `--task TASK_UUID`.
  Without `--task`, checkpoint reuses the instance's single open task whose title matches
  exactly (surrounding whitespace ignored; not completed, no pending transfer) and marks the
  result `"reused": true`; the task file is unchanged in shape. Several matches raise an error
  listing the candidate ids so you can pass `--task`; no match creates a new task.
- `handoff offer --instance UUID --task TASK_UUID --to-runtime claude --to-session
  FULL_ID`: propose a transfer; `handoff accept --instance RECEIVER --task TASK_UUID`
  changes the owner only after the intended receiver successfully claims it.
- `resolve --instance UUID --task TASK_UUID --evidence REFERENCE`: complete work
  with verification evidence. Legacy `h:` IDs require unambiguous project/card
  scope via `--project` and `--card`. Add `--orphan` to complete a work item whose
  owner process has ended (PID gone or reused). A closed instance is not enough:
  `close` has no caller check, and the same process may still run another
  conversation (Claude after /clear, a Codex host). While a Claude owner's process
  runs the work item is refused; retry after that process exits (the session that
  replaced the owner after /clear takes the task over instead, see below). When the process
  cannot speak for the conversation — an owner registered without a verifiable PID,
  or a Codex host process that outlives its conversations — the owner counts as
  ended only after 14 days without activity: the task's `updated_at` and the
  owner's `last_seen_at` must both be timezone-aware and the newer at least 14 days
  old (`owner_reason` then reads `inactive_<days>d:<process reason>`). Either way,
  every other instance of the owner's conversation (same runtime and native session
  ID, both recorded on the owner, as a moved or resumed conversation registers a new
  instance), except the one resolving, must pass the same test: a dead PID, or no
  live Claude process and a timezone-aware `last_seen_at` at least 14 days old.
  Like the rest of this cooperative tool, the check trusts the PID each instance
  registered with.
  Ownership is unchanged, and `orphan_resolution` records the resolver, the
  evidence it supplied, the previous owner and why.
- `capture --runtime codex --session FULL_ID --transcript EXACT_PATH`: capture
  only the source whose metadata matches the full native thread ID.
- `refresh`: explicitly regenerate the board; `close --instance UUID`: close only
  that instance and release its claims. A stopped turn does neither.
- `prune [--days N] [--dry-run] [--auto]`: move instances inactive for `N` days
  (default 7) that have stopped acting to `STATE_DIR/archive/instances-YYYY-MM.jsonl`
  (appended and fsynced before `state.json` is rewritten; restore a row by copying it
  back). "Stopped" follows the `--orphan` rule above: a dead or reused PID, or 14 days
  without activity when the process cannot be verified; a verified live non-Codex
  process is never archived. An instance stays while a work item names it (owner or
  handoff offerer, completed items included), a claim or transfer names it, or a
  remaining instance names it as parent. If the handoff folder is missing, or the
  work-item folder or a record cannot be read, nothing is pruned. The same run removes
  `.state-*`, `.notice-lock-*` and `.prune-*` temporaries older than one hour.
  `--dry-run` only reports. `--auto` records the result (or the error class) in
  `STATE_DIR/prune-last.json`.

A claim whose owner is a live process is normally refused. One exception covers
Claude Code's automatic `/clear`, which continues in the same OS process under a
new session ID: a new instance takes over the blocked claim (the same resource
key only; the old instance is not closed and keeps its other claims and tasks)
when both instances are Claude, the owner's process is confirmed alive right now,
and the owner has the same non-empty PID and process start time, a different
native session ID, an earlier timezone-aware `created_at`, and `turn_state`
`idle`. Anything else — another process, a missing or different start time,
Codex (one app server runs several conversations in a process), an overlapping
parent or child checkout, an owner whose liveness is unknown, or an owner whose
turn is `running` or `blocked` (it may be a concurrent teammate in that process)
— stays refused.

The same test, plus an equal `project_root` (as `handoff accept` requires), lets the
new instance continue the old instance's work items: `checkpoint --task`, `handoff
offer` and `resolve` on a task owned by such a predecessor first move the task to the
caller (owner fields updated, a `handoffs` entry with `"via": "same_process_predecessor"`;
`checkout` and any pending transfer are kept), then proceed as the owner. Only that one
task moves, and the move is permanent: the older instance cannot take it back. When the
test fails, the owner-only errors and the `--orphan` rules above apply unchanged. A
checkpoint without `--task` still matches only the caller's own open tasks. An idle
turn is not proof that a conversation ended; it is accepted because a normal `/clear`
can leave the old instance active (SessionEnd closes only a single matching instance).
So an idle, separately registered session in the same process — if a runtime ever
registers one — loses a task when a newer one names that task's ID.

## Native lifecycle and coverage

Configure command hooks using `continuity.py --config FILE hook --runtime codex`
or `--runtime claude`. Runtime hook envelopes provide `session_id`, `cwd`, event
and exact transcript path; no selection by latest mtime or cwd is performed.
Session start/prompt events deliver bounded relevant state. Tool events update
observations. Stop records an idle checkpoint. Stop and PreCompact can capture configured runtimes;
PreCompact keeps the turn active and does not complete work or release ownership.

An installed launcher sources `core/infra/continuity-launcher.sh`, whose header shows the
four values to set. For Claude it ends a PostToolUse event of the Bash tool before Python
starts, because Claude waits for the hook after every command. What that drops: the
`last_seen_at` and `turn_state` refresh, the registration of a session whose folder moved
to another checkout, and one diagnostic row. The next prompt, edit or Stop catches up, so a
Claude session that only runs commands for over 30 minutes can show `freshness: stale`
(liveness comes from the process; the ownership rules read that age only in days). A turn
that starts without a prompt, such as a background task ending, stays `idle` until its first
edit, which matters only to the same-process predecessor rule above. Shell events never
recorded changed files. Codex shell events, and every event of a hook that calls
`continuity.py` directly, are still observed.

`notice_budget_seconds` (default `3.0`; finite, above 0, capped at 10) caps the start/prompt notice. The notice is computed by a separate worker process (one at a time, `notice-worker.lock`); the hook only waits on its output. Past the budget that turn gets no notice, `notice_budget_exceeded` is logged, and the worker keeps filling the cache so the next turn gets the notice from it. While a worker is still alive (for example stuck on an unplugged or stalled external volume) later turns log `notice_worker_busy` and get no notice, so notices stay missing until the volume answers again.

A SessionStart hook starts `prune --auto` in the background at most once a day (the
`prune-last.json` mtime, checked and stamped under `prune.lock`); it never waits for it.
Set `auto_prune: false` to turn this off; it also needs the configuration file path the
launcher passed. `hook-events.jsonl` is a diagnostic feed: at 20 MB it is renamed to
`hook-events.jsonl.1` (one previous generation) and a new file starts.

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
idempotent, locked, and recoverable after interruption. A later capture of the same
source parses and masks only the records after the saved cursor: the bytes before it are
hashed again and must match the saved hash, the path and file identity must be the same,
and the artifacts must still hold every earlier record; otherwise the whole source is
reread, and a changed or shortened prefix starts a new `source_generation`. Knowledge
search reads the configured index first; it does not promote raw material into a curated wiki.

## Validation

Run `core/tests/continuity-*-test.sh`, adapter parity and native-hook regressions,
Ruff and sanitize audit. Fixtures cover simultaneous claims/acceptance, peer
release, process uncertainty, scoped legacy completions, pure reads, masking,
incremental capture, and Stop versus completion. Fresh native CLI canaries are
required before claiming end-to-end hook coverage.
