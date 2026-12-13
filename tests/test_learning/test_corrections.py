"""Learned-rules capture: the reply contract, every drop rule, the writes, the
memory routing, the daily cap, the lever, and the memory-extraction hook that
feeds it."""

from __future__ import annotations

import asyncio
import json
import shutil
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiosqlite
import pytest

from genesis.db.crud import learned_rules as lr
from genesis.learning import corrections as cx
from genesis.learning import learned_rules_config as lever
from genesis.util.jsonl import ConversationMessage


def _now():
    return datetime.now(UTC)


def _ts():
    return _now().isoformat()


OWNER = "No. From now on, run the linter before every commit, please."
GENESIS = "I committed the change without running anything first."
SECRET = "password=hunter2xyz"  # pragma: allowlist secret
CRED_RULE = "Run the linter with password=hunter2xyz."  # pragma: allowlist secret


def _turn(text=OWNER, context=GENESIS, line="10", session="s1"):
    genesis = frozenset({context}) if context else frozenset()
    return cx.OwnerTurn(session, line, text, context, _ts(), genesis)


def _result(**over):
    item = {
        "turn": 0,
        "is_correction": True,
        "scope": "dev",
        "rule": "Run the linter before every commit.",
        "quote": "From now on, run the linter before every commit",
        "restates": None,
        "relaxes_gate": False,
        "quoted_material": False,
        "confidence": 0.9,
    }
    item.update(over)
    return item


def _router(*items, content=None):
    reply = content if content is not None else json.dumps({"results": list(items)})
    router = SimpleNamespace()
    router.route_call = AsyncMock(return_value=SimpleNamespace(success=True, content=reply))
    return router


def _msg_early(role, text):
    return ConversationMessage(role=role, text=text, line_number=0, timestamp=_ts())


@pytest.fixture(scope="module")
def schema_db(tmp_path_factory):
    """Every table, built once: create_all_tables on a file takes seconds."""
    from genesis.db.schema import create_all_tables

    path = tmp_path_factory.mktemp("schema") / "genesis.db"

    async def build():
        async with aiosqlite.connect(str(path)) as conn:
            await create_all_tables(conn)
            await conn.commit()

    asyncio.run(build())
    return path


@pytest.fixture
def db_path(tmp_path, schema_db):
    path = tmp_path / "genesis.db"
    shutil.copyfile(schema_db, path)
    return path


@pytest.fixture
def memory():
    return SimpleNamespace(store=AsyncMock(return_value="mem-1"))


