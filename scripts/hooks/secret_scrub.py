#!/usr/bin/env python3
"""Stdlib-only credential/secret scrubber for CC hooks.

Hooks that persist tool activity (session telemetry, audit trails) can
incidentally capture secrets — a ``cat secrets.env``, an ``export API_KEY=…``,
a token echoed in command output. Once such text lands in a per-session JSONL
or the DB it flows into memory extraction and proactive recall, i.e. it leaks
into places with a much longer life than the transcript. This module redacts
the high-confidence secret shapes BEFORE any such capture.

Design constraints:
- **Stdlib only, import-light.** Hooks run on a <50ms budget and must not
  import ``genesis`` (heavy) or touch the network. So the detection patterns
  are copied from ``src/genesis/memory/reference_extraction.py`` rather than
  imported. Keep the two in rough sync — this file favors RECALL (redact a
  little too eagerly) because a missed secret is worse than a redacted
  non-secret in low-stakes telemetry, whereas the extraction classifier favors
  precision (it fabricates references on false positives).
- **Fail-safe, never crash.** ``scrub`` returns a fully-withheld placeholder if
  its own regex work raises, never the raw input; ``is_secret_path`` /
  ``command_touches_secret`` return conservative booleans.
- **One secret-filename vocabulary.** ``is_secret_path`` is the single source of
  truth; ``command_touches_secret`` reuses it (tokenizes the command and asks
  ``is_secret_path`` per token) so the two can never drift apart.

Two layers callers combine:
1. ``is_secret_path`` / ``command_touches_secret`` — flag inputs whose *bodies*
   are secret by nature (``.env``, ``*.pem``, ``id_ed25519``, ``cat secrets``),
   so the caller can skip capturing the body entirely.
2. ``scrub`` — redact inline secret shapes from whatever text IS captured.
"""

from __future__ import annotations

import re
from bisect import bisect_right

_REDACTED = "[REDACTED]"

# ── Detection patterns ───────────────────────────────────────────────────────
#
# THREE files carry credential-detection patterns, and they are NOT all the
# same by design. Enumerated, with what each does on a match:
#   * this file                              — REDACTS captured telemetry
#   * ``src/genesis/security/output_scanner.py``  — FLAGS outbound content
#   * ``src/genesis/memory/reference_extraction.py`` — WRITES a stored reference
# The first two favour recall: over-matching costs a redaction or a flag. The
# third acts on a match by creating a record the user sees, so it favours
# precision and deliberately keeps a NARROWER class (its own comment explains
# the split). Duplicated rather than imported so this hook stays stdlib-only.
# Change a shape here, decide explicitly for the other two — do not paste.
#
# The STRUCTURED class is redaction-only and has no twin: it exists because a
# captured terminal stream carries credentials with no label and no vendor
# prefix, which is not a shape the capture-side classifier needs to recognise.

# Known key prefixes — format-only, near-certain real credentials. The whole
# match is the secret, so it is redacted wholesale.
# The character class after a prefix MUST admit ``-`` and ``_``: modern keys
# namespace themselves with interior separators (``sk-ant-…``, ``sk-or-v1-…``,
# ``sk-proj-…``), so an [A-Za-z0-9]-only class stops at the first hyphen — only
# a few characters in — and never reaches the length floor. The token then
# passes through whole. Prefixes are anchored on the left so a longer ALNUM run
# cannot part-match into one — but `-` is deliberately NOT excluded: a token on
# a git-diff line arrives as `-<token>`/`+<token>` with no separator, and pane
# tails routinely hold diff output. Excluding `-` regressed those to raw
# (measured against the shipping version). Over-matching after a hyphen costs a
# redaction, which is this file's cheap direction.
# The anchor also accepts a key right after an escape that ends in a letter or
# digit: a terminal colour or erase sequence (its final letter after a parameter
# or ``[``), a serialized ``\n``/``\uXXXX``/``\xXX`` escape, a ``%XX``
# percent-escape, or a short ESC sequence (``ESC 7``, ``ESC ( B``). Without
# that, a key printed in colour, or sitting in raw JSON text after an escaped
# newline, came back whole. Fixed-width lookbehinds only
# (Python ``re``), so the colour sequence is read by its last two characters;
# the measured cost of that width is beside ``ESCAPE_BOUNDARY`` in the table.
_KNOWN_KEY_PREFIX_PATTERN = re.compile(
    r"(?=[Acdefghnprstx])"  # every prefix below starts with one of these
    r"(?:(?<![A-Za-z0-9_])"
    r"|(?<=[0-9;?\[][A-Za-z])"
    r"|(?<=\\[A-Za-z])"
    r"|(?<=\\u[0-9A-Fa-f]{4})"
    r"|(?<=\\x[0-9A-Fa-f]{2})"
    r"|(?<=%[0-9A-Fa-f]{2})"
    r"|(?<=\x1b[0-9A-Za-z])"
    r"|(?<=\x1b[\x20-\x2f][0-9A-Za-z])"
    r"|(?<=\\[0-7])|(?<=\\[0-7]{2})|(?<=\\[0-7]{3}))"
    r"(?:"
    r"gh[pousr]_[A-Za-z0-9]{30,}"  # GitHub PAT / OAuth / user / server / refresh
    r"|github_pat_[A-Za-z0-9_]{30,}"  # GitHub fine-grained PAT
    r"|glpat-[A-Za-z0-9_\-]{15,}"  # GitLab PAT
    # Hyphens are admitted deliberately: the motivating real token is
    # `sk-ant-oat01-<...>`, which a hyphen-free class cannot match at all.
    # MEASURED residual of that width, stated rather than hidden: a 20+ char
    # hyphenated slug beginning `sk-` is redacted even in prose
    # ("sk-learn-pipeline-preprocessing"). Over 779,899 tracked lines the
    # NATURAL rate of that collision is ZERO — every observed hit is a
    # deliberately adversarial lookalike in a precision-test fixture — and this
    # module favours RECALL by contract (see the header: reference_extraction
    # is the precision-favouring twin). Over-redacting a slug costs one token
    # of a 0600 diagnostic; under-redacting costs the credential.
    r"|sk-[A-Za-z0-9_\-]{20,}"  # OpenAI / Anthropic / OpenRouter / compatible
    r"|gsk_[A-Za-z0-9]{20,}"  # Groq
    r"|nvapi-[A-Za-z0-9_\-]{20,}"  # NVIDIA NIM
    r"|tvly-[A-Za-z0-9_\-]{20,}"  # Tavily
    r"|fc-[A-Za-z0-9]{24,}"  # Firecrawl (longer floor: short prefix)
    r"|hf_[A-Za-z0-9]{20,}"  # HuggingFace
    r"|xai-[A-Za-z0-9]{20,}"  # xAI
    r"|xoxb-[A-Za-z0-9\-]{20,}"  # Slack bot token
    r"|xoxp-[A-Za-z0-9\-]{20,}"  # Slack user token
    r"|AKIA[A-Z0-9]{12,}"  # AWS access key id
    r"|AIza[A-Za-z0-9_\-]{30,}"  # Google API key
    r"|di-[A-Za-z0-9]{20,}"  # DeepInfra
    # JWT. The segment repeats are BOUNDED, and the ceiling is the whole point
    # rather than a guess at real token sizes: an unbounded repeat rescans the
    # remaining suffix from every `eyJ` that never completes, which is
    # quadratic on the input that FAILS to match — the common case in ordinary
    # output. MEASURED unbounded: 48/96/192KB of failed candidates took
    # 350/1587/5319ms, so a full 256KB capture crossed the scrub timeout and
    # the entire diagnostic was withheld. 4096 is far above any real JWT
    # segment (a signature is 43 chars, a fat payload a few hundred).
    # The PAYLOAD segment is a generic base64url run, floor 2: requiring it to
    # start `eyJ` assumed the JSON claims always encode to that prefix, and an
    # empty claims object (`{}` → `e30`) or leading JSON whitespace (` {` →
    # `IH…`) are valid signed JWTs that assumption let through whole. Only the
    # HEADER keeps the `eyJ` anchor — it is what bounds the match starts, so
    # the failed-candidate cost profile is unchanged (MEASURED after the
    # change: 256KB of repeated failed candidates ≈ 0.3s, linear). Precision
    # residual, measured the same way as the pattern trades above: a dotted
    # token like `eyJournalfile.name.extension123` (8+ char base64url runs
    # around both dots) now redacts; over 825,937 tracked lines the only line
    # the widened payload segment newly matches is this comment's own example,
    # and over-redaction is this module's cheap direction.
    r"|eyJ[A-Za-z0-9_\-]{8,4096}\.[A-Za-z0-9_\-]{2,4096}\.[A-Za-z0-9_\-]{8,4096}"  # JWT
    r"|csk-[A-Za-z0-9_\-]{20,}"    # Cerebras (the shipping unanchored sk- caught
                                   # these as a SUBSTRING accident; the anchor
                                   # made that a miss, so name them explicitly)
    r"|sk_live_[A-Za-z0-9]{16,}"   # Stripe secret key
    r"|rk_live_[A-Za-z0-9]{16,}"   # Stripe restricted key
    r"|ASIA[A-Z0-9]{12,}"          # AWS STS temporary access key
    r"|npm_[A-Za-z0-9]{30,}"       # npm token
    r"|pypi-[A-Za-z0-9_\-]{40,}"   # PyPI token
    r")",
)

