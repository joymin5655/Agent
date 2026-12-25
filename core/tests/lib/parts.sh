# shellcheck shell=bash
# parts.sh — run one battery as TEST_PARTS side-by-side processes. Sourced by a battery; not a
# check itself (verify-all discovers core/tests/*.sh only, not this subdirectory).
#
# Every part runs the whole script, so fixtures and setup are shared by construction; a case
# helper calls `part_mine` and returns early when the case belongs to another part. Cases are
# dealt round-robin by call order, so each runs in exactly one part. With TEST_PARTS unset or 1
# nothing changes.
#
# Contract for the battery:
#   source lib/parts.sh; run_in_parts "${BASH_SOURCE[0]}"     # before any fixture
#   part_mine || return 0                                     # first line of each case helper
#   part_report "$PASS" "$FAIL"                               # just before its final tally
PART_K=1
PART_N=1
PART_CASES=0
PART_OUT=""
if [[ -n "${TEST_PART:-}" ]]; then
  PART_K="${TEST_PART%/*}"
  PART_N="${TEST_PART#*/}"
  PART_OUT="${TEST_PART_OUT:-}"
  unset TEST_PART TEST_PART_OUT   # a battery started from inside a part is a whole run
fi

# part_mine — count one case; true when it is this part's
part_mine() {
  PART_CASES=$((PART_CASES + 1))
  (( (PART_CASES - 1) % PART_N == PART_K - 1 ))
}

# part_first — true in exactly one part, for assertions written inline rather than in a helper
part_first() { [[ $PART_K -eq 1 ]]; }

# part_report <pass> <fail> — inside a part: hand the counts to the parent and stop
part_report() {
  [[ -n "$PART_OUT" ]] || return 0
  printf '%s %s %s\n' "$1" "$2" "$PART_CASES" > "$PART_OUT"
  [[ "$2" -eq 0 ]]
  exit
}

# run_in_parts <script> — in the parent: run the parts, print their output in part order, sum the
# tallies and exit. A part that ends without a tally, that ends badly although its tally names no
# failure, or that counted a different number of cases than the others is a failure: in each case
# something may not have run.
run_in_parts() {
  local script="$1" n="${TEST_PARTS:-1}" dir k pid rc pass=0 fail=0 p f c cases=""
  local pids=()
  [[ -z "$PART_OUT" && "$n" =~ ^[0-9]+$ && "$n" -gt 1 ]] || return 0
  dir="$(mktemp -d)" || exit 1
  for ((k = 1; k <= n; k++)); do
    TEST_PART="$k/$n" TEST_PART_OUT="$dir/$k.tally" bash "$script" > "$dir/$k.out" 2>&1 &
    pids+=("$!")
  done
  k=0
  for pid in "${pids[@]}"; do
    k=$((k + 1))
    rc=0
    wait "$pid" || rc=$?
    printf -- '--- part %d/%d ---\n' "$k" "$n"
    cat "$dir/$k.out"
    if ! read -r p f c < "$dir/$k.tally" 2>/dev/null; then
      printf '  FAIL [part %d/%d] ended without a tally (exit %d)\n' "$k" "$n" "$rc" | tee -a "$dir/broken.out"
      fail=$((fail + 1))
      continue
    fi
    pass=$((pass + p))
    fail=$((fail + f))
    if [[ $rc -ne 0 && $f -eq 0 ]]; then
      printf '  FAIL [part %d/%d] reported no failure but ended with exit %d\n' "$k" "$n" "$rc" | tee -a "$dir/broken.out"
      fail=$((fail + 1))
    fi
    if [[ -n "$cases" && "$c" != "$cases" ]]; then
      printf '  FAIL [part %d/%d] counted %s cases, another part %s\n' "$k" "$n" "$c" "$cases" | tee -a "$dir/broken.out"
      fail=$((fail + 1))
    fi
    cases="$c"
  done
  echo
  # repeat the failures last: verify-all shows only the tail of a failing check
  if [[ $fail -gt 0 ]]; then
    cat "$dir"/*.out | grep -E '^ *FAIL' || true
  fi
  rm -rf "$dir"
  printf '=== Results: %d passed, %d failed ===\n' "$pass" "$fail"
  [[ $fail -eq 0 ]]
  exit
}
