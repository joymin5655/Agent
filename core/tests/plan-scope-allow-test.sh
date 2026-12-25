#!/usr/bin/env bash
# plan-scope-allow-test.sh — verify core/hooks/plan-scope-allow.py auto-allow accelerator.
#
# Feeds canonical PreToolUse (Write/Edit/MultiEdit) event JSON on stdin and asserts:
#   allow   == permissionDecision "allow" (mode on + plan flag + in-workspace non-risk path)
#   silent  == empty stdout               (every other branch — the hook NEVER denies/asks;
#                                          pass-through leaves the native prompt + other hooks in charge)
#
# Polarity note: this is the harness's first permission-WEAKENING hook, so its fail-open
# direction is SILENCE (keep asking) — the opposite of the deny-gates' fail-open-allow.
#
# The approval path has no override (reader coupled to plan-gate.py's writer, same contract
# as spec-gate.py), so the battery runs a copy of the hooks with that path moved into the
# mktemp workdir. Workspace root is pinned via
# AGENT_PROJECT_DIR to the mktemp workdir; the sink is redirected via
# AGENT_PLAN_ALLOW_SINK so the repo stays clean.
#
# Mode is 3-way since the trust-tier integration: explicit "on" -> active,
# explicit non-"on" -> dark, UNSET -> trust_tier.py decides (personal only).
# AGENT_TRUST_FILE is pinned per scenario ($TRUST_FILE, default nonexistent) so
# the battery never reads the developer's real ~/.agent/trust.list.
#
# Usage: bash core/tests/plan-scope-allow-test.sh
# Exit 0: all pass. Exit 1: one or more failures.
set -u

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

PASS=0
FAIL=0

WORK="$(mktemp -d)"
SINK="$WORK/plan-scope-allow.jsonl"
# The readers take no path override (plan_approval.PLAN_FLAG), so run a COPY of core/hooks
# whose PLAN_FLAG points inside $WORK. The real /tmp/agent-plan-approved.d holds other live
# sessions' approvals and is never touched; the battery asserts that this session id's slot
# in it is absent before and after.
REAL_SLOT="/tmp/agent-plan-approved.d/test"
real_state() { if [[ -e "$REAL_SLOT" || -L "$REAL_SLOT" ]]; then echo present; else echo absent; fi; }
REAL_BEFORE="$(real_state)"
FOLDER="$WORK/plan-flag.d"
FLAG="$FOLDER/test"                 # the slot of the session the events carry
HOOKS_COPY="$WORK/hooks-copy"
cp -R "$REPO_ROOT/core/hooks" "$HOOKS_COPY"
python3 - "$HOOKS_COPY/plan_approval.py" "${FOLDER%.d}" <<'PY' || { echo "FAIL: PLAN_FLAG substitution did not match exactly once"; exit 1; }
import sys
path, flag = sys.argv[1:]
src = open(path).read()
old = 'PLAN_FLAG = "/tmp/agent-plan-approved"'
if src.count(old) != 1:
    raise SystemExit(1)
open(path, "w").write(src.replace(old, 'PLAN_FLAG = "%s"' % flag))
PY
HOOK="$HOOKS_COPY/plan-scope-allow.py"
TRUST_FILE="$WORK/no-trust.list"   # default: nonexistent -> tier fails closed
cleanup() {
  [[ -n "$WORK" && -d "$WORK" ]] && rm -rf "$WORK"
}
trap cleanup EXIT

mkdir -p "$WORK/src" "$WORK/.agent" "$WORK/.git"

# outside-the-workspace dir + a symlink inside pointing out (escape attempt)
OUTSIDE="$(mktemp -d)"
trap 'rm -rf "$OUTSIDE"; cleanup' EXIT
ln -s "$OUTSIDE" "$WORK/src/linkout"

# ---------------------------------------------------------------------------
# event builders + runner
# ---------------------------------------------------------------------------

