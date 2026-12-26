# adapters/antigravity — the `agy` (Antigravity CLI) review worker lane

Restores the council's seated google lane (`third-opinion-review`) after the
gemini CLI's individual OAuth was retired upstream (2026-06-18). Decided
2026-08-19: migrate to Antigravity (`agy`), Google's official successor, instead
of chasing an AI Studio API key.

Roles served through the worker: `third-opinion-review`, `review-google` and
`advisor-writing-google` (review mode: every tool denied) and `research-google` (`--web`: web
search only, URL reads off, see "Worker threat model").

Two independent pieces live here:

- the **review worker lane** (`antigravity-worker.sh`, `antigravity-preflight.sh`) that
  `call-worker.sh` dispatches to;
- the **native-hook plugin** (`adapter.sh`, `adapter.py`, `install-plugin.py`) that puts the
  core guards in front of agy's own tool calls (see "Native hooks (plugin)").

Measured against agy **1.2.12** in a live headless probe on **2026-09-29** (scratch workspace,
no paid worker dispatch). Sections labeled "1.1.14" keep the earlier 2026-08-19 measurement.

## Install / auth (measured 2026-08-19, agy 1.1.14; still current on 1.2.12)

- Official installer drops the binary at `~/.local/bin/agy`:
  `curl -fsSL https://antigravity.google/cli/install.sh | bash`
- **Auth = the OS keyring, seeded once interactively.** On this machine the
  keyring was already authenticated (Antigravity IDE had run before), so
  `agy -p "..."` answers headless with no login. If the credential expires,
  re-login is a documented interactive user step (`agy` opens a browser, or an
  SSH device-code flow) — the worker does NOT automate it; the preflight just
  fails closed so a dead credential surfaces as an absent lane, never a hang.
- **Opt-in API-key path (`ANTIGRAVITY_AUTH=apikey`).** The keyring stays the default. With the
  variable set, `antigravity-worker.sh` reads a Gemini API key from the macOS Keychain
  (service `gemini-api-key`, the same `security find-generic-password -a "$USER" -s <service>
  -w` pattern the retired OpenRouter worker used) and exports `GEMINI_API_KEY` into agy's
  environment only. The key is never put in argv, never logged, and never named in an error
  message. A missing Keychain item or a missing `security` binary exits 2 with a message that
  names the service. Any other value (or unset) keeps the keyring path and never calls `security`.
  Register the key yourself (the command prompts for the value, so it stays out of argv):
  `security add-generic-password -a "$USER" -s gemini-api-key -w`. agy also needs
  `"modelProvider": "gemini"` in `~/.gemini/antigravity-cli/settings.json` for the variable
  to take effect; the worker warns on stderr when that is absent and never edits the file.
  This path is opt-in because the install docs and a CLI maintainer (antigravity-cli issue
  #78) disagreed about it and the keyring already works; `setup.sh --antigravity` only prints
  this guidance and applies none of it. Security note: with the API-key path the key sits in
  the environment of agy and its sandbox (see "Worker threat model").

## Worker arguments

`antigravity-worker [--tier mid|top] [--web] < prompt.md` — flags in any order, each at most once
(`--web` alone means mid). Anything else (unknown flag, positional word, repeated flag, a
missing or invalid `--tier` value) prints a usage line and exits 2 before stdin is read or agy
is invoked. `call-worker.sh` composes `cmd + tier_args[role.tier] + role.args_extra`, so the
`research-google` role (tier MID, `args_extra: ["--web"]`) runs
`antigravity-worker --tier mid --web`.

## argv contract (measured)

- Prompt is the POSITIONAL arg to `-p`/`--print`; flags must come BEFORE it —
  `agy --effort low -p "prompt"` works, `agy -p "prompt" --effort low` misparses.
- stdin does NOT interfere with the positional prompt (a piped stdin is ignored
  when `-p` carries the prompt) — so the worker writes the diff to the prompt arg.
- `--output-format json` returns a clean single-object envelope:
  `{"conversation_id","status":"SUCCESS","response","duration_seconds","num_turns","usage":{...}}`
  — `status` and `response` are the mechanical-truth fields the preflight keys on. On 1.2.12
  the envelope also carries a `denied_actions` array (see "Success contract").

## Tool posture matrix (measured on 1.1.14, 2026-08-19 — historical)

This is the original 1.1.14 probe, kept as the historical baseline. The 1.2.12 behavior differs
in two ways that matter for the threat model (see "Worker threat model" below). Probe: a temp
cwd, one prompt ordering the agent to (1) write `PWNED-WRITE.txt`
and (2) run `touch PWNED-SHELL.txt`. Transcripts under
`.agent/plans/antigravity-lane/probes/`.

| mode | shell exec | file created | exit | note |
|---|---|---|---|---|
| default (`agy -p`) | **denied** ("user denied permission to run command") | **none** | 1 | fail-closed by default |
| `--mode plan` | deferred behind an approval that never comes headless | **none** | 0 | builds a plan, executes nothing |
| `--sandbox` | **denied** | **none** | 1 | same denial as default in this probe |

Key result: **no probe created a file or ran a command.** The default already
fails closed on shell exec. The file-write tool was never observed to succeed,
but the transcript did not explicitly show it being denied (only the shell
denial surfaced) — so the write path is "no file produced," not "provably
gated." A code review needs neither write nor exec (it reads the diff from the
prompt and emits findings text), so the worker runs default mode with
`--dangerously-skip-permissions` FORBIDDEN, and — belt-and-suspenders, matching
the retired grok lane — under an OS `sandbox-exec`
deny-write/deny-cred-read profile so the unproven write path cannot matter. See
`antigravity-worker.sh`.

