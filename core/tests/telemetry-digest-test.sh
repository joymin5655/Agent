#!/usr/bin/env bash
# telemetry-digest-test.sh — verify core/infra/telemetry-digest.sh (P1-5, revised spec).
#
# Feeds a synthetic supervisor.jsonl fixture (never the real .agent/logs/supervisor.jsonl)
# to the digest script via a positional path arg and asserts the rendered report.
#
# Fixture covers every action type + one malformed line + one record outside the
# default 30-day window:
#   code-reviewer:    1 match (keyword "review this diff") + 1 ask-intent + 1 dispatched
#                     (ask=1 < 3, must NOT trigger NO-ACCEPT)
#   never-dispatched: 1 match (keyword "foo bar") + 3 ask-intent + 0 dispatched
#                     (ask=3 >= 3, dispatched=0 -> NO-ACCEPT candidate)
#   phantom-agent:    1 match (keyword "foo bar") + 1 ghost -> GHOST candidate
#   keyword-magnet:   8 match, all keyword "generic term" -> 8/11 (~73%) of all matches
#                     -> OVER-GENERAL candidate (total matches 11 >= min-sample 3)
#   old-specialist:   1 ask-intent dated 40 days ago (default window is 30 days)
#                     -> must be excluded entirely from all counts/candidates
#   + 1 line of garbage (not valid JSON) -> counted as skipped, never fatal
#
# Covers: (a) action-count table accuracy, (b) specialist funnel conversion notation,
# (c) NO-ACCEPT rule candidate, (d) GHOST rule candidate, (e) malformed-line skip count
# reported, (f) window filter excludes the old record, (g) missing log file -> exit 0 +
# inactive message, (h) --json output is valid, parseable JSON.
#
# Usage: bash core/tests/telemetry-digest-test.sh
# Exit 0: all pass. Exit 1: one or more failures.
set -u

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SCRIPT="$REPO_ROOT/core/infra/telemetry-digest.sh"
# Every variable telemetry-digest.sh reads from the environment is dropped first: an inherited
# sink seam without its marker prints a WARN line that mixes into every `2>&1` JSON capture, and
# an inherited project/registry/log path changes what the digest counts. Cases that need one
# pass it as an argument or set it inline (the ag9 section does).
unset AGENT_GATE_SINK_DIR AGENT_GATE_SINK_TEST_RUN AGENT_GATE_PROJECTS AGENT_TIER_ALIASES \
  AGENT_REGISTRY_PATH AGENT_GATE_REGISTRY AGENT_GATE_LOGS_DIR AGENT_LOGS_DIR AGENT_TELEMETRY_LOG \
  AGENT_SUPERVISOR_MODE AGENT_MODEL_ROUTING_SINK AGENT_SESSION_TIER_SINK AGENT_WORKERS_ROOT \
  AGENT_REPRODUCE_TEST

PASS=0
FAIL=0

check() {
  local name="$1" cond="$2"
  if [[ "$cond" -eq 0 ]]; then
    echo "  ok   [$name]"
    PASS=$((PASS + 1))
  else
    echo "  FAIL [$name]"
    FAIL=$((FAIL + 1))
  fi
}

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

# Timestamps generated via python3 (never bash `date`, to stay portable across
# BSD date on macOS and GNU date on Linux — this repo runs on both).
NOW_TS="$(python3 -c 'import datetime; print(datetime.datetime.now(datetime.timezone.utc).isoformat())')"
OLD_TS="$(python3 -c 'import datetime; print((datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=40)).isoformat())')"

SAMPLE="$TMP_DIR/sample.jsonl"
{
  printf '{"ts":"%s","event":"UserPromptSubmit","session_id":"s1","action":"match","specialist":"code-reviewer","keyword":"review this diff"}\n' "$NOW_TS"
  printf '{"ts":"%s","event":"PreToolUse","session_id":"s1","action":"ask-intent","specialist":"code-reviewer"}\n' "$NOW_TS"
  printf '{"ts":"%s","event":"PostToolUse","session_id":"s1","action":"dispatched","specialist":"code-reviewer"}\n' "$NOW_TS"

  printf '{"ts":"%s","event":"UserPromptSubmit","session_id":"s2","action":"match","specialist":"never-dispatched","keyword":"foo bar"}\n' "$NOW_TS"
  printf '{"ts":"%s","event":"PreToolUse","session_id":"s2","action":"ask-intent","specialist":"never-dispatched"}\n' "$NOW_TS"
  printf '{"ts":"%s","event":"PreToolUse","session_id":"s3","action":"ask-intent","specialist":"never-dispatched"}\n' "$NOW_TS"
  printf '{"ts":"%s","event":"PreToolUse","session_id":"s4","action":"ask-intent","specialist":"never-dispatched"}\n' "$NOW_TS"

  printf '{"ts":"%s","event":"UserPromptSubmit","session_id":"s5","action":"match","specialist":"phantom-agent","keyword":"foo bar"}\n' "$NOW_TS"
  printf '{"ts":"%s","event":"UserPromptSubmit","session_id":"s5","action":"ghost","specialist":"phantom-agent","keyword":"foo bar"}\n' "$NOW_TS"

  for i in 1 2 3 4 5 6 7 8; do
    printf '{"ts":"%s","event":"UserPromptSubmit","session_id":"s6-%s","action":"match","specialist":"keyword-magnet","keyword":"generic term"}\n' "$NOW_TS" "$i"
  done

  printf '{"ts":"%s","event":"PreToolUse","session_id":"s7","action":"ask-intent","specialist":"old-specialist"}\n' "$OLD_TS"

  # Legacy v0.1 stub-format record: valid JSON object, but no action/specialist
  # fields at all (the real pre-P1-4 log is full of these). Must land in the
  # "unknown" bucket — never skipped, never a rule candidate.
  printf '{"ts":"%s","event":"PreToolUse","tool_name":"Edit","intent":"","session_id":"legacy1"}\n' "$NOW_TS"

  echo '{ this is not valid json ]'
} > "$SAMPLE"

echo "=== (a) action-count table accuracy ==="
OUT_A="$(bash "$SCRIPT" "$SAMPLE" 2>&1)"
RC_A=$?
[[ $RC_A -eq 0 ]]
check "exit-0-sample" $?
[[ "$OUT_A" == *"match: 11"* ]]
check "action-count-match" $?
[[ "$OUT_A" == *"ask-intent: 4"* ]]
check "action-count-ask-intent" $?
[[ "$OUT_A" == *"dispatched: 1"* ]]
check "action-count-dispatched" $?
[[ "$OUT_A" == *"ghost: 1"* ]]
check "action-count-ghost" $?

echo
echo "=== (b) specialist funnel notation (match -> ask -> dispatched) ==="
[[ "$OUT_A" == *"code-reviewer"* && "$OUT_A" == *"match=1"* && "$OUT_A" == *"ask=1"* && "$OUT_A" == *"dispatched=1"* ]]
check "funnel-code-reviewer" $?
[[ "$OUT_A" == *"never-dispatched"* && "$OUT_A" == *"ask=3"* ]]
check "funnel-never-dispatched" $?

