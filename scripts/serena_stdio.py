"""Optional shared Serena transport, run with the provider's isolated interpreter.

Use the SDK at both ends. Its open GET keeps an idle session alive, its POST
handler correlates pre-dispatch errors, and it requests DELETE on EOF or SIGTERM.
Never replay requests, including edits, after a transport failure.
"""

import asyncio
import logging
import os
import signal
import sys
from contextlib import asynccontextmanager
from dataclasses import replace
from importlib.metadata import version


@asynccontextmanager
async def pipe_reader(begin_cleanup):
    # The SDK's default stdin uses a worker thread blocked in readline.
    # After a refused POST the client is waiting for our error or EOF and
    # cannot be relied on to close stdin to release that thread.
    # Match the stock proxy's 128 MiB response ceiling for input frames.
    # Oversize messages fail the connection, never forward a partial edit.
    class StdinReader(asyncio.StreamReader):
        def feed_eof(self):
            # An HTTP notification can hold the SDK writer while the next
            # request waits to be forwarded. Observe EOF below that queue.
            begin_cleanup()
            super().feed_eof()

    reader = StdinReader(limit=128 * 1024 * 1024)
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
    )
    try:
        yield reader, transport
    finally:
        transport.close()


class PipeOutput:
    """Use cancellable writes when a client closes stdin before draining stdout."""

    def __init__(self, stop):
        self.stop = stop

    async def write(self, text: str) -> int:
        import anyio

        pending = memoryview(text.encode("utf-8"))
        while pending:
            await anyio.wait_writable(1)
            try:
                pending = pending[os.write(1, pending) :]
            except BlockingIOError:
                continue
            except BrokenPipeError:
                # The SDK handles ClosedResourceError as a normal disconnect.
                # Letting the writer crash would cancel HTTP teardown too.
                self.stop()
                raise anyio.ClosedResourceError from None
        return len(text)

    async def flush(self) -> None:
        pass  # os.write is unbuffered.


async def relay(port: int) -> None:
    import anyio
    import httpx2
    from mcp.client.streamable_http import streamable_http_client
    from mcp.server.stdio import stdio_server
    from mcp.shared.inbound import MCP_PROTOCOL_VERSION_HEADER
    from mcp.shared.message import ClientMessageMetadata
    from mcp_types import JSONRPCError, JSONRPCRequest, JSONRPCResponse
    from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS

    initialize_id = None
    negotiated = None

    def from_stdio(envelope):
        nonlocal initialize_id
        request = envelope.message
        if isinstance(request, JSONRPCRequest) and request.method == "initialize":
            if initialize_id is not None or negotiated is not None:
                raise ValueError("Duplicate initialization")
            initialize_id = request.id
        elif negotiated is not None:
            metadata = envelope.metadata or ClientMessageMetadata()
            headers = {**(metadata.headers or {}), MCP_PROTOCOL_VERSION_HEADER: negotiated}
            envelope.metadata = replace(metadata, headers=headers)

    def from_provider(response):
        nonlocal initialize_id, negotiated
        if initialize_id is None or not isinstance(response, (JSONRPCResponse, JSONRPCError)):
            return
        if response.id != initialize_id:
            return
        initialize_id = None
        if isinstance(response, JSONRPCResponse):
            negotiated = response.result.get("protocolVersion")
            if negotiated not in HANDSHAKE_PROTOCOL_VERSIONS:
                raise ValueError("Invalid handshake version")
            # EOF may trigger DELETE before the first stamped stdio message.
            client.headers[MCP_PROTOCOL_VERSION_HEADER] = negotiated

    async def forward(source, destination):
        async for message in source:
            if isinstance(message, Exception):
                raise ValueError("Invalid MCP message")
            if source is requests:
                from_stdio(message)
            else:
                from_provider(message.message)
            await destination.send(message)
        tasks.cancel_scope.cancel()

    # Never route local source through an ambient HTTP proxy. Keep finite
    # connect/write deadlines and the SDK's five-minute SSE read budget.
    os.set_blocking(1, False)
    # Keep the handler installed through SDK teardown. A second SIGTERM while
    # DELETE is pending must neither interrupt cleanup nor restart the clock.
    with anyio.open_signal_receiver(signal.SIGTERM) as signals, anyio.CancelScope() as cleanup:

        def begin_cleanup():
            cleanup.deadline = min(cleanup.deadline, anyio.current_time() + 2)

        def stop():
            begin_cleanup()
            # The SDK's stdin reader belongs to the outer stdio context.
            # Closing our pipe wakes it even when the client keeps writing.
            transport.close()
            # End forwarding only. The HTTP context outside this task group
            # still needs its chance to terminate the negotiated session.
            tasks.cancel_scope.cancel()

        async def stop_on_termination():
            await anext(signals)
            stop()

        async with (
            pipe_reader(begin_cleanup) as (stdin, transport),
            stdio_server(stdin=stdin, stdout=PipeOutput(stop)) as (requests, replies),
            replies,
            httpx2.AsyncClient(trust_env=False, timeout=httpx2.Timeout(5, read=300)) as client,
            streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=client) as (
                responses,
                calls,
            ),
            anyio.create_task_group() as tasks,
        ):
            tasks.start_soon(stop_on_termination)
            tasks.start_soon(forward, responses, replies)
            try:
                await forward(requests, calls)
            finally:
                # Bound both best-effort DELETE and draining the output pipe.
                begin_cleanup()


def main() -> int:
    # The SDK may include wire contents in parser and HTTP diagnostics.
    logging.disable(logging.CRITICAL)
    try:
        if version("mcp") != "2.2.0":
            raise RuntimeError("Requalify Serena's MCP SDK")
        import anyio

        anyio.run(relay, int(sys.argv[1]))
    except Exception as error:
        print(f"Serena SDK transport unavailable ({type(error).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
