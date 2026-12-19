"""The send_webhook toggle gates delivery without influencing archive handling."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from aiida.common.extendeddicts import AttributeDict

from aiida_mpds_monitor import daemon, generate_archive as archives
from aiida_mpds_monitor.config import DEFAULT_CONFIG
from aiida_mpds_monitor.status import (
    EXTRA_ARCHIVE_PROCESSED, EXTRA_INPROGRESS_SENT, EXTRA_PARENT_PROCESSED,
)
from tests.test_generate_archive import (
    DummyCalcJobNode, DummyProcessNode, _create_retrieved_folder,
)

HIERARCHY = {"Parent": {"Base": ["AbacusCalculation"]}}


@pytest.fixture(autouse=True)
def calcjob_type(monkeypatch):
    monkeypatch.setattr(archives, "CalcJobNode", DummyCalcJobNode)


def stored_extras():
    stored = {}
    return stored, SimpleNamespace(get=stored.get, set=stored.__setitem__)


def make_base(tmp_path, pk=10, label="Si"):
    good = DummyCalcJobNode(
        uuid=f"calc-{pk}", pk=pk, label="forces", is_finished_ok=True,
        retrieved=_create_retrieved_folder(tmp_path / str(pk), {"OUTPUT": b"done"}),
    )
    good.process_label = "AbacusCalculation"
    stored, extras = stored_extras()
    workflow = DummyProcessNode(uuid="workflow", pk=pk, label=label, called=[good])
    workflow.process_label = "Base"
    workflow.is_failed = workflow.is_excepted = workflow.is_killed = False
    workflow.is_terminated = True
    workflow.exit_code = None
    workflow.base = SimpleNamespace(extras=extras)
    return workflow, stored


def make_parent(broken=False):
    stored, extras = stored_extras()
    parent = DummyProcessNode(uuid="parent", pk=20, label="YAlO3 phonons", called=[])
    parent.process_label = "Parent"
    parent.is_failed = parent.is_excepted = broken
    parent.is_killed = False
    parent.is_terminated = True
    parent.is_finished_ok = not broken
    parent.exit_code = None
    parent.caller = None
    parent.base = SimpleNamespace(extras=extras)
    return parent, stored


def make_config(**overrides):
    return AttributeDict({**DEFAULT_CONFIG, "workchain_hierarchy": HIERARCHY, **overrides})


def scan(monkeypatch, tmp_path, parent, config):
    query = MagicMock()
    query.iterall.return_value = [(parent,)]
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(daemon, "WorkChainNode", DummyProcessNode)
    monkeypatch.setattr(daemon, "QueryBuilder", lambda: query)


def test_disabled_webhooks_leave_terminal_nodes_unmarked(tmp_path):
    workflow, stored = make_base(tmp_path)
    with patch.object(daemon, "send_webhook") as webhook:
        result = daemon.process_base_workchain(
            workflow, "http://localhost:8080", "", MagicMock(), HIERARCHY, "Parent",
            webhook_enabled=False,
        )
    assert result is True
    webhook.assert_not_called()
    assert stored == {}


def test_disabled_webhooks_leave_running_nodes_unmarked(tmp_path):
    workflow, stored = make_base(tmp_path)
    workflow.process_state = SimpleNamespace(value="running")
    with patch.object(daemon, "send_webhook") as webhook:
        result = daemon.process_base_workchain(
            workflow, "http://localhost:8080", "", MagicMock(), HIERARCHY, "Parent",
            webhook_enabled=False,
        )
    assert result is None
    webhook.assert_not_called()
    assert stored == {}


def test_enabled_webhooks_mark_terminal_nodes(tmp_path):
    workflow, stored = make_base(tmp_path)
    with patch.object(daemon, "send_webhook", return_value=True) as webhook:
        result = daemon.process_base_workchain(
            workflow, "http://localhost:8080", "", MagicMock(), HIERARCHY, "Parent",
        )
    assert result is True
    webhook.assert_called_once()
    assert stored[EXTRA_PARENT_PROCESSED] is True


def test_scan_without_webhooks_uploads_archives_without_delivery_marks(tmp_path, monkeypatch):
    workflow, base_stored = make_base(tmp_path)
    parent, parent_stored = make_parent()
    parent.called = [workflow]
    config = make_config(send_webhook=False)
    scan(monkeypatch, tmp_path, parent, config)
    with patch.object(daemon, "send_webhook") as webhook, patch.object(
        daemon, "generate_parent_archive", return_value=tmp_path / "NaCl.7z",
    ) as generate, patch.object(daemon, "send_archive", return_value=True) as upload:
        daemon.scan_and_process(config, MagicMock())
        # Repeated scans must not re-upload while delivery stays unmarked.
        daemon.scan_and_process(config, MagicMock())
    webhook.assert_not_called()
    generate.assert_called_once()
    upload.assert_called_once()
    assert base_stored == {}
    assert EXTRA_PARENT_PROCESSED not in parent_stored
    assert parent_stored[EXTRA_ARCHIVE_PROCESSED] is True


def test_scan_without_webhooks_and_archives_touches_no_delivery_marks(tmp_path, monkeypatch):
    workflow, base_stored = make_base(tmp_path)
    parent, parent_stored = make_parent()
    parent.called = [workflow]
    config = make_config(send_webhook=False, send_archive=False)
    scan(monkeypatch, tmp_path, parent, config)
    with patch.object(daemon, "send_webhook") as webhook, patch.object(
        daemon, "generate_parent_archive"
    ) as generate, patch.object(daemon, "send_archive") as upload:
        daemon.scan_and_process(config, MagicMock())
    webhook.assert_not_called()
    generate.assert_not_called()
    upload.assert_not_called()
    assert base_stored == {}
    assert EXTRA_PARENT_PROCESSED not in parent_stored
    assert parent_stored[EXTRA_ARCHIVE_PROCESSED] is True


def test_broken_childless_parent_without_webhooks_sets_no_marks(tmp_path, monkeypatch):
    parent, parent_stored = make_parent(broken=True)
    config = make_config(send_webhook=False)
    scan(monkeypatch, tmp_path, parent, config)
    with patch.object(daemon, "send_webhook") as webhook:
        daemon.scan_and_process(config, MagicMock())
    webhook.assert_not_called()
    assert parent_stored == {}


def test_broken_parent_without_webhooks_still_uploads_archive(tmp_path, monkeypatch):
    workflow, base_stored = make_base(tmp_path)
    parent, parent_stored = make_parent(broken=True)
    parent.called = [workflow]
    config = make_config(send_webhook=False)
    scan(monkeypatch, tmp_path, parent, config)
    with patch.object(daemon, "send_webhook") as webhook, patch.object(
        daemon, "generate_parent_archive", return_value=tmp_path / "NaCl.7z",
    ) as generate, patch.object(daemon, "send_archive", return_value=True) as upload:
        daemon.scan_and_process(config, MagicMock())
    webhook.assert_not_called()
    generate.assert_called_once()
    upload.assert_called_once()
    assert base_stored == {}
    assert EXTRA_PARENT_PROCESSED not in parent_stored
    assert parent_stored[EXTRA_ARCHIVE_PROCESSED] is True
