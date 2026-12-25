#!/usr/bin/env bash
# verify-all.sh — P1-2: the single-command local verification runner.
#
# Fulfills the README "Verification" one-command promise: it bundles the COMPLETE
# check set and runs it in one pass, reporting PASS / FAIL / SKIP per check and a
# final tally. Exit 1 iff any check failed.
#
# The check set (nothing silently omitted):
#   1. DYNAMIC core/tests discovery — every core/tests/*.sh except this runner and
#      its own test (verify-all.sh, verify-all-test.sh). This auto-includes the
#      gates (adapter-parity / doc-reality / sanitize-audit / supply-chain-scan)
#      AND every *-test.sh battery, AND anything added later — the anti-rot
#      property: a new gate/battery is picked up with no edit here. Gates
#      (non-*-test.sh) run first, then batteries, each group sorted.
#   2. evals:deterministic — evals/run-evals.py (labeled-verdict grader, Pass^k).
#   3. evals:semantic       — the same runner over the semantic-judge dataset with
#      the reference judge as verifier.
#   4. gitleaks             — secret scan when the binary is present; otherwise a
#      LOUD SKIP (a silently-skipped security scan reported as pass is exactly the
#      false-green this repo guards against — a SKIP is not a pass, and is printed).
#      On a developer machine it is pinned (MUST-RUN contract below): absent = FAIL.
#
# SKIP contract for DISCOVERED checks: a check declares itself INAPPLICABLE (an
# optional binary it needs is absent) by exiting 2 with `SKIP <reason>` as its
# ONLY non-empty line of output. It is then tallied as skipped and printed as
# `SKIP  <label>  (<reason>)` — never as a pass. Without this lane a battery
# could only signal "cannot run" by exiting 0, which this runner would report as
# PASS with its own SKIP text discarded (the runner only echoes a check's output
# on FAIL) — a false green in exactly the place it is least visible. The
# only-line requirement is what keeps the lane from becoming a second false
# green: a battery that skips one SUB-PROBE, runs on, and then genuinely breaks
# must stay a FAIL. Partial skips belong in a battery's own tally, not here.
# Exits 0 and 1 keep their meanings (pass / fail).
#
# MUST-RUN contract: an honest SKIP is still a check that did not run, and the floor at the
# bottom trips only when EVERYTHING skipped — so a host that loses jq, sqlite3 or an FTS5 build
# can turn a dozen batteries into no-ops while the run exits 0. core/tests/verify-all-must-run.txt
# (`<label> <where>`, `#` comments, where = all | local | ci) pins the checks that must END AS
# PASS in the environment the run is in. For a pinned label, a skip (a declared skip, or the
# gitleaks binary being absent) is reported and counted as FAIL, and a label that is not in the
# discovered set at all (renamed, moved, deleted) is a FAIL too. A label that is not pinned
# behaves exactly as before. The profile is `ci` on GitHub Actions (GITHUB_ACTIONS=true) and
# `local` everywhere else; VERIFY_ALL_ENV=local|ci overrides it. CI excuses only what its own
# jobs enforce (gitleaks: the secret-scan job); a developer machine excuses nothing. A sharded
# run judges only its own checks, except that a pinned label missing from the WHOLE set fails in
# every shard. A missing list file is an error in the real tree, never "nothing pinned".
#
# Design: NOT `set -e`. Every check runs even if an earlier one fails (run all,
# report all). Each check runs in a SUBSHELL with combined output captured to a
# temp file, so a sub-script's own set -e / trap / exit cannot kill or corrupt
# this runner. REPO_ROOT is derived from BASH_SOURCE so it works from any cwd.
#
# Flags:
#   --list   print each check's label (one per line, run order) and exit 0
#            WITHOUT running anything. gitleaks is listed (it is a declared check).
#   --shard K/N   run (or, with --list, print) only shard K of N (1 <= K <= N, integers).
#            Used by CI to fan the ~30 min serial run out over N parallel jobs. Assignment
#            is deterministic LPT (longest-processing-time-first) over the measured
#            per-check seconds in core/tests/verify-all-weights.txt (`<label> <seconds>`,
#            `#` comments; a label with no entry weighs 1): checks are sorted by weight
#            descending (ties keep run order) and each goes to the currently lightest
#            shard (ties: lowest shard number). Inside a shard the original run order
#            (gates first) is kept. The union of shards 1..N is exactly the full check
#            set, with no overlap. Flags combine in any order. No flag = the full run,
#            unchanged.
#
#   --jobs N      run up to N checks at once (default 1 = one after another, unchanged). Checks
#            start heaviest first (same weights file) and each is reported, whole, when it ends, so
#            report lines come in completion order. Each gets its own TMPDIR, HOME (with a copy of
#            ~/.gitconfig) and agent log sinks. N is also exported as TEST_PARTS (unless set), which
#            the longest batteries use to split themselves (core/tests/lib/parts.sh).
#
# Internal test seams:
#   VERIFY_ALL_TESTS_DIR   override the core/tests glob source
#                          (default $REPO_ROOT/core/tests).
#   VERIFY_ALL_SKIP_FIXED=1  omit the evals + gitleaks checks from BOTH --list and
#                          execution, so hermetic logic tests run fast, offline,
#                          and gitleaks-independent.
#   VERIFY_ALL_WEIGHTS     override the --shard weights file
#                          (default $REPO_ROOT/core/tests/verify-all-weights.txt;
#                          a missing file means every check weighs 1).
#   VERIFY_ALL_SKIP_EVALS=1  omit only the two (slow) evals checks, keeping the
#                          gitleaks check listed — lets a test exercise the
#                          gitleaks present/absent branch offline without paying
#                          for the evals subprocesses.
#   VERIFY_ALL_MUST_RUN    override the must-run list file (default: verify-all-must-run.txt
#                          beside the checks, i.e. in VERIFY_ALL_TESTS_DIR when that is set —
#                          a hermetic fixture dir is its own world: no list there pins nothing.
#                          A file named here that does not exist exits 1.)
#
# Environment:
#   VERIFY_ALL_ENV=local|ci  which must-run profile applies (default: ci iff
#                          GITHUB_ACTIONS=true, else local). Any other value exits 1.
#
# Usage:
#   bash core/tests/verify-all.sh          # run the full suite
#   bash core/tests/verify-all.sh --list   # print the check labels only
#   bash core/tests/verify-all.sh --shard 2/4          # run shard 2 of 4
#   bash core/tests/verify-all.sh --shard 2/4 --list   # print shard 2's labels only
#   bash core/tests/verify-all.sh --jobs 4             # four checks at a time
#   VERIFY_ALL_ENV=ci bash core/tests/verify-all.sh    # the CI profile (gitleaks excused)
set -u

