#!/usr/bin/env bash
# Claude Code adapter — thin pass-through to a core hook.
#
# Claude Code's native hook protocol (PreToolUse/PostToolUse/SessionStart/Stop/
# UserPromptSubmit) matches the canonical event JSON in docs/hook-protocol.md.
# Adapter therefore just exec's the named core hook with stdin/stdout untouched.
#
# Claude-only extended events (adapter-level, non-canonical — docs/hook-protocol.md
# §12): PostToolUseFailure, SessionEnd, PreModelSwitch, PostModelSwitch,
# SubagentStart, SubagentStop. These pass through
# exactly like the canonical 5 — this script does not branch on `hook_event_name`,
# it just execs whatever core hook is named on argv. A core hook that has no
# `event` handling for one of these fields simply reads stdin, finds nothing it
# recognizes, and exits 0 with empty stdout: a deliberate NO-OP (a decision was
# never requested for that event), not fail-open (which describes a hook that DID
# receive a request it understands and errored/crashed — see docs/hook-protocol.md
# §4 exit-code table). PermissionRequest is deliberately NOT wired (see hooks.json
# and docs/hook-protocol.md §12 for why: different `decision` object shape, and
# exit 2 is not honored on that event). WorktreeCreate/WorktreeRemove are not
# wired either: a WorktreeCreate hook replaces git's worktree creation and must
# print the new path, which an observer hook never does (§12).
#
# Usage (from ~/.claude/settings.json hooks block):
#   "command": "/path/to/Agent/adapters/claude-code/adapter.sh <hook-name>"
#
# <hook-name> = filename in core/hooks/ (e.g., pre-tool-guard.sh, supervisor.py).
#
# The Claude Code runtime feeds event JSON on stdin and expects either:
#   - empty stdout = silent pass
#   - decision JSON = {"hookSpecificOutput": {"hookEventName": "...", "permissionDecision": "allow|ask|deny", "permissionDecisionReason": "..."}}

set -euo pipefail

HOOK_NAME="${1:-}"
if [[ -z "$HOOK_NAME" ]]; then
    echo "usage: adapter.sh <hook-name>" >&2
    exit 2
fi

ADAPTER_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FRAMEWORK_ROOT="$(cd "$ADAPTER_DIR/../.." && pwd)"
HOOK_PATH="$FRAMEWORK_ROOT/core/hooks/$HOOK_NAME"

if [[ ! -x "$HOOK_PATH" ]]; then
    # Enforcing PreToolUse registrations use native onFailure:block (>=2.1.295).
    # Observers keep the default non-blocking error behavior; do not emit a deny here.
    printf '[agent/claude-code] hook %s is missing or not executable; check the installed harness.\n' "$HOOK_NAME" >&2
    exit 1
fi

# Exec the hook. Stdin/stdout/stderr inherited. Exit code propagated.
exec "$HOOK_PATH"