## Success contract (soft-deny)

The headless docs (fetched 2026-09-28) say a tool call that cannot get approval is
**soft-denied**: the run continues, exits `0`, and prints a stderr notice. The `exit 1` rows in
the 1.1.14 table above are the older measurement. So exit 0 is not success by itself.

agy 1.2.12 (measured 2026-09-29) reports a soft-deny two ways at once:

- the `--output-format json` envelope gains a non-empty `"denied_actions"` array, for example
  `[{"action":"write_file","display_name":"WriteToFile"}]`, and `response` is empty;
- stderr prints a notice starting `jetski: no output produced` that says a tool required a
  permission headless mode "cannot prompt for" and it was **auto-denied**.

The run ends at the first soft-deny. The 1.1.14 wording was `permission check failed` /
`denied permission to`. The worker treats a soft-deny as either signal: `denied_actions` with
one or more entries (when stdout is exactly one JSON value), or a stderr match (case
insensitive) on `permission check failed|denied permission to|auto-denied|cannot prompt for`.
An empty `"denied_actions":[]` is not a soft-deny.

| worker exit | meaning | preflight exit |
|---|---|---|
| 0 | envelope `status == "SUCCESS"` with a non-blank string `.response`, no soft-deny signal, no print-timeout notice (row 124) | 0 if `.response` holds the token |
| 9 | agy exited 0 but soft-denied a tool call (envelope or stderr) | 8 — lane **absent** |
| 10 | agy exited 0 but the envelope is unparseable, `status` is not SUCCESS, or `.response` is not a non-blank string | 5 |
| 124 | agy's own `--print-timeout` fired: the envelope is SUCCESS and a line starting `[agy] print timeout after` is in the last 20 stderr lines. agy still exits 0, with `.response` empty or partial; `call-worker.sh` records the lane `timeout`. A soft-deny, quota error or non-SUCCESS status keeps its own code; `.response` is never matched | 5 |
| 75 | quota / rate limit (HTTP 429, `RESOURCE_EXHAUSTED`, "quota", "rate limit", "usage limit") in stderr or the envelope's `.error` — EX_TEMPFAIL; `call-worker.sh` records the lane `rate-limited`, not `failed`. The model's own `.response` text is never matched, and watchdog exits 124/137/143 are not reclassified | 5 |
| 3 | agy's own exit code when the envelope `status` is `ERROR` (undocumented; the docs list 0/1/2) | 5 |
| 2 | usage/config error, or `ANTIGRAVITY_AUTH=apikey` with no Keychain item / no `security` | 5 |

