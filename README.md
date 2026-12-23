# Redproof

**Undo the change. Does any test notice?**

AI writes code, and the tests for it, faster than anyone can review. The tests are green. But were they ever
going to be red? Redproof puts the old code back, piece by piece, and runs your tests to find out.

![A green test run, then Redproof showing that the fix can be undone without any test noticing](docs/demo.svg)

- **No AI, no API key, no account.** It only runs your own tests.
- **Python, JavaScript, TypeScript, Go and Rust** are checked statement by statement. Other languages are checked one
  changed block at a time, and the report says when that is too coarse to tell.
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

It leaves one comment and keeps it up to date ([see a live example](https://github.com/TakshPatel5821/redproof/pull/3)).
It never blocks a merge unless you set `strict: true`. For a project in a subfolder, set `working-directory`.

## Use it before you commit

```bash
pip install git+https://github.com/TakshPatel5821/redproof
redproof --test "pytest -q"
```

This checks your uncommitted work against the main branch. Run `git add` on new files first.
Coding agents can run it too: ask yours to keep going until `redproof --strict` passes.

If your full test suite is slow, give Redproof something quicker to try first. It runs the full suite only when the
quick one notices nothing. `{tests}` stands for the test files in the change:

```bash
redproof --first "pytest -q {tests}" --test "pytest -q"
```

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
| Undo each piece, one at a time | The exact functions, lines and parts of an `if` that nobody tests |

**Flaky tests** are the hard part, because a random failure looks like a test noticing something. So a failure counts
only if it happens twice, and the report says when one did not. With a test that fails 10% of the time, that brought
the untested lines wrongly called tested down from 8% to 1 in 340.

**Code that does not build** proves nothing either. In TypeScript, Go and Rust, some lines cannot simply be removed. Then
Redproof makes the program crash in that place instead. That shows whether a test reaches the line, not whether it
checks the result.

## Does it work?

**On known bugs.** I turned 14 real bugs from [QuixBugs](https://github.com/jkoppel/QuixBugs) into 42 pull requests.
Every one is green in normal CI.

| Pull request | Correctly reported |
|---|---:|
| The fix, with tests that catch the bug | 14 of 14 accepted |
| The same fix, with tests that never touch the bug | 14 of 14 flagged |
| The bug put back, and the tests that catch it deleted | 14 of 14 flagged |

These are small Python programs, and the scenarios are the ones Redproof is designed for. It shows that the method works,
not how often real pull requests have these problems. The other 17 programs with test data did not have the right
mix of passing and failing cases to build all three. Reproduce it with [bench/quixbugs.py](bench/quixbugs.py).

**On my own code.** An early version of [Auto-Apply-AI](https://github.com/TakshPatel5821/Auto-Apply-AI) used
AI to write cover letters, with a guard against invented facts. The guard had its own tests. Redproof showed that it
could be disconnected from the app with every test still green. (That code has since been replaced.)

```
❌ Undo each piece: does a test notice?  11 of 20 noticed

src/lib/automation/resume-tailor.ts:54  const h1 = await findHallucinations(tailored.coverLetter);
```

## Limits

- **"Not proven" is not "wrong".** A pure refactor should pass on the old code. Redproof reports facts; you judge.
- **"Proven" is not "correct".** It means the tests depend on the change, not that the tests are right.
- **It costs test runs:** up to about 90 by default, though a run that notices something can stop early. For slow
  suites, use `--first` or lower `--max-probes`.
- **It looks at code only.** Changed SQL, YAML and other files are listed as not checked.
- **It runs the code in the pull request**, like any test job. Use the `pull_request` trigger, never
  `pull_request_target`. Pull requests from forks get the job summary instead of a comment.
- Projects that need a build step should pass it as `--setup`. Windows is not supported yet.

## How it compares

- **Coverage** says a line ran. Redproof says a test would fail without it.
- **Mutation testing** is the closest relative. It makes small artificial edits, and some tools can limit them to
  changed lines. Redproof starts from the one edit you know is meaningful, the real old code. It also runs your old
  tests on the new code, which catches weakened tests, and it works with whatever command runs your tests.
- **Other tools that put the old code back,** such as
  [delivery-verifier](https://github.com/clean99/delivery-verifier), check the change as a whole. Redproof also goes
  piece by piece, so it can name the untested lines inside a change that is otherwise tested.
- **AI reviewers** give an opinion about the code. Redproof gives a result from running it. They work well together.

## Try the demo

```bash
git clone https://github.com/TakshPatel5821/redproof && cd redproof
pip install pytest
sh examples/demo.sh
```

## Help wanted

Did Redproof give a wrong answer? [Tell me](https://github.com/TakshPatel5821/redproof/issues/new/choose). That is the
most useful thing you can do. [CONTRIBUTING.md](CONTRIBUTING.md) explains how the code is laid out.

## License

[MIT](LICENSE)
