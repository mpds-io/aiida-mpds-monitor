"""One-shot audits use temporary AiiDA storage, never the active user profile."""

import hashlib
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import requests
from aiida.orm import QueryBuilder, WorkChainNode
from sqlalchemy import event

from aiida_mpds_monitor import audit, check, daemon
from aiida_mpds_monitor.status import (
    EXTRA_ARCHIVE_PROCESSED as ARCHIVE,
    EXTRA_ARCHIVE_RECOVERY as RECOVERY,
    EXTRA_INPROGRESS_SENT as WAITING,
    EXTRA_PARENT_PROCESSED as PROCESSED,
)
from aiida_mpds_monitor.webhook import EXTRA_ARCHIVE_SERVER_ERRORS as ERRORS

SEND = "--send-missing-archives"


@pytest.fixture
def cli(nodes, tmp_path, monkeypatch, capsys):
    parent = nodes[0]
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("MPDS_ARCHIVE_KEY", raising=False)
    monkeypatch.delenv("MPDS_MONITOR_KEY", raising=False)
    monkeypatch.setattr(check, "load_profile", lambda: SimpleNamespace(name="test"))
    monkeypatch.setattr(audit, "QueryBuilder", lambda: QueryBuilder(backend=parent.backend))
    config = tmp_path / "conf.yaml"
    config.write_text(
        "archive_upload_url: https://example.invalid/upload\n"
        "archive_key: 'secret/token'\narchive_bid: 2\narchive_schema_id: 3\n"
    )

    def run(*args, yaml=""):
        if yaml:
            config.write_text(config.read_text() + yaml + "\n")
        code = check.main(["--config", str(config), *args])
        output = capsys.readouterr()
        assert "secret" not in output.out + output.err
        assert "Traceback" not in output.out + output.err
        return code, output.out + output.err

    with patch.object(daemon, "send_webhook") as webhook, patch.object(
        daemon, "create_notifier"
    ) as telegram, patch("requests.sessions.Session.request") as network:
        yield run
    webhook.assert_not_called()
    telegram.assert_not_called()
    network.assert_not_called()


def test_entry_point_and_fatal_errors(tmp_path, capsys):
    with pytest.raises(SystemExit) as result:
        check.main(["--help"])
    assert result.value.code == 0
    assert "--send-missing-archives" in capsys.readouterr().out
    config = tmp_path / "missing.yaml"
    args = ["--config", str(config)]
    assert check.main(args) == 2
    assert not config.exists()
    with patch.object(check, "load_profile", side_effect=ValueError("secret")) as profile:
        for bad in ("auth_key: [secret", "workchain_hierarchy: 1", "send_archive: 'false'",
                    "send_webhook: 'false'"):
            config.write_text(bad)
            assert check.main(args) == 2
        profile.assert_not_called()
        config.write_text("{}")
        assert check.main(args) == 2
    error = capsys.readouterr().err
    assert "secret" not in error
    assert "load AiiDA profile" in error


@pytest.mark.parametrize("args", [[], ["--dry-run"], [SEND, "--dry-run"]])
def test_read_only_no_mutations_or_network(cli, nodes, tmp_path, args):
    parent, base, *_ = nodes
    parent.base.extras.set(ERRORS, [
        {"system": "NaCl", "message": "HTTP 422: secret%2Ftoken\nBearer XYZ\x1b[31m"},
    ])
    before = [node.base.extras.all for node in nodes]
    files = list(tmp_path.rglob("*"))
    statements = []

    def track(conn, cursor, statement, *args):
        statements.append(statement.strip().split()[0].upper())

    engine = parent.backend.get_session().get_bind()
    event.listen(engine, "before_cursor_execute", track)
    try:
        with patch.object(daemon, "generate_parent_archive") as generate, patch.object(
            daemon, "parent_archive_lock"
        ) as lock, patch.object(daemon, "send_archive") as upload:
            code, text = cli(*args)
        for helper in (generate, lock, upload):
            helper.assert_not_called()
    finally:
        event.remove(engine, "before_cursor_execute", track)
    assert not {"INSERT", "UPDATE", "DELETE"} & set(statements)
    assert before == [node.base.extras.all for node in nodes]
    assert list(tmp_path.rglob("*")) == files
    assert code == 1
    assert f"NaCl - {base.pk} - NOT OK - see archive for parent {parent.pk}" in text
    assert "upload not confirmed" in text and "HTTP 422" in text and "XYZ" not in text
    assert "Eligible for retry: 1" in text
    assert ("would upload" in text) == (SEND in args)


