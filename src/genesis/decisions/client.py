"""The decision client: registered specs in, typed ``Decision`` values out.

A caller hands ``decide_many`` one state and the questions to ask about it,
and gets ``Decision`` values back from whichever backend answered. The
backend is a ``DecisionBackend``; the one implementation today is TypeSafe's
hosted System One model (Jev), reached through its official SDK
(``typesafe-sdk``, MIT). A second backend (a local model) plugs in behind the
same protocol.

A hosted model resolves to ``Mode.TYPED``: its probabilities are advisory, so
``decide_many`` refuses a ``consumes: threshold`` spec outside Calibrated mode
(``DecisionSpec.gate`` would abstain on every such score anyway). The model is
pinned: a moving ``jev-latest`` would change answers under a site with no trace.

Provider trouble never raises. It returns a ``DecisionFailure`` whose ``kind``
lets a caller tell an outage (retry later) from a bad key or a malformed reply
(stop and count). A caller bug (a threshold spec in Typed mode, a duplicate
key, a missing wording parameter) raises ``ValueError`` before anything is sent.

Logging: this module never logs state text or the key. The SDK logs request
and response bodies at DEBUG, and its own ``TYPESAFE_LOG_LEVEL`` can lower its
logger's level at any time, so a filter on that logger drops every record
below INFO whatever the level says. The endpoint is pinned in code
(``BASE_URL``), never taken from ``TYPESAFE_BASE_URL``: where owner text goes
is decided here.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import string
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from dotenv import dotenv_values

from genesis.decisions.types import Consumes, Decision, DecisionSpec, Mode, QuestionType
from genesis.env import secrets_path

logger = logging.getLogger(__name__)


class _DropBelowInfo(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno >= logging.INFO


_SDK_FILTER = _DropBelowInfo()
logging.getLogger("typesafe_sdk").addFilter(_SDK_FILTER)

#: The secrets.env name of the key. The SDK's own default (``TYPESAFE_API_KEY``)
#: is not used: this install names every provider key ``API_KEY_<PROVIDER>``.
KEY_NAME = "API_KEY_TYPESAFE"
#: Pinned. Measured on a live install's hook log (1,274 calls, 2026-12-02):
#: p50 2.24 s, p90 3.57 s, p99 12 s, 4 calls over 20 s.
DEFAULT_MODEL = "jev-1.13.0"
BASE_URL = "https://api.typesafe.ai"
#: Per-call bound: cuts the 0.3% tail over 20 s (those rows wait for the next
#: run) instead of holding a worker for the 82 s maximum seen.
TIMEOUT_S = 20.0
MAX_RETRIES = 2
#: The whole request, retries included: one full attempt plus a quick retry. A
#: request still running then returns "unavailable" and its item waits.
REQUEST_DEADLINE_S = 30.0
#: Answers arrive rounded to this step (measured: 2 decimals), so a total may
#: miss 1 by half a step per option; more than that is malformed.
PROBABILITY_STEP = 0.01

FailureKind = Literal["unavailable", "auth", "malformed", "internal"]


@dataclass(frozen=True)
class Ask:
    """One question in a request: ``key`` names its answer, ``spec`` its site.

    ``params`` fills ``{placeholders}`` in the spec's registered wording (a noul
    asked once per anchor). The wording itself always comes from the registry,
    so an overlay rewording is what gets sent.
    """

    key: str
    spec: DecisionSpec
    params: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class DecisionBatch:
    decisions: Mapping[str, Decision]
    model_version: str | None
    input_tokens: int | None
    output_tokens: int | None
    #: Keys whose answer was missing or did not fit the spec (counted, never guessed).
    malformed: tuple[str, ...] = ()


@dataclass(frozen=True)
class DecisionFailure:
    kind: FailureKind
    status: int | None = None
    request_id: str | None = None


class DecisionBackend(Protocol):
    name: str
    model: str

    async def ask(
        self, state: Any, asks: Sequence[Ask], wording: Mapping[str, str]
    ) -> DecisionBatch: ...

    async def aclose(self) -> None: ...


def wording(ask: Ask) -> str:
    """The registered instructions with ``params`` filled in; any mismatch raises."""
    text = ask.spec.instructions
    fields = {name for _, name, _, _ in string.Formatter().parse(text) if name}
    if fields != set(ask.params):
        raise ValueError(
            f"{ask.spec.name}: wording placeholders {sorted(fields)} do not match params {sorted(ask.params)}"
        )
    return text.format(**ask.params) if fields else text


def _probability(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) and 0.0 <= value <= 1.0 else None


def to_decision(ask: Ask, answer: Any, model_version: str | None) -> Decision | None:
    """Map one SDK answer onto the spec, or None when it does not fit the spec."""
    spec, kind = ask.spec, getattr(answer, "type", None)
    if spec.type == QuestionType.CHOICE and kind == "choice":
        raw = getattr(answer, "probabilities", None) or {}
        dist = {k: _probability(v) for k, v in raw.items()}
        # The SDK schema: one probability per criterion, summing to about 1, and
        # the choice is the most probable (ties allowed). Its model checks only
        # the types, so the client holds an answer to the rest.
        if (
            set(dist) != set(spec.options)
            or any(v is None for v in dist.values())
            or abs(sum(dist.values()) - 1.0) > PROBABILITY_STEP / 2 * len(dist) + 1e-9
            or answer.choice not in dist
            or dist[answer.choice] < max(dist.values())
        ):
            return None
        value, confidence = answer.choice, dist[answer.choice]
    elif spec.type == QuestionType.NOUL and kind == "noul":
        p = _probability(getattr(answer, "noul", None))
        if p is None:
            return None
        value, dist, confidence = p, {"yes": p, "no": 1.0 - p}, max(p, 1.0 - p)
    else:
        return None
    return Decision(
        name=spec.name,
        value=value,
        distribution=dist,
        confidence=confidence,
        mode=Mode.TYPED,
        backend="typesafe",
        model_version=model_version,
    )


@dataclass
class TypesafeBackend:
    """TypeSafe's hosted model. Use as ``async with``, inside the running loop."""

    client: Any
    model: str = DEFAULT_MODEL
    name: str = field(default="typesafe", init=False)

    async def ask(
        self, state: Any, asks: Sequence[Ask], wording: Mapping[str, str]
    ) -> DecisionBatch:
        from typesafe_sdk import Choice, Noul

        questions: dict[str, Any] = {}
        for ask in asks:
            if ask.spec.type == QuestionType.CHOICE:
                questions[ask.key] = Choice(
                    instructions=wording[ask.key], criteria=dict(ask.spec.options)
                )
            elif ask.spec.type == QuestionType.NOUL:
                questions[ask.key] = Noul(instructions=wording[ask.key])
            else:
                raise ValueError(
                    f"{ask.spec.name}: a {ask.spec.type.value} question is not supported"
                )
        response = await self.client.system_one(state=state, questions=questions)
        model_version = getattr(response, "model", None)
        answers = getattr(response, "answers", None) or {}
        decisions, malformed = {}, []
        for ask in asks:
            decision = to_decision(ask, answers.get(ask.key), model_version)
            if decision is None:
                malformed.append(ask.key)
            else:
                decisions[ask.key] = decision
        usage = getattr(response, "usage", None)
        return DecisionBatch(
            decisions=decisions,
            model_version=model_version,
            input_tokens=getattr(usage, "input_tokens", None),
            output_tokens=getattr(usage, "output_tokens", None),
            malformed=tuple(malformed),
        )

    async def aclose(self) -> None:
        await self.client.aclose()

    async def __aenter__(self) -> TypesafeBackend:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()


