"""The one MCP server a profile's agent has, as OpenCode starts it: MCP's stdio transport on this
side, the profile's unix socket on the other.

    python3 -I -S mcp_shim.py SOCKET

A profile is a sandboxed agent with exactly one MCP server, reached over a unix socket; OpenCode
speaks MCP over stdio or TCP, never over a socket file, so the layer names this file as the
server's command (context.profile_layer) and it runs INSIDE the agent's lane, with the agent's
rights and nothing more. It runs as a file with `-I -S` (no site machinery: the empty lane need
not read site-packages), on the standard library alone, and imports nothing of the package, as
lane.py does: the empty lane reads this one file, not the package.

Toward OpenCode: one JSON-RPC message a line on stdin and on stdout, UTF-8. Nothing else is ever
written to stdout; stderr gets one line when the start itself is refused (no argument, a relative
path, one over 100 bytes) and nothing after.

Toward the socket, the wire its server owns (emacs-os-mcp's README, *An Emacs on its own: solo,
on a unix socket*; its tools/mcp-test.py is the reference client):
- every message is ONE connection: `POST /mcp HTTP/1.1` with a Content-Length and the message as
  the body. No Authorization header (the socket's file permissions and the lane's grant are the
  whole check, and Workbench holds no secret of the server), no Origin (the server answers 403
  to one), and never a half-close after sending: the server takes an end-of-file for a client
  that hung up and drops the request.
- the answer is read by its Content-Length: 200 with a JSON body is written to stdout as one
  line, 202 is a notification's and is silence.
- messages go in parallel, a connection each, at most PARALLEL requests at once and RESERVED
  more for what is owed no answer: a call may take the server 55 s while a cancellation, or the
  answer to a prompt that call opened, has to get in meanwhile. Past that stdin is simply not
  read until one ends.
- a refused connect or a missing socket means "this profile is not running": said once, in the
  answer, with no retry.

What went wrong is answered where an answer is owed, and only there. A request (a method and an
id) gets a JSON-RPC error with its id and a plain sentence of this file's own; a `tools/call`
whose profile is not running gets a tool result with `isError`, which the model reads as the
tool's failure and not as a broken protocol. A notification, a line that is no JSON object and a
line over the body limit get nothing: there is no id to answer. Nor does a request OpenCode
cancelled (`notifications/cancelled`) while it was in flight: the server drops it, and MCP's
client ignores what comes after its cancel.

Nothing from the socket's side is trusted beyond the wire. A poisoned server is the case this
exists for (a profile's agent runs code in its server: Lisp, in an Emacs), so an answer is
parsed and written again as one line of ASCII JSON, never passed through as bytes (a newline in
a body would be a second message to OpenCode); it must be the answer to THIS request (its id, a result or an error, no
method: over this wire a server answers, it never calls its client); sizes are capped before a
byte of the body is read; a status's own body is never read at all; one answer over BIG at a
time is turned into objects and back (a body of empty objects grows some 27 times as it is
parsed); and a server that never answers costs one thread until its deadline. This file writes
no file, logs nothing, and opens nothing but the one socket, whose name must be a socket itself:
on Linux the name is opened once, without following a link (O_PATH | O_NOFOLLOW), checked to be
a socket by that descriptor, and connected to through /proc/self/fd/N, so the socket reached is
the one checked. A link planted beside it that leads to another socket is refused here by name,
and by the lane's Landlock rule by the file reached. On macOS, with no O_PATH, the name is looked
at before and after the connect and the connection's peer must be bound by this very name
(getpeername), which a link or a hard link to another socket can't fake (Phase 3m). Built
2026-12-07 with the profiles' first version."""
from __future__ import annotations

import errno
import json
import os
import re
import select
import socket
import stat
import sys
import threading
import time

