#!/usr/bin/env bash
# PreToolUse hook — Context-Mode sandbox guard
#
# Catches `ctx_execute` / `ctx_execute_file` / `ctx_batch_execute` MCP tool calls
# (from the Context-Mode plugin) whose nested code or commands attempt:
#   - R4-protected resources (production DB, deploy, edge functions)
#   - Direct secrets/ path reference
#   - source / .  on .env files
#   - Production secret env var dereference
#
# These plugin tools run in a permissive sandbox that bypasses Bash matchers,
# so a separate guard is required.
#
# Wire under its OWN PreToolUse entry (not "*": that spawned bash + jq on every tool call), with
# matcher mcp__.*context[-_]mode__ctx_(batch_)?execute(_file)?  — an unanchored regex over the MCP
# tool name, so plugin-prefixed names (mcp__plugin_<plugin>_<server>__<tool>) match too. The case
# below stays the authoritative filter; the matcher only decides whether this script is spawned.
# See hooks/hooks.json and adapters/claude-code/settings.json.template (kept identical).

set -e

INPUT="$(cat)"

if ! command -v jq >/dev/null 2>&1; then
  echo "context-mode-guard: jq unavailable — skipped." >&2
  exit 0
fi

# shellcheck source=event_decode.sh
source "$(dirname "${BASH_SOURCE[0]}")/event_decode.sh"
decode_event_input context-mode-guard.sh deny

TOOL_NAME=$(printf '%s' "$INPUT" | jq -r '.tool_name // .tool // ""')

# Match only the 3 sandbox-execute tools (other context-mode tools are read-only / safe)
TARGET=""
STATEMENTS=""  # TARGET with the code on lines of its own, where it is not already
case "$TOOL_NAME" in
  *context-mode__ctx_execute|*context_mode__ctx_execute)
    TARGET=$(printf '%s' "$INPUT" | jq -r '.tool_input.code // ""')
    ;;
  *context-mode__ctx_execute_file|*context_mode__ctx_execute_file)
    TARGET=$(printf '%s' "$INPUT" | jq -r '"\(.tool_input.path // "") \(.tool_input.code // "")"')
    STATEMENTS=$(printf '%s' "$INPUT" | jq -r '"\(.tool_input.path // "")\n\(.tool_input.code // "")"')
    ;;
  *context-mode__ctx_batch_execute|*context_mode__ctx_batch_execute)
    TARGET=$(printf '%s' "$INPUT" | jq -r '[.tool_input.commands[]?.command // ""] | join(" || ")')
    ;;
  *)
    exit 0
    ;;
esac

if [[ -z "$TARGET" ]]; then
  exit 0
fi

# Production secrets by environment variable name, and the spellings that read one: $NAME, ${NAME}
# (with a default, a slice or a trim too), Python os.environ["NAME"] / .get("NAME") / os.getenv("NAME"),
# JavaScript process.env.NAME / process.env["NAME"]. Not a read: ${NAME:+set} (is it set), ${#NAME} (its
# length), a longer name that starts with NAME, code that assigns the variable, and what
# strip_non_reads takes out. Not seen: a name built at run time, a call split over lines inside its
# brackets, os.environ.pop("NAME"), and code that takes the whole environment (const { NAME } = process.env).
ENV_NAME='(AWS_SECRET_ACCESS_KEY|GCP_SERVICE_ACCOUNT_KEY|CLOUDFLARE_API_TOKEN|ANTHROPIC_API_KEY|OPENAI_API_KEY|STRIPE_SECRET_KEY|GITHUB_TOKEN|SUPABASE_SERVICE_ROLE_KEY)'
ENV_QUOTED="[[:space:]]*[\"'\`]${ENV_NAME}[\"'\`]"
ENV_INDEX='\['"${ENV_QUOTED}"'[[:space:]]*\]'
NOT_ASSIGNED='([^A-Za-z0-9_$=[:space:]]|==|$|[[:space:]]+([^=[:space:]]|==|$))'
ENV_READ='\$'"${ENV_NAME}"
ENV_READ+='|\$\{'"${ENV_NAME}"'([^A-Za-z0-9_+:]|:[^+])'
ENV_READ+="|environ[[:space:]]*${ENV_INDEX}${NOT_ASSIGNED}"
ENV_READ+='|(environ[[:space:]]*\.[[:space:]]*get|getenv)[[:space:]]*\('"${ENV_QUOTED}"
ENV_READ+='|process\.env\??\.'"${ENV_NAME}${NOT_ASSIGNED}"
ENV_READ+='|process\.env(\?\.)?'"${ENV_INDEX}${NOT_ASSIGNED}"

