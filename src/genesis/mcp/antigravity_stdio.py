"""Admission for dedicated Antigravity stdio processes.

The client cannot yet supply a verified per-action approval. List the owner
catalog but admit only preapproved calls, regardless of the terminal mode.
The existing external middleware further limits unattended processes.
"""

from contextlib import asynccontextmanager
from pathlib import Path

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware
from fastmcp.tools.function_tool import FunctionTool

from genesis.caller_context import CallerContext
from genesis.mcp.external_profiles import ExternalProfile, ExternalProfileMiddleware, profile_tools
from genesis.mcp.shared_http._catalog import Catalog
from genesis.mcp.tool_policy import SERVICES, preapproved
from genesis.observability.client_call_log import ClientCallLogMiddleware
from genesis.observability.mcp_middleware import StdioCaller


class Admission(Middleware):
    def __init__(self, allowed: frozenset[str], policy: Path, service: str):
        self.policy = policy
        self.service = service
        self.allowed = allowed
        self.catalog: Catalog | None = None

    def qualify(self, catalog: Catalog) -> None:
        # Reuse catalog qualification and identity, without the HTTP routing
        # policy. Local tools are part of the primary stdio surface too.
        if not self.allowed <= catalog.entries.keys():
            raise ValueError("Unknown Antigravity preapproval")
        for name, entry in catalog.entries.items():
            if type(entry.tool) is not FunctionTool or entry.tool.fn.__name__ != name:
                raise ValueError("Unqualified Antigravity tool alias")
        self.catalog = catalog

    async def on_call_tool(self, context, call_next):
        name = context.message.name
        # FastMCP reconstructs the typed message with version selection in
        # meta. Only an ordinary, unversioned lookup matches the frozen tool.
        if (self.catalog is None or name not in self.allowed or context.message.meta is not None
                or not self.catalog.binds(name, await context.fastmcp_context.fastmcp.get_tool(name))):
            raise ToolError("Tool unavailable to Antigravity without verified Genesis approval")
        # A long-lived server can survive an update or rollback. New grants
        # require a restart, while revocations must apply to the next call.
        try:
            current = preapproved(self.policy, self.service)
        except (OSError, ValueError, RecursionError):
            raise ToolError("Antigravity policy unavailable") from None
        if name not in current:
            raise ToolError("Tool unavailable under current Antigravity policy")
        return await call_next(context)


def install(server: FastMCP, service: str, role: str, policy: Path) -> None:
    """Qualify the final registry during real startup, before serving a request."""
    if service not in SERVICES or server.name != f"genesis-{service}" or role not in {"owner", "external"}:
        raise ValueError("Invalid Antigravity stdio invocation")
    allowed = preapproved(policy, service)
    external = role == "external"
    if external:
        floor = profile_tools(service, "external")
        if not floor <= allowed or not any(
            isinstance(m, ExternalProfileMiddleware) and m.profile == ExternalProfile.EXTERNAL
            and m.allowed == floor for m in server.middleware
        ):
            raise ValueError("Missing Antigravity external floor")
        allowed = floor
    caller = CallerContext(
        profile="antigravity-external" if external else "antigravity",
        dispatched=external, origin="external_untrusted" if external else None,
    )
    original = server._lifespan
    # Install closed before startup, including the eager no-DB health path.
    # The other bootstraps install their call logger inside the lifespan.
    gate = Admission(allowed, policy, service)
    chain = server.middleware
    logged = chain and isinstance(chain[0], ClientCallLogMiddleware)
    chain.insert(1 if logged else 0, gate)
    chain.insert(0, StdioCaller(caller))

    @asynccontextmanager
    async def guarded(instance):
        async with original(instance) as state:
            gate.qualify(await Catalog.capture(instance, service))
            try:
                yield state
            finally:
                gate.catalog = None

    server._lifespan = guarded
