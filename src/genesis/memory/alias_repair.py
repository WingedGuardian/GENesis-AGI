"""Plan the repair of memory text the old alias rule rewrote (follow-on to #5479).

Until #5479 every memory save ran ``legacy_normalize_content``: each alias, with
``\\b`` boundaries and in any case, became its canonical form, inside paths and
identifiers too (``~/.genesis/cc-tmp`` became ``~/.genesis/Claude Code-tmp``).
This module works out, per stored text, which of those tokens can be put back.
It writes nothing; every source it reads is passed in.

A token is restored only when exactly one original spelling is proven by text
the old rule never touched. Proof tiers, in order (the first that proves
anything decides, and two spellings there leave the token as it is):

1. ``knowledge_unit``: the text of every knowledge unit linked to the memory
   (stored as written, never by the old rule);
2. ``transcript``: the row's own source messages, the user and assistant text
   the extractor read (cut where it cuts), without tool or command output or
   injected recall, and only when every message there predates the row;
3. ``reference``: the install reference set (repo paths and branches, names
   under the Genesis and Claude homes, a few external slugs);
4. ``source``: tokens in the install repo's committed text (event names such as
   ``cc.invocation_failed``), outside tests and this repair's own files. Files
   that discuss the alias rule itself never prove a token, but a spelling they
   show still counts against one (ambiguous, or prose when all capitals).

When no tier proves anything, a whole token ``<canonical>-<N>`` (one or two
digits) is a Claude Code slot name, which ``scripts/cc-slot.sh`` creates as
``cc-<N>``, and is restored as that.

Prose is never touched: only a path- or identifier-shaped occurrence is a
candidate, and a candidate must match a source token whole, or as whole
``/``-segments of it, so ``cc-1`` never matches inside ``cc-12``. A token whose
proof from text (knowledge unit, transcript or source) is an all-capitals word
(``CC-native``, ``CC/MCP-driven``) is prose too, and stays as stored.

Only rows created before the fix reached the install's disk are candidates
(``cutoff``, from ``fix_cutoff``): later rows may come from fixed code, stored as
written, and may quote the garbled form on purpose. With no cutoff, nothing is a
candidate.
"""

from __future__ import annotations

import functools
import itertools
import logging
import math
import os
import re
import sqlite3
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from genesis.memory.entity_resolution import legacy_normalize_content
from genesis.util.jsonl import EXTRACT_KEEP_CHARS, EXTRACT_MAX_CHARS, _parse_transcript_line

logger = logging.getLogger(__name__)

#: Tiers whose proof is written text, where an all-capitals alias is a prose word.
_TEXT_TIERS = ("knowledge_unit", "transcript", "source")

#: The data migration that shipped with the stored-as-written fix (#5479): the
#: commit that added its file is the fix, and the runner starts it at boot.
FIX_MIGRATION = "d20261209155417"  # pragma: allowlist secret - a data-migration id, not a secret
FIX_MIGRATION_PATH = f"src/genesis/db/data_migrations/{FIX_MIGRATION}_rekey_alias_entities.py"

#: No tree held the fix before its migration file was made. The id is that time
#: (``dYYYYmmddHHMMSS``) in an unrecorded zone, so a day of slack covers any offset.
FIX_EARLIEST = datetime.strptime(FIX_MIGRATION[1:], "%Y%m%d%H%M%S").replace(tzinfo=UTC) - timedelta(
    days=1
)

#: Alias spellings tried per token at most; past it the token is left ("bounded").
#: Each aliased occurrence multiplies the spellings (2**n for two aliases).
MAX_ORIGINALS = 1024

#: scripts/cc-slot.sh names its tmux sessions ``cc-<N>``.
_SLOT_ALIAS = "cc"

#: Tracked paths whose text is not evidence: test fixtures invent tokens, and
#: this repair's own module and dry run would otherwise prove their examples.
_NOT_SOURCE = (
    ":(exclude,literal)tests",
    ":(exclude,literal)src/genesis/memory/alias_repair.py",
    ":(exclude,literal)scripts/alias_text_repair_dry_run.py",
)

#: A file naming the alias machinery documents the rule, and its tokens are the
#: rule's examples, not first-party use (``cc.py`` and ``cc:quota`` in comments).
_RULE_SYMBOLS = ("normalize_content", "entity_aliases")

_LINE_SUFFIX = re.compile(r":\d+(?:[-:]\d+)?$")  # file.py:123, :123:4 or :123-140


class GitReadError(RuntimeError):
    """A git read the reference or source tier depends on failed."""

    def __init__(self, message: str, returncode: int | None = None) -> None:
        super().__init__(message)
        self.returncode = returncode  # None when git could not be started


class CommitMissing(GitReadError):
    """This clone does not hold the commit (a definitive answer, not a failed read)."""


class CutoffUnreadable(RuntimeError):
    """``fix_cutoff`` could not read a record it needs now (the deploy history, a
    git read, or an update's commit this clone cannot resolve). Unlike a None
    answer, which the records give, a later try may succeed."""


