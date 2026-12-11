"""Identity parts of the session-start hook: the resolver's layers, steering's
own part, and the recovery text a truncated or unreadable file leaves behind.

Split from test_context_injection_budget.py, whose helpers it reuses.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from tests.test_scripts.test_context_injection_budget import _ctx, _direct_part

# ── the identity resolver (#2862) ────────────────────────────────────────


def test_identity_core_reads_the_seed_and_the_steering_layer(monkeypatch, capsys, tmp_path):
    ident = tmp_path / "identity"
    ident.mkdir()
    (ident / "SOUL.md.example").write_text("shipped soul")
    (ident / "STEERING.md").write_text("# Steering\n\n---\n\nshipped rule")
    (ident / "STEERING.local.md").write_text("local rule")
    out = _direct_part(monkeypatch, capsys, ident, "identity-core")
    assert "shipped soul" in out
    assert "shipped rule\n\n---\n\nlocal rule" in out


def test_truncation_notice_names_every_file_that_was_read(monkeypatch, capsys, tmp_path):
    ident = tmp_path / "identity"
    ident.mkdir()
    (ident / "SOUL.md").write_text("soul")
    (ident / "STEERING.md").write_text("# Steering")
    (ident / "STEERING.local.md").write_text("R" * 12_000)
    out = _direct_part(monkeypatch, capsys, ident, "identity-core")
    assert f"read {ident / 'STEERING.md'} and {ident / 'STEERING.local.md'} directly." in out
    assert _ctx.utf16_len(out) <= _ctx._PART_BUDGET


def test_steering_notice_is_reserved_at_its_real_length(monkeypatch, capsys, tmp_path):
    """An oversized SOUL truncates to make room for STEERING's notice, which names
    STEERING.local.md too; reserving only the fixed tail cut the part hard."""
    ident = tmp_path / "identity"
    ident.mkdir()
    (ident / "SOUL.md").write_text("S" * 12_000)
    # Larger than any reserve, so STEERING itself degrades to its notice.
    (ident / "STEERING.md").write_text("# Steering\n\n---\n\n" + "R" * 2_000)
    (ident / "STEERING.local.md").write_text("local rule")
    out = _direct_part(monkeypatch, capsys, ident, "identity-core")
    assert "CUT" not in out
    assert f"{ident / 'STEERING.local.md'} directly.]_" in out
    assert _ctx.utf16_len(out) <= _ctx._PART_BUDGET


# ── steering's own part, and the legacy identity-core part ─────────────


def _soul_and_steering(tmp_path):
    ident = tmp_path / "identity"
    ident.mkdir()
    (ident / "SOUL.md").write_text("the soul text")
    (ident / "STEERING.md").write_text("# Steering\n\n---\n\nshipped rule")
    (ident / "STEERING.local.md").write_text("---\n\nlocal rule\n")
    return ident


def test_soul_part_carries_soul_only(monkeypatch, capsys, tmp_path):
    out = _direct_part(monkeypatch, capsys, _soul_and_steering(tmp_path), "soul")
    assert "the soul text" in out
    assert "shipped rule" not in out and "local rule" not in out


def test_steering_part_carries_the_shipped_and_local_rules(monkeypatch, capsys, tmp_path):
    out = _direct_part(monkeypatch, capsys, _soul_and_steering(tmp_path), "steering")
    assert "shipped rule\n\n---\n\nlocal rule" in out
    assert "the soul text" not in out


def test_legacy_identity_core_part_still_carries_both(monkeypatch, capsys, tmp_path):
    """A session whose hook wiring predates the split keeps its steering rules."""
    out = _direct_part(monkeypatch, capsys, _soul_and_steering(tmp_path), "identity-core")
    assert "the soul text" in out and "local rule" in out


def test_all_emits_soul_and_steering_once(monkeypatch, capsys, tmp_path):
    ident = _soul_and_steering(tmp_path)
    monkeypatch.setattr(_ctx, "_hook_session_id_override", None, raising=False)
    out = _direct_part(monkeypatch, capsys, ident, "all")
    assert out.count("the soul text") == 1
    assert out.count("local rule") == 1


def test_the_wired_only_form_is_its_part(monkeypatch, capsys, tmp_path):
    ident = _soul_and_steering(tmp_path)
    out = _direct_part(monkeypatch, capsys, ident, "identity-core", "--only", "steering")
    assert out.startswith("[genesis-ctx:steering")
    assert "local rule" in out and "the soul text" not in out


def test_an_unknown_only_value_is_a_miswire(monkeypatch, capsys, tmp_path):
    ident = _soul_and_steering(tmp_path)
    out = _direct_part(monkeypatch, capsys, ident, "identity-core", "--only", "bogus")
    assert "MIS-WIRED" in out
    assert "the soul text" not in out


# ── recovery text names absolute paths (#5100) ──────────────────────────


def test_recovery_text_names_absolute_paths(monkeypatch, capsys, tmp_path):
    """A session in a worktree must be able to open what the notice names: the
    gitignored layers exist only in the checkout the hook reads."""
    ident = tmp_path / "identity"
    ident.mkdir()
    (ident / "SOUL.md").write_text("soul")
    (ident / "STEERING.md").write_text("# Steering")
    (ident / "STEERING.local.md").write_text("R" * 12_000)
    out = _direct_part(monkeypatch, capsys, ident, "steering")
    named = out.split("read ", 1)[1].split(" directly", 1)[0].split(" and ")
    assert named and all(Path(n).is_absolute() and Path(n).exists() for n in named), named


def test_an_unreadable_local_layer_is_named_in_its_alert(monkeypatch, capsys, tmp_path):
    ident = tmp_path / "identity"
    ident.mkdir()
    (ident / "STEERING.md").write_text("# Steering")
    local = ident / "STEERING.local.md"
    local.write_text("rule")
    real = _ctx._identity_paths

    def failing_reader():
        ipaths = real()

        def read_identity(name, directory):
            if name == "STEERING.md":
                raise PermissionError(13, "Permission denied", str(local))
            return ipaths.read_identity(name, directory)

        return type("P", (), {"read_identity": staticmethod(read_identity),
                              "effective_sources": staticmethod(ipaths.effective_sources)})

    monkeypatch.setattr(_ctx, "_identity_paths", failing_reader)
    out = _direct_part(monkeypatch, capsys, ident, "steering")
    assert "`STEERING.local.md` could not be read" in out
    assert f"Read {local} directly" in out
    assert os.path.isabs(str(local))


def test_a_broken_resolver_alert_names_the_file_by_absolute_path(monkeypatch, capsys, tmp_path):
    ident = tmp_path / "identity"
    ident.mkdir()

    def broken():
        raise ImportError("boom")

    monkeypatch.setattr(_ctx, "_identity_paths", broken)
    out = _direct_part(monkeypatch, capsys, ident, "steering")
    assert f"Tell the user; {_ctx._IDENTITY_PATHS_PY} is broken." in out
    assert Path(str(_ctx._IDENTITY_PATHS_PY)).is_absolute()


@pytest.mark.parametrize(
    ("bad", "others"),
    [
        ("STEERING.local.md", {"STEERING.md": "# Steering"}),
        ("SOUL.md.example", {}),
    ],
)
def test_a_decode_error_names_the_file_that_failed(monkeypatch, capsys, tmp_path, bad, others):
    """A UnicodeDecodeError carries no filename; the alert must still name the
    undecodable file, not the readable shipped one."""
    ident = tmp_path / "identity"
    ident.mkdir()
    for fname, text in others.items():
        (ident / fname).write_text(text)
    (ident / bad).write_bytes(b"rule \xff\xfe\n")
    part = "steering" if bad.startswith("STEERING") else "soul"
    out = _direct_part(monkeypatch, capsys, ident, part)
    assert f"`{bad}` could not be read" in out, out[-600:]
    assert f"Read {ident / bad} directly" in out
    if bad == "STEERING.local.md":
        assert "# Steering" in out
        assert "remains in effect" in out


def test_local_permission_denial_keeps_shipped_steering(monkeypatch, capsys, tmp_path):
    ident = tmp_path / "identity"
    ident.mkdir()
    (ident / "STEERING.md").write_text("# Shipped constraints\n")
    local = ident / "STEERING.local.md"
    local.write_text("Owner rule\n")
    paths = _ctx._identity_paths()
    original = paths._read_text

    def deny_local(path):
        if path == local:
            raise PermissionError(13, "Permission denied", str(local))
        return original(path)

    monkeypatch.setattr(paths, "_read_text", deny_local)
    monkeypatch.setattr(_ctx, "_identity_paths", lambda: paths)
    out = _direct_part(monkeypatch, capsys, ident, "steering")
    assert "# Shipped constraints" in out
    assert "`STEERING.local.md` could not be read" in out
    assert "Owner rule" not in out


@pytest.mark.parametrize(
    ("fifo", "bad_utf8"),
    [
        ("STEERING.local.md", None),
        ("STEERING.md", None),
        ("STEERING.md", "STEERING.local.md"),
    ],
)
def test_a_fifo_identity_file_gets_a_named_alert_without_hanging(monkeypatch, capsys, tmp_path, fifo, bad_utf8):
    """The resolver refuses a FIFO without blocking; the alert must then name it
    from the error instead of searching, which would open the FIFO and hang."""
    import signal

    ident = tmp_path / "identity"
    ident.mkdir()
    for name in ("STEERING.md", "STEERING.local.md"):
        if name not in (fifo, bad_utf8):
            (ident / name).write_text("---\n\nrule\n")
    os.mkfifo(ident / fifo)
    if bad_utf8:
        (ident / bad_utf8).write_bytes(b"rule \xff\xfe\n")

    class Hung(BaseException):
        """Not an OSError: the hook's own `except OSError` must not swallow it."""

    def hung(*_):
        raise Hung("the hook blocked on a FIFO")

    old = signal.signal(signal.SIGALRM, hung)
    signal.alarm(10)
    try:
        out = _direct_part(monkeypatch, capsys, ident, "steering")
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)
    named = bad_utf8 or fifo
    assert f"`{named}` could not be read" in out, out[-600:]
    assert f"Read {ident / named} directly" in out


