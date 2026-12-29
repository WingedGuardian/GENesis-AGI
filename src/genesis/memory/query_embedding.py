"""Decide once per recall request whether its query may leave the box.

``prepare_recall_query`` reads the committed credential snapshot, checks and
scrubs the query, and returns one ``RecallQuery``. Every outbound use of that
request's query consults it: the embedding provider, the reranker, the
corrective grading model and corrective web search. Each skips its call when
the decision withholds the query, the way recall already falls back to keyword
search when no embedding is available. Keyword search, intent and other local
work keep the caller's text.
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
import unicodedata
from contextlib import closing, suppress
from dataclasses import dataclass, field
from pathlib import Path
from threading import BoundedSemaphore
from typing import TYPE_CHECKING
from urllib.parse import unquote

import aiosqlite

from genesis.db.admission import assert_admitted
from genesis.db.connection import SerializedConnection
from genesis.db.crud import knowledge as knowledge_crud
from genesis.db.crud.knowledge import SECRET_PLACEHOLDER
from genesis.db.integrity import ro_uri
from genesis.db.physical_work import PhysicalWork
from genesis.db.request_database import RequestDatabase
from genesis.memory.embeddings import EmbeddingUnavailableError
from genesis.memory.reference_ops import _VALUE_MARKER, parse_reference_body
from genesis.security.output_scanner import (
    LOCATION_FINDINGS,
    canonical_text,
    scan_outbound_normalised,
)
from genesis.transcript_analytics import scrub

if TYPE_CHECKING:
    from genesis.memory.embeddings import EmbeddingProvider

# Bound preparation independently of provider latency. Indexed reads and
# scrubbing were below 1 ms p95 on 100k synthetic ordinary rows, before checkout.
_PREPARE_TIMEOUT_S = 0.25
_PREPARATION_SLOTS = BoundedSemaphore(4)
# A query above this length is withheld rather than checked or truncated, so
# scrubbing and the scanner stay inside the preparation budget.
_MAX_QUERY_CHARS = 4096


class QueryEmbeddingWithheld(EmbeddingUnavailableError):
    """No authorized input is available to the query embedding provider."""


_MINT = object()


@dataclass(frozen=True)
class RecallQuery:
    """One recall request's decision about its query.

    ``text`` is the caller's query, for local work only. ``outbound`` is the
    only text an external service may receive for this request, or None when
    the query is withheld, with ``reason`` saying why. Only this module makes
    one (``prepare_recall_query``), so a caller cannot construct an authorized
    decision by hand.
    """

    text: str
    outbound: str | None
    reason: str | None = None
    _mint: object = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._mint is not _MINT:
            msg = "a RecallQuery is made only by prepare_recall_query"
            raise TypeError(msg)

    @property
    def withheld(self) -> bool:
        return self.outbound is None


def _decision(text: str, outbound: str | None, reason: str | None = None) -> RecallQuery:
    return RecallQuery(text, outbound, reason, _MINT)


async def _prepare_in_thread(fn, *args):
    work = PhysicalWork(fn, args, {})
    # A submission can fail after enqueuing work. Wait for the physical
    # wrapper's terminal state before admitting another preparation.
    with suppress(Exception):
        work.submit()
    return await work.result()


def _read_named_rows(path: Path):
    # The worker owns opening, reading and closing. The request can degrade
    # within its deadline even if SQLite has yet to return from a busy read.
    assert_admitted(path)
    with closing(sqlite3.connect(ro_uri(path), uri=True, timeout=_PREPARE_TIMEOUT_S)) as reader:
        assert_admitted(path)
        return knowledge_crud.read_credential_snapshot(reader)


async def _read_rows(db):
    path = None
    if isinstance(db, SerializedConnection):
        path = db._db_path
        if path is None:
            return await knowledge_crud.committed_credential_snapshot(db)
    elif isinstance(db, RequestDatabase):
        path = db.path
    elif isinstance(db, aiosqlite.Connection):
        path = await knowledge_crud.main_database_path(db)
    if path is not None:
        return await _prepare_in_thread(_read_named_rows, path)

    # Isolated in-memory callers have no second database connection.
    if getattr(db, "in_transaction", False) is True:
        raise QueryEmbeddingWithheld("credential_snapshot_unavailable")
    rows = await knowledge_crud.credential_snapshot(db)
    if getattr(db, "in_transaction", False) is True:
        raise QueryEmbeddingWithheld("credential_snapshot_unavailable")
    return rows


# The trailer the old formatters wrote after the value line: at most one
# "Tags: a, b" line, then at most one "Captured:" line. The reference_store
# tool wrote session=, via= and at= in that order, each optional, and via= is
# the caller's free text (mcp/memory/knowledge.py); extraction wrote
# "via=extraction_job session=<id>" (memory/reference_extraction.py).
_FORMATTER_TAGS = re.compile(r"Tags: .+")
_FORMATTER_CAPTURED = re.compile(r"Captured: (?:(?:session=\S+(?: via=.+?)?|via=.+?)(?: at=\S+)?|at=\S+)")


def _inline_values(body: str) -> set[str]:
    """Every value a body written before the split-value migration could hold.

    Its formatter wrote a free-text description before the value marker, so
    the description may spell the marker: each marker starts a candidate.
    After the value it wrote a trailer of one Tags and one Captured line, which
    is not the credential; lines in exactly that shape are dropped, so a query
    naming a tag or a capture session is not withheld. A line the formatter
    could not have written there, or one that would leave no value, stays.
    """
    values = set()
    start = body.find(_VALUE_MARKER)
    while start != -1:
        lines = body[start + len(_VALUE_MARKER) :].split("\n")
        for shape in (_FORMATTER_CAPTURED, _FORMATTER_TAGS):
            if len(lines) > 1 and shape.fullmatch(lines[-1]):
                lines.pop()
        values.add("\n".join(lines))
        start = body.find(_VALUE_MARKER, start + 1)
    return values


def _stored_values(rows) -> set[str]:
    values = set()
    for body, secret_ref, held in rows:
        if not body or _VALUE_MARKER not in body:
            raise QueryEmbeddingWithheld("credential_snapshot_unavailable")
        inline = parse_reference_body(body)["value"]
        if inline == SECRET_PLACEHOLDER:
            if not secret_ref or held is None:
                raise QueryEmbeddingWithheld("credential_snapshot_unavailable")
            values.add(held)
        else:
            if secret_ref is not None:
                raise QueryEmbeddingWithheld("credential_snapshot_unavailable")
            values |= _inline_values(body)
    return values


# A held value is matched by its runs of letters and digits (after removing
# format characters, combining marks, modifier letters and invisible fillers,
# then NFKC and case folding), not by its spelling.
#
# A string is distinctive when it looks like key material: at least _MIN_MIXED
# characters mixing letters and digits, or at least _MIN_DIGITS digits. Plain
# words are not distinctive: on one install's distinct recall queries, counting
# any run of 6 or more characters withheld 5,720 of 7,888, nearly all on words
# its own memories use thousands of times (PR #5527, measured 2026-12-13).
#
# A value's distinctive strings are its distinctive runs and the joins in
# _joined_keys (a key, card, PIN or phone number written with separators).
# The query side joins all its runs too, so separators, quotes, escapes and
# string concatenation in the query cannot split one. A distinctive string
# shorter than _WINDOW must appear in the query's joined letters and digits; a
# longer one matches by any _WINDOW-character slice, which also catches part of
# a long key. Every value also matches when all its runs appear in order, as
# whole runs; for a value of plain words that is the only match.
_MIN_MIXED = 6
_MIN_DIGITS = 8
_WINDOW = 12
_RUN = re.compile(r"[^\W_]+")
# Hangul and braille fillers that render as nothing; the first three are
# letters to Unicode, so they would otherwise sit inside a run.
_FILLERS = frozenset("\u3164\u115f\u1160\u2800")
# Format characters, combining marks, and modifier letters (U+02B0 and kin,
# which NFKC would turn into an extra letter inside a run). Both the value and
# the query drop the same characters, so dropping one can only make two
# spellings match, never stop a stored value from matching.
_DROPPED_CATEGORIES = frozenset({"Cf", "Mn", "Me", "Lm"})
# A backslash escape glues its letters and digits to the runs beside it, so
# each one is also read as a separator. Never decoded here: canonical_text
# does that, and a character it decoded after a backslash is kept.
_ESCAPE = re.compile(r"\\+(?:u[0-9A-Fa-f]{4}|U[0-9A-Fa-f]{8}|x[0-9A-Fa-f]{2}|[!-~])")
# Each nested layer of string escaping doubles the backslashes before a \u or
# \x escape; one is enough for canonical_text to decode it with none left over.
_NESTED_ESCAPE = re.compile(r"\\+(?=[ux][0-9A-Fa-f])")


def _fold(text: str) -> str:
    # Decompose first, so a mark is dropped before it can compose with its letter.
    bare = "".join(
        ch
        for ch in unicodedata.normalize("NFD", text)
        if ch not in _FILLERS and unicodedata.category(ch) not in _DROPPED_CATEGORIES
    )
    return unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", bare).casefold())


def _runs(text: str) -> list[str]:
    return _RUN.findall(_fold(text))


def _exact_forms(text: str) -> tuple[tuple[str, str], tuple[str, str]]:
    """How a value with no letter or digit run, and a query, are compared
    whole: *text* folded as runs are, and lightly folded (NFKD and case
    folding, which keeps marks and fillers decomposed, so a mark is never
    composed into the letter before it), each as (whitespace collapsed,
    whitespace removed)."""
    light = unicodedata.normalize("NFKD", unicodedata.normalize("NFKD", text).casefold())
    return tuple((" ".join(base.split()), "".join(base.split())) for base in (_fold(text), light))


_JSON_SURROGATE_PAIR = re.compile(r"\\u(d[89ab][0-9a-f]{2})\\u(d[c-f][0-9a-f]{2})", re.IGNORECASE)
_JSON_ESCAPE = re.compile(r"\\(?:u([0-9a-fA-F]{4})|([\"\\/]))")


def _exact_views(text: str) -> set[str]:
    """The query views, plus JSON string escapes (surrogate pairs, \\" and
    \\\\) and percent-encoded UTF-8 decoded, in either order. For exact
    needles only, so the run matcher is unchanged."""

    def json_decoded(value: str) -> str:
        value = _JSON_SURROGATE_PAIR.sub(
            lambda m: chr(0x10000 + ((int(m[1], 16) - 0xD800) << 10) + int(m[2], 16) - 0xDC00), value,
        )
        return _JSON_ESCAPE.sub(lambda m: m[2] or chr(int(m[1], 16)), value)

    decoded = {json_decoded(text), unquote(text), unquote(json_decoded(text)), json_decoded(unquote(text))}
    return _query_views(text) | decoded


def _distinctive(text: str) -> bool:
    if text.isdigit():
        return len(text) >= _MIN_DIGITS
    return len(text) >= _MIN_MIXED and any(ch.isdigit() for ch in text)


_DOT_BETWEEN_RUNS = re.compile(r"(?<=[^\W_])\.(?=[^\W_])")


def _joined_keys(value: str) -> set[str]:
    """Distinctive strings a value spells across separators:

    - the runs of one whitespace-free chunk joined (555-867-5309, AB12-CD34);
    - consecutive runs that each hold a digit, joined (a card number, PIN or
      key written in groups: 1234 5678, Zq7m Wk3p). A run with no digit, such
      as a label word, ends the group and never joins it, however it is
      attached (pin:4821 3907 gives 48213907).
    """
    # Not matched, by design (PR #5527, measured 2026-12-13):
    # - digits split by a word ("PIN 1234 and 5678" queried as "12345678"):
    #   joining all of a value's digit runs withheld 12 more of 7,923 real
    #   recall queries, from unrelated numbers in the same value;
    # - a key queried without an adjacent run that holds a digit ("v2 4821
    #   3907", "2fa 4821 3907", "4821 3907 exp1", "4821 3907 12/27", "key1 Zq7m
    #   Wk3p"): that run joins the group, and every sub-join is not a needle.
    # - a key whose groups span a "." between runs ("ab1 c2.d3 e4" queried as
    #   "ab1c2d3e4"): a group ends at such a dot, since grouping across dotted  # pragma: allowlist secret
    #   numbers (addresses, versions) withheld 15 more of 7,931 real recall
    #   queries; such a key is caught only as a whole chunk or written whole.
    keys = {"".join(runs) for runs in map(_runs, value.split()) if len(runs) > 1}
    group: list[str] = []
    for piece in _DOT_BETWEEN_RUNS.split(value):
        for run in [*_runs(piece), ""]:
            if any(ch.isdigit() for ch in run):
                group.append(run)
                continue
            if len(group) > 1:
                keys.add("".join(group))
            group = []
    return {key for key in keys if _distinctive(key)}


@dataclass(frozen=True)
class _Needles:
    tokens: frozenset[str]
    windows: frozenset[str]
    # Every value's runs, matched as consecutive whole runs.
    sequences: tuple[str, ...]
    # Values with no letter or digit run, matched whole: (base, collapsed,
    # spaceless) from _exact_forms, base 0 for the fold and 1 for the light
    # fold, used only when the fold is empty.
    exact: frozenset[tuple[int, str, str]] = frozenset()


def _needles(values: set[str]) -> _Needles:
    tokens: set[str] = set()
    windows: set[str] = set()
    sequences: set[str] = set()
    exact: set[tuple[int, str, str]] = set()
    # Compare each value as stored and in canonical form, since canonical_text
    # decodes escapes the value may itself spell.
    for form in {form for value in values for form in (value, canonical_text(value))}:
        runs = _runs(form)
        distinctive = {run for run in runs if _distinctive(run)} | _joined_keys(form)
        for key in distinctive:
            if len(key) < _WINDOW:
                tokens.add(key)
            else:
                windows.update(key[i : i + _WINDOW] for i in range(len(key) - _WINDOW + 1))
        if runs:
            sequences.add(f" {' '.join(runs)} ")
        elif form.strip():
            # The matcher is total: a value of only symbols, marks or fillers
            # is matched whole rather than not at all.
            folded, light = _exact_forms(form)
            if folded[1]:
                exact.add((0, *folded))
            elif light[1]:
                exact.add((1, *light))
            else:
                raise QueryEmbeddingWithheld("credential_snapshot_unavailable")
    return _Needles(frozenset(tokens), frozenset(windows), tuple(sequences), frozenset(exact))


def _query_views(text: str) -> set[str]:
    """*text* as written and as canonical_text decodes it (JSON and Python
    \\u and \\x escapes, HTML references, percent-encoded ASCII), each also
    with backslash escapes read as separators."""
    decoded = canonical_text(_NESTED_ESCAPE.sub(r"\\", text))
    return {text, decoded, _ESCAPE.sub(" ", text), _ESCAPE.sub(" ", decoded)}


def _contains_value(text: str, needles: _Needles) -> bool:
    for view in _query_views(text):
        runs = _runs(view)
        letters = "".join(runs)
        if any(token in letters for token in needles.tokens):
            return True
        if needles.windows and any(
            letters[i : i + _WINDOW] in needles.windows for i in range(len(letters) - _WINDOW + 1)
        ):
            return True
        if needles.sequences:
            spaced = f" {' '.join(runs)} "
            if any(sequence in spaced for sequence in needles.sequences):
                return True
    if needles.exact:
        for view in _exact_views(text):
            forms = _exact_forms(view)
            if any(
                collapsed in forms[base][0] or spaceless in forms[base][1]
                for base, collapsed, spaceless in needles.exact
            ):
                return True
    return False


def _prepare_query(query: str, rows) -> str:
    if len(query) > _MAX_QUERY_CHARS:
        raise QueryEmbeddingWithheld("query_too_long")
    needles = _needles(_stored_values(rows))
    if _contains_value(query, needles):
        raise QueryEmbeddingWithheld("stored_credential")
    cleaned, failed = scrub.scrub_text(query)
    if failed or cleaned is None:
        raise QueryEmbeddingWithheld("query_scrub_unavailable")
    # Scrubbing structured text may turn a representation into a literal.
    if _contains_value(cleaned, needles) or any(
        scan_outbound_normalised(view) - LOCATION_FINDINGS for view in {cleaned, canonical_text(cleaned)}
    ):
        raise QueryEmbeddingWithheld("protected_query")
    return cleaned


async def _prepare_outbound(query: str, db, deadline: float) -> str:
    rows = await _read_rows(db)
    if asyncio.get_running_loop().time() >= deadline:
        raise TimeoutError
    return await _prepare_in_thread(_prepare_query, query, rows)


async def prepare_recall_query(query: str, db) -> RecallQuery:
    """Decide, within the preparation budget, what of *query* may leave the box.

    Fails closed: a busy, slow or failed check withholds the query.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _PREPARE_TIMEOUT_S
    slots = _PREPARATION_SLOTS
    if not slots.acquire(blocking=False):
        return _decision(query, None, "privacy_check_busy")

    def release(done: asyncio.Task) -> None:
        slots.release()
        if not done.cancelled():
            done.exception()  # the caller may already have fallen back

    # The preparation owns its read and cleanup. Only the request can send,
    # and its deadline applies even when SQLite has yet to finish.
    task = asyncio.create_task(_prepare_outbound(query, db, deadline))
    task.add_done_callback(release)
    try:
        async with asyncio.timeout_at(deadline):
            outbound = await asyncio.shield(task)
        if loop.time() >= deadline:
            raise TimeoutError
    except QueryEmbeddingWithheld as exc:
        return _decision(query, None, str(exc))
    except TimeoutError:
        return _decision(query, None, "privacy_check_timed_out")
    except Exception:
        return _decision(query, None, "privacy_check_unavailable")
    return _decision(query, outbound)


def _checked(recall: RecallQuery) -> RecallQuery:
    if not isinstance(recall, RecallQuery):
        msg = "a recall decision must come from prepare_recall_query"
        raise TypeError(msg)
    return recall


async def resolve_recall_query(query: str, db, prepared: RecallQuery | None) -> RecallQuery:
    """The request's decision: *prepared* when a caller already made it."""
    if prepared is None:
        return await prepare_recall_query(query, db)
    if _checked(prepared).text != query:
        msg = "a recall decision applies only to the query it was made for"
        raise ValueError(msg)
    return prepared


async def embed_prepared(
    provider: EmbeddingProvider,
    recall: RecallQuery,
    *,
    deadline: float | None = None,
    sink: dict | None = None,
) -> list[float]:
    """Run the existing cache and provider chain only with authorized input.

    ``deadline`` and ``sink`` go to ``EmbeddingProvider.embed`` only when set,
    so a caller with neither calls the provider exactly as before.
    """
    if _checked(recall).outbound is None:
        raise QueryEmbeddingWithheld(recall.reason or "withheld")
    extra: dict = {}
    if deadline is not None:
        extra["deadline"] = deadline
    if sink is not None:
        extra["sink"] = sink
    return await provider.embed(recall.outbound, **extra)
