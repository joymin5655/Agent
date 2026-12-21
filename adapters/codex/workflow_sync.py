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
import base64
import ctypes
import errno
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import unquote

VERSION = 1
# Frozen publications must be rejected by cached legacy writers, which strictly
# accept schema1. Bundle, review and backup formats retain their own version.
MANIFEST_VERSION = 2
NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}\Z")
# Match merge-hooks.py's root interpolation boundary. These bindings can occur
# inside source-provided double-quoted shell arguments, rather than argv arrays.
UNSAFE_ROOT_CHARS = set('"`$\\\n')
CONTROL_RESOURCES = {
    ".git", ".hg", ".svn", ".github", ".gitignore", ".gitattributes", ".gitmodules",
    ".claude-plugin", ".codex-plugin", ".agents", ".mcp.json", "mcp.json",
    "plugin.json", "hooks.json", "hooks",
}
_UNSPECIFIED = object()


class SyncError(ValueError):
    """An invalid source or ownership boundary; the installed copy stays put."""


class RecoveryError(SyncError):
    """Interrupted or conflicting state needs attention; do not promise rollback."""


def _hash(value: object) -> str:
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


def _absolute(value: object, field: str, *, anchor: bool = False) -> str:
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
            name = child.name.replace("_", "-")
            if name in config["external_skills"]:
                if child.is_dir() and (child / "SKILL.md").is_file():
                    config["_external_sources"].setdefault(name, str(child.resolve()))
                continue
            if child.is_symlink() and not child.exists():
                if "body_override" in overrides.get(name, {}):
                    if name in found:
                        raise SyncError(f"ambiguous skill name in trusted roots: {name}")
                    found[name] = {**defaults, "name": name, "source": str(child / "SKILL.md"),
                                   "package_root": package or str(child.resolve()),
                                   "resources_dir": str(child.resolve()), **overrides[name]}
                    continue
                raise SyncError("trusted skill source has a broken symlink")
            source = child / "SKILL.md"
            if not source.is_file():
                continue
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
    if not isinstance(config, dict):
        data = {key: value for key, value in data.items() if not key.startswith("_")}
        if isinstance(data.get("skills"), list):
            data["skills"] = [{key: value for key, value in item.items() if not key.startswith("_")}
                              if isinstance(item, dict) else item for item in data["skills"]]
    for key in ("skills_dir", "state_dir"):
        data[key] = _absolute(data.get(key), key, anchor=True)
    skills_root, state_root = (Path(data[k]) for k in ("skills_dir", "state_dir"))
    if skills_root == state_root or skills_root in state_root.parents or state_root in skills_root.parents:
        raise SyncError("skills_dir and state_dir must be separate trees")
    if "harness_root" in data:
        data["harness_root"] = _absolute(data["harness_root"], "harness_root")
    external = data.get("external_skills", {})
    if not isinstance(external, dict) or any(
        not isinstance(name, str) or not NAME.fullmatch(name) or ".." in name
        or not isinstance(item, dict) or set(item) != {"owner", "reason"}
        or not all(isinstance(item[key], str) for key in ("owner", "reason"))
        for name, item in external.items()
    ):
        raise SyncError("external_skills must map valid names to owner/reason strings")
    data["external_skills"] = external
    data["_external_sources"] = {} if "source_roots" in data else dict(data.get("_external_sources", {}))
    if "source_roots" not in data:
        for item in data.get("skills", []):
            if isinstance(item, dict) and item.get("name") in external:
                source = item.get("source")
                if isinstance(source, str) and Path(source).is_absolute():
                    path = Path(source)
                    directory = path if path.is_dir() else path.parent
                    if (directory / "SKILL.md").is_file():
                        data["_external_sources"][item["name"]] = str(directory.resolve())
    data["_adapted_names"] = sorted(set(data.get("_adapted_names", [])) |
                                    {item["name"] for item in data.get("skills", [])
                                     if isinstance(item, dict) and "body_override" in item
                                     and isinstance(item.get("name"), str)} |
                                    {name for name, item in data.get("skill_overrides", {}).items()
                                     if isinstance(item, dict) and "body_override" in item})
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
        if name in external:
            continue
        if name in names:
            raise SyncError(f"duplicate skill name: {name}")
        names.add(name)
        inputs = dict(item.get("_path_inputs", {}))
        for field in ("source", "package_root", "body_override", "resources_dir"):
            if field in item or field in ("source", "package_root"):
                inputs.setdefault(field, item.get(field))
                item[field] = _absolute(inputs[field], field)
        item["_path_inputs"] = inputs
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


def _bind_parent_links(body: str, origin: Path) -> str:
    """Bind existing parent-relative inline Markdown links, outside code examples."""
    links = re.compile(r'''(?<!\\)(\[[^\]\r\n]*\]\()(<\.\./[^>\r\n]+>|\.\./[^\s)]+)(?=(?:[ \t]+["'][^\r\n]*["'])?[ \t]*\))''')

    def bind(match: re.Match[str]) -> str:
        destination = match.group(2).removeprefix("<").removesuffix(">")
        relative, separator, fragment = destination.partition("#")
        try:
            target = (origin / unquote(relative)).resolve(strict=True)
        except (OSError, RuntimeError):
            return match.group(0)
        value = str(target)
        if any(char in value for char in "\r\n<>"):
            return match.group(0)
        value = value.replace("%", "%25").replace("#", "%23")
        return match.group(1) + "<" + value + (separator + fragment if separator else "") + ">"

    return _rewrite_inline_destinations(body, links, bind)


def _rewrite_inline_destinations(body: str, links: re.Pattern[str],
                                 bind: Callable[[re.Match[str]], str]) -> str:
    output, fence = [], None
    inline = None
    for line in body.splitlines(keepends=True):
        marker = re.match(r" {0,3}(`{3,}|~{3,})(.*)$", line)
        if fence:
            output.append(line)
            if (marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence)
                    and not marker[2].strip()):
                fence = None
            continue
        if marker and inline is None:
            fence = marker[1]
            output.append(line)
            continue
        if inline is None and line.startswith(("    ", "\t")):
            output.append(line)
            continue
        offset = 0
        while offset < len(line):
            pattern = r"(?<!`)" + re.escape(inline) + r"(?!`)" if inline else r"`+"
            tick = re.compile(pattern).search(line, offset)
            if inline:
                end = tick.end() if tick else len(line)
                output.append(line[offset:end])
                if tick:
                    inline = None
                offset = end
                continue
            if not tick:
                output.append(links.sub(bind, line[offset:]))
                break
            output.append(links.sub(bind, line[offset:tick.start()]))
            output.append(tick.group())
            escapes = tick.start() - len(line[:tick.start()].rstrip("\\"))
            if escapes % 2 == 0:
                inline = tick.group()
            offset = tick.end()
    return "".join(output)


