"""Scrubs for text that leaves this install for a model provider.

``EgressScrub.clean`` (moved unchanged from ``memory/ruling_judge.py``; the
ruling judge and the inbox second opinion use it, #2802): this install's known
secret values, the shared credential scrubber, location and email placeholders,
then a final scan; it returns the text to send, or None when it must not leave.

``scrub_for_egress`` / ``prepare_for_send`` (``LiteLLMDelegate.call`` uses them
for every call to a provider that may keep what it receives): the same
detectors without the bracket budget, plus phone numbers, SSNs, release
fingerprints and listed names as per-call placeholders that ``Restore`` puts
back in the answer. Nothing is decoded or stripped from what is sent.
"""

from __future__ import annotations

import bisect
import hashlib
import importlib.util
import logging
import re
import secrets
import time
from pathlib import Path
from typing import Any

from genesis.env import genesis_home

logger = logging.getLogger(__name__)


class EgressScrub:
    """One fail-closed scrub for every send and every model output (plan B1)."""

    def __init__(
        self,
        values: Any = None,
        scrub: Any = None,
        *,
        bracket_budget: bool = True,
    ) -> None:
        """``values`` and ``scrub`` replace the two loaders (tests only).

        ``bracket_budget=False`` redacts credentials with the shared
        plain-text policy (``prose_scrub.scrub_prose``) instead of
        ``scrub_text``, whose budget of 64 brackets and quotes per text
        withholds ordinary markdown and web pages (the inbox second opinion,
        #2802: 39 of 120 real evaluations withheld on their facts alone, 1 of
        120 this way). Every other stage and the final scans still run.
        """
        if scrub is None:
            from genesis.transcript_analytics import scrub
        if values is None:
            from genesis.env import repo_root

            path = repo_root() / "scripts" / "hooks" / "secret_values.py"
            spec = importlib.util.spec_from_file_location("_egress_scrub_secret_values", path)
            if spec is None or spec.loader is None:
                raise ImportError(str(path))
            values = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(values)
        self._values = values
        pairs = values._load()
        self._scrub = scrub
        self._bracket_budget = bracket_budget
        #: False means nothing may be sent this run: no known values, or no scrubber.
        self.ready = bool(pairs) and scrub.available()
        if not bracket_budget:
            from genesis.security import prose_scrub

            # Its bracket helpers come from a second read of the policy file;
            # a different file (a pull without a restart) withholds everything,
            # so say so here rather than as an ordinary outbound-scan skip.
            self.ready = self.ready and prose_scrub.available()
        names = "|".join(sorted({placeholder for _, placeholder in pairs}))
        # A change to any file of the egress chain re-checks withheld rows.
        mode = "" if bracket_budget else "|redact-only"
        self.stamp = _digest(f"{scrub.version()}|{names}|{_egress_sources(values)}{mode}")

    def clean(self, text: str) -> str | None:
        """``text`` scrubbed for sending, or None when it must not leave.

        Locations become placeholders; any other finding left after the scrub
        withholds the text (plan S5), so the row is stored ``skipped_secret``.
        """
        from genesis.security import prose_scrub
        from genesis.security.output_scanner import (
            LOCATION_FINDINGS,
            canonical_text,
            decoded_text,
            redact_credentials,
            redact_locations,
            scan_diagnostic_controls,
            scan_leaving,
            scan_outbound_normalised,
        )
        from genesis.security.sanitizer import strip_boundary_markers

        try:
            # Text that cannot be encoded can never be sent, and would break the
            # request body for every other item in it: refuse it here.
            text.encode("utf-8")
            # Nothing rewrites the text after the scrub: what is sent is exactly
            # what this returns.
            text = strip_boundary_markers(text)
            # Redaction can erase the prefix that marks a control-split secret.
            if scan_diagnostic_controls(text) - LOCATION_FINDINGS:
                return None
            # Known values first on the text as captured, then everything on its
            # canonical form: no escape, invisible or look-alike character is left
            # to split a location, so no redaction can stop part way through one.
            text = self._values.redact(text, partial=True)
            # An escaped invisible character becomes a real one only once decoded,
            # and deleting it would glue a secret to the word before it.
            if scan_diagnostic_controls(decoded_text(text)) - LOCATION_FINDINGS:
                return None
            text = canonical_text(text)
            # A deeper or split encoding changes again on a second pass: withhold.
            if canonical_text(text) != text:
                return None
            # Decoding can rebuild a marker ("&lt;...&gt;"): strip again.
            text = strip_boundary_markers(text)
            redacted = self._values.redact(text, partial=True)
            scrubbed, failed = (
                self._scrub.scrub_text(redacted)
                if self._bracket_budget
                else prose_scrub.scrub_prose(redacted)
            )
            if failed or scrubbed is None:
                return None
            if not self._bracket_budget:
                # Cut what the final scans would otherwise withhold the whole
                # text for (a code sample's api_key="..."), so a web page goes
                # out with the value gone rather than not at all.
                scrubbed = redact_credentials(scrubbed)[0]
            # The scrubber can re-encode what it rewrote (JSON with escaped
            # non-ASCII): anything that is no longer canonical is withheld.
            if canonical_text(scrubbed) != scrubbed:
                return None
            scrubbed = redact_locations(scrubbed)
            # Any credential finding, a location shape the table knows that is
            # still present, or an anchor it should have consumed withholds the text.
            if scan_outbound_normalised(scrubbed) or scan_leaving(scrubbed):
                return None
            return scrubbed
        except Exception as exc:  # the type only: a message could carry the text
            logger.warning("egress scrub failed (%s); text withheld", type(exc).__name__)
            return None


