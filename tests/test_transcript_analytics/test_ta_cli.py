import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from genesis.transcript_analytics import cli, config


def test_shipped_configuration_defaults_off_and_accepts_private_optin(tmp_path, monkeypatch):
    from genesis import _config_overlay

    monkeypatch.setenv("GENESIS_REPO_ROOT", str(Path(__file__).resolve().parents[2]))
    monkeypatch.delenv("GENESIS_TRANSCRIPT_ANALYTICS_DISABLED", raising=False)
    monkeypatch.setattr(_config_overlay, "_user_config_dir", lambda: tmp_path)
    assert config.load().enabled is False
    (tmp_path / "transcript_analytics.local.yaml").write_text("enabled: true\n")
    assert config.load().enabled is True


@pytest.mark.parametrize('option', ['--max-rows', '--cell-width'])
@pytest.mark.parametrize('value', ['-1', '-100', '1.5', 'nan'])
def test_sql_display_limits_reject_invalid_input_before_admission(monkeypatch, option, value):
    def unexpected_config(*args, **kwargs):
        pytest.fail('invalid display input reached configuration/admission')
    monkeypatch.setattr(config, 'load', unexpected_config)
    with pytest.raises(SystemExit) as error:
        cli.main(['sql', 'SELECT 1', option, value])
    assert error.value.code == 2


@pytest.mark.parametrize('value', [0, 1, 120])
def test_sql_zero_and_positive_display_limits_remain_supported(value):
    import argparse
    parser = argparse.ArgumentParser()
    cli._configure(parser)
    args = parser.parse_args(['sql', 'SELECT 1', '--max-rows', str(value), '--cell-width', str(value)])
    assert args.max_rows == args.cell_width == value
    assert cli._cell('abcd', 0) == '…(+4 chars)'


def test_disabled_and_help_never_import_analytics_dependencies(tmp_path):
    # Import blocker is stronger than having optional libraries installed locally.
    source = str(Path(__file__).resolve().parents[2] / "src")
    code = """
import sys
sys.path.insert(0, sys.argv[1])
class Block:
 def find_spec(self, fullname, *args):
  if fullname.split('.')[0] in ('duckdb', 'pyarrow'): raise AssertionError(fullname)
sys.meta_path.insert(0, Block())
from genesis.transcript_analytics import cli, config
config.load = lambda: config.Config()
assert cli.main(['status']) == 0
try: cli.main(['--help'])
except SystemExit as e: assert e.code == 0
"""
    result = subprocess.run([sys.executable, "-c", code, source], text=True, capture_output=True)
    assert result.returncode == 0, result.stderr


def test_disabled_collection_requires_optin(monkeypatch, capsys):
    monkeypatch.setattr(config, "load", lambda: config.Config())
    assert cli.main(["ingest"]) == 2
    assert json.loads(capsys.readouterr().out)["enabled"] is False
    assert cli.main(["ingest", "--timer"]) == 0


def test_invalid_config_does_not_collect(monkeypatch):
    def bad():
        raise ValueError("synthetic invalid configuration")

    monkeypatch.setattr(config, "load", bad)
    assert cli.main(["ingest"]) == 2


@pytest.mark.parametrize("missing", [("duckdb",), ("pyarrow",), ("duckdb", "pyarrow"), ()])
def test_dependency_guidance_matches_actual_extra_installation(monkeypatch, capsys, tmp_path, missing):
    import importlib.util
    from unittest.mock import Mock

    from genesis.transcript_analytics import resources

    monkeypatch.setattr(config, "load", lambda: config.Config(enabled=True, data_dir=tmp_path))
    real_find = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None if name in missing else real_find(name))
    admission = Mock(return_value=75)
    monkeypatch.setattr(resources, "ensure_capped", admission)
    result = cli.main(["ingest"])
    if missing:
        assert result == 2
        admission.assert_not_called()
        report = json.loads(capsys.readouterr().out)
        assert report["unavailable"] == list(missing)
        assert "transcript-analytics" in report["action"]
        assert "docs/reference/transcript-analytics.md" in report["action"]
        assert "bootstrap" not in report["action"]
    else:
        assert result == 75
        admission.assert_called_once()