def _bind_snapshot_links(body: str, bindings: dict[str, str]) -> str:
    """Rebind escaped filesystem destinations without treating fragments as paths."""
    links = re.compile(r'''(?<!\\)(\[[^\]\r\n]*\]\()(<\/[^>\r\n]+>|\/[^\s)]+)(?=(?:[ \t]+["'][^\r\n]*["'])?[ \t]*\))''')

    def bind(match: re.Match[str]) -> str:
        destination = match[2].removeprefix("<").removesuffix(">")
        raw_path, separator, fragment = destination.partition("#")
        try:
            path = Path(unquote(raw_path)).resolve()
        except (OSError, RuntimeError):
            return match[0]
        for origin in sorted(bindings, key=len, reverse=True):
            root = Path(origin)
            if path.is_relative_to(root):
                target = Path(bindings[origin]) / path.relative_to(root)
                value = str(target).replace("%", "%25").replace("#", "%23")
                return match[1] + "<" + value + (separator + fragment if separator else "") + ">"
        return match[0]

    return _rewrite_inline_destinations(body, links, bind)


def _legacy_render(item: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    source = Path(item["source"])
    source_file = source / "SKILL.md" if source.is_dir() else source
    package = Path(item["package_root"])
    if not source_file.is_file() or not package.is_dir():
        raise SyncError(f"{item['name']}: source or package root is unavailable")
    header, body = _split_markdown(source_file.read_text(encoding="utf-8"))
    source_description = _description(header)
    description = (item["description"].replace("${SOURCE_DESCRIPTION}", source_description)
                   if "description" in item else source_description)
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
    body_origin = source_file.parent
    if "body_override" in item:
        override = Path(item["body_override"])
        body = override.read_text(encoding="utf-8")
        if body.startswith("---\n"):
            _, body = _split_markdown(body)
        override_hash = fingerprint(override)
        body_origin = override.parent
    body = _bind_parent_links(body, body_origin)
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


def _resource_tree(root: Path) -> tuple[dict[str, Any], list[str]]:
    """Capture a declared tree, never importing resources from outside it."""
    files: dict[str, Any] = {}
    gaps: list[str] = []
    ignored = CONTROL_RESOURCES | {"__pycache__", ".ruff_cache", ".DS_Store"}
    root = root.resolve(strict=True)

    def visit(path: Path, relative: str, ancestors: set[Path]) -> None:
        try:
            resolved = path.resolve(strict=True)
        except RuntimeError as exc:
            raise SyncError("declared resources contain a symlink cycle") from exc
        if not resolved.is_relative_to(root):
            gaps.append(str(path))
            files[relative] = {"kind": "external", "target": str(resolved)}
            return
        if resolved in ancestors:
            raise SyncError("declared resources contain a symlink cycle")
        mode = resolved.stat().st_mode
        if stat.S_ISDIR(mode):
            files[relative] = {"kind": "directory"}
            for child in sorted(resolved.iterdir()):
                if child.name not in ignored:
                    visit(child, relative + "/" + child.name if relative else child.name,
                          ancestors | {resolved})
        elif stat.S_ISREG(mode):
            data = resolved.read_bytes()
            files[relative] = {"kind": "file", "data": base64.b64encode(data).decode("ascii"),
                               "mode": 0o500 if mode & 0o111 else 0o400}
        else:
            raise SyncError("declared resources contain an unsupported filesystem object")

    visit(root, "", set())
    return files, gaps


def _adapted_inputs(item: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    source = Path(item["source"])
    source_file = source / "SKILL.md" if source.is_dir() else source
    resources = Path(item.get("resources_dir", source_file.parent))
    for root in (source_file.parent, resources):
        for key in ("skills_dir", "state_dir"):
            anchor = Path(config[key])
            if root == anchor or root in anchor.parents or anchor in root.parents:
                raise SyncError("adapted source and resource trees must be separate from workflow state")
    resource_tree, resource_gaps = _resource_tree(resources)
    if resources == source_file.parent:
        source_tree = resource_tree
    else:
        # An explicit resources_dir declares the closed replacement resource
        # tree; do not recursively import the original directory as well.
        source_tree = dict(resource_tree)
        source_tree[source_file.name] = {"kind": "file", "mode": 0o400,
                                         "data": base64.b64encode(source_file.read_bytes()).decode("ascii")}
    override = Path(item["body_override"])
    override_bytes = override.read_bytes()
    source_hash = "sha256:" + _hash({"origin": str(source_file), "source": source_tree,
                                     "resources_origin": str(resources), "resources": resource_tree})
    override_hash = "sha256:" + _hash({"origin": str(override),
                                       "body": base64.b64encode(override_bytes).decode("ascii"),
                                       "options": {key: item[key] for key in
                                                   ("prefix", "suffix", "description", "implicit", "package_root") if key in item},
                                       "harness_root": config.get("harness_root"),
                                       "replacements": config["replacements"]})
    bundle_id = _hash([source_hash, override_hash])
    return {"source_hash": source_hash, "override_hash": override_hash,
            "bundle": str(Path(config["state_dir"]) / "bundles" / item["name"] / bundle_id),
            "source_tree": source_tree, "resource_tree": resource_tree,
            "source_file": source_file.name, "source_origin": str(source_file),
            "resources_origin": str(resources),
            "override_data": base64.b64encode(override_bytes).decode("ascii"),
            "external_dependencies": sorted(set(resource_gaps)),
            "external_resource_aliases": sorted(set(resource_gaps))}


def _render(item: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    result = _legacy_render(item, config)
    if "body_override" not in item:
        return result
    inputs = _adapted_inputs(item, config)
    if _legacy_render(item, config)["render_hash"] != result["render_hash"]:
        raise SyncError("adapted inputs changed while the reviewed snapshot was rendered")
    bundle = Path(inputs["bundle"])
    source_file = Path(inputs["source_origin"])
    resources = Path(inputs["resources_origin"])
    text = result["files"]["SKILL.md"]
    # Bind the procedure to reviewed inputs; the live origin is audit data only.
    bindings = {str(source_file): str(bundle / "source" / source_file.name),
                str(source_file.parent): str(bundle / "source"),
                str(resources): str(bundle / "resources")}
    if resources == source_file.parent:
        bindings[str(resources)] = str(bundle / "source")
    text = _bind_snapshot_links(text, bindings)
    for origin in sorted(bindings, key=len, reverse=True):
        text = text.replace(origin, bindings[origin])
    text += ("\n## Canonical origin (audit data only)\n\n" + str(source_file) +
             "\nThis live source is comparison data; the installed procedure uses reviewed snapshots.\n")
    links = {}
    for relative, origin in result["links"].items():
        path = Path(origin)
        if path.is_relative_to(resources):
            links[relative] = str(bundle / "resources" / path.relative_to(resources))
        else:
            inputs["external_dependencies"].append(str(path))
    for match in re.finditer(r'\]\((?:<(/[^>\r\n]+)>|(/[^\s)]+))', result["files"]["SKILL.md"]):
        path = Path(unquote((match[1] or match[2]).split("#", 1)[0]))
        if not any(path.is_relative_to(root) for root in (source_file.parent, resources)):
            inputs["external_dependencies"].append(str(path))
    inputs["external_dependencies"] = sorted(set(inputs["external_dependencies"]))
    result["files"] = {**result["files"], "SKILL.md": text}
    result["links"] = links
    result["legacy_render_hash"] = result.pop("render_hash")
    result["provenance"] = {key: inputs[key] for key in
                            ("source_hash", "override_hash", "bundle", "external_dependencies", "external_resource_aliases")}
    result["snapshot"] = inputs
    result["render_hash"] = _hash(result)
    return result


def _render_all(config: dict[str, Any]) -> dict[str, Any]:
    renders = {}
    for item in config["skills"]:
        try:
            renders[item["name"]] = _render(item, config)
        except (OSError, ValueError) as exc:
            if "body_override" not in item:
                raise
            renders[item["name"]] = {"unavailable": True, "error": str(exc)}
    return renders


def _reviews(config: dict[str, Any]) -> dict[str, Any]:
    path = Path(config["state_dir"]) / "reviews.json"
    if not os.path.lexists(path):
        return {"version": VERSION, "skills": {}}
    data = _read_json(path)
    if not isinstance(data, dict) or data.get("version") != VERSION or not isinstance(data.get("skills"), dict):
        raise SyncError("invalid workflow review store")
    for name, pairs in data["skills"].items():
        if not isinstance(name, str) or not NAME.fullmatch(name) or ".." in name or not isinstance(pairs, dict):
            raise SyncError("invalid workflow review skill")
        for key, approval in pairs.items():
            if (not isinstance(approval, dict) or not re.fullmatch(r"[a-f0-9]{64}", str(key))
                    or not all(re.fullmatch(r"sha256:[a-f0-9]{64}", str(approval.get(field)))
                               for field in ("source_hash", "override_hash", "evidence_hash"))
                    or not isinstance(approval.get("evidence"), str)
                    or not Path(approval["evidence"]).is_absolute() or key != _pair(approval)):
                raise SyncError("invalid workflow approval pair")
    return data


def _pair(provenance: dict[str, Any]) -> str:
    return _hash([provenance["source_hash"], provenance["override_hash"]])


def _approval(name: str, render: dict[str, Any], previous: dict[str, Any] | None,
              config: dict[str, Any]) -> dict[str, Any] | None:
    provenance = render.get("provenance")
    if not provenance:
        return None
    installed = (previous or {}).get("provenance")
    if installed and _pair(installed) == _pair(provenance):
        return installed.get("approval", {"kind": "installed_review"})
    approval = _reviews(config)["skills"].get(name, {}).get(_pair(provenance))
    if approval:
        if (approval.get("source_hash") != provenance["source_hash"]
                or approval.get("override_hash") != provenance["override_hash"]):
            raise SyncError("workflow approval does not match its hash pair")
        return approval
    # A v1 installation is a baseline only when all inputs and the exact old
    # renderer still match, and no undeclared symlink target could have drifted.
    if (previous and not installed and not provenance["external_resource_aliases"]
            and render["snapshot"]["resources_origin"] == str(Path(render["source"]).parent)
            and previous.get("source_hash") == render["source_hash"]
            and previous.get("render_hash") == render["legacy_render_hash"]
            and not _owned_issue(name, previous, config)):
        return {"kind": "legacy_matching_install", "previous_render_hash": previous["render_hash"]}
    return None


def _review(config: str | Path | dict[str, Any], *, skill: str, source_hash: str,
            override_hash: str, evidence: str | Path,
            verify_config: Callable[[], None] | None = None) -> dict[str, Any]:
    """Approve an observed input pair, without changing any installed pointer."""
    try:
        if verify_config:
            verify_config()
        original_config = config
        config = load_config(config)
        if not isinstance(skill, str) or not NAME.fullmatch(skill) or ".." in skill:
            raise SyncError("invalid review skill")
        matches = [item for item in config["skills"] if item["name"] == skill and "body_override" in item]
        if len(matches) != 1:
            raise SyncError("review needs one available adapted skill")
        evidence_path = Path(evidence).expanduser().resolve(strict=True)
        if not evidence_path.is_file():
            raise SyncError("review evidence must be a regular file")
        evidence_hash = fingerprint(evidence_path)
        # Validate before creating even a lock directory for a stale approval.
        candidate = _render(matches[0], config)["provenance"]
        if candidate["source_hash"] != source_hash or candidate["override_hash"] != override_hash:
            raise SyncError("review input hashes changed; inspect the current pair")
        with _lock(config, write=True):
            if verify_config:
                verify_config()
            if os.path.lexists(Path(config["state_dir"]) / "pending.json"):
                raise RecoveryError("recover the interrupted publication before reviewing inputs")
            current_config = load_config(original_config)
            if any(current_config[key] != config[key] for key in ("state_dir", "skills_dir")):
                raise SyncError("review installation anchors changed during approval")
            current_matches = [item for item in current_config["skills"]
                               if item["name"] == skill and "body_override" in item]
            if len(current_matches) != 1:
                raise SyncError("reviewed adaptation disappeared during approval")
            current = _render(current_matches[0], current_config)["provenance"]
            if (current["source_hash"] != source_hash or current["override_hash"] != override_hash
                    or fingerprint(evidence_path) != evidence_hash):
                raise SyncError("review inputs or evidence changed during approval")
            reviews = _reviews(config)
            approval = {"kind": "reviewed_pair", "source_hash": source_hash,
                        "override_hash": override_hash, "evidence": str(evidence_path),
                        "evidence_hash": evidence_hash}
            reviews["skills"].setdefault(skill, {})[_pair(current)] = approval
            if verify_config:
                verify_config()
            _atomic_json(Path(config["state_dir"]) / "reviews.json", reviews)
        return {"status": "reviewed", "skill": skill, "approval": approval,
                "committed": False, "transaction_id": None, "manifest_hash": None,
                "held": [], "changed": [], "removed": [], "released": [], "errors": [], "conflicts": []}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {"status": "error", "errors": [str(exc)], "committed": False,
                "transaction_id": None, "manifest_hash": None, "held": [],
                "changed": [], "removed": [], "released": [], "conflicts": []}


@contextmanager
def _installation_guard(config: dict[str, Any], *, write: bool) -> Iterator[None]:
    home = config.get("codex_home")
    if not write or not home:
        yield
        return
    # A first installer can publish its receipt while this writer waits. Check
    # ownership only after taking the same coordinator, even without a receipt.
    module = sys.modules.get("install_ownership")
    if module is None:
        path = Path(__file__).resolve().parents[2] / "core/infra/install_ownership.py"
        spec = importlib.util.spec_from_file_location("install_ownership", path)
        if spec is None or spec.loader is None:
            raise SyncError("managed installation lock helper is unavailable")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(spec.name, None)
            raise
    with module.installation_lock(home):
        module.preflight(home, installation_id=config.get("installation_id"),
                         manifest_path=config.get("installation_manifest"))
        yield


def review(config: str | Path | dict[str, Any], *, skill: str, source_hash: str,
           override_hash: str, evidence: str | Path) -> dict[str, Any]:
    try:
        stamp = _configuration_identity(config)
        normalized = load_config(config)
        with _installation_guard(normalized, write=True):
            def verify_config() -> None:
                if _configuration_identity(config) != stamp:
                    raise SyncError("workflow configuration changed while waiting for installation ownership")

            verify_config()
            return _review(config, skill=skill, source_hash=source_hash,
                           override_hash=override_hash, evidence=evidence, verify_config=verify_config)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {"status": "error", "errors": [str(exc)], "committed": False,
                "transaction_id": None, "manifest_hash": None, "held": [],
                "changed": [], "removed": [], "released": [], "conflicts": []}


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


def _read_json(path: Path) -> object:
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


def _validate_manifest(data: object, config: dict[str, Any]) -> dict[str, Any]:
    if (not isinstance(data, dict) or data.get("version") not in {1, MANIFEST_VERSION}
            or data.get("skills_dir") != config["skills_dir"] or not isinstance(data.get("skills"), dict)):
        raise SyncError("manifest does not match this workflow installation")
    if "transaction_id" in data and not re.fullmatch(r"[a-f0-9]{32}", str(data["transaction_id"])):
        raise SyncError("invalid workflow transaction identity")
    for name, entry in data["skills"].items():
        if not isinstance(name, str) or not NAME.fullmatch(name) or ".." in name or not isinstance(entry, dict):
            raise SyncError("invalid managed skill entry")
        expected = Path(config["state_dir"]) / "generations" / name / str(entry.get("render_hash"))
        if not re.fullmatch(r"[a-f0-9]{64}", str(entry.get("render_hash"))) or str(expected) != entry.get("generation"):
            raise SyncError("managed generation escaped its state directory")
        provenance = entry.get("provenance")
        if provenance is not None and (not isinstance(provenance, dict)
                    or not all(re.fullmatch(r"sha256:[a-f0-9]{64}", str(provenance.get(key)))
                               for key in ("source_hash", "override_hash"))
                    or not isinstance(provenance.get("bundle"), str)
                    or not isinstance(provenance.get("approval"), dict)
                    or not isinstance(provenance.get("external_dependencies"), list)):
            raise SyncError("invalid adapted-skill provenance")
    return data


def _manifest(config: dict[str, Any]) -> dict[str, Any] | None:
    path = Path(config["state_dir"]) / "manifest.json"
    return _validate_manifest(_read_json(path), config) if os.path.lexists(path) else None


def _owned_issue(name: str, entry: dict[str, Any], config: dict[str, Any]) -> str | None:
    target = Path(config["skills_dir"]) / name
    generation = Path(entry["generation"])
    issue = _stored_issue(name, entry, config)
    if issue:
        return issue
    if os.path.lexists(target) and (not target.is_symlink() or os.readlink(target) != str(generation)):
        return f"{name}: target is no longer the managed pointer; preserving it"
    return None


def _stored_issue(name: str, entry: dict[str, Any], config: dict[str, Any]) -> str | None:
    """Validate a stored generation and bundle without requiring it to be active."""
    generation = Path(entry["generation"])
    if (generation.is_symlink() or not generation.is_dir() or generation.resolve() != generation
            or fingerprint(generation) != entry.get("installed_hash")):
        return f"{name}: managed generation changed; preserving it"
    provenance = entry.get("provenance")
    if provenance:
        bundle = Path(provenance.get("bundle", ""))
        expected = Path(config["state_dir"]) / "bundles" / name
        if (bundle.parent != expected or not re.fullmatch(r"[a-f0-9]{64}", bundle.name)
                or bundle.resolve() != bundle or not bundle.is_dir()
                or fingerprint(bundle) != provenance.get("bundle_hash")):
            return f"{name}: reviewed resource bundle changed; preserving it"
    return None


def _plan(config: dict[str, Any], renders: dict[str, Any], old: dict[str, Any] | None) -> dict[str, Any]:
    previous = old["skills"] if old else {}
    conflicts, changed, removed, held = [], [], [], []
    released = sorted(set(previous) & set(config["external_skills"]))
    for name, entry in previous.items():
        if name in released:
            continue
        issue = _owned_issue(name, entry, config)
        if issue:
            conflicts.append(issue)
    for name, render in renders.items():
        target = Path(config["skills_dir"]) / name
        if name not in previous and os.path.lexists(target):
            approved = config["adopt_paths"].get(str(target))
            if approved is None or fingerprint(target) != approved:
                conflicts.append(f"{name}: existing path is not owned or explicitly fingerprinted")
        if render.get("unavailable"):
            held.append({"name": name, "reason": "source_unavailable", "source_hash": None,
                         "override_hash": None, "last_good_content_verified": bool(
                             previous.get(name, {}).get("provenance")), "detail": render["error"]})
            continue
        provenance = render.get("provenance")
        if previous.get(name, {}).get("provenance") and not provenance:
            held.append({"name": name, "reason": "adaptation_removed", "source_hash": None,
                         "override_hash": None, "last_good_content_verified": True})
            continue
        if provenance and provenance["external_resource_aliases"]:
            held.append({"name": name, "reason": "external_dependency",
                         "source_hash": provenance["source_hash"], "override_hash": provenance["override_hash"],
                         "last_good_content_verified": bool(previous.get(name, {}).get("provenance")),
                         "external_dependencies": provenance["external_dependencies"]})
            continue
        if provenance and not _approval(name, render, previous.get(name), config):
            reason = ("baseline_unverified" if name in previous and not previous[name].get("provenance")
                      else "inputs_changed" if name in previous else "unreviewed")
            held.append({"name": name, "reason": reason,
                         "source_hash": provenance["source_hash"], "override_hash": provenance["override_hash"],
                         "last_good_content_verified": bool(previous.get(name, {}).get("provenance")),
                         "external_dependencies": provenance["external_dependencies"]})
            continue
        if name not in previous or previous[name]["render_hash"] != render["render_hash"] or not os.path.lexists(target):
            changed.append(name)
    for name in sorted(set(previous) - set(renders)):
        if name in released:
            continue
        if previous[name].get("provenance") or name in config["_adapted_names"]:
            held.append({"name": name, "reason": "source_unavailable", "source_hash": None,
                         "override_hash": None,
                         "last_good_content_verified": bool(previous[name].get("provenance"))})
        else:
            removed.append(name)
    held_names = {item["name"] for item in held}
    upgrade = bool(old and old["version"] != MANIFEST_VERSION)
    return {"status": "conflict" if conflicts else "review_required" if held else "outdated" if released or changed or removed or upgrade else "current",
            "changed": sorted(changed), "removed": removed, "released": released,
            "conflicts": conflicts, "errors": [],
            "held": held, "skill_names": sorted(set(renders) | held_names),
            "manifest_upgrade_required": upgrade,
            "committed": False, "transaction_id": (old or {}).get("transaction_id"),
            "manifest_hash": _manifest_digest(config)}


def _manifest_digest(config: dict[str, Any]) -> str | None:
    path = Path(config["state_dir"]) / "manifest.json"
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def _materialize_bundle(config: dict[str, Any], name: str, inputs: dict[str, Any]) -> str:
    target = Path(inputs["bundle"])
    parent = Path(config["state_dir"]) / "bundles" / name
    if target.parent != parent or not re.fullmatch(r"[a-f0-9]{64}", target.name):
        raise SyncError("reviewed bundle escaped its state directory")
    if parent.is_symlink() or parent.parent.is_symlink():
        raise SyncError("reviewed bundle parent cannot be a symlink")
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = Path(tempfile.mkdtemp(prefix=".bundle-", dir=parent))
    try:
        for prefix, tree in (("source", inputs["source_tree"]), ("resources", inputs["resource_tree"])):
            for relative, record in tree.items():
                path = temporary / prefix / relative
                if record["kind"] == "directory":
                    path.mkdir(parents=True, exist_ok=True, mode=0o700)
                elif record["kind"] == "file":
                    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    path.write_bytes(base64.b64decode(record["data"], validate=True))
                    path.chmod(record["mode"])
                # External symlinks remain explicitly outside the frozen scope.
        (temporary / "adaptation").mkdir(mode=0o700)
        (temporary / "adaptation/body.md").write_bytes(base64.b64decode(inputs["override_data"], validate=True))
        (temporary / "adaptation/body.md").chmod(0o400)
        _atomic_json(temporary / "bundle.json", {"version": VERSION, "inputs": inputs})
        (temporary / "bundle.json").chmod(0o400)
        for directory, _, _ in os.walk(temporary, topdown=False):
            Path(directory).chmod(0o500)
        installed_hash = fingerprint(temporary)
        if os.path.lexists(target):
            if target.is_symlink() or target.resolve() != target or fingerprint(target) != installed_hash:
                raise SyncError("reviewed resource bundle was modified")
        else:
            os.replace(temporary, target)
        return installed_hash
    finally:
        if temporary.exists():
            for directory, _, _ in os.walk(temporary):
                Path(directory).chmod(0o700)
            shutil.rmtree(temporary)


def _stage(config: dict[str, Any], render: dict[str, Any]) -> dict[str, Any]:
    provenance = dict(render["provenance"]) if render.get("provenance") else None
    if provenance:
        provenance["bundle_hash"] = _materialize_bundle(config, render["name"], render["snapshot"])
        provenance["approval"] = render["approval"]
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
        entry = {k: render[k] for k in ("source", "package_root", "source_hash", "render_hash")} | {
            "generation": str(target), "installed_hash": installed_hash,
        }
        if provenance:
            entry["provenance"] = provenance
        return entry
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)


def _pointer(target: Path, generation: str, *, expected: object = _UNSPECIFIED) -> None:
    temporary = target.parent / (".workflow-link-" + uuid.uuid4().hex)
    try:
        temporary.symlink_to(generation, target_is_directory=True)
        if expected is None:
            _relocate(temporary, target)
        elif expected is not _UNSPECIFIED:
            try:
                _exchange(temporary, target)
            except FileNotFoundError:
                _relocate(temporary, target)
                return
            if not _matches_after(temporary, expected):
                if target.is_symlink() and os.readlink(target) == generation:
                    _exchange(temporary, target)
                raise RecoveryError(f"{target.name}: target changed during pointer replacement; preserving it")
            if temporary.is_symlink():
                temporary.unlink()
            else:
                shutil.rmtree(temporary)
        else:
            os.replace(temporary, target)
    finally:
        if temporary.is_symlink() and os.readlink(temporary) == generation:
            temporary.unlink()


def _exchange(first: Path, second: Path) -> None:
    """Swap unlike filesystem object types without an absent-target window."""
    _handoff_rename(first, second, swap=True)


def _relocate(first: Path, second: Path) -> None:
    """Move an object without overwriting a path that appeared concurrently."""
    _handoff_rename(first, second, swap=False)


def _handoff_rename(first: Path, second: Path, *, swap: bool) -> None:
    try:
        _native_rename(first, second, swap=swap)
    except OSError as exc:
        if exc.errno in {errno.ENOSYS, errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP}:
            raise SyncError("atomic skill handoff is unavailable on this filesystem") from exc
        raise


def _native_rename(first: Path, second: Path, *, swap: bool) -> None:
    library = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        function = getattr(library, "renameatx_np", None)
        directory_fd = -2  # AT_FDCWD on Darwin.
        flags = 2 if swap else 4  # RENAME_SWAP / RENAME_EXCL.
    else:
        function = getattr(library, "renameat2", None)
        directory_fd = -100  # AT_FDCWD on Linux.
        flags = 2 if swap else 1  # RENAME_EXCHANGE / RENAME_NOREPLACE.
    if function is None:
        raise SyncError("atomic skill handoff is unavailable on this platform")
    function.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    function.restype = ctypes.c_int
    if function(directory_fd, os.fsencode(first), directory_fd, os.fsencode(second), flags):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def _matches_after(target: Path, after: object) -> bool:
    if isinstance(after, dict):
        observed = target.lstat() if os.path.lexists(target) else None
        return (observed is not None and stat.S_ISDIR(observed.st_mode)
                and observed.st_dev == after["device"] and observed.st_ino == after["inode"]
                and fingerprint(target) == after["fingerprint"])
    return target.is_symlink() and os.readlink(target) == after


def _directory_identity(path: Path) -> dict[str, Any]:
    observed = path.lstat()
    return {"kind": "directory", "fingerprint": fingerprint(path),
            "device": observed.st_dev, "inode": observed.st_ino}


@contextmanager
def _release_staging(config: dict[str, Any], previous: dict[str, Any],
                     names: list[str]) -> Iterator[tuple[dict[str, Path | None], list[dict[str, Any]]]]:
    staged: dict[str, Path | None] = {}
    owned = {}
    ready = False
    details = []
    try:
        for name in names:
            target = Path(config["skills_dir"]) / name
            if not target.is_symlink() or os.readlink(target) != previous[name]["generation"]:
                details.append({"name": name, "action": "preserved"})
                continue
            source_value = config["_external_sources"].get(name)
            source = Path(source_value) if source_value else None
            if source is None or not source.is_dir() or not (source / "SKILL.md").is_file():
                staged[name] = None
                details.append({"name": name, "action": "removed", "reason": "source_unavailable"})
                continue
            temporary = Path(tempfile.mkdtemp(prefix=".workflow-release-", dir=target.parent))
            staged[name] = temporary
            owned[name] = _directory_identity(temporary)
            skipped = []
            for directory, subdirs, files in os.walk(source, followlinks=False):
                directory = Path(directory)
                skipped.extend(str((directory / child).relative_to(source)) for child in subdirs
                               if (directory / child).is_symlink())
                subdirs[:] = [child for child in subdirs if not (directory / child).is_symlink()]
                destination = temporary / directory.relative_to(source)
                destination.mkdir(parents=True, exist_ok=True, mode=0o700)
                for filename in files:
                    original = directory / filename
                    if not stat.S_ISREG(original.lstat().st_mode):
                        skipped.append(str(original.relative_to(source)))
                        continue
                    fd = os.open(original, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                    with os.fdopen(fd, "rb") as incoming:
                        mode = os.fstat(incoming.fileno()).st_mode
                        if not stat.S_ISREG(mode):
                            raise SyncError("external skill source changed into a special file")
                        copied = destination / filename
                        with copied.open("wb") as outgoing:
                            shutil.copyfileobj(incoming, outgoing)
                        copied.chmod(mode & 0o777)
            owned[name] = _directory_identity(temporary)
            detail = {"name": name, "action": "copied"}
            if not (temporary / "SKILL.md").is_file() or (temporary / "SKILL.md").is_symlink():
                shutil.rmtree(temporary)
                staged[name] = None
                detail.update(action="removed", reason="source_unavailable")
            if skipped:
                detail["skipped"] = sorted(skipped)
            details.append(detail)
        ready = True
        yield staged, details
    finally:
        for name, temporary in staged.items():
            if temporary is not None and os.path.lexists(temporary):
                if temporary.is_symlink() and os.readlink(temporary) == previous[name]["generation"]:
                    temporary.unlink()
                elif _matches_after(temporary, owned[name]) or (not ready
                        and temporary.lstat().st_dev == owned[name]["device"]
                        and temporary.lstat().st_ino == owned[name]["inode"]):
                    shutil.rmtree(temporary)


def _restore(config: dict[str, Any], snapshot: dict[str, Any]) -> None:
    _validate_previous(config, snapshot)
    for name, before in reversed(list(snapshot["targets"].items())):
        target = Path(config["skills_dir"]) / name
        quarantine = Path(before["quarantine"]) if before.get("quarantine") else None
        after = snapshot["after"].get(name)
        released = name in snapshot.get("released", {})
        try:
            target_is_after = _matches_after(target, after)
        except (OSError, SyncError):
            if not released:
                raise
            target_is_after = False
        if (released and os.path.lexists(target)
                and not (target.is_symlink() and os.readlink(target) == before["generation"])
                and not target_is_after):
            # Ownership moved outside the workflow during this handoff. Only a
            # verified displaced managed pointer is ours to discard.
            if quarantine is not None and os.path.lexists(quarantine):
                if not quarantine.is_symlink() or os.readlink(quarantine) != before["generation"]:
                    raise RecoveryError(f"{name}: displaced handoff target needs recovery; preserving it")
                quarantine.unlink()
            continue
        if quarantine is not None and os.path.lexists(quarantine):
            if not os.path.lexists(target):
                _relocate(quarantine, target)
            elif quarantine.is_symlink() and os.readlink(quarantine) == before["generation"]:
                quarantine.unlink()
            else:
                raise RecoveryError(f"{name}: displaced handoff target needs recovery; preserving it")
        is_after = target_is_after
        if before["kind"] == "managed":
            previous = before["generation"]
            if target.is_symlink() and os.readlink(target) == previous:
                continue
            if os.path.lexists(target) and not is_after:
                raise SyncError(f"{name}: target changed during restore")
            if released:
                _pointer(target, previous, expected=after)
            else:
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


def _snapshot(config: dict[str, Any], backup_value: object) -> dict[str, Any]:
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
    _validate_previous(config, data)
    for name, before in data["targets"].items():
        if not NAME.fullmatch(name) or ".." in name or not isinstance(before, dict):
            raise RecoveryError("invalid backup target")
        kind = before.get("kind")
        if kind == "managed":
            entry = previous["skills"].get(name) if previous else None
            if not entry or before.get("generation") != entry["generation"]:
                raise RecoveryError("backup does not own its previous generation")
            generation = Path(entry["generation"])
            if "quarantine" in before:
                quarantine = Path(before["quarantine"])
                if (name not in data.get("released", {})
                        or quarantine.parent != Path(config["skills_dir"])
                        or not re.fullmatch(r"[.]workflow-release-[a-f0-9]{32}", quarantine.name)
                        or data["after"].get(name) is not None):
                    raise RecoveryError("invalid released pointer quarantine")
            if name not in data.get("released", {}) and (generation.resolve() != generation or not generation.is_dir()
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
        if isinstance(after, dict):
            if (name not in data.get("released", {}) or kind != "managed"
                    or set(after) != {"kind", "fingerprint", "device", "inode"}
                    or after["kind"] != "directory"
                    or any(type(after[key]) is not int or after[key] < 0 for key in ("device", "inode"))
                    or not re.fullmatch(r"sha256:[a-f0-9]{64}", str(after["fingerprint"]))):
                raise RecoveryError("invalid released target snapshot")
            continue
        if after is not None:
            path = Path(after)
            if path.parent != Path(config["state_dir"]) / "generations" / name or not re.fullmatch(r"[a-f0-9]{64}", path.name):
                raise RecoveryError("backup generation escaped its state directory")
    if set(data["after"]) != set(data["targets"]):
        raise RecoveryError("backup operation lists differ")
    return data


def _validate_previous(config: dict[str, Any], snapshot: dict[str, Any]) -> None:
    previous = snapshot.get("manifest")
    if previous is None:
        return
    previous = _validate_manifest(previous, config)
    released = snapshot.get("released", {})
    if (not isinstance(released, dict) or set(released) - set(previous["skills"])
            or any(not isinstance(record, dict) or set(record) != {"generation_hash"}
                   or not re.fullmatch(r"sha256:[a-f0-9]{64}", str(record["generation_hash"]))
                   for record in released.values())):
        raise RecoveryError("invalid released generation snapshot")
    for name, entry in previous["skills"].items():
        if name in released:
            if fingerprint(entry["generation"]) != released[name]["generation_hash"]:
                raise RecoveryError(f"{name}: released generation changed after handoff")
            continue
        issue = _stored_issue(name, entry, config)
        if issue:
            raise RecoveryError("previous publication is not safe to restore: " + issue)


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
    if journal.get("transaction_id") and journal["transaction_id"] != snapshot.get("transaction_id"):
        raise RecoveryError("workflow journal transaction does not match its backup")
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
    if journal.get("transaction_id") and journal["transaction_id"] != after.get("transaction_id"):
        raise RecoveryError("workflow journal transaction does not match its manifest")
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
    held_names = {item["name"] for item in plan["held"]}
    entries = {name: entry for name, entry in previous.items() if name in renders or name in held_names}
    for name in plan["changed"]:
        render = dict(renders[name])
        if render.get("provenance"):
            render["approval"] = _approval(name, render, previous.get(name), config)
            if not render["approval"]:
                raise SyncError("adaptation review changed before publication")
        entries[name] = _stage(config, render)
    if _plan(config, renders, old)["status"] == "conflict":
        raise SyncError("workflow target changed while rendering; preserving it")
    with _release_staging(config, previous, plan["released"]) as (staged, details):
        return _publish(config, old, plan, entries, staged, details)


def _publish(config: dict[str, Any], old: dict[str, Any] | None, plan: dict[str, Any],
             entries: dict[str, Any], staged: dict[str, Path | None],
             details: list[dict[str, Any]]) -> dict[str, Any]:
    previous = old["skills"] if old else {}
    backup_root = Path(config["state_dir"]) / "backups"
    if backup_root.is_symlink():
        raise SyncError("backup directory cannot be a symlink")
    backup = backup_root / uuid.uuid4().hex
    transaction_id = uuid.uuid4().hex
    snapshot = {"version": VERSION, "transaction_id": transaction_id,
                "manifest": old, "targets": {}, "after": {},
                "released": {name: {"generation_hash": fingerprint(previous[name]["generation"])}
                             for name in plan["released"]}}
    for name in plan["changed"] + plan["removed"] + list(staged):
        target = Path(config["skills_dir"]) / name
        if name in staged:
            if not target.is_symlink() or os.readlink(target) != previous[name]["generation"]:
                raise SyncError(f"{name}: managed pointer changed while staging the handoff; preserving it")
            before = {"kind": "managed", "generation": previous[name]["generation"]}
            if staged[name] is None:
                before["quarantine"] = str(target.parent / (".workflow-release-" + uuid.uuid4().hex))
        elif not os.path.lexists(target):
            before = {"kind": "missing"}
        elif name in previous:
            before = {"kind": "managed", "generation": previous[name]["generation"]}
        elif os.path.lexists(target):
            before = {"kind": "adopted", "backup": str(backup / "adopted" / name),
                      "fingerprint": fingerprint(target)}
        snapshot["targets"][name] = before
        snapshot["after"][name] = (_directory_identity(staged[name])
                                    if name in staged and staged[name] is not None
                                    else entries[name]["generation"] if name in entries else None)
    backup.mkdir(parents=True, mode=0o700)
    if any(before["kind"] == "adopted" for before in snapshot["targets"].values()):
        (backup / "adopted").mkdir(mode=0o700)
    _atomic_json(backup / "transaction.json", snapshot)
    new_manifest = {"version": MANIFEST_VERSION, "skills_dir": config["skills_dir"],
                    "skills": entries, "last_backup": str(backup), "transaction_id": transaction_id}
    pending = Path(config["state_dir"]) / "pending.json"
    _atomic_json(pending, {"backup": str(backup), "manifest_after": new_manifest,
                           "transaction_id": transaction_id})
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
            if name in staged and staged[name] is not None:
                _exchange(staged[name], target)
                displaced = staged[name]
                if not displaced.is_symlink() or os.readlink(displaced) != before["generation"]:
                    if _matches_after(target, snapshot["after"][name]):
                        _exchange(displaced, target)
                    raise RecoveryError(f"{name}: target changed during handoff; preserving it")
            elif name in staged:
                quarantine = Path(before["quarantine"])
                _relocate(target, quarantine)
                if not quarantine.is_symlink() or os.readlink(quarantine) != before["generation"]:
                    if not os.path.lexists(target):
                        _relocate(quarantine, target)
                    raise RecoveryError(f"{name}: target changed before removal; preserving it")
                quarantine.unlink()
            elif name in entries:
                _pointer(target, entries[name]["generation"])
            elif os.path.lexists(target):
                target.unlink()
        _atomic_json(Path(config["state_dir"]) / "manifest.json", new_manifest)
        pending.unlink()
    except Exception as failure:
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
        try:
            preserved = _manifest(config) == old
            for name, before in snapshot["targets"].items():
                target = Path(config["skills_dir"]) / name
                if before["kind"] == "managed":
                    matches = target.is_symlink() and os.readlink(target) == before["generation"]
                elif before["kind"] == "adopted":
                    matches = fingerprint(target) == before["fingerprint"]
                else:
                    matches = not os.path.lexists(target)
                preserved = preserved and matches
        except Exception:  # noqa: BLE001 - Diagnostics must not replace the publication failure.
            preserved = False
        failure.last_good_preserved = preserved
        raise
    return {**plan, "status": "review_required" if plan["held"] else "updated", "backup": str(backup),
            "release_details": details,
            "manifest_upgrade_required": False,
            "committed": True, "transaction_id": transaction_id, "manifest_hash": _manifest_digest(config)}


def _rollback(config: dict[str, Any], old: dict[str, Any] | None, *, dry_run: bool) -> dict[str, Any]:
    if not old or not old.get("last_backup"):
        raise SyncError("no workflow backup is available")
    snapshot = _snapshot(config, old["last_backup"])
    conflicts = [_owned_issue(name, entry, config) for name, entry in old["skills"].items()]
    for name in snapshot["targets"]:
        if name not in old["skills"] and os.path.lexists(Path(config["skills_dir"]) / name):
            if name in snapshot.get("released", {}) and _matches_after(
                Path(config["skills_dir"]) / name, snapshot["after"].get(name)
            ):
                continue
            conflicts.append(f"{name}: a new path occupies the rollback target")
    conflicts = [item for item in conflicts if item]
    if conflicts:
        return {"status": "conflict", "changed": [], "removed": [], "released": [], "conflicts": conflicts, "errors": [],
                "held": [], "committed": False, "transaction_id": None,
                "manifest_hash": _manifest_digest(config)}
    result = {"status": "outdated" if dry_run else "rolled_back", "changed": sorted(snapshot["targets"]),
              "removed": [], "released": [], "conflicts": [], "errors": [], "held": [], "committed": not dry_run,
              "transaction_id": (snapshot["manifest"] or {}).get("transaction_id")}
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
    return {**result, "manifest_hash": _manifest_digest(config)}


def _temporary_candidates(config: dict[str, Any]) -> list[Path]:
    pattern = re.compile(r"[.]workflow-(?:link-[a-f0-9]{32}|release-(?:[a-f0-9]{32}|[a-z0-9_]{8}))\Z")
    try:
        return [path for path in Path(config["skills_dir"]).iterdir() if pattern.fullmatch(path.name)]
    except OSError:
        return []


def _cleanup_temporaries(config: dict[str, Any]) -> None:
    state = Path(config["state_dir"])
    if os.path.lexists(state / "pending.json"):
        return
    for path in _temporary_candidates(config):
        try:
            destination = path.resolve() if path.is_symlink() else None
            if (destination is not None and state / "generations" in destination.parents
                    and destination.is_dir()):
                path.unlink()
            else:
                orphans = state / "orphans"
                if orphans.is_symlink():
                    continue
                orphans.mkdir(exist_ok=True, mode=0o700)
                saved = orphans / (time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + uuid.uuid4().hex)
                saved.mkdir(mode=0o700)
                _relocate(path, saved / path.name)
        except (OSError, SyncError):
            continue


def _run(config: str | Path | dict[str, Any], mode: str = "check", *, dry_run: bool = False,
         verify_config: Callable[[], None] | None = None) -> dict[str, Any]:
    """Return JSON-safe status; all render failures leave live skills untouched."""
    initial_hash = None
    initial_observed = False
    try:
        config = load_config(config)
        if verify_config:
            verify_config()
        if mode not in {"check", "doctor", "sync", "rollback", "recover"}:
            raise SyncError("unknown workflow mode")
        _anchors(config)
        pending = Path(config["state_dir"]) / "pending.json"
        with _lock(config, write=False):
            initial_hash = _manifest_digest(config)
            initial_observed = True
            needs_recovery = os.path.lexists(pending)
        if needs_recovery:
            if mode in {"check", "doctor"} or dry_run:
                raise RecoveryError("interrupted workflow transaction; run sync to recover it")
            with _lock(config, write=True):
                if verify_config:
                    verify_config()
                recovered = _recover(config)
                if mode in {"sync", "recover"}:
                    _cleanup_temporaries(config)
                if mode == "rollback" and recovered == "rollback":
                    return {"status": "rolled_back", "changed": [], "removed": [], "released": [],
                            "conflicts": [], "errors": [], "recovered": True, "held": [],
                            "committed": True, "transaction_id": (_manifest(config) or {}).get("transaction_id"),
                            "manifest_hash": _manifest_digest(config)}
        if mode == "recover":
            # Recover only the pending journal. Never apply new inputs or undo
            # the previous successful transaction after repairing a failed one.
            with _lock(config, write=not dry_run):
                if verify_config:
                    verify_config()
                if not dry_run:
                    _cleanup_temporaries(config)
                current = _manifest(config)
                current_hash = _manifest_digest(config)
            return {"status": "recovered", "recovered": needs_recovery,
                    "changed": [], "removed": [], "released": [], "conflicts": [], "errors": [], "held": [],
                    "committed": needs_recovery and initial_hash != current_hash,
                    "transaction_id": (current or {}).get("transaction_id"), "manifest_hash": current_hash}
        renders = {} if mode == "rollback" else _render_all(config)
        writable = mode in {"sync", "rollback", "recover"} and not dry_run
        # Check before creating even the lock directory; conflicts never authorize
        # creation of an ownership manifest over a user's existing skill.
        if not writable:
            with _lock(config, write=False):
                old = _manifest(config)
                return _rollback(config, old, dry_run=True) if mode == "rollback" else _plan(config, renders, old)
        with _lock(config, write=False):
            old = _manifest(config)
            preliminary = _plan(config, renders, old) if mode == "sync" else None
            if preliminary and preliminary["status"] == "conflict":
                return preliminary
            has_temporaries = bool(_temporary_candidates(config)) if preliminary else False
        if (preliminary and not preliminary["changed"] and not preliminary["removed"]
                and not preliminary["released"] and not preliminary["manifest_upgrade_required"]):
            if has_temporaries:
                with _lock(config, write=True):
                    if verify_config:
                        verify_config()
                    _cleanup_temporaries(config)
            return preliminary
        with _lock(config, write=True):
            if verify_config:
                verify_config()
            if mode == "sync":
                _cleanup_temporaries(config)
            old = _manifest(config)
            if mode == "rollback":
                return _rollback(config, old, dry_run=False)
            config = load_config(config)
            renders = _render_all(config)
            plan = _plan(config, renders, old)
            if plan["status"] == "conflict" or not (plan["changed"] or plan["removed"]
                                                   or plan["released"]
                                                   or plan["manifest_upgrade_required"]):
                return plan
            if verify_config:
                verify_config()
            return _apply(config, renders, old, plan)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        current = None
        current_hash = None
        if isinstance(config, dict) and "state_dir" in config:
            try:
                current = _manifest(config)
                current_hash = _manifest_digest(config)
            except (OSError, ValueError, KeyError, TypeError):
                pass
        preserved = getattr(exc, "last_good_preserved", not isinstance(exc, RecoveryError))
        if preserved and initial_observed and not hasattr(exc, "last_good_preserved"):
            preserved = current_hash == initial_hash
            if preserved and current:
                try:
                    preserved = all(
                        (Path(config["skills_dir"]) / name).is_symlink()
                        and os.readlink(Path(config["skills_dir"]) / name) == entry["generation"]
                        and _stored_issue(name, entry, config) is None
                        for name, entry in current["skills"].items()
                    )
                except (OSError, ValueError, KeyError, TypeError):
                    preserved = False
        return {"status": "error", "changed": [], "removed": [], "released": [], "conflicts": [],
                "errors": [str(exc)], "last_good_preserved": preserved,
                "held": [], "committed": bool(initial_observed and current and current_hash != initial_hash),
                "transaction_id": (current or {}).get("transaction_id"), "manifest_hash": current_hash}


def _configuration_identity(config: str | Path | dict[str, Any]) -> str:
    if isinstance(config, dict):
        return _hash(config)
    path = Path(config)
    return _hash({"path": str(path.absolute()), "object": fingerprint(path),
                  "bytes": hashlib.sha256(path.read_bytes()).hexdigest()})


def run(config: str | Path | dict[str, Any], mode: str = "check", *, dry_run: bool = False) -> dict[str, Any]:
    """Keep the managed installation lock outside the existing skill lock."""
    try:
        writable = mode in {"sync", "rollback", "recover"} and not dry_run
        stamp = _configuration_identity(config) if writable else None
        normalized = load_config(config)
        with _installation_guard(normalized, write=writable):
            def verify_config() -> None:
                if _configuration_identity(config) != stamp:
                    raise SyncError("workflow configuration changed while waiting for installation ownership")

            if writable:
                verify_config()
                normalized = load_config(config)
                verify_config()
            return _run(normalized, mode, dry_run=dry_run,
                        verify_config=verify_config if writable else None)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {"status": "error", "changed": [], "removed": [], "released": [], "conflicts": [],
                "errors": [str(exc)], "last_good_preserved": True, "held": [],
                "committed": False, "transaction_id": None, "manifest_hash": None}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("check", "sync", "doctor", "rollback", "review", "recover"))
    parser.add_argument("--config", required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--hook", action="store_true", help="SessionStart additionalContext JSON; failures are advisory")
    parser.add_argument("--skill")
    parser.add_argument("--source-hash")
    parser.add_argument("--override-hash")
    parser.add_argument("--evidence")
    args = parser.parse_args(argv)
    if args.mode == "review":
        if not all((args.skill, args.source_hash, args.override_hash, args.evidence)) or args.dry_run or args.hook:
            parser.error("review needs --skill, --source-hash, --override-hash and --evidence; no --hook/--dry-run")
        result = review(args.config, skill=args.skill, source_hash=args.source_hash,
                        override_hash=args.override_hash, evidence=args.evidence)
    else:
        result = run(args.config, args.mode, dry_run=args.dry_run)
    if args.hook:
        payload: dict[str, Any] = {}
        if result["status"] != "current":
            actions = [action + ": " + ", ".join(item["name"] for item in result.get("release_details", [])
                                                if item["action"] == action)
                       for action in ("copied", "preserved", "removed")
                       if any(item["action"] == action for item in result.get("release_details", []))]
            if result["status"] == "updated":
                context = "Codex workflow skills refreshed: " + ", ".join(result["changed"] + result["removed"] + result["released"]) + "."
                if actions:
                    context += " Handoff " + "; ".join(actions) + "."
                context += " Skill discovery may require a new session; this did not grant tool trust."
            else:
                details = result.get("conflicts", []) + result.get("errors", [])
                details += [item["name"] + ": " + item["reason"] for item in result.get("held", [])]
                context = "Codex workflow sync warning: " + result["status"] + ". " + "; ".join(details)
                if result.get("committed"):
                    context += " Other skills were refreshed: " + ", ".join(result["changed"] + result["removed"] + result["released"]) + "."
                    if actions:
                        context += " Handoff " + "; ".join(actions) + "."
                unverified = [item["name"] for item in result.get("held", [])
                              if not item.get("last_good_content_verified")]
                if unverified:
                    context += " Prior resource bytes are unverified for: " + ", ".join(unverified) + "."
                context += (" Existing installed skills were preserved; inspect workflow-sync doctor."
                            if result.get("last_good_preserved", True)
                            else " Recovery is incomplete; inspect workflow-sync doctor before using these skills.")
            payload = {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": context}}
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        return 0
    sys.stdout.write(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2) + "\n")
    return (0 if result["status"] in {"current", "updated", "rolled_back", "reviewed", "recovered"}
            else 3 if result["status"] == "review_required" else 1 if result["status"] == "outdated" else 2)


if __name__ == "__main__":
    raise SystemExit(main())
