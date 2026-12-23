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

FAKE_KEY="sk-$(printf 'Z9%.0s' $(seq 1 24))"
FAKE_TOKEN="s3cr3t$(printf 'x%.0s' $(seq 1 10))"

mkrepo() { # mkrepo <name> -> work tree on branch feat, with origin/main; hooks not linked yet
  local d="$TMP_ROOT/$1"
  mkdir -p "$d"
  git init -q --bare -b main "$d/remote.git"
  git init -q -b main "$d/work"
  (cd "$d/work" && git config user.email t@example.com && git config user.name t \
    && git config commit.gpgsign false && echo base > README.md && git add README.md \
    && git commit -q -m base && git remote add origin "$d/remote.git" \
    && git push -q origin main 2>/dev/null && git checkout -q -b feat)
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
git -C "$W" push -q origin feat >/dev/null 2>&1; PUSH_RC=$?
[[ $PUSH_RC -ne 0 ]] && ! git -C "$TMP_ROOT/consumer/remote.git" rev-parse -q --verify feat >/dev/null
check "real git push is rejected and nothing reaches the remote" $?

echo
echo "=== what the repo or the user has set does not switch the scan off ==="
git -C "$W" config color.ui always
git -C "$W" config diff.external true
run_hook "$W"
[[ $RC -eq 15 ]]; check "color.ui=always + diff.external: fake key still blocks (exit 15)" $?
W="$(mkrepo bytes)"; link_hooks "$W"
commit_text "$W" src/app.py "token = \"$FAKE_KEY\"  # caf"$'\351'
# A UTF-8 locale (GNU grep drops such a line as binary) and a strict stdin (python raises).
LC_ALL=C.UTF-8 PYTHONUTF8=0 PYTHONIOENCODING=utf-8:strict run_hook "$W"
[[ $RC -eq 15 ]]; check "fake key on a line with a Latin-1 byte still blocks (exit 15)" $?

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
echo "=== Results: $PASS passed, $FAIL failed ==="
[[ "$FAIL" -eq 0 ]]