class ScrubFailed(Exception):
    """The scrub could not run, or left a credential, known value or card behind.

    ``cause`` names which, never the text. ``withheld`` is True when the scrub
    ran and the text itself may not leave (spec AM-20): the same text is
    withheld every time, so a caller may drop it rather than retry it."""

    def __init__(self, cause: str, *, withheld: bool = False) -> None:
        super().__init__(cause)
        self.cause = cause
        self.withheld = withheld


# Reversible classes (spec D20 d to j). Each value becomes a placeholder that is
# stable within one call and carries the call's random salt (D21).
_PHONE = re.compile(
    r"(?<![\w+])\+\d{8,15}(?!\d)"
    r"|(?<![\w(.-])\(\d{3}\) ?\d{3}-\d{4}(?![\w-])"
    r"|(?<![\w.-])\d{3}-\d{3}-\d{4}(?![\w-])"
    r"|(?<![\w.-])\d{3}\.\d{3}\.\d{4}(?![\w.])"
)
_SSN = re.compile(r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)")
#: The placeholder form of D21. A token of this form in a response that is not
#: one issued for the call is an altered placeholder (AM-5).
_PLACEHOLDER_FORM = re.compile(r"<(?:PATH|EMAIL|HOST|IP|PHONE|SSN|PRIVATE|NAME)_[a-z0-9]{3}_\d+>")
# A placeholder is held as a span of private-use characters while the remaining
# detectors run, so none of them can match inside one already issued. The
# characters are drawn per text from code points that text does not contain, so
# nothing in the input can forge or break a held span.
_SENTINEL_FIRST = 0xF0000
_SENTINEL_LAST = 0xFFFFD
_PASSES = 3
# A value holding these is not put back: spliced into a JSON answer it would
# break the string it lands in.
_UNSAFE_TO_RESTORE = re.compile(r'["\\\x00-\x1f]')
_LOCATION_CLASS = {
    "email": "EMAIL",
    "home_path": "PATH",
    "private_host": "HOST",
    "private_ip": "IP",
}
_DETECTOR_CLASS = {"internal_file_path": "PATH", "rfc1918_ip": "IP", "localhost_port": "HOST"}
_NAMES_FILE = ("config", "SCRUB_NAMES.txt")
_FINGERPRINTS_FILE = "release-fingerprints.txt"
_file_cache: dict[Path, tuple[float, list[re.Pattern[str]]]] = {}
_values_module: Any = None


def _reversible_patterns() -> list[tuple[str, re.Pattern[str]]]:
    """Every reversible detector, in the order it runs."""
    from genesis.security.output_scanner import _DETECTORS, _LEAVING_LOCATIONS

    patterns = [(_LOCATION_CLASS[name], p) for name, p in _LEAVING_LOCATIONS]
    patterns += [(cls, _DETECTORS[name]) for name, cls in _DETECTOR_CLASS.items()]
    patterns += [("PHONE", _PHONE), ("SSN", _SSN)]
    home = genesis_home()
    patterns += [("PRIVATE", p) for p in _file_patterns(home / _FINGERPRINTS_FILE, names=False)]
    patterns += [("NAME", p) for p in _file_patterns(home.joinpath(*_NAMES_FILE), names=True)]
    return patterns


