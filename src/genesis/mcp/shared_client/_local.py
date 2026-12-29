"""One SDK connection owns the ordinary frontend; middleware selects execution."""

import copy
import logging
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass

import anyio
import httpx2
import mcp_types as types
from fastmcp.client.transports.base import TransportOptions
from fastmcp.client.transports.memory import FastMCPTransport
from fastmcp.server.middleware import Middleware
from fastmcp.tools.base import ToolResult
from mcp import ClientSession
from mcp.shared.exceptions import MCPError
from mcp.shared.jsonrpc_dispatcher import JSONRPCDispatcher
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS, LATEST_HANDSHAKE_VERSION

from genesis.caller_context import caller_context
from genesis.mcp.external_profiles import HEALTH_FLOOR_TOOLS, ExternalProfileMiddleware
from genesis.mcp.shared_http._catalog import Catalog
from genesis.mcp.shared_paths import forwarder_url, health_read_headers

from ._connection import RemotePeer, _Negotiation

_FRAME: ContextVar = ContextVar("local_mcp_original_frame", default=None)
_HEALTH_PROBE_SECONDS = 2.0


@dataclass(frozen=True)
class _Frame:
    request_id: int | str | None
    method: str
    params: dict | None


@dataclass(frozen=True)
class PreparedHealth:
    server: object
    catalog: Catalog
    binding: dict[str, str]
    remote_names: frozenset[str]

    @classmethod
    async def capture(cls, settings, server, database, status):
        caller = caller_context()
        if (settings.http.service != "health" or caller.profile is not None
                or any(isinstance(m, ExternalProfileMiddleware) for m in server.middleware)):
            raise ValueError("Unsupported local frontend")
        catalog = await Catalog.capture(server, "health")
        remote_names = frozenset(
            name for name, entry in catalog.entries.items()
            if entry.location == "shared" and entry.capabilities <= HEALTH_FLOOR_TOOLS
        )
        if remote_names != HEALTH_FLOOR_TOOLS:
            raise ValueError("Incomplete health read frontend")
        return cls(server, catalog, health_read_headers(catalog.revision(caller), database, status), remote_names)

    def headers(self, header_factory):
        return {**header_factory(), **self.binding}


async def prepare_health(settings, header_factory, server, database, status):
    prepared = await PreparedHealth.capture(settings, server, database, status)
    async with httpx2.AsyncClient(headers=prepared.headers(header_factory), trust_env=False, max_redirects=0) as client:
        with anyio.fail_after(_HEALTH_PROBE_SECONDS):
            response = await client.head(forwarder_url(settings.http.url, health_reads=True))
    if response.status_code != 204:
        raise ValueError("Incompatible shared health route")
    return prepared


def _original_frame(method):
    frame = _FRAME.get()
    if frame is None or frame.method != method:
        raise MCPError(types.INVALID_REQUEST, "Original frontend frame unavailable")
    return frame


class _Routes(Middleware):
    def __init__(self, peer, prepared):
        self.peer, self.prepared = peer, prepared
        self.local_only = False
        self.shared = False

    async def on_initialize(self, context, call_next):
        if self.local_only or context.message is None:
            return await call_next(context)  # SDK owns malformed initialization.
        frame = _original_frame("initialize")
        requested = context.message.params.protocol_version
        version = requested if requested in HANDSHAKE_PROTOCOL_VERSIONS else LATEST_HANDSHAKE_VERSION
        self.peer.remote.arm_initialize(version)
        # The SDK treats initialize as legacy even when its metadata is modern.
        # Select that HTTP era while retaining the native ID/body verbatim.
        try:
            await self.peer.remote.request(frame, frame.method, frame.params)
        except MCPError as error:
            if self.shared:
                raise
            # No tool has crossed the wire. Commit the local SDK handshake
            # once and never contact this peer again, even on re-initialize.
            self.local_only = True
            self.peer.remote.retire()  # EOF still joins the bounded cleanup.
            logging.getLogger(__name__).warning("Health session staying local (initialize %s)", error.code)
        else:
            self.shared = True
        return await call_next(context)

    async def on_call_tool(self, context, call_next):
        name = context.message.name
        if name not in self.prepared.catalog.entries:
            # Prevent SDK hidden hash lookup from bypassing the frozen route.
            return ToolResult(content=[types.TextContent(type="text", text=f"Unknown tool: {name!r}")],
                              is_error=True)
        if self.local_only or name not in self.prepared.remote_names:
            return await call_next(context)
        frame = _original_frame("tools/call")
        self.shared = True  # Modern calls do not negotiate before dispatch.
        if self.peer.initialized is not None:
            await self.peer.initialized.wait()
        reply = await self.peer.remote.request(frame, frame.method, frame.params)
        return ToolResult.from_mcp_result(types.CallToolResult.model_validate(reply))


