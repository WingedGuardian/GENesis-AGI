"""Prepare recall queries before the embedding provider can read them."""

from __future__ import annotations

import ast
import asyncio
import json
import re
import sqlite3
from contextlib import closing, suppress
from pathlib import Path
from threading import BoundedSemaphore
from typing import TYPE_CHECKING

import aiosqlite

from genesis.db.admission import assert_admitted
from genesis.db.connection import SerializedConnection
from genesis.db.credential_keys import CREDENTIAL_WHERE
from genesis.db.crud.knowledge import CREDENTIAL_DOMAIN, SECRET_PLACEHOLDER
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
_CREDENTIAL_ROWS = (
    "SELECT k.body, k.secret_ref, s.value FROM knowledge_units k "  # noqa: S608 - static predicate
    "LEFT JOIN reference_secrets s ON s.id = k.secret_ref "
    f"WHERE {CREDENTIAL_WHERE}"
)


class QueryEmbeddingWithheld(EmbeddingUnavailableError):
    """No authorized input is available to the query embedding provider."""


async def _prepare_in_thread(fn, *args):
    work = PhysicalWork(fn, args, {})
    # A submission can fail after enqueuing work. Wait for the physical
    # wrapper's terminal state before admitting another preparation.
    with suppress(Exception):
        work.submit()
    return await work.result()


def _read_named_rows(path: Path, parameters: tuple[str]):
    # The worker owns opening, reading and closing. The request can degrade
    # within its deadline even if SQLite has yet to return from a busy read.
    assert_admitted(path)
    with closing(sqlite3.connect(ro_uri(path), uri=True, timeout=_PREPARE_TIMEOUT_S)) as reader:
        assert_admitted(path)
        return reader.execute(_CREDENTIAL_ROWS, parameters).fetchall()


async def _read_rows(db):
    parameters = (CREDENTIAL_DOMAIN,)
    path = None
    if isinstance(db, SerializedConnection):
        path = db._db_path
        if path is None:
            return await db.execute_committed_fetchall(_CREDENTIAL_ROWS, parameters)
    elif isinstance(db, RequestDatabase):
        path = db.path
    elif isinstance(db, aiosqlite.Connection):
        databases = await db.execute_fetchall("PRAGMA database_list")
        path = next((Path(filename) for _, name, filename in databases if name == "main" and filename), None)
    if path is not None:
        return await _prepare_in_thread(_read_named_rows, path, parameters)

    # Isolated in-memory callers have no second database connection.
    if getattr(db, "in_transaction", False) is True:
        raise QueryEmbeddingWithheld("credential_snapshot_unavailable")
    rows = await db.execute_fetchall(_CREDENTIAL_ROWS, parameters)
    if getattr(db, "in_transaction", False) is True:
        raise QueryEmbeddingWithheld("credential_snapshot_unavailable")
    return rows


def _stored_values(rows) -> set[str]:
    values = set()
    for body, secret_ref, held in rows:
        if not body or _VALUE_MARKER not in body:
            raise QueryEmbeddingWithheld("credential_snapshot_unavailable")
        inline = parse_reference_body(body)["value"]
        if inline == SECRET_PLACEHOLDER:
            if not secret_ref or held is None:
                raise QueryEmbeddingWithheld("credential_snapshot_unavailable")
            value = held
        else:
            if secret_ref is not None:
                raise QueryEmbeddingWithheld("credential_snapshot_unavailable")
            value = inline
        if normalized := " ".join(value.split()):
            values.add(normalized)
    return values


# A query above this length is withheld rather than checked or truncated. At
# 4096 characters and 200 held values, the slowest synthetic shape measured
# 78 to 110 ms for the whole preparation on a loaded host; 8192 characters
# measured 138 to 217 ms.
_MAX_QUERY_CHARS = 4096
# Decoded string literals the check may compare, in characters per query.
_MAX_VIEW_CHARS = 8 * _MAX_QUERY_CHARS
_NESTED_LITERALS = 3
# A start is any quote not escaped by an odd run of backslashes, so each
# decoder reads each stretch of the query once.
_UNESCAPED_QUOTE = {quote: re.compile(rf"(?<!\\)(?:\\\\)*({quote})") for quote in "\"'"}
# The shortest Python literal body from a start: up to the next unescaped
# quote of its kind or a line break.
_PYTHON_BODY = {quote: re.compile(rf"(?:[^{quote}\\\r\n]|\\.)*", re.DOTALL) for quote in "\"'"}
# Python's compiler warns about an unknown escape or an octal one above \377
# rather than rejecting it. A body holding one is left to JSON, whose decoder
# covers its spelling of the same text.
_PYTHON_ESCAPE = re.compile(r"\\([4-7][0-7]{2}|.)", re.DOTALL)
_PYTHON_ESCAPE_KINDS = frozenset("\n\\'\"abfnrtv01234567xNuU")


