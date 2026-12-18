#!/usr/bin/env bash
# UserPromptSubmit / PostToolUse hook — heartbeat current cwd worktree session.
# Silent and best-effort.
# Wire under "UserPromptSubmit" and/or "PostToolUse" matchers.

set -e

FRAMEWORK_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SESSION_SH="$FRAMEWORK_ROOT/core/infra/agent-session.sh"
[[ -x "$SESSION_SH" ]] || exit 0
"$SESSION_SH" heartbeat-cwd >/dev/null 2>&1 || true
exit 0
