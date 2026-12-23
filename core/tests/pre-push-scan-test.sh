#!/usr/bin/env bash
# pre-push-scan-test.sh — the two python scans in core/git-hooks/pre-push (credential in the
# remote URL, W-3; secrets in the pushed diff, Layer 6) also run in a repo that does NOT vendor
# core/, and say so when they cannot.
#
# setup.sh --project gives such a repo a .git-hooks-framework symlink to core/git-hooks, so the
# scans have to be found beside the hook, not under the root of the repo being pushed. Every case
# builds a throwaway repo and feeds the hook the stdin line git would; one case is a real push to
# a local bare remote. No network. Fake keys are assembled at run time so that this file carries
# no secret literal.
#
# Usage: bash core/tests/pre-push-scan-test.sh
set -u

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
HOOKS="$REPO_ROOT/core/git-hooks"

PASS=0
FAIL=0
check() {
  local name="$1" cond="$2"
  if [[ "$cond" -eq 0 ]]; then echo "  ok   [$name]"; PASS=$((PASS + 1))
  else echo "  FAIL [$name]"; FAIL=$((FAIL + 1)); fi
}

TMP_ROOT="$(mktemp -d)"
trap 'rm -rf "$TMP_ROOT"' EXIT
unset AGENT_SECRET_KEYWORDS
# Only what a case sets itself: the caller's git config (hooksPath, gpgsign, textconv …) stays out.
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1

FAKE_KEY="sk-$(printf 'Z9%.0s' $(seq 1 24))"
FAKE_TOKEN="s3cr3t$(printf 'x%.0s' $(seq 1 10))"

mkrepo() { # mkrepo <name> -> work tree on branch feat, with origin/main; hooks not linked yet
  local d="$TMP_ROOT/$1"
  mkdir -p "$d"
  git init -q --bare -b main "$d/remote.git"
  git init -q -b main "$d/work"
  (cd "$d/work" && git config user.email t@example.com && git config user.name t \
    && echo base > README.md && git add README.md && git commit -q -m base \
    && git remote add origin "$d/remote.git" && git push -q origin main 2>/dev/null \
    && git checkout -q -b feat)
  echo "$d/work"
}
link_hooks() { # the layout setup.sh --project makes
  ln -s "$HOOKS" "$1/.git-hooks-framework"
  git -C "$1" config core.hooksPath .git-hooks-framework
}
commit_text() { # commit_text <work> <file> <text>
  mkdir -p "$(dirname "$1/$2")"
  printf '%s\n' "$3" > "$1/$2"
  git -C "$1" add -- "$2" && git -C "$1" -c core.hooksPath=/dev/null commit -q -m change
}
run_hook() { # run_hook <work> [hooks dir] -> RC / ERR
  local sha
  sha="$(git -C "$1" rev-parse HEAD)"
  ERR="$(cd "$1" && printf 'refs/heads/feat %s refs/heads/feat %040d\n' "$sha" 0 \
    | "${2:-.git-hooks-framework}/pre-push" origin 2>&1 >/dev/null)"; RC=$?
}
run_refs() { # run_refs <work> "<branch> <local sha> [remote sha]"... -> RC / ERR
  local work="$1" spec branch sha remote lines=""
  shift
  for spec in "$@"; do
    read -r branch sha remote <<< "$spec"
    lines+="refs/heads/$branch $sha refs/heads/$branch ${remote:-$(printf '%040d' 0)}"$'\n'
  done
  ERR="$(cd "$work" && printf '%s' "$lines" | .git-hooks-framework/pre-push origin 2>&1 >/dev/null)"; RC=$?
}
none_skipped() { [[ "$ERR" != *"skipping diff scan"* && "$ERR" != *"skipping remote URL scan"* ]]; }

echo "=== consumer repo (symlinked hooks, no core/): the pushed diff is scanned ==="
W="$(mkrepo consumer)"; link_hooks "$W"
commit_text "$W" src/app.py "x = 1"
run_hook "$W"
[[ $RC -eq 0 ]] && none_skipped; check "clean push passes and neither scan was skipped" $?
commit_text "$W" docs/keys.md "example: $FAKE_KEY"
run_hook "$W"
[[ $RC -eq 0 ]] && none_skipped; check "docs/ stays exempt" $?
commit_text "$W" src/app.py "token = \"$FAKE_KEY\""
run_hook "$W"
[[ $RC -eq 15 && "$ERR" == *"secret patterns detected"* ]]; check "fake key blocks (exit 15)" $?
[[ "$ERR" == *"(sk-...)"* && "$ERR" != *"$FAKE_KEY"* ]]
check "the block names the kind of secret, never the value" $?
PUSH_ERR="$(git -C "$W" push -q origin feat 2>&1)"; PUSH_RC=$?
[[ $PUSH_RC -ne 0 && "$PUSH_ERR" == *"secret patterns detected"* ]] \
  && ! git -C "$TMP_ROOT/consumer/remote.git" rev-parse -q --verify feat >/dev/null
