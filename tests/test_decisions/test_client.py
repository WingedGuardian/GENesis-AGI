"""The hosted decision client: spec -> typed question -> Decision, with no network.

The fake client returns the SDK's own answer and error types, so the mapping is
tested against the shapes the API really sends, not against a hand-written guess.
"""

from __future__ import annotations

from types import SimpleNamespace

import httpx2
import pytest
from typesafe_sdk import ChoiceAnswer, NoulAnswer
from typesafe_sdk._core.errors import (
    TypeSafeAPIConnectionError,
    TypeSafeAuthenticationError,
    TypeSafeBadRequestError,
)

from genesis.decisions import DecisionSpec, Fallback, Mode, QuestionType
from genesis.decisions import client as dc

KIND = DecisionSpec(
    name="ruling_kind",
    type=QuestionType.CHOICE,
    instructions="What kind of answer is this?",
    consumes="argmax",
    fallback=Fallback(typed="argmax_advisory", legacy="unjudged_row_waits"),
    owner="memory.ruling_judge",
    options={"standing": "a lasting rule", "approval": "a yes to one action"},
)
ABOUT = DecisionSpec(
    name="ruling_anchor",
    type=QuestionType.NOUL,
    instructions="Is this answer about {work}?",
    consumes="ordering",
    fallback=Fallback(typed="rank_advisory", legacy="unjudged_row_waits"),
    owner="memory.ruling_judge",
)


class FakeClient:
    """Records what was sent; answers with real SDK answer objects."""

    def __init__(self, answers=None, exc=None, usage=(120, 9), model="jev-1.13.0"):
        self.answers, self.exc, self.model, self.sent, self.closed = (
            answers or {},
            exc,
            model,
            [],
            False,
        )
        self.usage = (
            SimpleNamespace(input_tokens=usage[0], output_tokens=usage[1]) if usage else None
        )

    async def system_one(self, *, state, questions):
        self.sent.append((state, questions))
        if self.exc:
            raise self.exc
        return SimpleNamespace(model=self.model, usage=self.usage, answers=self.answers)

    async def aclose(self):
        self.closed = True


def _choice(choice, probs, conf=0.5):
    return ChoiceAnswer(type="choice", choice=choice, confidence=conf, probabilities=probs)


def _backend(fake):
    return dc.TypesafeBackend(client=fake, model="jev-1.13.0")


def _http_error(cls, status):
    return cls(status, {"error": "x"}, httpx2.Headers({}))


async def test_a_choice_and_a_noul_map_to_decisions():
    fake = FakeClient(
        {
            "kind": _choice("standing", {"standing": 0.8, "approval": 0.2}, conf=0.6),
            "about_1": NoulAnswer(type="noul", noul=0.9),
        }
    )
    batch = await dc.decide_many(
        {"question": "q"},
        [dc.Ask("kind", KIND), dc.Ask("about_1", ABOUT, params={"work": "pull request #1"})],
        backend=_backend(fake),
    )
    assert isinstance(batch, dc.DecisionBatch) and batch.malformed == ()
    kind = batch.decisions["kind"]
    # confidence is p(argmax), the number a later rule reads, not the SDK's spread measure
    assert (kind.name, kind.value, kind.confidence) == ("ruling_kind", "standing", 0.8)
    assert (kind.mode, kind.backend, kind.model_version) == (Mode.TYPED, "typesafe", "jev-1.13.0")
    about = batch.decisions["about_1"]
    assert about.value == 0.9 and dict(about.distribution) == {"yes": 0.9, "no": pytest.approx(0.1)}
    assert (batch.input_tokens, batch.output_tokens) == (120, 9)
    state, questions = fake.sent[0]
    assert state == {"question": "q"}
    assert dict(questions["kind"].criteria) == {
        "standing": "a lasting rule",
        "approval": "a yes to one action",
    }
    assert questions["about_1"].instructions == "Is this answer about pull request #1?"


async def test_missing_or_off_spec_answers_are_counted_never_invented():
    fake = FakeClient(
        {
            "a": _choice("maybe", {"maybe": 1.0}),  # not one of the spec's options
            "b": _choice("standing", {"standing": 1.5, "approval": 0.0}),  # not a probability
        }
    )
    # d: a label outside the options while the probabilities stay in-spec
    fake.answers["d"] = _choice("maybe", {"standing": 0.6, "approval": 0.4})
    asks = [dc.Ask(k, KIND) for k in ("a", "b", "c", "d")]  # c: no answer at all
    batch = await dc.decide_many("s", asks, backend=_backend(fake))
    assert batch.decisions == {} and batch.malformed == ("a", "b", "c", "d")


