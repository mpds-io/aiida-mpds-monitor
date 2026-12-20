"""--force-reupload bypasses the webhook_archive_processed confirmation marker"""

from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, patch

import pytest
import yaml
from aiida.common.extendeddicts import AttributeDict

from aiida_mpds_monitor import daemon
from aiida_mpds_monitor.config import DEFAULT_CONFIG, read_config
from aiida_mpds_monitor.status import EXTRA_ARCHIVE_PROCESSED, EXTRA_PARENT_PROCESSED
from tests.test_generate_archive import DummyProcessNode


@pytest.fixture(autouse=True)
def publishable_results(monkeypatch):
    """Marker-bypass tests mock generation; eligibility has its own tests."""
    monkeypatch.setattr(daemon, "has_publishable_results", lambda *_: True)


def confirmed_parent(parent_extras, *, broken=False):
    """A terminated parent whose archive upload was already confirmed."""
    base_marks = {EXTRA_PARENT_PROCESSED: True}
    base = DummyProcessNode(uuid="base", pk=10, label="Si")
    base.process_label = "Base"
    base.base = SimpleNamespace(
        extras=SimpleNamespace(get=base_marks.get, set=base_marks.__setitem__)
    )
    parent_extras[EXTRA_ARCHIVE_PROCESSED] = True
    parent = DummyProcessNode(uuid="parent", pk=20, label="Si", called=[base])
    parent.process_label = "Parent"
    parent.is_terminated = True
    parent.is_finished_ok = not broken
    parent.is_failed = parent.is_excepted = parent.is_killed = broken
    parent.caller = None
    parent.base = SimpleNamespace(
        extras=SimpleNamespace(get=parent_extras.get, set=parent_extras.__setitem__)
    )
    return parent


@pytest.fixture
def scan(tmp_path, monkeypatch):
    """Wire one confirmed parent into the daemon's query; return test handles."""
    stored = {}
    parent = confirmed_parent(stored)
    query = MagicMock()
    query.iterall.return_value = [(parent,)]
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(daemon, "WorkChainNode", DummyProcessNode)
    monkeypatch.setattr(daemon, "QueryBuilder", lambda: query)
    config = AttributeDict({
        **DEFAULT_CONFIG, "archive_keep": True,
        "workchain_hierarchy": {"Parent": {"Base": ["AbacusCalculation"]}},
    })
    archive = tmp_path / "parent.7z"
    archive.write_bytes(b"archive")
    return SimpleNamespace(parent=parent, stored=stored, config=config, archive=archive)


@pytest.mark.parametrize("broken", [False, True])
def test_resend_all_still_honours_the_archive_marker(scan, monkeypatch, broken):
    scan.parent.is_failed = scan.parent.is_excepted = scan.parent.is_killed = broken
    monkeypatch.setattr(daemon, "process_base_workchain", lambda *a, **k: True)
    monkeypatch.setattr(daemon, "base_has_ready_children", lambda *a, **k: True)
    with patch.object(daemon, "generate_parent_archive", return_value=scan.archive), patch.object(
        daemon, "send_archive",
    ) as upload:
        daemon.scan_and_process(scan.config, MagicMock(), force_rescan=True)
    upload.assert_not_called()


@pytest.mark.parametrize("broken", [False, True])
def test_force_reupload_redelivers_confirmed_archives(scan, monkeypatch, broken):
    scan.parent.is_failed = scan.parent.is_excepted = scan.parent.is_killed = broken
    monkeypatch.setattr(daemon, "process_base_workchain", lambda *a, **k: True)
    monkeypatch.setattr(daemon, "base_has_ready_children", lambda *a, **k: True)
    with patch.object(daemon, "generate_parent_archive", return_value=scan.archive), patch.object(
        daemon, "send_archive", return_value=True,
    ) as upload:
        daemon.scan_and_process(
            scan.config, MagicMock(), force_rescan=True, force_reupload=True,
        )
    upload.assert_called_once()
    assert scan.stored[EXTRA_ARCHIVE_PROCESSED] is True


def test_force_reupload_still_requires_ready_sources(scan, monkeypatch):
    monkeypatch.setattr(daemon, "process_base_workchain", lambda *a, **k: True)
    monkeypatch.setattr(daemon, "base_has_ready_children", lambda *a, **k: False)
    with patch.object(daemon, "generate_parent_archive", return_value=scan.archive), patch.object(
        daemon, "send_archive",
    ) as upload:
        daemon.scan_and_process(
            scan.config, MagicMock(), force_rescan=True, force_reupload=True,
        )
    upload.assert_not_called()


def test_force_reupload_scans_once_and_exits(tmp_path):
    path = tmp_path / "conf.yaml"
    path.write_text(yaml.safe_dump({}))
    config = read_config(path)
    with patch.object(daemon, "create_notifier", return_value=None), patch.object(
        daemon, "scan_and_process", side_effect=[None, AssertionError("Repeated scan")]
    ) as scan, patch.object(daemon.time, "sleep") as sleep:
        daemon.run_monitor_loop(
            config, MagicMock(), force_rescan=True, force_reupload=True, config_path=path,
        )
    scan.assert_called_once_with(
        config, ANY, no_commit=False, force_rescan=True, archive_errors=ANY,
        force_reupload=True,
    )
    sleep.assert_not_called()


def test_cli_wires_force_reupload_flag(tmp_path, monkeypatch):
    path = tmp_path / "conf.yaml"
    path.write_text(yaml.safe_dump({}))
    config = read_config(path)
    monkeypatch.setattr(daemon, "DEFAULT_CONFIG_PATH", path)
    monkeypatch.setattr("sys.argv", ["aiida-mpds-monitor", "--force-reupload", "-l", "DEBUG"])
    logger = MagicMock()
    with patch.object(daemon, "load_profile"), patch.object(
        daemon, "load_config", return_value=config
    ), patch.object(daemon, "setup_logger", return_value=logger), patch.object(
        daemon, "run_monitor_loop"
    ) as loop:
        daemon.main()
    loop.assert_called_once_with(
        config, logger, dry_run=False, no_commit=False, force_rescan=True,
        force_reupload=True, config_path=path, logging_level="DEBUG",
    )
