"""Turn a report into something a reviewer can read in ten seconds."""
from __future__ import annotations

import json
from dataclasses import asdict

from redproof.runner import Report

MARKER = "<!-- redproof -->"  # lets the GitHub Action update its comment instead of adding another
TITLES = {
    "proven": ("🟢", "Proven"), "partly": ("🟡", "Partly proven"), "unproven": ("🔴", "Not proven"),
    "broken": ("⛔", "Tests fail"), "inconclusive": ("⚪", "Can't tell"), "nothing": ("⚪", "Nothing to prove"),
}


def rows(report: Report) -> list[tuple[str, str, str]]:
    """(mark, question, answer) for each check that ran."""
    out = []
    if run := report.new_tests_on_old_code:
        if run.passed:
            out.append(("❌", "Do the tests fail without this change?", "No. They pass on the old code too"))
        elif not run.loaded:
            out.append(("✅", "Do the tests fail without this change?",
                        "Yes, but only because the new code is missing. See the undo check"))
        else:
            out.append(("✅", "Do the tests fail without this change?", "Yes"))
    if run := report.old_tests_on_new_code:
        out.append(("✅", "Do the old versions of edited tests still pass?", "Yes") if run.passed else
                   ("⚠️", "Do the old versions of edited tests still pass?",
                    "No. Check that the test edits were meant to change behavior"))
    if total := len(report.noticed) + len(report.unnoticed):
        out.append(("❌" if report.unnoticed else "✅", "Undo each piece: does a test notice?",
                    f"{len(report.noticed)} of {total} noticed" + (f" ({report.skipped} more not checked)" if report.skipped else "")))
    return out


def markdown(report: Report) -> str:
    icon, title = TITLES[report.verdict]
    parts = [MARKER, f"### {icon} Redproof: {title}", report.why if report.verdict != "broken" else
             "The tests fail on this change as it stands."]
    if table := rows(report):
        parts.append("\n".join(["| | Check | Result |", "|---|---|---|"] + [f"| {a} | {b} | {c} |" for a, b, c in table]))
    if report.unnoticed:
        shown = "\n".join(f"- `{p.path}:{p.line}` {_code(p.code)}" for p in report.unnoticed[:20])
        more = f"\n- and {len(report.unnoticed) - 20} more" if len(report.unnoticed) > 20 else ""
        parts.append(f"**No test noticed when these were undone:**\n{shown}{more}")
    if report.verdict == "unproven":
        parts.append("Expected for a pure refactor. For a fix or a feature, it means the change is untested.")
    parts.append(f"<sub>{report.runs} test runs in {report.seconds:.0f}s, comparing `{report.base}` with "
                 f"`{report.head}`. No AI involved.</sub>")
    return "\n\n".join(parts) + "\n"


def _code(text: str) -> str:
    """Inline code that stays intact when the source itself contains backticks."""
    text = text if len(text) <= 100 else text[:97] + "..."
    longest = max((len(run) for run in "".join(c if c == "`" else " " for c in text).split()), default=0)
    fence = "`" * (longest + 1)
    return f"{fence} {text} {fence}" if longest else f"`{text}`"


def plain(report: Report) -> str:
    icon, title = TITLES[report.verdict]
    lines = ["", f"{icon} {title.upper()}", f"   {report.why}", ""]
    lines += [f"   {mark} {question}  {answer}" for mark, question, answer in rows(report)]
    if report.unnoticed:
        lines += ["", "   No test noticed when these were undone:"]
        lines += [f"     {p.path}:{p.line}  {p.code[:90]}" for p in report.unnoticed]
    return "\n".join(lines + ["", f"   {report.runs} test runs in {report.seconds:.0f}s", ""])


def as_json(report: Report) -> str:
    data = asdict(report)
    for probe in data["noticed"] + data["unnoticed"]:
        del probe["content"]
    return json.dumps(data, indent=2) + "\n"
