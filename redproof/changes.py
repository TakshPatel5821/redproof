"""What changed, and the list of small edits ("probes") that each undo one piece of it."""
from __future__ import annotations

import ast
import re
import subprocess
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath

TEST_DIRS = {"test", "tests", "__tests__", "spec", "specs", "testing", "e2e"}
TEST_NAMES = ["test_*", "*_test.*", "*.test.*", "*.spec.*", "*_spec.*", "*Test.*", "*Tests.*", "conftest.py"]
CODE = {".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".go", ".rs", ".java", ".kt", ".rb", ".php",
        ".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".swift", ".scala", ".vue", ".svelte", ".ex", ".exs"}
COMMENT = re.compile(r"\s*(#|//|/\*|\*(\s|/|$)|--\s|<!--)|\s*$")
# Outside Python there is no parser to ask, so imports and one-line logging are spotted by shape.
DULL = re.compile(r"\s*(import\b|from\s|export\s.*\sfrom\s|use\s|using\s|package\s|require\b"
                  r"|(const|let|var)\s.*=\s*require\(|(await\s+)?(console|log|logger|slog)\.(log|trace|debug|info|warn|warning|error|success)\w*\([^;]*\);?\s*$"
                  r"|[\s{}()\[\];,]*$)", re.I)
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.M)
QUIET_CALLS = {"print", "debug", "info", "warn", "warning", "error", "exception", "critical", "log"}
SIMPLE = (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Return, ast.Raise, ast.Expr, ast.Delete,
          ast.Assert, ast.Break, ast.Continue)


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-c", "core.quotepath=off", *args], cwd=repo, capture_output=True)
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


@dataclass(frozen=True)
class Probe:
    """One version of one file, with a single piece of the change taken back."""
    path: str
    line: int
    code: str           # what the reader sees
    content: str | None


def changed_files(repo: Path, base: str, head: str, ignore: tuple[str, ...] = ()) -> list[File]:
    """Changed code files, and everything changed under a test path (fixtures count as tests)."""
    fields = git(repo, "diff", "--name-status", "--no-renames", "-z", base, head).split("\0")[:-1]
    files = []
    for status, path in zip(fields[::2], fields[1::2]):
        test = is_test(path)
        if any(fnmatch(path, pattern) for pattern in ignore):
            continue
        if status not in "AMD" or not (test or PurePosixPath(path).suffix in CODE):
            continue
        files.append(File(path, None if status == "A" else git(repo, "show", f"{base}:{path}"),
                          None if status == "D" else git(repo, "show", f"{head}:{path}"), test))
    return files


def probes(repo: Path, base: str, head: str, file: File) -> list[Probe]:
    if file.new is None:
        return [Probe(file.path, 1, "(deleted file)", file.old)]
    lines = file.new.splitlines(keepends=True)
    old = (file.old or "").splitlines(keepends=True)
    found: list[Probe] = []
    added: set[int] = set()
    for match in HUNK.finditer(git(repo, "diff", "-U0", "--no-renames", "--no-ext-diff", base, head, "--", file.path)):
        old_at, old_n, at, n = (int(g) if g is not None else 1 for g in match.groups())
        before = old[old_at - 1:old_at - 1 + old_n] if old_n else []
        start = at - 1 if n else at  # with nothing added, git names the line before the gap
        now = lines[start:start + n]
        python = file.path.endswith(".py")
        if all(COMMENT.match(line) or (not python and DULL.match(line)) for line in before + now):
            continue
        content = "".join(lines[:start] + before + lines[start + n:])
        if python and same_program(content, file.new):
            continue
        # Lines that are in both versions, or only gained a comment, are not the news here.
        kept = {_bare(line, python) for line in before}
        fresh = [at + i for i, line in enumerate(now)
                 if not COMMENT.match(line) and _bare(line, python) not in kept]
        added.update(fresh)
        # A pure addition in Python is checked statement by statement below, which says more
        # than removing a whole new function and watching its import fail.
        if python and not before:
            continue
        if fresh:
            line, shown = fresh[0], lines[fresh[0] - 1].strip()
        else:
            line = max(at, 1)
            shown = "(removed) " + next((b for b in before if not COMMENT.match(b)), before[0] if before else "").strip()
        found.append(Probe(file.path, line, shown, content))
    if file.path.endswith(".py"):
        found += _statements(file, lines, added, {p.line for p in found})
    elif file.old is None:
        return []  # deleting a whole new file proves little; the old-code run covers it
    return sorted(found, key=lambda p: p.line)


def _bare(line: str, python: bool) -> str:
    try:
        return ast.dump(ast.parse(line.strip())) if python else line.strip()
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


def _statements(file: File, lines: list[str], added: set[int], seen: set[int]) -> list[Probe]:
    """One probe per Python statement that starts on an added line, replacing it with `pass`."""
    try:
        tree = ast.parse(file.new or "")
    except (SyntaxError, ValueError):
        return []
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, SIMPLE) or _is_noise(node):
            continue
        first, last = node.lineno, node.end_lineno or node.lineno
        if first in seen or first not in added:
            continue
        indent = lines[first - 1][:len(lines[first - 1]) - len(lines[first - 1].lstrip())]
        tail = lines[last - 1].encode("utf-8", "surrogateescape")[node.end_col_offset:].strip()
        if len(indent.encode()) != node.col_offset or (tail and not tail.startswith(b"#")):
            continue  # shares its line with other code
        content = "".join(lines[:first - 1] + [f"{indent}pass\n"] + ["\n"] * (last - first) + lines[last:])
        found.append(Probe(file.path, first, lines[first - 1].strip(), content))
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
    return getattr(call, "attr", getattr(call, "id", None)) in QUIET_CALLS
