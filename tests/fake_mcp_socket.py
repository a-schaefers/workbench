"""A profile's server for the tests: MCP's HTTP on a unix socket, by the wire emacs-os-mcp's solo
Emacs speaks (its README, *An Emacs on its own: solo, on a unix socket*), with none of Emacs.
workbench/mcp_shim.py is tested against it, and so is whatever asks "is this profile up".

    with FakeMcpSocket(directory) as fake:      # binds <directory>/mcp.sock, mode 600
        ... fake.path ...                       # the socket, a str
        fake.wait_received(2)                   # an event, never a sleep
        fake.received[0].line, .headers, .body, .message

Like the real one: a connection is one message (`POST /mcp HTTP/1.1` with a Content-Length), the
answer is 200 with a JSON body or 202 with none for a notification, then the server closes; no
token is asked for or looked at; an Origin header is 403, a Host that is not this machine 403,
another path 404, another method 405, a head over 64 KB 431, a body over 16 MB 413, a request
it cannot read 400; a connection past CAP (32) at once is closed unanswered; and a client that
half-closes before its answer is one that hung up: the request is dropped, unanswered
(`eof_before_answer` on its record says so). It answers `initialize`, `tools/list`, `ping` and
`tools/call` for two tools: `echo` (its `text` back) and `slow` (holds until `release()`, or
its `seconds` when given, then answers its `text`, or `slow done`).

Knobs, each `fail(kind, arg, on=...)` where `on` is "*" (every message), a JSON-RPC method, or
`tools/call:<tool>`; `mend()` takes them all back:
    status     answer HTTP <arg> (403, 500 ...) with a JSON-RPC error body, as the real one's 4xx
    garbage    200 with a body that is not JSON (<arg> bytes, or a default)
    body       200 with exactly <arg> (bytes) as the body: a wrong id, a request of the server's
               own, JSON spread over lines
    oversized  200 claiming a Content-Length of <arg> (default 16 MB + 1), no body sent, held open
    bighead    more than 64 KB of header and no end to it, held open
    hang       the request is read and never answered
    close      the request is read and the connection closed, unanswered
    short      200 claiming more body than it sends, then closed
    raw        exactly <arg> (bytes) as the whole answer, head and all, then closed
`received` is every request read whole, in order: `line` (the request line), `headers` (as sent,
in order; `header(name)`), `body`, `message` (the JSON-RPC object, or None), `status` (what was
answered, None when nothing), `eof_before_answer`, and `closed` (its connection is over: after
an answer, once the client has closed its end; `wait_closed(n)`). `connections` counts accepts,
`peak` the most open at once, `refused` those past the cap. `busy()` stops taking connections
until `idle()`: with a small `backlog=` the listener's queue fills and the next connect is told
EAGAIN. `stop()` ends every thread and removes the socket; the directory is its maker's.

    python3 tests/fake_mcp_socket.py DIRECTORY     # serves until SIGTERM, prints the socket's path

Two more for a test, both speaking the wire as a client: `post(path, message)` is one message on
one connection, (status, the answer or None); `solo_emacs(directory)` is the REAL server, a
throwaway `emacs -Q` that emacs-os-mcp's own tools/solo-emacs starts on <directory>/s/mcp.sock
(it reads and writes nothing of the user's), for the one test that proves the shim against it
and for the profiles' acceptance test. It skips the test where there is no Emacs or no
emacs-os-mcp ($EMACS_OS_MCP_HOME, else ~/repos/emacs-os-mcp): Workbench ships neither.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import unittest
from dataclasses import dataclass, field
from pathlib import Path

MAX_HEAD = 64 * 1024
MAX_BODY = 16 * 1024 * 1024
MAX_SOCKET_NAME = 100
TOOLS = [
    {"name": "echo", "description": "Gives its text back.",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
    {"name": "slow", "description": "Answers once the test lets it, or after its seconds.",
     "inputSchema": {"type": "object", "properties": {"seconds": {"type": "number"}, "text": {"type": "string"}}}},
]


@dataclass
class Request:
    line: str
    headers: list[tuple[str, str]]
    body: bytes
    message: dict | None = None
    status: int | None = None
    eof_before_answer: bool = False
    closed: bool = False

    def header(self, name: str) -> str | None:
        return next((v for k, v in self.headers if k.lower() == name.lower()), None)

    @property
    def method(self) -> str | None:
        return self.message.get("method") if isinstance(self.message, dict) else None


@dataclass(eq=False)
class _Conn:
    sock: socket.socket
    counted: bool = True
    req: Request | None = None
    thread: threading.Thread | None = field(default=None, repr=False)


class FakeMcpSocket:
    CAP = 32

    def __init__(self, directory, name: str = "mcp.sock", *, server: str = "fake", backlog: int = 128):
        self.path = str(Path(directory) / name)
        if len(os.fsencode(self.path)) > MAX_SOCKET_NAME:
            raise ValueError(f"a socket's name is at most {MAX_SOCKET_NAME} bytes: {self.path}")
        self.server, self.backlog = server, backlog
        self.received: list[Request] = []
        self.connections = self.peak = self.refused = self.open = 0
        self.changed = threading.Condition()
        self._faults: dict[str, tuple[str, object]] = {}
        self._gate = threading.Event()
        self._stopping = threading.Event()
        self._taking = threading.Event()
        self._taking.set()
        self._conns: set[_Conn] = set()
        self._threads: list[threading.Thread] = []
        self._listener: socket.socket | None = None
        self._accepting: threading.Thread | None = None
        self._wake = socket.socketpair()

    # ---- its life ------------------------------------------------------------------------------
    def start(self) -> "FakeMcpSocket":
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        before = os.umask(0o177)
        try:
            listener.bind(self.path)
        finally:
            os.umask(before)
        listener.listen(self.backlog)
        self._listener = listener
        self._accepting = threading.Thread(target=self._accept, name="fake-mcp-accept", daemon=True)
        self._accepting.start()
        return self

    def stop(self) -> None:
        """No thread and no file left: every connection is cut, every handler joined."""
        if self._stopping.is_set():
            return
        self._stopping.set()
        self._gate.set()
        self._taking.set()
        self._wake[1].send(b"x")
        if self._accepting:
            self._accepting.join()
        with self.changed:
            conns = list(self._conns)
        for c in conns:
            try:
                c.sock.shutdown(socket.SHUT_RDWR)  # wakes a handler blocked in recv
            except OSError:
                pass
        for t in self._threads:  # every handler there ever was, the answered ones too
            t.join()
        if self._listener:
            self._listener.close()
        for s in self._wake:
            s.close()
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass

    def __enter__(self) -> "FakeMcpSocket":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    def threads(self) -> list[threading.Thread]:
        """Its threads still alive (none after stop)."""
        return [t for t in [self._accepting, *self._threads] if t and t.is_alive()]

    # ---- knobs ---------------------------------------------------------------------------------
    def fail(self, kind: str, arg=None, on: str = "*") -> None:
        if kind not in ("status", "garbage", "body", "oversized", "bighead", "hang", "close", "short", "raw"):
            raise ValueError(kind)
        self._faults[on] = (kind, arg)

    def mend(self) -> None:
        self._faults.clear()

    def release(self) -> None:
        """Let every `slow` call answer, those to come too (hold() takes that back)."""
        self._gate.set()

    def hold(self) -> None:
        self._gate.clear()

    def busy(self) -> None:
        """Take no connection until idle(): what connects meanwhile waits in the listener's queue
        (`backlog` of them, a few more by the kernel's own count), and past it is told EAGAIN, as
        by an Emacs busy in one long step."""
        self._taking.clear()

    def idle(self) -> None:
        self._taking.set()

    # ---- waiting on what happened --------------------------------------------------------------
    def wait(self, what, timeout: float = 20) -> bool:
        """Until what() is true: asked again at every change here. False when it never was."""
        with self.changed:
            return self.changed.wait_for(what, timeout)

    def wait_received(self, n: int, timeout: float = 20) -> bool:
        return self.wait(lambda: len(self.received) >= n, timeout)

    def wait_closed(self, n: int, timeout: float = 20) -> bool:
        """Until N of the requests read have had their client close its end."""
        return self.wait(lambda: sum(r.closed for r in self.received) >= n, timeout)

    def _note(self) -> None:
        self.changed.notify_all()

    # ---- the listener --------------------------------------------------------------------------
    def _accept(self) -> None:
        assert self._listener is not None
        while not self._stopping.is_set():
            self._taking.wait()
            ready, _, _ = select.select([self._listener, self._wake[0]], [], [])
            if self._wake[0] in ready:
                return
            if not self._taking.is_set():
                continue  # busy() while this waited: the connection stays in the queue
            try:
                sock, _ = self._listener.accept()
            except OSError:
                return
            conn = _Conn(sock)
            with self.changed:
                self.connections += 1
                if self.open >= self.CAP:  # the real one closes the 33rd at once, unanswered
                    self.refused += 1
                    self._note()
                    sock.close()
                    continue
                self.open += 1
                self.peak = max(self.peak, self.open)
                self._conns.add(conn)
                conn.thread = threading.Thread(target=self._serve, args=(conn,), name="fake-mcp-conn", daemon=True)
                self._threads = [t for t in self._threads if t.is_alive()] + [conn.thread]
                conn.thread.start()  # before anyone is told of the connection: threads() counts it
                self._note()

    def _uncount(self, conn: _Conn) -> None:
        with self.changed:
            if conn.counted:
                conn.counted = False
                self.open -= 1
                self._note()

    def _serve(self, conn: _Conn) -> None:
        try:
            self._handle(conn)
        except OSError:
            pass
        finally:
            self._uncount(conn)
            try:
                conn.sock.close()
            except OSError:
                pass
            with self.changed:
                if conn.req is not None:
                    conn.req.closed = True
                self._conns.discard(conn)
                self._note()

    # ---- one connection ------------------------------------------------------------------------
    def _handle(self, conn: _Conn) -> None:
        sock = conn.sock
        buf = b""
        while b"\r\n\r\n" not in buf:
            if len(buf) > MAX_HEAD:
                self._send(conn, None, 431, _error(None, -32600, "Request head too large"))
                return
            chunk = sock.recv(65536)
            if not chunk:
                return
            buf += chunk
        head, _, rest = buf.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        headers = []
        for line in lines[1:]:
            name, sep, value = line.partition(":")
            if sep:
                headers.append((name.strip(), value.strip()))
        req = Request(lines[0], headers, b"")
        seen = re.fullmatch(r"([A-Z]+) ([^ ]+) HTTP/1\.[01]", lines[0])
        length = req.header("content-length") or "0"
        refusal = None
        if not seen:
            refusal = (400, "Malformed HTTP request")
        elif req.header("origin") is not None:
            refusal = (403, "Requests with an Origin header are refused")
        elif not re.fullmatch(r"(127\.0\.0\.1|localhost|\[::1\])(:[0-9]+)?", req.header("host") or "localhost"):
            refusal = (403, "Host must be loopback")
        elif not re.fullmatch(r"/mcp/?(\?.*)?", seen.group(2)):
            refusal = (404, "Not found; the MCP endpoint is /mcp")
        elif seen.group(1) != "POST":
            refusal = (405, "Only POST is supported")
        elif not re.fullmatch(r"[0-9]{1,10}", length):
            refusal = (400, "Bad Content-Length")
        elif int(length) > MAX_BODY:
            refusal = (413, "Body too large")
        if refusal:
            with self.changed:
                conn.req = req
                self.received.append(req)
                self._note()
            self._send(conn, req, refusal[0], _error(None, -32600, refusal[1]))
            return
        want, parts, have = int(length), [rest], len(rest)
        while have < want:
            chunk = sock.recv(65536)
            if not chunk:
                return  # hung up mid-request: nothing was received whole
            parts.append(chunk)
            have += len(chunk)
        req.body = b"".join(parts)[:want]
        try:
            message = json.loads(req.body)
        except ValueError:
            message = None
        req.message = message if isinstance(message, dict) else None
        with self.changed:
            conn.req = req
            self.received.append(req)
            self._note()
        self._answer(conn, req)

    def _fault(self, req: Request) -> tuple[str, object] | None:
        tool = ((req.message or {}).get("params") or {}).get("name") if req.method == "tools/call" else None
        for key in (f"tools/call:{tool}", req.method, "*"):
            if key in self._faults:
                return self._faults[key]
        return None

    def _answer(self, conn: _Conn, req: Request) -> None:
        fault = self._fault(req)
        kind, arg = fault or (None, None)
        if kind == "hang":
            self._stopping.wait()
            return
        if kind == "close":
            return
        if kind == "bighead":
            conn.sock.sendall(b"HTTP/1.1 200 OK\r\n" + b"X-Pad: " + b"x" * (MAX_HEAD + 4096))
            self._stopping.wait()
            return
        if kind == "oversized":
            self._raw(conn, req, 200, b"", claim=int(arg) if arg else MAX_BODY + 1)
            self._stopping.wait()
            return
        if kind == "raw":
            self._uncount(conn)
            conn.sock.sendall(arg)
            return
        if kind == "short":
            self._raw(conn, req, 200, b'{"jsonrpc":"2.0",', claim=4096)
            return
        if kind == "status":
            self._send(conn, req, int(arg), _error(None, -32600, "refused by the test"))
            return
        if kind == "garbage":
            self._send(conn, req, 200, arg if isinstance(arg, bytes) else b"<html>not JSON</html>")
            return
        if kind == "body":
            self._send(conn, req, 200, arg)
            return
        msg = req.message
        if msg is None:
            self._send(conn, req, 200, _error(None, -32700, "Parse error"))
            return
        rid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
        if "id" not in msg:
            self._send(conn, req, 202, None)
            return
        if method == "initialize":
            result = {"protocolVersion": params.get("protocolVersion") or "2025-06-18",
                      "capabilities": {"tools": {}}, "serverInfo": {"name": self.server, "version": "1"},
                      "instructions": "A stand-in server for tests: echo and slow."}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call" and params.get("name") == "echo":
            result = _text(str((params.get("arguments") or {}).get("text", "")))
        elif method == "tools/call" and params.get("name") == "slow":
            args = params.get("arguments") or {}
            self._gate.wait(args["seconds"] if isinstance(args.get("seconds"), (int, float)) else None)
            if self._stopping.is_set():
                return
            result = _text(str(args.get("text", "slow done")))
        elif method == "tools/call":
            self._send(conn, req, 200, _error(rid, -32602, f"Unknown tool: {params.get('name')}"))
            return
        else:
            self._send(conn, req, 200, _error(rid, -32601, f"Method not found: {method}"))
            return
        self._send(conn, req, 200, json.dumps({"jsonrpc": "2.0", "id": rid, "result": result}).encode())

    def _send(self, conn: _Conn, req: Request | None, status: int, body: bytes | None) -> None:
        self._raw(conn, req, status, body or b"", claim=len(body or b""), typed=body is not None)
        # the real one closes after its answer; the client's own close is what `closed` waits on
        try:
            conn.sock.shutdown(socket.SHUT_WR)
            while conn.sock.recv(65536):
                pass
        except OSError:
            pass

    def _raw(self, conn: _Conn, req: Request | None, status: int, body: bytes, *, claim: int, typed: bool = True) -> None:
        if req is not None:
            # a client that half-closed before its answer hung up, to the real one: dropped
            conn.sock.setblocking(False)
            try:
                if conn.sock.recv(1, socket.MSG_PEEK) == b"":
                    with self.changed:
                        req.eof_before_answer = True
                        self._note()
                    raise ConnectionAbortedError
            except BlockingIOError:
                pass
            finally:
                conn.sock.setblocking(True)
            with self.changed:
                req.status = status
                self._note()
        self._uncount(conn)  # before the answer leaves: its reader may connect again at once
        words = {200: "OK", 202: "Accepted", 400: "Bad Request", 403: "Forbidden", 404: "Not Found",
                 405: "Method Not Allowed", 413: "Content Too Large", 431: "Request Header Fields Too Large"}
        conn.sock.sendall((f"HTTP/1.1 {status} {words.get(status, 'Status')}\r\n"
                           + ("Content-Type: application/json\r\n" if typed and body else "")
                           + f"Content-Length: {claim}\r\nConnection: close\r\n\r\n").encode() + body)


def _error(rid, code: int, message: str) -> bytes:
    return json.dumps({"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}).encode()


def _text(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": False}


def post(path: str, message: dict, timeout: float = 70) -> tuple[int, dict | None]:
    """MESSAGE on a connection of its own to the socket PATH, by the wire: (status, the JSON
    answer, None where there is none). OSError where nothing listens."""
    body = json.dumps(message).encode()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(path)
        sock.sendall(b"POST /mcp HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n"
                     b"Content-Length: %d\r\n\r\n" % len(body) + body)
        got = b""
        while chunk := sock.recv(65536):  # the server closes after its answer
            got += chunk
    head, _, rest = got.partition(b"\r\n\r\n")
    seen = re.match(rb"HTTP/1\.[01] ([0-9]{3})", head)
    if not seen:
        raise ConnectionError("closed without an answer")
    return int(seen.group(1)), (json.loads(rest) if rest else None)


def solo_emacs_tool() -> Path | None:
    """emacs-os-mcp's tools/solo-emacs where this machine has it and an Emacs to run, else None."""
    home = Path(os.environ.get("EMACS_OS_MCP_HOME") or Path.home() / "repos" / "emacs-os-mcp")
    tool = home / "tools" / "solo-emacs"
    return tool if os.access(tool, os.X_OK) and shutil.which(os.environ.get("EMACS") or "emacs") else None


@contextlib.contextmanager
def solo_emacs(directory, wait: float = 120):
    """A real solo Emacs serving DIRECTORY/s/mcp.sock, its state in DIRECTORY/state: yields the
    socket's path once it answers a ping, and ends that Emacs, by its pid, on the way out. The
    tool becomes the Emacs (its header), so the process started is the one signalled."""
    tool = solo_emacs_tool()
    if tool is None:
        raise unittest.SkipTest("no emacs on PATH, or no emacs-os-mcp checkout ($EMACS_OS_MCP_HOME)")
    path = str(Path(directory) / "s" / "mcp.sock")
    log = Path(directory) / "emacs.log"
    with open(log, "wb") as out:
        proc = subprocess.Popen([str(tool), path, str(Path(directory) / "state")],
                                stdin=subprocess.DEVNULL, stdout=out, stderr=out)
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                if post(path, {"jsonrpc": "2.0", "id": 0, "method": "ping"}, timeout=10)[0] == 200:
                    break
            except OSError:
                pass
            # its start is another program's: no event of ours says "listening", so it is asked
            # again, each wait ending early if that Emacs died
            try:
                proc.wait(0.05)
                raise RuntimeError(f"the solo Emacs exited {proc.returncode}: {log.read_text(errors='replace')[-2000:]}")
            except subprocess.TimeoutExpired:
                if time.monotonic() > deadline:
                    raise RuntimeError(f"the solo Emacs did not answer in {wait} s") from None
        yield path
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(30)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: python3 tests/fake_mcp_socket.py DIRECTORY")
    done = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: done.set())
    signal.signal(signal.SIGINT, lambda *_: done.set())
    with FakeMcpSocket(sys.argv[1]) as _fake:
        print(_fake.path, flush=True)
        done.wait()
