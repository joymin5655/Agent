# Hook Protocol — Canonical

The hook protocol is the single contract that makes the framework AI-agnostic. Every
`core/hooks/*` script reads JSON from `stdin` and writes JSON to `stdout`. Each adapter
translates a native hook event or controlled-wrapper event to/from this canonical JSON.

If you write a new core hook OR a new AI adapter: this is the doc.

---

## 1. Event categories

The framework defines five portable event categories. They are a stable subset of the
larger lifecycle surfaces exposed by current runtimes:

| Category | Fires when | Decision possible? |
|---|---|---|
| `PreToolUse` | Before a tool runs (Bash, Write, Edit, MCP call, etc.) | Yes — `allow` / `deny` / `ask` |
| `PostToolUse` | After a tool returns | No — observation only |
| `SessionStart` | Session begins | No — observation / setup |
| `Stop` | Session ends / model done | No — observation / cleanup |
| `UserPromptSubmit` | User submits a message | Yes — `allow` / `block` |

A runtime distribution may lack an exact equivalent or Agent may not yet wire the
upstream event. See [`ai-adapters.md`](ai-adapters.md) for current mappings and
explicit degradation rules.

---

## 2. Canonical `stdin` event JSON

Every hook reads this on `stdin`:

```json
{
  "ai": "claude-code | codex | gemini | antigravity",
  "session_id": "<unique session id>",
  "event": "PreToolUse | PostToolUse | SessionStart | Stop | UserPromptSubmit",
  "tool_name": "<tool identifier, e.g. Bash, Write, Edit, mcp__supabase__execute_sql>",
  "tool_input": { "...": "..." },
  "tool_response": { "...": "..." },
  "cwd": "<absolute path to working dir>",
  "transcript_path": "<absolute path to session transcript>",
  "matched_agents": ["<agent ids relevant to this event>"],
  "user_prompt": "<original user prompt — only on UserPromptSubmit>"
}
```

**Required fields per event:**

| Field | PreToolUse | PostToolUse | SessionStart | Stop | UserPromptSubmit |
|---|---|---|---|---|---|
| `ai` | ✅ | ✅ | ✅ | ✅ | ✅ |
| `session_id` | ✅ | ✅ | ✅ | ✅ | ✅ |
| `event` | ✅ | ✅ | ✅ | ✅ | ✅ |
| `tool_name` | ✅ | ✅ | — | — | — |
| `tool_input` | ✅ | ✅ | — | — | — |
| `tool_response` | — | ✅ | — | — | — |
| `cwd` | ✅ | ✅ | ✅ | ✅ | ✅ |
| `transcript_path` | optional | optional | optional | optional | optional |
| `user_prompt` | — | — | — | — | ✅ |

---

## 3. Canonical `stdout` decision JSON

For events that allow decisions (`PreToolUse`, `UserPromptSubmit`), the hook writes:

```json
{
  "hookSpecificOutput": {
    "hookEventName": "PreToolUse",
    "permissionDecision": "allow | deny | ask",
    "permissionDecisionReason": "<human-readable reason for decision>"
  }
}
```

For observation-only events (`PostToolUse`, `SessionStart`, `Stop`) or pass-through cases, the hook writes empty `stdout` (zero bytes) — equivalent to `allow`.

**Exception — `PostToolUse` `additionalContext`.** A `PostToolUse` hook may emit
`{"hookSpecificOutput":{"hookEventName":"PostToolUse","additionalContext":"..."}}` to feed a
notice back to the model (no decision field; it cannot block). Today only `plan-gate.py` does
this (W-8 re-verify notice on `ExitPlanMode`). This is Claude-only in practice: Codex and
Gemini have no `ExitPlanMode`, and the Antigravity adapter emits `{}` on `PostToolUse`.

**Decision semantics:**

- `allow` — proceed silently. Reason ignored.
- `deny` — block the tool. Reason shown to user (and AI).
- `ask` — prompt user before proceeding. Reason shown.

**Critical rule** — for pass-through hooks (most observation hooks): **write zero bytes to stdout**. Do NOT write `null`, `{}`, or `print(raw_input)`. Some AI runtimes interpret any stdout as a decision JSON and will fail validation.

---

## 4. Exit codes

Independent of stdout JSON, exit codes follow this convention:

| Exit code | Meaning |
|---|---|
| `0` | Hook ran successfully (decision in stdout, or empty for pass-through) |
| `1` | Hook errored — behavior now differs by adapter. The Claude adapter reports missing/non-executable targets on stderr and exits `1`, and preserves executed hook statuses. Enforcing synchronous `PreToolUse` registrations use native `onFailure: "block"` (Claude Code 2.1.295+); advisory and observer registrations retain the host default. This is not an event-independent fail-closed guarantee. The **Codex native adapter fails closed on `PreToolUse`** (XRH-02, delivered): any hook exit other than `0`, a timeout, or unparseable output becomes an explicit `deny` JSON on stdout (exit `0` — Codex would continue the tool call on any non-zero exit other than `2`); so does a core hook that is missing or not executable in the checkout, or a missing `python3` (static deny from `adapter.sh`); non-`PreToolUse` events stay fail-open (warned on stderr). The **Antigravity adapter** (W5) fails closed on `PreToolUse` the same way (any failure becomes an explicit `deny`; it exits `0`), and its `PostToolUse` and `Stop` failures are warned on stderr only |
| `2` | Hook explicit DENY — runtime should block (Claude Code shorthand; equivalent to JSON `deny`) |
| `15` | Project risk area trip — secret leak detected (auto-ship convention) |
| `12-16` | Risk-area-specific abort codes — configurable in `hook-config.yml` |

Exit code `2` is a Claude Code shorthand. The canonical way is JSON `permissionDecision="deny"` — both must produce identical user-facing behavior.

---

## 5. Stderr conventions

- `stderr` is for **human-readable warnings and advice**, never decisions.
- AI runtimes display stderr to the user but don't parse it.
- Use stderr for:
  - Advisory warnings (deprecation notices, drift alerts)
  - Debug output during development
  - "Approaching limit" notifications (e.g., 80% of token budget)

Hooks that produce stderr but exit 0 are still treated as `allow`.

---

## 6. Tool input shapes (`tool_input` field)

The `tool_input` field varies by `tool_name`. Common shapes:

```json
// Bash
{ "command": "ls -la", "description": "list files", "timeout": 30000 }

// Write
{ "file_path": "/abs/path", "content": "..." }

// Edit
{ "file_path": "/abs/path", "old_string": "...", "new_string": "..." }

// MCP tool (Claude Code: mcp__<server>__<tool>)
{ "<server-specific params>": "..." }

// UserPromptSubmit (no tool_input — separate user_prompt field)
```

Adapters MUST preserve these shapes. Don't normalize MCP params across AIs.

---

## 7. Hook chain ordering

Multiple hooks can listen to the same event. Execution and aggregation are
runtime-specific. Claude Code runs all matching handlers in parallel and
deduplicates identical handlers, so array position is not execution order.

The framework's logical policy precedence for `PreToolUse` is:

```
1. fast-fail security guards   (pre-tool-guard, secret-content-scan)
2. resource mutex              (r4-mutex-check, r4-file-mutex-check)
3. cwd guards                  (sandbox-cwd-guard if relevant)
4. sandbox bypass detection    (context-mode-guard if relevant)
5. specialist dispatch         (supervisor.py)
6. workflow guards             (plan-gate, tdd-guard)
7. observation                 (broadcast, record-*, model-routing-observer, model-routing-advisor, floor-guard)
8. allow accelerators          (plan-scope-allow)
```

An `allow` decision bypasses the AI's native permission prompt only — it never
overrides another hook's stricter result. Claude applies
`deny > defer > ask > allow`. Agent-owned wrappers or gateways must implement
and test their own documented aggregation rule.

If a runtime cannot prompt for `ask`, its adapter must use the explicit fail-closed mapping in
`docs/ai-adapters.md`. It must not emit an unsupported native result.

See `hooks/hooks.json` for Claude registration. Do not encode policy correctness
in handler order or shared side effects between parallel hooks.

---

## 8. Writing a new core hook — checklist

1. Write reproduce test FIRST: `core/tests/<hook-name>-test.sh`. Run — must fail.
2. Implement `core/hooks/<hook-name>.{sh,py}` reading stdin JSON.
3. Make test pass.
4. Decision branch must cover all 3: `allow`, `deny`, `ask` (when applicable).
5. Empty `stdout` for pass-through cases (NOT `null`, NOT `{}`).
6. Document expected `tool_name` matchers in the file's header comment.
7. Add to `adapters/claude-code/settings.json.template` hook registration if appropriate.
8. Run the cross-AI parity test: `bash core/tests/adapter-parity.sh`.
9. Keep measurement labels out of model-visible text (next subsection);
   `bash core/tests/oob-label-guard-test.sh` enforces it.

