#!/usr/bin/env bash
# shellcheck disable=SC2016 # Single-quoted jq programs bind their own variables.
# Multi-agent session coordinator.
# See rules/multi-agent-worktree.md for the full R1-R14 protocol.

set -euo pipefail

resolve_canonical_root() {
  local common_dir root
  if common_dir="$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null)"; then
    if [[ "$(basename "$common_dir")" == ".git" ]]; then
      root="$(dirname "$common_dir")"
    else
      root="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
    fi
    (cd "$root" 2>/dev/null && pwd -P) && return 0
  fi
  git rev-parse --show-toplevel 2>/dev/null || pwd -P
}

REPO_ROOT="$(resolve_canonical_root)"
WORKTREES_DIR="$REPO_ROOT/.worktrees"

AGENT_ENV="${AGENT:-}"
AGENT="${AGENT:-claude}"
AGENT_SESSION_ID_ENV="${AGENT_SESSION_ID:-}"
SESSION_ID="${AGENT_SESSION_ID_ENV:-${AGENT}-$(date -u +%Y%m%dT%H%M%SZ)-$$}"
SESSION_PID="${AGENT_SESSION_PID:-0}"
if [[ ! "$SESSION_PID" =~ ^[0-9]+$ ]]; then
  SESSION_PID=0
fi

if ! command -v jq >/dev/null 2>&1; then
  echo "agent-session.sh requires jq (brew install jq)" >&2
  exit 127
fi

now_iso() { date -u +"%Y-%m-%dT%H:%M:%SZ"; }

# Walk the parent process chain to find the AI binary's PID. Stable identifier
# per-AI-session so register/heartbeat hooks invoked under the same AI process
# converge on one lock entry. Returns 1 if no AI binary ancestor found.
ai_pid_walk() {
  local pid="${PPID:-$$}"
  local guard=0 comm ppid
  local needle="${AGENT:-claude}"
  while [[ "$pid" -gt 1 && "$guard" -lt 16 ]]; do
    comm="$(ps -p "$pid" -o comm= 2>/dev/null | head -1)"
    case "$comm" in
      *"$needle"*) echo "$pid"; return 0 ;;
    esac
    ppid="$(ps -p "$pid" -o ppid= 2>/dev/null | tr -d ' ')"
    [[ -z "$ppid" || "$ppid" == "$pid" ]] && break
    pid="$ppid"
    guard=$((guard + 1))
  done
  return 1
}

require_git_checkout() {
  if [[ "$(git -C "$REPO_ROOT" rev-parse --is-inside-work-tree 2>/dev/null || true)" != "true" ]]; then
    echo "agent-session: legacy coordination mutations require a Git checkout" >&2
    return 2
  fi
}

init_lock_file() {
  run_store ensure
}

# Retry `git worktree add` when .git/config.lock race occurs.
worktree_add_retry() {
  local i err
  err="$(mktemp)"
  for i in 1 2 3 5 8; do
    if git -C "$REPO_ROOT" worktree add "$@" 2>"$err"; then
      rm -f "$err"
      return 0
    fi
    if [[ -e "$REPO_ROOT/.git/config.lock" ]] || grep -q "config.lock\|cannot lock ref" "$err"; then
      echo "agent-session: .git/config.lock race detected, retrying in ${i}s" >&2
      sleep "$i"
      continue
    fi
    cat "$err" >&2
    rm -f "$err"
    return 1
  done
  echo "agent-session: worktree add failed after 5 retries" >&2
  cat "$err" >&2
  rm -f "$err"
  return 1
}

update_lock() {
  # The Python facade holds the stable lock over read, jq transform, and write.
  run_store update-json -- "$@"
}