def _python_warns(body: str) -> bool:
    return any(
        len(kind) == 3 or kind not in _PYTHON_ESCAPE_KINDS
        for kind in (m.group(1) for m in _PYTHON_ESCAPE.finditer(body))
    )


def _string_literals(text: str):
    """Decode the JSON and Python string literals in *text* with their own
    parsers. A literal with no closing quote runs to the end of the line
    (Python) or of the text (JSON), as truncated or fragmentary input does."""
    closed = text + '"'
    for start in [0, *(m.end() for m in _UNESCAPED_QUOTE['"'].finditer(text))]:
        with suppress(ValueError):
            literal, end = json.decoder.scanstring(closed, start, False)
            if literal != closed[start : end - 1]:
                yield literal
    for quote in "\"'":
        for start in [0, *(m.end() for m in _UNESCAPED_QUOTE[quote].finditer(text))]:
            body = _PYTHON_BODY[quote].match(text, start).group()
            if "\\" in body and not _python_warns(body):
                with suppress(SyntaxError, ValueError):
                    yield ast.literal_eval(quote + body + quote)


def _views(text: str) -> set[str]:
    """*text*, its canonical form, and every string literal it spells, decoded
    exactly and then canonicalised, up to three nested layers."""
    views: set[str] = set()
    budget = _MAX_VIEW_CHARS
    layer = [text]
    for depth in range(_NESTED_LITERALS + 1):
        found = []
        for view in layer:
            for spelling in (view, canonical_text(view)):
                if spelling in views:
                    continue
                budget -= len(spelling)
                if budget < 0:
                    raise QueryEmbeddingWithheld("query_too_complex")
                views.add(spelling)
                if depth < _NESTED_LITERALS:
                    found.extend(literal for literal in _string_literals(spelling) if literal not in views)
        layer = found
    return views


def _needles(values: set[str]):
    # Compare each held value as stored and in canonical form, since a
    # canonical view also rewrites the value's own characters.
    forms = {" ".join(form.split()) for value in values for form in (value, canonical_text(value))}
    long_forms = [form for form in forms if len(form) >= 6]
    short = [re.escape(form) for form in forms if 0 < len(form) < 6]
    short_pattern = re.compile(rf"(?<!\w)(?:{'|'.join(short)})(?!\w)") if short else None
    return long_forms, short_pattern


def _contains_value(text: str, needles) -> bool:
    long_forms, short_pattern = needles
    for view in _views(text):
        normalized = " ".join(view.split())
        if any(form in normalized for form in long_forms):
            return True
        if short_pattern is not None and short_pattern.search(normalized):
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


async def _prepare_recall_query(query: str, db, deadline: float) -> str:
    rows = await _read_rows(db)
    if asyncio.get_running_loop().time() >= deadline:
        raise TimeoutError
    return await _prepare_in_thread(_prepare_query, query, rows)


async def embed_recall_query(
    provider: EmbeddingProvider,
    query: str,
    *,
    db,
) -> list[float]:
    """Run the existing cache and provider chain only with prepared input."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _PREPARE_TIMEOUT_S
    slots = _PREPARATION_SLOTS
    if not slots.acquire(blocking=False):
        raise QueryEmbeddingWithheld("privacy_check_busy")

    def release(done: asyncio.Task) -> None:
        slots.release()
        if not done.cancelled():
            done.exception()  # the caller may already have fallen back

    # The preparation owns its read and cleanup. Only the request can send,
    # and its deadline applies even when SQLite has yet to finish.
    task = asyncio.create_task(_prepare_recall_query(query, db, deadline))
    task.add_done_callback(release)
    try:
        async with asyncio.timeout_at(deadline):
            prepared = await asyncio.shield(task)
        if loop.time() >= deadline:
            raise TimeoutError
    except QueryEmbeddingWithheld:
        raise
    except TimeoutError:
        raise QueryEmbeddingWithheld("privacy_check_timed_out") from None
    except Exception:
        raise QueryEmbeddingWithheld("privacy_check_unavailable") from None
    return await provider.embed(prepared)