# PEM armour. A private-key BODY is unlabelled base64 no shape rule can own;
# the BEGIN/END armour can. The pane tail is the motivating caller:
# `cat ~/.ssh/id_ed25519` in the last 200 lines is an ordinary accident and the
# highest-value secret on the box.
#
# Scanned LINE BY LINE against literal markers, not with one cross-line regex.
# The previous form anchored a non-greedy `[\s\S]*?` body on BOTH delimiters,
# which failed in both directions at once:
#
#   PERFORMANCE — every BEGIN with no END re-scanned the rest of the input.
#   MEASURED quadratic: 25.5s on a 256KB run of repeated headers, ratio 4.0 at
#   2x input. That is past the capture timeout, so the entire diagnostic was
#   discarded — the failure the timeout exists to bound, reached by ordinary
#   input rather than an attack.
#
#   CORRECTNESS — requiring both delimiters meant a HALF-VISIBLE key never
#   matched at all, and half-visible is the NORMAL case here: the capture
#   window (`-S -200`) and the 256KB input cap both cut at arbitrary positions.
#   A key whose BEGIN scrolled off, or whose END was cut, reached the log with
#   its body intact. Both directions were reproduced on the previous code.
#
# So a marker with no partner redacts the run of key-material lines ADJACENT to
# it and stops at the first ordinary line. Fail-closed on the key material,
# bounded in blast radius: one stray marker in prose (grep output, a docstring)
# cannot blank the surrounding diagnostic. Redaction is LINE-granular, so a
# complete block written on ONE line (an env assignment with escaped newlines)
# takes the whole line — the safe direction for that shape.
_PEM_LABEL = r"(?: [A-Z0-9]{1,32}){0,4}"
# `BLOCK` covers the PGP family (`-----BEGIN PGP PRIVATE KEY BLOCK-----`), the  # pragma: allowlist secret
# armour `gpg --export-secret-keys -a` emits. The pragma above is a
# false-positive suppression, not a real key: detect-secrets' PrivateKeyDetector
# matches the ARMOUR TEXT, so naming the shape this module exists to redact is
# itself a "finding" and turned the blocking leak-detector job red. The literal
# stays — it is the whole documentation value of the line — and it is the only
# occurrence that needs the pragma, because every other spelling in this file
# interpolates `_PEM_LABEL` and so is not a contiguous match.
_PEM_BEGIN_LINE = re.compile(rf"-----BEGIN{_PEM_LABEL} PRIVATE KEY(?: BLOCK)?-----")
_PEM_END_LINE = re.compile(rf"-----END{_PEM_LABEL} PRIVATE KEY(?: BLOCK)?-----")
_PEM_MARKER_LITERAL = "PRIVATE KEY"


def _armour_line(pattern, line: str) -> bool:
    """True when this line IS an armour delimiter, rather than mentioning one.

    ONE distinction, and it replaces every "does this line look like key
    material" predicate this scanner used to carry. Those predicates were a
    defect GENERATOR rather than a set of bugs: each review round produced
    another shape they answered wrongly — armour with `Proc-Type:` metadata
    between the marker and the body, bodies carrying a log prefix, and a final
    base64 line short enough that no floor could admit it without admitting
    prose too. Answering better was the losing move; the question is gone. The
    body is never inspected at all now, so none of those shapes can matter.

    An armour delimiter ENDS its line (trailing whitespace aside). Whatever the
    capture puts BEFORE it — a log timestamp, a `journalctl` tag, a diff
    marker, a pipe gutter, an indent — is irrelevant, and that is precisely the
    class that kept breaking. A MENTION does not end the line: a grep hit
    closes a quote, source code closes a string, prose runs on into a sentence.
    Checked against both families rather than assumed.
    """
    stripped = line.rstrip()
    if not stripped.endswith("-----"):
        return False
    return bool(pattern.search(stripped))


