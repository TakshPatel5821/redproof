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
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

from redproof.changes import (File, Probe, changed_files, detached_env, git, has_inline_tests, is_runnable_test, is_trivial,
                              old_code, old_tests, probes)
from redproof.scan import Edit, apply

LINKED = ["node_modules", "vendor/bundle"]  # installed packages that git ignores
# What compilers and bundlers print when the code does not build, so that no test ran.
NOT_BUILT = re.compile(r"\[(build|setup) failed\]|could not compile|error TS\d|SyntaxError|Syntax Error|Transform failed"
                       r"|PARSE_ERROR|TransformError|COMPILATION ERROR|Compilation failed|Parse error|linker command failed"
                       r"|^\S+:\d+(:\d+)?: (fatal )?error:", re.M)
JUNK = re.compile(r"(.*/)?(\.DS_Store|\.coverage.*|[^/]*\.(pyc|log|tsbuildinfo|swp))$")


@dataclass(frozen=True)
class Run:
    passed: bool
    seconds: float
    output: str
    loaded: bool = True     # False: the tests could not even start, or the code did not build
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
    unclear: list[Probe] = field(default_factory=list)  # too big to say, or cannot be undone on its own
    skipped: int = 0
    flaky: int = 0          # runs that failed, then passed on the same code
    others: list[str] = field(default_factory=list)     # changed files that are not code
    notes: list[str] = field(default_factory=list)
    runs: int = 0
    seconds: float = 0.0


