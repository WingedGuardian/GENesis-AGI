"""Configuration topics: reconciled from install configuration on every start.

A handoff peer, a roster model and an enrolled agent peer each hold one live
topic keyed by ``config_ref``; a removed entry retires its topic and a re-added
one restores it, and a concept entity spelled exactly like a configured model's
name joins that model's topic (AM-5). The real loaders run against overlays
written into the per-test config dir that the suite-wide isolation fixture
points them at.
"""

from __future__ import annotations

import logging

import aiosqlite
import pytest

from genesis.db.crud import topics
from genesis.db.schema import create_all_tables
from genesis.memory import topic_config
from genesis.runtime.init import topics as topics_init

NOW = "2026-12-01T00:00:00+00:00"


@pytest.fixture
def overlay(tmp_path):
    """Write an install overlay where the isolated loaders look for it."""
    user_dir = tmp_path / "user-config-isolated"
    user_dir.mkdir(exist_ok=True)

    def write(name: str, text: str) -> None:
        (user_dir / name).write_text(text)

    return write


@pytest.fixture
async def db():
    async with aiosqlite.connect(":memory:") as conn:
        await create_all_tables(conn)
        await conn.commit()
        yield conn


async def _live(db) -> dict[str, str]:
    rows = await (
        await db.execute(
            "SELECT config_ref, id FROM topics WHERE config_ref IS NOT NULL AND retired_at IS NULL"
        )
    ).fetchall()
    return dict(rows)


async def _names(db, topic_id: str) -> dict[str, tuple]:
    rows = await (
        await db.execute(
            "SELECT name, source_class, generic, generic_set_by FROM topic_names "
            "WHERE topic_id = ? AND retired_at IS NULL",
            (topic_id,),
        )
    ).fetchall()
    return {r[0]: tuple(r[1:]) for r in rows}


async def _version(db) -> int | None:
    row = await (await db.execute("SELECT version FROM topic_meta")).fetchone()
    return None if row is None else row[0]


async def _concept(db, entity_id: str, name: str) -> None:
    await db.execute(
        "INSERT INTO entities (entity_id, name, norm_name, entity_type, created_at, updated_at) "
        "VALUES (?, ?, ?, 'concept', ?, ?)",
        (entity_id, name, entity_id, NOW, NOW),
    )
    await db.commit()


async def _agent(db, peer_id: str, active: int = 1) -> None:
    await db.execute(
        "INSERT INTO peers (peer_id, epoch, same_owner, daily_allowance, active) "
        "VALUES (?, 'e1', 1, 10, ?)",
        (peer_id, active),
    )
    await db.commit()


async def _member_topic(db, entity_id: str) -> str | None:
    row = await (
        await db.execute(
            "SELECT topic_id FROM topic_members WHERE entity_id = ? AND retired_at IS NULL",
            (entity_id,),
        )
    ).fetchone()
    return None if row is None else row[0]


PEER = """
peers:
  twin:
    ssh_host: peer-host
    root: /srv/genesis
    names: ["The twin install", "the far install"]
"""
MODEL_X = "models:\n  model-x:\n    model_id: model-x\n"


async def test_a_peer_gives_a_topic_and_its_listed_names_are_config_and_never_generic(db, overlay):
    overlay("peers.local.yaml", PEER)
    await topic_config.ensure_config_topics(db)
    topic_id = (await _live(db))["peer:twin"]
    assert await _names(db, topic_id) == {
        "twin": ("config", 0, None),
        "the twin install": ("config", 0, "config"),
        "the far install": ("config", 0, "config"),
    }
    kind = await (await db.execute("SELECT kind FROM topics WHERE id = ?", (topic_id,))).fetchone()
    assert kind == ("named",)
    assert not db.in_transaction