check "real git push is rejected by the scan and nothing reaches the remote" $?

echo
echo "=== the pushed text is scanned, not what git is set up to show for it ==="
git -C "$W" config color.ui always
run_hook "$W"
[[ $RC -eq 15 ]]; check "color.ui=always: fake key still blocks (exit 15)" $?
git -C "$W" config --unset color.ui
git -C "$W" config diff.external true
run_hook "$W"
[[ $RC -eq 15 ]]; check "diff.external: fake key still blocks (exit 15)" $?
git -C "$W" config --unset diff.external
echo '*.py diff=filter' > "$W/.git/info/attributes"
git -C "$W" config diff.filter.textconv true
run_hook "$W"
[[ $RC -eq 15 ]]; check "textconv that shows nothing: fake key still blocks (exit 15)" $?
W="$(mkrepo decrypt)"; link_hooks "$W"
commit_text "$W" src/app.py "CIPHERTEXT"
echo '*.py diff=filter' > "$W/.git/info/attributes"
git -C "$W" config diff.filter.textconv "sed s/CIPHERTEXT/$FAKE_KEY/"
run_hook "$W"
[[ $RC -eq 0 ]] && none_skipped; check "textconv that decrypts: the encrypted file passes" $?
W="$(mkrepo bytes)"; link_hooks "$W"
commit_text "$W" src/app.py "token = \"$FAKE_KEY\"  # caf"$'\351'
# A UTF-8 locale (GNU grep drops such a line as binary) and a strict stdin (python raises).
LC_ALL=C.UTF-8 PYTHONUTF8=0 PYTHONIOENCODING=utf-8:strict run_hook "$W"
[[ $RC -eq 15 ]]; check "fake key on a line with a Latin-1 byte still blocks (exit 15)" $?

echo
echo "=== every branch of one push is scanned, not the last one only ==="
mkdir "$TMP_ROOT/gl"  # a gitleaks that only writes down the git log options it was given
printf '#!/bin/sh\nfor a; do case "$a" in --log-opts=*) echo "${a#--log-opts=}" > "$LOG_OPTS" ;; esac; done\n' \
  > "$TMP_ROOT/gl/gitleaks"
chmod +x "$TMP_ROOT/gl/gitleaks"
gitleaks_reads() { # gitleaks_reads <work> <refs as for run_refs>... -> the commits gitleaks would read
  : > "$1/gitleaks.toml"
  PATH="$TMP_ROOT/gl:$PATH" LOG_OPTS="$TMP_ROOT/log-opts" run_refs "$@"
  # shellcheck disable=SC2046  # one option per word, the way gitleaks splits them
  git -C "$1" log --format=%H $(cat "$TMP_ROOT/log-opts")
}
W="$(mkrepo two)"; link_hooks "$W"
commit_text "$W" src/app.py "token = \"$FAKE_KEY\""
git -C "$W" checkout -q -b clean main
commit_text "$W" src/other.py "x = 1"
KEYED="$(git -C "$W" rev-parse feat)"; CLEAN="$(git -C "$W" rev-parse clean)"
run_refs "$W" "feat $KEYED" "clean $CLEAN"
[[ $RC -eq 15 ]]; check "fake key on the first of two branches blocks (exit 15)" $?
run_refs "$W" "clean $CLEAN" "feat $KEYED"
[[ $RC -eq 15 ]]; check "fake key on the last of two branches blocks (exit 15)" $?
READ="$(gitleaks_reads "$W" "feat $KEYED" "clean $CLEAN")"
[[ "$READ" == *"$KEYED"* && "$READ" == *"$CLEAN"* ]]; check "gitleaks reads the commits of both branches" $?

