#!/usr/bin/env bash
# Doctor must distinguish discoverable projections from unavailable skills.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
mkdir -p "$WORK/home" "$WORK/skills" "$WORK/generated/code-tour"
printf '# isolated config\n' > "$WORK/config.toml"
for source in "$ROOT"/skills/*/ "$ROOT"/extras/skills/*/; do
    [[ -f "$source/SKILL.md" ]] || continue
    ln -s "${source%/}" "$WORK/skills/$(basename "$source")"
done
doctor() {
    (cd "$WORK/home" && env -u CODEX_HOME -u CLAUDE_CONFIG_DIR -u GEMINI_SETTINGS \
        -u AGENT_GATE_SINK_DIR -u AGENT_GATE_SINK_TEST_RUN \
        HOME="$WORK/home" CODEX_CONFIG="$WORK/config.toml" \
        CODEX_SKILLS_DIR="$WORK/skills" bash "$ROOT/setup.sh" --doctor)
}
OUT="$(doctor)"
[[ "$OUT" == *'codex skills — all '*'harness skills linked'* ]] || exit 1
printf 'PASS canonical links recognized\n'
printf '# generated projection\n' > "$WORK/generated/code-tour/SKILL.md"
ln -sfn "$WORK/generated/code-tour" "$WORK/skills/code-tour"
BEFORE="$(readlink "$WORK/skills/code-tour")"
OUT="$(doctor)"
[[ "$OUT" == *'codex skills — '*'external/generated'*'provenance unverified'* ]] || exit 1
[[ "$OUT" != *'harness skills unavailable'* ]] || exit 1
[[ "$(readlink "$WORK/skills/code-tour")" == "$BEFORE" ]] || exit 1
[[ "$(cat "$WORK/generated/code-tour/SKILL.md")" == '# generated projection' ]] || exit 1
printf 'PASS valid generated projection visible and unchanged\n'
ln -sfn "$WORK/not-present" "$WORK/skills/code-tour"
OUT="$(doctor)"
[[ "$OUT" == *'harness skills unavailable'*'code-tour:broken-link'* ]] || exit 1
printf 'PASS broken link identified\n'
mkdir "$WORK/empty"
ln -sfn "$WORK/empty" "$WORK/skills/code-tour"
OUT="$(doctor)"
[[ "$OUT" == *'harness skills unavailable'*'code-tour:missing-SKILL.md'* ]] || exit 1
printf 'PASS missing skill document identified\n'
printf '4/4 projection checks passed\n'
