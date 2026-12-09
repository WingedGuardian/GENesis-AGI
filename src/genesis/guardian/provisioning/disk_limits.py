"""Disk IO limit requests for the Proxmox adapter (#5161, spec A part A2).

Pure and stdlib-only: imported host-side (the guardian's adapter and verb) and
container-side (the approval coordinator), so both sides refuse the same
requests. A request is ``key=value[,key=value]...`` naming settable limit keys;
it is merged onto the disk's in-force limits (unnamed keys are kept, spec A
AM-9) and checked against the rules Proxmox's own drive parser applies, so the
owner is never asked to approve a change Proxmox must refuse (AM-11).
"""

from __future__ import annotations

import re

# Every value is plain decimal: 1-9 integer digits, and for mbps* up to 3
# decimals (spec A AM-11, AM-12). The host verb's argument regex embeds this
# exact string (scripts/guardian-gateway.sh), and a test holds the two equal.
VALUE_RE = r"[0-9]{1,9}(\.[0-9]{1,3})?"
_VALUE = re.compile(rf"^{VALUE_RE}$")

# Proxmox marks only these three byte rates "Deprecated" (qemu-server Drive.pm);
# they are read, never written (AM-8).
DEPRECATED_KEYS = frozenset({"bps", "bps_rd", "bps_wr"})

# The Decided-2 key set (proxmox._LIMIT_KEYS) minus the deprecated rates. A test
# locks the relation, so the two lists cannot drift.
SETTABLE_KEYS = frozenset(
    {
        "iops",
        "iops_max",
        "iops_max_length",
        "iops_rd",
        "iops_rd_max",
        "iops_rd_max_length",
        "iops_wr",
        "iops_wr_max",
        "iops_wr_max_length",
        "mbps",
        "mbps_max",
        "mbps_rd",
        "mbps_rd_max",
        "mbps_wr",
        "mbps_wr_max",
        "bps_max_length",
        "bps_rd_max_length",
        "bps_wr_max_length",
    }
)

# qemu-server Drive.pm parse_drive, read 2026-12-02: an option set without the
# option it requires is refused, and each split rate excludes its total.
_REQUIRES = (
    ("mbps_max", "mbps"),
    ("mbps_rd_max", "mbps_rd"),
    ("mbps_wr_max", "mbps_wr"),
    ("bps_max_length", "mbps_max"),
    ("bps_rd_max_length", "mbps_rd_max"),
    ("bps_wr_max_length", "mbps_wr_max"),
    ("iops_max_length", "iops_max"),
    ("iops_rd_max_length", "iops_rd_max"),
    ("iops_wr_max_length", "iops_wr_max"),
)
_EXCLUSIVE = (("mbps_rd", "mbps"), ("mbps_wr", "mbps"), ("iops_rd", "iops"), ("iops_wr", "iops"))

# Proxmox's legacy names for four burst lengths (qemu-server Drive.pm, read
# 2026-12-02). A line may still carry them; they mean their targets.
ALIASES = {
    "bps_rd_length": "bps_rd_max_length", "bps_wr_length": "bps_wr_max_length",
    "iops_rd_length": "iops_rd_max_length", "iops_wr_length": "iops_wr_max_length",
}

# QEMU's throttle_is_valid (util/throttle.c, read 2026-12-02) runs when the
# throttle is applied, after Proxmox has accepted the line: a set it refuses can
# sit in /pending and stop the drive at the next VM start (spec A AM-14).
# Buckets: (base rate, burst rate, burst length, MiB-per-second unit?).
_THROTTLE_MAX = 10**15
_BUCKETS = (
    ("mbps", "mbps_max", "bps_max_length", True),
    ("mbps_rd", "mbps_rd_max", "bps_rd_max_length", True),
    ("mbps_wr", "mbps_wr_max", "bps_wr_max_length", True),
    ("iops", "iops_max", "iops_max_length", False),
    ("iops_rd", "iops_rd_max", "iops_rd_max_length", False),
    ("iops_wr", "iops_wr_max", "iops_wr_max_length", False),
)


class RequestError(ValueError):
    """A limit request that is refused before anything is asked or sent."""


def _is_integer_key(key: str) -> bool:
    return key.startswith("iops") or key.endswith("_max_length")


