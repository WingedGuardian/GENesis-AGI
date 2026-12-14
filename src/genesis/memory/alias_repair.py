"""Plan the repair of memory text the old alias rule rewrote (follow-on to #5479).

Until #5479 every memory save ran ``legacy_normalize_content``: each alias, with
``\\b`` boundaries and in any case, became its canonical form, inside paths and
identifiers too (``~/.genesis/cc-tmp`` became ``~/.genesis/Claude Code-tmp``).
This module works out, per stored text, which of those tokens can be put back.
It writes nothing; every source it reads is passed in.

A token is restored only when exactly one original spelling is proven by text
the old rule never touched. Proof tiers, in order (the first that proves
anything decides, and two spellings there leave the token as it is):

1. ``knowledge_unit``: the linked knowledge unit's text;
2. ``transcript``: the row's own source messages, the user and assistant text
   the extractor read, without tool output or injected recall;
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
import os
import re
import sqlite3
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from genesis.memory.entity_resolution import legacy_normalize_content
from genesis.util.jsonl import _parse_transcript_line

#: Tiers whose proof is written text, where an all-capitals alias is a prose word.
_TEXT_TIERS = ("knowledge_unit", "transcript", "source")

#: The data migration that shipped with the stored-as-written fix (#5479): the
#: commit that added its file is the fix, and the runner starts it at boot.
FIX_MIGRATION = "d20261209155417"  # pragma: allowlist secret - a data-migration id, not a secret
FIX_MIGRATION_PATH = f"src/genesis/db/data_migrations/{FIX_MIGRATION}_rekey_alias_entities.py"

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


#: Spellings fixed upstream that no local file proves.
EXTERNAL_SLUGS = ("anthropics/claude-code", "@anthropic-ai/claude-code")

_TC = r"[\w.~@:+/-]"
_SOURCE_TOKEN = re.compile(_TC + "+")
_TRAILING = ".:"  # sentence punctuation after a token, not part of it
_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)
_RECALL_TAG = re.compile(r"\[(?:Memory|KB|Procedure)[ ·|]")

TranscriptReader = Callable[[str, tuple[int, int]], "str | None"]
Span = tuple[int, int]


@dataclass(frozen=True)
class Row:
    """One stored text the old rule may have rewritten, with its proof sources."""

    id: str
    store: str
    content: str
    source: str = "unknown"
    transcript_path: str | None = None
    line_range: tuple[int, int] | None = None
    knowledge_text: str | None = None
    created_at: str | None = None  # ISO time the row was written


@dataclass(frozen=True)
class TokenDecision:
    start: int  # offset of the garbled token in the row's content
    token: str
    restored: str | None  # the proven original, or None when left as it is
    tier: str | None  # the source that proved it
    reason: str | None  # why it was left: ambiguous | unproven | prose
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


def _contains(repo: Path, commit: str, ancestor: str) -> bool:
    try:
        rc = subprocess.run(
            ["git", "-C", str(repo), "merge-base", "--is-ancestor", ancestor, commit],
            capture_output=True,
            check=False,
        ).returncode
    except OSError as exc:
        raise GitReadError(f"git merge-base: {exc}") from exc
    if rc not in (0, 1):
        raise GitReadError(f"git merge-base --is-ancestor {ancestor} {commit} exited {rc}")
    return rc == 0


#: A pull writes the working tree before its reflog entry, so the reflog time can
#: trail the first fixed file on disk by the checkout's duration (seconds).
REFLOG_LEAD = timedelta(seconds=60)


def _reflog_move(repo: Path, fix: str, made: datetime | None) -> tuple[datetime | None, str]:
    """When HEAD first moved onto a commit containing ``fix`` (less ``REFLOG_LEAD``),
    read from git's HEAD reflog; None, with the reason, when the reflog cannot say.

    Trusted only under ``scripts/lib/serving_commit.py``'s rules, applied by its
    own reader (loaded as ``graph_census`` loads it), asked about the second before
    the fix commit was ``made``: the moves from there to HEAD form an unbroken chain,
    that second is newer than git's expiry cutoff for unreachable entries (else git
    may have pruned an earlier stretch on the fix as a pair, leaving no gap), no
    move shares it, and no earlier move is timed after it (a clock step back). Times
    must also never go backwards from there to HEAD, so a clock step after the move
    onto the fix cannot date later fixed-code rows before it.
    """
    from genesis.memory.graph_census import _expiry_cutoff, _load_serving_commit, _read_reflog

    if made is None:
        return None, "the fix commit has no readable time"
    reader, text, expiry = _load_serving_commit(), _read_reflog(repo), _expiry_cutoff(repo)
    if reader is None or text is None or expiry is None:
        return None, "the HEAD reflog or git's reflog expiry cannot be read"
    try:
        moves = reader._moves(text)
        head = _git(repo, "rev-parse", "HEAD").strip()
        since = int(made.timestamp()) - 1
        held = reader._since_boot(text, since, head, expiry)
        # held[0] is HEAD at ``since``; held[k] is the commit move ``start + k`` left
        start = len(moves) - len(held)
        times = [w for _, _, w in moves[start:]]
        if any(later < earlier for earlier, later in zip(times, times[1:], strict=False)):
            return None, "HEAD reflog times go backwards after the fix commit was made"
        if _contains(repo, held[0], fix):
            return None, "HEAD held the fix before the fix commit was made"
        first = next((k for k in range(1, len(held)) if _contains(repo, held[k], fix)), None)
    except reader._Unknown as exc:
        return None, f"the HEAD reflog cannot date the fix: {exc}"
    except GitReadError as exc:
        return None, f"the HEAD reflog names a commit git cannot read: {exc}"
    if first is None:
        return None, "no HEAD reflog move reached the fix"
    when = moves[start + first][2]
    return datetime.fromtimestamp(when, UTC) - REFLOG_LEAD, "the HEAD reflog's move onto it"


def fix_cutoff(db: sqlite3.Connection, repo: Path) -> tuple[datetime | None, str]:
    """When the fix reached this install's disk, and how that was read; None when unknown.

    The fix is the commit that added ``FIX_MIGRATION_PATH``. Two records can date
    its arrival, and the earlier answer wins: the start of the first recorded update
    whose new commit contains it (its old commit must not), and, for a fix that
    arrived another way (a manual pull, a code-only deploy), the first HEAD reflog
    move onto it (``_reflog_move``). Every process that could load fixed code, a
    server boot or a memory MCP server started from disk, started after that.
    With neither there is no cutoff. A manual pull, a manual revert, then update.sh
    is caught by the reflog, which records both moves. The migration's first run must not precede the
    answer (else the fix ran earlier), and the last update before that first run
    bounds it too. Commits are resolved in the object store only
    (``resolve_commit``). Every update whose commits resolve is read, whatever its
    time: one that began just before the merge can still fetch it. An update that
    began before the fix commit was made, and whose commit this clone lacks, is
    passed over; a later unresolvable one, or a time without an offset, gives no
    cutoff. Not detectable: an uncommitted local copy of the fix, removed before
    update.sh brought it. It moved no HEAD and left no row, so update.sh's later
    start is used and the cutoff falls after that copy's fixed code first ran.
    """
    from genesis.observability.snapshots.deploy_health import resolve_commit

    try:
        migration = db.execute(
            "SELECT started_at FROM data_migrations WHERE id = ?", (FIX_MIGRATION,)
        ).fetchone()
        updates = db.execute(
            "SELECT started_at, old_commit, new_commit FROM update_history"
        ).fetchall()
    except sqlite3.Error as exc:
        return None, f"cannot read the deploy history: {exc}"
    timed = [(_when(at, naive_is_utc=False), old, new) for at, old, new in updates]
    if any(at is None for at, _, _ in timed):
        return None, "an update_history start time has no readable offset"
    first_run = None
    if migration and migration[0]:
        first_run = _when(migration[0], naive_is_utc=False)
        if first_run is None:
            return None, f"{FIX_MIGRATION}'s first run has no readable offset"
    try:
        added = _git(
            repo, "log", "--diff-filter=A", "--format=%H", "HEAD", "--", FIX_MIGRATION_PATH
        )
        if not added.split():
            return None, f"no commit in this clone adds {FIX_MIGRATION_PATH}"
        fix = added.split()[-1]
        made = _when(_git(repo, "log", "-1", "--format=%cI", fix).strip(), naive_is_utc=False)
        delivered, missing = None, "no recorded update brought the fix"
        for at, old, new in sorted(timed, key=lambda u: u[0]):
            new_sha, why = resolve_commit(repo, new)
            if new_sha is None:
                if made is not None and at < made:
                    continue  # began before the fix was made, and this clone lacks its commit
                return None, f"update at {at.isoformat()}: {why}"
            if not _contains(repo, new_sha, fix):
                continue
            old_sha, why = resolve_commit(repo, old)
            if old_sha is None:
                return None, f"update at {at.isoformat()}: {why}"
            if _contains(repo, old_sha, fix):
                missing = f"the fix was on disk before the update at {at.isoformat()}"
            else:
                delivered = at
            break
    except GitReadError as exc:
        return None, f"cannot read the fix's history: {exc}"
    pulled, unread = _reflog_move(repo, fix, made)
    bounds = [
        (t, why)
        for t, why in ((delivered, "the start of the update that brought it"), (pulled, unread))
        if t
    ]
    if not bounds:
        return None, f"cannot date the fix ({fix[:9]}): {missing}; {unread}"
    arrived = min(t for t, _ in bounds)
    if first_run is not None:
        if first_run < arrived:
            return None, f"{FIX_MIGRATION} ran before any record of the fix arriving"
        earlier = [at for at, _, _ in timed if at <= first_run]
        if earlier:
            bounds.append((max(earlier), "the last update before its migration ran"))
    cutoff, why = min(bounds, key=lambda b: b[0])
    return cutoff.astimezone(UTC), f"the fix ({fix[:9]}) reached disk: {why}"


def _segment_bounds(text: str, span: Span) -> Span:
    start = text.rfind("/", 0, span[0]) + 1
    end = text.find("/", span[1])
    return start, len(text) if end == -1 else end


def _aligned(hay: str, needle: str) -> Iterable[int]:
    """Offsets where ``needle`` sits in ``hay`` (any case) on whole ``/``-segments."""
    low_hay, low_needle = hay.lower(), needle.lower()
    i = low_hay.find(low_needle)
    while i != -1:
        j = i + len(needle)
        if (i == 0 or hay[i - 1] == "/" or needle[0] == "/") and (
            j == len(hay) or hay[j] == "/" or needle[-1] == "/"
        ):
            yield i
        i = low_hay.find(low_needle, i + 1)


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


def _in_shape(token: str, s: int, e: int) -> bool:
    """A path or identifier occurrence: ``/`` or ``-`` before it, ``/`` after it,
    or ``-``, ``_``, ``.`` or ``:`` after it followed by a word character."""
    before = token[s - 1] if s else ""
    after = token[e : e + 1]
    follower = token[e + 1 : e + 2]
    return (
        before in ("/", "-")
        or after == "/"
        or (after in ("-", "_", ".", ":") and (follower.isalnum() or follower == "_"))
    )


def _prose_shaped(token: str, canonical: str) -> bool:
    """One letters-only word joined by ``-`` or ``/`` (``Claude Code-native``,
    ``MCP/Claude Code``): read as prose unless a source proves an identifier."""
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
) -> list[tuple[str, tuple[Span, ...]]]:
    """Every spelling of ``token`` the old rule turns back into ``token``."""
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
    proof, or the slot rule, but never prove one (files that discuss the alias rule)."""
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
            text = read_transcript(row.transcript_path, row.line_range)
            if text:
                found.append(("transcript", ReferenceSet(source_tokens(text), install=False)))
        found.append(("reference", references))
        if source is not None:
            found.append(("source", source))
        return found

    decisions = []
    for start, token, occs in tokens:
        cands = _originals(token, occs, spelled, aliases)
        prose = len(occs) == 1 and _prose_shaped(token, occs[0][2])
        restored = tier = reason = None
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


