import subprocess
import sys

import pytest

from redproof.__main__ import guess_command
from redproof.audit import audit, summary
from redproof.changes import COMMENT, DULL, is_test
from redproof.report import _code, as_json, markdown
from redproof.runner import Copies, _loaded

OLD = "def price(n):\n    return n * 10\n"
FIXED = "def price(n):\n    if n >= 10:\n        return n * 9\n    return n * 10\n"
TEST = "from shop import price\n\ndef test_one():\n    assert price(1) == 10\n"
BULK = TEST + "\ndef test_bulk():\n    assert price(10) == 90\n"


def lines(probes):
    return [(p.line, p.code) for p in probes]


def test_a_tested_change_is_proven(repo):
    repo.commit(shop_dot_py=OLD, tests__test_shop_dot_py=TEST)
    repo.commit(shop_dot_py=FIXED, tests__test_shop_dot_py=BULK)
    report = repo.check()
    assert report.verdict == "proven"
    assert report.new_tests_on_old_code.loaded and report.old_tests_on_new_code.passed
    assert "🟢" in markdown(report)


def test_another_branch_can_be_checked_by_name(repo):
    repo.commit(shop_dot_py=OLD, tests__test_shop_dot_py=TEST)
    repo.git("checkout", "-qb", "bulk-price")
    repo.commit(shop_dot_py=FIXED, tests__test_shop_dot_py=BULK)
    repo.git("checkout", "-q", "main")
    assert repo.check(base="main", head="bulk-price").verdict == "proven"


def test_a_new_test_that_ignores_the_change_proves_nothing(repo):
    repo.commit(shop_dot_py=OLD, tests__test_shop_dot_py=TEST)
    repo.commit(shop_dot_py=FIXED, tests__test_shop_dot_py=TEST + "\ndef test_two():\n    assert price(2) == 20\n")
    report = repo.check()
    assert report.verdict == "unproven"
    assert lines(report.unnoticed) == [(3, "return n * 9")]


def test_untested_part_of_a_tested_change_is_named(repo):
    repo.commit(shop_dot_py=OLD, tests__test_shop_dot_py=TEST)
    repo.commit(shop_dot_py=FIXED + "\ndef refund(n):\n    '''Give it back.'''\n    print(n)\n    return -n\n",
                tests__test_shop_dot_py=BULK)
    report = repo.check()
    assert report.verdict == "partly"
    assert lines(report.unnoticed) == [(9, "return -n")]  # not the docstring or the print
    assert "shop.py:9" in markdown(report)


def test_a_break_hidden_by_editing_the_test_is_flagged(repo):
    repo.commit(shop_dot_py=FIXED, tests__test_shop_dot_py=BULK)
    repo.commit(shop_dot_py=OLD, tests__test_shop_dot_py=TEST)
    report = repo.check()
    assert not report.old_tests_on_new_code.passed
    assert "⚠️" in markdown(report)


def test_deleting_the_test_file_does_not_hide_a_break(repo):
    repo.commit(shop_dot_py=FIXED, tests__test_shop_dot_py=BULK, tests__test_other_dot_py="def test_ok():\n    pass\n")
    repo.commit(shop_dot_py=OLD, tests__test_shop_dot_py=None)
    assert not repo.check().old_tests_on_new_code.passed


def test_code_no_test_loads(repo):
    repo.commit(shop_dot_py=OLD, tests__test_other_dot_py="def test_ok():\n    pass\n")
    repo.commit(shop_dot_py=FIXED)
    report = repo.check()
    assert report.verdict == "unproven" and "never load" in report.why


def test_failing_and_flaky_suites_are_not_judged(repo, tmp_path):
    repo.commit(shop_dot_py=OLD, tests__test_shop_dot_py=TEST)
    repo.commit(shop_dot_py="def price(n):\n    return 0\n")
    assert repo.check().verdict == "broken"
    marker = tmp_path / "ran"
    repo.commit(shop_dot_py=OLD, tests__test_flaky_dot_py=f"""
from pathlib import Path
def test_flaky():
    marker = Path({str(marker)!r})
    seen = marker.exists()
    marker.touch()
    assert not seen
""")
    assert repo.check().verdict == "inconclusive"