async def test_missing_token_counts_keep_the_answers():
    fake = FakeClient({"kind": _choice("standing", {"standing": 1.0, "approval": 0.0})}, usage=None)
    batch = await dc.decide_many("s", [dc.Ask("kind", KIND)], backend=_backend(fake))
    assert "kind" in batch.decisions and batch.input_tokens is None


@pytest.mark.parametrize(
    ("exc", "kind"),
    [
        (TypeSafeAPIConnectionError("down"), "unavailable"),
        (TimeoutError(), "unavailable"),
        (_http_error(TypeSafeAuthenticationError, 401), "auth"),
        (_http_error(TypeSafeBadRequestError, 400), "malformed"),
        (RuntimeError("our bug"), "internal"),
    ],
)
async def test_provider_trouble_is_a_typed_failure_never_an_exception(exc, kind):
    result = await dc.decide_many(
        "s", [dc.Ask("kind", KIND)], backend=_backend(FakeClient(exc=exc))
    )
    assert isinstance(result, dc.DecisionFailure) and result.kind == kind


async def test_no_backend_is_legacy_and_sends_nothing():
    assert dc.resolve_mode(None) == Mode.LEGACY
    assert await dc.decide_many("s", [dc.Ask("kind", KIND)], backend=None) is None


def test_a_hosted_backend_is_typed():
    assert dc.resolve_mode(_backend(FakeClient())) == Mode.TYPED


async def test_a_threshold_site_is_refused_in_typed_mode_before_sending():
    gate = DecisionSpec(
        name="g",
        type=QuestionType.NOUL,
        instructions="Act?",
        consumes="threshold",
        threshold=0.5,
        dead_band=0.05,
        tie_rule="exclusive",
        fallback=Fallback(typed="x", legacy="x"),
        owner="m",
    )
    fake = FakeClient()
    with pytest.raises(ValueError, match="thresholds"):
        await dc.decide_many("s", [dc.Ask("g", gate)], backend=_backend(fake))
    assert fake.sent == []


async def test_caller_mistakes_raise_before_sending():
    fake = FakeClient()
    with pytest.raises(ValueError, match="duplicate"):
        await dc.decide_many("s", [dc.Ask("k", KIND), dc.Ask("k", KIND)], backend=_backend(fake))
    with pytest.raises(ValueError, match="placeholders"):
        await dc.decide_many("s", [dc.Ask("a", ABOUT)], backend=_backend(fake))
    with pytest.raises(ValueError, match="placeholders"):
        await dc.decide_many("s", [dc.Ask("k", KIND, params={"work": "x"})], backend=_backend(fake))
    assert fake.sent == []


async def test_the_backend_closes_its_client():
    fake = FakeClient()
    async with _backend(fake):
        pass
    assert fake.closed


def test_the_key_comes_from_the_env_then_the_secrets_file(monkeypatch, tmp_path):
    secrets = tmp_path / "secrets.env"
    secrets.write_text("API_KEY_TYPESAFE=from-file\nOTHER=x\n")
    monkeypatch.setattr(dc, "secrets_path", lambda: secrets)
    monkeypatch.delenv("API_KEY_TYPESAFE", raising=False)
    assert dc.api_key() == "from-file"
    monkeypatch.setenv("API_KEY_TYPESAFE", "from-env")
    assert dc.api_key() == "from-env"


def test_no_key_means_no_backend(monkeypatch, tmp_path):
    monkeypatch.setattr(dc, "secrets_path", lambda: tmp_path / "absent.env")
    monkeypatch.delenv("API_KEY_TYPESAFE", raising=False)
    assert dc.api_key() is None
    assert dc.backend_from_install() is None


def test_a_backend_that_cannot_start_is_no_backend(monkeypatch):
    monkeypatch.setenv("API_KEY_TYPESAFE", "k")

    def boom(**_kw):
        raise RuntimeError("bad key")

    monkeypatch.setattr("typesafe_sdk.AsyncTypeSafeClient", boom)
    assert dc.backend_from_install() is None


def test_sdk_debug_records_are_dropped_even_when_its_env_lowers_the_level(monkeypatch):
    import logging

    from typesafe_sdk._core import logging as sdk_logging

    monkeypatch.setenv("TYPESAFE_LOG_LEVEL", "debug")
    sdk_logging.setup_logging()  # what the SDK does on import
    sdk_logger = logging.getLogger("typesafe_sdk")
    assert sdk_logger.level == logging.DEBUG  # the SDK did lower it
    seen = []
    handler = logging.Handler()
    handler.emit = seen.append
    sdk_logger.addHandler(handler)
    try:
        sdk_logger.debug("request body: owner text")
        sdk_logger.warning("a warning still gets through")
    finally:
        sdk_logger.removeHandler(handler)
        sdk_logger.setLevel(logging.NOTSET)
    assert [r.levelno for r in seen] == [logging.WARNING]


