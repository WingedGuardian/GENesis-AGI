#!/usr/bin/env python3
"""SessionStart hook: the rules Genesis learned from the owner's corrections.

Emits the rendered learned rules (``identity.learned_read.learned_text``), the
global scope first, then the development scope. Its own SessionStart entry
gives it its own output budget, so learned rules never compete for room with,
or cut, the owner's STEERING. Each rendered file stays within 3,000 units, so
both fit; a file that does not degrades to a pointer naming it.

Silent unless there is something to say: a dispatched (background) session
gets nothing here (its learned rules reach it through its system prompt, where
that path is built), and so does a session while the ``learned_rules`` lever is
not ``live`` or no rules are rendered. An invalid or unreadable lever value
reads as ``off``, the lever's own rule, with its warning in the log. Project
hooks run only in a Genesis checkout, so the dev scope reaches sessions in a
Genesis checkout and no others.

Never silent about a loss: when the lever is ``live`` and a scope's file holds
text the reader refused or could not read (not UTF-8, no render header, over
budget, a symlinked directory), or the reader itself fails, ONE fixed-shape line
says the rules are UNKNOWN this session. It never blocks session start. Output
routes through ``scripts/hooks/hook_output.py`` (BoundedStdout).
"""

from __future__ import annotations

import os
import sys
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "hooks"))
from hook_output import BoundedStdout  # noqa: E402

_SCOPES = (
    ("global", "all sessions"),
    ("dev", "sessions in a Genesis checkout"),
)


def _holds_text(path: Path) -> bool:
    """True when *path* names something with bytes in it, or cannot be checked."""
    try:
        return os.stat(path).st_size > 0
    except FileNotFoundError:
        return False
    except OSError:
        return True


def main() -> None:
    if os.environ.get("GENESIS_CC_SESSION") == "1":
        return

    repo_src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
    if repo_src not in sys.path:
        sys.path.insert(0, repo_src)

    # The lever first, on its own: a reader that cannot import or run must not
    # speak while the lever is not `live`. An unreadable lever reads as off.
    try:
        from genesis.learning import learned_rules_config

        live = learned_rules_config.mode() == "live"
    except Exception:
        traceback.print_exc(file=sys.stderr)
        return
    if not live:
        return

    try:
        from genesis.identity.learned_read import learned_text, path_for

        blocks, lost = [], []
        for scope, applies in _SCOPES:
            text = learned_text(scope).strip()
            if text:
                blocks.append(
                    (scope, f"[Learned rules · {scope}: {applies}]\n{text}", path_for(scope))
                )
            elif _holds_text(path_for(scope)):
                lost.append(scope)
    except Exception as exc:
        BoundedStdout(label="learned-rules").emit(
            f"[Learned rules] could not be read ({type(exc).__name__[:40]}) — read "
            "'no learned rules' as UNKNOWN this session, not none. Trace in the hook debug log."
        )
        traceback.print_exc(file=sys.stderr)
        return
    if not blocks and not lost:
        return
    out = BoundedStdout(label="learned-rules")
    for scope in lost:
        out.emit(
            f"[Learned rules · {scope}] {path_for(scope)} holds text the reader refused or "
            "could not read — read 'no learned rules' as UNKNOWN this session, not none. "
            "Reason in the hook debug log."
        )
    for i, (scope, text, path) in enumerate(blocks):
        out.emit_or_degrade(
            text,
            block=f"learned:{scope}",
            divider="\n\n" if i else "",
            pointer=f"[Learned rules · {scope}: not shown for size; read {path}]",
        )


if __name__ == "__main__":
    main()
