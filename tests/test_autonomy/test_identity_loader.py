"""Tests for genesis.identity.loader — IdentityLoader with STEERING.md support."""

from __future__ import annotations

from pathlib import Path

import pytest

from genesis.identity.loader import IdentityLoader, _in_force_keys, _rule_key

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_STEERING_CONTENT = """\
# Steering Rules

Hard constraints.

---

Never send emails without approval

---

Always cite sources
"""

# A structured file with ## section headers + multi-line bodies — the shape the
# 2026-06-30 incident flattened. The fixture covers parsing with a local layer.
_STRUCTURED_STEERING = """\
# Steering Rules

Hard constraints.

---

## Capability Honesty

Never claim a capability you haven't verified.
A wrong explanation is worse than no explanation.

---

## Ambiguous Signals

When a signal is ambiguous, look it up first.
"""

_SOUL_CONTENT = "You are Genesis."
_USER_CONTENT = "The user prefers concise output."


@pytest.fixture()
def identity_dir(tmp_path: Path) -> Path:
    """Create an identity directory with all three files."""
    (tmp_path / "SOUL.md").write_text(_SOUL_CONTENT, encoding="utf-8")
    (tmp_path / "USER.md").write_text(_USER_CONTENT, encoding="utf-8")
    (tmp_path / "STEERING.md").write_text(_STEERING_CONTENT, encoding="utf-8")
    return tmp_path


@pytest.fixture()
def loader(identity_dir: Path) -> IdentityLoader:
    return IdentityLoader(identity_dir=identity_dir)


# ===========================================================================
# TestSteering
# ===========================================================================


class TestSteering:
    """Loading and parsing STEERING.md."""

    def test_steering_loads(self, loader: IdentityLoader) -> None:
        text = loader.steering()
        assert "Never send emails without approval" in text
        assert "Always cite sources" in text

    def test_steering_missing_returns_empty(self, tmp_path: Path) -> None:
        loader = IdentityLoader(identity_dir=tmp_path)
        assert loader.steering() == ""

    def test_steering_rules_parsed(self, loader: IdentityLoader) -> None:
        rules = loader.steering_rules()
        assert "Never send emails without approval" in rules
        assert "Always cite sources" in rules
        assert len(rules) == 2

    def test_identity_block_includes_steering(self, loader: IdentityLoader) -> None:
        block = loader.identity_block()
        assert "Never send emails without approval" in block
        # Also verify SOUL and USER are present
        assert _SOUL_CONTENT in block
        assert _USER_CONTENT in block


# ===========================================================================
# TestStructurePreservation — regression for the 2026-06-30 STEERING flattening
# ===========================================================================


class TestStructurePreservation:
    """A structured STEERING.md (## headers + multi-line bodies) must read as
    complete blocks, including after an owner edits the local layer. The
    incident: the old per-line parser dropped every ## header and merged bodies.
    """

    @pytest.fixture()
    def structured_loader(self, tmp_path: Path) -> IdentityLoader:
        (tmp_path / "STEERING.md").write_text(_STRUCTURED_STEERING, encoding="utf-8")
        return IdentityLoader(identity_dir=tmp_path)

    def test_blocks_parsed_whole_with_headers(self, structured_loader: IdentityLoader) -> None:
        rules = structured_loader.steering_rules()
        # Two ## sections → two rule blocks, each carrying its header + body.
        assert len(rules) == 2
        assert rules[0].startswith("## Capability Honesty")
        assert "A wrong explanation is worse than no explanation." in rules[0]
        assert rules[1].startswith("## Ambiguous Signals")

    def test_headers_keep_their_body_with_an_owner_local_layer(self, structured_loader):
        local = structured_loader._dir / "STEERING.local.md"
        local.write_text("Never merge to main without a PR.\n", encoding="utf-8")
        rules = structured_loader.steering_rules()
        assert len(rules) == 3
        assert rules[0].startswith("## Capability Honesty")
        assert "A wrong explanation is worse than no explanation." in rules[0]
        assert rules[1].startswith("## Ambiguous Signals")
        assert rules[-1] == "Never merge to main without a PR."


def test_rule_key_normalizes_whitespace_and_canonical_unicode_only():
    assert _rule_key("Never  touch cafe\u0301") == _rule_key("Never touch\u00a0caf\u00e9")
    assert _rule_key("Never touch \uff11") != _rule_key("Never touch 1")
    assert _rule_key("Never enable --YES") != _rule_key("Never enable --yes")


def test_in_force_keys_comparison_includes_the_first_complete_block():
    text = "_[The shipped STEERING.md is replaced by STEERING.local.md.]_\n\nKeep A.\nKeep B.\n---\nOwner rule"
    assert _in_force_keys(text) == {"Keep A. Keep B.", "Owner rule"}


def test_in_force_keys_a_separator_with_trailing_spaces_still_bounds_a_block():
    assert _rule_key("Never force-push") in _in_force_keys("Preamble\n---  \n\nNever force-push\n")


def test_in_force_keys_one_line_of_a_longer_rule_is_not_that_rule():
    keys = _in_force_keys("Preamble\n---\nNever force-push\nand never rebase main\n")
    assert _rule_key("Never force-push") not in keys
    assert _rule_key("Never force-push and never rebase main") in keys


# ===========================================================================
# TestBackwardCompat
# ===========================================================================


class TestBackwardCompat:
    """SOUL.md and USER.md loading remain unchanged."""

    def test_soul_still_works(self, loader: IdentityLoader) -> None:
        assert loader.soul() == _SOUL_CONTENT

    def test_user_still_works(self, loader: IdentityLoader) -> None:
        assert loader.user() == _USER_CONTENT

    def test_reload_clears_steering(self, loader: IdentityLoader) -> None:
        # Populate all caches
        loader.soul()
        loader.user()
        loader.steering()

        # Mutate files on disk after cache is populated
        path = loader._dir / "STEERING.md"
        path.write_text("# Changed\n\n---\nNew rule only\n", encoding="utf-8")

        # Reads see the change before an explicit reload.
        assert "New rule only" in loader.steering()

        # After reload, fresh content is picked up
        loader.reload()
        assert "New rule only" in loader.steering()