async def test_removing_a_peer_retires_its_topic_and_re_adding_restores_it(db, overlay):
    overlay("peers.local.yaml", PEER)
    await topic_config.ensure_config_topics(db)
    old = (await _live(db))["peer:twin"]
    overlay("peers.local.yaml", "peers: {}\n")
    await topic_config.ensure_config_topics(db)
    assert "peer:twin" not in await _live(db)
    retired = await (
        await db.execute("SELECT retired_at FROM topics WHERE id = ?", (old,))
    ).fetchone()
    assert retired[0] is not None
    assert await _names(db, old) == {}  # its config names went with it
    overlay("peers.local.yaml", PEER)
    counts = await topic_config.ensure_config_topics(db)
    assert (await _live(db))["peer:twin"] == old
    assert set(await _names(db, old)) == {"twin", "the twin install", "the far install"}
    assert counts["topics_restored"] == 1 and not counts.get("topics_created")


async def test_an_edited_names_list_adds_and_retires_names(db, overlay):
    overlay("peers.local.yaml", PEER)
    await topic_config.ensure_config_topics(db)
    overlay("peers.local.yaml", PEER.replace('"the far install"', '"the near install"'))
    await topic_config.ensure_config_topics(db)
    names = await _names(db, (await _live(db))["peer:twin"])
    assert set(names) == {"twin", "the twin install", "the near install"}


@pytest.mark.parametrize("bad", ['"the twin install"', "[the twin install, 7]", "{a: b}"])
async def test_a_malformed_names_value_keeps_the_listed_senses_live(db, overlay, bad):
    overlay("peers.local.yaml", PEER)
    await topic_config.ensure_config_topics(db)
    overlay("peers.local.yaml", PEER.replace('["The twin install", "the far install"]', bad))
    counts = await topic_config.ensure_config_topics(db)
    names = await _names(db, (await _live(db))["peer:twin"])
    assert set(names) == {"twin", "the twin install", "the far install"}
    assert not counts.get("names_retired") and not counts.get("names_added")


async def test_a_malformed_names_value_on_a_new_peer_still_gives_its_own_name(db, overlay):
    overlay("peers.local.yaml", PEER.replace('["The twin install", "the far install"]', '"x"'))
    await topic_config.ensure_config_topics(db)
    assert set(await _names(db, (await _live(db))["peer:twin"])) == {"twin"}


async def test_a_malformed_peer_overlay_raises_nothing_and_skips_peers(db, overlay, caplog):
    overlay("peers.local.yaml", PEER)
    await topic_config.ensure_config_topics(db)
    overlay("peers.local.yaml", "peers: [unclosed\n")
    await _agent(db, "peer-a")
    with caplog.at_level(logging.WARNING, logger=topic_config.__name__):
        counts = await topic_config.ensure_config_topics(db)
    live = await _live(db)
    assert "peer:twin" in live, "an unreadable overlay must not read as 'no peers'"
    assert {"model:claude", "agent:peer-a"} <= set(live)
    assert counts["sources_skipped"] == 1
    assert "peers" in caplog.text


async def test_roster_models_give_topics_and_routing_slugs_give_none(db, overlay):
    overlay("cc_roster.local.yaml", MODEL_X)
    await topic_config.ensure_config_topics(db)
    assert set(await _live(db)) == {"model:claude", "model:model-x"}
    names = await _names(db, (await _live(db))["model:model-x"])
    assert names == {"model-x": ("config", 0, None)}


async def test_a_model_set_to_null_is_not_configured(db, overlay):
    overlay("cc_roster.local.yaml", MODEL_X)
    await topic_config.ensure_config_topics(db)
    overlay("cc_roster.local.yaml", "models:\n  model-x: null\n  model-y: null\n")
    await topic_config.ensure_config_topics(db)
    assert set(await _live(db)) == {"model:claude"}


async def test_enrolled_agent_peers_give_topics_and_an_inactive_one_retires(db):
    await _agent(db, "peer-a")
    await _agent(db, "peer-b")
    await topic_config.ensure_config_topics(db)
    live = await _live(db)
    assert {"agent:peer-a", "agent:peer-b"} <= set(live)
    assert await _names(db, live["agent:peer-a"]) == {"peer-a": ("config", 0, None)}
    await db.execute("UPDATE peers SET active = 0 WHERE peer_id = 'peer-b'")
    await db.commit()
    await topic_config.ensure_config_topics(db)
    assert "agent:peer-b" not in await _live(db)


