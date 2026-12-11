"""Capture learned rules from the owner's corrections (``correction_classify``).

One router call judges a batch of owner turns, each shown with the Genesis turn
before it. The model decides whether a turn corrects Genesis, the rule's scope
and wording; code then checks every result before anything is written:

- the quote must be the owner's own words, verbatim, in THAT owner turn, and
  must not appear in a Genesis or context message before it (in the delta or
  the 200 messages before; compaction summaries excluded), since Genesis's
  output never becomes a rule;
- every text sent to the model (owner turns, their context, existing rules) is
  redacted first, so a quote may match the owner text as written or as redacted;
  a rule the credential redactor would change is dropped, and the stored words
  are redacted;
- a rule that would relax an approval, review, safety or confirmation step, or
  that rests on forwarded third-party text (a blockquote or fenced block counts),
  or whose quote is under 3 words or shares no content word with the rule, is
  never learned: it goes to memory;
- a ``global`` or ``dev`` restatement of an active learned rule (named by the
  model, or a rule of the same scope with the same text, earlier in the batch)
  adds evidence to it;
- only ``global`` and ``dev`` rules at or above :data:`CONFIDENCE_FLOOR` that the
  owner's steering does not already state are added, up to ``max_new_per_day``
  new rules in any 24 hours. Project rulings, low-confidence rules, those over
  the cap and restatements of an owner file (a note for the nightly pass) go to
  Genesis memory (tag ``owner_correction`` plus the reason).

Writes go through an owned connection (``get_raw_db``), closed during the model
call, one transaction per result. A batch that wrote to the store (a rule or
a restatement) re-renders the learned files (``identity.learned.render_all``).
:func:`capture` never raises: it logs and returns its counts.
"""

from __future__ import annotations

import asyncio
import functools
import html
import json
import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from genesis.db.crud import learned_rules as lr
from genesis.learning import learned_rules_config as lever
from genesis.security.card_shapes import REDACTED as _CARD_REDACTED
from genesis.security.credential_shapes import KEY_PREFIX_SHAPES

logger = logging.getLogger(__name__)

CALL_SITE = "correction_classify"
# Below this the model is unsure the turn is a lasting rule; a wrong learned rule
# costs more than a missed one, which the owner's next correction recaptures.
CONFIDENCE_FLOOR = 0.7
MAX_TURNS = 40  # owner turns per call; the newest are kept, the rest dropped
MAX_AGE = timedelta(days=7)
_CLOSEST_RULES = 15  # existing rules of each scope shown to the model
_OWNER_CHARS = 2000  # prompt clipping only; quotes are checked against the full text
_CONTEXT_CHARS = 1200
_SCOPES = frozenset({"global", "dev", "project", "none"})
_MIN_QUOTE_WORDS = 3
# Outcomes stored to Genesis memory instead of becoming a rule.
_TO_MEMORY = frozenset(
    {
        "project",
        "low_confidence",
        "capped",
        "relaxes_gate",
        "quoted_material",
        "owner_file",
        "owner_steering",  # an exact restatement of a steering rule, as owner_file
        "unanchored",
    }
)
_LOOKBACK = 200  # messages before the delta also checked as Genesis text
_LOOKBACK_BLOCK = 1 << 20  # bytes read backwards per step
_LOOKBACK_MAX_BYTES = 64 << 20  # a resource bound on one lookback read
_IDENTITY_DIR: Path | None = None  # None: the identity loader's own directory


@dataclass(frozen=True)
class OwnerTurn:
    session_id: str
    locator: str  # transcript line number
    text: str
    context: str  # the Genesis turn just before, or ""
    timestamp: str
    # The Genesis and context messages before this turn (in the delta and the 200
    # messages before it), as written, without compaction
    # summaries: a quote found in any of them is not the owner's own.
    genesis_texts: frozenset[str] = frozenset()
    # Genesis chat only: the Genesis session (cc_sessions.id) a memory is attributed
    # to, since session_id there is the chat (Telegram) and the locator no line.
    origin_session: str | None = None