def read_source_messages(path: str, line_range: tuple[int, int]) -> str | None:
    """The user and assistant message text on lines ``line_range`` (inclusive,
    0-based, as the extractor stores them) of a transcript, parsed as
    ``util/jsonl`` parses it for extraction. Tool output, thinking, injected
    context records, ``<system-reminder>`` blocks and recall-tag lines are left
    out. None when the file is missing or no longer holds those lines."""
    start, end = line_range
    texts: list[str] = []
    last = -1
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for n, raw in enumerate(f):
                if n > end:
                    break
                last = n
                if n < start:
                    continue
                msg = _parse_transcript_line(raw, n)
                if msg is not None and msg.role in ("user", "assistant"):
                    kept = _REMINDER.sub("", msg.text).splitlines()
                    texts.append("\n".join(ln for ln in kept if not _RECALL_TAG.search(ln)))
    except OSError:
        return None
    return "\n".join(texts) if last >= end else None


def _git(repo: Path, *args: str, ok: tuple[int, ...] = (0,)) -> str:
    """stdout of a git read; raises GitReadError on any exit outside ``ok``.
    Bytes that are not UTF-8 decode as surrogates, so no path or line is lost."""
    try:
        result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=False)
    except OSError as exc:
        raise GitReadError(f"git {args[0]}: {exc}") from exc
    if result.returncode not in ok:
        err = result.stderr.decode("utf-8", "replace").strip()
        raise GitReadError(f"git {args[0]} exited {result.returncode}: {err[:300]}")
    return result.stdout.decode("utf-8", "surrogateescape")