def test_confirmed_and_visibility(cli, nodes):
    parent, base, *_ = nodes
    parent.base.extras.set(ARCHIVE, True)
    parent.base.extras.set(ERRORS, [{"system": "NaCl", "message": "HTTP 403"}])
    code, text = cli()
    assert code == 0
    assert f"NaCl - {base.pk} - ok" in text.splitlines()
    assert "403" not in text
    code, text = cli("--problems-only")
    assert code == 0 and "NaCl" not in text and "Summary: 1 ok" in text
    base.base.extras.set(PROCESSED, False)
    base.base.extras.set(WAITING, True)
    code, text = cli(SEND)
    assert code == 1 and "terminal webhook not confirmed (only in-progress acknowledged)" in text
    assert "skipped - already confirmed" in text


def test_target_scope_and_empty_scan(cli, nodes):
    parent, base, *_ = nodes
    assert cli("--parent-pk", str(base.pk), SEND)[0] == 2
    code, text = cli("--parent-pk", str(parent.pk))
    assert code == 1 and f"--parent-pk {parent.pk} --send-missing" in text
    code, text = cli(yaml="workchain_hierarchy: {Other: {}}")
    assert code == 0 and "No matching workchains" in text and "Summary: 0 ok" in text


@pytest.mark.parametrize("args", [["--status", "unknown"], ["-s", "ok", "--problems-only"]])
def test_invalid_status_options_do_not_start_recovery(args):
    with patch.object(check, "load_profile") as profile, pytest.raises(SystemExit) as result:
        check.main([SEND, *args])
    assert result.value.code == 2
    profile.assert_not_called()


def test_status_inlines_archive_reason_without_extra_rows(cli, nodes):
    parent, base, *_ = nodes
    code, text = cli("--status", "not-ok", "--parent-pk", str(parent.pk))
    assert code == 1
    assert f"NaCl - {base.pk} - NOT OK - parent {parent.pk} archive: upload not confirmed" in text
    assert text.count("NaCl - ") == 1 and "Matching rows (not-ok): 1" in text
    code, text = cli("--status", "uploaded", SEND, "--dry-run")
    assert code == 1 and "NaCl" not in text and "Matching rows (uploaded): 0" in text


@pytest.mark.parametrize("category,http,shown", [
    ("uploaded", 200, 1),
    ("archive uploads failed", 503, 1),
    ("upload-failed", 200, 0),
    ("archives uploaded", 503, 0),
])
def test_status_only_shows_matching_archive_actions(cli, nodes, generated, category, http, shown):
    parent, base, *_ = nodes
    response = Mock(status_code=http)
    response.json.return_value = {"message": "secret"}
    with patch("requests.post", return_value=response) as post:
        code, text = cli(SEND, "--status", category)
    post.assert_called_once()
    assert code == int(http != 200)
    assert f"NaCl - {base.pk} -" not in text
    assert text.count(f"NaCl - {parent.pk} -") == shown
    assert "filters output only" in text
    assert f"archives uploaded: {int(http == 200)}" in text
    assert f"archive uploads failed: {int(http != 200)}" in text


@pytest.mark.parametrize("value", ["0", "-1", "1.5", "abc"])
def test_invalid_period_rejected_before_profile_load(value):
    with patch.object(check, "load_profile") as profile, pytest.raises(SystemExit) as result:
        check.main(["-p", value, SEND])
    assert result.value.code == 2
    profile.assert_not_called()


def test_period_boundary_and_preview_scope(cli, nodes):
    parent = nodes[0]
    with patch.object(audit, "datetime") as clock:
        clock.now.return_value = parent.ctime + timedelta(days=30)
        code, text = cli("-p", "30", "--parent-pk", str(parent.pk))
        assert code == 1 and "Eligible for retry: 1" in text
        assert f"-p 30 --parent-pk {parent.pk} --send-missing-archives --dry-run" in text
        code, text = cli("--period", "30", SEND, "--dry-run")
        assert code == 1 and "would upload" in text
        code, text = cli("-p", "30", SEND, yaml="monitor_filters: {max_age_hours: 24}")
        assert code == 0 and "skipped - exceeds maximum age" in text


def test_period_excludes_older_families_from_recovery_and_totals(cli, nodes):
    parent = nodes[0]
    with patch.object(audit, "datetime") as clock, patch.object(daemon, "publish_archive") as send:
        clock.now.return_value = parent.ctime + timedelta(days=30, microseconds=1)
        code, text = cli("-p", "30", SEND)
        assert code == 0 and "No matching workchains" in text
        assert "NaCl" not in text and "0 skipped" in text
        code, text = cli("-p", "30", "--parent-pk", str(parent.pk), SEND)
        assert code == 2 and "in the last 30 days" in text
        send.assert_not_called()
        assert "NaCl" in cli()[1]
        assert "NaCl" in cli("-p", "31")[1]
        clock.now.return_value = parent.ctime - timedelta(seconds=1)
        assert "NaCl" not in cli("-p", "30")[1]


