#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
tmp="$(mktemp -d -t cntc-)"
trap 'rm -rf "$tmp"' EXIT
TMPDIR="$tmp" python3 "$ROOT/core/tests/continuity-hook-test.py"