def _redact_pem_blocks(text: str) -> str:
    """Redact private-key armour, including a key the capture window cut.

    A key missing one delimiter is the NORMAL case here, not an edge: the
    window (`-S -200`) and the byte cap both cut at arbitrary points. In that
    situation the surviving delimiter sits at one END of the capture — a key
    with no END ran off the bottom, a key with no BEGIN started above the top —
    so an unpaired delimiter redacts to that end of the input. Fail-closed, and
    it discards no diagnostic that was not already the key's own.
    """
    if _PEM_MARKER_LITERAL not in text:
        return text  # one substring scan covers every ordinary input
    lines = text.split("\n")
    out: list[str] = []
    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        if _PEM_BEGIN_LINE.search(line) and _PEM_END_LINE.search(line):
            # A whole block on ONE line — plain armour, or serialized with
            # trailing syntax (a JSON log field, an escaped env value), where
            # neither marker ends the physical line and the mention test above
            # would wave the key through. BOTH markers in one line is a closed
            # test a mention does not meet in the pinned shapes (a grep hit or
            # prose names one marker per line); the rare line that names both
            # (`grep -e BEGIN… -e END…`) is lost whole — the cheap direction,
            # pinned as a decision in the tests.
            out.append(_REDACTED)
            i += 1
            continue
        if _armour_line(_PEM_BEGIN_LINE, line):
            end = next(
                (j for j in range(i + 1, n) if _armour_line(_PEM_END_LINE, lines[j])),
                None,
            )
            out.append(_REDACTED)
            i = n if end is None else end + 1
            continue
        if _armour_line(_PEM_END_LINE, line):
            # An END nothing opened: its BEGIN was above the top of the
            # capture, so everything up to here belongs to the key.
            out = [_REDACTED]
            i += 1
            continue
        out.append(line)
        i += 1
    return "\n".join(out)



# Structured credentials — identified by SHAPE, not by a vendor prefix. Both
# carry their secret as a positional path/field component, so no label pattern
# ever sees them and no prefix class can match them.
_STRUCTURED_CREDENTIAL_PATTERN = re.compile(
    r"(?:"
    # Discord webhook: the trailing path segment IS the credential.
    # (?i:...) scoped to this alternative: schemes and hosts are
    # case-insensitive (RFC 3986) and real logs carry both forms. Scoped rather
    # than global so the alternatives below keep their exact casing semantics.
    r"(?i:https://(?:canary\.|ptb\.)?discord(?:app)?\.com/api/(?:v\d+/)?webhooks/)"
    r"\d{15,}/[A-Za-z0-9_\-]{40,}"
    # Telegram bot token: <bot-id>:<secret>. The anchor rejects only a preceding
    # DIGIT — enough to stop a match starting mid-way through a longer digit
    # run, which is all it needs to do. It must NOT reject a preceding letter:
    # the form Genesis itself builds is ``…/bot<id>:<secret>``, where the id is
    # preceded by "bot", and a word-boundary-style anchor silently passes the
    # whole token through. The floor is set from the vendor's DOCUMENTED
    # example (34 chars), not from one locally observed token, so a shorter
    # legitimate token cannot slip under it.
    r"|(?<!\d)\d{6,}:[A-Za-z0-9_\-]{30,}"
    r")",
)

# Labeled API/access/secret tokens — keep the label, redact the value.
# ``secret[_\s-]?access[_\s-]?key`` is listed explicitly (before the shorter
# ``secret[_\s-]?key``) so the AWS secret-key label is caught.
_TOKEN_LABEL = (  # noqa: S105 - credential label regex, not a value
    r"(?<![A-Za-z])(?:api[_\s-]?key|access[_\s-]?token|bearer[_\s-]?token|"  # noqa: S105
    r"secret[_\s-]?access[_\s-]?key|secret[_\s-]?key|auth[_\s-]?token|"
    r"refresh[_\s-]?token|api[_\s-]?secret|private[_\s-]?key)"
)
_CREDENTIAL_TOKEN_PATTERN = re.compile(
    # (?<![A-Za-z]) (not \b) so an underscore-joined prefix still matches, e.g.
    # the ``aws_secret_access_key`` form used in ~/.aws/credentials.
    _TOKEN_LABEL + r"\s*(?:is\s+|[:=]\s*)(?P<token>[A-Za-z0-9_\-\./+]{16,})",
    re.IGNORECASE,
)

# HTTP credential headers. Their VALUE is the secret, whatever its shape: a
# scheme plus a token (``Bearer x``, ``Basic YTpi``), a parameter list
# (``Digest username=..., response=...``, ``AWS4-HMAC-SHA256 Credential=...``)
# or cookie pairs (``SID=...; HttpOnly``). Everything from the separator to the
# END OF THE LINE is withheld, and quoting is deliberately not read: three
# review rounds each found a quoting shape (a curl argument with escaped
# quotes, an escaped quote inside a JSON value, double-encoded JSON) where a
# value grammar stopped early and let the credential through. Not finding the
# end of the value is what removes that whole class. The cost is that a
# one-line record (a serialized tool response) loses everything after such a
# header, the cheap direction. The label may sit in a quoted or escaped-quoted
# key (``'authorization': ...``, ``\"cookie\": ...``). ``credential_label_kind``
# also treats these names as token labels, so a structured member is withheld
# whatever its value looks like.
_HEADER_LABEL = r"(?<![A-Za-z])(?:(?:proxy[_\s-]?)?authorization|(?:set[_\s-]?)?cookie)"
_HEADER_PATTERN = re.compile(
    # The value may start on the NEXT line (pretty-printed JSON puts it there),
    # so the gap after the separator may hold one line break.
    _HEADER_LABEL + r"(?:\\?[\"'])?[ \t]*[:=][ \t]*(?:\r?\n[ \t]*)?(?P<value>[^\r\n]*[^\s])",
    re.IGNORECASE,
)


# A bearer credential wherever it appears, with no header label in front: a
# curl command line, a log line, a copied value. The word after "bearer" is
# withheld whatever it is. A configured bearer secret only has to be non-empty
# ASCII, so neither a length floor, nor a character class, nor a list of prose
# words can tell a credential from text: "Bearer token" may be the token. Prose
# that mentions a bearer loses the following word, the cheap direction. The
# value ends at whitespace or a quote, and an escaping backslash before a
# closing quote stays outside it, so a serialized string keeps its escapes.
_BEARER_VALUE_PATTERN = re.compile(
    r"(?<![A-Za-z])bearer[ \t]+"
    r"(?P<token>[^\s\"']+?)(?=\\[\"']|[\s\"']|\Z)",
    re.IGNORECASE,
)