async def test_an_existing_name_follows_a_names_list_edit(db, overlay):
    """Listing the peer's own name under names: (or removing it again) updates the
    existing row's generic_set_by, so the store equals a fresh reconcile."""
    bare = "peers:\n  twin:\n    ssh_host: peer-host\n    root: /srv/genesis\n"
    overlay("peers.local.yaml", bare)
    await topic_config.ensure_config_topics(db)
    topic_id = (await _live(db))["peer:twin"]
    assert await _names(db, topic_id) == {"twin": ("config", 0, None)}
    await db.execute("UPDATE topic_names SET generic = 1 WHERE topic_id = ?", (topic_id,))
    await db.commit()
    overlay("peers.local.yaml", bare + '    names: ["twin"]\n')
    await topic_config.ensure_config_topics(db)
    assert await _names(db, topic_id) == {"twin": ("config", 0, "config")}
    overlay("peers.local.yaml", bare)
    await topic_config.ensure_config_topics(db)
    assert await _names(db, topic_id) == {"twin": ("config", 0, None)}


async def test_a_second_run_writes_nothing(db, overlay):
    overlay("peers.local.yaml", PEER)
    await _agent(db, "peer-a")
    await _concept(db, "c-claude", "Claude")
    await topic_config.ensure_config_topics(db)
    version = await _version(db)
    counts = await topic_config.ensure_config_topics(db)
    assert await _version(db) == version
    assert not any(counts.values())


async def test_an_exact_name_concept_is_attached_and_one_in_another_topic_is_not_moved(db, overlay):
    overlay("cc_roster.local.yaml", MODEL_X)
    await _concept(db, "c-x", "`Model-X`")  # edge punctuation and case only
    await _concept(db, "c-x-ish", "model-x notes")  # not the same name
    await _concept(db, "c-claude", "Claude")
    await _concept(db, "c-uni", "ＭＯＤＥＬ-Ｘ")  # fullwidth: equal only after NFKC
    elsewhere = (await topics.add_topic(db, display_name="Claude", kind="concept")).id
    await topics.add_member(db, topic_id=elsewhere, entity_id="c-claude", status="member")
    counts = await topic_config.ensure_config_topics(db)
    live = await _live(db)
    assert await _member_topic(db, "c-x") == live["model:model-x"]
    assert await _member_topic(db, "c-uni") == live["model:model-x"]
    assert await _member_topic(db, "c-x-ish") is None
    assert await _member_topic(db, "c-claude") == elsewhere
    assert counts["concepts_attached"] == 2


async def test_only_a_model_topic_takes_a_concept(db, overlay):
    """AM-5: exact-name attachment is to configured models, not peers or their phrases."""
    overlay("peers.local.yaml", PEER)
    await _agent(db, "peer-a")
    await _concept(db, "c-peer", "Twin")
    await _concept(db, "c-phrase", "the far install")
    await _concept(db, "c-agent", "Peer-A")
    await _concept(db, "c-model", "Claude")
    counts = await topic_config.ensure_config_topics(db)
    for entity_id in ("c-peer", "c-phrase", "c-agent"):
        assert await _member_topic(db, entity_id) is None
    assert await _member_topic(db, "c-model") == (await _live(db))["model:claude"]
    assert counts["concepts_attached"] == 1


async def test_a_concept_freed_by_a_retired_model_rejoins_it_on_re_add(db, overlay):
    overlay("cc_roster.local.yaml", MODEL_X)
    await _concept(db, "c-x", "Model-X")
    await topic_config.ensure_config_topics(db)
    topic_id = (await _live(db))["model:model-x"]
    overlay("cc_roster.local.yaml", "models: {}\n")
    await topic_config.ensure_config_topics(db)
    assert await _member_topic(db, "c-x") is None
    overlay("cc_roster.local.yaml", MODEL_X)
    await topic_config.ensure_config_topics(db)
    assert await _member_topic(db, "c-x") == topic_id