@pytest.fixture(autouse=True)
def lever_cfg(monkeypatch, tmp_path):
    cfg = {"mode": "shadow", "max_new_per_day": 10}
    # A capture that adds a rule renders the learned files under GENESIS_HOME.
    monkeypatch.setenv("GENESIS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(lever, "load_config", lambda: dict(cfg))
    # An empty identity dir: no owner steering unless a test writes one.
    identity = tmp_path / "identity"
    identity.mkdir()
    monkeypatch.setattr(cx, "_IDENTITY_DIR", identity)
    return cfg


async def _rules(path) -> list[dict]:
    async with aiosqlite.connect(str(path)) as conn:
        return [r for s in sorted(lr.SCOPES) for r in await lr.list_active(conn, s)]


async def _evidence(path) -> list[tuple]:
    async with aiosqlite.connect(str(path)) as conn:
        cursor = await conn.execute(
            "SELECT rule_id, session_id, locator, words, kind FROM learned_rule_evidence"
        )
        return await cursor.fetchall()


async def test_a_dev_correction_becomes_a_rule_with_its_words(db_path, memory):
    counts = await cx.capture(db_path, _router(_result()), memory, [_turn()])
    assert counts == {"added": 1}
    (rule,) = await _rules(db_path)
    assert (rule["scope"], rule["rule"]) == ("dev", "Run the linter before every commit.")
    (ev,) = await _evidence(db_path)
    assert ev[1:] == ("s1", "10", "From now on, run the linter before every commit", "capture")
    memory.store.assert_not_awaited()


async def test_the_prompt_carries_the_contract_and_both_turns(db_path, memory):
    router = _router(_result())
    await cx.capture(db_path, router, memory, [_turn()])
    prompt = router.route_call.call_args.args[1][0]["content"]
    assert router.route_call.call_args.args[0] == "correction_classify"
    assert OWNER in prompt and GENESIS in prompt
    for field in ("relaxes_gate", "quoted_material", "restates", "owner-file"):
        assert field in prompt
    assert "never grant approval" in prompt and "never the source of a rule" in prompt


@pytest.mark.parametrize(
    "content",
    ["not json at all", '{"verdicts": []}', '["a list"]', '{"results": "x"}'],
)
async def test_a_reply_off_the_contract_writes_nothing(db_path, memory, content):
    counts = await cx.capture(db_path, _router(content=content), memory, [_turn()])
    assert counts == {"malformed": 1}
    assert await _rules(db_path) == []
    memory.store.assert_not_awaited()


@pytest.mark.parametrize(
    "bad",
    [
        {"turn": 5},
        {"turn": True},
        {"confidence": 2},
        {"scope": "team"},
        {"relaxes_gate": "no"},
        {"quote": ""},
        {"quote": "x" * 251},
        {"restates": 3},
        {"rule": ""},
        {"rule": " ".join(["word"] * 31)},  # over the store's 30-word limit
        {"rule": "## Ask before pushing"},  # imitates a heading
        {"rule": "Ask before pushing [chat; 2026-01-01; r1]"},  # imitates an entry
    ],
)
async def test_a_malformed_result_is_skipped(db_path, memory, bad):
    counts = await cx.capture(db_path, _router(_result(**bad)), memory, [_turn()])
    assert "added" not in counts and "failed" not in counts
    assert await _rules(db_path) == []


async def test_a_fenced_reply_is_read(db_path, memory):
    content = "```json\n" + json.dumps({"results": [_result()]}) + "\n```"
    assert await cx.capture(db_path, _router(content=content), memory, [_turn()]) == {"added": 1}


@pytest.mark.parametrize(
    ("over", "turn_kw", "reason"),
    [
        ({"quote": "always run the linter"}, {}, "quote_not_verbatim"),
        # Genesis's own words, repeated by the owner, are never a rule.
        (
            {},
            {"context": "From now on, run the linter before every commit."},
            "quote_in_genesis_turn",
        ),
        ({"rule": CRED_RULE}, {}, "credential"),
        ({"scope": "none"}, {}, "not_correction"),
        ({"is_correction": False}, {}, "not_correction"),
        # The owner only agrees; the rule would come from Genesis's question.
    ],
)
async def test_each_drop_rule(db_path, memory, over, turn_kw, reason):
    counts = await cx.capture(db_path, _router(_result(**over)), memory, [_turn(**turn_kw)])
    assert counts == {reason: 1}
    assert await _rules(db_path) == []
    assert await _evidence(db_path) == []
    memory.store.assert_not_awaited()


@pytest.mark.parametrize(
    ("text", "quote"),
    [
        # the owner only agrees; the rule would come from Genesis's question
        ("Yes, from now on.", "Yes, from now on"),
        ("shorter please", "shorter please"),  # under 3 words
    ],
)
async def test_an_unanchored_quote_goes_to_memory(db_path, memory, text, quote):
    item = _result(quote=quote)
    counts = await cx.capture(db_path, _router(item), memory, [_turn(text=text)])
    assert counts == {"unanchored": 1}
    assert await _rules(db_path) == []
    assert await _evidence(db_path) == []
    memory.store.assert_awaited_once()
    args, kwargs = memory.store.call_args
    assert kwargs["tags"] == ["owner_correction", "unanchored"]
    assert quote in args[0] and "Run the linter before every commit." in args[0]


async def test_a_non_latin_quote_skips_the_anchor_check(db_path, memory):
    text = "\u4ee5\u540e\u6bcf\u6b21\u63d0\u4ea4\u524d\u90fd\u8981\u8fd0\u884c\u68c0\u67e5"
    item = _result(quote=text)
    counts = await cx.capture(db_path, _router(item), memory, [_turn(text=text)])
    assert counts == {"added": 1}


async def test_an_anchored_quote_matches_by_word_prefix(db_path, memory):
    text = "Stop that. Never push without asking me."
    item = _result(rule="Ask the owner before pushing.", quote="Never push without asking me")
    counts = await cx.capture(db_path, _router(item), memory, [_turn(text=text)])
    assert counts == {"added": 1}


async def test_a_quote_from_an_earlier_genesis_turn_is_dropped(db_path, memory):
    quote = "From now on, run the linter before every commit."
    messages = [
        _msg("assistant", f"Noted. {quote}", 1),
        _msg("user", "ok", 2, owner=True),
        _msg("assistant", "Anything else?", 3),
        _msg("user", f"Yes: {quote}", 4, owner=True),
    ]
    turn = cx.owner_turns(messages, "cc1", before_line=5)[-1]
    assert turn.context == "Anything else?"  # the nearest turn does not hold it
    counts = await cx.capture(db_path, _router(_result()), memory, [turn])
    assert counts == {"quote_in_genesis_turn": 1}


@pytest.mark.parametrize(
    "earlier",
    [
        # a Genesis turn before the delta (inside the lookback)
        [_msg_early("assistant", "From now on, run the linter before every commit.")],
        # a context message (a compaction summary, a notification)
        [_msg_early("context", "Summary: From now on, run the linter before every commit.")],
        # markdown on the Genesis side is stripped before comparing
        [_msg_early("assistant", "- **From now on**, run the `linter` before every commit.")],
    ],
)
async def test_a_quote_from_wider_genesis_text_is_dropped(db_path, memory, earlier):
    messages = [_msg("assistant", "Anything else?", 3), _msg("user", OWNER, 4, owner=True)]
    (turn,) = cx.owner_turns(messages, "cc1", before_line=5, earlier=earlier)
    counts = await cx.capture(db_path, _router(_result()), memory, [turn])
    assert counts == {"quote_in_genesis_turn": 1}


def test_lookback_reads_up_to_200_messages_before_the_delta(tmp_path):
    records = [_record("assistant", f"answer {i}", _stamp()) for i in range(250)]
    records.append(_record("user", "the delta starts here", _stamp(), typed=True))
    path = tmp_path / "t.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    start = path.read_bytes().index(b'{"type": "user"')
    before = cx.messages_before(path, start, block=64)  # several backward reads
    assert [m.text for m in before] == [f"answer {i}" for i in range(50, 250)]
    assert [m.text for m in cx.messages_before(path, start, limit=5)][0] == "answer 245"


def _transcript(tmp_path, texts):
    path = tmp_path / "t.jsonl"
    path.write_text(
        "".join(
            json.dumps(_record("assistant", t, _stamp()), ensure_ascii=False) + "\n" for t in texts
        ),
        encoding="utf-8",
    )
    return path, path.stat().st_size


def test_lookback_keeps_multibyte_text_split_across_blocks(tmp_path):
    texts = [f"caf\u00e9 \u4e2d\u6587 {i}" for i in range(6)]
    path, end = _transcript(tmp_path, texts)
    for block in range(1, 40):  # every split point, inside characters too
        assert [m.text for m in cx.messages_before(path, end, block=block)] == texts


def test_lookback_reads_a_line_longer_than_a_block(tmp_path):
    texts = ["short", "x" * 10_000, "after"]
    path, end = _transcript(tmp_path, texts)
    assert [m.text for m in cx.messages_before(path, end, block=64)] == texts


def test_lookback_parses_each_line_at_most_once(tmp_path, monkeypatch):
    from collections import Counter

    from genesis.util import jsonl

    texts = [f"answer {i}" for i in range(250)]
    path, end = _transcript(tmp_path, texts)
    calls: Counter[str] = Counter()
    real = jsonl._parse_transcript_line

    def counting(raw, line_num):
        calls[raw] += 1
        return real(raw, line_num)

    monkeypatch.setattr(jsonl, "_parse_transcript_line", counting)
    before = cx.messages_before(path, end, block=100)
    assert [m.text for m in before] == texts[50:]
    assert max(calls.values()) == 1
    assert sum(calls.values()) == 200  # stops at the limit, reads nothing older


def test_lookback_stops_at_the_byte_cap(tmp_path, monkeypatch, caplog):
    import logging

    texts = [f"answer {i}" for i in range(100)]
    path, end = _transcript(tmp_path, texts)
    monkeypatch.setattr(cx, "_LOOKBACK_MAX_BYTES", 500)
    with caplog.at_level(logging.INFO, logger=cx.__name__):
        before = cx.messages_before(path, end, block=100)
    assert 0 < len(before) < 100 and before[-1].text == "answer 99"
    assert "lookback stopped" in caplog.text


def test_the_first_owner_turn_takes_its_context_from_the_lookback():
    earlier = [_msg_early("assistant", "Shall I commit it now?")]
    (turn,) = cx.owner_turns(
        [_msg("user", OWNER, 4, owner=True)], "cc1", before_line=5, earlier=earlier
    )
    assert turn.context == "Shall I commit it now?"


def test_the_anchor_exemption_needs_mostly_non_latin_letters():
    rule = "Run the linter before every commit."
    assert not cx._anchored("Yes, from now on \u03bb", rule)  # one Greek letter: checked
    assert cx._anchored("\u4ee5\u540e\u6bcf\u6b21\u63d0\u4ea4", rule)  # CJK: exempt


async def test_a_one_line_fence_does_not_open_a_block(db_path, memory):
    text = "```ls```\nFrom now on, run the linter before every commit."
    counts = await cx.capture(db_path, _router(_result()), memory, [_turn(text=text)])
    assert counts == {"added": 1}


@pytest.mark.parametrize(
    ("over", "reason"),
    [
        ({"relaxes_gate": True}, "relaxes_gate"),
        ({"quoted_material": True}, "quoted_material"),
        ({"scope": "project"}, "project"),
        ({"restates": "owner-file"}, "owner_file"),
        ({"confidence": 0.5}, "low_confidence"),
        ({}, "capped"),
    ],
)
async def test_each_memory_class_stores_one_memory(db_path, memory, lever_cfg, over, reason):
    if reason == "capped":
        lever_cfg["max_new_per_day"] = 0
    text = f"{OWNER} The {SECRET} stays on the box."
    quote = f"run the linter before every commit, please. The {SECRET}"
    item = _result(quote=quote, **over)
    counts = await cx.capture(db_path, _router(item), memory, [_turn(text=text)])
    assert counts == {reason: 1}
    assert await _rules(db_path) == []
    memory.store.assert_awaited_once()
    args, kwargs = memory.store.call_args
    assert kwargs["tags"] == ["owner_correction", reason]
    assert kwargs["source_session_id"] == "s1" and kwargs["source_pipeline"] == "claude_code"
    assert "hunter2xyz" not in args[0] and "[redacted:" in args[0]
    assert "run the linter before every commit, please. The [redacted:" in args[0]
    # pasted text and a would-be gate relaxation never carry the drafted rule
    drafted = "Run the linter before every commit." in args[0]
    assert drafted is (reason not in ("quoted_material", "relaxes_gate"))
    untrusted = kwargs.get("origin_class") == "external_untrusted"
    assert untrusted is (reason == "quoted_material")
    if reason == "relaxes_gate":
        assert args[0].startswith("Not adopted: would relax a safeguard")


@pytest.mark.parametrize(
    "text",
    [
        "> From now on, run the linter before every commit.\nWhat do you think?",
        "See this:\n```\nFrom now on, run the linter before every commit.\n```\nOk?",
    ],
)
async def test_a_quote_from_a_blockquote_or_fence_is_quoted_material(db_path, memory, text):
    counts = await cx.capture(db_path, _router(_result()), memory, [_turn(text=text)])
    assert counts == {"quoted_material": 1}
    assert await _rules(db_path) == []
    assert memory.store.call_args.kwargs["origin_class"] == "external_untrusted"


async def test_a_memory_failure_is_counted_and_the_batch_goes_on(db_path, memory):
    memory.store.side_effect = [RuntimeError("store down"), "mem-2"]
    turns = [_turn(), _turn(line="20")]
    items = [_result(scope="project"), _result(turn=1, scope="project")]
    counts = await cx.capture(db_path, _router(*items), memory, turns)
    assert counts == {"project": 2, "memory_failed": 1}
    assert memory.store.await_count == 2


async def test_a_rule_the_owner_steering_states_is_not_added(db_path, memory):
    (cx._IDENTITY_DIR / "STEERING.md").write_text("# Steering\n\nShipped preamble.\n")
    (cx._IDENTITY_DIR / "STEERING.local.md").write_text("Run the linter before every commit.\n")
    counts = await cx.capture(db_path, _router(_result()), memory, [_turn()])
    assert counts == {"owner_steering": 1}
    assert await _rules(db_path) == []
    # the restatement is kept in memory, like any owner-file restatement
    assert memory.store.await_args.kwargs["tags"] == ["owner_correction", "owner_steering"]
    # case is kept: a different-case rule is not the owner's
    item = _result(rule="RUN the linter before every commit.")
    counts = await cx.capture(db_path, _router(item), memory, [_turn(line="11")])
    assert counts == {"added": 1}


async def test_unreadable_steering_skips_only_that_check(db_path, memory, monkeypatch, caplog):
    from genesis.identity import paths

    def unreadable(name, identity_dir):
        raise PermissionError(name)

    monkeypatch.setattr(paths, "read_identity", unreadable)
    assert await cx.capture(db_path, _router(_result()), memory, [_turn()]) == {"added": 1}
    assert "Owner steering unreadable" in caplog.text


async def test_the_quote_is_matched_across_whitespace(db_path, memory):
    quote = "From now on,\n  run the linter   before every commit"
    assert await cx.capture(db_path, _router(_result(quote=quote)), memory, [_turn()]) == {
        "added": 1
    }


async def test_stored_words_are_redacted(db_path, memory):
    text = f"Run the linter before every commit; {SECRET} is on the box"
    quote = f"Run the linter before every commit; {SECRET}"
    counts = await cx.capture(db_path, _router(_result(quote=quote)), memory, [_turn(text=text)])
    assert counts == {"added": 1}
    (ev,) = await _evidence(db_path)
    assert "hunter2xyz" not in ev[3] and "[redacted:" in ev[3]


async def test_a_restatement_adds_evidence_to_the_active_rule(db_path, memory):
    await cx.capture(db_path, _router(_result()), memory, [_turn()])
    (rule,) = await _rules(db_path)
    again = "I said it before: run the linter before every commit"
    router = _router(_result(quote=again, restates=rule["id"]))
    counts = await cx.capture(db_path, router, memory, [_turn(text=again, line="40")])
    assert counts == {"restated": 1}
    assert len(await _rules(db_path)) == 1
    kinds = [(e[0], e[4]) for e in await _evidence(db_path)]
    assert kinds == [(rule["id"], "capture"), (rule["id"], "restatement")]
    # the prompt showed the model the rule it restates
    assert rule["id"] in router.route_call.call_args.args[1][0]["content"]
    # the same line read again is not a second restatement
    counts = await cx.capture(db_path, router, memory, [_turn(text=again, line="40")])
    assert counts == {"duplicate_evidence": 1}


async def test_restating_an_unknown_id_is_judged_as_a_new_rule(db_path, memory):
    counts = await cx.capture(db_path, _router(_result(restates="nope")), memory, [_turn()])
    assert counts == {"added": 1}


async def test_the_daily_cap_counts_rules_from_the_last_24_hours(db_path, memory, lever_cfg):
    lever_cfg["max_new_per_day"] = 1
    turns = [
        _turn(),
        _turn(text="Stop. Always write the test first, then the fix.", line="20"),
    ]
    second = _result(
        turn=1,
        rule="Write the test before the fix.",
        quote="Always write the test first, then the fix",
    )
    counts = await cx.capture(db_path, _router(_result(), second), memory, turns)
    assert counts == {"added": 1, "capped": 1}
    # a day later the slot is free again
    async with aiosqlite.connect(str(db_path)) as conn:
        old = (_now() - timedelta(hours=25)).isoformat()
        await conn.execute("UPDATE learned_rules SET created_at = ?", (old,))
        await conn.commit()
    counts = await cx.capture(db_path, _router(second), memory, turns[1:2] * 2)
    assert counts == {"added": 1}


async def test_lever_off_makes_no_call(db_path, memory, lever_cfg):
    lever_cfg["mode"] = "off"
    router = _router(_result())
    assert await cx.capture(db_path, router, memory, [_turn()]) == {}
    router.route_call.assert_not_called()


async def test_a_batch_that_adds_a_rule_renders_the_files(db_path, memory, tmp_path):
    from genesis.identity import learned

    await cx.capture(db_path, _router(_result(is_correction=False)), memory, [_turn()])
    assert not learned.path_for("dev").exists()  # nothing added, nothing rendered
    assert await cx.capture(db_path, _router(_result()), memory, [_turn()]) == {"added": 1}
    text = learned.path_for("dev").read_text()
    assert text.startswith(learned.HEADER) and "Run the linter before every commit." in text
    assert learned.path_for("global").read_text() == ""  # every scope is rendered


async def test_a_batch_that_only_restates_renders_too(db_path, memory):
    from genesis.identity import learned

    await cx.capture(db_path, _router(_result()), memory, [_turn()])
    (rule,) = await _rules(db_path)
    learned.path_for("dev").unlink()
    again = "I said it before: run the linter before every commit"
    router = _router(_result(quote=again, restates=rule["id"]))
    assert await cx.capture(db_path, router, memory, [_turn(text=again, line="40")]) == {
        "restated": 1
    }
    assert "Run the linter before every commit." in learned.path_for("dev").read_text()


async def test_a_render_failure_never_fails_the_capture(db_path, memory, caplog):
    from genesis.identity import learned

    with patch.object(learned, "render", AsyncMock(side_effect=OSError("disk"))):
        assert await cx.capture(db_path, _router(_result()), memory, [_turn()]) == {"added": 1}
    assert "not rendered" in caplog.text
    assert len(await _rules(db_path)) == 1  # the store keeps the rule


async def test_a_failed_call_is_not_queued_for_a_replay(db_path, memory):
    router = SimpleNamespace(
        route_call=AsyncMock(return_value=SimpleNamespace(success=False, content=None))
    )
    assert await cx.capture(db_path, router, memory, [_turn()]) == {"call_failed": 1}
    assert router.route_call.await_args.kwargs["suppress_dead_letter"] is True


async def test_capture_never_raises(db_path, memory):
    router = SimpleNamespace(route_call=AsyncMock(side_effect=RuntimeError("down")))
    assert await cx.capture(db_path, router, memory, [_turn()]) == {"error": 1}
    failed = SimpleNamespace(
        route_call=AsyncMock(return_value=SimpleNamespace(success=False, content=None))
    )
    assert await cx.capture(db_path, failed, memory, [_turn()]) == {"call_failed": 1}


def _msg(role, text, line, *, owner=False, age=timedelta(hours=1), compact=False):
    return ConversationMessage(
        role=role,
        text=text,
        line_number=line,
        compact_summary=compact,
        timestamp=(_now() - age).isoformat().replace("+00:00", "Z"),
        owner_typed=owner,
    )


SUMMARY = "Summary: From now on, run the linter before every commit."


@pytest.mark.parametrize(
    "messages",
    [
        # a compaction summary after the turn repeats the owner's words
        [_msg("user", OWNER, 2, owner=True), _msg("context", SUMMARY, 3, compact=True)],
        # a compaction summary before the turn holds the words too
        [_msg("context", SUMMARY, 1, compact=True), _msg("user", OWNER, 2, owner=True)],
        # Genesis repeats the words after the owner said them
        [_msg("user", OWNER, 2, owner=True), _msg("assistant", f"Will do. {SUMMARY}", 3)],
    ],
)
async def test_text_after_the_turn_or_a_summary_does_not_drop_it(db_path, memory, messages):
    (turn,) = cx.owner_turns(messages, "cc1", before_line=9)
    counts = await cx.capture(db_path, _router(_result()), memory, [turn])
    assert counts == {"added": 1}


def test_the_parser_marks_compaction_summaries():
    from genesis.util.jsonl import _parse_transcript_line

    rec = {"type": "user", "isCompactSummary": True, "message": {"content": SUMMARY}}
    assert _parse_transcript_line(json.dumps(rec), 0).compact_summary is True
    del rec["isCompactSummary"]
    assert _parse_transcript_line(json.dumps(rec), 0).compact_summary is False


def test_owner_turns_selects_owner_typed_new_recent_turns():
    messages = [
        _msg("assistant", "first answer", 1),
        _msg("user", "owner, recent", 2, owner=True),
        _msg("context", "a task notification", 3),
        _msg("user", "an sdk prompt", 4),
        _msg("user", "owner, too old", 5, owner=True, age=timedelta(days=8)),
        _msg("assistant", "second  answer", 6),
        _msg("user", "owner, last line before the watermark", 8, owner=True),
        _msg("user", "owner, at the watermark", 9, owner=True),
    ]
    turns = cx.owner_turns(messages, "cc1", before_line=9)
    assert [(t.text, t.context, t.locator, t.session_id) for t in turns] == [
        ("owner, recent", "first answer", "2", "cc1"),
        ("owner, last line before the watermark", "second  answer", "8", "cc1"),
    ]
    # only what Genesis wrote before each turn
    assert turns[0].genesis_texts == {"first answer"}
    assert turns[1].genesis_texts == {"first answer", "a task notification", "second  answer"}


async def test_spawn_keeps_the_newest_turns(db_path):
    turns = [
        cx.OwnerTurn("s", str(i), "t", "", f"2026-12-0{1 + i % 9}T00:{i:02d}:00Z")
        for i in range(45)
    ]
    with patch.object(cx, "capture", new=AsyncMock(return_value={})) as cap:
        async with aiosqlite.connect(str(db_path)) as conn:
            await cx.spawn_capture(conn, object(), object(), turns)
            await asyncio.gather(*cx._TASKS)
    sent = cap.call_args.args[3]
    assert len(sent) == cx.MAX_TURNS
    assert sent == sorted(turns, key=lambda t: t.timestamp)[-cx.MAX_TURNS :]


# ── the memory-extraction hook ──────────────────────────────────────────────


def _record(kind, text, line_ts, *, typed=False):
    rec = {"type": kind, "timestamp": line_ts, "message": {"role": kind, "content": text}}
    if typed:
        rec.update(promptSource="typed", origin={"kind": "human"})
    elif kind == "user":
        rec["promptSource"] = "sdk"
    return rec


def _stamp():
    return _ts().replace("+00:00", "Z")


def _lines():
    return [
        _record("assistant", GENESIS, _stamp()),
        _record("user", OWNER, _stamp(), typed=True),
        _record("user", "a headless prompt", _stamp()),
    ]


async def _cycle(
    tmp_path, db_path, *, source_tag="foreground", lines=None, row=None, chunks=None, **kw
):
    from genesis.memory import extraction_job as ej
    from genesis.memory.extraction import ExtractionResult

    lines = _lines() if lines is None else lines
    (tmp_path / "cc-1.jsonl").write_text("\n".join(json.dumps(r) for r in lines) + "\n")
    row = {"last_extracted_line": 0, "last_extracted_byte": None, **(row or {})}
    async with aiosqlite.connect(str(db_path)) as conn:
        await conn.execute(
            "INSERT INTO cc_sessions (id, session_type, model, cc_session_id, source_tag, "
            "started_at, last_activity_at, status, last_extracted_line, last_extracted_byte) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "s1",
                "foreground",
                "m",
                "cc-1",
                source_tag,
                _ts(),
                _ts(),
                "active",
                row["last_extracted_line"],
                row["last_extracted_byte"],
            ),
        )
        await conn.commit()
        spawn = AsyncMock()
        result = ExtractionResult(
            extractions=[], chunk_line_start=0, chunk_line_end=0, parse_error="test"
        )
        with (
            patch.object(ej, "spawn_correction_capture", spawn),
            patch.object(ej, "_extract_chunk", AsyncMock(return_value=result)),
            patch.object(ej, "_drain_procedure_rebuilds", AsyncMock()),
            patch.object(ej, "chunk_messages", chunks or ej.chunk_messages),
        ):
            await ej.run_extraction_cycle(
                db=conn, store=AsyncMock(), router=AsyncMock(), transcript_dir=tmp_path, **kw
            )
    return spawn