cmd_start() {
  local slug="${1:-}"
  if [[ -z "$slug" ]]; then echo "usage: agent-session.sh start <task-slug>" >&2; exit 2; fi
  require_git_checkout || return $?
  local branch="${AGENT}/${slug}"
  local worktree="$WORKTREES_DIR/${AGENT}-${slug}"

  if [[ -e "$worktree" ]]; then
    echo "worktree already exists: $worktree" >&2
    exit 1
  fi

  cmd_gc >/dev/null
  mkdir -p "$WORKTREES_DIR"
  git -C "$REPO_ROOT" worktree prune

  if git -C "$REPO_ROOT" show-ref --verify --quiet "refs/heads/$branch"; then
    worktree_add_retry "$worktree" "$branch"
  else
    worktree_add_retry -b "$branch" "$worktree"
  fi

  local entry
  entry=$(jq -n \
    --arg sid "$SESSION_ID" --arg ag "$AGENT" --argjson pid "$SESSION_PID" \
    --arg wt "$worktree" --arg br "$branch" \
    --arg ts "$(now_iso)" --arg sm "${TASK_SUMMARY:-}" \
    '{session_id:$sid, agent:$ag, pid:$pid, worktree:$wt, branch:$br, started_at:$ts, heartbeat_at:$ts, task_summary:$sm}')

  update_lock --argjson e "$entry" '.sessions += [$e]'

  echo "session $SESSION_ID started"
  echo "  agent:    $AGENT"
  echo "  branch:   $branch"
  echo "  worktree: $worktree"
  echo
  echo "  cd \"$worktree\""
}

cmd_stop() {
  local target="$SESSION_ID"
  local source="AGENT_SESSION_ID"

  if [[ -z "$AGENT_SESSION_ID_ENV" ]]; then
    if cwd_session_meta; then
      target="$SESSION_ID"
      source="cwd"
    else
      echo "agent-session: no AGENT_SESSION_ID set and cwd is not under $WORKTREES_DIR; no session released"
      return 0
    fi
  fi

  update_lock --arg sid "$target" '.sessions |= map(select(.session_id != $sid))'
  echo "session $target released ($source)"
  echo "  to remove worktree: git worktree remove <path>"
}

cmd_list() {
  run_store snapshot | jq -r '
    "-- Active sessions --",
    (if (.sessions | length) == 0 then "  (none)"
     else (.sessions[] | "  [\(.agent)] \(.session_id)\n    branch=\(.branch)  pid=\(.pid)\n    started=\(.started_at)  hb=\(.heartbeat_at)\n    worktree=\(.worktree)")
     end),
    "",
    "-- Shared resource locks --",
    (if (.shared_resource_locks | length) == 0 then "  (none)"
     else (.shared_resource_locks | to_entries[] | "  \(.key)  owner=\(.value.session_id)  claimed=\(.value.claimed_at)")
     end)
  '
}

cmd_gc() {
  # Heartbeat age is freshness, never sufficient evidence to reclaim ownership.
  run_store gc
}

cmd_claim() {
  local resource="${1:-}"
  if [[ -z "$resource" ]]; then echo "usage: agent-session.sh claim <resource>" >&2; exit 2; fi
  local sid
  sid="$(resolve_self_session_id)" || return 2
  run_store claim "$resource" --owner "$sid" || return $?
  echo "claimed '$resource' for $sid"
}

cmd_release() {
  local resource="${1:-}"
  if [[ -z "$resource" ]]; then echo "usage: agent-session.sh release <resource>" >&2; exit 2; fi
  local sid
  sid="$(resolve_self_session_id)" || return 2
  run_store release "$resource" --owner "$sid" || return $?
  echo "released '$resource'"
}

cmd_who_claims() {
  local resource="${1:-}"
  if [[ -z "$resource" ]]; then echo "usage: agent-session.sh who-claims <resource>" >&2; exit 2; fi
  run_store resource-owner "$resource" | jq -r '
    . as $v
    | if $v == null then "(none)"
      else "owner_session=\($v.session_id)  claimed_at=\($v.claimed_at)"
      end
  '
}

cmd_heartbeat() {
  update_lock --arg sid "$SESSION_ID" --arg ts "$(now_iso)" \
    '.sessions |= map(if .session_id == $sid then .heartbeat_at = $ts else . end)'
}