def test_the_steering_size_alert_room_is_the_hooks(monkeypatch, capsys, tmp_path):
    """steering_size.STEERING_ROOM is the room the steering part really leaves
    STEERING's text: the longest resolved text it emits whole. The recovery
    header and audit line carry the identity path, about 1.5 units of room per
    path character, so the tolerance grows with this run's path."""
    from genesis.identity import steering_size
    from genesis.identity.paths import read_identity

    ident = tmp_path / "identity"
    ident.mkdir()
    (ident / "STEERING.md").write_text("# Steering\n")

    def whole(n):
        (ident / "STEERING.local.md").write_text("---\n\n" + "r" * n + "\n")
        return "truncated at" not in _direct_part(monkeypatch, capsys, ident, "steering")

    lo, hi = 0, 12_000
    while lo < hi:
        mid = (lo + hi + 1) // 2
        lo, hi = (mid, hi) if whole(mid) else (lo, mid - 1)
    whole(lo)
    room = steering_size.size(read_identity("STEERING.md", ident))
    slack = 100 + 2 * max(0, len(str(ident)) - 80)
    assert abs(steering_size.STEERING_ROOM - room) <= slack, (room, len(str(ident)))


# ── #5175: over its room, steering leaves out the OLDEST captured rules ──

_SHIPPED_STEERING = (
    "# Steering Rules\n\nShipped preamble.\n\n---\n\n## Capability Honesty\n\nNever bluff.\n"
    "\n---\n\n## Ambiguous Signals\n\nLook it up.\n"
    # A shipped block with no heading: kept under an append layer all the same.
    "\n---\n\nA plain shipped rule.\n"
)


