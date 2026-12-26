"""One fail-closed scrub for text that leaves this install for a model provider.

Moved unchanged from ``memory/ruling_judge.py`` so every sender shares one
pipeline (the ruling judge, and the inbox second opinion, #2802): this
install's known secret values, the shared credential scrubber (withheld if it
cannot load), location and email placeholders, then a final scan. ``clean``
returns the text to send, or None when it must not leave.
"""

from __future__ import annotations

import hashlib
import importlib.util
import logging
from pathlib import Path
from typing import Any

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
