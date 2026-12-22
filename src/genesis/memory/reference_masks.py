"""Masking a held-out credential value in the fields that are indexed (#2426).

Split out of ``reference_ops`` (which re-exports the public names): the probes
of a value (``_value_probes``), ``ValueMask`` and its span matcher, the probe
sets a write builds (``value_masks``), and the caps that cut a masked field
never through a mask. Every indexed field of a credential (its identifier and
tags) is masked with these before it is stored; the original is held in
``reference_secrets``.
"""

from __future__ import annotations

import json
import re
import unicodedata
from urllib.parse import unquote

from genesis.db.crud.knowledge import DETAIL_PLACEHOLDER, SECRET_PLACEHOLDER

#: What a masked span of a held-out value reads as in an indexed field. Short,
#: fixed, and no credential keyword, so it is no secret-scanner hit.
HELD_MASK = "[held]"

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_MIN_TOKEN = 4
_TOKEN_EDGE = ".,;:!?()[]{}\"'"  # noqa: S105 - punctuation, not a secret


_ASCII_DIGIT = re.compile(r"[0-9]")
_ASCII_ALPHA = re.compile(r"[A-Za-z]")
_ASCII_SYMBOL = re.compile(r"[^0-9A-Za-z]")


def _secret_token(token: str) -> bool:
    """A whitespace token that reads as a secret rather than a word: at least
    four characters, letters or digits mixed with a digit or a symbol. Plain
    words ("password", "Router") and email addresses never qualify."""
    if len(token) < _MIN_TOKEN or _EMAIL.match(token):
        return False
    if token.isascii():
        # The same three tests on ASCII, in C (an upload holds out megabytes).
        has_digit = _ASCII_DIGIT.search(token) is not None
        has_symbol = _ASCII_SYMBOL.search(token) is not None
        has_alpha = _ASCII_ALPHA.search(token) is not None
        return (has_digit or has_symbol) and (has_alpha or (has_digit and has_symbol))
    has_digit = any(c.isdigit() for c in token)
    has_symbol = any(not c.isalnum() for c in token)
    has_alpha = any(c.isalpha() for c in token)
    return (has_digit or has_symbol) and (has_alpha or (has_digit and has_symbol))


#: Whitespace the masking form changes: a character other than a space, or a run.
_SPACING = re.compile(r"[^\S ]|  ")


def _one_space(text: str) -> str:
    """``text`` with every whitespace run one space (``str.split`` is the fast
    path: an upload holds out megabytes)."""
    if not _SPACING.search(text):
        return text
    words = text.split()
    if not words:
        return " "
    return (" " if text[0].isspace() else "") + " ".join(words) + (" " if text[-1].isspace() else "")


def _refusal_form(text: str) -> str:
    """``text`` as main's refusal check compared it, and as a credential's name
    hash still reads it: NFKC (a fullwidth or other compatibility variant reads
    as its plain form), every format character (Unicode category Cf: zero-width
    spaces and joiners, the soft hyphen) removed, then casefolded."""
    if text.isascii():
        # NFKC leaves ASCII as it is, and no ASCII character is a format one.
        return text.casefold()
    folded = unicodedata.normalize("NFKC", text)
    return "".join(c for c in folded if unicodedata.category(c) != "Cf").casefold()


def _plain(text: str) -> str:
    """The masking form of ``text`` before spacing: format characters dropped
    (before NFKC too: a zero-width joiner between a letter and its accent would
    otherwise keep the two from composing), NFKC, casefolded, then NFKC again
    (casefolding can produce text NFKC changes), so the form is stable."""
    plain = "".join(c for c in text if unicodedata.category(c) != "Cf")
    folded = unicodedata.normalize("NFKC", _refusal_form(plain))
    return "".join(c for c in folded if unicodedata.category(c) != "Cf")


def _normalise(text: str) -> str:
    """``text`` as masking compares it: ``_plain`` with every whitespace run read
    as one space, so a multi-word value spaced another way is the same value."""
    if text.isascii():
        return _one_space(text.casefold())
    return _one_space(_plain(text))


def _decoded(text: str) -> set[str]:
    """``text`` and its percent-decoded forms, up to three rounds, decoding the
    NFKC form too: a fullwidth escape (``％21``) is an escape once normalised."""
    forms = {text}
    for _ in range(3):
        text = unquote(unicodedata.normalize("NFKC", text)) if not text.isascii() else unquote(text)
        forms.add(text)
    return forms


def _escaped(text: str) -> bool:
    """Whether ``text`` holds a percent escape, fullwidth ones included."""
    return bool(_ESCAPE.search(text)) or (
        not text.isascii() and bool(_ESCAPE.search(unicodedata.normalize("NFKC", text)))
    )


#: Where a structured value (a URL, a DSN, a key=value line, a header, XML,
#: a pipe- or backslash-separated record) splits into its parts, applied to the
#: NFKC form so fullwidth punctuation splits too. One generic fragmentation, no
#: per-format parser.
_FRAGMENT_SPLIT = re.compile(r"[\s:/@?&=#;,|\\<>\"'`(){}\[\]]+")
#: A host name: dotted labels ending in an alphabetic top-level label.
_HOSTNAME = re.compile(r"^(?:[a-z0-9-]+\.)+[a-z]{2,}$")
_SCHEME = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]{0,31})://")
#: A URL scheme, as it ends just before ``://``.
_SCHEME_BEFORE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]{0,31}$")
#: A well-formed URL authority (``userinfo@host:port``), up to its path,
#: query or fragment.
_AUTHORITY = re.compile(r"[^\s/?#]*")
#: How far past ``://`` a userinfo with an unencoded ``/ ? #`` or space in its
#: password is looked for (it ends at the ``@`` before the host).
_USERINFO_MAX = 256
#: A host as it follows a userinfo's ``@``, then its port, ending the authority.
_USERINFO_HOST = re.compile(
    r"(?:[a-z0-9-]+(?:\.[a-z0-9-]+)*|\[[0-9a-f:.]+\])(?::\d{1,5})?(?=[/?#\s]|$)",
    re.IGNORECASE,
)
#: What a host and port read as when the text before an ``@`` is a path, not
#: a userinfo (``host:8080/path@other``): a port, then a path, query or space.
_PORT_LEAD = re.compile(r"\d{1,5}(?:[/?#\s]|$)")


