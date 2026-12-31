"""Check the recent history of a repository, one change at a time."""
from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from redproof.changes import git
from redproof.report import TITLES, as_json
from redproof.runner import Report, check


@dataclass(frozen=True)
class Change:
    commit: str
    date: str
    title: str
    report: Report


def recent(repo: Path, head: str, last: int, match: str | None) -> list[tuple[str, str, str]]:
    """(commit, date, title), newest first. A merge counts as one change, like a squashed pull request."""
    log = git(repo, "log", "--first-parent", "--no-show-signature", "--no-color", "--format=%H%x09%as%x09%s", head)
    rows = [tuple(line.split("\t", 2)) for line in log.splitlines()]
    rows = [row for row in rows if not match or re.search(match, row[2], re.I)]
    return rows[:last]  # type: ignore[return-value]


def audit(repo: Path, head: str, command: str, last: int = 20, match: str | None = None, **options) -> list[Change]:
    changes = []
    rows = recent(repo, head, last, match)
    for number, (commit, date, title) in enumerate(rows, start=1):
        try:
            report = check(repo, f"{commit}^1", commit, command, **options)
        except RuntimeError as problem:  # the first commit has no parent; an old setup step may fail
            report = Report("", commit[:9], command, "inconclusive", str(problem)[:300])
        changes.append(Change(commit, date, title, report))
        print(f"[{number}/{len(rows)}] {TITLES[report.verdict][0]} {title[:90]}", file=sys.stderr, flush=True)
    return changes


def summary(changes: list[Change]) -> str:
    judged = [c for c in changes if c.report.verdict in ("proven", "partly", "unproven")]
    count = {v: sum(c.report.verdict == v for c in judged) for v in ("proven", "partly", "unproven")}
    lines = [f"# {len(judged)} changes checked", "",
             f"- 🟢 {count['proven']} proven: tests noticed every piece that was undone",
             f"- 🟡 {count['partly']} partly proven: some pieces can be undone without any test noticing",
             f"- 🔴 {count['unproven']} not proven: the whole change can be undone without any test noticing"]
    if left := len(changes) - len(judged):
        lines.append(f"- ⚪ {left} not judged: no code changed, or the tests do not pass at that point")
    for change in judged:
        if change.report.verdict == "proven":
            continue
        lines += ["", f"## {TITLES[change.report.verdict][0]} {change.title}", "",
                  f"`{change.commit[:9]}`, {change.date}. {change.report.why}", ""]
        lines += [f"- `{p.path}:{p.line}` {p.code[:100]}" for p in change.report.unnoticed]
    return "\n".join(lines) + "\n"


def audit_json(changes: list[Change]) -> str:
    return json.dumps([{"commit": c.commit, "date": c.date, "title": c.title, "report": json.loads(as_json(c.report))}
                       for c in changes], indent=2) + "\n"
