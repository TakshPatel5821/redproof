"""Run the tests against different versions of the code, in throwaway copies of the repository."""
from __future__ import annotations

import os
import queue
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

from redproof.changes import File, Probe, changed_files, git, is_runnable_test, probes, same_program

LINKED = ["node_modules", "vendor/bundle"]  # installed packages that git ignores


@dataclass(frozen=True)
class Run:
    passed: bool
    seconds: float
    output: str
    loaded: bool = True     # False: the tests could not even start (pytest only)
    timed_out: bool = False


@dataclass
class Report:
    base: str
    head: str
    command: str
    verdict: str = ""       # proven | partly | unproven | broken | inconclusive | nothing
    why: str = ""
    sources: list[str] = field(default_factory=list)
    tests: list[str] = field(default_factory=list)
    new_tests_on_old_code: Run | None = None
    old_tests_on_new_code: Run | None = None
    noticed: list[Probe] = field(default_factory=list)
    unnoticed: list[Probe] = field(default_factory=list)
    skipped: int = 0
    runs: int = 0
    seconds: float = 0.0


class Copies:
    """A pool of clones. The user's own checkout is never touched."""

    def __init__(self, repo: Path, head: str, command: str, setup: str | None, count: int):
        self.repo, self.head, self.command, self.setup = repo, head, command, setup
        self.first: str | None = None  # a quick command to try before the full one
        self.timeout: float = 1800
        self.runs = 0
        self.folder = Path(tempfile.mkdtemp(prefix="redproof-"))
        self.free: queue.Queue[Path] = queue.Queue()
        self.count = count

    def __enter__(self) -> "Copies":
        try:
            for i in range(self.count):
                self._clone(self.folder / str(i) / self.repo.name)
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_: object) -> None:
        shutil.rmtree(self.folder, ignore_errors=True)

    def _clone(self, copy: Path) -> None:
        copy.parent.mkdir()
        git(self.repo, "clone", "--quiet", "--shared", "--no-checkout", str(self.repo), str(copy))
        git(copy, "checkout", "--quiet", "--detach", self.head)
        for name in LINKED:
            if (self.repo / name).is_dir() and not (copy / name).exists():
                (copy / name).parent.mkdir(parents=True, exist_ok=True)
                (copy / name).symlink_to((self.repo / name).resolve(), target_is_directory=True)
        if self.setup:
            done = self._execute(copy, self.setup, 1800)
            if not done.passed:
                raise RuntimeError(f"setup command failed:\n{done.output}")
        self.free.put(copy)

    @contextmanager
    def _edited(self, edits: dict[str, str | None]) -> Iterator[Path]:
        copy = self.free.get()
        saved = {}
        try:
            for path in edits:
                target = copy / path
                saved[target] = target.read_bytes() if target.is_file() else None
            for path, content in edits.items():
                _write(copy / path, None if content is None else content.encode("utf-8", "surrogateescape"))
            yield copy
        finally:
            for target, content in saved.items():
                _write(target, content)
            self.free.put(copy)

    def test(self, edits: dict[str, str | None] | None = None, fail_fast: bool = True) -> Run:
        """Only the full command can say that nothing noticed. The quick one can say that something did."""
        with self._edited(edits or {}) as copy:
            if self.first and fail_fast:
                quick = self._run(copy, self.first, fail_fast)
                if not quick.passed:
                    return quick
            return self._run(copy, self.command, fail_fast)

    def _run(self, copy: Path, command: str, fail_fast: bool) -> Run:
        self.runs += 1
        return self._execute(copy, command + (" -x" if fail_fast and "pytest" in command else ""), self.timeout)

    def use_first(self, command: str, files: list[str]) -> None:
        """Adopt the quick command if it works on the unchanged code, without files that fail there.

        A changed test may need a service that is not available here, and the full command may skip it.
        """
        def works(names: list[str]) -> bool:
            return self._run(copy, command.replace("{tests}", " ".join(map(shlex.quote, names))), False).passed

        if "{tests}" in command and not files:
            return
        with self._edited({}) as copy:
            if not works(files):
                files = [f for f in files if works([f])] if "{tests}" in command and len(files) > 1 else []
                if not files:
                    return
        self.first = command.replace("{tests}", " ".join(map(shlex.quote, files)))

    def _execute(self, copy: Path, command: str, timeout: float) -> Run:
        env = dict(os.environ)
        # Import the copy, even if the project is installed in editable mode, and never reuse
        # bytecode: edits land within the same second, which Python's cache cannot tell apart.
        paths = [str(copy), str(copy / "src"), env.get("PYTHONPATH", "")]
        env.update(PYTHONPATH=os.pathsep.join(p for p in paths if p), PYTHONDONTWRITEBYTECODE="1", CI="1")
        start = time.monotonic()
        with tempfile.TemporaryFile() as log:
            process = subprocess.Popen(command, shell=True, cwd=copy, env=env, stdin=subprocess.DEVNULL,
                                       stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            try:
                code, timed_out = process.wait(timeout), False
            except subprocess.TimeoutExpired:
                code, timed_out = -1, True
            finally:
                try:  # also stops anything the tests left running
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                process.wait()
            log.seek(0, os.SEEK_END)
            log.seek(max(0, log.tell() - 4000))
            output = log.read().decode(errors="replace")
        return Run(code == 0, time.monotonic() - start, output, _loaded(command, code, output), timed_out)


def _loaded(command: str, code: int, output: str) -> bool:
    """Whether the tests got as far as running. Only pytest's exit codes tell the difference."""
    if "pytest" not in command or code not in (2, 3, 4, 5):
        return True
    return re.search(r"\b\d+ failed\b", output) is not None  # stopping early in parallel also exits with 2


def _write(target: Path, content: bytes | None) -> None:
    if content is None:
        target.unlink(missing_ok=True)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)