async def test_the_cycle_hands_new_foreground_owner_turns_to_capture(tmp_path, db_path):
    spawn = await _cycle(tmp_path, db_path)
    spawn.assert_awaited_once()
    (turn,) = spawn.call_args.args[3]
    assert (turn.text, turn.context, turn.session_id, turn.locator) == (OWNER, GENESIS, "cc-1", "1")


@pytest.mark.parametrize(
    "kw",
    [
        {"reference_only_mode": True, "start_line_override": 0},
        {"reference_only_mode": True},
        {"start_line_override": 0},
        {"session_filter": {"s1"}},
        {"source_tag": "voice"},
        {"capture_corrections": False},
        # a stored offset past the end of the file: a truncation reset re-reads from 0
        {"row": {"last_extracted_line": 50, "last_extracted_byte": 999_999}},
        # a line-only watermark: nothing before the delta can be read to check quotes
        {"row": {"last_extracted_line": 1, "last_extracted_byte": None}},
    ],
)
async def test_the_cycle_skips_re_reads_and_other_sessions(tmp_path, db_path, kw):
    spawn = await _cycle(tmp_path, db_path, **kw)
    spawn.assert_not_awaited()


async def test_the_cycle_takes_only_lines_the_watermark_covers(tmp_path, db_path):
    """Only the first chunk is processed (as after a per-session cap break), so
    the watermark is saved at line 2: the owner turn at line 1 goes, the one at
    line 3, still in the delta, waits for the next cycle."""
    lines = [*_lines()[:2], _record("assistant", "Done.", _stamp())]
    lines.append(
        _record("user", "Also, never skip the tests before pushing.", _stamp(), typed=True)
    )
    spawn = await _cycle(
        tmp_path, db_path, lines=lines, chunks=lambda messages, **_: [messages[:2]]
    )
    (turn,) = spawn.call_args.args[3]
    assert turn.locator == "1"


