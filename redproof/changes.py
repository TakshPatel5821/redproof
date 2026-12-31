"""What changed, and the list of small edits ("probes") that each undo one piece of it."""
from __future__ import annotations

import ast
import itertools
import os
import re
import subprocess
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath

from redproof.scan import Edit, Piece, apply, scan, swap_tests, without_comments

TEST_DIRS = {"test", "tests", "__tests__", "spec", "specs", "testing", "e2e"}
TEST_NAMES = ["test_*", "*_test.*", "*.test.*", "*.spec.*", "*_spec.*", "*Test.*", "*Tests.*", "conftest.py",
              "tests.*", "test.*", "test-*", "*-test.*"]  # Django and Rust; Node's own test runner
DOCS = re.compile(r".*\.(md|rst|txt|png|jpe?g|gif|svg|ico|pdf)$|(.*/)?(LICENSE|\.gitignore|[^/]*lock[^/]*)$", re.I)
CODE = {".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".go", ".rs", ".java", ".kt", ".rb", ".php",
        ".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".swift", ".scala", ".vue", ".svelte", ".ex", ".exs"}
COMMENT = re.compile(r"\s*(#|//|/\*|\*(\s|/|$)|--\s|<!--)|\s*$")
# Outside Python there is no parser to ask, so imports and logging are spotted by shape.
DULL = re.compile(r"\s*(import\b|from\s|export\s.*\sfrom\s|(pub\s+)?(use|mod)\s|using\s|package\s|require\b"
                  r"|(const|let|var)\s.*=\s*require\(|(await\s+)?(console|log|logger|slog)\.(log|print|trace|debug|info|warn|warning|error|success)\w*\([^;]*\);?\s*$"
                  r"|(\w+::)?(e?println|trace|debug|info|warn|error)!\(.*\);?\s*$"
                  r"|[\s{}()\[\];,]*$)", re.I)
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.M)
QUIET_CALLS = {"print", "debug", "info", "warn", "warning", "error", "exception", "critical", "log"}
WORDS = re.compile(r"'[^'\n]*'|\"[^\"\n]*\"|`[^`]*`|\w+|[^\w\s]")
SIMPLE = (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Return, ast.Raise, ast.Expr, ast.Delete,
          ast.Assert, ast.Break, ast.Continue)
# Git sets these for its hooks. They name the user's repository, and win over the folder a command runs in.
POINTERS = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX", "GIT_OBJECT_DIRECTORY",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES"}


def detached_env() -> dict[str, str]:
    """The environment for anything that runs in a copy, so that git there cannot reach the user's repository."""
    return {name: value for name, value in os.environ.items() if name not in POINTERS}


def git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    done = subprocess.run(["git", "-c", "core.quotepath=off", *args], cwd=repo, capture_output=True, env=env)
    if done.returncode:
        raise RuntimeError(f"git {args[0]} failed: {done.stderr.decode(errors='replace').strip()}")
    return done.stdout.decode("utf-8", "surrogateescape")


def is_test(path: str) -> bool:
    p = PurePosixPath(path)
    return any(part.lower() in TEST_DIRS for part in p.parts[:-1]) or any(fnmatch(p.name, n) for n in TEST_NAMES)


def is_runnable_test(path: str) -> bool:
    """A test file that can be handed to a test runner by name, unlike a fixture or helper."""
    p = PurePosixPath(path)
    return p.suffix in CODE and p.name != "conftest.py" and any(fnmatch(p.name, n) for n in TEST_NAMES)


@dataclass(frozen=True)
class File:
    path: str
    old: str | None  # None: the file did not exist
    new: str | None  # None: the file was deleted
    test: bool

    @property
    def python(self) -> bool:
        return self.path.endswith(".py")