#: Spellings fixed upstream that no local file proves.
EXTERNAL_SLUGS = ("anthropics/claude-code", "@anthropic-ai/claude-code")

_TC = r"[\w.~@:+/-]"
_SOURCE_TOKEN = re.compile(_TC + "+")
_TRAILING = ".:"  # sentence punctuation after a token, not part of it
#: Spans the extractor read but that are not what the user or assistant wrote:
#: injected reminders, and command output a user record carries (``!`` shell
#: passthrough, local slash-command output). The typed command (``<bash-input>``,
#: ``<command-name>``, ``<command-args>``) stays. A span whose closer the cut
#: removed runs to the end of the text.
_NOT_SAID_TAGS = (
    "system-reminder",
    "bash-stdout",
    "bash-stderr",
    "local-command-stdout",
    "local-command-stderr",
)
_NOT_SAID = re.compile(r"<(" + "|".join(_NOT_SAID_TAGS) + r")>.*?(?:</\1>|\Z)", re.DOTALL)
_RECALL_TAG = re.compile(r"\[(?:Memory|KB|Procedure)[ ·|]")

TranscriptReader = Callable[[str, tuple[int, int], "str | None"], "str | None"]
Span = tuple[int, int]


@dataclass(frozen=True)
class Row:
    """One stored text the old rule may have rewritten, with its proof sources."""

    id: str  # the row's key in its store
    store: str
    content: str
    source: str = "unknown"
    transcript_path: str | None = None
    line_range: tuple[int, int] | None = None
    knowledge_text: str | None = None
    created_at: str | None = None  # ISO time the row was written
    memory_id: str | None = None  # the memory this row is a copy of


@dataclass(frozen=True)
class TokenDecision:
    start: int  # offset of the garbled token in the row's content
    token: str
    restored: str | None  # the proven original, or None when left as it is
    tier: str | None  # the source that proved it
    reason: str | None  # why it was left: ambiguous | unproven | prose | bounded
    spelling: tuple[str, ...] = ()  # the restored alias spelling, per occurrence


@dataclass(frozen=True)
class RowPlan:
    row: Row
    new: str
    decisions: tuple[TokenDecision, ...]


def spellings(aliases: dict[str, str]) -> dict[str, tuple[str, ...]]:
    """Canonical form -> the alias spellings the old rule rewrote into it."""
    out: dict[str, list[str]] = {}
    for alias, canonical in aliases.items():
        if alias != canonical:
            out.setdefault(canonical, []).append(alias)
    return {canonical: tuple(found) for canonical, found in out.items()}


def old_rule_could_produce(content: str, aliases: dict[str, str]) -> bool:
    """False for text holding a spelling the old rule would have rewritten.

    Such text was stored as written after #5479 and may quote the garbled form
    on purpose (S3 guard).
    """
    return legacy_normalize_content(content, aliases) == content


def _when(value: object, *, naive_is_utc: bool = True) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC) if naive_is_utc else None
    return moment


def created_before(row: Row, cutoff: datetime | None) -> bool:
    """Whether ``row`` was written before ``cutoff``; False when either is unknown."""
    created = _when(row.created_at) if row.created_at else None
    return cutoff is not None and created is not None and created < cutoff


def _has_fix(repo: Path, commit: str) -> bool:
    """Whether ``commit``'s tree holds ``FIX_MIGRATION_PATH``: by content, not
    ancestry, so a merge that carries a branch's own commits (``live`` running a
    candidate before its squash lands) counts. An unreadable commit raises.
    (``git cat-file -e <commit>:<path>`` exits 128 both for a missing path and a
    missing commit; ``ls-tree`` lists nothing for the one and fails on the other.)
    A commit this clone does not hold raises ``CommitMissing`` (``cat-file -e``
    exits 1 for it, and 128 when the repository itself cannot be read)."""
    try:
        _git(repo, "cat-file", "-e", commit)
    except GitReadError as exc:
        if exc.returncode == 1:
            raise CommitMissing(f"this clone does not hold {commit[:12]}", 1) from exc
        raise
    listed = _git(repo, "ls-tree", "-z", "--name-only", commit, "--", FIX_MIGRATION_PATH)
    return FIX_MIGRATION_PATH in listed.split("\0")


#: A pull writes the working tree before its reflog entry, so the reflog time can
#: trail the first fixed file on disk by the checkout's duration (seconds).
REFLOG_LEAD = timedelta(seconds=60)


