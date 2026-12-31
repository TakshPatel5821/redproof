"""The answer must not depend on how the project, git or the shell is set up, and nothing may be left behind."""
import os
import signal
import subprocess
import sys
import time

import pytest

from redproof.audit import recent

PYTEST = f'"{sys.executable}" -m pytest -q -p no:cacheprovider'
OLD = "def price(n):\n    return n * 10\n"
FIXED = "def price(n):\n    if n >= 10:\n        return n * 9\n    return n * 10\n"
TEST = "from shop import price\n\ndef test_one():\n    assert price(1) == 10\n"
BULK = TEST + "\ndef test_bulk():\n    assert price(10) == 90\n"


def lines(probes):
    return [(p.line, p.code) for p in probes]


def redproof(folder, *arguments, **options):
    return subprocess.run([sys.executable, "-m", "redproof", *arguments], cwd=folder, capture_output=True, text=True, **options)


@pytest.fixture
def untested(repo):
    repo.commit(shop_dot_py=OLD, tests__test_shop_dot_py=TEST, Makefile=f"pytest:\n\t{PYTEST}\n")
    repo.commit(shop_dot_py=FIXED)
    return repo


@pytest.mark.parametrize("command", [f"{PYTEST} && ls shop.py", "make pytest"])
def test_stopping_early_reaches_only_pytest(untested, command):
    """`-x` used to go at the end of the command. There `ls` and `make` refused it, so every piece looked noticed."""
    report = untested.check(command)
    assert report.verdict == "unproven" and (3, "return n * 9") in lines(report.unnoticed)


def test_a_command_that_fails_only_when_stopping_early_is_not_trusted(untested, monkeypatch):
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)  # set when Redproof checks its own tests
    fussy = 'test -z "$PYTEST_ADDOPTS"'
    assert untested.check(fussy).verdict == "inconclusive"
    assert untested.check(first=fussy).verdict == "unproven"  # as a quick command, it is left out


def test_a_script_is_still_executable_after_it_was_taken_away(repo):
    """A new script is gone while the new tests run on the old code. It used to come back without its x."""
    repo.commit(shop_dot_py=OLD, tests__test_shop_dot_py=TEST)
    tool = repo.path / "tool.py"
    tool.write_text(f"#!{sys.executable}\nSPARE = 1\nimport sys\nsys.stdout.write('hi')\n")
    tool.chmod(0o755)
    repo.commit(tests__test_tool_dot_py="import subprocess\n\ndef test_tool():\n"
                                        "    assert subprocess.check_output(['./tool.py']) == b'hi'\n")
    report = repo.check(jobs=1)
    assert lines(report.unnoticed) == [(2, "SPARE = 1")] and lines(report.noticed) == [(4, "sys.stdout.write('hi')")]


def test_tests_in_the_file_django_makes_for_them(repo):
    repo.commit(shop_dot_py=OLD, app__tests_dot_py=TEST)
    repo.commit(shop_dot_py=FIXED, app__tests_dot_py=BULK)
    assert repo.check(f"{PYTEST} app/tests.py").verdict == "proven"


def test_page_breaks_do_not_shift_the_lines(repo):
    top = "A = 1\n\x0c\nB = 2\n\x0c\n"
    repo.commit(shop_dot_py=top + OLD, tests__test_shop_dot_py=TEST)
    repo.commit(shop_dot_py=top + FIXED, tests__test_shop_dot_py=BULK)
    report = repo.check()
    assert report.verdict == "proven"
    assert lines(report.noticed) == [(6, "(condition) n >= 10"), (7, "return n * 9")]


def test_git_settings_do_not_change_the_answer(untested):
    for name, value in (("color.ui", "always"), ("diff.interHunkContext", "9")):
        untested.git("config", name, value)
    assert untested.check().verdict == "unproven"


def test_signed_commits_do_not_confuse_the_audit(repo, tmp_path):
    """With log.showSignature, git prints what gpg says between the commits. This stands in for gpg."""
    gpg = tmp_path / "gpg"
    gpg.write_text("#!/bin/sh\ncase \"$*\" in\n*--verify*) echo 'gpg: Good signature' >&2; echo '[GNUPG:] GOODSIG 1 t' ;;\n"
                   "*) cat > /dev/null; echo '[GNUPG:] SIG_CREATED ' >&2\n"
                   "   printf -- '-----BEGIN PGP SIGNATURE-----\\n\\nx\\n-----END PGP SIGNATURE-----\\n' ;;\nesac\n")
    gpg.chmod(0o755)
    repo.git("config", "gpg.program", str(gpg))
    repo.git("config", "log.showSignature", "true")
    repo.commit(shop_dot_py=OLD)
    repo.git("commit", "-q", "--amend", "--no-edit", "-S")
    assert "Good signature" in repo.git("log")  # so the setting is really on
    assert [title for _, _, title in recent(repo.path, "HEAD", 5, None)] == ["x"]


@pytest.mark.parametrize("call, checked", [
    ("parser.error('too big')", True), ("self.logger.error('too big')", False), ("logging.getLogger().error('too big')", False)])
def test_an_error_that_stops_the_program_is_not_logging(repo, call, checked):
    code = "def limit(n, parser=None, self=None):\n    if n > 5:\n        n = 5\nCALL    return n\n"
    repo.commit(shop_dot_py=code.replace("CALL", ""), tests__test_shop_dot_py="from shop import limit\n\ndef test_l():\n    assert limit(1) == 1\n")
    repo.commit(shop_dot_py=code.replace("CALL", f"        {call}\n"))
    assert repo.check().verdict == ("unproven" if checked else "nothing")


