"""Run with Serena's Python. Exercise real stdio on an expiring loopback fixture."""

import json
import queue
import select
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def refused_connection():
    # Reserve a non-listening port and keep stdin open while awaiting EOF.
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        script = Path(__file__).resolve().parents[1] / "serena_stdio.py"
        with subprocess.Popen(
            [sys.executable, "-I", str(script), str(unused.getsockname()[1])],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        ) as child:
            print(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-06-18",
                            "capabilities": {},
                            "clientInfo": {"name": "test", "version": "1"},
                        },
                    }
                ),
                file=child.stdin,
                flush=True,
            )
            try:
                if child.wait(timeout=12) == 0:
                    raise AssertionError("refused connection reported success")
            finally:
                if child.poll() is None:
                    child.terminate()


def exercise(negotiated="2025-06-18", *, stall_delete=True, drain=False, stall_post=False):
    stream = threading.Event()
    deleted = threading.Event()
    release_delete = threading.Event()
    waiting = threading.Event()
    cancelled = threading.Event()
    post_started = threading.Event()
    calls = []
    versions = []

    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def reply(self, status, message=None):
            body = json.dumps(message).encode() if message else b""
            self.send_response(status)
            if status == 200:
                self.send_header("Mcp-Session-Id", "fixture")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            versions.append(("GET", self.headers.get("MCP-Protocol-Version")))
            if self.headers.get("Mcp-Session-Id") != "fixture":
                return self.reply(400)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            stream.set()
            deleted.wait(15)

        def do_DELETE(self):
            versions.append(("DELETE", self.headers.get("MCP-Protocol-Version")))
            if self.headers.get("Mcp-Session-Id") == "fixture":
                deleted.set()
            # The proxy must release the checkout lock even if DELETE stalls.
            if stall_delete:
                release_delete.wait(15)
            else:
                self.reply(204)

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            method = request["method"]
            versions.append((method, self.headers.get("MCP-Protocol-Version")))
            if method == "initialize":
                result = {
                    "protocolVersion": negotiated,
                    "capabilities": {},
                    "serverInfo": {"name": "fixture", "version": "1"},
                }
                self.reply(200, {"jsonrpc": "2.0", "id": request["id"], "result": result})
            elif method == "notifications/cancelled":
                if request["params"]["requestId"] == "pending":
                    cancelled.set()
                self.reply(202)
            elif stall_post and method == "notifications/initialized":
                post_started.set()
                release_delete.wait(15)
            elif "id" not in request:
                self.reply(202)
            elif request["id"] == "large":
                self.reply(
                    200,
                    {"jsonrpc": "2.0", "id": "large", "result": {"data": "a" * (2 * 1024 * 1024)}},
                )
            else:
                calls.append(request["id"])
                if request["id"] == "pending":
                    waiting.set()
                    cancelled.wait(5)
                # Match MCP 2.2's pre-dispatch rejection, including the null id.
                self.reply(
                    404,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": "Session not found"},
                    },
                )

    script = Path(__file__).resolve().parents[1] / "serena_stdio.py"
    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        child = subprocess.Popen(
            [sys.executable, "-I", str(script), str(server.server_port)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        responses = queue.Queue()

        def read():
            frames = 1 if stall_post else 3 + int(drain)
            for _ in range(frames):
                responses.put(json.loads(child.stdout.readline()))

        def send(method, **kwargs):
            print(
                json.dumps(dict(jsonrpc="2.0", method=method, **kwargs)),
                file=child.stdin,
                flush=True,
            )

        threading.Thread(target=read, daemon=True).start()
        try:
            send(
                "initialize",
                id="handshake",
                params={
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            )
            if responses.get(timeout=15)["id"] != "handshake":
                raise AssertionError("initialization failed")
            send("notifications/initialized")
            if not stream.wait(5):
                raise AssertionError("no standing GET to keep the session alive")
            if stall_post:
                if not post_started.wait(5):
                    raise AssertionError("initialization notification never arrived")
                send("tools/list", id="queued")
                child.stdin.close()
                if child.wait(timeout=8) or calls:
                    raise AssertionError("stalled POST blocked EOF or replayed queued request")
                return
            send("tools/list", id="pending")
            if not waiting.wait(5):
                raise AssertionError("request never arrived")
            send("notifications/cancelled", params={"requestId": "pending"})
            if not cancelled.wait(3):
                raise AssertionError("cancellation queued behind request")
            for expected in ("pending", 0):
                if expected == 0:
                    send("tools/list", id=0, params={"cursor": "a" * 131072})
                reply = responses.get(timeout=5)
                if reply["id"] != expected or reply["error"]["code"] != -32600:
                    raise AssertionError("uncorrelated expiry error")
            send("tools/list", id="large")
            if drain:
                if responses.get(timeout=5)["id"] != "large":
                    raise AssertionError("large response lost")
            elif not select.select([child.stdout], [], [], 5)[0]:
                raise AssertionError("large reply never reached the pipe")
            child.stdin.close()
            if child.wait(timeout=8) or not deleted.is_set() or calls != ["pending", 0]:
                raise AssertionError("request replay or leaked session")
            if versions[0] != ("initialize", None) or any(
                version != negotiated for _, version in versions[1:]
            ):
                raise AssertionError(f"incorrect protocol version headers: {versions}")
        finally:
            release_delete.set()
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=5)
            server.shutdown()


if __name__ == "__main__":
    exercise(stall_post=True)
    exercise()
    exercise("2025-11-25", stall_delete=False)
    exercise("2025-11-25", drain=True)
    refused_connection()