def _reflog_move(repo: Path) -> tuple[datetime | None, str]:
    """When HEAD first moved onto a commit whose tree holds the fix (``_has_fix``),
    the move's own time (``fix_dates`` takes ``REFLOG_LEAD`` off it for the row
    cutoff), read from git's HEAD reflog; None, with the reason, when the reflog
    cannot say.

    Trusted only under ``scripts/lib/serving_commit.py``'s rules, read through
    their one seam (``genesis.observability.head_reflog``), asked about
    ``FIX_EARLIEST``, before any tree could hold the fix (so a candidate merge that
    ran it before its squash is seen): the moves from there to HEAD form an
    unbroken chain, that second is newer than git's expiry cutoff for unreachable
    entries (else git may have pruned an earlier stretch on the fix as a pair,
    leaving no gap), no move shares it, and no earlier move is timed after it (a
    clock step back). Times must also never go backwards from there to HEAD, so a
    clock step after the move onto the fix cannot date later fixed-code rows before
    it. Those trust-rule refusals, and a reflog commit this clone does not hold,
    are definitive answers (None, with the reason). A seam that cannot be imported,
    loaded or read, or a git read that fails, raises ``CutoffUnreadable`` (PC-11):
    a later try may succeed.
    """
    try:
        from genesis.observability import head_reflog

        log = head_reflog.read(repo)
    except Exception as exc:  # noqa: BLE001 - any seam failure is a failed read, retried
        logger.warning("alias repair: the HEAD reflog reader is unusable", exc_info=True)
        raise CutoffUnreadable(
            f"the HEAD reflog reader is unusable ({type(exc).__name__})"
        ) from exc
    if log is None:
        raise CutoffUnreadable("the HEAD reflog or git's reflog expiry cannot be read")
    try:
        moves = log.moves()
        head = _git(repo, "rev-parse", "HEAD").strip()
        held = log.held_since(int(FIX_EARLIEST.timestamp()), head)
        # held[0] is HEAD at FIX_EARLIEST; held[k] is the commit move ``start + k`` left
        start = len(moves) - len(held)
        times = [w for _, _, w in moves[start:]]
        if any(later < earlier for earlier, later in zip(times, times[1:], strict=False)):
            return None, "HEAD reflog times go backwards after the fix's migration was made"
        if _has_fix(repo, held[0]):
            return None, "HEAD held the fix before its migration file was made"
        first = next((k for k in range(1, len(held)) if _has_fix(repo, held[k])), None)
    except head_reflog.ReflogUnknown as exc:
        return None, f"the HEAD reflog cannot date the fix: {exc}"
    except CommitMissing as exc:
        return None, f"the HEAD reflog names a commit this clone does not hold: {exc}"
    except GitReadError as exc:
        raise CutoffUnreadable(f"a git read on the HEAD reflog failed: {exc}") from exc
    if first is None:
        return None, "no HEAD reflog move reached the fix"
    when = moves[start + first][2]
    return datetime.fromtimestamp(when, UTC), "the HEAD reflog's move onto it"


def fix_cutoff(db: sqlite3.Connection, repo: Path) -> tuple[datetime | None, str]:
    """``fix_dates`` without the arrival: the row cutoff and how it was read."""
    cutoff, why, _ = fix_dates(db, repo)
    return cutoff, why


def _completed(db: sqlite3.Connection, started_at: str, new_commit: str) -> datetime | None:
    """The ``completed_at`` of the update recorded with this start and new commit;
    None when it cannot be read or has no offset."""
    try:
        row = db.execute(
            "SELECT completed_at FROM update_history WHERE started_at = ? AND new_commit = ?",
            (started_at, new_commit),
        ).fetchone()
    except sqlite3.Error:
        return None
    return _when(row[0], naive_is_utc=False) if row and row[0] else None


