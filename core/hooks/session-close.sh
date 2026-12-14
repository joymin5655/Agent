#!/usr/bin/env bash
# Stop checkpoints a turn. Only SessionEnd releases a session registration.

set -euo pipefail

# Resolve repo root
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

PROJECT_ROOT="$(resolve_canonical_root)"
FRAMEWORK_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

# 0. SessionEnd — cheap lock/session release ONLY. ALL SessionEnd hooks share
# a 1.5s budget (docs/hook-protocol.md), so this branch must skip everything
# below that costs a python startup, a network round-trip, or brain capture:
# the TODO scan, tmpfile cleanup, macOS notification, and the session-store
# broadcast (which shells out to python3) all stay on Stop, which has no such
# shared-budget constraint. `stop`/`stop-cwd` are pure bash+jq lock-file edits.
INPUT="$(cat 2>/dev/null || true)"
HOOK_EVENT="$(printf '%s' "$INPUT" | grep -o '"hook_event_name"[[:space:]]*:[[:space:]]*"[^"]*"' | head -1 | sed -E 's/.*:[[:space:]]*"([^"]*)"$/\1/')" || true
if [[ -z "$HOOK_EVENT" ]]; then
  HOOK_EVENT="$(printf '%s' "$INPUT" | grep -o '"event"[[:space:]]*:[[:space:]]*"[^"]*"' | head -1 | sed -E 's/.*:[[:space:]]*"([^"]*)"$/\1/')" || true
fi

if [[ "$HOOK_EVENT" == "SessionEnd" ]]; then
  # The legacy wire shape has no execution-generation token. A delayed native
  # SessionEnd must not delete a newer registration sharing its conversation ID.
  # Exact instance release belongs to continuity; explicit legacy stop remains.
  exit 0
fi

# 1. TODO summary (project-specific — only fires if TODO.md exists)
TODO_FILE="$PROJECT_ROOT/TODO.md"
if [[ -f "$TODO_FILE" ]]; then
  PENDING=$(grep -c '^\- \[ \]' "$TODO_FILE" 2>/dev/null) || PENDING=0
  if [[ "$PENDING" -gt 0 ]]; then
    echo "[session-close] TODO.md has $PENDING unchecked item(s)."
  fi
fi

# 2. Legacy global temporary flags carry no instance ownership evidence.
# A turn stop must not clear shared state belonging to another running session.

# 3. macOS notification (silent on non-macOS)
if command -v osascript >/dev/null 2>&1; then
  osascript -e 'display notification "Turn checkpointed" with title "Agent" sound name "Purr"' >/dev/null 2>&1 &
fi

# 4. A stopped turn is not evidence that its work has completed.
SESSION_SH="$FRAMEWORK_ROOT/core/infra/agent-session.sh"
if [[ -x "$SESSION_SH" ]]; then
  "$SESSION_SH" broadcast intent "turn stopped; completion unverified" 2>/dev/null || true
fi

exit 0