echo
echo "=== a push with nothing of its own to compare with is still scanned ==="
unpushed() { # unpushed <name> <text> -> work tree with two commits on main and an empty remote
  local w="$TMP_ROOT/$1/work"
  git init -q --bare -b main "$TMP_ROOT/$1/remote.git"
  git init -q -b main "$w"
  git -C "$w" config user.email t@example.com
  git -C "$w" config user.name t
  git -C "$w" remote add origin "$TMP_ROOT/$1/remote.git"
  link_hooks "$w"
  commit_text "$w" src/app.py "$2"
  commit_text "$w" README.md base
  echo "$w"
}
W="$(unpushed first-key "token = \"$FAKE_KEY\"")"
PUSH_ERR="$(git -C "$W" push -q origin main 2>&1)"; PUSH_RC=$?
[[ $PUSH_RC -ne 0 && "$PUSH_ERR" == *"secret patterns detected"* ]] \
  && ! git -C "$TMP_ROOT/first-key/remote.git" rev-parse -q --verify main >/dev/null
check "first push of a repo: a fake key in it is rejected and nothing reaches the remote" $?
[[ "$(gitleaks_reads "$W" "main $(git -C "$W" rev-parse main)")" == "$(git -C "$W" log --format=%H main)" ]]
check "first push of a repo: gitleaks reads every commit" $?
W="$(unpushed first-clean "x = 1")"
PUSH_ERR="$(git -C "$W" push -q origin main 2>&1)"; PUSH_RC=$?
[[ $PUSH_RC -eq 0 && "$PUSH_ERR" == *"scanning everything"*"pre-push checks passed"* ]] \
  && git -C "$TMP_ROOT/first-clean/remote.git" rev-parse -q --verify main >/dev/null
check "first push of a clean repo goes through" $?
W="$(mkrepo second)"; link_hooks "$W"
commit_text "$W" src/app.py "token = \"$FAKE_KEY\""
git -C "$W" update-ref refs/remotes/origin/main HEAD  # origin has the key; the new remote has nothing
git init -q --bare "$TMP_ROOT/second/public.git"
git -C "$W" remote add public "$TMP_ROOT/second/public.git"
PUSH_ERR="$(git -C "$W" push -q public feat 2>&1)"; PUSH_RC=$?
[[ $PUSH_RC -ne 0 && "$PUSH_ERR" == *"secret patterns detected"* ]]
check "first push to a second remote: what only origin has is scanned too" $?

# A fake key that is already on the remote's default branch: only a push that adds one may block.
for base in main trunk; do
  W="$(mkrepo "on-$base")"; link_hooks "$W"
  commit_text "$W" src/old.py "token = \"$FAKE_KEY\""
  git -C "$W" update-ref "refs/remotes/origin/$base" HEAD
  if [[ $base == trunk ]]; then
    git -C "$W" symbolic-ref refs/remotes/origin/HEAD refs/remotes/origin/trunk
    git -C "$W" update-ref -d refs/remotes/origin/main
  fi
  commit_text "$W" src/app.py "x = 1"
  run_hook "$W"
  [[ $RC -eq 0 && "$ERR" != *"NOT scanned"* ]]
  check "default branch $base: a new branch is compared with it, not scanned as a whole" $?
  HERE="$(git -C "$W" rev-parse HEAD)"
  run_refs "$W" "feat $HERE $(printf '%040d' 1)"
  [[ $RC -eq 0 && "$ERR" != *"NOT scanned"* ]]
  check "default branch $base: so is a branch whose remote commit this clone does not have" $?
  commit_text "$W" src/app.py "token = \"$FAKE_KEY\""
  run_hook "$W"
  [[ $RC -eq 15 ]]; check "default branch $base: a fake key the new branch adds blocks (exit 15)" $?
done
KEYED="$(git -C "$W" rev-parse HEAD)"
commit_text "$W" src/other.py "x = 1"
run_refs "$W" "feat $(git -C "$W" rev-parse HEAD) $KEYED"
[[ $RC -eq 0 && "$ERR" != *"NOT scanned"* ]]
check "a branch the remote already has: only what the push adds is scanned" $?

echo
echo "=== on a terminal the colours are escape codes ==="
# A pty stands in for the terminal; the newline keeps the read from waiting on a silent hook.
TTY_ERR="$(python3 -c '
import os, pty, subprocess, sys
master, slave = pty.openpty()
subprocess.run([".git-hooks-framework/pre-push", "origin"], cwd=sys.argv[1],
               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=slave)