class _LocalPeer:
    def __init__(self, remote, frontend):
        self.remote, self.group = remote, remote.group
        self.front, self.local, self.negotiation = frontend, None, None
        self.initialized = None

    def intercept(self, method, _params):
        # The SDK calls this in wire order, before spawning notify and
        # subsequent request handlers. Reserve only the first legacy signal.
        if method == "notifications/initialized" and self.remote.version is not None:
            if self.initialized is not None:
                return True
            self.initialized = anyio.Event()
        return False

    def arm_initialize(self):
        self.negotiation = _Negotiation.replacement(self.negotiation)

    async def _wait_initialize(self):
        if self.negotiation is not None:
            await self.negotiation.done.wait()

    async def request(self, context, method, params):
        gate = self.negotiation if method == "initialize" else None
        if method != "initialize":
            await self._wait_initialize()
        frame = _Frame(context.request_id, method, copy.deepcopy(params))
        token = _FRAME.set(frame)
        try:
            return await self.local.send_raw_request(method, params, {
                "request_id": context.request_id, "cancel_on_abandon": method != "initialize",
            })
        finally:
            _FRAME.reset(token)
            if gate is not None:
                gate.done.set()  # The SDK owns accepted/rejected protocol state.

    async def notify(self, context, method, params):
        if method == "notifications/cancelled":
            return  # Front cancellation emits the selected SDK courtesy chain.
        gate = self.initialized if method == "notifications/initialized" else None
        try:
            await self._wait_initialize()
            await self.local.notify(method, params)
            if gate is not None:
                await self.remote.notify(context, method, params)
        except MCPError as error:
            # A failed one-way notification retires its HTTP generation.
            logging.getLogger(__name__).warning("Shared health notification failed (%s)", error.code)
        finally:
            if gate is not None:
                gate.set()

    async def remote_notify(self, context, method, params):
        # The front dispatcher already cancels using its own callback ID.
        if method != "notifications/cancelled":
            await self.front.notify(method, params)

    async def close(self):
        await self.remote.close()


@asynccontextmanager
async def local_peer(group, settings, header_factory, prepared, frontend):
    server = prepared.server

    def headers():
        return prepared.headers(header_factory)

    remote = RemotePeer(group, settings, headers, health_reads=True)
    remote.front = frontend
    peer = _LocalPeer(remote, frontend)
    routes = _Routes(peer, prepared)

    class RawSession(ClientSession):
        def __init__(self, read_stream, write_stream, **kwargs):
            class Relay(JSONRPCDispatcher):
                async def run(self, _request, _notify, intercept=None, *, task_status=anyio.TASK_STATUS_IGNORED):
                    await super().run(remote.remote_request, peer.remote_notify, intercept, task_status=task_status)

            self.relay = Relay(read_stream, write_stream)
            super().__init__(dispatcher=self.relay, **kwargs)

    server.middleware.insert(0, routes)
    try:
        async with FastMCPTransport(server).connect_session(
            transport_options=TransportOptions(session_class=RawSession),
        ) as session:
            peer.local = session.relay
            yield peer
    finally:
        server.middleware.remove(routes)