def fix_dates(
    db: sqlite3.Connection, repo: Path
) -> tuple[datetime | None, str, datetime | None]:
    """When the fix reached this install's disk, and how that was read; None when
    unknown. Third, when the fix had surely ARRIVED, for the memory-server check
    (PC-13 (b)); None exactly when the cutoff is.

    The arrival is an upper bound where the cutoff is a lower one: the delivering
    update's ``completed_at`` (update.sh records its row when it finishes, after
    its checkout), and the reflog move's own time, with no ``REFLOG_LEAD``. With
    both, the later stands, so a server started between a hand checkout of the
    fix, a revert and the update counts as pre-fix. When the delivering update's
    completion cannot be read (missing, or without an offset), the time of this
    computation stands in: the update's row exists, so it had finished by now.
    Waiting longer only defers the repair; an early arrival would let a server
    running the old rule outlive it.

    The fix is ``FIX_MIGRATION_PATH``: a commit holds it when its tree does
    (``_has_fix``), so the squash on main and a ``live`` merge carrying the branch's
    own commits both count. Two records can date its arrival, and the earlier answer
    wins: the start of the first recorded update whose new commit holds it (its old
    commit must not), and, for a fix that arrived another way (a manual pull, a
    code-only deploy, a candidate merge), the first HEAD reflog move onto it
    (``_reflog_move``). Every process that could load fixed code, a server boot or
    a memory MCP server started from disk, started after that. With neither there
    is no cutoff. A manual pull, a manual revert, then update.sh is caught by the
    reflog, which records both moves. The migration's first run must not precede
    the answer (else the fix ran earlier), and the last update before that first
    run bounds it too. A retry rewrites the migration's ``started_at``, so once it
    has run more than once (``attempts``) its first run is unknown: then only a
    reflog answer stands, and without one there is no cutoff. Commits are resolved
    in the object store only (``resolve_commit``). Every update whose commits
    resolve is read, whatever its time: one that began just before the merge can
    still fetch it. An update that began before ``FIX_EARLIEST``, and whose commit
    this clone lacks, is passed over; a later unresolvable one, or a time without
    an offset, gives no cutoff, and so does a commit this clone does not hold. A
    read that fails now (the database, a git read, a commit git could not check, the
    reflog seam) raises ``CutoffUnreadable`` instead of answering (PC-11). Not detectable: an uncommitted local copy of the
    fix, removed before update.sh brought it. It moved no HEAD and left no row, so
    update.sh's later start is used and the cutoff falls after that copy's fixed
    code first ran. Nor, when the reflog cannot be read and the migration ran once
    or never, a checkout of the fix by hand, reverted before the update that
    brought it: the update's start is then the cutoff, by owner ruling (update
    history is enough without a reflog). If fixed code booted the server in that
    window, the migration's first run precedes that start and the check above
    gives no cutoff; a window in which no server booted the fix is not caught.
    """
    from genesis.observability.snapshots.deploy_health import CommitUnchecked, resolve_commit

    try:
        migration = db.execute(
            "SELECT started_at, attempts FROM data_migrations WHERE id = ?", (FIX_MIGRATION,)
        ).fetchone()
        updates = db.execute(
            "SELECT started_at, old_commit, new_commit FROM update_history"
        ).fetchall()
    except sqlite3.Error as exc:
        raise CutoffUnreadable(f"cannot read the deploy history: {exc}") from exc
    raw = {(_when(at, naive_is_utc=False), old, new): at for at, old, new in updates}
    timed = list(raw)
    if any(at is None for at, _, _ in timed):
        return None, "an update_history start time has no readable offset", None
    first_run, rerun = None, False
    if migration and migration[0]:
        if migration[1] is None or migration[1] > 1:
            rerun = True  # each retry's claim rewrote started_at
        else:
            first_run = _when(migration[0], naive_is_utc=False)
            if first_run is None:
                return None, f"{FIX_MIGRATION}'s first run has no readable offset", None
    try:
        added = _git(
            repo, "log", "--diff-filter=A", "--format=%H", "HEAD", "--", FIX_MIGRATION_PATH
        )
        if not added.split():
            return None, f"no commit in this clone adds {FIX_MIGRATION_PATH}", None
        fix = added.split()[-1]
        delivered, missing, landed = None, "no recorded update brought the fix", None
        for at, old, new in sorted(timed, key=lambda u: u[0]):
            new_sha, why = resolve_commit(repo, new, strict=True)
            if new_sha is None:
                if at < FIX_EARLIEST:
                    continue  # began before any tree held the fix; this clone lacks its commit
                return None, f"update at {at.isoformat()}: {why}", None
            if not _has_fix(repo, new_sha):
                continue
            old_sha, why = resolve_commit(repo, old, strict=True)
            if old_sha is None:
                return None, f"update at {at.isoformat()}: {why}", None
            if _has_fix(repo, old_sha):
                missing = f"the fix was on disk before the update at {at.isoformat()}"
            else:
                delivered = at
                landed = _completed(db, raw[(at, old, new)], new) or datetime.now(UTC)
            break
    except CommitUnchecked as exc:
        raise CutoffUnreadable(f"update history: {exc}") from exc
    except CommitMissing as exc:
        return None, f"the fix's history names a commit this clone does not hold: {exc}", None
    except GitReadError as exc:
        raise CutoffUnreadable(f"cannot read the fix's history: {exc}") from exc
    try:
        pulled, unread = _reflog_move(repo)
    except CutoffUnreadable as exc:
        # PC-7 (ego 37457b8b): with the reflog unreadable, the update that brought
        # the fix dates it alone when the migration ran once or never. Only when
        # the reflog is the answer (no such update, or a re-run) is its failed
        # read a reason to try again later (PC-11).
        if delivered is None or rerun:
            raise
        pulled, unread = None, str(exc)
    if rerun and pulled is None:
        return (
            None,
            f"{FIX_MIGRATION} ran more than once, so its first run is unknown, "
            f"and the reflog cannot date the fix: {unread}",
            None,
        )
    moved = pulled - REFLOG_LEAD if pulled else None
    bounds = [
        (t, why)
        for t, why in ((delivered, "the start of the update that brought it"), (moved, unread))
        if t
    ]
    if not bounds:
        return None, f"cannot date the fix ({fix[:9]}): {missing}; {unread}", None
    arrived = min(t for t, _ in bounds)
    if first_run is not None:
        if first_run < arrived:
            return None, f"{FIX_MIGRATION} ran before any record of the fix arriving", None
        earlier = [at for at, _, _ in timed if at <= first_run]
        if earlier:
            bounds.append((max(earlier), "the last update before its migration ran"))
    cutoff, why = min(bounds, key=lambda b: b[0])
    arrival = max(t for t in (landed, pulled) if t)
    return (
        cutoff.astimezone(UTC),
        f"the fix ({fix[:9]}) reached disk: {why}",
        arrival.astimezone(UTC),
    )


def _segment_bounds(text: str, span: Span) -> Span:
    start = text.rfind("/", 0, span[0]) + 1
    end = text.find("/", span[1])
    return start, len(text) if end == -1 else end


