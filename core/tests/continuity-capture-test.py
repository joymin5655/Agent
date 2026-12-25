#!/usr/bin/env python3
"""Fixture-only capture tests; no access to a live transcript or vault."""
from __future__ import annotations

import fcntl
import json
import multiprocessing
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "infra"))
import continuity_capture as cap

STAMP = "2026-01-02T03:04:05Z"


def codex(sid: str, text: str = "First request", ordinal: int = 1) -> list[dict]:
    return [{"type": "session_meta", "timestamp": STAMP,
             "payload": {"id": sid, "session_id": "host-session", "timestamp": STAMP}},
            {"type": "response_item", "timestamp": STAMP, "ordinal": ordinal,
             "payload": {"type": "message", "role": "user",
                         "content": [{"type": "input_text", "text": text}]}}]


def claude(sid: str, text: str = "First request") -> list[dict]:
    return [{"type": "user", "timestamp": STAMP, "sessionId": sid, "uuid": "request-1",
             "message": {"role": "user", "content": text}},
            {"type": "assistant", "timestamp": STAMP, "sessionId": sid, "uuid": "reply-1",
             "message": {"role": "assistant", "content": [
                 {"type": "thinking", "thinking": "PRIVATE_REASONING"},
                 {"type": "text", "text": "Completed verification"}]}}]


def worker(config: dict, source: str) -> None:
    cap.capture(config, "codex", "thread-a", source)


class CaptureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / "source.jsonl"
        self.config = {"brain_dir": str(self.root / "brain"),
                       "capture_state_dir": str(self.root / "state")}

    def tearDown(self) -> None:
        self.temp.cleanup()

    def write(self, rows: list[dict]) -> None:
        self.source.write_text("".join(json.dumps(r) + "\n" for r in rows))

    def output(self, result: dict) -> str:
        return Path(result["file"]).read_text()

    def test_codex_exact_thread_metadata(self) -> None:
        self.write(codex("thread-a"))
        r = cap.capture(self.config, "codex", "thread-a", self.source, "instance-a")
        self.assertEqual(r["records"], 1)
        self.assertIn("Native ID: thread-a", self.output(r))
        self.assertEqual(json.loads(Path(r["state"]).read_text())["source_session_id"], "host-session")
        self.assertEqual(stat.S_IMODE(Path(r["state"]).stat().st_mode), 0o600)

    def test_claude_text_and_reasoning_omission(self) -> None:
        self.write(claude("claude-a"))
        r = cap.capture(self.config, "claude", "claude-a", self.source)
        self.assertEqual(r["records"], 2)
        self.assertIn("Completed verification", self.output(r))
        self.assertNotIn("PRIVATE_REASONING", self.output(r))

    def test_codex_reasoning_and_base_instructions_omitted(self) -> None:
        rows = codex("thread-a")
        rows[0]["payload"]["base_instructions"] = {"text": "PRIVATE_BASE"}
        rows += [{"type": "response_item", "ordinal": 2,
                  "payload": {"type": "reasoning", "encrypted_content": "PRIVATE_REASONING"}},
                 {"type": "response_item", "ordinal": 3,
                  "payload": {"type": "message", "role": "assistant", "channel": "analysis",
                              "content": [{"type": "output_text", "text": "PRIVATE_ANALYSIS"}]}}]
        self.write(rows)
        r = cap.capture(self.config, "codex", "thread-a", self.source)
        self.assertNotIn("PRIVATE_", self.output(r))

    def test_identity_mismatch_leaves_no_outputs(self) -> None:
        self.write(codex("thread-a"))
        with self.assertRaises(cap.CaptureError):
            cap.capture(self.config, "codex", "host-session", self.source)
        self.assertFalse(Path(self.config["brain_dir"]).exists())
        self.assertFalse(Path(self.config["capture_state_dir"]).exists())

    def test_claude_mixed_identity_refused(self) -> None:
        self.write(claude("claude-a") + claude("claude-b"))
        with self.assertRaises(cap.CaptureError):
            cap.capture(self.config, "claude", "claude-a", self.source)

    def test_missing_source_and_bad_complete_record_refused(self) -> None:
        with self.assertRaises(cap.CaptureError):
            cap.capture(self.config, "codex", "thread-a", self.source)
        self.source.write_text("not-json\n")
        with self.assertRaises(cap.CaptureError):
            cap.capture(self.config, "codex", "thread-a", self.source)
        self.assertFalse(Path(self.config["capture_state_dir"]).exists())

    def test_idempotent_incremental_append(self) -> None:
        rows = codex("thread-a")
        self.write(rows)
        first = cap.capture(self.config, "codex", "thread-a", self.source)
        original = Path(first["file"]).read_bytes()
        stamp = Path(first["file"]).stat().st_mtime_ns
        again = cap.capture(self.config, "codex", "thread-a", self.source)
        self.assertEqual(again["records"], 0)
        self.assertEqual(Path(first["file"]).stat().st_mtime_ns, stamp)
        rows += [{"type": "response_item", "timestamp": STAMP, "ordinal": 2,
                  "payload": {"type": "message", "role": "assistant",
                              "content": [{"type": "output_text", "text": "A new result"}]}}]
        self.write(rows)
        appended = cap.capture(self.config, "codex", "thread-a", self.source)
        self.assertEqual(appended["records"], 1)
        self.assertEqual(appended["total_records"], 2)
        self.assertTrue(Path(first["file"]).read_bytes().startswith(original))

    def test_same_short_id_uses_separate_artifacts(self) -> None:
        self.write(codex("abcdefgh-one"))
        first = cap.capture(self.config, "codex", "abcdefgh-one", self.source)
        self.write(codex("abcdefgh-two"))
        second = cap.capture(self.config, "codex", "abcdefgh-two", self.source)
        self.assertNotEqual(first["file"], second["file"])

    def test_first_capture_timezone_converts_filename_and_day_index(self) -> None:
        rows = codex("thread-a")
        rows[0]["payload"]["timestamp"] = "2026-01-02T23:30:00Z"
        self.write(rows)
        self.config["timezone"] = "Asia/Seoul"
        result = cap.capture(self.config, "codex", "thread-a", self.source)
        self.assertTrue(Path(result["file"]).name.startswith("2026-01-03-0830-codex-"))
        self.assertEqual(Path(result["index"]).name, "2026-01-03-index.md")
        state = json.loads(Path(result["state"]).read_text())
        self.assertEqual(state["started_at"], "2026-01-03T08:30:00+09:00")

    def test_timezone_change_does_not_move_previous_raw_capture(self) -> None:
        rows = codex("thread-a")
        rows[0]["payload"]["timestamp"] = "2026-01-02T23:30:00Z"
        self.write(rows)
        first = cap.capture(self.config, "codex", "thread-a", self.source)
        original = Path(first["file"]).read_bytes()
        self.config["timezone"] = "Asia/Seoul"
        again = cap.capture(self.config, "codex", "thread-a", self.source)
        self.assertEqual(first["file"], again["file"])
        self.assertEqual(first["index"], again["index"])
        self.assertEqual(Path(again["file"]).read_bytes(), original)
        self.assertFalse(Path(again["index"]).with_name("2026-01-03-index.md").exists())
        state = json.loads(Path(again["state"]).read_text())
        self.assertEqual(state["started_at"], "2026-01-02T23:30:00+00:00")

    def test_invalid_timezone_refuses_without_writing(self) -> None:
        self.write(codex("thread-a"))
        self.config["timezone"] = "Not/A_Timezone"
        with self.assertRaises(cap.CaptureError):
            cap.capture(self.config, "codex", "thread-a", self.source)
        self.assertFalse(Path(self.config["capture_state_dir"]).exists())

    def test_unfinished_tail_waits_for_newline(self) -> None:
        rows = codex("thread-a")
        pending = {"type": "response_item", "timestamp": STAMP, "ordinal": 2,
                   "payload": {"type": "message", "role": "assistant",
                               "content": [{"type": "output_text", "text": "Later"}]}}
        self.write(rows)
        with self.source.open("a") as stream:
            stream.write(json.dumps(pending))
        first = cap.capture(self.config, "codex", "thread-a", self.source)
        self.assertEqual(first["records"], 1)
        with self.source.open("a") as stream:
            stream.write("\n")
        second = cap.capture(self.config, "codex", "thread-a", self.source)
        self.assertEqual(second["records"], 1)

    def test_source_truncation_keeps_previous_capture(self) -> None:
        self.write(codex("thread-a", "Old request") + [
            {"type": "response_item", "timestamp": STAMP, "ordinal": 2,
             "payload": {"type": "message", "role": "assistant",
                         "content": [{"type": "output_text", "text": "Old result"}]}}])
        first = cap.capture(self.config, "codex", "thread-a", self.source)
        self.write(codex("thread-a", "New request", ordinal=4))
        second = cap.capture(self.config, "codex", "thread-a", self.source)
        self.assertEqual(second["file"], first["file"])
        self.assertIn("Old result", self.output(second))
        self.assertIn("New request", self.output(second))
        self.assertEqual(second["source_generation"], 1)

    def test_masking_before_tool_truncation_and_in_all_artifacts(self) -> None:
        token = "sk-" + "a1B2c3D4" * 8
        password = "a9Secret" + "Value42"
        key_block = "-" * 5 + "BEGIN PRIVATE KEY" + "-" * 5 + "\nPRIVATE_MATERIAL\n"
        key_block += "-" * 5 + "END PRIVATE KEY" + "-" * 5
        self.write(claude("claude-a", f"OPENAI_API_KEY={token} password='{password}'\n{key_block}"))
        result = cap.capture(self.config, "claude", "claude-a", self.source)
        for k in ("file", "digest", "index", "state"):
            text = Path(result[k]).read_text()
            self.assertNotIn(token, text)
            self.assertNotIn(password, text)
            self.assertNotIn("PRIVATE_MATERIAL", text)
        masked = cap.mask_text("Bearer " + token + " ?token=" + password)
        self.assertEqual(cap.mask_text(masked), masked)

    def test_quoted_values_with_separators_and_escaped_quotes_are_masked(self) -> None:
        tail = "efgh" + "1234"
        value, red = "abcd" + tail, "[REDACTED:credential]"
        for text, expected in (
            (f'password="abcd,{tail}"', f'password="{red}"'),
            (f"password='abcd;{tail}' next", f"password='{red}' next"),
            (f'token = "abcd {tail}", other', f'token = "{red}", other'),
            (f'client_secret: "it\'s {tail}"', f'client_secret: "{red}"'),
            (f'password="ab\\"cd {tail}" end', f'password="{red}" end'),
            (f'export PASSWORD=\\"{value}\\"', f'export PASSWORD=\\"{red}\\"'),
            (f'{{\\"api_key\\": \\"abcd {tail}\\", \\"n\\": 1}}', f'{{\\"api_key\\": \\"{red}\\", \\"n\\": 1}}'),
            (f'{{"password": "abcd, {tail}", "n": 1}}', f'{{"password": "{red}", "n": 1}}'),
            (f"password='abcd{tail}\\' next", f"password='{red}' next"),
            (f"password='abcd {tail}\\' next", f"password='{red}' next"),
            # a bare value may hold backslashes and ends before the escaped quote around it
            ('b\\"TOKEN=1\\\\n\\")', f'b\\"TOKEN={red}\\")'),
        ):
            with self.subTest(text=text):
                self.assertEqual(cap.mask_text(text), expected)
                self.assertEqual(cap.mask_text(expected), expected)

    def test_masking_keeps_json_records_readable(self) -> None:
        value, red = "abcd" + "1234efgh", "[REDACTED:credential]"
        for command, expected in (
            (f'export PASSWORD="{value}"; echo done', f'export PASSWORD="{red}"; echo done'),
            (f'PASSWORD="ab cd {value}" run', f'PASSWORD="{red}" run'),
            (f'echo "PASSWORD={value}"', f'echo "PASSWORD={red}"'),
            (f'export TOKEN="abc\\"{value}"\nls', f'export TOKEN="{red}"\nls'),
            (f'PASSWORD="ab cd {value}\\\\" run', f'PASSWORD="{red}" run'),
        ):
            with self.subTest(command=command):
                once = json.loads(cap.mask_text(json.dumps({"command": command})))
                self.assertEqual(once, {"command": expected})
                nested = json.dumps({"input": json.dumps({"cmd": command})})
                self.assertEqual(json.loads(json.loads(cap.mask_text(nested))["input"]), {"cmd": expected})

    def test_json_records_are_masked_string_by_string(self) -> None:
        red, value = "[REDACTED:credential]", "abcd " + "1234, efgh"
        unclosed = {"input": {"cmd": "grep 'password=\"abcd'"}, "out": 'x"y'}
        single = {"input": {"cmd": "grep \"password='abcd\""}, "out": "can't open"}
        for record, expected in (
            # an unclosed quote in one string does not run on into the next string
            (unclosed, unclosed),
            (single, single),
            # an escaped backslash ends the value, not the quote behind it
            ({"command": 'PASSWORD="abcd\\\\" && f("TOKEN=top secret 123")'},
             {"command": f'PASSWORD="{red}" && f("TOKEN=top secret 123")'}),
            ({"password": "abcd\\", "note": "hi"}, {"password": red, "note": "hi"}),
            # the quote after a masked address or word keeps its backslash
            ({"command": f'curl "https://h/?token={value[:4]}" "TOKEN={value[:4]}"'},
             {"command": f'curl "https://h/?token={red}" "TOKEN={red}"'}),
            # the value of a credential key goes whole, a number too
            ({"api_key": value, "DB_PASSWORD": 12345678, "tokens": 12345678, "path": "a b"},
             {"api_key": red, "DB_PASSWORD": red, "tokens": 12345678, "path": "a b"}),
            ({"token": [value], "secret": [12345678, 1]}, {"token": [red], "secret": [red, 1]}),
            # a quoted value may run over several lines
            ({"command": "PASSWORD='abcd\n1234\n' run"}, {"command": f"PASSWORD='{red}' run"}),
            ({"command": 'SECRET="abcd\nTOKEN=1234\n" run'}, {"command": f'SECRET="{red}" run'}),
            # a line break is one here, not the letter n in front of the next word
            ({"text": "a\nBearer abcdef12\n"}, {"text": "a\nBearer [REDACTED:authorization]\n"}),
            # text and half an emoji keep their form
            ({"text": "\ud55c\ud83d PASSWORD=abcd1234"}, {"text": f"\ud55c\ud83d PASSWORD={red}"}),
        ):
            for form, want in ((record, expected), ([1, record], [1, expected])):
                for text in (json.dumps(form), json.dumps(form, separators=(",", ":")), json.dumps(form, indent=2)):
                    with self.subTest(text=text):
                        masked = cap.mask_text(text)
                        self.assertEqual(json.loads(masked), want)
                        self.assertEqual(cap.mask_text(masked), masked)
                        self.assertEqual(json.loads(json.loads(cap.mask_text(json.dumps(text)))), want)
                        masked.encode("utf-8")

    def test_long_runs_do_not_stall_masking(self) -> None:
        run = "\\" * 20000
        start = time.monotonic()
        for text in (run, "token=" + run, 'token=\\"abcd' + run, 'password="abcd' + run, "a1B2" * 20000):
            cap.mask_text(text)
        self.assertLess(time.monotonic() - start, 10)  # quadratic matching takes over a minute

    def test_text_between_two_strings_is_not_taken_for_a_value(self) -> None:
        for text in (
            'grep "password=" notes.txt && echo "done"',
            '{"command": "grep password=", "path": "notes.txt"}',
            'url = "token=" + value + "&page=2"',
            'password: ""\nname: "example"',
            '{\\"cmd\\": \\"grep token=\\", \\"workdir\\": \\"/tmp\\"}',
            # the closing quote of one string, then code up to the next one
            'url.split("token=")[1].split("&")[0]',
            'if s.startswith("token="):return s.strip("x")',
            'grep("password=",x1,"foo")',
            'm["secret:"].append("x y")',
            '"token=".format(a, b)+"x"',
            'a="token=";b=f(x)+"z"',
            's["token=":join(a, b)]+"c"',
            '{"x":"password="}, {"y":1}',
            '"token="+f(a, b)+"x"',
            # a space on either side of the text between two strings
            'f("token=" + v+"x y")',
            'echo "token="$TOKEN "done"',
            # too short to be a value, and a quoted value with a space does not span lines
            "token=1 x",
            'token="ab1"',
            'password="a b"',
            'password="ab cd\nefgh"',
            'password=\\"abcd\nefgh\\"',
        ):
            for form in (text, json.dumps({"command": text})):
                with self.subTest(text=form):
                    self.assertEqual(cap.mask_text(form), form)

    def test_an_unclosed_quote_does_not_uncover_the_next_value(self) -> None:
        value = "efgh" + "1234"
        for text in (
            f"password='ab cd, token='{value}' x",
            f"password: 'ab;cd token:'{value}'",
            f'password=\\"ab cd, token=\\"{value}\\" x',
        ):
            for form in (text, json.dumps({"command": text})):
                with self.subTest(text=form):
                    self.assertNotIn(value, cap.mask_text(form))

    def test_every_name_hides_its_own_value(self) -> None:
        value, red = "abcd" + "1234", "[REDACTED:credential]"
        for text, expected in (
            # a name without a value takes the next name, and that one still hides its value
            (f"token:\npassword: {value}", f"token:\n{red} {red}"),
            (f"TOKEN=\n'x.password': '{value}'", f"TOKEN=\n'{red}': '{red}'"),
            (f'api_key: {value}secret:"ab {value}" x', f'api_key: {red}"{red}" x'),
            (f'curl h/?token=$T;PASSWORD="{value}"', f'curl h/?token={red}"{red}"'),
            (f'password="{red} {value}"', f'password="{red}"'),
            # one word after the name is its value, with a name in it or not
            (f"token:\n{value}", f"token:\n{red}"),
            (f"password=mysecret:{value}", f"password={red}"),
            ("password=topsecret=1", f"password={red}"),
        ):
            for form, want in ((text, expected), (json.dumps({"command": text}), json.dumps({"command": expected}))):
                with self.subTest(text=form):
                    self.assertEqual(cap.mask_text(form), want)

    def test_an_address_parameter_ends_at_the_next_one(self) -> None:
        value, red = "abcd" + "1234", "[REDACTED:credential]"
        for text, expected in (
            (f"GET https://h/cb?token={value}&state=xyz#top", f"GET https://h/cb?token={red}&state=xyz#top"),
            (f"curl 'https://h/?a=1&password={value}#top'", f"curl 'https://h/?a=1&password={red}#top'"),
            (f"https://h/?token={value}&secret={value}&n=2", f"https://h/?token={red}&secret={red}&n=2"),
            (f'https://h/?token=&password="ab {value}"', f'https://h/?token={red}"{red}"'),
            # outside an address the value runs on
            (f"token={value}&state=xyz", f"token={red}"),
        ):
            for form, want in ((text, expected), (json.dumps({"command": text}), json.dumps({"command": expected}))):
                with self.subTest(text=form):
                    self.assertEqual(cap.mask_text(form), want)

    def test_one_word_quoted_values_may_start_with_punctuation(self) -> None:
        red = "[REDACTED:credential]"
        for lead in ")+:.":
            with self.subTest(lead=lead):
                for end in ("", "\\\\"):
                    text = f'password="{lead}abcd' + f'1234{end}" next'
                    self.assertEqual(cap.mask_text(text), f'password="{red}" next')

    def test_quoted_secret_in_a_tool_call_never_reaches_an_artifact(self) -> None:
        value = "abcd " + "efgh,1234"
        rows = claude("claude-a")
        rows[1]["message"]["content"].append(
            {"type": "tool_use", "name": "Bash", "input": {"command": f'export PASSWORD="{value}"'}})
        self.write(rows)
        result = cap.capture(self.config, "claude", "claude-a", self.source)
        for key in ("file", "digest"):
            text = Path(result[key]).read_text()
            self.assertNotIn("efgh", text)
        self.assertIn("[REDACTED:credential]", Path(result["file"]).read_text())

    def test_explicit_redactor_unavailable_fails_closed(self) -> None:
        self.write(codex("thread-a"))
        self.config["redact_module"] = str(self.root / "missing.py")
        with self.assertRaises(cap.CaptureError):
            cap.capture(self.config, "codex", "thread-a", self.source)
        self.assertFalse(Path(self.config["capture_state_dir"]).exists())

    def test_existing_redactor_hook_is_reused(self) -> None:
        redactor = self.root / "redact.py"
        redactor.write_text("def redact_text(text):\n    return text.replace('organization-sensitive', '[REDACTED:local]')\n")
        self.config["redact_module"] = str(redactor)
        self.write(codex("thread-a", "organization-sensitive"))
        r = cap.capture(self.config, "codex", "thread-a", self.source)
        self.assertNotIn("organization-sensitive", self.output(r))

    def test_interrupted_digest_and_index_are_repaired(self) -> None:
        self.write(codex("thread-a"))
        original = cap._atomic
        calls = 0

        def fail_second(path: Path, body: str) -> None:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("fixture write failure")
            original(path, body)

        with patch.object(cap, "_atomic", fail_second), self.assertRaises(cap.CaptureError):
            cap.capture(self.config, "codex", "thread-a", self.source)
        repaired = cap.capture(self.config, "codex", "thread-a", self.source)
        self.assertEqual(repaired["records"], 0)
        self.assertEqual(repaired["total_records"], 1)
        self.assertIn("First request", Path(repaired["digest"]).read_text())
        self.assertIn("`thread-a`", Path(repaired["index"]).read_text())

    def test_native_day_index_descriptor_and_rows_are_preserved(self) -> None:
        index = Path(self.config["brain_dir"]) / "raw/transcripts/2026-01-02-index.md"
        index.parent.mkdir(parents=True)
        index.write_text("# Native daily index\n\n- native-before\n")
        inode = index.stat().st_ino
        self.write(codex("thread-a"))
        # A native producer may already have opened the index before obtaining
        # its flock. Replacing the pathname would orphan this descriptor.
        with index.open("a+b") as native:
            result = cap.capture(self.config, "codex", "thread-a", self.source)
            fcntl.flock(native, fcntl.LOCK_EX)
            try:
                native.write(b"- native-after\n")
                native.flush()
            finally:
                fcntl.flock(native, fcntl.LOCK_UN)
        self.assertEqual(index.stat().st_ino, inode)
        content = index.read_text()
        self.assertIn("native-before", content)
        self.assertIn("native-after", content)
        self.assertIn("`thread-a`", content)
        cap.capture(self.config, "codex", "thread-a", self.source)
        self.assertEqual(index.read_text(), content)
        self.assertEqual(result["index"], str(index.resolve()))

    def test_full_tool_output_is_preserved_and_digest_is_bounded(self) -> None:
        rows = codex("thread-a")
        text = "tool-result-" * 1000 + "END_OF_COMPLETE_OUTPUT"
        rows.append({"type": "response_item", "timestamp": STAMP, "ordinal": 3,
                     "payload": {"type": "function_call_output", "call_id": "call-one",
                                 "output": text}})
        self.write(rows)
        result = cap.capture(self.config, "codex", "thread-a", self.source)
        self.assertIn(text, self.output(result))
        self.assertNotIn("END_OF_COMPLETE_OUTPUT", Path(result["digest"]).read_text())

    def test_marker_injection_does_not_change_count(self) -> None:
        marker = "<!-- continuity-event:" + "a" * 64 + " -->"
        self.write(codex("thread-a", marker))
        r = cap.capture(self.config, "codex", "thread-a", self.source)
        self.assertEqual(r["total_records"], 1)
        self.assertIn("&lt;!-- continuity-event", self.output(r))

    # --- incremental capture: only records after the saved cursor are parsed and masked -----

    def _sequence(self, steps: list[str], runtime: str, sid: str, full: bool) -> tuple[bytes, bytes, list]:
        """Append each raw step and capture; `full` drops the cursor check so every capture rereads."""
        root = Path(tempfile.mkdtemp(dir=self.root))
        config = {"brain_dir": str(root / "brain"), "capture_state_dir": str(root / "state")}
        source = root / "source.jsonl"
        results = []
        with patch.object(cap, "parse_transcript", wraps=cap.parse_transcript) as reads:
            for raw in steps:
                with source.open("a") as stream:
                    stream.write(raw)
                if full:
                    for path in (root / "state").glob("*.json"):
                        data = json.loads(path.read_text())
                        data.pop("has_messages", None)
                        path.write_text(json.dumps(data))
                results.append(cap.capture(config, runtime, sid, source))
        self.assertEqual(reads.call_count, len(steps) if full else 1)
        last = results[-1]
        return (Path(last["file"]).read_bytes(), Path(last["digest"]).read_bytes(),
                [(r["records"], r["total_records"], r["source_generation"]) for r in results])

    @staticmethod
    def _lines(rows: list[dict]) -> str:
        return "".join(json.dumps(r) + "\n" for r in rows)

    def test_incremental_codex_capture_matches_full_reread(self) -> None:
        def event(kind: str, text: str, n: int) -> dict:
            return {"type": "event_msg", "timestamp": STAMP, "ordinal": n,
                    "payload": {"type": kind, "message": text}}
        message = {"type": "response_item", "timestamp": STAMP, "ordinal": 7,
                   "payload": {"type": "message", "role": "assistant",
                               "content": [{"type": "output_text", "text": "native token=abcd1234 reply"}]}}
        call = {"type": "response_item", "timestamp": STAMP, "ordinal": 3,
                "payload": {"type": "function_call", "name": "exec", "arguments": "{\"cmd\": \"ls\"}"}}
        steps = [
            self._lines([codex("thread-a")[0], event("user_message", "Fallback request", 1), call]),
            self._lines([event("agent_message", "Fallback reply", 2)]) + json.dumps(message)[:40],
            json.dumps(message)[40:] + "\n" + self._lines([call, event("agent_message", "Hidden now", 8)]),
            "",
        ]
        self.assertEqual(self._sequence(steps, "codex", "thread-a", full=False),
                         self._sequence(steps, "codex", "thread-a", full=True))

    def test_incremental_claude_capture_matches_full_reread(self) -> None:
        tool = {"type": "assistant", "timestamp": STAMP, "sessionId": "claude-a", "uuid": "tool-1",
                "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "name": "Bash", "input": {"command": "echo hi"}}]}}
        steps = [self._lines(claude("claude-a")), self._lines([tool, claude("claude-a")[0]]), ""]
        self.assertEqual(self._sequence(steps, "claude", "claude-a", full=False),
                         self._sequence(steps, "claude", "claude-a", full=True))

    def test_unchanged_prefix_skips_the_full_read(self) -> None:
        rows = codex("thread-a")
        self.write(rows)
        cap.capture(self.config, "codex", "thread-a", self.source)
        with self.source.open("a") as stream:
            stream.write(self._lines([{"type": "response_item", "timestamp": STAMP, "ordinal": 2,
                                       "payload": {"type": "message", "role": "assistant",
                                                   "content": [{"type": "output_text", "text": "Next"}]}}]))
        with patch.object(cap, "parse_transcript", side_effect=AssertionError("full read")):
            result = cap.capture(self.config, "codex", "thread-a", self.source)
        self.assertEqual((result["records"], result["total_records"], result["source_generation"]), (1, 2, 0))

    def test_rewritten_longer_source_is_a_new_generation(self) -> None:
        self.write(codex("thread-a", "Old request"))
        cap.capture(self.config, "codex", "thread-a", self.source)
        self.write(codex("thread-a", "A replaced and longer request", ordinal=5) + codex("thread-a", "More", 6)[1:])
        result = cap.capture(self.config, "codex", "thread-a", self.source)
        self.assertEqual(result["source_generation"], 1)
        self.assertIn("A replaced and longer request", self.output(result))

    @staticmethod
    def _filler(ordinal: int) -> dict:
        """About 100 KB, so a change between two fillers lies outside the first and last 64 KiB."""
        return {"type": "response_item", "timestamp": STAMP, "ordinal": ordinal,
                "payload": {"type": "message", "role": "assistant",
                            "content": [{"type": "output_text", "text": "filler " * 14000}]}}

    def test_same_length_rewrite_in_the_middle_is_read_in_full(self) -> None:
        def source(text: str) -> list[dict]:
            meta, request = codex("thread-a", text)
            return [meta, self._filler(10), request, self._filler(11)]
        self.write(source("Middle one"))
        cap.capture(self.config, "codex", "thread-a", self.source)
        self.write(source("Middle two") + codex("thread-a", "Appended", 3)[1:])
        with patch.object(cap, "HASH_BLOCK_BYTES", 4096), \
                patch.object(cap, "parse_transcript", wraps=cap.parse_transcript) as reads:
            result = cap.capture(self.config, "codex", "thread-a", self.source)
        self.assertEqual(1, reads.call_count)
        self.assertEqual(1, result["source_generation"])  # events keep their keys; the count shows it
        self.assertIn("Appended", self.output(result))

    def test_same_length_identity_rewrite_in_the_middle_is_refused(self) -> None:
        def source(middle: str) -> list[dict]:
            return [codex("thread-a")[0], self._filler(10), codex(middle)[0], self._filler(11)]
        self.write(source("thread-a"))
        first = cap.capture(self.config, "codex", "thread-a", self.source)
        before = Path(first["file"]).read_bytes()
        self.write(source("thread-b") + codex("thread-a", "Next", 2)[1:])
        with self.assertRaises(cap.CaptureError):
            cap.capture(self.config, "codex", "thread-a", self.source)
        self.assertEqual(before, Path(first["file"]).read_bytes())

    def test_unusable_capture_state_or_source_raises_capture_error(self) -> None:
        self.write(codex("thread-a"))
        first = cap.capture(self.config, "codex", "thread-a", self.source)
        state = Path(first["state"])
        saved = state.read_text()
        with self.subTest("state is not an object"):
            state.write_text("[]")
            with self.assertRaises(cap.CaptureError):
                cap.capture(self.config, "codex", "thread-a", self.source)
        with self.subTest("cursor is not a number"):
            data = json.loads(saved)
            data.update(offset="12", has_messages=None)
            state.write_text(json.dumps(data))
            with self.assertRaises(cap.CaptureError):
                cap.capture(self.config, "codex", "thread-a", self.source)
        with self.subTest("generation is not a number"):
            data = json.loads(saved)
            data["source_generation"] = None
            state.write_text(json.dumps(data))
            with self.assertRaises(cap.CaptureError):
                cap.capture(self.config, "codex", "thread-a", self.source)
        with self.subTest("source fails while reading past the cursor"):
            state.write_text(saved)
            with patch.object(cap.os, "fstat", side_effect=OSError("I/O error")), \
                    self.assertRaises(cap.CaptureError):
                cap.parse_transcript_since(self.source, "codex", "thread-a", json.loads(saved))

    def test_missing_digest_rows_force_a_full_repair(self) -> None:
        self.write(codex("thread-a"))
        first = cap.capture(self.config, "codex", "thread-a", self.source)
        Path(first["digest"]).unlink()
        with self.source.open("a") as stream:
            stream.write(self._lines(codex("thread-a", "Second", 2)[1:]))
        result = cap.capture(self.config, "codex", "thread-a", self.source)
        self.assertEqual(Path(result["digest"]).read_text().count("<!-- continuity-event:"), 2)

    def test_appended_foreign_session_metadata_is_refused(self) -> None:
        self.write(codex("thread-a"))
        first = cap.capture(self.config, "codex", "thread-a", self.source)
        before = Path(first["file"]).read_bytes()
        with self.source.open("a") as stream:
            stream.write(self._lines(codex("thread-b", "Other", 2)))
        with self.assertRaises(cap.CaptureError):
            cap.capture(self.config, "codex", "thread-a", self.source)
        self.assertEqual(before, Path(first["file"]).read_bytes())

    def test_same_capture_concurrency_is_idempotent(self) -> None:
        self.write(codex("thread-a"))
        context = multiprocessing.get_context("spawn")
        children = [context.Process(target=worker, args=(self.config, str(self.source))) for _ in range(3)]
        for child in children:
            child.start()
        for child in children:
            child.join(10)
            self.assertEqual(child.exitcode, 0)
        r = cap.capture(self.config, "codex", "thread-a", self.source)
        self.assertEqual(r["records"], 0)
        self.assertEqual(r["total_records"], 1)


if __name__ == "__main__":
    unittest.main()