# evt <tool_name> <file_path>
evt() { printf '{"event":"PreToolUse","session_id":"test","tool_name":"%s","tool_input":{"file_path":"%s"},"cwd":"%s"}' "$1" "$2" "$WORK"; }

# set_flag <present|absent|dir|fifo|symlink|hardlink|foreign>: plant the session's slot in a
# given shape. peer: only another session approved. folder-*: a good record in a bad folder.
set_flag() {
  rm -rf "$FOLDER" "$WORK/folder-target"
  mkdir -m 700 "$FOLDER"
  case "$1" in
    present)  : > "$FLAG" ;;
    dir)      mkdir "$FLAG" ;;
    fifo)     mkfifo "$FLAG" ;;
    symlink)  : > "$WORK/flag-target"; ln -s "$WORK/flag-target" "$FLAG" ;;
    hardlink) : > "$WORK/flag-hl"; ln "$WORK/flag-hl" "$FLAG" ;;
    foreign)  : > "$FLAG"; chown 65534 "$FLAG" ;;
    peer)     : > "$FOLDER/peer" ;;
    folder-writable) : > "$FLAG"; chmod 777 "$FOLDER" ;;
    folder-symlink)  : > "$FLAG"; mv "$FOLDER" "$WORK/folder-target"; ln -s "$WORK/folder-target" "$FOLDER" ;;
    folder-foreign)  : > "$FLAG"; chown 65534 "$FOLDER" ;;
  esac
}

# run <mode: on|off|unset> <flag: present|absent> <json>  -> sets OUT, RC
run() {
  local mode="$1" flagstate="$2" json="$3"
  set_flag "$flagstate"
  if [[ "$mode" == unset ]]; then
    OUT="$(printf '%s' "$json" | ( cd "$WORK" && env -u AGENT_PLAN_ALLOW_MODE \
      AGENT_PROJECT_DIR="$WORK" \
      AGENT_PLAN_ALLOW_SINK="$SINK" \
      AGENT_TRUST_FILE="$TRUST_FILE" \
      AGENT_SESSION_ID=test \
      python3 "$HOOK" ) 2>/dev/null)"
  else
    OUT="$(printf '%s' "$json" | ( cd "$WORK" && env \
      AGENT_PLAN_ALLOW_MODE="$mode" \
      AGENT_PROJECT_DIR="$WORK" \
      AGENT_PLAN_ALLOW_SINK="$SINK" \
      AGENT_TRUST_FILE="$TRUST_FILE" \
      AGENT_SESSION_ID=test \
      python3 "$HOOK" ) 2>/dev/null)"
  fi
  RC=$?
}

classify() {
  if [[ "$OUT" == *'"permissionDecision": "allow"'* || "$OUT" == *'"permissionDecision":"allow"'* ]]; then
    GOT=allow
  elif [[ -z "$OUT" ]]; then
    GOT=silent
  else
    GOT=other
  fi
}

ok()  { echo "  ok   [$1]"; PASS=$((PASS + 1)); }
bad() { echo "  FAIL [$1] $2"; FAIL=$((FAIL + 1)); }

# expect <name> <mode> <flagstate> <tool> <file_path> <allow|silent>
expect() {
  local name="$1" mode="$2" flagstate="$3" tool="$4" fp="$5" want="$6"
  run "$mode" "$flagstate" "$(evt "$tool" "$fp")"
  classify
  if [[ "$GOT" == "$want" && "$RC" -eq 0 ]]; then
    ok "$name (expected=$want)"
  else
    bad "$name" "expected=$want got=$GOT rc=$RC :: $OUT"
  fi
}

assert_rc_zero() { if [[ "$RC" -eq 0 ]]; then ok "$1"; else bad "$1" "expected exit 0, got $RC"; fi; }
assert_empty()   { if [[ -z "$OUT" ]]; then ok "$1"; else bad "$1" "expected empty stdout, got: $OUT"; fi; }
sink_lines()     { [[ -f "$SINK" ]] && wc -l < "$SINK" | tr -d ' ' || echo 0; }

