# delivery-audit Specification

## Purpose
Help operators check local acknowledgements for MPDS deliveries and explicitly retry eligible
parent archives whose delivery AiiDA has not confirmed.

## Requirements

### Requirement: Read-only local audit by default

`aiida-mpds-check` SHALL perform one audit of the configured AiiDA profile. Without
`--send-missing-archives` it MUST make no network requests, change no database records or
extras, and create, modify or delete no configuration, lock or archive files. Neither mode
SHALL send status webhooks, send Telegram messages or query MPDS for delivery state.

#### Scenario: An eligible archive is missing its marker
- **WHEN** the default command encounters a ready archive without local confirmation
- **THEN** it reports the finding without generating, repairing, uploading or marking anything
- **AND** all extras, including stored errors and recovery records, remain unchanged

#### Scenario: A request timed out or a manual submission left no marker
- **WHEN** a required acknowledgement is missing
- **THEN** the report says "not confirmed" and makes no claim that MPDS lacks the result
- **AND** help and README explain local acknowledgement, these examples and the risk of duplicate delivery on retry

### Requirement: Targeted inspection and recovery preview

The checker SHALL support an existing YAML file via `--config`, targeted selection via
`--parent-pk` and a read-only preview via `--dry-run`. `--problems-only` SHALL affect
display alone. The report SHALL identify local evidence and distinguish unconfirmed
terminal webhooks from outstanding parent archives.

#### Scenario: Limit discovery to recent calculations
- **WHEN** the user supplies `-p 30` or `--period 30`
- **THEN** only parents created between 30 days before the UTC scan time and that scan time, inclusive, are considered for reporting, totals, preview and recovery
- **AND** configured filters still apply within the window and suggested preview commands retain the period
- **AND** a targeted PK outside the window returns 2 without uploading

#### Scenario: Invalid period
- **WHEN** the period is not a positive whole number of days
- **THEN** reject the command with exit 2 before loading the profile or attempting recovery

#### Scenario: Preview before retrying one parent
- **WHEN** the user supplies a parent PK, `--send-missing-archives` and `--dry-run`
- **THEN** show the destination host, duplicate risk and which archive would be uploaded or skipped
- **AND** inspect only that parent under normal filters and perform no recovery side effects

#### Scenario: A requested PK falls outside the configured roots
- **WHEN** the PK does not identify a configured parent
- **THEN** return 2 without uploading or falling back to a full scan

#### Scenario: Shorter display
- **WHEN** the user passes `--problems-only`
- **THEN** hide successful calculation rows, preserve counts and selection, and show recovery outcomes
- **AND** the read-only audit lists the eligible archive count and suggests a scoped preview when applicable

#### Scenario: Display a single summary category
- **WHEN** the user supplies `-s` or `--status` with `ok`, `not-ok`, `pending`, `skipped` or `failed`
- **THEN** show only calculation rows counted in that category and include relevant archive reasons inline
- **AND** `successful` selects the subset of `ok` without calculation failures
- **AND** show the matching count while preserving the full summary, exit status and recovery scope

#### Scenario: Display an archive recovery outcome
- **WHEN** the user selects `uploaded` or `upload-failed`
- **THEN** show only matching parent archive actions from the current invocation
- **AND** read-only audits and previews have no matching archive actions

### Requirement: Monitor scope and exclusions

The audit SHALL include all configured parent workchain types regardless of processing marks.
It SHALL use the monitor's hierarchy, nested-root ownership, time bounds, compound and element
filters, process states and configured grandchild types. Each relevant base SHALL appear once.
Excluded items MUST have a reason and MUST NOT be selected for recovery.

#### Scenario: A processed parent contains a nested monitored root
- **WHEN** a caller reports a base whose type is also configured as a root
- **THEN** the audit checks that base under the caller only, even when the caller is processed

#### Scenario: Excluded items remain visible
- **WHEN** a parent falls outside the creation dates or age limit, or a base fails a compound, element or element-count filter
- **THEN** affected bases are `skipped` with the applicable filter reason
- **AND** an excluded parent with no bases is shown by its own label and PK

