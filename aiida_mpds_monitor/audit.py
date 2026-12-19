"""Inspect local delivery evidence, independently of webhook and notification sending."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional

from aiida.orm import QueryBuilder, WorkChainNode

from . import daemon, filters
from .generate_archive import has_publishable_results, unsuccessful_subnodes
from .status import (
    EXTRA_ARCHIVE_PROCESSED, EXTRA_ARCHIVE_RECOVERY, EXTRA_INPROGRESS_SENT,
    EXTRA_PARENT_PROCESSED, EXTRA_VALIDATION, STATUS_EXC, STATUS_WAITING,
    get_child_calculations, get_node_status,
)
from .webhook import ArchiveUploadErrors, EXTRA_ARCHIVE_SERVER_ERRORS

logger = logging.getLogger(__name__)


@dataclass
class Calculation:
    node: WorkChainNode
    status: str
    reason: str = ""
    missing_webhook: bool = False
    failure: str = ""
    archive_issue: bool = False


@dataclass
class Archive:
    status: str
    reason: str
    sources: list[WorkChainNode] = field(default_factory=list)
    recovered: bool = False
    action: str = "skipped"


@dataclass
class Family:
    parent: WorkChainNode
    rows: list[Calculation]
    archive: Optional[Archive] = None
    parent_failure: str = ""


def discover(
    hierarchy: dict, parent_pk: Optional[int], *, window: Optional[tuple[datetime, datetime]] = None,
) -> list[WorkChainNode]:
    """Limit discovery to CLI scope. YAML exclusions stay visible within that scope."""
    query = QueryBuilder()
    conditions = filters.build_parent_query_filters({}, hierarchy.keys())
    if window is not None:
        start, end = window
        conditions["ctime"] = {">=": start, "<=": end}
    if parent_pk is not None:
        conditions["id"] = parent_pk
    query.append(WorkChainNode, filters=conditions, tag="parent")
    # Exhaust the storage transaction before recovery can write any extras.
    return sorted((row[0] for row in query.iterall()), key=lambda node: node.pk)


def failure_reason(node: WorkChainNode, children: list[str]) -> str:
    """Explain a terminal failure without printing arbitrary exception text."""
    # Match the monitor's last-attempt rule. Earlier failed retries can be superseded.
    attempts = get_child_calculations(node, children) if children else []
    last = max(attempts, key=lambda child: child.pk, default=None)
    if last is not None and (last.is_failed or last.is_excepted or last.is_killed):
        source, prefix = last, f"child {last.pk} "
    else:
        source, prefix = node, ""

    if source.is_excepted:
        reason = "excepted"
        # Exception strings can contain credentials and tracebacks. Only emit known hints.
        error = getattr(source, "exception", None)
        missing_output = "FileNotFoundError: object with path `OUTPUT` does not exist"
        if isinstance(error, str) and missing_output in error:
            reason += ", OUTPUT missing"
    elif source.is_killed:
        reason = "killed"
    elif source.is_failed:
        code = getattr(source, "exit_status", None)
        reason = f"exit status {code}" if code else "failed"
    else:
        validation = source.base.extras.get(EXTRA_VALIDATION, None)
        if isinstance(validation, dict) and validation.get("status") == "broken":
            return "failed validation"
        reason = "error status"
    return prefix + reason


def inspect_webhook(node: WorkChainNode, children: list[str]) -> Calculation:
    """Keep the calculation outcome separate from acknowledgement of its status."""
    try:
        status = get_node_status(node, child_types=children)
        if status == STATUS_WAITING or not node.is_terminated:
            return Calculation(node, "pending", f"calculation {node.process_state.value}")
        failure = ""
        if status.startswith(STATUS_EXC) or node.is_failed:
            failure = failure_reason(node, children)
        if node.base.extras.get(EXTRA_PARENT_PROCESSED, False) is True:
            return Calculation(node, "ok", failure=failure)
        reason = "terminal webhook not confirmed"
        if node.base.extras.get(EXTRA_INPROGRESS_SENT, False) is True:
            reason += " (only in-progress acknowledged)"
        return Calculation(node, "NOT OK", reason, missing_webhook=True, failure=failure)
    except Exception:
        return Calculation(node, "NOT OK", "webhook or state inspection failed")


def previous_rejection(parent: WorkChainNode) -> str:
    """Only emit allowlisted details. Stored server text can contain arbitrary secrets."""
    records = parent.base.extras.get(EXTRA_ARCHIVE_SERVER_ERRORS, [])
    if not isinstance(records, list):
        return ""
    for record in reversed(records):
        message = record.get("message") if isinstance(record, dict) else None
        if not isinstance(message, str) or not message.strip():
            continue
        match = re.search(r"\bHTTP\s+([1-5]\d{2})\b", message, re.I)
        detail = f" HTTP {match[1]}" if match else ""
        if "found not a finished output" in message.lower():
            detail += " (unfinished CRYSTAL output)"
        elif "token has expired" in message.lower():
            detail += " (expired token)"
        return f", previous rejection{detail}"
    return ""


class Audit:
    """Freeze the monitor's filter settings and time bounds for one scan."""

    def __init__(self, config: dict, *, period: Optional[int] = None) -> None:
        self.config = config
        self.hierarchy = config["workchain_hierarchy"]
        daemon.validate_hierarchy(self.hierarchy)
        for option in (
            "send_webhook", "send_archive", "send_archives_all_stages_ready",
            "archive_keep", "archive_keep_errors",
        ):
            if option in config and type(config[option]) is not bool:
                raise ValueError(f"{option} must be boolean")
        now = datetime.now(timezone.utc)
        self.window = (now - timedelta(days=period), now) if period is not None else None
        self.after, self.before = filters.get_time_bounds(config, now)
        options = config.get("monitor_filters") or {}
        self.date_start, _ = filters.get_time_bounds(
            {"monitor_filters": {"created_after": options.get("created_after")}}, now,
        )
        self.counts = filters.get_allowed_element_counts(config)
        self.minimum = filters.get_element_count_greater_than(config)
        self.compounds = filters.get_allowed_compounds(config)
        self.elements, self.mode = filters.get_element_filter(config)

    def time_exclusion(self, parent: WorkChainNode) -> str:
        if self.after and parent.ctime < self.after:
            if self.date_start and parent.ctime < self.date_start:
                return "created before configured start date"
            return "exceeds maximum age"
        if self.before and parent.ctime > self.before:
            return "created after configured end date"
        return ""

    def label_exclusion(self, label: str) -> str:
        if not label or not label.strip():
            return "empty label"
        if not filters.matches_element_count(label, self.counts, self.minimum):
            return "excluded by element count filter"
        if not filters.matches_compound_filters(label, allowed_compounds=self.compounds):
            return "excluded by compound filter"
        if not filters.matches_compound_filters(
            label, selected_elements=self.elements, elements_match=self.mode,
        ):
            return "excluded by element filter"
        return ""

    def inspect_archive(
        self, parent: WorkChainNode, bases: list[WorkChainNode], broken: bool, excluded: bool,
    ) -> Archive:
        extras = parent.base.extras
        if not self.config.get("send_archive", True):
            return Archive("skipped", "archiving disabled")
        marker = extras.get(EXTRA_ARCHIVE_PROCESSED, False)
        if marker is True:
            return Archive("ok", "already confirmed")
        if marker is not False:
            return Archive("NOT OK", "invalid archive marker, upload not confirmed")
        if not parent.is_terminated:
            return Archive("pending", "parent still active")
        if any(not base.is_terminated for base in bases):
            return Archive("pending", "base still active")

        pending = extras.get(EXTRA_ARCHIVE_RECOVERY, None)
        if isinstance(pending, dict) and pending.get("status") == "ready":
            from .crystal_recovery import pending_recovered_archive

            # The recovery record has no manifest identifying excluded siblings.
            if excluded:
                return Archive("NOT OK", "cannot verify recovered file excludes skipped bases")
            try:
                pending_recovered_archive(parent)
            except Exception:
                return Archive("NOT OK", "recovered file missing, changed or invalid")
            return Archive("NOT OK", "upload not confirmed, recovered file ready", bases, True)

        strict = self.config.get("send_archives_all_stages_ready", False)
        sources = bases if broken else daemon.select_archive_bases(
            bases, self.hierarchy[parent.process_label], strict, strict=True,
        )
        blockers = unsuccessful_subnodes(bases) if strict or not sources else []
        if any(not stage.is_terminated for stage in blockers):
            return Archive("pending", "calculation stage still active")
        if not has_publishable_results(parent, bases, strict=True):
            return Archive("skipped", "no publishable successful results")
        if strict and blockers:
            return Archive("NOT OK", "required stage unsuccessful, upload not confirmed")
        if not sources:
            return Archive("pending", "no configured stage ready")
        if len(sources) < len(bases) and not has_publishable_results(parent, sources, strict=True):
            return Archive("pending", "publishable results only in unready bases")
        return Archive("NOT OK", "upload not confirmed", sources)

    def recover(self, parent: WorkChainNode, archive: Archive) -> Archive:
        try:
            result = daemon.publish_archive(
                parent, archive.sources, self.config, logger, ArchiveUploadErrors(),
                expected_recovery=archive.recovered,
            )
        except Exception:
            return Archive("NOT OK", "archive recovery failed", action="failed")
        if result.status == "uploaded":
            return Archive("ok", result.reason, action="uploaded")
        if result.status == "failed":
            return Archive("NOT OK", result.reason, action="failed")
        status = {"confirmed": "ok", "unnecessary": "skipped", "deferred": "pending"}
        return Archive(status[result.status], result.reason)

    def inspect(self, parent: WorkChainNode, *, send: bool = False) -> Family:
        """Process each configured base once and attach one shared archive decision."""
        children = self.hierarchy[parent.process_label]
        time_reason = self.time_exclusion(parent)
        broken = parent.is_failed or parent.is_excepted or parent.is_killed
        rows = []
        bases = []
        candidates = 0
        for node in sorted(parent.called, key=lambda child: child.pk):
            if not isinstance(node, WorkChainNode):
                continue
            if node.process_label not in children:
                if node.process_label not in self.hierarchy:
                    rows.append(Calculation(node, "skipped", "workchain hierarchy mismatch"))
                continue
            candidates += 1
            reason = time_reason or self.label_exclusion(node.label)
            if reason:
                rows.append(Calculation(node, "skipped", reason))
            else:
                bases.append(node)

        if not candidates:
            reason = time_reason or (self.label_exclusion(parent.label) if broken else "")
            if reason:
                rows.append(Calculation(parent, "skipped", reason))
            elif broken:
                rows.append(inspect_webhook(parent, []))
            elif parent.is_terminated:
                rows.append(Calculation(parent, "skipped", "no configured base workchains"))
            else:
                rows.append(Calculation(parent, "pending", "parent still active"))
        if not bases:
            return Family(parent, rows)

        checks = [inspect_webhook(base, children[base.process_label]) for base in bases]
        try:
            if any(row.status == "NOT OK" and not row.missing_webhook for row in checks):
                archive = Archive("NOT OK", "base inspection failed")
            else:
                archive = self.inspect_archive(parent, bases, broken, excluded=bool(rows))
            if archive.status == "NOT OK":
                archive.reason += previous_rejection(parent)
        except Exception:
            archive = Archive("NOT OK", "archive inspection failed, upload not confirmed")

        if send and archive.sources:
            archive = self.recover(parent, archive)
            # CRYSTAL repair can invalidate a previously acknowledged base on either outcome.
            checks = [inspect_webhook(base, children[base.process_label]) for base in bases]
            if archive.action == "uploaded" and all(row.status == "ok" for row in checks):
                try:
                    parent.base.extras.set(EXTRA_PARENT_PROCESSED, True)
                except Exception:
                    archive.reason += ", aggregate marker write failed"

        for row in checks:
            if row.status == "ok" and archive.status in ("pending", "NOT OK"):
                row.status = archive.status
                row.archive_issue = True
                row.reason = f"see archive for parent {parent.pk}"
        return Family(
            parent, sorted(rows + checks, key=lambda row: row.node.pk), archive,
            parent_failure=failure_reason(parent, []) if broken else "",
        )
