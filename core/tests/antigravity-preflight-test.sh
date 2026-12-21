#!/usr/bin/env bash
# antigravity-preflight-test.sh — contract battery for adapters/antigravity/antigravity-preflight.sh.
#
# Every case drives a STUBBED worker on PATH and a FIXTURE registry via
# AGENT_BACKENDS_FILE — zero paid calls. The stub is named after the fixture
# registry's own cmd[0] (antigravity-worker), so the probe's registry->argv
# resolution is exercised for real. The stub speaks the worker's contract:
# agy's --output-format json envelope on stdout, exit 9 for a soft-denied tool
# call, exit 10 for a non-SUCCESS / unparseable envelope.
#
# Usage: bash core/tests/antigravity-preflight-test.sh
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && cd .. && pwd)"
PROBE="$REPO_ROOT/adapters/antigravity/antigravity-preflight.sh"
TOKEN="ANTIGRAVITY-PREFLIGHT-OK-7d3f1a"

PASS=0
FAIL=0
check() {
  local name="$1" want="$2" got="$3"
  if [[ "$want" == "$got" ]]; then echo "  ok   [$name] (exit $got)"; PASS=$((PASS + 1))
  else echo "  FAIL [$name] expected exit $want, got $got"; FAIL=$((FAIL + 1)); fi
}

command -v jq >/dev/null 2>&1 || { echo "SKIP: jq not installed (the probe resolves its argv from the registry with jq)"; exit 2; }

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT INT TERM
STUB_DIR="$TMP/bin"
mkdir -p "$STUB_DIR"
export PATH="$STUB_DIR:$PATH"

REG="$TMP/backends.json"
cat > "$REG" <<'JSON'
{ "version": 2, "roles": {},
  "backends": { "gemini": { "vendor": "google", "enabled": true,
    "cmd": ["antigravity-worker"], "tier_args": {"MID": ["--tier","mid"]},
    "preflight": ["antigravity-preflight"] } } }
JSON

mk_stub() {  # mk_stub <body>
  cat > "$STUB_DIR/antigravity-worker" <<STUB
#!/usr/bin/env bash
$1
STUB
  chmod +x "$STUB_DIR/antigravity-worker"
}

echo "=== registry/lane refusals (exit 7 / 1) ==="
AGENT_BACKENDS_FILE="$TMP/nope.json" bash "$PROBE" gemini >/dev/null 2>&1
check "missing-registry-refuses-7" 7 $?
AGENT_BACKENDS_FILE="$REG" bash "$PROBE" no-such-lane >/dev/null 2>&1
check "unknown-lane-refuses-7" 7 $?
rm -f "$STUB_DIR/antigravity-worker"
# Deterministic PATH: the host may have a real ~/bin/antigravity-worker symlink.
PATH="$STUB_DIR:$(dirname "$(command -v jq)"):/usr/bin:/bin" AGENT_BACKENDS_FILE="$REG" bash "$PROBE" gemini >/dev/null 2>&1
check "cmd0-not-on-path-exits-1" 1 $?

echo
echo "=== probe outcomes over the worker's JSON envelope ==="
mk_stub "{ printf 'argv:'; printf ' %q' \"\$@\"; printf '\n'; } >> '$TMP/argv'; cat > /dev/null
printf '{\"status\":\"SUCCESS\",\"response\":\"$TOKEN\\\\n\"}\n'"
AGENT_BACKENDS_FILE="$REG" bash "$PROBE" gemini >/dev/null 2>&1
check "success-envelope-with-token-passes-0" 0 $?
grep -q -- '--tier mid' "$TMP/argv" 2>/dev/null; check "probe-rides-cheapest-tier-argv" 0 $?

# Soft-deny: agy exits 0 but a tool approval could not be obtained; the worker
# reports it as exit 9. The lane is reported absent, not healthy.
mk_stub "cat > /dev/null
printf '{\"status\":\"SUCCESS\",\"response\":\"$TOKEN\"}\n'
echo 'antigravity-worker: agy soft-denied a tool call' >&2; exit 9"
AGENT_BACKENDS_FILE="$REG" bash "$PROBE" gemini >/dev/null 2>&1
check "soft-deny-reports-absent-8" 8 $?

mk_stub "cat > /dev/null; printf '{\"status\":\"ERROR\",\"error\":\"boom\"}\n'; exit 10"
AGENT_BACKENDS_FILE="$REG" bash "$PROBE" gemini >/dev/null 2>&1
check "non-success-status-refuses-5" 5 $?