def _url_passwords(form: str):
    """The password of every URL userinfo (the part after the user name and its
    colon, up to the ``@`` before the host) in
    ``form``. A well-formed authority (up to the first ``/ ? #`` or space) that
    holds an ``@`` ends its userinfo at its LAST ``@``. One that holds none may
    still carry a password with an unencoded ``/ ? #`` or space in it
    (``_loose_userinfo``). Found from each ``://``, so a text without one
    costs one scan."""
    at = form.find("://")
    while at != -1:
        start = at + 3
        if _SCHEME_BEFORE.search(form, max(0, at - 32), at):
            authority = form[start:_AUTHORITY.match(form, start).end()]
            userinfo = authority.rpartition("@")[0] if "@" in authority else _loose_userinfo(form, start)
            _user, colon, password = (userinfo or "").partition(":")
            if colon and password:
                yield password
        at = form.find("://", start)


def _loose_userinfo(form: str, start: int) -> str | None:
    """The userinfo after the ``://`` that ends at ``start``, when its
    password holds an unencoded ``/ ? #`` or space: it runs to the ``@`` a host
    follows, the last one before the first space or, when there is none before
    it, the first one after it, looking no further than ``_USERINFO_MAX``
    characters and never past a line break or another ``://``. None when the
    text before that ``@`` is no userinfo: a login (before the first ``:``)
    holding ``/ ? #``, a space or ``@``, or a port then a path
    (``host:8080/path@x``), so an ``@`` in a URL's path is never read as one."""
    end = min(len(form), start + _USERINFO_MAX)
    for stop_at in ("\n", "://"):
        cut = form.find(stop_at, start, end)
        if cut != -1:
            end = cut
    window = form[start:end]
    space = next((i for i, c in enumerate(window) if c.isspace()), len(window))
    before = [i for i in range(window.rfind("@", 0, space), -1, -1) if window[i] == "@"]
    after = [i for i in range(space, len(window)) if window[i] == "@"]
    for i in [*before, *after]:
        if _USERINFO_HOST.match(window, i + 1):
            user, colon, password = window[:i].partition(":")
            if not colon or any(c in user for c in "/?#@") or any(c.isspace() for c in user):
                return None
            return None if _PORT_LEAD.match(password) else window[:i]
    return None


def _secret_parts(value: str) -> list[tuple[str, bool]]:
    """(probe, whole-word only) of the parts of ``value`` that are a secret as
    written: the secret half of "login / secret" and the password of a URL's
    userinfo (``_url_passwords``). Each is probed whole, as written (normalised
    and percent-decoded as every probe is): no edge trimming, and no host-name,
    scheme or digit skip, which are for the fragments of a value. A plain word
    or an all-digit one is matched as a whole word, any other unbounded."""
    whole = value.strip()
    parts = []
    _login, sep, secret = whole.partition(" / ")
    if sep and secret.strip():
        parts.append(secret.strip())
    for form in _decoded(whole) if whole else ():
        for password in _url_passwords(unicodedata.normalize("NFKC", form)):
            # A plain-word URL password stays a stated limit, matched only
            # as a fragment (owner ruling 2026-11-17).
            if not password.isalpha():
                parts.append(password)
    probes: dict[str, bool] = {}
    for part in parts:
        for form in _decoded(part):
            probe = _normalise(form)
            if probe.strip():
                probes[probe] = probes.get(probe, True) and not _secret_token(form)
    return list(probes.items())


def _value_probes(value: str, *, login_exempt: bool = False) -> list[tuple[str, bool]]:
    """(probe, whole-word only) for the masks: the whole value, its secret
    parts (``_secret_parts``), and every secret-shaped fragment of it,
    normalised. The value is percent-decoded (up to three rounds),
    NFKC-normalised and split on whitespace and
    ``: / @ ? & = # ; , | \\ < > " ' ` ( ) { } [ ]``, so
    the password, token or key inside a connection URL, a DSN or a
    ``key=value`` line is a fragment of its own; a fragment that is a host name
    or a URL scheme, or all digits, is not probed: a digit secret is masked
    only as a secret part or a captured secret (owner ruling 2026-11-17). A
    fragment is secret-shaped as written or with its edge punctuation trimmed
    (both forms are probed then). A fragment that reads as a plain word
    (all letters, or under four characters) is not secret-shaped: outside a
    secret part it is matched only as the whole value, and only as a whole
    word: an ordinary word inside another is no match. That is a stated limit.
    A probe given both unbounded and as a whole word is unbounded."""
    whole = value.strip()
    probes: dict[str, bool] = {}

    def add(probe: str, as_word: bool) -> None:
        probes[probe] = probes.get(probe, True) and as_word

    for form in _decoded(whole) if whole else ():
        add(_normalise(form), form.isalpha() or len(form) < _MIN_TOKEN)
    for probe, as_word in _secret_parts(whole):
        add(probe, as_word)
    # "login / secret" is the shape the capture writers format: with
    # ``login_exempt`` (the identifier only, which names the account) the
    # exact login half is not probed as a fragment. A secret part equal to it
    # stays a probe (above). Every other field is probed with the tokens of
    # both halves.
    login, sep, secret = whole.partition(" / ")
    exempt = login.strip().strip(_TOKEN_EDGE) if login_exempt and sep and secret.strip() else None
    for form in _decoded(whole):
        schemes = {m.group(1).casefold() for m in _SCHEME.finditer(form)}
        form = unicodedata.normalize("NFKC", form)
        # Each distinct fragment once (the same output; a long value repeats).
        for raw in dict.fromkeys(_FRAGMENT_SPLIT.split(form)):
            fragment = raw.strip(_TOKEN_EDGE)
            folded = fragment.casefold()
            if (
                not fragment
                or fragment == exempt
                or fragment.isdigit()
                or folded in schemes
                or _HOSTNAME.match(folded)
            ):
                continue
            for shaped in dict.fromkeys((raw, fragment)):
                if _secret_token(shaped):
                    add(_normalise(shaped), False)
    probes.pop("", None)
    return list(probes.items())


