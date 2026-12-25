"""Connection generations; the SDK owns request tables and HTTP dispatch."""

import copy
import json
import logging
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field

import anyio
import httpx2
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import MCP_DEFAULT_TIMEOUT
from mcp.shared.exceptions import MCPError
from mcp.shared.inbound import NAME_BEARING_METHODS, encode_header_value
from mcp.shared.jsonrpc_dispatcher import JSONRPCDispatcher
from mcp_types import CONNECTION_CLOSED, INTERNAL_ERROR, INVALID_REQUEST, PARSE_ERROR

from genesis.mcp.shared_paths import SharedPathError, forwarder_url, prepare_params

logger = logging.getLogger(__name__)
_NEGOTIATION_SECONDS = 5.0


def _connection_error_signature(error):
    return error.code == CONNECTION_CLOSED and (error.message in {
        "Connection closed", "SSE stream ended without a response",
        "SSE stream ended and reconnection attempts were exhausted",
    } or error.message.startswith("SSE stream failed:"))


def _parser_failure(error):
    return error.code == PARSE_ERROR and error.message.startswith((
        "Failed to parse JSON response:", "Failed to parse SSE message:",
    ))


def _unknown_outcome(error):
    # The SDK does not carry transport provenance through MCPError. Reserve its
    # diagnostic signatures so a parser excerpt cannot reach the frontend.
    return (_connection_error_signature(error)
            or _parser_failure(error)
            or (error.code == INTERNAL_ERROR and error.message == "Server returned an error response")
            or (error.code == INVALID_REQUEST and (
                error.message == "server answered a request with 202 Accepted"
                or error.message.startswith(("Unexpected content type: ", "Redirect to "))
            )))


def _http_field_value(value):
    # HTTP field values allow internal spaces and tabs, but no other control
    # characters or surrounding whitespace. httpx2 requires ASCII strings.
    return (isinstance(value, str) and value.isascii() and value == value.strip()
            and value.replace("\t", " ").isprintable())


def _negotiated_version(reply):
    version = reply.get("protocolVersion")
    if not version or not _http_field_value(version):
        raise MCPError(INVALID_REQUEST, "Invalid shared MCP initialization")
    return version


@dataclass(eq=False)
class _Generation:
    dispatcher: JSONRPCDispatcher
    client: httpx2.AsyncClient
    stop: anyio.Event = field(default_factory=anyio.Event)
    done: anyio.Event = field(default_factory=anyio.Event)
    failed: bool = False
    session_id: str | None = None
    version: str | None = None
    session_missing: bool = False
    recheck_session: bool = False
    cleanup_attempted: bool = False
    initialized_response: anyio.Event | None = None

    async def observe_response(self, response):
        method = response.request.method
        request_body = json.loads(response.request.content) if method == "POST" else {}
        if request_body.get("method") == "notifications/initialized" and self.initialized_response:
            if not response.is_success:
                self.failed = True
            self.initialized_response.set()
        content_type = response.headers.get("content-type", "").partition(";")[0].strip().lower()
        if (response.status_code == 404 and self.session_id
                and response.request.headers.get("mcp-session-id") == self.session_id
                and content_type == "application/json"
                and (method == "GET" or {"id", "method"} <= request_body.keys())):
            with anyio.move_on_after(MCP_DEFAULT_TIMEOUT):
                try:
                    body = json.loads(await response.aread())
                    if body == {"jsonrpc": "2.0", "id": None, "error": {
                        "code": INVALID_REQUEST, "message": "Session not found",
                    }}:
                        self.session_missing = True
                except (ValueError, httpx2.StreamError):
                    pass
        if response.status_code < 400 and request_body.get("method") == "initialize":
            self.session_id = response.headers.get("mcp-session-id")

    @property
    def retired(self):
        # The pinned dispatcher marks closure before waking request waiters.
        return self.failed or self.session_missing or self.dispatcher._closed