mk_stub "cat > /dev/null; printf '{\"status\":\"SUCCESS\",\"response\":\"hello, how can I help?\"}\n'"
AGENT_BACKENDS_FILE="$REG" bash "$PROBE" gemini >/dev/null 2>&1
check "no-token-in-response-refuses-5" 5 $?

# An error path that echoes the prompt carries the token outside .response —
# that is not proof of inference.
mk_stub "cat > /dev/null; printf '{\"status\":\"SUCCESS\",\"response\":\"hi\"}\n'
echo 'echo of prompt: $TOKEN' >&2"
AGENT_BACKENDS_FILE="$REG" bash "$PROBE" gemini >/dev/null 2>&1
check "token-only-on-stderr-refuses-5" 5 $?

mk_stub "cat > /dev/null; echo 'Error: authentication required' >&2; exit 1"
AGENT_BACKENDS_FILE="$REG" bash "$PROBE" gemini >/dev/null 2>&1
check "authentication-required-refuses-3" 3 $?

mk_stub "cat > /dev/null; echo 'Error: 401 UNAUTHENTICATED'; exit 0"
AGENT_BACKENDS_FILE="$REG" bash "$PROBE" gemini >/dev/null 2>&1
check "auth-error-text-refuses-3-even-on-exit-0" 3 $?

mk_stub "cat > /dev/null; sleep 30"
AGENT_BACKENDS_FILE="$REG" ANTIGRAVITY_PREFLIGHT_TIMEOUT_S=2 bash "$PROBE" gemini >/dev/null 2>&1
check "hung-probe-times-out-4" 4 $?

echo
echo "=== integration: REAL worker behind the REAL probe, Argon tiers file ==="
# The worker refuses an Argon id in the tiers file (exit 2) before agy is ever invoked; the
# probe reports that as "state unknown" (exit 5, "probe exited 2"). The agy stub's record
# must stay empty — no Google call, no metered call.
INT_BIN="$TMP/intbin"; mkdir -p "$INT_BIN"
ln -sf "$REPO_ROOT/adapters/antigravity/antigravity-worker.sh" "$INT_BIN/antigravity-worker"
AGY_REC="$TMP/agy-record"; : > "$AGY_REC"
cat > "$INT_BIN/agy" <<AGYSTUB
#!/usr/bin/env bash
printf 'agy invoked\n' >> "$AGY_REC"
printf '{"status":"SUCCESS","response":"$TOKEN"}\n'
AGYSTUB
chmod +x "$INT_BIN/agy"
ARGON_TIERS="$TMP/argon-tiers.json"
echo '{ "model": "gemini-3.8-flash-medium", "tiers": { "MID": [], "TOP": ["--model", "gemini-4-argon-high"] } }' > "$ARGON_TIERS"
int_out="$(PATH="$INT_BIN:$PATH" ANTIGRAVITY_TIERS_FILE="$ARGON_TIERS" AGENT_BACKENDS_FILE="$REG" bash "$PROBE" gemini 2>&1)"
check "argon-tiers-file-preflight-refuses-5" 5 $?
printf '%s' "$int_out" | grep -q 'probe exited 2'; check "argon-tiers-file-preflight-says-probe-exited-2" 0 $?
[[ ! -s "$AGY_REC" ]]; check "argon-tiers-file-agy-never-invoked" 0 $?

echo
echo "=== integration: REAL worker, model id shape (gemini-<ver>-<name>-<effort>) ==="
# The accept path runs the real worker to exit 0, and the worker fails closed (exit 7) where
# sandbox-exec is absent (e.g. Linux CI). The accepted shapes are covered there by the
# model-shape tests in antigravity-worker-test.sh, which stub sandbox-exec.
if command -v sandbox-exec >/dev/null 2>&1; then
  for m in gemini-4-hydrogen-low gemini-4-hydrogen-medium gemini-4-hydrogen-high gemini-4-hydrogen-xhigh; do
    jq -n --arg m "$m" '{model:$m, tiers:{MID:[]}}' > "$TMP/shape-tiers.json"
    PATH="$INT_BIN:$PATH" ANTIGRAVITY_TIERS_FILE="$TMP/shape-tiers.json" AGENT_BACKENDS_FILE="$REG" bash "$PROBE" gemini >/dev/null 2>&1
    check "model-shape-accepts-$m-0" 0 $?
  done
