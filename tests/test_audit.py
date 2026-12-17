"""Small workflow trees for eligibility and delivery classification."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from aiida_mpds_monitor import audit, check, daemon
from aiida_mpds_monitor.status import EXTRA_ARCHIVE_PROCESSED, EXTRA_PARENT_PROCESSED


class Workflow:
    def __init__(self, pk, label="Si", process_label="Base", state="finished"):
        self.pk = pk
        self.label = label
        self.process_label = process_label
        self.process_state = SimpleNamespace(value=state)
        self.is_failed = state == "failed"
        self.is_excepted = state == "excepted"
        self.is_killed = state == "killed"
        self.is_finished_ok = state == "finished"
        self.is_terminated = state not in ("running", "waiting")
        self.exit_code = None
        self.called = []
        self.caller = None
        self.marks = {}
        self.base = SimpleNamespace(extras=SimpleNamespace(get=self.marks.get))


@pytest.fixture
def tree(monkeypatch):
    monkeypatch.setattr(audit, "WorkChainNode", Workflow)
    parent = Workflow(1, process_label="Parent")
    base = Workflow(2)
    parent.called = [base]
    base.called = [Workflow(3, process_label="Calc")]
    base.marks[EXTRA_PARENT_PROCESSED] = True
    return parent, base


def inspector(**options):
    return audit.Audit({"workchain_hierarchy": {"Parent": {"Base": ["Calc"]}}, **options})


@pytest.mark.parametrize("state", ["finished", "excepted", "failed", "killed"])
def test_delivery_independent_of_calculation_result(tree, state):
    parent, _ = tree
    base = Workflow(2, state=state)
    parent.called = [base]
    parent.marks.update({EXTRA_PARENT_PROCESSED: True, EXTRA_ARCHIVE_PROCESSED: True})
    assert inspector().inspect(parent).rows[0].reason == "terminal webhook not confirmed"
    base.marks[EXTRA_PARENT_PROCESSED] = True
    row, = inspector().inspect(parent).rows
    assert row.status == "ok"
    assert bool(row.failure) == (state != "finished")


@pytest.mark.parametrize("args", [[], ["--problems-only"]])
@pytest.mark.parametrize("acknowledged", [True, False])
def test_failed_child_is_visible_even_when_base_finished(
    tree, tmp_path, capsys, args, acknowledged,
):
    parent, base = tree
    parent.is_excepted = True
    parent.is_finished_ok = False
    child = Workflow(3, process_label="Calc", state="excepted")
    child.exception = "secret trace\nFileNotFoundError: object with path `OUTPUT` does not exist."
    base.called = [child]
    base.marks[EXTRA_PARENT_PROCESSED] = acknowledged
    config = tmp_path / "conf.yaml"
    config.write_text("workchain_hierarchy: {Parent: {Base: [Calc]}}")
    with patch.object(check, "load_profile", return_value=SimpleNamespace(name="test")), patch.object(
        audit, "discover", return_value=[parent]
    ):
        assert check.main(["--config", str(config), *args]) == int(not acknowledged)
    text = capsys.readouterr().out
    delivery = "ok" if acknowledged else "NOT OK - terminal webhook not confirmed"
    assert f"Si - 2 - calculation FAILED (child 3 excepted, OUTPUT missing) - delivery {delivery}" in text
    assert "secret" not in text and "FileNotFoundError" not in text
    assert "Si - 1 - parent FAILED (excepted)" in text
    assert "skipped - archive: no publishable successful results" in text
    assert "failed calculations: 1" in text


def test_failed_child_with_exit_status_and_successful_retry(tree):
    parent, base = tree
    parent.marks[EXTRA_ARCHIVE_PROCESSED] = True
    failed = Workflow(4, process_label="Calc", state="finished")
    failed.is_failed = True
    failed.is_finished_ok = False
    failed.exit_status = 123
    failed.exit_code = SimpleNamespace(status=123)
    base.called.append(failed)
    assert inspector().inspect(parent).rows[0].failure == "child 4 exit status 123"
    base.called.extend([Workflow(5, process_label="Calc"),
                        Workflow(6, process_label="Other", state="killed")])
    assert not inspector().inspect(parent).rows[0].failure


def test_failed_parent_fallback_and_exclusions(tree):
    parent = Workflow(1, process_label="Parent", state="excepted")
    row, = inspector().inspect(parent, send=True).rows
    assert row.node is parent and row.missing_webhook
    assert row.failure == "excepted"
    parent.marks[EXTRA_PARENT_PROCESSED] = True
    assert inspector().inspect(parent, send=True).rows[0].status == "ok"
    parent.called = [Workflow(2, label="")]
    row, = inspector().inspect(parent, send=True).rows
    assert row.node.pk == 2 and row.status == "skipped"


def test_pending_and_skipped_exit_zero(tree, tmp_path, capsys):
    parent, base = tree
    parent.called = [Workflow(4, state="running"), Workflow(5, label=" ")]
    config = tmp_path / "conf.yaml"
    config.write_text("workchain_hierarchy: {Parent: {Base: [Calc]}}")
    with patch.object(check, "load_profile", return_value=SimpleNamespace(name="test")), patch.object(
        audit, "discover", return_value=[parent]
    ):
        assert check.main(["--config", str(config), "--send-missing-archives"]) == 0
    text = capsys.readouterr().out
    assert "Si - 4 - pending - calculation running" in text
    assert text.splitlines()[-1] == (
        "Summary: 0 ok, 0 NOT OK, 1 pending, 1 skipped; "
        "archives uploaded: 0; archive uploads failed: 0"
    )


@pytest.mark.parametrize("category,expected", [
    ("ok", [2, 3]),
    ("successful", [2]),
    ("failed", [3, 4]),
    ("failed calculations", [3, 4]),
    ("not-ok", [4]),
    ("NOT OK", [4]),
    ("pending", [5]),
    ("skipped", [6]),
    ("uploaded", []),
    ("upload-failed", []),
])
def test_status_selects_only_counted_rows(tree, tmp_path, capsys, category, expected):
    parent, _ = tree
    parent.is_excepted = True
    parent.is_finished_ok = False
    failed = Workflow(3, state="killed")
    failed.marks[EXTRA_PARENT_PROCESSED] = True
    parent.called.extend([failed, Workflow(4, state="excepted"), Workflow(6, label=" ")])
    # An active sibling would defer archive delivery for the entire first parent.
    active = Workflow(7, process_label="Parent", state="running")
    active.called = [Workflow(5, state="waiting")]
    config = tmp_path / "conf.yaml"
    config.write_text("workchain_hierarchy: {Parent: {Base: [Calc]}}")
    with patch.object(check, "load_profile", return_value=SimpleNamespace(name="test")), patch.object(
        audit, "discover", return_value=[parent, active]
    ):
        assert check.main(["--config", str(config), "-p", "30", "-s", category]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert [int(line.split(" - ")[1]) for line in lines if " - " in line] == expected
    assert lines[-2].startswith("Matching rows") and lines[-2].endswith(f": {len(expected)}")
    assert lines[-1] == (
        "Summary: 2 ok, 1 NOT OK, 1 pending, 1 skipped; archives uploaded: 0; "
        "archive uploads failed: 0; failed calculations: 2"
    )
    assert not any("parent FAILED" in line or "see archive" in line for line in lines)


def test_time_bounds_and_rolling_age(tree):
    parent, _ = tree
    parent.ctime = datetime(2026, 1, 1, tzinfo=timezone.utc)
    date = parent.ctime.isoformat()
    query = inspector(monitor_filters={"created_after": date, "created_before": date})
    assert not query.time_exclusion(parent)
    parent.ctime = datetime.now(timezone.utc) - timedelta(hours=25)
    assert "maximum age" in inspector(monitor_filters={"max_age_hours": 24}).time_exclusion(parent)


def test_failed_and_active_parent_archive_selection(tree):
    parent, base = tree
    parent.is_terminated = False
    assert inspector().inspect(parent).archive.status == "pending"
    parent.is_terminated = True
    parent.is_failed = True
    base.called = []
    with patch.object(audit, "has_publishable_results", return_value=True):
        assert inspector().inspect(parent).archive.sources == [base]


def test_empty_vs_inaccessible_results(tree):
    parent, _ = tree
    assert inspector().inspect(parent).archive.status == "skipped"
    with patch.object(audit, "has_publishable_results", side_effect=OSError), patch.object(
        daemon, "publish_archive"
    ) as upload:
        report = inspector().inspect(parent, send=True)
    upload.assert_not_called()
    assert report.rows[0].status == "NOT OK" and "inspection failed" in report.archive.reason


def test_strict_readiness_distinguishes_active_and_failed_stages(tree):
    parent, base = tree
    query = inspector(send_archives_all_stages_ready=True)
    with patch.object(audit, "has_publishable_results", return_value=True):
        base.called.append(Workflow(4, process_label="Calc", state="waiting"))
        assert query.inspect(parent).archive.status == "pending"
        base.called[-1] = Workflow(4, process_label="Calc", state="failed")
        assert query.inspect(parent).archive.status == "NOT OK"
        assert inspector().inspect(parent).archive.sources == [base]


def test_mixed_family_and_one_shared_archive(tree):
    parent, base = tree
    second = Workflow(4, label="SiC")
    second.called = [Workflow(5, process_label="Calc")]
    second.marks[EXTRA_PARENT_PROCESSED] = True
    parent.called.extend([second, Workflow(6, label="LiF")])
    query = inspector(monitor_filters={"elements": ["Si"]})
    with patch.object(audit, "has_publishable_results", return_value=True):
        family = query.inspect(parent)
    assert family.archive.sources == [base, second]
    assert [row.status for row in family.rows] == ["NOT OK", "NOT OK", "skipped"]
    assert all("parent 1" in row.reason for row in family.rows[:2])


@pytest.mark.parametrize("sibling", [Workflow(7, label=""), Workflow(7, process_label="Other")])
def test_ready_file_cannot_bypass_exclusions(tree, sibling):
    from aiida_mpds_monitor.status import EXTRA_ARCHIVE_RECOVERY

    parent, _ = tree
    parent.called.append(sibling)
    parent.marks[EXTRA_ARCHIVE_RECOVERY] = {"status": "ready"}
    with patch.object(daemon, "publish_archive") as publish:
        family = inspector().inspect(parent, send=True)
    publish.assert_not_called()
    assert family.archive.status == "NOT OK"
    assert "cannot verify" in family.archive.reason


def test_unreadable_descendants_are_not_empty_results(tree):
    class Unreadable:
        process_label = "Calc"
        pk = 3
        is_finished_ok = True
        is_failed = is_excepted = is_killed = False

        @property
        def called(self):
            raise OSError("unavailable")

    parent, base = tree
    base.called = [Unreadable()]
    with patch.object(daemon, "publish_archive") as publish:
        family = inspector().inspect(parent, send=True)
    publish.assert_not_called()
    assert "inspection failed" in family.archive.reason
    assert family.rows[0].status == "NOT OK"
