"""Optional shared Serena transport, run with the provider's isolated interpreter.

Use the SDK at both ends. Its open GET keeps an idle session alive, its POST
handler correlates pre-dispatch errors, and it sends DELETE on normal EOF.
Never replay requests, including edits, after a transport failure.
"""

import asyncio
import logging
import os
import sys
from contextlib import asynccontextmanager
from importlib.metadata import version


@asynccontextmanager
async def pipe_reader():
    # The SDK's default stdin uses a worker thread blocked in readline.
    # After a refused POST the client is waiting for our error or EOF and
    # cannot be relied on to close stdin to release that thread.
    # Match the stock proxy's 128 MiB response ceiling for input frames.
    # Oversize messages fail the connection, never forward a partial edit.
    reader = asyncio.StreamReader(limit=128 * 1024 * 1024)
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
    )
    try:
        yield reader
    finally:
        transport.close()


class PipeOutput:
    """Use cancellable writes when a client closes stdin before draining stdout."""

    async def write(self, text: str) -> int:
        import anyio

        pending = memoryview(text.encode("utf-8"))
        while pending:
            await anyio.wait_writable(1)
            try:
                pending = pending[os.write(1, pending) :]
            except BlockingIOError:
                continue
        return len(text)

    async def flush(self) -> None:
        pass  # os.write is unbuffered.


async def relay(port: int) -> None:
    import anyio
    import httpx2
    from mcp.client.streamable_http import streamable_http_client
    from mcp.server.stdio import stdio_server

    async def forward(source, destination):
        async for message in source:
            if isinstance(message, Exception):
                raise ValueError("Invalid MCP message")
            await destination.send(message)
        tasks.cancel_scope.cancel()

    # Never route local source through an ambient HTTP proxy. Keep finite
    # connect/write deadlines and the SDK's five-minute SSE read budget.
    os.set_blocking(1, False)
    with anyio.CancelScope() as cleanup:
        async with (
            pipe_reader() as stdin,
            stdio_server(stdin=stdin, stdout=PipeOutput()) as (requests, replies),
            replies,
            httpx2.AsyncClient(trust_env=False, timeout=httpx2.Timeout(5, read=300)) as client,
            streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=client) as (
                responses,
                calls,
            ),
            anyio.create_task_group() as tasks,
        ):
            tasks.start_soon(forward, responses, replies)
            try:
                await forward(requests, calls)
            finally:
                # Bound both best-effort DELETE and draining the output pipe.
                cleanup.deadline = anyio.current_time() + 2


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
