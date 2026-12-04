"""Caller lock for the disk IO limit apply path (#5161, spec A A-7).

The only route to a Proxmox limit change is the MCP tool or its bridge route,
through the owner's APPROVE. Each hop may be called only by the hop above it,
so a new caller (an autonomous loop, a second entry point) fails here until
someone decides it belongs. Each pattern must also FIND its expected caller,
so a scan that matched nothing cannot pass.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "genesis"

# (call pattern, files allowed to contain a call, files holding the definition)
_LOCKS = [
    (
        r"\bdisk_limits_via_pipeline\(",
        {"mcp/outreach_mcp.py", "dashboard/routes/provision.py"},
        {"outreach/rpc.py"},
    ),
    (r"\bcoordinate_disk_limits\(", {"outreach/rpc.py"}, {"guardian/provisioning/container.py"}),
    (r"\brequest_disk_limits\(", {"guardian/provisioning/container.py"}, {"guardian/remote.py"}),
    (
        r"\bset_vm_disk_limits\(",
        {"guardian/provisioning/flow.py"},
        {"guardian/provisioning/base.py", "guardian/provisioning/proxmox.py"},
    ),
    (
        r"\bexecute_disk_limits_action\(",
        {"guardian/__main__.py"},
        {"guardian/provisioning/flow.py"},
    ),
    (r"provision-disk-limits", {"guardian/remote.py", "guardian/__main__.py"}, set()),
    # The bridge route's URL: a new in-process POST to it is a new caller too.
    (r"provision/disk_limits", {"mcp/outreach_mcp.py", "dashboard/routes/provision.py"}, set()),
]


def _calls(pattern: str) -> dict[str, int]:
    rx = re.compile(pattern)
    found: dict[str, int] = {}
    for path in SRC.rglob("*.py"):
        rel = path.relative_to(SRC).as_posix()
        for line in path.read_text(encoding="utf-8").splitlines():
            if rx.search(line) and not re.match(r"\s*(async\s+)?def\s", line):
                found[rel] = found.get(rel, 0) + 1
    return found


@pytest.mark.parametrize(("pattern", "allowed", "defined_in"), _LOCKS)
def test_only_the_allowed_callers(pattern, allowed, defined_in):
    found = _calls(pattern)
    for rel in allowed:
        assert found.get(rel), f"{pattern} not found in {rel}: the lock is not looking at the code"
    strays = set(found) - allowed - defined_in
    assert not strays, (
        f"{pattern} called from {sorted(strays)}; the apply path is owner-approved only"
    )


def test_the_gateway_is_the_only_script_carrying_the_verb():
    scripts = {
        p.name
        for p in (ROOT / "scripts").rglob("*.sh")
        if "provision-disk-limits" in p.read_text(encoding="utf-8", errors="replace")
    }
    assert scripts == {"guardian-gateway.sh"}