def parse_request(text: str) -> dict[str, str]:
    """Parse ``key=value[,key=value]...`` into an ordered map, or raise RequestError."""
    if not isinstance(text, str) or not text:
        raise RequestError("no limits given")
    if any(c.isspace() for c in text):
        # The host verb's argument regex has no whitespace (AM-12: one pattern).
        raise RequestError("no spaces: write key=value,key=value")
    out: dict[str, str] = {}
    for part in text.split(","):
        key, sep, value = part.partition("=")
        if not sep:
            raise RequestError(f"{part!r} is not key=value")
        if key in DEPRECATED_KEYS:
            raise RequestError(f"{key} is deprecated by Proxmox; use m{key} (MB/s)")
        if key not in SETTABLE_KEYS:
            raise RequestError(f"{key!r} is not a disk IO limit key")
        if key in out:
            raise RequestError(f"{key} is given twice")
        if not _VALUE.match(value):
            raise RequestError(
                f"{key}={value!r}: a plain decimal number is required "
                "(up to 9 digits, and up to 3 decimals for mbps*)"
            )
        if _is_integer_key(key) and "." in value:
            raise RequestError(f"{key} takes a whole number")
        if float(value) <= 0:
            raise RequestError(f"{key} must be greater than zero")
        out[key] = value
    return out


def merge(current: dict[str, str], request: dict[str, str]) -> dict[str, str]:
    """The limit set after the change: requested keys replaced or added, the rest kept (AM-9)."""
    return {**current, **request}


def _set(value: str | None) -> bool:
    # Proxmox tests these with Perl truthiness: only "" and "0" are false.
    return value is not None and value not in ("", "0")


def constraint_errors(merged: dict[str, str]) -> list[str]:
    """The reasons Proxmox's drive parser would refuse this limit set, or [].

    Mirrors ``parse_drive``: the deprecated byte rates are converted to their
    MB/s forms first (refused when both are present), then the requires pairs
    and the total/split exclusivity are checked on the result.
    """
    errors: list[str] = []
    res = dict(merged)
    for opt in sorted(DEPRECATED_KEYS):
        bps = res.pop(opt, None)
        if bps is None:
            continue
        if f"m{opt}" in res:
            errors.append(f"the disk carries {opt}, so m{opt} cannot be set beside it")
            continue
        try:
            res[f"m{opt}"] = f"{float(bps) / (1024 * 1024.0):.3f}"
        except ValueError:
            errors.append(f"the disk's {opt}={bps!r} is not a number")
    for option, requires in _REQUIRES:
        if _set(res.get(option)) and not _set(res.get(requires)):
            errors.append(f"{option} requires {requires}")
    for split, total in _EXCLUSIVE:
        if _set(res.get(split)) and _set(res.get(total)):
            errors.append(f"{split} and {total} cannot both be set")
    errors.extend(_qemu_errors(res))
    return errors


def _rate(value: str | None, mib: bool) -> float:
    # Proxmox hands QEMU int(mbps * MiB) bytes per second, and iops as given.
    if value is None:
        return 0.0
    return float(int(float(value) * 1024 * 1024)) if mib else float(value)


def _qemu_errors(res: dict[str, str]) -> list[str]:
    errors: list[str] = []
    for base, burst, length, mib in _BUCKETS:
        try:
            avg, peak = _rate(res.get(base), mib), _rate(res.get(burst), mib)
            span = float(res.get(length) or 1)
        except ValueError:
            continue  # an unreadable value is reported by Proxmox's own parse
        if avg > _THROTTLE_MAX or peak > _THROTTLE_MAX:
            errors.append(f"{base}/{burst} exceed QEMU's limit of 10^15 per second")
        # parse_drive refuses an mbps*_max whose base is absent or "0", but a base
        # that truncates to zero bytes (e.g. a converted tiny bps_rd) passes it.
        if peak and not avg and (not mib or _set(res.get(base))):
            errors.append(f"{burst} needs {base} (QEMU refuses a burst rate with no base rate)")
        if peak and peak < avg:
            errors.append(f"{burst} cannot be lower than {base}")
        if peak and span > _THROTTLE_MAX / peak:
            errors.append(f"{length} is too long for {burst} (QEMU caps their product at 10^15)")
    return errors


def rewrite_line(line: str, request: dict[str, str]) -> str:
    """The disk line with each requested key's value replaced, or appended.

    Every other option, including the leading volume, is kept verbatim.
    """
    parts = line.split(",")
    seen: set[str] = set()
    for i, part in enumerate(parts):
        key, sep, _ = part.partition("=")
        key = ALIASES.get(key, key) if sep else key
        if sep and key in request:
            # A line carrying both an alias and its target keeps one copy.
            parts[i] = None if key in seen else f"{key}={request[key]}"
            seen.add(key)
    parts.extend(f"{k}={v}" for k, v in request.items() if k not in seen)
    return ",".join(p for p in parts if p is not None)


def values_match(limits: dict[str, str] | None, request: dict[str, str]) -> bool:
    """Whether ``limits`` carries every requested value (compared as numbers;
    Proxmox re-prints the drive line)."""
    if not isinstance(limits, dict):
        return False
    for key, want in request.items():
        try:
            if float(limits[key]) != float(want):
                return False
        except (KeyError, TypeError, ValueError):
            return False
    return True