@dataclass(frozen=True)
class Probe:
    """One version of one file, with a single piece of the change taken back."""
    path: str
    line: int
    code: str                 # what the reader sees
    text: str | None          # the file ...
    undo: Edit = ()           # ... and how to take this piece out of it
    crash: Edit | None = None  # tried if that does not build: stop the program in the same place
    span: tuple[int, int] = (0, 0)
    block: bool = False       # a whole function or branch, so what is inside can be skipped if this goes unnoticed
    big: bool = False         # too much in one piece: a test that notices says little about the rest


@dataclass(frozen=True)
class Hunk:
    at: int            # the first added line, or the line before the gap
    start: int         # the same, as an index
    before: list[str]
    now: list[str]
    fresh: list[int]   # line numbers that are really new


def changed_files(repo: Path, base: str, head: str, ignore: tuple[str, ...] = ()) -> tuple[list[File], list[str]]:
    """Changed code, with everything under a test path (fixtures count as tests), and the names of other files."""
    fields = git(repo, "diff", "--name-status", "--no-renames", "-z", base, head).split("\0")[:-1]
    files, others = [], []
    for status, path in zip(fields[::2], fields[1::2]):
        test = is_test(path)
        if any(fnmatch(path, pattern) for pattern in ignore):
            continue
        if status not in "AMD" or not (test or PurePosixPath(path).suffix in CODE):
            if not DOCS.match(path):
                others.append(path)
            continue
        files.append(File(path, None if status == "A" else git(repo, "show", f"{base}:{path}"),
                          None if status == "D" else git(repo, "show", f"{head}:{path}"), test))
    return files, others


def has_inline_tests(path: str, text: str | None) -> bool:
    found = scan(path, text or "")
    return bool(found and found.tests)


def old_code(file: File) -> str | None:
    """The file before the change. Tests written inside it, as in Rust, stay as they are now."""
    if file.old is not None and file.new is not None and has_inline_tests(file.path, file.new):
        return swap_tests(file.old, file.new)
    return file.old


def old_tests(file: File) -> str | None:
    """The new code with the tests that used to be inside the file, or None if those did not change."""
    if file.old is None or file.new is None or not has_inline_tests(file.path, file.old):
        return None
    content = swap_tests(file.new, file.old)
    return content if content != file.new else None


def _lines(text: str) -> list[str]:
    """Split where git and Python count lines. str.splitlines also splits at page breaks, among others."""
    return re.findall(r"[^\n]*\n|[^\n]+", text)


def _quiet(path: str, text: str) -> set[int]:
    """Lines with only imports, types, comments, or a logging call that spans several lines."""
    if not (found := scan(path, text)):
        return set()
    logging = (range(p.line, p.line + text.count("\n", p.start, p.end) + 1) for p in found.pieces if _is_logging(p, text))
    return found.quiet.union(*logging)


def _is_logging(piece: Piece, text: str) -> bool:
    return not piece.header and not piece.label and bool(DULL.match(" ".join(text[piece.start:piece.end].split())))


def hunks(repo: Path, base: str, head: str, file: File) -> list[Hunk]:
    """The parts of a file that changed, without the ones no test should be expected to notice."""
    lines, old = _lines(file.new or ""), _lines(file.old or "")
    quiet_old, quiet = _quiet(file.path, file.old or ""), _quiet(file.path, file.new or "")
    found = []

    def dull(number: int, line: str, hushed: set[int]) -> bool:
        return bool(COMMENT.match(line)) or number in hushed or (not file.python and bool(DULL.match(line)))

    # The user's own settings, such as color.ui, must not change what git prints here.
    plain = ["--no-renames", "--no-ext-diff", "--no-textconv", "--no-color", "--inter-hunk-context=0"]
    for match in HUNK.finditer(git(repo, "diff", "-U0", *plain, base, head, "--", file.path)):
        old_at, old_n, at, n = (int(g) if g is not None else 1 for g in match.groups())
        before = old[old_at - 1:old_at - 1 + old_n] if old_n else []
        start = at - 1 if n else at  # with nothing added, git names the line before the gap
        now = lines[start:start + n]
        if all(dull(old_at + i, line, quiet_old) for i, line in enumerate(before)) and \
                all(dull(at + i, line, quiet) for i, line in enumerate(now)):
            continue
        if file.python:
            if same_program("".join(lines[:start] + before + lines[start + n:]), file.new or ""):
                continue
        elif _words(file.path, [b for i, b in enumerate(before) if not dull(old_at + i, b, quiet_old)]) == \
                _words(file.path, [n for i, n in enumerate(now) if not dull(at + i, n, quiet)]):
            continue  # only the layout changed
        # Lines that are in both versions, or only gained a comment, are not the news here.
        kept = {_bare(line, file.path) for line in before}
        fresh = [at + i for i, line in enumerate(now)
                 if not dull(at + i, line, quiet) and _bare(line, file.path) not in kept]
        found.append(Hunk(at, start, before, now, fresh))
    return found


