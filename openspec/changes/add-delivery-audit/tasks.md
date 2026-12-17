## 1. CLI and discovery

- [x] 1.1 Register `aiida-mpds-check` in `pyproject.toml` and add a one-shot CLI with `--send-missing-archives`, read-only configuration loading and profile setup. Verify help, default mode and sanitized exit 2 on invalid configuration or unavailable profile.
- [x] 1.2 Discover all configured parent types, including processed parents. Test query exhaustion before writes, nested-root ownership, configured direct children, mismatches and failed parents without bases.
- [x] 1.3 Reuse time and formula filters while retaining exclusion reasons. Test inclusive dates, rolling age, element counts, compounds, element matching, blank labels and mixed included and excluded siblings.

## 2. Inspection and report

- [x] 2.1 Implement reusable base classification with the configured grandchild status helpers. Unit-test terminal success and failure, waiting-only marks, nonterminal states and a processed parent with an unmarked base.
- [x] 2.2 Assess parent archive state once per family using existing readiness, publishability and pending-file checks. Test disabled, empty, deferred, strict, failed-parent, parent-owned result, ready recovery and inspection-error cases.
- [x] 2.3 Render concise calculation rows, shared archive details, final counts and exit codes. Assert exact output for confirmed, missing, pending, skipped, empty and mixed scans, including exit 0 for pending and skipped alone.
- [x] 2.4 Sanitize stored server errors and diagnostics and isolate noisy helper output. Capture stdout and stderr to verify useful HTTP details survive without raw or encoded credentials, multiline payloads or tracebacks.

## 3. Opt-in archive recovery

- [x] 3.1 Expose distinct outcomes from the existing daemon archive path. Test that disabled, deferred, locked and empty cases cannot be mistaken for uploads, and preserve daemon boolean and no-commit behavior.
- [x] 3.2 Refresh persisted parent state inside the shared lock and record successful publication before unlocking. Simulate a competing daemon, a stale marker and a failed marker write. Verify no duplicate POST and no false local confirmation.
- [x] 3.3 Connect the explicit flag to eligible parents only. With mocked generation and HTTP, verify selected bases, authentication, upload fields, no override of disabled archives, and no webhook or Telegram calls.
- [x] 3.4 Preserve error tracking, retention, cleanup and CRYSTAL recovery. Test rejection, timeout, generation failure, one repair retry, verified reuse, changed or missing files and exclusions. Verify failed attempts retain artifacts and exit 1.
- [x] 3.5 Refresh final classifications and aggregate completion after recovery. Test successful upload counts, cleared errors, an unconfirmed or invalidated webhook remaining `NOT OK`, and a second invocation skipping the acknowledged archive.

## 4. Regression coverage and documentation

- [x] 4.1 Exercise the default CLI with isolated AiiDA storage and mocked external calls. Fail on any HTTP, notification, archive generation, repair, lock creation or database mutation. Compare extras and files before and after the scan.
- [x] 4.2 Run integration-style CLI tests with the temporary AiiDA fixture, mocked archive generation and HTTP. Assert persisted success and failure states, final summaries and exit statuses across multiple parents.
- [x] 4.3 Document both commands in README with report examples, local-only acknowledgement, timeout and manual submission ambiguity, duplicate risk, lock scope, disabled archives and exit codes. Check examples against captured CLI output.
- [x] 4.4 Run the full repository suite with `python -m pytest`, fix regressions and rerun until green. Revalidate with `openspec validate add-delivery-audit --strict`.

## Verification notes

The full suite still has baseline failures. Before and after this change, collection stopped
because `tests/test_cleanup_nodes.py` imports the absent `cleanup_nodes` module. Excluding that
file exposed two existing trailing-newline failures in
`test_monitor_without_overdue_calculations_sends_statistics` for `0-None` and `1-None`.
With the missing module and those two cases excluded, 509 tests passed, including 41 new
tests. Strict OpenSpec validation and Ruff checks on the changed Python files passed.
The installed console script also ran a read-only audit and preview on an isolated SQLite
profile. All archive POSTs in recovery tests were mocked.