async def record_usage(db: Any, batch: DecisionBatch, *, call_site: str) -> None:
    """Write one ``cost_events`` row for a decision request (observability only).

    The provider reports tokens but no price, so the row carries the tokens
    with ``cost_known=False``. A failed write is logged and never raised: cost
    tracking must not stop the work it measures.
    """
    import uuid
    from datetime import UTC, datetime

    from genesis.db.crud import cost_events

    try:
        await cost_events.create(
            db,
            id=str(uuid.uuid4()),
            event_type="api_call",
            provider="typesafe",
            model=batch.model_version,
            input_tokens=batch.input_tokens,
            output_tokens=batch.output_tokens,
            cost_usd=0.0,
            cost_known=False,
            metadata={
                "call_site": call_site,
                "answers": len(batch.decisions),
                "malformed": len(batch.malformed),
            },
            created_at=datetime.now(UTC).isoformat(),
        )
    except Exception as exc:  # noqa: BLE001 - observability must not fail the caller
        logger.warning("decision usage not recorded (%s)", type(exc).__name__)


def api_key() -> str | None:
    """The key from the environment, else from secrets.env; None when absent or unreadable."""
    key = os.environ.get(KEY_NAME, "").strip()
    if key:
        return key
    try:
        return (
            dotenv_values(secrets_path(), interpolate=False).get(KEY_NAME) or ""
        ).strip() or None
    except (OSError, ValueError):  # ValueError covers a non-UTF-8 file
        return None


