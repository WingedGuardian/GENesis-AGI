"""The id of the routed call in progress, set by ``Router.route_call``.

The egress scrub derives its placeholder salt from it, so the providers of
one call see the same placeholders and separate calls never do (spec D21).
Kept in routing, with no imports, so a fault in the scrub module cannot stop
routing loading.
"""

from __future__ import annotations

from contextvars import ContextVar

ROUTE_CALL: ContextVar[str | None] = ContextVar("genesis_route_call", default=None)
