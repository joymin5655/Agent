#!/usr/bin/env python3
"""EXEMPT-aware secret pattern scanner for auto-ship.sh §secrets check.

Reads `gh pr diff <PR>` unified-diff output on stdin.
Exits 0 = clean. Exits 1 = secret pattern hit in a non-EXEMPT file.

EXEMPT paths (policy docs / pattern source / test fixtures — where the
keyword is being *cited*, not *leaked*):
  - rules/, policy/                    (policy docs that cite keywords)
  - core/infra/auto-ship.sh            (this caller)
  - core/infra/auto-ship-guard-scan.py (self)
  - core/git-hooks/scan-push-diff.py   (pattern source)
  - core/hooks/secret-content-scan.py  (pattern source)
  - core/git-hooks/tests/, core/hooks/tests/, core/infra/tests/
  - wiki/, docs/                       (project docs)
  - .env.example, gitleaks.toml
  - *.test.*, *.spec.*, *.fixture.*, __tests__/, /tests/, /test/

Override EXEMPT list via env var:
  AGENT_EXEMPT_PATTERNS="path1,path2,path3,..."  (comma-separated substring patterns)

Override secret regex via env var:
  AGENT_SECRETS_REGEX="<regex>"  (replaces the default below)

Default secret regex catches generic public-key-style tokens (KEY=,
SERVICE_ROLE_KEY, API_TOKEN, STRIPE_SECRET, sk-..., JWT eyJ...).
"""
import os
import re
import sys

DEFAULT_EXEMPT = [
    "rules/",
    "policy/",
    "core/infra/auto-ship.sh",
    "core/infra/auto-ship-guard-scan.py",
    "core/git-hooks/scan-push-diff.py",
    "core/hooks/secret-content-scan.py",
    "core/git-hooks/tests/",
    "core/hooks/tests/",
    "core/infra/tests/",
    "wiki/",
    "docs/",
    ".env.example",
    "gitleaks.toml",
    ".test.",
    ".spec.",
    ".fixture.",
    "/__tests__/",
    "/tests/",
    "/test/",
]

if os.environ.get("AGENT_EXEMPT_PATTERNS"):
    EXEMPT_PATTERNS = [
        p.strip() for p in os.environ["AGENT_EXEMPT_PATTERNS"].split(",") if p.strip()
    ]
else:
    EXEMPT_PATTERNS = DEFAULT_EXEMPT

DEFAULT_SECRETS_REGEX = (
    r"(SERVICE_ROLE_KEY|API_TOKEN|API_KEY|STRIPE_SECRET|"
    r"sk-[a-zA-Z0-9]{20,}|eyJ[a-zA-Z0-9]{30,})"
)
SECRETS_REGEX = os.environ.get("AGENT_SECRETS_REGEX", DEFAULT_SECRETS_REGEX)

SECRET_RE = re.compile(SECRETS_REGEX, re.IGNORECASE)

# git writes a path in C quotes when it holds a quote, a backslash, a control character or (by
# default) a byte outside ASCII: \" \\ \t ... and \ooo for one byte.
QUOTED_PATH_RE = re.compile(r'"((?:[^"\\]|\\[0-7]{3}|\\[abtnvfr"\\])*)"')
ESCAPE_RE = re.compile(rb"\\([0-7]{3}|.)")
ESCAPES = dict(zip(b'abtnvfr"\\', b'\a\b\t\n\v\f\r"\\'))


def unescape(match: re.Match[bytes]) -> bytes:
    code = match.group(1)
    return bytes([int(code, 8) & 0xFF if len(code) == 3 else ESCAPES[code[0]]])


def new_path(line: str) -> str:
    """The path on a `+++ ` header line without its b/ prefix; "" when it cannot be read."""
    name = line[4:].rstrip("\n").rstrip("\t")  # git adds a tab after a name with a space
    if name.startswith('"'):
        quoted = QUOTED_PATH_RE.fullmatch(name)
        if not quoted:
            return ""
        raw = ESCAPE_RE.sub(unescape, quoted.group(1).encode("utf-8", "replace"))
        name = raw.decode("utf-8", "replace")
    return name[2:] if name.startswith("b/") else ""


def is_exempt(path: str) -> bool:
    return any(pat in path for pat in EXEMPT_PATTERNS)


def main() -> int:
    current_path = ""
    skip_chunk = False
    in_header = False
    hits: list[tuple[str, str]] = []

    for line in sys.stdin:
        if line.startswith("diff "):
            # A new file. It is scanned unless its +++ line is read and names an exempt path, so
            # that no exemption carries over from the file before.
            current_path, skip_chunk, in_header = line.rstrip("\n"), False, True
            continue

        if in_header:
            if line.startswith("@@"):
                in_header = False
            elif line.startswith("+++ "):
                path = new_path(line)
                if path:
                    current_path, skip_chunk = path, is_exempt(path)
                continue

        if skip_chunk:
            continue

        # The +++ header was read above, so here "+++" is an added line whose text starts with "++".
        if line.startswith("+"):
            match = SECRET_RE.search(line)
            if match:
                snippet = line.rstrip("\n")
                if len(snippet) > 200:
                    snippet = snippet[:197] + "..."
                hits.append((current_path, snippet))

    if hits:
        sys.stderr.write(
            f"BLOCK: risk-area 'secrets' violated — {len(hits)} hit in non-EXEMPT file(s):\n"
        )
        for path, snippet in hits[:5]:
            # A path may hold a newline or a terminal escape sequence.
            shown = path if path.isprintable() else repr(path)
            sys.stderr.write(f"  {shown}: {snippet}\n")
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