def test_the_endpoint_is_pinned_not_taken_from_the_env(monkeypatch):
    monkeypatch.setenv("API_KEY_TYPESAFE", "k")
    monkeypatch.setenv("TYPESAFE_BASE_URL", "https://elsewhere.example")
    seen = {}

    def capture(**kw):
        seen.update(kw)
        return FakeClient()

    monkeypatch.setattr("typesafe_sdk.AsyncTypeSafeClient", capture)
    assert dc.backend_from_install() is not None
    assert seen["base_url"] == "https://api.typesafe.ai"


async def test_state_must_be_text_or_json_and_types_must_be_supported():
    from pathlib import Path

    score = DecisionSpec(
        name="s",
        type=QuestionType.SCORE,
        instructions="How urgent?",
        consumes="ordering",
        fallback=Fallback(typed="x", legacy="x"),
        owner="m",
        criteria=("low", "high"),
    )
    fake = FakeClient()
    with pytest.raises(ValueError, match="state"):
        await dc.decide_many(Path("/etc/hostname"), [dc.Ask("kind", KIND)], backend=_backend(fake))
    with pytest.raises(ValueError, match="score"):
        await dc.decide_many("s", [dc.Ask("s", score)], backend=_backend(fake))
    assert fake.sent == []


async def test_usage_is_recorded_to_cost_events_and_a_failed_write_never_raises():
    import aiosqlite

    from genesis.db.schema import create_all_tables

    batch = dc.DecisionBatch(
        decisions={}, model_version="jev-1.13.0", input_tokens=520, output_tokens=65
    )
    async with aiosqlite.connect(":memory:") as db:
        await create_all_tables(db)
        await dc.record_usage(db, batch, call_site="ruling_judge")
        rows = await (
            await db.execute(
                "SELECT event_type, provider, model, input_tokens, output_tokens, cost_usd, cost_known FROM cost_events"
            )
        ).fetchall()
    assert rows == [("api_call", "typesafe", "jev-1.13.0", 520, 65, 0.0, 0)]

    class Broken:
        async def execute(self, *_a, **_k):
            raise RuntimeError("db down")

    await dc.record_usage(Broken(), batch, call_site="ruling_judge")  # logged, not raised


async def test_an_sdk_asset_or_non_json_value_anywhere_in_state_is_refused_before_sending():
    from pathlib import Path

    from typesafe_sdk import Image

    fake = FakeClient()
    for state in (
        {"doc": {"inner": [Image(Path("/nonexistent/x.png"))]}},
        {"n": float("nan")},
        {"obj": object()},
    ):
        with pytest.raises(ValueError, match="JSON"):
            await dc.decide_many(state, [dc.Ask("kind", KIND)], backend=_backend(fake))
    assert fake.sent == []
    ok = FakeClient({"kind": _choice("standing", {"standing": 1.0, "approval": 0.0})})
    await dc.decide_many({"q": ["a", {"b": 1}]}, [dc.Ask("kind", KIND)], backend=_backend(ok))
    assert ok.sent[0][0] == {"q": ["a", {"b": 1}]}


async def test_the_whole_request_is_bounded_including_retries(monkeypatch):
    import asyncio

    class Stalls(FakeClient):
        async def system_one(self, *, state, questions):
            await asyncio.sleep(5)

    monkeypatch.setattr(dc, "REQUEST_DEADLINE_S", 0.05)
    result = await dc.decide_many("s", [dc.Ask("kind", KIND)], backend=_backend(Stalls()))
    assert isinstance(result, dc.DecisionFailure) and result.kind == "unavailable"


@pytest.mark.parametrize(
    ("choice", "probs", "ok"),
    [
        ("standing", {"standing": 0.2, "approval": 0.8}, False),  # not the most probable
        ("standing", {"standing": 0.5, "approval": 0.5}, True),  # a tie is allowed
        ("standing", {"standing": 1.0}, False),  # a criterion is missing
        ("standing", {"standing": 0.8, "approval": 0.8}, False),  # sums to 1.6
        ("standing", {"standing": 0.81, "approval": 0.2}, True),  # 1.01: two rounded values
        ("standing", {"standing": 0.82, "approval": 0.2}, False),  # 1.02: beyond rounding
    ],
)
async def test_a_choice_answer_must_match_the_sdk_schema(choice, probs, ok):
    fake = FakeClient({"kind": _choice(choice, probs)})
    batch = await dc.decide_many("s", [dc.Ask("kind", KIND)], backend=_backend(fake))
    assert ("kind" in batch.decisions) is ok and (batch.malformed == ()) is ok
