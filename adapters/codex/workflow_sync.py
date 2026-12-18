#!/usr/bin/env python3
"""Project trusted skill sources into Codex without editing those sources.

Configuration is machine-private JSON.  ``skills_dir`` and ``state_dir`` are
absolute paths; each skill supplies ``name``, ``source`` (a directory or SKILL.md)
and ``package_root``. Optional body_override/resources_dir, description, prefix,
suffix and implicit fields adapt runtime behavior while keeping one source of
truth. ``adopt_paths`` maps an existing target path to fingerprint(path), never
to a guess based on its name. No tool trust or runtime configuration is changed.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

VERSION = 1
NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}\Z")
# Match merge-hooks.py's root interpolation boundary. These bindings can occur
# inside source-provided double-quoted shell arguments, rather than argv arrays.
UNSAFE_ROOT_CHARS = set('"`$\\\n')
CONTROL_RESOURCES = {
    ".git", ".hg", ".svn", ".github", ".gitignore", ".gitattributes", ".gitmodules",
    ".claude-plugin", ".codex-plugin", ".agents", ".mcp.json", "mcp.json",
    "plugin.json", "hooks.json", "hooks",
}


class SyncError(ValueError):
    """An invalid source or ownership boundary; the installed copy stays put."""


class RecoveryError(SyncError):
    """Interrupted or conflicting state needs attention; do not promise rollback."""


def _hash(value: Any) -> str:
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def fingerprint(path: str | Path) -> str:
    """Hash a tree without following symlinks, including its root object type."""
    path = Path(path)
    digest = hashlib.sha256()

    def visit(item: Path, relative: str) -> None:
        try:
            mode = item.lstat().st_mode
        except FileNotFoundError:
            digest.update(json.dumps([relative, "missing"]).encode())
            return
        if stat.S_ISLNK(mode):
            row = [relative, "link", os.readlink(item)]
        elif stat.S_ISDIR(mode):
            row = [relative, "dir", stat.S_IMODE(mode)]
        elif stat.S_ISREG(mode):
            row = [relative, "file", stat.S_IMODE(mode)]
        else:
            raise SyncError(f"unsupported filesystem object: {item}")
        digest.update(json.dumps(row, ensure_ascii=False).encode())
        digest.update(b"\0")
        if stat.S_ISREG(mode):
            with item.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
        elif stat.S_ISDIR(mode):
            for child in sorted(item.iterdir()):
                visit(child, relative + "/" + child.name)

    visit(path, ".")
    return "sha256:" + digest.hexdigest()


def _absolute(value: Any, field: str, *, anchor: bool = False) -> str:
    if not isinstance(value, str) or not value or not Path(value).is_absolute():
        raise SyncError(f"{field} must be an absolute path")
    path = Path(value)
    if ".." in path.parts:
        raise SyncError(f"{field} cannot contain parent traversal")
    if anchor:
        if path.is_symlink():
            raise SyncError(f"{field} cannot be a symlink")
        # Resolve configured parent aliases (e.g. a platform temporary directory)
        # once. All later writes stay under these canonical anchors.
        return str(path.parent.resolve() / path.name)
    resolved = str(path.resolve())
    if UNSAFE_ROOT_CHARS & (set(value) | set(resolved)):
        raise SyncError(f"{field} contains unsafe shell binding characters")
    return resolved


def _discover(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Expand only explicitly trusted roots, fresh on each invocation.

    With source_roots present, skills[] supplies runtime overrides rather than a
    second inventory. A deleted source must not survive through its old static
    source path. Source/resource bindings are rediscovered, including symlinks.
    """
    roots = config["source_roots"]
    if not isinstance(roots, list):
        raise SyncError("source_roots must be a list")
    allowed = {"prefix", "suffix", "description", "implicit", "body_override"}
    overrides: dict[str, dict[str, Any]] = {}
    for item in config.get("skills", []):
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            raise SyncError("invalid explicit skill override")
        if item["name"] in overrides:
            raise SyncError("duplicate explicit skill override")
        overrides[item["name"]] = {key: value for key, value in item.items() if key in allowed}
    extra = config.get("skill_overrides", {})
    if not isinstance(extra, dict):
        raise SyncError("skill_overrides must be an object")
    for name, item in extra.items():
        if not isinstance(item, dict) or set(item) - (allowed | {"resources_dir"}):
            raise SyncError("invalid dynamic skill override fields")
        overrides.setdefault(name, {}).update(item)
    found: dict[str, dict[str, Any]] = {}
    for root in roots:
        if not isinstance(root, dict):
            raise SyncError("invalid trusted source root")
        directory = Path(_absolute(root.get("path"), "source_roots.path"))
        if not directory.is_dir():
            raise SyncError("trusted skill source root is unavailable")
        package = root.get("package_root")
        package = _absolute(package, "source_roots.package_root") if package is not None else None
        defaults = root.get("defaults", {})
        if not isinstance(defaults, dict) or set(defaults) - allowed:
            raise SyncError("invalid trusted source defaults")
        for child in sorted(directory.iterdir()):
            if child.is_symlink() and not child.exists():
                raise SyncError("trusted skill source has a broken symlink")
            source = child / "SKILL.md"
            if not source.is_file():
                continue
            name = child.name.replace("_", "-")
            if name in found:
                raise SyncError(f"ambiguous skill name in trusted roots: {name}")
            found[name] = {**defaults, "name": name, "source": str(source),
                           "package_root": package or str(child.resolve()),
                           "resources_dir": str(child.resolve()), **overrides.get(name, {})}
    return [found[name] for name in sorted(found)]