MAX_SOCKET_NAME = 100           # bytes, the server's own limit for its socket (the kernel's is 108)
MAX_HEAD = 64 * 1024            # an answer's head, as a request's on the wire
MAX_BODY = 16 * 1024 * 1024     # a message's body, either way (the wire names a request's)
# The server takes 32 connections at once and closes the 33rd unanswered. Until emacs-os-mcp's
# c5ee907 (2026-12-07) it counted a connection until it had SEEN the client's close, and took the
# next one first, so a client that kept all 32 busy lost a message now and then to its own
# connection of a moment ago: 2 of 400 slow calls against a real solo Emacs at 32, none at 31
# and below, 363 at 33 (2026-12-07). c5ee907 counts one only until its answer is sent and lets
# 32 wait in its listen queue (it was Emacs's 5: 1,337 of 1,500 pings sent 32 at a time were told
# EAGAIN, see _dial). The bound stays 24: an older emacs-os-mcp still runs the old count, and the
# launcher's own ping and RESERVED need room under 32.
PARALLEL = 24
# More connections for what is owed no answer (a notification): a cancellation of a call in
# flight gets in when PARALLEL calls are busy (2026-12-07 review). 24 + 4 stays under 32.
RESERVED = 4
# An answer's body over this is parsed and written again one at a time: a 16 MB body of empty
# objects cost the shim 440 MB, and four at once 1.36 GB (2026-12-07 review); smaller ones stay
# parallel, at some 7 MB each at worst.
BIG = 256 * 1024
SEND_SECS = 10                  # connect and send: the server drops a request not whole in 10 s
ANSWER_SECS = 70                # a call may take the server 55 s; its reference client waits 70
DRAIN_SECS = 5                  # at stdin's end, for what is in flight

FAILED = -32000                 # JSON-RPC's range for an implementation's own errors
DOWN = ("This profile's server is not running: nothing answers on its socket. It is started by "
        "the user, never by a tool call, so calling again will not help.")
CLOSED = "The profile's server closed the connection without an answer."
USAGE = "usage: python3 -I -S mcp_shim.py SOCKET (an absolute path of at most 100 bytes)"
NOT_SOCKET = "The profile's socket path does not name a socket (a link or a file is there): refused."
NOT_OURS = "The profile's socket path reached a socket bound by another name (a link): refused."

_O_PATH = getattr(os, "O_PATH", None)  # Linux's: a descriptor of the name itself, opened for nothing
_pause = time.sleep  # a name of its own: the test of a full queue waits on this call, not on a clock
_big = threading.Semaphore(1)  # the one answer over BIG being parsed and written again


class Fault(Exception):
    """Why one message got no answer from the socket: the sentence its request is answered with."""


class Down(Fault):
    """Nothing listens on the socket: the profile is not running."""


def refusal(path: str) -> str | None:
    """Why PATH cannot be the socket, by its spelling alone (what is there is looked at with each
    connection: a profile may start after its agent)."""
    if not path.startswith("/"):
        return "the socket's path must be absolute"
    if len(os.fsencode(path)) > MAX_SOCKET_NAME:
        return f"the socket's path is over {MAX_SOCKET_NAME} bytes"
    return None


def _fault(e: OSError) -> Fault:
    if isinstance(e, TimeoutError):
        return Fault("The profile's server did not answer in time.")
    if e.errno in (errno.ENOENT, errno.ECONNREFUSED, errno.ENOTDIR):
        return Down(DOWN)
    if e.errno in (errno.ECONNRESET, errno.EPIPE):  # how the server's 33rd connection ends, too
        return Fault(CLOSED)
    # the errno's name is the kernel's word, never the server's
    return Fault(f"The profile's socket cannot be reached ({errno.errorcode.get(e.errno or 0, 'error')}).")


