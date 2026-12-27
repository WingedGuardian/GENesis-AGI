"""Remote configuration and owner commands write rows only; bearer values stay unread."""

import argparse
import json
import os
import secrets

import aiosqlite
import pytest

from genesis.db.schema import TABLES
from genesis.peers import remotes
from genesis.peers.cli import add_parser, execute
from genesis.peers.registry import PeerRegistry

URL = "https://genesis-b.example/v1/agent/a2a"
NAME = "GENESIS_REMOTE_GENESIS_B_TOKEN"


def parser():
    p = argparse.ArgumentParser()
    add_parser(p.add_subparsers(dest="command"))
    return p


async def run(registry, command):
    await execute(parser().parse_args(["peers", *command.split()]), registry)


@pytest.fixture
async def registry(tmp_path, monkeypatch):
    for name in list(os.environ):
        if name.startswith("GENESIS_") and name.endswith("_TOKEN"):
            monkeypatch.delenv(name)
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)
    # add() loads secrets.env into os.environ; recording NAME as unset makes the
    # fixture remove whatever value that load leaves behind.
    monkeypatch.setenv(NAME, "")
    monkeypatch.delenv(NAME)
    secrets_file = tmp_path / "secrets.env"
    secrets_file.write_text("GENESIS_TEST_PLACEHOLDER=1\n")
    monkeypatch.setattr("genesis.env.secrets_path", lambda: secrets_file)
    path = tmp_path / "peers.db"
    async with aiosqlite.connect(path) as db:
        for name in ("peer_settings", "peers", "peer_grants", "peer_remotes", "peer_collected"):
            await db.execute(TABLES[name])
        await db.commit()
    registry = PeerRegistry(path)
    await registry.register("genesis-b", same_owner=True, token_name="GENESIS_PEER_GENESIS_B_TOKEN")
    registry.secrets_file = secrets_file
    return registry


def remote_token(registry, value=None):
    value = value or secrets.token_urlsafe(32)
    registry.secrets_file.write_text(f"{NAME}={value}\n")
    return value


async def collected_row(registry, message, state, *, context="c1", in_text="question"):
    async with registry.transaction() as db:
        peer = await (
            await db.execute("SELECT epoch FROM peers WHERE peer_id='genesis-b'")
        ).fetchone()
        await db.execute(
            "INSERT INTO peer_collected(peer_id,epoch,remote_message_id,remote_context_id,state,"
            "in_text,out_text,collected_at) VALUES('genesis-b',?,?,?,?,?,?,'2026-01-01T00:00:00Z')",
            (
                peer[0],
                message,
                context,
                state,
                in_text,
                "answer" if state == "reply_held" else None,
            ),
        )


async def test_add_reads_secrets_env_and_stores_the_name_only(registry, capsys):
    value = remote_token(registry)
    await run(registry, f"remote add genesis-b --url {URL} --token-name {NAME}")
    await run(registry, "remote list")
    output = capsys.readouterr().out
    listed = json.loads(output)["remotes"]
    assert [(r["peer_id"], r["url"], r["token_name"], r["enabled"]) for r in listed] == [
        ("genesis-b", URL, NAME, 1)
    ]
    assert value not in output
    async with registry.connection() as db:
        rows = await (await db.execute("SELECT * FROM peer_remotes")).fetchall()
    assert all(value not in str(tuple(row)) for row in rows)


async def test_add_again_updates_the_url(registry):
    remote_token(registry)
    await remotes.add(registry, "genesis-b", URL, NAME)
    moved = "https://genesis-b2.example/v1/agent/a2a"
    await remotes.add(registry, "genesis-b", moved, NAME)
    assert [r["url"] for r in await remotes.rows(registry)] == [moved]


@pytest.mark.parametrize(
    "url",
    [
        "http://genesis-b.example/v1/agent/a2a",
        "https://genesis-b.example/v1/agent",
        "https://genesis-b.example/v1/agent/a2a?x=1",
        "https://user@genesis-b.example/v1/agent/a2a",
    ],
)
async def test_add_refuses_a_bad_url(registry, url):
    remote_token(registry)
    with pytest.raises(ValueError):
        await remotes.add(registry, "genesis-b", url, NAME)


@pytest.mark.parametrize(
    "name",
    [
        "GENESIS_PEER_GENESIS_B_TOKEN",
        "GENESIS_REMOTE_b_TOKEN",
        "REMOTE_B_TOKEN",
    ],
)
async def test_add_refuses_a_name_outside_the_family(registry, name):
    remote_token(registry)
    with pytest.raises(ValueError):
        await remotes.add(registry, "genesis-b", URL, name)


async def test_add_refuses_a_missing_value(registry):
    with pytest.raises(ValueError, match="missing or not distinct"):
        await remotes.add(registry, "genesis-b", URL, NAME)


async def test_add_refuses_a_value_equal_to_another_token(registry, monkeypatch):
    # The same value under two names would switch off this install's peer API.
    value = remote_token(registry)
    monkeypatch.setenv("GENESIS_PEER_GENESIS_B_TOKEN", value)
    with pytest.raises(ValueError, match="missing or not distinct"):
        await remotes.add(registry, "genesis-b", URL, NAME)
    assert await remotes.rows(registry) == []


