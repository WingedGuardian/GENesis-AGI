"""Scoped credential scrubbing for stored text and reconstructed evidence.

The trusted checkout's stdlib-only shared scrubber and credential-label helper
are loaded from the same bytes. Missing or failing policy withholds text and
flags ``scrub_failed``. Recognized JSON is decoded before applying that policy;
unrecognized malformed encodings retain the shared plain-text policy. This is
credential scrubbing, not a guarantee that text contains no secrets or PII.
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from pathlib import Path

_PLACEHOLDER = "[scrub-error: content withheld]"


def _path() -> Path:
    from genesis.env import repo_root

    repo = Path(os.environ.get("GENESIS_REPO", repo_root()))
    return repo / "scripts" / "hooks" / "secret_scrub.py"


def _load():
    """Load the scrubber from ONE read of its bytes and hash those same bytes, so
    the stamp always describes the code actually in use (re-audit SF-5)."""
    import hashlib

    path = _path()
    try:
        src = path.read_bytes()
        namespace: dict = {"__name__": "_ta_secret_scrub", "__file__": str(path)}
        exec(compile(src, str(path), "exec"), namespace)  # noqa: S102 - trusted local Genesis file
        return (
            namespace["scrub"],
            namespace["credential_label_kind"],
            hashlib.sha256(src).hexdigest()[:12],
        )
    except Exception:  # noqa: BLE001 - any failure means: do not store text
        return None, None, None


_scrub, _label_kind, _VERSION = _load()
_ADAPTER_VERSION = "scoped-json-7"


def version() -> str | None:
    """Content hash of the loaded scrubber, stamped into every stored source so a
    scrubber upgrade re-scrubs stored text on the next ingest (review SF-2)."""
    return f"{_VERSION}:{_ADAPTER_VERSION}" if _VERSION else None


def available() -> bool:
    return _scrub is not None


def _object_pairs():
    duplicates = [False]

    def pairs(items):
        out = {}
        for key, value in items:
            if key in out:
                duplicates[0] = True
            out[key] = value
        return out

    return pairs, duplicates


def load_json(raw):
    """Decode JSON and report duplicate keys anywhere in its object population."""
    pairs, duplicates = _object_pairs()
    return json.loads(raw, object_pairs_hook=pairs), duplicates[0]


def scrub_prose(text: str | None) -> tuple[str | None, bool]:
    """The shared plain-text credential policy alone, with no JSON decoding.

    ``scrub_text`` decodes every bracket or quote it meets as possible JSON and
    withholds the whole text after 64 of them, which ordinary markdown and web
    pages exceed (the inbox second opinion, #2802). This applies the same
    redaction to the text as written. Missing or failing policy withholds.
    """
    if not text:
        return text, False
    if _scrub is None or _label_kind is None:
        return None, True
    try:
        out = _scrub(text)
        if out is None or out == _PLACEHOLDER:
            return None, True
        # scrub_json redacts a member by its key's name; without JSON decoding,
        # do the same to quoted members as written (escaped ones included).
        out = _PROSE_MEMBER_RE.sub(_redact_member, out)
        # Signed and token-bearing URL query values (a presigned link pasted
        # into a note): the address stays, the signature goes.
        out = _SIGNED_QUERY_RE.sub(r"\g<name>[REDACTED]", out)
        # JSON decoding turns an escaped line break into a real one, and a
        # label right after it is then a label. Read as written, it is glued to
        # the escape's letter and the policy cannot see it: withhold the text
        # when decoding the escapes would let the policy find something.
        decoded = out
        for escape, char in (("\\n", "\n"), ("\\t", "\t"), ("\\r", "\r"),
                             ("\\f", "\f"), ("\\b", "\b"), ("\\v", "\v")):
            decoded = decoded.replace(escape, char)
        if decoded != out and _scrub(decoded) != decoded:
            return None, True
    except Exception:  # noqa: BLE001 - any failure means: do not send text
        return None, True
    return out, False


_SIGNED_QUERY_RE = re.compile(
    r"(?P<name>[?&](?:x-amz-signature|x-amz-credential|x-amz-security-token|"
    r"x-goog-signature|x-goog-credential|sig|signature|token|access_token|"
    r"id_token|refresh_token|auth|apikey|api_key|key|code|session|sid)=)"
    r"[^&\s#\"'<>)]+",
    re.IGNORECASE,
)
_PROSE_MEMBER_RE = re.compile(
    r"(?P<q>\\?[\"'])(?P<key>[^\"'\\\r\n]{1,512})(?P=q)[ \t]*:[ \t]*"
    r"(?P<value>\\?[\"'][^\"'\r\n]*?\\?[\"']|[^\s,}\]]+)"
)


def _redact_member(match) -> str:
    if _label_kind(match.group("key")) is None:
        return match.group(0)
    return match.group(0)[: match.start("value") - match.start()] + "[REDACTED]"


def scrub_text(text: str | None) -> tuple[str | None, bool]:
    """Scoped JSON/credential scrubbing; unrecognized malformed encodings remain.

    Recognized malformed objects/members, duplicate keys and exhausted budgets
    are withheld. Ordinary shell quoting and unrecognized malformed arrays or
    scalars retain the shared plain-text policy.
    """
    return _scrub_text(text, 0, [64])


def _scrub_text(text, depth, budget):
    if not text:
        return text, False
    if _scrub is None or _label_kind is None or depth > 64:
        return None, True
    try:
        pieces = []
        cursor = 0
        while cursor < len(text):
            match = re.search(r'[\{\["]', text[cursor:])
            if match is None:
                pieces.append(text[cursor:])
                break
            start = cursor + match.start()
            budget[0] -= 1
            if budget[0] < 0:
                return None, True
            pairs, duplicates = _object_pairs()
            try:
                value, end = json.JSONDecoder(object_pairs_hook=pairs).raw_decode(text, start)
            except ValueError:
                if text[start] == "{" and re.match(r'\{[ \t\r\n]*"', text[start:]):
                    return None, True
                pieces.append(text[cursor : start + 1])
                cursor = start + 1
                continue
            if duplicates[0]:
                return None, True
            # A detached quoted member cannot safely represent a full object.
            if isinstance(value, str) and re.match(r"[ \t\r\n]*:", text[end:]):
                return None, True
            clean, failed = scrub_json(value, _depth=depth + 1, _budget=budget)
            if failed:
                return None, True
            replacement = text[start:end] if json.loads(clean) == value else clean
            sensitive = _scrub(replacement)
            if not isinstance(sensitive, str) or sensitive == _PLACEHOLDER:
                return None, True
            protected = replacement != text[start:end] or sensitive != replacement
            pieces.extend(
                (
                    text[cursor:start],
                    (replacement, isinstance(value, str), text[start:end])
                    if protected
                    else replacement,
                )
            )
            cursor = end
        out = _scrub_spans(text, pieces)
        return (None, True) if not isinstance(out, str) or out == _PLACEHOLDER else (out, False)
    except Exception:  # noqa: BLE001 - no raw fallback after sanitizer failure
        return None, True


def _scrub_spans(text, pieces):
    """Apply prose policy without exposing sanitized JSON delimiters to regexes.

    A private-use prefix has more occurrences of its anchor than the entire
    input, so neither literal data nor control removal can manufacture it.
    Prefer an absent anchor; if all 6,400 BMP private-use characters occur,
    choosing the least frequent bounds expansion across the 64-span budget.
    """
    protected = any(isinstance(piece, tuple) for piece in pieces)
    if not protected:
        return _scrub("".join(pieces))
    counts = Counter(char for char in text if "\ue000" <= char <= "\uf8ff")
    anchor = next(
        (chr(code) for code in range(0xE000, 0xF900) if chr(code) not in counts),
        None,
    )
    if anchor is None:
        anchor = min(counts, key=counts.get)
    prefix = anchor * max(6, counts[anchor] + 1)
    rendered, replacements = [], []
    for index, piece in enumerate(pieces):
        if isinstance(piece, tuple):
            replacement, quoted, _original = piece
            marker = f"{prefix}{index}{anchor}"
            if quoted:
                marker = f'"{marker}"'
            rendered.append(marker)
            replacements.append((marker, replacement, _original))
        else:
            rendered.append(piece)
    rendered = "".join(rendered)
    out = _scrub(rendered)
    if not isinstance(out, str) or out == _PLACEHOLDER:
        raise ValueError("shared scrubber failed")
    out = _scrub_span_boundaries(out, [(m, o) for m, _r, o in replacements], rendered, text)
    for marker, replacement, _original in replacements:
        out = out.replace(marker, replacement)
    if prefix in out or out.count(anchor) > counts[anchor]:
        raise ValueError("protected JSON marker altered")
    return out


#: How much of a protected span's ORIGINAL text the boundary probe keeps: enough
#: for a credential label, its quotes and escapes.
_BOUNDARY_TAIL = 64
#: The separators main's label arms read after a label and its closing quote.
_BOUNDARY_SEPARATOR = re.compile(r"[ \t]*[:=]")
#: The widest gap a label arm reads between a label's closing quote and its
#: separator: the shared scrubber's quoted-key arm (``[ \t\r\n]{0,256}[:=]``).
_QUOTED_KEY_SEPARATOR = re.compile(r"[ \t\r\n]{0,256}[:=]")


def _scrub_span_boundaries(out, markers, rendered, text):
    """Redact a value that follows a protected span and a separator on its line.

    ``out`` is the prose pass's output with the span markers still in place;
    ``markers`` is ``(marker, original span text)`` per protected span, and
    ``rendered`` is the prose pass's input. The marker hid any credential label
    that ENDS its span ('"... cookie"=VALUE') from the arm that would redact
    VALUE. Probe the span's original tail plus the rest of its line (up to the
    next marker) and keep the probe's redaction of that trailing text. This runs
    AFTER the prose pass and only removes text from its output, so it can add
    redaction and never take any away. When the probe's output cannot be split
    at the span boundary, the trailing text is withheld.

    A marker the prose pass swallowed (an arm took it as another label's value)
    has no place in ``out`` to split at. So the policy itself decides: if the
    span's original tail changes how the rest of ``rendered`` up to the next
    marker is scrubbed, a label in the span owns text there, and the whole text
    is withheld (#5164). No separator is modelled here: the quoted-key arm, for
    one, accepts line breaks before its ``=``. Otherwise the span needs no probe.
    With no marker left, the prose output is stored when it equals the plain
    policy's output for the raw text (#4641), and withheld otherwise: the plain
    policy can reach across a swallowed span in ways no local probe sees.
    ``text`` is that raw text. Windows are disjoint, so the cost is linear.
    """
    starts = sorted(rendered.find(marker) for marker, _original in markers)
    found = []
    for marker, original in markers:
        at = out.find(marker)
        if at >= 0:
            found.append((at, marker, original))
            continue
        start = rendered.find(marker) + len(marker)
        stop = next((s for s in starts if s >= start), len(rendered))
        if _tail_owns(original[-_BOUNDARY_TAIL:], rendered[start:stop]):
            raise ValueError("a swallowed span's label owns text after it")
    if not found:
        # Nothing of the protected spans is left, so the protection bought
        # nothing: store only what the plain policy stores for the raw text.
        if out != _scrub(text):
            raise ValueError("every span was swallowed and the output is not the plain policy's")
        return out
    found.sort()
    ends = [at for at, _, _ in found[1:]] + [len(out)]
    for (at, marker, original), stop in reversed(list(zip(found, ends, strict=True))):
        start = at + len(marker)
        tail = original[-_BOUNDARY_TAIL:]
        newline = out.find("\n", start, stop)
        end = stop if newline < 0 else newline
        kept = _probe_line(tail, out[start:end])
        if kept is not None:
            out = out[:start] + kept + out[end:]
            stop += len(kept) - (end - start)
        # The line probe reads one separator form on one line; the quoted-key arm
        # accepts line breaks before its `=` (#5168). When such a separator
        # follows the span, the policy decides for the rest of the window. A
        # window that starts any other way holds no value for a label ending the
        # span, only a value that began inside it and was scrubbed there.
        window = out[start:stop]
        if _QUOTED_KEY_SEPARATOR.match(window) and _tail_owns(tail, window):
            raise ValueError("a span's label owns text past its line")
    return out


def _probe_line(tail, window):
    """The redacted form of ``window`` when the span's ``tail`` owns a value on
    it after a separator, or None when it owns none."""
    if not _BOUNDARY_SEPARATOR.match(window):
        return None
    probed = _scrub(tail + window)
    if not isinstance(probed, str) or probed == _PLACEHOLDER:
        raise ValueError("shared scrubber failed")
    if probed == tail + window:
        return None
    head = next(
        (h for h in (tail, _scrub(tail)) if isinstance(h, str) and probed.startswith(h)),
        None,
    )
    kept = probed[len(head) :] if head is not None else None
    if kept is None or not _is_subsequence(kept.replace("[REDACTED]", ""), window):
        kept = "[REDACTED]"
    return kept


def _tail_owns(tail, window):
    """Whether a span's original ``tail`` changes how the policy scrubs the text
    after it: then a label in the span owns some of that text."""
    alone = _scrub(window)
    probed = _scrub(tail + window)
    if not (isinstance(alone, str) and isinstance(probed, str)) or _PLACEHOLDER in (
        alone,
        probed,
    ):
        raise ValueError("shared scrubber failed")
    return not probed.endswith(alone)


def _is_subsequence(needle, haystack):
    """True when every character of ``needle`` appears in ``haystack`` in order:
    the kept text came from the window, never from the span's original."""
    chars = iter(haystack)
    return all(char in chars for char in needle)


_IDENTITY_ROOT = frozenset({"uuid", "parentUuid", "sessionId", "agentId", "requestId"})


def _identity_path(path, block_type):
    return (
        len(path) == 1
        and path[0] in _IDENTITY_ROOT
        or path == ("message", "id")
        or len(path) == 4
        and path[:2] == ("message", "content")
        and isinstance(path[2], int)
        and (block_type, path[3]) in (("tool_use", "id"), ("tool_result", "tool_use_id"))
        or path == ("attachment", "toolUseID")
    )


def scrub_json(value, *, preserve_identity=False, _depth=0, _budget=None):
    """Scrub decoded JSON before serialization; preserve only transcript ID paths.

    Credential labels use the helper loaded from the same bytes as the scrubber.
    """
    if _scrub is None or _label_kind is None or _depth > 64:
        return None, True
    failed = False
    budget = [64] if _budget is None else _budget

    def walk(item, path=(), depth=_depth, block_type=None):
        nonlocal failed
        if depth > 64:
            failed = True
            return None
        if preserve_identity and _identity_path(path, block_type) and isinstance(item, str):
            return item
        if isinstance(item, dict):
            out = {}
            for key, child in item.items():
                clean_key, error = _scrub_text(key, depth + 1, budget)
                failed |= error
                if clean_key in out:
                    failed = True
                out[clean_key] = (
                    "[REDACTED]"
                    if _label_kind(key) is not None
                    else walk(child, (*path, key), depth + 1, item.get("type"))
                )
            return out
        if isinstance(item, list):
            return [walk(child, (*path, index), depth + 1) for index, child in enumerate(item)]
        if isinstance(item, str):
            clean, error = _scrub_text(item, depth + 1, budget)
            failed |= error
            return clean
        return item

    try:
        clean = walk(value)
        return (None, True) if failed else (json.dumps(clean, ensure_ascii=True), False)
    except Exception:  # noqa: BLE001 - never return raw structured content on failure
        return None, True
