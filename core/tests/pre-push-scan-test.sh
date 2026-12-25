#!/usr/bin/env bash
# pre-push-scan-test.sh — the two python scans in core/git-hooks/pre-push (credential in the
# remote URL, W-3; secrets in the pushed diff, Layer 6) also run in a repo that does NOT vendor
# core/, and say so when they cannot.
#
# setup.sh --project gives such a repo a .git-hooks-framework symlink to core/git-hooks, so the
# scans have to be found beside the hook, not under the root of the repo being pushed. Every case
# builds a throwaway repo and either feeds the hook the stdin lines git would or really pushes to a
# local bare remote. No network. Fake keys are assembled at run time so that this file carries no
# secret literal.
#
# What the scans read is tested here too: every ref of the push, each compared with what the remote
# being pushed to has.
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
gitleaks_reads "$W" "feat $CLEAN" "same $CLEAN" >/dev/null
[[ "$(wc -w < "$TMP_ROOT/log-opts")" -eq 1 ]]; check "two names for one commit: it is read once" $?
run_refs "$W" "gone $(printf '%040d' 0)" "clean $CLEAN" "apart $(git -C "$W" commit-tree -m apart "feat^{tree}")"
[[ $RC -eq 15 && "$ERR" == *"all of it counts as new"* ]]
check "with a deleted branch and a clean one, a branch that shares nothing with the remote: its fake key blocks" $?