def _file_patterns(path: Path, *, names: bool) -> list[re.Pattern[str]]:
    """The patterns in a user file, re-read when it changes. A missing file has
    none; one that exists but cannot be read fails the scrub (fail closed)."""
    try:
        mtime = path.stat().st_mtime
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise ScrubFailed(f"{path.name} unreadable") from exc
    cached = _file_cache.get(path)
    if cached and cached[0] == mtime:
        return cached[1]
    try:
        raw = path.read_text(encoding="utf-8", errors="surrogateescape")
    except OSError as exc:
        raise ScrubFailed(f"{path.name} unreadable") from exc
    patterns = []
    for line in raw.splitlines():
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        if names:
            # Whole word, case-insensitive (D23).
            patterns.append(re.compile(rf"(?i)(?<!\w){re.escape(entry)}(?!\w)"))
            continue
        # As contribution/sanitize reads the same file: a pattern, else literal text.
        try:
            patterns.append(re.compile(entry))
        except Exception:
            patterns.append(re.compile(re.escape(entry)))
    _file_cache[path] = (mtime, patterns)
    return patterns


def _known_values() -> Any:
    """The known-values loader EgressScrub uses (``scripts/hooks/secret_values.py``)."""
    global _values_module
    if _values_module is None:
        from genesis.env import repo_root

        path = repo_root() / "scripts" / "hooks" / "secret_values.py"
        spec = importlib.util.spec_from_file_location("_egress_scrub_secret_values", path)
        if spec is None or spec.loader is None:
            raise ImportError(str(path))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _values_module = module
    return _values_module


_values_stamp: tuple[float, int] | None = None


def _load_known_values(values: Any) -> None:
    """Load this install's secrets.env values, again whenever the file changes.

    The wrapper returns no values both when the file has none and when its
    loader failed; only the second is a scrub that cannot run (D25)."""
    global _values_stamp
    from genesis.env import secrets_path

    path = secrets_path()
    try:
        info = path.stat()
        stamp = (info.st_mtime, info.st_size)
    except FileNotFoundError:
        stamp = None
    except OSError as exc:
        raise ScrubFailed("secrets.env unreadable") from exc
    if stamp != _values_stamp and hasattr(values, "_pairs"):
        values._pairs = None  # the loader caches for its process: read again
    pairs = values._load()
    _values_stamp = stamp
    if pairs or stamp is None:
        return
    # The wrapper turns a loader failure into an empty list. Ask the loader
    # itself: it raises only when it cannot run; a file whose values are all
    # short or unset (the shipped template) has nothing to redact (D25).
    loader = getattr(values, "_LOADER", None)
    if loader is None:
        return
    try:
        spec = importlib.util.spec_from_file_location("_egress_scrub_known_values", loader)
        if spec is None or spec.loader is None:
            raise ImportError(str(loader))
        known = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(known)
        result = known.load(known.repo_root(str(Path(loader).parents[3])))
    except Exception as exc:
        raise ScrubFailed("known values did not load") from exc
    needles = result.get("needles") if isinstance(result, dict) else None
    if needles:
        # The wrapper cached a failed load while the file has values: use them,
        # or every later scrub would send them (and the residue check miss them).
        values._pairs = [(n["text"], n["placeholder"]) for n in needles]


class Restore:
    """Puts reversible values back into a response (D22, AM-5), and carries the
    call's counts for its log line (D27)."""

    def __init__(
        self, originals: dict[str, str], counts: dict[str, int], duration_s: float
    ) -> None:
        self._originals = originals
        self.counts = counts
        self.duration_s = duration_s
        self.altered = 0

    def __call__(self, text: str | None) -> str | None:
        if not isinstance(text, str) or not text:
            return text

        def put_back(match: re.Match[str]) -> str:
            original = self._originals.get(match.group(0))
            if original is None:
                self.altered += 1
                return match.group(0)
            return original

        return _PLACEHOLDER_FORM.sub(put_back, text)