### Out-of-band labels

Measurement labels travel **out of band**: they go to the jsonl sink under
`.agent/logs/` and nowhere the model reads. A hook must not put one into
`additionalContext`, `systemMessage` or a system prompt. Logging inside the context
changes the behavior being measured — in a comparable harness the control group was
observed quoting the rule that had been injected for labeling only.

A **measurement label** is, narrowly, a value that exists only to group or aggregate
observations:

- an experiment, holdout, cohort, variant or arm assignment (or its id);
- a sink-record field written for aggregation: `guard`, `gate_id`, `reproduce_test`,
  `schema_version`, a signature digest.

Ordinary guidance is **not** a label. A message that tells the model what happened or
what to do next ("change your approach", "write the failing test first") is the
point of an advisory hook and stays in context. The test is whether the text would
read the same if the hook were not being measured.

**Guard scope.** The principle covers every channel the model reads: `additionalContext`,
`systemMessage`, a system prompt, a deny/ask `permissionDecisionReason`, a Stop
`decision: block` `reason`, and plain SessionStart stdout. The mechanical guard checks
only the first two. `core/tests/oob-label-guard-test.sh` finds each place a hook writes
them (dict key, subscript store, keyword argument, JSON string, key built by
concatenation), follows the text that can flow in (templates filled with their
arguments, `json.dumps(dict)` as the JSON it produces, same-file functions, one level
of caller arguments or parameter defaults, shell functions), and fails on label
vocabulary and on any site it cannot follow (unless listed in the guard's `ALLOW`
with a reason).

Stated limits, so the claim stays true:

- A value interpolated into an f-string, `.format` or `%` is treated as runtime data
  (counts, paths, tool output) — its literal fragments are checked, the value is not —
  except (a) a name rooted at an imported, non-stdlib module and (b) a value placed right
  after a label word or sink field (`f"arm={arm}"`, `"cohort {}".format(assign())`), where
  the literal already names the label. Both fail as unresolved.
- A key computed from a runtime or imported value, rather than from string constants,
  is invisible to the guard.
- Shell hooks are checked through `jq --arg` variables, their assignment lines and
  same-file shell functions; the output of external commands is runtime data.

The other channels are follow-up candidates for the same guard; until then, review them
by hand.

---

## 9. Writing a new AI adapter — checklist

1. Classify the target as a runtime host, model backend, or evaluation source.
2. Create and source a capability descriptor per
   [`cross-runtime-harness-design.md`](cross-runtime-harness-design.md).
3. Create `adapters/<ai-name>/` only for a runtime with a controlled effect boundary.
4. Implement `adapter.sh` (and `adapter.py` if event subscription is needed):
   - Read native AI event format from runtime.
   - Construct canonical stdin JSON (§ 2).
   - Pipe to `core/hooks/<requested-hook>`.
   - Read canonical stdout JSON (§ 3).
   - Translate back to runtime's enforcement mechanism.
5. Define `allow`, `deny`, and `ask`, including fail-closed behavior when unsupported.
6. Provide native registration or package templates showing how users enable hooks.
7. Create `tests/run.sh` exercising at least:
   - `Bash` PreToolUse with safe command → `allow`
   - `Bash` PreToolUse with `cat secrets/foo` → `deny`
   - `Write` PreToolUse to a path containing `.env` → `deny`
8. Add to `core/tests/adapter-parity.sh` for core/translation parity.
9. Add opt-in native runtime tests for registration, file writes, MCP, errors, and bypasses.

---

## 10. Examples

### Pass-through PostToolUse (observation hook)

```python
#!/usr/bin/env python3
import json, sys
data = json.load(sys.stdin)
# ... log to file ...
sys.exit(0)  # NO stdout write
```

### Deny PreToolUse (security guard)

```bash
#!/usr/bin/env bash
INPUT=$(cat)
TOOL=$(echo "$INPUT" | jq -r '.tool_name')
CMD=$(echo "$INPUT" | jq -r '.tool_input.command // ""')

if [[ "$TOOL" == "Bash" ]] && [[ "$CMD" =~ secrets/ ]]; then
  cat <<EOF
{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"Direct secrets/ access blocked. Use API."}}
EOF
  exit 0
fi
# pass-through
exit 0
```

