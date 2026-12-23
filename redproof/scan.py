"""Find functions, branches and statements in JavaScript, TypeScript, Go and Rust.

This is a scanner, not a parser. It blanks out strings and comments, then follows the brackets. When it guesses
wrong, the edited code does not build, and the runner never counts a failed build as a test noticing something.
"""
from __future__ import annotations

import re
from bisect import bisect_right
from dataclasses import dataclass, field, replace
from pathlib import PurePosixPath


@dataclass(frozen=True)
class Language:
    name: str
    text: re.Pattern      # comments and strings
    function: re.Pattern  # what can stand before the { of a function
    control: re.Pattern   # ... of a branch or a loop
    cases: re.Pattern     # ... of a switch
    crash: str            # a statement that stops the program


STRING = r'"(?:\\.|[^"\\\n])*"'
JS = Language(
    "js",
    re.compile(rf"(?P<comment>\A#![^\n]*|//[^\n]*|/\*.*?\*/)|{STRING}|'(?:\\.|[^'\\\n])*'|(?P<template>`)"
               r"|(?P<regex>/(?![/*])(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\n\[])+/)", re.S),
    re.compile(r"=>$|\)\s*(:[^=;]*[\w\]>)}'\"])?$"),
    re.compile(r"(if|else|for|while|do|try|catch|finally)\b"),
    re.compile(r"switch\b"),
    'throw new Error("redproof");')
GO = Language(
    "go",
    re.compile(rf"(?P<comment>//[^\n]*|/\*.*?\*/)|{STRING}|'(?:\\.|[^'\\\n])+'|`[^`]*`", re.S),
    re.compile(r"\bfunc\b([^{}]|\{\})*(?<!struct)(?<!interface)$"),
    re.compile(r"(if|else|for)\b"),
    re.compile(r"(switch|select)\b"),
    'panic("redproof");')
RUST = Language(
    "rust",
    re.compile(r"(?P<comment>//[^\n]*|/\*.*?\*/)|b?r(?P<hash>#*)\".*?\"(?P=hash)|b?\"(?:\\.|[^\"\\])*\""
               r"|b?'(?:\\(?:u\{\w+\}|x\w\w|.)|[^'\\\n])'", re.S),
    re.compile(r"\bfn\b|\|\s*(->.*)?$", re.S),
    re.compile(r".*=>$|(.*[=\s(])?(if|else|for|while|loop|unsafe|async|move)\b", re.S),
    re.compile(r"(.*[=\s(])?match\b", re.S),
    'panic!("redproof");')
LANGUAGES = {".js": JS, ".jsx": JS, ".mjs": JS, ".cjs": JS, ".ts": JS, ".tsx": JS, ".mts": JS, ".cts": JS,
             ".go": GO, ".rs": RUST}

ATTRIBUTES = re.compile(r"(\s*(@[\w.]+(\([^()]*\))?|#!?\[[^\]]*\]))+\s*")
MODIFIERS = r"((export|default|abstract|declare|const|unsafe|pub(\([^)]*\))?)\s+)*"
TYPES = re.compile(MODIFIERS + r"(interface|type|enum|struct|union)\s+[\w$]")  # shapes, with nothing to run
HOLDERS = re.compile(MODIFIERS + r"(class|namespace|module|impl|trait|mod|extern)\b(?!\s*[(.=:,])")
IMPORT = re.compile(r"import\b(?!\()|(pub(\([^)]*\))?\s+)?(use|mod|extern)\s|package\s|export\s*(type\s*)?[{*]")
# Exports, bare declarations, labels, directives and leftovers of a longer expression.
SKIP = re.compile(r"(module\.)?exports\b|export\s+default\s+\w+\s*;?$|(let|var)\b[^=]*$|(case|default|while)\b"
                  r"|declare\b|\"\1*\";?$|[,.)\]}:?=;]")
ZERO = re.compile(r"(nil|undefined|void 0|0|0\.0|false|\"\"|None|\(\)|vec!\[\]|(\w+::)?default\(\)"
                  r"|(Vec|String|HashMap|HashSet|BTreeMap|VecDeque)::new\(\))(\s*,\s*(nil|0|false|\"\"))*$")
ASSIGNS = re.compile(r"(?<![=!<>])=(?![=>])")


Edit = tuple[tuple[int, int, str], ...]  # (start, end, replacement), from the top of the file down