@pytest.mark.parametrize("case", ["unknown", "inactive", "cross_owner"])
async def test_add_refuses_a_peer_that_is_not_enrolled_active_same_owner(
    registry, case, monkeypatch
):
    peer = "genesis-b"
    if case == "unknown":
        peer = "genesis-c"
    elif case == "inactive":
        await registry.revoke("genesis-b")
    else:
        await registry.register("genesis-c", same_owner=False, token_name="GENESIS_PEER_C_TOKEN")
        peer = "genesis-c"
    name = "GENESIS_REMOTE_" + peer.upper().replace("-", "_") + "_TOKEN"
    registry.secrets_file.write_text(f"{name}={secrets.token_urlsafe(32)}\n")
    monkeypatch.setenv(name, "")  # recorded, so the fixture removes what add() loads
    with pytest.raises(ValueError, match="enrolled, active, same-owner"):
        await remotes.add(registry, peer, URL, name)


async def test_disable_enable_and_unknown_remote(registry):
    remote_token(registry)
    await remotes.add(registry, "genesis-b", URL, NAME)
    await run(registry, "remote disable genesis-b")
    assert (await remotes.rows(registry))[0]["enabled"] == 0
    await run(registry, "remote enable genesis-b")
    assert (await remotes.rows(registry))[0]["enabled"] == 1
    with pytest.raises(ValueError):
        await remotes.set_enabled(registry, "genesis-c", False)


async def test_remove_waits_for_open_work_unless_dropped(registry, capsys):
    remote_token(registry)
    await remotes.add(registry, "genesis-b", URL, NAME)
    await collected_row(registry, "m-limited", "limited")
    await collected_row(registry, "m-admitted", "admitted")
    await collected_row(registry, "m-done", "replied")
    with pytest.raises(ValueError, match="--drop-held"):
        await remotes.remove(registry, "genesis-b")
    assert len(await remotes.rows(registry)) == 1

    await run(registry, "remote remove genesis-b --drop-held")
    assert json.loads(capsys.readouterr().out) == {"removed": False, "waiting": 2}
    assert (await remotes.rows(registry))[0]["enabled"] == 0
    actions = {
        r["remote_message_id"]: r["owner_action"]
        for r in await remotes.collected(registry, "genesis-b")
    }
    assert actions == {"m-limited": "drop", "m-admitted": "drop", "m-done": None}

    async with registry.transaction() as db:  # what the collector does on its next ticks
        await db.execute("UPDATE peer_collected SET state='failed',owner_action=NULL")
    assert await remotes.remove(registry, "genesis-b") == {"removed": True, "waiting": 0}
    assert await remotes.rows(registry) == []


async def test_collected_list_shows_sizes_never_text(registry, capsys):
    await collected_row(registry, "m1", "reply_held", in_text="secret question")
    await run(registry, "collected list genesis-b")
    output = capsys.readouterr().out
    (row,) = json.loads(output)["collected"]
    assert (row["state"], row["in_bytes"], row["out_bytes"]) == ("reply_held", 15, 6)
    assert "secret question" not in output
    await run(registry, "collected list genesis-b --state limited")
    assert json.loads(capsys.readouterr().out) == {"collected": []}


async def test_collected_show_prints_both_texts(registry, capsys):
    await collected_row(registry, "m1", "reply_held", in_text="the question")
    await run(registry, "collected show genesis-b --message m1")
    (row,) = json.loads(capsys.readouterr().out)["messages"]
    assert (row["in_text"], row["out_text"]) == ("the question", "answer")
    with pytest.raises(ValueError):
        await remotes.show(registry, "genesis-b", "missing")


async def test_release_and_drop_mark_only_the_states_they_accept(registry, capsys):
    for message, state in [
        ("m-limited", "limited"),
        ("m-held", "reply_held"),
        ("m-pending", "reply_pending"),
        ("m-admitted", "admitted"),
        ("m-done", "replied"),
    ]:
        await collected_row(registry, message, state)

    await run(registry, "collected release genesis-b --all")
    assert json.loads(capsys.readouterr().out)["marked"] == 2
    actions = {
        r["remote_message_id"]: r["owner_action"]
        for r in await remotes.collected(registry, "genesis-b")
    }
    assert actions == {
        "m-limited": "release",
        "m-held": "release",
        "m-pending": None,
        "m-admitted": None,
        "m-done": None,
    }

    with pytest.raises(ValueError, match="does not apply"):
        await remotes.mark(registry, "genesis-b", "drop", "m-admitted")
    with pytest.raises(ValueError, match="does not apply"):
        await remotes.mark(registry, "genesis-b", "release", "m-pending")
    with pytest.raises(ValueError, match="unknown"):
        await remotes.mark(registry, "genesis-b", "drop", "missing")

    await run(registry, "collected drop genesis-b --message m-pending")
    assert json.loads(capsys.readouterr().out)["marked"] == 1
    await run(registry, "collected drop genesis-b --all")
    actions = {
        r["remote_message_id"]: r["owner_action"]
        for r in await remotes.collected(registry, "genesis-b")
    }
    assert actions == {
        "m-limited": "drop",
        "m-held": "drop",
        "m-pending": "drop",
        "m-admitted": None,
        "m-done": None,
    }