_PROMPT = """\
You read turns the owner typed to Genesis, an AI agent, and decide which ones \
correct how Genesis works. Each turn comes with the Genesis turn just before it. \
That Genesis turn is context only: it is never the source of a rule, and words \
that appear only there are never a quote.

For every turn, return one result:
- "turn": the turn number.
- "is_correction": true only when the owner tells Genesis to do something \
differently from now on, or that something it did was wrong and how.
- "scope": "global" (how Genesis should behave everywhere), "dev" (development \
habits: git, PRs, tests, reviews, code), "project" (a one-off ruling about a \
specific PR, issue, date, file or machine), or "none". When unsure, choose the \
NARROWER scope.
- "rule": one imperative sentence of at most 30 words stating the lasting rule, \
or "".
- "quote": the owner's exact words the rule rests on, at most 250 characters, \
copied character for character from that owner turn.
- "restates": the id of an existing learned rule below that already says this, \
"owner-file" if CLAUDE.md, a skill or the steering file already says it, or null.
- "relaxes_gate": true if the rule would loosen an approval, review, safety or \
confirmation step (for example "stop asking me before pushing").
- "quoted_material": true if the words are forwarded or pasted third-party text \
(a reviewer's comment, an email, an earlier Genesis reply) rather than the \
owner's own instruction.
- "confidence": 0 to 1, how sure you are this is a lasting rule in that scope.

Learned rules never grant approval and never waive a gate: the owner changes a \
gate through its own setting, not through a correction.

Existing learned rules (id, scope, rule):
{rules}

Turns:
{turns}

Reply with JSON only: {{"results": [{{"turn": 0, "is_correction": false, \
"scope": "none", "rule": "", "quote": "", "restates": null, \
"relaxes_gate": false, "quoted_material": false, "confidence": 0.0}}]}}
"""


def _norm(text: str) -> str:
    return " ".join(text.split())


_MARKERS = re.compile(r"^(?:[ \t]*(?:#{1,6}|[-*>]|\d+\.)[ \t]+)+", re.MULTILINE)


def _plain(text: str) -> str:
    """*text* without light markdown (line markers, bold, code ticks), collapsed."""
    text = _MARKERS.sub("", text)
    return _norm(text.replace("**", "").replace("__", "").replace("`", ""))


# Blocks whose lines are someone else's text, not the owner's own words.
_PASTED_BLOCKS = frozenset({"blockquote_open", "fence", "code_block", "html_block"})
_md = None


def _own_lines(text: str) -> str:
    """The owner turn without its quoted, fenced, indented-code and HTML blocks.

    The turn is parsed as CommonMark, the way the owner's client renders it, so
    every fence length and character, a fence inside a list item, and a quote
    that continues on lines without ">" are all found by one parser.
    """
    global _md
    if _md is None:
        from markdown_it import MarkdownIt

        _md = MarkdownIt("commonmark")
    # markdown-it maps blocks by "\n" lines after this same normalisation;
    # splitlines() would also break on U+2028 and others and shift the map.
    text = re.sub(r"\r\n?", "\n", text)
    lines = text.split("\n")
    pasted: set[int] = set()
    for token in _md.parse(text):
        if token.type in _PASTED_BLOCKS and token.map:
            pasted.update(range(*token.map))
    return "\n".join(line for i, line in enumerate(lines) if i not in pasted)


# The whole text, when it cannot be checked: escapes that never settle, a
# control-split secret, or a finding left after redaction.
_UNSETTLED = "[redacted:withheld]"


# Every vendor credential shape, unanchored: the scanner wants a word boundary
# before a key, which a key glued to the word before it (by a deleted invisible
# character, or a decoded look-alike) does not have. Built from the shared table
# so a new shape is covered here too.
_GLUED_KEY = re.compile("|".join(fragment for _, fragment in KEY_PREFIX_SHAPES))
# A digit run glued to a word ("host10.1.2.3", "card4111..."): split for the scan.
_WORD_DIGITS = re.compile(r"(?<=[^\W\d])(?=\d)")


def _canonical(text: str) -> str:
    """*text* as a reader sees it (escapes decoded, invisible characters removed,
    NFKC), so no escaped spelling hides a value from redaction. Text that still
    changes after three passes is replaced whole."""
    from genesis.security.output_scanner import canonical_text

    for _ in range(3):
        once = canonical_text(text)
        if once == text:
            return text
        text = once
    return _UNSETTLED


