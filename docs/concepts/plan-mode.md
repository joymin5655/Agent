# Concept — Plan Mode + Tier Classification

Some tasks are trivial (typo fix, single-line rename). Others are large (multi-file refactor, new feature, architecture decision). The framework treats them differently.

---

## The 4 tiers

```
trivial          ← typo, 1-line, simple lookup
   ↓ getting heavier
interactive      ← default — ask clarifying questions, suggest approach
   ↓
autonomous       ← user says "just do it" / `/wrap` / `/supervise`
   ↓
conversational   ← multi-turn exploration, brainstorming, "what if..."
```

The tier determines:
- Whether to enter plan-mode before code
- Whether to ask clarifying questions
- Whether to write a plan file
- Whether to commit per-step or in a single PR

---

## How tier classification works

There is no dedicated classifier hook today — `UserPromptSubmit` only runs
`agent-session-heartbeat.sh` (see `hooks/hooks.json`). The AI applies the
heuristics itself when reading the prompt:
1. Reads the user prompt
2. Looks up `hook-config.yml: plan_tier.autonomous_triggers` and the heuristics below
3. Picks a tier and adjusts its own plan-mode / clarifying-question behavior accordingly

Example heuristics:
- "fix this typo" → trivial
- "what does X do?" → trivial (read-only Q&A)
- "add feature X" / "refactor Y" → interactive (default)
- "/wrap" / "/supervise <plan>" / "just do it" → autonomous
- "let's think about..." / "brainstorm..." → conversational

---

## Plan-first discipline (interactive + autonomous tiers)

For interactive and autonomous tiers touching 3+ files:

1. AI reads relevant code (Phase 1 — Understanding)
2. AI proposes a plan (Phase 2 — Design)
3. AI asks the user to approve or refine the plan (Phase 3 — Review)
4. AI writes the plan to `/tmp/agent-plan-<slug>.md` (Phase 4 — Final Plan)
5. AI starts implementation only after user approval (Phase 5 — exit plan-mode)
   - Implemented as one file per session: `core/hooks/plan-gate.py` writes
     `/tmp/agent-plan-approved.d/<session_id>` on approval, and the readers (`spec-gate.py`,
     `plan-scope-allow.py`) look only for the `session_id` of the event they judge
     (`core/hooks/plan_approval.py`).
     - One window = one `session_id`. A subagent's tool events carry the `session_id` of the
       window that started it (plus their own `agent_id`), so an approval covers the agents that
       window dispatches and nobody else.
     - The id changes on `/clear` and wherever else the runtime starts a new session. The
       approval does not follow: `spec-gate.py` asks (or, in `dryrun`, advises) and the native
       permission prompt comes back until a plan is approved again. On Claude Code nothing is
       denied. `--resume` keeps the id, so it keeps the approval.
     - An event without a filename-safe `session_id` is never approved.
     - /tmp hardening: the folder must be a real directory owned by the hook's user and not
       group/world-writable (created `0700`), the record a regular, own, single-link file; a
       planted symlink, FIFO or hard link is not approval.
     - Retention: `session-init.py` removes records idle for over 7 days when any window starts and
       leaves the rest. An edit refreshes its session's record at most once a day. The macOS `/tmp`
       cleaner drops a record after about 3 idle days (see the marker retention below); the window is
       then asked again.
     - Only Claude Code wires `plan-gate.py`, so a Codex or Antigravity session has no way to
       record an approval; with `AGENT_SPEC_GATE_MODE=block` there, the gate never opens (the
       Codex adapter turns each `ask` into a deny).
     - Check from a shell (read-only; exit 0 = approved):
       `python3 core/hooks/plan_approval.py "$CLAUDE_CODE_SESSION_ID"`
   - Source-first (W-8): a plan that cites memory but has no `file:line` / fenced
     command-output evidence gets no approval (this session's own record is removed) and a
     re-verify notice. A per-session marker `<flag>.withheld.d/<session_id>` keeps that
     session's plan-class `Agent`/`Task` dispatches from re-opening the gate until a passing `ExitPlanMode`, which
     removes only its own marker; consecutive withheld sessions no longer overwrite each other.
     Session ids must be filename-safe (`[A-Za-z0-9][A-Za-z0-9._-]*`, max 128, no `..`).
     - /tmp hardening: markers are opened `O_NOFOLLOW`; the marker dir must be a real directory
       owned by the hook's user and not group/world-writable (created `0700`), and markers and
       the legacy slot must be regular files owned by that user (writes also need a single
       hard link and truncate only after validation). Otherwise the hook emits a
       notice and falls back to the legacy single slot `<flag>.withheld`.
     - No silent fail-open: every write is read back. If neither the per-session marker nor
       the legacy slot can be recorded the notice says "Withheld marker not recorded"; an
       event without `session_id` says so too.
     - Legacy slot: still read with the same meaning. Migration only copies it into the
       per-session dir (older plugin scopes still read it) and never deletes it; the owning
       session's passing `ExitPlanMode` removes it through an atomic rename-claim.
     - Retention: a marker idle for 7 days is pruned on the next withhold (7d so a weekend or
       overnight pause does not re-open the Agent path). Every plan-gate event for the session
       (withhold, `Agent`/`Task`, `ExitPlanMode`) refreshes its mtime; prune re-stats before
       unlinking, skips symlinks and non-owned entries, and reports the count in the notice.
       `session-close` does not clear markers. On macOS the system `/tmp` cleaner
       (`daily_clean_tmps_days="3"`, daily) removes files untouched for over 3 days, so the
       effective retention there is about 3 days, not 7.
   - W-8 limits: Claude-only (needs `ExitPlanMode` + `additionalContext`); regex heuristic that
     misses paraphrases ("my notes", "earlier session"); `spec-gate.py` only asks
     when its mode is `block` (default `dryrun`); plan-class detection still substring-matches
     "plan" in Agent descriptions (e.g. "explanation").

Claude Code has native plan-mode with `ExitPlanMode` tool. Codex and Gemini may not — the adapter degrades gracefully by setting `tier=interactive` and asking the user to confirm before any destructive action.

---

## Autonomous tier — when to use

The autonomous tier skips plan-mode and clarifying questions. Use it when:

- You've already discussed the approach with the AI in this session
- The task is well-scoped (clear input / clear output)
- Risk-area safeguards are still active (autonomy doesn't bypass `deny` decisions)

The framework's `/wrap` and `/supervise` skills are autonomous-tier helpers — they bundle commit + push + PR creation OR multi-phase plan execution into one invocation.

Critical: autonomous tier still respects all 5 risk-area layers. If your task touches secrets/migrations/deploys, the hooks still ask/deny. Autonomy means "skip questions about HOW" — not "skip safety".

---

## Trivial tier — when to use

For tier=trivial, the AI:
- Skips plan-mode
- Skips clarifying questions
- Just does it

Examples:
- "Rename `foo` to `bar` everywhere"
- "Fix the typo in line 42"
- "What's the difference between X and Y?"

If you find yourself classified as trivial but the change is risky, ask the user to confirm before edit.

---

## Conversational tier — when to use

Exploration mode. The AI explores without committing. No code changes unless the user says "OK, do it".

The framework has dedicated skills for this:
- `/grill-me` — interview the user
- `/brainstorm` — explore the design space
- `/office-hours` — pre-build product thinking

---

## See also

- [`../../core/hooks/plan-gate.py`](../../core/hooks/plan-gate.py)
- [`../../core/hooks/plan_approval.py`](../../core/hooks/plan_approval.py)
- [`../../rules/policy/plan-first-clarifying.md`](../../rules/policy/plan-first-clarifying.md)
- [`../../skills/wrap/SKILL.md`](../../skills/wrap/SKILL.md)
- [`../../skills/supervise/SKILL.md`](../../skills/supervise/SKILL.md)