async def test_a_configured_name_that_normalises_to_nothing_gets_no_topic(db, overlay, caplog):
    overlay(
        "cc_roster.local.yaml", 'models:\n  "2026":\n    model_id: x\n  "!!":\n    model_id: y\n'
    )
    with caplog.at_level(logging.WARNING, logger=topic_config.__name__):
        counts = await topic_config.ensure_config_topics(db)
    assert set(await _live(db)) == {"model:claude"}
    assert "2026" in caplog.text
    assert not counts.get("entries_skipped")


async def test_one_bad_entry_is_skipped_and_the_rest_reconcile(db, overlay, monkeypatch, caplog):
    overlay("peers.local.yaml", PEER)
    await topic_config.ensure_config_topics(db)
    before = await _names(db, (await _live(db))["peer:twin"])
    real = topics.add_name

    async def add_name(db_, **kwargs):
        if kwargs["name"] == "the near install":
            raise ValueError("bad entry")
        return await real(db_, **kwargs)

    monkeypatch.setattr(topics, "add_name", add_name)
    overlay("peers.local.yaml", PEER.replace('"the far install"', '"the near install"'))
    overlay("cc_roster.local.yaml", MODEL_X)
    await _agent(db, "peer-a")
    with caplog.at_level(logging.WARNING, logger=topic_config.__name__):
        counts = await topic_config.ensure_config_topics(db)
    live = await _live(db)
    assert {"peer:twin", "model:model-x", "agent:peer-a"} <= set(live)
    assert await _names(db, live["peer:twin"]) == before  # the entry's run is undone, not half-done
    assert counts["entries_skipped"] == 1 and "peer:twin" in caplog.text
    assert not db.in_transaction


async def test_a_new_entry_that_fails_leaves_no_topic(db, overlay, monkeypatch):
    real = topics.add_name

    async def add_name(db_, **kwargs):
        if kwargs["name"] == "the far install":
            raise ValueError("bad entry")
        return await real(db_, **kwargs)

    monkeypatch.setattr(topics, "add_name", add_name)
    overlay("peers.local.yaml", PEER)
    counts = await topic_config.ensure_config_topics(db)
    assert set(await _live(db)) == {"model:claude"}
    assert counts["entries_skipped"] == 1


async def test_the_reconcile_is_one_transaction(db, overlay, monkeypatch):
    """A failure late in the run (attaching) undoes every write the run made."""
    overlay("peers.local.yaml", PEER)
    await _agent(db, "peer-a")
    await _concept(db, "c-claude", "Claude")

    async def boom(*_a, **_k):
        raise RuntimeError("late failure")

    monkeypatch.setattr(topics, "add_member", boom)
    with pytest.raises(RuntimeError, match="late failure"):
        await topic_config.ensure_config_topics(db)
    assert not db.in_transaction
    assert await _live(db) == {}
    assert await _version(db) in (None, 0)


async def test_the_database_is_read_inside_the_write_transaction(db, monkeypatch):
    """Reads and writes share one BEGIN IMMEDIATE, so no writer lands between them."""
    real = topic_config._agents
    seen = []

    async def agents(db_):
        seen.append(db_.in_transaction)
        return await real(db_)

    monkeypatch.setattr(topic_config, "_agents", agents)
    await topic_config.ensure_config_topics(db)
    assert seen == [True]
    assert not db.in_transaction


async def test_the_reconcile_refuses_the_shared_connection():
    from genesis.db.connection import SerializedConnection

    async with aiosqlite.connect(":memory:") as raw:
        shared = SerializedConnection(raw)
        with pytest.raises(TypeError, match="owned"):
            await topic_config.ensure_config_topics(shared)


@pytest.fixture
def dbfile(tmp_path, monkeypatch):
    path = tmp_path / "genesis.db"
    monkeypatch.setattr(topics_init, "genesis_db_path", lambda: path)
    return path


