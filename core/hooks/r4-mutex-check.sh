#!/usr/bin/env bash
# PreToolUse hook — R4 resource mutex
#
# When multiple AI sessions run in parallel (Claude in worktree A, Codex in worktree B,
# Gemini in worktree C), they can't all hold a write-lock on the same shared resource
# (production database, serverless function deploy, production deploy command).
#
# This hook checks the central lock file (.agent/locks/active-sessions.json) and returns
# `ask` if a different session has claimed the resource the current tool call targets.
#
# Wire into your AI's PreToolUse with matcher "Bash|mcp__.*" (the only tools it inspects; see adapters/<ai>/settings.template).
#
# Resource categories (built-in defaults — extended, never replaced, by .agent/hook-config.yml|json
# `resources.<name>.triggers`; see the config step below):
#   - production-db      DB migration / direct SQL on production
#   - edge-function-deploy  Serverless function deploy
#   - production-deploy  Frontend/backend production deploy
#
# Hook protocol: reads canonical event JSON from stdin, writes decision JSON
# (ask) to stdout when a different session owns the resource, or empty stdout
# (allow) otherwise. Exit always 0.

set -e

INPUT="$(cat)"

if ! command -v jq >/dev/null 2>&1; then
  echo "R4 reminder: jq unavailable — mutex check skipped. Install with: brew install jq" >&2
  exit 0
fi

# Every Bash and MCP call pays for this hook, so its usual path (no shared resource named) starts one jq
# and one git and nothing else: paths are split with parameter expansion, and the patterns below run
# only when a word they need is in the command.
_R4_DIR="${BASH_SOURCE[0]%/*}"
[[ "$_R4_DIR" != "${BASH_SOURCE[0]}" ]] || _R4_DIR=.
# shellcheck source=event_decode.sh
source "$_R4_DIR/event_decode.sh"