# password/passphrase/pin values — keep the label, redact the value. A quoted
# value is captured whole (the quote alternatives let the value contain spaces);
# an unquoted value stops at whitespace/separator. The left anchor is
# ``(?<![A-Za-z])`` (not ``\b``) so an underscore-joined label still matches —
# e.g. the ``DB_PASSWORD`` form has no word boundary between ``_`` and ``P``.
_PASSWORD_LABEL = r"(?<![A-Za-z])(?:password|pass(?:word)?|pwd|passphrase|passcode|pin)"  # noqa: S105
_SINGLE_CREDENTIAL_PATTERN = re.compile(
    _PASSWORD_LABEL + r"\s*(?:is\s+|[:=]\s*)"
    r"(?P<value>\"[^\"]*\"|'[^']*'|[^\s,;]{4,})",
    re.IGNORECASE,
)

# "label is: value" (issue #5322): the token and password labels followed by "is:"
# or "is=", which the two rules above do not take. These rules only ADD spans (see
# ``scrub``): they are searched on the text before any rule ran, from every label,
# overlapping ones included, so a label sitting where another label's value is
# expected ("pin is: password: x") cannot hide the value after it. Each regex stops
# at the value's minimum length and the value's end comes from one scan of its run,
# shared by every label inside that run, so a long run of labels stays linear.
# "is" and its ":"/"=" stay on one line (from #5330).
_LABEL_SEPARATOR = r"\s*(?:is[^\S\r\n]*[:=]\s*|is\s+|[:=]\s*)"
_TOKEN_FLOOR_PATTERN = re.compile(
    _TOKEN_LABEL + _LABEL_SEPARATOR + r"(?P<value>[A-Za-z0-9_\-\./+]{16})", re.IGNORECASE
)
_PASSWORD_FLOOR_PATTERN = re.compile(
    _PASSWORD_LABEL + _LABEL_SEPARATOR + r"(?P<value>(?P<quoted>\"[^\"]*\"|'[^']*')|[^\s,;]{4})",
    re.IGNORECASE,
)
# A BARE ``secret`` or ``token`` label (issue #5395). Neither label group above
# carries these two words alone, so "the secret is: hunter2here" and "token: ..."
# kept their values. Adding them to either group would redact ordinary prose
# ("the secret is consistency", "a token of thanks"), so this arm has its own
# grammar. The explicit separator must end in ":" or "=" and the value must be 8
# or more credential characters, the same boundary the outbound detector draws
# for the same words (``credential_assignment`` in
# ``genesis/security/output_scanner.py``). The bare "is " form the known labels
# accept needs no colon, so it keeps their 16-character floor and leaves short
# prose words alone. The left anchor rejects a preceding letter, digit or
# underscore, so this is the BARE label only: ``GH_TOKEN: ...`` and
# ``__TOKEN: ...`` are longer names whose colon form stays prose, as the label
# fixtures pin.
# The value floors are EXACT counts, like the two rules above, not "8 or more":
# a greedy floor re-scans the whole remaining run at every label inside that
# run, which is quadratic (measured 10.6 s on an 80 KB joined record, against
# 0.03 s on main). ``_label_value_spans`` extends the matched floor to the end
# of the run from its cached run scan, so the withheld text is the same.
_BARE_LABEL = r"(?<![A-Za-z0-9_])(?:secret|token)"
_BARE_LABEL_EXPLICIT_PATTERN = re.compile(
    _BARE_LABEL + r"\s*(?:is[^\S\r\n]*[:=]|[:=])\s*(?P<value>[A-Za-z0-9_\-\./+=]{8})",
    re.IGNORECASE,
)
_BARE_LABEL_IS_PATTERN = re.compile(
    _BARE_LABEL + r"\s+is\s+(?P<value>[A-Za-z0-9_\-\./+=]{16})",
    re.IGNORECASE,
)
_LABEL_VALUE_RULES = (
    (_TOKEN_FLOOR_PATTERN, re.compile(r"[A-Za-z0-9_\-\./+]*")),
    (_PASSWORD_FLOOR_PATTERN, re.compile(r"[^\s,;]*")),
)
_BARE_LABEL_VALUE_RULES = (
    (_BARE_LABEL_EXPLICIT_PATTERN, re.compile(r"[A-Za-z0-9_\-\./+=]*")),
    (_BARE_LABEL_IS_PATTERN, re.compile(r"[A-Za-z0-9_\-\./+=]*")),
)
_ALL_LABEL_VALUE_RULES = _LABEL_VALUE_RULES + _BARE_LABEL_VALUE_RULES
# Every bare arm needs one of these two words, so one cheap scan decides
# whether the two sweeps can match at all. Without it the sweeps ran on every
# text, including the large transcripts the exit capture filter scrubs on a
# ten-second budget, where they are pure overhead: measured 8% of ``scrub`` on
# a text that carries neither word.
_BARE_LABEL_HINT = re.compile(r"secret|token", re.IGNORECASE)


def _label_value_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    if _BARE_LABEL_HINT.search(text) is not None:
        rules = _ALL_LABEL_VALUE_RULES
    else:
        rules = _LABEL_VALUE_RULES
    for pattern, run in rules:
        pos, run_start, run_end = 0, -1, -1
        while (m := pattern.search(text, pos)) is not None:
            start, end = m.span("value")
            # Resume at the VALUE, not one character after the label. A label
            # starting inside this value is still seen, while the label and its
            # separator are scanned once. Restarting at ``m.start() + 1``
            # re-scanned them at every candidate, so a record of labels sharing
            # one run was walked again from each start (the overlap Devin
            # reported on #5417). The exact floor made that walk linear; this
            # removes the wasted rescan as well.
            pos = start
            if "quoted" in pattern.groupindex and m.group("quoted") is not None:
                spans.append((start, end))
                continue
            if not run_start <= start < run_end:
                run_start, run_end = start, run.match(text, start).end()
            spans.append((start, run_end))
    return spans