#### Scenario: Blank label or unexpected child type
- **WHEN** a base has a blank label or a direct child workchain falls outside the configured hierarchy
- **THEN** report `skipped` with the empty-label or hierarchy reason and use `(label not set)` for a blank label
- **AND** ordinary CalcJobs used for archive contents do not become separate webhook rows

#### Scenario: A failed parent spawned no configured bases
- **WHEN** a failed, excepted or killed parent has no configured base candidates before filtering
- **THEN** apply label and filter checks to the parent and use its own label, PK and `webhook_parent_processed` for the terminal webhook
- **AND** no archive is required and filtering out existing bases never triggers this fallback

### Requirement: Separate terminal and archive acknowledgements

An included base SHALL be `ok` only if terminal, its own `webhook_parent_processed=True`
records terminal HTTP 200 or 409 acknowledgement, and its parent's archive stage is complete
or legitimately inapplicable. The parent's aggregate `webhook_parent_processed` MUST NOT
stand in for any base marker. The audit SHALL report delivery independently of whether a
calculation succeeded scientifically.

#### Scenario: Both stages are confirmed
- **WHEN** terminal base NaCl with PK 42 has its terminal marker and its parent has `webhook_archive_processed=True`
- **THEN** print exactly `NaCl - 42 - ok`, even if a stale server error remains

#### Scenario: Acknowledged calculation failure
- **WHEN** a terminal base or its latest configured child failed, was killed or excepted, or CRYSTAL validation marked the base broken
- **THEN** show `calculation FAILED` with a brief reason and the independent delivery status, including under `--problems-only`
- **AND** identify the failed child PK when applicable and report a failed parent separately without duplicating calculation counts
- **AND** a later successful child retry supersedes an earlier failure

#### Scenario: Missing terminal acknowledgement under a processed parent
- **WHEN** a terminal base lacks a true final marker even though both parent markers are true
- **THEN** print its label and PK with `NOT OK - terminal webhook not confirmed`

#### Scenario: Waiting acknowledgement alone
- **WHEN** a terminal base has only `webhook_inprogress_sent=True`
- **THEN** report `NOT OK` with terminal webhook not confirmed and only in-progress acknowledged

#### Scenario: Work is still active
- **WHEN** a base is running, waiting or otherwise nonterminal
- **THEN** report `pending` with its state regardless of an in-progress acknowledgement

### Requirement: Evidence for the parent archive stage

The audit SHALL treat `webhook_archive_processed=True` as completed processing, which can
include legitimate non-publication. For an absent or false marker it SHALL distinguish
deferred work, non-applicability, inspection errors and outstanding delivery. Archive detail
SHALL identify the parent once, preserving any separate base webhook problems.

#### Scenario: Confirmed webhooks but missing required archive
- **WHEN** two acknowledged terminal bases share a terminated, ready parent with publishable results and no archive acknowledgement
- **THEN** both are `NOT OK` with a short reference to their parent
- **AND** one parent line says `archive: upload not confirmed` without attributing a webhook failure

#### Scenario: Publication is deferred
- **WHEN** an archive is required but the parent or another selected base is active, or stage readiness is temporarily unmet
- **THEN** acknowledged bases are `pending` with the specific blocker and no upload occurs

#### Scenario: A required stage has definitively failed
- **WHEN** strict readiness is enabled, publishable results exist, and a required stage failed with no work still active or recovered archive ready
- **THEN** report the permanent blocker as `NOT OK` and do not attempt an upload

#### Scenario: No archive is required
- **WHEN** `send_archive: false` applies or complete inspection of terminated work finds no successful publishable results and no ready recovery
- **THEN** report the archive as skipped with the reason, without generating, uploading or setting success extras
- **AND** an acknowledged terminal base can be `ok`, while an unacknowledged terminal base remains `NOT OK`

#### Scenario: Server rejection recorded locally
- **WHEN** an outstanding archive has `monitor_archive_server_errors` records for several systems
- **THEN** show a single brief sanitized prior rejection with HTTP status or safe explanation
- **AND** never infer a past generation failure or server rejection from an absent marker alone