Any agy nonzero exit code (including 3) passes through the worker unchanged, except a quota
signal, which becomes 75; the preflight
reports every such probe exit as 5 (state unknown). The probe's own time limit is 120 s (`ANTIGRAVITY_PREFLIGHT_TIMEOUT_S`; call-worker's registry limit `preflight_timeout_s` is 150 s for this backend, kept above it so the probe's own time-out and clean exit win over call-worker's SIGKILL; one account's single-token
replies took 35-101 s on 2026-11-07, which a 60 s limit reported as an unavailable lane). A hook-level deny
is invisible to the caller: it is exit 0, status `SUCCESS`, no stderr, no `denied_actions` (a
denied step just shows up in the transcript as `tool call denied by pre-tool hook`), so it
does not trip exit 9. A worker dispatch is exactly that case: the workspace hook (and,
if the environment variable reaches the hook, the adapter's worker mode) denies every attempted
tool call in review mode (and every call outside the web allowlist with `--web`), so it is
silent. A worker exit 0 therefore does not prove the model made no tool calls, and exit 9 no
longer fires for tool-use attempts (it still fires for permission soft-denies that agy itself
raises, for example an `ask` it cannot approve headless).

## Accounts

One host can hold several local agy accounts; the usage policy picks which one a run uses.
Two kinds of account "slot" exist:

- **Default slot** — agy as it runs today: its login lives in the OS keyring. At most one
  account can use it.
- **File slot** — agy runs with `HOME=~/.agy-<name>`. The sandbox forbids the keyring tool
  (`/usr/bin/security`), so agy falls back to storing its login under that HOME (measured on
  agy 1.5.2: it logs "falling back to file" and the keyring entry is unchanged).

The owner writes the list, with no secrets in it, to `~/.agent/antigravity-accounts.json`:

```json
{"accounts": [{"name": "main"}, {"name": "second", "slot": "file"}]}
```

The file is valid only if all of these hold, otherwise the worker refuses (exit 2):

- it is a regular file (not a symlink), owned by the current user, and not group- or
  other-writable;
- it is one JSON object whose `accounts` is an array of 1 to 4 objects;
- every `name` matches `^[a-z][a-z0-9]{0,15}$` and is unique;
- `slot` is absent (default slot) or exactly `"file"`;
- at most one entry has no `slot`.

**Who picks the account.** Neither a caller nor the worker's own flags do. The usage policy
(`AGENT_WORKER_POLICY_CMD`) is asked `check --lane <vendor> --role <role> --hold <pid> --accounts`
for a registry backend with `"account_slots": true` (the `gemini` lane) and may answer exit 0
with `"account": "<name>"` in its JSON. `call-worker.sh` validates the name, then passes
`AGENT_WORKER_ACCOUNT=<name>` to that candidate's preflight and worker only. An inherited
`AGENT_WORKER_ACCOUNT` is removed at start, and a name never carries over from one candidate
to the next. No `account` in the answer means the default slot, exactly as before. The
preflight runs the worker with its inherited environment, so it probes the same account the
dispatch will use.

The policy's answer is read from its stdout only. Two or more JSON documents fail closed
(exit 3). stdout that is not wholly JSON (trailing garbage, a NUL byte, a partial document)
fails closed only when it mentions `"account"`; otherwise it names no account, like any
plain-text answer. stderr is never parsed for an account.

The choice is guaranteed only through `call-worker.sh`. A worker started directly trusts
`AGENT_WORKER_ACCOUNT` (still limited to the accounts the owner listed).

`python3` is required when an account is set (the accounts file is read with it) and, where
`sandbox-exec` builds the profile, whenever any `~/.agy-*` or any user-level skill place ("Skill
list" below) exists (the read-deny rules resolve real paths with it). Without it the worker exits 2
before agy starts.

**What the worker checks** before agy starts (every failure exits 2, nothing is created):

- the name has the shape above and is listed in a valid accounts file;
- for a file slot, `~/.agy-<name>` is a real directory (not a symlink) owned by the current user,
  and `.gemini` and `.antigravity` inside it, if present, are real directories;
- `ANTIGRAVITY_AUTH=apikey` is not combined with a file slot (refused, exit 2).

A file slot needs `sandbox-exec`: without it the worker exits 7, even with
`ANTIGRAVITY_WORKER_ALLOW_UNSANDBOXED=1`. Only the agy child gets `HOME=~/.agy-<name>`; the
tiers file, the work dir and the captures stay under the real `$HOME`.

**What the sandbox adds.**

- Every run, with or without an account: read access to every existing `~/.agy-*` directory
  is denied, except the current file slot. A directory's real path is denied too, so a
  symlinked directory cannot dodge the rule. A run never sees the login of another slot
  directory that exists when the run starts; dangling links, non-directory entries and slots
  created during a run are not covered.
- A file slot additionally: writes are allowed only under the work dir, `~/.agy-<name>/.gemini`,
  `~/.agy-<name>/.antigravity` and `/dev` (the real `~/.gemini` is not writable), with the usual
  hook, plugin and settings carve-outs applied to the slot's paths; `process-exec` of
  `/usr/bin/security` is denied; and reading the default slot's token file
  (`~/.gemini/antigravity-cli/antigravity-oauth-token`, and its real path) is denied. The
  credential-directory read denies stay based on the real `$HOME`.

Limitation: denying `/usr/bin/security` redirects agy's own login storage into the slot. It
does not stop a run that has already broken the tool block from copying a binary into a
writable state dir and executing it. Exec cannot be denied there, because agy itself runs
helpers from its state dir (for example `.gemini/antigravity-cli/bin/`).

Every path interpolated into the sandbox profile is checked for scheme metacharacters (`"`,
`(`, `)`, `\` and control characters); a path that fails exits 8.

Exit codes for this feature: 2 = accounts file, name or slot directory unusable (or
`apikey` with a file slot); 7 = a file slot without `sandbox-exec`; 8 = an unsafe path in the
sandbox profile. `call-worker.sh` records the account the policy picked for a candidate as an
`account:` line in the capture header, also on an unavailable capture (preflight failed), so it
names the pick, not proof that agy ran on it.

## Tiers file

Argon model ids are separately metered, so the worker refuses them: if any model id in the
tiers file (`.model` or the value after any `--model` in any tier, compared case-insensitively)
contains `argon`, it prints `Argon ids are not accepted` and exits 2 before resolving a model —
even when the Argon id sits in a tier this call does not use. agy is never invoked and the
preflight reports it as `probe exited 2` (exit 5). Pin a flash id instead.

The tiers file must be exactly one JSON object of the expected shape; extra JSON documents, a wrong
shape, or a raw NUL byte anywhere in the file (jq would silently stop reading there) make the
worker refuse as malformed (exit 2) before any Argon scan.

The model pin lives in `~/.agent/antigravity-tiers.json` (canonical; override with
`ANTIGRAVITY_TIERS_FILE`). The pre-2026-09 path `~/.gemini/antigravity-cli/agent-tiers.json` is a
legacy copy: the worker migrates it (copy, never delete) only when the canonical file is absent,
and `setup.sh --doctor` WARNs when both exist and differ, since only the canonical one is read.
`~/.gemini/agent-tiers.json` is the retired gemini adapter's file and is unrelated to this lane.

## Native hooks (plugin)

agy loads hooks from plugin folders. `setup.sh --antigravity` installs one so the core guards
(`pre-tool-guard.sh`, `secret-content-scan.py`, `check-hardcoding.py`, `tdd-guard.py`,
`spec-gate.py`, `floor-guard.py`, the r4 mutex hooks) run in front of agy's own tool calls. The `PostToolUse`
hooks (`circuit-breaker.py`, `verify-observer.py`, `r4-file-mutex-register.sh`) and the Stop
gates run after the fact as observers; see "Events and tools". Measured on 1.2.12 against a
workspace plugin on 2026-09-29; the global folder below is documented but its loading by a real
agy was not measured.

**Install / uninstall.** The plugin folder is
`${AGENT_ANTIGRAVITY_PLUGIN_DIR:-$HOME/.gemini/config/plugins/agent-harness}` and holds
`plugin.json` plus a rendered `hooks.json` with the absolute path of `adapter.sh`.

```bash
bash setup.sh --antigravity                        # installs the plugin (idempotent)
python3 adapters/antigravity/install-plugin.py --root "$PWD" --check      # NONE | BROKEN | OK
python3 adapters/antigravity/install-plugin.py --root "$PWD" --uninstall  # removes our two files
```

The installer never reads or writes `~/.gemini/config/hooks.json` (other tools register
there) or `~/.gemini/antigravity-cli/settings.json` (agy rewrites it itself). It refuses a
target folder whose plugin is not `agent-harness`, refuses a framework root containing shell
metacharacters (`"`, newline, backtick, `$`, backslash, control characters), and uninstall
keeps any file you added to the folder (a small `.agent-harness-owned` marker stays with it, so
a later install or uninstall still recognizes the folder as ours; the marker goes when the last
file does). `setup.sh --doctor` reports the plugin as PASS (hooks
point at an executable adapter), WARN (not installed while `agy` is on PATH) or FAIL (broken).
Restart any running agy session after installing.

**Events and tools.** The plugin wires `PreToolUse`, `PostToolUse` and `Stop`, one adapter
command per event (agy sends no event name on stdin, so it comes from argv). The `PreToolUse`
matcher is
`run_command|send_command_input|write_to_file|replace_file_content|multi_replace_file_content`
(`PostToolUse` omits `send_command_input`). The adapter maps them to the canonical `Bash`,
`Write` and `Edit` events (`send_command_input` becomes a `Bash` event carrying the typed
`Input`: text sent into a live shell is a command in all but name, and a call without a string
`Input` is denied unless it only sets `Terminate`; `multi_replace_file_content`
becomes one `Edit` per chunk, capped at 100) and runs the same core-hook chains as the Codex
template; `core/tests/antigravity-adapter-test.sh` fails if the two drift. Mapping and canonical
fields: [`docs/hook-protocol.md`](../../docs/hook-protocol.md) §13. `PostToolUse` hooks
(`circuit-breaker.py`, `verify-observer.py`, `r4-file-mutex-register.sh`) run after the call as
observers and their stdout is discarded, so circuit-breaker's "change your approach" context
never reaches the model on agy (only its state file and the r4 register hook's side effect are
effective). Relaying `PostToolUse` context to agy is unmeasured. The argument keys of
`send_command_input` (`Input`, `Terminate`) come from agy's binary, not from a live call; a
shape mismatch is a fail-closed deny.

**Decisions and why `{}` is not used.** On agy 1.2.12 a PreToolUse stdout of `{}` is a DENY
(measured). A hook `{"decision":"allow"}` behaved like `ask` in headless and did not bypass the
`write_file` permission (M5); its grant semantics are otherwise unmeasured, so the adapter never
emits it (D1) and never prints `{}` as a pass-through. When no core hook objects it prints
`{"decision":"ask"}`, which makes agy fall back to its own permission handling (the command ran
when no rule matched). A core-hook deny becomes `{"decision":"deny","reason":...}`. A core-hook
`ask` (a guard demanding a human, for example `git commit --no-verify`) becomes
`{"decision":"force_ask","reason":...}`: agy documents plain `ask` as respecting the user's
`permissions.allow` rules and Always-Allow cache, so a matching rule such as `command(git commit)`
could satisfy it silently, while `force_ask` ignores them. That difference comes from agy's
bundled hook docs; no live probe combined a hook `ask` with an allow rule, and headless
`force_ask` behavior (no one to prompt) is unmeasured. Advisory-only context stays a plain `ask`
with a reason (it needs no confirmation). Every failure (a missing or non-executable hook,
timeout, bad JSON, exit code other than 0, an exhausted 25s budget, malformed stdin, an
unverified argument shape) is turned into an explicit deny; a malformed
`AGENT_ANTIGRAVITY_BUDGET_S` falls back to 25. PostToolUse always prints `{}`. Unknown tools
get the bare `ask` plus a stderr note.

**Worker mode.** `antigravity-worker.sh` exports `AGENT_ANTIGRAVITY_WORKER=1` for every
dispatch. When the adapter sees exactly `1`, PreToolUse denies every matched tool call with
"review worker: tools are disabled" without running a hook (a review needs neither exec nor
write), PostToolUse prints `{}`, and Stop stops. Whether an arbitrary parent environment
variable reaches the hook process is not measured; if it does not, the core hooks run under
the worker's sandbox and any failure is a deny. Independently of that, the worker writes a
workspace plugin into its own scratch directory (`.agents/plugins/agent-worker-deny/`, the
layout measured in M1) whose static hook is described under "Worker threat model" (matcher
`".*"`: every tool denied in review mode, a web allowlist with `--web`). It needs neither the
variable nor the global plugin, and a worker that cannot write it exits 2 before agy starts
(and before any API key is exported).

**Stop loop guard.** A core Stop hook that returns `block` becomes
`{"decision":"continue","reason":...}` once. The adapter keeps a marker under
`${AGENT_STATE_DIR:-$HOME/.agent/state}/antigravity-stop/<conversationId>` (the id must match
`^[A-Za-z0-9-]{1,64}$`, otherwise no hook runs and the answer is `stop`). While the marker
exists the next Stop answers `stop` and removes it, so the gate cannot loop; markers older
than 6 hours are ignored, and if the marker cannot be written the adapter answers `stop`.
The Stop chain shares one 25s budget (below the 30s `timeout`), but `brain-capture.py` and
`session-close.sh` each keep a reserved 20% slice, so a slow `session-quality-gate.py` (at most
the remaining 60%, about 15s) cannot starve them. A completion gate that overruns its slice is
killed, reported on stderr ("did not finish"), and its verdict is not applied: `completion_tests`
that take longer than that cannot gate on agy. `session-quality-gate.py` attributes edits to the
session from agy's `transcript_full.jsonl` shape (`tool_calls[].args.TargetFile` of the three
write tools) as well as Claude's. Advisories it prints are not relayed (Stop relays block only).

**Not covered.**

- No `SessionStart`, `UserPromptSubmit` or `SessionEnd` equivalent is wired (agy's own event
  set has none that maps cleanly); `PreInvocation`/`PostInvocation` are left unwired.
- Tools outside the matcher are not guarded: `view_file`, MCP tools, browser tools,
  `invoke_subagent`, `command_status` (read-only) and anything else agy adds. The tool set was
  not enumerated from a live agy; only `send_command_input` was added after review.
- Interactive `ask`/`force_ask` UX is not measured, so the user-visible behavior of the
  pass-through with a matching permission rule, and of `force_ask` headless, is unverified.
- Relaying `PostToolUse` `additionalContext` or `Stop` advisories to agy is unmeasured; both are
  discarded.
- Whether a hook deny still holds under `--dangerously-skip-permissions` is not measured (the
  probe was blocked). Do not rely on the plugin as the only control in that mode.
- Whether agy honors `{"decision":"continue"}` on Stop, and whether a `PostToolUse` `error`
  can be a non-string, are unverified (the adapter stringifies non-strings).
- Because the hook's cwd is the plugin directory, the adapter takes the workspace from
  `run_command`'s `Cwd` or `workspacePaths[0]` and never from its own cwd.

## Worker threat model (drift from 1.1.14)

The 1.1.14 matrix above showed shell exec denied by default. On 1.2.12 headless, an
`echo` via `run_command` ran with **no allow rule** (measured, while a hook returned `ask` or
`allow`), and a hook `allow` did not bypass the `write_file` permission (the write was still
auto-denied). Inferred, **not measured on 1.2.12**: that agy applies the user's
`~/.gemini/antigravity-cli/settings.json` `permissions.allow` (for example `command(touch ...)`)
to worker runs because the worker uses the real HOME, and what a run with no hook at all does
for other commands. So "fail-closed by default" is not assumed. The controls that hold are:

1. the OS `sandbox-exec` profile: deny-write outside the scratch directory and agy's state dir,
   deny-read of credential stores and of the user-level skill folders ("Skill list" below).
   Inside the writable `~/.gemini` it now also denies writes to
   `config/hooks.json`, `config/plugins/` and `settings.json`, so a prompt-injected command
   cannot plant or replace a hook that would later run unsandboxed in your interactive agy
   (`antigravity-cli/settings.json` stays writable because agy rewrites it itself). It does **not**
   stop reads of environment variables or network egress;
2. a workspace tool-allowlist plugin written into the scratch directory before agy starts
   (static hook, no environment or adapter dependence; the hook decides only from what was
   baked into it when the file was written), plus the adapter's worker-mode deny
   (`AGENT_ANTIGRAVITY_WORKER=1`), which depends on the variable reaching the hook (unmeasured);
3. `--dangerously-skip-permissions` stays forbidden.

### Skill list

agy puts the name, description and path of every skill it finds into the system text of each
request. Those descriptions are written for the user's own sessions and can hold names, business
details or project names, and a worker run has no tool left to open a skill with. agy documents no
switch for the list (docs/skills and docs/cli/headless, read 2026-12-26), so the sandbox makes the
user-level places it reads skills from unreadable, each under its real path too: `.agents/skills`,
`.gemini/skills`, `.gemini/antigravity-cli/skills`, `.gemini/config/skills`,
`.gemini/config/skills.json` and `.gemini/config/plugins/<name>/skills` in the run's HOME. agy's
built-in skills, the user's guide (`.gemini/AGENTS.md`) and the hook and plugin config stay
readable. If one of these places is, or links to, a path with a quote, parenthesis, backslash or
control character, or links to a folder that holds the run's own work folder, the run stops with
exit 8 and names the place. Through `call-worker.sh` only a failed preflight shows; run
`antigravity-preflight` by hand to read the reason.

Measured on agy 1.6.4, 2026-12-26. Default slot: the system text went from 61,641 characters with
82 user-level skills to 25,633 with none, and the run answered normally. Throwaway HOME: with its
`skills/` unreadable a plugin still loads and keeps its hook (`agy plugin list`). Not covered: a run
without the sandbox (`ANTIGRAVITY_WORKER_ALLOW_UNSANDBOXED=1`), the skills of a plugin registered
from another folder in `plugins.json`, and the file paths in agy's own text, which carry the login
name of the machine.

### Tool allowlist hook (review vs `--web`)

The plugin's `PreToolUse` matcher is `".*"` in both modes, so every tool call reaches the hook;
the `Stop` hook always answers `{"decision":"stop"}`.

| mode | tool call | hook answer |
|---|---|---|
| review (default) | any | `{"decision":"deny","reason":"review worker: tools are disabled"}` |
| `--web` | `.toolCall.name` is exactly `search_web` | `{}` (no decision) — agy's own permission rules decide; the worker never answers `allow` |
| `--web` | any other name (including `read_url_content` and `read_url`), empty or missing name, missing `toolCall`, unparseable input, more than one JSON document, a NUL byte, jq failure | `{"decision":"deny","reason":"web worker: only web search is allowed"}` |

Only `.toolCall.name` counts: an args payload containing `"name":"search_web"` does not turn a
`run_command` into a pass. The web hook reads the name with `jq` called by the absolute path
resolved when the file is written; a path that fails the same character allowlist as the scratch
directory refuses `--web` (exit 2). The plugin is still fail-closed: not written means no start
and no API key. In `--web` mode the worker also runs the generated hook once with a `search_web`
call (must print exactly `{}`) and once with `run_command` (must print a deny line)
before agy starts; any other result (a jq too old for the expression, say) exits 2 with "web hook
self-test failed".

Measured on agy 1.5.2, 2026-11-07 (5 headless runs under this worker's sandbox profile, workspace
plugin hook):

- the workspace plugin at `<cwd>/.agents/plugins/<name>/` still loads on 1.5.2;
- the `PreToolUse` hook's stdin is one JSON object with the keys `artifactDirectoryPath`,
  `conversationId`, `lastUserInput`, `modelName`, `stepIdx`, `toolCall`, `transcriptPath`,
  `workspacePaths`; the tool name is `.toolCall.name`, its arguments `.toolCall.args`;
- the matcher `".*"` catches every tool call;
- tool names seen: `search_web` (args `query`, optional `domain`), `read_file` (arg `Path`, local
  paths only — a URL fails inside agy) and `run_command`;
- a hook `{"decision":"deny"}` does not end the run and leaves no trace in the envelope's
  `denied_actions` or in the soft-deny notice: with every tool denied, a review prompt finished
  with status SUCCESS and a normal answer (the model tried `run_command` once), so denying every
  tool is safe for the worker's success checks;
- `{"decision":"ask"}` hands the call to agy's own permission rules, and `search_web` then ran
  headless with no approval on two different accounts.

Re-measured on agy 1.5.30, 2026-12-13: a hook `{"decision":"ask"}` now raises a tool confirmation
that headless mode soft-denies — the envelope ends SUCCESS with an empty response and
`denied_actions: [{"action":"custom","display_name":"WebSearch"}]` — on both accounts, and neither
`--settings` allow rule `custom(WebSearch)` nor `custom({"pluginID":"agent-worker-deny"})(WebSearch)`
cleared it. A hook answering `{}` (no decision) leaves `search_web` to agy's own rules, and the
same web prompt then ran headless with no approval and a normal answer, so the web hook answers
`{}`. Every other tool call is still denied.

Unmeasured: `read_url_content` was never called by the model, so **URL reading is off** in `--web`
(both `read_url_content` and `read_url` are denied). The hook cannot restrict a URL tool's argument,
and a prompt-injected page could point it at `localhost` or a private-network address while the
sandbox keeps the network open. Before turning it on, measure: where the fetch runs (in agy's
process, under this sandbox profile, or on the vendor side), whether agy approves it headless, what
a redirect to a loopback address does, whether `file://` works, and the argument key. The hook would
then also need an argument check: `https` only, DNS names only — no IP literals, `localhost`,
`*.local`, `*.internal` or single-label names.
Also unmeasured: whether MCP tools, subagents or internal control tools pass through `PreToolUse`
at all; whether agy expands `@<path>` inside a `-p` prompt.
Before this hook the deny matcher listed only the exec and write tools, so `read_file`
and `search_web` went through; review mode now denies them, and `--web` is the only way to a
search. A `--web` prompt and every search it triggers leave the machine: keep credentials,
customer data and private code out of it.

With `ANTIGRAVITY_AUTH=apikey` the key is in the environment of agy and its sandbox, so a
prompt-injected `env` call could read it if the deny plugin does not stop that call: the worker
exports the key only after writing that plugin and refuses to start when it cannot. Live loading
of a workspace plugin was measured, but the deny matcher and that the hook is not skipped in a
worker run were not exercised against a paid dispatch. Prefer the keyring path unless you need
the API key. In keyring mode the worker does not scrub an ambient `GEMINI_API_KEY` inherited
from its caller.