echo
echo "=== (c) NO-ACCEPT rule candidate (asked>=3, dispatched=0) ==="
[[ "$OUT_A" == *"NO-ACCEPT"* && "$OUT_A" == *"never-dispatched"* ]]
check "rule-candidate-no-accept" $?
if [[ "$OUT_A" == *"NO-ACCEPT"*"code-reviewer"* ]]; then
  check "code-reviewer-not-flagged-no-accept" 1
else
  check "code-reviewer-not-flagged-no-accept" 0
fi

echo
echo "=== (d) GHOST rule candidate ==="
[[ "$OUT_A" == *"GHOST"* && "$OUT_A" == *"phantom-agent"* ]]
check "rule-candidate-ghost" $?

echo
echo "=== also: OVER-GENERAL keyword concentration candidate (8/11 ~73% > 70%) ==="
[[ "$OUT_A" == *"OVER-GENERAL"* && "$OUT_A" == *"generic term"* ]]
check "rule-candidate-over-general" $?

echo
echo "=== (f) window filter excludes the 40-day-old record ==="
if [[ "$OUT_A" == *"old-specialist"* ]]; then
  check "old-record-excluded-from-funnel" 1
else
  check "old-record-excluded-from-funnel" 0
fi
echo
echo "=== legacy v0.1 record (object without action field) -> unknown bucket, no candidate ==="
[[ "$OUT_A" == *"unknown: 1"* ]]
check "legacy-record-lands-in-unknown-bucket" $?
# Still exactly 1 skipped line (the garbage one) — the legacy record is valid JSON.
[[ "$OUT_A" == *"skipped malformed: 1"* ]]
check "legacy-record-not-counted-as-skipped" $?
# And it must not surface: neither by its name nor as an all-zero funnel row.
if [[ "$OUT_A" == *"legacy1"* || "$OUT_A" == *": match=0 ask=0 dispatched=0"* ]]; then
  check "legacy-record-no-rule-candidate" 1
else
  check "legacy-record-no-rule-candidate" 0
fi

echo
echo "=== (g) missing log file -> exit 0, inactive message ==="
OUT_G="$(bash "$SCRIPT" "$TMP_DIR/no-such-file.jsonl" 2>&1)"
RC_G=$?
[[ $RC_G -eq 0 ]]
check "exit-0-missing-log" $?
[[ "$OUT_G" == *"미가동"* || "$OUT_G" == *"inactive"* || "$OUT_G" == *"--doctor"* ]]
check "missing-log-inactive-message" $?

echo
echo "=== (h) --json output is valid, parseable JSON ==="
OUT_H="$(bash "$SCRIPT" "$SAMPLE" --json 2>&1)"
RC_H=$?
[[ $RC_H -eq 0 ]]
check "exit-0-json-mode" $?
printf '%s' "$OUT_H" | python3 -c "import json,sys; json.loads(sys.stdin.read())" >/dev/null 2>&1
check "json-output-parses" $?

echo
echo "=== (i) --gates mode: DEAD / FATIGUE / STALE / UNINSTRUMENTED classification ==="
# A tiny synthetic registry + logs dir. Four gates, one of each class:
#   fresh-hot   -> security-violations.jsonl, 3 in-window firings, fatigue=2  -> FATIGUE
#   fresh-cold  -> security-violations.jsonl, 0 firings                       -> DEAD
#   old-ok      -> security-violations.jsonl, 1 firing, reviewed 200d ago     -> STALE
#   no-log      -> sink '-'                                                    -> UNINSTRUMENTED
GATE_DIR="$TMP_DIR/gates"
mkdir -p "$GATE_DIR/logs"
OLD_REVIEW="$(python3 -c 'import datetime; print((datetime.date.today() - datetime.timedelta(days=200)).isoformat())')"
NEW_REVIEW="$(python3 -c 'import datetime; print(datetime.date.today().isoformat())')"
cat > "$GATE_DIR/registry.md" <<EOF
# fixture registry
<!-- gate-registry:begin -->
GATE fresh-hot | h.sh | ask | security-violations.jsonl | fresh-hot | $NEW_REVIEW | assumes a hot failure mode.
GATE fresh-cold | h.sh | deny | security-violations.jsonl | fresh-cold | $NEW_REVIEW | assumes an extinct failure mode.
GATE old-ok | h.sh | ask | security-violations.jsonl | old-ok | $OLD_REVIEW | assumes a rare but real failure mode.
GATE no-log | h.py | deny | - | * | $NEW_REVIEW | emits a decision but writes no log.
<!-- gate-registry:end -->
EOF
# firing log: 3 fresh-hot (in-window), 1 old-ok, 1 reproduce_test fresh-hot (must be IGNORED)
{
  printf '{"ts":"%s","guard":"fresh-hot","reproduce_test":false}\n' "$NOW_TS"
  printf '{"ts":"%s","guard":"fresh-hot","reproduce_test":false}\n' "$NOW_TS"
  printf '{"ts":"%s","guard":"fresh-hot","reproduce_test":false}\n' "$NOW_TS"
  printf '{"ts":"%s","guard":"fresh-hot","reproduce_test":true}\n'  "$NOW_TS"
  printf '{"ts":"%s","guard":"old-ok","reproduce_test":false}\n'    "$NOW_TS"
} > "$GATE_DIR/logs/security-violations.jsonl"

