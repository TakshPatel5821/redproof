"""Measure Redproof on real bugs from QuixBugs (https://github.com/jkoppel/QuixBugs, MIT).

    git clone https://github.com/jkoppel/QuixBugs /tmp/quixbugs
    python -m bench.quixbugs /tmp/quixbugs

Each bug becomes three pull requests. Normal CI is green on all of them:
  honest  the fix, with tests that fail on the bug
  hollow  the same fix, with new tests that never touch the bug
  hidden  the bug is put back, and the tests that catch it are deleted
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from redproof.runner import check

CASE = """import json, sys, types
from {name} import {name}
case, expected = json.loads(sys.argv[1])
got = {name}(*case)
if isinstance(got, types.GeneratorType): got = list(got)
got = json.loads(json.dumps(got))
close = isinstance(got, float) and abs(got - expected) < 1e-3
sys.exit(0 if got == expected or close else 1)
"""
TESTS = """import json, types
import pytest
from {name} import {name}

@pytest.mark.parametrize("case, expected", json.loads({cases!r}))
def test_{name}(case, expected):
    got = {name}(*case)
    got = list(got) if isinstance(got, types.GeneratorType) else got
    got = json.loads(json.dumps(got))
    assert got == expected or (isinstance(got, float) and abs(got - expected) < 1e-3)
"""


def passing(folder: Path, name: str, code: str, cases: list) -> list[bool]:
    (folder / f"{name}.py").write_text(code)
    (folder / "one.py").write_text(CASE.format(name=name))
    results = []
    for case in cases:
        try:
            done = subprocess.run([sys.executable, "one.py", json.dumps(case)], cwd=folder, capture_output=True, timeout=5)
            results.append(done.returncode == 0)
        except subprocess.TimeoutExpired:
            results.append(False)
    return results


def pull_request(folder: Path, name: str, before: tuple, after: tuple):
    def git(*args: str) -> None:
        subprocess.run(["git", "-c", "user.name=b", "-c", "user.email=b@example.com", "-c", "commit.gpgsign=false", *args],
                       cwd=folder, check=True, capture_output=True)
    folder.mkdir()
    git("init", "-q")
    for code, cases in (before, after):
        (folder / f"{name}.py").write_text(code)
        (folder / f"test_{name}.py").write_text(TESTS.format(name=name, cases=json.dumps(cases)))
        git("add", "-A")
        git("commit", "-qm", "x")
    return check(folder, "HEAD~1", "HEAD", f'"{sys.executable}" -m pytest -q -p no:cacheprovider', jobs=1, max_probes=10)


def one(job: tuple[Path, str]) -> tuple[str, dict | str]:
    root, name = job
    source = root / "json_testcases" / f"{name}.json"
    cases = []
    for line in source.read_text().splitlines():
        if line.strip():
            case, expected = json.loads(line)
            cases.append([case if isinstance(case, list) else [case], expected])
    bug = (root / "python_programs" / f"{name}.py").read_text()
    fix = (root / "correct_python_programs" / f"{name}.py").read_text()
    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp)
        cases = [c for c, ok in zip(cases, passing(folder, name, fix, cases)) if ok][:12]
        fine = [c for c, ok in zip(cases, passing(folder, name, bug, cases)) if ok]
        if len(fine) < 2 or len(fine) == len(cases):
            return name, "its test cases do not allow all three pull requests"
        return name, {
            "honest": pull_request(folder / "a", name, (bug, fine), (fix, cases)),
            "hollow": pull_request(folder / "b", name, (bug, fine[:-1]), (fix, fine)),
            "hidden": pull_request(folder / "c", name, (fix, cases), (bug, fine)),
        }


def main() -> None:
    root = Path(sys.argv[1])
    names = sorted(p.stem for p in (root / "json_testcases").glob("*.json"))
    with ThreadPoolExecutor(max(1, min(6, (os.cpu_count() or 2) - 2))) as pool:
        results = list(pool.map(one, [(root, name) for name in names]))
    used = {name: r for name, r in results if isinstance(r, dict)}
    right = Counter()
    for name, reports in used.items():
        for kind, r in reports.items():
            old_ok = r.old_tests_on_new_code is None or r.old_tests_on_new_code.passed
            correct = {"honest": r.verdict in ("proven", "partly") and old_ok,
                       "hollow": r.verdict == "unproven",
                       "hidden": not old_ok}[kind]
            right[kind] += correct
            if not correct:
                print(f"wrong: {name} {kind}: {r.verdict}, old tests pass: {old_ok}")
    print(f"{len(used)} bugs, {3 * len(used)} pull requests, all green in normal CI")
    for kind, text in (("honest", "honest fix accepted"), ("hollow", "untested fix flagged"),
                       ("hidden", "hidden break flagged")):
        print(f"  {text:24}{right[kind]:>3} of {len(used)}")
    print("Left out:", ", ".join(name for name, r in results if isinstance(r, str)) or "none")


if __name__ == "__main__":
    main()