def _spread(items: list[Probe], limit: int) -> list[Probe]:
    """An even sample, so a cap does not mean only the first file gets checked."""
    return items if len(items) <= limit else [items[i * len(items) // limit] for i in range(limit)]


def check(repo: Path, base: str, head: str, command: str, setup: str | None = None,
          max_probes: int = 40, jobs: int = 2, ignore: tuple[str, ...] = (),
          first: str | None = None) -> Report:
    started = time.monotonic()
    base = git(repo, "merge-base", base, head).strip()
    head = git(repo, "rev-parse", "--verify", f"{head}^{{commit}}").strip()  # the copies do not have local branches
    report = Report(base[:9], head[:9], command)
    files = changed_files(repo, base, head, ignore)
    sources = [f for f in files if not f.test and not (
        f.path.endswith(".py") and f.old is not None and f.new is not None and same_program(f.old, f.new))]
    tests = [f for f in files if f.test]
    report.sources, report.tests = [f.path for f in sources], [f.path for f in tests]
    if not sources:
        report.verdict, report.why = "nothing", "No code changed, apart from tests, comments or formatting."
        return report

    with Copies(repo, head, command, setup, max(1, jobs)) as copies:
        try:
            _investigate(report, copies, repo, base, head, sources, tests, max_probes, jobs, first)
        finally:
            report.runs, report.seconds = copies.runs, time.monotonic() - started
    return report


def _flaky(report: Report) -> None:
    report.verdict = "inconclusive"
    report.why = ("The tests are not reliable: they passed once and failed once on the same code. "
                  "If they share a port, a file or a database, try --jobs 1.")


def _investigate(report: Report, copies: Copies, repo: Path, base: str, head: str,
                 sources: list[File], tests: list[File], max_probes: int, jobs: int, quick: str | None) -> None:
    pool = ThreadPoolExecutor(max(1, jobs))
    # Twice, because a flaky suite would make every later answer meaningless. The second run shares
    # the machine with the next checks, to expose tests that cannot run side by side.
    first = copies.test(fail_fast=False)
    copies.timeout = max(30.0, 10 * first.seconds)
    if not first.passed:
        if copies.test(fail_fast=False).passed:
            _flaky(report)
        else:
            report.verdict = "broken"
            report.why = "The tests fail on this change as it stands.\n\n" + first.output[-1500:]
        return
    if quick:
        copies.use_first(quick, [f.path for f in tests if f.new is not None and is_runnable_test(f.path)])
    second = pool.submit(copies.test, fail_fast=False)
    new_tests = pool.submit(copies.test, {f.path: f.old for f in sources})
    # Old versions of tests that were edited or removed. Fixtures move with them.
    earlier = {f.path: f.old for f in tests if f.old is not None}
    old_tests = pool.submit(copies.test, earlier) if earlier else None
    if not second.result().passed:
        _flaky(report)
        return
    report.new_tests_on_old_code = new_tests.result()
    report.old_tests_on_new_code = old_tests.result() if old_tests else None

    if report.new_tests_on_old_code.passed:
        # Is that because the tests are weak, or because they never use this code at all?
        wrecked = {f.path: "raise RuntimeError('redproof')\n" if f.path.endswith(".py") else "}{ redproof ]["
                   for f in sources if f.new is not None}
        if wrecked and copies.test(wrecked).passed:
            report.verdict = "unproven"
            report.why = ("The tests pass even with the changed files replaced by garbage, so they never load them. "
                          "Either nothing tests this code, or the test command runs an installed copy instead.")
            return

    found = [probe for f in sources for probe in probes(repo, base, head, f)]
    chosen = _spread(found, max_probes)
    report.skipped = len(found) - len(chosen)
    results = list(pool.map(lambda p: copies.test({p.path: p.content}), chosen))
    for probe, run in zip(chosen, results):
        (report.unnoticed if run.passed else report.noticed).append(probe)

    if report.new_tests_on_old_code.passed:
        report.verdict = "unproven"
        report.why = "Every test still passes with the old code put back, so no test depends on this change."
    elif report.unnoticed:
        report.verdict = "partly"
        report.why = "Tests depend on this change, but parts of it can be undone without any test noticing."
    else:
        report.verdict = "proven"
        report.why = "The tests fail without this change, and they notice every part that was checked."
