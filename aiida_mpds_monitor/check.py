"""One-shot MPDS delivery audit and opt-in archive recovery."""

from __future__ import annotations

import argparse
import logging
import os
import re
import shlex
import sys
from collections import Counter
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Iterator, Optional, Sequence
from urllib.parse import quote, quote_plus, urlsplit

from aiida import load_profile

from . import audit
from .config import DEFAULT_CONFIG_PATH, read_config, resolve_archive_upload_url
from .daemon import is_reported_by_caller

logger = logging.getLogger(__name__)

DELIVERY_STATUSES = {"ok": "ok", "not-ok": "NOT OK", "pending": "pending", "skipped": "skipped"}
ARCHIVE_ACTIONS = {"uploaded": "uploaded", "upload-failed": "failed"}


def status_name(value: str) -> str:
    """Accept the short CLI names and the labels printed in the summary."""
    name = "-".join(value.lower().replace("_", " ").split())
    return {
        "failed-calculations": "failed",
        "archives-uploaded": "uploaded",
        "archive-uploads-failed": "upload-failed",
    }.get(name, name)


def matches_calculation(row: audit.Calculation, status: str) -> bool:
    if status == "failed":
        return bool(row.failure)
    if status == "successful":
        return row.status == "ok" and not row.failure
    return row.status == DELIVERY_STATUSES.get(status)


@contextmanager
def quiet_helpers() -> Iterator[None]:
    """Legacy archive helpers can print raw exceptions and log response bodies."""
    previous = logging.root.manager.disable
    with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
        try:
            logging.disable(logging.CRITICAL)
            yield
        finally:
            logging.disable(previous)


