"""The shared credential policy on text as written, for text that leaves.

``EgressScrub(bracket_budget=False)`` uses this (the inbox second opinion,
#2802). ``transcript_analytics.scrub.scrub_text`` decodes every bracket or quote
it meets as possible JSON and withholds the whole text after 64 of them, which
ordinary markdown and web pages exceed. This applies the same policy to the
text as written, plus three rules that decoding would otherwise supply. It
lives here, not beside ``scrub_text``, because that file's bytes are part of
the transcript store's extraction fingerprint.
"""

from __future__ import annotations

import hashlib
import logging
import re

logger = logging.getLogger(__name__)


def _load_structure():
    """The policy's bracket helpers, from a read of the same policy file whose
    hash must equal the one the transcript scrubber loaded (else None: the
    text is withheld, never scrubbed by two different policies)."""
    from genesis.transcript_analytics import scrub

    try:
        src = scrub._path().read_bytes()
        if hashlib.sha256(src).hexdigest()[:12] != scrub._VERSION:
            logger.warning(
                "prose scrub: the credential policy changed since it was loaded; "
                "redact-only egress withholds everything until a restart"
            )
            return None
        namespace: dict = {"__name__": "_egress_secret_scrub", "__file__": str(scrub._path())}
        exec(compile(src, str(scrub._path()), "exec"), namespace)  # noqa: S102 - trusted local Genesis file
        return namespace["_bracket_balance"], namespace["_structured_value_end"]
    except Exception:  # noqa: BLE001 - any failure means: do not send text
        return None


_STRUCTURE = _load_structure()


def available() -> bool:
    """False when the policy's bracket helpers could not be loaded."""
    return _STRUCTURE is not None


def scrub_prose(text: str | None) -> tuple[str | None, bool]:
    """``(scrubbed, failed)``; a missing or failing policy withholds."""
    out, status = scrub_prose_status(text)
    return out, status != "ok"


def scrub_prose_status(text: str | None) -> tuple[str | None, str]:
    """``(scrubbed, status)``. ``ok``: the text to send. ``withheld``: the policy
    ran and this text may not leave. ``error``: the policy is missing or failed,
    so it says nothing about this text."""
    from genesis.transcript_analytics import scrub

    if not text:
        return text, "ok"
    if scrub._scrub is None or scrub._label_kind is None or _STRUCTURE is None:
        return None, "error"
    try:
        out = scrub._scrub(text)
        if out is None or out == scrub._PLACEHOLDER:
            return None, "error"  # the policy returns its placeholder when it raises
        # scrub_json redacts a member by its key's name; without JSON decoding,
        # do the same to members as written (escaped ones included).
        out = _redact_members(out, scrub._label_kind)
        # Signed and token-bearing URL query values (a presigned link pasted
        # into a note): the address stays, the signature goes.
        out = _SIGNED_QUERY_RE.sub(r"\g<name>[REDACTED]", out)
        # JSON decoding turns an escaped line break into a real one, and a
        # label right after it is then a label. Read as written, it is glued to
        # the escape's letter and neither the policy nor the member rule can
        # see it: withhold the text when decoding would let either find one.
        decoded = out
        for escape, char in (
            ("\\n", "\n"),
            ("\\t", "\t"),
            ("\\r", "\r"),
            ("\\f", "\f"),
            ("\\b", "\b"),
            ("\\v", "\v"),
        ):
            decoded = decoded.replace(escape, char)
        if decoded != out:
            again = scrub._scrub(decoded)
            if again is None or again == scrub._PLACEHOLDER:
                return None, "error"
            if again != decoded or _redact_members(decoded, scrub._label_kind) != decoded:
                return None, "withheld"
    except Exception:  # noqa: BLE001 - any failure means: do not send text
        return None, "error"
    return out, "ok"


