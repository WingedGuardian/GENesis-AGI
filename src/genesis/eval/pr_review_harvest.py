"""Harvest merged-PR review findings into observations (dev-quality component g).

Pulls the last N merged PRs via the gh CLI, collects the review findings the
bots left on them, parses a severity per finding, and upserts one observation
per PR (deterministic id → idempotent re-harvest). The weekly ``dev_quality``
J-9 dimension reads these rows.

HARD-WON PRODUCTION LESSON — where the findings actually live: the Codex
review bot posts its findings as INLINE review comments, which only
``gh api repos/<owner>/<repo>/pulls/N/comments`` returns.
``gh pr view --json reviews,comments`` MISSES them entirely (``comments`` is
issue-level conversation, ``reviews`` carries only the top-level review
bodies). Do not "simplify" this back to ``gh pr view``.

The ``/reviews`` endpoint is still queried separately: the structural review
bot posts reviews with state COMMENTED, so the per-PR review count is a
distinct coverage signal from the finding count.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from genesis.db.crud import observations as obs_crud

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    import aiosqlite

    Runner = Callable[[list[str]], Awaitable[tuple[int, str, str]]]

logger = logging.getLogger(__name__)

# 30s per gh call: each is one GitHub API round-trip (network-bound, normally
# <2s). A hung call must not stall the weekly learning-scheduler job; the
# total run is bounded by ~2 calls per PR x the PR limit, so worst case stays
# well under the scheduler's misfire grace.
_GH_TIMEOUT_S = 30

# 90 days: long enough to cover any J-9 lookback window, short enough that
# re-harvested rows don't accumulate forever if a repo goes quiet.
_EXPIRES_DAYS = 90

# Severity vocab, lenient + case-insensitive. P1/P2/P3 (bare or bracketed —
# ``\b`` treats ``[``/``]`` as boundaries) map to the same canonical buckets
# as the spelled-out labels. A comment matching neither is ``unlabeled`` —
# an honest bucket, never a guess.
_P_LEVEL_RE = re.compile(r"\bP([123])\b", re.IGNORECASE)
_WORD_LEVEL_RE = re.compile(r"\b(BLOCKER|SHOULD-FIX|NOTE)\b", re.IGNORECASE)
_P_TO_BUCKET = {"1": "blocker", "2": "should_fix", "3": "note"}
_WORD_TO_BUCKET = {"blocker": "blocker", "should-fix": "should_fix", "note": "note"}

# CodeRabbit/Devin severity. The authoritative readers live in
# ``scripts/review_findings.py`` (``cr_severity`` / ``devin_finding``), which a
# ``src/`` module cannot import — scripts/ is not part of the installed
# package — so the two small readers below mirror them exactly: a CodeRabbit
# header is the FIRST non-blank line (marker comment skipped) and must parse
# as complete italic/bold fields end to end; a lone bold span is a finding
# TITLE, never a header. Searching the whole body for any ``**…**`` span made
# a later ``**Example**`` line swallow a ``[P1]`` body and report it
# ``unlabeled`` (and read only ``Potential issue``, the field before the
# severity field, on a normal header).
# - Devin markers: 🔴/🟥=floor (blocker), 🟡/🟨=minor (note), 🔍=analysis (unlabeled)
_CR_SEVERITIES = frozenset({"critical", "major", "minor", "trivial", "info"})
_CR_SEVERITY_TO_BUCKET = {
    "critical": "blocker", "major": "should_fix",
    "minor": "note", "trivial": "note", "info": "note",
}
_CR_FIELD_RE = re.compile(r"^(?:_([^_\n]{1,64})_|\*\*([^*\n]{1,64})\*\*)$")
_CR_PICTURE_RE = re.compile(r"<picture.*?</picture>|<img[^>]*>")
_CR_MIDDLE_DOT = "\u00b7"
_DEVIN_MARKERS: dict[str, str] = {
    "🔴": "blocker",   # severe bug
    "🟥": "blocker",   # critical security
    "🟡": "note",      # non-severe bug
    "🟨": "note",      # security warning
    "🔍": "unlabeled", # informational — asserts no defect
}

SEVERITY_BUCKETS = ("blocker", "should_fix", "note", "unlabeled")


async def _default_runner(argv: list[str]) -> tuple[int, str, str]:
    """Run a gh CLI command, returning (returncode, stdout, stderr)."""
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(), timeout=_GH_TIMEOUT_S,
        )
    except TimeoutError:
        proc.kill()
        with contextlib.suppress(Exception):
            await proc.communicate()
        return 124, "", f"timed out after {_GH_TIMEOUT_S}s: {' '.join(argv)}"
    return proc.returncode or 0, stdout.decode(errors="replace"), stderr.decode(errors="replace")


def _cr_field_chunks(line: str) -> list[str]:
    """Header fields of *line*, icons removed (``review_findings`` shape)."""
    line = _CR_PICTURE_RE.sub("", line)
    if "|" in line:
        return line.split("|")
    chunks = line.split(_CR_MIDDLE_DOT)
    return chunks if len(chunks) >= 3 else [line]


def _cr_header_fields(line: str) -> list[str] | None:
    """Field texts when *line* is entirely complete italic/bold spans, else None.

    A bold field counts only with a separator: CodeRabbit's finding title is a
    lone bold line, and reading it as a one-field header would make every
    title an unreadable header.
    """
    chunks = _cr_field_chunks(line)
    fields: list[str] = []
    for chunk in chunks:
        m = _CR_FIELD_RE.match(chunk.strip())
        if m is None or (m.group(2) is not None and len(chunks) < 2):
            return None
        fields.append(m.group(1) if m.group(1) is not None else m.group(2))
    return fields


def _cr_header_shaped(line: str) -> bool:
    """Whether *line* looks like an attempted header (fields + separator)."""
    chunks = _cr_field_chunks(line)
    if len(chunks) < 2:
        return False
    stripped = _CR_PICTURE_RE.sub("", line)
    if len(stripped) > 2 and stripped.startswith("_") and stripped.endswith("_"):
        return True
    m = _CR_FIELD_RE.match(chunks[0].strip())
    return stripped.endswith("**") and m is not None and m.group(2) is not None


def _cr_severity(body: str) -> tuple[str | None, bool]:
    """(level, header_seen) from the first non-blank line, per ``cr_severity``.

    ``header_seen`` with no level means a CodeRabbit header this reader could
    not adjudicate — consumed as ``unlabeled``. No header at all falls
    through to the P-level/word parsers, so a ``[P1]`` body is never
    downgraded by a later ``**Example**`` span.
    """
    for line in (body or "").split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        if (
            stripped.startswith("<!-- coderabbit-")
            and stripped.endswith("-->")
            and stripped.find("-->", 4) == len(stripped) - 3
        ):
            continue  # CodeRabbit's own marker comment ahead of the header
        fields = _cr_header_fields(stripped)
        if fields is None:
            return None, _cr_header_shaped(stripped)
        hits = [
            words[-1].casefold()
            for text in fields
            if (words := text.split()) and words[-1].casefold() in _CR_SEVERITIES
        ]
        if hits and len(set(hits)) == 1:
            return hits[0], True
        return None, True
    return None, False


def _devin_bucket(body: str) -> str | None:
    """Bucket from a Devin comment, or None when the body is not Devin-shaped.

    The severity emoji is the first token AFTER the closing ``-->`` of the
    metadata tag (whose JSON carries ``id``/``kind``, never a ``marker``
    key), mirroring ``review_findings.devin_finding``.
    """
    text = (body or "").lstrip()
    prefix = "<!-- devin-review-comment "
    if not text.startswith(prefix):
        return None
    end = text.find("-->", len(prefix))
    if end < 0:
        return "unlabeled"
    try:
        meta = json.loads(text[len(prefix):end])
    except Exception:
        meta = None
    if not (isinstance(meta, dict) and isinstance(meta.get("id"), str) and meta["id"]):
        return "unlabeled"  # unreadable metadata is drift, never a guess
    rest = text[end + 3:].split(None, 1)
    marker = rest[0] if rest else ""
    return _DEVIN_MARKERS.get(marker, "unlabeled")


def parse_severity(body: str) -> str:
    """Map a review-comment body to a canonical severity bucket."""
    # 1. CodeRabbit: only a complete header on the first line is consumed.
    level, header_seen = _cr_severity(body or "")
    if level is not None:
        return _CR_SEVERITY_TO_BUCKET[level]
    if header_seen:
        return "unlabeled"

    # 2. Devin marker after its metadata tag.
    bucket = _devin_bucket(body or "")
    if bucket is not None:
        return bucket

    # 3. Original P-level and word-level checks
    m = _P_LEVEL_RE.search(body or "")
    if m:
        return _P_TO_BUCKET[m.group(1)]
    m = _WORD_LEVEL_RE.search(body or "")
    if m:
        return _WORD_TO_BUCKET[m.group(1).lower()]
    return "unlabeled"


def _parse_concat_json(text: str) -> list[dict]:
    """Parse gh output that may be several concatenated JSON documents.

    ``gh api --paginate`` on an array endpoint emits one JSON array PER PAGE,
    back to back — the combined output is not a single valid document.
    raw_decode walks the stream and flattens the arrays.
    """
    decoder = json.JSONDecoder()
    items: list[dict] = []
    idx = 0
    length = len(text)
    while idx < length:
        while idx < length and text[idx].isspace():
            idx += 1
        if idx >= length:
            break
        value, idx = decoder.raw_decode(text, idx)
        if isinstance(value, list):
            items.extend(v for v in value if isinstance(v, dict))
        elif isinstance(value, dict):
            items.append(value)
    return items


async def _harvest_one_pr(
    db: aiosqlite.Connection, runner: Runner, repo: str, pr: dict, now: datetime,
) -> dict:
    """Fetch findings + review count for one PR and upsert its observation.

    Returns {"findings": [...], "review_count": int}. Raises on gh failure —
    the caller logs and skips (one bad PR must not kill the harvest).
    """
    number = int(pr["number"])

    rc, out, err = await runner(
        ["gh", "api", f"repos/{repo}/pulls/{number}/comments", "--paginate"],
    )
    if rc != 0:
        raise RuntimeError(f"inline-comments fetch failed (rc={rc}): {err.strip()}")
    comments = _parse_concat_json(out)

    rc, out, err = await runner(
        ["gh", "api", f"repos/{repo}/pulls/{number}/reviews", "--paginate"],
    )
    if rc != 0:
        raise RuntimeError(f"reviews fetch failed (rc={rc}): {err.strip()}")
    review_count = len(_parse_concat_json(out))

    findings = []
    for c in comments:  # one finding per inline review comment
        body = c.get("body") or ""
        findings.append({
            "severity": parse_severity(body),
            "author": (c.get("user") or {}).get("login"),
            "path": c.get("path"),
            "excerpt": " ".join(body.split())[:120],
        })

    content = json.dumps({
        "pr": number,
        "title": pr.get("title"),
        "merged_at": pr.get("mergedAt"),
        "review_count": review_count,
        "findings": findings,
    })
    # Deterministic id → the weekly re-harvest of a still-in-window PR
    # updates its row in place instead of duplicating it. Repo-scoped so a
    # repo rename/switch can never silently upsert PR #N of one repo over
    # PR #N of another.
    await obs_crud.upsert(
        db,
        id=f"prrev-{repo.replace('/', '-')}-{number}",
        source="recon",
        type="pr_review_findings",
        category="pr_review_findings",
        content=content,
        priority="low",
        created_at=now.isoformat(),
        # Explicit (not auto-TTL): the retention contract is this module's,
        # not the observation-type table's default.
        expires_at=(now + timedelta(days=_EXPIRES_DAYS)).isoformat(),
    )
    return {"findings": findings, "review_count": review_count}


async def harvest_pr_review_findings(
    db: aiosqlite.Connection,
    *,
    repo: str | None = None,
    lookback_days: int = 30,
    limit: int = 50,
    runner: Runner | None = None,
) -> dict[str, Any]:
    """Harvest review findings for recently merged PRs into observations.

    ``runner`` is an injectable ``async (argv) -> (rc, stdout, stderr)``
    subprocess callable (tests pass a fake); defaults to the gh CLI.

    Returns a summary dict {repo, prs_seen, findings_total, by_severity,
    errors}. A failed repo-resolve or PR-list returns {"error": ...} without
    raising; per-PR failures are logged, recorded in ``errors``, and skipped.
    """
    run = runner or _default_runner
    now = datetime.now(UTC)

    if repo is None:
        rc, out, err = await run(
            ["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"],
        )
        repo = out.strip()
        if rc != 0 or not repo:
            return {"error": f"repo resolve failed (rc={rc}): {err.strip()}"}

    merged_since = (now - timedelta(days=lookback_days)).date().isoformat()
    rc, out, err = await run([
        "gh", "pr", "list",
        "--repo", repo,
        "--state", "merged",
        "--search", f"merged:>={merged_since}",
        "--json", "number,mergedAt,title",
        "--limit", str(limit),
    ])
    if rc != 0:
        return {"error": f"pr list failed (rc={rc}): {err.strip()}"}
    try:
        prs = json.loads(out)
    except json.JSONDecodeError as exc:
        return {"error": f"pr list returned invalid JSON: {exc}"}

    findings_total = 0
    by_severity = dict.fromkeys(SEVERITY_BUCKETS, 0)
    errors: list[str] = []
    for pr in prs:
        try:
            result = await _harvest_one_pr(db, run, repo, pr, now)
        except Exception as exc:
            # One bad PR (deleted branch, API 5xx, timeout) must not kill
            # the whole harvest — record and move on.
            msg = f"PR #{pr.get('number')}: {exc}"
            logger.warning("pr_review_harvest skipped %s", msg)
            errors.append(msg)
            continue
        for f in result["findings"]:
            findings_total += 1
            by_severity[f["severity"]] += 1

    summary = {
        "repo": repo,
        "prs_seen": len(prs),
        "findings_total": findings_total,
        "by_severity": by_severity,
        "errors": errors,
    }
    logger.info("pr_review_harvest: %s", summary)
    return summary