def _dial(path: str, deadline: float) -> socket.socket:
    """A connection to the socket named PATH, or a Fault: never through a link, never to a file.

    On Linux the name is opened once without following a link (O_PATH | O_NOFOLLOW: a link gives
    the link itself, which is no socket) and connected to through /proc/self/fd/N, so the socket
    reached is the inode checked. Looking at the name and then connecting to it by name could be
    raced: a server that can write its socket's directory swapped in a link to another socket
    between the looks, and 398 of 3,000 pings reached that other socket (2026-12-07 review).
    Without O_PATH (macOS) the name is looked at before and after, and the peer's bound name
    decides (_dial_by_name)."""
    if _O_PATH is None:
        return _dial_by_name(path, deadline)
    try:
        fd = os.open(path, _O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise Fault(NOT_SOCKET) from None
        raise
    try:
        if not stat.S_ISSOCK(os.fstat(fd).st_mode):
            raise Fault(NOT_SOCKET)
        try:
            return _connect(f"/proc/self/fd/{fd}", deadline)
        except FileNotFoundError:  # the socket is there (fd holds it): /proc is what is missing
            raise Fault("The profile's socket cannot be reached: /proc/self/fd is not there.") from None
    finally:
        os.close(fd)


def _dial_by_name(path: str, deadline: float) -> socket.socket:
    """Without O_PATH (macOS; Phase 3m, 2026-12-07): the name looked at before and after the
    connect, and then the connection asked whose socket it reached. Looking twice is racy by
    nature (a link swapped in and back between the looks passes both), and Darwin has no way to
    connect by a descriptor (no O_PATH, no connectat), so what decides is the peer's own bound
    name (getpeername: the path its server bound, kept by the kernel with the socket): it must
    be this socket's name, its directory by its real path. A link to another socket, swapped in
    or not, and a hard link to one (a second name; a stat of it can't tell) reach a socket bound
    elsewhere, refused before a byte is sent. A server that bound by a relative path or any
    other spelling is refused too: refused where it could have run, never the other way."""
    named = os.lstat(path)
    if not stat.S_ISSOCK(named.st_mode):
        raise Fault(NOT_SOCKET)
    sock = _connect(path, deadline)
    try:
        now = os.lstat(path)
        if not stat.S_ISSOCK(now.st_mode) or (now.st_dev, now.st_ino) != (named.st_dev, named.st_ino):
            raise Fault("The profile's socket was replaced while connecting: refused.")
        if not _bound_here(sock, path):
            raise Fault(NOT_OURS)
    except BaseException:
        sock.close()
        raise
    return sock


def _bound_here(sock: socket.socket, path: str) -> bool:
    """Whether ``sock``'s peer is a socket bound by the name ``path`` (or by the same name in
    its directory's real path: /var is /private/var on macOS). The directory is resolved here,
    the last name never: a link planted at the name must not make another socket's name ours."""
    try:
        peer = sock.getpeername()
    except OSError:
        return False
    if isinstance(peer, bytes):
        peer = os.fsdecode(peer)
    if not isinstance(peer, str) or not peer.startswith("/"):
        return False
    own = {path, os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))}
    return peer in own or os.path.join(os.path.realpath(os.path.dirname(peer)), os.path.basename(peer)) in own


def _connect(where: str, deadline: float) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        pause = 0.005
        while True:
            sock.settimeout(max(0.001, deadline - time.monotonic()))
            try:
                sock.connect(where)
                return sock
            except BlockingIOError:
                # EAGAIN: the listener's queue is full. The server is busy, not down (an Emacs
                # takes connections between its own steps, five waiting at most before
                # emacs-os-mcp's c5ee907), and a connect under a timeout is told so at once
                # instead of waiting its turn: 1,337 of 1,500 pings sent 32 at a time to a real
                # one were lost to this (2026-12-07). Asked again until the deadline; a refused
                # connect is never asked again.
                if time.monotonic() + pause >= deadline:
                    raise TimeoutError from None
                _pause(pause)
                pause = min(pause * 2, 0.1)
    except BaseException:
        sock.close()
        raise


def _recv(sock: socket.socket, deadline: float, most: int = 65536) -> bytes:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    sock.settimeout(left)
    return sock.recv(most)


def _head(head: bytes) -> tuple[int, int | None]:
    """An answer's status and its Content-Length (None when it gives none)."""
    lines = head.split(b"\r\n")
    status = re.fullmatch(rb"HTTP/1\.[01] ([0-9]{3})(?: .*)?", lines[0])
    if not status:
        raise Fault("The profile's server did not answer in HTTP.")
    length = None
    for line in lines[1:]:
        name, _, value = line.partition(b":")
        name, value = name.strip().lower(), value.strip()
        if name == b"transfer-encoding":
            raise Fault("The profile's server answered in chunks, which this wire does not have.")
        if name == b"content-length":
            if not re.fullmatch(rb"[0-9]{1,10}", value) or length not in (None, int(value)):
                raise Fault("The profile's server answered with a Content-Length that cannot be read.")
            length = int(value)
    return int(status.group(1)), length