def _redacted(text: str) -> str:
    """*text* without credentials, payment card numbers, private locations or
    email addresses, in any escaped spelling: what may leave the host for the
    classifier, or be stored."""
    from genesis.security.card_redaction import redact_text
    from genesis.security.output_scanner import (
        LOCATION_FINDINGS,
        decoded_text,
        redact_credentials,
        redact_locations,
        scan_diagnostic_controls,
        scan_leaving,
        scan_outbound_normalised,
    )

    def scrub(t: str) -> str:
        return redact_locations(redact_text(redact_credentials(t)[0]))

    # A secret split by a control character, as written or once decoded, can lose
    # the prefix redaction keys on: withhold the text (as the ruling judge does).
    if (scan_diagnostic_controls(text) | scan_diagnostic_controls(decoded_text(text))) - (
        LOCATION_FINDINGS
    ):
        return _UNSETTLED
    # The raw text first: canonicalising deletes invisible characters, which can
    # glue a secret to the word before it so its pattern no longer matches.
    out = scrub(_canonical(scrub(text)))
    # Anything a scanner still finds after the scrub withholds the text, also
    # in a key or a digit run glued to the word before it.
    split = _WORD_DIGITS.sub(" ", out)
    if (
        scan_outbound_normalised(out)
        or scan_leaving(out)
        or _GLUED_KEY.search(out)
        or scan_outbound_normalised(split)
        or scan_leaving(split)
    ):
        return _UNSETTLED
    return out


_TAG = re.compile(r"<[^<>\n]+>")  # one tag, never across a line or a lone "<"


def _displayed(html_text: str) -> str:
    """What a chat client shows for *html_text*: tags dropped, entities decoded."""
    return html.unescape(_TAG.sub("", html_text))


@functools.lru_cache(maxsize=1024)
def _genesis_views(text: str) -> tuple[str, ...]:
    """A Genesis message as written, as the model is shown it (redacted line by
    line, before the lines are collapsed), and as the owner saw it in Telegram:
    stored Markdown through the channel's own converter, and stored HTML (outreach
    rows) with its tags dropped. For the quote check, which only rejects, so an
    extra view can only make it stricter. Built only when a result is checked,
    once per message: redaction is too slow to run on every message of every
    window."""
    views = {_plain(text), _plain(_redacted(text)), _plain(_displayed(text))}
    try:
        # Imported here: the telegram package loads its whole adapter.
        from genesis.channels.telegram.markup import md_to_telegram_html

        views.add(_plain(_displayed(md_to_telegram_html(text))))
    except Exception:
        logger.debug("Genesis text not rendered for the quote check", exc_info=True)
    return tuple(views)


def _holds(text: str, quote: str) -> bool:
    """*quote* is in *text* as written, or as the model saw it (redacted)."""
    quote = _norm(quote)
    return quote in _norm(text) or quote in _norm(_redacted(text))


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 3}


def _closest(rules: list[dict], batch_words: set[str]) -> list[dict]:
    """The active rules sharing the most words with the batch (all when few)."""
    if len(rules) <= _CLOSEST_RULES:
        return rules
    return sorted(rules, key=lambda r: -len(_words(r["rule"]) & batch_words))[:_CLOSEST_RULES]


def build_prompt(turns: list[OwnerTurn], rules: list[dict]) -> str:
    """The classifier prompt. Every text in it is redacted before it is clipped,
    so no credential reaches the provider, whole or in part."""
    shown = [{"id": r["id"], "scope": r["scope"], "rule": _redacted(r["rule"])} for r in rules]
    items = [
        {
            "turn": i,
            "genesis_before": _redacted(t.context)[-_CONTEXT_CHARS:],
            "owner": _redacted(t.text)[:_OWNER_CHARS],
        }
        for i, t in enumerate(turns)
    ]
    return _PROMPT.format(
        rules=json.dumps(shown, ensure_ascii=False, indent=1) if shown else "(none)",
        turns=json.dumps(items, ensure_ascii=False, indent=1),
    )