cwd_session_meta() {
  local cwd rel wt_name wt
  cwd="$(pwd -P)"
  case "$cwd" in
    "$WORKTREES_DIR"/*) ;;
    *) return 1 ;;
  esac
  rel="${cwd#"$WORKTREES_DIR"/}"
  wt_name="${rel%%/*}"
  wt="$WORKTREES_DIR/$wt_name"
  [[ -d "$wt" ]] || return 1
  if [[ "$wt_name" =~ ^(claude|codex|gemini)-(.+)$ ]]; then
    AGENT="${AGENT_ENV:-${BASH_REMATCH[1]}}"
    SLUG="${BASH_REMATCH[2]}"
    SESSION_ID="${AGENT_SESSION_ID_ENV:-${AGENT}-wt-${SLUG}}"
    WORKTREE="$wt"
    return 0
  fi
  return 1
}

cwd_main_meta() {
  require_git_checkout >/dev/null 2>&1 || return 1
  local cwd; cwd="$(pwd -P)"
  [[ "$cwd" == "$REPO_ROOT" ]] || return 1
  AGENT="${AGENT:-claude}"
  WORKTREE="$REPO_ROOT"
  local apid; apid="$(ai_pid_walk 2>/dev/null || true)"
  [[ -z "$apid" ]] && apid="$$"
  SESSION_ID="${AGENT_SESSION_ID_ENV:-${AGENT}-main-${apid}}"
  SLUG="main"
  return 0
}

cmd_register_cwd() {
  local cwd_type="worktree"
  if cwd_session_meta; then
    cwd_type="worktree"
  elif cwd_main_meta; then
    cwd_type="main"
  else
    return 0
  fi
  init_lock_file
  local branch
  branch=$(git -C "$WORKTREE" branch --show-current 2>/dev/null || echo "${AGENT}/${SLUG}")
  local ts; ts="$(now_iso)"
  local pid_val=0
  if [[ "$cwd_type" == "main" ]]; then
    pid_val="$(ai_pid_walk 2>/dev/null || echo 0)"
  fi
  local entry
  entry=$(jq -n \
      --arg sid "$SESSION_ID" --arg ag "$AGENT" --argjson pid "$pid_val" \
      --arg wt "$WORKTREE" --arg br "$branch" --arg ts "$ts" \
      --arg ct "$cwd_type" --arg sm "${TASK_SUMMARY:-hook-managed}" \
      '{session_id:$sid, agent:$ag, pid:$pid, worktree:$wt, branch:$br, started_at:$ts, heartbeat_at:$ts, cwd_type:$ct, task_summary:$sm}')
  update_lock --argjson e "$entry" --arg sid "$SESSION_ID" --arg ts "$ts" '
    if any(.sessions[]?; .session_id == $sid) then
      .sessions |= map(if .session_id == $sid then .heartbeat_at = $ts else . end)
    else .sessions += [$e] end
  '
}

cmd_heartbeat_cwd() {
  if ! cwd_session_meta && ! cwd_main_meta; then return 0; fi
  update_lock --arg sid "$SESSION_ID" --arg ts "$(now_iso)" \
    '.sessions |= map(if .session_id == $sid then .heartbeat_at = $ts else . end)'
}

cmd_stop_cwd() {
  if ! cwd_session_meta && ! cwd_main_meta; then return 0; fi
  update_lock --arg sid "$SESSION_ID" '.sessions |= map(select(.session_id != $sid))'
}

# File-level mutex (R4.1) — record edit in current session's files[].
cmd_touch() {
  local path="${1:-}"
  if [[ -z "$path" ]]; then echo "usage: agent-session.sh touch <repo-relative-path>" >&2; exit 2; fi
  init_lock_file

  if cwd_session_meta 2>/dev/null; then
    :
  fi

  local ts; ts="$(now_iso)"
  update_lock --arg sid "$SESSION_ID" --arg p "$path" --arg ts "$ts" '
    .sessions |= map(
      if .session_id == $sid then
        .files = (.files // []) |
        if (.files | map(.path) | index($p)) != null then
          .files |= map(if .path == $p then .last_edit = $ts else . end)
        else
          .files += [{path: $p, first_seen: $ts, last_edit: $ts}]
        end
      else . end
    )
  '
}

usage() {
  cat <<'USAGE' >&2
agent-session.sh — multi-agent session coordinator

USAGE:
  AGENT=claude|codex|gemini agent-session.sh <command> [args]

COMMANDS:
  start <task-slug>      create worktree + register lock entry
  stop                   release lock entry (worktree removal manual)
  list                   show active sessions + shared resource locks
  gc                     garbage-collect stale entries
  claim <resource>       acquire mutex for shared resource (e.g. production-db)
  release <resource>     release mutex
  who-claims <resource>  show current owner of a resource
  heartbeat              update heartbeat_at for current session
  register-cwd           hook helper: upsert lock entry from cwd worktree
  heartbeat-cwd          hook helper: heartbeat using cwd-derived session_id
  stop-cwd               hook helper: release lock entry from cwd worktree
  touch <path>           record file edit in this session's files[] (R4.1)

  --- Tier 2 (cross-session work feed) ---
  broadcast <event> <message> [--to <sid>] [--files f1,f2] [--rationale <msg>]
  dashboard [--format=summary|json]
  goal-dashboard
  peek <session_id> [n]
  update --task-state <pending|in_progress|blocked|reviewing|completed>
         [--current-intent <s>] [--last-summary <s>]
  tail-feed [n] [--session <sid>]
  subscribe              list .agent/subscribers/<name>; run one in bg

ENV:
  AGENT             default 'claude'. Set to 'codex' or 'gemini' otherwise.
  AGENT_SESSION_ID  override generated session id.
  AGENT_SESSION_PID long-lived owner pid for GC; default 0 means heartbeat-only.
  TASK_SUMMARY      optional 1-line description for `start`.

FILES:
  .agent/locks/active-sessions.json   lock state (gitignored)
  .worktrees/<agent>-<slug>/          worktree per session

REQUIRES: jq, git
RULE:     rules/multi-agent-worktree.md
USAGE
}

# --- Tier 2 commands ---

resolve_self_session_id() {
  if cwd_session_meta 2>/dev/null; then
    echo "$SESSION_ID"
    return 0
  fi
  if [[ -n "${AGENT_SESSION_ID:-}" ]]; then
    echo "$AGENT_SESSION_ID"
    return 0
  fi
  if cwd_main_meta 2>/dev/null; then
    echo "$SESSION_ID"
    return 0
  fi
  return 1
}

run_store() {
  # Read-only views may describe an empty non-Git directory. Legacy mutation
  # helpers must not create pseudo-repository state for a home-directory chat;
  # canonical continuity owns lifecycle observation outside Git checkouts.
  case "${1:-}" in
    snapshot|dashboard|peek|tail-feed|resource-owner) ;;
    *) require_git_checkout || return $? ;;
  esac
  local script_dir
  script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
  local store="$script_dir/session_store.py"
  [[ -f "$store" ]] || store="$REPO_ROOT/core/infra/session_store.py"
  python3 "$store" "$@"
}

cmd_broadcast() {
  local event="${1:-}" msg="${2:-}"
  if [[ -z "$event" || -z "$msg" ]]; then
    echo "broadcast: usage: broadcast <event> <message> [--to <sid>] [--files f1,f2] [--rationale <msg>]" >&2
    return 2
  fi
  shift 2
  local sid
  if ! sid="$(resolve_self_session_id)"; then
    echo "broadcast: cannot resolve self session_id (cwd not a worktree, AGENT_SESSION_ID unset)" >&2
    return 2
  fi
  run_store broadcast "$event" "$msg" --session-id "$sid" "$@"
}

cmd_dashboard() {
  local fmt="summary"
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --format=*) fmt="${1#--format=}"; shift ;;
      --format)   fmt="${2:-summary}"; shift 2 ;;
      *) shift ;;
    esac
  done
  case "$fmt" in
    summary|json) ;;
    *) echo "dashboard: --format must be summary|json (got '$fmt')" >&2; return 2 ;;
  esac
  run_store dashboard --format "$fmt"
}

cmd_peek() {
  local sid="${1:-}" n="${2:-20}"
  if [[ -z "$sid" ]]; then
    echo "peek: usage: peek <session_id> [n]" >&2
    return 2
  fi
  run_store peek "$sid" --n "$n"
}

cmd_update() {
  local sid
  if ! sid="$(resolve_self_session_id)"; then
    echo "update: cannot resolve self session_id" >&2
    return 2
  fi
  run_store update "$sid" "$@"
}

cmd_tail_feed() {
  local n=20 sid=""
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --session) sid="$2"; shift 2 ;;
      --n) n="$2"; shift 2 ;;
      *) n="$1"; shift ;;
    esac
  done
  if [[ -n "$sid" ]]; then
    run_store tail-feed --n "$n" --session-id "$sid"
  else
    run_store tail-feed --n "$n"
  fi
}

cmd_goal_dashboard() {
  local goal_sh="$REPO_ROOT/core/infra/supervisor-goal.sh"
  [[ -x "$goal_sh" ]] || return 0
  command -v jq >/dev/null 2>&1 || return 0

  local goals_json
  goals_json="$("$goal_sh" status 2>/dev/null || echo '[]')"
  [[ -z "$goals_json" || "$goals_json" == "[]" || "$goals_json" == "null" ]] && return 0

  local count
  count="$(echo "$goals_json" | jq -r '[.[] | select(.status == "active" or .status == "paused" or .status == "budget_limited")] | length' 2>/dev/null || echo 0)"
  [[ "$count" -eq 0 ]] && return 0

  echo "=== /supervise --goal-mode ($count active) ==="
  echo "$goals_json" | jq -r '
    (now * 1000) as $now_ms |
    .[] | select(.status == "active" or .status == "paused" or .status == "budget_limited") |
    "plan: \(.plan_slug)",
    "status: \(.status)",
    "wave: \(.current_wave)/\(.total_waves)",
    (if .token_budget then "budget: \(.tokens_used) / \(.token_budget) tokens" else "tokens used: \(.tokens_used) (no budget set)" end),
    "last heartbeat: \((($now_ms - .last_heartbeat_ms) / 60000) | floor)min ago",
    ""
  '
}

cmd_subscribe() {
  local sub_dir="$REPO_ROOT/.agent/subscribers"
  if [[ ! -d "$sub_dir" ]]; then
    echo "(no subscribers; create $sub_dir/<name>.{py,sh} to add daemons)" >&2
    return 0
  fi
  local target="${1:-}"
  if [[ -z "$target" ]]; then
    echo "available subscribers:" >&2
    find "$sub_dir" -maxdepth 1 -type f \( -name '*.py' -o -name '*.sh' \) -exec basename {} \; | sort
    return 0
  fi
  local script="$sub_dir/$target"
  [[ -f "$script" ]] || script="$sub_dir/$target.py"
  [[ -f "$script" ]] || script="$sub_dir/$target.sh"
  if [[ ! -f "$script" ]]; then
    echo "subscribe: unknown subscriber: $target" >&2
    return 2
  fi
  case "$script" in
    *.py) nohup python3 "$script" >/dev/null 2>&1 & ;;
    *.sh) nohup bash "$script" >/dev/null 2>&1 & ;;
  esac
  echo "subscribe: launched $target (pid=$!)"
}

case "${1:-}" in
  start)         shift; cmd_start "$@" ;;
  stop)          shift; cmd_stop "$@" ;;
  list)          shift; cmd_list "$@" ;;
  gc)            shift; cmd_gc "$@" ;;
  claim)         shift; cmd_claim "$@" ;;
  release)       shift; cmd_release "$@" ;;
  who-claims)    shift; cmd_who_claims "$@" ;;
  heartbeat)     shift; cmd_heartbeat "$@" ;;
  register-cwd)  shift; cmd_register_cwd "$@" ;;
  heartbeat-cwd) shift; cmd_heartbeat_cwd "$@" ;;
  stop-cwd)      shift; cmd_stop_cwd "$@" ;;
  touch)         shift; cmd_touch "$@" ;;
  broadcast)     shift; cmd_broadcast "$@" ;;
  dashboard)     shift; cmd_dashboard "$@" ;;
  goal-dashboard) shift; cmd_goal_dashboard "$@" ;;
  peek)          shift; cmd_peek "$@" ;;
  update)        shift; cmd_update "$@" ;;
  tail-feed)     shift; cmd_tail_feed "$@" ;;
  subscribe)     shift; cmd_subscribe "$@" ;;
  -h|--help|help|"") usage; exit 0 ;;
  *) echo "unknown command: $1" >&2; usage; exit 2 ;;
esac