def _aligned(hay: str, needle: str) -> Iterable[int]:
    """Offsets where ``needle`` sits in ``hay`` (any case) on whole ``/``-segments.

    Matched on ``hay`` itself, case-insensitively, never on a lowered copy: a
    character whose lower case is longer (``İ``) would shift every later offset."""
    find = re.compile(re.escape(needle), re.IGNORECASE)
    m = find.search(hay)
    while m is not None:
        i, j = m.span()
        if (i == 0 or hay[i - 1] == "/" or needle[0] == "/") and (
            j == len(hay) or hay[j] == "/" or needle[-1] == "/"
        ):
            yield i
        m = find.search(hay, i + 1)


def _spelled(cand: str, spans: tuple[Span, ...], other: str, at: int) -> str | None:
    """``cand`` with ``other`` laid over it at ``at``, when ``other`` covers every
    alias span and differs from ``cand`` only in the case of those spans."""
    end = at + len(other)
    if any(s < at or e > end for s, e in spans) or other.lower() != cand[at:end].lower():
        return None
    pos = at
    for s, e in spans:
        if other[pos - at : s - at] != cand[pos:s]:
            return None
        pos = e
    if other[pos - at :] != cand[pos:end]:
        return None
    return cand[:at] + other + cand[end:]


class ReferenceSet:
    """Source tokens a candidate is proven against.

    Every source matches a candidate that sits in one of its entries on whole
    ``/``-segments. With ``install=True`` (the reference tier), an entry of two
    or more segments also matches when it sits inside a longer candidate and
    covers every alias span (``.genesis/cc-tmp`` in ``/srv/app/.genesis/cc-tmp/x``),
    and a bare candidate also matches a file stem (``cc-slot`` for
    ``scripts/cc-slot.sh``).
    """

    def __init__(self, entries: Iterable[str], *, install: bool = True) -> None:
        self._install = install
        self._by_segment: dict[str, set[str]] = {}
        self._stems: dict[str, set[str]] = {}
        self._cache: dict[tuple[str, tuple[Span, ...]], frozenset[str]] = {}
        for entry in entries:
            for seg in entry.split("/"):
                if seg:
                    self._by_segment.setdefault(seg.lower(), set()).add(entry)
            stem = os.path.splitext(entry.rsplit("/", 1)[-1])[0]
            if install and stem and stem != entry.rsplit("/", 1)[-1]:
                self._stems.setdefault(stem.lower(), set()).add(stem)

    def same_ignoring_case(self, token: str) -> set[str]:
        """Entries equal to ``token`` except for letter case."""
        first = next((seg for seg in token.split("/") if seg), "").lower()
        return {e for e in self._by_segment.get(first, ()) if e.lower() == token.lower()}

    def proven(self, cand: str, spans: tuple[Span, ...]) -> frozenset[str]:
        key = (cand, spans)
        if key not in self._cache:
            self._cache[key] = frozenset(self._prove(cand, spans))
        return self._cache[key]

    def _prove(self, cand: str, spans: tuple[Span, ...]) -> Iterable[str]:
        seg_start, seg_end = _segment_bounds(cand, spans[0])
        segment = cand[seg_start:seg_end].lower()
        for entry in self._by_segment.get(segment, ()):
            for i in _aligned(entry, cand):
                if (hit := _spelled(cand, spans, entry[i : i + len(cand)], 0)) is not None:
                    yield hit
            if self._install and sum(1 for s in entry.split("/") if s) >= 2:
                for i in _aligned(cand, entry):
                    if (hit := _spelled(cand, spans, entry, i)) is not None:
                        yield hit
        if self._install and "/" not in cand:
            for stem in self._stems.get(cand.lower(), ()):
                if (hit := _spelled(cand, spans, stem, 0)) is not None:
                    yield hit


def source_tokens(text: str) -> list[str]:
    return [_LINE_SUFFIX.sub("", m.group().rstrip(_TRAILING)) for m in _SOURCE_TOKEN.finditer(text)]


def source_index(tokens: Iterable[str]) -> ReferenceSet:
    """The source tier: exact whole-segment matches only, no containment or stems."""
    return ReferenceSet(tokens, install=False)


@functools.lru_cache(maxsize=8)
def _token_pattern(canonicals: tuple[str, ...]) -> re.Pattern[str]:
    alts = "|".join(re.escape(c) for c in sorted(canonicals, key=len, reverse=True))
    return re.compile(rf"(?:{alts}|{_TC})+")


#: Stands in for an absent source tier, so its veto is still weighed there.
_NO_SOURCE = source_index(())


def _in_shape(token: str, s: int, e: int) -> bool:
    """A path or identifier occurrence: ``/`` or ``-`` before it, a ``.`` with a
    word character before that (``genesis.cc``), ``/`` after it, or ``-``, ``_``,
    ``.`` or ``:`` after it followed by a word character."""
    before = token[s - 1] if s else ""
    leader = token[s - 2] if s >= 2 else ""
    after = token[e : e + 1]
    follower = token[e + 1 : e + 2]
    return (
        before in ("/", "-")
        or (before == "." and (leader.isalnum() or leader == "_"))
        or after == "/"
        or (after in ("-", "_", ".", ":") and (follower.isalnum() or follower == "_"))
    )