def test_comments_and_formatting_are_not_probed(repo):
    repo.commit(shop_dot_py=OLD, tests__test_shop_dot_py=TEST)
    repo.commit(shop_dot_py="# Prices\ndef price( n ):\n    return n * 10  # each\n")
    assert repo.check().verdict == "nothing"
    repo.commit(shop_dot_py="# Price list\ndef price( n ):\n    return n * 10  # every\n\nEXTRA = 1\n")
    assert lines(repo.check().unnoticed) == [(5, "EXTRA = 1")]


def test_docstrings_imports_and_logging_are_not_probed(repo):
    repo.commit(shop_dot_py=OLD, tests__test_shop_dot_py=TEST)
    repo.commit(shop_dot_py='"""Prices."""\nimport os\n' + OLD.replace("    return", '    """Doc."""\n    print(n)\n    return'))
    assert repo.check().verdict == "nothing"


@pytest.mark.parametrize("line, dull", [
    ('import { a } from "./a";', True), ('  await Logger.info("X", `y`);', True), ("});", True),
    ("const a = require('a');", True), ("important = 1;", False), ("log.push(item);", False), ("log.info(a); save();", False),
    ("const from = 3;", False), ("user = login(name);", False)])
def test_dull_lines_in_other_languages(line, dull):
    assert bool(DULL.match(line)) is dull


@pytest.mark.parametrize("line, comment", [("*p = 3;", False), (" * docs", True), ("--i;", False), ("-- sql", True)])
def test_code_that_looks_like_a_comment(line, comment):
    assert bool(COMMENT.match(line)) is comment


def test_a_changed_url_is_not_mistaken_for_a_comment(repo):
    repo.commit(app_dot_js='go("http://old");\n', tests__run_dot_sh="grep -q go app.js\n")
    repo.commit(app_dot_js='go("http://new");\n')
    assert lines(repo.check("sh tests/run.sh").unnoticed) == [(1, 'go("http://new");')]


def test_an_endless_loop_counts_as_noticed(repo, monkeypatch):
    monkeypatch.setattr("redproof.runner.max", lambda *a, **k: 3.0 if a[0] == 30.0 else max(*a, **k), raising=False)
    repo.commit(shop_dot_py="def down(n):\n    return 0\n", tests__test_shop_dot_py="from shop import down\ndef test_d():\n    assert down(3) == 0\n")
    repo.commit(shop_dot_py="def down(n):\n    while n:\n        n -= 1\n    return n\n")
    report = repo.check()
    assert (3, "n -= 1") in lines(report.noticed)


def test_works_without_python(repo):
    """Any language: here the 'program' is a shell script and so is its test."""
    repo.commit(app_dot_js="echo one\necho two\n", tests__run_dot_sh='test "$(sh app.js | head -1)" = one\n')
    repo.commit(app_dot_js="echo ONE\necho two\necho extra\n", tests__run_dot_sh='test "$(sh app.js | head -1)" = ONE\n')
    report = repo.check("sh tests/run.sh")
    assert report.verdict == "partly"
    assert lines(report.noticed) == [(1, "echo ONE")] and lines(report.unnoticed) == [(3, "echo extra")]


def test_probe_limit_is_reported(repo):
    repo.commit(shop_dot_py=OLD, tests__test_shop_dot_py=TEST)
    repo.commit(shop_dot_py=OLD + "".join(f"\ndef f{i}():\n    return {i}\n" for i in range(6)))
    report = repo.check(max_probes=2)
    assert len(report.unnoticed) == 2 and report.skipped == 4


def test_command_line_checks_uncommitted_work_and_leaves_it_alone(repo):
    repo.commit(shop_dot_py=OLD, tests__test_shop_dot_py=TEST)
    (repo.path / "shop.py").write_text(FIXED)
    before = subprocess.run(["git", "status", "--porcelain"], cwd=repo.path, capture_output=True).stdout
    done = subprocess.run([sys.executable, "-m", "redproof", "--strict", "--test", f'"{sys.executable}" -m pytest -q'],
                          cwd=repo.path, capture_output=True, text=True)
    assert done.returncode == 1 and "NOT PROVEN" in done.stdout, done.stderr
    assert (repo.path / "shop.py").read_text() == FIXED
    after = subprocess.run(["git", "status", "--porcelain"], cwd=repo.path, capture_output=True).stdout
    assert before == after


