"""Is this change really tested? Redproof undoes it and runs your tests to find out."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from redproof.changes import git
from redproof.report import as_json, markdown, plain
from redproof.runner import check


def guess_command(repo: Path) -> str | None:
    package = repo / "package.json"
    if package.exists() and "test" in json.loads(package.read_text(encoding="utf-8")).get("scripts", {}):
        return "npm test"
    if (repo / "go.mod").exists():
        return "go test ./..."
    if (repo / "Cargo.toml").exists():
        return "cargo test"
    if any((repo / name).exists() for name in ("pytest.ini", "pyproject.toml", "setup.py", "tests", "conftest.py")) \
            or any(repo.glob("test_*.py")):
        return "python -m pytest -q"
    return None


def guess_base(repo: Path) -> str:
    for name in ("origin/HEAD", "origin/main", "origin/master", "main", "master"):
        try:
            git(repo, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}")
            return name
        except RuntimeError:
            continue
    raise RuntimeError("no main branch found; pass --base")


def main() -> int:
    parser = argparse.ArgumentParser(prog="redproof", description=__doc__)
    parser.add_argument("--base", help="what to compare with (default: the main branch)")
    parser.add_argument("--head", help="the change (default: your working tree, except untracked files)")
    parser.add_argument("--test", metavar="COMMAND", help="how to run the tests (default: guessed)")
    parser.add_argument("--setup", metavar="COMMAND", help="run once in each temporary copy, such as a build step")
    parser.add_argument("--max-probes", type=int, default=40, help="most pieces to undo (default: 40)")
    parser.add_argument("--jobs", type=int, default=max(1, min(4, (os.cpu_count() or 2) // 2)))
    parser.add_argument("--format", choices=["text", "markdown", "json"], default="text")
    parser.add_argument("--output", type=Path, help="also write the markdown report to this file")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless the change is fully proven")
    args = parser.parse_args()
    try:
        repo = Path(git(Path.cwd(), "rev-parse", "--show-toplevel").strip())
        command = args.test or guess_command(repo)
        if not command:
            raise RuntimeError("could not guess how to run the tests; pass --test")
        # `stash create` records uncommitted work as a commit without touching anything.
        head = args.head or git(repo, "stash", "create").strip() or "HEAD"
        report = check(repo, args.base or guess_base(repo), head, command, args.setup, args.max_probes, args.jobs)
    except RuntimeError as problem:
        print(f"redproof: {problem}", file=sys.stderr)
        return 2
    print({"text": plain, "markdown": markdown, "json": as_json}[args.format](report), end="")
    if args.output:
        args.output.write_text(markdown(report), encoding="utf-8")
    return int(args.strict and report.verdict not in ("proven", "nothing"))


if __name__ == "__main__":
    sys.exit(main())