### Ask PreToolUse (risk area)

```bash
#!/usr/bin/env bash
INPUT=$(cat)
TOOL=$(echo "$INPUT" | jq -r '.tool_name')

if [[ "$TOOL" == "mcp__supabase__apply_migration" ]]; then
  cat <<EOF
{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"ask","permissionDecisionReason":"Production migration — confirm with explicit migration name."}}
EOF
fi
exit 0
```

---

## 11. Versioning

The protocol is versioned via the framework `CHANGELOG.md`. Breaking changes to event schema bump the framework minor version (e.g., 0.1.x → 0.2.0). All 3 AI adapters MUST update in lockstep.

If you propose a protocol change: open a PR with the canonical doc + all 3 adapter changes + cross-AI parity test in one PR.

---

## 12. Claude Code extended events (adapter-level, non-canonical)

The 5 categories in §1 are the portable subset every adapter must translate. Claude
Code's native surface exposes more (33 documented events as of 2.1.282 — see
`docs/runtime-registry.json` → `claude-code.hook_events_available_count`); some of
those extras are wired directly into `hooks/hooks.json` /
`adapters/claude-code/settings.json.template` as **Claude-only** extensions. They are
NOT part of the cross-AI contract: `core/tests/adapter-parity.sh` only exercises the
canonical 5, and a Codex/Gemini adapter is never expected to translate these. Verified
against https://code.claude.com/docs/en/hooks (checked 2026-09-26).

| Event | Stdin fields (beyond the common set in §2) | Wired to | Why |
|---|---|---|---|
| `PostToolUseFailure` | `tool_name`, `tool_input`, `tool_use_id`, `error` | `circuit-breaker.py` (matcher `Bash`) | Direct failure signal — the hook previously had to infer a Bash failure by parsing `PostToolUse` output; this event reports it without parsing. |
| `SessionEnd` | — (no matcher-relevant field) | `session-close.sh` (`timeout: 2`) | Lock/resource release only. All hooks on this event share a 1.5s default budget; the explicit `timeout: 2` keeps `session-close.sh` (already the heavier cleanup) within its own small headroom without slowing `SessionEnd` for anyone else. Heavier Stop-time work (quality gate, brain capture) stays on `Stop`, which has no such shared-budget constraint. |
| `PreModelSwitch` | `to_model` | `session-tier-observer.py` | Advisory: logs and flags a runtime model switch against the "no-runtime-switching" tier policy before it happens. |
| `PostModelSwitch` | `from_model`, `to_model` | `session-tier-observer.py` | Same script, after the switch — records what actually changed. |
| `SubagentStart` | `agent_type`, `agent_id` | `model-routing-observer.py` | Measures actual dispatch (model/effort in use) at subagent spawn, complementing the `PreToolUse`-time `model-routing-advisor.py` (which fires when the parent invokes `Agent`, before the child session exists). |
| `SubagentStop` | `agent_type`, `agent_id`, `last_assistant_message` | `model-routing-observer.py` | Same script, closing the loop with the subagent's final message once it completes. |
| `PermissionRequest` | (a different `decision` object shape than `permissionDecision`) | **Not wired** | `PermissionRequest`'s stdout contract is a distinct `decision` schema (not `hookSpecificOutput.permissionDecision`), and exit code `2` is not honored on this event per the docs. Wiring an existing `allow`/`deny`/`ask`-shaped hook here would silently do nothing — worse than not wiring it, because it would look enforced. Revisit only with a hook written specifically against that schema. |
| `WorktreeCreate` / `WorktreeRemove` | worktree path/name (lifecycle event, no tool fields) | **Not wired** | A `WorktreeCreate` hook *replaces* git's own worktree creation: the hook must create the worktree and print its absolute path on stdout, and a hook that prints nothing fails the creation. `r4-mutex-check.sh` is an observer (empty stdout, exit 0 always), so wiring it here breaks every Claude-created worktree. `WorktreeRemove` is left unwired with it so a release never fires without its matching registration. The script keeps its worktree branch as tested logic (`core/tests/claude-extended-events-test.sh` §3b); revisit only with a hook that performs the creation itself. |

All matchers above use `*` (match-all) except `PostToolUseFailure`, which reuses the
`Bash`-scoped matcher already established for `PostToolUse` (§7 chain-ordering table),
since `circuit-breaker.py` only tracks Bash failures.