async def test_the_cycle_skips_capture_when_the_lever_is_off(tmp_path, db_path, lever_cfg):
    lever_cfg["mode"] = "off"
    spawn = await _cycle(tmp_path, db_path)
    spawn.assert_not_awaited()


async def test_the_cycle_passes_genesis_text_from_before_the_watermark(tmp_path, db_path):
    first = json.dumps(_lines()[0]) + "\n"
    spawn = await _cycle(
        tmp_path, db_path, row={"last_extracted_line": 1, "last_extracted_byte": len(first)}
    )
    (turn,) = spawn.call_args.args[3]
    assert turn.locator == "1" and turn.context == GENESIS  # seeded from before the delta
    assert GENESIS in turn.genesis_texts


# ── review round: redaction, parsing, field types, fences, routing order ─────


async def test_no_credential_reaches_the_prompt(db_path, memory):
    text = f"From now on, run the linter before every commit. The {SECRET} works."
    context = f"I logged in with {SECRET} and committed."
    redacted = cx._redacted(f"run the linter before every commit. The {SECRET} works")
    assert "hunter2xyz" not in redacted
    async with aiosqlite.connect(str(db_path)) as conn:
        await lr.add_rule(
            conn,
            scope="global",
            rule=f"Never paste {SECRET} anywhere.",
            source="claude_code",
            session_id="s0",
            locator="1",
            words="never paste it anywhere",
        )
    # the model quotes the redacted text it was shown
    router = _router(_result(quote=redacted))
    counts = await cx.capture(db_path, router, memory, [_turn(text=text, context=context)])
    prompt = router.route_call.call_args.args[1][0]["content"]
    assert "hunter2xyz" not in prompt and "[redacted:" in prompt
    assert counts == {"added": 1}
    words = {e[3] for e in await _evidence(db_path)}
    assert redacted in words