class Copies:
    """A pool of clones. The user's own checkout is never touched."""

    def __init__(self, repo: Path, head: str, command: str, setup: str | None, count: int, folder: str = ""):
        self.repo, self.head, self.command, self.setup = repo, head, command, setup
        self.inside = folder  # where in the repository to run the tests
        self.first: str | None = None  # a quick command to try before the full one
        self.timeout: float = 1800
        self.runs = self.flaky = 0
        self.folder = Path(tempfile.mkdtemp(prefix="redproof-"))
        self.free: queue.Queue[Path] = queue.Queue()
        self.count = count
        self.pool = ThreadPoolExecutor(count)
        self.lock = threading.Lock()  # for everything below, and the counts above
        self.running: set[subprocess.Popen] = set()
        self.closed = False

    def __enter__(self) -> "Copies":
        try:
            for i in range(self.count):
                self._clone(self.folder / str(i) / self.repo.name)
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_: object) -> None:
        """Stop what is still running first, or it would go on in, and write to, folders that are gone."""
        with self.lock:
            self.closed = True
            for process in self.running:
                _kill(process)
        self.pool.shutdown(cancel_futures=True)
        shutil.rmtree(self.folder, ignore_errors=True)

    def _clone(self, copy: Path) -> None:
        copy.parent.mkdir()
        git(self.repo, "clone", "--quiet", "--shared", "--no-checkout", str(self.repo), str(copy), env=detached_env())
        git(copy, "checkout", "--quiet", "--detach", self.head, env=detached_env())
        if not (copy / self.inside).is_dir():
            raise RuntimeError(f"there is no folder {self.inside} in this version")
        for name in dict.fromkeys(LINKED + [os.path.normpath(os.path.join(self.inside, name)) for name in LINKED]):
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
                saved[target] = (target.read_bytes(), target.stat().st_mode) if target.is_file() else (None, None)
            for path, content in edits.items():
                _write(copy / path, None if content is None else content.encode("utf-8", "surrogateescape"))
            yield copy
        finally:
            for target, (content, mode) in saved.items():
                _write(target, content)
                if mode is not None:  # a script that was gone for a while has to be executable again
                    target.chmod(mode)
            self.free.put(copy)

    def baseline(self, fail_fast: bool = False) -> Run:
        """The full command on the change as it is."""
        with self._edited({}) as copy:
            return self._run(copy, self.command, fail_fast)

    def test(self, edits: dict[str, str | None]) -> Run:
        """Only the full command can say that nothing noticed. The quick one can say that something did.

        A failure counts only if it happens twice. One that goes away was chance, not a test noticing.
        """
        with self._edited(edits) as copy:
            for command in filter(None, (self.first, self.command)):
                run = self._run(copy, command, True)
                if not run.passed and run.loaded and not run.timed_out:
                    run = self._run(copy, command, True)
                    with self.lock:
                        self.flaky += run.passed
                if not run.passed:
                    return run
            return run

    def _run(self, copy: Path, command: str, fail_fast: bool) -> Run:
        with self.lock:
            self.runs += 1
        return self._execute(copy, command, self.timeout, fail_fast)

    def use_first(self, command: str, files: list[str]) -> None:
        """Adopt the quick command if it works on the unchanged code, without files that fail there.

        A changed test may need a service that is not available here, and the full command may skip it.
        """
        def works(names: list[str]) -> bool:
            return self._run(copy, command.replace("{tests}", " ".join(map(shlex.quote, names))), True).passed

        if "{tests}" in command and not files:
            return
        with self._edited({}) as copy:
            if not works(files):
                files = [f for f in files if works([f])] if "{tests}" in command and len(files) > 1 else []
                if not files:
                    return
        self.first = command.replace("{tests}", " ".join(map(shlex.quote, files)))

    def _execute(self, copy: Path, command: str, timeout: float, fail_fast: bool = False) -> Run:
        env = detached_env()
        # Import the copy, even if the project is installed in editable mode, and never reuse
        # bytecode: edits land within the same second, which Python's cache cannot tell apart.
        inside = copy / self.inside
        paths = [str(inside), str(inside / "src"), str(copy), str(copy / "src"), env.get("PYTHONPATH", "")]
        env.update(PYTHONPATH=os.pathsep.join(p for p in paths if p), PYTHONDONTWRITEBYTECODE="1", CI="1",
                   REDPROOF_REPO=str(self.repo))
        if fail_fast:
            # Through the environment, so that it reaches pytest wherever it is in the command, as in
            # `pytest && npm test` or `make test`, and never another program that would choke on it.
            env["PYTEST_ADDOPTS"] = f"{env.get('PYTEST_ADDOPTS', '')} -x".strip()
        start = time.monotonic()
        with tempfile.TemporaryFile() as log:
            with self.lock:
                if self.closed:
                    raise RuntimeError("stopped")
                process = subprocess.Popen(command, shell=True, cwd=inside, env=env, stdin=subprocess.DEVNULL,
                                           stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
                self.running.add(process)
            try:
                code, timed_out = process.wait(timeout), False
            except subprocess.TimeoutExpired:
                code, timed_out = -1, True
            finally:
                _kill(process)  # also stops anything the tests left running
                process.wait()
                with self.lock:
                    self.running.discard(process)
            log.seek(0, os.SEEK_END)
            log.seek(max(0, log.tell() - 1_000_000))
            output = log.read().decode(errors="replace")
        return Run(code == 0, time.monotonic() - start, output[-4000:], _loaded(command, code, output), timed_out)


def _kill(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _loaded(command: str, code: int, output: str) -> bool:
    """Whether the tests got as far as running. Pytest's exit code tells; others print why the build failed."""
    if "pytest" not in command:
        return code == 0 or not NOT_BUILT.search(output)
    if code not in (2, 3, 4, 5):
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
    limit = max(limit, 0)
    return items if len(items) <= limit else [items[i * len(items) // limit] for i in range(limit)]


def _common_base(repo: Path, base: str, head: str) -> str:
    """The commit the change started from."""
    try:
        for name in (base, head):
            problem = f"there is no commit called {name}"
            git(repo, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}")
        problem = f"{base} and {head} have no history in common"
        return git(repo, "merge-base", base, head).strip()
    except RuntimeError:
        if git(repo, "rev-parse", "--is-shallow-repository").strip() == "true":
            problem = ("this clone does not have the old code. Set `fetch-depth: 0` on actions/checkout, "
                       "or run `git fetch --unshallow`")
        raise RuntimeError(problem) from None


def _left_behind(repo: Path) -> list[str]:
    """Files that git ignores, such as .env. The copies do not have them, which can make tests fail."""
    names = git(repo, "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z").split("\0")
    return [name for name in names if name and not name.endswith("/") and not JUNK.match(name)]


def check(repo: Path, base: str, head: str, command: str, setup: str | None = None,
          max_probes: int = 40, jobs: int = 2, ignore: tuple[str, ...] = (),
          first: str | None = None, folder: str = "") -> Report:
    started = time.monotonic()
    base = _common_base(repo, base, head)
    head = git(repo, "rev-parse", "--verify", f"{head}^{{commit}}").strip()  # the copies do not have local branches
    report = Report(base[:9], head[:9], command)
    files, report.others = changed_files(repo, base, head, ignore)
    sources = [f for f in files if not f.test and not is_trivial(repo, base, head, f)]
    tests = [f for f in files if f.test]
    report.sources, report.tests = [f.path for f in sources], [f.path for f in tests]
    if not sources:
        report.verdict = "nothing"
        report.why = ("No code changed, apart from tests, comments, imports, logging or layout." if files or not report.others
                      else "Redproof checks code, and none of the changed files are code.")
        return report

    with Copies(repo, head, command, setup, max(1, jobs), folder) as copies:
        try:
            _investigate(report, copies, repo, base, head, sources, tests, max_probes, first)
        finally:
            report.runs, report.flaky, report.seconds = copies.runs, copies.flaky, time.monotonic() - started
    return report


def _unreliable(report: Report) -> None:
    report.verdict = "inconclusive"
    report.why = ("The tests are not reliable: they passed once and failed once on the same code. "
                  "If they share a port, a file or a database, try --jobs 1.")


def _undo(copies: Copies, probe: Probe) -> str:
    """Take one piece back: noticed, unnoticed or unclear."""
    def without(edit: Edit) -> Run:
        return copies.test({probe.path: None if probe.text is None else apply(probe.text, edit)})

    run = without(probe.undo)
    if not run.loaded and not probe.path.endswith(".py"):  # it did not build, which says nothing about the tests
        if probe.crash is None:
            return "unclear"
        run = without(probe.crash)
        if not run.loaded:
            return "unclear"
    if run.passed:
        return "unnoticed"
    return "unclear" if probe.big else "noticed"


def _undo_all(report: Report, copies: Copies, found: list[Probe], max_probes: int) -> None:
    """Whole functions and branches first. If nobody notices that one is gone, its inside needs no checking."""
    answers: list[tuple[Probe, str]] = []
    blocks, details = [p for p in found if p.block], [p for p in found if not p.block]
    left = max_probes
    for group, limit in ((blocks, max_probes * 2 // 3 if details else max_probes), (details, max_probes)):
        dead = [p for p, answer in answers if answer == "unnoticed" and p.block]
        group = [p for p in group if not _inside(p, dead)]
        chosen = _spread(group, min(left, limit))
        left -= len(chosen)
        report.skipped += len(group) - len(chosen)
        answers += zip(chosen, copies.pool.map(lambda p: _undo(copies, p), chosen))
    if copies.flaky:  # chance is at work here, so a failure has to be repeated more often to count
        again = [i for i, (_, answer) in enumerate(answers) if answer == "noticed"]
        for _ in range(2):
            results = list(copies.pool.map(lambda i: _undo(copies, answers[i][0]), again))
            for i, answer in zip(again, results):
                answers[i] = answers[i][0], answer
            again = [i for i, answer in zip(again, results) if answer == "noticed"]
    dead = [p for p, answer in answers if answer == "unnoticed" and p.block]
    for probe, answer in sorted(answers, key=lambda a: (a[0].path, a[0].line)):
        if not _inside(probe, dead):
            getattr(report, answer).append(probe)


def _inside(probe: Probe, blocks: list[Probe]) -> bool:
    return any(b is not probe and b.path == probe.path and b.span[0] <= probe.span[0] and probe.span[1] <= b.span[1]
               and probe.span[1] for b in blocks)


def _investigate(report: Report, copies: Copies, repo: Path, base: str, head: str,
                 sources: list[File], tests: list[File], max_probes: int, quick: str | None) -> None:
    # Twice, because tests that fail at random make every answer harder. The second run shares
    # the machine with the next checks, to expose tests that cannot run side by side. It also
    # runs exactly like them: if stopping early alone made it fail, everything would look noticed.
    first = copies.baseline()
    copies.timeout = max(30.0, 10 * first.seconds)
    if not first.passed:
        if copies.baseline().passed:
            _unreliable(report)
        else:
            report.verdict = "broken"
            report.why = "The tests fail in a clean copy of this change.\n\n" + first.output[-1500:]
            if ignored := _left_behind(repo):
                report.notes.append(f"The copy has no files that git ignores, such as {', '.join(ignored[:5])}. If the tests "
                                    f"need one, add it with --setup 'cp \"$REDPROOF_REPO/{ignored[0]}\" .'")
        return
    if quick:
        copies.use_first(quick, [os.path.relpath(f.path, copies.inside or ".") for f in tests
                                 if f.new is not None and is_runnable_test(f.path)])
    second = copies.pool.submit(copies.baseline, True)
    new_tests = copies.pool.submit(copies.test, {f.path: old_code(f) for f in sources})
    # Old versions of tests that were edited or removed. Fixtures move with them.
    earlier = {f.path: f.old for f in tests if f.old is not None}
    earlier.update({f.path: content for f in sources if (content := old_tests(f)) is not None})
    before = copies.pool.submit(copies.test, earlier) if earlier else None
    if not second.result().passed:
        _unreliable(report)
        return
    report.new_tests_on_old_code = new_tests.result()
    report.old_tests_on_new_code = before.result() if before else None
    if report.new_tests_on_old_code.passed and any(f.old is None and has_inline_tests(f.path, f.new) for f in sources):
        # Tests inside a new file went away with it. They could not have run without its code.
        report.new_tests_on_old_code = Run(False, 0.0, "", loaded=False)

    if report.new_tests_on_old_code.passed:
        # Is that because the tests are weak, or because they never use this code at all?
        wrecked = {f.path: "raise RuntimeError('redproof')\n" if f.python else "}{ redproof ]["
                   for f in sources if f.new is not None}
        if wrecked and copies.test(wrecked).passed:
            report.verdict = "unproven"
            report.why = ("The tests pass even with the changed files replaced by garbage, so they never load them. "
                          "Either nothing tests this code, or the test command runs an installed copy instead.")
            return

    _undo_all(report, copies, [probe for f in sources for probe in probes(repo, base, head, f)], max_probes)
    unsure = [p for p in report.unclear if p.big]
    if report.new_tests_on_old_code.passed:
        report.verdict = "unproven"
        report.why = "Every test still passes with the old code put back, so no test depends on this change."
    elif report.unnoticed and not report.noticed and not unsure:
        report.verdict = "unproven"
        report.why = "The tests need this change to be there, but every piece of it can be undone without any test noticing."
    elif report.unnoticed:
        report.verdict = "partly"
        report.why = "Tests depend on this change, but parts of it can be undone without any test noticing."
    elif unsure or not report.noticed:
        report.verdict = "partly"
        report.why = "The tests fail without this change, but Redproof could not check it piece by piece."
    else:
        report.verdict = "proven"
        report.why = "The tests fail without this change, and they notice every part that was checked."
        if report.skipped:
            report.why += f" Parts not checked: {report.skipped}. Raise --max-probes to include them."