### `if:` field usage (W3-4)

The `if` field (permission-rule syntax, e.g. `"Bash(git *)"`, `"Edit(*.ts)"`) is a
single scalar string per hook handler entry, evaluated only on `PreToolUse`,
`PostToolUse`, `PostToolUseFailure`, `PermissionRequest`, and `PermissionDenied` — it
is not an array and does not apply to lifecycle events. Decisions in this pass:

1. **`secret-content-scan.py`'s WebFetch/MCP matcher** — the previous matcher was an
   explicit pipe-list of individual MCP tool names (`mcp__supabase__execute_sql`,
   `mcp__supabase__apply_migration`, …). The docs confirm a matcher containing any
   character outside `[A-Za-z0-9_\- ,|]` is evaluated as an **unanchored JS regex**,
   and that `mcp__<server>__.*` is the documented way to match every tool from a
   server. The matcher was collapsed to per-vendor wildcards
   (`mcp__supabase__.*|mcp__firecrawl__.*|mcp__claude_ai_Notion__.*|mcp__claude_ai_Google_Drive__.*|mcp__stitch__.*`),
   which also closes a gap: any *new* tool a vendor's MCP server adds is now scanned
   by default instead of needing a manifest edit to add it to an explicit list.
   This is a `matcher` change, not an `if` rule — `if` narrows within an already-matched
   event/tool and doesn't do cross-tool wildcarding.
2. **`rubric-commit-judge.sh` on `PostToolUse` `Bash`** — W3-4 gave it
   `"if": "Bash(git commit*)"`, and that was later removed. `if` patterns prefix-match the
   subcommand text, so the glob missed `git -C <dir> commit …` and the `rtk git commit …`
   form that a command-rewriting PreToolUse hook produces. Because the hook was never
   invoked for those commands, its own permissive regex
   (`\bgit\b[^|;&]*\bcommit(\s|$)`) could not act as the authoritative check. The entry
   now fires on every `Bash` call, like the hooks in item 3, and the script exits 0 within
   milliseconds for a non-commit.
3. Every other wired hook keeps `matcher`-only filtering: `pre-tool-guard.sh`
   and the rest fire on every `Bash`/`Write|Edit`/`*` call in their group and make their own
   internal decision — adding an `if` there would
   duplicate logic the hook already owns without narrowing anything real.
4. **`context-mode-guard.sh`'s own matcher** — it used to share the `*` group with
   `r4-mutex-check.sh`, which spawned bash + jq on every tool call only for the script to
   exit 0 for any tool that is not a Context-Mode sandbox tool. It now has its own entry,
   `mcp__.*context[-_]mode__ctx_(batch_)?execute(_file)?`: an unanchored regex over the MCP
   tool name. The leading `.*` covers plugin-bundled servers
   (`mcp__plugin_<plugin>_<server>__<tool>`) and the class covers both the `context-mode` and
   `context_mode` spellings the script accepts.
   The script keeps its own tool-name `case` as the authoritative filter, so a matcher that is
   too wide costs a spawn, never a decision.

---

## 13. Antigravity adapter (W5)

