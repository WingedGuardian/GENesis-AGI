"""Identity parts of the session-start hook: the resolver's layers, steering's
own part, and the recovery text a truncated or unreadable file leaves behind.

Split from test_context_injection_budget.py, whose helpers it reuses.
"""

from __future__ import annotations

import os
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
