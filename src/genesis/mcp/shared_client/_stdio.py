"""Qualified raw admission and cancellable POSIX pipe I/O; SDK owns framing."""

import logging
import os
import sys
from contextlib import ExitStack, asynccontextmanager, suppress

import anyio
from mcp.server.stdio import (
    _claim_fd,
    _claims,
    _claims_lock,
    _open_stdin_diversion,
    _open_stdout_diversion,
    stdio_server,
)
from mcp.shared.jsonrpc_dispatcher import JSONRPCDispatcher
from mcp.shared.message import SessionMessage
from mcp_types import INVALID_REQUEST, ErrorData, JSONRPCError, jsonrpc_message_adapter

from genesis.mcp.shared_http._admission import validate_envelope

from ._connection import RemotePeer

logger = logging.getLogger(__name__)
_REFUSAL_CAPACITY = 32


def _claim_pipe(cleanup, fd, stream, mode, diversion):
    buffer, release = _claim_fd(fd, stream, mode, diversion)
    if release is None:
        raise RuntimeError("Shared MCP requires owned stdio descriptors")

    with _claims_lock:
        claim = _claims[fd]

    def restore():
        release()
        with _claims_lock:
            if _claims.get(fd) is claim:
                # The SDK retains ownership when restoration fails.
                raise RuntimeError("Shared MCP could not restore a standard descriptor")
        if claim.private_fd is not None:
            os.close(claim.private_fd)

    cleanup.callback(restore)
    private_fd = buffer.fileno()
    if private_fd == fd or private_fd != claim.private_fd:
        raise RuntimeError("Shared MCP requires owned stdio descriptors")
    cleanup.callback(os.set_blocking, private_fd, os.get_blocking(private_fd))
    os.set_blocking(private_fd, False)
    return private_fd


async def _pipe_lines(fd):
    pending = bytearray()
    while True:
        await anyio.lowlevel.checkpoint()
        try:
            chunk = os.read(fd, 65_536)
        except BlockingIOError:
            await anyio.wait_readable(fd)
            continue
        if not chunk:
            if pending:
                yield bytes(pending)
            return
        lines = chunk.split(b"\n")
        pending.extend(lines[0])
        if len(lines) == 1:
            continue
        pending.append(10)
        yield bytes(pending)
        for line in lines[1:-1]:
            await anyio.lowlevel.checkpoint_if_cancelled()
            yield line + b"\n"
        pending = bytearray(lines[-1])


class _PipeTextOutput:
    def __init__(self, fd):
        self.fd = fd

    async def write(self, text):
        remaining = memoryview(text.encode("utf-8"))
        while remaining:
            await anyio.lowlevel.checkpoint_if_cancelled()
            try:
                count = os.write(self.fd, remaining)
            except BlockingIOError:
                await anyio.wait_writable(self.fd)
                continue
            if count == 0:
                raise BrokenPipeError("MCP output closed")
            remaining = remaining[count:]
        return len(text)

    async def flush(self):
        pass  # os.write has no userspace buffer.


@asynccontextmanager
async def _frontend(owners, settings, header_factory, local_health, dispatcher):
    peer = None
    try:
        if local_health is None:
            peer = RemotePeer(owners, settings, header_factory)
            peer.front = dispatcher
            yield peer
        else:
            from ._local import local_peer

            async with local_peer(owners, settings, header_factory, local_health, dispatcher) as peer:
                yield peer
    finally:
        # Leave the local SDK lifespan before retiring its outbound peer.
        if peer is not None:
            with anyio.CancelScope(shield=True):
                await peer.close()


async def serve(settings, header_factory, *, local_health=None):
    ready, peer = anyio.Event(), None
    refusals, pending_refusals = anyio.create_memory_object_stream[SessionMessage](_REFUSAL_CAPACITY)

    def refuse(request_id, message):
        reply = SessionMessage(JSONRPCError(
            jsonrpc="2.0", id=request_id,
            error=ErrorData(code=INVALID_REQUEST, message=message),
        ))
        try:
            refusals.send_nowait(reply)
        except anyio.WouldBlock:
            # Uncorrelated malformed frames cannot hold up EOF. A valid ID
            # needs a reply or a visible connection failure for its waiter.
            if request_id is not None:
                logger.warning("Shared MCP refusal queue is full")
                raise RuntimeError("Cannot send a correlated MCP refusal") from None

    async def send_refusals(output):
        with suppress(anyio.ClosedResourceError, anyio.BrokenResourceError):
            async with pending_refusals:
                async for reply in pending_refusals:
                    await output.send(reply)

    class RawInput:
        async def __aiter__(self):
            async for raw in _pipe_lines(input_fd):
                try:
                    body = validate_envelope(raw)
                    text = raw.decode("utf-8", "strict")
                    # Check the exact SDK JSON decoder too (e.g. a UTF-8 BOM),
                    # so its parser cannot silently drop a raw-admitted frame.
                    jsonrpc_message_adapter.validate_json(text, by_name=False)
                except ValueError:
                    await ready.wait()
                    refuse(None, "Invalid MCP envelope")
                    continue
                await ready.wait()
                request_id = body.get("id")
                if body.get("method") == "initialize" and request_id is not None:
                    try:
                        peer.arm_initialize()
                    except ValueError:
                        refuse(request_id, "Concurrent initialize is unavailable")
                        continue
                yield text

    with ExitStack() as cleanup:
        cleanup.enter_context(refusals)
        input_fd = _claim_pipe(cleanup, 0, sys.stdin, "rb", _open_stdin_diversion)
        output_fd = _claim_pipe(cleanup, 1, sys.stdout, "wb", _open_stdout_diversion)
        with anyio.CancelScope() as stdio_owner:
            async with stdio_server(stdin=RawInput(), stdout=_PipeTextOutput(output_fd)) as (incoming, outgoing):
                async with anyio.create_task_group() as owners:
                    dispatcher = JSONRPCDispatcher(incoming, outgoing)
                    async with _frontend(owners, settings, header_factory, local_health, dispatcher) as peer:
                        owners.start_soon(send_refusals, outgoing)
                        ready.set()
                        await dispatcher.run(peer.request, peer.notify, peer.intercept if local_health else None)
                    owners.cancel_scope.cancel()
                stdio_owner.cancel()