def _ere(text: str) -> str:
    return re.sub(r"([.^$*+?()\[\]{}|\\])", r"\\\1", text)


def repo_source_tokens(
    repo: Path, aliases: dict[str, str], *, about_rule: bool = False
) -> list[str]:
    """Tokens in ``repo``'s committed text holding an alias followed by a joiner
    (``cc.invocation_failed``, ``cc-node-lockstep``), read at ``HEAD``, outside
    ``_NOT_SOURCE`` and outside every file that discusses the alias rule itself: one
    naming ``_RULE_SYMBOLS``, or quoting a canonical form in a path or identifier
    (``/Claude Code``, ``Claude Code-tmp``), whose tokens may be the rule's examples.
    With ``about_rule``, the tokens of those files only: they may veto, never prove."""
    keys = [alias for alias, canonical in aliases.items() if alias != canonical]
    if not keys:
        return []
    canon = "|".join(_ere(c) for c in {aliases[k] for k in keys})
    rule_text = "|".join([*map(_ere, _RULE_SYMBOLS), f"/({canon})", f"({canon})[-/._:][[:alnum:]]"])
    listed = _git(
        repo, "grep", "-I", "-l", "-z", "-E", rule_text, "HEAD", "--", ".", *_NOT_SOURCE, ok=(0, 1)
    )
    paths = [p.removeprefix("HEAD:") for p in listed.split("\0") if p]
    if about_rule and not paths:
        return []
    where = [f":(literal){p}" for p in paths] if about_rule else [".", *_NOT_SOURCE]
    skip = [] if about_rule else [f":(exclude,literal){p}" for p in paths]
    alts = "|".join(map(_ere, keys))
    pattern = rf"[[:alnum:]_.~@:+/-]*({alts})[-_.:/][[:alnum:]_.~@:+/-]*"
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