def test_ingest_returns_deferred_when_snapshot_lock_busy(tmp_path, monkeypatch, capsys):
    import argparse

    from genesis.transcript_analytics import derive, store

    monkeypatch.setattr(store, "ingest", lambda *a, **kw: {"failed": 0})
    monkeypatch.setattr(derive, "is_current", lambda *a: False)

    def busy(*args, **kwargs):
        assert kwargs == {"if_stale": True}
        raise store.Busy("busy")

    monkeypatch.setattr(derive, "build", busy)
    args = argparse.Namespace(
        timer=False, projects=tmp_path, data=tmp_path, since=None, no_derive=False
    )
    assert cli.cmd_ingest(args) == 75
    assert json.loads(capsys.readouterr().out)["derived"] == "skipped: lock busy"


@pytest.fixture
def timer_store(tmp_path, monkeypatch):
    from genesis.transcript_analytics import resources

    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
    monkeypatch.delenv("GENESIS_TRANSCRIPT_ANALYTICS_DISABLED", raising=False)
    data = tmp_path / "analytics" / "transcripts"
    monkeypatch.setattr(config, "load", lambda: config.Config(enabled=True, data_dir=data))
    monkeypatch.setattr(resources, "ensure_capped", lambda *_: None)
    return claude_home / "projects", data


@pytest.mark.parametrize("create_store", [False, True])
def test_timer_skips_missing_default_projects_on_first_run(timer_store, capsys, create_store):
    _, data = timer_store
    if create_store:
        data.mkdir(parents=True)

    assert cli.main(["ingest", "--timer"]) == 75
    output = capsys.readouterr()
    assert "waiting for Claude Code" in output.out
    assert output.err == ""
    if create_store:
        assert list(data.iterdir()) == []
    else:
        assert not data.parent.exists()


@pytest.mark.parametrize("layout", ["binding", "flat-v1", "record-v5", "unknown"])
def test_timer_reports_missing_default_projects_for_nonfresh_stores(timer_store, capsys, layout):
    projects, data = timer_store
    projects.parent.mkdir()
    if layout in {"flat-v1", "record-v5"}:
        shutil.copytree(Path(__file__).parent / "fixtures" / layout, data, symlinks=True)
        assert not (data / "projects-root.json").exists()
    else:
        data.mkdir(parents=True)
        name = "projects-root.json" if layout == "binding" else "unknown-state"
        (data / name).write_text(json.dumps({"projects_root": str(projects)}))
    entries = sorted(data.rglob("*"))

    assert cli.main(["ingest", "--timer"]) == 1
    assert str(projects) in capsys.readouterr().err
    assert sorted(data.rglob("*")) == entries


@pytest.mark.parametrize("kind", ["file", "dangling-link", "dangling-parent"])
def test_timer_reports_missing_projects_for_invalid_store_paths(timer_store, capsys, kind):
    projects, data = timer_store
    if kind == "dangling-parent":
        data.parent.symlink_to(data.parent.parent / "unavailable")
    else:
        data.parent.mkdir()
        if kind == "file":
            data.touch()
        else:
            data.symlink_to(data.parent / "unavailable")

    assert cli.main(["ingest", "--timer"]) == 1
    assert "transcript analytics:" in capsys.readouterr().err
    assert not projects.exists()


@pytest.mark.parametrize("unreadable", ["projects", "store"])
def test_timer_reports_unreadable_paths(timer_store, monkeypatch, capsys, unreadable):
    projects, data = timer_store
    if unreadable == "projects":
        original = Path.lstat

        def lstat(path):
            if path == projects:
                raise PermissionError(f"cannot inspect {path}")
            return original(path)

        monkeypatch.setattr(Path, "lstat", lstat)
        target = projects
    else:
        data.mkdir(parents=True)
        original = os.scandir

        def scandir(path):
            if path == data:
                raise PermissionError(f"cannot inspect {path}")
            return original(path)

        monkeypatch.setattr(os, "scandir", scandir)
        target = data

    assert cli.main(["ingest", "--timer"]) == 1
    assert f"cannot inspect {target}" in capsys.readouterr().err


def test_timer_errors_on_dangling_default_projects_link(timer_store, capsys):
    projects, _ = timer_store
    projects.parent.mkdir()
    target = projects.parent / "unavailable"
    projects.symlink_to(target)

    assert cli.main(["ingest", "--timer"]) == 1
    assert str(target) in capsys.readouterr().err