def apply(text: str, edit: Edit) -> str:
    """Make the replacements. Line numbers after them stay the same."""
    out, at = [], 0
    for start, end, new in edit:
        out += [text[at:start], new, "\n" * (text.count("\n", start, end) - new.count("\n"))]
        at = end
    return "".join(out) + text[at:]


@dataclass(frozen=True)
class Piece:
    """Something that can be undone on its own. Offsets are into the file; line numbers start at 1."""
    line: int
    start: int
    end: int
    undone: Edit          # take this piece out
    crash: Edit | None    # or make the program stop here, for when it does not build without the piece
    header: int = 0       # for a block: the line its signature starts on
    label: str = ""


@dataclass
class Scan:
    pieces: list[Piece] = field(default_factory=list)
    quiet: set[int] = field(default_factory=set)      # lines with only imports, types or tests
    blocks: list[tuple[int, int, int]] = field(default_factory=list)  # (header, opening brace, closing brace)
    tests: tuple[int, int] | None = None              # a Rust test module inside the file


@dataclass
class _Frame:
    kind: str             # run | cases | holder | types | value | bracket
    start: int            # where the current statement begins
    header: int = 0
    opened: int = 0
    function: str = ""    # the signature this code runs under
    is_function: bool = False
    has_block: bool = False


def scan(path: str, text: str) -> Scan | None:
    """None if the language is not known or the brackets do not add up."""
    language = LANGUAGES.get(PurePosixPath(path).suffix)
    if not language:
        return None
    return _Scanner(language, text, any_type=PurePosixPath(path).suffix in (".ts", ".tsx", ".mts", ".cts")).run()


def without_comments(path: str, text: str) -> str:
    language = LANGUAGES.get(PurePosixPath(path).suffix)
    if not language:
        return text
    return "".join(" " if c == " " else t for c, t in zip(_blank(language, text), text))


def _blank(language: Language, text: str) -> str:
    """The same text, at the same length, with comments as spaces and the insides of strings as \\1."""
    out, at = [], 0
    while match := language.text.search(text, at):
        start, end = match.span()
        out.append(text[at:start])
        groups = match.groupdict()
        if groups.get("comment"):
            out.append(re.sub(r"[^\n]", " ", match.group()))
        elif groups.get("regex") and not re.search(r"([(,=:\[!&|?{;]|=>|\b(return|case|typeof))\s*$|^\s*$", "".join(out[-9:])[-80:]):
            out.append("/")  # a division
            end = start + 1
        else:
            if groups.get("template"):
                end = _template_end(text, end)
            out.append('"' + "\1" * (end - start - 2) + '"')
        at = end
    return "".join(out) + text[at:]


def _template_end(text: str, at: int) -> int:
    """The end of a `template ${with `nested` ones}`."""
    depth = 0
    while at < len(text):
        if text[at] == "\\":
            at += 1
        elif depth == 0 and text[at] == "`":
            return at + 1
        elif text.startswith("${", at) or (depth and text[at] == "{"):
            depth += 1
            at += text[at] == "$"
        elif depth and text[at] == "}":
            depth -= 1
        elif depth and text[at] == "`":
            at = _template_end(text, at + 1) - 1
        at += 1
    return at