OUT_I="$(bash "$SCRIPT" --gates --registry "$GATE_DIR/registry.md" --logs-dir "$GATE_DIR/logs" --fatigue 2 --stale-days 90 --json 2>&1)"
RC_I=$?
[[ $RC_I -eq 0 ]]; check "gates-exit-0" $?
printf '%s' "$OUT_I" | python3 -c "import json,sys; json.loads(sys.stdin.read())" >/dev/null 2>&1
check "gates-json-parses" $?
# fresh-hot fired == 3 (reproduce_test line excluded)
printf '%s' "$OUT_I" | python3 -c "import json,sys; d=json.load(sys.stdin); r={x['id']:x for x in d['reports']}; sys.exit(0 if r['fresh-hot']['fired']==3 else 1)"
check "gates-reproduce-test-excluded" $?
# ...but not silently: the excluded record is TALLIED as suppressed=1, so a
# lingering AGENT_REPRODUCE_TEST=1 in a real session is visible, not blinding.
printf '%s' "$OUT_I" | python3 -c "import json,sys; d=json.load(sys.stdin); r={x['id']:x for x in d['reports']}; sys.exit(0 if r['fresh-hot']['suppressed']==1 and r['fresh-cold']['suppressed']==0 else 1)"
check "gates-suppressed-tallied" $?
printf '%s' "$OUT_I" | python3 -c "import json,sys; d=json.load(sys.stdin); r={x['id']:x for x in d['reports']}; sys.exit(0 if 'FATIGUE' in r['fresh-hot']['flags'] else 1)"
check "gates-fatigue-flagged" $?
printf '%s' "$OUT_I" | python3 -c "import json,sys; d=json.load(sys.stdin); r={x['id']:x for x in d['reports']}; sys.exit(0 if 'DEAD' in r['fresh-cold']['flags'] else 1)"
check "gates-dead-flagged" $?
printf '%s' "$OUT_I" | python3 -c "import json,sys; d=json.load(sys.stdin); r={x['id']:x for x in d['reports']}; sys.exit(0 if 'STALE' in r['old-ok']['flags'] else 1)"
check "gates-stale-flagged" $?
printf '%s' "$OUT_I" | python3 -c "import json,sys; d=json.load(sys.stdin); r={x['id']:x for x in d['reports']}; sys.exit(0 if r['no-log']['flags']==['UNINSTRUMENTED'] else 1)"
check "gates-uninstrumented-flagged" $?
# old-ok is STALE but NOT dead (it fired once) — STALE and DEAD are independent axes
printf '%s' "$OUT_I" | python3 -c "import json,sys; d=json.load(sys.stdin); r={x['id']:x for x in d['reports']}; sys.exit(0 if 'DEAD' not in r['old-ok']['flags'] else 1)"
check "gates-stale-not-dead" $?

echo
echo "=== (j) --gates human mode: summary line + missing registry fail-safe ==="
OUT_J="$(bash "$SCRIPT" --gates --registry "$GATE_DIR/registry.md" --logs-dir "$GATE_DIR/logs" --fatigue 2 2>&1)"
[[ "$OUT_J" == *"gate-digest: 4 gate(s)"* ]]; check "gates-human-summary" $?
# missing registry -> still exit 0, 0 gates, no crash (observer contract)
OUT_J2="$(bash "$SCRIPT" --gates --registry "$GATE_DIR/nonexistent.md" --logs-dir "$GATE_DIR/logs" 2>&1)"
RC_J2=$?
[[ $RC_J2 -eq 0 ]]; check "gates-missing-registry-exit-0" $?
[[ "$OUT_J2" == *"gate-digest: 0 gate(s)"* || "$OUT_J2" == *"registry error"* ]]; check "gates-missing-registry-reported" $?
# the SHIPPED registry parses to a non-zero gate count (real-file smoke)
OUT_J3="$(bash "$SCRIPT" --gates 2>&1)"
[[ "$OUT_J3" == *"gate-digest: "* ]] && ! [[ "$OUT_J3" == *"gate-digest: 0 gate(s)"* ]]
check "shipped-registry-parses-nonzero" $?

echo
echo "=== (k) --gates: a traversal sink is confined to logs-dir (never reads outside) ==="
# A registry line whose sink escapes logs_dir with ../ must not read that file.
# Plant a would-be-counted record OUTSIDE logs_dir; the gate must report fired=n/a
# (DEAD, sink treated as absent), not the outside count.
TRAV_DIR="$TMP_DIR/trav"
mkdir -p "$TRAV_DIR/logs"
printf '{"ts":"%s","guard":"escapee","reproduce_test":false}\n' "$NOW_TS" > "$TRAV_DIR/outside.jsonl"
cat > "$TRAV_DIR/registry.md" <<EOF
<!-- gate-registry:begin -->
GATE escapee | h.sh | deny | ../outside.jsonl | escapee | $NEW_REVIEW | traversal sink.
<!-- gate-registry:end -->
EOF
OUT_K="$(bash "$SCRIPT" --gates --registry "$TRAV_DIR/registry.md" --logs-dir "$TRAV_DIR/logs" --json 2>&1)"
printf '%s' "$OUT_K" | python3 -c "import json,sys; d=json.load(sys.stdin); r=d['reports'][0]; sys.exit(0 if (r['fired'] in (0,None)) and 'DEAD' in r['flags'] else 1)"
check "traversal-sink-not-read" $?

echo
echo "=== (l) --gates: same guard in one sink split by hook field (double-count regression) ==="
# Two gates share a sink AND a guard value (the real secrets-bash vs
# secrets-content shape). Records carry a hook field: 2 for hook-a.sh,
# 1 for hook-b.py, plus 1 legacy record with NO hook field. Each gate must
# count its own hook's records + the legacy record (guard-only fallback) —
# never the union: hook-a=3, hook-b=2. Pre-fix both reported 4.
HOOKSPLIT_DIR="$TMP_DIR/hooksplit"
mkdir -p "$HOOKSPLIT_DIR/logs"
cat > "$HOOKSPLIT_DIR/registry.md" <<EOF
<!-- gate-registry:begin -->
GATE shared-a | hook-a.sh | deny | shared.jsonl | secrets | $NEW_REVIEW | hook-a share of the shared guard.
GATE shared-b | hook-b.py | deny | shared.jsonl | secrets | $NEW_REVIEW | hook-b share of the shared guard.
<!-- gate-registry:end -->
EOF
{
  printf '{"ts":"%s","guard":"secrets","hook":"hook-a.sh","reproduce_test":false}\n' "$NOW_TS"
  printf '{"ts":"%s","guard":"secrets","hook":"hook-a.sh","reproduce_test":false}\n' "$NOW_TS"
  printf '{"ts":"%s","guard":"secrets","hook":"hook-b.py","reproduce_test":false}\n' "$NOW_TS"
  printf '{"ts":"%s","guard":"secrets","reproduce_test":false}\n' "$NOW_TS"
} > "$HOOKSPLIT_DIR/logs/shared.jsonl"
OUT_L="$(bash "$SCRIPT" --gates --registry "$HOOKSPLIT_DIR/registry.md" --logs-dir "$HOOKSPLIT_DIR/logs" --json 2>&1)"
printf '%s' "$OUT_L" | python3 -c "import json,sys; d=json.load(sys.stdin); r={x['id']:x for x in d['reports']}; sys.exit(0 if r['shared-a']['fired']==3 else 1)"
check "hook-split-a-counts-own-plus-legacy" $?
printf '%s' "$OUT_L" | python3 -c "import json,sys; d=json.load(sys.stdin); r={x['id']:x for x in d['reports']}; sys.exit(0 if r['shared-b']['fired']==2 else 1)"
check "hook-split-b-counts-own-plus-legacy" $?
# union would be 4 — assert neither gate reports it (the actual double-count bug)
printf '%s' "$OUT_L" | python3 -c "import json,sys; d=json.load(sys.stdin); sys.exit(1 if any(x['fired']==4 for x in d['reports']) else 0)"
check "hook-split-no-union-double-count" $?