def _prose_shaped(token: str, canonical: str) -> bool:
    """One letters-only word joined by ``-`` or ``/`` (``Claude Code-native``,
    ``MCP/Claude Code``): read as prose unless a tier proves an identifier; repo
    source text proves one only when the repo never writes it capitalised."""
    c = re.escape(canonical)
    pattern = rf"[A-Za-z]+[-/]{c}|{c}[-/][A-Za-z]+"
    return re.fullmatch(pattern, token) is not None


def _candidate_tokens(
    content: str, spelled: dict[str, tuple[str, ...]]
) -> Iterable[tuple[int, str, list[tuple[int, int, str]]]]:
    """(offset, token, occurrences) for each garbled path or identifier token."""
    for match in _token_pattern(tuple(spelled)).finditer(content):
        raw = match.group()
        occs = sorted(
            (m.start(), m.end(), canonical)
            for canonical in spelled
            for m in re.finditer(re.escape(canonical), raw)
        )
        if not occs:
            continue
        bare = _LINE_SUFFIX.sub("", raw.rstrip(_TRAILING))
        token = raw[: max(len(bare), occs[-1][1])]
        residue = token
        for canonical in spelled:
            residue = residue.replace(canonical, "")
        if residue.strip("/") and any(_in_shape(token, s, e) for s, e, _ in occs):
            yield match.start(), token, occs


def _originals(
    token: str,
    occs: list[tuple[int, int, str]],
    spelled: dict[str, tuple[str, ...]],
    aliases: dict[str, str],
) -> list[tuple[str, tuple[Span, ...]]] | None:
    """Every spelling of ``token`` the old rule turns back into ``token``; None when
    there are more than ``MAX_ORIGINALS`` to try (the token is then left)."""
    if math.prod(len(spelled[c]) for _, _, c in occs) > MAX_ORIGINALS:
        return None
    out = []
    for choice in itertools.product(*(spelled[c] for _, _, c in occs)):
        parts, spans, pos = [], [], 0
        for (s, e, _), alias in zip(occs, choice, strict=True):
            parts.append(token[pos:s])
            at = sum(len(p) for p in parts)
            spans.append((at, at + len(alias)))
            parts.append(alias)
            pos = e
        cand = "".join([*parts, token[pos:]])
        if legacy_normalize_content(cand, aliases) == token:
            out.append((cand, tuple(spans)))
    return out


def _is_slot(
    token: str, occs: list[tuple[int, int, str]], spelled: dict[str, tuple[str, ...]]
) -> bool:
    """The whole token is ``<canonical>-<N>`` (1-2 digits: cc-slot.sh caps slots at
    the CPU count, far below 100) and ``cc`` is one of its spellings."""
    canonical = occs[0][2]
    return (
        len(occs) == 1
        and re.fullmatch(re.escape(canonical) + r"-\d{1,2}", token) is not None
        and _SLOT_ALIAS in (a.lower() for a in spelled[canonical])
    )


def _capitalised_elsewhere(
    restored: str, spans: tuple[Span, ...], *indexes: ReferenceSet | None
) -> bool:
    """Whether any index holds ``restored`` as a whole token spelled differently,
    with an upper-case alias. The proving entry itself never counts, so a token
    the repo writes only as ``Cc/Cf`` still restores; a capitalised spelling
    inside a longer token (``blocked-on-Live-CC``) is not looked at."""
    return any(
        entry != restored and any(c.isupper() for c in "".join(_spelt(entry, spans)))
        for index in indexes
        if index is not None
        for entry in index.same_ignoring_case(restored)
    )


def _proven(
    index: ReferenceSet, cands: list[tuple[str, tuple[Span, ...]]]
) -> dict[str, tuple[Span, ...]]:
    found: dict[str, tuple[Span, ...]] = {}
    for cand, spans in cands:
        for hit in index.proven(cand, spans):
            found.setdefault(hit, spans)
    return found


def _spelt(restored: str, spans: tuple[Span, ...]) -> tuple[str, ...]:
    return tuple(restored[s:e] for s, e in spans)


