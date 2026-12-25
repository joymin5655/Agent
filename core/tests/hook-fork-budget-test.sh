#!/usr/bin/env bash
# hook-fork-budget-test.sh — what the hooks of every Bash call start when the command is harmless.
#
# pre-tool-guard.sh started 41 programs (and more subshells than that) for `ls`, r4-mutex-check.sh 13:
# every rule piped the command into its own grep. Both now look, inside bash, for a word the rule cannot
# match without. This battery pins three things:
#   1. budget: how many programs a harmless command starts. Counted, not timed, by putting a logging
#      stand-in for each program first on PATH, so a busy CI machine cannot change the result.
#   2. the word search never hides a match: words in other cases, in the letters that a case-insensitive
#      grep may take for s, k and i, and at the end of a long command still get the decision.
#   3. adapter.sh, which runs in front of every one of these hooks, hands on the session id it used to
#      parse with python.
#   4. adapter.sh skips a Python hook only for events that hook does nothing with.
# The rules themselves are covered by pre-tool-guard-test.sh and risk-area-config-test.sh.
#
# Usage: bash core/tests/hook-fork-budget-test.sh [ROOT]   (ROOT: another checkout to measure)
# Exit 0: all pass. Exit 1: one or more failures.
set -u

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SUBJECT="${1:-$REPO_ROOT}"
HOOKS="$SUBJECT/core/hooks"

PASS=0
FAIL=0
ok()  { echo "  ok   [$1]"; PASS=$((PASS + 1)); }
bad() { echo "  FAIL [$1] $2"; FAIL=$((FAIL + 1)); }

WORK="$(mktemp -d -t forkbudget-XXXXXX)"
trap '[[ -n "$WORK" && -d "$WORK" ]] && rm -rf "$WORK"' EXIT
export AGENT_GATE_SINK_DIR="$WORK/gate-sink" AGENT_PROJECT_DIR="$WORK/proj" AGENT_LOG_ORIGIN=test
mkdir -p "$WORK/proj" "$WORK/bin"
git init -q "$WORK/proj"          # a repository, as in real use: r4 asks git once for its root

# --- stand-ins: log the name, then become the real program -----------------------------------------------
for name in awk basename cat cp cut date dirname egrep env find git grep head hostname id jq ls mkdir mktemp mv \
  perl python3 readlink sed sort stat tail tee timeout touch tr uname uniq wc xargs; do
  real="$(type -P "$name" || true)"
  [[ -n "$real" ]] || continue
  printf '#!/bin/sh\necho %s >> "%s"\nexec "%s" "$@"\n' "$name" "$WORK/started" "$real" > "$WORK/bin/$name"
  chmod +x "$WORK/bin/$name"
done

# event <command> [tool]: a PreToolUse event the way Claude Code writes it (session_id first, no blanks)
event() {
  python3 -I -c '
import json, sys
print(json.dumps({"session_id": "fork-budget", "hook_event_name": "PreToolUse", "tool_name": sys.argv[2],
                  "tool_input": {"command": sys.argv[1]}}, ensure_ascii=False, separators=(",", ":")), end="")
' "$1" "${2:-Bash}"
}

# decision <hook> <command> -> allow | deny | ask | other
decision() {
  local out
  out=$(cd "$WORK/proj" && event "$2" | bash "$HOOKS/$1" 2>/dev/null)
  case "$out" in
    '') echo allow ;;
    *'"permissionDecision": "deny"'*) echo deny ;;
    *'"permissionDecision": "ask"'*) echo ask ;;
    *) echo other ;;
  esac
}

# --- 1. budget ---------------------------------------------------------------------------------------------
# budget <label> <hook> <max programs> <command>
budget() {
  local label="$1" hook="$2" max="$3" out n
  event "$4" > "$WORK/event.json"
  : > "$WORK/started"
  out=$(cd "$WORK/proj" && PATH="$WORK/bin:$PATH" bash "$HOOKS/$hook" < "$WORK/event.json" 2>/dev/null)
  n=$(wc -l < "$WORK/started" | tr -d ' ')
  if [[ -n "$out" ]]; then
    bad "$label" "a harmless command got a decision: ${out:0:200}"
  elif (( n > max )); then
    bad "$label" "started $n programs, budget $max: $(sort "$WORK/started" | uniq -c | awk '{printf "%s x%s ", $2, $1}')"
  else
    ok "$label: $n programs (budget $max)"
  fi
}