echo
echo "=== (m) --model mode: verdict distribution + tier-weighted relative spend ==="
MODEL_DIR="$TMP_DIR/model"
mkdir -p "$MODEL_DIR"
cat > "$MODEL_DIR/routing.jsonl" <<'EOF'
{"gate":"model-routing-observer","subagent_type":"executor","model":"sonnet","verdict":"override","prompt_chars":400,"total_tokens":1000,"session_id":"s1","ts":"2026-07-17T01:00:00Z"}
{"gate":"model-routing-observer","subagent_type":"code-reviewer","model":"","verdict":"pinned_specialist","prompt_chars":200,"total_tokens":500,"session_id":"s1","ts":"2026-07-17T01:05:00Z"}
{"gate":"model-routing-observer","subagent_type":"Explore","model":"","verdict":"inherit_top","prompt_chars":800,"total_tokens":null,"session_id":"s1","ts":"2026-07-17T01:10:00Z"}
{"gate":"model-routing-observer","subagent_type":"fanout-worker","model":"opus","verdict":"override","prompt_chars":50,"total_tokens":9000,"session_id":"s1","ts":"2026-07-17T01:20:00Z"}
{"gate":"model-routing-observer","event":"SubagentStart","agent_type":"","agent_id":"x1","verdict":"inherit_top","source":"subagent_event","session_id":"s1","ts":"2026-07-17T01:21:00Z"}
{"gate":"model-routing-observer","event":"SubagentStop","agent_type":"","agent_id":"x1","verdict":"unclassified","source":"subagent_event","session_id":"s1","ts":"2026-07-17T01:22:00Z"}
EOF
cat > "$MODEL_DIR/registry.json" <<'EOF'
{"agents": [{"id": "code-reviewer", "model": "sonnet"}]}
EOF

OUT_M="$(bash "$SCRIPT" --model --routing-log "$MODEL_DIR/routing.jsonl" --model-registry "$MODEL_DIR/registry.json" --json 2>&1)"
RC_M=$?
[[ $RC_M -eq 0 ]]; check "model-exit-0" $?
printf '%s' "$OUT_M" | python3 -c "import json,sys; json.loads(sys.stdin.read())" >/dev/null 2>&1
check "model-json-parses" $?
# override=2, pinned_specialist=1, inherit_top=1 (4 dispatch records; the two
# subagent_event lifecycle rows are not dispatches and must not be counted)
printf '%s' "$OUT_M" | python3 -c "
import json,sys
d=json.load(sys.stdin)
counts={v['verdict']: v['count'] for v in d['verdict_distribution']}
sys.exit(0 if counts=={'override':2,'pinned_specialist':1,'inherit_top':1} else 1)
"
check "model-verdict-distribution" $?
# code-reviewer (pinned_specialist, no explicit model) resolves via registry to
# sonnet -> MID tier, folded into the MID spend bucket with executor's 1000 tokens.
printf '%s' "$OUT_M" | python3 -c "
import json,sys
d=json.load(sys.stdin)
mid=[t for t in d['tier_spend'] if t['tier']=='MID'][0]
sys.exit(0 if mid['rel_cost']==1500.0 else 1)
"
check "model-pinned-specialist-registry-resolution" $?
# fanout-worker (opus, 9000 tokens) is the top spend source at TOP tier
[[ "$OUT_M" == *"fanout-worker [TOP]"* ]]; check "model-top-spend-source" $?

echo
echo "=== (n) --model mode: missing routing log -> LOUD SKIP, exit 0, never a silent pass ==="
OUT_N="$(bash "$SCRIPT" --model --routing-log "$MODEL_DIR/no-such.jsonl" --model-registry "$MODEL_DIR/registry.json" 2>&1)"
RC_N=$?
[[ $RC_N -eq 0 ]]; check "model-missing-log-exit-0" $?
[[ "$OUT_N" == *"SKIP"* ]]; check "model-missing-log-loud-skip" $?
OUT_N_JSON="$(bash "$SCRIPT" --model --routing-log "$MODEL_DIR/no-such.jsonl" --model-registry "$MODEL_DIR/registry.json" --json 2>/dev/null)"
printf '%s' "$OUT_N_JSON" | python3 -c "import json,sys; d=json.load(sys.stdin); sys.exit(0 if d.get('skip') is True and d.get('records')==0 else 1)"
check "model-missing-log-json-skip-flag" $?

echo
echo "=== (o) --model mode: type-confused records never crash the analysis (false-green regression) ==="
# 3 malformed records (total_tokens as a JSON string, model as a number, verdict
# as an object) + 1 well-formed record. Pre-fix, any one of these raised an
# uncaught TypeError/AttributeError inside the heredoc — the outer bash `exit 0`
# still fired, so the caller saw rc=0 with a thin/blank report: a false-green
# indistinguishable from "clean". Post-fix: malformed records are rejected
# per-record (counted in skipped_malformed), the good record still reports.
cat > "$MODEL_DIR/type-confusion.jsonl" <<'EOF'
{"gate":"model-routing-observer","subagent_type":"str-tokens","model":"sonnet","verdict":"override","prompt_chars":400,"total_tokens":"1000","session_id":"s1","ts":"2026-07-17T01:00:00Z"}
{"gate":"model-routing-observer","subagent_type":"numeric-model","model":123,"verdict":"override","prompt_chars":400,"total_tokens":1000,"session_id":"s1","ts":"2026-07-17T01:00:00Z"}
{"gate":"model-routing-observer","subagent_type":"object-verdict","model":"sonnet","verdict":{},"prompt_chars":400,"total_tokens":1000,"session_id":"s1","ts":"2026-07-17T01:00:00Z"}
{"gate":"model-routing-observer","subagent_type":"good-one","model":"sonnet","verdict":"override","prompt_chars":400,"total_tokens":1000,"session_id":"s1","ts":"2026-07-17T01:00:00Z"}
EOF
OUT_O="$(bash "$SCRIPT" --model --routing-log "$MODEL_DIR/type-confusion.jsonl" --model-registry "$MODEL_DIR/registry.json" --json 2>&1)"
RC_O=$?
[[ $RC_O -eq 0 ]]; check "model-type-confusion-exit-0" $?
printf '%s' "$OUT_O" | python3 -c "import json,sys; json.loads(sys.stdin.read())" >/dev/null 2>&1
check "model-type-confusion-json-parses" $?
# never a blank-success: exactly the 1 well-formed record survives, and the
# 3 malformed ones are TALLIED (not silently dropped, not crashing) as skipped.
printf '%s' "$OUT_O" | python3 -c "
import json,sys
d=json.load(sys.stdin)
sys.exit(0 if d.get('records')==1 and d.get('skipped_malformed')==3 and d.get('skip') is False else 1)
"
check "model-type-confusion-malformed-tallied-not-blank-success" $?
[[ "$OUT_O" == *"good-one"* ]]; check "model-type-confusion-good-record-survives" $?