os.write(slave, b"\n")
print(ascii(os.read(master, 65536)))
' "$W")"
[[ "$TTY_ERR" == *'\x1b[0;32m'* && "$TTY_ERR" != *'\\033'* ]]
check "the hook prints the escape character, not a backslash and three digits" $?

echo
echo "=== scan-push-diff.py shows at most four characters of a matched value ==="
Q24="$(printf 'q7%.0s' $(seq 1 12))"
masked() { # masked <name> <pushed text> <value in it>
  local out rc
  out="$(printf '%s\n' "$2" | python3 "$HOOKS/scan-push-diff.py" 2>&1)"; rc=$?
  [[ $rc -eq 1 && "$out" == *"${3:0:4}***"* && "$out" != *"${3:0:5}"* ]]; check "$1" $?
}
masked "sk- key"        "k = \"$FAKE_KEY\""           "$FAKE_KEY"
masked "JWT"            "t = \"eyJ$Q24.eyJ$Q24.$Q24\"" "eyJ$Q24.eyJ$Q24.$Q24"
masked "keyword value"  "API_KEY = \"$Q24\""          "$Q24"

echo
echo "=== consumer repo: the remote URL is scanned ==="
W="$(mkrepo url)"; link_hooks "$W"
commit_text "$W" src/app.py "x = 1"
git -C "$W" remote set-url origin "https://alice:${FAKE_TOKEN}@example.invalid/o/r.git"
run_hook "$W"
[[ $RC -eq 1 && "$ERR" == *"remote URL embeds a credential"* ]]
check "credential in the remote URL blocks (exit 1)" $?
[[ "$ERR" == *"***@example.invalid"* && "$ERR" != *"$FAKE_TOKEN"* ]]
check "the credential is redacted in the output" $?

echo
echo "=== which copy runs ==="
W="$(mkrepo stub)"; link_hooks "$W"
commit_text "$W" src/app.py "token = \"$FAKE_KEY\""
mkdir -p "$W/core/git-hooks"
echo 'raise SystemExit(0)' > "$W/core/git-hooks/scan-push-diff.py"
run_hook "$W"
[[ $RC -eq 15 ]]; check "the copy beside the hook wins over one the pushed repo ships" $?

W="$(mkrepo alone)"
commit_text "$W" src/app.py "token = \"$FAKE_KEY\""
mkdir -p "$W/hooks"
cp "$HOOKS/pre-push" "$W/hooks/pre-push"
run_hook "$W" hooks
[[ $RC -eq 0 && "$ERR" == *"skipping diff scan"* && "$ERR" == *"skipping remote URL scan"* ]]
check "hook file copied on its own: passes, and both scans say they were skipped" $?
mkdir -p "$W/core/git-hooks"
cp "$HOOKS/scan-push-diff.py" "$HOOKS/scan-remote-url.py" "$W/core/git-hooks/"
run_hook "$W" hooks
[[ $RC -eq 15 ]] && none_skipped
check "hook file copied on its own: the repo's own core/git-hooks is still used" $?

echo
echo "=== a scan that cannot run says so; it neither blocks nor passes in silence ==="
W="$(mkrepo cannot)"; link_hooks "$W"
commit_text "$W" src/app.py "x = 1"
mkdir "$TMP_ROOT/bin"
printf '#!/bin/sh\nexit 127\n' > "$TMP_ROOT/bin/python3"  # a pyenv shim without that version
chmod +x "$TMP_ROOT/bin/python3"
PATH="$TMP_ROOT/bin:$PATH" run_hook "$W"
[[ $RC -eq 0 && "$ERR" == *"skipping diff scan"* && "$ERR" == *"skipping remote URL scan"* ]]
check "python3 on PATH that cannot start counts as missing, not as a finding" $?
[[ "$ERR" != *"NOT scanned"* ]]; check "(control) a commit git can read was compared" $?
run_refs "$W" "feat $(printf '%040d' 7)"
[[ $RC -eq 0 && "$ERR" == *"NOT scanned"* ]]
check "a commit git cannot read: the hook says it was not scanned" $?
commit_text "$W" src/app.py "token = \"$FAKE_KEY\""
run_refs "$W" "gone $(printf '%040d' 7)" "feat $(git -C "$W" rev-parse HEAD)"
[[ $RC -eq 15 && "$ERR" == *"NOT scanned"* ]]
check "a commit git cannot read does not hide the next branch: its fake key blocks" $?

echo
echo "=== Results: $PASS passed, $FAIL failed ==="
[[ "$FAIL" -eq 0 ]]
