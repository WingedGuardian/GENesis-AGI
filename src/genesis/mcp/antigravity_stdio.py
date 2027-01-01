"""Admission for dedicated Antigravity stdio processes.

The client cannot yet supply a verified per-action approval. List the owner
catalog but admit only preapproved calls, regardless of the terminal mode.
The existing external middleware further limits unattended processes.
"""

import tomllib
from contextlib import asynccontextmanager
from pathlib import Path

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware
from fastmcp.tools.function_tool import FunctionTool

from genesis.caller_context import CallerContext
from genesis.mcp.external_profiles import ExternalProfile, ExternalProfileMiddleware, profile_tools
from genesis.mcp.shared_http._catalog import Catalog
from genesis.observability.client_call_log import ClientCallLogMiddleware
from genesis.observability.mcp_middleware import StdioCaller

_SERVICES = {"health", "memory", "outreach", "recon"}


def preapproved(path: Path, service: str) -> frozenset[str]:
    """The primary checkout owns the policy. Never interpret eager as permission."""
    with path.open("rb") as handle:
        policy = tomllib.load(handle)
    if set(policy) != {f"genesis-{name}" for name in _SERVICES}:
        raise ValueError("Invalid Genesis MCP policy services")
    for section in policy.values():
        if not isinstance(section, dict) or set(section) != {"preapproved", "eager"}:
            raise ValueError("Invalid Genesis MCP policy section")
        for names in section.values():
            if (not isinstance(names, list) or not all(isinstance(n, str) and n.isidentifier() for n in names)
                    or len(set(names)) != len(names)):
                raise ValueError("Invalid Genesis MCP policy names")
    return frozenset(policy[f"genesis-{service}"]["preapproved"])


class Admission(Middleware):
    def __init__(self, allowed: frozenset[str]):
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
        return await call_next(context)


def install(server: FastMCP, service: str, role: str, policy: Path) -> None:
    """Qualify the final registry during real startup, before serving a request."""
    if service not in _SERVICES or server.name != f"genesis-{service}" or role not in {"owner", "external"}:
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
    gate = Admission(allowed)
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
