#!/usr/bin/env bash
# Claude Code adapter — thin pass-through to a core hook.
#
# Claude Code's native hook protocol (PreToolUse/PostToolUse/SessionStart/Stop/
# UserPromptSubmit) matches the canonical event JSON in docs/hook-protocol.md.
# Adapter therefore just runs the named core hook with stdin/stdout untouched, or skips it when the
# event holds nothing that hook acts on (nothing_to_do below).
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

# hooks.json starts this file by its absolute path, so the root is that path minus the known tail; any
# other spelling (relative, through a link with another name) is resolved the long way.
case "${BASH_SOURCE[0]}" in
    /*/adapters/claude-code/adapter.sh) FRAMEWORK_ROOT="${BASH_SOURCE[0]%/adapters/claude-code/adapter.sh}" ;;
    *) FRAMEWORK_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)" ;;
esac
HOOK_PATH="$FRAMEWORK_ROOT/core/hooks/$HOOK_NAME"

if [[ ! -x "$HOOK_PATH" ]]; then
    # silent pass-through if hook missing — never block Claude Code on infra glitch
    exit 0
fi

# Preserve the native envelope and also pass exact identity to legacy shell
# entrypoints which cannot read stdin after their caller has consumed it.
export AGENT=claude AGENT_FRAMEWORK_ROOT="$FRAMEWORK_ROOT"
INPUT="$(cat)"

# Three Python hooks see every Bash call and nearly always have nothing to say; starting Python to find
# that out costs more than the rest of their work. nothing_to_do answers for them when the event plainly
# holds nothing they look for. Each test is wider than the hook's own, and anything unusual (another event
# shape, a long command) starts the hook. core/tests/hook-fork-budget-test.sh compares the two sides.
nothing_to_do() {
    local LC_ALL=C text re root
    case "$HOOK_NAME" in
        loop-write-guard.py)          # _loop_active(): it guards nothing outside a loop session
            root="${AGENT_PROJECT_DIR:-${CLAUDE_PROJECT_DIR:-}}"
            [[ -n "$root" && "${AGENT_LOOP_ACTIVE:-}" != 1 && ! -e "${AGENT_LOOP_FLAG-$root/.agent/loop/active}" ]]
            return ;;
        verify-observer.py)           # _FAMILIES: a word that every family needs one of
            re='test|verify-all\.sh|rspec|jest|playwright|cypress|tsc|mypy|pyright|typecheck|lint|ruff|flake8|shellcheck|build' ;;
        floor-guard.py)               # BASH_PREFILTER: a whole word, also right after an escaped blank (\n)
            re='(^|[^A-Za-z0-9_]|\\[nrtbf])(rm|unlink|sed|perl|pytest|py\.test)([^A-Za-z0-9_]|$)' ;;
        *) return 1 ;;
    esac
    # the command: what stands between the keys tool_input and tool_response (inside a string a quote is
    # escaped, so the command cannot forge a key; the colon tells the key from a value that is this word)
    text="${INPUT:0:6000}"
    if [[ "$text" == *'"tool_response":'* ]]; then text="${text%%'"tool_response":'*}"
    elif (( ${#INPUT} > 6000 )); then return 1; fi
    [[ "$text" == *'"tool_name":"Bash"'*'"tool_input"'* ]] || return 1
    text="${text#*'"tool_input"'}"
    # \uXXXX can stand for any letter of a word, so a text that holds one is left to the hook
    [[ "$text" != *'\u'* && ! "$text" =~ $re ]]
}
if nothing_to_do; then exit 0; fi

# This file runs for every hook of every tool call (seven times per Bash call), so it reads the id
# without starting python: Claude Code writes session_id as the first key of the event. Only the head
# of the event is looked at, anchored at its start, so a "session_id" inside the tool input is never
# taken. Any other shape goes through the JSON parser as before.
_ID_RE='^[[:space:]]*\{[[:space:]]*"session_id"[[:space:]]*:[[:space:]]*"([A-Za-z0-9._-]+)"[[:space:]]*[,}]'
if [[ "${INPUT:0:300}" =~ $_ID_RE ]]; then
    export AGENT_SESSION_ID="${BASH_REMATCH[1]}"
elif command -v python3 >/dev/null 2>&1; then
    NATIVE_ID="$(printf '%s' "$INPUT" | python3 -I -c 'import json,sys; d=json.load(sys.stdin); s=d.get("session_id"); print(s if isinstance(s,str) else "")' 2>/dev/null || true)"
    if [[ -n "$NATIVE_ID" ]]; then export AGENT_SESSION_ID="$NATIVE_ID"; fi
fi
printf '%s' "$INPUT" | "$HOOK_PATH"