class Report:
    def __init__(self, config: dict, args: argparse.Namespace) -> None:
        self.args = args
        self.counts = Counter()
        secrets = (
            config.get("archive_key"), config.get("auth_key"), config.get("security_key"),
            config.get("telegram_bot_token"), os.getenv("MPDS_MONITOR_KEY"),
            os.getenv("MPDS_ARCHIVE_KEY"), os.getenv("TELEGRAM_BOT_TOKEN"),
        )
        self.secrets = sorted({
            literal for secret in secrets if secret
            for literal in (secret, quote(secret, safe=""), quote_plus(secret))
        }, key=len, reverse=True)

    def clean(self, text: str) -> str:
        for literal in self.secrets:
            text = text.replace(literal, "[redacted]")
        text = re.sub(r"(?i)\b(bearer\s+|(?:key|token|password)\s*[=:]\s*)\S+",
                      r"\1[redacted]", text)
        return " ".join("".join(c if c.isprintable() else " " for c in text).split())[:200]

    def show(self, family: audit.Family) -> None:
        counts = self.counts
        status = self.args.status
        archive = family.archive
        for row in family.rows:
            counts[row.status] += 1
            counts["webhooks"] += row.missing_webhook
            counts["failed_calculations"] += bool(row.failure)
            if status and not matches_calculation(row, status):
                continue
            if self.args.problems_only and row.status == "ok" and not row.failure:
                continue
            label = self.clean(row.node.label or "") or "(label not set)"
            reason = f" - {row.reason}" if row.reason else ""
            if status and row.archive_issue and archive:
                reason = f" - parent {family.parent.pk} archive: {archive.reason}"
            outcome = ""
            if row.failure:
                outcome = f"calculation FAILED ({row.failure}) - delivery "
            print(f"{label} - {row.node.pk} - {outcome}{row.status}{reason}")
            counts["shown"] += 1

        if archive is None:
            return
        counts["archives"] += archive.status == "NOT OK"
        counts["eligible"] += bool(archive.sources)
        counts[archive.action + "_archives"] += 1
        if status and archive.action != ARCHIVE_ACTIONS.get(status):
            return
        label = self.clean(family.parent.label or "") or "(parent label not set)"
        if family.parent_failure and not status:
            print(f"{label} - {family.parent.pk} - parent FAILED ({family.parent_failure})")
        reason = archive.reason
        if self.args.send_missing_archives:
            action = "would upload" if archive.sources else archive.action
            reason = f"{action} - {reason}"
        elif archive.status == "ok":
            return
        if self.args.problems_only and archive.status == "ok" and archive.action != "uploaded":
            return
        print(f"{label} - {family.parent.pk} - {archive.status} - archive: {reason}")
        counts["shown"] += 1

    def finish(self) -> int:
        c = self.counts
        if self.args.status:
            print(f"Matching rows ({self.args.status}): {c['shown']}")
        else:
            self.show_guidance()
        failures = ""
        if c["failed_calculations"]:
            failures = f"; failed calculations: {c['failed_calculations']}"
        print(f"Summary: {c['ok']} ok, {c['NOT OK']} NOT OK, {c['pending']} pending, "
              f"{c['skipped']} skipped; archives uploaded: {c['uploaded_archives']}; "
              f"archive uploads failed: {c['failed_archives']}{failures}")
        return int(bool(c["NOT OK"] or c["archives"] or c["failed_archives"]))

    def show_guidance(self) -> None:
        c = self.counts
        if not sum(c[key] for key in DELIVERY_STATUSES.values()):
            print("No matching workchains found.")
        if c["webhooks"] or c["archives"]:
            detail = (f"Unconfirmed terminal webhooks: {c['webhooks']}. "
                      f"Unconfirmed parent archives: {c['archives']}.")
            if not self.args.send_missing_archives or self.args.dry_run:
                detail += f" Eligible for retry: {c['eligible']}."
            print(detail)
        if c["eligible"] and not self.args.send_missing_archives:
            target = f" --parent-pk {self.args.parent_pk}" if self.args.parent_pk else ""
            if self.args.period is not None:
                target = f" -p {self.args.period}" + target
            if self.args.config != DEFAULT_CONFIG_PATH:
                target = " --config " + shlex.quote(self.clean(str(self.args.config))) + target
            print(f"Preview: aiida-mpds-check{target} --send-missing-archives --dry-run")
        if c["webhooks"]:
            print("Archive recovery cannot confirm terminal webhooks.")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="aiida-mpds-check", allow_abbrev=False,
        description="Check calculation failures and local delivery records. Read-only by default.",
        epilog="Timeouts and aiida-mpds-submit can leave accepted deliveries unmarked. "
               "Retrying can duplicate an upload. No remote lookup or webhook is sent.",
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH,
                        help="Read an existing monitor YAML file.")
    parser.add_argument("--parent-pk", type=int, help="Limit inspection and recovery to this root.")
    parser.add_argument("-p", "--period", type=int, metavar="DAYS",
                        help="Limit the scan by parent creation time, e.g. -p 30 for the last 30 days.")
    display = parser.add_mutually_exclusive_group()
    display.add_argument("--problems-only", action="store_true",
                         help="Hide successful, acknowledged calculations. Keep failures visible.")
    display.add_argument(
        "-s", "--status", type=status_name, metavar="CATEGORY",
        choices=[*DELIVERY_STATUSES, "failed", "successful", *ARCHIVE_ACTIONS],
        help="Show only %(choices)s. Filters output only. "
             "'ok' includes acknowledged failures. 'successful' excludes them. "
             "Archive outcomes cover this run only.",
    )
    parser.add_argument("--send-missing-archives", action="store_true",
                        help="Upload eligible archives without local confirmation.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Preview recovery without generating archives or making changes.")
    args = parser.parse_args(argv)
    if args.period is not None and args.period <= 0:
        parser.error("--period must be a positive number of days")
    period = ""
    if args.period is not None:
        period = f"last {args.period} day{'s' if args.period != 1 else ''}"
    send = args.send_missing_archives and not args.dry_run
    stage = "read monitor configuration"
    try:
        with quiet_helpers():
            config = read_config(args.config)
            inspector = audit.Audit(config, period=args.period)
            report = Report(config, args)
            stage = "load AiiDA profile"
            profile = load_profile()
            stage = "query parent workchains"
            parents = audit.discover(inspector.hierarchy, args.parent_pk, window=inspector.window)
        if args.parent_pk is not None and not parents:
            scope = f" in the {period}" if period else ""
            print(f"No configured parent with PK {args.parent_pk}{scope}.", file=sys.stderr)
            return 2

        stage = "audit deliveries"
        mode = "Archive recovery" if send else "Read-only audit"
        if args.send_missing_archives and args.dry_run:
            mode = "Archive recovery preview (read-only)"
        if period:
            mode += f" — {period}"
        print(f"{mode} — {report.clean(profile.name)} — local AiiDA acknowledgements only")
        if send and args.status and config.get("send_archive", True):
            print("--status filters output only. Recovery covers all eligible parents in scope.")
        if not config.get("send_webhook", True):
            print("Webhooks disabled by configuration.")
        if not config.get("send_archive", True):
            print("Archiving disabled by configuration.")
        elif args.send_missing_archives:
            destination = urlsplit(resolve_archive_upload_url(config, logger))
            if destination.scheme not in ("http", "https") or not destination.hostname:
                print("Invalid archive destination.", file=sys.stderr)
                return 2
            print(f"Destination: {report.clean(destination.hostname)}. "
                  "Retrying may duplicate accepted uploads.", flush=True)
        for parent in parents:
            with quiet_helpers():
                try:
                    if is_reported_by_caller(parent, inspector.hierarchy):
                        if args.parent_pk is None:
                            continue
                        family = audit.Family(parent, [audit.Calculation(
                            parent, "skipped", f"reported by caller {parent.caller.pk}",
                        )])
                    else:
                        family = inspector.inspect(parent, send=send)
                except Exception:
                    family = audit.Family(parent, [audit.Calculation(
                        parent, "NOT OK", "delivery not confirmed, parent inspection failed",
                    )])
            report.show(family)
        return report.finish()
    except Exception as exc:
        # Configuration, storage and parser exceptions may quote secrets.
        print(f"Cannot {stage} ({type(exc).__name__}).", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
