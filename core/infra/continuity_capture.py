#!/usr/bin/env python3
"""Exact-session transcript capture for local continuity, without model calls.

User/assistant text and full masked tool calls/results are captured. Model reasoning,
base instructions, environment metadata and encrypted content are never rendered.
The source path and its native identity must both be supplied explicitly.
"""
from __future__ import annotations

import fcntl
import hashlib
import importlib.util
import json
import os
import re
import stat
import tempfile
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SUPPORTED_RUNTIMES = {"claude", "codex"}
EVENT_MARKER = re.compile(r"<!-- continuity-event:([a-f0-9]{64}) -->")
_PRIVATE_KEY = re.compile(
    r"-----BEGIN ([A-Z ]*PRIVATE KEY)-----.*?-----END \1-----", re.DOTALL
)
_VENDOR = re.compile(
    r"(?<![A-Za-z0-9])(?:sk-(?:proj-|ant-[A-Za-z0-9]+-)?[A-Za-z0-9_-]{12,}"
    r"|github_pat_[A-Za-z0-9_]{16,}|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|glpat-[A-Za-z0-9_-]{12,}|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|AIza[A-Za-z0-9_-]{20,})"
)
# A value is one of three forms. A quote may carry backslashes: in a JSON record a quote inside
# a string is \", and in JSON inside JSON \\\". A quoted value with spaces or separators in it
# starts neither with a space nor with punctuation that carries on the code after a string, so that
# in split("token=")[1] the closing quote is not taken for an opening one. It ends neither with a
# space nor with : or =, as then the quote opens the next value of an unclosed one.
# A run of backslashes is only tried from its start, which keeps a long one from taking quadratic
# time.
_ASSIGNMENT = re.compile(
    r"(?P<prefix>(?:(?<!\\)\\*[\"'])?(?:[A-Za-z_][A-Za-z0-9_.-]*"
    r"(?:token|password|passwd|secret|api_key|apikey|private_key)"
    r"|token|password|passwd|secret|api_key|apikey|private_key)(?:\\*[\"'])?\s*[:=]\s*)"
    r"(?:"
    # in plain quotes, on one line; a backslash escapes the next character
    r"(?P<quote>[\"'])(?P<quoted>"
    r"(?![\s),;:\]}+.])(?:\\.|(?!(?P=quote))[^\\\n]|\\(?=(?P=quote))){4,}(?<![\s:=])"
    # one word may start with any punctuation
    r"|[^\s\"',;\]}]{4,}"
    r")(?P=quote)"
    # in escaped quotes: may hold more deeply escaped quotes, and does not run past an escaped
    # line break
    r"|(?P<escaped>\\+[\"'])(?![\s),;:\]}+.])"
    r"(?P<inner>(?:(?!(?P=escaped)|\\[nr])[^\n]|(?<=\\)(?P=escaped)){4,})"
    r"(?<![\s:=])(?P=escaped)"
    # bare: stops before an escaped quote, which belongs to the text around the value
    r"|(?P<bare>(?=[^\s\"',;\]}]{4})(?:[^\s\\\"',;\]}]|\\+(?![\\\"']))+)"
    r")", re.IGNORECASE
)
_AUTH = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9_+/=.-]{6,}", re.IGNORECASE)
_URL_SECRET = re.compile(
    r"([?&](?:token|key|api_key|secret|password|signature)=)[^\s&#\"']+", re.IGNORECASE
)


class CaptureError(RuntimeError):
    """Capture refused; messages contain fixed descriptions, never source values."""


def _builtin_mask(text: str) -> str:
    text = _PRIVATE_KEY.sub("[REDACTED:private-material]", text)
    text = _VENDOR.sub("[REDACTED:credential]", text)
    text = _AUTH.sub(lambda m: m.group(1) + " [REDACTED:authorization]", text)
    text = _URL_SECRET.sub(lambda m: m.group(1) + "[REDACTED:credential]", text)

    def replace(m: re.Match[str]) -> str:
        value = m.group("quoted") or m.group("inner") or m.group("bare")
        if value.startswith("[REDACTED:"):
            return m.group(0)
        quote = m.group("quote") or m.group("escaped") or ""
        return m.group("prefix") + quote + "[REDACTED:credential]" + quote

    return _ASSIGNMENT.sub(replace, text)