def is_trivial(repo: Path, base: str, head: str, file: File) -> bool:
    """Whether nothing changed that a test could notice."""
    return file.new is not None and not hunks(repo, base, head, file)


def probes(repo: Path, base: str, head: str, file: File) -> list[Probe]:
    if file.new is None:
        return [Probe(file.path, 1, "(deleted file)", file.old)]
    lines = _lines(file.new)
    found: list[Probe] = []
    additions: list[tuple[Hunk, Probe]] = []
    added: set[int] = set()
    scanned = scan(file.path, file.new)
    starts = [0, *itertools.accumulate(map(len, lines))]
    for hunk in hunks(repo, base, head, file):
        added.update(hunk.fresh)
        undo = ((starts[hunk.start], starts[hunk.start + len(hunk.now)], "".join(hunk.before)),)
        if file.python and not _parses(apply(file.new, undo)) and _parses(file.new):
            continue  # not something that can be undone on its own; its statements are checked below
        if hunk.fresh:
            line, shown = hunk.fresh[0], lines[hunk.fresh[0] - 1].strip()
        elif any(not COMMENT.match(b) for b in hunk.before):
            line = max(hunk.at, 1)
            shown = "(removed) " + next(b for b in hunk.before if not COMMENT.match(b)).strip()
        else:
            continue
        crash = None
        if scanned:
            around = [p for p in scanned.pieces if p.header and p.crash and starts[p.header - 1] <= starts[line - 1] <= p.end]
            crash = min(around, key=lambda p: p.end - p.start).crash if around else None
        # Python and the scanned languages get finer checks below, which say more than removing
        # a whole new function and watching its import fail.
        probe = Probe(file.path, line, shown, file.new, undo, crash,
                      big=len(hunk.fresh) > 3 and not file.python and not (scanned and hunk.before))
        if hunk.before:
            found.append(probe)
        else:
            additions.append((hunk, probe))
    seen = {p.line for p in found}
    if file.python:
        finer = _statements(file, lines, starts, added, seen) + _conditions(file, added, seen)
    else:
        finer = [Probe(file.path, p.header if p.header in added else p.line,
                       p.label or lines[(p.header if p.header in added else p.line) - 1].strip(),
                       file.new, p.undone, p.crash, (p.start, p.end), block=bool(p.header))
                 for p in (scanned.pieces if scanned else [])
                 if p.line in added and p.line not in seen
                 and not _is_logging(p, file.new)]
    for hunk, probe in additions:
        if not any(hunk.at <= p.line < hunk.at + len(hunk.now) for p in finer):
            finer.append(probe)
    return sorted(found + finer, key=lambda p: (p.line, p.span))


def _parses(code: str) -> bool:
    try:
        ast.parse(code)
        return True
    except (SyntaxError, ValueError):
        return False


def _words(path: str, lines: list[str]) -> list[str]:
    return WORDS.findall(without_comments(path, "".join(lines)))


def _bare(line: str, path: str) -> str:
    try:
        return ast.dump(ast.parse(line.strip())) if path.endswith(".py") else without_comments(path, line).strip()
    except (SyntaxError, ValueError):
        return line.strip()