def _rule(i: int) -> str:
    return f"Rule {i:03d}: " + "keep this owner correction whole " * 4


def _rules_layer(n: int) -> str:
    return "".join(f"---\n\n{_rule(i)}\n\n" for i in range(n))


def _assert_newest_kept(out: str, n: int, ident: Path, total: int | None = None) -> None:
    assert _ctx.utf16_len(out) <= _ctx._PART_BUDGET
    assert "CUT" not in out and "truncated at" not in out
    assert _rule(n - 1).strip() in out  # the newest, whole
    assert _rule(0).strip() not in out  # the oldest left out first
    assert f"(of {total or n}) not shown for size; read {ident / 'STEERING.local.md'} for them.]_" in out
    # Left out from the oldest end only: every kept rule is a newest suffix.
    kept = [i for i in range(n) if _rule(i).strip() in out]
    assert kept == list(range(n - len(kept), n))
    assert f"_[{(total or n) - len(kept)} older captured steering rules" in out


@pytest.mark.parametrize("part", ["steering", "identity-core"])
def test_an_append_layer_over_its_room_keeps_shipped_and_newest_rules(monkeypatch, capsys, tmp_path, part):
    ident = tmp_path / "identity"
    ident.mkdir()
    (ident / "SOUL.md").write_text("S" * 6_000)
    (ident / "STEERING.md").write_text(_SHIPPED_STEERING)
    (ident / "STEERING.local.md").write_text(_rules_layer(80))
    out = _direct_part(monkeypatch, capsys, ident, part)
    _assert_newest_kept(out, 80, ident)
    for line in ("# Steering Rules", "## Capability Honesty", "Never bluff.", "## Ambiguous Signals", "A plain shipped rule."):
        assert line in out
    # The notice stands where the left-out rules were: after the shipped text.
    assert out.index("A plain shipped rule.") < out.index("not shown for size") < out.index(_rule(79).strip())


