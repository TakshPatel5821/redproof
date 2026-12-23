import subprocess
import sys

import pytest

from redproof.runner import check


class Repo:
    """A small git repository with a main branch and a change on top."""

    def __init__(self, path):
        self.path = path
        self.git("init", "-q", "-b", "main")

    def git(self, *args):
        done = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *args],
                              cwd=self.path, check=True, capture_output=True, text=True)
        return done.stdout

    def commit(self, **files):
        """File names use __ for / and _dot_ for a dot. None deletes the file."""
        for name, content in files.items():
            target = self.path / name.replace("__", "/").replace("_dot_", ".")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.unlink() if content is None else target.write_text(content)
        self.git("add", "-A")
        self.git("commit", "-qm", "x")

    def check(self, command=f'"{sys.executable}" -m pytest -q -p no:cacheprovider', base="HEAD~1", head="HEAD", **options):
        return check(self.path, base, head, command, **options)


@pytest.fixture
def repo(tmp_path):
    folder = tmp_path / "project"
    folder.mkdir()
    return Repo(folder)