# A credential label as a QUOTED KEY: a JSON member, a Python dict repr, or a
# key escaped inside a serialized string, at any realistic nesting depth
# (``{"api_key": "…"}``, ``{'DB_PASSWORD': b'…'}``, ``\\"pin\\": …``). The two
# label patterns above need the separator right after the label, so the key's
# closing quote defeated them and these values passed through whole (measured
# 2026-10-28).
# THE KEY must END at the label and sit between quotes, so ``"pin_count"`` and
# ``"password_policy"`` never match. Before the label it may carry a leading
# ``_``, and ``_`` / ``-`` / ``.`` delimited segments (``OPENAI_API_KEY``,
# ``x-api-key``, ``aws.secret_access_key``). The LONG labels (password, passwd,
# passphrase, secret) also take an undelimited prefix (``dbpassword``,
# ``mysecret``, ``userPassword``); the SHORT ones (pass, pin, key, token) do not,
# because ``"bypass"``, ``"compass"`` and ``"spin"`` would then match. So
# ``"dbpass"`` is a stated residual. Bare ``"token"`` and ``"secret"`` keys are
# redacted even when they hold a count (``{"token": 500}``): the module's
# recall-first direction.
# THE VALUE follows the header rule above, for the same reason: quoting is not
# read, and the rest of the line is withheld. A first version parsed the value as
# a string literal and a review found it ended early on the OTHER quote kind
# (``"it's a secret"``), on ``b'…'`` and on double escaping. A STRUCTURED value
# (the line opens more ``[``/``{`` than it closes) continues on later lines, so it
# is withheld until the brackets balance, at most _QUOTED_KEY_SCAN_LINES lines,
# and to that limit when they never do: a review found ``{"password": [\n
# "secret"\n]}`` leaking its next line. Brackets inside strings are counted too;
# a miscount stops late or early by a line, never earlier than the key's line.
# Linear: every scan starts at an opening quote, the repeats are bounded, and a
# match inside an already-withheld span is skipped, so each line is withheld once.
# The value STARTS at a non-space, so the whitespace gap and the value never
# compete for the same characters (an ``[^\r\n]*[^\s]`` value against a 256-space
# gap cost gap x line per attempt: measured 51 s on 5,000 lines of key + spaces).
_QUOTED_KEY_EXTRA_LABEL = r"(?<![A-Za-z])(?:client[_\s-]?secret|id[_\s-]?token|secret|token|passwd)"
_QUOTED_KEY_JOINED_LABEL = r"[A-Za-z0-9]{1,64}(?:password|passwd|passphrase|secret)"
_QUOTED_KEY_CREDENTIAL_PREFIX = (
    r"(?<=[\"'])_{0,4}(?:[A-Za-z0-9]{1,64}[_.-]){0,32}"
    r"(?:" + _TOKEN_LABEL + r"|" + _PASSWORD_LABEL + r"|" + _QUOTED_KEY_EXTRA_LABEL
    + r"|" + _QUOTED_KEY_JOINED_LABEL + r")"
    r"\\{0,15}[\"'][ \t\r\n]{0,256}[:=]"
)

_QUOTED_KEY_CREDENTIAL_PATTERN = re.compile(
    _QUOTED_KEY_CREDENTIAL_PREFIX
    + r"[ \t\r\n]{0,256}(?P<value>\S[^\r\n]*)",
    re.IGNORECASE,
)

_QUOTED_KEY_CONTINUATION_PATTERN = re.compile(
    _QUOTED_KEY_CREDENTIAL_PREFIX + r"(?P<gap>[ \t\r]{0,256})",
    re.IGNORECASE,
)

_QUOTED_KEY_SCAN_LINES = 256


def _bracket_balance(s: str) -> int:
    """Openers minus closers OUTSIDE quoted strings. A bracket inside a string
    (``"x}"``, a password containing ``{``) neither ends nor starts a structure:
    counting it let ``{"password": ["x}",`` read as closed and leak the next line
    (found by review). String state resets per line, so one stray quote cannot
    blind the rest of the scan. Linear: one pass over the line."""
    balance = 0
    quote = ""
    escaped = False
    for ch in s:
        if quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch in "[{":
            balance += 1
        elif ch in "]}":
            balance -= 1
    return balance


def _structured_value_end(text: str, end: int, balance: int) -> int:
    """Where a value that opened ``balance`` more brackets than it closed ends: the
    end of the line where the brackets balance, else of the last line scanned. A
    balanced value longer than the scan is cut at the limit and its tail is not
    withheld: a stated residual (the PEM arm owns key blocks). The returned end
    stops before a ``\\r\\n`` pair's ``\\r``, so a CRLF line ending survives."""
    for _ in range(_QUOTED_KEY_SCAN_LINES):
        if end >= len(text):
            return len(text)
        nxt = text.find("\n", end + 1)
        nxt = len(text) if nxt == -1 else nxt
        balance += _bracket_balance(text[end:nxt])
        end = nxt
        if balance <= 0:
            break
    if 0 < end < len(text) and text[end - 1] == "\r":
        end -= 1
    return end


def _quoted_key_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    pos = 0
    for m in _QUOTED_KEY_CREDENTIAL_PATTERN.finditer(text):
        start, end = m.span("value")
        if start < pos:  # inside a span already withheld
            continue
        balance = _bracket_balance(m.group("value"))
        if balance > 0:
            end = _structured_value_end(text, end, balance)
        spans.append((start, end))
        pos = end
    return spans


def _redact_quoted_key_values(text: str) -> str:
    out: list[str] = []
    pos = 0
    for start, end in _quoted_key_spans(text):
        out.append(text[pos:start])
        out.append(_REDACTED)
        pos = end
    out.append(text[pos:])
    return "".join(out)

# Credentials embedded in a URL's userinfo section (the user/password pair that
# can precede an "@" host separator). Only fires when an "@" follows, so a plain
# host-and-port URL never matches.
#
# NO LENGTH BOUND ANYWHERE, and that is the point. Two successive bounds were
# tried here and BOTH were fail-opens dressed as perf fixes: a 253 cap on the
# span after `://` (labelled "hostname" — it is the USERINFO, so the cap bought
# nothing and stopped long usernames being redacted) and then a 32 cap on the
# SCHEME (which stopped redacting any credential URL whose scheme ran longer,
# a length RFC 3986 does not limit). Each bound was added to kill a quadratic
# scan, and each one silently traded a redaction for it.
#
# The scan is gone instead of bounded: the pattern no longer matches the scheme
# AT ALL. `://` is a 3-character literal the engine can find directly, whereas a
# leading `[a-zA-Z][a-zA-Z0-9+.\-]*` re-scans the whole of every admitted-char
# run from every offset in it — that run, not the scheme's length, was the cost.
# Dropping it removes the quadratic AND the ceiling together, so there is no
# longer a length at which a real credential URL stops being redacted.
# MEASURED at 64/128/256KB on four adversarial shapes (a `://` with a long
# no-`@` tail, dense `://`, a colon storm, a long alnum run): every ratio is
# ~2.0 at 2x input, i.e. linear, and 256KB costs <15ms against a 10s timeout.
#
# Precision is unchanged by the drop: `://` in text that is not a URL is
# essentially nonexistent, and the discriminator was always the `://…:…@` shape
# rather than the scheme letters. Verified in both directions over 12 cases —
# `http://example.com/a:b@c`, `https://host:8080/path`, a bare `foo:bar@baz` and
# a plain repo URL still do NOT match.
#
# The userinfo repeat is `*`, not `+`: `https://:s3cr3t@host` (the password-only
# form a generated DSN emits, e.g. `redis://:pw@192.0.2.10:6379/0`) has an EMPTY
# username, and no other arm recognises an unlabelled password, so `+` let it
# through in plaintext.
_URL_CREDENTIAL_PATTERN = re.compile(
    r"(?P<pre>://[^:/@\s]*:)(?P<pw>[^@/\s]+)(?P<at>@)",
)

