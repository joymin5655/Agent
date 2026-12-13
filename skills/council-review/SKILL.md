---
name: council-review
description: Multi-vendor code review council — runs the Claude code-reviewer agent alongside external opinions (gemini as the 2nd opinion, codex as the 3rd and final one) in parallel, then synthesizes with citation verification, source tagging, and disagreement surfacing. NOT a completion gate (that is /verify-completion), NOT a security audit (security findings route to security-reviewer), NOT plan or design documents (that is writing-critique --design in the extras plugin), and NOT free for the gemini/codex lanes — those are CLI calls on a vendor subscription, approved by a usage-policy command while they fit inside it and by the user otherwise.
when_to_use: User wants a code review with independent cross-vendor opinions — "council review", "get a second opinion on this diff", "review with gemini/codex", `/council-review [--staged|--head|<range>]`; 한국어 "교차 리뷰", "다른 AI로 검토", "council 리뷰" — or `council-escalation-gate.py` denied a plain code-reviewer dispatch because the diff is council-scale (core/infra/council-threshold.sh). Applies even when the diff is pasted inline or you could review it yourself — a same-vendor self-review is not a second opinion.
tools: Bash, Read, Grep, Glob, Agent
---

# /council-review

## Goal

One diff, several independent reviewers, one synthesized report. Different
models fail differently — a finding two vendors reach independently outranks a
finding one vendor reaches confidently, and a synthesizer that answers to the
actual code (not to the reviewers) drops what was hallucinated.

## Lanes

| Lane | Vendor | Lens | Dispatch | Participates in verdict |
|---|---|---|---|---|
| `code-reviewer` agent | anthropic | its own agent charter | Agent tool (model pin: sonnet, unchanged) | yes |
| `third-opinion-review` | google (gemini, via antigravity) | architecture & consistency | `core/infra/call-worker.sh` | yes (when lane enabled) |
| `second-opinion-review` | openai (codex) | implementation correctness | `core/infra/call-worker.sh` | yes |

Seating order: the Claude `code-reviewer` is the 1st opinion, the Gemini lane
(`third-opinion-review`) is the **2nd opinion** and is called first, and the Codex lane
(`second-opinion-review`) is the **3rd and final opinion**. The role names are internal
ids and keep their old numbering; only the order users see and the order of the report
changed (2026-12-13: Gemini first for most work, Codex last).