async def _build(path) -> None:
    async with aiosqlite.connect(path) as conn:
        await create_all_tables(conn)
        await conn.commit()


async def test_the_start_step_reconciles_on_its_own_connection(dbfile, overlay):
    await _build(dbfile)
    overlay("peers.local.yaml", PEER)
    await topics_init.reconcile_config_topics()
    async with aiosqlite.connect(dbfile) as check:
        assert "peer:twin" in await _live(check)


async def test_the_start_step_never_raises(dbfile, monkeypatch, caplog):
    await _build(dbfile)

    async def boom(_db):
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(topic_config, "ensure_config_topics", boom)
    with caplog.at_level(logging.WARNING, logger=topics_init.__name__):
        await topics_init.reconcile_config_topics()
    assert "store unavailable" in caplog.text


async def test_the_start_step_never_raises_without_a_database(dbfile, caplog):
    with caplog.at_level(logging.WARNING, logger=topics_init.__name__):
        await topics_init.reconcile_config_topics()
    assert "not reconciled" in caplog.text


# ── What cannot be read changes nothing it covers ───────────────────────────
#
# One invariant over every way a source or a ``names:`` value can be unreadable:
# the rows the unreadable part owns (its topics, their names with every
# attribute, their members) come out of a reconcile exactly as they went in, and
# the sources that did read still reconcile.

TWIN = "  twin:\n    ssh_host: peer-host\n    root: /srv/genesis\n    names: {names}\n"
PEER_C = "  peer-c:\n    ssh_host: peer-host\n    root: /srv/genesis\n"
LISTED = '["twin", "the far install"]'


def _peers_yaml(names: str = LISTED, *, extra: bool = False) -> str:
    return "peers:\n" + TWIN.format(names=names) + (PEER_C if extra else "")


async def _owned(db, prefix: str) -> list[tuple]:
    """Every row the configuration under ``prefix`` owns, attributes included."""
    where = "substr(t.config_ref, 1, ?) = ?"
    args = (len(prefix), prefix)
    out: list[tuple] = []
    for sql in (
        f"SELECT t.* FROM topics t WHERE {where} ORDER BY t.id",
        f"SELECT n.* FROM topic_names n JOIN topics t ON t.id = n.topic_id WHERE {where}"
        " ORDER BY n.id",
        f"SELECT m.* FROM topic_members m JOIN topics t ON t.id = m.topic_id WHERE {where}"
        " ORDER BY m.id",
    ):
        out.append(tuple(await (await db.execute(sql, args)).fetchall()))
    return out


def _fake_repo(tmp_path, monkeypatch, data: bytes) -> None:
    """Point load_peers' base file at ``data``."""
    from genesis.session_awareness import handoff_send

    root = tmp_path / "fake-repo"
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "peers.yaml").write_bytes(data)
    monkeypatch.setattr(handoff_send, "repo_root", lambda: root)


def _raise(*_a, **_k):
    raise RuntimeError("loader failed unexpectedly")


def _break_peers_file_undecodable(ctx):
    _fake_repo(ctx["tmp_path"], ctx["monkeypatch"], b"peers: {}\n# \xff\xfe\n")


def _break_peers_file_yaml(ctx):
    _fake_repo(ctx["tmp_path"], ctx["monkeypatch"], b"peers: [unclosed\n")


def _break_peers_file_root_list(ctx):
    _fake_repo(ctx["tmp_path"], ctx["monkeypatch"], b"[]\n")


def _break_peers_file_root_text(ctx):
    _fake_repo(ctx["tmp_path"], ctx["monkeypatch"], b"just text\n")


def _break_peers_file_raises(ctx):
    ctx["monkeypatch"].setattr(topic_config, "load_peers", _raise)


def _break_peers_overlay_undecodable(ctx):
    (ctx["user_dir"] / "peers.local.yaml").write_bytes(_peers_yaml().encode() + b"# \xff\n")


