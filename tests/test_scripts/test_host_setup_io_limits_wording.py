"""host-setup.sh must not claim container IO limits were APPLIED (#4691, Acceptance 6).

Incus accepting `limits.read`/`limits.write` on the root device says nothing
about whether the host kernel can enforce them: on virtual-device storage
(device-mapper, loop, md) the limits do not apply at all. The success branch
says "configured" and points at the posture check that reports which.
"""

from __future__ import annotations

from pathlib import Path

HOST_SETUP = Path(__file__).resolve().parents[2] / "scripts" / "host-setup.sh"


def _io_limit_echoes() -> list[str]:
    return [
        line.strip()
        for line in HOST_SETUP.read_text().splitlines()
        if "IOPS limits" in line and line.strip().startswith("echo")
    ]


def test_success_branch_says_configured_not_applied():
    echoes = _io_limit_echoes()
    success = [line for line in echoes if "WARNING" not in line]
    assert success, "the IO-limit success echo is gone"
    assert all("configured" in line and "applied" not in line for line in success), success


def test_success_branch_points_at_the_posture_check():
    text = HOST_SETUP.read_text()
    assert "posture check reports whether they take effect" in text


def test_failure_branch_is_unchanged():
    failure = [line for line in _io_limit_echoes() if "WARNING" in line]
    assert failure == [
        'echo "  + Disk: $DISK (WARNING: IOPS limits not applied'
        ' — pool may not support device limits)"'
    ]