#### Scenario: Inspection fails for one parent
- **WHEN** required hierarchy, marker, recovery file or result inspection fails
- **THEN** report affected delivery as `NOT OK` with the inspection reason, avoid upload for that parent and continue with other parents
- **AND** inaccessible results do not count as an empty publication

### Requirement: Explicit archive recovery

Only `--send-missing-archives` SHALL enable real archive generation and upload. Recovery
SHALL respect monitor eligibility, termination, readiness, publishability and recovery rules.
It MUST use the existing authentication, upload fields, per-parent coordination, CRYSTAL
handling and retention settings. It SHALL report each recovery decision as uploaded, failed
or skipped with a short reason. Only successful uploads SHALL create success marks.

#### Scenario: Mixed eligibility and a missing webhook
- **WHEN** recovery finds one ready, terminated parent with eligible bases and no archive marker among filtered, disabled or deferred parents
- **THEN** only the eligible parent is uploaded, once for its selected bases, excluding skipped bases
- **AND** a missing terminal webhook marker alone does not block this upload or get repaired by it

#### Scenario: Acknowledged or concurrently processed archive
- **WHEN** the archive marker is already true, becomes true before locked processing, or another local monitor holds the parent lock
- **THEN** skip generation and upload with the reason, never count a new upload and respect the latest confirmation
- **AND** lock contention alone defers the archive as pending

#### Scenario: Successful upload
- **WHEN** the archive endpoint returns HTTP 200
- **THEN** record `webhook_archive_processed=True` before releasing the parent lock, apply normal recovery and error cleanup, and honor `archive_keep` and `archive_keep_errors`
- **AND** set aggregate completion only if all required terminal webhooks are confirmed, never synthesize base acknowledgements, and count one uploaded archive
- **AND** recompute the final rows so a resolved archive problem alone no longer causes exit 1

#### Scenario: Upload failure or timeout
- **WHEN** the final upload fails or times out
- **THEN** leave the archive pending for retry without marking success, retain its file and applicable recovery artifacts, report failure and exit 1
- **AND** count one failed parent archive and avoid claiming remote absence

#### Scenario: Generation cannot complete
- **WHEN** requested generation raises an error or yields no archive
- **THEN** report generation failed, make no upload, write no success mark, count one failed recovery and exit 1

#### Scenario: CRYSTAL recovery and later retry
- **WHEN** the existing qualifying HTTP 422 response triggers CRYSTAL recovery
- **THEN** preserve validation and marker corrections and allow at most one immediate cleaned retry, counting the final parent outcome once
- **AND** any invalidated base acknowledgement remains unconfirmed for the daemon to handle
- **AND** a later eligible retry uses the verified ready file without rebuilding or requiring source readiness or publishability, refusing a missing or altered file

### Requirement: Compact report and predictable exit status

The command SHALL print one line per calculation using `<label> - <pk> - ok` or
`<label> - <pk> - <NOT OK|pending|skipped> - <short reason>`. For failed calculations the
row SHALL insert `calculation FAILED (<reason>) - delivery ` before the delivery status.
The summary SHALL count failed calculations independently of delivery counts and exit codes.
Shared archive details SHALL
use the parent label or `(parent label not set)`, parent PK and an `archive:` reason.
The summary SHALL count each calculation once after recovery, excluding supplementary parent
lines, and count uploaded and failed archives once per parent.

#### Scenario: Safe output
- **WHEN** stored errors, labels or exceptions contain credentials, control characters or verbose data
- **THEN** keep rows single-line, redact secrets and omit payloads, raw responses, tracebacks and debug structures from normal output

#### Scenario: Only pending and skipped items
- **WHEN** one calculation is pending and one skipped with no failures
- **THEN** end with `Summary: 0 ok, 0 NOT OK, 1 pending, 1 skipped; archives uploaded: 0; archive uploads failed: 0` and exit 0

#### Scenario: Completed audit
- **WHEN** the audit completes
- **THEN** exit 1 for any unresolved `NOT OK` or failed requested recovery, otherwise exit 0 including for an empty scan

#### Scenario: Fatal failure
- **WHEN** configuration, profile loading or another fatal error prevents the audit
- **THEN** exit 2 with a short sanitized diagnostic and do not present a successful summary