def test_release_and_drop_need_one_message_or_all():
    for command in ("collected release genesis-b", "collected drop genesis-b --all --message m"):
        with pytest.raises(SystemExit):
            parser().parse_args(["peers", *command.split()])


async def test_the_tables_reject_an_unknown_state_or_action(registry):
    with pytest.raises(Exception, match="CHECK"):
        await collected_row(registry, "m1", "released")
    await collected_row(registry, "m2", "limited")
    with pytest.raises(Exception, match="CHECK"):
        async with registry.transaction() as db:
            await db.execute("UPDATE peer_collected SET owner_action='resend'")


async def test_migration_matches_the_canonical_schema(tmp_path):
    import importlib

    migration = importlib.import_module("genesis.db.migrations.20261211041500_peer_collection")
    async with (
        aiosqlite.connect(tmp_path / "migrated.db") as migrated,
        aiosqlite.connect(tmp_path / "canonical.db") as canonical,
    ):
        for db in (migrated, canonical):
            await db.execute(TABLES["peers"])
        await migration.up(migrated)
        for name in ("peer_remotes", "peer_collected"):
            await canonical.execute(TABLES[name])

        async def ddl(db, table):
            row = await (
                await db.execute("SELECT sql FROM sqlite_master WHERE name=?", (table,))
            ).fetchone()
            return " ".join(row[0].split())  # whole DDL: columns, CHECKs and keys

        for table in ("peer_remotes", "peer_collected"):
            assert await ddl(migrated, table) == await ddl(canonical, table)


async def test_a_mistyped_peer_or_state_is_refused_not_read_as_empty(registry, capsys):
    for call in (
        remotes.collected(registry, "genesis-bb"),
        remotes.mark(registry, "genesis-bb", "release"),
        remotes.show(registry, "genesis-bb", "m1"),
        remotes.collected(registry, "genesis-b", "limted"),
    ):
        with pytest.raises(remotes.Refusal):
            await call
    with pytest.raises(SystemExit):
        parser().parse_args(["peers", "collected", "list", "genesis-b", "--state", "limted"])


def test_a_refusal_prints_its_rule_and_never_a_value(registry, monkeypatch, capsys):
    from genesis.peers import cli

    monkeypatch.setattr(cli, "PeerRegistry", lambda: registry)
    args = parser().parse_args(
        ["peers", "remote", "add", "genesis-b", "--url", URL, "--token-name", NAME]
    )
    assert cli._cmd(args) == 1
    assert "remote credential missing or not distinct" in capsys.readouterr().err


async def test_add_accepts_an_ip_host(registry):
    remote_token(registry)
    await remotes.add(registry, "genesis-b", "https://192.0.2.10/v1/agent/a2a", NAME)


@pytest.mark.parametrize("secret", ["internal_api_token", "flask_secret_key"])
async def test_add_refuses_a_value_equal_to_a_local_secret_file(
    registry, monkeypatch, tmp_path, secret
):
    monkeypatch.delenv("GENESIS_HOME", raising=False)
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    value = remote_token(registry)
    (tmp_path / ".genesis").mkdir(exist_ok=True)
    (tmp_path / ".genesis" / secret).write_text(value + "\n")
    with pytest.raises(remotes.Refusal, match="missing or not distinct"):
        await remotes.add(registry, "genesis-b", URL, NAME)


async def test_one_credential_name_belongs_to_one_remote(registry, monkeypatch):
    """Two remotes sharing a name would send one bearer to two installs."""
    remote_token(registry)
    await remotes.add(registry, "genesis-b", URL, NAME)
    await registry.register(
        "genesis_b", same_owner=True, token_name="GENESIS_PEER_GENESIS_B2_TOKEN"
    )
    with pytest.raises(remotes.Refusal, match="already used by another remote"):
        await remotes.add(registry, "genesis_b", "https://other.example/v1/agent/a2a", NAME)
    assert [r["peer_id"] for r in await remotes.rows(registry)] == ["genesis-b"]


@pytest.mark.parametrize("content", ['DASHBOARD_PASSWORD="unterminated\n{NAME}=VALUE\n', None])
async def test_add_refuses_when_secrets_env_cannot_be_read_completely(registry, content):
    """A partly parsed file could hide a credential the server still holds."""
    if content is None:
        registry.secrets_file.unlink()
    else:
        value = secrets.token_urlsafe(32)
        registry.secrets_file.write_text(content.replace("{NAME}", NAME).replace("VALUE", value))
    with pytest.raises(remotes.Refusal, match="cannot be read completely"):
        await remotes.add(registry, "genesis-b", URL, NAME)
    assert await remotes.rows(registry) == []
