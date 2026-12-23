"""Only a signed-in owner's dashboard resolve is recorded as a dismiss."""

from __future__ import annotations

import pytest

from genesis.dashboard.routes import observations as route


@pytest.mark.parametrize("verified", [True, False])
def test_owner_dismiss_follows_a_verified_session(monkeypatch, verified):
    monkeypatch.setattr("genesis.dashboard.auth.has_verified_credential", lambda: verified)
    assert route._owner_dismiss() is verified


@pytest.mark.parametrize(("value", "expected"), [("seen", "seen"), ("", ""), (None, ""), (["x"], "")])
def test_notes_are_text_or_empty(value, expected):
    assert route._notes(value) == expected