echo
echo "=== new is what the remote being pushed to does not have ==="
unhooked() { git -C "$1" -c core.hooksPath=/dev/null "${@:2}"; }  # unhooked <work> <git arguments>
bare() { git init -q --bare -b main "$1"; }
rejected() { [[ $PUSH_RC -ne 0 && "$PUSH_ERR" == *"secret patterns detected"* ]]; }
push() { PUSH_ERR="$(git -C "$1" push -q "${@:2}" 2>&1)"; PUSH_RC=$?; }  # push <work> <arguments>
unpushed() { # unpushed <name> <text> -> work tree with two commits on main and an empty remote
  local w="$TMP_ROOT/$1/work"
  bare "$TMP_ROOT/$1/remote.git"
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
push "$W" origin main
rejected && ! git -C "$TMP_ROOT/first-key/remote.git" rev-parse -q --verify main >/dev/null
check "first push of a repo: a fake key in it is rejected and nothing reaches the remote" $?
[[ "$(gitleaks_reads "$W" "main $(git -C "$W" rev-parse main)")" == "$(git -C "$W" log --format=%H main)" ]]
check "first push of a repo: gitleaks reads every commit" $?
W="$(unpushed first-clean "x = 1")"
push "$W" origin main
[[ $PUSH_RC -eq 0 && "$PUSH_ERR" == *"all of it counts as new"*"pre-push checks passed"* ]] \
  && git -C "$TMP_ROOT/first-clean/remote.git" rev-parse -q --verify main >/dev/null
check "first push of a clean repo goes through" $?

# origin has the key already, and the remote-tracking refs say so. Three ways to push to another,
# empty repository, which may be public: a second remote, a push URL, a new URL for origin.
W="$(mkrepo moved)"; link_hooks "$W"
commit_text "$W" src/app.py "token = \"$FAKE_KEY\""
unhooked "$W" push -q origin feat:main
bare "$TMP_ROOT/moved/public.git"
git -C "$W" remote add public "$TMP_ROOT/moved/public.git"
push "$W" public feat
rejected; check "a second remote: what only origin has is scanned" $?
git -C "$W" config remote.origin.pushurl "$TMP_ROOT/moved/public.git"
push "$W" origin feat
rejected; check "origin with a push URL: what only its fetch URL has is scanned" $?
git -C "$W" config --unset remote.origin.pushurl
git -C "$W" remote set-url origin "$TMP_ROOT/moved/public.git"
push "$W" origin feat
rejected; check "origin with a new URL: what only the old one had is scanned" $?

W="$(mkrepo rewound)"; link_hooks "$W"
commit_text "$W" src/app.py "token = \"$FAKE_KEY\""
TAKEN_OFF="$(git -C "$W" rev-parse HEAD)"
unhooked "$W" push -q origin feat:main
git -C "$TMP_ROOT/rewound/remote.git" update-ref refs/heads/main "$TAKEN_OFF^"  # not fetched since
commit_text "$W" src/app.py "x = 1"
[[ "$(gitleaks_reads "$W" "feat $(git -C "$W" rev-parse HEAD)")" == *"$TAKEN_OFF"* ]]
check "a commit that was taken off the remote is new again" $?

# Somebody else has pushed since the last fetch, so the remote's only tip is not in this clone.
others_push() { # others_push <repo dir> <commit> -> the remote's main is now a new commit on top of it
  git clone -q "$1/remote.git" "$1/other"
  git -C "$1/other" config user.email o@example.com
  git -C "$1/other" config user.name o
  git -C "$1/other" reset -q --hard "$2"
  commit_text "$1/other" src/theirs.py "y = 1"
  git -C "$1/other" push -q --force origin main
}
W="$(mkrepo moved-on)"; link_hooks "$W"
commit_text "$W" src/old.py "token = \"$FAKE_KEY\""
commit_text "$W" src/old.py "x = 1"
unhooked "$W" push -q origin feat:main
others_push "$TMP_ROOT/moved-on" origin/main
THEIRS="$(git -C "$TMP_ROOT/moved-on/other" commit-tree -m theirs "main^{tree}")"
# A branch that W does not follow, and a tag.
git -C "$TMP_ROOT/moved-on/other" push -q origin "$THEIRS:refs/heads/theirs" "$THEIRS:refs/tags/theirs"
commit_text "$W" src/app.py "x = 1"
HERE="$(git -C "$W" rev-parse HEAD)"
git -C "$W" tag mine
git -C "$W" config fetch.prune true
git -C "$W" config fetch.pruneTags true
# A partial clone gets a commit it does not have when git looks for it (from git 2.44 that can be turned off).
if git --no-lazy-fetch version >/dev/null 2>&1; then git -C "$W" config remote.origin.promisor true; fi
REFS="$(git -C "$W" for-each-ref)"
READ="$(GIT_TRACE_PACKET="$TMP_ROOT/packets" gitleaks_reads "$W" "feat $HERE" 2>&1)"
[[ "$READ" == "$HERE" ]]; check "a remote that moved on since the last fetch: only the new commit is read" $?
[[ "$REFS" == "$(git -C "$W" for-each-ref)" ]]
check "getting its new tip moves no ref and adds or removes no tag, whatever git fetch is set up to do" $?
has() { GIT_NO_LAZY_FETCH=1 git -C "$W" cat-file -e "$1" 2>/dev/null; }
has "$(git -C "$TMP_ROOT/moved-on/other" rev-parse main)" && ! has "$THEIRS"
check "it gets the branch this clone follows, not the others" $?
grep -q "have $(git -C "$W" rev-parse origin/main)" "$TMP_ROOT/packets" && ! grep -q "have $HERE" "$TMP_ROOT/packets"
check "it tells the remote of no commit that the remote never had" $?
mkdir "$TMP_ROOT/no-fetch"  # a git that cannot fetch
printf '#!/bin/sh\ncase " $* " in *" fetch "*) exit 1 ;; esac\nexec "%s" "$@"\n' "$(command -v git)" \
  > "$TMP_ROOT/no-fetch/git"
chmod +x "$TMP_ROOT/no-fetch/git"
LATER="$(git -C "$TMP_ROOT/moved-on/other" commit-tree -m more -p main "main^{tree}")"
git -C "$TMP_ROOT/moved-on/other" push -q origin "$LATER:refs/heads/main"
PATH="$TMP_ROOT/no-fetch:$PATH" run_hook "$W"
[[ $RC -eq 0 && "$ERR" == *"all of it counts as new"* ]] \
  && [[ "$(PATH="$TMP_ROOT/no-fetch:$PATH" gitleaks_reads "$W" "feat $HERE")" == "$(git -C "$W" log --format=%H)" ]]
check "a new tip that cannot be fetched: everything is read, not only what the last fetch lacks" $?
W="$(mkrepo moved-off)"; link_hooks "$W"
commit_text "$W" src/app.py "token = \"$FAKE_KEY\""
unhooked "$W" push -q origin feat:main
others_push "$TMP_ROOT/moved-off" "origin/main^"
run_hook "$W"
[[ $RC -eq 15 ]]; check "a commit taken off a remote that has moved on since: its fake key blocks" $?

# insteadOf: this user reads from a mirror and pushes to the public repository itself.
W="$(mkrepo mirrored)"; link_hooks "$W"
commit_text "$W" src/app.py "token = \"$FAKE_KEY\""
MIRROR="$TMP_ROOT/mirrored/mirror.git"; PUBLIC="$TMP_ROOT/mirrored/public=1.git"
bare "$MIRROR"
bare "$PUBLIC"
unhooked "$W" push -q "$MIRROR" feat:main
git -C "$W" remote set-url origin "$PUBLIC"
git -C "$W" config "url.$MIRROR.insteadOf" "$PUBLIC"
git -C "$W" config "url.$PUBLIC.pushInsteadOf" "$PUBLIC"
push "$W" origin feat
rejected && [[ "$PUSH_ERR" != *"going by the last fetch"* ]]
check "a mirror to read from: the remote is asked, not the mirror, also with a = in its URL" $?
GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=protocol.file.allow GIT_CONFIG_VALUE_0=never run_hook "$W"
[[ "$ERR" == *"going by the last fetch"* ]]; check "git settings from the environment stay in force" $?

# git prints a branch name as the remote sends it, newline and all.
W="$(mkrepo named)"; link_hooks "$W"
commit_text "$W" src/app.py "token = \"$FAKE_KEY\""
mkdir "$TMP_ROOT/liar"
printf '#!/bin/sh\ncase " $* " in *" ls-remote "*) printf "%s\\trefs/heads/x\\nHEAD\\n"; exit ;; esac\nexec "%s" "$@"\n' \
  "$(git -C "$W" rev-parse main)" "$(command -v git)" > "$TMP_ROOT/liar/git"
chmod +x "$TMP_ROOT/liar/git"
PATH="$TMP_ROOT/liar:$PATH" run_hook "$W"
[[ $RC -eq 15 ]]; check "a remote with a branch called x<newline>HEAD: what it does not have is scanned" $?

# A fake key that is already on the remote's only branch: only a push that adds one may block.
for base in main trunk; do
  W="$(mkrepo "on-$base")"; link_hooks "$W"
  commit_text "$W" src/old.py "token = \"$FAKE_KEY\""
  OLD="$(git -C "$W" rev-parse HEAD)"
  commit_text "$W" src/old.py "x = 1"
  unhooked "$W" push -q origin "$OLD:refs/heads/$base"
  [[ $base == main ]] || git -C "$TMP_ROOT/on-$base/remote.git" update-ref -d refs/heads/main
  run_hook "$W"
  [[ $RC -eq 0 && "$ERR" != *"NOT scanned"* ]]
  check "default branch $base: a new branch is compared with it, not scanned as a whole" $?
  run_refs "$W" "feat $(git -C "$W" rev-parse HEAD) $(printf '%040d' 1)"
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
unhooked "$W" push -q origin feat
commit_text "$W" src/app.py "x = 1"
unhooked "$W" push -q origin feat
run_refs "$W" "v1 $KEYED"
[[ $RC -eq 0 ]]; check "a tag on an old commit: what the remote has deleted since is not new" $?
git -C "$W" checkout -q -b topic "$OLD^"
commit_text "$W" src/topic.py "x = 1"
BEFORE="$(git -C "$W" rev-parse HEAD)"
git -C "$W" checkout -q -B topic "$KEYED"
commit_text "$W" src/topic.py "x = 1"
run_refs "$W" "topic $(git -C "$W" rev-parse HEAD) $BEFORE"
[[ $RC -eq 0 ]]; check "a rebased branch: what the remote has on another branch is not new" $?

W="$(mkrepo silent)"; link_hooks "$W"
commit_text "$W" src/old.py "token = \"$FAKE_KEY\""
unhooked "$W" push -q origin feat:main
commit_text "$W" src/app.py "x = 1"
git -C "$W" remote set-url origin "$TMP_ROOT/silent/gone.git"
run_hook "$W"
[[ $RC -eq 0 && "$ERR" == *"going by the last fetch"*"NOT scanned"* ]]
check "a remote that does not answer: its last fetch is used, and the hook says what that can miss" $?

echo
echo "=== what git hands the hook ==="
W="$(mkrepo stdin)"; link_hooks "$W"
run_refs "$W" "old $(printf '%040d' 0)" "older $(printf '%064d' 0)"
[[ $RC -eq 0 && "$ERR" == *"no diff to scan"* && "$ERR" != *"NOT scanned"* ]]
check "deleted branches, in a SHA-1 and a SHA-256 repo: nothing to scan" $?
commit_text "$W" src/app.py "token = \"$FAKE_KEY\""
HERE="$(git -C "$W" rev-parse HEAD)"
ERR="$(cd "$W" && printf ':/fix typo %s refs/heads/x %040d\n' "$HERE" 0 \
  | .git-hooks-framework/pre-push origin 2>&1 >/dev/null)"; RC=$?
[[ $RC -eq 15 ]]; check "a local ref with spaces in it does not shift the commit: its fake key blocks" $?
ERR="$(cd "$W" && printf 'refs/heads/x %s refs/heads/x %040d' "$HERE" 0 \
  | .git-hooks-framework/pre-push origin 2>&1 >/dev/null)"; RC=$?
[[ $RC -eq 15 ]]; check "a last line without its newline is read too: its fake key blocks" $?
# 10,001 files on each of two branches. hook_config.py takes more than 20,000 names as a hit.
W="$(mkrepo many)"; link_hooks "$W"
mkdir -p "$W/.agent"
printf 'risk_areas:\n  payment:\n    pattern: "^pay/"\n    decision: deny\n' > "$W/.agent/hook-config.yml"
BLOB="$(git -C "$W" hash-object -w README.md)"
seq 1 10001 | sed "s|.*|100644 $BLOB	big/f&|" | git -C "$W" update-index --index-info
TREE="$(git -C "$W" write-tree)"
run_refs "$W" "a $(git -C "$W" commit-tree -m a -p HEAD "$TREE")" "b $(git -C "$W" commit-tree -m b -p HEAD "$TREE")"
[[ $RC -eq 0 && "$ERR" != *payment* ]]
check "a file on several branches is listed once: the list stays under the limit" $?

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
echo "=== scan-push-diff.py: a key name with words in front, and the names of secret-content-scan.py ==="
pushed() { printf '%s\n' "$1" | python3 "$HOOKS/scan-push-diff.py" >/dev/null 2>&1; }
blocks() { local rc; pushed "$2"; rc=$?; [[ $rc -eq 1 ]]; check "$1" $?; }
passes() { pushed "$2"; check "$1" $?; }
for name in OPENAI_API_KEY MY_API_TOKEN APP_SERVICE_ROLE_KEY MY_CLIENT_SECRET MY_GITHUB_TOKEN RAPIDAPI_KEY; do
  blocks "$name blocks" "$name = \"$Q24\""
done
IFS='|' read -r -a SOURCE_NAMES <<< "$(grep -o 'AWS_SECRET_ACCESS_KEY|[A-Z_|]*' "$REPO_ROOT/core/hooks/secret-content-scan.py")"
MISSED=""
for name in "${SOURCE_NAMES[@]}"; do pushed "$name: '$Q24'" && MISSED+=" $name"; done
[[ ${#SOURCE_NAMES[@]} -ge 20 && -z "$MISSED" ]]; check "every name of secret-content-scan.py blocks (missed:$MISSED)" $?
passes "placeholder <your-key> passes" 'OPENAI_API_KEY="<your-key>"'
# shellcheck disable=SC2016  # the literal text of a variable reference is what is pushed
passes "a variable reference passes" 'MY_API_TOKEN="$MY_API_TOKEN_FROM_THE_ENVIRONMENT"'
# shellcheck disable=SC2016
passes "a braced variable reference passes" 'DATABASE_URL="${DATABASE_URL_FROM_THE_ENVIRONMENT}"'
passes "a short value passes" 'OPENAI_API_KEY="test-key"'
passes "a longer name that goes on after the keyword passes" "GITHUB_PATH = \"$Q24\""

echo
echo "=== consumer repo: the remote URL is scanned ==="
W="$(mkrepo url)"; link_hooks "$W"
commit_text "$W" src/app.py "x = 1"
# Nothing listens there. "==" is how base64 ends; git -c takes the first "=" for the end of a setting's name.
git -C "$W" remote set-url origin "https://alice:${FAKE_TOKEN}==@127.0.0.1:9/o/r.git"
run_hook "$W"
[[ $RC -eq 1 && "$ERR" == *"remote URL embeds a credential"* ]]
check "credential in the remote URL blocks (exit 1)" $?
[[ "$ERR" == *"***@127.0.0.1"* && "$ERR" != *"$FAKE_TOKEN"* ]]
check "the credential is redacted in the output, git's own message included" $?
run_refs "$W" "gone $(printf '%040d' 7)"
[[ $RC -eq 1 && "$ERR" == *"NOT scanned"*"remote URL embeds a credential"* ]]
check "it blocks too when git can read nothing of the push" $?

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
HERE="$(git -C "$W" rev-parse HEAD)"
[[ "$(gitleaks_reads "$W" "gone $(printf '%040d' 7)" "feat $HERE" 2>/dev/null)" == *"$HERE"* ]]
check "nor does it hide the next branch from gitleaks, which reads nothing when one range fails" $?
rm "$TMP_ROOT/log-opts"
PATH="$TMP_ROOT/gl:$PATH" LOG_OPTS="$TMP_ROOT/log-opts" run_refs "$W" "gone $(printf '%040d' 7)"
[[ $RC -eq 0 && ! -e "$TMP_ROOT/log-opts" ]]
check "with no range to read, gitleaks is not run: it would take that for the whole history" $?

echo
echo "=== Results: $PASS passed, $FAIL failed ==="
[[ "$FAIL" -eq 0 ]]
