#!/usr/bin/env python3
"""Merge Agent's Codex native hooks into a hooks.json without touching others.

Usage: merge-hooks.py <hooks.json.template> <framework-root> <target hooks.json>

Managed installations must use their registered owner; this command refuses
before writing when an ownership receipt exists. Without a receipt, legacy
entries running adapters/codex/adapter.sh are replaced by the template. Other
entries, groups, and top-level keys remain. Prints one status line; exits 1 on
unreadable input or ownership conflict.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "core/infra"))
from install_ownership import (
    OwnershipError,
    installation_lock,
    preflight,
    validate_targets,
)

OWNED_MARKER = "/adapters/codex/adapter.sh"
# The root lands inside a double-quoted shell word in each hook command.
UNSAFE_ROOT_CHARS = set('"`$\\\n')


def _owned(hook: dict) -> bool:
    return OWNED_MARKER in str(hook.get("command", ""))


def merge(existing: dict, rendered: dict) -> dict:
    out = dict(existing)
    hooks = {ev: list(groups) for ev, groups in (existing.get("hooks") or {}).items()}
    for ev, groups in list(hooks.items()):
        kept = []
        for g in groups:
            rest = [h for h in g.get("hooks", []) if not _owned(h)]
            if rest:
                kept.append(dict(g, hooks=rest))
            elif not g.get("hooks"):
                kept.append(g)
        hooks[ev] = kept
    for ev, groups in rendered["hooks"].items():
        hooks.setdefault(ev, []).extend(groups)
    out["hooks"] = {ev: groups for ev, groups in hooks.items() if groups}
    return out


def _atomic_write(path: str, body: bytes) -> None:
    validate_targets([path])
    fd, temporary = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".hooks.json.")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        validate_targets([path])
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _install(template: str, root: str, target: str) -> int:
    with open(template) as f:
        rendered = json.loads(f.read())
    for groups in rendered["hooks"].values():
        for g in groups:
            for h in g["hooks"]:
                h["command"] = h["command"].replace("{{FRAMEWORK_ROOT}}", root)
    existing: dict = {}
    if os.path.exists(target):
        try:
            with open(target) as f:
                existing = json.load(f)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"  ERROR: {target} is not valid JSON ({exc}); left untouched", file=sys.stderr)
            return 1
        if not isinstance(existing, dict):
            print(f"  ERROR: {target} is not a JSON object; left untouched", file=sys.stderr)
            return 1
    rendered.pop("description", None)
    merged = merge(existing, rendered)
    if merged == existing:
        print(f"  up-to-date: {target}")
        return 0
    # Freeze the canonical parent, never follow a final-component alias.
    real = str(Path(target).absolute().parent.resolve() / Path(target).name)
    os.makedirs(os.path.dirname(real) or ".", exist_ok=True)
    if existing:
        _atomic_write(target + ".bak", Path(real).read_bytes())
    _atomic_write(real, (json.dumps(merged, indent=2) + "\n").encode())
    kept = sum(1 for gs in merged["hooks"].values() for g in gs for h in g.get("hooks", []) if not _owned(h))
    note = f" (kept {kept} non-Agent hook(s); backup {os.path.basename(target)}.bak)" if existing else ""
    print(f"  installed: {target}{note}")
    return 0


def main() -> int:
    if len(sys.argv) != 4:
        print(__doc__.strip().splitlines()[2], file=sys.stderr)
        return 2
    template, root, target = sys.argv[1:]
    if UNSAFE_ROOT_CHARS & set(root):
        print(f"  ERROR: checkout path {root!r} contains a shell-active character; move the "
              "checkout to a plain path — hooks.json left untouched", file=sys.stderr)
        return 1
    home = Path(target).absolute().parent.resolve()
    target = str(home / Path(target).name)
    try:
        validate_targets([target, target + ".bak"])
        preflight(home)
        with installation_lock(home):
            validate_targets([target, target + ".bak"])
            preflight(home)
            return _install(template, root, target)
    except (OSError, OwnershipError) as exc:
        print(f"  ERROR: installation ownership: {exc}; hooks.json left untouched", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