def _break_peers_overlay_yaml(ctx):
    ctx["overlay"]("peers.local.yaml", "peers: [unclosed\n")


def _break_peers_overlay_list(ctx):
    ctx["overlay"]("peers.local.yaml", "peers: []\n")


def _break_peers_overlay_null(ctx):
    ctx["overlay"]("peers.local.yaml", "peers: null\n")


def _break_peers_overlay_zero(ctx):
    ctx["overlay"]("peers.local.yaml", "peers: 0\n")


def _break_names_malformed(ctx):
    ctx["overlay"]("peers.local.yaml", _peers_yaml('"twin"', extra=True))


def _break_names_null(ctx):
    ctx["overlay"]("peers.local.yaml", _peers_yaml("null", extra=True))


def _break_roster_undecodable(ctx):
    (ctx["user_dir"] / "cc_roster.local.yaml").write_bytes(MODEL_X.encode() + b"# \xff\n")


def _break_roster_yaml(ctx):
    ctx["overlay"]("cc_roster.local.yaml", "models: [unclosed\n")


def _break_roster_raises(ctx):
    ctx["monkeypatch"].setattr(topic_config, "load_roster", _raise)


async def _bad_agent_row(db, peer_id_sql: str) -> None:
    await db.execute(
        "INSERT INTO peers (peer_id, epoch, same_owner, daily_allowance, active) "  # noqa: S608
        f"VALUES ({peer_id_sql}, 'e1', 1, 10, 1)"
    )
    await db.commit()


async def _break_agents_null(ctx):
    await _bad_agent_row(ctx["db"], "NULL")


async def _break_agents_undecodable(ctx):
    await _bad_agent_row(ctx["db"], "CAST(x'ff61' AS TEXT)")


async def _break_agents_blob(ctx):
    await _bad_agent_row(ctx["db"], "x'6162'")


# (owner prefix, whole source skipped?, how it is broken)
UNREADABLE = {
    "peers-file-undecodable": ("peer:", True, _break_peers_file_undecodable),
    "peers-file-yaml-error": ("peer:", True, _break_peers_file_yaml),
    "peers-file-raises": ("peer:", True, _break_peers_file_raises),
    "peers-file-root-list": ("peer:", True, _break_peers_file_root_list),
    "peers-file-root-text": ("peer:", True, _break_peers_file_root_text),
    "peers-overlay-undecodable": ("peer:", True, _break_peers_overlay_undecodable),
    "peers-overlay-yaml-error": ("peer:", True, _break_peers_overlay_yaml),
    "peers-overlay-empty-list": ("peer:", True, _break_peers_overlay_list),
    "peers-overlay-null": ("peer:", True, _break_peers_overlay_null),
    "peers-overlay-zero": ("peer:", True, _break_peers_overlay_zero),
    "peers-overlay-names-malformed": ("peer:twin", False, _break_names_malformed),
    "peers-overlay-names-null": ("peer:twin", False, _break_names_null),
    "roster-undecodable": ("model:", True, _break_roster_undecodable),
    "roster-yaml-error": ("model:", True, _break_roster_yaml),
    "roster-raises": ("model:", True, _break_roster_raises),
    "agents-null-peer-id": ("agent:", True, _break_agents_null),
    "agents-undecodable-peer-id": ("agent:", True, _break_agents_undecodable),
    "agents-blob-peer-id": ("agent:", True, _break_agents_blob),
}