# ---------------------------------------------------------------------------
# scenarios
# ---------------------------------------------------------------------------

echo "=== mode gating: ships dark without env or earned trust ==="
expect "a1-mode-off-silent"        off   present Write "$WORK/src/x.ts" silent
expect "a2-unset-no-trust-silent"  unset present Write "$WORK/src/x.ts" silent

echo
echo "=== flag gating: no approved plan, no acceleration ==="
expect "b1-noflag-silent"          on    absent  Write "$WORK/src/x.ts" silent

echo
echo "=== the allow path: mode on + flag + in-workspace non-risk ==="
expect "c1-write-allows"           on    present Write "$WORK/src/x.ts"      allow
expect "c2-edit-allows"            on    present Edit  "$WORK/src/y.py"      allow
expect "c3-multiedit-allows"       on    present MultiEdit "$WORK/src/z.tsx" allow
expect "c4-relative-inside-allows" on    present Write "src/rel.ts"          allow

echo
echo "=== NEVER-ALLOW screens: risk areas stay with their own guards + native prompt ==="
expect "d1-migration-silent"       on present Write "$WORK/migrations/m.sql"        silent
expect "d2-dotenv-silent"          on present Write "$WORK/.env"                    silent
expect "d3-dotenv-local-silent"    on present Write "$WORK/.env.local"              silent
expect "d4-secrets-silent"         on present Write "$WORK/secrets/k.json"          silent
expect "d5-function-silent"        on present Write "$WORK/functions/pay/index.ts"  silent
expect "d6-billing-silent"         on present Write "$WORK/billing/a.ts"            silent
expect "d7-uppercase-evasion"      on present Write "$WORK/SECRETS/k.json"          silent
expect "d8-auth-dir-silent"        on present Write "$WORK/src/auth/session.py"     silent
expect "d9-auth-file-silent"       on present Write "$WORK/src/login.tsx"           silent
expect "d10-camel-auth-silent"     on present Write "$WORK/src/UserAuth.ts"         silent
expect "d11-author-doc-allows"     on present Write "$WORK/docs/author.md"          allow
expect "d12-author-code-allows"    on present Write "$WORK/src/author.py"           allow
expect "d13-auth-readme-allows"    on present Write "$WORK/src/auth/README.md"      allow
expect "d14-next-route-group-silent" on present Write "$WORK/app/(auth)/page.tsx"   silent
expect "d15-prefixed-auth-dir-silent" on present Write "$WORK/src/user_auth/x.py"    silent
expect "d16-rego-policy-silent"     on present Write "$WORK/policy/auth.rego"        silent
expect "d17-co-author-dir-allows"   on present Write "$WORK/src/co-author/x.py"      allow

echo
echo "=== self-tamper surfaces (incl. session-env injection files) ==="
expect "e1-hook-config-silent"     on present Write "$WORK/.agent/hook-config.yml"       silent
expect "e2-git-dir-silent"         on present Write "$WORK/.git/config"                  silent
expect "e3-claude-settings-silent" on present Write "$WORK/.claude/settings.json"        silent
expect "e4-claude-settings-local"  on present Write "$WORK/.claude/settings.local.json"  silent
expect "e5-envrc-silent"           on present Write "$WORK/.envrc"                       silent
expect "e6-mcp-json-silent"        on present Write "$WORK/.mcp.json"                    silent

echo
echo "=== workspace containment (realpath) ==="
expect "f1-outside-abs-silent"     on present Write "$OUTSIDE/x.ts"          silent
expect "f2-symlink-escape-silent"  on present Write "$WORK/src/linkout/x.ts" silent
expect "f3-dotdot-escape-silent"   on present Write "$WORK/src/../../x.ts"   silent