else
  echo "  skip [model-shape-accepts] sandbox-exec not available; covered by antigravity-worker-test.sh"
fi
for m in gemini-4-hydrogen-ultra Gemini-4-hydrogen-high 'gemini-4-hydrogen-high;rm' gemini--high; do
  jq -n --arg m "$m" '{model:$m, tiers:{MID:[]}}' > "$TMP/shape-tiers.json"
  : > "$AGY_REC"
  PATH="$INT_BIN:$PATH" ANTIGRAVITY_TIERS_FILE="$TMP/shape-tiers.json" AGENT_BACKENDS_FILE="$REG" bash "$PROBE" gemini >/dev/null 2>&1
  check "model-shape-rejects-[$m]-5" 5 $?
  [[ ! -s "$AGY_REC" ]]; check "model-shape-rejects-[$m]-agy-never-invoked" 0 $?
done

echo
echo "=== AGENT_WORKER_ACCOUNT rides from the probe's environment into the worker ==="
# call-worker sets it only on the candidate the usage policy gave an account; the probe runs the
# worker with the inherited environment, so it reaches the worker with no change to the probe.
mk_stub "cat > /dev/null
printf '%s\n' \"\${AGENT_WORKER_ACCOUNT-<unset>}\" >> '$TMP/acct-seen'
printf '{\"status\":\"SUCCESS\",\"response\":\"$TOKEN\"}\n'"
: > "$TMP/acct-seen"
env AGENT_WORKER_ACCOUNT=second AGENT_BACKENDS_FILE="$REG" bash "$PROBE" gemini >/dev/null 2>&1
check "account-probe-passes-0" 0 $?
seen_ok=1; [[ "$(cat "$TMP/acct-seen")" == "second" ]] && seen_ok=0
check "account-reaches-the-worker" 0 "$seen_ok"
: > "$TMP/acct-seen"
env -u AGENT_WORKER_ACCOUNT AGENT_BACKENDS_FILE="$REG" bash "$PROBE" gemini >/dev/null 2>&1
seen_ok=1; [[ "$(cat "$TMP/acct-seen")" == "<unset>" ]] && seen_ok=0
check "no-account-set-none-seen" 0 "$seen_ok"
# The real worker behind the real probe: an account its accounts file does not list is refused
# (exit 2 -> probe exit 5) before agy starts. Temp HOME, so no real account file is read.
rm -f "$STUB_DIR/antigravity-worker"
PFHOME="$TMP/pfhome"; mkdir -p "$PFHOME/.agent"
printf '{"accounts":[{"name":"main"}]}' > "$PFHOME/.agent/antigravity-accounts.json"
chmod 600 "$PFHOME/.agent/antigravity-accounts.json"
: > "$AGY_REC"
acct_out="$(PATH="$INT_BIN:$PATH" HOME="$PFHOME" AGENT_WORKER_ACCOUNT=third AGENT_BACKENDS_FILE="$REG" bash "$PROBE" gemini 2>&1)"
check "account-unlisted-real-worker-refuses-5" 5 $?
printf '%s' "$acct_out" | grep -q "account 'third' is not listed"; check "account-unlisted-reason-reaches-the-probe-output" 0 $?
seen_ok=1; [[ ! -s "$AGY_REC" ]] && seen_ok=0
check "account-unlisted-agy-never-invoked" 0 "$seen_ok"

# call-worker SIGKILLs the preflight after the registry's preflight_timeout_s; it must sit above
# the probe's own default limit so the probe's own time-out (clean exit 4) wins
probe_default="$(grep -o 'ANTIGRAVITY_PREFLIGHT_TIMEOUT_S:-[0-9]*' "$PROBE" | head -n 1 | grep -o '[0-9]*$')"
reg_limit="$(jq -r '.backends.gemini.preflight_timeout_s // empty' "$REPO_ROOT/core/infra/backends.json")"
limit_ok=1
[[ -n "$probe_default" && -n "$reg_limit" && "$reg_limit" -ge $((probe_default + 20)) ]] && limit_ok=0
check "registry-preflight-limit-at-least-probe-default-plus-20" 0 "$limit_ok"

echo
echo "=== Results: $PASS passed, $FAIL failed ==="
[[ "$FAIL" -eq 0 ]]