#: Probes up to this long are looked up by every substring length present;
#: longer ones by their first ``_SHORT`` characters, then verified.
_SHORT = 32
#: A run of the held secrets a mask may grow over is at most this long, and a
#: probe keeps at most ``_RUNS_PER_PROBE`` of them (``_RunIndex``): a probe with
#: more, or a longer one, masks its whole token instead.
_RUN_MAX = 256
_RUNS_PER_PROBE = 64
#: Matches spanning more whitespace tokens than this are masked with the whole
#: field (only a percent-encoded copy of a long multi-word value can need it).
_WINDOW_MAX = 16
_TERM_JOINER = re.compile(r"[-_.]")
#: A percent escape (``%40``).
_ESCAPE = re.compile(r"%[0-9A-Fa-f]{2}")


def _term_shaped(fragment: str) -> bool:
    """A technical term rather than a secret: parts joined by ``-``, ``_`` or
    ``.``, each all letters, all digits or at most four characters
    (``wpa2-psk``, ``5ghz-band``, ``802.11ac``)."""
    if not _TERM_JOINER.search(fragment) or not all(c.isalnum() or c in "-_." for c in fragment):
        return False
    return all(p.isalpha() or p.isdigit() or len(p) <= 4 for p in _TERM_JOINER.split(fragment) if p)


def _forms(text: str) -> set[str]:
    """The normalised forms of ``text`` (``_decoded``), without an empty one."""
    if not text.strip():
        return set()
    return {form for form in map(_normalise, _decoded(text.strip())) if form.strip()}