# r4_read_event: event name, tool name and command from $INPUT, in one jq. Fails (on the same condition
# as the check in decode_event_input) when jq rejects the event or it is not shaped like one.
HOOK_EVENT="" TOOL_NAME="" COMMAND=""
r4_read_event() {
  local fields
  fields=$(printf '%s' "$INPUT" | jq -r '
    if type == "object" and ((.tool_input | type) as $t | $t == "object" or $t == "null")
    then ((.hook_event_name // .event // ""), (.tool_name // .tool // "") | tostring | split("\n") | join(" ")),
         (.tool_input.command // "")
    else error("not an event") end' 2>/dev/null) || return 1
  HOOK_EVENT="${fields%%$'\n'*}"
  fields="${fields#"$HOOK_EVENT"}"
  fields="${fields#$'\n'}"
  TOOL_NAME="${fields%%$'\n'*}"
  fields="${fields#"$TOOL_NAME"}"
  COMMAND="${fields#$'\n'}"
}
if ! r4_read_event; then
  decode_event_input r4-mutex-check.sh ask   # rewrites $INPUT into something jq accepts, or asks and exits
  r4_read_event
fi

# ---------------------------------------------------------------------------
# Resolve canonical repo root (handles worktrees) — needed both by the
# WorktreeCreate/WorktreeRemove branch below and by the resource-lock path.
# ---------------------------------------------------------------------------
resolve_canonical_root() {
  local common_dir root
  if common_dir="$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null)"; then
    if [[ "${common_dir##*/}" == ".git" ]]; then
      root="${common_dir%/*}"
      root="${root:-/}"
    else
      root="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
    fi
    (cd "$root" 2>/dev/null && pwd -P) && return 0
  fi
  git rev-parse --show-toplevel 2>/dev/null || pwd -P
}

ROOT="$(resolve_canonical_root)"
WORKTREES_DIR="$ROOT/.worktrees"
LOCK_FILE="$ROOT/.agent/locks/active-sessions.json"

# ---------------------------------------------------------------------------
# Resolve current session ID — shared by WorktreeCreate/WorktreeRemove
# registration and the resource-mutex path below.
# ---------------------------------------------------------------------------
resolve_session_id() {
  local sid=""
  if [[ -n "${AGENT_SESSION_ID:-}" ]]; then
    sid="$AGENT_SESSION_ID"
  fi
  if [[ -z "$sid" ]]; then
    local cwd wt_rel wt_name
    cwd="$(pwd -P)"
    if [[ "$cwd" == "$WORKTREES_DIR"/* ]]; then
      wt_rel="${cwd#"$WORKTREES_DIR"/}"
      wt_name="${wt_rel%%/*}"
      if [[ "$wt_name" =~ ^(claude|codex|gemini)-(.+)$ ]]; then
        sid="${BASH_REMATCH[1]}-wt-${BASH_REMATCH[2]}"
      fi
    fi
  fi
  if [[ -z "$sid" ]]; then
    sid="${AGENT:-claude}-main"
  fi
  echo "$sid"
}

case "$HOOK_EVENT" in
  WorktreeCreate|WorktreeRemove)
    # NOT wired in hooks/hooks.json or settings.json.template: Claude Code treats
    # a WorktreeCreate hook as a replacement for git's worktree creation (it must
    # print the new path), so this observer branch would break every worktree.
    # Kept as tested logic — docs/hook-protocol.md §12.
    # Register/release the worktree as a session-held resource in the SAME
    # lock file the resource-mutex path below reads (.agent/locks/active-sessions.json,
    # shared_resource_locks map) — reuses the existing R4 mechanism rather than
    # inventing a second lock store. Probe stdin keys defensively: the Claude
    # docs (2026-09-26) don't pin an exact field name for the worktree path, so
    # try path / worktree_path / name / branch in that order, first hit wins.
    # Per docs/hook-protocol.md these events are observation-only — NEVER emit
    # a decision (empty stdout always), exit 0 always.
    WT_PATH=$(printf '%s' "$INPUT" | jq -r '.path // .worktree_path // .name // .branch // ""' 2>/dev/null) || WT_PATH=""
    if [[ -z "$WT_PATH" ]]; then
      exit 0
    fi
    RESOURCE="worktree:${WT_PATH}"
    SESSION_ID="$(resolve_session_id)"
    mkdir -p "$(dirname "$LOCK_FILE")" 2>/dev/null || true
    # Delegate the write to agent-session.sh claim/release: its update_lock()
    # runs under the shared stable Python transaction lock, so concurrent events
    # cannot lose each other's update (an inline jq+mv here would race).
    # Same canonical root => same lock file. A 1s mutex budget keeps a busy
    # lock from stalling the hook; claim exits 1 when another session owns the
    # worktree, which is not our problem to decide here (observation only).
    SESSION_SH="$(cd "$(dirname "${BASH_SOURCE[0]}")/../infra" && pwd)/agent-session.sh"
    if [[ -x "$SESSION_SH" ]]; then
      if [[ "$HOOK_EVENT" == "WorktreeCreate" ]]; then
        AGENT_SESSION_ID="$SESSION_ID" AGENT_SESSION_MUTEX_TIMEOUT=1 \
          "$SESSION_SH" claim "$RESOURCE" >/dev/null 2>&1 || true
      else
        AGENT_SESSION_ID="$SESSION_ID" AGENT_SESSION_MUTEX_TIMEOUT=1 \
          "$SESSION_SH" release "$RESOURCE" >/dev/null 2>&1 || true
      fi
    fi
    exit 0
    ;;
esac

# ---------------------------------------------------------------------------
# Resource detection — match tool call to a known shared resource.
# Built-in patterns first; a project can ADD triggers for its own resources (below).
# ---------------------------------------------------------------------------
RESOURCE=""

# r4_names_tool: the command holds a word that every Bash pattern below needs one of. Long text skips the
# search and goes to the patterns: past that length bash 3.2 is slower than the greps it would save.
r4_names_tool() {
  local word
  if (( ${#COMMAND} > 8000 )); then return 0; fi
  for word in supabase prisma knex sequelize-cli alembic django-admin rails firebase vercel netlify \
    wrangler fly workflow; do
    if [[ "$COMMAND" == *"$word"* ]]; then return 0; fi
  done
  return 1
}

case "$TOOL_NAME" in
  Bash)
    if ! r4_names_tool; then
      :
    # Database migration commands (multiple frameworks)
    elif echo "$COMMAND" | grep -qE '(^|[;&|`(])\s*(npx|pnpm|npm exec)?\s*(supabase|prisma|knex|sequelize-cli)\s+(db\s+push|migrate\s+(up|deploy)|migration\s+(up|apply|run))'; then
      RESOURCE=production-db
    elif echo "$COMMAND" | grep -qE '(alembic\s+upgrade|django-admin\s+migrate|rails\s+db:migrate)'; then
      RESOURCE=production-db
    # Serverless function deploy commands
    elif echo "$COMMAND" | grep -qE '(supabase|firebase|vercel|netlify)\s+functions?\s+(deploy|publish)'; then
      RESOURCE=edge-function-deploy
    # Production deploy commands
    elif echo "$COMMAND" | grep -qE '(wrangler\s+(pages|workers)\s+deploy|fly\s+deploy|vercel\s+--prod|netlify\s+deploy\s+--prod|gh\s+workflow\s+run\s+[^ ]*deploy)'; then
      RESOURCE=production-deploy
    fi
    ;;
  *)
    # MCP tool patterns (match common DB / deploy MCP servers)
    case "$TOOL_NAME" in
      *__apply_migration|*__execute_sql|*__db_push)    RESOURCE=production-db ;;
      *__deploy_edge_function|*__deploy_function)      RESOURCE=edge-function-deploy ;;
      *__deploy_project|*__deploy_production)          RESOURCE=production-deploy ;;
    esac
    ;;
esac

# Project-declared triggers (T-4): `resources.<name>.triggers` in .agent/hook-config.yml|json,
# regexes (Python re.search) tested against the Bash command or the MCP tool name. EXTENSION-ONLY:
# consulted only when no built-in trigger matched, so config can neither re-route nor suppress a
# built-in resource, and `auto_expire_minutes` is deliberately not read (an expiry would shorten a
# lock's hold and weaken the mutex). python3 is started only for Bash/MCP calls and only when the
# config file mentions `resources`, so a project without it pays nothing. PyYAML missing ->
# hook_config warns on stderr and the yml triggers stay inactive (json still applies).
if [[ -z "$RESOURCE" ]] && [[ "$TOOL_NAME" == "Bash" || "$TOOL_NAME" == mcp__* ]]; then
  _HC_PY="$_R4_DIR/hook_config.py"
  if [[ -f "$_HC_PY" ]] && command -v python3 >/dev/null 2>&1; then
    for _cfg in "$ROOT/.agent/hook-config.yml" "$ROOT/.agent/hook-config.json"; do
      if [[ -f "$_cfg" ]] && grep -q 'resources' "$_cfg" 2>/dev/null; then
        _R4_TMO=()
        if command -v timeout >/dev/null 2>&1; then _R4_TMO=(timeout 5); fi
        RESOURCE=$(printf '%s' "$COMMAND" | "${_R4_TMO[@]}" python3 "$_HC_PY" resource-match "$ROOT" "$TOOL_NAME" || true)
        break
      fi
    done
  fi
fi

if [[ -z "$RESOURCE" ]]; then
  exit 0
fi

# ROOT / LOCK_FILE / WORKTREES_DIR were already resolved above (shared with
# the WorktreeCreate/WorktreeRemove branch).
SESSION_ID="$(resolve_session_id)"

# ---------------------------------------------------------------------------
# Look up the resource owner
# ---------------------------------------------------------------------------
STORE_PY="$(cd "$(dirname "${BASH_SOURCE[0]}")/../infra" && pwd)/session_store.py"
if RESOURCE_INFO="$(python3 "$STORE_PY" resource-owner "$RESOURCE" 2>/dev/null)"; then
  OWNER=$(printf '%s' "$RESOURCE_INFO" | jq -r '.session_id // .owner // empty')
else
  # Backend failure is not evidence of an unclaimed production resource.
  RESOURCE_INFO='{"owner":"unverified-resource-owner"}'
  OWNER=unverified-resource-owner
fi

if [[ -z "$OWNER" ]]; then
  echo "R4 reminder: '$RESOURCE' is unclaimed. Consider: AGENT_SESSION_ID=$SESSION_ID core/infra/agent-session.sh claim $RESOURCE" >&2
  exit 0
fi

if [[ "$OWNER" == "$SESSION_ID" ]]; then
  OWNER_INSTANCE=$(printf '%s' "$RESOURCE_INFO" | jq -r '.owner_instance_id // empty')
  if [[ -z "$OWNER_INSTANCE" || "$OWNER_INSTANCE" == "${CONTINUITY_INSTANCE_ID:-}" ]]; then
    exit 0
  fi
fi

CLAIMED=$(printf '%s' "$RESOURCE_INFO" | jq -r '.claimed_at // "unverified"')
OWNER_AGENT=$(printf '%s' "$RESOURCE_INFO" | jq -r '.agent // "unknown"')
OWNER_BRANCH=$(printf '%s' "$RESOURCE_INFO" | jq -r '.branch // "unknown"')

# Append to security-violations.jsonl (silent-fail)
log_violation() {
  local guard="$1" reason="$2" resource="$3"
  local log_dir="${AGENT_GATE_SINK_DIR:-$ROOT/.agent/logs}"
  local log_file="$log_dir/security-violations.jsonl"
  mkdir -p "$log_dir" 2>/dev/null || return 0
  local origin="${AGENT_LOG_ORIGIN:-session}"
  origin="${origin//[^A-Za-z0-9_.-]/}"
  local ts
  ts=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
  local sid="${SESSION_ID:-main}"
  local repro="false"
  case "${AGENT_REPRODUCE_TEST:-}" in 1|true|TRUE|True) repro="true" ;; esac
  printf '{"ts":"%s","guard":"%s","hook":"r4-mutex-check.sh","resource":"%s","reason":%s,"session_id":"%s","decision":"ask","reproduce_test":%s,"origin":"%s","schema_version":"2.0.0"}\n' \
    "$ts" "$guard" "$resource" "$(printf '%s' "$reason" | python3 -I -c 'import sys,json; print(json.dumps(sys.stdin.read()))' 2>/dev/null || echo "\"$reason\"")" "$sid" "$repro" "$origin" \
    >> "$log_file" 2>/dev/null || true
  [[ -x "$ROOT/core/infra/agent-session.sh" ]] && \
    "$ROOT/core/infra/agent-session.sh" broadcast blocked \
      "[security] r4-mutex-check.sh: $resource owned by other session" >/dev/null 2>&1 || true
}

case "$RESOURCE" in
  production-db)          GUARD=production-data ;;
  edge-function-deploy)   GUARD=deploy ;;
  production-deploy)      GUARD=deploy ;;
  *)                      GUARD=other ;;
esac
log_violation "$GUARD" "R4 BLOCK $RESOURCE owned by $OWNER" "$RESOURCE"

python3 -I - "$RESOURCE" "$OWNER" "$OWNER_AGENT" "$OWNER_BRANCH" "$CLAIMED" "$SESSION_ID" <<'PY'
import json, sys
resource, owner, owner_agent, owner_branch, claimed, current = sys.argv[1:7]
reason = (
    f"R4 BLOCK: '{resource}' is claimed by another session.\n"
    f"  owner_session = {owner}\n"
    f"  owner_agent   = {owner_agent}\n"
    f"  owner_branch  = {owner_branch}\n"
    f"  claimed_at    = {claimed}\n"
    f"  current       = {current}\n"
    f"Wait for the owner to release, or coordinate manually:\n"
    "  Ask the current owner to release or offer an explicit handoff. Do not impersonate its session ID."
)
print(json.dumps({
    "hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "ask",
        "permissionDecisionReason": reason,
    }
}, ensure_ascii=False))
PY