@pytest.mark.parametrize("settings,reason", [
    ("send_archive: false", "archiving disabled"),
    ("monitor_filters: {compounds: [LiF]}", "compound filter"),
    ("monitor_filters: {element_counts: [3]}", "element count filter"),
    ("monitor_filters: {elements: [Li]}", "element filter"),
    ("monitor_filters: {created_after: '2099-01-01'}", "start date"),
    ("monitor_filters: {created_before: '2000-01-01'}", "end date"),
])
def test_disabled_and_exclusions(cli, nodes, settings, reason):
    with patch.object(daemon, "generate_parent_archive") as generate:
        code, text = cli(SEND, yaml=settings)
    generate.assert_not_called()
    assert code == 0 and reason in text and "skipped" in text
    assert ARCHIVE not in nodes[0].base.extras.all


def test_webhook_toggle_notice(cli, nodes):
    code, text = cli(yaml="send_webhook: false")
    assert code == 1 and "Webhooks disabled by configuration." in text


def test_blank_label(cli, nodes):
    nodes[1].label = " "
    code, text = cli(SEND)
    assert code == 0 and f"(label not set) - {nodes[1].pk} - skipped - empty label" in text


@pytest.fixture
def generated(tmp_path, monkeypatch):
    path = tmp_path / "archive.7z"

    def generate(*args, **kwargs):
        print("secret diagnostic")
        path.write_bytes(b"archive")
        return path

    monkeypatch.setattr(daemon, "generate_parent_archive", Mock(side_effect=generate))
    return path


@pytest.mark.parametrize("acknowledged", [True, False])
def test_recovery_success_and_second_run(cli, nodes, generated, acknowledged):
    parent, base, *_ = nodes
    parent.base.extras.delete(PROCESSED)
    parent.base.extras.set(ARCHIVE, False)
    parent.base.extras.set(ERRORS, [{"system": "NaCl", "message": "HTTP 503"}])
    base.base.extras.set(PROCESSED, acknowledged)
    with patch("requests.post", return_value=Mock(status_code=200)) as post:
        code, text = cli(SEND)
        assert code == int(not acknowledged)
        assert "archives uploaded: 1" in text and "uploaded - HTTP 200" in text
        assert ("terminal webhook not confirmed" in text) != acknowledged
        assert not generated.exists()
        assert parent.base.extras.get(ARCHIVE) is True
        assert parent.base.extras.get(PROCESSED, False) == acknowledged
        assert base.base.extras.get(PROCESSED) == acknowledged
        assert ERRORS not in parent.base.extras.all
        assert "already confirmed" in cli(SEND)[1]
    post.assert_called_once()
    daemon.generate_parent_archive.assert_called_once()
    assert post.call_args.args[0] == "https://example.invalid/upload"
    assert post.call_args.kwargs["headers"] == {"Authorization": "Bearer secret/token"}
    assert post.call_args.kwargs["data"] == {"bid": "2", "schema_id": "3"}


@pytest.mark.parametrize("error", ["rejection", "timeout", "generation"])
def test_failed_recovery(cli, nodes, generated, error):
    parent = nodes[0]
    parent.base.extras.delete(PROCESSED)
    response = Mock(status_code=503, text="secret")
    response.json.return_value = {"message": "secret"}
    if error == "generation":
        daemon.generate_parent_archive.side_effect = OSError("secret")
    with patch("requests.post", return_value=response) as post:
        if error == "timeout":
            post.side_effect = requests.Timeout("secret")
        code, text = cli(SEND)
    assert code == 1 and "archive uploads failed: 1" in text
    assert ("generation failed" if error == "generation" else "upload not confirmed") in text
    assert post.call_count == int(error != "generation")
    assert generated.exists() == (error != "generation")
    assert ARCHIVE not in parent.base.extras.all and PROCESSED not in parent.base.extras.all
    assert (ERRORS in parent.base.extras.all) == (error == "rejection")


@pytest.mark.parametrize("race", ["busy", "confirmed", "normal"])
def test_lock_boundary(cli, nodes, generated, race):
    parent = nodes[0]
    on_release = []

    @contextmanager
    def lock(identifier):
        assert identifier == parent.uuid
        if race == "confirmed":
            parent.base.extras.set(ARCHIVE, True)
        yield race != "busy"
        on_release.append(parent.base.extras.get(ARCHIVE, False))

    with patch.object(daemon, "parent_archive_lock", lock), patch(
        "requests.post", return_value=Mock(status_code=200)
    ) as post:
        code, text = cli(SEND)
    assert code == 0 and on_release == [race != "busy"]
    assert post.call_count == daemon.generate_parent_archive.call_count == int(race == "normal")
    if race == "busy":
        assert "pending" in text and "another monitor" in text