class ValueMask:
    """Every probe of one held value (``_value_probes``), built ONCE per write
    and reused for every field it masks, with a matcher whose cost is linear in
    the field: probes are looked up by substring in hash sets. The fields it
    masks are small (an identifier, capped tags): caller metadata is held out
    with the value, never masked (owner ruling c91c5b74).

    ``captured``: (probe, whole-word) of every secret the capture rules
    recognise in the value and the description
    (``reference_extraction.captured_secrets``: "password: X", "pin: 4821", a
    known key prefix, ...). They are always probes, a plain-word or all-digit
    one as a whole word.

    ``prose``: the value is free text the writer did not delimit (a credential
    body with no ``Value:`` line, a distilled unit, an uploaded file). Its whole
    text is a probe, and so is every secret-shaped fragment that is not
    term-shaped (``_term_shaped``). A term-shaped fragment (``WPA2-PSK``) is
    probed only when a capture rule took it: otherwise it is an ordinary word
    of the prose, and masking it in a label would only lose the label. A
    writer-delimited value probes every secret-shaped fragment. Stated limit:
    an UNLABELLED term-shaped password in free prose that a tag or the name
    repeats stays visible there; nothing tells it from a label.

    ``exempt``: the probes skipped as such prose words, decided by the source of
    each probe (``value_masks``) rather than by ``prose``: a known held value or
    a recorded masked span is never exempt, whatever the incoming text is.

    ``secrets``: the other held secrets the probes came from (``value_masks``'s
    ``also`` values and the captured secrets): a match grows over runs of
    their text too, not only of ``value``'s (``_RunIndex``, bounded).

    A probe given both unbounded and as a whole word is unbounded (the stronger
    requirement wins), and an empty or whitespace-only probe is no probe."""

    def __init__(
        self,
        value: str,
        *,
        login_exempt: bool = False,
        prose: bool = False,
        probes: list[tuple[str, bool]] | None = None,
        captured: list[tuple[str, bool]] | None = None,
        exempt: frozenset[str] | None = None,
        secrets: list[str] | None = None,
    ):
        whole = _forms(value)
        self.short: dict[int, set[str]] = {}
        self.long: dict[str, list[str]] = {}
        if probes is None:
            probes = _value_probes(value, login_exempt=login_exempt)
        captured = captured or []
        if exempt is None:
            exempt = (
                _prose_words(
                    probes,
                    whole,
                    {probe for probe, _ in [*captured, *_secret_parts(value)]},
                )
                if prose
                else frozenset()
            )
        kept = [(p, w) for p, w in [*probes, *captured] if p.strip() and p not in exempt]
        unbounded = {probe for probe, as_word in kept if not as_word}
        self.words: set[str] = {probe for probe, as_word in kept if as_word} - unbounded
        for probe in dict.fromkeys(probe for probe, _ in kept):
            if len(probe) <= _SHORT:
                self.short.setdefault(len(probe), set()).add(probe)
            else:
                self.long.setdefault(probe[:_SHORT], []).append(probe)
        self.lengths = sorted(self.short)
        # A match grows over runs of every secret source, not only of ``value``.
        self._whole = whole.union(*(_forms(text) for text in secrets or ()))
        self._index = _RunIndex(self._whole)
        self.window = max((len(p.split()) for p in self._whole), default=1)
        #: The multi-word forms a decoded run of tokens may hold: whole values and
        #: multi-word secret parts or captures.
        self._multi = {p for p in self._whole if " " in p.strip()} | {
            p for p, _ in kept if " " in p.strip()
        }
        # A value that spells the mask text: the mask is then not only a
        # separator (``carries``). Likewise a body placeholder: it is then not
        # only a placeholder.
        self._spells_mask = any(HELD_MASK in probe for probe, _ in kept)
        self._spells_placeholder = any(
            mark in probe for probe, _ in kept for mark in _PLACEHOLDER_PROBES
        )

    def _bounded(self, text: str, start: int, stop: int, probe: str) -> bool:
        if probe not in self.words:
            return True
        return not (start and text[start - 1].isalnum()) and not (
            stop < len(text) and text[stop].isalnum()
        )

    def _matches(self, text: str):
        """(start, stop, probe) of every probe occurrence in normalised ``text``."""
        if not self.lengths and not self.long:
            return
        for i in range(len(text)):
            for length in self.lengths:
                if i + length > len(text):
                    break
                sub = text[i : i + length]
                if sub in self.short[length] and self._bounded(text, i, i + length, sub):
                    yield i, i + length, sub
            for probe in self.long.get(text[i : i + _SHORT], ()):
                if text.startswith(probe, i) and self._bounded(text, i, i + len(probe), probe):
                    yield i, i + len(probe), probe

    def carries(self, text: str | None) -> bool:
        """Whether ``text`` (normalised, and percent-decoded) carries a probe.
        The body placeholders and the mask are no leak and are left out (the
        mask as a separator, so the text around it never joins into a match).
        A value that itself spells the mask text, or a placeholder, is matched
        in the text as it stands too, so a literal copy of it never escapes as
        "a mask" or "a placeholder"."""
        if not text:
            return False
        held_out = text.replace(SECRET_PLACEHOLDER, "").replace(DETAIL_PLACEHOLDER, "")
        candidates = [held_out.replace(HELD_MASK, "\x00")]
        if self._spells_mask and HELD_MASK in held_out:
            candidates.append(held_out)
        if self._spells_placeholder and held_out != text:
            candidates.append(text.replace(HELD_MASK, "\x00"))
            if self._spells_mask and HELD_MASK in text:
                candidates.append(text)
        return any(
            next(self._matches(_normalise(form)), None)
            for candidate in candidates
            for form in _decoded(candidate)
        )

    def mask(self, text: str) -> str:
        """``text`` with every span of the value replaced by ``HELD_MASK``, in
        the ORIGINAL text: a fullwidth or zero-width spelling is mapped back to
        the characters it came from, and a match grows over every adjacent
        character, short of whitespace, that keeps it a run of the value. A
        spelling that cannot be mapped (percent-encoded) masks the whole token
        that carries it, in one pass. Unchanged when nothing matches."""
        return _mask_spans(text, self.mask_spans(text)) if text else text

    def mask_and_spans(self, text: str) -> tuple[str, list[str]]:
        """(``mask(text)``, the original text of every span it replaced, in
        order): what a write records of the secrets its identifier carried."""
        spans = self.mask_spans(text) if text else []
        return _mask_spans(text, spans), [text[start:stop] for start, stop in spans]

    def mask_spans(self, text: str) -> list[tuple[int, int]]:
        """The merged (start, stop) spans of ``text`` that ``mask`` replaces, in
        the original text's offsets."""
        if not text or not self.carries(text):
            return []
        normalised, starts, stops = _normalised_with_origins(text)
        spans = []
        token = (0, 0)
        for start, stop, probe in self._matches(normalised):
            # The match grows left, then right, as far as it stays part of a
            # run of a secret, short of whitespace. Being part of a run is
            # monotone in the span, so the farthest edge is a binary search.
            # A probe with too many runs, or too long a one, to keep is masked
            # with its whole token instead (never a part of a secret left).
            runs = self._index.runs(probe)
            if runs is None:
                if not (token[0] <= start and stop <= token[1]):
                    token = _token_of(normalised, start, stop)
                    spans.append((starts[token[0]], stops[token[1] - 1]))
                continue
            if runs:
                start, stop = _grown(normalised, start, stop, runs)
            spans.append((starts[start], stops[stop - 1]))
        # A percent-encoded spelling cannot be mapped back character by
        # character: the whole token that carries it decoded is masked, so no
        # fragment of the secret around the escapes stays visible.
        spans += [
            m.span()
            for m in re.finditer(r"\S+", text)
            if _escaped(m.group()) and self.carries(m.group())
        ]
        if spans and _escaped(text):
            # A multi-word value with one word percent-encoded is a hit only in
            # the decoded text, across tokens: the smallest run of whole tokens
            # that carries it decoded is masked, so no word of it stays visible.
            spans += self._encoded_run_spans(text)
        spans = _merged(spans)
        for width in range(1, self.window + 1):
            if not self.carries(_mask_spans(text, spans)):
                return spans
            if width > _WINDOW_MAX:
                break
            rendered, ostart, oend = _rendered(text, spans)
            spans = _merged(spans + self._token_run_spans(rendered, ostart, oend, width))
        return spans if not self.carries(_mask_spans(text, spans)) else [(0, len(text))]

    def _encoded_run_spans(self, text: str) -> list[tuple[int, int]]:
        """The original spans of every smallest run of 2 to ``window``
        whitespace-delimited tokens of ``text`` that holds a percent escape and,
        decoded, a multi-word secret or secret part, smallest for THAT form
        (neither run without its first or its last token holds it, so a shorter
        held value never disqualifies a longer one); the whole field when the
        decoded text holds a form no such run covers (only a run longer than the
        window holds it)."""

        def holds(run: str) -> set[str]:
            forms = [_normalise(form) for form in _decoded(run)]
            return {w for w in self._multi if any(w in form for form in forms)}

        tokens = [m.span() for m in re.finditer(r"\S+", text)]
        found = []
        covered: set[str] = set()
        for width in range(2, min(self.window, _WINDOW_MAX) + 1):
            for i in range(len(tokens) - width + 1):
                start, stop = tokens[i][0], tokens[i + width - 1][1]
                run = text[start:stop]
                if not _escaped(run):
                    continue
                inner = holds(text[tokens[i + 1][0] : stop]) | holds(text[start : tokens[i + width - 2][1]])
                own = holds(run) - inner
                if own:
                    found.append((start, stop))
                    covered |= own
        if holds(text) - covered:
            found.append((0, len(text)))
        return found

    def _token_run_spans(
        self,
        rendered: str,
        ostart: list[int],
        oend: list[int],
        width: int,
    ) -> list[tuple[int, int]]:
        """The original spans of every run of ``width`` whitespace-delimited
        tokens of ``rendered`` (the text as masked so far) that carries a
        probe, left to right in one pass: a run that carries one is masked
        whole and the next run starts after it."""
        tokens = [m.span() for m in re.finditer(r"\S+", rendered)]
        found = []
        i = 0
        while i + width <= len(tokens):
            start, stop = tokens[i][0], tokens[i + width - 1][1]
            if self.carries(rendered[start:stop]):
                found.append((ostart[start], oend[stop - 1]))
                i += width
            else:
                i += 1
        return found

    def mask_field(self, field: object) -> object:
        """``field`` with every string inside it masked (dict keys included),
        its structure and other types kept. A non-string scalar whose text
        carries the value has nothing else to keep: it becomes the mask."""
        if field is None:
            return None
        if isinstance(field, str):
            return self.mask(field)
        if isinstance(field, dict):
            return {self.mask_field(k): self.mask_field(v) for k, v in field.items()}
        if isinstance(field, (list, tuple, set)):
            return type(field)(self.mask_field(v) for v in field)
        return HELD_MASK if self.carries(str(field)) else field


