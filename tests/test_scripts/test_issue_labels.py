"""The required-label rule: one file, one rule, read the same way by every filing path."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.conftest import private_module

_ROOT = Path(__file__).resolve().parents[2]
labels = private_module("issue_labels_under_test", _ROOT / "scripts" / "issue_labels.py")

FULL = ["kind:gap", "area:memory", "source:session", "priority:normal"]


@pytest.fixture(scope="module")
def axes():
    return labels.load()


# -- the config file -------------------------------------------------------------


def test_the_shipped_file_names_the_four_axes(axes):
    assert tuple(axes.values) == labels.AXES == ("kind", "area", "source", "priority")


def test_every_value_starts_with_its_axis_and_carries_a_definition(axes):
    for axis, names in axes.values.items():
        assert names, axis
        for name in names:
            assert name.startswith(f"{axis}:"), name
            color, description = axes.defs[name]
            assert len(color) == 6 and int(color, 16) >= 0, name
            assert description.strip(), name


def test_the_shipped_values_are_the_ruled_set(axes):
    """The set the owner's plan approval fixed; a change here is a deliberate edit."""
    assert axes.values["kind"] == (
        "kind:defect",
        "kind:gap",
        "kind:hardening",
        "kind:docs",
        "kind:tracking",
    )
    assert set(axes.values["area"]) == {
        "area:memory",
        "area:dashboard",
        "area:runtime",
        "area:guardian",
        "area:autonomy",
        "area:channels",
        "area:knowledge",
        "area:eval",
        "area:tooling",
        "area:gates",
        "area:other",
    }
    assert axes.values["source"] == (
        "source:owner",
        "source:session",
        "source:review",
        "source:contributor",
        "source:validation",
        "source:ci",
    )
    assert axes.values["priority"] == ("priority:high", "priority:normal", "priority:low")


@pytest.mark.parametrize(
    "text, why",
    [
        ("", "empty"),
        ("axes: []\n", "not a mapping"),
        ("axes:\n  kind: []\n", "missing axes"),
        ("{bad yaml", "unparseable"),
    ],
)
def test_a_malformed_file_raises_the_config_error(tmp_path, text, why):
    path = tmp_path / "labels.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(labels.LabelConfigError):
        labels.load(path)


def test_a_value_outside_its_axis_prefix_is_refused(tmp_path):
    text = (_ROOT / "config" / "issue_labels.yaml").read_text(encoding="utf-8")
    path = tmp_path / "labels.yaml"
    path.write_text(text.replace('"kind:docs"', '"area:docs"'), encoding="utf-8")
    with pytest.raises(labels.LabelConfigError, match="area:docs"):
        labels.load(path)


def test_a_missing_file_raises_the_config_error(tmp_path):
    with pytest.raises(labels.LabelConfigError):
        labels.load(tmp_path / "absent.yaml")


# -- gaps --------------------------------------------------------------------------


def test_a_full_set_has_no_gaps(axes):
    assert labels.gaps(FULL, axes) == {}


def test_extra_labels_outside_the_axes_stay_free(axes):
    assert labels.gaps([*FULL, "bug", "help wanted", "needs-triage"], axes) == {}


def test_each_missing_axis_is_named(axes):
    assert labels.gaps([], axes) == {a: "missing" for a in labels.AXES}
    assert labels.gaps(["kind:gap", "area:memory"], axes) == {
        "source": "missing",
        "priority": "missing",
    }


def test_two_values_on_one_axis_is_a_duplicate(axes):
    assert labels.gaps([*FULL, "kind:defect"], axes) == {"kind": "duplicate"}


def test_the_same_value_twice_is_not_a_duplicate(axes):
    assert labels.gaps([*FULL, "kind:gap", "KIND:GAP"], axes) == {}


def test_an_unknown_value_on_an_axis_is_invalid(axes):
    assert labels.gaps(["kind:bug", *FULL[1:]], axes) == {"kind": "invalid"}
    assert labels.gaps([*FULL, "kind:bug"], axes) == {"kind": "invalid"}