def _salt_for(call: str | None) -> str:
    """Three characters, the same for every provider of one routed call and
    different between calls (D21); random for a delegate called on its own."""
    alphabet = "abcdefghijklmnopqrstuvwxyz0123456789"
    if call is None:
        return "".join(secrets.choice(alphabet) for _ in range(3))
    digest = hashlib.sha256(call.encode()).digest()
    return "".join(alphabet[b % len(alphabet)] for b in digest[:3])


def scrub_for_egress(messages: list[dict], *, salt: str | None = None) -> tuple[list[dict], Restore]:
    """``messages`` copied with every text scrubbed for a provider that may keep it.

    Irreversible first, on the text as written: this install's known secret
    values, credentials (the shared plain-text policy, then assignments such as
    ``api_key="..."``), card numbers. Then each location, email, phone number,
    private address, SSN, fingerprint and listed name becomes a placeholder that
    ``restore`` puts back. Nothing is decoded or stripped: what is sent is the
    text as written, less what was replaced. Raises ``ScrubFailed`` when a
    detector cannot run or a credential, known value or card is still present.
    """
    start = time.monotonic()
    try:
        from genesis.security import prose_scrub
        from genesis.transcript_analytics import scrub

        values = _known_values()
        _load_known_values(values)
        patterns = _reversible_patterns()
        if not (scrub.available() and prose_scrub.available()):
            raise ScrubFailed("credential scrubber unavailable")
    except ScrubFailed:
        raise
    except Exception as exc:
        raise ScrubFailed(f"detectors did not load ({type(exc).__name__})") from exc
    salt = salt or _salt_for(None)
    issued: dict[tuple[str, str], str] = {}
    originals: dict[str, str] = {}
    counts: dict[str, int] = {}

    def scrub_text(text: str) -> str:
        text = _irreversible(values, text, counts)
        held: list[str] = []
        marks = _sentinels(text)
        opening, closing, digits = marks[0], marks[1], marks[2:]
        def unhold(m: re.Match[str]) -> str:
            return held[int("".join(str(digits.index(c)) for c in m.group(1)))]

        held_span = re.compile(f"{re.escape(opening)}([{re.escape(''.join(digits))}]+){re.escape(closing)}")

        def hold(cls: str):
            def replace(found: str) -> str:
                # A wide pattern (a home path runs to the end of its line) can
                # swallow placeholders held earlier: record the text as written.
                value = held_span.sub(lambda m: originals.get(unhold(m), unhold(m)), found)
                if _UNSAFE_TO_RESTORE.search(value):
                    counts[cls] = counts.get(cls, 0) + 1
                    held.append(f"[{cls.lower()} withheld]")
                    index = "".join(digits[int(d)] for d in str(len(held) - 1))
                    return f"{opening}{index}{closing}"
                placeholder = issued.get((cls, value))
                if placeholder is None:
                    placeholder = f"<{cls}_{salt}_{len(issued) + 1}>"
                    issued[(cls, value)] = placeholder
                    originals[placeholder] = value
                counts[cls] = counts.get(cls, 0) + 1
                held.append(placeholder)
                index = "".join(digits[int(d)] for d in str(len(held) - 1))
                return f"{opening}{index}{closing}"

            return replace

        # A replacement can leave a new shape behind: the tail of a value next
        # to a placeholder reads as a value of its own ("<EMAIL_..>-@example.com"
        # was measured in a real backlog). Run again until a pass replaces
        # nothing, a few passes at most.
        for _ in range(_PASSES):
            before = len(held)
            for cls, pattern in patterns:
                text = _sub_whole_spans(pattern, text, held_span, hold(cls))
            if len(held) == before:
                break
        text = held_span.sub(unhold, text)
        _check_residue(values, text)
        return text

    scrubbed = []
    for message in messages:
        message = dict(message)
        content = message.get("content")
        if isinstance(content, str):
            message["content"] = scrub_text(content)
        elif isinstance(content, list):
            parts = []
            for part in content:
                if isinstance(part, str):
                    part = scrub_text(part)
                elif (
                    isinstance(part, dict)
                    and part.get("type") in ("text", "input_text")
                    and isinstance(part.get("text"), str)
                ):
                    part = {**part, "text": scrub_text(part["text"])}
                parts.append(part)
            message["content"] = parts
        scrubbed.append(message)
    return scrubbed, Restore(originals, counts, time.monotonic() - start)