#: The body placeholders as a probe spells them (``carries``).
_PLACEHOLDER_PROBES = (_normalise(SECRET_PLACEHOLDER), _normalise(DETAIL_PLACEHOLDER))


class _RunIndex:
    """The whitespace-delimited runs of the held secrets a match may grow over
    (``ValueMask.mask_spans``), BOUNDED: for each probe, at most
    ``_RUNS_PER_PROBE`` distinct runs, each at most ``_RUN_MAX`` long, joined
    into one text so whether a grown span is part of a run is one ``in`` test.
    A probe with more runs than that, or one of them longer, has None: the
    match is then masked with its whole whitespace token, so the cost stays
    bounded however large the value is and no part of a secret stays visible.
    A run repeated in the value is kept once, so a value of repeated tokens
    costs one pass."""

    def __init__(self, whole: set[str]):
        self._whole = whole
        self._tokens: str | None = None
        self._runs: dict[str, str | None] = {}

    def _corpus(self, probe: str):
        # A probe with a space (a multi-word value) is looked up in the forms
        # themselves; any other in their distinct tokens.
        if " " in probe:
            return self._whole
        if self._tokens is None:
            self._tokens = " ".join(
                dict.fromkeys(t for form in self._whole for t in form.split(" ") if t)
            )
        return (self._tokens,)

    def runs(self, probe: str) -> str | None:
        """Every distinct run holding ``probe`` (other than the probe itself,
        which grows nothing), joined by a NUL; None when there are more than
        ``_RUNS_PER_PROBE`` or one is longer than ``_RUN_MAX``."""
        if probe not in self._runs:
            self._runs[probe] = self._found(probe)
        return self._runs[probe]

    def _found(self, probe: str) -> str | None:
        found: dict[str, None] = {}
        for form in self._corpus(probe):
            at = form.find(probe)
            while at != -1:
                end = at + len(probe)
                low = max(0, at - _RUN_MAX - 1)
                start = form.rfind(" ", low, at) + 1
                stop = form.find(" ", end, end + _RUN_MAX + 1)
                if stop == -1 and len(form) <= end + _RUN_MAX:
                    stop = len(form)
                if (start, stop) != (at, end):
                    if (start == 0 and low > 0) or stop == -1 or stop - start > _RUN_MAX:
                        return None
                    if form[start:stop] not in found:
                        if len(found) == _RUNS_PER_PROBE:
                            return None
                        found[form[start:stop]] = None
                at = form.find(probe, max(stop, end))
        return "\x00".join(found)


def _grown(text: str, start: int, stop: int, runs: str) -> tuple[int, int]:
    """(start, stop) of the match ``text[start:stop]`` grown left, then right,
    as far as it stays part of a run in ``runs`` (``_RunIndex.runs``), short of
    whitespace. Being part of a run is monotone in the span (a part of a part
    is a part), so each edge is a binary search: a few ``in`` tests. A run is
    at most ``_RUN_MAX`` long, so neither edge is looked for further away."""
    edge = text.rfind(" ", max(0, stop - _RUN_MAX), start)
    low, high = edge + 1 if edge != -1 else max(0, stop - _RUN_MAX), start
    while low < high:
        mid = (low + high) // 2
        if text[mid:stop] in runs:
            high = mid
        else:
            low = mid + 1
    start = high
    end = text.find(" ", stop, start + _RUN_MAX)
    low, high = stop, end if end != -1 else min(len(text), start + _RUN_MAX)
    while low < high:
        mid = (low + high + 1) // 2
        if text[start:mid] in runs:
            low = mid
        else:
            high = mid - 1
    return start, low


