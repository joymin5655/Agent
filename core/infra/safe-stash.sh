#!/usr/bin/env bash
# Safe stash — persistent backup for blocking-untracked files during rebase / worktree ops.
#
# Why: when `git rebase` blocks on an untracked file, moving it to /tmp is unsafe
# (system cleanup can wipe /tmp at any time). Use git stash --include-untracked OR
# this helper, which stores snapshots under ~/.agent/backup/.
#
# Usage:
#   safe-stash.sh save <branch-slug>           # snapshot all untracked files
#   safe-stash.sh save <branch-slug> <path>... # snapshot specific paths only
#   safe-stash.sh restore <branch-slug>        # restore the most recent snapshot for slug
#   safe-stash.sh list                         # list snapshots, newest first
#   safe-stash.sh prune <days>                 # delete snapshots older than N days
#
# Storage:
#   ~/.agent/backup/YYYY-MM-DD-HHMMSS-<slug>/...
#   Override with $SAFE_STASH_ROOT env var.

set -euo pipefail

BACKUP_ROOT="${SAFE_STASH_ROOT:-$HOME/.agent/backup}"
REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"

mkdir -p "$BACKUP_ROOT"

usage() {
  cat <<'USAGE' >&2
safe-stash.sh — persistent backup for blocking-untracked files

USAGE:
  safe-stash.sh save <branch-slug> [<path>...]
  safe-stash.sh restore <branch-slug>
  safe-stash.sh list
  safe-stash.sh prune <days>

ENV:
  SAFE_STASH_ROOT   override backup root (default ~/.agent/backup)
USAGE
  exit 2
}

cmd_save() {
  local slug="${1:-}"
  [[ -z "$slug" ]] && usage
  shift || true

  local stamp; stamp="$(date +%Y-%m-%d-%H%M%S)"
  local dest="$BACKUP_ROOT/${stamp}-${slug}"
  mkdir -p "$dest"

  if [[ $# -eq 0 ]]; then
    # NUL-separated: the line form quotes non-ASCII names, which are then not file names.
    # A file, not a process substitution, so that a failing git still stops the script.
    # Not local: the EXIT trap removes it when a failing command ends the script.
    list="$(mktemp "${TMPDIR:-/tmp}/safe-stash.XXXXXX")"
    trap 'rm -f "$list"' EXIT
    git -C "$REPO_ROOT" ls-files -z --others --exclude-standard > "$list"
    if [[ ! -s "$list" ]]; then
      echo "safe-stash: no untracked files to save" >&2
      rmdir "$dest"
      return 0
    fi
    while IFS= read -r -d '' f; do
      mkdir -p "$dest/$(dirname "$f")"
      cp -p "$REPO_ROOT/$f" "$dest/$f"
    done < "$list"
  else
    for p in "$@"; do
      local abs="$REPO_ROOT/$p"
      [[ ! -e "$abs" ]] && { echo "safe-stash: skip missing $p" >&2; continue; }
      mkdir -p "$dest/$(dirname "$p")"
      cp -rp "$abs" "$dest/$p"
    done
  fi

  echo "snapshot -> $dest"
  echo "  restore: core/infra/safe-stash.sh restore $slug"
}

cmd_restore() {
  local slug="${1:-}"
  [[ -z "$slug" ]] && usage

  # The name is the stamp cmd_save writes, then exactly the slug. Globs sort, so the last is newest.
  local latest="" dir
  for dir in "$BACKUP_ROOT"/[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]-[0-9][0-9][0-9][0-9][0-9][0-9]-"$slug"; do
    [[ -d "$dir" ]] && latest="$dir"
  done
  if [[ -z "$latest" ]]; then
    echo "no snapshot found for slug: $slug" >&2
    return 1
  fi

  echo "Restoring from $latest -> $REPO_ROOT"
  (cd "$latest" && find . -type f -print0) | while IFS= read -r -d '' rel; do
    rel="${rel#./}"
    local target="$REPO_ROOT/$rel"
    if [[ -e "$target" ]]; then
      echo "  $rel -> already exists in repo (skipped)"
      continue
    fi
    mkdir -p "$(dirname "$target")"
    cp -p "$latest/$rel" "$target"
    echo "  $rel -> restored"
  done
  echo "restore complete (existing files preserved)"
}

cmd_list() {
  if [[ ! -d "$BACKUP_ROOT" ]] || [[ -z "$(ls -A "$BACKUP_ROOT" 2>/dev/null)" ]]; then
    echo "(no snapshots)"
    return 0
  fi
  ls -1t "$BACKUP_ROOT" | while read -r dir; do
    local count size
    count="$(find "$BACKUP_ROOT/$dir" -type f 2>/dev/null | wc -l | tr -d ' ')"
    size="$(du -sh "$BACKUP_ROOT/$dir" 2>/dev/null | awk '{print $1}')"
    echo "  $dir  ($count files, $size)"
  done
}

cmd_prune() {
  local days="${1:-}"
  [[ -z "$days" ]] && usage
  if ! [[ "$days" =~ ^[0-9]+$ ]]; then
    echo "days must be a positive integer" >&2
    return 1
  fi
  local removed=0
  while IFS= read -r dir; do
    [[ -z "$dir" ]] && continue
    rm -rf "$dir"
    echo "  removed $dir"
    removed=$((removed + 1))
  done < <(find "$BACKUP_ROOT" -maxdepth 1 -type d -mtime +"$days" -not -path "$BACKUP_ROOT" 2>/dev/null)
  echo "pruned $removed snapshot(s) older than $days day(s)"
}

case "${1:-}" in
  save)    shift; cmd_save "$@" ;;
  restore) shift; cmd_restore "$@" ;;
  list)    shift; cmd_list ;;
  prune)   shift; cmd_prune "$@" ;;
  -h|--help|help|"") usage ;;
  *) echo "unknown: $1" >&2; usage ;;
esac