def exchange(path: str, body: bytes) -> tuple[int, bytes]:
    """One message, one connection: (200, the answer's body) or (202, b""), else a Fault."""
    sent_by = time.monotonic() + SEND_SECS
    try:
        sock = _dial(path, sent_by)
    except OSError as e:
        raise _fault(e) from None
    try:
        sock.settimeout(max(0.001, sent_by - time.monotonic()))
        sock.sendall(b"POST /mcp HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n"
                     b"Accept: application/json, text/event-stream\r\nContent-Length: %d\r\n"
                     b"Connection: close\r\n\r\n" % len(body))
        sock.sendall(body)
        # no shutdown(SHUT_WR): to the server an end-of-file is a client that hung up
        deadline = time.monotonic() + ANSWER_SECS
        buf = b""
        while (end := buf.find(b"\r\n\r\n")) < 0:
            if len(buf) > MAX_HEAD:
                break
            chunk = _recv(sock, deadline)
            if not chunk:
                raise Fault(CLOSED)
            buf += chunk
        if end < 0 or end > MAX_HEAD:
            raise Fault("The profile's server answered with a head over 64 KB.")
        status, length = _head(buf[:end])
        if status == 202:
            return 202, b""
        if status != 200:
            raise Fault(f"The profile's server answered HTTP {status}.")  # its body is not read
        if length is None:
            raise Fault("The profile's server answered without a Content-Length.")
        if length > MAX_BODY:
            raise Fault("The profile's server answered with a body over 16 MB, which was not read.")
        parts, have = [buf[end + 4:]], len(buf) - end - 4
        while have < length:
            chunk = _recv(sock, deadline, min(65536, length - have))
            if not chunk:
                raise Fault("The profile's server closed the connection before its answer was whole.")
            parts.append(chunk)
            have += len(chunk)
        return 200, b"".join(parts)[:length]
    except OSError as e:
        raise _fault(e) from None
    finally:
        sock.close()


def _no_constant(name: str):
    raise ValueError(name)  # NaN and Infinity are Python's JSON, not JSON: OpenCode's parser throws on them


def _json(data: bytes):
    return json.loads(data.decode("utf-8"), parse_constant=_no_constant)


def _owed(msg: dict):
    """The id MSG is owed an answer under, or None: only a request (a method and an id) is owed
    one, and an id is a string or a number that can be written back (1e999 parses, to infinity)."""
    rid = msg.get("id")
    real = type(rid) in (str, int) or (type(rid) is float and rid - rid == 0)
    return rid if real and isinstance(msg.get("method"), str) else None


def _answer(data: bytes, rid) -> dict:
    """The server's body as the answer to request RID, rebuilt from its parts, or a Fault."""
    try:
        got = _json(data)
    except Exception:  # not UTF-8, not JSON, nested past the parser, a number past int's digits
        raise Fault("The profile's server answered with a body that is not JSON.") from None
    if type(got) is dict and got.get("jsonrpc") == "2.0" and "method" not in got \
            and type(got.get("id")) is type(rid) and got["id"] == rid:
        if "error" not in got and type(got.get("result")) is dict:
            return {"jsonrpc": "2.0", "id": rid, "result": got["result"]}
        err = got.get("error")
        if "result" not in got and type(err) is dict and type(err.get("code")) is int \
                and type(err.get("message")) is str:
            return {"jsonrpc": "2.0", "id": rid, "error": err}
    raise Fault("The profile's server answered with something that is not the answer to this request.")


def _error(rid, text: str) -> dict:
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": FAILED, "message": text}}


def _tool_error(rid, text: str) -> dict:
    return {"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": text}], "isError": True}}