# .env-style UPPER_SNAKE=value. The bare pattern over-redacts (PYTHONPATH=…,
# EDITOR=…), so it is gated to keys whose NAME signals a secret. A quoted value
# is captured whole (so a multi-word secret like KEY='a b c' is not left with
# its tail exposed after the first space) and redacted at ANY non-zero length —
# only an EMPTY quoted value is passed through, because the corpus measurement
# behind the value floor (16 newly-unmatched assignments over 779,899 tracked
# lines) found every one of them empty: the floor's whole measured precision
# gain lives at length zero, and a higher floor quietly stopped redacting the
# short quoted secrets the parent caught (`API_KEY="abc"`, a 4-digit PIN). An
# unquoted value keeps the 6+ floor: with no closing delimiter, a short bare
# word (`API_MODE=on`) is far likelier config than credential.
# LINEAR BY CONSTRUCTION, on every character class — a perf property measured
# on one input shape is not a perf property (the first fix here benchmarked an
# all-alphanumeric run, the exact class its anchor excluded, and was quadratic
# on underscore-bearing input; TestScrubIsLinearAcrossInputShapes now spans the
# classes). Three pieces:
#   * `(?<![A-Za-z0-9])` — a run of admitted characters offers only the starts
#     the lookbehind allows, not every offset;
#   * the BOUNDED repeats `_{0,4}` and `{2,512}` — plain syntax, deliberately
#     NOT possessive. The ceiling alone is what removes the quadratic: it caps
#     the work a failed `=` can spend re-scanning the key, so cost is O(N x 512)
#     rather than O(N^2). MEASURED whole-blob, ceilings kept, no possessives:
#     39KB/78KB/156KB = 349/705/1441ms — exactly linear; a realistic 200x200
#     pane tail is 80ms and the observer hook's 2000-char cap is 15ms, against
#     a 10s scrub timeout. Possessive quantifiers (`*+`, `{m,n}+`) would shave
#     the constant but are Python 3.11+ ONLY (bpo-433030), and this module is
#     imported by whatever bare `python3` the install has — so they made the
#     scrubber fail to import on an older system interpreter, withholding every
#     captured tail. They were removed for that reason and the removal is
#     MEASURED semantically free: 0 differing outputs over 20,270 strings.
#     Pinned by TestPatternsStayPortable;
#   * the 512 ceiling — bounds the per-start scan. The ceiling CANNOT reproduce
#     the old slide-forward fail-open for ordinary names (the lookbehind blocks
#     an alnum-preceded restart, so an over-ceiling key is a CLEAN MISS, not a
#     silently disabled hint). ONE residual, accepted and pinned by
#     TestEnvKeyCeilingResidual: a >512-char key with INTERIOR underscores can
#     match a late suffix without the hint — the lookbehind deliberately admits
#     a start after `_`, which is what keeps `2FA_TOKEN=` catchable. Longest
#     real key observed on an install: 31 chars.
#
# The lookbehind admits a LEADING underscore for recall (`_MY_SECRET=…`), and
# the empty-quoted exclusion is what removes the historical noise: an empty
# quoted value (`_OAUTH_SRC=""`) is not a secret.
#
# The bound it replaces was a FAIL-OPEN, and a subtle one: capping the key did
# not merely miss long names, it slid the match FORWARD past the name's prefix,
# so `_SECRET_KEY_HINT` no longer saw SECRET_/TOKEN_ and the value stopped being
# redacted at all. Bounding a repeat that feeds a downstream semantic check can
# break the check rather than just the reach.
_ENV_LABEL = r"(?<![A-Za-z0-9])(?P<key>_{0,4}[A-Z][A-Z0-9_]{2,512})"
_ENV_ASSIGNMENT_PATTERN = re.compile(
    _ENV_LABEL + r"(?P<sep>\s*=\s*)"
    r"(?P<val>\"[^\"]+\"|'[^']+'|[^\s]{6,})",
)
_SECRET_KEY_HINT = re.compile(
    r"KEY|SECRET|TOKEN|PASSWORD|PASSWD|PASS|AUTH|API|CRED|PRIVATE", re.IGNORECASE
)


def credential_label_kind(label: str) -> str | None:
    """Recognize structured labels using the exact plain-text vocabulary.

    Structured values have no prose length floor. Environment labels retain
    uppercase/key-shape constraints; the secret hint alone is insufficient.
    """
    for kind, pattern in (
        ("token", _TOKEN_LABEL),
        ("token", _HEADER_LABEL),
        ("password", _PASSWORD_LABEL),
    ):
        if re.search(pattern + r"\s*\Z", label, re.IGNORECASE):
            return kind
    match = re.search(_ENV_LABEL + r"\s*\Z", label)
    if match and _SECRET_KEY_HINT.search(match.group("key")):
        return "env"
    # A bare "secret" or "token" member (issue #5395). The plain-text quoted-key
    # arm already treats both as credential labels and redacts their value
    # whatever it holds; structured readers must agree, or a decoded JSON member
    # named "secret" keeps a value the prose pass would have withheld.
    if re.search(_BARE_LABEL + r"\s*\Z", label, re.IGNORECASE):
        return "token"
    return None


# Files whose CONTENTS are secret by nature. ONE vocabulary, anchored per path
# segment; reused by command_touches_secret via tokenisation.
_SECRET_FILENAME_CORE = (
    r"\.env(?:\.[\w.-]+)?"  # noqa: S105 - a regex of secret FILENAMES, not a password
    r"|secrets?\.env"
    r"|[\w.-]*\.pem"
    r"|[\w.-]*\.key"
    r"|[\w.-]*\.(?:p12|pfx|jks)"
    r"|[\w.-]*\.token"
    r"|id_(?:rsa|ed25519|ecdsa|dsa)"
    r"|\.netrc|\.pgpass|\.htpasswd|\.npmrc|\.pypirc|\.git-credentials"
    r"|\.kube/config"
    r"|credentials(?:\.json)?"
)
_SECRET_FILE_RE = re.compile(rf"(?:^|/)(?:{_SECRET_FILENAME_CORE})$", re.IGNORECASE)
# Non-secret templates that share a secret-ish name.
_TEMPLATE_SUFFIX_RE = re.compile(r"\.(?:example|sample|template|dist)$", re.IGNORECASE)
# Shell metacharacters that separate command tokens.
_CMD_TOKEN_SPLIT = re.compile(r"[\s;|&()<>'\"=]+")


