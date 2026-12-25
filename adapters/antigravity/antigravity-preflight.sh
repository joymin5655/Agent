#!/usr/bin/env bash
# antigravity-preflight.sh — fail-closed health probe for the Antigravity (agy) worker lane.
#
# call-worker.sh runs this before dispatching; nonzero here means "unavailable"
# (125 -> 127) and NO paid dispatch is made. Same refusal bias and the same
# closed holes as the retired kiro preflight (legacy/lanes-2026-10/kiro/):
#   (a) exit codes prove nothing — only a real inference round trip does;
#   (b) a cached credential (the OS keyring) can be stale — presence of the
#       file is not an auth check;
#   (c) exit 0 + a reply body is not proof of inference — the probe demands ONE
#       EXACT TOKEN back, read from the json envelope's .response only (an
#       error path that echoes the prompt carries the token too);
#   (e) a SOFT-DENIED tool call (headless agy exits 0 and continues; the worker
#       turns it into exit 9) means this lane cannot complete work unattended
#       — reported as a distinct "absent" exit, never as healthy;
#   (d) the probe exercises the argv the dispatch will run: cmd[0] is resolved
#       from core/infra/backends.json (the same file, the same jq lookup
#       call-worker.sh uses), probed on the lane's cheapest tier (mid — same
#       binary, same tiers file, same sandbox path as the top-tier dispatch).
#
# usage: antigravity-preflight.sh [lane]           # lane = a backends.json backend name
# env:   AGENT_PREFLIGHT_LANE (lane when no argv — call-worker.sh sets it)
#        AGENT_BACKENDS_FILE  (registry path — call-worker.sh sets it)
#        ANTIGRAVITY_PREFLIGHT_TIMEOUT_S (default 120)
# exit:  0 reachable+authenticated | 1 worker/CLI missing | 3 auth rejected
#        4 probe timed out | 5 probe failed / no success token | 6 mktemp
#        failure | 7 registry/lane unusable | 8 tool call soft-denied (absent)
set -uo pipefail