class Out:
    """stdout: whole lines, one writer at a time."""

    def __init__(self, fd: int):
        self.fd, self.lock, self.gone = fd, threading.Lock(), False

    def line(self, obj: dict) -> None:
        # ASCII: a lone surrogate the parser let in cannot be UTF-8, and no newline survives dumps
        data = json.dumps(obj, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("ascii") + b"\n"
        with self.lock:
            view = memoryview(data)
            while view and not self.gone:
                try:
                    view = view[os.write(self.fd, view):]
                except BlockingIOError:  # a stdout handed over non-blocking: wait for room
                    select.select([], [self.fd], [])
                except OSError:  # OpenCode is gone: stdin's end follows
                    self.gone = True


class Shim:
    def __init__(self, path: str, out: Out):
        self.path, self.out = path, out
        self.flight = 0
        self.free = threading.Condition()
        self.ids = threading.Lock()
        self.live: set = set()       # the ids of the requests in flight
        self.cancelled: set = set()  # those OpenCode cancelled meanwhile: owed nothing now

    def message(self, body: bytes, rid, method) -> None:
        """One message's whole life, on a thread of its own: at most one line, always its own.
        Only the body, the id and the method are kept: never the parsed message (16 MB a line)."""
        held = False
        try:
            try:
                status, data = exchange(self.path, body)
                if rid is None:
                    reply = None
                elif status == 202:
                    raise Fault("The profile's server took this request for a notification (HTTP 202) and gave no answer.")
                else:
                    if len(data) > BIG:
                        _big.acquire()
                        held = True
                    reply = _answer(data, rid)
                    del data
            except Down as e:
                reply = _tool_error(rid, str(e)) if method == "tools/call" else _error(rid, str(e))
            except Fault as e:
                reply = _error(rid, str(e))
            except Exception:  # never the exception's own words: they may carry the server's
                reply = _error(rid, "The shim failed on this message.")
            if rid is not None and reply is not None:
                with self.ids:
                    owed = rid not in self.cancelled
                if owed:
                    try:
                        self.out.line(reply)
                    except Exception:  # an answer nested past what can be written again
                        self.out.line(_error(rid, "The profile's server answered with a body that is not JSON."))
        finally:
            if held:
                _big.release()
            if rid is not None:
                with self.ids:
                    self.live.discard(rid)
                    self.cancelled.discard(rid)
            with self.free:
                self.flight -= 1
                self.free.notify_all()

    def serve(self, rfile) -> None:
        """Read stdin to its end, a thread a message, then wait DRAIN_SECS for what is in flight."""
        while True:
            raw = rfile.readline(MAX_BODY + 2)
            if not raw:
                break
            if not raw.endswith(b"\n") and len(raw) > MAX_BODY:
                while (more := rfile.readline(65536)) and not more.endswith(b"\n"):
                    pass  # the rest of a line over the limit: read past, never kept
                continue
            body = raw.strip()
            del raw
            if not body or len(body) > MAX_BODY:
                continue
            try:
                msg = _json(body)
            except Exception:
                continue
            if type(msg) is not dict:  # the wire has no batches
                continue
            rid, method = _owed(msg), msg.get("method") if type(msg.get("method")) is str else None
            if method == "notifications/cancelled" and isinstance(msg.get("params"), dict):
                gone = msg["params"].get("requestId")
                # an id is a string or a number (a list is no key, and True would be taken for 1)
                if type(gone) in (str, int, float):
                    with self.ids:  # an id not in flight is not kept: nothing would ever drop it
                        if gone in self.live:
                            self.cancelled.add(gone)
            del msg
            room = PARALLEL if rid is not None else PARALLEL + RESERVED
            with self.free:
                self.free.wait_for(lambda: self.flight < room)
                self.flight += 1
            if rid is not None:
                with self.ids:
                    self.live.add(rid)
            try:
                threading.Thread(target=self.message, args=(body, rid, method), daemon=True).start()
            except RuntimeError:  # no thread to be had: this one in line
                self.message(body, rid, method)
        with self.free:
            self.free.wait_for(lambda: not self.flight, timeout=DRAIN_SECS)


def main(argv: list[str]) -> int:
    why = USAGE if len(argv) != 2 else refusal(argv[1])
    if why:
        os.write(2, f"mcp_shim: {why}\n".encode())
        return 2
    out = Out(1)
    Shim(argv[1], out).serve(sys.stdin.buffer)
    out.lock.acquire(timeout=1)  # held to the end: a call still in flight writes no half line as we go
    return 0


if __name__ == "__main__":
    # not sys.exit: a thread still waiting on a server that never answers is not waited for
    os._exit(main(sys.argv))