def _merged(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Sorted spans with overlapping ones joined; spans that only touch stay apart,
    as two substitutions in a row leave them."""
    out: list[list[int]] = []
    for start, end in sorted(s for s in spans if s[1] > s[0]):
        if out and start < out[-1][1]:
            out[-1][1] = max(out[-1][1], end)
        else:
            out.append([start, end])
    return [(s, e) for s, e in out]


def _replaced(text: str, spans: list[tuple[int, int]]) -> tuple[str, list[int]]:
    """``text`` with each span replaced by the placeholder, and where each
    placeholder starts in the result."""
    out: list[str] = []
    starts: list[int] = []
    pos = length = 0
    for start, end in spans:
        out.append(text[pos:start])
        length += start - pos
        starts.append(length)
        out.append(_REDACTED)
        length += len(_REDACTED)
        pos = end
    out.append(text[pos:])
    return "".join(out), starts


class _Redactions:
    """The rules' substitutions, kept as spans of the text they all started from.

    ``text`` is what the next rule reads: the original with every span so far
    replaced, exactly what a chain of substitutions would leave. A span a rule finds
    on ``text`` is mapped back to the original (a span inside a placeholder takes the
    whole of what that placeholder replaced), so the rules' spans can be joined with
    spans found on the original by another search."""

    def __init__(self, original: str) -> None:
        self.original = original
        self.text = original
        self.spans: list[tuple[int, int]] = []
        self._starts: list[int] = []

    def _to_original(self, pos: int, end: bool) -> int:
        point = pos - 1 if end else pos
        i = bisect_right(self._starts, point) - 1
        if i < 0:
            return pos
        placeholder_end = self._starts[i] + len(_REDACTED)
        start, stop = self.spans[i]
        if point < placeholder_end:
            return stop if end else start
        return pos + (stop - placeholder_end)

    def replace(self, spans) -> None:
        mapped = [
            (self._to_original(s, False), self._to_original(e, True)) for s, e in spans if e > s
        ]
        if mapped:
            self.spans = _merged(self.spans + mapped)
            self.text, self._starts = _replaced(self.original, self.spans)


def _secret_env_spans(text: str) -> list[tuple[int, int]]:
    return [
        m.span("val")
        for m in _ENV_ASSIGNMENT_PATTERN.finditer(text)
        if _SECRET_KEY_HINT.search(m.group("key"))
    ]


# The rules in the order ``scrub`` runs them, each returning its spans on a text.
_RULES = (
    lambda t: [m.span() for m in _KNOWN_KEY_PREFIX_PATTERN.finditer(t)],
    lambda t: [m.span() for m in _STRUCTURED_CREDENTIAL_PATTERN.finditer(t)],
    lambda t: [m.span("value") for m in _HEADER_PATTERN.finditer(t)],
    lambda t: [m.span("token") for m in _BEARER_VALUE_PATTERN.finditer(t)],
    _quoted_key_spans,
    lambda t: [m.span("token") for m in _CREDENTIAL_TOKEN_PATTERN.finditer(t)],
    lambda t: [m.span("value") for m in _SINGLE_CREDENTIAL_PATTERN.finditer(t)],
    lambda t: [m.span("pw") for m in _URL_CREDENTIAL_PATTERN.finditer(t)],
    _secret_env_spans,
)


def _quoted_key_continuations(
    line_start, line, next_start, next_line, spans, span_starts
):
    """Recover credential values on the immediate successor of a touched line."""
    out = []
    structured = []
    escaped_structured = set()
    span_index = max(0, bisect_right(span_starts, line_start) - 1)

    for match in _QUOTED_KEY_CONTINUATION_PATTERN.finditer(line):
        key_start = line_start + match.start()
        value_start = match.end()
        key_end = line_start + value_start

        # Keys and spans are ordered: advance without rescanning spans.
        while span_index < len(spans) and spans[span_index][1] <= key_start:
            span_index += 1
        if span_index == len(spans):
            break
        if spans[span_index][0] >= key_end:
            continue

        if value_start < len(line):
            if line[value_start] in "[{":
                structured.append(value_start)
                if match.start() >= 2 and line[match.start() - 2] == "\\":
                    escaped_structured.add(value_start)
            continue

        # Only a key ending at the physical line boundary can have a
        # scalar value starting on its immediate successor.
        next_value_start = len(next_line) - len(next_line.lstrip(" \t\r"))
        if len(match.group("gap")) + 1 + next_value_start > 256:
            continue
        if next_value_start == len(next_line):
            continue
        if next_line[next_value_start].isspace():
            continue

        value_end = next_line.find("\r", next_value_start)
        if value_end == -1:
            value_end = len(next_line)

        value = next_line[next_value_start:value_end].rstrip()
        if value.startswith(("'", '"')):
            close = _quoted_scalar_end(value)
            if close is not None:
                value_end = next_value_start + close

        elif value.startswith("\\") and value.lstrip("\\").startswith(("'", '"')):
            decoded, offsets = _unescape_quoted_layer(value)
            if decoded.startswith(("'", '"')):
                close = _quoted_scalar_end(decoded)
                if close is not None:
                    value_end = next_value_start + offsets[close]

        elif value.startswith(("[", "{")) or any(ch.isspace() for ch in value):
            continue

        out.append((next_start + next_value_start, next_start + value_end))

    if structured:
        closes = _structured_continuation_closes(line, next_line, set(structured))

        if escaped_structured:
            escaped_closes = _escaped_structured_continuation_closes(
                line, next_line, escaped_structured
            )
            for start, close in escaped_closes.items():
                closes[start] = max(closes.get(start, 0), close)

        last = len(line.rstrip()) - 1
        successor = next_line.lstrip(" \t").lstrip("\\")
        quoted_successor = successor.startswith(("'", '"'))

        for value_start in structured:
            close = closes.get(value_start)
            if close is not None:
                out.append((line_start + value_start, next_start + close))
            elif value_start == last and quoted_successor:
                # Preserve the recall-first fallback for ambiguous values.
                out.append((line_start + value_start, next_start + len(next_line)))

    return out


def _quoted_scalar_end(value: str) -> int | None:
    """Find a quoted scalar's end without treating escaped quotes as delimiters."""
    quote = value[0]
    escaped = False

    for i, ch in enumerate(value[1:], start=1):
        if escaped:
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == quote:
            tail = value[i + 1:].lstrip()
            if not tail or tail.startswith((",", "}", "]")):
                return i + 1
            return None

    return None


def _unescape_quoted_layer(value: str) -> tuple[str, list[int]]:
    """Decode one escaping layer and retain original character boundaries."""
    chars = []
    offsets = [0]
    i = 0

    while i < len(value):
        if (
            value[i] == "\\"
            and i + 1 < len(value)
            and value[i + 1] in "\\\"'"
        ):
            i += 1

        chars.append(value[i])
        i += 1
        offsets.append(i)

    return "".join(chars), offsets


def _escaped_structured_continuation_closes(
    line: str, next_line: str, candidates: set[int]
) -> dict[int, int]:
    """Find escaped container closes without changing original coordinates."""
    decoded_line, line_offsets = _unescape_quoted_layer(line)
    decoded_next, next_offsets = _unescape_quoted_layer(next_line)

    candidate_map = {
        i: offset
        for i, offset in enumerate(line_offsets)
        if offset in candidates
    }

    closes = _structured_continuation_closes(
        decoded_line, decoded_next, set(candidate_map)
    )

    return {
        candidate_map[start]: next_offsets[end]
        for start, end in closes.items()
    }


def _structured_continuation_closes(
    line: str, next_line: str, candidates: set[int]
) -> dict[int, int]:
    """Find candidate containers' successor closes in linear time."""
    split = len(line) + 1
    text = line + "\n" + next_line
    n = len(text)
    blocked = (-1, -1, -1)
    stops = [blocked] * (n + 1)

    # Record escaped quote positions in a single forward pass.
    escaped = bytearray(n)
    slashes = 0
    for i, ch in enumerate(text):
        if ch == "\\":
            slashes += 1
        else:
            if ch in "\"'" and slashes % 2:
                escaped[i] = 1
            slashes = 0

    quotes = {"'": -1, '"': -1}
    segment_end = n
    result = {}

    # Each entry gives the first unmatched close for three incoming
    # states: no bare token, inside a bare token, and after a bare token.
    # Scanning backwards lets nested containers and quotes reuse their
    # computed ends instead of scanning the same suffix repeatedly.
    for i in range(n - 1, -1, -1):
        ch = text[i]

        if ch == "\n":
            quotes = {"'": -1, '"': -1}
            segment_end = i

        if ch in "\"'":
            close = quotes[ch]
            jump = close + 1 if close >= 0 else min(segment_end + 1, n)
            end = stops[jump][0]
            stops[i] = (end, end, end)
            if not escaped[i]:
                quotes[ch] = i

        elif ch in "[{":
            close = stops[i + 1][0]
            if close >= 0 and (ch, text[close]) in (("[", "]"), ("{", "}")):
                if i in candidates and close >= split:
                    result[i] = close + 1 - split

                end = stops[close + 1][0]
                stops[i] = (end, end, end)

        elif ch in "]}":
            stops[i] = (i, i, i)

        elif ch in ",:=":
            end = stops[i + 1][0]
            stops[i] = (end, end, end)

        elif ch.isspace():
            start, _, gap = stops[i + 1]
            stops[i] = (start, gap, gap)

        else:
            _, bare, _ = stops[i + 1]
            stops[i] = (bare, bare, -1)

    return result


def _on_touched_lines(rule, text, starts, spans):
    """Run rules on touched lines, with narrow quoted-key successor recovery."""
    idx = set()
    for a, b in spans:
        idx.update(range(bisect_right(starts, a) - 1, bisect_right(starts, b - 1)))
    out = []
    span_starts = [a for a, _ in spans] if rule is _quoted_key_spans else None
    for i in sorted(idx):
        off = starts[i]
        end = starts[i + 1] - 1 if i + 1 < len(starts) else len(text)
        line = text[off:end]
        if line.endswith("\r"):
            line = line[:-1]
        out.extend((off + x, off + y) for x, y in rule(line))
        if rule is _quoted_key_spans and i + 1 < len(starts):
            next_off = starts[i + 1]
            next_end = starts[i + 2] - 1 if i + 2 < len(starts) else len(text)
            next_line = text[next_off:next_end]
            if next_line.endswith("\r"):
                next_line = next_line[:-1]
            out.extend(
                _quoted_key_continuations(
                    off, line, next_off, next_line, spans, span_starts
                )
            )
    return out


def scrub(text: str) -> str:
    """Redact high-confidence secret shapes from ``text``.

    Fail-safe: on any internal error returns a placeholder, never the raw input.
    """
    if not text:
        return text
    try:
        text = _redact_pem_blocks(text)
        # The rules run in order on what the earlier ones left, as they always
        # have: an earlier placeholder can let a later rule redact MORE (a label
        # glued after a key, a quote a header ate). Their spans are recorded, and
        # the "label is: value" spans, found on the text before any rule ran, are
        # joined to them once. So nothing a rule redacts is ever lost.
        #
        # An earlier placeholder can also HIDE a later rule's key: a password label
        # whose value is `abcd/DB_PASSWORD=x;<v>` is claimed up to the `;`, and the
        # env rule then never sees `DB_PASSWORD=`, so `<v>` stayed (#5777; a
        # connection URL inside a label's value lost its password the same way).
        # So once any rule has redacted something, each later rule also runs on the
        # text before any rule ran, on each line a redaction touches, and those
        # spans are joined too. Quoted credential keys get one narrow continuation
        # check to the immediate successor, anchored to the earlier redaction.
        # Outside that bounded check, only touched lines are scanned: three rules
        # (header, quoted key, env) can match across lines, and on the whole text a
        # stray bracket or quote in a log message made one run over every later
        # record main keeps (#5798 round 1: 5,519 of 20,000 generated multi-line
        # inputs lost a clean line; this pass lost 0). Before the first redaction
        # the two texts are the same, so the pass, and its line table, are skipped.
        done = _Redactions(text)
        also: list[tuple[int, int]] = []
        starts: list[int] | None = None
        for rule in _RULES:
            if done.spans:
                if starts is None:
                    starts = [0] + [i + 1 for i, c in enumerate(text) if c == "\n"]
                also.extend(_on_touched_lines(rule, text, starts, done.spans))
            done.replace(rule(done.text))
        return _replaced(text, _merged(done.spans + also + _label_value_spans(text)))[0]
    except Exception:  # noqa: BLE001 - never leak raw text on a scrub failure
        return "[scrub-error: content withheld]"


def is_secret_path(path: str) -> bool:
    """True if ``path`` names a file whose contents are secret by nature."""
    if not path:
        return False
    base = path.rsplit("/", 1)[-1]
    if _TEMPLATE_SUFFIX_RE.search(base):
        return False
    if _SECRET_FILE_RE.search(path):
        return True
    low = base.lower()
    return "secret" in low or "credential" in low


def command_touches_secret(command: str) -> bool:
    """True if any token of a shell command names a secret-bearing file — its
    output or edit body is likely to contain secrets, so the caller should not
    capture it. Tokenises on shell metacharacters and reuses ``is_secret_path``
    so the two never diverge."""
    if not command:
        return False
    return any(tok and is_secret_path(tok) for tok in _CMD_TOKEN_SPLIT.split(command))


def scrub_info(info: dict) -> dict:
    """Scrub every string value in a flat dict (in place) and return it."""
    for k, v in list(info.items()):
        if isinstance(v, str):
            info[k] = scrub(v)
    return info
