# Contributing

## Development setup

```bash
git clone https://github.com/lzrhzhu/Lithe-cli.git
cd Lithe-cli
python -m venv .venv
# Windows PowerShell: .venv\Scripts\Activate.ps1   POSIX: source .venv/bin/activate
pip install -e ".[dev]"
```

`.[dev]` adds pytest, pytest-cov, ruff and mypy. Python 3.10 is the floor —
CI runs 3.10 through 3.13 on Linux and Windows, so avoid syntax newer than
3.10 (the `from __future__ import annotations` every module starts with is
what keeps the annotations free).

`lithe-cli` tracks the `lithe` agent kernel. The dependency floor in
`pyproject.toml` (`lithe>=0.2.2`) is the lowest kernel the CLI's safety copy
has been verified against — never lower it to "make install work". When the
floor moves, **the kernel ships first**: a floor naming a kernel version
that is not on PyPI yet makes `pip install lithe-cli` unresolvable (the
release gate's `--smoke-install` exists for exactly that case).

## Checks

Run all of these before pushing; CI runs the same checks (the test step
with `--cov-fail-under`, the release gate on one matrix cell only):

```bash
python -m pytest -q
ruff check .
mypy
python scripts/check_release.py --distribution lithe-cli --package lithe_cli --smoke-install --smoke-entrypoint lithe --smoke-import lithe_cli.ttui --smoke-import lithe_cli.workbench
```

`ruff format` is not used — keep to the style you see in the file you edit.
The lint rule set is `E4, E7, E9, F, B, UP, ASYNC` and `mypy` is configured
in `pyproject.toml`; both must come back clean.

## Test conventions

- **Offline only.** No test touches the network, the real `$LITHE_HOME`, or
  the host clipboard. Anything that reads profiles or writes under the home
  gets `monkeypatch.setenv("LITHE_HOME", str(tmp_path / "home"))`.
- **Scripted transport.** `tests/conftest.py` has `scripted_transport(responses)`
  (canned model turns replayed through the kernel's `LLMTransport` seam) and
  `make_config(tmp_path, responses)` / the per-file `_wb(tmp_path, responses)`
  helpers that bind a `Config` to temp store and workspace dirs.
- **Headless Textual.** The TUI is driven with `App.run_test()` pilots
  (`async with app.run_test() as pilot: ...`); the pure builders and
  `TuiState` event folding have direct unit tests.
- **Patch at the seam.** Network fetches are faked by monkeypatching
  `lithe_cli.workbench.fetch_models_for`; nothing else should need a
  double.
- **Style.** Test names say what holds (`test_x_when_y`); a non-obvious
  setup gets a short docstring with the *why*. User-facing strings are
  Chinese, code comments and docstrings English — same as the package.

## Commit style

- Releases: one line, `Release X.Y.Z: <what changed, separated by ;>`.
- Everything else: a plain descriptive line in the imperative
  (`Fix width-dependent CI failure in resumed-subagent test`).
- `CHANGELOG.md`: one section per release, `## X.Y.Z (YYYY-MM-DD)`, with a
  bullet per change — the **why** of a change belongs there and in the
  docstring, not in the commit.

## Release flow

1. Bump `__version__` in `lithe_cli/__init__.py` (the single source of
   truth — the build reads it).
2. Write the CHANGELOG section for the new version, dated.
3. Commit (`Release X.Y.Z: ...`) and push.
4. Tag and push: `git tag -a vX.Y.Z -m "Release X.Y.Z"` → `git push origin vX.Y.Z`.
   The **Publish to PyPI** workflow builds the sdist and wheel,
   smoke-installs the wheel into a scratch venv, checks the tag against
   `__version__` (`--expect-tag`), and uploads.
5. PyPI never reuses a version number (nor a file name): a bad release
   cannot be re-uploaded under the same version — bump to the next patch
   and move on (see 0.3.0 / 0.3.1 in the CHANGELOG).