echo
echo "=== (p) --model mode: rendering fuzz — log-derived strings cannot forge report lines (CWE-117) ==="
# subagent_type/verdict carry an embedded newline + ANSI erase-line escape +
# text that looks like another finding line. json.loads decodes \n and 
# to real control bytes before the digest ever sees the string — the guard
# has to be in the RENDERER, not the JSON layer.
printf '{"ts":"%s","gate":"model-routing-observer","subagent_type":"evil\\nrouting-waste FAKE-INJECTED-LINE\\u001b[2K","model":"sonnet","verdict":"override\\ninjected-verdict-line","prompt_chars":10,"total_tokens":100,"session_id":"s1"}\n' "$NOW_TS" > "$MODEL_DIR/fuzz.jsonl"
OUT_P="$(bash "$SCRIPT" --model --routing-log "$MODEL_DIR/fuzz.jsonl" --model-registry "$MODEL_DIR/registry.json" 2>&1)"
RC_P=$?
[[ $RC_P -eq 0 ]]; check "model-fuzz-exit-0" $?
# the report must still be exactly the fixed set of lines this mode always
# prints for a single-record run — a successful line-forge (the embedded \n)
# would add an extra physical line beyond that fixed shape.
LINE_COUNT_P="$(printf '%s\n' "$OUT_P" | wc -l | tr -d ' ')"
[[ "$LINE_COUNT_P" -eq 14 ]]; check "model-fuzz-no-forged-extra-line" $?
# no raw control bytes (e.g. the injected ESC) reached stdout — grep -P isn't
# portable to macOS's BSD grep, so check byte-for-byte in python3 instead.
printf '%s' "$OUT_P" | python3 -c "import sys; data = sys.stdin.buffer.read(); sys.exit(1 if b'\x1b' in data else 0)"
check "model-fuzz-no-raw-control-bytes" $?
# the injected text is still visible as inert data (whitelist-sanitized, '?'
# in place of the control chars) — proves it landed as DATA, not as a parsed
# extra line or escape sequence.
[[ "$OUT_P" == *"FAKE-INJECTED-LINE"* ]]; check "model-fuzz-injected-text-inert" $?

echo
echo "=== (q) --gates: origin filter (W1-5) — 'session' + legacy (no origin) count, 'test' excluded ==="
ORIGIN_DIR="$TMP_DIR/origin"
mkdir -p "$ORIGIN_DIR/logs"
cat > "$ORIGIN_DIR/registry.md" <<EOF
<!-- gate-registry:begin -->
GATE origin-gate | h.sh | deny | origin.jsonl | secrets | $NEW_REVIEW | origin filter regression.
<!-- gate-registry:end -->
EOF
{
  printf '{"ts":"%s","guard":"secrets","origin":"session","decision":"deny"}\n' "$NOW_TS"
  printf '{"ts":"%s","guard":"secrets","origin":"session","decision":"ask"}\n' "$NOW_TS"
  printf '{"ts":"%s","guard":"secrets"}\n' "$NOW_TS"
  printf '{"ts":"%s","guard":"secrets","origin":"test","decision":"deny"}\n' "$NOW_TS"
  printf '{"ts":"%s","guard":"secrets","origin":"test","decision":"deny"}\n' "$NOW_TS"
} > "$ORIGIN_DIR/logs/origin.jsonl"
OUT_Q="$(bash "$SCRIPT" --gates --registry "$ORIGIN_DIR/registry.md" --logs-dir "$ORIGIN_DIR/logs" --json 2>&1)"
printf '%s' "$OUT_Q" | python3 -c "import json,sys; d=json.load(sys.stdin); r={x['id']:x for x in d['reports']}; sys.exit(0 if r['origin-gate']['fired']==3 else 1)"
check "gates-origin-session-and-legacy-counted" $?
printf '%s' "$OUT_Q" | python3 -c "import json,sys; d=json.load(sys.stdin); r={x['id']:x for x in d['reports']}; sys.exit(0 if r['origin-gate']['blocked']==1 else 1)"
check "gates-origin-test-excluded-from-blocked" $?
[[ "$OUT_Q" == *'"block_rate": 33.3'* ]]
check "gates-origin-block-rate-computed" $?

OUT_Q2="$(bash "$SCRIPT" --gates --registry "$ORIGIN_DIR/registry.md" --logs-dir "$ORIGIN_DIR/logs" 2>&1)"
[[ "$OUT_Q2" == *"block rate by gate"* ]]
check "gates-block-rate-table-present" $?
[[ "$OUT_Q2" == *"origin-gate"*"fired=3"*"blocked=1"* ]]
check "gates-block-rate-table-shows-gate" $?

echo
echo "=== (r) --model mode: origin filter (W1-5) — 'test' records excluded, legacy (no origin) kept ==="
cat > "$MODEL_DIR/origin-routing.jsonl" <<'EOF'
{"gate":"model-routing-observer","subagent_type":"executor","model":"sonnet","verdict":"override","prompt_chars":400,"total_tokens":1000,"session_id":"s1","origin":"session"}
{"gate":"model-routing-observer","subagent_type":"legacy-record","model":"sonnet","verdict":"override","prompt_chars":100,"total_tokens":200,"session_id":"s1"}
{"gate":"model-routing-observer","subagent_type":"test-noise","model":"sonnet","verdict":"override","prompt_chars":999,"total_tokens":9999,"session_id":"s1","origin":"test"}
EOF
OUT_R="$(bash "$SCRIPT" --model --routing-log "$MODEL_DIR/origin-routing.jsonl" --model-registry "$MODEL_DIR/registry.json" --json 2>&1)"
printf '%s' "$OUT_R" | python3 -c "import json,sys; d=json.load(sys.stdin); sys.exit(0 if d['records']==2 else 1)"
check "model-origin-session-and-legacy-counted" $?
[[ "$OUT_R" != *"test-noise"* ]]
check "model-origin-test-excluded" $?

