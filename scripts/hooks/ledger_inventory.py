"""Bounded session ledger inventory for the Claude and external prompt hooks."""


def _escalation_dedup_key(ledger_id: str) -> str:
    """`follow_ups.dedup_key` linking a ledger row to its escalation follow-up.

    Inlined rather than imported: this hook is stdlib-only by design (a broken
    venv must never wedge a prompt). `genesis.session_awareness.ledger_escalation_link`
    owns the formula; `tests/test_scripts/test_urgent_alerts_charter_tag.py`
    asserts THIS function equals the package one, so a change there that this
    does not follow fails loudly instead of silently unlinking every row.
    """
    import hashlib

    return hashlib.sha256(f"ledger_escalation|{ledger_id}".encode()).hexdigest()


def inventory(conn, session_id, *, max_rows=8, max_bytes=2200, row_chars=140,
              mission_chars=80, screen=None):
    """Read from the caller's connection, within its ownership snapshot."""
    row = conn.execute(
        "SELECT mission, origin_prompt, compaction_count FROM session_charters"
        " WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    if row is None:
        return
    rows = conn.execute(
        # ORDER BY created_at, id — see the same query in
        # genesis_session_context.py. `created_at` ties (rows added in
        # the same second), and at the LIMIT a tie makes the rendered
        # SUBSET arbitrary: the inventory can list a different set of
        # rows on each prompt while the ledger has not changed. The id
        # is unique, so it settles the order.
        "SELECT id, text, status FROM session_ledger WHERE session_id = ?"
        " AND status IN ('open','in_progress') ORDER BY created_at, id LIMIT ?",
        (session_id, max_rows),
    ).fetchall()
    (open_n,) = conn.execute(
        "SELECT COUNT(*) FROM session_ledger WHERE session_id = ?"
        " AND status IN ('open','in_progress')",
        (session_id,),
    ).fetchone()
    escalations = {}
    try:
        # Own guard: an install without the follow_ups table (or without
        # the dedup index) renders exactly as it did before.
        keys = {_escalation_dedup_key(str(r[0])): str(r[0]) for r in rows}
        if keys:
            placeholders = ",".join("?" * len(keys))
            for fid, dk in conn.execute(
                "SELECT id, dedup_key FROM follow_ups"  # noqa: S608
                # Interpolates only '?' placeholders; values are bound.
                f" WHERE dedup_key IN ({placeholders})",
                tuple(keys),
            ).fetchall():
                if keys.get(dk):
                    escalations[keys[dk]] = str(fid)
    except Exception:
        escalations = {}
    mission, origin, compactions = row[0], row[1], row[2] or 0
    external = screen is not None
    if external:
        # Check both forms before clipping. A partial secret can no longer
        # match the full known value in the final rendered inventory.
        fields = [mission or "", *(text for _, text, _ in rows)]
        screen("\n".join(fields + [" ".join(value.split()) for value in fields]))
    # One line, like the ledger rows below: any session may write a
    # foreground session's mission, and a kept newline would print a line
    # of its own that reads as Genesis's.
    label = " ".join((mission or "").split())
    first_line = next((ln for ln in (origin or "").strip().splitlines() if ln.strip()), "")
    if not external and not label and not first_line:
        # A STUB row: the PreCompact hook creates the row and fills the
        # origin later, so "no mission" here does not mean drift \u2014 it means
        # there is no charter yet. Checked BEFORE the drift branch, which
        # would otherwise nag about an unset mission on a charter that does
        # not exist (caught by the omission-matrix test).
        return
    if label:
        label = "mission: " + label[:mission_chars] + (
            "\u2026" if len(label) > mission_chars else ""
        )
    elif external:
        label = "mission unset"
    elif compactions >= 1:
        label = (
            f"mission: UNSET after {compactions} compactions"
            " \u2014 session_charter_update"
        )
    else:
        snippet = first_line[:60] + ("\u2026" if len(first_line) > 60 else "")
        label = f'origin: "{snippet}"'

    head = f"[Ledger open: {open_n} | {label}]"
    body_lines = []
    for rid, text, status in rows:
        mark = " [~]" if status == "in_progress" else ""
        # Collapse whitespace at RENDER. `db/crud/session_charters._one_line`
        # applies this on WRITE, which cannot reach rows already at rest: on
        # an install upgraded across that change a legacy row still carries
        # its embedded newline, and this tag emits one line PER ROW — so the
        # row renders as two and the second reads as a genuine ledger row in
        # Genesis's own voice. Inlined because this hook is stdlib-only by
        # design; same formula as the write side and as the charter block's
        # `_row_one_line`, pinned by a parity test.
        body = " ".join(str(text or "").split())
        if len(body) > row_chars:
            body = body[:row_chars] + "\u2026"
        link = ""
        fid = escalations.get(str(rid))
        if fid:
            link = f" \u2192 escalated: follow_up {fid}"
        # FULL ids, not an 8-char prefix. `session_ledger_update` passes its
        # argument straight into `WHERE id = ?` with no prefix resolution,
        # so a prefix shown here returns "No ledger item with id ..." \u2014 an
        # inventory whose whole purpose is letting the next turn CLOSE a row
        # must name something that tool accepts.
        body_lines.append(f"- {rid}{mark} {body}{link}")

    # Trim rows to fit the byte cap, then RECOMPUTE the overflow pointer for
    # what actually rendered. A first version popped lines off the end, which
    # ate the pointer FIRST and left a truncated list looking complete \u2014
    # count-instead-of-inventory reintroduced by the very cap meant to keep
    # the inventory affordable (MEASURED: 12 open rows rendered as 7, no
    # pointer). The pointer is the one line that must survive: it is what
    # says "this list is not all of it".
    def _assemble(lines: list[str]) -> str:
        shown = len(lines)
        tail = (
            [
                f"\u2026and {open_n - shown} more \u2014"
                + (" see session_charter" if external else f" see ~/.genesis/sessions/{session_id}/charter.md")
            ]
            if open_n > shown
            else []
        )
        return "\n".join([head, *lines, *tail])

    tag = _assemble(body_lines)
    while len(tag.encode("utf-8")) > max_bytes and body_lines:
        body_lines.pop()
        tag = _assemble(body_lines)
    return tag