def _masker(config: dict[str, Any]) -> Callable[[str], str]:
    module_path = config.get("redact_module")
    if not module_path and config.get("claude_capture_script"):
        module_path = str(Path(config["claude_capture_script"]).expanduser().with_name("redact.py"))
    external: Callable[[str], str] | None = None
    if module_path:
        try:
            spec = importlib.util.spec_from_file_location("_continuity_redactor", module_path)
            if spec is None or spec.loader is None:
                raise CaptureError("redactor unavailable")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            external = module.redact_text
            if not isinstance(external("probe"), str):
                raise CaptureError("redactor returned invalid output")
        except (Exception, SystemExit):  # noqa: BLE001 - a configured redactor must fail closed on any failure
            raise CaptureError("configured redactor unavailable") from None

    def mask(text: str) -> str:
        try:
            result = external(text) if external else text
            if not isinstance(result, str):
                raise CaptureError("redactor returned invalid output")
            return _builtin_mask(result)
        except (Exception, SystemExit):  # noqa: BLE001 - never emit unmasked text or external exception values
            raise CaptureError("redaction failed") from None

    return mask


def mask_text(text: str, config: dict[str, Any] | None = None) -> str:
    """Mask before truncation; a configured redactor never silently falls back."""
    return _masker(config or {})(text)


def _text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(filter(None, (_text(part) for part in content)))
    if isinstance(content, dict) and content.get("type") in {"text", "input_text", "output_text"}:
        return str(content.get("text", ""))
    return ""


def _entry(record: dict[str, Any], index: int, role: str, text: str, kind: str = "message") -> dict[str, Any]:
    # Native event IDs survive source rotation; canonical hashes distinguish
    # repeated text when an older runtime provides no event identity.
    identity = record.get("uuid") or record.get("ordinal")
    if identity is None:
        identity = hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()
    key = hashlib.sha256(f"{identity}:{role}:{kind}:{index}".encode()).hexdigest()
    return {"key": key, "role": role, "kind": kind, "text": text,
            "timestamp": str(record.get("timestamp") or "")}


def _claude_entries(record: dict[str, Any]) -> list[dict[str, Any]]:
    if record.get("type") not in {"user", "assistant"}:
        return []
    msg = record.get("message", {})
    if not isinstance(msg, dict):
        return []
    role = msg.get("role", record["type"])
    if role not in {"user", "assistant"}:
        return []
    content = msg.get("content", [])
    if isinstance(content, str):
        return [_entry(record, 0, role, content)] if content else []
    result = []
    for i, item in enumerate(content if isinstance(content, list) else []):
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "text" and item.get("text"):
            result.append(_entry(record, i, role, str(item["text"])))
        elif kind == "tool_use":
            body = json.dumps({"name": item.get("name"), "input": item.get("input")}, ensure_ascii=False)
            result.append(_entry(record, i, "tool", body, "call"))
        elif kind == "tool_result":
            body = _text(item.get("content"))
            result.append(_entry(record, i, "tool", body, "result"))
    return result


def _codex_entries(record: dict[str, Any], event_fallback: bool) -> list[dict[str, Any]]:
    data = record.get("payload", {})
    if not isinstance(data, dict):
        return []
    if record.get("type") == "response_item":
        kind = data.get("type")
        if kind == "message" and data.get("role") in {"user", "assistant"}:
            if data.get("channel") == "analysis":
                return []
            body = _text(data.get("content"))
            return [_entry(record, 0, data["role"], body)] if body else []
        if kind in {"function_call", "custom_tool_call"}:
            body = json.dumps({"name": data.get("name"),
                               "input": data.get("arguments", data.get("input"))}, ensure_ascii=False)
            return [_entry(record, 0, "tool", body, "call")]
        if kind in {"function_call_output", "custom_tool_call_output"}:
            output = data.get("output", "")
            body = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)
            return [_entry(record, 0, "tool", body, "result")]
    if event_fallback and record.get("type") == "event_msg":
        roles = {"user_message": "user", "agent_message": "assistant"}
        role = roles.get(data.get("type"))
        if role and isinstance(data.get("message"), str):
            return [_entry(record, 0, role, data["message"])]
    return []


HASH_BLOCK_BYTES = 1024 * 1024


def _check_arguments(runtime: str, native_id: str) -> None:
    if runtime not in SUPPORTED_RUNTIMES:
        raise CaptureError("unsupported runtime")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}", native_id):
        raise CaptureError("invalid native identity")