def backend_from_install(*, model: str = DEFAULT_MODEL) -> TypesafeBackend | None:
    """The hosted backend, or None when this install has no usable key or no SDK."""
    key = api_key()
    if key is None:
        return None
    try:
        from typesafe_sdk import AsyncTypeSafeClient, RetryPolicy

        client = AsyncTypeSafeClient(
            api_key=key,
            base_url=BASE_URL,
            model=model,
            retry=RetryPolicy(max_retries=MAX_RETRIES),
            timeout=TIMEOUT_S,
        )
    except Exception as exc:  # noqa: BLE001 - a bad key or a missing SDK means "no backend"
        logger.warning(
            "%s set but the decision backend did not start (%s)", KEY_NAME, type(exc).__name__
        )
        return None
    return TypesafeBackend(client=client, model=model)


def resolve_mode(backend: DecisionBackend | None) -> Mode:
    """Hosted means Typed; no backend means Legacy. Calibrated needs a fitted site."""
    return Mode.LEGACY if backend is None else Mode.TYPED


def _failure_kind(exc: BaseException) -> tuple[FailureKind, int | None, str | None]:
    from typesafe_sdk._core import errors as e

    status = getattr(exc, "status", None)
    request_id = getattr(exc, "request_id", None)
    if isinstance(exc, (e.TypeSafeAuthenticationError, e.TypeSafePermissionDeniedError)):
        return "auth", status, request_id
    if isinstance(
        exc, (e.TypeSafeAPIConnectionError, e.TypeSafeRateLimitError, e.TypeSafeInternalServerError)
    ):
        return "unavailable", status, request_id
    if isinstance(exc, e.TypeSafeAPIError):
        return (
            ("unavailable" if isinstance(status, int) and status >= 500 else "malformed"),
            status,
            request_id,
        )
    if isinstance(exc, (e.TypeSafeError, TimeoutError)):
        return "unavailable", status, request_id
    return "internal", None, None


async def decide_many(
    state: Any, asks: Sequence[Ask], *, backend: DecisionBackend | None
) -> DecisionBatch | DecisionFailure | None:
    """Ask every question about one ``state`` in a single request.

    None: no backend (Legacy mode) or nothing to ask; nothing is sent.
    DecisionFailure: the provider call failed; ``kind`` says how.
    DecisionBatch: answers, plus the keys whose answer was missing or malformed.
    """
    if backend is None or not asks:
        return None
    keys = [ask.key for ask in asks]
    if len(set(keys)) != len(keys):
        raise ValueError(
            f"duplicate answer keys: {sorted(k for k in set(keys) if keys.count(k) > 1)}"
        )
    if not isinstance(state, (str, Mapping)):
        raise ValueError(f"state must be text or a mapping, not {type(state).__name__}")
    if not isinstance(state, str):
        # JSON values only, at every depth: the SDK serialises an asset found
        # anywhere in the body, and reads a path-backed one from disk.
        try:
            state = json.loads(json.dumps(dict(state), allow_nan=False))
        except (TypeError, ValueError):
            raise ValueError("state must hold only JSON values (no SDK assets)") from None
    mode = resolve_mode(backend)
    for ask in asks:
        if ask.spec.type not in (QuestionType.CHOICE, QuestionType.NOUL):
            raise ValueError(f"{ask.spec.name}: a {ask.spec.type.value} question is not supported")
        if ask.spec.consumes == Consumes.THRESHOLD and mode != Mode.CALIBRATED:
            raise ValueError(f"{ask.spec.name} thresholds; it cannot be asked in {mode.value} mode")
    texts = {ask.key: wording(ask) for ask in asks}
    try:
        # The SDK's timeout bounds each attempt; this bounds the request, retries included.
        async with asyncio.timeout(REQUEST_DEADLINE_S):
            return await backend.ask(state, asks, texts)
    except Exception as exc:  # noqa: BLE001 - provider trouble is a value, never an exception
        kind, status, request_id = _failure_kind(exc)
        logger.warning(
            "decision request failed: %s (%s, status=%s, request_id=%s)",
            kind,
            type(exc).__name__,
            status,
            request_id,
        )
        return DecisionFailure(kind=kind, status=status, request_id=request_id)