def _token_of(text: str, start: int, stop: int) -> tuple[int, int]:
    """(start, stop) of the whitespace-delimited token(s) of ``text`` holding
    ``text[start:stop]``."""
    end = text.find(" ", stop)
    return text.rfind(" ", 0, start) + 1, len(text) if end == -1 else end


def _prose_words(
    probes: list[tuple[str, bool]], whole: set[str], taken: set[str]
) -> frozenset[str]:
    """The probes of a prose value that are words of the prose: not its whole
    text and not taken (by a capture rule, or a secret part of the value), and
    term-shaped, or a word of letters with its sentence punctuation ("Hello!";
    a mixed token such as "Ab1!" stays a probe)."""
    return frozenset(
        probe
        for probe, _ in probes
        if probe not in whole
        and probe not in taken
        and (
            (("-" in probe or "_" in probe or "." in probe) and _term_shaped(probe))
            or (probe != probe.strip(_TOKEN_EDGE) and probe.strip(_TOKEN_EDGE).isalpha())
        )
    )


def _captured_probes(texts: list[str | None]) -> tuple[list[tuple[str, bool]], list[str]]:
    """((probe, whole-word) of every secret the capture rules recognise in
    ``texts``: the secret whole (a plain word or digits as a whole word) and
    its secret-shaped fragments, and the secrets themselves)."""
    # Imported here, not at load: reference_extraction imports knowledge_ingest,
    # whose credential path is where this module is meant to be called from.
    from genesis.memory.reference_extraction import captured_secrets

    probes: list[tuple[str, bool]] = []
    secrets = sorted(captured_secrets([t for t in texts if t]))
    for secret in secrets:
        whole = [(_normalise(form), not _secret_token(form)) for form in _decoded(secret.strip())]
        # The secret whole is matched as the capture rules decide (a plain word
        # or digits as a whole word), never as ``_value_probes`` would probe it
        # as a value of its own; its fragments as that does.
        probes += whole
        probes += [(p, w) for p, w in _value_probes(secret) if p not in {q for q, _ in whole}]
    # A secret of format characters only normalises to nothing: no probe.
    return [(probe, as_word) for probe, as_word in probes if probe.strip()], secrets


def _usernames(text: str) -> set[str]:
    """Every probe form of every username ``text`` names (the login half of a
    "login / secret" value, a labelled username, an email of a credential pair,
    the user of a URL's userinfo), each whole and its fragments: a username is
    never masked, whatever the password contains (owner ruling 2026-11-18).
    A secret part of ``text`` (a secret half, a URL password, a captured
    secret) is never one of them unless it IS a username whole: the password
    is masked whatever the username contains, and where the two are the same
    text the username wins."""
    from genesis.memory.reference_extraction import captured_secrets, captured_usernames

    names = set(captured_usernames([text]))
    login, sep, secret = text.strip().partition(" / ")
    if sep and secret.strip():
        names.add(login.strip().strip(_TOKEN_EDGE))
    if not names:
        return set()
    wholes: set[str] = set()
    forms: set[str] = set()
    for name in names:
        whole = {_normalise(form) for form in _decoded(name)}
        wholes |= whole
        forms |= whole | {probe for probe, _ in _value_probes(name)}
    secrets = {probe for probe, _ in _secret_parts(text)} | {
        _normalise(form) for found in captured_secrets([text]) for form in _decoded(found.strip())
    }
    return {form for form in forms if form.strip() and (form not in secrets or form in wholes)}


def _login_of(value: str) -> str | None:
    """The login half of a "login / secret" value, normalised, or None."""
    login, sep, secret = value.strip().partition(" / ")
    return _normalise(login.strip().strip(_TOKEN_EDGE)) if sep and secret.strip() else None


def value_masks(
    value: str,
    *,
    prose: bool = False,
    detail: str | None = None,
    also: tuple[tuple, ...] = (),
) -> tuple[ValueMask, ValueMask]:
    """(the strict probe set, the identifier's) of ``value`` and the secrets the
    capture rules find in it and in ``detail``, from ONE probe pass. ``also``:
    (value, description[, prose]) of other held secrets the write must not
    repeat (the value it replaces, the entries its name resolves to, their
    recorded masked spans), probed the same way. Only the identifier exempts the
    login of a "login / secret" value (it names the account), of this value and
    of each ``also`` value alike; the tags are probed strictly.

    The prose exemption (``ValueMask``) is decided per source: a term-shaped
    probe is skipped only when every source it comes from is prose (``prose``
    for ``value``, the third item of an ``also`` entry, recorded as
    ``value_is_prose``), so a known held value or a recorded span is masked even
    in an upload's prose, and an upload's prose words are never masked in a
    delimited write's name."""
    sources = [
        (value, prose),
        *(
            (item[0], len(item) > 2 and bool(item[2]))
            for item in also
            if item[0] and item[0].strip()
        ),
    ]
    # The identifier and the tags read a line break as a space: a value that
    # spans lines is probed in that form too.
    sources += [
        (" ".join(text.splitlines()), p)
        for text, p in sources
        if " ".join(text.splitlines()) != text
    ]
    captured, captured_texts = _captured_probes(
        [value, detail, *(t for item in also for t in item[:2])]
    )
    taken = {probe for probe, _ in captured}
    probes: list[tuple[str, bool]] = []
    words: set[str] = set()
    kept: set[str] = set()
    # A login is never masked, in any field (owner ruling 2026-11-18: the
    # username is the username, whatever the password contains, and the
    # password is masked whatever the username contains): a source's own login
    # is no probe even where its secret half equals or holds it. A probe stays
    # when another source requires it as a secret (a new password that is an
    # old entry's login).
    as_login: set[str] = set()
    as_secret: set[str] = set()
    user_cache: dict[str, set[str]] = {}
    for text, is_prose in sources:
        own = _value_probes(text)
        probes += own
        # A line-joined copy names the same usernames as its source text.
        flat = " ".join(text.splitlines())
        users = user_cache.get(flat)
        if users is None:
            users = user_cache[flat] = _usernames(text)
        parts = {probe for probe, _ in _secret_parts(text)}
        as_login |= {probe for probe, _ in own if probe in users}
        as_secret |= {probe for probe, _ in own if probe not in users}
        skip = (
            _prose_words(own, {_normalise(f) for f in _decoded(text.strip())}, taken | parts)
            if is_prose
            else frozenset()
        )
        words |= skip
        kept |= {probe for probe, _ in own if probe not in skip}
    exempt = frozenset(words - kept)
    logins = as_login - as_secret
    whole = {_normalise(form) for form in _decoded(value.strip())}
    named = [(p, w) for p, w in probes if p not in logins or p in whole]
    secrets = [text for text, _ in sources[1:]] + captured_texts
    return (
        ValueMask(value, probes=named, captured=captured, exempt=exempt, secrets=secrets),
        ValueMask(value, probes=named, captured=captured, exempt=exempt, secrets=secrets),
    )


