"""Is this change really tested? Redproof undoes it and runs your tests to find out."""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from pathlib import Path

from redproof.audit import audit, audit_json, summary
from redproof.changes import CODE, git
from redproof.report import as_json, markdown, plain
from redproof.runner import check


def guess_command(repo: Path) -> str | None:
    try:
        script = json.loads((repo / "package.json").read_text(encoding="utf-8"))["scripts"]["test"]
    except (OSError, ValueError, LookupError, TypeError):
        script = ""  # no such file, not valid, or no test script: look for other kinds of project
    if script and "no test specified" not in script:  # what `npm init` fills in, which always fails
        return "npm test"
    if (repo / "go.mod").exists():
        return "go test ./..."
    if (repo / "Cargo.toml").exists():
        return "cargo test"
    if any((repo / name).exists() for name in ("pytest.ini", "pyproject.toml", "setup.py", "tests", "conftest.py")) \
            or any(repo.glob("test_*.py")):
        return f"{'python' if shutil.which('python') else 'python3'} -m pytest -q"  # macOS has only python3
    return None


def guess_base(repo: Path) -> str:
    for name in ("origin/HEAD", "origin/main", "origin/master", "main", "master"):
        try:
            git(repo, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}")
            return name
        except RuntimeError:
            continue
    raise RuntimeError("no main branch found; pass --base")


def _where(test: str | None) -> tuple[Path, str, str]:
    """(repository, folder inside it to run the tests from, test command)"""
    here = Path.cwd()
    repo = Path(git(here, "rev-parse", "--show-toplevel").strip())
    folder = git(here, "rev-parse", "--show-prefix").strip().rstrip("/")
    if command := test or guess_command(here):
        return repo, folder, command
    if command := guess_command(repo):
        return repo, "", command
    raise RuntimeError("could not guess how to run the tests; pass --test")


def _unknown_code(repo: Path) -> list[str]:
    names = git(repo, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
    return [name for name in names if Path(name).suffix in CODE]


def _count(text: str) -> int:
    if not text.isdecimal() or int(text) < 1:
        raise argparse.ArgumentTypeError("must be a whole number, at least 1")
    return int(text)


def _pattern(text: str) -> str:
    try:
        re.compile(text)
    except re.error as problem:
        raise argparse.ArgumentTypeError(f"not a valid regular expression: {problem}") from None
    return text


def _new_file(text: str) -> Path:
    """Checked at the start, because finding out after an hour of test runs would lose the result."""
    if not Path(text).parent.is_dir():
        raise argparse.ArgumentTypeError(f"there is no folder {Path(text).parent}")
    return Path(text)


def main() -> int:
    try:
        return audit_main(sys.argv[2:]) if sys.argv[1:2] == ["audit"] else check_main()
    except KeyboardInterrupt:
        print("redproof: stopped", file=sys.stderr)
        return 130


def check_main() -> int:
    parser = argparse.ArgumentParser(prog="redproof", description=__doc__,
                                     epilog="To check a repository's recent history: redproof audit --help")
    parser.add_argument("--base", help="what to compare with (default: the main branch)")
    parser.add_argument("--head", help="the change (default: your working tree, except untracked files)")
    _shared(parser, max_probes=40)
    parser.add_argument("--format", choices=["text", "markdown", "json"], default="text")
    parser.add_argument("--output", type=_new_file, metavar="FILE", help="also write the markdown report to this file")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless the change is fully proven")
    args = parser.parse_args()
    try:
        repo, folder, command = _where(args.test)
        # `stash create` records uncommitted work as a commit without touching anything.
        head = args.head or git(repo, "stash", "create").strip() or "HEAD"
        report = check(repo, args.base or guess_base(repo), head, command, args.setup, args.max_probes, args.jobs,
                       tuple(args.ignore), args.first, folder)
        if not args.head and (unknown := _unknown_code(repo)):
            report.notes.append(f"Left out, because git does not know these files yet: {', '.join(unknown[:5])}"
                                f"{' ...' if len(unknown) > 5 else ''}. Run `git add` on them first.")
    except RuntimeError as problem:
        print(f"redproof: {problem}", file=sys.stderr)
        return 2
    print({"text": plain, "markdown": markdown, "json": as_json}[args.format](report), end="")
    if report.verdict == "broken" and args.format != "text":
        # For the job log, where GitHub hides secrets. It does not do that in comments, so the comment leaves this out.
        print(report.why, file=sys.stderr)
    if args.output:
        args.output.write_text(markdown(report), encoding="utf-8")
    return int(args.strict and report.verdict not in ("proven", "nothing"))


def _shared(parser: argparse.ArgumentParser, max_probes: int) -> None:
    parser.add_argument("--test", metavar="COMMAND", help="how to run the tests (default: guessed)")
    parser.add_argument("--first", metavar="COMMAND",
                        help="a quicker command to try before the full one; {tests} becomes the changed test files, "
                             "as in 'pytest -q {tests}'")
    parser.add_argument("--setup", metavar="COMMAND", help="run once in each temporary copy, such as a build step")
    parser.add_argument("--max-probes", type=_count, default=max_probes, help=f"most pieces to undo (default: {max_probes})")
    jobs = max(1, min(4, (os.cpu_count() or 2) // 2))
    parser.add_argument("--jobs", type=_count, default=jobs, help=f"test runs to do side by side (default: {jobs})")
    parser.add_argument("--ignore", metavar="PATTERN", action="append", default=[],
                        help="skip files that match, such as 'src/generated/*' (repeatable)")


def audit_main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="redproof audit", description="Check a repository's recent changes, one by one.")
    parser.add_argument("--head", default="HEAD", help="newest change to look at (default: HEAD)")
    parser.add_argument("--last", type=_count, default=20, help="how many changes to check (default: 20)")
    parser.add_argument("--match", type=_pattern, metavar="REGEX", help="only changes whose title matches, such as '^fix'")
    parser.add_argument("--json", type=_new_file, metavar="FILE", help="also save every result to this file")
    _shared(parser, max_probes=15)
    args = parser.parse_args(arguments)
    try:
        repo, folder, command = _where(args.test)
        changes = audit(repo, args.head, command, args.last, args.match, setup=args.setup,
                        max_probes=args.max_probes, jobs=args.jobs, ignore=tuple(args.ignore), first=args.first,
                        folder=folder)
    except RuntimeError as problem:
        print(f"redproof: {problem}", file=sys.stderr)
        return 2
    print(summary(changes), end="")
    if args.json:
        args.json.write_text(audit_json(changes), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