@pytest.mark.parametrize("case", sorted(UNREADABLE))
async def test_what_cannot_be_read_keeps_its_rows_and_the_rest_reconciles(
    db, overlay, tmp_path, monkeypatch, case
):
    prefix, whole_source, break_ = UNREADABLE[case]
    overlay("peers.local.yaml", _peers_yaml())
    overlay("cc_roster.local.yaml", MODEL_X)
    await _agent(db, "peer-a")
    await _concept(db, "c-x", "Model-X")
    await topic_config.ensure_config_topics(db)
    before = await _owned(db, prefix)
    assert before[0] and before[1], "the baseline must own rows"

    # Every source changes: a new peer, model, agent peer, and a concept to attach.
    overlay("peers.local.yaml", _peers_yaml(extra=True))
    overlay("cc_roster.local.yaml", MODEL_X + "  model-y:\n    model_id: model-y\n")
    await _agent(db, "peer-b")
    await _concept(db, "c-x2", "MODEL-X")
    result = break_(
        {
            "db": db,
            "overlay": overlay,
            "tmp_path": tmp_path,
            "monkeypatch": monkeypatch,
            "user_dir": tmp_path / "user-config-isolated",
        }
    )
    if result is not None:
        await result

    counts = await topic_config.ensure_config_topics(db)
    assert await _owned(db, prefix) == before
    assert counts.get("sources_skipped", 0) == (1 if whole_source else 0)
    live = await _live(db)
    added = {"peer:": "peer:peer-c", "model:": "model:model-y", "agent:": "agent:peer-b"}
    for source, ref in added.items():
        if whole_source and source == prefix:
            assert ref not in live
        else:
            assert ref in live, f"{source} must still reconcile"
    assert not db.in_transaction


def test_configured_model_names_are_read_now_and_none_when_unreadable(overlay):
    overlay("cc_roster.local.yaml", "models:\n  claude: null\n  Model-X:\n    model_id: m\n")
    names = topic_config.configured_model_names()
    assert "model-x" in names and "claude" not in names
    overlay("cc_roster.local.yaml", "models: [unclosed\n")
    assert topic_config.configured_model_names() is None


async def test_an_incomplete_entry_keeps_its_own_name_config_protected(db, overlay):
    overlay("peers.local.yaml", _peers_yaml())
    await topic_config.ensure_config_topics(db)
    topic_id = (await _live(db))["peer:twin"]
    assert (await _names(db, topic_id))["twin"] == ("config", 0, "config")
    overlay("peers.local.yaml", _peers_yaml('"twin"'))  # not a list: unreadable
    counts = await topic_config.ensure_config_topics(db)
    assert (await _names(db, topic_id))["twin"] == ("config", 0, "config")
    assert not counts.get("names_updated")


async def test_a_null_names_value_keeps_the_listed_names(db, overlay, caplog):
    overlay("peers.local.yaml", _peers_yaml())
    await topic_config.ensure_config_topics(db)
    topic_id = (await _live(db))["peer:twin"]
    before = await _names(db, topic_id)
    overlay("peers.local.yaml", _peers_yaml("null"))
    with caplog.at_level(logging.WARNING, logger=topic_config.__name__):
        counts = await topic_config.ensure_config_topics(db)
    assert await _names(db, topic_id) == before
    assert not counts.get("names_retired")
    assert "names" in caplog.text


async def test_an_absent_names_key_means_no_listed_names(db, overlay):
    overlay("peers.local.yaml", _peers_yaml())
    await topic_config.ensure_config_topics(db)
    topic_id = (await _live(db))["peer:twin"]
    overlay(
        "peers.local.yaml", "peers:\n  twin:\n    ssh_host: peer-host\n    root: /srv/genesis\n"
    )
    await topic_config.ensure_config_topics(db)
    assert await _names(db, topic_id) == {"twin": ("config", 0, None)}


async def test_an_unreadable_roster_attaches_nothing_new(db, overlay):
    overlay("cc_roster.local.yaml", MODEL_X)
    await topic_config.ensure_config_topics(db)
    topic_id = (await _live(db))["model:model-x"]
    await _concept(db, "c-x", "Model-X")
    overlay("cc_roster.local.yaml", "models: [unclosed\n")
    counts = await topic_config.ensure_config_topics(db)
    assert await _member_topic(db, "c-x") is None
    assert counts["concepts_attached"] == 0
    assert (await _live(db))["model:model-x"] == topic_id  # its topic stays
    overlay("cc_roster.local.yaml", MODEL_X)
    await topic_config.ensure_config_topics(db)
    assert await _member_topic(db, "c-x") == topic_id