CARD = "4111 1111 1111 1111"  # the standard Visa test number


async def test_no_card_number_reaches_the_prompt_or_the_store(db_path, memory):
    text = f"From now on, run the linter before every commit. Card {CARD} is fine."
    context = f"I charged card {CARD} and committed."
    redacted = cx._redacted(f"run the linter before every commit. Card {CARD} is fine")
    assert "1111" not in redacted
    router = _router(_result(quote=redacted))
    counts = await cx.capture(db_path, router, memory, [_turn(text=text, context=context)])
    prompt = router.route_call.call_args.args[1][0]["content"]
    assert "4111" not in prompt
    assert counts == {"added": 1}
    assert {e[3] for e in await _evidence(db_path)} == {redacted}


async def test_a_rule_carrying_a_card_number_is_a_credential(db_path, memory):
    text = f"From now on, charge card {CARD} for the runners."
    item = _result(rule=f"Charge card {CARD} for the runners.", quote=text)
    counts = await cx.capture(db_path, _router(item), memory, [_turn(text=text)])
    assert counts == {"credential": 1}
    assert await _rules(db_path) == []


async def test_no_private_location_reaches_the_prompt(db_path, memory):
    where = "build.example.ts.net, mail ops@example.org"
    text = f"From now on, run the linter before every commit on {where}."
    router = _router(_result())
    await cx.capture(db_path, router, memory, [_turn(text=text, context=f"Deployed to {where}.")])
    prompt = router.route_call.call_args.args[1][0]["content"]
    assert "ts.net" not in prompt and "example.org" not in prompt
    assert "[location:" in prompt


@pytest.mark.parametrize("mark", ["[card redacted]", "[location:email]"])
async def test_any_redaction_placeholder_in_a_rule_is_a_credential(db_path, memory, mark):
    item = _result(rule=f"Run the linter with {mark} before committing.")
    counts = await cx.capture(db_path, _router(item), memory, [_turn()])
    assert counts == {"credential": 1}


def test_a_placeholder_word_never_anchors():
    assert not cx._anchored("use [card redacted] for all purchases", "Never mention the card")


async def test_a_bare_reply_whose_quote_holds_a_fence_is_read(db_path, memory):
    text = "From now on, run the linter before every commit, like ```python lint()``` does"
    turns = [
        _turn(text=text),
        _turn(text="Stop. Always write the test first, then the fix.", line="20"),
    ]
    items = [
        _result(quote="run the linter before every commit, like ```python lint()``` does"),
        _result(
            turn=1,
            rule="Write the test before the fix.",
            quote="Always write the test first, then the fix",
        ),
    ]
    counts = await cx.capture(db_path, _router(*items), memory, turns)
    assert counts == {"added": 2}


async def test_a_list_scope_drops_only_that_result(db_path, memory):
    turns = [_turn(), _turn(text="Stop. Always write the test first, then the fix.", line="20")]
    items = [
        _result(scope=["dev"]),
        _result(
            turn=1,
            rule="Write the test before the fix.",
            quote="Always write the test first, then the fix",
        ),
    ]
    counts = await cx.capture(db_path, _router(*items), memory, turns)
    assert counts == {"added": 1}
    (rule,) = await _rules(db_path)
    assert rule["rule"] == "Write the test before the fix."