QUOTED=$'python3 -m pytest "tests/a b.py" -q\nnpm test -- --run'
budget "guard/plain"      pre-tool-guard.sh  4 'ls -la src | head -5'
budget "guard/quoted"     pre-tool-guard.sh  8 "$QUOTED"
budget "r4/plain"         r4-mutex-check.sh  3 'ls -la src | head -5'
budget "r4/quoted"        r4-mutex-check.sh  3 "$QUOTED"
budget "commit-judge/plain" rubric-commit-judge.sh 1 'ls -la src | head -5'

# --- 2. the word search hides nothing --------------------------------------------------------------------
# expect <label> <hook> <decision> <command>
expect() {
  local got
  got="$(decision "$2" "$4")"
  if [[ "$got" == "$3" ]]; then ok "$1 -> $3"; else bad "$1" "expected $3, got $got"; fi
}

PAD="$(printf 'echo %04d; ' $(seq 1 900))"          # 9,900 characters: past the length the search is used for
expect "secrets/plain"       pre-tool-guard.sh deny 'cat secrets/key.txt'
expect "secrets/upper case"  pre-tool-guard.sh "$(printf 'cat SECRETS/key.txt\n' | grep -qiE 'cat .*secrets/' && echo deny)" 'cat SECRETS/key.txt'
expect "secrets/long text"   pre-tool-guard.sh deny "${PAD}cat secrets/key.txt"
expect "secrets/after newlines" pre-tool-guard.sh deny $'echo one\necho two\ncat secrets/key.txt'
expect "force push/plain"    pre-tool-guard.sh deny 'git push --force origin main'
expect "force push/long text" pre-tool-guard.sh deny "${PAD}git push --force origin main"
expect "hard reset/plain"    pre-tool-guard.sh deny 'git reset --hard'
expect "hook skip/plain"     pre-tool-guard.sh ask 'git commit --no-verify -m x'
expect "hook skip/long text" pre-tool-guard.sh ask "${PAD}git commit --no-verify -m x"
expect "word in a message only" pre-tool-guard.sh allow 'git commit -m "docs: say why --no-verify and secrets/ are blocked"'

# U+017F, U+212A and U+0131: whether a case-insensitive grep takes them for s, k and i depends on the platform
# and the locale. Whatever this grep says, the hook must say.
for loc in C.UTF-8 en_US.UTF-8; do
  if [[ "$(LC_ALL="$loc" locale charmap 2>/dev/null)" != UTF-8 ]]; then continue; fi
  export LC_ALL="$loc"
  for text in $'cat \u017fecrets/key.txt' $'cat secret\u017f/key.txt'; do
    want=allow
    if printf '%s' "$text" | grep -qiE 'cat[[:space:]].*secrets/'; then want=deny; fi
    expect "look-alike letter in $loc" pre-tool-guard.sh "$want" "$text"
  done
  unset LC_ALL
done

# r4: a claimed resource is still seen (the owner lookup needs a store, so an unclaimed one says so on stderr)
r4_says() {
  (cd "$WORK/proj" && event "$1" "${2:-Bash}" | bash "$HOOKS/r4-mutex-check.sh" 2>&1) | grep -oE "production-db|edge-function-deploy|production-deploy" | head -1
}
r4() {
  local got
  got="$(r4_says "$3" "${4:-Bash}")"
  if [[ "$got" == "$2" ]]; then ok "r4/$1 -> ${2:-nothing}"; else bad "r4/$1" "expected '$2', got '$got'"; fi
}
r4 "supabase push"    production-db        'npx supabase db push'
r4 "prisma deploy"    production-db        'cd app && prisma migrate deploy'
r4 "alembic"          production-db        'alembic upgrade head'
r4 "django"           production-db        'django-admin migrate'
r4 "rails"            production-db        'rails db:migrate'
r4 "function deploy"  edge-function-deploy 'firebase functions deploy'
r4 "wrangler"         production-deploy    'wrangler pages deploy dist'
r4 "fly"              production-deploy    'fly deploy'
r4 "netlify"          production-deploy    'netlify deploy --prod'
r4 "workflow run"     production-deploy    'gh workflow run site-deploy.yml'
r4 "long text"        production-db        "${PAD}npx supabase db push"
r4 "leading newline"  production-db        $'\n\nnpx supabase db push'
r4 "MCP tool"         production-db        '' mcp__db__apply_migration
r4 "word without a deploy" ''              'rg supabase docs/ && fly status'
r4 "harmless"         ''                   'ls -la'

