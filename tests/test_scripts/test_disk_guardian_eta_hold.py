"""scripts/lib/disk_guardian.sh — an ORANGE raised by time-to-full alone waits.

One bounded burst (a ~1 GB database dump on a disk with tens of GB free) made the
time-to-full projection read "full within the hour" for 20 s to about a minute and
paged ORANGE each time. dg_eta_orange_hold acts on such an ORANGE as YELLOW until
it has lasted DG_ETA_ORANGE_HOLD_S. An ORANGE from free space, and RED, never wait.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
_LIB = _SCRIPTS / "lib" / "disk_guardian.sh"


def _hold(tmp_path: Path, floor: str, tier: str, now: int, hold_s: str | None = None) -> str:
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "DG_STATE_DIR": str(tmp_path / "state")}
    if hold_s is not None:
        env["DG_ETA_ORANGE_HOLD_S"] = hold_s
    snippet = f'source "{_LIB}"; dg_eta_orange_hold k1 {floor} {tier} {now}'
    proc = subprocess.run(
        ["bash", "-c", snippet], env=env, capture_output=True, text=True, check=True
    )
    return proc.stdout


def test_an_eta_orange_acts_as_yellow_until_it_has_lasted_the_hold(tmp_path):
    assert _hold(tmp_path, "yellow", "orange", 1000) == "yellow"
    assert _hold(tmp_path, "yellow", "orange", 1089) == "yellow"
    assert _hold(tmp_path, "yellow", "orange", 1090) == "orange"
    assert _hold(tmp_path, "yellow", "orange", 1500) == "orange"


def test_a_burst_that_ends_starts_the_next_hold_afresh(tmp_path):
    assert _hold(tmp_path, "yellow", "orange", 1000) == "yellow"
    assert _hold(tmp_path, "yellow", "yellow", 1050) == "yellow"
    assert not (tmp_path / "state" / "etahold_k1").exists()
    assert _hold(tmp_path, "yellow", "orange", 1100) == "yellow"
    assert _hold(tmp_path, "yellow", "orange", 1189) == "yellow"


@pytest.mark.parametrize(
    "floor, tier",
    [
        ("orange", "orange"),
        ("orange", "red"),
        ("red", "red"),
        ("yellow", "red"),
        ("green", "yellow"),
    ],
)
def test_free_space_orange_and_any_red_are_never_held(tmp_path, floor, tier):
    assert _hold(tmp_path, floor, tier, 1000) == tier


def test_the_hold_survives_a_restart_and_a_bad_state_file_restarts_it(tmp_path):
    assert _hold(tmp_path, "yellow", "orange", 1000) == "yellow"
    assert (tmp_path / "state" / "etahold_k1").read_text().strip() == "1000"
    assert _hold(tmp_path, "yellow", "orange", 1095) == "orange"
    (tmp_path / "state" / "etahold_k1").write_text("garbage\n")
    assert _hold(tmp_path, "yellow", "orange", 2000) == "yellow"
    (tmp_path / "state" / "etahold_k1").write_text("9999\n")  # clock went back
    assert _hold(tmp_path, "yellow", "orange", 3000) == "yellow"


def test_a_hold_that_cannot_be_saved_does_not_hold(tmp_path):
    # A full or read-only state disk: an unrecorded start would restart on every
    # poll and the ORANGE would never page, so it acts at once instead.
    (tmp_path / "state").write_text("not a directory\n")
    assert _hold(tmp_path, "yellow", "orange", 1000) == "orange"
    assert _hold(tmp_path, "yellow", "orange", 1005) == "orange"


def test_the_hold_is_configurable_and_zero_turns_it_off(tmp_path):
    assert _hold(tmp_path, "yellow", "orange", 1000, hold_s="0") == "orange"


@pytest.mark.parametrize("bad", ["abc", "090", "-5", ""])
def test_an_unusable_hold_value_falls_back_to_the_default(tmp_path, bad):
    assert _hold(tmp_path, "yellow", "orange", 1000, hold_s=bad) == "yellow"
    assert _hold(tmp_path, "yellow", "orange", 1090, hold_s=bad) == "orange"


def test_the_watchgod_tiers_through_the_hold():
    text = (_SCRIPTS / "tmp_watchgod.sh").read_text()
    assert 'raw_tier="$(dg_tier "$floor" "$etat")"' in text
    assert 'tier="$(dg_eta_orange_hold "$key" "$floor" "$raw_tier" "$now")"' in text
    # The runaway response acts on the unheld tier: a runaway is what it is for.
    assert 'RW_TIER[$key]="$raw_tier"' in text
    assert '"$DG_STATE_DIR"/etahold_*' in text
    # A registered tunable: a value removed from watchgod.conf does not linger.
    assert "DG_ETA_ORANGE_HOLD_S:90:0" in text
    assert "DG_ETA_ORANGE_HOLD_S" in text.split("_WG_TUNABLES=", 1)[1].split('"', 2)[1]