class _Scanner:
    def __init__(self, language: Language, text: str, any_type: bool):
        self.language, self.text = language, text
        self.code = _blank(language, text)
        self.nothing = "undefined as any" if any_type else "undefined"
        self.newlines = [i for i, c in enumerate(text) if c == "\n"]
        self.found = Scan()
        self.stack = [_Frame("run" if language is JS else "holder", 0)]

    def line(self, at: int) -> int:
        return bisect_right(self.newlines, at - 1) + 1

    def home(self) -> _Frame:
        """The innermost { } around this point, ignoring ( ) and [ ]."""
        return next(frame for frame in reversed(self.stack) if frame.kind != "bracket")

    def run(self) -> Scan | None:
        for match in re.finditer(r"[(){}\[\];:,\n]", self.code):
            at, char, top = match.start(), match.group(), self.stack[-1]
            if char in "([":
                self.stack.append(_Frame("bracket", at))
            elif char in ")]":
                if top.kind != "bracket":
                    return None
                self.stack.pop()
            elif char == "{":
                self._open(at)
            elif char == "}":
                if top.kind == "bracket" or len(self.stack) == 1:
                    return None
                self._close(at)
            elif top.kind != "bracket":
                self._separator(char, at, top)
        if len(self.stack) != 1:
            return None
        self._finish(self.stack[0], len(self.code))
        self._conditions()
        self._tidy()
        return self.found

    def _tidy(self) -> None:
        """Leave out Rust's test modules, and do not check a block and its only statement twice."""
        ours = [p for p in self.found.pieces if not (self.found.tests and self.found.tests[0] <= p.start < self.found.tests[1])]
        only = {(p.start, p.end): i for i, p in enumerate(ours) if not p.header and not p.label}
        for i, p in enumerate(ours):
            body = self.code[p.start:p.end]
            start = p.start + len(body) - len(body.lstrip())
            if p.header and (twin := only.get((start, start + len(body.strip())))) is not None:
                ours[i] = ours[twin] = replace(p, undone=ours[twin].undone, crash=ours[twin].crash)
        self.found.pieces = sorted(set(ours), key=lambda p: (p.line, p.start))
        at = 0
        for number, line in enumerate(self.text.split("\n"), start=1):  # comments are not news either
            if line.strip() and not self.code[at:at + len(line)].strip():
                self.found.quiet.add(number)
            at += len(line) + 1

    def _open(self, at: int) -> None:
        home = self.home()
        header = re.compile(r"\s*").match(self.code, home.start, at).end()
        head = self.code[header:at] if at - header < 4000 else self.code[header:header + 2000] + self.code[at - 2000:at]
        head = ATTRIBUTES.sub("", head, count=1).strip()
        kind, is_function, language = "value", False, self.language
        if home.kind == "types" or TYPES.match(head):
            kind = "types"
        elif self._is_literal(at):
            pass
        elif HOLDERS.match(head) and not (language is RUST and re.search(r"\bfn\b", head)):
            kind = "holder"
        elif language.cases.match(head) and not (language is RUST and re.search(r"\bfn\b|=>$", head)):
            kind = "cases"
        elif self._only_control(head) if language is JS else language is GO and language.control.match(head):
            kind = "run"
        elif language.function.search(head):
            kind, is_function = "run", True
        elif (language is RUST and language.control.match(head)) or (not head and home.kind in ("run", "cases")):
            kind = "run"
        self.stack.append(_Frame(kind, at + 1, header, at, head if is_function else home.function, is_function))

    def _only_control(self, head: str) -> bool:
        """`if (a)` or `else`, as opposed to `if (a) return b`."""
        if not self.language.control.match(head):
            return False
        while match := re.match(r"(if|else|for|while|do|try|catch|finally)\b\s*(await\b\s*)?", head):
            head = head[match.end():]
            if head.startswith("("):
                head = head[self._matching(head, 0) + 1:].lstrip()
        return not head

    def _is_literal(self, at: int) -> bool:
        """In Go, `[]int{1, 2}` has no space before the brace and a block always does."""
        return self.language is GO and not self.code[at - 1:at].isspace()

    def _close(self, at: int) -> None:
        frame = self.stack[-1]
        self._finish(frame, at)
        self.stack.pop()
        home = self.home()
        if frame.kind == "run":
            self.found.blocks.append((frame.header, frame.opened, at))
            self._block(frame, at)
        if self.language is RUST and re.match(r"#\[cfg\(test\)\]\s*(pub\s+)?mod\b", self.code[frame.header:frame.opened]):
            self.found.tests = (frame.header, at + 1)
            self._hush(frame.header, at)
        after = re.compile(r"[ \t]*(\S?)").match(self.code, at + 1)
        if frame.kind == "value" or self.stack[-1].kind == "bracket" or (after and after[1] and after[1] in ";,).[(?:=&|+*<>"):
            home.has_block |= frame.kind != "value"  # the statement goes on
            return
        if frame.kind == "types":
            self._hush(frame.header, at)
        home.start, home.has_block = at + 1, False

    def _separator(self, char: str, at: int, frame: _Frame) -> None:
        so_far = self.code[frame.start:at].strip()
        if char == ";":
            if not (self.language is GO and re.match(r"(if|else|for|switch)\b", so_far)):
                self._finish(frame, at + 1)
        elif char == ",":
            if frame.kind == "value" or (frame.kind == "cases" and self.language is RUST):
                frame.start, frame.has_block = at + 1, False
        elif char == ":":
            if frame.kind == "cases" and re.match(r"(case\b.*|default)$", so_far, re.S) and self.code[at + 1:at + 2] not in ":=":
                frame.start = at + 1
        elif self.language is not RUST and frame.kind in ("run", "cases", "holder") and self._ends(so_far, at):
            self._finish(frame, at)

    def _ends(self, so_far: str, at: int) -> bool:
        """Whether a line break ends the statement, as if there were a semicolon."""
        if not re.search(r"([\w$)\]}\"]|\+\+|--)$", so_far):
            return False
        if self.language is GO:
            return True
        if self._only_control(so_far):
            return False  # the body is on the next line
        return not re.compile(r"\s*([.?:(\[*/%&|^<>=,+\-{]|(in|instanceof|as|satisfies)\b)").match(self.code, at)

    @staticmethod
    def _matching(code: str, at: int) -> int:
        depth = 0
        for i in range(max(at, 0), len(code)):
            depth += (code[i] in "([{") - (code[i] in ")]}")
            if depth == 0:
                return i
        return -1

    def _hush(self, start: int, end: int) -> None:
        self.found.quiet.update(range(self.line(start), self.line(end) + 1))

    def _finish(self, frame: _Frame, end: int) -> None:
        """A statement ends here."""
        code = self.code[frame.start:end]
        start, had_block = frame.start + len(code) - len(code.lstrip()), frame.has_block
        frame.start, frame.has_block = end, False
        code = code.strip()
        if not code or frame.kind in ("value", "types"):
            return
        if IMPORT.match(code) or TYPES.match(code):
            self._hush(start, start + len(code) - 1)
            return
        runs = frame.kind == "run" or (frame.kind == "cases" and self.language is not RUST)
        if had_block or SKIP.match(code) or not (runs or (frame.kind == "holder" and ASSIGNS.search(code))):
            return
        end = start + len(code)
        crash = ((start, start, self.language.crash + " "),) if runs else None
        without = self._without(start, end, frame) if runs else ""
        undone = ((start, end, without),) if without is not None else crash
        self.found.pieces.append(Piece(self.line(start), start, end, undone or (), crash))

    def _without(self, start: int, end: int, frame: _Frame) -> str | None:
        """What to put in place of a statement to undo it. None if that would be the same program."""
        code, text = self.code[start:end], self.text[start:end]
        if self.language is JS:
            nothing, declares = self.nothing, r"(?:export\s+)?(?:const|let|var)\s+[\w$]+\s*(?::[^=]+)?"
        elif self.language is RUST:
            nothing, declares = "Default::default()", r"let\s+(?:mut\s+)?\w+\s*(?::[^=]+)?"
            if not code.endswith(";") and not re.match(r"return\b", code):  # the value of the block
                return None if ZERO.match(text) else nothing
        else:
            nothing, declares = _go_nothing(frame.function), None
        if returns := re.match(r"return\b\s*", code):
            value = text[returns.end():].rstrip("; \n")
            if not value:
                return ";"
            if ZERO.match(value) or not nothing:
                return None
            if self.language is GO:  # still use the values, or Go complains about unused variables
                values = _split(value, _blank(GO, value), ",")
                used = f"{', '.join('_' * len(nothing))} = {value}" if len(values) < len(nothing) else \
                    "; ".join(f"_ = {v.strip()}" for v in values if v.strip() != "nil")
                return f"{used}; return {', '.join(nothing)}"
            return f"return {nothing};"
        if declares and (head := re.match(rf"({declares})=(?![=>])\s*", code)):
            value = text[head.end():].rstrip("; \n")
            arrow = re.match(r"(async\s+)?(\([^()]*\)|[\w$]+)\s*(:[^=]+)?=>\s*(?!\{)", code[head.end():])
            if self.language is JS and arrow:
                kept = text[:head.end() + arrow.end()].rstrip()
                return f"{kept} {{ return {nothing}; }};"
            return None if ZERO.match(value) else f"{text[:head.end(1)].rstrip()} = {nothing};"
        return ";"

    def _block(self, frame: _Frame, close: int) -> None:
        """Skip the body, but leave it in place so that everything it uses still counts as used."""
        opened = frame.opened + 1
        if not self.code[opened:close].strip():
            return
        yes, no = ("(true)", "(false)") if self.language is JS else ("true", "false")
        head = self.code[frame.header:frame.opened]
        crash: Edit = ((opened, opened, f" {self.language.crash} "),)
        undone = crash
        if frame.is_function:
            nothing = {"js": self.nothing, "rust": "Default::default()"}.get(self.language.name) or _go_nothing(frame.function)
            if nothing is not None:
                value = nothing if isinstance(nothing, str) else ", ".join(nothing)
                undone = ((opened, opened, f" if {yes} {{ return {value}; }} "),)
        elif re.match(r"(for|while|do|loop)\b", head):
            undone = ((opened, opened, f" if {yes} {{ break; }} "),)
        else:
            undone = ((opened, opened, f" if {no} {{"), (close, close, "}"))
        self.found.pieces.append(Piece(self.line(frame.opened), opened, close, undone, crash, self.line(frame.header)))

    def _conditions(self) -> None:
        """Each part of an `if`: leave it out and see if a test notices."""
        for match in re.finditer(r"(?<![\w$.])if\b\s*", self.code):
            start = match.end()
            if self.language is JS:
                if self.code[start:start + 1] != "(":
                    continue
                start, end = start + 1, self._matching(self.code, start)
            else:
                depth, end = 0, -1
                for i in range(start, len(self.code)):
                    if self.code[i] == "{" and depth == 0 and not self._is_literal(i):
                        end = i
                        break
                    depth += (self.code[i] in "([{") - (self.code[i] in ")]}")
                start = max(start, self.code.rfind(";", start, max(end, start)) + 1)
            code = self.code[start:end]
            if end < 0 or re.search(r"\blet\b|=>", code):
                continue
            either = "||" if len(_split(code, code, "||")) > 1 else "&&"
            parts = _split(code, code, either)
            at = start
            for part in parts:
                left = at + len(part) - len(part.lstrip())
                right = at + len(part.rstrip())
                at += len(part) + 2
                if left >= right or self.text[left:right] in ("true", "false"):
                    continue
                undone = ((left, right, "false" if either == "||" else "true"),)
                self.found.pieces.append(Piece(self.line(left), left, right, undone, None,
                                               label="(condition) " + " ".join(self.text[left:right].split())))


