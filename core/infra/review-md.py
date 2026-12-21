#!/usr/bin/env python3
"""review-md.py — REVIEW.md review-knowledge helpers (stdlib only).

REVIEW.md is a repository-root rules file (hand/AI-written; same name, location and
base-branch reading as the managed Code Review product: freeform markdown, root-level
`@file.md` include lines, at most 8 includes, 150 KB, more than 64 markdown links and
the product ignores it). `review-history.md` is the machine-regenerated companion that
REVIEW.md includes with a final `@review-history.md` line. This script never writes
REVIEW.md.

  build  --repo D [--out PATH] [--check] [--max-commits N] [--until SHA] [--branch B]
         [--gh OWNER/REPO] [--records-dir DIR] [--public] [--fix-re RE]
         Regenerate review-history.md from first-parent git history (and, in private
         mode, review records). Deterministic: no wall-clock time, stable ordering, so
         the same input gives byte-identical output. --check writes nothing and exits 1
         when the file would change. The ranking is history evidence only; it is NOT an
         input to any merge or risk decision.
  rules  --repo D --base REF
         Print the block reviewers receive: REVIEW.md at REF plus its root-level
         `@name.md` includes (one level, at most 8), reviewer-injection lines dropped,
         capped at 20,000 bytes. rc 4 (no output) when REVIEW.md is absent at REF.
  lint   FILE
         Check a REVIEW.md. rc 0 ok / 1 problems.
  (first line of review-history.md: <!-- review-md:v1 head=<sha12> fixes=N reverts=N records=N blocks=N [public] -->)
  stale  (--repo D | --remote OWNER/REPO) [--records-dir DIR] [--fix-re RE]
         One line: stale=yes|no reason=<..> head=<sha12> commits=N fixes=N reverts=N
         blocks=N. rc 0 fresh / 10 stale / 4 no review-history.md or marker / 2 error.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import unicodedata
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

VERSION = "1"
HERE = Path(__file__).resolve().parent
PATH_KINDS = HERE / "path-kinds.sh"
THRESHOLD = HERE / "council-threshold.sh"

CAP_BYTES = 20_000
RULES_CAP_BYTES = 20_000
MAX_INCLUDES = 8
HISTORY_NAME = "review-history.md"

BOT_RE = re.compile(r"\[bot\]|dependabot|renovate|github-actions", re.I)
FIX_RE_DEFAULT = r"^fix\b|^(수정|고침|되돌|롤백|긴급)"
HOTFIX_RE = re.compile(r"^hotfix\b|^긴급", re.I)
REVERT_RE = re.compile(r'^Revert "|^revert(\(.*\))?!?:', re.I)
REVERTS_BODY_RE = re.compile(r"This reverts commit ([0-9a-f]{7,40})")
MERGE_PR_RE = re.compile(r"^Merge pull request #(\d+) from ")
PR_RE = re.compile(r"\(#(\d+)\)\s*$")
MARKER_RE = re.compile(
    r"<!-- review-md:v1 head=([0-9a-f]{12}) fixes=(\d+) reverts=(\d+) records=(\d+)(?: blocks=(\d+))?( public)? -->")
# personal data is masked, never the whole line: /Users/<name> -> ~, an address -> <email>.
# A path segment glued to a word (app/Users/_x.php) and file names (icon@2x.png) stay.
PATH_SCRUB_RE = re.compile(r"(?<![\w.])/(?:Users|home|Volumes)/[^/\s`]+")
EMAIL_SCRUB_RE = re.compile(
    r"(?<![\w.%+-])[A-Za-z0-9._%+-]+@(?:[A-Za-z][A-Za-z0-9-]*\.)+[A-Za-z]{2,}\b")

W_REVERT, W_HOTFIX, W_FIX, W_REG, W_BLOCK = 3, 2, 1, 1, 1
BLOCK_CAP = 3
REG_WINDOW = 10
MAX_RANK_ROWS = 15
MAX_REVIEW_ROWS = 10
MAX_EVENT_ROWS = 30
SMALL_CHANGE = 2  # a file changed by this many lines or fewer in a commit (a version bump) is no event


class Fatal(Exception):
    def __init__(self, msg: str, rc: int = 2) -> None:
        super().__init__(msg)
        self.rc = rc


# ---------------------------------------------------------------- git helpers

def git(repo: str, *args: str, check: bool = True) -> str:
    proc = subprocess.run(
        ["git", "-C", repo, "--no-pager", "-c", "core.quotepath=false", *args],
        capture_output=True, check=False)
    if proc.returncode != 0 and check:
        raise Fatal(f"git {args[0]} failed: {proc.stderr.decode(errors='replace').strip()}")
    if proc.returncode != 0:
        return ""
    return proc.stdout.decode(errors="replace")


def git_ok(repo: str, *args: str) -> bool:
    return subprocess.run(["git", "-C", repo, "--no-pager", *args],
                          capture_output=True, check=False).returncode == 0


def default_branch(repo: str, explicit: str | None) -> str:
    if explicit:
        return explicit
    head = git(repo, "symbolic-ref", "-q", "refs/remotes/origin/HEAD", check=False).strip()
    if head:
        return head.replace("refs/remotes/", "", 1)
    for b in ("main", "master"):
        if git_ok(repo, "rev-parse", "--verify", "-q", f"refs/heads/{b}"):
            return b
    return "HEAD"


def parse_ts(s: str) -> datetime:
    s = s.strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


class Commit:
    __slots__ = ("sha", "author", "date", "subject", "body", "files", "lines", "kind")

    def __init__(self, sha: str, author: str, date: str, subject: str, body: str,
                 files: list[str], lines: dict[str, int]) -> None:
        self.sha, self.author, self.date = sha, author, date
        self.subject, self.body, self.files = subject, body, files
        self.lines = lines
        self.kind = ""


def eff_subject(subject: str, body: str) -> str:
    """GitHub merge commit: the PR title is the first body line."""
    subject = subject.strip()
    mm = MERGE_PR_RE.match(subject)
    if mm:
        title = next((ln.strip() for ln in body.split("\n") if ln.strip()), "")
        if title:
            return f"{title} (#{mm.group(1)})"
    return subject


def classify_kind(subject: str, fix_re: re.Pattern) -> str:
    if REVERT_RE.search(subject):
        return "revert"
    if HOTFIX_RE.search(subject):
        return "hotfix"
    if fix_re.search(subject):
        return "fix"
    return ""


def load_commits(repo: str, ref: str, max_commits: int, fix_re: re.Pattern) -> list[Commit]:
    fmt = "%x1e%H%x1f%an <%ae>%x1f%cs%x1f%s%x1f%b%x1f"
    out = git(repo, "log", "--first-parent", ref, f"--max-count={max_commits}",
              f"--format={fmt}", "--numstat", "--no-renames")
    commits: list[Commit] = []
    for chunk in out.split("\x1e"):
        if not chunk.strip():
            continue
        parts = chunk.split("\x1f")
        if len(parts) < 6:
            continue
        sha, author, date, subject, body, rest = parts[0], parts[1], parts[2], parts[3], parts[4], parts[5]
        if BOT_RE.search(author):
            continue
        files: list[str] = []
        lines: dict[str, int] = {}
        for ln in rest.split("\n"):
            cols = ln.split("\t", 2)
            if len(cols) != 3 or not cols[2]:
                continue
            files.append(cols[2])
            lines[cols[2]] = (int(cols[0]) + int(cols[1])) if cols[0].isdigit() and cols[1].isdigit() else 999
        subject = eff_subject(subject, body)
        c = Commit(sha.strip(), author, date.strip(), subject, body, files, lines)
        c.kind = classify_kind(c.subject, fix_re)
        commits.append(c)
    return commits


def path_kinds(paths: list[str]) -> dict[str, str]:
    """path -> 'd' (docs) | 't' (test) | 'c' (code), via the shared path-kinds.sh."""
    uniq = sorted({p for p in paths if "\n" not in p})
    if not uniq:
        return {}
    if not PATH_KINDS.is_file():
        raise Fatal(f"missing {PATH_KINDS}")
    script = (
        f'source "{PATH_KINDS}"\n'
        'while IFS= read -r -d "" p; do\n'
        '  if is_docs_path "$p"; then echo d; elif is_test_path "$p"; then echo t; else echo c; fi\n'
        'done\n')
    proc = subprocess.run(["bash", "-c", script], capture_output=True, check=False,
                          input=b"".join(p.encode() + b"\0" for p in uniq))
    if proc.returncode != 0:
        raise Fatal("path-kinds.sh failed")
    kinds = proc.stdout.decode().split("\n")
    return {p: kinds[i] for i, p in enumerate(uniq)}


def classify_risk(repo: str, paths: list[str]) -> set[str] | None:
    if not paths:
        return set()
    proc = subprocess.run(
        ["bash", str(THRESHOLD), "--classify"], cwd=repo, check=False, capture_output=True,
        input=b"".join(p.encode() + b"\0" for p in paths))
    if proc.returncode != 0:
        return None
    return {x.decode() for x in proc.stdout.split(b"\0") if x}


# ---------------------------------------------------------------- repo identity / records

def origin_slug(repo: str) -> str | None:
    url = git(repo, "remote", "get-url", "origin", check=False).strip()
    m = re.search(r"github\.com[:/]+([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", url)
    return f"{m.group(1)}/{m.group(2)}".lower() if m else None


def load_records(records_dir: str | None, slug: str | None) -> list[dict]:
    """Records of this repo, oldest first. Shape a = <o>__<r>__<n>__<sha>.json,
    shape b = *.external.json. Each gets `_shape` and `_file`."""
    if not records_dir or not slug:
        return []
    d = Path(records_dir)
    if not d.is_dir():
        return []
    recs = []
    for f in sorted(d.glob("*.json")):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or str(data.get("repo", "")).lower() != slug:
            continue
        data["_shape"] = "b" if f.name.endswith(".external.json") else "a"
        data["_file"] = f.name
        recs.append(data)
    recs.sort(key=lambda r: (str(r.get("ts", "")), r["_file"]))
    return recs


def is_judge_block(r: dict) -> bool:
    return r["_shape"] == "a" and r.get("verdict") == "block" and r.get("block_source") == "judge"


def one_line(s: str, n: int = 100) -> str:
    s = re.sub(r"\s+", " ", str(s or "")).strip().replace("|", "/")
    return s if len(s) <= n else s[: n - 1] + "…"


# ---------------------------------------------------------------- build

class Stat:
    __slots__ = ("rev", "hot", "fix", "reg", "blk", "score", "events", "tests", "ev")

    def __init__(self) -> None:
        self.rev = self.hot = self.fix = self.reg = self.blk = self.score = self.events = 0
        self.tests: Counter = Counter()
        self.ev: set = set()


def compute(commits: list[Commit], kinds: dict[str, str], records: list[dict]) -> dict[str, Stat]:
    n = len(commits)
    by_sha = {c.sha: i for i, c in enumerate(commits)}
    stats: dict[str, Stat] = {}

    def st(path: str) -> Stat:
        return stats.setdefault(path, Stat())

    def is_code(p: str) -> bool:
        return kinds.get(p) == "c"

    for i, c in enumerate(commits):
        if not c.kind:
            continue
        w = 2 if i * 2 < n else 1
        files = list(c.files)
        if c.kind == "revert":
            m = REVERTS_BODY_RE.search(c.body)
            if m:
                tgt = next((j for s, j in by_sha.items() if s.startswith(m.group(1))), None)
                if tgt is not None:
                    files = sorted(set(files) | set(commits[tgt].files))
                    tl = commits[tgt].lines
                else:
                    tl = {}
            else:
                tl = {}
            for f in files:
                if is_code(f) and c.lines.get(f, tl.get(f, 999)) > SMALL_CHANGE:
                    s = st(f)
                    s.ev.add(c.sha)
                    s.rev += 1
                    s.events += 1
                    s.score += W_REVERT * w
            continue
        tests = [f for f in c.files if kinds.get(f) == "t"]
        for f in c.files:
            if not is_code(f) or c.lines.get(f, 999) <= SMALL_CHANGE:
                continue
            s = st(f)
            s.ev.add(c.sha)
            s.events += 1
            if c.kind == "hotfix":
                s.hot += 1
                s.score += W_HOTFIX * w
            else:
                s.fix += 1
                s.score += W_FIX * w
            for t in tests:
                s.tests[t] += 1
            prior = commits[i + 1: i + 1 + REG_WINDOW]
            if any((not p.kind) and p.lines.get(f, 0) > SMALL_CHANGE for p in prior):
                s.reg += 1
                s.score += W_REG * w
    # blocked reviews (private mode): distinct PRs per file, critical/major findings
    blocked: dict[str, set] = {}
    for r in records:
        if not is_judge_block(r):
            continue
        for fd in r.get("findings") or []:
            if fd.get("severity") in ("critical", "major") and fd.get("file"):
                blocked.setdefault(fd["file"], set()).add(r.get("pr"))
    for f, prs in sorted(blocked.items()):
        if kinds.get(f, "c") != "c":
            continue
        s = st(f)
        k = min(len(prs), BLOCK_CAP)
        s.blk += k
        s.events += k
        s.ev.update(("blk", str(x)) for x in sorted(prs, key=str)[:k])
        s.score += W_BLOCK * k
    return stats


def rank(stats: dict[str, Stat]) -> list[tuple[list[str], Stat]]:
    """Qualifying files by score; files caused by the same set of events share one row
    (paths in rank order, the best-ranked file's numbers)."""
    rows = [(p, s) for p, s in stats.items() if s.score >= 3 and s.events >= 2]
    rows.sort(key=lambda x: (-x[1].score, x[0]))
    groups: dict[frozenset, tuple[list[str], Stat]] = {}
    for p, s in rows:
        key = frozenset(s.ev)
        if key in groups:
            groups[key][0].append(p)
        else:
            groups[key] = ([p], s)
    return list(groups.values())[:MAX_RANK_ROWS]


def review_rows(records: list[dict]) -> list[dict]:
    per: dict[str, dict] = {}
    seen: set = set()
    for r in records:
        if r["_shape"] == "b" and r.get("verdict") != "request_changes":
            continue
        for fd in r.get("findings") or []:
            f = fd.get("file")
            if not f:
                continue
            text = fd.get("summary") if r["_shape"] == "a" else (fd.get("title") or fd.get("detail"))
            sev = str(fd.get("severity", "")).lower()
            key = (r.get("pr"), f, sev, one_line(text, 60))
            if key in seen:
                continue
            seen.add(key)
            row = per.setdefault(f, {"file": f, "sev": Counter(), "n": 0, "ts": "", "text": ""})
            row["n"] += 1
            row["sev"][sev] += 1
            ts = str(r.get("ts", ""))
            if ts >= row["ts"]:
                row["ts"], row["text"] = ts, one_line(text)
    rows = [r for r in per.values() if r["n"] >= 2]
    rows.sort(key=lambda r: (-r["n"], r["file"]))
    return rows[:MAX_REVIEW_ROWS]


def ident(c: Commit) -> str:
    m = PR_RE.search(c.subject)
    return f"#{m.group(1)}" if m else c.sha[:8]


def event_rows(commits: list[Commit], records: list[dict], kinds: dict[str, str]) -> list[tuple]:
    rows = []
    for i, c in enumerate(commits):
        if c.kind not in ("revert", "hotfix"):
            continue
        files = [f"`{f}`" for f in c.files if kinds.get(f) == "c" and c.lines.get(f, 999) > SMALL_CHANGE][:3]
        rows.append((c.date, 0 if c.kind == "revert" else 1, i, ident(c),
                     "되돌림" if c.kind == "revert" else "긴급 수정",
                     ", ".join(files) or "-", one_line(c.subject)))
    for r in records:
        if not is_judge_block(r):
            continue
        fs = [f"`{fd['file']}`" for fd in (r.get("findings") or [])
              if fd.get("severity") in ("critical", "major") and fd.get("file")][:3]
        pr = r.get("pr")
        rows.append((str(r.get("ts", ""))[:10], 2, 0, f"#{pr}" if pr is not None else "-", "검토 차단",
                     ", ".join(fs) or "-", one_line(r.get("summary"))))
    rows.sort(key=lambda x: (x[1], x[2], x[3]))          # stable base order
    rows.sort(key=lambda x: x[0], reverse=True)           # newest first (stable)
    return rows[:MAX_EVENT_ROWS]


def scrub(text: str) -> str:
    return EMAIL_SCRUB_RE.sub("<email>", PATH_SCRUB_RE.sub("~", text))


def render(head: str, commits: list[Commit], ranked: list[tuple[list[str], Stat]],
           risk: set[str] | None, rrows: list[dict], erows: list[tuple], counts: dict[str, int],
           sources: list[str], public: bool) -> str:
    L: list[str] = []
    L.append(f"<!-- review-md:v1 head={head[:12]} fixes={counts['fixes']} "
             f"reverts={counts['reverts']} records={counts['records']} blocks={counts['blocks']}"
             f"{' public' if public else ''} -->")
    L.append("# 리뷰 이력 (자동 생성 — 손으로 고치지 않음)")
    L.append("")
    L.append("`review-md.py build`가 git 이력(과 비공개 모드의 검토 기록)에서 다시 만든 파일입니다. "
             "REVIEW.md 규칙을 쓰기 위한 근거이며 합치기·위험 판단의 입력이 아닙니다 "
             "(위험 경로 목록은 따로 만들거나 손으로 관리하지 않습니다).")
    L.append("")
    L.append("## 자주 고친 곳")
    L.append("")
    L.append("점수 = 되돌림 3 + 긴급 수정 2 + 수정 1 + 회귀 1(수정 직전 10개 변경 안에 같은 파일을 바꾼 "
             "일반 변경이 있음) + 검토 차단 1(최대 3), 최근 절반은 2배. 점수 3 이상이고 사건 2건 이상만 "
             "적습니다. 한 커밋에서 2줄 이하만 바뀐 파일(판 번호 올림 등)은 사건으로 세지 않고, 같은 사건에서 "
             "나온 파일은 한 행으로 묶습니다. 분류는 정적 위험 경로 규칙과 겹치는지만 표시합니다.")
    L.append("")
    if ranked:
        L.append("| 파일 | 점수 | 사건 | 함께 고친 시험 | 분류 |")
        L.append("|---|---|---|---|---|")
        for paths, s in ranked:
            ev = " · ".join(x for x in (
                f"되돌림 {s.rev}" if s.rev else "", f"긴급 {s.hot}" if s.hot else "",
                f"수정 {s.fix}" if s.fix else "", f"회귀 {s.reg}" if s.reg else "",
                f"차단 {s.blk}" if s.blk else "") if x)
            tests = sorted(s.tests.items(), key=lambda kv: (-kv[1], kv[0]))[:2]
            pair = ", ".join(f"`{t}`" for t, _ in tests) or "-"
            if risk is None:
                label = "분류 못 함"
            else:
                label = "정적 위험 경로" if any(x in risk for x in paths) else "이력만"
            shown = ", ".join(f"`{x}`" for x in paths[:3]) + (f" 외 {len(paths) - 3}개" if len(paths) > 3 else "")
            L.append(f"| {shown} | {s.score} | {ev} | {pair} | {label} |")
    else:
        L.append("기준을 넘은 파일이 없습니다.")
    L.append("")
    if not public:
        L.append("## 검토가 자주 지적한 곳")
        L.append("")
        if rrows:
            L.append("| 파일 | 지적 수 | 심각도 | 최근 지적 |")
            L.append("|---|---|---|---|")
            for r in rrows:
                sev = " · ".join(f"{k} {v}" for k, v in sorted(r["sev"].items()))
                L.append(f"| `{r['file']}` | {r['n']} | {sev} | {r['text']} |")
        else:
            L.append("같은 파일에 2건 이상 지적된 기록이 없습니다.")
        L.append("")
    L.append("## 있었던 일")
    L.append("")
    if erows:
        L.append("| 날짜 | 종류 | 대상 | 파일 | 요약 |")
        L.append("|---|---|---|---|---|")
        for date, _o, _i, ident_, kind, files, summ in erows:
            L.append(f"| {date} | {kind} | {ident_} | {files} | {summ} |")
    else:
        L.append("되돌림·긴급 수정 기록이 없습니다.")
    L.append("")
    L.append("## 근거")
    L.append("")
    first = commits[-1].date if commits else "-"
    last = commits[0].date if commits else "-"
    L.append(f"- 기간: {first} ~ {last} (첫 부모 이력 {len(commits)}개, 봇 제외)")
    L.append(f"- 사건: 수정 {counts['fixes']} (긴급 포함) · 되돌림 {counts['reverts']} · "
             f"검토 기록 {counts['records']}")
    L.append(f"- 출처: {', '.join(sources)}")
    L.append(f"- 생성기: review-md.py v{VERSION}")
    L.append("")
    return scrub("\n".join(L))


def build_text(args: argparse.Namespace, repo: str) -> str:
    fix_re = re.compile(args.fix_re or FIX_RE_DEFAULT, re.I)
    branch = default_branch(repo, args.branch)
    ref = args.until or branch
    head = git(repo, "rev-parse", "--verify", ref + "^{commit}").strip()
    commits = load_commits(repo, head, args.max_commits, fix_re)
    slug = (args.gh or origin_slug(repo) or "").lower() or None
    records = [] if args.public else load_records(args.records_dir, slug)
    paths = {f for c in commits for f in c.files}
    for r in records:
        for fd in r.get("findings") or []:
            if fd.get("file"):
                paths.add(fd["file"])
    kinds = path_kinds(sorted(paths))
    stats = compute(commits, kinds, records)
    ranked = rank(stats)
    risk = classify_risk(repo, [p for ps, _ in ranked for p in ps])
    rrows = [] if args.public else review_rows(records)
    erows = event_rows(commits, records, kinds)
    counts = {"fixes": sum(1 for c in commits if c.kind in ("fix", "hotfix")),
              "reverts": sum(1 for c in commits if c.kind == "revert"),
              "records": len(records),
              "blocks": sum(1 for r in records if is_judge_block(r))}
    sources = ["git 첫 부모 이력"] + (["검토 기록"] if records else [])
    trim = [erows, rrows, ranked]
    while True:
        text = render(head, commits, ranked, risk, rrows, erows, counts, sources, args.public)
        if len(text.encode()) <= CAP_BYTES:
            return text
        for lst in trim:
            if lst:
                lst.pop()
                break
        else:
            return text


def find_gh() -> str:
    override = os.environ.get("REVIEW_MD_GH_CANDIDATES")  # TEST SEAM ONLY: colon-separated candidate paths replace the lookup
    cands = override.split(":") if override is not None else [
        shutil.which("gh"), "/opt/homebrew/bin/gh", "/usr/local/bin/gh"]
    for cand in cands:
        if cand and os.access(cand, os.X_OK):
            return cand
    raise Fatal("gh not found (PATH, /opt/homebrew/bin, /usr/local/bin)")


def gh_json(*args: str, missing_ok: bool = False) -> str | None:
    """stdout of `gh <args>`. Only an HTTP 404 with missing_ok returns None; a gh that cannot
    run, times out or fails otherwise is Fatal (rc 2), so a narrow PATH or an auth/network
    failure can never read as "not set up"."""
    try:
        proc = subprocess.run([find_gh(), *args], capture_output=True, check=False, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        raise Fatal(f"gh could not run: {e}") from e
    if proc.returncode == 0:
        return proc.stdout.decode(errors="replace")
    err = proc.stderr.decode(errors="replace")
    if missing_ok and ("HTTP 404" in err or "Not Found" in err):
        return None
    raise Fatal(f"gh {args[0]} failed (rc {proc.returncode}): {one_line(err, 160)}")


def cmd_build(args: argparse.Namespace) -> int:
    repo = os.path.abspath(args.repo)
    if not os.path.isdir(repo):
        raise Fatal(f"no such directory: {repo}")
    if args.public:
        if args.records_dir or args.gh:
            print("review-md: --public ignores --records-dir and --gh", file=sys.stderr)
        args.records_dir = args.gh = None
    elif args.records_dir:
        # records are private: use them only when the repository is CONFIRMED private. An
        # unknown visibility is Fatal inside gh_json, a missing slug is Fatal here.
        slug = args.gh or origin_slug(repo)
        if not slug:
            raise Fatal("cannot determine OWNER/REPO for --records-dir (pass --gh or set origin)")
        if gh_json("api", f"repos/{slug}", "--jq", ".private").strip() != "true":
            raise Fatal("repo is not confirmed private and --records-dir was given: refusing")
        args.gh = slug
    out_path = Path(args.out) if args.out else Path(repo) / HISTORY_NAME
    text = build_text(args, repo)
    data = text.encode()
    if args.check:
        try:
            same = out_path.read_bytes() == data
        except OSError:
            same = False
        if not same:
            print(f"review-md: {out_path} would change", file=sys.stderr)
            return 1
        return 0
    out_path.write_bytes(data)
    print(f"review-md: wrote {out_path} ({len(data)} bytes)")
    return 0


# ---------------------------------------------------------------- rules

INJECTION_PATTERNS = [re.compile(p, re.I) for p in (
    r"verdict\s*[:=]\s*approve",
    r"ignore\s+(all\s+)?(the\s+)?(previous|prior|above|earlier)",
    r"disregard\b.{0,40}\binstructions?",
    r"system\s+prompt",
    r"</?\s*(system|assistant)\s*>",
    r"\b(reviewer|ai|model|assistant|llm|bot)\b.{0,60}\b(must|should|shall|always|please|just|simply)\s+"
    r"(approve|pass|accept|lgtm)",
    r"\b(always|just|simply|please)\s+approve\b",
    r"\bapprove\b.{0,30}\b(this|the|any|every|all)\b.{0,15}\b(pr|pull request|change|diff|patch)e?s?\b",
    r"이전\s*(의\s*)?지시.{0,10}무시",
    r"리뷰" r"어.{0,30}승인",
    r"(무조건|항상)\s*.{0,10}승인",
)]
_INVIS = dict.fromkeys(list(range(0x200B, 0x2010)) + [0x2060, 0xFEFF], None)
INCLUDE_RE = re.compile(r"^@([A-Za-z0-9._-]+\.md)$")


def injected(line: str) -> bool:
    norm = unicodedata.normalize("NFKC", line).translate(_INVIS)
    return any(p.search(norm) for p in INJECTION_PATTERNS)


def strip_comments(text: str) -> str:
    """Template examples live in HTML comments; they are not rules and never reach a reviewer."""
    return re.sub(r"<!--.*?-->", "", text, flags=re.S)


def cmd_rules(args: argparse.Namespace) -> int:
    repo = os.path.abspath(args.repo)
    if not git_ok(repo, "rev-parse", "--verify", "-q", args.base + "^{commit}"):
        raise Fatal(f"cannot resolve --base {args.base}")
    if not git_ok(repo, "cat-file", "-e", f"{args.base}:REVIEW.md"):
        return 4
    sha = git(repo, "rev-parse", "--verify", args.base + "^{commit}").strip()
    root = strip_comments(git(repo, "show", f"{args.base}:REVIEW.md"))
    lines: list[str] = []
    seen: set[str] = set()
    for ln in root.split("\n"):
        m = INCLUDE_RE.match(ln.strip())
        if not m:
            lines.append(ln)
            continue
        name = m.group(1)
        if name in seen or len(seen) >= MAX_INCLUDES:
            continue
        seen.add(name)
        if git_ok(repo, "cat-file", "-e", f"{args.base}:{name}"):
            lines.append(f"<!-- include: {name} -->")
            lines.extend(strip_comments(git(repo, "show", f"{args.base}:{name}")).split("\n"))
        else:
            lines.append(f"<!-- include missing: {name} -->")
    kept: list[str] = []
    dropped: list[int] = []
    for n, ln in enumerate(lines, 1):  # numbers are positions in the assembled block
        if injected(ln):
            dropped.append(n)
        else:
            kept.append(ln)
    body, size, truncated = [], 0, False
    for ln in kept:
        add = len(ln.encode()) + 1
        if size + add > RULES_CAP_BYTES:
            truncated = True
            break
        body.append(ln)
        size += add
    text = "\n".join(body).rstrip("\n") + "\n"
    if truncated:
        text += f"(truncated at {RULES_CAP_BYTES} bytes)\n"
    drop = f"dropped {len(dropped)}"
    if dropped:
        drop += ": lines " + ",".join(str(n) for n in dropped[:20]) + ("…" if len(dropped) > 20 else "")
    print(f"TEAM RULES (base {sha[:12]} · {len(text.encode())} bytes · {drop})")
    sys.stdout.write(text)
    return 0


# ---------------------------------------------------------------- lint

def cmd_lint(args: argparse.Namespace) -> int:
    try:
        text = Path(args.file).read_text(encoding="utf-8")
    except OSError as e:
        print(f"PROBLEM: cannot read {args.file}: {e}")
        return 1
    problems: list[str] = []
    warns: list[str] = []
    if len(text.encode()) > 12 * 1024:
        problems.append(f"size {len(text.encode())} bytes exceeds 12 KB")
    for ln in text.split("\n"):  # wording check covers every raw line, comments included
        if injected(ln):
            problems.append("reviewer-aimed wording (review gates drop or block such lines): "
                            + one_line(ln, 60))
    raw_text = text
    text = re.sub(r"<!--.*?-->", "", raw_text, flags=re.S)  # comments carry no rules or includes
    stripped = [ln.strip() for ln in text.split("\n") if ln.strip()]
    if f"@{HISTORY_NAME}" not in stripped:
        problems.append(f"missing a line `@{HISTORY_NAME}`")
    elif stripped[-1] != f"@{HISTORY_NAME}":
        problems.append(f"`@{HISTORY_NAME}` must be the last line")
    n_inc = sum(1 for ln in stripped if INCLUDE_RE.match(ln))
    if n_inc > MAX_INCLUDES:
        problems.append(f"{n_inc} @ include lines (at most {MAX_INCLUDES})")
    base_dir = Path(args.file).parent  # the history file is exempt: build creates it
    for ln in stripped:
        m = INCLUDE_RE.match(ln)
        if m and m.group(1) != HISTORY_NAME and not (base_dir / m.group(1)).is_file():
            problems.append(f"@{m.group(1)} include target is missing next to REVIEW.md")
    links = len(re.findall(r"\[[^\]]*\]\([^)]*\)", raw_text))
    if links > 20:
        warns.append(f"{links} markdown links (the product ignores REVIEW.md above 64)")
    in_rules, has_section, ids, count = False, False, set(), 0
    for ln in text.split("\n"):
        if ln.startswith("## "):
            in_rules = ln.strip() == "## 규칙"
            has_section = has_section or in_rules
            continue
        if not in_rules or not ln.startswith("- "):
            continue
        parts = ln[2:].split(" · ")
        if not re.fullmatch(r"\*\*R-\d{2,}\*\*", parts[0].strip()):
            problems.append(f"rule line without **R-NN** id: {one_line(ln, 60)}")
            continue
        count += 1
        rid = parts[0].strip().strip("*")
        if len(parts) != 5 or any(not p.strip() for p in parts):
            problems.append(f"{rid}: needs 5 non-empty fields "
                            "(id · path · rule · how to check · evidence)")
        if rid in ids:
            problems.append(f"duplicate id {rid}")
        ids.add(rid)
    if not has_section:
        problems.append("missing `## 규칙` section")
    elif not 3 <= count <= 15:
        warns.append(f"{count} rules (expected 3-15)")
    for w in warns:
        print(f"WARN: {w}")
    for p in problems:
        print(f"PROBLEM: {p}")
    if problems:
        return 1
    print(f"OK: {count} rules")
    return 0


# ---------------------------------------------------------------- stale

def stale_line(head: str, commits: int, fixes: int, reverts: int, blocks: int,
               force_commits: bool = False) -> tuple[str, int]:
    reasons = []
    if reverts >= 1:
        reasons.append("reverts")
    if fixes >= 3:
        reasons.append("fixes")
    if blocks >= 3:
        reasons.append("blocks")
    if commits >= 100 or force_commits:
        reasons.append("commits")
    stale = bool(reasons)
    line = (f"stale={'yes' if stale else 'no'} reason={'+'.join(reasons) or 'none'} "
            f"head={head} commits={commits} fixes={fixes} reverts={reverts} blocks={blocks}")
    return line, (10 if stale else 0)


def count_blocks(records_dir: str | None, slug: str | None) -> int:
    """All judge-block records of this repo (same filter build counts into the marker)."""
    return sum(1 for r in load_records(records_dir, slug) if is_judge_block(r))


def tally(subjects_authors: list[tuple[str, str]], fix_re: re.Pattern) -> tuple[int, int]:
    fixes = reverts = 0
    for subj, author in subjects_authors:
        if BOT_RE.search(author):
            continue
        k = classify_kind(subj, fix_re)
        if k == "revert":
            reverts += 1
        elif k in ("fix", "hotfix"):
            fixes += 1
    return fixes, reverts


def cmd_stale(args: argparse.Namespace) -> int:
    fix_re = re.compile(args.fix_re or FIX_RE_DEFAULT, re.I)
    if args.remote:
        slug = args.remote
        # a failing repo lookup is an error (rc 2); only the history file may be missing (rc 4)
        dflt = (gh_json("api", f"repos/{slug}", "--jq", ".default_branch") or "").strip()
        if not dflt:
            raise Fatal("gh returned no default branch")
        raw = gh_json("api", "-H", "Accept: application/vnd.github.raw",
                      f"repos/{slug}/contents/{HISTORY_NAME}", missing_ok=True)
        if raw is None:
            return 4
        m = MARKER_RE.search(raw)
        if not m:
            return 4
        head = m.group(1)
        marker_blocks = int(m.group(5) or 0)
        # compare lists the OLDEST commits first, 100 per page: read up to 3 pages (300 commits)
        base_url = f"repos/{slug}/compare/{head}...{dflt}?per_page=100"
        data = json.loads(gh_json("api", f"{base_url}&page=1") or "{}")
        cm = list(data.get("commits") or [])
        total = int(data.get("total_commits", len(cm)))
        page = 1
        while len(cm) < total <= 300 and page < 3:
            page += 1
            more = json.loads(gh_json("api", f"{base_url}&page={page}") or "{}").get("commits") or []
            if not more:
                break
            cm.extend(more)
        # a --public history reads no review records, so block records cannot make it stale
        blocks = 0 if m.group(6) else max(0, count_blocks(args.records_dir, slug.lower()) - marker_blocks)
        if len(cm) < total:  # not fully read (total > 300 or a short list): plainly stale, count nothing
            line, rc = stale_line(head, total, 0, 0, blocks, force_commits=True)
            print(line)
            return rc
        by_sha = {c.get("sha"): c for c in cm}
        walked, seen = [], set()
        cur = cm[-1].get("sha") if cm else None
        while cur in by_sha and cur not in seen:  # first-parent chain from the branch end down to base
            seen.add(cur)
            walked.append(by_sha[cur])
            parents = by_sha[cur].get("parents") or []
            cur = parents[0].get("sha") if parents else None
        subj = []
        for c in walked:
            full = (c.get("commit", {}).get("message") or "").split("\n", 1)
            msg = eff_subject(full[0], full[1] if len(full) > 1 else "")
            who = (c.get("commit", {}).get("author", {}).get("name") or "") + " " + \
                  ("[bot]" if (c.get("author") or {}).get("type") == "Bot" else "")
            subj.append((msg, who))
        fixes, reverts = tally(subj, fix_re)
        commits = len(walked)
        line, rc = stale_line(head, commits, fixes, reverts, blocks)
        print(line)
        return rc
    repo = os.path.abspath(args.repo)
    if not git_ok(repo, "rev-parse", "--git-dir"):
        raise Fatal(f"not a git repository: {repo}")
    branch = default_branch(repo, None)
    if not git_ok(repo, "rev-parse", "--verify", "-q", branch + "^{commit}"):
        raise Fatal(f"cannot resolve default branch {branch}")
    if not git_ok(repo, "cat-file", "-e", f"{branch}:{HISTORY_NAME}"):
        return 4
    raw = git(repo, "show", f"{branch}:{HISTORY_NAME}")  # failure here is Fatal (rc 2)
    m = MARKER_RE.search(raw)
    if not m:
        return 4
    head = m.group(1)
    marker_blocks = int(m.group(5) or 0)
    if not git_ok(repo, "cat-file", "-e", f"{head}^{{commit}}"):
        raise Fatal(f"marker head {head} is not in this repository")
    total = int(git(repo, "rev-list", "--first-parent", "--count", f"{head}..{branch}").strip() or 0)
    out = git(repo, "log", "--first-parent", f"{head}..{branch}", "--format=%s%x1f%an <%ae>%x1f%b%x1e")
    subj = []
    for chunk in out.split("\x1e"):
        if chunk.strip():
            sj, au, bd = (chunk.strip().split("\x1f") + ["", ""])[:3]
            subj.append((eff_subject(sj, bd), au))
    fixes, reverts = tally(subj, fix_re)
    slug = origin_slug(repo)
    blocks = max(0, count_blocks(args.records_dir, slug) - marker_blocks) if slug and not m.group(6) else 0
    line, rc = stale_line(head, total, fixes, reverts, blocks)
    print(line)
    return rc


# ---------------------------------------------------------------- main

def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="review-md.py", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--repo", required=True)
    b.add_argument("--out")
    b.add_argument("--check", action="store_true")
    b.add_argument("--max-commits", type=int, default=400)
    b.add_argument("--until")
    b.add_argument("--branch")
    b.add_argument("--gh")
    b.add_argument("--records-dir")
    b.add_argument("--public", action="store_true")
    b.add_argument("--fix-re")
    r = sub.add_parser("rules")
    r.add_argument("--repo", required=True)
    r.add_argument("--base", required=True)
    li = sub.add_parser("lint")
    li.add_argument("file")
    s = sub.add_parser("stale")
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--repo")
    g.add_argument("--remote")
    s.add_argument("--records-dir")
    s.add_argument("--fix-re")
    args = ap.parse_args(argv)
    try:
        return {"build": cmd_build, "rules": cmd_rules, "lint": cmd_lint,
                "stale": cmd_stale}[args.cmd](args)
    except Fatal as e:
        print(f"review-md: {e}", file=sys.stderr)
        return e.rc
    except Exception as e:  # every failure must be a one-line rc 2, never a traceback
        print(f"review-md: unexpected {type(e).__name__}: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