@pytest.mark.parametrize("target_exists", [False, True])
def test_timer_distinguishes_working_from_dangling_projects_parent(timer_store, capsys, target_exists):
    projects, data = timer_store
    target = projects.parent.parent / "linked-claude"
    if target_exists:
        target.mkdir()
    projects.parent.symlink_to(target)

    assert cli.main(["ingest", "--timer"]) == (75 if target_exists else 1)
    output = capsys.readouterr()
    if target_exists:
        assert "waiting for Claude Code" in output.out
    else:
        assert str(projects.parent) in output.err
    assert not data.exists()


def test_missing_projects_still_errors_for_manual_or_nondefault_ingest(timer_store, capsys):
    projects, _ = timer_store
    projects.parent.mkdir()
    assert cli.main(["ingest"]) == 1
    assert str(projects) in capsys.readouterr().err

    custom = projects.parent / "custom-projects"
    assert cli.main(["--projects", str(custom), "ingest", "--timer"]) == 1
    assert str(custom) in capsys.readouterr().err


def test_first_run_projects_check_respects_the_writer_lock(timer_store, capsys):
    from genesis.transcript_analytics import locks, store

    _, data = timer_store
    with locks.writer(store.DEFAULT_LOCK):
        assert cli.main(["ingest", "--timer"]) == 75
    assert "another ingest/prune is running" in capsys.readouterr().out
    assert not data.exists()


def test_timer_ingests_after_default_projects_appears(timer_store, capsys):
    projects, data = timer_store
    projects.mkdir(parents=True)

    assert cli.main(["ingest", "--timer", "--no-derive"]) == 0
    assert json.loads(capsys.readouterr().out)["sources"] == 0
    assert json.loads((data / "projects-root.json").read_text()) == {
        "projects_root": str(projects.resolve()),
    }


def test_ingest_stdout_stays_json_when_the_sweep_removes_folders(tmp_path, monkeypatch, capsys):
    """The sweep's housekeeping line goes to stderr; stdout is the JSON summary."""
    import argparse

    from genesis.transcript_analytics import derive, spill, store

    monkeypatch.setattr(spill, "sweep", lambda: 3)
    monkeypatch.setattr(store, "ingest", lambda *a, **kw: {"failed": 0})
    monkeypatch.setattr(derive, "is_current", lambda *a: True)
    args = argparse.Namespace(
        timer=False, projects=tmp_path, data=tmp_path, since=None, no_derive=False
    )
    cli.cmd_ingest(args)
    out, err = capsys.readouterr()
    assert json.loads(out)["failed"] == 0
    assert "removed 3 orphaned spill folder(s)" in err


def test_a_failing_sweep_never_blocks_the_ingest(tmp_path, monkeypatch, capsys):
    import argparse

    from genesis.transcript_analytics import spill, store

    def broken():
        raise ValueError("spill namespace is not a private, owned directory")

    monkeypatch.setattr(spill, "sweep", broken)
    monkeypatch.setattr(store, "ingest", lambda *a, **kw: {"failed": 0})
    args = argparse.Namespace(
        timer=False, projects=tmp_path, data=tmp_path, since=None, no_derive=True
    )
    assert cli.cmd_ingest(args) == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["failed"] == 0
    assert "spill sweep skipped" in err


def test_ingest_root_adoption_is_explicit(tmp_path, monkeypatch, capsys):
    import argparse

    from genesis.transcript_analytics import store

    calls = []

    def ingest(*a, **kw):
        calls.append(kw)
        return {"failed": 0}

    monkeypatch.setattr(store, "ingest", ingest)
    args = argparse.Namespace(
        timer=False,
        projects=tmp_path,
        data=tmp_path,
        since=None,
        no_derive=True,
        adopt_projects_root=True,
    )
    assert cli.cmd_ingest(args) == 0
    assert calls == [{"since_days": None, "adopt_projects_root": True}]