# strip_non_reads <code>: the code without the statements that name a variable and give its value to nobody:
#   : "${A:?}" "${B:?why}"            the `:` command that checks variables are set (a message with an
#                                     expansion in it stays: it is printed)
#   del os.environ["A"], delete process.env.A
#   os.environ["A"]: str = "x"        an annotated assignment
#   process.env.A ??= "x"             (||=, &&=) as a statement; inside an expression its value is read
# Lines that end in a backslash are joined first. On a sed failure the code comes back whole.
COMMAND_WORD='(^|[;&|({`])[[:space:]]*((then|do|else|elif|if|while|until|!)[[:space:]]+)*'
REQUIRED_CHECK='"?\$\{[A-Za-z_][A-Za-z0-9_]*:?\?[^}$`]*\}"?[[:space:]]*'
ANY_INDEX="\\[[[:space:]]*[\"'\`][A-Za-z0-9_]+[\"'\`][[:space:]]*\\]"
PY_VARIABLE='(os[[:space:]]*\.[[:space:]]*)?environ[[:space:]]*'"$ANY_INDEX"
JS_VARIABLE='process\.env(\.[A-Za-z_][A-Za-z0-9_]*|'"$ANY_INDEX"')'
strip_non_reads() {
  printf '%s\n' "$1" | LC_ALL=C sed -E \
    -e ':join' -e '/\\$/{' -e '$!{' -e 'N' -e 's/\\\n/ /' -e 'b join' -e '}' -e '}' \
    -e "s/${COMMAND_WORD}:[[:space:]]+(${REQUIRED_CHECK})+/\\1 /g" \
    -e "s/(^|[^A-Za-z0-9_.])del[[:space:]]+${PY_VARIABLE}([[:space:]]*,[[:space:]]*${PY_VARIABLE})*/\\1 /g" \
    -e "s/(^|[^A-Za-z0-9_.\$])delete[[:space:]]+${JS_VARIABLE}/\\1 /g" \
    -e "s/(^|;)[[:space:]]*${PY_VARIABLE}[[:space:]]*:[[:space:]]*[A-Za-z_][]A-Za-z0-9_.[]*[[:space:]]*=([^=]|\$)/\\1 /g" \
    -e "s/(^|[;)}]|(^|[^\$])\\{)[[:space:]]*${JS_VARIABLE}[[:space:]]*(\\?\\?|\\|\\||&&)=/\\1 /g" \
    2>/dev/null || printf '%s\n' "$1"
}

REASON=""
if echo "$TARGET" | grep -qE '(^|[;&|`(])\s*(npx|pnpm|npm exec)?\s*(supabase|prisma|knex)\s+(db\s+push|migration\s+(up|apply)|migrate\s+(up|deploy))'; then
  REASON="R4 production-db (DB migration command)"
elif echo "$TARGET" | grep -qE '(alembic\s+upgrade|django-admin\s+migrate|rails\s+db:migrate)'; then
  REASON="R4 production-db (DB migration command)"
elif echo "$TARGET" | grep -qE '(supabase|firebase|vercel|netlify)\s+functions?\s+(deploy|publish)'; then
  REASON="R4 edge-function-deploy (serverless function deploy)"
elif echo "$TARGET" | grep -qE '(wrangler\s+(pages|workers)\s+deploy|fly\s+deploy|vercel\s+--prod|netlify\s+deploy\s+--prod|gh\s+workflow\s+run\s+[^ ]*deploy)'; then
  REASON="R4 production-deploy (production deploy command)"