#: The cause and time of the scrub failure still standing, or None (D25): set by
#: a failed scrub, cleared by the next one that succeeds. Per process; the
#: health alert reads it in the server process, where the delegate runs.
_failure: dict[str, Any] | None = None
def failure() -> dict[str, Any] | None:
    """The standing scrub failure, ``{"cause", "since"}``, or None."""
    return dict(_failure) if _failure else None


def prepare_for_send(messages: list[dict], provider: str) -> tuple[list[dict], Restore] | None:
    """What a delegate sends to a provider that may keep it, under the
    ``egress_scrub`` mode: ``(scrubbed messages, restore)`` to send, or None to
    send ``messages`` unchanged (mode ``off``; ``report_only`` after logging
    what it would replace or withhold). Raises ``ScrubFailed`` in ``enforce``
    when nothing may be sent."""
    global _failure
    try:
        from genesis.security.egress_scrub_config import mode as scrub_mode

        mode = scrub_mode()
    except Exception as exc:  # cannot read the mode: nothing is sent, and the alert says so
        cause = f"settings did not load ({type(exc).__name__})"
        if _failure is None:
            _failure = {"cause": cause, "since": time.time()}
        raise ScrubFailed(cause) from exc
    if mode == "off":
        _failure = None  # nothing runs, so nothing is failing
        return None
    try:
        from genesis.routing.call_scope import ROUTE_CALL

        scrubbed, restore = scrub_for_egress(messages, salt=_salt_for(ROUTE_CALL.get()))
    except Exception as exc:  # the type only: a message could carry the text
        failed = exc if isinstance(exc, ScrubFailed) else ScrubFailed(f"scrub raised {type(exc).__name__}")
        if mode == "report_only":
            # Diagnostic mode sends the text unchanged whatever the scrub says.
            _failure = None
            logger.info(
                "egress scrub report-only for %s: would %s (%s)",
                provider,
                "withhold" if failed.withheld else "fail",
                failed.cause,
            )
            return None
        # Only a scrub that cannot run stands as the health alert (AM-20); a
        # text withheld for what it holds means the scrub ran.
        if failed.withheld:
            _failure = None
        elif _failure is None:
            _failure = {"cause": failed.cause, "since": time.time()}
        if failed is exc:
            raise
        raise failed from exc
    _failure = None
    if mode == "report_only":
        log_counts(provider, restore, sent=False)
        return None
    return scrubbed, restore


def log_counts(provider: str, restore: Restore, *, sent: bool = True) -> None:
    """One line per scrubbed call (D27): counts per class and the scrub's
    duration, never values. Written before the send, so a call the provider
    then refuses still has its line."""
    counts = ", ".join(f"{k}={v}" for k, v in sorted(restore.counts.items())) or "none"
    logger.info(
        "egress scrub %s for %s: %s; %.0f ms",
        "applied" if sent else "report-only",
        provider,
        counts,
        restore.duration_s * 1000,
    )


def log_altered(provider: str, restore: Restore) -> None:
    """D27's altered-placeholder count, known once the answer is restored."""
    if restore.altered:
        logger.info("egress scrub for %s: %d altered placeholders in the answer", provider, restore.altered)


def _sub_whole_spans(pattern: re.Pattern[str], text: str, held_span: re.Pattern[str], repl) -> str:
    """``pattern.sub(repl, text)``, except that a match starting or ending inside
    a held placeholder is widened to the whole placeholder, so no later match can
    cut one apart, and an empty match replaces nothing."""
    spans = [(m.start(), m.end()) for m in held_span.finditer(text)]
    starts = [a for a, _ in spans]

    def inside(point: int) -> tuple[int, int] | None:
        i = bisect.bisect_right(starts, point) - 1
        return spans[i] if i >= 0 and spans[i][0] < point < spans[i][1] else None

    out: list[str] = []
    pos = 0
    for match in pattern.finditer(text):
        start, end = match.start(), match.end()
        if start == end:
            continue
        if span := inside(start):
            start = span[0]
        if span := inside(end):
            end = span[1]
        # A match overlapping the previous replacement keeps its tail; ``pos``
        # always sits on a span boundary here.
        start = max(start, pos)
        if start >= end:
            continue
        out.append(text[pos:start])
        out.append(repl(text[start:end]))
        pos = end
    out.append(text[pos:])
    return "".join(out)