def load_config(config: str | Path | dict[str, Any]) -> dict[str, Any]:
    if isinstance(config, dict):
        data = dict(config)
    else:
        try:
            data = json.loads(Path(config).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SyncError("cannot read workflow configuration") from exc
    if not isinstance(data, dict):
        raise SyncError("workflow configuration must be an object")
    for key in ("skills_dir", "state_dir"):
        data[key] = _absolute(data.get(key), key, anchor=True)
    skills_root, state_root = (Path(data[k]) for k in ("skills_dir", "state_dir"))
    if skills_root == state_root or skills_root in state_root.parents or state_root in skills_root.parents:
        raise SyncError("skills_dir and state_dir must be separate trees")
    if "harness_root" in data:
        data["harness_root"] = _absolute(data["harness_root"], "harness_root")
    if "source_roots" in data:
        data["skills"] = _discover(data)
    if not isinstance(data.get("skills"), list):
        raise SyncError("skills must be a list")
    skills, names = [], set()
    for raw in data["skills"]:
        if not isinstance(raw, dict):
            raise SyncError("each skill must be an object")
        item = dict(raw)
        name = item.get("name")
        if not isinstance(name, str) or not NAME.fullmatch(name) or ".." in name:
            raise SyncError("invalid skill name")
        if name in names:
            raise SyncError(f"duplicate skill name: {name}")
        names.add(name)
        for field in ("source", "package_root"):
            item[field] = _absolute(item.get(field), field)
        for field in ("body_override", "resources_dir"):
            if field in item:
                item[field] = _absolute(item[field], field)
        for field in ("prefix", "suffix", "description"):
            if field in item and not isinstance(item[field], str):
                raise SyncError(f"{name}: {field} must be text")
        if "implicit" in item and not isinstance(item["implicit"], bool):
            raise SyncError(f"{name}: implicit must be boolean")
        skills.append(item)
    data["skills"] = skills
    replacements = data.get("replacements", {})
    if not isinstance(replacements, dict) or not all(
        isinstance(k, str) and k and isinstance(v, str) for k, v in replacements.items()
    ):
        raise SyncError("replacements must map nonempty strings to strings")
    data["replacements"] = replacements
    adopts = data.get("adopt_paths", {})
    if not isinstance(adopts, dict) or not all(
        isinstance(k, str) and Path(k).is_absolute() and isinstance(v, str)
        for k, v in adopts.items()
    ):
        raise SyncError("adopt_paths must map absolute targets to fingerprints")
    # Never resolve the final target: it can deliberately be a legacy symlink.
    data["adopt_paths"] = {str(Path(k).parent.resolve() / Path(k).name): v for k, v in adopts.items()}
    return data


def _split_markdown(text: str) -> tuple[str, str]:
    match = re.match(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)(.*)\Z", text, re.DOTALL)
    if not match:
        raise SyncError("skill must have a closed YAML frontmatter block")
    header, body = match.groups()
    if not re.search(r"^name:\s*\S", header, re.MULTILINE) or not re.search(r"^description:", header, re.MULTILINE):
        raise SyncError("skill frontmatter needs name and description")
    return header, body


def _field_span(header: str, key: str) -> tuple[list[str], int, int]:
    lines = header.splitlines()
    found = [i for i, line in enumerate(lines) if line.startswith(key + ":")]
    if len(found) != 1:
        raise SyncError(f"frontmatter needs exactly one {key}")
    start = found[0]
    end = start + 1
    while end < len(lines) and (not lines[end].strip() or lines[end][0].isspace()):
        end += 1
    return lines, start, end


def _fold_lines(lines: list[str]) -> str:
    """Fold ordinary scalar lines; keep paragraph and more-indented breaks."""
    if not lines:
        return ""
    leading = 0
    while leading < len(lines) and not lines[leading]:
        leading += 1
    if leading == len(lines):
        return "\n" * max(0, leading - 1)
    result = "\n" * leading + lines[leading]
    for previous, current in zip(lines[leading:], lines[leading + 1:]):
        separator = ("" if not previous and current else "\n" if not current or not previous
                     or previous.startswith(" ") or current.startswith(" ") else " ")
        result += separator + current
    return result


def _description(header: str) -> str:
    """Recover the source description scalar without parsing unrelated metadata.

    Source prose sometimes contains bare apostrophes inside its outer YAML
    quotes. Keep that text, then emit a valid JSON-quoted YAML scalar. This is
    deliberately a description reader, never a generic YAML object evaluator.
    """
    lines, start, end = _field_span(header, "description")
    inline = lines[start].split(":", 1)[1].strip()
    following = lines[start + 1:end]
    block = re.fullmatch(r"([|>])([1-9+-]*)(?:\s+#.*)?", inline)
    if block:
        style, options = block.groups()
        digits = [int(char) for char in options if char.isdigit()]
        if len(digits) > 1 or sum(char in "+-" for char in options) > 1:
            raise SyncError("invalid description block indicator")
        nonempty = [line for line in following if line.strip()]
        indent = digits[0] if digits else min((len(line) - len(line.lstrip(" ")) for line in nonempty), default=0)
        if any(len(line) - len(line.lstrip(" ")) < indent for line in nonempty):
            raise SyncError("invalid description indentation")
        content = [line[indent:] if line.strip() else "" for line in following]
        value = "\n".join(content) if style == "|" else _fold_lines(content)
        value += "\n" if content else ""
        return value.rstrip("\n") if "-" in options else value if "+" in options else value.rstrip("\n") + ("\n" if content else "")
    value = _fold_lines([inline, *[line.strip() for line in following]]).strip()
    if value.startswith("'"):
        match = re.fullmatch(r"'(.*)'(?:\s+#.*)?", value, re.DOTALL)
        if not match:
            raise SyncError("description single quote is not closed")
        return match.group(1).replace("''", "'")
    if value.startswith('"'):
        match = re.fullmatch(r'"(.*)"(?:\s+#.*)?', value, re.DOTALL)
        if not match:
            raise SyncError("description double quote is not closed")
        inner = match.group(1)
        try:
            parsed = json.loads('"' + inner + '"')
            if isinstance(parsed, str):
                return parsed
        except ValueError:
            pass
        escapes = {"0": "\0", "a": "\a", "b": "\b", "t": "\t", "n": "\n", "v": "\v",
                   "f": "\f", "r": "\r", "e": "\x1b", " ": " ", '"': '"', "/": "/", "\\": "\\",
                   "N": "\x85", "_": "\xa0", "L": "\u2028", "P": "\u2029"}

        def decode(match: re.Match) -> str:
            token = match.group(1)
            return chr(int(token[1:], 16)) if token[0] in "xuU" else escapes[token]

        return re.sub(r'\\([0abtnvfre "/\\N_LP]|x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8})', decode, inner)
    return value


def _field(header: str, key: str, value: str) -> str:
    lines, start, end = _field_span(header, key)
    lines[start:end] = [key + ": " + json.dumps(value, ensure_ascii=False)]
    return "\n".join(lines)


def _request_only(header: str) -> bool:
    if not any(line.startswith("disable-model-invocation:") for line in header.splitlines()):
        return False
    lines, start, end = _field_span(header, "disable-model-invocation")
    value = "\n".join(lines[start:end]).split(":", 1)[1].strip()
    match = re.fullmatch(r"(true|false)(?:\s+#.*)?", value, re.IGNORECASE)
    if not match:
        raise SyncError("source invocation policy must be boolean")
    return match.group(1).lower() == "true"


def _version_metadata(header: str) -> tuple[str, str]:
    if not any(line.startswith("version:") for line in header.splitlines()):
        return header, ""
    lines, start, end = _field_span(header, "version")
    raw = "\n".join(lines[start:end]).rstrip()
    value = _description("description:" + raw[len("version:"):])
    header = "\n".join(lines[:start] + lines[end:])
    if not any(line.startswith("metadata:") for line in header.splitlines()):
        return header.rstrip() + "\nmetadata:\n  version: " + json.dumps(value, ensure_ascii=False), raw
    lines, start, end = _field_span(header, "metadata")
    # Existing flow/scalar metadata stays untouched; its source version is still
    # retained verbatim in the body instead of risking a destructive YAML merge.
    if not re.fullmatch(r"metadata:\s*(?:#.*)?", lines[start]):
        return header, raw
    contents = [line for line in lines[start + 1:end] if line.strip() and not line.lstrip().startswith("#")]
    indent = min((len(line) - len(line.lstrip(" ")) for line in contents), default=2)
    key = "version"
    existing = "\n".join(lines[start + 1:end])
    if re.search(rf"^ {{{indent}}}(?:version|'version'|\"version\")\s*:", existing, re.MULTILINE):
        key = "source_version"
    if re.search(rf"^ {{{indent}}}(?:{key}|'{key}'|\"{key}\")\s*:", existing, re.MULTILINE):
        return header, raw
    lines.insert(end, " " * indent + key + ": " + json.dumps(value, ensure_ascii=False))
    return "\n".join(lines), raw


def _legacy_hints(header: str, version_hint: str = "") -> tuple[str, str]:
    """Move only known non-Codex metadata, keeping its source text intact."""
    hints = [version_hint] if version_hint else []
    for key in ("when_to_use", "tools", "disable-model-invocation"):
        if any(line.startswith(key + ":") for line in header.splitlines()):
            lines, start, end = _field_span(header, key)
            hints.append("\n".join(lines[start:end]).rstrip())
            header = "\n".join(lines[:start] + lines[end:])
    if not hints:
        return header, ""
    note = ("## Source invocation hints and tool contract\n\n"
            "The following legacy source metadata retains its invocation scope and role constraints. "
            "Use native tool equivalents under the current host permissions. "
            "These source tool names do not configure a sandbox.\n\n")
    return header, note + "\n\n".join(hints)


def _implicit_yaml(text: str, allowed: bool) -> str:
    lines = text.splitlines()
    roots = [i for i, line in enumerate(lines) if re.match(r"^policy\s*:", line)]
    value = "true" if allowed else "false"
    setting = "  allow_implicit_invocation: " + value
    if not roots:
        return text.rstrip() + ("\n" if text.strip() else "") + "policy:\n" + setting + "\n"
    if len(roots) != 1 or not re.fullmatch(r"policy\s*:\s*(?:#.*)?", lines[roots[0]]):
        raise SyncError("implicit policy override needs a block-style policy mapping")
    start = roots[0] + 1
    end = start
    while end < len(lines) and (not lines[end].strip() or lines[end][0].isspace() or lines[end].startswith("#")):
        end += 1
    keys = [i for i in range(start, end) if re.match(r"^  allow_implicit_invocation\s*:", lines[i])]
    if len(keys) > 1:
        raise SyncError("duplicate implicit invocation policy")
    if keys:
        lines[keys[0]] = setting
    else:
        lines.insert(start, setting)
    return "\n".join(lines) + "\n"


def _render(item: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    source = Path(item["source"])
    source_file = source / "SKILL.md" if source.is_dir() else source
    package = Path(item["package_root"])
    if not source_file.is_file() or not package.is_dir():
        raise SyncError(f"{item['name']}: source or package root is unavailable")
    header, body = _split_markdown(source_file.read_text(encoding="utf-8"))
    source_description = _description(header)
    description = item.get("description", source_description)
    description_hint = ""
    if any(char in description or char in source_description for char in "<>"):
        description_hint = "## Source description (verbatim)\n\n" + source_description
    description = description.replace("<", "‹").replace(">", "›")
    implicit = False if _request_only(header) else item.get("implicit")
    header = _field(header, "name", item["name"])
    header = _field(header, "description", description)
    header, version_hint = _version_metadata(header)
    header, legacy_hints = _legacy_hints(header, version_hint)
    override_hash = None
    if "body_override" in item:
        override = Path(item["body_override"])
        body = override.read_text(encoding="utf-8")
        if body.startswith("---\n"):
            _, body = _split_markdown(body)
        override_hash = fingerprint(override)
    body = "\n\n".join(part.strip() for part in [item.get("prefix", ""), body, description_hint, legacy_hints, item.get("suffix", "")] if part.strip())
    for old, new in config["replacements"].items():
        body = body.replace(old, new)
    text = "---\n" + header + "\n---\n\n" + body.rstrip() + "\n"
    text = text.replace("${CLAUDE_PLUGIN_ROOT}", str(package)).replace("${PLUGIN_ROOT}", str(package))
    text = text.replace("${PACKAGE_ROOT}", str(package)).replace("${SKILL_SOURCE}", str(source_file))
    text = text.replace("${SKILL_ROOT}", str(source_file.parent))
    if "harness_root" in config:
        text = text.replace("${AGENT_HARNESS_ROOT}", config["harness_root"])
    if any(token in text for token in ("${CLAUDE_PLUGIN_ROOT}", "${PLUGIN_ROOT}", "${AGENT_HARNESS_ROOT}")):
        raise SyncError(f"{item['name']}: unresolved package root")
    resources = Path(item.get("resources_dir", source_file.parent))
    if not resources.is_dir():
        raise SyncError(f"{item['name']}: resources directory is unavailable")
    files, links = {"SKILL.md": text}, {}
    for child in sorted(resources.iterdir()):
        if child.name in {"SKILL.md", source_file.name} | CONTROL_RESOURCES:
            continue
        if child.name == "agents" and implicit is not None:
            if not child.is_dir():
                raise SyncError(f"{item['name']}: agents resource must be a directory")
            for asset in sorted(child.iterdir()):
                if asset.name != "openai.yaml":
                    links["agents/" + asset.name] = str(asset.resolve())
        else:
            links[child.name] = str(child.resolve())
    if implicit is not None:
        metadata = resources / "agents/openai.yaml"
        old_yaml = metadata.read_text(encoding="utf-8") if metadata.exists() else ""
        files["agents/openai.yaml"] = _implicit_yaml(old_yaml, implicit)
    source_hash = _hash({"source": fingerprint(source_file), "resources": fingerprint(resources),
                         "override": override_hash})
    result = {"name": item["name"], "source": str(source_file), "package_root": str(package),
              "source_hash": source_hash, "files": files, "links": links}
    result["render_hash"] = _hash(result)
    return result


def _atomic_json(path: Path, data: dict[str, Any]) -> None:
    fd, temporary = tempfile.mkstemp(prefix=".workflow-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(data, stream, ensure_ascii=False, sort_keys=True, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.lexists(temporary):
            os.unlink(temporary)


def _read_json(path: Path) -> Any:
    if path.is_symlink():
        raise SyncError(f"state file cannot be a symlink: {path.name}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SyncError(f"cannot read state file: {path.name}") from exc


def _anchors(config: dict[str, Any], *, create: bool = False) -> None:
    for key in ("skills_dir", "state_dir"):
        path = Path(config[key])
        if path.is_symlink() or path.resolve() != path:
            raise SyncError(f"{key} changed into a symlink")
        if path.exists() and not path.is_dir():
            raise SyncError(f"{key} is not a directory")
        if create:
            path.mkdir(parents=True, exist_ok=True, mode=0o700)


@contextmanager
def _lock(config: dict[str, Any], *, write: bool) -> Iterator[None]:
    _anchors(config, create=write)
    path = Path(config["state_dir"]) / ".lock"
    if not write and not os.path.lexists(path):
        yield
        return
    flags = (os.O_RDWR | os.O_CREAT) if write else os.O_RDONLY
    fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise SyncError("workflow lock is not a regular file")
        deadline = time.monotonic() + 10
        while True:
            try:
                fcntl.flock(fd, (fcntl.LOCK_EX if write else fcntl.LOCK_SH) | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise SyncError("workflow synchronization is busy") from None
                time.sleep(0.05)
        _anchors(config)
        yield
    finally:
        os.close(fd)


def _validate_manifest(data: Any, config: dict[str, Any]) -> dict[str, Any]:
    if (not isinstance(data, dict) or data.get("version") != VERSION
            or data.get("skills_dir") != config["skills_dir"] or not isinstance(data.get("skills"), dict)):
        raise SyncError("manifest does not match this workflow installation")
    for name, entry in data["skills"].items():
        if not isinstance(name, str) or not NAME.fullmatch(name) or ".." in name or not isinstance(entry, dict):
            raise SyncError("invalid managed skill entry")
        expected = Path(config["state_dir"]) / "generations" / name / str(entry.get("render_hash"))
        if not re.fullmatch(r"[a-f0-9]{64}", str(entry.get("render_hash"))) or str(expected) != entry.get("generation"):
            raise SyncError("managed generation escaped its state directory")
    return data


def _manifest(config: dict[str, Any]) -> dict[str, Any] | None:
    path = Path(config["state_dir"]) / "manifest.json"
    return _validate_manifest(_read_json(path), config) if os.path.lexists(path) else None


def _owned_issue(name: str, entry: dict[str, Any], config: dict[str, Any]) -> str | None:
    target = Path(config["skills_dir"]) / name
    generation = Path(entry["generation"])
    if (generation.is_symlink() or not generation.is_dir() or generation.resolve() != generation
            or fingerprint(generation) != entry.get("installed_hash")):
        return f"{name}: managed generation changed; preserving it"
    if os.path.lexists(target) and (not target.is_symlink() or os.readlink(target) != str(generation)):
        return f"{name}: target is no longer the managed pointer; preserving it"
    return None


def _plan(config: dict[str, Any], renders: dict[str, Any], old: dict[str, Any] | None) -> dict[str, Any]:
    previous = old["skills"] if old else {}
    conflicts, changed, removed = [], [], []
    for name, entry in previous.items():
        issue = _owned_issue(name, entry, config)
        if issue:
            conflicts.append(issue)
    for name, render in renders.items():
        target = Path(config["skills_dir"]) / name
        if name not in previous and os.path.lexists(target):
            approved = config["adopt_paths"].get(str(target))
            if approved is None or fingerprint(target) != approved:
                conflicts.append(f"{name}: existing path is not owned or explicitly fingerprinted")
        if name not in previous or previous[name]["render_hash"] != render["render_hash"] or not os.path.lexists(target):
            changed.append(name)
    removed = sorted(set(previous) - set(renders))
    return {"status": "conflict" if conflicts else "outdated" if changed or removed else "current",
            "changed": sorted(changed), "removed": removed, "conflicts": conflicts, "errors": [],
            "skill_names": sorted(renders)}


def _stage(config: dict[str, Any], render: dict[str, Any]) -> dict[str, Any]:
    parent = Path(config["state_dir"]) / "generations" / render["name"]
    if parent.is_symlink() or parent.parent.is_symlink():
        raise SyncError("generation parent cannot be a symlink")
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = Path(tempfile.mkdtemp(prefix=".staging-", dir=parent))
    target = parent / render["render_hash"]
    try:
        for relative, text in render["files"].items():
            path = temporary / relative
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            path.write_text(text, encoding="utf-8")
            path.chmod(0o600)
        for relative, source in render["links"].items():
            path = temporary / relative
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            path.symlink_to(source, target_is_directory=Path(source).is_dir())
        installed_hash = fingerprint(temporary)
        if os.path.lexists(target):
            if target.is_symlink() or fingerprint(target) != installed_hash:
                raise SyncError(f"{render['name']}: existing generation was modified")
        else:
            os.replace(temporary, target)
        return {k: render[k] for k in ("source", "package_root", "source_hash", "render_hash")} | {
            "generation": str(target), "installed_hash": installed_hash,
        }
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)


def _pointer(target: Path, generation: str) -> None:
    temporary = target.parent / (".workflow-link-" + uuid.uuid4().hex)
    try:
        temporary.symlink_to(generation, target_is_directory=True)
        os.replace(temporary, target)
    finally:
        if os.path.lexists(temporary):
            temporary.unlink()


def _restore(config: dict[str, Any], snapshot: dict[str, Any]) -> None:
    for name, before in reversed(list(snapshot["targets"].items())):
        target = Path(config["skills_dir"]) / name
        after = snapshot["after"].get(name)
        is_after = target.is_symlink() and os.readlink(target) == after
        if before["kind"] == "managed":
            previous = before["generation"]
            if target.is_symlink() and os.readlink(target) == previous:
                continue
            if os.path.lexists(target) and not is_after:
                raise SyncError(f"{name}: target changed during restore")
            _pointer(target, previous)
        elif before["kind"] == "adopted":
            saved = Path(before["backup"])
            if os.path.lexists(saved):
                if os.path.lexists(target) and not is_after:
                    raise SyncError(f"{name}: target changed during restore")
                if is_after:
                    target.unlink()
                os.replace(saved, target)
            elif fingerprint(target) != before["fingerprint"]:
                raise SyncError(f"{name}: adopted backup is unavailable")
        elif os.path.lexists(target):
            if not is_after:
                raise SyncError(f"{name}: new path changed during restore")
            target.unlink()


def _snapshot(config: dict[str, Any], backup_value: Any) -> dict[str, Any]:
    if not isinstance(backup_value, str):
        raise RecoveryError("invalid workflow backup path")
    backup = Path(backup_value)
    parent = Path(config["state_dir"]) / "backups"
    if (backup.parent != parent or not re.fullmatch(r"[a-f0-9]{32}", backup.name)
            or backup.resolve() != backup or not backup.is_dir()):
        raise RecoveryError("backup escaped its state directory")
    data = _read_json(backup / "transaction.json")
    if (not isinstance(data, dict) or data.get("version") != VERSION
            or not isinstance(data.get("targets"), dict) or not isinstance(data.get("after"), dict)):
        raise RecoveryError("invalid workflow backup")
    previous = _validate_manifest(data["manifest"], config) if data.get("manifest") is not None else None
    for name, before in data["targets"].items():
        if not NAME.fullmatch(name) or ".." in name or not isinstance(before, dict):
            raise RecoveryError("invalid backup target")
        kind = before.get("kind")
        if kind == "managed":
            entry = previous["skills"].get(name) if previous else None
            if not entry or before.get("generation") != entry["generation"]:
                raise RecoveryError("backup does not own its previous generation")
            generation = Path(entry["generation"])
            if (generation.resolve() != generation or not generation.is_dir()
                    or fingerprint(generation) != entry.get("installed_hash")):
                raise RecoveryError(f"{name}: previous generation changed")
        elif kind == "adopted":
            if before.get("backup") != str(backup / "adopted" / name):
                raise RecoveryError("adopted backup escaped its transaction")
            saved = Path(before["backup"])
            if os.path.lexists(saved) and fingerprint(saved) != before.get("fingerprint"):
                raise RecoveryError(f"{name}: adopted backup changed")
        elif kind != "missing":
            raise RecoveryError("invalid backup ownership kind")
        after = data["after"].get(name)
        if after is not None:
            path = Path(after)
            if path.parent != Path(config["state_dir"]) / "generations" / name or not re.fullmatch(r"[a-f0-9]{64}", path.name):
                raise RecoveryError("backup generation escaped its state directory")
    if set(data["after"]) != set(data["targets"]):
        raise RecoveryError("backup operation lists differ")
    return data


def _write_manifest(config: dict[str, Any], data: dict[str, Any] | None) -> None:
    path = Path(config["state_dir"]) / "manifest.json"
    if data is None:
        path.unlink(missing_ok=True)
    else:
        _atomic_json(path, data)


def _recover(config: dict[str, Any]) -> str | None:
    pending = Path(config["state_dir"]) / "pending.json"
    if not os.path.lexists(pending):
        return None
    journal = _read_json(pending)
    snapshot = _snapshot(config, journal.get("backup"))
    current = _manifest(config)
    if journal.get("operation") == "rollback":
        before = _validate_manifest(journal.get("manifest_before"), config)
        after = snapshot["manifest"]
        if current not in (before, after):
            raise RecoveryError("manifest changed during interrupted rollback")
        try:
            _restore(config, snapshot)
            _write_manifest(config, after)
        except (OSError, ValueError) as exc:
            raise RecoveryError("workflow rollback recovery is incomplete") from exc
        pending.unlink()
        return "rollback"
    after = _validate_manifest(journal.get("manifest_after"), config)
    if current == after:
        issues = [_owned_issue(n, e, config) for n, e in current["skills"].items()]
        if any(issues):
            raise RecoveryError("committed workflow target changed before recovery")
    elif current == snapshot["manifest"]:
        try:
            _restore(config, snapshot)
        except (OSError, ValueError) as exc:
            raise RecoveryError("interrupted workflow could not be safely restored") from exc
    else:
        raise RecoveryError("manifest changed during an interrupted workflow transaction")
    pending.unlink()
    return "sync"


def _apply(config: dict[str, Any], renders: dict[str, Any], old: dict[str, Any] | None,
           plan: dict[str, Any]) -> dict[str, Any]:
    previous = old["skills"] if old else {}
    entries = {name: entry for name, entry in previous.items() if name in renders}
    for name in plan["changed"]:
        entries[name] = _stage(config, renders[name])
    if _plan(config, renders, old)["status"] == "conflict":
        raise SyncError("workflow target changed while rendering; preserving it")
    backup_root = Path(config["state_dir"]) / "backups"
    if backup_root.is_symlink():
        raise SyncError("backup directory cannot be a symlink")
    backup = backup_root / uuid.uuid4().hex
    backup.mkdir(parents=True, mode=0o700)
    (backup / "adopted").mkdir(mode=0o700)
    snapshot = {"version": VERSION, "manifest": old, "targets": {}, "after": {}}
    for name in plan["changed"] + plan["removed"]:
        target = Path(config["skills_dir"]) / name
        if not os.path.lexists(target):
            before = {"kind": "missing"}
        elif name in previous:
            before = {"kind": "managed", "generation": previous[name]["generation"]}
        elif os.path.lexists(target):
            before = {"kind": "adopted", "backup": str(backup / "adopted" / name),
                      "fingerprint": fingerprint(target)}
        snapshot["targets"][name] = before
        snapshot["after"][name] = entries[name]["generation"] if name in entries else None
    _atomic_json(backup / "transaction.json", snapshot)
    new_manifest = {"version": VERSION, "skills_dir": config["skills_dir"],
                    "skills": entries, "last_backup": str(backup)}
    pending = Path(config["state_dir"]) / "pending.json"
    _atomic_json(pending, {"backup": str(backup), "manifest_after": new_manifest})
    try:
        for name, before in snapshot["targets"].items():
            target = Path(config["skills_dir"]) / name
            if before["kind"] == "managed" and (not target.is_symlink() or os.readlink(target) != before["generation"]):
                raise SyncError(f"{name}: managed target changed before replacement")
            if before["kind"] == "missing" and os.path.lexists(target):
                raise SyncError(f"{name}: a new path appeared before installation")
            if before["kind"] == "adopted":
                # The fingerprint is checked again immediately before the rename.
                if fingerprint(target) != before["fingerprint"]:
                    raise SyncError(f"{name}: path changed before adoption")
                os.replace(target, before["backup"])
            if name in entries:
                _pointer(target, entries[name]["generation"])
            elif os.path.lexists(target):
                target.unlink()
        _atomic_json(Path(config["state_dir"]) / "manifest.json", new_manifest)
        pending.unlink()
    except Exception:
        try:
            _restore(config, snapshot)
            current = _manifest(config)
            if current == new_manifest:
                if old is None:
                    (Path(config["state_dir"]) / "manifest.json").unlink()
                else:
                    _atomic_json(Path(config["state_dir"]) / "manifest.json", old)
            pending.unlink(missing_ok=True)
        except (OSError, ValueError) as exc:
            raise RecoveryError("workflow update failed and needs recovery; see pending.json") from exc
        raise
    return {**plan, "status": "updated", "backup": str(backup)}


def _rollback(config: dict[str, Any], old: dict[str, Any] | None, *, dry_run: bool) -> dict[str, Any]:
    if not old or not old.get("last_backup"):
        raise SyncError("no workflow backup is available")
    snapshot = _snapshot(config, old["last_backup"])
    conflicts = [_owned_issue(name, entry, config) for name, entry in old["skills"].items()]
    for name in snapshot["targets"]:
        if name not in old["skills"] and os.path.lexists(Path(config["skills_dir"]) / name):
            conflicts.append(f"{name}: a new path occupies the rollback target")
    conflicts = [item for item in conflicts if item]
    if conflicts:
        return {"status": "conflict", "changed": [], "removed": [], "conflicts": conflicts, "errors": []}
    result = {"status": "outdated" if dry_run else "rolled_back", "changed": sorted(snapshot["targets"]),
              "removed": [], "conflicts": [], "errors": []}
    if not dry_run:
        pending = Path(config["state_dir"]) / "pending.json"
        _atomic_json(pending, {"operation": "rollback", "backup": old["last_backup"],
                               "manifest_before": old})
        try:
            _restore(config, snapshot)
            _write_manifest(config, snapshot["manifest"])
            pending.unlink()
        except (OSError, ValueError) as exc:
            raise RecoveryError("workflow rollback is incomplete; run rollback to recover it") from exc
    return result


def run(config: str | Path | dict[str, Any], mode: str = "check", *, dry_run: bool = False) -> dict[str, Any]:
    """Return JSON-safe status; all render failures leave live skills untouched."""
    try:
        config = load_config(config)
        if mode not in {"check", "doctor", "sync", "rollback"}:
            raise SyncError("unknown workflow mode")
        _anchors(config)
        pending = Path(config["state_dir"]) / "pending.json"
        with _lock(config, write=False):
            needs_recovery = os.path.lexists(pending)
        if needs_recovery:
            if mode in {"check", "doctor"} or dry_run:
                raise RecoveryError("interrupted workflow transaction; run sync to recover it")
            with _lock(config, write=True):
                recovered = _recover(config)
                if mode == "rollback" and recovered == "rollback":
                    return {"status": "rolled_back", "changed": [], "removed": [],
                            "conflicts": [], "errors": [], "recovered": True}
        renders = {} if mode == "rollback" else {s["name"]: _render(s, config) for s in config["skills"]}
        writable = mode in {"sync", "rollback"} and not dry_run
        # Check before creating even the lock directory; conflicts never authorize
        # creation of an ownership manifest over a user's existing skill.
        if not writable:
            with _lock(config, write=False):
                old = _manifest(config)
                return _rollback(config, old, dry_run=True) if mode == "rollback" else _plan(config, renders, old)
        with _lock(config, write=False):
            old = _manifest(config)
            preliminary = _plan(config, renders, old) if mode == "sync" else None
            if preliminary and preliminary["status"] in {"current", "conflict"}:
                return preliminary
        with _lock(config, write=True):
            old = _manifest(config)
            if mode == "rollback":
                return _rollback(config, old, dry_run=False)
            plan = _plan(config, renders, old)
            if plan["status"] != "outdated":
                return plan
            return _apply(config, renders, old, plan)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {"status": "error", "changed": [], "removed": [], "conflicts": [],
                "errors": [str(exc)], "last_good_preserved": not isinstance(exc, RecoveryError)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("check", "sync", "doctor", "rollback"))
    parser.add_argument("--config", required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--hook", action="store_true", help="SessionStart additionalContext JSON; failures are advisory")
    args = parser.parse_args(argv)
    result = run(args.config, args.mode, dry_run=args.dry_run)
    if args.hook:
        payload: dict[str, Any] = {}
        if result["status"] != "current":
            if result["status"] == "updated":
                context = "Codex workflow skills refreshed: " + ", ".join(result["changed"] + result["removed"]) + "."
                context += " Skill discovery may require a new session; this did not grant tool trust."
            else:
                details = result.get("conflicts", []) + result.get("errors", [])
                context = "Codex workflow sync warning: " + result["status"] + ". " + "; ".join(details)
                context += (" Existing installed skills were preserved; inspect workflow-sync doctor."
                            if result.get("last_good_preserved", True)
                            else " Recovery is incomplete; inspect workflow-sync doctor before using these skills.")
            payload = {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": context}}
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        return 0
    sys.stdout.write(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2) + "\n")
    return 0 if result["status"] in {"current", "updated", "rolled_back"} else 1 if result["status"] == "outdated" else 2


if __name__ == "__main__":
    raise SystemExit(main())