`adapters/antigravity/adapter.sh <PreToolUse|PostToolUse|Stop>` is the native adapter for the
Antigravity CLI (`agy`). Unlike the other adapters it takes the **event name from argv**,
because agy's hook stdin carries none, and it runs the whole core-hook chain for that event
itself (agy's combine order for several hooks on one event is undocumented). Canonical
events it emits: `ai: "antigravity"`, `session_id` = agy `conversationId`, `cwd` from
the first present value of tool `Cwd`, common envelope `cwd`, or a sole legacy
`workspacePaths` entry. A present invalid higher-priority value or ambiguous multi-root context
is rejected; the plugin process directory is never a fallback. Directory disappearance before
execution also prevents spawning. Invalid observer context warns and skips. Other fields include
`transcript_path` from `transcriptPath`. Tool mapping: `run_command` and
`manage_task` with `Action: "send_input"` to `Bash` (using `Input` as the command),
`write_to_file` to `Write`, `replace_file_content` and each `multi_replace_file_content` chunk
to `Edit`. Task `list`/`status`/`kill` actions retain host permission handling; malformed
actions or input deny. Legacy `send_command_input` stays supported. Input-only inspection cannot
establish the target process history or working directory. Google supports a `SessionStart`
event, but this adapter does not wire it or claim startup continuity coverage.

The output wire format is agy's, not the canonical one: `{"decision":"deny"|"ask","reason":...}`
on `PreToolUse` (plus `"force_ask"` for a core-hook `ask`, which agy documents as ignoring
`permissions.allow` rules and the Always-Allow cache), where a pass-through is
`{"decision":"ask"}` (agy treats `{}` as a deny; a hook `allow` was not observed to grant more
than `ask`, so it is never emitted), `{}` on `PostToolUse`, and `{"decision":"continue"|"stop"}` on `Stop`.
Details, chains and limits: `adapters/antigravity/README.md` ("Native hooks (plugin)").

---

## 14. Hook timeouts in `hooks/hooks.json`

Every command hook in `hooks/hooks.json` carries an explicit `timeout` (seconds); without
one Claude Code applies a 600 s default, so a hung hook would stall the session for ten
minutes. Claude Code 2.1.295+ supports `onFailure: "block"` for enforcing synchronous
`PreToolUse` registrations, covering timeout/nonzero/invalid-output failures. Other registrations
retain the host default non-blocking error behavior. This option has no effect on `Stop`,
`SubagentStop`, `TaskCompleted`, `TeammateIdle`, or background hooks; an intentionally swallowed
error returning success is also outside its scope. See the [official failure policy][failure-policy].
The values below are generous ceilings, not budgets. A typical invocation through the adapter
costs about 0.4 s (1 s for
`agent-session-start.sh`), so each ceiling is 15x or more above normal runtime. Two guards
keep an internal budget of their own: `pre-tool-guard.sh` arms a 2 s alarm that decides a
deny itself, and `loop-write-guard.py` arms a 20 s alarm (`AGENT_LOOP_GUARD_TIMEOUT` can
only shorten it) that decides an `ask` itself, so neither 30 s outer value can pre-empt it.

| Timeout | Hooks | Why this value |
|---|---|---|
| 2 s | `session-close.sh` on `SessionEnd` | Unchanged; the event's own 1.5 s shared budget (§12). |
| 15 s | `session-tier-observer.py`, `model-routing-observer.py`, `model-routing-advisor.py`, `agent-session-heartbeat.sh`, `circuit-breaker.py`, `verify-observer.py`, `r4-file-mutex-register.sh`, `session-close.sh` on `Stop` | Observers, advisories and lock bookkeeping; a stall helps nobody. |
| 30 s | `pre-tool-guard.sh`, `loop-write-guard.py`, `r4-mutex-check.sh`, `context-mode-guard.sh`, `check-hardcoding.py`, `secret-content-scan.py`, `r4-file-mutex-check.sh`, `tdd-guard.py`, `spec-gate.py`, `supervisor.py`, `plan-scope-allow.py`, `plan-gate.py`, `floor-guard.py`, `agent-session-start.sh`, `session-init.py`, `brain-capture.py` | Guards and session setup. Most internal subprocesses are capped at 2-5 s (regex watchdogs, the 5 s lookup in `r4-mutex-check.sh`), but not all: some `git` calls and `agent-session-start.sh`'s `git fetch` have no cap of their own, so the host timeout is their only bound. |
| 90 s | `council-escalation-gate.py` | Several internal `git` / threshold subprocesses at 15 s each. |
| 150 s | `rubric-commit-judge.sh` | Synchronous scorer: per-command cap 60 s, 120 s total, each check clamped to the remaining total (`rubric-score.py`). It only observes, so a kill loses a score record, never a decision. |
| 300 s | `session-quality-gate.py` on `Stop` | Runs the project's `session.completion_tests`, each capped by `AGENT_COMPLETION_TEST_TIMEOUT` (120 s). The hook also keeps an aggregate budget (`AGENT_COMPLETION_TOTAL_BUDGET`, default 240 s) that stops launching tests and blocks with `budget exceeded`, so the block lands before this timeout. Keep the budget below the timeout. |

`r4-mutex-check.sh` is registered for `Bash|mcp__.*` instead of `*`. Its resource detection
only inspects `Bash` commands and MCP tool names, and the `WorktreeCreate` /
`WorktreeRemove` branch is never wired, so every other tool exited 0 after a bash + jq
spawn. `adapters/claude-code/settings.json.template` mirrors the matcher but not the
timeouts.

[failure-policy]: https://code.claude.com/docs/en/hooks#block-the-action-when-a-hook-fails
