# Test progress heartbeat (reference for change-test-loop)

No one waits on a silent test run. Every pytest run in a repo you work on prints one line at least every 60 s:

    [progress 13:34:06 KST] 1234/5400 22.9% | pass 1200 fail 3 skip 31 | 12m10s elapsed, ETA ~35m (history) | running tests/test_x.py::test_y 95s | slowest tests/test_z.py::test_w 210s

and rewrites `.pytest_progress.json` with the same numbers so a monitor can read it without parsing logs. The fleet repo itself runs this (`tests/plugins/fleet_pytest_progress.py`).

## When to use

- You add or touch a pytest suite in any repo that does not yet print `[progress ` lines.
- You launch a long run (more than ~1 min). Run it in the background with output to a log, then tell the operator `tail -f <log>` and report progress yourself every few minutes.
- A wrapper runs the suite with `capture_output=True` (a silent run): stream it instead.

## Install in a repo (pytest)

1. Copy `../templates/fleet_pytest_progress.py` to `tests/plugins/` and `../templates/test_pytest_progress.py` to `tests/`.
2. In `pytest.ini` (or `[tool.pytest.ini_options]`): `addopts = ... -p fleet_pytest_progress` and `pythonpath = tests/plugins`. `-p` is resolved before conftest loads, so `pythonpath` is what lets a bare `pytest` find it with PYTHONPATH unset.
3. Git-ignore `.pytest_progress.json`, `.pytest_progress.*.json` (each run's own copy while it runs, so two runs in one checkout do not overwrite each other), `.pytest_durations.json`, `.pytest_durations.json.lock` and `.pytest_durations.caps.json`.
4. Run `pytest tests/test_pytest_progress.py`, then break each guarded thing once (drop the addopts line, set the interval above 60, trust a <80% history) and confirm the matching test fails.
5. Other runners (jest, go test -json, cargo nextest): same contract through that runner's hooks, and say which.

## Contract (what the plugin guarantees)

- A line every `STEADFASTE_PROGRESS_INTERVAL` s (default 60), written to a dup of the real stderr fd taken at import. pytest's fd capture otherwise swallows ticks during a test, so they would appear only between tests.
- ETA from per-test durations of the previous run (`.pytest_durations.json`, saved at the end of every run, failures included). History is used only when it covers at least 80% of this run's tests; otherwise a plain rate, labelled `rate, no history`. A partial earlier run never yields a bogus ETA.
- A pytest run nested inside a test (`STEADFASTE_PROGRESS_ACTIVE` inherited) stays silent and writes nothing, so it cannot clobber the outer run's files.
- `STEADFASTE_PROGRESS_FILE` / `STEADFASTE_PROGRESS_HISTORY` relocate the two files (tests use this).

## Resource guard (do not saturate the host)

Each tick carries `load <1-min load>/<cpus>cpu rss <MB>` and, above `STEADFASTE_MAX_LOAD_FRACTION` (default 0.9) of the CPUs, `HOST SATURATED`; `.pytest_progress.json` has `resources` and `host_saturated`. `rss` is pytest's own peak, not its children's. Keep xdist workers to at most half the cores, run with `nice -n 10`, cap BLAS/torch threads, reap spawned processes, and mark memory-hungry tests slow.

## Pitfalls

- Wrappers: `subprocess.run(..., capture_output=True)` around pytest is a silent run. Use `Popen(stdout=PIPE, stderr=STDOUT)`, print each line live, and keep the lines for summary parsing.
- A test over ~60 s gets `@pytest.mark.slow` with a one-line reason, and the default suite deselects it (`-m "not slow"`), so the default run stays quick.
- A docstring claiming a run takes "~N min" goes stale; measure it (the second run's ETA is the measurement) or delete it.
- Do not set PYTHONPATH to reach the plugin; use `pythonpath` in the config.

## Verify

Run the suite once in the background (`> run.log 2>&1 &`), show the minute-by-minute `[progress` lines from the log, run it again and show the ETA now says `(history)`. Report failures with the exact error.
