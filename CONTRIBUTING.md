# Contributing

**The best contribution is a wrong answer.** If Redproof called something proven that is not, or missed a test that
does its job, open an issue with the change and the command you ran. A small example is ideal, but a link is fine.

## Set up

```bash
git clone https://github.com/TakshPatel5821/redproof && cd redproof
python3 -m venv .venv && .venv/bin/pip install -e . pytest pytest-xdist
.venv/bin/python -m pytest -n 4
```

Tests for Node, Go and Rust are skipped if you do not have them. They run on GitHub for every pull request.

## Where things are

| File | What it does |
|---|---|
| `redproof/runner.py` | Runs the tests on different versions of the code and decides the verdict |
| `redproof/changes.py` | Finds what changed, and the pieces to undo |
| `redproof/scan.py` | Finds functions, branches and statements in JavaScript, TypeScript, Go and Rust |
| `redproof/report.py` | Writes the report |
| `redproof/audit.py` | Checks a repository's recent history |

## Pull requests

- Add a test that fails without your change. Redproof runs on every pull request here and will say if it does not.
- No new dependencies, please. Redproof runs next to other people's projects and should not disturb them.
- For a new language, start with an issue. It mostly means adding an entry to `LANGUAGES` in `scan.py`, and a test
  that uses the real toolchain.
- AI help is fine. Read and run what you send.