def _sentinels(text: str) -> list[str]:
    """Twelve distinct private-use characters absent from ``text``: an opening
    mark, a closing mark and ten digits."""
    present = set(text)
    taken = sum(1 for c in present if _SENTINEL_FIRST <= ord(c) <= _SENTINEL_LAST)
    if _SENTINEL_LAST - _SENTINEL_FIRST + 1 - taken < 12:
        raise ScrubFailed("text holds the placeholder marks", withheld=True)
    chosen: list[str] = []
    while len(chosen) < 12:
        char = chr(secrets.randbelow(_SENTINEL_LAST - _SENTINEL_FIRST + 1) + _SENTINEL_FIRST)
        if char not in present and char not in chosen:
            chosen.append(char)
    return chosen


def _irreversible(values: Any, text: str, counts: dict[str, int]) -> str:
    """Known values, credentials and cards, each replaced by a typed marker."""
    from genesis.security import card_redaction, prose_scrub
    from genesis.security.output_scanner import redact_credentials

    out = values.redact(text)  # D20(b): exact values
    if out != text:
        counts["KNOWN_VALUE"] = counts.get("KNOWN_VALUE", 0) + 1
    before = out
    scrubbed, status = prose_scrub.scrub_prose_status(out)
    if status == "withheld":
        # Decoding an escape in this text would reveal a credential label or member.
        raise ScrubFailed("credential scrubber withheld the text", withheld=True)
    if status != "ok" or scrubbed is None:
        raise ScrubFailed("credential scrubber failed")
    scrubbed, cut = redact_credentials(scrubbed)
    if scrubbed != before or cut:
        counts["CREDENTIAL"] = counts.get("CREDENTIAL", 0) + 1
    carded = card_redaction.redact_text(scrubbed)
    if carded != scrubbed:
        counts["CARD"] = counts.get("CARD", 0) + 1
    return carded


def _check_residue(values: Any, text: str) -> None:
    """D26: no credential, known value or card left, in the text as sent or in
    its decoded form (an escaped secret is still a secret). The card check
    reads the text with placeholders cut to their class: their counters are
    digits the scrub wrote, and beside a row number they read as a card split
    by short gaps (#6303 round 2). Digits inside a placeholder-shaped string
    the scrub did not write still reach the credential check above it."""
    from genesis.security import card_redaction
    from genesis.security.output_scanner import (
        LOCATION_FINDINGS,
        canonical_text,
        scan_outbound_normalised,
    )

    for view in {text, canonical_text(text)}:
        if scan_outbound_normalised(view) - LOCATION_FINDINGS:
            raise ScrubFailed("credential left after scrub", withheld=True)
        if values.redact(view) != view:
            raise ScrubFailed("known value left after scrub", withheld=True)
        if card_redaction.contains_card_text(_without_counters(view)):
            raise ScrubFailed("card number left after scrub", withheld=True)


def _without_counters(text: str) -> str:
    """``text`` with every placeholder cut to its class (``<EMAIL>``)."""
    return _PLACEHOLDER_FORM.sub(lambda m: m.group(0).split("_", 1)[0] + ">", text)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _egress_sources(values: Any) -> str:
    """A content hash of every source file the egress scrub runs, besides the
    transcript scrubber (whose own version is stamped): this module, the outbound
    scanner and the shapes it imports, the marker stripper, the redact-only
    prose scrub, the known-values loader."""
    from genesis.security import (
        card_shapes,
        credential_shapes,
        output_scanner,
        prose_scrub,
        sanitizer,
    )

    modules = (card_shapes, credential_shapes, output_scanner, prose_scrub, sanitizer)
    files = [Path(m.__file__) for m in modules]
    files.append(Path(__file__))
    if getattr(values, "__file__", None):
        files.append(Path(values.__file__))
    digest = hashlib.sha256()
    for path in files:
        try:
            digest.update(path.read_bytes())
        except OSError:
            digest.update(b"unreadable:" + str(path).encode())
    return digest.hexdigest()[:16]
