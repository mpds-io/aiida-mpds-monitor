## Context

The daemon combines discovery with delivery. Its normal query excludes processed parents
and applies time filters in storage. Its dry run omits information needed to explain
exclusions. The archive helper returns the same boolean for an upload and a legitimate
no-op. A separate read-only inspection step and a more precise archive outcome are needed.

## Goals / Non-Goals

- Keep inspection usable without delivery credentials and independent of send operations.
- Share monitor decisions and the archive implementation. Preserve daemon scheduling,
  webhook ordering, `--no-commit` and existing marker meanings.
- Leave manual submission, Telegram, archive contents and the remote protocol unchanged.
  There is no remote reconciliation or guarantee of exactly-once delivery.

## Decisions

### Discover before filtering

Follow the one-shot `notify.py` CLI pattern with `argparse`, an integer exit status,
`load_profile` and `read_config` on the existing monitor configuration. Fail safely on
missing or invalid configuration. Avoid `load_config`, daemon logging setup and polling,
which can write files or mix operational logs into the report.

Query the configured parent types, including processed parents. Apply optional parent PK
and `--period` restrictions to that query using the parent creation time and the same UTC
reference time as the monitor filters. Keep `--problems-only` in the
renderer. Use the same inspection path for preview, enabling writes only when
`--send-missing-archives` is present and `--dry-run` is absent.
Finish query iteration before any recovery commits, as in `scan_and_process`. Use a
single reference time for `get_time_bounds` and apply its inclusive YAML bounds to parent
creation time in memory. Pushing those bounds into the query would hide excluded bases.
Reuse `is_reported_by_caller`, direct WorkChain selection, filter parsing and
`matches_compound_filters`. Share selection predicates where reason reporting needs
more detail. Inspect configured grandchildren with `get_node_status` and
`base_has_ready_children`. Avoid calling the daemon's send loop or `submit_parent`.

A nested type belongs to its reporting caller even when the caller fails a filter. Show
unmatched direct workchains as skipped unless covered as independent configured roots.
When no configured bases exist, use the failed-parent fallback from the specification.
For other parents without candidates, show pending while active or skipped when terminated
with no configured base. A parent with only excluded children cannot trigger recovery.

### Classify observations separately from actions

Keep a typed calculation result and one shared archive assessment per parent. Use the same
classification before and after optional recovery. In order, handle known exclusions,
inspection errors, active bases, missing terminal acknowledgements and then the shared
archive outcome. Keep independent parent details visible when a base already has a webhook
problem. A true archive marker takes precedence over stale errors and changed source data.

For unconfirmed archives use the following decision order.

| Evidence | Decision |
| --- | --- |
| Disabled or failed parent without bases | No archive required. Explain the skip. |
| Active parent or included base | Defer publication. |
| Ready `mpds_archive_recovery` | Verify path and digest with `pending_recovered_archive`. Bypass source checks only. |
| Complete inspection finds no publishable results | No archive required. Explain the skip. |
| Publishable but monitor readiness unmet | Defer active work. Report a terminal strict-stage failure as an unresolved problem. |
| Publishable and ready | Report upload not confirmed or attempt recovery if requested. |

Use `has_publishable_results` over included sources to distinguish empty results from
blocked readiness, including parent-owned CalcJobs and CRYSTAL exclusions. Apply the
daemon's normal any/all selection (`send_archives_all_stages_ready`) and its separate
failed-parent selection. Check publishability for the actual selected sources before
generation. Never broaden selection to get a successful upload. If only unready bases have
results, defer. Preserve strict descendant validation and the existing archive layout.
Propagate inspection failures for audit where helpers currently print warnings or return
empty lists. A partial traversal cannot establish that nothing is publishable.

A stored rejection adds historical context to an outstanding archive. Prefer a validated
HTTP code from the existing list of `{system, message}` records. Otherwise show a short
safe explanation or a generic prior rejection. Strip control characters, redact raw and
encoded credentials and suppress unsafe free text before truncation. Keep helper prints
and verbose logs out of the report. Never infer generation history from an absent marker.

### Recover through the shared archive path

The explicit flag authorizes archive delivery independently of webhook acknowledgement.
Requiring a webhook marker would prevent archive-only recovery after manual submission.
The daemon keeps its current webhook prerequisites. The checker requires terminal work,
never sends webhooks and still reports every unresolved webhook after a successful upload.

Expose distinct uploaded, failed and skipped outcomes from the existing
`generate_and_upload_archive` path while preserving the daemon's boolean contract.
Use `parent_archive_lock(parent.uuid)` once. Refresh persisted marker and recovery state
under the lock for both cooperating callers. The current ordinary success write occurs
after unlock, so a second caller can act on stale information. Persist the archive
acknowledgement inside the lock on HTTP 200 before cleanup and unlock, honoring daemon
`no_commit`. Keep daemon-only completion for legitimate no-ops outside the checker's
success path. A busy lock defers work. A refreshed true marker resolves it without upload.

Reuse `send_archive`, endpoint and key resolution, bid and schema fields,
`ArchiveUploadErrors` without notifications, rejected-copy retention and the existing
single CRYSTAL repair retry. Do not select an excluded base for a new build. If a ready
file's scope cannot be reconciled with current exclusions, skip that recovery and report
the uncertainty instead of sending potentially excluded results. Never rebuild a missing
or changed pending file as a fallback.

Refresh relevant extras after the attempt. CRYSTAL validation can legitimately invalidate
base and aggregate markers for the daemon's next scan. Only set aggregate completion after
successful upload when all required base acknowledgements still hold. Leave unrelated marks
untouched. If a success write fails after HTTP 200, report the local recording failure,
retain recovery material where possible and avoid an immediate retry.

### Count final outcomes

Render calculation rows once with at most one supplementary archive line per parent.
Use a short parent reference for shared problems. Count a failed-parent fallback as one
calculation. Archive notes and recovery decisions do not add calculation counts. A repaired
retry counts once by its final outcome. Count generation or recovery failure as one failed
archive operation even if no POST was possible. A skipped decision adds no upload count.
Apply the exit rules in the specification to final results.

## Risks / Trade-offs

- **Ambiguous delivery** → Explain that timeouts and unmarked manual submissions can lead
  to duplicate uploads. Default to inspection only.
- **Concurrent writers** → The existing filesystem lock coordinates cooperating processes
  sharing the same working directory. Document this boundary and test stale reads and lock
  contention. Independent hosts or uncoordinated manual submissions remain outside it.
- **Large profiles** → Fetch parent identities in stable order and inspect one family at a
  time. Avoid archive inspection for excluded or already confirmed work.
- **Shared code regressions** → Test the daemon alongside the CLI, including no-op,
  strict readiness, failed-parent, recovery, cleanup and no-commit paths.

## Migration Plan

Install the updated package to register the script and restart cooperating daemons to use
the same locking behavior. Existing profiles and YAML need no migration. Rollback restores
the previous package. Existing success records and completed uploads persist.
