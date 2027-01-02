"""The text of one fetched page, read from a ``web_fetch`` result or error row."""

from __future__ import annotations

from typing import NamedTuple

from genesis.security.sanitizer import strip_boundary_markers

# How ``page_text`` reads each field of a result or error row. Every name in
# ``web_tools._KNOWN_FIELDS`` is in exactly one group (a test holds that), so a field
# added to a result is classed here before it ships.
_PAGE_TEXT_FIELDS = ("title", "author", "description", "content", "text")
_VIDEO_TEXT_FIELDS = ("video_transcript",)
_ERROR_TEXT_FIELDS = (
    ("error", "Page error"),
    ("video_error", "Video captions error"),
    ("youtube_error", "Video transcript error"),
)
_NOT_PAGE_TEXT = frozenset(
    {
        "backend_tried",
        "backend_used",
        "caption",
        "cost_usd",
        "errors",
        "fallback_used",
        "final_url",
        "image_links",
        "key",
        "kind",
        "language",
        "latency_ms",
        "links",
        "provenance",
        "results",
        "soft_block",
        "status_code",
        "tls_verified",
        "total_chars",
        "truncated",
        "url",
        "video_caption",
        "video_tls_verified",
        "video_transcript_total_chars",
        "video_transcript_truncated",
    }
)
# ``unrecognized_fields`` (keys no backend is known to send) is read by nothing here.


class PageText(NamedTuple):
    text: str | None  # None: nothing of the page or its video was read
    note: str  # why nothing was read, or what kind of partial read this is
    clipped: bool
    errors: tuple[str, ...]  # one labelled line per error the row carries


def page_text(entry: dict, max_chars: int, *, failed: bool = False) -> PageText:
    """One ``fetch_pages`` result or ``errors[]`` row as the text of its page.

    A page that failed (an HTTP error status, or an error with no page text,
    which is every ``errors[]`` row) contributes no page field: a 403 body or
    a bot challenge is not the source. Captions read for its video are kept,
    since ``_linkedin_post`` and ``_overlay_video_batch`` put them on the
    failed row on purpose; pass ``failed=True`` for an ``errors[]`` row, which
    is a failure whatever else it carries. ``note`` is fixed wording plus a
    three-digit status. The error lines together are clipped at ``max_chars``
    like the text, and ``clipped`` says so.
    """

    def get(key: str) -> str:
        # Fields arrive wrapped in boundary markers: judge emptiness inside them.
        return strip_boundary_markers(str(entry.get(key) or "")).strip()

    def joined(keys) -> str:
        return "\n".join(v for v in map(get, keys) if v)

    status = entry.get("status_code")
    http = isinstance(status, int) and not isinstance(status, bool) and 400 <= status <= 599
    page = joined(_PAGE_TEXT_FIELDS)
    failed = failed or (bool(entry.get("error")) and (http or not page))
    why = f"HTTP {status}" if http else "failed"
    video = joined(_VIDEO_TEXT_FIELDS)
    text = video if failed else "\n".join(p for p in (page, video) if p)
    said = "\n".join(f"{label}: {v}" for key, label in _ERROR_TEXT_FIELDS if (v := get(key)))
    cut = len(said) > max_chars
    errors = tuple(said[:max_chars].splitlines())
    if not text:
        return PageText(None, why, cut, errors)
    clipped = cut or bool(
        entry.get("video_transcript_truncated") or (not failed and entry.get("truncated"))
    )
    if len(text) > max_chars:
        text, clipped = text[:max_chars], True
    return PageText(text, f"video captions only; page {why}" if failed else "", clipped, errors)