def _json_object(text: str) -> Any:
    """The reply as JSON: whole, else inside a fence that encloses the whole
    reply, else from its first "{" to its last "}". A fence inside a string (a
    quoted code block) is never taken for the reply's own."""
    text = (text or "").strip()
    try:
        return json.loads(text)
    except ValueError:
        pass
    fenced = re.fullmatch(r"```[\w-]*\s*(.*?)\s*```", text, re.DOTALL)
    if fenced:
        text = fenced.group(1)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        return json.loads(text[start : end + 1])
    except ValueError:
        return None


def _valid(item: Any, n: int) -> dict | None:
    """One result with every field the right type, or None."""
    if not isinstance(item, dict):
        return None
    turn = item.get("turn")
    if not isinstance(turn, int) or isinstance(turn, bool) or not 0 <= turn < n:
        return None
    if not isinstance(item.get("is_correction"), bool):
        return None
    if not item["is_correction"]:
        return item
    confidence = item.get("confidence")
    if (
        not isinstance(item.get("scope"), str)
        or item["scope"] not in _SCOPES
        or not isinstance(item.get("rule"), str)
        # the store's own limit, so a rule never reaches it only to raise
        or not 1 <= len(_norm(item["rule"]).split()) <= lr.MAX_RULE_WORDS
        or lr.looks_like_structure(item["rule"])
        or not isinstance(item.get("quote"), str)
        or not item["quote"].strip()
        or len(item["quote"]) > lr.MAX_WORDS_CHARS
        or not (item.get("restates") is None or isinstance(item["restates"], str))
        or not isinstance(item.get("relaxes_gate"), bool)
        or not isinstance(item.get("quoted_material"), bool)
        or not isinstance(confidence, int | float)
        or isinstance(confidence, bool)
        or not 0 <= confidence <= 1
    ):
        return None
    return item


def parse_results(content: str, n: int) -> list[dict] | None:
    """The valid results by turn, or None when the reply is not the contract."""
    parsed = _json_object(content)
    if not isinstance(parsed, dict) or not isinstance(parsed.get("results"), list):
        return None
    seen: set[int] = set()
    results = []
    for item in parsed["results"]:
        valid = _valid(item, n)
        if valid is None or valid["turn"] in seen:
            logger.info("correction_classify: a malformed or repeated result dropped")
            continue
        seen.add(valid["turn"])
        results.append(valid)
    return results


# Every placeholder _redacted writes.
_PLACEHOLDER = re.compile(r"\[(?:redacted:[^\]]*|location:[^\]]*)\]|" + re.escape(_CARD_REDACTED))


def _prefixes(text: str) -> set[str]:
    # A redaction placeholder's own words ("token") never anchor a rule.
    return {w[:4] for w in _words(_PLACEHOLDER.sub(" ", text))}


def _anchored(quote: str, rule: str) -> bool:
    """The quote is long enough to carry a rule and shares a content word with it
    (by 4-character prefix, so "push" matches "pushing"). A quote with letters
    outside Latin script (CJK, for example) is not checked: words and prefixes do
    not compare across scripts. A quote counts as non-Latin when more than half
    of its letters are."""
    letters = [c for c in quote if c.isalpha()]
    if 2 * sum(ord(c) > 0x24F for c in letters) > len(letters):
        return True
    return len(quote.split()) >= _MIN_QUOTE_WORDS and bool(_prefixes(quote) & _prefixes(rule))


def _check(item: dict, turn: OwnerTurn) -> tuple[str | None, str]:
    """(drop reason or None, the redacted words) for one correction result."""
    quote = _norm(item["quote"])
    # The model saw the redacted turn, so a quote of that is the owner's too.
    if not _holds(turn.text, quote):
        return "quote_not_verbatim", ""
    plain = _plain(quote)
    # Genesis texts hold both views, so a quote of the redacted form is found.
    if any(plain in v for g in turn.genesis_texts for v in _genesis_views(g)):
        return "quote_in_genesis_turn", ""
    rule = item["rule"]
    if _PLACEHOLDER.search(rule) or _PLACEHOLDER.search(_redacted(rule)):
        return "credential", ""
    words = _redacted(quote)
    return (None, words) if len(words) <= lr.MAX_WORDS_CHARS else ("malformed", "")