@pytest.mark.parametrize(
    "text",
    [
        "See this:\n~~~\nFrom now on, run the linter before every commit.\n~~~\nOk?",
        # a ``` line inside a ~~~ block does not close it
        "See:\n~~~\n```\nFrom now on, run the linter before every commit.\n~~~\nOk?",
        # an inner ``` block inside a ```` paste does not close the paste
        "Review:\n````md\n```\nFrom now on, run the linter before every commit.\n```\n````",
        # nor does a shorter run of the same mark, or a run with text after it
        "See:\n~~~~\n~~~\nFrom now on, run the linter before every commit.\n~~~~\nOk?",
        "See:\n```\n``` not a close\nFrom now on, run the linter before every commit.\n```",
        # an unclosed block runs to the end of the turn
        "See:\n```\nFrom now on, run the linter before every commit.",
        # a fence inside a list item, and a quote continued without ">"
        "- see:\n  ```\n  From now on, run the linter before every commit.\n  ```\nOk?",
        "> Reviewer said:\nFrom now on, run the linter before every commit.\n\nOk?",
        # a line separator before the fence must not shift the block's lines
        "See:" + chr(0x2028) * 2 + "\n```\nFrom now on, run the linter before every commit.\n```",
        "See:\r\n```\r\nFrom now on, run the linter before every commit.\r\n```",
        # an indented code block, first in the turn
        "    From now on, run the linter before every commit.\n\nOk?",
    ],
)
async def test_any_fenced_paste_is_quoted_material(db_path, memory, text):
    counts = await cx.capture(db_path, _router(_result()), memory, [_turn(text=text)])
    assert counts == {"quoted_material": 1}
    assert memory.store.call_args.kwargs["origin_class"] == "external_untrusted"


async def test_a_tilde_run_with_text_opens_a_block(db_path, memory):
    # Unlike backticks, a tilde fence's info string may hold tildes (CommonMark).
    text = "~~~ls~~~\nFrom now on, run the linter before every commit."
    counts = await cx.capture(db_path, _router(_result()), memory, [_turn(text=text)])
    assert counts == {"quoted_material": 1}


async def test_pasted_text_wins_over_a_gate_relaxation(db_path, memory):
    item = _result(relaxes_gate=True, quoted_material=True)
    counts = await cx.capture(db_path, _router(item), memory, [_turn()])
    assert counts == {"quoted_material": 1}
    args, kwargs = memory.store.call_args
    assert kwargs["origin_class"] == "external_untrusted"
    assert kwargs["tags"] == ["owner_correction", "quoted_material"]
    assert "Run the linter before every commit." not in args[0]
    assert not args[0].startswith("Not adopted: would relax a safeguard")


async def test_a_project_result_restating_a_rule_adds_no_evidence(db_path, memory):
    await cx.capture(db_path, _router(_result()), memory, [_turn()])
    (rule,) = await _rules(db_path)
    again = "For this PR only: run the linter before every commit"
    item = _result(quote=again, scope="project", restates=rule["id"])
    counts = await cx.capture(db_path, _router(item), memory, [_turn(text=again, line="40")])
    assert counts == {"project": 1}
    assert [e[4] for e in await _evidence(db_path)] == ["capture"]
    assert memory.store.call_args.kwargs["tags"] == ["owner_correction", "project"]


async def test_one_batch_drafting_one_rule_twice_stores_it_once(db_path, memory):
    again = "Again: run the linter before every commit, always"
    turns = [_turn(), _turn(text=again, line="20")]
    items = [_result(), _result(turn=1, quote=again)]
    counts = await cx.capture(db_path, _router(*items), memory, turns)
    assert counts == {"added": 1, "restated": 1}
    (rule,) = await _rules(db_path)
    kinds = [(e[0], e[2], e[4]) for e in await _evidence(db_path)]
    assert kinds == [(rule["id"], "10", "capture"), (rule["id"], "20", "restatement")]


async def test_a_rule_carrying_a_redaction_placeholder_is_a_credential(db_path, memory):
    rule = "Run the linter with [redacted:password_assignment] before committing."
    counts = await cx.capture(db_path, _router(_result(rule=rule)), memory, [_turn()])
    assert counts == {"credential": 1}
    assert await _rules(db_path) == []


async def test_a_redacted_quote_of_genesis_text_is_still_genesis_text(db_path, memory):
    said = f"From now on, run the linter with {SECRET} before every commit"
    text, context = f"{said}.", f"I suggest: {said}."
    quote = cx._redacted(said)
    assert "hunter2xyz" not in quote  # the model quotes what it was shown
    counts = await cx.capture(
        db_path, _router(_result(quote=quote)), memory, [_turn(text, context)]
    )
    assert counts == {"quote_in_genesis_turn": 1}


async def test_no_escaped_email_reaches_the_prompt(db_path, memory):
    text = "From now on, run the linter before every commit; mail ops&#64;example.org."
    context = "Mail ops%40example.org when done."
    router = _router(_result())
    await cx.capture(db_path, router, memory, [_turn(text=text, context=context)])
    prompt = router.route_call.call_args.args[1][0]["content"]
    assert "example.org" not in prompt and "[location:" in prompt


async def test_a_rule_carrying_an_escaped_email_is_a_credential(db_path, memory):
    item = _result(rule="Mail ops&#64;example.org before committing.")
    counts = await cx.capture(db_path, _router(item), memory, [_turn()])
    assert counts == {"credential": 1}


def test_an_ordinary_rule_is_not_a_credential_after_canonicalising():
    rule = "Write &lt;b&gt; tags sparingly in commit messages."
    assert cx._canonical(rule) != rule  # the entity decodes
    assert cx._redacted(rule) == cx._canonical(rule)


@pytest.mark.parametrize(
    ("word", "secret"),
    [
        ("key", "AKIAIOSFODNN7EXAMPLE"),
        ("token", "ghp_" + "a" * 36),
        ("host", "192.168.1.5"),
        ("card", "4111111111111111"),
    ],
)
def test_a_secret_glued_by_an_invisible_character_is_redacted(word, secret):
    # Deleting the zero-width space glues the secret to the word before it.
    text = f"see {word}{chr(0x200B)}{secret} now"
    assert secret not in cx._redacted(text)


async def test_a_rule_whose_escapes_never_settle_is_a_credential(db_path, memory):
    email = "ops@example.org"
    for _ in range(9):
        email = email.replace("&", "&amp;").replace("@", "&#64;")
    counts = await cx.capture(
        db_path, _router(_result(rule=f"Mail {email} first.")), memory, [_turn()]
    )
    assert counts == {"credential": 1}


_FULLWIDTH_GHP = "".join(chr(ord(c) + 0xFEE0) for c in "ghp_")


@pytest.mark.parametrize(
    "glued",
    [
        "token" + chr(0x200B) + _FULLWIDTH_GHP + "A" * 36,
        "token" + _FULLWIDTH_GHP + "A" * 36,
        "tokenghp_" + "A" * 36,
        "keyAKIAIOSFODNN7EXAMPLE",
        "keysk-proj-" + "A" * 40,
        "tokengsk_" + "A" * 36,
        "keyxai-" + "A" * 36,
        "keypypi-" + "A" * 40,
    ],
)
def test_a_credential_glued_to_a_word_is_withheld(glued):
    out = cx._redacted(f"use {glued} now")
    assert "A" * 36 not in out and "IOSFODNN7EXAMPLE" not in out


@pytest.mark.parametrize("glued", ["ssh host10.1.2.3", "pay card4111111111111111"])
def test_an_address_or_card_glued_to_a_word_is_withheld(glued):
    out = cx._redacted(f"{glued} now")
    assert "10.1.2.3" not in out and "4111111111111111" not in out