def test_quick_command_runs_first_but_only_the_full_one_can_say_unnoticed(repo):
    full = f'"{sys.executable}" -m pytest -q -p no:cacheprovider'
    repo.commit(shop_dot_py=OLD, tests__test_shop_dot_py=TEST, tests__test_far_dot_py="def test_ok():\n    pass\n")
    repo.commit(shop_dot_py=FIXED + "\nRATE = 2\nSPARE = 3\n", tests__test_shop_dot_py=BULK,
                tests__test_far_dot_py="import shop\ndef test_rate():\n    assert shop.RATE == 2\n")
    # The quick command sees only one of the two test files, so it cannot notice RATE.
    report = repo.check(full, first=full + " tests/test_shop.py")
    assert lines(report.unnoticed) == [(7, "SPARE = 3")]
    assert (6, "RATE = 2") in lines(report.noticed)
    assert repo.check(full, first=full + " {tests}").verdict == "partly"
    broken_quick = repo.check(full, first="false")  # ignored, or everything would look noticed
    assert lines(broken_quick.unnoticed) == [(7, "SPARE = 3")]


def test_quick_command_leaves_out_test_files_that_cannot_run_here(repo):
    full = f'"{sys.executable}" -m pytest -q -p no:cacheprovider'
    repo.commit(shop_dot_py=OLD, tests__unit__test_shop_dot_py=TEST)
    repo.commit(shop_dot_py=FIXED, tests__unit__test_shop_dot_py=BULK, tests__live__test_api_dot_py="import missing_service\n")
    seen = []
    execute = Copies._execute
    Copies._execute = lambda self, copy, command, timeout: seen.append(command) or execute(self, copy, command, timeout)
    try:
        assert repo.check(full + " tests/unit", first=full + " {tests}").verdict == "proven"
    finally:
        Copies._execute = execute
    assert seen[-1].endswith("no:cacheprovider tests/unit/test_shop.py -x")


@pytest.mark.parametrize("command, code, output, expected", [
    ("pytest", 1, "1 failed", True), ("pytest", 2, "1 error in 0.1s", False), ("npm test", 2, "", True),
    ("pytest -n 4", 2, "1 failed, 30 passed in 2s", True)])
def test_failing_is_told_apart_from_not_starting(command, code, output, expected):
    assert _loaded(command, code, output) is expected


def test_audit_checks_each_recent_change(repo):
    repo.commit(shop_dot_py=OLD, tests__test_shop_dot_py=TEST)
    repo.commit(shop_dot_py=FIXED, tests__test_shop_dot_py=BULK)       # tested
    repo.commit(shop_dot_py=FIXED + "\nRATE = 2\n")                    # not tested
    repo.commit(gen__client_dot_py="A = 1\n", README_dot_md="hello")   # generated code and docs only
    changes = audit(repo.path, "HEAD", f'"{sys.executable}" -m pytest -q', last=3, ignore=("gen/*",), jobs=1)
    assert [c.report.verdict for c in changes] == ["nothing", "unproven", "proven"]
    text = summary(changes)
    assert "2 changes checked" in text and "shop.py:6" in text and "RATE = 2" in text
    assert audit(repo.path, "HEAD", "true", match="nothing like this") == []


@pytest.mark.parametrize("path, expected", [
    ("tests/helpers/data.json", True), ("src/a.test.ts", True), ("pkg/a_test.go", True), ("test_a.py", True),
    ("e2e/test_login.py", True),
    ("src/contest.py", False), ("src/latest/a.py", False)])
def test_test_files_are_recognised(path, expected):
    assert is_test(path) is expected


@pytest.mark.parametrize("name, content, expected", [
    ("test_a.py", "", "python -m pytest -q"), ("go.mod", "", "go test ./..."), ("Cargo.toml", "", "cargo test"),
    ("package.json", '{"scripts": {"test": "vitest"}}', "npm test"), ("package.json", "{}", None)])
def test_guessing_the_test_command(tmp_path, name, content, expected):
    (tmp_path / name).write_text(content)
    assert guess_command(tmp_path) == expected


def test_reports_survive_odd_code(repo):
    assert _code("a `b` c") == "`` a `b` c ``"
    repo.commit(shop_dot_py=OLD, tests__test_shop_dot_py=TEST)
    repo.commit(shop_dot_py=FIXED)
    assert '"content"' not in as_json(repo.check())