def _steering_keys() -> set[str]:
    """Keys of the rules in the owner's resolved steering; empty when unreadable."""
    from genesis.identity.loader import _DEFAULT_DIR, _in_force_keys
    from genesis.identity.paths import read_identity

    try:
        return _in_force_keys(read_identity("STEERING.md", _IDENTITY_DIR or _DEFAULT_DIR) or "")
    except Exception:
        logger.warning("Owner steering unreadable; its dedup is skipped", exc_info=True)
        return set()


async def _apply(
    conn, item: dict, turn: OwnerTurn, words: str, source: str, cap: int, steering: set[str]
) -> str:
    """Write one checked result to the store; return its outcome."""
    from genesis.identity.loader import _rule_key

    where = {"source": source, "session_id": turn.session_id, "locator": turn.locator}
    # A quote from a blockquote or fenced block is pasted text, whatever the model
    # said. Pasted text wins over a gate relaxation: it is not the owner's own.
    # Read the blocks as the model saw the turn: an escaped ">" is a quote too.
    own = _own_lines(_canonical(turn.text))
    if item["quoted_material"] or not _holds(own, item["quote"]):
        return "quoted_material"
    if item["relaxes_gate"]:
        return "relaxes_gate"
    # A rule the owner's words do not carry (a bare "yes", a word the rule never
    # uses) may come from Genesis's question: memory, never the rule store.
    if not _anchored(_norm(item["quote"]), item["rule"]):
        return "unanchored"
    # Every class that never touches the store is routed before a restatement,
    # so only a global or dev result adds evidence to an active rule.
    restates = item["restates"]
    if item["scope"] == "none":
        return "not_correction"
    if item["scope"] == "project":
        return "project"
    if restates == "owner-file":
        return "owner_file"
    if item["confidence"] < CONFIDENCE_FLOOR:
        return "low_confidence"
    if restates:
        async with lr.transaction(conn):
            row = await lr.get(conn, restates)
            if row is not None and row["status"] == "active":
                added = await lr.apply_evidence(
                    conn, restates, words=words, kind="restatement", **where
                )
                return "restated" if added else "duplicate_evidence"
    key = _rule_key(item["rule"])
    if key in steering:
        return "owner_steering"
    since = (datetime.now(UTC) - timedelta(hours=24)).isoformat()
    async with lr.transaction(conn):
        # An active rule of the scope already says it (an earlier turn of this
        # batch, say): this turn restates it rather than adding nothing.
        same = next(
            (r for r in await lr.list_active(conn, item["scope"]) if _rule_key(r["rule"]) == key),
            None,
        )
        if same is not None:
            added = await lr.apply_evidence(
                conn, same["id"], words=words, kind="restatement", **where
            )
            return "restated" if added else "duplicate_evidence"
        if await lr.count_created_since(conn, since) >= cap:
            return "capped"
        added = await lr.apply_add_rule(
            conn, scope=item["scope"], rule=item["rule"], words=words, **where
        )
    return "added" if added else "duplicate"


async def _remember(memory, item: dict, turn: OwnerTurn, words: str, source: str, reason: str):
    """Store a correction that is not a rule to Genesis memory.

    Pasted third-party text is stored as external and untrusted, and a would-be
    gate relaxation as not adopted; neither carries the drafted rule.
    """
    extra = {}
    chat = source == "genesis_chat"
    if reason == "quoted_material":
        content = f'Owner pasted (not adopted as a rule): "{words}"'
        extra["origin_class"] = "external_untrusted"
    elif reason == "relaxes_gate":
        content = f'Not adopted: would relax a safeguard. Owner words: "{words}"'
    else:
        content = (
            f"Owner correction ({reason.replace('_', ' ')}). Drafted rule: {item['rule']} "
            f'Owner words: "{words}"'
        )
    await memory.store(
        content,
        "owner_correction",
        memory_type="episodic",
        tags=["owner_correction", reason],
        confidence=float(item["confidence"]),
        source_session_id=turn.origin_session if chat else turn.session_id,
        source_line_range=None if chat else (int(turn.locator), int(turn.locator)),
        source_pipeline=source,
        force_fts5_only=True,
        **extra,
    )