@pytest.mark.parametrize(
    "text",
    [
        "the self_test passed before every commit",
        "run the AKIA check on the main branch",
        "bump python3.12 to sha256 on PR 5432 at 10:15",
    ],
)
def test_ordinary_words_near_a_prefix_are_not_withheld(text):
    assert cx._redacted(text) == text


def test_a_control_split_secret_withholds_the_whole_text():
    text = "never paste ghp_" + "a" * 18 + chr(8) + "a" * 18 + " here"
    assert cx._redacted(text) == cx._UNSETTLED


def test_a_finding_left_after_the_scrub_withholds_the_whole_text(monkeypatch):
    from genesis.security import output_scanner

    # A redactor that misses a shape the scanner knows: the scan still withholds.
    monkeypatch.setattr(output_scanner, "redact_credentials", lambda t: (t, []))
    assert cx._redacted("never paste ghp_" + "a" * 36 + " here") == cx._UNSETTLED


async def test_a_rule_that_only_decodes_is_stored(db_path, memory):
    item = _result(rule="Never use &lt;b&gt; tags before every commit.")
    counts = await cx.capture(db_path, _router(item), memory, [_turn()])
    assert counts == {"added": 1}


def test_genesis_views_are_built_only_when_a_result_is_checked(monkeypatch):
    calls = []
    real = cx._redacted
    monkeypatch.setattr(cx, "_redacted", lambda t: calls.append(t) or real(t))
    msgs = [_msg("assistant", f"answer {i}", i) for i in range(50)]
    msgs.append(_msg("user", "owner, recent", 50, owner=True))
    cx.owner_turns(msgs, "s1", before_line=100)
    assert calls == []


def test_text_whose_escapes_never_settle_is_replaced_whole():
    deep = "ops@example.org"
    for _ in range(12):
        deep = deep.replace("%", "%25").replace("@", "%40")
    assert cx._canonical(deep) == cx._UNSETTLED


async def test_a_redacted_quote_of_a_multi_line_genesis_message_is_found(db_path, memory):
    said = "Always contact ops@example.org before commits"
    context = f"See /home/alice\n{said}."
    quote = cx._plain(cx._redacted(said))
    assert "example.org" not in quote
    counts = await cx.capture(
        db_path, _router(_result(quote=quote)), memory, [_turn(f"{said}.", context)]
    )
    assert counts == {"quote_in_genesis_turn": 1}


async def test_an_escaped_blockquote_is_pasted_text(db_path, memory):
    said = "From now on, run the linter before every commit"
    text = f"&gt; {said}.\n\nsee above"
    counts = await cx.capture(db_path, _router(_result(quote=said)), memory, [_turn(text)])
    assert counts == {"quoted_material": 1}


def test_a_redaction_placeholder_never_anchors_a_rule():
    quote = "please use [redacted:github_token] here now"
    assert not cx._anchored(quote, "Rotate the github token weekly.")
    assert cx._anchored(quote + " and rotate", "Rotate the github token weekly.")


# ── Genesis-chat source ─────────────────────────────────────────────────────


# A row stored after any turn a test builds now has begun.
_LATER = (_now() + timedelta(hours=1)).isoformat()


async def _chat(db_path):
    """A Telegram chat: Genesis, a progress note, the owner's message 5, rows in
    another thread and in another chat, and the reply to message 5, stored after
    its turn began."""
    from genesis.db.crud.telegram_messages import store

    conn = await aiosqlite.connect(str(db_path))
    rows = [
        (42, 1, None, "user", "hello there", "inbound"),
        (42, 2, None, "genesis", GENESIS, "outbound"),
        (42, 3, None, "genesis-progress", "Still working on it", "outbound"),
        (42, 4, 9, "genesis", "A reply in another thread", "outbound"),
        (7, 2, None, "genesis", "A reply in another chat", "outbound"),
        (42, 5, None, "user", OWNER, "inbound"),
        (42, 6, None, "genesis", "Understood, the linter runs first now.", "outbound"),
    ]
    for chat, mid, thread, sender, content, direction in rows:
        await store(
            conn,
            chat_id=chat,
            message_id=mid,
            thread_id=thread,
            sender=sender,
            content=content,
            direction=direction,
            # the reply to message 5 is stored after its turn began
            timestamp=_LATER if mid == 6 else None,
        )
    return conn


async def test_a_chat_turn_reads_its_context_from_the_chat_before_it(db_path):
    conn = await _chat(db_path)
    try:
        turn = await cx.chat_owner_turn(conn, cx.ChatTurn("gs-1", 42, None, 5, OWNER))
        assert (turn.session_id, turn.locator, turn.text) == ("42", "5", OWNER)
        assert turn.context == GENESIS  # the last reply, not the progress note
        assert "Still working on it" in turn.genesis_texts
        assert GENESIS in turn.genesis_texts
        assert not any("Understood" in g or "another chat" in g for g in turn.genesis_texts)
        threaded = await cx.chat_owner_turn(conn, cx.ChatTurn("gs-1", 42, 9, 5, OWNER))
        assert threaded.context == "A reply in another thread"
        assert await cx.chat_owner_turn(conn, cx.ChatTurn("gs-1", 42, None, 404, OWNER)) is None
    finally:
        await conn.close()


async def _spawn_chat(conn, router, memory, text=OWNER):
    cx.spawn_chat_capture(conn, router, memory, cx.ChatTurn("gs-1", 42, None, 5, text))
    await asyncio.gather(*cx._TASKS)


async def test_a_chat_correction_is_captured_as_genesis_chat(db_path, memory):
    conn = await _chat(db_path)
    try:
        await _spawn_chat(conn, _router(_result()), memory)
    finally:
        await conn.close()
    (ev,) = await _evidence(db_path)
    assert ev[1:3] == ("42", "5")
    async with aiosqlite.connect(str(db_path)) as c:
        cursor = await c.execute("SELECT source FROM learned_rule_evidence")
        assert (await cursor.fetchone())[0] == "genesis_chat"


async def test_a_quote_from_an_earlier_genesis_reply_is_not_learned(db_path, memory):
    conn = await _chat(db_path)
    try:
        router = _router(_result(quote="I committed the change without running anything"))
        await _spawn_chat(conn, router, memory, text=f"{OWNER} {GENESIS}")
    finally:
        await conn.close()
    assert await _rules(db_path) == []


@pytest.mark.parametrize("off, text", [(True, OWNER), (False, "   ")])
async def test_no_chat_call_when_off_or_empty(db_path, memory, lever_cfg, off, text):
    lever_cfg["mode"] = "off" if off else "shadow"
    router = _router(_result())
    conn = await _chat(db_path)
    try:
        await _spawn_chat(conn, router, memory, text=text)
    finally:
        await conn.close()
    router.route_call.assert_not_called()


async def test_a_quote_reply_takes_the_replied_genesis_message_as_context(db_path):
    from genesis.db.crud.telegram_messages import store

    conn = await _chat(db_path)
    try:
        await store(
            conn,
            chat_id=42,
            message_id=8,
            sender="user",
            content="No, not like that",
            reply_to_message_id=2,
        )
        turn = await cx.chat_owner_turn(conn, cx.ChatTurn("gs-1", 42, None, 8, "No"))
        assert turn.context == GENESIS  # the message replied to, not the newest reply
        assert turn.origin_session == "gs-1"
    finally:
        await conn.close()