Lane SSOT is `core/infra/backends.json`. A disabled lane (e.g. one whose CLI
or preflight is missing, or one the caller's env lists in `AGENT_WORKER_DISABLE`)
refuses loudly at dispatch; report it as absent —
never substitute another vendor for it (a fallback that shares a seated
vendor would fake the independence signal).

A lane whose vendor quota is exhausted mid-review (e.g. the Google account's
Antigravity quota) surfaces `status: rate-limited` and the council **fails
open** — the review proceeds without that lane, the lane status line says
"rate-limited, retry later", and no upgrade prompt is put to the user.

## Round cap

At most two full councils (and `security-reviewer` re-reviews) per PR/diff. From round 3,
confirm only the fix delta with one `code-reviewer` (plus one external lane when a risk file
changed, under the Step 0.5 council-active flag); leftovers go to the PR body's "Deferred
findings"; only a Critical leftover earns another round. Full rule: `${CLAUDE_PLUGIN_ROOT}/skills/council-review/reference.md`.

## Steps

### 0.5. Mark council-active before dispatching the Claude lane

Before this skill's own `code-reviewer` Agent dispatch (step 3), set the
council-active flag through the gate's own CLI — never write a flag file
directly. The escape hatch now lives OUTSIDE this repo (keyed to the project
root) and its content must be the CURRENT diff's hash, which only the CLI
can produce:

```bash
CEG="${CLAUDE_PLUGIN_ROOT}/core/hooks/council-escalation-gate.py"
python3 "$CEG" --council-flag set
```

This is the escape hatch `council-escalation-gate.py` checks first (TTL
`AGENT_COUNCIL_ACTIVE_TTL_S`, default 300s, bound to this diff's hash) —
without it, the same gate that routed the caller here would also deny the
council's own internal code-reviewer dispatch. Clear it again in step 6 once
the run is done — the flag only needs to cover this one dispatch, and a
still-fresh flag left behind would silently un-gate a later, unrelated diff.

### 1. Assemble the target

Default `--staged` (`git diff --staged`); `--head` reviews `HEAD~1..HEAD`; an
explicit `<range>` is passed through. Abort with a one-liner if the diff is
empty. Build ONE shared core for every external lane; only the diff representation differs:

- the diff, plus 3-5 lines of stated intent (from the commit message / user);
- the **team rules** (reference.md), tagged `[R-xx]` in findings;
- the **impact context**, if any. Run
  `python3 "${CLAUDE_PLUGIN_ROOT}/core/infra/impact-context.py" <same target>`
  and paste its block verbatim; empty output means omit it. It names files that
  depend on the changed code but are not in the diff, plus the tests the change
  reaches. Ask each lane to check whether those outside callers still hold,
  because a reviewer who sees only the diff cannot see a caller it breaks.
  Findings about an outside caller must still quote a line from the diff
  (step 4's filter is unchanged);
- the gemini lane (it has no tools) gets its diff from
  `python3 "${CLAUDE_PLUGIN_ROOT}/core/infra/lane-diff.py" <same target>`: function context
  for code files, size-guarded, 120 KB budget. Keep the `context_mode=` value from its
  stderr for step 5.5. The codex lane keeps the plain diff (it reads the repository itself);
- the output contract — findings only, each with:
  `file:line` · **verbatim quote of the offending line(s)** · severity
  (Blocker/Major/Minor/Note) · category · one-sentence rationale;
- the reply starts with `PARAPHRASE: <two sentences — what this diff changes and why>`,
  then the findings; `NO-FINDINGS` is valid only after the PARAPHRASE line; do not
  restate the diff.

The verbatim-quote field is what makes step 4's hallucination filter possible
— a finding that cannot quote the code it indicts cannot be verified.

Each voting external lane's prompt = its **lens preamble** + the shared core
(decided 2026-08-20: perspective diversity over duplicate generalists — two
lanes reading one diff through different questions surface more than two
copies of the same question):

- **gemini lens** (`third-opinion-review`, the 2nd opinion) — architecture & consistency:
  "is this diff built the way the system is built?" Design and simplification
  opportunities, API/contract coherence, doc–code drift, cross-file
  consistency, naming.
- **codex lens** (`second-opinion-review`, the 3rd and final opinion) — implementation
  correctness: "does this diff do what it intends?" Logic errors, edge cases,
  off-by-one, error handling, concurrency, regressions.

- **spec axis** (every lane, appended to the shared core) — "where does the
  diff contradict the stated intent or the spec?" Report each as a finding with
  category `spec` and quote both the diff line and the intent/spec line it
  contradicts. Correct code that does the wrong thing is invisible to a pure
  bug hunt; skip this axis only when no intent or spec was supplied (say so).

A lens states emphasis, not permission — each preamble must also say "report
any defect you see, in or out of your lens." The Claude `code-reviewer` lane
keeps its own agent charter untouched.

### 2. One cost confirmation

With `AGENT_WORKER_POLICY_CMD` set, do not ask up front: `call-worker.sh` asks that
usage-policy command before each external lane, every time, even with
`AGENT_WORKER_YES=1`. Exit 0 runs the lane; a cap (policy exit 75) skips it as
`unavailable: capped` (exit 127, lane absent) and YES does not reopen it. Only the lanes
that came back exit 3 (the policy said no, or it failed closed) go to the user, ONCE,
together. Without a policy command nobody has approved the spend: ask the user ONCE, as
their own money decision, for the external lanes about to run (2: gemini and codex).
Only on approval set `AGENT_WORKER_YES=1` — per-invocation, never exported into the
session (the env-only gate contract in call-worker.sh: the session that owns the user
relationship asks first).

**Approval declined**: skip every external lane that needed it and report it absent; with
no external lane run, the report opens with the single-vendor line (step 5). Detail in
reference.md.

### 3. Dispatch all lanes in parallel

External lanes in the background (each capture path lands on stdout):

```bash
# council-lanes:begin
# Resolve the dispatcher from the plugin cache (plugin install) or the
# checkout (repo install) — never bare cwd-relative.
CW="${CLAUDE_PLUGIN_ROOT}/core/infra/call-worker.sh"
[[ -f "$CW" ]] || echo "council-review: call-worker.sh not found at $CW — harness root unresolved; external lanes are absent this run" >&2

# Bind every capture to this diff: sha256 over the staged blobs of risk-path files
# (empty when none). Pass it per call so the reviews.jsonl index row carries it.
# Only for --staged. For --head / <range> leave DK empty: the key describes the
# staged index, so a key for another diff would bind evidence to the wrong content.
DK=""
DIFF_SEL="${DIFF_SEL:---staged}"   # the selector this run reviews: --staged (default), --head or <range>
if [[ "$DIFF_SEL" == "--staged" ]]; then
  DK="$(python3 "${CLAUDE_PLUGIN_ROOT}/core/infra/review-evidence.py" key --staged)" \
    || { echo "council-review: diff key failed — dispatch without one" >&2; DK=""; }
fi

# The authors' companies (call-worker skips their lanes). If author-vendor fails they are
# unknown, so no external lane is called: no external review this run.
NO_EXTERNAL=0
if AV="$(python3 "${CLAUDE_PLUGIN_ROOT}/core/infra/review-evidence.py" author-vendor)" && [[ -n "$AV" ]]; then
  export AGENT_AUTHOR_VENDOR="$AV"
else
  echo "council-review: author-vendor failed — authors unknown, no external lane called (no external review)" >&2
  NO_EXTERNAL=1
fi

# per-lane prompts from step 1: lens preamble + shared core.
# lane <name> <role> <prompt> <attempt> [YES] — one call, its own capture files per attempt.
lane() {
  if [[ "${5:-}" == "yes" ]]; then
    AGENT_WORKER_YES=1 AGENT_REVIEW_DIFF_KEY="$DK" bash "$CW" "$2" < "$3" \
      > "$CAP_DIR/$1.$4.path" 2> "$CAP_DIR/$1.$4.err"
  else
    AGENT_REVIEW_DIFF_KEY="$DK" bash "$CW" "$2" < "$3" \
      > "$CAP_DIR/$1.$4.path" 2> "$CAP_DIR/$1.$4.err"
  fi
}
rc_gemini=skip; rc_codex=skip
if [[ "$NO_EXTERNAL" == 1 ]]; then
  :  # both lanes stay "skip"; step 5 reports a single-vendor review
elif [[ -n "${AGENT_WORKER_POLICY_CMD:-}" ]]; then
  # The policy decides each lane. No YES on the first call.
  lane gemini third-opinion-review  "$PROMPT_GEMINI" 1 & pid_gemini=$!
  lane codex  second-opinion-review "$PROMPT_CODEX"  1 & pid_codex=$!
  rc_gemini=0; wait "$pid_gemini" || rc_gemini=$?
  rc_codex=0;  wait "$pid_codex"  || rc_codex=$?
  # Only lanes that came back exit 3 go to the person, ONCE, for those lanes together
  # (step 2). Set APPROVED_GEMINI / APPROVED_CODEX to 1 for each lane they approve.
  # YES re-runs only the policy's exit 3; a cap (exit 127, capped) stays closed.
  if [[ "$rc_gemini" == 3 && "${APPROVED_GEMINI:-0}" == 1 ]]; then
    rc_gemini=0; lane gemini third-opinion-review "$PROMPT_GEMINI" 2 yes || rc_gemini=$?
  fi
  if [[ "$rc_codex" == 3 && "${APPROVED_CODEX:-0}" == 1 ]]; then
    rc_codex=0; lane codex second-opinion-review "$PROMPT_CODEX" 2 yes || rc_codex=$?
  fi
else
  # No policy: only the lanes the person approved in step 2, each exactly once.
  [[ "${APPROVED_GEMINI:-0}" == 1 ]] && { lane gemini third-opinion-review  "$PROMPT_GEMINI" 1 yes & pid_gemini=$!; }
  [[ "${APPROVED_CODEX:-0}"  == 1 ]] && { lane codex  second-opinion-review "$PROMPT_CODEX"  1 yes & pid_codex=$!; }
  [[ -n "${pid_gemini:-}" ]] && { rc_gemini=0; wait "$pid_gemini" || rc_gemini=$?; }
  [[ -n "${pid_codex:-}"  ]] && { rc_codex=0;  wait "$pid_codex"  || rc_codex=$?; }
fi
# Each lane's capture path is the last non-empty "$CAP_DIR/<lane>.<attempt>.path".
# council-lanes:end
```

Where captures live and what the `[[ -f "$CW" ]]` line means: `${CLAUDE_PLUGIN_ROOT}/skills/council-review/reference.md`.

Simultaneously dispatch the `code-reviewer` agent (Agent tool) on the same
diff — its frontmatter model pin stands; do not override. The block above keeps each
lane's exit code in `rc_gemini` / `rc_codex` (`skip` = not called); the degradation
table (reference.md) keys off them. Each lane's `timeout_s` in backends.json is the hard cap.

### 4. Synthesize — in this order

1. **Mechanical truth first**: read each capture file's frontmatter; only
   `status: complete` lanes are seated. Anything else → the lane status table
   (step 5), with `unavailable_reason`/`fallback_reason` quoted.
2. **Paraphrase check** (external lanes only; the Claude lane has no output contract): compare
   each lane's PARAPHRASE, read from its own answer and never from the echoed prompt
   (reference.md, "Where captures live"), with the stated intent. A mismatch is a
   `spec`-category finding (the reader misread the change or the intent is unclear), never
   dismissed as a lane error. `NO-FINDINGS` with no PARAPHRASE → lane status "no evidence of
   reading" (kept, not a clean pass).
3. **Dedup** across lanes: same file + overlapping lines + same essential
   issue = one finding, all sources credited.
4. **Citation check** — the hallucination filter: `Read` the actual file at
   each finding's `file:line` and compare against the finding's verbatim
   quote. No match after dedup → DROP the finding, and count drops per lane
   (reported — a lane's drop rate is signal about that lane).
5. **Severity re-rating**: re-rate every surviving finding against repo
   context yourself; external self-ratings are input, not verdict. Filter
   before bucketing (each drop is **Dismissed** with its reason, never silent):
   - A lane whose findings are all trivia or taste → say the change is
     largely fine; don't fill Act on to look useful.
   - "What if X is null / empty / huge?" counts only if a real caller can pass
     it — trace the call sites; reason = the call site that rules it out.
   - "I'd have done it differently" with no defect → Dismissed (a genuine
     trade-off → Consider).
   - A finding that ignores a repo convention → check the convention; reason =
     where it is used.
   - A security or correctness claim from one lane is verified against the
     code, never waved off on judgment; unverifiable → Consider. Security
     claims stay security-reviewer's.
6. **Source tagging**: `[claude]` `[gemini]` `[codex]`. Findings reached
   independently by ≥2 seated vendors are marked **high-signal** and listed
   first. Within any group, list `[gemini]` findings before `[codex]` ones (Gemini is the
   2nd opinion, Codex the 3rd and final). Lenses don't weaken this rule — a defect two lanes reached through
   *different* questions is, if anything, stronger agreement than two copies of
   the same question would give.
7. **Disagreements**: where seated lanes conflict, show both positions and
   adjudicate with a stated reason — against the code, not against authority.
8. **Action bucket**: give every surviving finding exactly one bucket, separate
   from severity (severity = how risky it is; bucket = what the reader does):
   - **Act on** — fix before merge; verified against the code.
   - **Consider** — real trade-off or judgment call; owner decides.
   - **Noted** — true but out of this change's scope; carry to backlog.
   - **Dismissed** — a lane raised it, you checked, it does not hold.
   Each entry carries a one-line reason and its source lanes. Dismissed items
   stay visible (never silently dropped) so the reader can overrule you.
9. **Agreement map**: one short table or list of where the seated lanes agreed,
   where they diverged, and where only one lane spoke (a lone voice is not
   wrong, but it is unconfirmed). It summarizes the pattern across lanes; the
   per-finding detail stays in Findings.
10. **Dispositions and ledger**: record a disposition for every finding and update the
   round ledger — rules in reference.md § Dispositions and ledger; read it before writing
   the report.

Security-shaped findings (auth, injection, secrets, crypto) are LISTED but
not adjudicated here — route them to `security-reviewer` (the
no-double-reporting contract in agents/code-reviewer.md applies to the
council too). Dispatch that security lens at `effort: high` (advisory;
`docs/model-routing.md` → The effort axis).

### 5. Report

The report header is produced mechanically, never composed by hand. Pass the capture
path of every lane that ran (each `call-worker.sh` stdout line):

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/core/infra/review-evidence.py" summary <capture paths>
```

Paste its output verbatim at the top of the report. When no external-vendor lane
returned `complete`, its first line is `single-vendor review — not a council (no
external lane returned)` — keep it; the Claude lane always runs but must not borrow
the council's authority. Absent lanes (no capture) are appended by hand as
`<lane> ✗ absent (<reason>)`.

```
## Council review — <target>
<review-evidence.py summary output: [single-vendor warning,] Lane status: ...>
<4-row table: reference.md>
Citation drops: gemini 0, codex 1

### Agreement map             ...  agreed / diverged / single-lane
### High-signal (≥2 vendors)  ...
### Findings                  ...  grouped Act on / Consider / Noted / Dismissed;
                                  each: severity · [sources] · file:line · reason
### Disagreements             ...
```

The commit gate (`core/git-hooks/pre-commit`) blocks risk-area commits that have no
external `complete` review bound to the staged content; the user-only escape
`AGENT_REVIEW_OVERRIDE` is never set by an agent. Risk-area classes, the merge exemption
and the gate's stated limits: `${CLAUDE_PLUGIN_ROOT}/skills/council-review/reference.md`.

### 5.5. Record the outcome

After synthesis, append ONE line to `~/.agent/logs/review-outcomes.jsonl` (`$AGENT_LOGS_DIR`
moves the directory; best-effort, a failed append never changes the report). Labels and
counts only — no finding text, no code, no paths:

```bash
OUT_DIR="${AGENT_LOGS_DIR:-$HOME/.agent/logs}"
( umask 077
  mkdir -p "$OUT_DIR" &&
  jq -cn --arg ts "$(date -u +%FT%TZ)" --arg dk "$DK" --arg av "${AGENT_AUTHOR_VENDOR:-}" --argjson lanes "$LANES" \
    '{ts:$ts, diff_key:($dk|if .=="" then null else . end), author_vendor:($av|if .=="" then null else . end), lanes:$lanes}' \
    >> "$OUT_DIR/review-outcomes.jsonl" ) 2>/dev/null || true
```

`author_vendor` is the comma list `author-vendor` printed (e.g. `anthropic,openai`), kept
as is.

`$LANES` = one entry per lane, the Claude lane included, e.g. `{"lane":"third-opinion-review",
"vendor":"google","status":"complete","raised":4,"accepted":2,"rejected":2,"escalated":1,
"acted":1,"context_mode":"w"}`: `raised` = findings the lane returned, `accepted` = kept
(Act on / Consider / Noted), `rejected` = dropped by the citation check or Dismissed,
`escalated` = findings given the `escalate` disposition (only Dismissed ones, so a subset
of `rejected`), `acted` = findings bucketed Act on or Consider, whatever their disposition,
`context_mode` = the lane-diff value for the gemini lane (null for other lanes). An absent
lane keeps its status, with zeros.

### 6. Clear the council-active flag

The flag set in step 0.5 must not outlive this run — a still-fresh flag left
behind would silently un-gate any LATER, unrelated council-scale diff for the
rest of its TTL. Clear it once the report above is produced, whether the run
succeeded or degraded:

```bash
CEG="${CLAUDE_PLUGIN_ROOT}/core/hooks/council-escalation-gate.py"
python3 "$CEG" --council-flag clear
```

## Degradation

Exit codes and statuses → lane absent (fail-open); the table is in reference.md § Degradation.
External failures never abort the review — the Claude lane carries it.

## Credits

The action buckets and agreement map adapt the synthesis step of the
`interrogate` skill in cursor/plugins (pstack, MIT); the spec axis adapts
`engineering/code-review` in mattpocock/skills (MIT). Rewritten in this repo's
own words.