@dataclass
class _Negotiation:
    expected_version: str | None = None
    done: anyio.Event = field(default_factory=anyio.Event)
    succeeded: bool = False

    @classmethod
    def replacement(cls, current, expected_version=None):
        if current is not None and not current.done.is_set():
            raise ValueError("Concurrent initialize is unavailable")
        return cls(expected_version)


class RemotePeer:
    def __init__(self, group, settings, header_factory, health_reads=False):
        self.group, self.settings, self.header_factory = group, settings, header_factory
        self.health_reads = health_reads
        self.url = forwarder_url(settings.http.url, health_reads=health_reads)
        self.current, self.front, self.initialization, self.version = None, None, None, None
        self.initialized, self.negotiation = False, None
        self.lock = anyio.Lock()

    def arm_initialize(self, expected_version=None):
        self.negotiation = _Negotiation.replacement(self.negotiation, expected_version)

    async def _wait_initialize(self):
        gate = self.negotiation
        if gate is not None:
            await gate.done.wait()
            if not gate.succeeded:
                raise MCPError(INVALID_REQUEST, "Initialization did not complete")

    def _stamp(self, method, params, version=None):
        headers = {"mcp-method": method}
        params = params or {}
        name_param = NAME_BEARING_METHODS.get(method)
        if name_param is not None and isinstance(name := params.get(name_param), str):
            try:
                headers["mcp-name"] = encode_header_value(name)
            except UnicodeError:
                raise MCPError(INVALID_REQUEST, "Invalid shared MCP request headers") from None
        meta = params.get("_meta")
        if method != "initialize" or version is None:
            version = version or self.version
            if isinstance(meta, dict):
                version = meta.get("io.modelcontextprotocol/protocolVersion", version)
        if isinstance(version, str):
            headers["mcp-protocol-version"] = version
        if not all(_http_field_value(value) for value in headers.values()):
            raise MCPError(INVALID_REQUEST, "Invalid shared MCP request headers")
        return headers

    async def _get(self, *, initialized=None):
        # Include queuing, rechecks and both parts of legacy negotiation.
        try:
            with anyio.fail_after(_NEGOTIATION_SECONDS) if self.health_reads else nullcontext():
                async with self.lock:
                    generation = await self._locked_generation()
                    if initialized is not None:
                        await self._send_initialized(generation, *initialized)
                    return generation
        except TimeoutError:
            if not self.health_reads:
                raise
            if initialized is not None and self.current is not None:
                # Acquisition can expire before _send_initialized runs.
                # Never reuse a session that missed the frontend signal.
                self.current.failed = True
                self.current.stop.set()
            raise MCPError(INVALID_REQUEST, "Shared MCP connection timed out") from None

    async def _locked_generation(self):
        if (current := self.current) is not None:
            if current.recheck_session and not current.retired:
                await self._confirm_session(current)
            if not current.retired:
                return self._compatible(current)
            current.stop.set()
            await current.done.wait()
        generation = await self.group.start(self._run_generation)
        self.current = generation
        return self._compatible(generation)

    async def _send_initialized(self, generation, params, headers):
        # SDK notify returns on queueing. Its serial writer cannot take the
        # next request until the HTTP response, so keep admission locked.
        if not self.health_reads:
            return await generation.dispatcher.notify("notifications/initialized", params, {"headers": headers})
        response = generation.initialized_response = anyio.Event()
        try:
            await generation.dispatcher.notify("notifications/initialized", params, {"headers": headers})
            await response.wait()
            if generation.retired:
                raise MCPError(INVALID_REQUEST, "Shared MCP initialization refused")
        finally:
            generation.initialized_response = None
            if not response.is_set() or generation.retired:
                generation.failed = True
                generation.stop.set()

    def _compatible(self, generation):
        if self.version is not None and generation.version != self.version:
            generation.failed = True
            generation.stop.set()
            raise MCPError(INVALID_REQUEST, "Shared MCP protocol changed; restart this client")
        return generation

    def _session_headers(self, generation):
        headers = {"mcp-session-id": generation.session_id}
        if version := generation.version or self.version:
            headers["mcp-protocol-version"] = version
        return headers

    async def _confirm_session(self, generation):
        generation.recheck_session = False
        headers = {**self._session_headers(generation), "accept": "application/json"}
        # An uncertain legacy response can arrive before the SDK's separate
        # GET notices a restart. The session manager resolves the ID before the
        # Accept check. JSON-only Accept avoids opening a second SSE stream.
        try:
            with anyio.move_on_after(MCP_DEFAULT_TIMEOUT), suppress(httpx2.HTTPError):
                async with generation.client.stream("GET", self.url, headers=headers):
                    pass
        except anyio.get_cancelled_exc_class():
            generation.recheck_session = True
            raise

    async def _cleanup(self, generation, client):
        if generation.session_id and not generation.cleanup_attempted:
            generation.cleanup_attempted = True
            try:
                with anyio.fail_after(self.settings.shutdown_grace_s):
                    response = await client.delete(self.url, headers=self._session_headers(generation))
                    if response.status_code not in {200, 204, 404}:
                        logger.warning("Shared MCP session cleanup refused (%s)", response.status_code)
            except Exception as error:
                logger.warning("Shared MCP session cleanup unconfirmed (%s)", type(error).__name__)

    async def _run_generation(self, *, task_status=anyio.TASK_STATUS_IGNORED):
        generation, started = None, False
        headers = None

        async def observe_response(response):
            if generation is None:
                return
            await generation.observe_response(response)

        async def run_dispatcher(*, task_status):
            try:
                await generation.dispatcher.run(self.remote_request, self.remote_notify, task_status=task_status)
            finally:
                generation.failed = True
                generation.stop.set()
                if generation.initialized_response is not None:
                    generation.initialized_response.set()

        try:
            headers = self.header_factory()
            async with httpx2.AsyncClient(  # noqa: SIM117 — explicit transport/client ownership order
                headers=headers, trust_env=False, max_redirects=0,
                timeout=httpx2.Timeout(MCP_DEFAULT_TIMEOUT, read=None),
                event_hooks={"response": [observe_response]},
            ) as client:
                async with streamable_http_client(
                    self.url, http_client=client,
                    terminate_on_close=False, max_sse_event_size=None,
                ) as (incoming, outgoing):
                    generation = _Generation(JSONRPCDispatcher(incoming, outgoing), client)
                    async with anyio.create_task_group() as active:
                        await active.start(run_dispatcher)
                        if self.initialization is not None:
                            request_id, params, initialize_version = self.initialization
                            reply = await generation.dispatcher.send_raw_request(
                                "initialize", copy.deepcopy(params),
                                {"request_id": request_id, "headers": self._stamp("initialize", params, initialize_version),
                                 "cancel_on_abandon": False},
                            )
                            generation.version = _negotiated_version(reply)
                            if initialize_version is not None:
                                self._compatible(generation)
                            if self.initialized:
                                await self._send_initialized(
                                    generation, None, self._stamp("notifications/initialized", None, generation.version),
                                )
                        task_status.started(generation)
                        started = True
                        await generation.stop.wait()
                        active.cancel_scope.cancel()
                    # The HTTP writer must remain alive for queued courtesy cancels.
                    await self._cleanup(generation, client)
        except Exception as error:
            logger.warning("Shared MCP connection ended (%s)", type(error).__name__)
            if not started:
                raise MCPError(INVALID_REQUEST, "Shared MCP connection could not initialize") from None
        finally:
            if generation is not None:
                generation.failed = True
                if self.health_reads and not started and generation.session_id:
                    # TaskGroup.start waits for a cancelled child to exit.
                    # Keep a failed replay's DELETE under the peer owner,
                    # outside the handshake deadline. The next acquisition
                    # still waits for done under its own connection budget.
                    self.current = generation
                    self.group.start_soon(self._finish_generation, generation, headers)
                else:
                    await self._finish_generation(generation, headers)

    async def _finish_generation(self, generation, headers):
        with anyio.CancelScope(shield=True):
            try:
                if generation.session_id and not generation.cleanup_attempted:
                    async with httpx2.AsyncClient(
                        headers=headers, trust_env=False, timeout=None, max_redirects=0,
                    ) as client:
                        await self._cleanup(generation, client)
            finally:
                generation.done.set()

    def _accept_initialize(self, generation, gate, request_id, params, reply):
        initialize_version = gate.expected_version if gate is not None else None
        try:
            version = _negotiated_version(reply)
            if initialize_version is not None and version != initialize_version:
                raise MCPError(INVALID_REQUEST, "Shared MCP protocol differs from the local handshake")
        except MCPError:
            generation.failed = True
            generation.stop.set()
            raise
        self.initialization = (request_id, copy.deepcopy(params), initialize_version)
        self.version = generation.version = version
        if gate is not None:
            gate.succeeded = True

    @staticmethod
    def _handle_failure(generation, method, error):
        uncertain = _unknown_outcome(error)
        if generation is not None:
            if generation.retired:
                generation.stop.set()
            elif generation.session_id and uncertain:
                generation.recheck_session = True
        if uncertain:
            message = "Outcome unknown; not resent" if method == "tools/call" else "Invalid shared MCP response"
            raise MCPError(error.code, message,
                           data={"transport_error_code": error.code}) from None

    async def request(self, context, method, params):
        generation, gate = None, self.negotiation if method == "initialize" else None
        initialize_version = gate.expected_version if gate is not None else None
        try:
            params = prepare_params(self.settings.http.service, method, params)
            if method != "initialize":
                await self._wait_initialize()
            headers = self._stamp(method, params, initialize_version)
            handshake = self.health_reads and method == "initialize"
            try:
                # One budget for startup, including acquisition. For tools,
                # only connection setup in _get has a deadline.
                with anyio.fail_after(_NEGOTIATION_SECONDS) if handshake else nullcontext():
                    generation = await self._get()
                    reply = await generation.dispatcher.send_raw_request(method, params, {
                        "request_id": context.request_id, "headers": headers,
                        "cancel_on_abandon": method != "initialize",
                    })
            except TimeoutError:
                if not handshake:
                    raise
                if generation is not None:
                    generation.failed = True
                    generation.stop.set()
                raise MCPError(INVALID_REQUEST, "Shared MCP initialization timed out") from None
            if method == "initialize":
                self._accept_initialize(generation, gate, context.request_id, params, reply)
            return reply
        except SharedPathError as error:
            raise MCPError(INVALID_REQUEST, str(error)) from None
        except MCPError as error:
            self._handle_failure(generation, method, error)
            raise
        finally:
            if gate is not None:
                gate.done.set()

    async def notify(self, _context, method, params):
        if method == "notifications/cancelled":
            return  # SDK cancellation already cancels request() and emits its courtesy.
        await self._wait_initialize()
        headers = self._stamp(method, params)
        if self.health_reads and method == "notifications/initialized":
            try:
                await self._get(initialized=(params, headers))
            finally:
                # The frontend has completed its handshake, even if this
                # backend must be replaced before the next request.
                self.initialized = True
            return
        generation = await self._get()
        await generation.dispatcher.notify(method, params, {
            "headers": headers,
        })
        if method == "notifications/initialized":
            self.initialized = True

    async def remote_request(self, context, method, params):
        # Local and remote servers allocate callback IDs independently.
        # Only the mixed frontend needs one common outbound ID allocator.
        options = {} if self.health_reads else {"request_id": context.request_id}
        return await self.front.send_raw_request(method, params, options)

    async def remote_notify(self, _context, method, params):
        if method != "notifications/cancelled":
            await self.front.notify(method, params)

    def retire(self):
        if self.current is not None:
            self.current.stop.set()

    async def close(self):
        self.retire()
        if self.current is not None:
            await self.current.done.wait()
