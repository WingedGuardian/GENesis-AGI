"""Strict, stdlib-only reader shared by setup and the stdio gate."""

import tomllib
from pathlib import Path

SERVICES = {"health", "memory", "outreach", "recon"}


def read_policy(path: Path) -> dict[str, dict[str, list[str]]]:
    """The primary checkout owns the policy. Never interpret eager as permission."""
    with path.open("rb") as handle:
        policy = tomllib.load(handle)
    if set(policy) != {f"genesis-{name}" for name in SERVICES}:
        raise ValueError("Invalid Genesis MCP policy services")
    for section in policy.values():
        if not isinstance(section, dict) or set(section) != {"preapproved", "eager"}:
            raise ValueError("Invalid Genesis MCP policy section")
        for names in section.values():
            if (not isinstance(names, list) or not all(isinstance(n, str) and n.isidentifier() for n in names)
                    or len(set(names)) != len(names)):
                raise ValueError("Invalid Genesis MCP policy names")
    return policy


def preapproved(path: Path, service: str) -> frozenset[str]:
    return frozenset(read_policy(path)[f"genesis-{service}"]["preapproved"])