def plan_row(
    row: Row,
    *,
    aliases: dict[str, str],
    references: ReferenceSet,
    read_transcript: TranscriptReader,
    cutoff: datetime | None,
    source: ReferenceSet | None = None,
    veto: ReferenceSet | None = None,
) -> RowPlan | None:
    """The repair plan for ``row``, or None when it holds nothing to repair: it was
    written at or after ``cutoff`` (or either time is unknown), or the old rule could
    not have produced it. ``veto`` holds spellings that count against a source-tier
    proof, or the slot rule, but never prove one (files that discuss the alias rule);
    it is weighed at the source tier's place whether or not ``source`` is given."""
    spelled = spellings(aliases)
    if not created_before(row, cutoff):
        return None
    if not spelled or not old_rule_could_produce(row.content, aliases):
        return None
    tokens = list(_candidate_tokens(row.content, spelled))
    if not tokens:
        return None

    @functools.cache
    def tiers() -> list[tuple[str, ReferenceSet]]:
        found = []
        if row.knowledge_text:
            found.append(
                ("knowledge_unit", ReferenceSet(source_tokens(row.knowledge_text), install=False))
            )
        if row.transcript_path and row.line_range:
            text = read_transcript(row.transcript_path, row.line_range, row.created_at)
            if text:
                found.append(("transcript", ReferenceSet(source_tokens(text), install=False)))
        found.append(("reference", references))
        found.append(("source", source if source is not None else _NO_SOURCE))
        return found

    decisions = []
    for start, token, occs in tokens:
        cands = _originals(token, occs, spelled, aliases)
        prose = len(occs) == 1 and _prose_shaped(token, occs[0][2])
        restored = tier = reason = None
        if cands is None:
            reason = "bounded"
        spelling: tuple[str, ...] = ()
        against: dict[str, tuple[Span, ...]] = {}
        for name, index in tiers() if cands else ():
            proven = _proven(index, cands)
            if name == "source" and veto is not None:
                against = {k: v for k, v in _proven(veto, cands).items() if k not in proven}
                if against and proven:
                    reason = "ambiguous"
                    break
                if any(a.isupper() for k, v in against.items() for a in _spelt(k, v)):
                    reason = "prose"
                    break
            if proven:
                if len(proven) == 1:
                    ((restored, spans),) = proven.items()
                    tier, spelling = name, _spelt(restored, spans)
                    if name in _TEXT_TIERS and any(a.isupper() for a in spelling):
                        restored = tier = None
                        spelling, reason = (), "prose"
                    elif (
                        name == "source"
                        and prose
                        and _capitalised_elsewhere(restored, spans, index, veto)
                    ):
                        # The repo also writes this prose-shaped token with a
                        # capitalised alias, so its casing here is not proven.
                        restored = tier = None
                        spelling, reason = (), "prose"
                else:
                    reason = "ambiguous"
                break
        if restored is None and reason is None and not against and _is_slot(token, occs, spelled):
            restored, tier, spelling = _SLOT_ALIAS + token[occs[0][1] :], "slot", (_SLOT_ALIAS,)
        if restored is None and reason is None:
            reason = "prose" if prose else "unproven"
        decisions.append(TokenDecision(start, token, restored, tier, reason, spelling))

    new, pos = [], 0
    for d in decisions:
        if d.restored is not None:
            new += [row.content[pos : d.start], d.restored]
            pos = d.start + len(d.token)
    return RowPlan(row, "".join([*new, row.content[pos:]]), tuple(decisions))


def extractor_view(text: str) -> str:
    """``text`` as the extractor cut it (``format_chunk_for_extraction``), then
    without ``_NOT_SAID`` spans or recall-tag lines. Cut first, so a span the cut
    left open still goes; each span becomes a line break, so its neighbours never
    join into one token."""
    if len(text) > EXTRACT_MAX_CHARS:
        text = text[:EXTRACT_KEEP_CHARS]
    kept = _NOT_SAID.sub("\n", text).splitlines()
    return "\n".join(ln for ln in kept if not _RECALL_TAG.search(ln))


def read_source_messages(
    path: str, line_range: tuple[int, int], created_at: str | None
) -> str | None:
    """The user and assistant message text on lines ``line_range`` (inclusive,
    0-based, as the extractor stores them) of a transcript, parsed as
    ``util/jsonl`` parses it for extraction and cut where the extractor cuts a long
    message (``EXTRACT_MAX_CHARS``), so it holds only text the extractor saw. Tool
    output, thinking, injected context records, ``_NOT_SAID`` spans and recall-tag
    lines are left out (``extractor_view``). Lines split on newline only, as the
    extractor's byte reader splits them. None when the file is missing or no
    longer holds those lines, or when any user or assistant message there has no readable
    timestamp at or before ``created_at`` (the row's): a transcript rewritten at the
    same path may hold other messages on the stored lines."""
    written = _when(created_at) if created_at else None
    if written is None:
        return None
    start, end = line_range
    texts: list[str] = []
    last = -1
    try:
        with open(path, encoding="utf-8", errors="replace", newline="\n") as f:
            for n, raw in enumerate(f):
                if n > end:
                    break
                last = n
                if n < start:
                    continue
                msg = _parse_transcript_line(raw, n)
                if msg is not None and msg.role in ("user", "assistant"):
                    said = _when(msg.timestamp, naive_is_utc=False) if msg.timestamp else None
                    if said is None or said > written:
                        return None
                    texts.append(extractor_view(msg.text))
    except OSError:
        return None
    return "\n".join(texts) if last >= end else None


#: A git read that runs longer is a stalled one (a hung filesystem or a held
#: lock), which would otherwise keep the boot migration waiting for good. The
#: heaviest read here (``log --all --name-only``) takes about 2 s on this repo,
#: warm (measured 2026-12-15), so 600 s leaves ~300x for a cold, IO-pressed disk.
GIT_TIMEOUT_S = 600