@pytest.mark.parametrize("state", ["valid", "changed", "missing"])
def test_ready_retry(cli, nodes, tmp_path, state):
    parent = nodes[0]
    path = tmp_path / "archives" / str(parent.uuid) / "clean.7z"
    path.parent.mkdir(parents=True)
    if state != "missing":
        path.write_bytes(b"clean" if state == "valid" else b"changed")
    parent.base.extras.set(RECOVERY, {
        "status": "ready", "path": str(path), "sha256": hashlib.sha256(b"clean").hexdigest(),
    })
    with patch.object(audit, "has_publishable_results") as inspect, patch.object(
        daemon, "generate_parent_archive"
    ) as generate, patch("requests.post", return_value=Mock(status_code=200)) as post:
        code, text = cli(SEND, yaml="archive_keep: true")
    inspect.assert_not_called()
    generate.assert_not_called()
    assert post.call_count == int(state == "valid")
    assert code == int(state != "valid")
    assert (RECOVERY in parent.base.extras.all) == (state != "valid")
    assert path.exists() == (state != "missing")


def test_failed_success_write_retains_file(cli, nodes, generated):
    parent = nodes[0]
    parent.base.extras.delete(PROCESSED)
    with patch.object(type(parent.base.extras), "set", side_effect=RuntimeError("secret")), patch(
        "requests.post", return_value=Mock(status_code=200)
    ) as post:
        code, text = cli(SEND)
    assert code == 1 and "HTTP 200 but local confirmation failed" in text
    assert generated.exists() and ARCHIVE not in parent.base.extras.all
    post.assert_called_once()


def test_crystal_repair_rechecks_webhook(cli, generated, nodes):
    from aiida_mpds_monitor import crystal_recovery

    parent, base, _, bad = nodes

    def repair(parent, bases, path, stages, **kwargs):
        crystal_recovery.mark_broken_processes(parent, [(bad, bases[0], "broken output")])
        return path

    rejection = Mock(status_code=422)
    rejection.json.return_value = {"detail": "Archive validation failed: Found not a finished output"}
    with patch.object(crystal_recovery, "recover_archive", side_effect=repair), patch(
        "requests.post", side_effect=[rejection, Mock(status_code=200)]
    ) as post:
        code, text = cli(SEND)
    assert post.call_count == 2 and code == 1
    assert "terminal webhook not confirmed" in text and "archives uploaded: 1" in text
    assert "calculation FAILED (failed validation)" in text
    assert parent.base.extras.get(ARCHIVE) is True
    assert PROCESSED not in parent.base.extras.all
    assert base.base.extras.get(PROCESSED) is False


def test_multi_parent_selection_and_nested_roots(cli, nodes, generated):
    from aiida.common.links import LinkType
    from aiida.engine import ProcessState

    parent, base, *_ = nodes
    backend = parent.backend

    def make_node(process, label, caller=None):
        node = WorkChainNode(backend=backend)
        if caller:
            node.base.links.add_incoming(caller, link_type=LinkType.CALL_WORK, link_label=label)
        node.store()
        node.set_process_label(process)
        node.set_process_state(ProcessState.FINISHED)
        node.set_exit_status(0)
        node.label = label
        return node

    other = make_node(parent.process_label, "LiF")
    eligible = make_node(base.process_label, "LiF", other)
    eligible.base.extras.set(PROCESSED, True)
    make_node(base.process_label, "MgO", other)
    make_node("UnexpectedWorkChain", "KCl", other)
    backend.get_session().commit()
    settings = """
workchain_hierarchy:
  MPDSStructureWorkChain:
    BaseCrystalWorkChain: [CrystalParallelCalculation]
  BaseCrystalWorkChain: {}
monitor_filters:
  compounds: [LiF, NaCl]
"""
    rejection = Mock(status_code=503)
    rejection.json.return_value = {"detail": "secret"}
    with patch.object(audit, "has_publishable_results", return_value=True), patch.object(
        daemon, "has_publishable_results", return_value=True
    ), patch.object(daemon, "select_archive_bases", side_effect=lambda bases, *a, **k: bases), patch(
        "requests.post", side_effect=[Mock(status_code=200), rejection]
    ) as post:
        code, text = cli(SEND, yaml=settings)
        assert code == 1 and post.call_count == 2
        assert text.count(f"NaCl - {base.pk} - ok") == 1
        assert "hierarchy mismatch" in text and "compound filter" in text
        assert "Summary: 1 ok, 1 NOT OK, 0 pending, 2 skipped" in text
        assert "archives uploaded: 1; archive uploads failed: 1" in text
        assert [node.pk for node in daemon.generate_parent_archive.call_args.kwargs[
            "base_nodes"
        ]] == [eligible.pk]
        assert parent.base.extras.get(ARCHIVE) is True
        assert ARCHIVE not in other.base.extras.all
        assert cli(SEND, "--parent-pk", str(parent.pk))[0] == 0
        assert "reported by caller" in cli(SEND, "--parent-pk", str(base.pk))[1]
        assert post.call_count == 2
