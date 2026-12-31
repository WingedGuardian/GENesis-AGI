"""The networks the dashboard trusts without a login (stdlib only).

One source for two readers: the dashboard's network scope gate
(``dashboard/auth.py``) and the web fetch destination guard
(``web/egress.py``), which refuses to fetch from any of them. Kept free of
Flask and Genesis imports so the guard can use it in any process.
"""

from __future__ import annotations

import ipaddress
import logging
import os

logger = logging.getLogger(__name__)

ENV_VAR = "GENESIS_DASHBOARD_TRUSTED_NETWORKS"

# Loopback (local processes, SSH tunnels) and the Tailscale address ranges.
DEFAULT_TRUSTED_NETWORKS = ("127.0.0.0/8", "::1/128", "100.64.0.0/10", "fd7a:115c:a1e0::/48")
# Always trusted, even when an operator override replaces the list above, so a
# bad override can never lock the install out of its own API.
LOOPBACK_NETWORKS = (ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128"))


def trusted_networks(log: logging.Logger | None = None) -> tuple:
    """Trusted networks: the override env var REPLACES the default; loopback always."""
    raw = os.environ.get(ENV_VAR)
    entries = DEFAULT_TRUSTED_NETWORKS if raw is None else raw.split(",")
    nets = list(LOOPBACK_NETWORKS)
    for entry in entries:
        entry = entry.strip()
        if not entry:
            continue
        try:
            nets.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            # Skipped, not widened: an unparseable entry narrows access.
            (log or logger).warning("GENESIS_DASHBOARD_TRUSTED_NETWORKS: ignoring invalid entry")
    return tuple(nets)
