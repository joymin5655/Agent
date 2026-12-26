# Model routing — cross-runtime tier policy

One canonical mapping from **work class → model tier**, applied across the
three supported runtimes (Claude Code, Codex CLI, Antigravity CLI). In the Claude
column, **specialist pins are enforced** (agent frontmatter + the
`validate-plugin` CI drift guard — see `skills/supervise/SKILL.md` → Model
policy); the judgment-unpinned rule and per-call MID/LOW dispatch overrides
are documented conventions (CI cannot check a call-time value). The Codex and Gemini columns
are **conventions carried by the adapter templates**: those runtimes read
their own config files; the harness never switches a model at runtime.

## The ladder

Three rungs, plus an orthogonal *effort* dial (reasoning effort / thinking
budget) that exists on every rung:

| Rung | What runs here | Cost intuition |
|---|---|---|
| **LOW** | Mechanical work: build/type/lint cleanup, lookups, searches, fan-out workers | ~0.1–0.2× the workhorse |
| **MID** (workhorse) | Implementation, code review, verification judges | baseline |
| **TOP** | Planning, architecture, orchestration judgment, deep design (opus-class @ high effort) | 2–5× the workhorse |
| **TOP-F** | Completion verdicts only — a reserved sub-rung, not a general escalation target (fable-class @ max effort). No shipped agent pins it: `security-reviewer` moved to TOP (opus @ high) on 2026-10-16 | ≥TOP |

TOP and TOP-F are both "the top rung" for cost-intuition purposes; the split
is about which verdict-shaped task may reach past TOP into the fable-class
ceiling, not a new cost tier for everything else (`spec.md` §7 Q3). Security
review held a TOP-F pin (fable @ max) from 2026-09-26 until the 2026-10-16
maintainer decision below. The exact model alias behind each class still lives only in its
consumer — an agent's `model:` frontmatter, an adapter's tier file — never
here.

**Fable policy (maintainer decision 2026-11-18).** Fable-class models are not a
default anywhere: they cost a lot and spend a large share of the weekly
subscription limit. The main session runs Opus; a task that truly needs Fable
is put to the user first and only then run. A subagent dispatch that asks for
`model: fable` is meant to be confirmed by the user before it runs — that
confirmation device belongs to the user's personal harness layer, not to this
public source. The TOP-F row above is therefore a reservation, never an
automatic choice.

**Effort before tier-up.** Before promoting a task one rung, raise the effort
dial *within* the rung first. A MID model at high effort beats a TOP model at
low effort for most bounded tasks, at a fraction of the cost. Frontier-model
vendor guidance now says the same — effort is the primary cost/latency dial;
prompt-side implications live in `docs/concepts/fable-5-prompting.md`.

## Work class → tier

Example IDs are a 2026-07 snapshot — model names drift; the tier semantics do
not. Prices are deliberately kept out of this document (they change faster
than any doc review cycle).

| Work class | Tier | Claude Code | Codex CLI | Gemini (agy) |
|---|---|---|---|---|
| Planning / architecture | TOP | Session's top model — agents **unpinned** (frontmatter absence = inherit) | `--profile deep` | top-tier model (tiers file TOP `--model`) |
| Orchestration judgment — work distribution, gate verdicts, result synthesis | TOP | Session's top model, main loop (never dispatched below the session model) | `--profile deep` | top-tier model (tiers file TOP `--model`) |
| Security review | **TOP** (opus @ high) | `security-reviewer` pin — see the `model:` pin in `agents/security-reviewer.md` | `--profile deep` | top-tier model (tiers file TOP `--model`) |
| Code review | MID | `code-reviewer` pin (sonnet-class) | mid model, caller-explicit `-m` + high effort | workhorse model |
| Persona/citizen review | MID | `persona-review-orchestrator` pin (sonnet-class) | mid model, caller-explicit `-m` + high effort | workhorse model |
| Implementation | MID | Dispatched at workhorse tier — explicit `model` override on the Agent dispatch; the session keeps judgment and dispatches hands | config default (unprefixed) | workhorse model |
| Verification judge (interim checks) | **MID floor** | **never below sonnet-class** — see Floors | mid model, high effort or above | workhorse model or above |
| Completion verdict (`/verify-completion` terminal judge) | **TOP-F reserved** | may escalate past the MID floor to a fable-class model (no shipped pin; the `security-reviewer` pin is TOP opus since 2026-10-16) when the dispatch is the terminal verdict, not an interim check | `--profile deep` | top-tier model |
| Mechanical fixes | LOW | per-call `model` override on the Agent dispatch (no low-tier agent is shipped) | `--profile quick` | lightest model |
| Lookups / search | LOW | per-call low-tier override | `--profile quick` | lightest model |
| Fan-out workers | **LOW default** | low-tier override; promote individual workers only when a task demands it | `--profile quick` | lightest model |

Implementation dispatches additionally require a cleared permission surface
before leaving the main loop: a background subagent auto-denies any tool call
that would prompt, and the shipped specialists are read-only — see
`skills/supervise/SKILL.md` § Dispatch pre-flight.

## Built-in agents (Claude Code)

Claude Code ships unpinned built-in subagents; with no frontmatter they inherit
the session's top model, which makes them the largest silent TOP-leak (a
2026-07-11 transcript audit measured 7/7 dispatches at the session top model).
The tier assignment:

| Built-in | Tier | How |
|---|---|---|
| `Plan` (design/architecture) | TOP | No override — inherit is intended; this is judgment work |
| `Explore` (codebase exploration) | **MID default** | Explicit `model` override on every dispatch. Deliberate exception to the fan-out-LOW default: exploration quality degrades visibly below MID, and a wrong map costs more than the tier saves |
| `Explore` (simple file/pattern lookups) | LOW | Explicit low-tier override when the task is a bounded search, not comprehension |
| `general-purpose` and other unpinned types | MID default | Same rule: an unpinned dispatch without an override is a policy violation, not a neutral default |

Synthesis of subagent results stays in the main loop (TOP — orchestration
judgment). `core/hooks/model-routing-observer.py` records every Task/Agent
dispatch's verdict (`override` / `pinned_specialist` / `inherit_top`; lifecycle
rows are `unclassified`) to
`.agent/logs/model-routing.jsonl`, so this convention is measured, not assumed.
`core/infra/manager-audit.sh` (consumed by `/manager-audit`) audits those
records after a supervise run — TOP-inherit leaks, floor violations, and a
relative spend ranking whose tier multipliers (LOW 0.15 / MID 1 / TOP 3.5)
are midpoints of the relative ranges above, never prices. Its `--global`
mode drops the plan-slug and run scope to sweep the *whole* routing log for
the same leaks that happen outside any supervise run — ad-hoc `Explore` /
execution dispatches that silently inherit the session top model — so the
convention is measured for one-off work too, not only inside `/supervise`.
Measurement alone doesn't change behavior — a 2026-07-11 audit found 7/7
dispatches inheriting silently even with the observer live — so
`core/hooks/model-routing-advisor.py` adds a decision-time counterpart: a
PreToolUse advisory on the same Task/Agent dispatches, one line of
`additionalContext` when a call is about to leak (see "What this policy
deliberately does not do" for why this stays advisory, not enforcement).

These two hooks only fire when a dispatch is *attempted* — they are blind to
the leak where the TOP model does the implementation directly and no
Task/Agent call happens at all. A 2026-09-02 transcript audit measured that
leak: 511 direct main-loop Edit/Write calls across 26 sessions (17 sessions
with 10+ edits, one at 65), with earlier single-fire advisories proven
insufficient — ignored well past their first warning. `top-edit-advisor.py`
added a third, accumulation-time layer: a PostToolUse advisory on the TOP model's own
Write/Edit/MultiEdit calls that repeated every +15 measured edits instead of warning once.
It was retired 2026-10-20 (unregistered; script and test since removed, see
`docs/gate-registry.md` § Retired gates), so the two dispatch-time hooks above plus `/supervise` now
carry the convention. It was advisory only: it never blocked and never switched a model.

## Intelligence placement — the advisor pattern

Three placements of TOP-tier intelligence exist, chosen by task shape
(economics and published measurements: `docs/concepts/cost-effective-harnesses.md`):

| Placement | When | This harness's instance |
|---|---|---|
| **Orchestrator** | Judgment concentrates upfront (plan, decompose, delegate) | The main-loop judgment rows above; `/supervise` wave dispatch |
| **Advisor** | Judgment is *scattered* across an exploratory task — each result reshapes what's worth trying next | `/supervise` audit-after-wave: a TOP-judgment checkpoint re-ranking MID execution mid-run |
| **Verifier / judge** | Judgment concentrates at review | `/verify-completion` refute-by-default judge (MID floor, below) |

Orchestrator corollary: **the brief's clarity is a cost control with the same
leverage as the tier pin.** The largest published orchestrator measurement
(Cursor's 2026-07 swarm run — same task, same final score, TOP-planner +
cheap-workers at roughly **1/8** the cost of TOP-everywhere) also measured the
failure mode: a frontier planner whose briefs were less explicit made the
cheap workers burn several times the tokens filling the gaps, erasing the
hybrid saving (`docs/concepts/cost-effective-harnesses.md`). An ambiguous
delegation contract silently converts planner savings into worker spend —
which is why the restatement-quality audit lane and the dispatch-prompt rules
(LE-9) sit in the cost path, not the style path.

The advisor rule worth encoding: **checkpoints stay TOP-tier and recur
mid-run.** A single upfront TOP ranking is not where advisor value
concentrates — measured on an exploratory ML-engineering task, the frontier
model's initial ranking was *anti-correlated* with outcomes, while recurring
mid-run checkpoints captured ~90% of frontier-solo quality at ~34% of the
cost (details in the concept doc). Cheap executors hill-climb marginal gains;
the checkpoint's job is stepping back and re-prioritizing. This stays a
documented convention — no new agent, no new mechanism, consistent with the
no-runtime-switching decision below.

## Floors

- **Verify/judge floor: never below the workhorse (MID) tier.** The
  refute-by-default judge in `/verify-completion` is a completion *gate*; a
  low-tier judge produces plausible-sounding false CONFIRMED verdicts and
  silently disables the gate. If the session itself runs on a low tier, the
  judge dispatch must carry an explicit model override up to MID.
- **Fan-out workers default LOW.** Sub-agents dominate token spend in
  multi-agent runs (~15× a single-context chat session —
  anthropic.com/engineering/multi-agent-research-system), which makes worker
  tier the single largest cost lever. Default fan-out workers to LOW and
  promote individually — never promote the whole wave.
- **Coordination-cost floor — when not to delegate.** Every handoff carries a
  roughly fixed cost: boundary tokens are billed at least twice (the lead
  writes a brief the worker reads; the worker writes a report the lead
  reads), and non-communicating parallel workers duplicate reads. Below a
  threshold task size this inverts the economics — on a small research task,
  solo TOP was measured *cheaper* than TOP-orchestrator-plus-cheap-workers
  (+60% markup for no benefit), while the same split on a large task hit 96%
  of the score at 46% of the cost
  (`docs/concepts/cost-effective-harnesses.md`). Delegate only when the
  delegated volume dwarfs the handoff; a dispatch whose payload is comparable
  to its own brief+report boundary has negative savings — do the work inline
  or fold it into an adjacent dispatch.
- **Prompt-cache preservation — reuse workers.** Each worker maintains its
  own prompt cache. Route repeat calls at the same context to the *same*
  worker (continue the live subagent with a follow-up message) instead of
  fresh-spawning per request — a fresh spawn re-pays the full context write
  uncached, and a low cache hit rate can erase the entire benefit of a
  cheaper per-token worker. Standing exception: **verifiers are always fresh
  spawns** — the verifier-isolation floor beats the cache saving.
- **Long-horizon implementation is not a LOW-tier task.** An external
  benchmark with a program-based verifier (github.com/datacurve-ai/deep-swe:
  113 long-horizon SWE tasks, 0.3% false-accept; leaderboard as of 2026-05,
  press-reported) shows light-tier models trailing the top tier by ~40+
  points on this class of work. Cited here as cost/performance reference
  data, not as a harness design source. LOW is for *bounded* mechanical work
  — lint/type cleanup, lookups, fan-out scans — where the task either
  succeeds cheaply or fails visibly. A light model that fails the task saves
  nothing; its cost saving is negative.

## The effort axis

Tier (which model) and effort (how hard that model thinks) are two separate
dials — a vendor-published 2026-09 study ("Spending your effort", vendor
blog, 2026-09) measured effort as the primary *verification-budget* dial:
raising it buys large accuracy gains only in domains with many hidden edge
cases (security 64%→87%, hardware 34%→75% in the cited study), and buys
almost nothing in ops/docs-shaped work — because a detailed enough spec
already forecloses most of the edge cases effort would otherwise have to
find. That is the same finding `spec-gate` already assumes operationally: a
task that passed the spec gate with a concrete spec is safe to implement at
low effort, because the spec did the edge-case work up front; a task with no
spec is where effort has to do it instead.

Default effort per pipeline stage (a starting point per call —
`docs/concepts/fable-5-prompting.md` rule 1, "effort before tier-up", still
governs promoting effort before promoting tier):

| Stage | Default effort | Why |
|---|---|---|
| `/spec` (brainstorm → spec.md/plan.md) | low | Interview + read-only probing do the edge-case-finding; the model is drafting against what the user already surfaced, not discovering it |
| `/supervise` implementation waves | low → medium | A wave dispatched against an approved, concrete plan is spec-gated work — the plan already forecloses most hidden edge cases; promote to medium only for a wave with no prior spec-gate pass |
| Code review (`code-reviewer`, council lanes) | high | Reviewing is exactly the "hidden edge case" shape the vendor study measured gains in — a shallow pass misses the defect it exists to catch |
| `/verify-completion` terminal verdict | high | A refute-by-default judge that verifies at low effort silently degrades into a rubber stamp — the gate's entire value is in the verification budget |
| Security review (`security-reviewer`) | high | Pinned `opus` @ `high` by a 2026-10-16 maintainer decision: latency vs benefit — security review passes took 22–26 min at fable @ max. History: the 2026-09-26 `max` pin rested on the vendor study's largest measured gain in this domain (64%→87%) and was the one TOP-F reservation; a missed finding is still a security incident, so `high` effort stays and the tier stays TOP (see The ladder). Later changes to this row's model or effort are recorded in the routing-table update log (`~/.agent/logs/model-radar.jsonl`, see Currency log) |

**Advisory nudge.** `core/hooks/model-routing-advisor.py` adds one short note
(inside its single `additionalContext` object, combined with the missing-`model`
note when both apply) only when a Task/Agent dispatch's description or first 500
prompt chars name a risk area — security, auth, concurrency, storage/database,
migration — and carries no valid `effort`: use `effort: high` if an effort
policy applies. A missing `effort` alone is never nudged (Claude's Agent tool
guidance sets effort only on request), and the per-wave default table lives in
`skills/supervise/SKILL.md`. It never blocks; registry-pinned specialists and
`Plan` stay silent. The rationale ("lower effort misses edge cases") is an
assumption registered as the `effort-floor` row in `docs/gate-registry.md`,
not a measurement made in this repo.

**How the harness records this today.** Effort is not yet a silent default —
it is a stated field: agents carry an `effort:` value alongside their
`model:` pin in frontmatter, and the dispatch-observation hooks that already
log tier decisions (`model-routing.jsonl`) log the effort level a call
actually ran at, so the table above is checked against what happened, not
just what this doc recommends.

## Enforcement map

| Runtime | Mechanism | Where |
|---|---|---|
| Claude Code — specialist pins | `model:` frontmatter, **enforced**: CI `validate-plugin` drift guard reconciles registry ↔ frontmatter | `agents/*.md`, `agents/master-registry.json` |
| Claude Code — judgment unpinned / per-call MID (execution dispatch) & LOW overrides; coordination-cost check and worker-reuse (cache) | Convention, documented not CI-checked (frontmatter *absence*, call-time overrides, and call-time reuse-vs-spawn choices are not statically verifiable) | `skills/supervise/SKILL.md` Model policy |
| Claude Code — decision-time reminder | `model-routing-advisor.py` (PreToolUse Task/Agent), advisory: one-line `additionalContext` nudge, never blocks, decision stays with the dispatcher | `core/hooks/model-routing-advisor.py`, `docs/gate-registry.md` GATE model-routing-advisor |
| Claude Code — accumulation-time reminder | Retired 2026-10 (unregistered; script removed, git history has it) | `docs/gate-registry.md` § Retired gates |
| Codex CLI | GPT-6 named profiles (per-profile config files): `quick` = LOW (`gpt-6-luna` @ low effort), `mid` = MID (`gpt-6.1-sol` @ medium effort, pinned like the other two), `deep` = TOP (`gpt-6.1-sol` @ high effort); `model_reasoning_effort` is the effort dial; all three set `[features] fast_mode = false` / `ultrafast_mode = false` so worker lanes run at standard speed instead of inheriting an interactive Fast `service_tier` | `adapters/codex/codex-config.toml.template` + `quick.config.toml.template` / `mid.config.toml.template` / `deep.config.toml.template` |
| Antigravity (the live gemini lane) | Tiers keyed by model ID in a single tiers file the antigravity-worker resolves per call — MID/TOP entries, moved from the vendor-owned directory to a harness-owned path so an agy CLI reinstall can't silently reset the pin; `--effort` flag optional alongside the tier's own baked-in reasoning level | `~/.agent/antigravity-tiers.json` (installed from `adapters/antigravity/antigravity-tiers.json.template`), `adapters/antigravity/antigravity-worker.sh` |
| Claude Code — purpose launchers | Session-start human choice of tier (`claude-build`/`claude-quick`/`claude-research`); a launcher presets the model before the session exists — the allowed side of the no-runtime-switching line | `adapters/claude-code/launchers/`, `docs/launchers.md` |

**Codex pin drift**: the Codex row's model IDs are a snapshot. Which family each tier uses
lives in `~/.agent/codex-tiers.json` (`adapters/codex/codex-tiers.json.template`, families
only — no model IDs, same rule as the antigravity tiers file), and
`core/infra/codex-models.py` resolves the current ID from codex's local catalog, probes it,
and updates the profile on request (models whose probe failed are skipped for 30 days, so an
unusable catalog entry does not re-raise the advisory). `call-worker.sh` also retries once on the successor
when codex rejects a pinned model. Details: `adapters/codex/README.md`.

## Cross-vendor second-opinion lane

A Claude session can dispatch Codex as a review/verification **second
opinion** — a different vendor's model judging the same diff or claim, so a
shared blind spot doesn't survive review.

- **SSOT (machine-readable): `core/infra/backends.json`** — role → backend →
  CLI argv. Roles shipped: `second-opinion-review`
  (codex, the 3rd and final review opinion) and `second-opinion-verify`
  (gemini TOP, claim and evidence piped on stdin; falls back to codex only when
  Gemini cannot run — what happens after a Codex answer is decided then),
  `third-opinion-review` (gemini TOP, the council's 2nd review opinion), `review-google`
  (gemini MID, the routine external review outside the council, so the policy's MID account
  order applies; no fallback) and `cross-review` (codex, falls back to the
  host's `claude` CLI — see "Cross-company review" below). `research-google`
  (gemini, MID, `args_extra: ["--web"]`, no fallback, not a council voting lane)
  is open-web research and fact-checking with cited URLs: the antigravity worker's
  `--web` mode lets web search through to agy's own
  permission rules and denies every other tool (URL reads are off until measured; no
  local files); the default
  review mode denies all tools. Its prompt leaves the machine, so it carries no
  credentials, customer data or private code. The worker also refuses Argon model
  ids (separately metered) anywhere in its tiers file.
  Model names deliberately never appear in the registry or the dispatcher: each
  vendor's adapter profile owns its tier (the rows above — `codex --profile
  deep` is the TOP-tier reasoning profile; the antigravity worker pins its
  model in `adapters/antigravity/antigravity-tiers.json.template`), so tier
  policy stays in one place. The harness ships three vendor lanes: Claude Code
  (host), Codex (openai) and Gemini through the Antigravity CLI `agy` (google).
- **Gateway backends (2026-07-30; none shipped since 2026-10-08).** A CLI that
  is one credential reaching many vendors registers as several backends, each
  carrying the vendor it actually reaches plus a `"gateway": "<cli>"` field. The
  split is not cosmetic: a second opinion is only independent when its vendor
  differs from the dispatching session's, and a single `"vendor": "aws"`-style
  entry would hide a Claude-session-reviewing-Claude lane behind a label that
  looks cross-vendor. The only gateway was Kiro (`kiro-openai`, `kiro-zhipu`,
  `kiro-anthropic`), retired with the other lanes below; the registry field and
  the isolation that follows stay supported.
- **Gateway isolation.** A gateway CLI resolves its profile from the working
  directory first (kiro: `./.kiro/agents/<name>.json` beat `~/.kiro/agents/...`
  — measured), so `call-worker.sh` dispatches any backend carrying `"gateway"`
  from a neutral `mktemp -d` it owns, never the caller's cwd. Otherwise the
  repository under review could replace a read-only profile with a
  `shell`+`write` one; a pre-dispatch scan cannot close that (plant-after-scan
  wins). Non-gateway backends still inherit the caller's cwd.
- **Gemini backend: retired (2026-07-17) for direct `oauth-personal` access,
  re-enabled (2026-08-20, #114) via an Antigravity worker bridge.** Upstream
  deprecated `oauth-personal` for individuals (gemini-cli 0.44–0.46 throws
  `IneligibleTierError`; a cached credential got 401 UNAUTHENTICATED). Rather
  than wait on that path, the `gemini` backend in `core/infra/backends.json`
  now dispatches through `antigravity-worker` (`cmd`) with an
  `antigravity-preflight` health probe — `enabled: true`, `third-opinion-review`
  live. `third-opinion-review` still carries `fallback: null` on purpose —
  falling back to an openai-vendor lane would duplicate the codex lane's vendor and
  fake the council's independence signal; an absent lane is reported absent
  instead of silently substituted. The direct Gemini CLI adapter (shell wrap,
  `gemini-worker`, session wrapper, settings template) was retired on 2026-10-09
  and is no longer shipped (see **Retired lanes** below); no backend referenced it (the
  `gemini` backend dispatches through `antigravity-worker`), so it held no
  council or gate vote.
- **Retired lanes (2026-10-08).** The grok advisor lane (`advisor-third`,
  `/council-review --with-grok`), the kiro gateway lanes (`kiro-openai`,
  `kiro-zhipu`, `kiro-anthropic`), the openrouter free advisor lane
  (`advisor-free`, `--with-free`) and the `claude-ox` launcher were retired by
  the maintainer. None held a council or gate vote, so review and gate outcomes
  are unchanged. The direct Gemini CLI adapter followed on 2026-10-09 (see the
  Gemini backend note above). The files are no longer in the tree; git history
  has them (0.16.3, commit `5338353`), and
  `git show 5338353:legacy/lanes-2026-10/README.md` has the reasons and what
  restoring a lane takes.
- **Dispatcher: `core/infra/call-worker.sh <role> < prompt.md`** — captures
  the reply to `~/.agent/workers/<project-key>/<ts>-<role>.md` (key = sha256 of the
  caller's project root, first 12 hex; override with `AGENT_WORKERS_DIR`), appends
  an index row to `reviews.jsonl` beside it and a lane row to
  `~/.agent/logs/council-lanes.jsonl`, and prints the path. `reviews.jsonl` rows are written for EVERY terminal status
  (complete, failed, timeout, rate-limited, unavailable), so a consumer must filter
  `status == "complete"`; `diff_key` is the staged risk-file key from
  `review-evidence.py key --staged` (null when unset). Review and commit must run in
  the same worktree: a linked worktree is its own project, with its own key. External
  calls cost money, so without approval it refuses (exit 3). Approval is
  `AGENT_WORKER_YES=1` (a person approved the spend) or a usage-policy command
  (below). The gate is env-only by design — a headless caller cannot answer an
  interactive confirm; the session that owns the user relationship asks
  first, then sets the env per invocation. A missing CLI names the missing tool (exit 127), a
  fallback records why the primary was skipped, a hung worker is killed at
  `timeout_s` (exit 124). `AGENT_WORKER_DISABLE=<name>[,<name>...]` in the caller's
  env — a name is a backend (`gemini`) or a vendor (`google`, every backend with that
  vendor, so it survives a lane rename) — refuses those backends like `enabled: false`
  (before the preflight), for a shared machine where one login profile must not bill a
  vendor CLI signed in to someone else's account; an unknown name is warned about.
- **Usage-policy approval (2026-10-29).** With `AGENT_WORKER_POLICY_CMD` set to the
  absolute path of one executable (it must start with `/`: no shell evaluation, no PATH
  search, and no relative path, which would resolve inside the repository under review),
  the dispatcher runs `<cmd> check --lane <vendor> --role <role> --hold <call-worker pid>`
  once per candidate backend, after the CLI-presence check and before the preflight (a
  probe can be billable too), and it does so even when `AGENT_WORKER_YES=1` is set. Exit 0
  means go (`approval: policy`). Exit 3 means not approved: the backend runs only with
  `AGENT_WORKER_YES=1` (`approval: user`), otherwise the dispatcher exits 3. Exit 75 means
  that vendor is capped: the backend is unavailable with reason `capped: <JSON "reason" or
  the first output line>` and the fallback is tried, whatever YES says, because raising a
  cap is the user's own decision in the policy. Any other exit, a hang past
  `AGENT_WORKER_POLICY_TIMEOUT_S` (default 30; the policy runs as its own process group
  and the whole group is killed) or a command that is set but not callable fails closed
  (exit 3), YES or not. A backend with `"account_slots": true` (the `gemini` lane) is asked
  with `--accounts` appended; the policy may then add `"account": "<name>"` to its exit-0
  JSON, which reaches only that candidate's preflight and worker as `AGENT_WORKER_ACCOUNT`
  (see `adapters/antigravity/README.md` "Accounts"); a malformed name fails closed (exit 3).
  The `codex` lane also sets `"account_slots": true` and declares `"account_home"`
  (`CODEX_HOME`, prefix `.codex-`): a picked account `<name>` runs that candidate's preflight
  and worker with `CODEX_HOME=$HOME/.codex-<name>` after the directory passes the ownership /
  mode / no-symlink checks, else the candidate is unavailable (`adapters/codex/README.md`
  "Accounts"). A policy therefore has to accept `--accounts` on the `openai` lane too.
  With no policy set, `AGENT_WORKER_YES=1` is the only approval.
  An `anthropic` backend is not asked only while it is plainly the host's own
  subscription: the registry is the shipped one (`AGENT_BACKENDS_FILE` empty or that same
  file) and none of `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL`,
  `CLAUDE_CODE_USE_BEDROCK` or `CLAUDE_CODE_USE_VERTEX` is in the environment (each can
  route the CLI to per-call billing; presence counts, whatever the value, and the values
  are never printed or logged). Every `reviews.jsonl` row records `approval` (`user` or
  `policy`). An agent command may not remove the policy or the registry from the
  environment (`unset`, `env -u`, or `env -i` around call-worker: `pre-tool-guard.sh`
  4a2, a speed bump like 4a). Making the concurrent-call cap atomic is the external
  policy command's job.
- **Cross-company review (2026-10-29).** Review is symmetric: no company that wrote a
  change reviews it. `review-evidence.py author-vendor` prints every such company, sorted
  and comma-joined: the union of `AGENT_AUTHOR_VENDOR` (a comma list that only adds), the
  branch prefix (`claude/` `codex/` `gemini/` `agy/`), the working-copy folder prefix,
  every AI `Co-Authored-By` trailer of `merge-base(default branch)..HEAD` (HEAD alone
  without a merge-base) and every writing lane recorded in
  `<git dir>/agent-author-vendors`, whichever branch it ran on. Only when all of these are
  empty does it fall back to the saved runtime profile, else anthropic. An unknown vendor name in
  `AGENT_AUTHOR_VENDOR` is exit 2 in both `review-evidence.py` and `call-worker.sh`.
  `call-worker.sh` skips every backend of every listed company (the unavailable line says
  why; none left is exit 127, which the caller reports as a single-company review) and
  records the list as the row's `author_vendor`. A role without `"readonly": true` (e.g.
  `implementer`; review, verify and `advisor` roles carry it) appends a line
  `<company><TAB><branch>` (`<company><TAB>@<HEAD commit>` on a detached HEAD) to
  `<git dir>/agent-author-vendors` of the caller's checkout once its CLI has run, so that
  company cannot later count as an outside reviewer of the same work. Every line counts on
  every branch: a branch switch or rename carries the uncommitted change along, so a record
  bound to its branch would lose the author (the branch field is provenance for the person
  who clears the file). The line is written whatever the run's
  status, failed and timed-out runs included, not only on success as first specified: a
  run that fails can still have edited files. An agent command or a Write/Edit tool call
  may not rewrite or empty this file (`pre-tool-guard.sh` 4b, `secret-content-scan.py`);
  emptying it would leave the branch prefix as the only author signal. The file belongs to
  the checkout's own git dir, so removing a task's worktree after its PR merges clears it;
  in a checkout kept across tasks, the person deletes it once the recorded work is
  committed and reviewed. Until then a company that wrote there is never an outside
  reviewer there (the record errs toward blocking). The commit gate and
  the council summary count a lane as
  external only when its vendor is a known one outside both the commit-time set and the
  row's own `author_vendor` (the row can only narrow). The `cross-review` role is the
  one-reviewer form: author anthropic means codex reviews, author openai means codex is
  dropped and the `claude` backend reviews. That backend runs `claude -p --safe-mode
  --restricted --tools Read,Grep,Glob --strict-mcp-config --no-session-persistence`.
  `--safe-mode` and `--restricted` keep the reviewed repository's `.claude/settings.json`,
  the user settings and the commands they would run on their own (hooks such as
  SessionStart) out of the run; a SessionStart command planted in the reviewed repository
  ran without them and did not run with them (measured, claude 2.1.312). `--tools` limits
  the built-in tools to Read, Grep and Glob, and `--strict-mcp-config` with no
  `--mcp-config` loads no MCP server. The subscription login still works with this set;
  `--bare` does not read it and is not used. Review roles carry `"readonly": true`, which
  gives a codex backend `--sandbox read-only`, `-c skills.include_instructions=false` and
  `--skip-git-repo-check` (unless the backend's cmd, tier args or the role's own args carry
  it) ahead of the role's own args, and a fixed one-line isolation preamble leading the
  lane's stdin (a per-call copy: preamble, blank line, original prompt; no positional
  prompt); a sandbox argument of the
  role's own, in any spelling (`-s`, `--sandbox[=…]`, `-c sandbox_mode=…`,
  `--config=sandbox_mode=…`, `-csandbox_mode=…`), is a registry error (exit 2). The worker,
  and its preflight, get `AGENT_LANE=<role>` in their environment. Captures and ledger
  rows are created owner-only (`umask 077`), and each run that writes a capture also tries
  `chmod 700` on the workers directory and `chmod 600` on `reviews.jsonl`.
  - Limit: codex's read-only sandbox blocks writes, not command execution or file reads.
    A planted instruction in the reviewed repository can get secret file contents into a
    capture (true of the codex review lanes before this change too). Treat a capture as
    untrusted data and never copy its contents anywhere else as is.
  - What goes out beside the prompt: codex and agy put the name, description and path of every
    installed skill in front of each request. Those texts are written for the user's own
    sessions and can hold names, business details or project names, so a read-only codex role
    runs with `skills.include_instructions=false` (one review sent 32,998 characters less,
    codex 0.180.0, 2026-12-26; a role that needs the list can set it back to `true` in its
    `args_extra`, the later value wins), and the agy worker cannot read the user-level skill
    folders (`adapters/antigravity/README.md` "Skill list"). The one-line model check of
    `codex-models.py apply` leaves the list out too. Still sent: the user's global guide (codex's
    global `AGENTS.md`, agy's `~/.gemini/AGENTS.md`; neither CLI documents a switch for it), the
    `AGENTS.md` files of the folder a codex lane runs in, and file paths, which can carry the
    login name of the machine. For agy also the skills of a plugin registered from another folder
    in `plugins.json`, and everything in a run without the sandbox. A writing role such as
    `implementer` keeps the list, because it may need a skill. So keep personal details out of
    skill descriptions and global guides.
- **Consumption**: `/verify-completion --second-opinion` attaches the capture
  as evidence input to the semantic judge; the gate logic itself is unchanged
  (a second opinion informs the verdict, it never replaces the judge).
  `/council-review` consumes the review roles in parallel — gemini
  (`third-opinion-review`, architecture/consistency lens, the 2nd opinion) + codex
  (`second-opinion-review`, implementation-correctness lens, the 3rd and final
  opinion) beside the Claude `code-reviewer` agent — and synthesizes with citation verification against
  the actual files. Lens preambles (emphasis, not permission) live in
  `skills/council-review/SKILL.md` step 1.
- **Conditional council auto-escalation (2026-08-20).** A council-scale diff
  (changed lines ≥ `AGENT_COUNCIL_LINES` [200], changed files ≥
  `AGENT_COUNCIL_FILES` [10], or a risk-area path — `core/infra/council-threshold.sh`,
  mirroring `spec-gate.py`'s `GUARD_PATTERNS`) denies a plain Claude-solo
  `code-reviewer` dispatch (`core/hooks/council-escalation-gate.py`, PreToolUse
  Task/Agent) and points the caller at `/council-review --staged` instead. This
  is a LANE decision (Claude-solo vs. multi-vendor council), not the MODEL-tier
  escalation the policy rejects above — the per-call model still is whatever
  the dispatcher chooses; the gate only routes which reviewer(s) run. The
  cost approval (`AGENT_WORKER_YES=1` or the usage policy) is unchanged —
  the gate enforces routing, it does not pre-approve spend. Small/routine
  diffs are unaffected (silent allow); a diff below threshold never touches
  this gate.
- **Review cadence (2026-09-02).** Review dispatches are the second-largest
  routing cost after implementation, so cadence is a lever alongside model
  tier. `core/infra/review-tier.sh` (`skills/wrap/SKILL.md` step 1d's SSOT;
  it delegates the tier-2 judgment to `council-threshold.sh` rather than
  re-mirroring its risk-area patterns) assigns every diff exactly one tier:
  **tier 0** — docs-only or ≤`AGENT_REVIEW_SKIP_LINES` (default 50) non-risk
  code lines — skip, self-check only, no reviewer dispatch; **tier 1** — the
  common case — one `code-reviewer` pass at wrap/commit time; **tier 2** —
  council-scale (line/file threshold or a risk-area path) — `/council-review`.
  Risk-area paths (auth/secret/billing/migration) still get immediate review
  regardless of tier — `security-reviewer`'s dispatch timing is unchanged by
  this policy. Since 2026-10-16 the tier-2 size signal counts non-test,
  non-docs paths only (`council-threshold.sh` reports `excluded=<n>`; risk
  paths are still classified everywhere), and review rounds are capped at 2
  full-council / `security-reviewer` passes per PR/diff, with the fix delta
  alone re-reviewed from round 3 (`skills/council-review/SKILL.md` "Round cap").
- **Lane cost models (2026-08-20).** Onboarding is `/worker-setup`; this is
  its SSOT for what each lane actually costs. **antigravity (gemini lane)** —
  the user's Google account quota (Antigravity free/AI Pro tiers),
  authenticated via the OS keyring; a quota hit fails open (the lane is
  recorded `rate-limited` and skipped, retry later, no upgrade prompt).
  **codex** — the user's ChatGPT subscription quota (a codex call also hits the
  `AGENT_WORKER_POLICY_CMD` check when one is set). **claude** (the `cross-review`
  fallback) — the host's own subscription; it is never asked about spend.
- **Free-lane allocation (designed 2026-08-25,
  `.agent/plans/free-lanes-and-launchers/spec.md`).** The former
  "tier/cost-aware task allocation" follow-up is now designed, and the
  allocation mechanism is deliberately *human-held and deterministic*: a
  purpose launcher chosen at session start (`docs/launchers.md`) decides the
  session's tier — prefer-free-over-metered is a standing caller guideline,
  never a classifier (see § What this policy deliberately does not do). The
  opt-in council flags that once also decided which free advisory lanes run
  were retired with those lanes (2026-10-08). New free lanes are wired only
  when all four GO criteria hold (sustained card-free quota; OpenAI-compatible
  endpoint; ToS clean for proprietary code; adds a vendor not already in the
  roster) AND a consumer role needs the lane. Evaluated 2026-08-25: **NVIDIA
  NIM — deferred** (trial-only credit pool; API Trial ToS forbids confidential
  input §2.6(a) yet collects content to improve NVIDIA models §3.3);
  **Groq — strongest future candidate** (sustained, OpenAI-compatible,
  ~14,400 req/day), unwired pending a role that needs its Llama/GPT-OSS-class
  roster; full survey in the spec doc.
- **Tests**: `core/tests/call-worker-test.sh` — PATH-stubbed backends, every
  contract path (including gateway cwd isolation, the usage-policy exits, author
  exclusion, the read-only sandbox and the lane marker), zero paid calls in CI;
  `core/tests/review-evidence-test.sh` — author resolution order and the
  author-aware commit gate and council summary.

## What this policy deliberately does not do

**Allowed** (deterministic, logged, reversible): a periodic routing-table
update — a rule-based refresh of the per-task model/effort table from public
leaderboard data, written to a user-level file with an update log
(`~/.agent/logs/model-radar.jsonl`) so any change can be read back and undone —
and filling a `model` or `effort` slot the caller left empty from that table.
The caller's own value is never touched. This repo only states the boundary; the
table-refresh job and the slot-filling mechanism live in the user's personal
harness layer, not in this source.

**Still not allowed:**

- **No runtime model-switching hooks.** A per-prompt classifier that picks a
  model was evaluated and rejected (config-coupled, opaque, and it moves a
  human-auditable decision into a hook). `/manager-audit` stays on the right
  side of this line: it detects violations after the fact and writes patch
  *proposals* for user approval — it never switches anything at runtime.
  `model-routing-advisor.py` also stays on this side: it is a *deterministic*
  PreToolUse reminder (fixed classification, fixed message, no model logic),
  it never sets `permissionDecision`, and it never touches `model` — the
  dispatcher reads the nudge and still makes the call. The retired
  `top-edit-advisor.py` had the same shape one layer later: a deterministic
  PostToolUse reminder keyed on a measured edit count, never a decision. The boundary is
  narrower than "no automated behavior at decision time"; it is "no automated
  *decision*" — a reminder is inside that line, a classifier or a switch is not.
  The table fill above is the only exception: it applies a fixed, logged table to
  slots the caller left empty, never reads the request, and never overwrites a
  value the caller wrote.
- **No overriding the caller, no automatic premium choice.** A value the caller
  wrote is never overwritten, and options that use far more of the plan's limits
  or are billed separately (Fable, Gemini Argon, Codex fast/priority speed) are
  never picked automatically; the user chooses them explicitly every time.
- **No automatic tier escalation.** Promotion is a caller decision, made
  per-task, visible in the invocation. Filling an empty slot from the table is
  not promotion: the caller had not decided that slot.
- **No dedicated low-tier agents.** The LOW rung is reached with a per-call
  override, not by shipping more agents; the agent roster stays curated.
- **No price constants.** Tiers are relative; absolute prices live outside
  the repo.

## Which model setting wins (observed, Claude Code 2.1.327)

A subagent's model can come from three places: the `model` argument of the
dispatch call, the agent definition's `model:` frontmatter, and the
`CLAUDE_CODE_SUBAGENT_MODEL` environment variable. Measured from subagent
transcripts, the order is **call argument > agent frontmatter > environment
variable**: with the variable set to `sonnet`, an agent whose frontmatter pins
`opus` (`security-reviewer`) ran as opus at `high` effort in both observed
runs, and a dispatch that passed `model: haiku` ran as haiku.
Evidence is the `model` field of each `assistant` line in the subagent
transcript plus its `.meta.json` (`model` when requested, `effort`,
`launchedWithDefaults`), recorded per run by `core/hooks/model-routing-observer.py`
into `~/.agent/logs/subagent-runs.jsonl`. Whether an agent with neither a
frontmatter model nor a call argument really runs on the variable's value is
**not yet confirmed** by those records. This is observed behavior of one
version, not a documented contract — re-check after Claude Code upgrades.

## Currency log

Routing-table updates (the rule-based refresh described under *What this policy
deliberately does not do*) are logged to `~/.agent/logs/model-radar.jsonl`; that
file, not this section, is the record for them. Agent leaderboard data: LMArena,
lmarena-ai/leaderboard-dataset (config agent), licensed CC BY 4.0.

Dated re-verifications of this policy against the live model landscape (the
tier table itself is generation-agnostic, so entries here record *that* the
mapping was checked, not new mappings):

- **2026-07-27** — verified against official vendor docs. Claude: the shipped
  reviewer pins are generation-neutral aliases (`sonnet` / `opus`) which the
  runtime resolves to the current generation (Claude 5 family at check time),
  so the pins self-update and need no edit; the LOW rung's `haiku` alias is
  likewise current. Codex: the adapter profile templates (quick=low-effort
  light tier, deep=high-effort top tier, PR #88) match the current GPT-5.6
  lineup; a newer above-top variant (client-side since 2026-07) is a **watch
  item** for the deep profile — per effort-before-tier-up, no promotion
  without benchmark evidence (backlog MC series,
  `internal/harness-improvement-plan.md` §4.13). Intro/promotional pricing on the current mid tier is noted as a
  cost tailwind but changes no mapping (no price constants in-repo).

- **2026-08-25** — free-lane wiring + launcher set landed (spec:
  `.agent/plans/free-lanes-and-launchers/`). OpenRouter `:free` catalog
  re-verified: DeepSeek/Qwen free variants delisted during 2026; lane pin =
  `nvidia/nemotron-3-super-120b-a12b:free` (live preflight pass), alternate
  `z-ai/glm-5.2:free` (research shortlist #1, but 429 on both live probes)
  (tiers file only — no registry constants). NIM evaluated and deferred
  (ToS), Groq noted as strongest future free candidate. Kiro:
  kiro-cli reinstalled (brew cask 2.19.1) after being found absent — the
  binary absence itself needed no registry change (enabled=policy /
  preflight=machine-reality), but the 2.19.1 roster turned out to have
  dropped all OpenAI models and `claude-opus-5`, which IS registry territory:
  `kiro-openai` disabled (dated reason), its same-vendor fallbacks nulled on
  the codex roles, `kiro-anthropic-top` re-pinned to `claude-sonnet-4.5`
  (`git show 5338353:legacy/lanes-2026-10/kiro/README.md` § Tier ladder has the
  roster-recheck rule).

- **2026-10-08** — lane roster trimmed to three vendors (maintainer decision):
  the grok, kiro and openrouter worker lanes and the `claude-ox` launcher were
  retired (see **Retired lanes** above). The 2026-08-25
  entry records the wiring of lanes that no longer ship.
