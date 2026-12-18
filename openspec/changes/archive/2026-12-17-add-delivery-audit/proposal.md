## Why

Operators cannot easily tell which MPDS deliveries AiiDA has acknowledged or which archives
need attention. A timeout after acceptance or a manual `aiida-mpds-submit` can leave no local
marker, so an audit must distinguish missing confirmation from evidence of remote absence.

## What Changes

- Add `aiida-mpds-check` for one read-only pass over configured parents and bases, including
  processed parents. Show exclusions and avoid counting nested workflows twice.
- Support a single parent with `--parent-pk`, a shorter display with `--problems-only`,
  existing YAML via `--config` and a read-only recovery preview via `--dry-run`.
- Report each calculation by label and PK as `ok`, `NOT OK`, `pending`, or `skipped`. Check
  terminal webhook and parent archive acknowledgements separately. Explain shared archive
  problems once, redact server errors and finish with counts and a deterministic exit code.
- Add an explicit `--send-missing-archives` option for real uploads of eligible, locally
  unconfirmed archives. Respect `send_archive: false`, coordinate with the daemon and reuse
  existing recovery and cleanup. Neither mode sends status webhooks or Telegram messages.
- Document what local acknowledgement means, when retrying might duplicate a remote delivery,
  and how to interpret the report. Cover both modes with tests in isolated storage.

## Capabilities

### New Capabilities

- `delivery-audit` covers discovery, local evidence, reporting and opt-in archive recovery.

### Modified Capabilities

None. There are no existing specifications under `openspec/specs/`.

## Impact

Register the console script in `pyproject.toml` and add a CLI and reusable inspection logic in
`aiida_mpds_monitor`. Share the daemon's selection and locked archive path, preserving its
normal delivery rules. Use existing AiiDA extras, authentication and storage. Update tests
and README. No new dependency, remote lookup, webhook schema, archive format, filter policy
or Telegram changes are proposed.

The approved implementation includes targeted recovery and the initial reporting improvements.