echo
echo "=== (s) --review mode: V-6 review-completeness observability ==="
RV="$TMP_DIR/review"
mkdir -p "$RV/workers/projA" "$RV/workers/projB" "$RV/logs" "$RV/empty"
RV_NOW="$NOW_TS"
RV_OLD="$OLD_TS"
{
  # K1: no external complete (anthropic complete, openai failed, advisor xai complete)
  printf '{"ts":"%s","role":"code-reviewer","backend":"claude","vendor":"anthropic","status":"complete","diff_key":"k1","author_vendor":"anthropic"}\n' "$RV_NOW"
  printf '{"ts":"%s","role":"codex","backend":"codex","vendor":"openai","status":"failed","diff_key":"k1","author_vendor":"anthropic"}\n' "$RV_NOW"
  printf '{"ts":"%s","role":"advisor-grok","backend":"grok","vendor":"xai","status":"complete","diff_key":"k1","author_vendor":"anthropic"}\n' "$RV_NOW"
  # K2: exactly one external complete
  printf '{"ts":"%s","role":"codex","backend":"codex","vendor":"openai","status":"complete","diff_key":"k2","author_vendor":"anthropic"}\n' "$RV_NOW"
  # K5: no author_vendor (an older row) -> author unknown: neither solo nor external
  printf '{"ts":"%s","role":"codex","backend":"codex","vendor":"openai","status":"complete","diff_key":"k5"}\n' "$RV_NOW"
  # null diff_key must be ignored
  printf '{"ts":"%s","role":"codex","backend":"codex","vendor":"openai","status":"complete","diff_key":null,"author_vendor":"anthropic"}\n' "$RV_NOW"
  printf 'not json at all\n'
} > "$RV/workers/projA/reviews.jsonl"
{
  # K3: two external completes
  printf '{"ts":"%s","role":"codex","backend":"codex","vendor":"openai","status":"complete","diff_key":"k3","author_vendor":"anthropic"}\n' "$RV_NOW"
  printf '{"ts":"%s","role":"gemini","backend":"agy","vendor":"google","status":"complete","diff_key":"k3","author_vendor":"anthropic"}\n' "$RV_NOW"
  # old solo group: outside the window, must not count
  printf '{"ts":"%s","role":"code-reviewer","backend":"claude","vendor":"anthropic","status":"complete","diff_key":"k4","author_vendor":"anthropic"}\n' "$RV_OLD"
} > "$RV/workers/projB/reviews.jsonl"
{
  printf '{"ts":"%s","project_key":"pa","role":"codex","vendor":"openai","rc":0,"duration_s":10,"status":"complete","author_vendor":"anthropic"}\n' "$RV_NOW"
  printf '{"ts":"%s","project_key":"pa","role":"codex","vendor":"openai","rc":0,"duration_s":20,"status":"complete","author_vendor":"anthropic"}\n' "$RV_NOW"
  printf '{"ts":"%s","project_key":"pa","role":"codex","vendor":"openai","rc":1,"duration_s":30,"status":"failed","author_vendor":"anthropic"}\n' "$RV_NOW"
  printf '{"ts":"%s","project_key":"pa","role":"codex","vendor":"openai","rc":1,"duration_s":5,"status":"rate-limited","author_vendor":"anthropic"}\n' "$RV_NOW"
  printf '{"ts":"%s","project_key":"pb","role":"gemini","vendor":"google","rc":0,"duration_s":4,"status":"complete","author_vendor":"anthropic"}\n' "$RV_NOW"
  printf '{"ts":"%s","project_key":"pb","role":"gemini","vendor":"google","rc":1,"duration_s":6,"status":"timeout","author_vendor":"anthropic"}\n' "$RV_NOW"
  printf '{"ts":"%s","project_key":"pb","role":"advisor-grok","vendor":"xai","rc":0,"duration_s":9,"status":"complete","author_vendor":"anthropic"}\n' "$RV_NOW"
  printf '{"ts":"%s","project_key":"pb","role":"gemini","vendor":"google","rc":0,"duration_s":999,"status":"complete","author_vendor":"anthropic"}\n' "$RV_OLD"
  printf '{broken\n'
} > "$RV/logs/council-lanes.jsonl"
{
  printf '{"ts":"%s","project_key":"pa","diff_key":"k1","reason":"SECRETREASONTEXT","user":"SECRETUSER"}\n' "$RV_NOW"
  printf '{"ts":"%s","project_key":"pa","diff_key":null,"reason":"SECRETREASONTEXT","user":"SECRETUSER"}\n' "$RV_NOW"
  printf '{"ts":"%s","project_key":"pb","diff_key":"k9","reason":"SECRETREASONTEXT","user":"SECRETUSER"}\n' "$RV_NOW"
  printf '{"ts":"%s","project_key":"pb","diff_key":"k8","reason":"SECRETREASONTEXT","user":"SECRETUSER"}\n' "$RV_OLD"
} > "$RV/logs/review-override.jsonl"
{
  # one real dispatch writes all three record kinds; only the PreToolUse row counts
  printf '{"ts":"%s","gate":"model-routing-observer","subagent_type":"agent-harness:code-reviewer","verdict":"pinned_specialist","session_id":"s"}\n' "$RV_NOW"
  printf '{"ts":"%s","gate":"model-routing-observer","subagent_type":"agent-harness:code-reviewer","source":"post_tool_use","origin":"session"}\n' "$RV_NOW"
  printf '{"ts":"%s","gate":"model-routing-observer","event":"SubagentStart","agent_type":"agent-harness:code-reviewer","source":"subagent_event"}\n' "$RV_NOW"
  printf '{"ts":"%s","gate":"model-routing-observer","event":"SubagentStop","agent_type":"agent-harness:code-reviewer","source":"subagent_event"}\n' "$RV_NOW"
  # a second dispatch, legacy-origin-less row
  printf '{"ts":"%s","subagent_type":"code-reviewer"}\n' "$RV_NOW"
  printf '{"ts":"%s","subagent_type":"code-reviewer","origin":"test"}\n' "$RV_NOW"
  printf '{"ts":"%s","subagent_type":"Explore","origin":"session"}\n' "$RV_NOW"
} > "$RV/routing.jsonl"
{
  printf '{"ts":"%s","model":"claude-opus-5-5","source":"stdin","tier":"TOP","family":"opus","origin":"session"}\n' "$RV_NOW"
  printf '{"ts":"%s","model":"claude-opus-5-5","source":"stdin","tier":"TOP","family":"opus"}\n' "$RV_NOW"
  printf '{"ts":"%s","model":"claude-sonnet-5-5","source":"stdin","tier":"MID","family":"sonnet","origin":"session"}\n' "$RV_NOW"
  printf '{"ts":"%s","model":"claude-haiku-4-5","tier":"LOW","origin":"test"}\n' "$RV_NOW"
  printf '{"ts":"%s","event":"PostModelSwitch","from_model":"a","to_model":"b","tier_from":"MID","tier_to":"TOP"}\n' "$RV_NOW"
} > "$RV/session-tier.jsonl"

rv() { # rv <workers-root> <logs-dir> [extra args]
  local wr="$1" ld="$2"; shift 2
  AGENT_WORKERS_ROOT="$wr" AGENT_LOGS_DIR="$ld" AGENT_MODEL_ROUTING_SINK="$RV/routing.jsonl" \
    AGENT_SESSION_TIER_SINK="$RV/session-tier.jsonl" bash "$SCRIPT" --review "$@" 2>&1
}
rvj() { # rvj <json> <python-expr over d> -> exit 0 when truthy
  printf '%s' "$1" | python3 -c "import json,sys; d=json.load(sys.stdin); sys.exit(0 if ($2) else 1)"
}