@pytest.mark.parametrize("linked", [False, True])
def test_a_git_hook_can_run_it(repo, tmp_path, linked):
    """Git tells hooks where the repository is. The copies used to follow that, and move the real branch."""
    repo.commit(shop_dot_py=OLD, tests__test_shop_dot_py=TEST)
    folder = repo.path
    if linked:
        folder = tmp_path / "linked"
        repo.git("worktree", "add", "-q", "-b", "feature", str(folder))
    hook = repo.path / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\n'{sys.executable}' -m redproof --base main --test '{PYTEST}' > '{tmp_path}/out' 2>&1\n")
    hook.chmod(0o755)
    (folder / "shop.py").write_text(FIXED)

    def git(*arguments):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *arguments],
                              cwd=folder, capture_output=True, text=True)

    git("add", "shop.py")
    done = git("commit", "-m", "Bulk price")
    assert done.returncode == 0, done.stderr
    assert git("branch", "--show-current").stdout.strip() == ("feature" if linked else "main")
    assert git("show", "HEAD:shop.py").stdout == FIXED and git("status", "--porcelain").stdout == ""
    assert "NOT PROVEN" in (tmp_path / "out").read_text()


def test_nothing_goes_on_after_an_early_answer(repo, tmp_path, monkeypatch):
    """The second run fails at once, while the checks next to it would take another minute."""
    temp, runs = tmp_path / "temp", tmp_path / "runs"
    temp.mkdir()
    runs.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(temp))
    repo.commit(shop_dot_py=OLD)
    repo.commit(shop_dot_py=FIXED)
    # Only the first run passes. A run of the old code writes down its process and hangs.
    command = f"grep -q 'n \\* 9' shop.py || {{ echo $$ > '{runs}/slow'; sleep 60; }}; mkdir '{runs}/first' || {{ sleep 1; false; }}"
    started = time.monotonic()
    assert repo.check(command, jobs=2).verdict == "inconclusive"
    assert time.monotonic() - started < 30
    assert list(temp.iterdir()) == []
    with pytest.raises(ProcessLookupError):
        os.kill(int((runs / "slow").read_text()), 0)


def test_ctrl_c_stops_at_once_and_cleans_up(untested, tmp_path):
    temp, ready = tmp_path / "temp", tmp_path / "ready"
    temp.mkdir()
    process = subprocess.Popen([sys.executable, "-m", "redproof", "--base", "HEAD~1", "--test", f"touch '{ready}'; sleep 60"],
                               cwd=untested.path, env={**os.environ, "TMPDIR": str(temp)}, stderr=subprocess.PIPE, text=True,
                               preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))  # shells switch it off for jobs with &
    try:
        deadline = time.monotonic() + 15
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        process.send_signal(signal.SIGINT)
        _, errors = process.communicate(timeout=15)
    finally:
        process.kill()
    assert process.returncode == 130 and errors == "redproof: stopped\n"
    assert list(temp.iterdir()) == []


@pytest.mark.parametrize("arguments, problem", [
    (["--jobs", "0"], "at least 1"), (["--max-probes", "-3"], "at least 1"), (["--jobs", "two"], "at least 1"),
    (["--output", "nowhere/report.md"], "no folder nowhere"), (["audit", "--last", "-1"], "at least 1"),
    (["audit", "--match", "("], "not a valid regular expression"), (["audit", "--json", "nowhere/a.json"], "no folder nowhere")])
def test_bad_options_are_refused_before_anything_runs(untested, arguments, problem):
    done = redproof(untested.path, *arguments, "--test", "touch ran; false")
    assert done.returncode == 2 and problem in done.stderr and "Traceback" not in done.stderr


def test_a_good_count_is_used(repo):
    repo.commit(shop_dot_py=OLD, tests__test_shop_dot_py=TEST)
    repo.commit(shop_dot_py=FIXED, tests__test_shop_dot_py=BULK)
    done = redproof(repo.path, "--base", "HEAD~1", "--jobs", "1", "--max-probes", "1", "--test", PYTEST)
    assert "1 of 1 noticed (1 more not checked)" in done.stdout, done.stdout + done.stderr


def test_a_good_pattern_is_used(untested):
    for pattern, count in (("^x", 1), ("^fix", 0)):
        done = redproof(untested.path, "audit", "--match", pattern, "--test", "true")
        assert f"# {count} changes checked" in done.stdout, done.stdout + done.stderr


def test_the_log_says_why_the_tests_fail_but_the_comment_does_not(repo):
    """GitHub hides secrets in the log, not in comments."""
    repo.commit(shop_dot_py=OLD)
    repo.commit(shop_dot_py=FIXED)
    arguments = ["--base", "HEAD~1", "--test", "echo the reason; false"]
    done = redproof(repo.path, *arguments, "--format", "markdown")
    assert "the reason" in done.stderr and "the reason" not in done.stdout
    done = redproof(repo.path, *arguments)
    assert "the reason" in done.stdout and done.stderr == ""  # said once is enough
    done = redproof(repo.path, "--base", "HEAD~1", "--test", "true", "--format", "markdown")
    assert "Not proven" in done.stdout and done.stderr == ""  # nothing failed, so there is nothing to explain
