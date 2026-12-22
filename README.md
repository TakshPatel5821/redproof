# Redproof

**Undo the change. Does any test notice?**

AI writes code, and the tests for it, faster than anyone can review. The tests are green. But were they ever
going to be red? Redproof puts the old code back, piece by piece, and runs your tests to find out.

![A green test run, then Redproof showing that the fix can be undone without any test noticing](docs/demo.svg)

- **No AI, no API key, no account.** It only runs your own tests.
- **Any language.** If a command can run your tests, it works. Python gets finer detail.
- **Your files are never touched.** Everything runs in temporary copies.

## Use it on pull requests

```yaml
# .github/workflows/redproof.yml
name: redproof
on: pull_request
permissions:
  contents: read
  pull-requests: write
jobs:
  redproof:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0        # it needs the old code too
      # ...install your project here, as in your normal test job...
      - uses: TakshPatel5821/redproof@v0
        with:
          test: pytest -q
```

It leaves one comment and keeps it up to date ([see a live example](https://github.com/TakshPatel5821/redproof/pull/1)). It never blocks a merge unless you set `strict: true`.

## Use it before you commit

```bash
pip install git+https://github.com/TakshPatel5821/redproof
redproof --test "pytest -q"
```

This checks your uncommitted work against the main branch. Run `git add` on new files first.
Coding agents can run it too: ask yours to keep going until `redproof --strict` passes.

## Use it on a whole repository

```bash
redproof audit --last 20 --match '^fix' --test "pytest -q"
```

This goes back through the most recent fixes and lists the ones that could be undone without any test noticing.
`--ignore 'src/generated/*'` skips generated code. It runs the project's own tests many times, so check code you
trust, or use a container.

## What it checks

| Check | What it catches |
|---|---|
| Run the new tests on the **old** code | Tests that would have passed without the change |
| Run the **old** tests on the new code | A break hidden by editing or deleting the test that caught it |
| Undo each piece, one at a time | The exact lines nobody tests |

If a test suite is failing or flaky, Redproof says so and does not guess.

## Does it work?

**On known bugs.** I turned 14 real bugs from [QuixBugs](https://github.com/jkoppel/QuixBugs) into 42 pull requests.
Every one is green in normal CI.

| Pull request | Correctly reported |
|---|---:|
| The fix, with tests that catch the bug | 14 of 14 accepted |
| The same fix, with tests that never touch the bug | 14 of 14 flagged |
| The bug put back, and the tests that catch it deleted | 14 of 14 flagged |

These are small programs, and the scenarios are the ones Redproof is designed for. It shows that the method works,
not how often real pull requests have these problems. The other 17 programs with test data did not have the right
mix of passing and failing cases to build all three. Reproduce it with [bench/quixbugs.py](bench/quixbugs.py).

**On my own code.** One of my projects uses AI to write cover letters, with a guard against invented facts. The
guard had its own tests. Redproof showed that it could be disconnected from the app with every test still green:

```
❌ Undo each piece: does a test notice?  2 of 6 noticed

src/lib/automation/resume-tailor.ts:54  const h1 = await findHallucinations(tailored.coverLetter);
```

## Limits

- **"Not proven" is not "wrong".** A pure refactor should pass on the old code. Redproof reports facts; you judge.
- **"Proven" is not "correct".** It means the tests depend on the change, not that the tests are right.
- **It costs test runs:** up to about 45 by default. For slow suites, give it a narrower command or lower `--max-probes`.
- **It runs the code in the pull request**, like any test job. Use the `pull_request` trigger, never
  `pull_request_target`. Pull requests from forks get the job summary instead of a comment.
- Projects that need a build step should pass it as `--setup`. Windows is not supported yet.

## How it compares

- **Coverage** says a line ran. Redproof says a test would fail without it.
- **Mutation testing** makes artificial edits across a codebase. Redproof mostly uses the one edit you know is
  meaningful, the old code, and looks only at what changed.
- **AI reviewers** give an opinion about the code. Redproof gives a result from running it. They work well together.

## Try the demo

```bash
git clone https://github.com/TakshPatel5821/redproof && cd redproof
pip install pytest
sh examples/demo.sh
```

## License

[MIT](LICENSE)