def test_status_tolerates_corrupt_marker_stats_and_counts_snapshots(tmp_path, monkeypatch, capsys):
    import argparse

    import pyarrow as pa
    import pyarrow.parquet as pq

    from genesis.transcript_analytics import store

    data = tmp_path / "store"
    data.mkdir()
    bad = data / f"{store.MARKER}__{'a' * 16}.parquet"
    bad.write_bytes(b"not parquet")
    stats = data / f"{store.MARKER}__{'b' * 16}.parquet"
    table = pa.table({"value": [1]}).replace_schema_metadata({b"ta.stats": b'{"malformed":"bad"}'})
    pq.write_table(table, stats)
    (data / "derived" / "old").mkdir(parents=True)
    snapshot = data / "derived" / "old" / "snapshot.parquet"
    snapshot.write_bytes(b"x" * 2**20)
    (data / "derived" / "current").symlink_to("old", target_is_directory=True)
    (data / "derived" / "current" / "MANIFEST.json").write_text('{"views_version": "stale"}')
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "large.parquet").write_bytes(b"x" * 2**20)
    (data / "linked").symlink_to(outside, target_is_directory=True)
    (data / "file.parquet").symlink_to(outside / "large.parquet")
    monkeypatch.setattr(store, "discover", lambda *a: [])
    monkeypatch.setattr(store, "compatible_sources", lambda *a: ([], [{"reason": "corrupt"}]))
    assert cli.cmd_status(argparse.Namespace(data=data, projects=tmp_path)) == 0
    out = json.loads(capsys.readouterr().out)
    assert len(out["marker_errors"]) == 2
    assert out["malformed_lines"] == 0
    assert out["snapshot_store_mb"] == 1.0
    assert out["store_mb"] == 1.0
    assert out["coverage"]["excluded"]


def test_status_does_not_descend_into_symlink_data_root(tmp_path, monkeypatch, capsys):
    import argparse

    from genesis.transcript_analytics import store

    outside = tmp_path / "outside"
    (outside / "derived" / "old").mkdir(parents=True)
    (outside / "derived" / "old" / "view.parquet").write_bytes(b"x" * 2**20)
    data = tmp_path / "linked"
    data.symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(store, "discover", lambda *a: [])
    monkeypatch.setattr(store, "compatible_sources", lambda *a: ([], []))
    cli.cmd_status(argparse.Namespace(data=data, projects=tmp_path))
    out = json.loads(capsys.readouterr().out)
    assert out["store_mb"] == out["source_store_mb"] == out["snapshot_store_mb"] == 0
    assert out["size_errors"] == ["data directory is a symlink"]


def test_status_classifies_source_and_snapshot_bytes_in_one_walk(tmp_path, monkeypatch):
    source = tmp_path / "fragments__x.parquet"
    source.write_bytes(b"source")
    (tmp_path / "derived" / "old").mkdir(parents=True)
    (tmp_path / "derived" / "old" / "turns.parquet").write_bytes(b"snapshot")
    walks = []
    original = cli.os.walk

    def once(*args, **kwargs):
        walks.append(args)
        yield from original(*args, **kwargs)

    monkeypatch.setattr(cli.os, "walk", once)
    assert cli._parquet_bytes(tmp_path) == (6, 8, [])
    assert len(walks) == 1


@pytest.mark.parametrize("window", ["0", "-1", "nan", "inf", "-inf"])
def test_ingestion_window_parser_rejects_invalid_values(window):
    import argparse

    parser = argparse.ArgumentParser()
    cli._configure(parser)
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["ingest", "--since", window])
    assert exc.value.code == 2


@pytest.mark.parametrize("window", [0, -1, float("nan"), float("inf"), True])
def test_direct_ingest_handler_rejects_window_before_store(window, tmp_path, monkeypatch):
    import argparse

    from genesis.transcript_analytics import store

    calls = []
    monkeypatch.setattr(store, "ingest", lambda *args, **kwargs: calls.append(args))
    with pytest.raises(argparse.ArgumentTypeError):
        cli.cmd_ingest(argparse.Namespace(since=window))
    assert not calls


def test_status_reports_unreadable_source_fingerprint(tmp_path, monkeypatch, capsys):
    import argparse

    from genesis.transcript_analytics import store

    source = tmp_path / "session.jsonl"
    source.write_text("{}\n")
    monkeypatch.setattr(store, "discover", lambda *args: [(source, source.name)])

    def unavailable(*args):
        raise ValueError("agent metadata is a symlink")

    monkeypatch.setattr(store, "source_fingerprint", unavailable)
    monkeypatch.setattr(store, "compatible_sources", lambda *args: ([], []))
    assert cli.cmd_status(argparse.Namespace(data=tmp_path, projects=tmp_path)) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["stale_or_unbuilt"] == 1
    assert out["source_errors"][0]["source"] == source.name