_SIGNED_QUERY_RE = re.compile(
    r"(?P<name>[?&](?:x-amz-signature|x-amz-credential|x-amz-security-token|"
    r"x-goog-signature|x-goog-credential|sig|signature|token|access_token|"
    r"id_token|refresh_token|auth|apikey|api_key|key|code|session|sid)=)"
    r"[^&\s#\"'<>)]+",
    re.IGNORECASE,
)
# A member key whose value _redact_members withholds: quoted (any quote, any
# escaping, an index bracket allowed: env["KEY"] = ...), or a bare identifier
# where code puts one (line start, or after { , ( [), or an env-shaped name
# (UPPER_CASE) anywhere after a space. Then : = or =>.
_PROSE_MEMBER_KEY_RE = re.compile(
    r"(?:\\{0,15}[\"'`](?P<key>[^\"'`\\\r\n]{1,512})\\{0,15}[\"'`]\]?"
    r"|(?:^|(?<=[{,(\[]))[ \t]*(?P<bare>[A-Za-z_][A-Za-z0-9_.-]{0,127})"
    r"|(?<=\s)(?P<env>[A-Z][A-Z0-9]*_[A-Z0-9_]{1,126}))"
    r"[ \t\r\n]{0,256}(?::|=>?)",
    re.MULTILINE,
)
# A markdown bold label, its colon inside or just after the bold
# (**API key:** v). A separate pass, so it only adds: a label it does not
# recognise never hides the text inside it from the rule above. Bounded and
# anchored on non-space ends, so a run of spaces cannot backtrack.
_BOLD_LABEL_RE = re.compile(
    r"\*\*[ \t]{0,8}(?P<md>[^*:\s](?:[^*:\r\n]{0,62}[^*:\s])?)"
    r"[ \t]{0,8}(?::[ \t]{0,8}\*\*|\*\*[ \t]{0,8}:)"
)
# The match stops at the separator, so a key on the next line (YAML nesting
# under an empty "parent:") is still found; the gap is skipped here instead.
_GAP = re.compile(r"[ \t]*")
_NEXT_LINE = re.compile(r"\r?\n[ \t]*(?=\S)")
_LINE_END = re.compile(r"[\r\n]|\Z")


def _redact_members(text: str, label_kind) -> str:
    """Withhold the value of every member whose key names a credential, the way
    the shared policy's quoted-key rule does: from its first character to the
    end of the line, and on until the brackets it opened balance. Quoting is
    not read: a value parsed as a string literal ended early on a quote of the
    other kind and let the rest leave (found by review, twice). Bold labels
    run as a second pass over the result."""
    return _redact_pass(
        _redact_pass(text, _PROSE_MEMBER_KEY_RE, label_kind), _BOLD_LABEL_RE, label_kind
    )


def _redact_pass(text: str, pattern: re.Pattern, label_kind) -> str:
    balance_of, structured_end = _STRUCTURE
    out: list[str] = []
    pos = at = 0
    while (m := pattern.search(text, at)) is not None:
        groups = m.groupdict()
        if groups.get("md"):
            label = groups["md"].strip(" \t`\"'\\")
        else:
            label = groups.get("key") or groups.get("bare") or groups.get("env")
        if not label or label_kind(label) is None:
            # A rejected candidate must not hide one that starts inside it
            # ("**Admin** login: **Password:** v"): try again one char on.
            at = m.start() + 1
            continue
        start = _GAP.match(text, m.end()).end()
        if start == len(text) or text[start] in "\r\n":
            # Nothing after the separator on this line. A quoted or code key
            # may put its value on the next line; a shell KEY= may not (its
            # next line was a closing code fence).
            nxt = None if groups.get("env") else _NEXT_LINE.match(text, start)
            if nxt is None:
                at = m.start() + 1
                continue
            start = nxt.end()
        end = _LINE_END.search(text, start).start()
        balance = balance_of(text[start:end])
        if balance > 0:
            end = structured_end(text, end, balance)
        out.append(text[pos:start])
        out.append("[REDACTED]")
        pos = at = max(end, m.start() + 1)
    out.append(text[pos:])
    return "".join(out)