def test_a_replace_layer_over_its_room_keeps_its_sections_and_newest_rules(monkeypatch, capsys, tmp_path):
    """The dashboard writes a replace layer as the marker plus the whole text,
    shipped sections included; those are the OLDEST blocks and must not go."""
    ident = tmp_path / "identity"
    ident.mkdir()
    (ident / "STEERING.md").write_text(_SHIPPED_STEERING)
    (ident / "STEERING.local.md").write_text(
        "<!-- genesis: replace -->\n" + _SHIPPED_STEERING.replace("Never bluff.", "Never bluff, edited.")
        + "\n" + _rules_layer(70)
    )
    out = _direct_part(monkeypatch, capsys, ident, "steering")
    # A replace layer never opens the shipped file, so only a heading or a note
    # marks structure there: the copied heading-less block counts as a rule (71),
    # and as the oldest it is the first left out.
    _assert_newest_kept(out, 70, ident, total=71)
    assert "A plain shipped rule." not in out
    assert "_[The shipped STEERING.md is replaced by STEERING.local.md.]_" in out
    for line in ("# Steering Rules", "## Capability Honesty", "Never bluff, edited.", "## Ambiguous Signals"):
        assert line in out


def test_steering_that_fits_is_emitted_as_the_resolver_reads_it(monkeypatch, capsys, tmp_path):
    ident = tmp_path / "identity"
    ident.mkdir()
    (ident / "STEERING.md").write_text(_SHIPPED_STEERING)
    (ident / "STEERING.local.md").write_text(_rules_layer(5))
    out = _direct_part(monkeypatch, capsys, ident, "steering")
    resolved = _ctx._identity_paths().read_identity("STEERING.md", ident).strip()
    assert resolved in out and "not shown for size" not in out


def test_a_single_oversized_rule_still_truncates(monkeypatch, capsys, tmp_path):
    """The newest rule is never left out: one rule too big for the room is cut
    with the usual notice, as before."""
    ident = tmp_path / "identity"
    ident.mkdir()
    (ident / "STEERING.md").write_text(_SHIPPED_STEERING)
    (ident / "STEERING.local.md").write_text(_rules_layer(3) + "---\n\n" + "Z" * 12_000 + "\n")
    out = _direct_part(monkeypatch, capsys, ident, "steering")
    assert _ctx.utf16_len(out) <= _ctx._PART_BUDGET
    assert "_[3 older captured steering rules (of 4)" in out
    assert "Z" * 1_000 in out and "truncated at" in out
    assert "## Ambiguous Signals" in out