async def capture(
    db_path: str | Path,
    router,
    memory,
    turns: list[OwnerTurn],
    *,
    source: str = "claude_code",
) -> dict[str, int]:
    """Classify *turns* and store what passes the checks; never raises.

    *memory* is the in-process ``MemoryStore`` the corrections that are not
    rules go to.
    """
    counts: Counter[str] = Counter()
    try:
        await _capture(db_path, router, memory, turns, source, counts)
    except Exception:
        counts["error"] += 1
        logger.error("Correction capture failed", exc_info=True)
    if counts:
        logger.info("Correction capture (%s): %s", source, dict(counts))
    return dict(counts)


async def _capture(db_path, router, memory, turns, source, counts: Counter[str]) -> None:
    from genesis.db.connection import get_raw_db

    if not turns or lever.mode() == "off":
        return
    # The connection is closed while the model runs, so it holds nothing for minutes.
    async with get_raw_db(db_path) as conn:
        batch_words = _words(" ".join(t.text for t in turns))
        rules = [
            r
            for scope in sorted(lr.SCOPES)
            for r in _closest(await lr.list_active(conn, scope), batch_words)
        ]
    result = await router.route_call(
        CALL_SITE,
        [{"role": "user", "content": build_prompt(turns, rules)}],
        # No dead letter: a replay re-sends the prompt but nothing applies its
        # reply (the turns and checks live here), so it would be paid for nothing.
        suppress_dead_letter=True,
    )
    if not result.success or not result.content:
        counts["call_failed"] += 1
        return
    results = parse_results(result.content, len(turns))
    if results is None:
        counts["malformed"] += 1
        logger.warning("correction_classify reply is not the JSON contract; nothing stored")
        return
    cfg = lever.load_config()
    if lever.mode(cfg) == "off":  # flipped during the call
        return
    cap = lever.max_new_per_day(cfg)
    steering = _steering_keys()
    async with get_raw_db(db_path) as conn:
        for item in results:
            turn = turns[item["turn"]]
            if not item["is_correction"]:
                counts["not_correction"] += 1
                continue
            reason, words = _check(item, turn)
            if reason is None:
                try:
                    reason = await _apply(conn, item, turn, words, source, cap, steering)
                except Exception:
                    logger.warning(
                        "Correction %s:%s not stored", turn.session_id, turn.locator, exc_info=True
                    )
                    reason = "failed"
                if reason in _TO_MEMORY:
                    try:
                        await _remember(memory, item, turn, words, source, reason)
                    except Exception:
                        counts["memory_failed"] += 1
                        logger.warning("Correction memory not stored", exc_info=True)
            counts[reason] += 1
            if reason != "added":
                logger.info("Correction %s:%s: %s", turn.session_id, turn.locator, reason)
        if counts["added"] or counts["restated"]:  # anything this batch wrote
            from genesis.identity.learned import render_all

            await render_all(conn)


def messages_before(
    path: Path, end_byte: int, limit: int = _LOOKBACK, *, block: int = _LOOKBACK_BLOCK
) -> list:
    """Up to *limit* transcript messages ending at byte *end_byte* (the delta's
    start), read backwards one block at a time; line numbers are not kept.

    Between blocks only the leading partial line is carried; each line is parsed
    once, newest first, and reading stops at *limit* messages or after
    :data:`_LOOKBACK_MAX_BYTES` (then what was found is returned).
    """
    from genesis.util.jsonl import _parse_transcript_line

    carry, pos, newest_first = b"", end_byte, []
    with open(path, "rb") as f:
        while pos > 0 and len(newest_first) < limit:
            if end_byte - pos >= _LOOKBACK_MAX_BYTES:
                logger.info(
                    "Correction lookback stopped after %d bytes with %d messages",
                    end_byte - pos,
                    len(newest_first),
                )
                break
            step = min(block, pos)
            pos -= step
            f.seek(pos)
            lines = (f.read(step) + carry).split(b"\n")
            carry = lines.pop(0) if pos > 0 else b""  # may continue in the block before
            for raw in reversed(lines):
                if not raw.strip():
                    continue
                message = _parse_transcript_line(raw.decode("utf-8", "replace"), 0)
                if message is not None:
                    newest_first.append(message)
                    if len(newest_first) == limit:
                        break
    return newest_first[::-1]