def same_program(a: str, b: str) -> bool:
    """True if two Python files differ only in ways no test should be expected to notice."""
    try:
        return _essence(a) == _essence(b)
    except (SyntaxError, ValueError):
        return False


def _essence(code: str) -> str:
    tree = ast.parse(code)
    for node in ast.walk(tree):
        for name in ("body", "orelse", "finalbody"):
            block = getattr(node, name, None)
            if isinstance(block, list):
                setattr(node, name, [s for s in block if not (
                    isinstance(s, (ast.Import, ast.ImportFrom)) or (isinstance(s, SIMPLE) and _is_noise(s)))])
    return ast.dump(tree)


def _statements(file: File, lines: list[str], starts: list[int], added: set[int], seen: set[int]) -> list[Probe]:
    """One probe per Python statement that starts on an added line, replacing it with `pass`."""
    try:
        tree = ast.parse(file.new or "")
    except (SyntaxError, ValueError):
        return []
    found = []
    # `return None` at the end of a function does nothing that leaving it out would not do.
    idle = {id(node.body[-1]) for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and isinstance(node.body[-1], ast.Return) and getattr(node.body[-1].value, "value", None) is None
            and isinstance(node.body[-1].value, (ast.Constant, type(None)))}
    for node in ast.walk(tree):
        if not isinstance(node, SIMPLE) or _is_noise(node) or id(node) in idle:
            continue
        first, last = node.lineno, node.end_lineno or node.lineno
        if first in seen or first not in added:
            continue
        indent = lines[first - 1][:len(lines[first - 1]) - len(lines[first - 1].lstrip())]
        tail = lines[last - 1].encode("utf-8", "surrogateescape")[node.end_col_offset:].strip()
        if len(indent.encode()) != node.col_offset or (tail and not tail.startswith(b"#")):
            continue  # shares its line with other code
        found.append(Probe(file.path, first, lines[first - 1].strip(), file.new, ((starts[first - 1], starts[last], f"{indent}pass\n"),)))
    return found


def _conditions(file: File, added: set[int], seen: set[int]) -> list[Probe]:
    """One probe per part of an added `if`, leaving that part out."""
    text = file.new or ""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return []
    raw, found = text.encode("utf-8", "surrogateescape"), []
    starts = [0] + [match.end() for match in re.finditer(rb"\n", raw)]
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        both = isinstance(node.test, ast.BoolOp)
        neutral = "False" if both and isinstance(node.test.op, ast.Or) else "True"
        for part in node.test.values if both else [node.test]:
            if part.lineno not in added or part.lineno in seen or isinstance(part, ast.Constant) or any(
                    isinstance(n, ast.NamedExpr) or getattr(n, "id", getattr(n, "attr", None)) in ("__name__", "TYPE_CHECKING")
                    for n in ast.walk(part)):
                continue
            start, end = starts[part.lineno - 1] + part.col_offset, starts[part.end_lineno - 1] + part.end_col_offset
            before, code = (piece.decode("utf-8", "surrogateescape") for piece in (raw[:start], raw[start:end]))
            if "\\\n" not in code:
                found.append(Probe(file.path, part.lineno, f"(condition) {' '.join(code.split())}", text,
                                   ((len(before), len(before) + len(code), neutral),)))
    return found


def _is_noise(node: ast.stmt) -> bool:
    """Docstrings, bare annotations and logging: nobody expects a test for these."""
    if isinstance(node, ast.AnnAssign):
        return node.value is None
    if not isinstance(node, ast.Expr):
        return False
    if isinstance(node.value, ast.Constant):
        return True
    call = node.value.func if isinstance(node.value, ast.Call) else None
    name = getattr(call, "attr", getattr(call, "id", None))
    if name == "error":  # argparse's parser.error() stops the program, so it counts only on a logger
        return isinstance(call, ast.Attribute) and re.search("log|console", ast.unparse(call.value), re.I) is not None
    return name in QUIET_CALLS