elif echo "$TARGET" | grep -qE "(^|[[:space:]/=\"'])secrets/"; then
  REASON="secrets/ path reference"
elif echo "$TARGET" | grep -qE '(\.\s|source\s)[^|;&]*(/\.env(\.|$|\s)|\.env\b)'; then
  REASON="source .env (token plaintext exposure risk)"
elif echo "$TARGET" | grep -qE "$ENV_READ" && strip_non_reads "${STATEMENTS:-$TARGET}" | grep -qE "$ENV_READ"; then
  REASON="production secret env var reference"
fi

if [[ -z "$REASON" ]]; then
  exit 0
fi

TARGET_PREVIEW=$(printf '%s' "$TARGET" | head -c 200)
TRUNC_MARKER=""
if [[ "${#TARGET}" -gt 200 ]]; then
  TRUNC_MARKER="...(truncated)"
fi

ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"

log_violation() {
  local guard="$1" reason="$2" decision="$3"
  local log_dir="${AGENT_GATE_SINK_DIR:-$ROOT/.agent/logs}"
  local log_file="$log_dir/security-violations.jsonl"
  mkdir -p "$log_dir" 2>/dev/null || return 0
  local origin="${AGENT_LOG_ORIGIN:-session}"
  origin="${origin//[^A-Za-z0-9_.-]/}"
  local ts
  ts=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
  local sid="${AGENT_SESSION_ID:-main}"
  local repro="false"
  case "${AGENT_REPRODUCE_TEST:-}" in 1|true|TRUE|True) repro="true" ;; esac
  printf '{"ts":"%s","guard":"%s","hook":"context-mode-guard.sh","tool":"%s","reason":%s,"session_id":"%s","decision":"%s","reproduce_test":%s,"origin":"%s","schema_version":"2.0.0"}\n' \
    "$ts" "$guard" "$TOOL_NAME" "$(printf '%s' "$reason" | python3 -I -c 'import sys,json; print(json.dumps(sys.stdin.read()))' 2>/dev/null || echo "\"$reason\"")" "$sid" "$decision" "$repro" "$origin" \
    >> "$log_file" 2>/dev/null || true
}

# Decision: §2 Secret = deny; R4 production-data / deploy = ask (user confirms)
case "$REASON" in
  *production-db*|*production-deploy*) GUARD=production-data; DECISION="ask" ;;
  *edge-function-deploy*) GUARD=deploy; DECISION="ask" ;;
  *) GUARD=secrets; DECISION="deny" ;;
esac
log_violation "$GUARD" "$REASON" "$DECISION"

DENY_MSG="Context-Mode sandbox guard BLOCK: $REASON
  tool_name = $TOOL_NAME
  target    = ${TARGET_PREVIEW}${TRUNC_MARKER}

Context-Mode 'permissive' sandbox would otherwise bypass R4 mutex / secrets policy.
Use the dedicated path:
  - For shared resources: core/infra/agent-session.sh claim <resource> + direct Bash
  - For secrets inspection: length inventory only (awk -F=), never source/cat

See rules/policy/security-guards.md and docs/hook-protocol.md."

# Render into a variable first so a failed render leaves no partial output; on failure (or no
# python3) print the same decision through the shared hook_emit_decision (same JSON shape) with a
# short ASCII reason that still names the rule: the block must never be lost.
render_decision() {
  python3 -I - "$1" "$2" <<'PY'
import json, sys
reason = sys.argv[1].encode("utf-8", "surrogateescape").decode("utf-8", "replace")
decision = sys.argv[2]
print(json.dumps({
    "hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": decision,
        "permissionDecisionReason": reason,
    }
}, ensure_ascii=False))
PY
}

if RENDERED=$(render_decision "$DENY_MSG" "$DECISION" 2>/dev/null); then
  printf '%s\n' "$RENDERED"
else
  hook_emit_decision "$DECISION" "Context-Mode sandbox guard BLOCK: $REASON (message rendering failed)"
fi