def historical_name_tail(name: str, value: str, detail: str) -> str | None:
    """A final token possibly cut mid-secret by the old extraction formatter."""
    words = name.split()
    if not words or len(name) > 120:
        return None
    token = words[-1]
    captured, _ = _captured_probes([value, detail])
    logins = _usernames(value)
    probes = {
        probe for probe, _ in [*_value_probes(value), *captured]
        if probe not in logins
    }
    # Extraction took up to 120 characters from an entity, or 80 characters
    # (sometimes cut earlier at punctuation) from content. Require four
    # matching characters before treating a terminal fragment as a secret.
    for decoded in _decoded(token):
        text = _normalise(decoded)
        for length in range(_MIN_TOKEN, len(text) + 1):
            fragment = text[-length:]
            if any(len(probe) > length and probe.startswith(fragment) for probe in probes):
                return token
    return None


#: Hangul medial and final jamo: they compose with the jamo before them.
_JAMO_TAIL = re.compile(r"[ᅠ-ᇿힰ-퟿]")


def _clusters(text: str) -> list[tuple[int, int]]:
    """``text`` cut before every character that NFKC cannot compose with the
    one before it: a letter, its combining marks and any format characters
    between them (or a run of Hangul jamo) stay one unit, as they normalise
    together."""
    units: list[tuple[int, int]] = []
    for i, char in enumerate(text):
        if units and (
            unicodedata.combining(char) or _JAMO_TAIL.match(char) or unicodedata.category(char) == "Cf"
        ):
            units[-1] = (units[-1][0], i + 1)
        else:
            units.append((i, i + 1))
    return units


def _units_normalised(text: str, units: list[tuple[int, int]]) -> tuple[str, list[int], list[int]]:
    """``text`` normalised one unit at a time as ``_normalise`` does, and for each
    normalised character the original (start, stop) of the unit it came from. A
    whitespace run reads as one space, so a mask over it covers the whole run."""
    out: list[str] = []
    starts: list[int] = []
    stops: list[int] = []
    for start, stop in units:
        for folded in _plain(text[start:stop]):
            if folded.isspace():
                if out and out[-1] == " ":
                    stops[-1] = max(stops[-1], stop)
                    continue
                folded = " "
            out.append(folded)
            starts.append(start)
            stops.append(stop)
    return "".join(out), starts, stops


def _normalised_with_origins(text: str) -> tuple[str, list[int] | range, list[int] | range]:
    """``text`` normalised as ``_normalise`` does, and for each normalised
    character the original (start, stop) it came from, so a mask over a match
    covers every original character that made it (a letter and its combining
    marks alike). Normalised by letter clusters; where NFKC still reads the text
    differently as a whole, by whitespace tokens, and failing that the whole
    text is one unit (a match then masks the whole field, never a part)."""
    if text.isascii() and not _SPACING.search(text):
        # ASCII normalises to its lower case, character for character.
        return text.lower(), range(len(text)), range(1, len(text) + 1)
    whole = _normalise(text)
    for units in (
        lambda: _clusters(text),
        lambda: [m.span() for m in re.finditer(r"\S+|\s+", text)],
    ):
        normalised, starts, stops = _units_normalised(text, units())
        if normalised == whole:
            return normalised, starts, stops
    return whole, [0] * len(whole), [len(text)] * len(whole)
def _merged(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """``spans`` sorted, with every overlapping or touching pair joined."""
    merged: list[list[int]] = []
    for start, stop in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], stop)
        else:
            merged.append([start, stop])
    return [(start, stop) for start, stop in merged]


def _mask_spans(text: str, spans: list[tuple[int, int]]) -> str:
    """``text`` with the (merged) spans replaced by the mask, in one join."""
    pieces, at = [], 0
    for start, stop in _merged(spans):
        pieces += [text[at:start], HELD_MASK]
        at = stop
    return "".join(pieces) + text[at:]