echo
echo "=== fail-open direction is SILENCE ==="
run on present 'this is not json {['
assert_rc_zero "g1-malformed-stdin-rc0"
assert_empty   "g1-malformed-stdin-silent"
run on present '{"event":"PreToolUse","tool_name":"Write","tool_input":{}}'
assert_rc_zero "g2-missing-filepath-rc0"
assert_empty   "g2-missing-filepath-silent"
run on present '{"event":"PreToolUse","tool_name":"Bash","tool_input":{"command":"ls"}}'
assert_rc_zero "g3-nonedit-tool-rc0"
assert_empty   "g3-nonedit-tool-silent"

echo
echo "=== trust-tier delegation: mode UNSET -> personal workspaces only ==="
PERSONAL_TRUST="$WORK/trust.list"
printf 'path %s\n' "$WORK" > "$PERSONAL_TRUST"
TRUST_FILE="$PERSONAL_TRUST"
expect "i1-unset-personal-allows"        unset present Write "$WORK/src/x.ts" allow
expect "i2-unset-personal-noflag-silent" unset absent  Write "$WORK/src/x.ts" silent
expect "i3-explicit-off-beats-personal"  off   present Write "$WORK/src/x.ts" silent
expect "i4-unset-personal-neverallow"    unset present Write "$WORK/.envrc"   silent
mkdir -p "$WORK/.agent"
echo "collab" > "$WORK/.agent/trust-tier"
expect "i5-repo-downgrade-silent"        unset present Write "$WORK/src/x.ts" silent
rm -f "$WORK/.agent/trust-tier"
EMPTY_TRUST="$WORK/empty-trust.list"
: > "$EMPTY_TRUST"
TRUST_FILE="$EMPTY_TRUST"
echo "personal" > "$WORK/.agent/trust-tier"
expect "i6-repo-marker-cannot-escalate"  unset present Write "$WORK/src/x.ts" silent
rm -f "$WORK/.agent/trust-tier"
TRUST_FILE="$WORK/no-trust.list"

echo
echo "=== telemetry: only real allows hit the sink ==="
rm -f "$SINK"
run on present "$(evt Write "$WORK/src/sinkcase.ts")"
if [[ "$(sink_lines)" == "1" ]]; then ok "h1-allow-writes-one-sink-line"; else bad "h1-allow-writes-one-sink-line" "sink lines=$(sink_lines)"; fi
run on present "$(evt Write "$WORK/migrations/m.sql")"
if [[ "$(sink_lines)" == "1" ]]; then ok "h2-passthrough-writes-none"; else bad "h2-passthrough-writes-none" "sink lines=$(sink_lines)"; fi

echo
echo "=== AG16: only this session's regular, own, single-link file counts as approval ==="
expect "ag16-dir-flag-silent"      on dir      Write "$WORK/src/x.ts" silent
expect "ag16-fifo-flag-silent"     on fifo     Write "$WORK/src/x.ts" silent
expect "ag16-symlink-flag-silent"  on symlink  Write "$WORK/src/x.ts" silent
expect "ag16-hardlink-flag-silent" on hardlink Write "$WORK/src/x.ts" silent
expect "ag16-regular-flag-allows"  on present  Write "$WORK/src/x.ts" allow
expect "peer-approval-silent"      on peer     Write "$WORK/src/x.ts" silent
expect "folder-writable-silent"    on folder-writable Write "$WORK/src/x.ts" silent
expect "folder-symlink-silent"     on folder-symlink  Write "$WORK/src/x.ts" silent
if [[ "$(id -u)" -eq 0 ]]; then
  expect "ag16-foreign-uid-flag-silent" on foreign Write "$WORK/src/x.ts" silent
  expect "folder-foreign-silent" on folder-foreign Write "$WORK/src/x.ts" silent
fi

echo
echo "=== real shared flag untouched ==="
if [[ "$(real_state)" == "$REAL_BEFORE" ]]; then ok "real-flag-state-unchanged"; else bad "real-flag-state-unchanged" "$REAL_BEFORE -> $(real_state)"; fi

echo
echo "=== Results: $PASS passed, $FAIL failed ==="
[[ "$FAIL" -eq 0 ]]