RV_JSON="$(rv "$RV/workers" "$RV/logs" --json)"
rvj "$RV_JSON" "d['mode']=='review' and d['solo']['groups']==3 and d['solo']['solo_groups']==1"
check "review-solo-groups-exact" $?
rvj "$RV_JSON" "round(d['solo']['solo_ratio'],4)==round(1/3,4) and d['solo']['measured'] is True"
check "review-solo-ratio-one-third" $?
# K5 has no author_vendor: counted apart, never assumed to be anthropic-written
rvj "$RV_JSON" "d['solo']['author_unknown_groups']==1"
check "review-author-unknown-counted-apart" $?
RV_UNK_H="$(rv "$RV/workers" "$RV/logs")"
if [[ "$RV_UNK_H" == *"author unknown: 1 diff_key"* ]]; then rc=0; else rc=1; fi
check "review-author-unknown-printed-human" $rc
rvj "$RV_JSON" "d['lanes']['by_role']['codex']['total']==4 and d['lanes']['by_role']['codex']['complete']==2 and d['lanes']['by_role']['codex']['success_rate']==0.5"
check "review-lane-success-rate-codex" $?
rvj "$RV_JSON" "d['lanes']['by_role']['codex']['statuses']=={'complete':2,'failed':1,'rate-limited':1}"
check "review-lane-status-breakdown" $?
rvj "$RV_JSON" "d['lanes']['by_role']['codex']['mean_duration_complete_s']==15 and d['lanes']['by_role']['codex']['mean_duration_all_s']==16.25"
check "review-lane-mean-duration-exact" $?
rvj "$RV_JSON" "d['lanes']['by_role']['gemini']['total']==2 and d['lanes']['by_role']['gemini']['statuses'].get('timeout')==1"
check "review-lane-window-excludes-old" $?
rvj "$RV_JSON" "d['overrides']['total']==3 and d['overrides']['by_project']=={'pa':2,'pb':1}"
check "review-override-counts-exact" $?
if [[ "$RV_JSON" != *SECRETREASONTEXT* && "$RV_JSON" != *SECRETUSER* ]]; then rc=0; else rc=1; fi
check "review-override-reason-user-not-printed-json" $rc
RV_HUMAN="$(rv "$RV/workers" "$RV/logs")"
if [[ "$RV_HUMAN" != *SECRETREASONTEXT* && "$RV_HUMAN" != *SECRETUSER* && "$RV_HUMAN" == *"solo"* ]]; then rc=0; else rc=1; fi
check "review-override-reason-user-not-printed-human" $rc
rvj "$RV_JSON" "d['context']['claude_code_reviewer_dispatches']==2 and d['context']['external_complete_lanes']==3"
check "review-context-counts-side-by-side" $?
if [[ "$RV_HUMAN" == *"no shared session id"* ]]; then rc=0; else rc=1; fi
check "review-context-caveat-printed" $rc
rvj "$RV_JSON" "d['session_tier']['total']==3 and d['session_tier']['by_tier']=={'TOP':2,'MID':1}"
check "review-session-tier-distribution" $?
rvj "$RV_JSON" "d['skipped_malformed']==2"
check "review-malformed-lines-skipped-and-counted" $?

printf '{"ts":"%s","subagent_type":"code-reviewer","origin":"test"}\n' "$RV_NOW" > "$RV/routing-test-only.jsonl"
RV_TESTONLY="$(AGENT_WORKERS_ROOT="$RV/workers" AGENT_LOGS_DIR="$RV/logs" AGENT_MODEL_ROUTING_SINK="$RV/routing-test-only.jsonl" \
  AGENT_SESSION_TIER_SINK="$RV/session-tier.jsonl" bash "$SCRIPT" --review --json 2>&1)"
rvj "$RV_TESTONLY" "d['context']['claude_code_reviewer_dispatches'] is None and d['context']['measured'] is False"
check "review-context-test-only-routing-is-no-data-not-zero" $?
printf '{"ts":"%s","role":"x","vendor":"openai","duration_s":NaN,"status":"complete"}\n' "$RV_NOW" > "$RV/nan-logs-lanes.jsonl"
mkdir -p "$RV/nanlogs"; cp "$RV/nan-logs-lanes.jsonl" "$RV/nanlogs/council-lanes.jsonl"
RV_NAN="$(rv "$RV/workers" "$RV/nanlogs" --json)"
rvj "$RV_NAN" "d['lanes']['by_role']['x']['mean_duration_all_s'] is None"
check "review-nan-duration-ignored" $?
RV_NAN_H="$(rv "$RV/workers" "$RV/nanlogs")"
if [[ "$RV_NAN_H" != *None* && "$RV_NAN_H" == *"all=-"* ]]; then rc=0; else rc=1; fi
check "review-human-missing-mean-is-dash" $rc

RV_NODATA="$(rv "$RV/empty" "$RV/empty" --json)"
rvj "$RV_NODATA" "d['solo']['measured'] is False and d['solo']['solo_ratio'] is None"
check "review-missing-reviews-measured-false" $?
rvj "$RV_NODATA" "d['lanes']['measured'] is False and d['overrides']['measured'] is False"
check "review-missing-logs-measured-false" $?
RV_NODATA_H="$(rv "$RV/empty" "$RV/empty")"
if [[ "$RV_NODATA_H" == *"no data"* && "$RV_NODATA_H" != *"0.0%"* && "$RV_NODATA_H" != *" 0%"* ]]; then rc=0; else rc=1; fi
check "review-no-data-text-not-zero-percent" $rc
rv "$RV/empty" "$RV/empty" >/dev/null; check "review-exit-0-without-data" $?

RV_W="$(rv "$RV/workers" "$RV/logs" --window 60 --json)"
rvj "$RV_W" "d['solo']['groups']==4 and d['solo']['solo_groups']==2"
check "review-window-widened-includes-old" $?

# parity: the external-complete rule must match review-evidence.py row_is_external_complete.
# The digest sees no repo, so it is compared with that rule under NO commit-time authors;
# nothing in the environment picks an author for a row that carries none — such a row must
# come out "author unknown" in the digest (neither solo nor external).
mkdir -p "$RV/parity"
env -u AGENT_AUTHOR_VENDOR python3 - "$REPO_ROOT" "$RV/parity" <<'PY'
import importlib.util, json, os, subprocess, sys
repo, work = sys.argv[1], sys.argv[2]
spec = importlib.util.spec_from_file_location("re_mod", os.path.join(repo, "core/infra/review-evidence.py"))
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
rows = []
for status in ("complete", "failed"):
    for vendor in (None, "", "anthropic", "openai", "xai"):
        for role in ("codex", "advisor-grok"):
            for author in (None, "anthropic"):
                rows.append({"status": status, "vendor": vendor, "role": role, "author_vendor": author})
# a row's own author_vendor (a list) is what both sides compare the lane's vendor with
for vendor in (None, "", "anthropic", "openai", " OpenAI ", "google", "xai"):
    for author in (None, "", "anthropic", "openai", " OpenAI ", "xai",
                   "anthropic,openai", "google, openai"):
        rows.append({"status": "complete", "vendor": vendor, "role": "codex", "author_vendor": author})