def owner_turns(
    messages: list, session_id: str, *, before_line: int, earlier: list = ()
) -> list[OwnerTurn]:
    """Owner-typed turns from *messages* below *before_line* and under 7 days old,
    each with the nearest Genesis (assistant) turn before it in *messages*, and
    for the quote check every Genesis and context message that came BEFORE it
    (*earlier*, then *messages* in order). Compaction summaries are left out:
    they recap the owner's words without being Genesis's own."""
    oldest = datetime.now(UTC) - MAX_AGE

    def genesis_text(m) -> bool:
        return m.role in ("assistant", "context") and not m.compact_summary

    seen = {m.text for m in earlier if genesis_text(m)}
    # The first owner turn of a delta answers the last Genesis turn before it.
    context = next(
        (m.text for m in reversed(earlier) if m.role == "assistant" and not m.compact_summary),
        "",
    )
    out = []
    for m in messages:
        if genesis_text(m):
            seen.add(m.text)
        if m.role == "assistant":
            context = m.text
        if not m.owner_typed or m.line_number >= before_line or not m.timestamp:
            continue
        try:
            at = datetime.fromisoformat(m.timestamp.replace("Z", "+00:00"))
        except ValueError:
            continue
        if at.tzinfo is not None and at >= oldest:
            out.append(
                OwnerTurn(
                    session_id, str(m.line_number), m.text, context, m.timestamp, frozenset(seen)
                )
            )
    return out


_TASKS: set[asyncio.Task] = set()  # held so a running capture is not collected


async def spawn_capture(db, router, memory, turns: list[OwnerTurn]) -> None:
    """Start one background :func:`capture` for a cycle's turns; never raises.

    Keeps the newest :data:`MAX_TURNS` (older ones are dropped, not queued) and
    writes to the database file *db* (the cycle's shared connection) is open on.
    """
    from genesis.util.tasks import tracked_task

    try:
        turns = sorted(turns, key=lambda t: t.timestamp)
        if len(turns) > MAX_TURNS:
            logger.info(
                "Correction capture: %d older owner turns dropped (cap %d)",
                len(turns) - MAX_TURNS,
                MAX_TURNS,
            )
            turns = turns[-MAX_TURNS:]
        path = await _db_file(db)
        if path:
            _hold(tracked_task(capture(path, router, memory, turns), name="correction-capture"))
    except Exception:
        logger.error("Correction capture not started", exc_info=True)


def _hold(task: asyncio.Task) -> None:
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)


async def _db_file(db) -> str:
    """The file the connection *db* has open, or "" (logged) for an in-memory one."""
    rows = await (await db.execute("PRAGMA database_list")).fetchall()
    path = next((row[2] for row in rows if row[1] == "main"), "")
    if not path:
        logger.info("Correction capture skipped: the database has no file")
    return path


@dataclass(frozen=True)
class ChatTurn:
    """One owner message on Genesis chat, as the conversation loop received it."""

    session_id: str  # the Genesis session (cc_sessions.id)
    chat_id: int | None  # the Telegram chat; None on the terminal, which stores none
    thread_id: int | None
    message_id: int  # the Telegram message, or a per-turn clock reading on the terminal
    text: str  # the owner's own words: never a quote-reply composite
    # Terminal only: the session's earlier Genesis replies, oldest first, as the loop
    # kept them (Telegram reads its own from telegram_messages).
    earlier: tuple[str, ...] = ()
    # Telegram only: the text of the Genesis message the owner replied to, from the
    # update (stored rows miss voice and caption replies and later answer chunks).
    replied: str | None = None
    # When the turn began (built at its start): the quote check reads the Genesis
    # messages stored before it, which under the chat lock are those shown before.
    started: str = field(
        default_factory=lambda: datetime.now(UTC).isoformat(timespec="microseconds")
    )


# Interim progress rows (channels/telegram/_progress.py): Genesis text, never a reply.
_PROGRESS_SENDER = "genesis-progress"


