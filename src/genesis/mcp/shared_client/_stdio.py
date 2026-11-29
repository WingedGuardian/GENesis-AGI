"""Qualified raw admission and cancellable POSIX pipe I/O; SDK owns framing."""

import os
import sys
from contextlib import ExitStack, suppress

import anyio
from mcp.server.stdio import _claim_fd, _open_stdin_diversion, _open_stdout_diversion, stdio_server
from mcp.shared.jsonrpc_dispatcher import JSONRPCDispatcher
from mcp.shared.message import SessionMessage
from mcp_types import INVALID_REQUEST, ErrorData, JSONRPCError, jsonrpc_message_adapter

from genesis.mcp.shared_http._admission import validate_envelope

from ._connection import RemotePeer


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


async def serve(settings, header_factory):
    ready, output, peer = anyio.Event(), None, None

    async def refuse():
        # Frontend may already have ended; the owner still joins this task.
        with suppress(anyio.ClosedResourceError, anyio.BrokenResourceError):
            await output.send(SessionMessage(JSONRPCError(
                jsonrpc="2.0", id=None,
                error=ErrorData(code=INVALID_REQUEST, message="Invalid MCP envelope"),
            )))

    class RawInput:
        async def __aiter__(self):
            async for raw in _pipe_lines(input_fd):
                try:
                    body = validate_envelope(raw)
                    text = raw.decode("utf-8", "strict")
                    # Check the exact SDK JSON decoder too (e.g. a UTF-8 BOM),
                    # so its parser cannot silently drop a raw-admitted frame.
                    jsonrpc_message_adapter.validate_json(text, by_name=False)
                    await ready.wait()
                    if body.get("method") == "initialize" and body.get("id") is not None:
                        peer.arm_initialize()
                except ValueError:
                    await ready.wait()
                    # As for SDK request replies, sending must not hide input EOF
                    # behind a non-reading peer. These tasks belong to the owner.
                    peer.group.start_soon(refuse)
                    continue
                yield text

    with ExitStack() as cleanup:
        input_buffer, restore_input = _claim_fd(0, sys.stdin, "rb", _open_stdin_diversion)
        if restore_input is not None:
            cleanup.callback(restore_input)
        output_buffer, restore_output = _claim_fd(1, sys.stdout, "wb", _open_stdout_diversion)
        if restore_output is not None:
            cleanup.callback(restore_output)
        input_fd, output_fd = input_buffer.fileno(), output_buffer.fileno()
        if restore_input is None or restore_output is None or input_fd == 0 or output_fd == 1:
            raise RuntimeError("Shared MCP requires owned stdio descriptors")
        for fd in (input_fd, output_fd):
            cleanup.callback(os.set_blocking, fd, os.get_blocking(fd))
            os.set_blocking(fd, False)
        with anyio.CancelScope() as stdio_owner:
            async with stdio_server(stdin=RawInput(), stdout=_PipeTextOutput(output_fd)) as (incoming, outgoing):
                output = outgoing
                async with anyio.create_task_group() as owners:
                    peer = RemotePeer(owners, settings, header_factory)
                    peer.front = JSONRPCDispatcher(incoming, outgoing)
                    ready.set()
                    try:
                        await peer.front.run(peer.request, peer.notify)
                    finally:
                        with anyio.CancelScope(shield=True):
                            await peer.close()
                    owners.cancel_scope.cancel()
                stdio_owner.cancel()