def _git(repo: Path, *args: str, ok: tuple[int, ...] = (0,)) -> str:
    """stdout of a git read; raises GitReadError on any exit outside ``ok``, and on
    a read past ``GIT_TIMEOUT_S`` (``returncode`` None, as for a git that could not
    start). Bytes that are not UTF-8 decode as surrogates, so no path or line is lost."""
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            check=False,
            timeout=GIT_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitReadError(f"git {args[0]} timed out after {GIT_TIMEOUT_S} s") from exc
    except OSError as exc:
        raise GitReadError(f"git {args[0]}: {exc}") from exc
    if result.returncode not in ok:
        err = result.stderr.decode("utf-8", "replace").strip()
        raise GitReadError(
            f"git {args[0]} exited {result.returncode}: {err[:300]}", result.returncode
        )
    return result.stdout.decode("utf-8", "surrogateescape")


def _ere(text: str) -> str:
    return re.sub(r"([.^$*+?()\[\]{}|\\])", r"\\\1", text)


def repo_source_tokens(
    repo: Path, aliases: dict[str, str], *, about_rule: bool = False
) -> list[str]:
    """Tokens in ``repo``'s committed text holding an alias followed by a joiner
    (``cc.invocation_failed``, ``cc-node-lockstep``), or after a ``/``, a ``-`` or
    a dotted name (``lib/cc``, ``tool-cc``, ``genesis.cc``): every shape
    ``_in_shape`` accepts. Read at ``HEAD``, outside
    ``_NOT_SOURCE`` and outside every file that discusses the alias rule itself: one
    naming ``_RULE_SYMBOLS``, or quoting a canonical form in a path or identifier
    (``/Claude Code``, ``x-Claude Code``, ``Claude Code-tmp``), whose tokens may be
    the rule's examples.
    With ``about_rule``, the tokens of those files only: they may veto, never prove."""
    keys = [alias for alias, canonical in aliases.items() if alias != canonical]
    if not keys:
        return []
    canon = "|".join(_ere(c) for c in {aliases[k] for k in keys})
    rule_text = "|".join(
        [
            *map(_ere, _RULE_SYMBOLS),
            f"[-/]({canon})",
            f"[[:alnum:]_]\\.({canon})",
            f"({canon})[-/._:][[:alnum:]]",
        ]
    )
    listed = _git(
        repo, "grep", "-I", "-l", "-z", "-E", rule_text, "HEAD", "--", ".", *_NOT_SOURCE, ok=(0, 1)
    )
    paths = [p.removeprefix("HEAD:") for p in listed.split("\0") if p]
    if about_rule and not paths:
        return []
    where = [f":(literal){p}" for p in paths] if about_rule else [".", *_NOT_SOURCE]
    skip = [] if about_rule else [f":(exclude,literal){p}" for p in paths]
    alts = "|".join(map(_ere, keys))
    # A whole token (leftmost-longest), so the filter below sees ``lib/ccache``
    # whole and never keeps its ``lib/cc`` prefix.
    pattern = (
        rf"[[:alnum:]_.~@:+/-]*(({alts})[-_.:/]|([-/]|[[:alnum:]_]\.)({alts}))[[:alnum:]_.~@:+/-]*"
    )
    found = _git(
        repo,
        "grep",
        "-I",
        "-h",
        "-o",
        "-i",
        "-E",
        pattern,
        "HEAD",
        "--",
        *where,
        *skip,
        ok=(0, 1),
    )
    text = "\n".join(line.removeprefix("HEAD:") for line in found.splitlines())
    keyed = re.compile(
        r"(?<![A-Za-z0-9])(?:" + "|".join(map(re.escape, keys)) + r")(?![A-Za-z0-9])", re.IGNORECASE
    )
    return sorted({t for t in source_tokens(text) if keyed.search(t)})


def install_references(repo: Path, homes: Iterable[Path]) -> list[str]:
    """The install reference set: every path ``repo`` tracks or has tracked in
    any commit (and their parent directories), its branch names, the names
    under each home to depth 2 with the home's own name as prefix
    (``.genesis/cc-tmp``), and ``EXTERNAL_SLUGS``."""
    refs = set(EXTERNAL_SLUGS)
    paths = _git(repo, "ls-files", "-z").split("\0")
    paths += _git(repo, "log", "--all", "--name-only", "--format=", "-z").split("\0")
    for path in {p.strip() for p in paths} - {""}:
        parts = path.split("/")
        refs.update("/".join(parts[:k]) for k in range(1, len(parts) + 1))
    for ref in _git(
        repo, "for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes"
    ).split():
        if ref.startswith("refs/heads/"):
            refs.add(ref.removeprefix("refs/heads/"))
        elif ref.count("/") >= 3:
            refs.add(ref.split("/", 3)[3])
    for home in homes:
        try:
            top = list(os.scandir(home))
        except OSError:
            continue
        for entry in top:
            refs.add(f"{home.name}/{entry.name}")
            try:
                if entry.is_dir(follow_symlinks=False):
                    refs.update(
                        f"{home.name}/{entry.name}/{sub.name}" for sub in os.scandir(entry.path)
                    )
            except OSError:
                continue
    return sorted(refs)