async def chat_owner_turn(db, turn: ChatTurn) -> OwnerTurn | None:
    """*turn* as an :class:`OwnerTurn`.

    A Telegram turn is keyed by its chat, because message ids are unique per chat
    and a chat outlives its Genesis sessions. Its context is the Genesis message it
    replies to (``turn.replied`` from the update, else that message's stored row),
    else the last Genesis message sent before it (by Telegram message id); the quote check
    covers every Genesis message among the :data:`_LOOKBACK` messages stored before
    the turn began (``turn.started``) in the same thread (a forum topic, or the chat's unthreaded messages). None when
    the message was never stored. A terminal turn has no stored messages: it is
    keyed by its Genesis session, and its context and quote check come from the
    replies the loop kept (``turn.earlier``).
    """
    if turn.chat_id is None:
        now = datetime.now(UTC).isoformat()
        context = turn.earlier[-1] if turn.earlier else ""
        seen = frozenset(turn.earlier)
        return OwnerTurn(
            turn.session_id,
            str(turn.message_id),
            turn.text,
            context,
            now,
            seen,
            origin_session=turn.session_id,
        )
    cursor = await db.execute(
        "SELECT id, timestamp, reply_to_message_id FROM telegram_messages "
        "WHERE chat_id = ? AND message_id = ? AND direction = 'inbound'",
        (turn.chat_id, turn.message_id),
    )
    own = await cursor.fetchone()
    if own is None:
        logger.info("Correction capture skipped: message %d not stored", turn.message_id)
        return None
    # Every message stored before this turn began. The adapter's chat lock runs
    # each turn whole (model call, send, speech, store), so that is every Genesis
    # message shown before it, whatever its id: an answer sent in chunks is stored
    # under its last chunk, and a voice answer once speech is sent, both possibly
    # after this message arrived. The reply to this turn is stored later. Whole
    # answers stay whole, so a quote spanning two chunks is still found. A row with
    # an earlier message id also counts (a clock step, a row stored late): both
    # bounds only add Genesis text, so the check can only get stricter.
    cursor = await db.execute(
        "SELECT direction, sender, content, message_id FROM telegram_messages "
        "WHERE chat_id = ? AND (timestamp <= ? OR message_id < ?) AND thread_id IS ? "
        "ORDER BY timestamp DESC, id DESC LIMIT ?",
        (turn.chat_id, turn.started, turn.message_id, turn.thread_id, _LOOKBACK),
    )
    rows = [row for row in await cursor.fetchall() if row[0] == "outbound"]
    replies = [(row[1], row[2] or "") for row in rows]  # newest first
    cursor = await db.execute(
        "SELECT content FROM telegram_messages "
        "WHERE chat_id = ? AND message_id = ? AND direction = 'outbound'",
        (turn.chat_id, own[2]),
    )
    replied = await cursor.fetchone() if own[2] is not None and not turn.replied else None
    if turn.replied:
        context = turn.replied
        replies.append(("genesis", context))
    elif replied is not None:
        context = replied[0] or ""
        replies.append(("genesis", context))
    else:
        # The last Genesis message sent before the owner's, in Telegram's order: a
        # reply stored before this turn began may have been sent after the owner
        # wrote (they wrote while the previous turn was still running).
        context = next(
            (
                row[2] or ""
                for row in sorted(rows, key=lambda r: -r[3])
                if row[1] != _PROGRESS_SENDER and row[3] < turn.message_id
            ),
            "",
        )
    seen = frozenset(text for _, text in replies)
    return OwnerTurn(
        str(turn.chat_id),
        str(turn.message_id),
        turn.text,
        context,
        own[1],
        seen,
        origin_session=turn.session_id,
    )


async def _capture_chat_turn(db, router, memory, turn: ChatTurn) -> None:
    try:
        if not turn.text.strip() or lever.mode() == "off":
            return
        owner = await chat_owner_turn(db, turn)
        path = await _db_file(db) if owner is not None else ""
        if path:
            await capture(path, router, memory, [owner], source="genesis_chat")
    except Exception:
        logger.error("Genesis-chat correction capture failed", exc_info=True)


def spawn_chat_capture(db, router, memory, turn: ChatTurn) -> None:
    """Capture one owner chat message in the background; never raises or waits."""
    from genesis.util.tasks import tracked_task

    try:
        _hold(tracked_task(_capture_chat_turn(db, router, memory, turn), name="chat-capture"))
    except Exception:
        logger.error("Genesis-chat correction capture not started", exc_info=True)