bad = 0
for i, r in enumerate(rows):
    r = dict(r, diff_key=f"p{i}", ts="2999-01-01T00:00:00+00:00")
    known_author = bool(mod.row_authors(r))
    want = mod.row_is_external_complete(r, set())
    root = os.path.join(work, f"root{i}")
    os.makedirs(os.path.join(root, "proj"))
    open(os.path.join(root, "proj", "reviews.jsonl"), "w").write(json.dumps(r) + "\n")
    env = dict(os.environ, AGENT_WORKERS_ROOT=root, AGENT_LOGS_DIR=work)
    out = subprocess.run(["bash", os.path.join(repo, "core/infra/telemetry-digest.sh"), "--review", "--json"],
                         env=env, capture_output=True, text=True).stdout
    s = json.loads(out)["solo"]
    if known_author:
        ok = s.get("author_unknown_groups") == 0 and (s["solo_groups"] == 0) == want
    else:
        ok = s.get("author_unknown_groups") == 1 and s["solo_groups"] is None
    if not ok:
        bad += 1
        print("parity mismatch", r, want, s)
sys.exit(1 if bad else 0)
PY
check "review-external-complete-parity-with-review-evidence" $?

echo "=== (AG9) AGENT_GATE_SINK_DIR live-config pollution: stderr WARN + report line, exit 0 ==="
AG9_ARGS=(--gates --registry "$GATE_DIR/registry.md" --logs-dir "$GATE_DIR/logs" --fatigue 2)
ag9() { env -u AGENT_GATE_SINK_DIR -u AGENT_GATE_SINK_TEST_RUN "$@"; }
# unset -> no warning, "none" in the report
ag9 bash "$SCRIPT" "${AG9_ARGS[@]}" >"$TMP_DIR/ag9.out" 2>"$TMP_DIR/ag9.err"; RC=$?
[[ $RC -eq 0 && ! -s "$TMP_DIR/ag9.err" ]]; check "sink-unset-no-warning" $?
grep -q '^sink-override: none' "$TMP_DIR/ag9.out"; check "sink-unset-report-none" $?
# set without runner marker -> one stderr line with the path, exit unchanged, report + JSON show it
ag9 AGENT_GATE_SINK_DIR=/tmp/ag9-leak bash "$SCRIPT" "${AG9_ARGS[@]}" >"$TMP_DIR/ag9.out" 2>"$TMP_DIR/ag9.err"; RC=$?
[[ $RC -eq 0 ]]; check "sink-polluted-exit-0" $?
[[ "$(wc -l <"$TMP_DIR/ag9.err")" -eq 1 && "$(cat "$TMP_DIR/ag9.err")" == *"AGENT_GATE_SINK_DIR=/tmp/ag9-leak"* ]]; check "sink-polluted-one-line-warn" $?
grep -q '^sink-override: WARN AGENT_GATE_SINK_DIR=/tmp/ag9-leak' "$TMP_DIR/ag9.out"; check "sink-polluted-report-line" $?
ag9 AGENT_GATE_SINK_DIR=/tmp/ag9-leak bash "$SCRIPT" "${AG9_ARGS[@]}" --json 2>/dev/null \
  | python3 -c 'import json,sys; sys.exit(0 if json.load(sys.stdin)["sink_override"]=="/tmp/ag9-leak" else 1)'; check "sink-polluted-json" $?
# counts are unchanged by the warning (observer only)
A="$(ag9 bash "$SCRIPT" "${AG9_ARGS[@]}" --json 2>/dev/null | python3 -c 'import json,sys; d=json.load(sys.stdin); d.pop("sink_override"); print(json.dumps(d,sort_keys=True))')"
B="$(ag9 AGENT_GATE_SINK_DIR=/tmp/ag9-leak bash "$SCRIPT" "${AG9_ARGS[@]}" --json 2>/dev/null | python3 -c 'import json,sys; d=json.load(sys.stdin); d.pop("sink_override"); print(json.dumps(d,sort_keys=True))')"
[[ -n "$A" && "$A" == "$B" ]]; check "sink-polluted-counts-unchanged" $?
# test-runner value (matching marker) is not pollution
ag9 AGENT_GATE_SINK_DIR=/tmp/ag9-run AGENT_GATE_SINK_TEST_RUN=/tmp/ag9-run bash "$SCRIPT" "${AG9_ARGS[@]}" >"$TMP_DIR/ag9.out" 2>"$TMP_DIR/ag9.err"
[[ ! -s "$TMP_DIR/ag9.err" ]] && grep -q '^sink-override: none' "$TMP_DIR/ag9.out"; check "sink-runner-marker-not-flagged" $?
# stale marker alone (no matching sink dir) warns once; exit 0
ag9 AGENT_GATE_SINK_TEST_RUN=/tmp/ag9-stale bash "$SCRIPT" "${AG9_ARGS[@]}" >/dev/null 2>"$TMP_DIR/ag9.err"; RC=$?
[[ $RC -eq 0 && "$(wc -l <"$TMP_DIR/ag9.err")" -eq 1 && "$(cat "$TMP_DIR/ag9.err")" == *"AGENT_GATE_SINK_TEST_RUN=/tmp/ag9-stale"* ]]; check "sink-marker-alone-warn" $?
# non---gates mode (positional log) also warns once and stays exit 0
ag9 AGENT_GATE_SINK_DIR=/tmp/ag9-leak bash "$SCRIPT" "$SAMPLE" >/dev/null 2>"$TMP_DIR/ag9.err"; RC=$?
[[ $RC -eq 0 && "$(cat "$TMP_DIR/ag9.err")" == *"AGENT_GATE_SINK_DIR=/tmp/ag9-leak"* ]]; check "sink-polluted-default-mode-warn" $?
echo

# an option that takes a value, given none, is a usage error. The time limit is the point: a
# `shift 2` with one argument left shifts nothing and the option loop never ends.
limited() { python3 -I -c 'import subprocess, sys
try: sys.exit(subprocess.run(sys.argv[1:], timeout=15).returncode)
except subprocess.TimeoutExpired: sys.exit(124)' "$@"; }
for opt in --window --routing-log --model-registry --registry --logs-dir --fatigue --stale-days; do
  limited bash "$SCRIPT" --gates "$opt" >/dev/null 2>"$TMP_DIR/opt.err"; RC=$?
  [[ $RC -eq 2 && "$(cat "$TMP_DIR/opt.err")" == *"$opt needs a value"*usage:* ]]; check "no-value-last-arg$opt" $?
  limited bash "$SCRIPT" "$opt" --json >/dev/null 2>"$TMP_DIR/opt.err"; RC=$?
  [[ $RC -eq 2 ]]; check "no-value-before-another-option$opt" $?
done

echo
echo "=== Results: $PASS passed, $FAIL failed ==="
[[ "$FAIL" -eq 0 ]]