def _complete_records(data: bytes) -> tuple[list[dict[str, Any]], int]:
    # An unfinished tail belongs to the next capture, including syntactically
    # valid JSON that the active producer has not yet terminated with a newline.
    end = data.rfind(b"\n") + 1
    records = []
    for line in data[:end].splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except (ValueError, UnicodeError) as exc:
            raise CaptureError("invalid complete transcript record") from exc
        if isinstance(record, dict):
            records.append(record)
    return records, end


def _has_messages(records: list[dict[str, Any]]) -> bool:
    """Native message items make the event-message fallback unnecessary for the whole source."""
    return any(r.get("type") == "response_item" and isinstance(r.get("payload"), dict)
               and r["payload"].get("type") == "message" for r in records)


def _entries(records: list[dict[str, Any]], runtime: str, fallback: bool) -> list[dict[str, Any]]:
    entries = []
    seen = set()
    for record in records:
        parts = _claude_entries(record) if runtime == "claude" else _codex_entries(record, fallback)
        for entry in parts:
            if entry["key"] not in seen:
                entries.append(entry)
                seen.add(entry["key"])
    return entries


def parse_transcript(path: str | Path, runtime: str, native_id: str,
                     previous_offset: int | None = None) -> dict[str, Any]:
    """Read complete JSONL records and verify the explicit native session ID."""
    _check_arguments(runtime, native_id)
    try:
        data = Path(path).expanduser().read_bytes()
    except OSError as exc:
        raise CaptureError("transcript unavailable") from exc
    records, end = _complete_records(data)
    if runtime == "codex":
        meta = [r.get("payload", {}) for r in records if r.get("type") == "session_meta"]
        if not meta or any(not isinstance(m, dict) or m.get("id") != native_id for m in meta):
            raise CaptureError("transcript identity mismatch")
        metadata = meta[0]
    else:
        ids = {r.get("sessionId") for r in records if r.get("sessionId")}
        if ids != {native_id}:
            raise CaptureError("transcript identity mismatch")
        metadata = next((r for r in records if r.get("timestamp")), {})
    has_messages = _has_messages(records)
    stat = Path(path).expanduser().stat()
    earlier = (previous_offset if isinstance(previous_offset, int) and not isinstance(previous_offset, bool)
               and 0 <= previous_offset <= end else None)
    return {"entries": _entries(records, runtime, not has_messages),
            "timestamp": metadata.get("timestamp"),
            "source_session_id": metadata.get("session_id"), "offset": end,
            "source_bytes": len(data), "source_hash": hashlib.sha256(data[:end]).hexdigest(),
            "source_inode": f"{stat.st_dev}:{stat.st_ino}", "has_messages": has_messages,
            "previous_hash": None if earlier is None else hashlib.sha256(data[:earlier]).hexdigest()}


