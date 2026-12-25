"""Exact authority and raw IDs, without replacing SDK protocol dispatch."""

import json

from mcp.server.transport_security import TransportSecurityMiddleware, TransportSecuritySettings
from mcp.shared.dispatcher import as_request_id, coerce_request_id
from mcp_types import jsonrpc_message_adapter
from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response

from genesis.mcp.external_profiles import HEALTH_FLOOR_TOOLS
from genesis.mcp.shared_paths import (
    BASE_ENDPOINT,
    FORWARDER_ENDPOINT,
    HEALTH_CATALOG_HEADER,
    HEALTH_READ_ENDPOINT,
    HEALTH_SCOPE_HEADER,
)

from ._auth import authenticated_caller


class _Object(dict):
    def __init__(self, pairs):
        super().__init__(pairs)
        self.duplicate = len(pairs) != len(self)


def _not_json_constant(_value):
    raise ValueError("Invalid JSON constant")


def _check_id(value):
    if isinstance(value, str) and (value == "_GET_stream" or type(coerce_request_id(value)) is int):
        raise ValueError("Unsupported shared request ID")


def validate_envelope(body: bytes) -> dict:
    try:
        value = json.loads(body, object_pairs_hook=_Object, parse_constant=_not_json_constant)
        if not isinstance(value, dict):
            raise ValueError("Invalid shared envelope")
        params = value.get("params")
        # Disabled task support does not itself refuse augmentation in this
        # qualified stack: the adapter otherwise runs the ordinary tool body.
        if value.get("method") == "tools/call" and isinstance(params, dict) and params.get("task") is not None:
            raise ValueError("Shared task augmentation is unavailable")
        structural = [value, value.get("error")]
        if isinstance(params, dict):
            structural.extend((params, params.get("_meta")))
        if any(isinstance(node, _Object) and node.duplicate for node in structural):
            raise ValueError("Duplicate envelope field")
        if "id" in value:
            if value["id"] is not None and as_request_id(value["id"]) is None:
                raise ValueError("Invalid shared request ID")
            _check_id(value["id"])
        if value.get("method") == "notifications/cancelled" and isinstance(params, dict):
            # The actual dispatcher ignores invalid shapes and the request_id alias.
            acting_id = as_request_id(params.get("requestId"))
            if acting_id is not None:
                _check_id(acting_id)
        jsonrpc_message_adapter.validate_python(value, by_name=False)
        return value
    except (RecursionError, UnicodeError) as exc:
        raise ValueError("Invalid shared envelope") from exc


class ExactAuthority:
    def __init__(self, app, *, authority: str, origin: str):
        self.app = app
        self.validator = TransportSecurityMiddleware(TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=[authority], allowed_origins=[origin],
        ))

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request = Request(scope)
        hosts, origins = request.headers.getlist("host"), request.headers.getlist("origin")
        if len(hosts) != 1 or len(origins) > 1 or (origins and not origins[0]):
            return await Response("Invalid authority headers", status_code=400)(scope, receive, send)
        response = await self.validator.validate_request(request, is_post=scope["method"] == "POST")
        await (response or self.app)(scope, receive, send)


class EnvelopeGuard:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (scope["type"] != "http" or scope["method"] != "POST"
                or scope["path"] not in {BASE_ENDPOINT, FORWARDER_ENDPOINT, HEALTH_READ_ENDPOINT}):
            return await self.app(scope, receive, send)
        try:
            body = await Request(scope, receive).body()
            frame = validate_envelope(body)
        except (ValueError, ClientDisconnect):
            return await Response("Invalid MCP envelope", status_code=400)(scope, receive, send)
        if scope["path"] == HEALTH_READ_ENDPOINT and frame.get("method") == "tools/call":
            params = frame.get("params")
            name = params.get("name") if isinstance(params, dict) else None
            if not isinstance(name, str) or name not in HEALTH_FLOOR_TOOLS:
                return await Response("Tool unavailable on health read route", status_code=400)(scope, receive, send)
        consumed = False

        async def replay():
            nonlocal consumed
            if not consumed:
                consumed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


class HealthReadRoute:
    """Verify the exact request against this backend before SDK dispatch."""

    def __init__(self, app, binding, enabled):
        self.app, self.binding, self.enabled = app, binding, enabled

    async def __call__(self, scope, receive, send):
        request = Request(scope)
        caller = authenticated_caller(scope)
        if caller.profile is not None:
            reason = "profile"
        elif request.method == "DELETE":
            # Authentication and the SDK session-owner comparison still apply.
            return await self.app(scope, receive, send)
        elif self.enabled() is not True:
            reason = "disabled"
        elif request.headers.getlist(HEALTH_CATALOG_HEADER) != [self.binding[HEALTH_CATALOG_HEADER]]:
            reason = "catalog"
        elif request.headers.getlist(HEALTH_SCOPE_HEADER) != [self.binding[HEALTH_SCOPE_HEADER]]:
            reason = "scope"
        elif request.method == "HEAD":
            return await Response(status_code=204)(scope, receive, send)
        else:
            return await self.app(scope, receive, send)
        return await Response("Incompatible shared health route", status_code=409,
                              headers={"x-genesis-health-refusal": reason})(scope, receive, send)