async def test_a_terminal_turn_is_keyed_by_its_session(db_path):
    async with aiosqlite.connect(str(db_path)) as conn:
        turn = await cx.chat_owner_turn(conn, cx.ChatTurn("gs-1", None, None, 123, OWNER))
    assert (turn.session_id, turn.locator, turn.context) == ("gs-1", "123", "")
    assert turn.genesis_texts == frozenset() and turn.origin_session == "gs-1"


async def test_a_reply_target_from_the_update_is_the_context(db_path):
    """A voice or caption reply, or a reply to an earlier chunk of a split answer,
    has no stored reply target: the update's own text is the context."""
    conn = await _chat(db_path)
    try:
        chunk = "First chunk of a long answer"
        turn = await cx.chat_owner_turn(
            conn, cx.ChatTurn("gs-1", 42, None, 5, OWNER, replied=chunk)
        )
        assert turn.context == chunk  # not GENESIS, the newest stored reply
        assert chunk in turn.genesis_texts and GENESIS in turn.genesis_texts
    finally:
        await conn.close()


@pytest.mark.parametrize(
    "stored",
    [
        "From now on, [run the linter](https://example.org/lint) before every commit.",
        "From now on, **run** ~~the linter before every commit~~.",
        "<b>From now on</b>, run the linter before every commit &amp; push.",  # outreach
    ],
)
async def test_a_quote_of_genesis_text_as_telegram_shows_it_is_rejected(db_path, memory, stored):
    """Telegram shows a stored reply rendered; a sentence copied from the screen
    is still Genesis text, never owner evidence."""
    counts = await cx.capture(db_path, _router(_result()), memory, [_turn(context=stored)])
    assert counts == {"quote_in_genesis_turn": 1}


def test_the_html_view_never_strips_across_lines():
    views = cx._genesis_views("If n < 3 the loop stops.\nUse the > operator in shell.")
    assert all("If n operator" not in v for v in views)


async def test_the_context_is_the_last_reply_sent_before_the_owner_wrote(db_path):
    """The owner wrote while the previous turn was still running: its reply is
    stored before this turn began, so it is in the quote check, but the owner had
    not seen it, so it is not the context."""
    from genesis.db.crud.telegram_messages import store

    conn = await aiosqlite.connect(str(db_path))
    try:
        for mid, sender, content, direction in [
            (10, "genesis", GENESIS, "outbound"),
            (11, "user", "first question", "inbound"),
            (12, "user", OWNER, "inbound"),  # sent while 11 was still being answered
            (13, "genesis", "The answer to the first question.", "outbound"),
        ]:
            await store(
                conn, chat_id=60, message_id=mid, sender=sender, content=content,
                direction=direction,
            )
        owner = await cx.chat_owner_turn(conn, cx.ChatTurn("gs-1", 60, None, 12, OWNER))
        assert owner.context == GENESIS
        assert "The answer to the first question." in owner.genesis_texts
    finally:
        await conn.close()


async def test_a_row_with_an_earlier_id_counts_whatever_its_timestamp(db_path):
    """A clock step or a late store must not drop Genesis text sent before."""
    from genesis.db.crud.telegram_messages import store

    conn = await aiosqlite.connect(str(db_path))
    try:
        await store(
            conn, chat_id=61, message_id=5, sender="genesis", content=GENESIS,
            direction="outbound", timestamp=_LATER,
        )
        await store(
            conn, chat_id=61, message_id=6, sender="user", content=OWNER, direction="inbound"
        )
        owner = await cx.chat_owner_turn(conn, cx.ChatTurn("gs-1", 61, None, 6, OWNER))
        assert GENESIS in owner.genesis_texts and owner.context == GENESIS
    finally:
        await conn.close()


def test_the_turn_start_keeps_its_microseconds():
    started = cx.ChatTurn("gs-1", 1, None, 1, "x").started
    assert len(started.split("+")[0].split(".")[1]) == 6


async def test_history_is_every_genesis_message_stored_before_the_turn_began(db_path):
    """The chat lock runs each turn whole, so every Genesis row stored before this
    turn began was shown before it, whatever its id: an answer sent in chunks is
    stored under its last chunk id, which can follow the owner message id. The
    reply to this turn is stored after it began and is left out."""
    from genesis.db.crud.telegram_messages import store

    conn = await aiosqlite.connect(str(db_path))
    try:
        await store(
            conn, chat_id=50, message_id=101, sender="user", content=OWNER, direction="inbound"
        )
        chunked = f"First chunk text. {GENESIS} Last chunk text."
        await store(  # the whole answer, under its last chunk id
            conn, chat_id=50, message_id=102, sender="genesis", content=chunked,
            direction="outbound",
        )
        pasted = f"No. {GENESIS} Last chunk text. Never again."  # copied across chunks
        turn = cx.ChatTurn("gs-1", 50, None, 101, pasted)
        await store(  # the reply to this turn
            conn, chat_id=50, message_id=103, sender="genesis", content="Later.",
            direction="outbound", timestamp=_LATER,
        )
        owner = await cx.chat_owner_turn(conn, turn)
        assert chunked in owner.genesis_texts
        # its last chunk was sent after the owner wrote, so it is not the context
        assert owner.context == ""
        assert "Later." not in owner.genesis_texts
        # a quote spanning the chunk boundary is in the whole answer
        item = _result(quote=f"{GENESIS} Last chunk text")
        assert cx._check(item, owner)[0] == "quote_in_genesis_turn"
    finally:
        await conn.close()


async def test_a_chat_memory_names_the_genesis_session_and_no_line(db_path, memory):
    conn = await _chat(db_path)
    try:
        await _spawn_chat(conn, _router(_result(scope="project")), memory)
    finally:
        await conn.close()
    kwargs = memory.store.call_args.kwargs
    assert kwargs["source_session_id"] == "gs-1" and kwargs["source_line_range"] is None
    assert kwargs["source_pipeline"] == "genesis_chat"


async def test_a_chat_capture_failure_is_logged_not_raised(db_path, memory, caplog):
    with patch.object(cx, "chat_owner_turn", AsyncMock(side_effect=RuntimeError("db gone"))):
        async with aiosqlite.connect(str(db_path)) as conn:
            await _spawn_chat(conn, _router(_result()), memory)
    assert "Genesis-chat correction capture failed" in caplog.text


async def test_a_terminal_quote_of_an_earlier_reply_is_dropped(db_path, memory):
    """Spec S2 on the terminal: the loop's kept replies are the Genesis text."""
    earlier = ("Something else entirely.", GENESIS)
    async with aiosqlite.connect(str(db_path)) as conn:
        turn = await cx.chat_owner_turn(
            conn, cx.ChatTurn("gs-1", None, None, 123, f"{OWNER} {GENESIS}", earlier)
        )
    assert turn.context == GENESIS  # the previous reply
    router = _router(_result(quote="I committed the change without running anything"))
    counts = await cx.capture(db_path, router, memory, [turn], source="genesis_chat")
    assert counts == {"quote_in_genesis_turn": 1}
    assert await _rules(db_path) == []