@pytest.mark.parametrize("missing", [("read_layers", "split_blocks", "is_structure"), ("is_structure",)])
def test_an_older_resolver_falls_back_to_the_end_cut(monkeypatch, capsys, tmp_path, missing):
    """The hook loads main's paths.py by a fixed path: one without read_layers,
    or without is_structure, must cost nothing but the new behaviour."""
    ident = tmp_path / "identity"
    ident.mkdir()
    (ident / "STEERING.md").write_text(_SHIPPED_STEERING)
    (ident / "STEERING.local.md").write_text(_rules_layer(80))
    real = _ctx._identity_paths()
    old = type(real)("old_paths")
    old.__dict__.update({k: v for k, v in vars(real).items() if k not in missing})
    monkeypatch.setattr(_ctx, "_identity_paths", lambda: old)
    out = _direct_part(monkeypatch, capsys, ident, "steering")
    assert _ctx.utf16_len(out) <= _ctx._PART_BUDGET
    assert "truncated at" in out and _rule(0).strip() in out


def test_leaving_out_rules_takes_a_few_measures_whatever_the_rule_count(monkeypatch, tmp_path):
    """Bisection, not one join and measure per rule: a quadratic loop over
    thousands of rules ran past the steering hook's 30 s timeout, which loses
    the whole part."""
    ident = tmp_path / "identity"
    ident.mkdir()
    (ident / "STEERING.md").write_text(_SHIPPED_STEERING)
    (ident / "STEERING.local.md").write_text(_rules_layer(3_000))
    monkeypatch.setattr(_ctx, "_IDENTITY_DIR", ident)
    calls = {}

    def fits(text):
        dropped = int(re.search(r"_\[(\d+) older", text).group(1))
        calls[dropped] = _ctx.utf16_len(text) <= 9_000
        return calls[dropped]

    text = _ctx._steering_within(_ctx._identity_paths(), fits)
    assert len(calls) <= 14  # 1 + ceil(log2(3_000))
    assert _ctx.utf16_len(text) <= 9_000 and _rule(2_999).strip() in text
    assert "older captured steering rules (of 3000)" in text
    # The fewest left out: leaving out one rule fewer was measured, and did not fit.
    dropped = int(re.search(r"_\[(\d+) older", text).group(1))
    assert calls[dropped] is True and calls[dropped - 1] is False


@pytest.mark.parametrize(
    ("shipped", "replace"),
    [
        (_SHIPPED_STEERING, False),
        ("", False),
        ("  \n", False),  # whitespace-only: compose returns the local layer alone
        (None, False),
        (_SHIPPED_STEERING, True),
        (None, True),  # replace with no shipped file: no note block
    ],
)
def test_the_rules_left_out_do_not_depend_on_the_compose_branch(monkeypatch, tmp_path, shipped, replace):
    """The candidates are the local layer's blocks after its first, whichever
    branch composed the text: its preamble is never left out, and every rule is."""
    from genesis.identity.paths import REPLACE_MARKER

    ident = tmp_path / "identity"
    ident.mkdir()
    if shipped is not None:
        (ident / "STEERING.md").write_text(shipped)
    body = "A hand-written preamble line\n---\nRule one\n---\nRule two\n---\nRule three\n"
    (ident / "STEERING.local.md").write_text((REPLACE_MARKER + "\n" if replace else "") + body)
    monkeypatch.setattr(_ctx, "_IDENTITY_DIR", ident)
    text = _ctx._steering_within(_ctx._identity_paths(), lambda t: False)
    assert "_[2 older captured steering rules (of 3)" in text
    assert "A hand-written preamble line" in text and "Rule three" in text
    assert "Rule one" not in text and "Rule two" not in text