self="${BASH_SOURCE[0]}"
while [[ -L "$self" ]]; do
    target="$(readlink "$self")"
    case "$target" in
        /*) self="$target" ;;
        *)  self="$(cd "$(dirname "$self")" && pwd)/$target" ;;
    esac
done
SELF_DIR="$(cd "$(dirname "$self")" && pwd)"

LANE="${1:-${AGENT_PREFLIGHT_LANE:-gemini}}"
REGISTRY="${AGENT_BACKENDS_FILE:-$SELF_DIR/../../core/infra/backends.json}"
# 120 s, not 60: measured 2026-11-07, one account's single-token replies took 35-101 s for most
# of the day (0.2-2.4 s the day before), so a 60 s probe marked a working lane unavailable.
PROBE_TIMEOUT_S="${ANTIGRAVITY_PREFLIGHT_TIMEOUT_S:-120}"
PROBE_TOKEN="ANTIGRAVITY-PREFLIGHT-OK-7d3f1a"
PROBE_PROMPT="Reply with exactly this token and nothing else: $PROBE_TOKEN"

# sanitize — strip control bytes from file-derived text before it reaches
# stderr (C0/DEL; multi-byte text passes untouched under LC_ALL=C).
sanitize() { printf '%s' "$1" | LC_ALL=C tr '\000-\037\177' '?'; }

[[ "$PROBE_TIMEOUT_S" =~ ^[0-9]+$ ]] || {
    echo "antigravity-preflight: ANTIGRAVITY_PREFLIGHT_TIMEOUT_S is not numeric ('$(sanitize "$PROBE_TIMEOUT_S")') — refusing" >&2
    exit 7
}
command -v jq >/dev/null 2>&1 || {
    echo "antigravity-preflight: jq is required to resolve lane '$(sanitize "$LANE")' from the backends registry — refusing rather than guessing the dispatch argv" >&2
    exit 7
}
[[ -f "$REGISTRY" ]] || {
    echo "antigravity-preflight: backends registry not found: $(sanitize "$REGISTRY") — refusing" >&2
    exit 7
}

# (d) cmd[0] from the registry — the same executable the dispatch resolves.
CLI="$(jq -r --arg lane "$LANE" '(.backends[$lane].cmd // [])[0] // empty' "$REGISTRY" 2>/dev/null)"
[[ -n "$CLI" ]] || {
    echo "antigravity-preflight: lane '$(sanitize "$LANE")' yields no cmd[0] from $(sanitize "$REGISTRY") — refusing" >&2
    exit 7
}
command -v "$CLI" >/dev/null 2>&1 || {
    echo "antigravity-preflight: worker '$(sanitize "$CLI")' (cmd[0] of lane '$(sanitize "$LANE")') not found on PATH — install: ln -sf .../adapters/antigravity/antigravity-worker.sh ~/bin/antigravity-worker (and ln -sf .../antigravity-preflight.sh ~/bin/antigravity-preflight)" >&2
    exit 1
}

OUT="$(mktemp)" || { echo "antigravity-preflight: mktemp failed — refusing rather than probing blind" >&2; exit 6; }
ERR="$(mktemp)" || { rm -f "$OUT"; echo "antigravity-preflight: mktemp failed — refusing rather than probing blind" >&2; exit 6; }
trap 'rm -f "$OUT" "$ERR"' EXIT INT TERM

# (a)+(c)+(d) Real round trip through the worker on the cheapest tier. Portable
# watchdog — macOS ships no GNU timeout (same shape as call-worker.sh).
printf '%s' "$PROBE_PROMPT" | "$CLI" --tier mid > "$OUT" 2> "$ERR" &
probe_pid=$!
# Silenced: its sleep outlives the kill below and would hold a caller's $(...) pipe open.
( sleep "$PROBE_TIMEOUT_S" && kill -KILL "$probe_pid" 2>/dev/null ) >/dev/null 2>&1 &
watchdog_pid=$!
probe_rc=0
wait "$probe_pid" || probe_rc=$?
kill "$watchdog_pid" 2>/dev/null || true
wait "$watchdog_pid" 2>/dev/null || true

emit_capture() { cat "$ERR" "$OUT" | tr -d '\000-\010\013-\037\177' | sed -e 's/^/antigravity-preflight:   /' >&2; }

if [[ $probe_rc -eq 137 ]]; then
    echo "antigravity-preflight: probe timed out after ${PROBE_TIMEOUT_S}s — refusing" >&2
    exit 4
fi
# Auth text FIRST — a CLI can print an auth failure and still exit 0.
if grep -qiE 'not logged in|please log in|log ?in with|unauthorized|unauthenticated|forbidden|access denied|authentication (failed|required)|invalid.*(api.?key|credential|token)|(credential|token|session|login|subscription)[^.]{0,40}(expired|has expired)' "$OUT" "$ERR"; then
    echo "antigravity-preflight: the CLI reports an authentication failure — refusing" >&2
    emit_capture
    exit 3
fi
if [[ $probe_rc -eq 9 ]]; then
    echo "antigravity-preflight: agy soft-denied a tool call during the probe — lane reported ABSENT (it cannot finish work unattended)" >&2
    emit_capture
    exit 8
fi
if [[ $probe_rc -ne 0 ]]; then
    echo "antigravity-preflight: probe exited $probe_rc — refusing (state unknown)" >&2
    emit_capture
    exit 5
fi
# (c) Positive proof: the exact token in the envelope's .response (exactly one
# json value on stdout), matched on an ANSI-stripped copy.
if ! jq -rs 'if length == 1 then (.[0].response // empty) else empty end' "$OUT" 2>/dev/null \
        | sed -e 's/'$'\033''\[[0-9;?]*[a-zA-Z]//g' | grep -Fq "$PROBE_TOKEN"; then
    echo "antigravity-preflight: probe exited 0 but the reply does not contain the requested token ($PROBE_TOKEN) — no proof of inference, refusing" >&2
    emit_capture
    exit 5
fi
exit 0