def _split(text: str, code: str, by: str) -> list[str]:
    """Split where `by` stands outside of brackets. `code` is the same text with strings blanked out."""
    parts, depth, last = [], 0, 0
    for i, char in enumerate(code):
        depth += (char in "([{") - (char in ")]}")
        if depth == 0 and i >= last and code.startswith(by, i):
            parts.append(text[last:i])
            last = i + len(by)
    return parts + [text[last:]]


def _go_nothing(signature: str) -> list[str] | None:
    """Zero values for what a Go function returns: `(int, error)` gives [*new(int), *new(error)]."""
    starts = [match.end() for match in re.finditer(r"\bfunc\b", signature)]
    if not signature.startswith("func"):  # a function inside a statement: the last one that is not a parameter
        starts = [at for at in starts[::-1] if signature.count("(", at) == signature.count(")", at)]
    if not starts:
        return None
    rest = signature[starts[0]:]
    rest = re.sub(r"^\s*\([^()]*\)\s*(?=\w+\s*[(\[])", "", rest)  # the receiver
    rest = re.sub(r"^\s*\w*\s*", "", rest)                         # the name
    if rest.startswith("["):                                        # type parameters
        rest = rest[_Scanner._matching(rest, 0) + 1:].lstrip()
    end = _Scanner._matching(rest, 0)
    results = rest[end + 1:].strip()
    if results.startswith("("):
        parts = [part.strip() for part in _split(results[1:-1], results[1:-1], ",") if part.strip()]
        named = [re.match(r"(?!func\b|chan\b|map\b)\w+\s+(.+)", part, re.S) for part in parts]
        if any(named):
            if not all(named):
                return None
            parts = [name[1] for name in named if name]
    else:
        parts = [results] if results else []
    return [f"*new({part})" for part in parts]


def swap_tests(code: str, tests: str, path: str = "x.rs") -> str:
    """`code` with its Rust test module replaced by the one in `tests`."""
    ours, theirs = scan(path, code), scan(path, tests)
    if not (theirs and theirs.tests):
        return code
    module = tests[slice(*theirs.tests)]
    if ours and ours.tests:
        return code[:ours.tests[0]] + module + code[ours.tests[1]:]
    return code.rstrip("\n") + "\n\n" + module + "\n"