# --- 3. the adapter reads the session id the parser would read -------------------------------------------
if [[ -f "$SUBJECT/adapters/claude-code/adapter.sh" ]]; then
  mkdir -p "$WORK/fw/adapters/claude-code" "$WORK/fw/core/hooks"
  cp "$SUBJECT/adapters/claude-code/adapter.sh" "$WORK/fw/adapters/claude-code/adapter.sh"
  # shellcheck disable=SC2016
  printf '#!/bin/bash\ncat > "$SID_IN"\nprintf "%%s|%%s" "${AGENT_SESSION_ID-unset}" "$AGENT_FRAMEWORK_ROOT"\n' > "$WORK/fw/core/hooks/show.sh"
  chmod +x "$WORK/fw/core/hooks/show.sh" "$WORK/fw/adapters/claude-code/adapter.sh"
  # sid <label> <expected id> <event text> [adapter path]
  sid() {
    local got adapter="${4:-$WORK/fw/adapters/claude-code/adapter.sh}"
    got=$(printf '%s' "$3" | env -u AGENT_SESSION_ID SID_IN="$WORK/seen" "$adapter" show.sh)
    if [[ "${got%%|*}" != "$2" ]]; then bad "adapter/$1" "expected id '$2', got '${got%%|*}'"
    elif [[ "$(cat "$WORK/seen")" != "$3" ]]; then bad "adapter/$1" "the hook did not get the event unchanged"
    elif [[ "$(cd "${got#*|}" && pwd -P)" != "$(cd "$WORK/fw" && pwd -P)" ]]; then bad "adapter/$1" "wrong root ${got#*|}"
    else ok "adapter/$1 -> $2"; fi
  }
  sid "first key"            abc-123 '{"session_id":"abc-123","tool_name":"Bash"}'
  sid "first key with blanks" abc-123 $'{\n  "session_id" : "abc-123" ,\n  "tool_name": "Bash"}'
  sid "only key"             abc-123 '{"session_id":"abc-123"}'
  sid "later key"            real    '{"tool_name":"Bash","session_id":"real"}'
  sid "same words in the input first" real '{"tool_input":{"command":"x","session_id":"fake"},"session_id":"real"}'
  sid "words inside a string" real   '{"cwd":"{\"session_id\":\"fake\"}","session_id":"real"}'
  sid "escaped characters"   'a"b'   '{"session_id":"a\"b","tool_name":"Bash"}'
  sid "no id"                unset   '{"tool_name":"Bash"}'
  sid "id that is not text"  unset   '{"session_id":7}'
  (cd "$WORK/fw/adapters" && sid "relative path" abc-123 '{"session_id":"abc-123"}' ./claude-code/adapter.sh; [[ $FAIL -eq 0 ]]) \
    && PASS=$((PASS + 1)) || FAIL=$((FAIL + 1))
fi

# --- 4. the adapter skips a hook only when that hook has nothing to do ------------------------------------
if grep -q '^nothing_to_do()' "$SUBJECT/adapters/claude-code/adapter.sh"; then
  for name in loop-write-guard.py verify-observer.py floor-guard.py; do
    printf '#!/bin/bash\ncat > /dev/null\necho ran\n' > "$WORK/fw/core/hooks/$name"
    chmod +x "$WORK/fw/core/hooks/$name"
  done
  if python3 -I - "$WORK/fw/adapters/claude-code/adapter.sh" "$HOOKS" "$WORK/loop" <<'PY'
import importlib.util
import json
import os
import re
import subprocess
import sys

adapter, hooks, loop_dir = sys.argv[1:4]
bad = checked = 0


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), os.path.join(hooks, name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def ran(hook, command, post=False, output="", env=None):
    event = {"session_id": "s1", "transcript_path": "/t/pytest.jsonl", "cwd": "/repo/tests", "permission_mode": "default",
             "hook_event_name": "PostToolUse" if post else "PreToolUse", "tool_name": "Bash",
             "tool_input": {"command": command, "description": "Do it"}}
    if post:
        event["tool_response"] = {"stdout": output, "stderr": "", "interrupted": False}
    base = {k: v for k, v in os.environ.items() if not k.startswith(("AGENT_LOOP", "AGENT_PROJECT", "CLAUDE_PROJECT"))}
    r = subprocess.run([adapter, hook], input=json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode(),
                       capture_output=True, env={**base, **(env or {})})
    return r.stdout.strip() == b"ran"


def expect(want, label, *args, **kw):
    global bad, checked
    checked += 1
    if ran(*args, **kw) != want:
        bad += 1
        print("  FAIL [skip/%s] the adapter %s the hook" % (label, "skipped" if want else "started"))


# every command that the hook itself would act on starts it; the words come from the hook's own patterns
observer = load("verify-observer")
words = sorted({w for _, p in observer._FAMILIES for w in re.findall(r"[a-z][a-z0-9-]{2,}", p)})
forms = ["%s", "%s -q x", "npm run %s", "yarn %s", "go %s ./...", "make %s", "python3 -m %s", "bash core/tests/%s.sh",
         "./x/%s.sh", "cd a && FOO=1 npx %s x", "echo a\n%s x", 'echo "\\"tool_response\\"" && %s x']
acted = 0
for word in words:
    for form in forms:
        command = form % word
        if observer.match_family(command) is not None:
            acted += 1
            expect(True, "observer " + repr(command), "verify-observer.py", command, post=True)
print("  verify-observer: %d words, %d commands it records" % (len(words), acted))
if acted < 40:
    bad += 1
    print("  FAIL [skip/observer] the patterns gave too few commands to compare")

floor = load("floor-guard")
inner = floor.BASH_PREFILTER.pattern
words = inner[inner.index("(?:") + 3:inner.rindex(")")].replace("\\.", ".").split("|")
for word in words:
    for form in ["%s x", "a; %s x", "a\n%s x", "a\t%s x", '"%s" x', "/bin/%s x", "a\x01%s x", "x %s", "x|%s", "\u00e9 %s"]:
        command = form % word
        assert floor.BASH_PREFILTER.search(command), command
        expect(True, "floor " + repr(command), "floor-guard.py", command)
print("  floor-guard: words " + " ".join(words))

# harmless commands start neither, also when the words stand elsewhere in the event
for command in ["ls -la src | head -5", "git status --short", "node server.js\necho done", "cat README.md"]:
    expect(False, "harmless " + repr(command), "verify-observer.py", command, post=True, output="pytest passed, build ok")
    expect(False, "harmless " + repr(command), "floor-guard.py", command)
expect(False, "words inside words", "floor-guard.py", "echo format normal based used")
# a command too long to look at starts them
long_command = "echo " + "x" * 7000
expect(True, "long command", "verify-observer.py", long_command, post=True)
expect(True, "long command", "floor-guard.py", long_command)

# loop-write-guard.py: the same answer as _loop_active()
guard = load("loop-write-guard")
os.makedirs(loop_dir + "/on/.agent/loop")
os.makedirs(loop_dir + "/off")
open(loop_dir + "/on/.agent/loop/active", "w").close()
on, off, flag = loop_dir + "/on", loop_dir + "/off", loop_dir + "/on/.agent/loop/active"
for env in [{"CLAUDE_PROJECT_DIR": off}, {"CLAUDE_PROJECT_DIR": on}, {"CLAUDE_PROJECT_DIR": off, "AGENT_LOOP_ACTIVE": "1"},
            {"CLAUDE_PROJECT_DIR": off, "AGENT_LOOP_ACTIVE": "0"}, {"CLAUDE_PROJECT_DIR": on, "AGENT_PROJECT_DIR": off},
            {"CLAUDE_PROJECT_DIR": off, "AGENT_PROJECT_DIR": on}, {"CLAUDE_PROJECT_DIR": off, "AGENT_LOOP_FLAG": flag},
            {"CLAUDE_PROJECT_DIR": on, "AGENT_LOOP_FLAG": off + "/none"}, {"CLAUDE_PROJECT_DIR": on, "AGENT_LOOP_FLAG": ""}]:
    for key in ("AGENT_PROJECT_DIR", "CLAUDE_PROJECT_DIR", "AGENT_LOOP_ACTIVE", "AGENT_LOOP_FLAG"):
        os.environ.pop(key, None)
    os.environ.update(env)
    want = guard._loop_active(guard._project_root())
    expect(want, "loop " + str(sorted(env)), "loop-write-guard.py", "ls", env=env)
for key in ("AGENT_PROJECT_DIR", "CLAUDE_PROJECT_DIR", "AGENT_LOOP_ACTIVE", "AGENT_LOOP_FLAG"):
    os.environ.pop(key, None)
expect(True, "loop, project unknown", "loop-write-guard.py", "ls")
print("  %d events compared, %d wrong" % (checked, bad))
sys.exit(1 if bad else 0)
PY
  then ok "adapter/skips only what has nothing to do"; else bad "adapter/skips only what has nothing to do" "see above"; fi
fi

echo
echo "hook-fork-budget-test: $PASS passed, $FAIL failed"
[[ $FAIL -eq 0 ]]