def _rendered(text: str, spans: list[tuple[int, int]]) -> tuple[str, list[int], list[int]]:
    """(``text`` with the merged spans masked, and for each of its characters
    the original offset it starts at and the one it ends at): a mask's
    characters all start at its span's start and end at its stop."""
    pieces: list[str] = []
    ostart: list[int] = []
    oend: list[int] = []
    at = 0
    for start, stop in _merged(spans):
        pieces += [text[at:start], HELD_MASK]
        ostart += [*range(at, start), *[start] * len(HELD_MASK)]
        oend += [*range(at + 1, start + 1), *[stop] * len(HELD_MASK)]
        at = stop
    pieces.append(text[at:])
    ostart += range(at, len(text))
    oend += range(at + 1, len(text) + 1)
    return "".join(pieces), ostart, oend


def mask_value_spans(value: str, text: str, *, login_exempt: bool = False) -> str:
    """``text`` with every span of ``value`` masked (``ValueMask.mask``)."""
    if not text or not value or not value.strip():
        return text
    return ValueMask(value, login_exempt=login_exempt).mask(text)


def _as_mask(value: str | ValueMask) -> ValueMask:
    return value if isinstance(value, ValueMask) else ValueMask(value)


def _mask_tag(mask: ValueMask, tag: object) -> object | None:
    """A tag with its value spans masked, at any nesting. None for a tag that
    was nothing but the value: dropping it loses nothing, it had no other
    content."""
    masked = mask.mask_field(tag)
    if masked != tag and isinstance(masked, str) and not masked.replace(HELD_MASK, "").strip():
        return None
    return masked


#: A credential's tags are masked as a whole list, and only then capped; the
#: originals are held in the secret row's meta.
MAX_TAGS = 64
MAX_TAG_CHARS = 256


#: Times ``cap_masked`` masks a cut again before it holds the whole field out.
_CAP_PASSES = 8


def _cut(text: str, limit: int) -> str:
    """``text`` cut to ``limit`` characters, never through a mask: a cut that
    would split one cuts before it."""
    if len(text) <= limit:
        return text
    # The last mask that starts before the cut: when it runs past it, cut before it.
    at = text.rfind(HELD_MASK, 0, limit + len(HELD_MASK) - 1)
    if at != -1 and at < limit < at + len(HELD_MASK):
        limit = at
    return text[:limit]


def cap_masked(text: str, limit: int, mask: ValueMask | None = None) -> str:
    """``text`` (already masked) cut to ``limit`` characters, never through a
    mask. Masking runs on the WHOLE text first, so the cut never leaves part of
    a secret; but a cut can MAKE a match ("tigers" cut to "tiger", a whole-word
    value). Given ``mask``, a cut that carries the value is masked again and cut
    again, up to ``_CAP_PASSES`` times, and is ``HELD_MASK`` if it still
    carries it. Without ``mask`` nothing is checked after the cut."""
    cut = _cut(text, limit)
    if mask is None:
        return cut
    for _ in range(_CAP_PASSES):
        if not mask.carries(cut):
            return cut
        cut = _cut(mask.mask(cut), limit)
    if not mask.carries(cut):
        return cut
    return HELD_MASK if limit >= len(HELD_MASK) else ""


def cap_tag(tag: object, mask: ValueMask | None = None) -> object:
    """A masked tag as a credential row indexes it: at most ``MAX_TAG_CHARS``
    (a non-string one longer than that as its capped JSON text), cut with
    ``cap_masked`` (``mask``: the cut is checked against the value)."""
    if isinstance(tag, str):
        return cap_masked(tag, MAX_TAG_CHARS, mask)
    text = json.dumps(tag, ensure_ascii=False, default=str)
    return tag if len(text) <= MAX_TAG_CHARS else cap_masked(text, MAX_TAG_CHARS, mask)


#: Passes ``_serialised_clean`` makes before it gives up on a tag list.
_SERIALISED_PASSES = 4


def _serialised_clean(mask: ValueMask, tags: list) -> str | None:
    """``tags`` as JSON, checked as it is stored (``clean_tag_runs``), or None
    when the list never comes clean (the row's default tags)."""
    tags = clean_tag_runs(mask, tags, json.dumps, "[", "]")
    return None if tags is None else json.dumps(tags)


def clean_tag_runs(mask: ValueMask, tags: list, render, prefix: str, suffix: str) -> list | None:
    """``tags`` as rendered (``prefix + ", ".join(render(t)) + suffix``: their
    JSON, or the ``Tags:`` line), each run of tags a span of the value touches
    masked as one tag: rendering can complete a value no single tag carries (in
    literal quotes, or across ``", "``). None when it never comes clean."""
    tags = list(tags)
    for _ in range(_SERIALISED_PASSES):
        parts = [render(t) for t in tags]
        rendered = prefix + ", ".join(parts) + suffix
        tail = len(rendered) - len(suffix)
        # A span wholly inside the fixed frame (a value spelling "Tags") is the
        # frame, not a tag: it is never stored, so it masks nothing.
        spans = [
            (start, stop)
            for start, stop in mask.mask_spans(rendered)
            if not stop <= len(prefix) and not (suffix and start >= tail)
        ]
        if not spans:
            return tags
        bounds, at = [], len(prefix)
        for part in parts:
            bounds.append((at, at + len(part)))
            at += len(part) + 2
        runs = []
        for start, stop in spans:
            # A span in a separator or the prefix touches the tags beside it.
            hit = [i for i, (lo, hi) in enumerate(bounds) if lo - 2 < stop and hi + 2 > start]
            if not hit:
                return None
            runs.append((hit[0], hit[-1] + 1))
        merged = _merged(runs)
        if all(tags[lo:hi] == [HELD_MASK] for lo, hi in merged):
            # Only a lone mask, or the rendering's own frame, spells it.
            return None
        for lo, hi in reversed(merged):
            tags[lo:hi] = [HELD_MASK]
    return None