def test_matching_is_case_insensitive_as_gh_resolves_names(axes):
    assert labels.gaps(["Kind:Gap", "AREA:memory", "source:Session", "Priority:NORMAL"], axes) == {}


def test_blank_items_are_ignored(axes):
    assert labels.gaps([*FULL, "", "  "], axes) == {}


# -- derived ----------------------------------------------------------------------


def test_bug_or_the_bug_form_gives_defect_only_on_an_empty_kind_axis(axes):
    base = ["area:memory", "source:session", "priority:normal"]
    assert labels.derived([*base, "bug"], axes) == ["kind:defect"]
    assert labels.derived([*base, "Bug"], axes) == ["kind:defect"]
    assert labels.derived(base, axes, bug_form=True) == ["kind:defect"]
    assert labels.derived(base, axes) == []
    assert labels.derived([*base, "bug", "kind:gap"], axes) == []  # a kind is set
    assert labels.derived([*base, "bug", "kind:bug"], axes) == []  # invalid is not empty


def test_an_external_author_gives_contributor_only_on_an_empty_source_axis(axes):
    assert labels.derived(["kind:gap"], axes, external=True) == ["source:contributor"]
    assert labels.derived(["kind:gap", "source:owner"], axes, external=True) == []
    assert labels.derived(["kind:gap"], axes) == []


def test_derived_never_touches_area_or_priority(axes):
    got = labels.derived(["bug"], axes, bug_form=True, external=True)
    assert got == ["kind:defect", "source:contributor"]


# -- external_author ----------------------------------------------------------------


@pytest.mark.parametrize(
    "user_type, association, external",
    [
        ("User", "NONE", True),
        ("User", "FIRST_TIMER", True),
        ("User", "FIRST_TIME_CONTRIBUTOR", True),
        ("User", "CONTRIBUTOR", True),
        ("User", "OWNER", False),
        ("User", "MEMBER", False),
        ("User", "COLLABORATOR", False),
        ("User", "MANNEQUIN", False),
        ("Bot", "NONE", False),  # a workflow's own issue is never a contributor's
        ("Organization", "NONE", False),
        (None, "NONE", False),
        ("User", None, False),
    ],
)
def test_external_author(user_type, association, external):
    issue = {"user": {"type": user_type} if user_type else None, "author_association": association}
    assert labels.external_author(issue) is external


# -- message ------------------------------------------------------------------------


def test_the_message_names_each_problem_axis_with_its_allowed_values(axes):
    text = labels.message({"kind": "missing", "area": "duplicate", "source": "invalid"}, axes)
    assert "kind: missing" in text and "kind:defect" in text and "kind:tracking" in text
    assert "area: more than one" in text and "area:tooling" in text
    assert "source: not an allowed value" in text and "source:ci" in text
    assert "\n  priority:" not in text  # only the axes with a problem get a line
    assert "-l kind:gap -l area:memory -l source:session -l priority:normal" in text
    assert "scripts/sync_issue_labels.py" in text


def test_the_message_takes_a_caller_example(axes):
    text = labels.message({"kind": "missing"}, axes, example="--kind kind:gap")
    assert "--kind kind:gap" in text and "-l kind:gap" not in text


def test_the_epoch_is_a_utc_timestamp():
    assert len(labels.EPOCH) == 20 and labels.EPOCH.endswith("Z") and labels.EPOCH[10] == "T"


def test_a_colour_that_is_not_hex_is_refused(tmp_path):
    text = (_ROOT / "config" / "issue_labels.yaml").read_text(encoding="utf-8")
    path = tmp_path / "labels.yaml"
    path.write_text(text.replace('color: "d73a4a"', 'color: "zzzzzz"', 1), encoding="utf-8")
    with pytest.raises(labels.LabelConfigError, match="six hex digits"):
        labels.load(path)