def parse_transcript_since(path: str | Path, runtime: str, native_id: str,
                           previous: dict[str, Any]) -> dict[str, Any] | None:
    """Parse only the records after a previous capture's cursor.

    None means a full read is required: no usable cursor, another path or file, a source
    shorter than the cursor, or any byte before the cursor changed. The bytes already captured
    are hashed again (no parsing or masking) and must match the saved `source_hash`, so the
    result equals a full reread. Identity is checked on the new records; the earlier ones
    passed the same check when they were captured.
    """
    _check_arguments(runtime, native_id)
    offset, saved = previous.get("offset"), previous.get("source_hash")
    if (not isinstance(offset, int) or isinstance(offset, bool) or offset <= 0
            or not isinstance(saved, str) or not isinstance(previous.get("has_messages"), bool)):
        return None
    source = Path(path).expanduser()
    try:
        resolved = str(source.resolve())
        with source.open("rb") as stream:
            info = os.fstat(stream.fileno())
            if (resolved != previous.get("source") or info.st_size < offset
                    or f"{info.st_dev}:{info.st_ino}" != previous.get("source_inode")):
                return None
            digest, left = hashlib.sha256(), offset
            while left:
                block = stream.read(min(HASH_BLOCK_BYTES, left))
                if not block:
                    return None  # shrank while being read
                digest.update(block)
                left -= len(block)
            if digest.hexdigest() != saved:
                return None
            chunk = stream.read()
    except (OSError, RuntimeError) as exc:  # RuntimeError: a symlink loop before Python 3.13
        raise CaptureError("transcript unavailable") from exc
    records, end = _complete_records(chunk)
    digest.update(chunk[:end])
    if runtime == "codex":
        if any(r.get("type") == "session_meta" and (not isinstance(r.get("payload"), dict)
                                                    or r["payload"].get("id") != native_id)
               for r in records):
            raise CaptureError("transcript identity mismatch")
    elif {r.get("sessionId") for r in records if r.get("sessionId")} - {native_id}:
        raise CaptureError("transcript identity mismatch")
    has_messages = previous["has_messages"] or _has_messages(records)
    return {"entries": _entries(records, runtime, not has_messages), "timestamp": None,
            "source_session_id": None, "offset": offset + end, "source_bytes": offset + len(chunk),
            "source_hash": digest.hexdigest(), "source_inode": previous["source_inode"],
            "has_messages": has_messages, "incremental": True}


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def _atomic(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temp = tempfile.mkstemp(prefix=".continuity-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def _start_date(value: object) -> datetime:
    try:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return result.replace(tzinfo=timezone.utc) if result.tzinfo is None else result
    except (ValueError, TypeError):
        return datetime.now(timezone.utc)


def _append_index(path: Path, start: datetime, marker: str, row: str) -> None:
    """Share the native writer's index-inode flock; never replace its inode.

    The day index has independent capture providers. A private lock plus atomic
    replacement would orphan a native writer's already-open descriptor and lose
    its later append, so only a first, stable row for this session is appended.
    """
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_APPEND
                 | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), 0o600)
    with os.fdopen(fd, "a+b") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise CaptureError("transcript index is not a regular file")
        fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            stream.seek(0)
            previous = stream.read()
            if marker.encode("utf-8") in previous:
                return
            init = (f"---\ntype: transcript-index\ndate: {start:%Y-%m-%d}\n---\n\n"
                    f"# Session index · {start:%Y-%m-%d}\n\n")
            prefix = init if not previous else ("\n" if not previous.endswith(b"\n") else "")
            stream.seek(0, os.SEEK_END)
            stream.write((prefix + row).encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def _render(entry: dict[str, Any], masker: Callable[[str], str], digest: bool = False) -> str:
    body = masker(entry["text"]).replace("<!-- continuity-", "&lt;!-- continuity-")
    if digest:
        body = " ".join(body.split())[:240]
    timestamp = masker(entry["timestamp"])
    return (f"<!-- continuity-event:{entry['key']} -->\n"
            f"### {entry['role']} · {timestamp}\n\n{body}\n\n")


def capture(config: dict[str, Any], runtime: str, native_id: str,
            transcript_path: str | Path, instance_id: str | None = None) -> dict[str, Any]:
    """Capture a supplied transcript, append idempotently, and update derived views.

    All content is parsed and masked before the first filesystem mutation. Each
    owned artifact is replaced atomically, and the cursor is saved last. Event
    markers let an interrupted capture repair digest/index on its next run.
    """
    if not config.get("brain_dir"):
        raise CaptureError("brain directory is not configured")
    configured_zone = None
    if config.get("timezone") is not None:
        try:
            configured_zone = ZoneInfo(config["timezone"])
        except (TypeError, ValueError, ZoneInfoNotFoundError):
            raise CaptureError("invalid capture timezone") from None
    if instance_id is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}", instance_id):
        raise CaptureError("invalid instance identity")
    _check_arguments(runtime, native_id)
    masker = _masker(config)
    safe_id = masker(native_id)
    safe_instance = masker(instance_id or "unspecified")
    identity = hashlib.sha256(f"{runtime}:{native_id}".encode()).hexdigest()
    brain = Path(config["brain_dir"]).expanduser().resolve()
    state_dir = Path(config.get("capture_state_dir") or brain / ".continuity-capture").expanduser()
    state_path = state_dir / f"{identity}.json"

    def prepare(previous: dict[str, Any], incremental: bool = True) -> tuple[dict, dict, dict]:
        """Parse (only past the cursor when it still holds) and mask; nothing is written."""
        parsed = None
        if incremental and previous:
            parsed = parse_transcript_since(transcript_path, runtime, native_id, previous)
        if parsed is None:
            parsed = parse_transcript(transcript_path, runtime, native_id, previous.get("offset"))
        return (parsed, {e["key"]: _render(e, masker) for e in parsed["entries"]},
                {e["key"]: _render(e, masker, digest=True) for e in parsed["entries"]})

    try:
        hint = json.loads(_read(state_path) or "{}")
    except (OSError, ValueError):
        hint = {}
    parsed, rendered, digested = prepare(hint if isinstance(hint, dict) else {})
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_fd = os.open(state_dir / ".capture.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        with os.fdopen(lock_fd, "r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            previous = json.loads(_read(state_path) or "{}")
            if not isinstance(previous, dict):
                raise CaptureError("capture state is not an object")
            if previous != hint:  # another capture moved the cursor after the unlocked read
                parsed, rendered, digested = prepare(previous)
            start = _start_date(previous.get("started_at") or parsed["timestamp"])
            # Existing raw captures are never moved when presentation settings
            # change. Only a first capture chooses its local filename/day index.
            if not previous.get("started_at") and configured_zone is not None:
                start = start.astimezone(configured_zone)
            base = f"{start:%Y-%m-%d-%H%M}-{runtime}-{identity[:24]}"
            folder = brain / "raw" / "transcripts" / f"{start:%Y-%m}"
            output = folder / f"{base}.md"
            digest = folder / f"{base}.digest.md"
            index = folder.parent / f"{start:%Y-%m-%d}-index.md"
            header = (f"# Session capture\n\nRuntime: {runtime}\nNative ID: {safe_id}\n"
                      f"Started: {start.isoformat()}\n\n")
            old_body = _read(output)
            old_digest = _read(digest)
            present = set(EVENT_MARKER.findall(old_body))
            present_digest = set(EVENT_MARKER.findall(old_digest))
            if parsed.get("incremental") and (present != present_digest
                                              or len(present) != previous.get("total_records")):
                # The artifacts no longer hold every earlier record; repair them from a full read.
                parsed, rendered, digested = prepare(previous, incremental=False)
            pending = [e for e in parsed["entries"] if e["key"] not in present]
            pending_digest = [e for e in parsed["entries"] if e["key"] not in present_digest]
            body = old_body or header
            if pending:
                body += f"<!-- continuity-instance:{safe_instance} -->\n\n"
                body += "".join(rendered[e["key"]] for e in pending)
            digest_body = (old_digest or header.replace("# Session capture", "# Session digest"))
            digest_body += "".join(digested[e["key"]] for e in pending_digest)
            total = len(set(EVENT_MARKER.findall(body)))
            generation = previous.get("source_generation", 0)
            if not isinstance(generation, int) or isinstance(generation, bool):
                raise CaptureError("capture state has an invalid generation")
            source = str(Path(transcript_path).expanduser().resolve())
            if previous and not parsed.get("incremental"):
                prior = previous.get("offset", 0)
                if not isinstance(prior, int) or isinstance(prior, bool):
                    raise CaptureError("capture state has an invalid cursor")
                # Truncated, or any byte before the saved cursor changed (appended or not).
                rewritten = (parsed["offset"] < prior
                             or parsed["previous_hash"] != previous.get("source_hash"))
                if (rewritten or parsed["source_inode"] != previous.get("source_inode")
                        or source != previous.get("source")):
                    generation += 1
            marker = f"<!-- continuity-session:{identity} -->"
            # Counts live in the owned state/digest; an index row stays stable
            # so independent providers can append under the same inode lock.
            row = f"{marker}\n- {runtime} `{safe_id}` · [{base}]({start:%Y-%m}/{base}.md)\n"
            session = (previous.get("source_session_id", "") if parsed.get("incremental")
                       else masker(str(parsed["source_session_id"] or "")))
            state = {"schema_version": 1, "runtime": runtime, "native_id": safe_id,
                     "instance_id": safe_instance, "source": source,
                     "source_session_id": session,
                     "started_at": start.isoformat(), "offset": parsed["offset"],
                     "source_hash": parsed["source_hash"], "source_inode": parsed["source_inode"],
                     "has_messages": parsed["has_messages"],
                     "source_generation": generation,
                     "total_records": total, "file": str(output), "digest": str(digest), "index": str(index)}
            # Never rewrite an unchanged artifact. The supplied source is never touched.
            for path, before, after in ((output, old_body, body), (digest, old_digest, digest_body)):
                if before != after:
                    _atomic(path, after)
            _append_index(index, start, marker, row)
            serialized = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
            if _read(state_path) != serialized:
                _atomic(state_path, serialized)
            return {"file": str(output), "digest": str(digest), "index": str(index),
                    "state": str(state_path), "records": len(pending), "total_records": total,
                    "source_generation": generation}
    except (OSError, ValueError) as exc:
        raise CaptureError("capture persistence failed") from exc