# W1-4: tag every record this run's batteries produce in security-violations.jsonl
# / model-routing.jsonl as origin="test", so a test-battery-produced block stays
# distinguishable from a real-session block downstream (telemetry-digest.sh).
export AGENT_LOG_ORIGIN=test

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
TESTS_DIR="${VERIFY_ALL_TESTS_DIR:-$REPO_ROOT/core/tests}"

WEIGHTS_FILE="${VERIFY_ALL_WEIGHTS:-$REPO_ROOT/core/tests/verify-all-weights.txt}"

die_usage() { printf 'verify-all: %s\n' "$1" >&2; exit 1; }

# parse_shard <K/N> — set SHARD_K / SHARD_N, or exit 1 on anything but integers 1<=K<=N.
# 10# forces base 10 so "08/10" is not an octal error; the 6-digit cap keeps the
# arithmetic well inside bash's range.
parse_shard() {
  local spec="$1"
  if ! [[ "$spec" =~ ^([0-9]{1,6})/([0-9]{1,6})$ ]]; then
    die_usage "--shard expects K/N with integers 1 <= K <= N (got '$spec')"
  fi
  SHARD_K=$((10#${BASH_REMATCH[1]}))
  SHARD_N=$((10#${BASH_REMATCH[2]}))
  if [[ $SHARD_N -lt 1 || $SHARD_K -lt 1 || $SHARD_K -gt $SHARD_N ]]; then
    die_usage "--shard expects K/N with integers 1 <= K <= N (got '$spec')"
  fi
}

parse_jobs() {
  if ! [[ "$1" =~ ^[0-9]{1,3}$ ]] || [[ $((10#$1)) -lt 1 ]]; then
    die_usage "--jobs expects an integer >= 1 (got '$1')"
  fi
  JOBS=$((10#$1))
}

LIST_ONLY=0
JOBS=1
SHARD_K=0
SHARD_N=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --list) LIST_ONLY=1; shift ;;
    --jobs)
      [[ $# -ge 2 ]] || die_usage "--jobs requires a number"
      parse_jobs "$2"; shift 2 ;;
    --jobs=*) parse_jobs "${1#--jobs=}"; shift ;;
    --shard|--shard=*)
      [[ $SHARD_N -eq 0 ]] || die_usage "--shard given more than once"
      if [[ "$1" == "--shard" ]]; then
        [[ $# -ge 2 ]] || die_usage "--shard requires a K/N argument"
        parse_shard "$2"; shift 2
      else
        parse_shard "${1#--shard=}"; shift
      fi ;;
    *) die_usage "unknown argument '$1' (usage: verify-all.sh [--list] [--shard K/N] [--jobs N])" ;;
  esac
done

# Parallel arrays: LABELS[i] is the display label, CMDS[i] the eval-able command.
# The gitleaks check carries the sentinel @gitleaks@ so the runner can apply its
# present-or-SKIP logic at run time (it is still listed unconditionally).
LABELS=()
CMDS=()
add_check() { LABELS+=("$1"); CMDS+=("$2"); }

# --- 1. dynamic core/tests discovery (gates first, then batteries) ---
# bash glob expansion is lexically sorted, so each group keeps sorted order.
shopt -s nullglob
gates=()
batteries=()
for f in "$TESTS_DIR"/*.sh; do
  base="$(basename "$f")"
  case "$base" in
    verify-all.sh|verify-all-test.sh) continue ;;  # skip self + self-test (no recursion)
    grade.sh) continue ;;  # loop-time grader, NOT a gate: it re-runs the batteries
                           # itself (would recurse + cost minutes). grade-test.sh
                           # (a *-test.sh battery) still runs here.
  esac
  case "$base" in
    *-test.sh) batteries+=("$f") ;;
    *)         gates+=("$f") ;;
  esac
done
shopt -u nullglob

# ${arr[@]+...} guard: under `set -u`, expanding an empty array is an error on
# bash 3.2 (macOS default) — the guard yields nothing when the group is empty.
for f in ${gates[@]+"${gates[@]}"}; do
  add_check "$(basename "$f")" "bash $(printf '%q' "$f")"
done
for f in ${batteries[@]+"${batteries[@]}"}; do
  add_check "$(basename "$f")" "bash $(printf '%q' "$f")"
done

# --- 2-4. fixed checks (evals + gitleaks), unless a seam suppresses them ---
# SKIP_FIXED omits both groups; SKIP_EVALS omits only the two evals checks and
# keeps gitleaks listed (so the gitleaks present/absent branch stays testable).
if [[ "${VERIFY_ALL_SKIP_FIXED:-}" != "1" ]]; then
  if [[ "${VERIFY_ALL_SKIP_EVALS:-}" != "1" ]]; then
    add_check "evals:deterministic" \
      "python3 $(printf '%q' "$REPO_ROOT/evals/run-evals.py")"
    add_check "evals:semantic" \
      "python3 $(printf '%q' "$REPO_ROOT/evals/run-evals.py") \
--dataset $(printf '%q' "$REPO_ROOT/evals/datasets/semantic-judge.jsonl") \
--baseline $(printf '%q' "$REPO_ROOT/evals/baseline-semantic.json") \
--verifier $(printf '%q' "$REPO_ROOT/evals/judges/reference-judge.py")"
  fi
  add_check "gitleaks" "@gitleaks@"
fi

# --- must-run list: the labels that must END AS PASS in this environment (see header) ---
# The list lives beside the checks it names, so a hermetic VERIFY_ALL_TESTS_DIR fixture is its
# own world (no list there pins nothing). In the real tree, or when VERIFY_ALL_MUST_RUN names a
# file, a missing list is an error: deleting the file or mistyping the override must not switch
# the guard off.
MUST_RUN_FILE="${VERIFY_ALL_MUST_RUN:-$TESTS_DIR/verify-all-must-run.txt}"
case "${VERIFY_ALL_ENV:-}" in
  local|ci) PROFILE="$VERIFY_ALL_ENV" ;;
  "") if [[ "${GITHUB_ACTIONS:-}" == "true" ]]; then PROFILE=ci; else PROFILE=local; fi ;;
  *) die_usage "VERIFY_ALL_ENV must be 'local' or 'ci' (got '$VERIFY_ALL_ENV')" ;;
esac
MUST_LABELS=()
MUST_LOADED=0
if [[ -f "$MUST_RUN_FILE" ]]; then
  MUST_LOADED=1
  # `<label> <all|local|ci>` per line, `#` starts a comment (own line or trailing). A label that
  # applies to this profile comes out as `OK <label>`, a malformed line as `BAD <line number>`.
  MUST_PARSED="$(awk -v prof="$PROFILE" '
    { sub(/[ \t]*#.*/, ""); sub(/^[ \t]+/, "") }
    $0 == "" { next }
    NF != 2 || ($2 != "all" && $2 != "local" && $2 != "ci") { print "BAD " NR; next }
    ($2 == "all" || $2 == prof) && !seen[$1]++ { print "OK " $1 }
  ' "$MUST_RUN_FILE")"
  MUST_BAD="$(printf '%s\n' "$MUST_PARSED" | sed -n 's/^BAD //p' | paste -sd, -)"
  [[ -z "$MUST_BAD" ]] \
    || die_usage "$MUST_RUN_FILE: malformed line(s) $MUST_BAD (expected '<label> <all|local|ci>')"
  while IFS= read -r ml; do
    MUST_LABELS+=("$ml")
  done < <(printf '%s\n' "$MUST_PARSED" | sed -n 's/^OK //p')
elif [[ -n "${VERIFY_ALL_MUST_RUN:-}" || -z "${VERIFY_ALL_TESTS_DIR:-}" ]]; then
  # the real tree, or an override that names a file that is not there (a typo must not pin nothing)
  die_usage "must-run list missing: $MUST_RUN_FILE (restore it — without it nothing is pinned)"
fi

# A pinned label that is not in the WHOLE check set was renamed, moved or deleted. Judged here,
# before --shard narrows LABELS, so that every shard agrees and none mistakes "belongs to
# another shard" for "gone".
MUST_MISSING=()
for ml in ${MUST_LABELS[@]+"${MUST_LABELS[@]}"}; do
  found=0
  for l in ${LABELS[@]+"${LABELS[@]}"}; do
    if [[ "$l" == "$ml" ]]; then found=1; break; fi
  done
  [[ $found -eq 1 ]] || MUST_MISSING+=("$ml")
done

# is_must_run <label> — 0 if the label is pinned for this run's profile
is_must_run() {
  local m
  for m in ${MUST_LABELS[@]+"${MUST_LABELS[@]}"}; do
    [[ "$m" == "$1" ]] && return 0
  done
  return 1
}

# --- --shard K/N: keep only this shard's checks (deterministic LPT, see header) ---
# awk does the bin-packing so no associative array is needed in bash 3.2. Input is
# the label list in run order; output is `T <est-seconds>` then the 0-based indices
# that belong to shard K (ascending = original run order).
SHARD_EST=""
if [[ $SHARD_N -gt 0 ]]; then
  SEL="$(
    { for l in ${LABELS[@]+"${LABELS[@]}"}; do printf '%s\n' "$l"; done; } \
    | awk -v N="$SHARD_N" -v K="$SHARD_K" -v wfile="$WEIGHTS_FILE" '
        BEGIN {
          while ((getline line < wfile) > 0) {
            if (line ~ /^[ \t]*(#|$)/) continue
            m = split(line, f, /[ \t]+/)
            if (m >= 2 && f[2] ~ /^[0-9]+(\.[0-9]+)?$/) w[f[1]] = f[2] + 0
          }
          close(wfile)
        }
        { lab[n++] = $0; wt[n - 1] = ($0 in w) ? w[$0] : 1 }
        END {
          # stable selection sort by weight desc (ties keep run order)
          for (i = 0; i < n; i++) ord[i] = i
          for (i = 0; i < n; i++) {
            b = i
            for (j = i + 1; j < n; j++) if (wt[ord[j]] > wt[ord[b]]) b = j
            t = ord[b]
            # shift (not swap) to keep the remaining order stable
            for (j = b; j > i; j--) ord[j] = ord[j - 1]
            ord[i] = t
          }
          for (s = 1; s <= N; s++) load[s] = 0
          for (i = 0; i < n; i++) {
            c = 1
            for (s = 2; s <= N; s++) if (load[s] < load[c]) c = s
            asg[ord[i]] = c
            load[c] += wt[ord[i]]
          }
          printf "T %s\n", load[K]
          for (i = 0; i < n; i++) if (asg[i] == K) print i
        }'
  )"
  SHARD_EST="$(printf '%s\n' "$SEL" | sed -n 's/^T //p')"
  SHARDED_LABELS=()
  SHARDED_CMDS=()
  for idx in $(printf '%s\n' "$SEL" | grep -E '^[0-9]+$' || true); do
    SHARDED_LABELS+=("${LABELS[$idx]}")
    SHARDED_CMDS+=("${CMDS[$idx]}")
  done
  LABELS=("${SHARDED_LABELS[@]+"${SHARDED_LABELS[@]}"}")
  CMDS=("${SHARDED_CMDS[@]+"${SHARDED_CMDS[@]}"}")
fi

# --- --list: print labels in run order, run nothing ---
# ${arr[@]+...} guard: same bash-3.2 empty-array-under-set-u case as the discovery
# loops above — an empty check set must print nothing and exit 0, not abort.
if [[ $LIST_ONLY -eq 1 ]]; then
  for l in ${LABELS[@]+"${LABELS[@]}"}; do
    printf '%s\n' "$l"
  done
  exit 0
fi

# --- run every check, report each, tally ---
WORK="$(mktemp -d)"
cleanup() {
  local t
  if [[ -f "$WORK/job-tmps" ]]; then
    while IFS= read -r t; do rm -rf "$t"; done < "$WORK/job-tmps"
  fi
  rm -rf "$WORK"
}
trap cleanup EXIT
# seams the caller set itself stay shared by every job under --jobs
CALLER_LOGS="${AGENT_LOGS_DIR:-}"
CALLER_WORKERS="${AGENT_WORKERS_DIR:-}"
CALLER_SINK="${AGENT_GATE_SINK_DIR:-}"
# checks that run call-worker.sh must not append to the real ~/.agent logs; a caller-set
# seam wins so a test can still point them elsewhere
export AGENT_LOGS_DIR="${AGENT_LOGS_DIR:-$WORK/agent-logs}"
export AGENT_WORKERS_DIR="${AGENT_WORKERS_DIR:-$WORK/agent-workers}"
# X-5: gate hooks write security-violations.jsonl under <repo>/.agent/logs; redirect the
# whole run so the live sink row count is unchanged (origin=test above stays as 2nd line).
export AGENT_GATE_SINK_DIR="${AGENT_GATE_SINK_DIR:-$WORK/gate-sink}"
# AG9: marker = the sink path this runner owns; doctor/digest treat a sink dir WITHOUT a
# matching marker as live-config pollution (a leaked settings.json env value never matches).
export AGENT_GATE_SINK_TEST_RUN="$AGENT_GATE_SINK_DIR"
OUTFILE="$WORK/check.out"

if [[ $SHARD_N -gt 0 ]]; then
  printf '=== verify-all: shard %d/%d — %d checks, ~%ss estimated ===\n' \
    "$SHARD_K" "$SHARD_N" "${#LABELS[@]}" "${SHARD_EST:-0}"
fi

passed=0
failed=0
skipped=0
must_failed=0

# Printed whenever a list was loaded, so a log shows which profile the run was judged under.
if [[ $MUST_LOADED -eq 1 ]]; then
  pinned_here=0
  for l in ${LABELS[@]+"${LABELS[@]}"}; do
    if is_must_run "$l"; then pinned_here=$((pinned_here + 1)); fi
  done
  printf '=== verify-all: must-run profile %s — %d pinned, %d in this run ===\n' \
    "$PROFILE" "${#MUST_LABELS[@]}" "$pinned_here"
fi

# skip_or_fail <label> <reason> [<seconds>] — a check that did not run. A SKIP, unless the label
# is pinned for this profile (MUST-RUN contract in the header): then it is a FAIL, so a pinned
# check can never be reported as skipped.
skip_or_fail() {
  local took=""
  [[ -z "${3:-}" ]] || took="  (${3}s)"
  if is_must_run "$1"; then
    printf 'FAIL  %s  (must-run check skipped: %s)%s\n' "$1" "$2" "$took"
    failed=$((failed + 1))
    must_failed=$((must_failed + 1))
  else
    printf 'SKIP  %s  (%s)%s\n' "$1" "$2" "$took"
    skipped=$((skipped + 1))
  fi
}

# resolve_cmd <index> — set `label` and `cmd`. gitleaks: present -> run; absent -> loud SKIP (not
# a failure, not silent) — or a FAIL when the profile pins it (a developer machine; CI's own
# secret-scan job is the enforcer there). Returns 1 when there is nothing to run.
resolve_cmd() {
  label="${LABELS[$1]}"
  cmd="${CMDS[$1]}"
  [[ "$cmd" == "@gitleaks@" ]] || return 0
  if ! command -v gitleaks >/dev/null 2>&1; then
    skip_or_fail "$label" "gitleaks not installed"
    return 1
  fi
  cmd="gitleaks detect --no-git --source $(printf '%q' "$REPO_ROOT") --config $(printf '%q' "$REPO_ROOT/gitleaks.toml")"
}

# report_check <label> <exit> <seconds> <output-file> — judge one finished check and tally it
report_check() {
  local label="$1" rc="$2" dur="$3" out="$4"
  local declared_skip=0 first_line="" nonempty_count reason

  # A check is SKIPPED only if it exits 2 *and* declares the skip on its FIRST
  # non-empty line of output. All three halves matter:
  #   - exit 2 alone is not a skip signal, because bash exits 2 on a SYNTAX
  #     ERROR — a truncated or merge-conflicted battery would be silently
  #     downgraded from FAIL to SKIP, and `core/tests/` is only `ask`-guarded,
  #     so one malformed edit from a loop agent reaches it. argparse also exits
  #     2 on a bad flag, a real failure of the evals lanes.
  #   - a SKIP line ANYWHERE was not enough either: a battery that skips one
  #     SUB-PROBE ("SKIP: sqlite3 missing, skipping the breaker checks"), runs
  #     on, and then genuinely breaks with rc 2 was reported as an inapplicable
  #     skip — a false green needing no adversary, just a partial-skip battery
  #     plus a bad edit. Anchoring to the FIRST line does not fix it either:
  #     that battery declares its sub-probe skip first and runs on afterwards.
  # So the declaration must be the ONLY non-empty line of output. That is what
  # an inapplicable check actually looks like: it detects the missing dependency
  # up front, says so, and exits without doing anything else. Every battery that uses
  # the lane today (see verify-all-must-run.txt) is exactly this shape. Any
  # other output means the battery RAN, so its rc 2 is a failure, not an
  # inapplicability, and it falls through to FAIL where the tail explains it.
  # A battery that must skip only part of itself reports that in its own tally
  # and exits 0 or 1; it does not get to claim the whole check was inapplicable.
  if [[ $rc -eq 2 ]]; then
    nonempty_count="$(grep -cv '^[[:space:]]*$' "$out" 2>/dev/null || true)"
    first_line="$(grep -m1 -v '^[[:space:]]*$' "$out" 2>/dev/null)"
    if [[ "${nonempty_count:-0}" -eq 1 && "$first_line" =~ ^SKIP([[:space:]]|:|$) ]]; then
      declared_skip=1
    fi
  fi

  if [[ $declared_skip -eq 1 ]]; then
    # Exit 2 + a SKIP line = the check declared itself INAPPLICABLE (an optional
    # binary it needs is absent). Counted as skipped and printed loudly, never as
    # a pass — or as a FAIL when the label is pinned in the must-run list (skip_or_fail):
    # a discovered battery that cannot run must not be indistinguishable
    # from one that ran and passed. The sentinel is the same one
    # core/infra/gitleaks-fire-test.sh and skills/wrap already use, and it is
    # what lets a battery guarded by an optional tool live under core/tests/
    # (inside the guarded surface) instead of being hidden outside discovery.
    reason="$(printf '%s' "$first_line" | sed -E 's/^SKIP[[:space:]]*[:—-]*[[:space:]]*//')"
    skip_or_fail "$label" "${reason:-check declared itself inapplicable}" "$dur"
  elif [[ $rc -eq 0 ]]; then
    printf 'PASS  %s  (%ss)\n' "$label" "$dur"
    passed=$((passed + 1))
  else
    printf 'FAIL  %s\n' "$label"
    # the assertions that failed, which may sit far above the tail
    { grep -E '^ *FAIL ' "$out" || true; } | head -n 10 | sed 's/^/    /'
    tail -n 15 "$out" | sed 's/^/    /'
    failed=$((failed + 1))
  fi
}

run_serial() {
  local i start rc label cmd
  for ((i = 0; i < ${#LABELS[@]}; i++)); do
    resolve_cmd "$i" || continue
    start=$(date +%s)
    # Subshell isolation: the sub-script's set -e / traps / exit stay contained;
    # we only observe its exit status and captured output.
    ( eval "$cmd" ) >"$OUTFILE" 2>&1
    rc=$?
    report_check "$label" "$rc" $(($(date +%s) - start)) "$OUTFILE"
  done
}

# start_job <index> <cmd> — run one check in the background, isolated; `done` appears when it ends
start_job() {
  local dir="$WORK/job-$1" tmp root="${TMPDIR:-/tmp}"
  mkdir -p "$dir/home"
  [[ ! -f "${HOME:-}/.gitconfig" ]] || cp "$HOME/.gitconfig" "$dir/home/.gitconfig"
  # a sibling of the other temp dirs, not nested under WORK: batteries read the depth of TMPDIR
  tmp="$(mktemp -d "${root%/}/va.XXXXXX")" || die_usage "cannot create a job temp dir"
  printf '%s\n' "$tmp" >> "$WORK/job-tmps"
  (
    export TMPDIR="$tmp" HOME="$dir/home"
    [[ -n "$CALLER_LOGS" ]] || export AGENT_LOGS_DIR="$dir/agent-logs"
    [[ -n "$CALLER_WORKERS" ]] || export AGENT_WORKERS_DIR="$dir/agent-workers"
    if [[ -z "$CALLER_SINK" ]]; then
      export AGENT_GATE_SINK_DIR="$dir/gate-sink" AGENT_GATE_SINK_TEST_RUN="$dir/gate-sink"
    fi
    start=$(date +%s)
    ( eval "$2" ) >"$dir/out" 2>&1
    rc=$?
    printf '%s %s\n' "$rc" $(($(date +%s) - start)) >"$dir/done.tmp" && mv "$dir/done.tmp" "$dir/done"
  ) </dev/null &
}

run_parallel() {
  local order seen=" " next=0 total=${#LABELS[@]} i idx label cmd rc dur dir
  local pids=() idxs=() keep_pids keep_idxs
  export TEST_PARTS="${TEST_PARTS:-$JOBS}"
  # pip --user packages must stay importable under the per-job HOME
  PYTHONUSERBASE="${PYTHONUSERBASE:-$(python3 -m site --user-base 2>/dev/null)}"
  [[ -z "$PYTHONUSERBASE" ]] || export PYTHONUSERBASE
  # heaviest first, so a long check does not start last and set the wall time on its own
  order=()
  while read -r idx; do order+=("$idx"); done < <(
    { for label in ${LABELS[@]+"${LABELS[@]}"}; do printf '%s\n' "$label"; done; } \
    | awk -v wfile="$WEIGHTS_FILE" '
        BEGIN {
          while ((getline line < wfile) > 0) {
            if (line ~ /^[ \t]*(#|$)/) continue
            m = split(line, f, /[ \t]+/)
            if (m >= 2 && f[2] ~ /^[0-9]+(\.[0-9]+)?$/) w[f[1]] = f[2] + 0
          }
        }
        { print (($0 in w) ? w[$0] : 1), NR - 1 }' \
    | sort -k1,1nr -k2,2n | awk '{ print $2 }'
  )
  # a line lost or repeated on the way would drop or repeat a check: every index, exactly once
  for idx in ${order[@]+"${order[@]}"}; do seen="$seen$idx "; done
  [[ ${#order[@]} -eq $total ]] || die_usage "cannot order the checks (${#order[@]} of $total)"
  for ((i = 0; i < total; i++)); do
    [[ "$seen" == *" $i "* ]] || die_usage "cannot order the checks (check $i is missing)"
  done
  while [[ $next -lt $total || ${#pids[@]} -gt 0 ]]; do
    while [[ $next -lt $total && ${#pids[@]} -lt $JOBS ]]; do
      idx=${order[$next]}
      next=$((next + 1))
      resolve_cmd "$idx" || continue
      start_job "$idx" "$cmd"
      pids+=("$!")
      idxs+=("$idx")
    done
    sleep 0.2
    keep_pids=()
    keep_idxs=()
    for ((i = 0; i < ${#pids[@]}; i++)); do
      idx=${idxs[$i]}
      dir="$WORK/job-$idx"
      # liveness first, then the marker: a job ending between the two tests is seen next round
      if kill -0 "${pids[$i]}" 2>/dev/null && [[ ! -f "$dir/done" ]]; then
        keep_pids+=("${pids[$i]}")
        keep_idxs+=("$idx")
        continue
      fi
      wait "${pids[$i]}" 2>/dev/null
      rc="" dur=0
      [[ ! -f "$dir/done" ]] || read -r rc dur < "$dir/done"
      [[ "$rc" =~ ^[0-9]+$ ]] || rc=137   # no marker, or an empty one: the job did not end by itself
      report_check "${LABELS[$idx]}" "$rc" "$dur" "$dir/out"
    done
    pids=(${keep_pids[@]+"${keep_pids[@]}"})
    idxs=(${keep_idxs[@]+"${keep_idxs[@]}"})
  done
}

if [[ $JOBS -gt 1 ]]; then run_parallel; else run_serial; fi

# Pinned labels that are not in the check set at all (judged before sharding, see above).
for ml in ${MUST_MISSING[@]+"${MUST_MISSING[@]}"}; do
  printf 'FAIL  %s  (must-run check not found: renamed, moved or deleted? fix the label in %s)\n' \
    "$ml" "$(basename "$MUST_RUN_FILE")"
  failed=$((failed + 1))
  must_failed=$((must_failed + 1))
done

printf '=== verify-all: %d passed, %d failed, %d skipped ===\n' "$passed" "$failed" "$skipped"
if [[ $must_failed -gt 0 ]]; then
  printf 'ERROR: %d must-run check(s) did not run to a PASS under the %s profile — a pinned check may not skip or vanish: install what it needs, or fix %s if the list is stale.\n' \
    "$must_failed" "$PROFILE" "$(basename "$MUST_RUN_FILE")" >&2
fi

# Floor guard: `[[ $failed -eq 0 ]]` is vacuously true when NOTHING ran, which
# would report success on an empty/broken discovery (dir moved, glob returns
# nothing) — the canonical "empty suite reports green" false-signal. Refuse it.
if [[ $((passed + failed + skipped)) -eq 0 ]]; then
  printf 'ERROR: verify-all discovered and ran zero checks — refusing to report success.\n' >&2
  exit 1
fi
# Second floor, same principle one level up: a run where NOTHING actually
# executed — every check skipped — is the same false-signal wearing a different
# tally. It became reachable once discovered checks could skip themselves (a
# host missing several optional binaries, or a sabotaged environment), and
# consumers read a zero exit as "the harness passes its own gates".
if [[ $passed -eq 0 && $skipped -gt 0 ]]; then
  printf 'ERROR: verify-all skipped every check (%d skipped, 0 passed) — nothing was verified, refusing to report success.\n' "$skipped" >&2
  exit 1
fi
[[ $failed -eq 0 ]]
