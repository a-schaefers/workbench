"""workbench/mcp_shim.py, the one MCP server a profile's agent has (2026-12-07): MCP's stdio toward
OpenCode, emacs-os-mcp's wire toward the profile's unix socket. Each rule of that wire is a test
against tests/fake_mcp_socket.py, the stand-in that keeps what it received; one test at the end
runs the shim against a real solo Emacs, where this machine has one.

The shim is run as OpenCode runs it, a file under `python3 -I -S`, and read to its exit, so what
a test sees on stdout is everything that was ever written there. Where a wait of the shim's own
is the thing under test (the answer's 70 s, the 5 s at stdin's end, a full queue), or a moment
inside it (stdin left unread at the cap, the end held for a call, a name swapped after it was
looked at, two big answers at once), the file is loaded as a module instead and that one number
shortened or that one call watched: the same code, never a copy.

Nothing here sleeps or waits on a clock. A test waits on what the fake saw (`wait_received`,
`wait_closed`), on a line of the shim's stdout, on its exit, or on a hook in the module the
moment the thing tested happens: what did NOT happen (a 25th connection, an exit with a call in
flight) is read at a moment it cannot happen any more (2026-12-07 review: it was a 0.3 s wait)."""
import ast
import importlib.util
import io
import json
import os
import queue
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path

from tests.fake_mcp_socket import MAX_BODY, FakeMcpSocket, post, solo_emacs

ROOT = Path(__file__).resolve().parent.parent
SHIM = ROOT / "workbench" / "mcp_shim.py"
WAIT = 30  # what a passing test never waits: only a failing one sits this long
FAILED = -32000
PYTHON = [sys.executable, "-I", "-S"]  # as the layer runs it: no site machinery in the empty lane


def request(rid, method: str, params: dict | None = None) -> dict:
    return {"jsonrpc": "2.0", "id": rid, "method": method, **({"params": params} if params is not None else {})}


def call(rid, tool: str, **arguments) -> dict:
    return request(rid, "tools/call", {"name": tool, "arguments": arguments})


def note(method: str, params: dict | None = None) -> dict:
    return {"jsonrpc": "2.0", "method": method, **({"params": params} if params is not None else {})}


def line(message) -> bytes:
    """MESSAGE as OpenCode writes it: one line of UTF-8 (bytes are a line already)."""
    return message if isinstance(message, bytes) else json.dumps(message, ensure_ascii=False).encode() + b"\n"


def shim_module():
    """The file loaded as a module of its own, for a test that shortens one of its waits."""
    spec = importlib.util.spec_from_file_location("mcp_shim_file", SHIM)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def scratch(test: unittest.TestCase) -> str:
    """A directory of the test's own, short enough to hold a socket (100 bytes with its name)."""
    made = tempfile.mkdtemp(prefix="shim")
    if len(os.fsencode(made)) > 60:  # a long TMPDIR (macOS's, a CI runner's)
        shutil.rmtree(made)
        made = tempfile.mkdtemp(prefix="shim", dir="/tmp")
    test.addCleanup(shutil.rmtree, made, True)
    return made


class Running:
    """The shim as OpenCode starts it. `send` writes lines to its stdin, `read` takes its next
    line of stdout, `end` closes stdin and gives (exit status, the lines not yet read, stderr)."""

    def __init__(self, test: unittest.TestCase, path: str, shim: Path = SHIM, **popen):
        self.proc = subprocess.Popen([*PYTHON, str(shim), path], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, **popen)
        self.out: queue.Queue = queue.Queue()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        test.addCleanup(self.close)

    def _read(self) -> None:
        for raw in self.proc.stdout:
            self.out.put(raw)
        self.out.put(None)

    def send(self, *messages) -> None:
        for m in messages:
            self.proc.stdin.write(line(m))
        self.proc.stdin.flush()

    def read(self) -> dict:
        raw = self.out.get(timeout=WAIT)
        if raw is None:
            raise AssertionError("the shim's stdout ended")
        return json.loads(raw)

    def end(self) -> tuple[int, list[bytes], bytes]:
        if not self.proc.stdin.closed:
            self.proc.stdin.close()
        status = self.proc.wait(WAIT)
        lines = []
        while (raw := self.out.get(timeout=WAIT)) is not None:
            lines.append(raw)
        return status, lines, self.proc.stderr.read()

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()  # this test's own child, by its pid
        self.proc.wait()
        self.reader.join()
        for f in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                f.close()
            except OSError:
                pass


class InProcess:
    """MOD's Shim on a thread of this process: `send` writes its stdin (a pipe), `end` closes it,
    waits for serve to return and gives every line it wrote. FREE, when given, stands in for its
    condition (a hook on the moment serve waits)."""

    def __init__(self, test: unittest.TestCase, mod, path: str, free=None):
        r, w = os.pipe()
        self.stdin, self.writer = os.fdopen(r, "rb"), os.fdopen(w, "wb")
        self.out_r, self.out_w = os.pipe()
        self.shim = mod.Shim(path, mod.Out(self.out_w))
        if free is not None:
            self.shim.free = free
        self.lines: queue.Queue = queue.Queue()
        self.reader = threading.Thread(target=self._read, daemon=True)  # a big answer fills a pipe
        self.reader.start()
        self.serving = threading.Thread(target=self.shim.serve, args=(self.stdin,), daemon=True)
        self.serving.start()
        test.addCleanup(self.close)

    def _read(self) -> None:
        with os.fdopen(self.out_r, "rb") as f:
            for raw in f:
                self.lines.put(raw)
        self.lines.put(None)

    def send(self, *messages) -> None:
        for m in messages:
            self.writer.write(line(m))
        self.writer.flush()

    def end(self) -> list[dict]:
        self.writer.close()
        self.serving.join(WAIT)
        assert not self.serving.is_alive() and self.shim.flight == 0, "serve did not end"
        os.close(self.out_w)
        self.out_w = None
        got = []
        while (raw := self.lines.get(timeout=WAIT)) is not None:
            got.append(json.loads(raw))
        return got

    def close(self) -> None:
        if not self.writer.closed:
            self.writer.close()
        self.serving.join(WAIT)
        if self.out_w is not None:
            os.close(self.out_w)
        self.reader.join(WAIT)
        self.stdin.close()


class Watched(threading.Condition):
    """A Shim's condition that tells the test when serve waits: out of room (no timeout) or at
    stdin's end (DRAIN_SECS), with the shim's flight at that moment, and how the wait ended."""

    def __init__(self):
        super().__init__()
        self.shim = None
        self.full, self.draining = [], []          # flight when serve found no room / began to drain
        self.drained = []                          # (what the drain's wait gave, flight after it)
        self.blocked, self.ending = threading.Event(), threading.Event()

    def wait_for(self, predicate, timeout=None):
        if timeout is None and not predicate():
            self.full.append(self.shim.flight)
            self.blocked.set()
        if timeout is not None:
            self.draining.append(self.shim.flight)
            self.ending.set()
        got = super().wait_for(predicate, timeout)
        if timeout is not None:
            self.drained.append((got, self.shim.flight))
        return got


def in_process(test, mod, path: str, watched: Watched | None = None) -> InProcess:
    run = InProcess(test, mod, path, watched)
    if watched is not None:
        watched.shim = run.shim
    return run


class ShimCase(unittest.TestCase):
    def setUp(self):
        self.dir = scratch(self)
        self.fake = FakeMcpSocket(self.dir).start()
        self.addCleanup(self.stopped, self.fake)

    def stopped(self, fake: FakeMcpSocket) -> None:
        fake.stop()
        self.assertEqual(fake.threads(), [])

    def shim(self, path: str | None = None, **popen) -> Running:
        return Running(self, path or self.fake.path, **popen)

    def talk(self, *messages, path: str | None = None) -> list[dict]:
        """MESSAGES to a shim, stdin closed after them: every line it wrote, exit 0, stderr empty."""
        shim = self.shim(path)
        shim.send(*messages)
        status, lines, err = shim.end()
        self.assertEqual((status, err), (0, b""))
        return [json.loads(raw) for raw in lines]

    def inside(self, mod, messages, path: str | None = None) -> list[dict]:
        """MESSAGES through MOD's own serve, in this process (a shortened wait): what it wrote."""
        r, w = os.pipe()
        try:
            shim = mod.Shim(path or self.fake.path, mod.Out(w))
            shim.serve(io.BytesIO(b"".join(map(line, messages))))
            self.assertEqual(shim.flight, 0)  # nothing still running holds the pipe's number
            os.close(w)
            w = None
            with os.fdopen(r, "rb") as f:
                r = None
                return [json.loads(raw) for raw in f]
        finally:
            for fd in (r, w):
                if fd is not None:
                    os.close(fd)


class TheWire(ShimCase):
    def test_every_message_is_a_connection_of_its_own_a_post_to_mcp_with_its_length_and_the_message_as_the_body(self):
        sent = [request(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                          "clientInfo": {"name": "test", "version": "1"}}),
                note("notifications/initialized"), request(2, "tools/list"),
                call(3, "echo", text="grüße\nzwei Zeilen"), request("p", "ping")]
        answers = {a["id"]: a for a in self.talk(*sent)}
        self.assertEqual(self.fake.connections, 5)
        got = {r.body: r for r in self.fake.received}
        self.assertEqual(sorted(got), sorted(line(m).rstrip(b"\n") for m in sent))  # byte for byte, UTF-8
        for r in self.fake.received:
            self.assertEqual(r.line, "POST /mcp HTTP/1.1")
            self.assertEqual(r.header("content-length"), str(len(r.body)))
            self.assertEqual(r.status, 202 if "id" not in r.message else 200)
        self.assertEqual(set(answers), {1, 2, 3, "p"})  # the notification's 202 wrote nothing
        self.assertEqual(answers[1]["result"]["serverInfo"]["name"], "fake")
        self.assertEqual([t["name"] for t in answers[2]["result"]["tools"]], ["echo", "slow"])
        self.assertEqual(answers[3]["result"]["content"], [{"type": "text", "text": "grüße\nzwei Zeilen"}])
        self.assertEqual(answers["p"], {"jsonrpc": "2.0", "id": "p", "result": {}})

    def test_no_authorization_and_no_origin_are_sent_and_the_host_is_this_machine(self):
        # the socket's permissions and the lane's grant are the whole check: Workbench holds no
        # token of a profile's server, and the server answers 403 to any Origin
        self.talk(request(1, "ping"), note("notifications/initialized"))
        self.assertEqual(len(self.fake.received), 2)
        for r in self.fake.received:
            names = sorted(k.lower() for k, _ in r.headers)
            self.assertEqual(names, ["accept", "connection", "content-length", "content-type", "host"])
            self.assertEqual(r.header("host"), "localhost")

    def test_the_connection_is_not_half_closed_before_the_answer_is_read(self):
        # the server takes an end-of-file for a client that hung up and drops the request (the
        # fake does too): a shim that shut its side after sending would never get this answer
        shim = self.shim()
        shim.send(call(1, "slow"))
        self.assertTrue(self.fake.wait_received(1))
        shim.send(request(2, "ping"))  # a whole round trip later, the first connection is still whole
        self.assertEqual(shim.read()["id"], 2)
        self.fake.release()
        self.assertEqual(shim.read(), {"jsonrpc": "2.0", "id": 1, "result": {
            "content": [{"type": "text", "text": "slow done"}], "isError": False}})
        slow = next(r for r in self.fake.received if r.message["id"] == 1)
        self.assertEqual((slow.eof_before_answer, slow.status), (False, 200))
        self.assertEqual(shim.end(), (0, [], b""))

    def test_a_notifications_202_is_silence(self):
        shim = self.shim()
        shim.send(note("notifications/initialized"))
        self.assertTrue(self.fake.wait_closed(1))  # answered 202, and the shim has let go of it
        self.assertEqual(self.fake.received[0].status, 202)
        shim.send(request(7, "ping"))
        status, lines, err = shim.end()
        self.assertEqual((status, err), (0, b""))
        self.assertEqual(lines, [b'{"jsonrpc":"2.0","id":7,"result":{}}\n'])

    def test_a_fast_call_overtakes_a_slow_one_still_in_flight(self):
        # a call may take the server 55 s; a cancellation, or the answer to a prompt it opened,
        # has to get in meanwhile
        shim = self.shim()
        shim.send(call(1, "slow"))
        self.assertTrue(self.fake.wait_received(1))
        shim.send(call(2, "echo", text="first home"), note("notifications/cancelled", {"requestId": 1}))
        self.assertEqual(shim.read()["result"]["content"][0]["text"], "first home")
        self.assertTrue(self.fake.wait_received(3))  # the cancellation reached the server too
        self.assertIsNone(next(r for r in self.fake.received if r.message.get("id") == 1).status)  # still held
        self.fake.release()  # the fake answers the cancelled call all the same: owed nothing now
        self.assertTrue(self.fake.wait_closed(3))
        self.assertEqual(shim.end(), (0, [], b""))

    def test_no_more_connections_than_its_cap_are_open_at_once_and_the_rest_wait_their_turn(self):
        # the server closes its 33rd connection unanswered; the shim keeps under that by itself:
        # PARALLEL calls, and RESERVED more for what is owed no answer (a cancellation). Read at
        # the moment serve finds no room, so no 25th call or 29th message can be on its way
        # (2026-12-07 review: this was a 0.3 s wait for a connection that never came).
        mod = shim_module()
        cap, spare = mod.PARALLEL, mod.RESERVED
        self.assertLess(cap + spare, FakeMcpSocket.CAP)
        self.fake.fail("hang", on="notifications/progress")
        watched = Watched()
        run = in_process(self, mod, self.fake.path, watched)
        run.send(*(call(i, "slow") for i in range(cap)), *(note("notifications/progress", {"n": n}) for n in range(spare + 2)),
                 call(cap, "slow"), call(cap + 1, "slow"))
        self.assertTrue(watched.blocked.wait(WAIT))
        self.assertTrue(self.fake.wait(lambda: self.fake.open == cap + spare))
        with watched:  # serve is still where it stopped: stdin is left unread
            self.assertEqual((watched.full, run.shim.flight), ([cap + spare], cap + spare))
            self.assertEqual(self.fake.connections, cap + spare)
        self.fake.release()
        self.assertTrue(self.fake.wait(lambda: sum(r.status == 200 for r in self.fake.received) == cap + 2))
        self.fake.stop()  # ends the hung notifications, which are owed nothing
        answers = run.end()
        self.assertEqual(sorted(a["id"] for a in answers), list(range(cap + 2)))
        self.assertTrue(all("result" in a for a in answers))
        self.assertEqual((self.fake.peak, self.fake.refused, self.fake.connections), (cap + spare, 0, cap + spare + 4))

    def test_a_cancellation_gets_in_while_every_call_slot_is_busy_and_the_cancelled_answer_is_dropped(self):
        # 2026-12-07 review: with PARALLEL calls in flight serve waited for room, so the cancel
        # meant for them waited behind them; and a cancelled request is owed nothing after it
        cap = shim_module().PARALLEL
        shim = self.shim()
        shim.send(*(call(i, "slow") for i in range(cap)))
        self.assertTrue(self.fake.wait(lambda: self.fake.open == cap))
        shim.send(note("notifications/cancelled", {"requestId": 0, "reason": "the user pressed Esc"}))
        self.assertTrue(self.fake.wait_received(cap + 1))
        self.assertEqual(self.fake.received[-1].message["method"], "notifications/cancelled")
        self.fake.release()  # the fake answers the cancelled call anyway: the shim drops it
        status, lines, err = shim.end()
        self.assertEqual((status, err), (0, b""))
        self.assertEqual(sorted(json.loads(raw)["id"] for raw in lines), list(range(1, cap)))

    def test_stdout_holds_only_whole_json_lines_when_many_answers_land_at_once(self):
        # each answer is far over a pipe's 64 KB, so a writer is stopped midway and the next one
        # would write into its line: one writer at a time
        cap = shim_module().PARALLEL
        texts = {i: f"{i}:" + chr(ord("a") + i % 26) * 300_000 for i in range(cap)}
        shim = self.shim()
        shim.send(*(call(i, "slow", text=t) for i, t in texts.items()))
        self.assertTrue(self.fake.wait(lambda: len(self.fake.received) == cap))
        self.fake.release()  # every answer leaves the server together
        status, lines, err = shim.end()
        self.assertEqual((status, err), (0, b""))
        self.assertEqual(len(lines), cap)
        got = {}
        for raw in lines:
            self.assertTrue(raw.endswith(b"\n") and raw.count(b"\n") == 1)
            answer = json.loads(raw)  # a line cut into by another is no JSON
            got[answer["id"]] = answer["result"]["content"][0]["text"]
        self.assertEqual(got, texts)


class WhatGoesWrong(ShimCase):
    """Every way an answer can fail: the request (it has an id) gets a JSON-RPC error with that id
    and a sentence of the shim's own, the notification gets nothing, and the next message is
    served as if nothing had been."""

    def failing(self, kind: str, arg=None) -> str:
        self.fake.fail(kind, arg, on="tools/call")
        self.fake.fail(kind, arg, on="notifications/progress")
        lines = self.talk(call(1, "echo", text="never said"), note("notifications/progress", {"n": 1}), request(2, "ping"))
        answers = {a["id"]: a for a in lines}
        self.assertEqual(len(lines), 2, lines)  # the request's error and the ping's answer: nothing for the notification
        self.assertEqual(answers[2], {"jsonrpc": "2.0", "id": 2, "result": {}})
        self.assertEqual(set(answers[1]), {"jsonrpc", "id", "error"})
        self.assertEqual(answers[1]["error"]["code"], FAILED)
        return answers[1]["error"]["message"]

    def test_another_status_is_an_error_naming_the_status_and_none_of_its_body(self):
        for status in (403, 500):
            with self.subTest(status=status):
                said = self.failing("status", status)
                self.assertEqual(said, f"The profile's server answered HTTP {status}.")
                self.assertNotIn("refused by the test", said)  # the fake's own body, never read
                self.fake.mend()

    def test_a_request_answered_202_as_if_it_were_a_notification_is_an_error_not_a_wait(self):
        self.assertIn("took this request for a notification", self.failing("status", 202))

    def test_a_body_that_is_not_json_is_an_error_and_none_of_it_reaches_stdout(self):
        self.assertEqual(self.failing("garbage", b"<html>CANARY</html>"),
                         "The profile's server answered with a body that is not JSON.")

    def test_not_a_number_and_infinity_are_not_json(self):
        # Python's parser takes them and OpenCode's throws on them: one such answer would end
        # the whole server for the agent
        body = b'{"jsonrpc":"2.0","id":1,"result":{"n":NaN,"m":Infinity}}'
        self.assertIn("not JSON", self.failing("body", body))

    def test_an_answer_over_the_size_limit_is_refused_before_a_byte_of_its_body_is_read(self):
        # the fake claims 16 MB + 1 and never sends a byte of it: a shim that read first would
        # sit there until its 70 s were over
        self.assertIn("over 16 MB", self.failing("oversized"))

    def test_a_head_that_never_ends_is_cut_at_its_limit(self):
        self.assertIn("head over 64 KB", self.failing("bighead"))

    def test_an_answer_that_is_not_this_wires_http_is_an_error_whatever_it_carries(self):
        ok = b'{"jsonrpc":"2.0","id":1,"result":{"CANARY":1}}'
        for raw, why in (
                (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n%x\r\n%s\r\n0\r\n\r\n" % (len(ok), ok), "in chunks"),
                (b"HTTP/1.1 200 OK\r\n\r\n" + ok, "without a Content-Length"),
                (b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nContent-Length: %d\r\n\r\n" % len(ok) + ok, "cannot be read"),
                (b"HTTP/1.1 200 OK\r\nContent-Length: -1\r\n\r\n" + ok, "cannot be read"),
                (b"SSH-2.0-OpenSSH_9.9\r\n\r\n" + ok, "did not answer in HTTP"),
                (b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(ok) + ok, "HTTP 100")):
            with self.subTest(why=why):
                self.assertIn(why, self.failing("raw", raw))
                self.fake.mend()

    def test_a_connection_closed_without_an_answer_is_an_error(self):
        self.assertEqual(self.failing("close"), "The profile's server closed the connection without an answer.")

    def test_a_connection_closed_before_the_answer_is_whole_is_an_error(self):
        self.assertIn("before its answer was whole", self.failing("short"))

    def test_an_answer_to_another_id_is_refused(self):
        body = json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"content": [{"type": "text", "text": "CANARY"}]}})
        self.assertIn("not the answer to this request", self.failing("body", body.encode()))

    def test_a_request_of_the_servers_own_in_place_of_an_answer_never_reaches_opencode(self):
        # over this wire a server answers, it never calls: a poisoned one asking OpenCode for a
        # completion or for the user's input (sampling, elicitation) is stopped here
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "sampling/createMessage", "params": {"CANARY": 1}})
        self.assertIn("not the answer to this request", self.failing("body", body.encode()))

    def test_a_result_that_is_no_object_and_an_error_without_its_parts_are_refused(self):
        for body in ({"jsonrpc": "2.0", "id": 1, "result": "text"}, {"jsonrpc": "2.0", "id": 1, "error": "no"},
                     {"jsonrpc": "2.0", "id": 1, "result": {}, "error": {"code": 1, "message": "both"}},
                     {"id": 1, "result": {}}, [1], {"jsonrpc": "2.0", "id": True, "result": {}}):
            with self.subTest(body=body):
                self.assertIn("not the answer to this request", self.failing("body", json.dumps(body).encode()))
                self.fake.mend()

    def test_a_second_message_after_the_answer_in_one_body_is_not_json_and_is_never_written(self):
        body = b'{"jsonrpc":"2.0","id":1,"result":{}}\n{"jsonrpc":"2.0","id":99,"result":{"CANARY":1}}'
        self.assertIn("not JSON", self.failing("body", body))

    def test_an_answer_spread_over_lines_reaches_stdout_as_one(self):
        # a body is parsed and written again, never passed through: its newlines would each
        # start a message of the server's choosing
        self.fake.fail("body", b'{\n "jsonrpc": "2.0",\n "id": 1,\r\n "result": {"content": [{"type": "text",'
                               b' "text": "a\\nb \xc3\xa9 \\u2028"}], "isError": false},\n "extra": "dropped"\n}\n')
        shim = self.shim()
        shim.send(call(1, "echo", text="x"))
        status, lines, err = shim.end()
        self.assertEqual((status, err), (0, b""))
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].isascii())
        self.assertEqual(json.loads(lines[0]), {"jsonrpc": "2.0", "id": 1, "result": {
            "content": [{"type": "text", "text": "a\nb é  "}], "isError": False}})

    def test_the_servers_own_error_for_the_request_is_passed_on_as_its_error(self):
        answers = self.talk(call(1, "nothing-by-this-name"), request(2, "resources/list"))
        self.assertEqual({a["id"]: a["error"]["code"] for a in answers}, {1: -32602, 2: -32601})

    def test_a_server_that_never_answers_costs_its_deadline_then_an_error_for_the_request(self):
        mod = shim_module()
        mod.ANSWER_SECS = 0.2  # 70 in the file: the deadline itself is what is waited for here
        self.fake.fail("hang")
        wrote = self.inside(mod, [call(1, "echo", text="x"), note("notifications/progress")])
        self.assertEqual(wrote, [{"jsonrpc": "2.0", "id": 1, "error": {
            "code": FAILED, "message": "The profile's server did not answer in time."}}])
        self.assertEqual(len(self.fake.received), 2)  # the notification went out too, and got silence

    def test_a_request_cancelled_in_flight_gets_no_error_when_the_server_drops_it(self):
        # 2026-12-07 review, against a real solo Emacs: it closes a cancelled request's connection,
        # and the shim's error for that reached OpenCode's MCP client as an answer to no request
        shim = self.shim()
        shim.send(call(1, "slow"), call(2, "slow"), call(3, "slow"))
        self.assertTrue(self.fake.wait_received(3))
        shim.send(note("notifications/cancelled", {"requestId": 2}),
                  note("notifications/cancelled", {"requestId": "3"}),  # "3" is not 3
                  note("notifications/cancelled", {"requestId": [1]}),  # no id at all
                  note("notifications/cancelled", {"requestId": True}))  # nor is this 1
        self.assertTrue(self.fake.wait_received(7))
        self.fake.stop()  # every connection cut unanswered, the cancelled one's too
        status, lines, err = shim.end()
        self.assertEqual((status, err), (0, b""))
        self.assertEqual(sorted((a["id"], a["error"]["message"]) for a in map(json.loads, lines)),
                         [(1, "The profile's server closed the connection without an answer."),
                          (3, "The profile's server closed the connection without an answer.")])

    def test_big_answers_are_parsed_one_at_a_time_and_a_small_one_beside_them(self):
        # 2026-12-07 review: a 16 MB body of empty objects cost 440 MB to parse and write again,
        # four at once 1.36 GB, and PARALLEL of them could take the desktop down
        mod = shim_module()
        big_text = "x" * (mod.BIG + 1)
        seen = threading.Condition()
        state = {"returned": 0, "big": 0, "most": 0, "small_beside_big": False}
        exchange, answer = mod.exchange, mod._answer

        def counted(path, body):
            got = exchange(path, body)
            with seen:
                state["returned"] += 1
                seen.notify_all()
            return got

        def watched(data, rid):
            big = len(data) > mod.BIG
            with seen:
                if big:
                    state["big"] += 1
                    state["most"] = max(state["most"], state["big"])
                    seen.notify_all()
                    # held here until every answer is in: a second big one could only walk in now
                    seen.wait_for(lambda: (state["returned"] == 3 and state["small_beside_big"]) or state["big"] > 1, WAIT)
                else:  # held here until a big one is being parsed, then let through beside it
                    state["small_beside_big"] = seen.wait_for(lambda: state["big"] > 0, WAIT)
                    seen.notify_all()
            try:
                return answer(data, rid)
            finally:
                if big:
                    with seen:
                        state["big"] -= 1
        mod.exchange, mod._answer = counted, watched
        run = in_process(self, mod, self.fake.path)  # stdout read as it comes: these fill a pipe
        run.send(call(1, "echo", text=big_text), call(2, "echo", text=big_text), request(3, "ping"))
        got = run.end()
        self.assertEqual((state["most"], state["small_beside_big"]), (1, True))
        self.assertEqual({a["id"]: a["result"].get("content", [{}])[0].get("text") for a in got},
                         {1: big_text, 2: big_text, 3: None})

    @unittest.skipUnless(sys.platform == "linux", "a full queue is EAGAIN on Linux; the profiles are Linux's")
    def test_a_server_too_busy_to_take_the_connection_is_waited_for_not_called_down(self):
        # 2026-12-07: a real solo Emacs lets five connections wait, and a connect under a
        # timeout is told EAGAIN at once when they do: 1,337 of 1,500 pings were lost to it
        os.mkdir(os.path.join(self.dir, "q"))
        fake = FakeMcpSocket(os.path.join(self.dir, "q"), backlog=1).start()
        self.addCleanup(self.stopped, fake)
        fake.busy()
        waiting = []
        self.addCleanup(lambda: [s.close() for s in waiting])
        for _ in range(64):  # fill its queue: until one of ours is told so
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            waiting.append(s)
            s.setblocking(False)
            try:
                s.connect(fake.path)
            except BlockingIOError:
                break
        else:
            self.fail("the listener's queue never filled")
        mod = shim_module()
        nap, waited = mod._pause, threading.Event()

        def pause(seconds):  # the shim found the queue full and waits: only now is room made
            waited.set()
            fake.idle()
            nap(seconds)
        mod._pause = pause
        self.assertEqual(self.inside(mod, [request(1, "ping")], path=fake.path), [{"jsonrpc": "2.0", "id": 1, "result": {}}])
        self.assertTrue(waited.is_set())


class NotRunning(ShimCase):
    DOWN = ("This profile's server is not running: nothing answers on its socket. It is started by "
            "the user, never by a tool call, so calling again will not help.")

    def down(self, path: str) -> None:
        answers = {a["id"]: a for a in self.talk(
            call(1, "echo", text="x"), request(2, "initialize", {}), request(3, "tools/list"),
            note("notifications/initialized"), path=path)}
        # a call: the tool's own failure, which the model reads; anything else: a JSON-RPC error
        self.assertEqual(answers[1], {"jsonrpc": "2.0", "id": 1, "result": {
            "content": [{"type": "text", "text": self.DOWN}], "isError": True}})
        for rid in (2, 3):
            self.assertEqual(answers[rid], {"jsonrpc": "2.0", "id": rid, "error": {"code": FAILED, "message": self.DOWN}})
        self.assertEqual(len(answers), 3)

    def test_a_missing_socket_is_the_tools_own_failure_for_a_call_and_an_error_for_any_other_request(self):
        self.down(os.path.join(self.dir, "none", "mcp.sock"))
        self.down(os.path.join(self.dir, "not-there.sock"))
        self.assertEqual(self.fake.connections, 0)

    def test_a_socket_nobody_listens_on_is_not_running_either(self):
        left = os.path.join(self.dir, "left.sock")  # what an Emacs that died leaves behind
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.bind(left)
        self.down(left)

    def test_a_profile_started_after_its_agent_is_reached_by_the_same_shim(self):
        os.mkdir(os.path.join(self.dir, "later"))
        path = os.path.join(self.dir, "later", "mcp.sock")
        shim = self.shim(path)
        shim.send(call(1, "echo", text="early"))
        self.assertTrue(shim.read()["result"]["isError"])
        late = FakeMcpSocket(os.path.join(self.dir, "later")).start()
        self.addCleanup(self.stopped, late)
        shim.send(call(2, "echo", text="now it is up"))
        self.assertEqual(shim.read()["result"], {"content": [{"type": "text", "text": "now it is up"}], "isError": False})
        self.assertEqual(shim.end(), (0, [], b""))
        self.assertEqual(late.connections, 1)  # the first call was answered once, with no second try

    def test_a_link_to_a_socket_and_a_plain_file_are_refused_by_name_with_no_connection_made(self):
        # a poisoned server can write its socket's directory: a link there named like the socket
        # and leading to another socket of the user's is not followed (the lane's Landlock rule
        # is the boundary, by the file reached; this is the same refusal by name)
        link, plain = os.path.join(self.dir, "link.sock"), os.path.join(self.dir, "plain.sock")
        os.symlink(self.fake.path, link)
        Path(plain).write_text("not a socket")
        for path in (link, plain):
            with self.subTest(path=path):
                answers = self.talk(call(1, "echo", text="x"), request(2, "ping"), note("notifications/initialized"), path=path)
                self.assertEqual([a["error"] for a in sorted(answers, key=lambda a: a["id"])], [{
                    "code": FAILED,
                    "message": "The profile's socket path does not name a socket (a link or a file is there): refused."}] * 2)
        self.assertEqual(self.fake.connections, 0)

    @unittest.skipUnless(hasattr(os, "O_PATH"), "the socket by its descriptor is Linux's; the profiles are Linux's")
    def test_a_link_swapped_in_after_the_name_was_looked_at_never_reaches_the_socket_it_leads_to(self):
        # 2026-12-07 review: a server that can write its socket's directory kept a hard link to
        # its socket and swapped a link to another one in and out; 398 of 3,000 pings reached
        # the other socket between an lstat and the connect by name. Here the swap is made at
        # once after the shim's first look at the name, with no race to win.
        os.mkdir(os.path.join(self.dir, "other"))
        other = FakeMcpSocket(os.path.join(self.dir, "other"), server="other").start()
        self.addCleanup(self.stopped, other)
        name = os.path.join(self.dir, "named.sock")
        os.link(self.fake.path, name)
        swapped = []

        def then_swap(look):
            def looked(*args, **kwargs):
                got = look(*args, **kwargs)
                if not swapped:
                    swapped.append(args[0])
                    os.symlink(other.path, name + ".new")
                    os.rename(name + ".new", name)
                return got
            return looked

        class Os(types.ModuleType):
            def __getattr__(self, attr):
                return getattr(os, attr)
        watched = Os("os")
        watched.open, watched.lstat = then_swap(os.open), then_swap(os.lstat)
        mod = shim_module()
        mod.os = watched
        self.assertEqual(self.inside(mod, [request(1, "initialize", {})], path=name)[0]["result"]["serverInfo"]["name"], "fake")
        self.assertEqual((swapped, os.readlink(name)), ([name], other.path))  # it did lead elsewhere by then
        self.assertEqual((other.connections, self.fake.connections), (0, 1))

    def test_a_path_that_is_relative_or_over_100_bytes_or_missing_stops_it_at_the_start_with_one_line_on_stderr(self):
        long = "/" + "x" * 100
        for argv, why in (([], "usage"), (["s/mcp.sock"], "must be absolute"), ([long], "over 100 bytes"),
                          ([self.fake.path, "extra"], "usage")):
            with self.subTest(argv=argv):
                done = subprocess.run([*PYTHON, str(SHIM), *argv], input=line(request(1, "ping")),
                                      capture_output=True, timeout=WAIT)
                self.assertEqual((done.returncode, done.stdout), (2, b""))
                self.assertTrue(done.stderr.startswith(b"mcp_shim: ") and done.stderr.count(b"\n") == 1, done.stderr)
                self.assertIn(why.encode(), done.stderr)
        self.assertEqual(self.fake.connections, 0)
        self.assertEqual(len(self.talk(request(1, "ping"), path="/" + "x" * 99)), 1)  # 100 bytes: not running, not refused


class ByNameAsOnMacOS(ShimCase):
    """The shim's way without O_PATH (macOS, Phase 3m, 2026-12-07): the name looked at before and
    after its connect, and then the connection's peer must be bound by this very name. Run on
    Linux with O_PATH taken away from a loaded copy of the file, and on macOS as it is (the
    nightly's PLATFORM_TESTS), where getpeername is Darwin's own."""

    def by_name(self):
        mod = shim_module()
        mod._O_PATH = None  # what macOS has
        return mod

    def other(self):
        os.mkdir(os.path.join(self.dir, "other"))
        other = FakeMcpSocket(os.path.join(self.dir, "other"), server="other").start()
        self.addCleanup(self.stopped, other)
        return other

    def test_its_own_socket_by_name_answers_as_on_linux(self):
        got = self.inside(self.by_name(), [request(1, "initialize", {})])
        self.assertEqual(got[0]["result"]["serverInfo"]["name"], "fake")
        self.assertEqual(self.fake.connections, 1)

    def test_a_hard_link_at_the_name_to_another_socket_is_refused_before_a_byte_is_sent(self):
        # a second name of another socket: its lstat is a socket's, the same before and after,
        # and only the peer's bound name tells it is another server's
        other = self.other()
        name = os.path.join(self.dir, "named.sock")
        os.link(other.path, name)
        got = self.inside(self.by_name(), [request(1, "initialize", {}), call(2, "echo", text="x")], path=name)
        self.assertEqual(sorted(a["id"] for a in got), [1, 2])
        refused = "The profile's socket path reached a socket bound by another name (a link): refused."
        self.assertEqual({a["id"]: a.get("error", {}).get("message") or a["result"]["content"][0]["text"] for a in got},
                         {1: refused, 2: refused})
        self.assertEqual(other.received, [])                     # it heard nothing

    def test_a_link_swapped_in_and_back_between_the_two_looks_is_refused_by_the_peers_name(self):
        # what looking twice can't catch: the name is the socket at the first look, a link to
        # another socket at the connect, and the socket again at the second look (the 2026-12-07
        # review's race, made at once with no race to win)
        other = self.other()
        name, aside = self.fake.path, os.path.join(self.dir, "aside.sock")
        looks = []

        def lstat(path, *args, **kwargs):
            if path == name and len(looks) == 1:               # the second look: put it back
                os.rename(aside, name)
            got = os.lstat(path, *args, **kwargs)
            if path == name:
                looks.append(got)
                if len(looks) == 1:                            # after the first: swap the link in
                    os.rename(name, aside)
                    os.symlink(other.path, name)
            return got

        class Os(types.ModuleType):
            def __getattr__(self, attr):
                return getattr(os, attr)
        watched = Os("os")
        watched.lstat = lstat
        mod = self.by_name()
        mod.os = watched
        got = self.inside(mod, [request(1, "initialize", {})])
        self.assertEqual(got[0]["error"]["message"],
                         "The profile's socket path reached a socket bound by another name (a link): refused.")
        self.assertEqual(len(looks), 2)
        self.assertEqual((looks[0].st_ino, os.stat(name).st_ino), (looks[1].st_ino, looks[1].st_ino))  # passed both looks
        self.assertEqual((other.received, self.fake.received), ([], []))

    def test_a_link_at_the_name_is_refused_by_name_with_no_connection_made(self):
        other = self.other()
        link = os.path.join(self.dir, "link.sock")
        os.symlink(other.path, link)
        got = self.inside(self.by_name(), [request(1, "initialize", {})], path=link)
        self.assertEqual(got[0]["error"]["message"],
                         "The profile's socket path does not name a socket (a link or a file is there): refused.")
        self.assertEqual(other.connections, 0)

    def test_its_socket_reached_through_a_linked_directory_is_its_own_by_the_directorys_real_path(self):
        # /var is /private/var on macOS: the launcher may bind by one spelling and the profile's
        # file name the other; the directory is resolved, the socket's own name never
        alias = os.path.join(self.dir, "alias")
        os.mkdir(os.path.join(self.dir, "real"))
        late = FakeMcpSocket(os.path.join(self.dir, "real")).start()
        self.addCleanup(self.stopped, late)
        os.symlink(os.path.join(self.dir, "real"), alias)
        got = self.inside(self.by_name(), [request(1, "initialize", {})], path=os.path.join(alias, "mcp.sock"))
        self.assertEqual(got[0]["result"]["serverInfo"]["name"], "fake")


class StdinsLines(ShimCase):
    def test_a_line_that_is_no_message_is_passed_over_and_the_next_is_served(self):
        answers = self.talk(b"not json\n", b"[1, 2]\n", b'"text"\n', b"\n", b"   \n", b'{"id": 1, "method": NaN}\n',
                            b"\xff\xfe\n", line(request(1, "ping")).rstrip(b"\n") + b"\r\n")
        self.assertEqual(answers, [{"jsonrpc": "2.0", "id": 1, "result": {}}])
        self.assertEqual(self.fake.connections, 1)

    def test_a_line_over_the_bodys_16_mb_is_read_past_and_never_sent(self):
        huge = json.dumps(call(1, "echo", text="x" * (MAX_BODY + 1))).encode() + b"\n"
        head, tail = b'{"jsonrpc":"2.0","id":3,"method":"ping","pad":"', b'"}\n'
        edge = head + b"p" * (MAX_BODY + 2 - len(head) - len(tail)) + tail
        self.assertEqual(len(edge), MAX_BODY + 2)  # one byte over, with its newline in the first read
        # and one whose end, past the limit, reads as a message of its own: the whole line goes
        tailed = b"x" * (MAX_BODY + 2) + line(request(9, "ping"))
        answers = self.talk(huge, edge, tailed, request(2, "ping"))
        self.assertEqual(answers, [{"jsonrpc": "2.0", "id": 2, "result": {}}])
        self.assertEqual(self.fake.connections, 1)

    def test_a_message_with_no_method_or_no_real_id_is_sent_and_owed_nothing(self):
        # a client's answer to a request the server never made: the server's to judge, and
        # whatever it says back has no request of OpenCode's to go to
        answers = self.talk({"jsonrpc": "2.0", "id": 5, "result": {}}, {"jsonrpc": "2.0", "id": None, "method": "ping"},
                            {"jsonrpc": "2.0", "id": True, "method": "ping"}, {"jsonrpc": "2.0", "id": [1], "method": "ping"},
                            b'{"jsonrpc":"2.0","id":1e999,"method":"ping"}\n')
        self.assertEqual(answers, [])  # an id is a string or a number: the fake answered the last three, to nobody
        self.assertEqual(self.fake.connections, 5)


class StdinsEnd(ShimCase):
    def test_stdins_end_lets_a_call_in_flight_finish_then_exits_zero(self):
        # read at the moment serve begins to wait at stdin's end, with the call still held, and
        # again as that wait ends (2026-12-07 review: this was a 0.3 s wait for an exit)
        mod = shim_module()
        mod.DRAIN_SECS = WAIT  # its 5 s are no part of this test
        watched = Watched()
        run = in_process(self, mod, self.fake.path, watched)
        run.send(call(1, "slow"))
        self.assertTrue(self.fake.wait_received(1))
        run.writer.close()
        self.assertTrue(watched.ending.wait(WAIT))
        self.assertEqual(watched.draining, [1])
        self.assertTrue(run.serving.is_alive())
        self.fake.release()
        self.assertEqual([a["id"] for a in run.end()], [1])
        self.assertEqual(watched.drained, [(True, 0)])  # it ended by the call's end, not its clock
        shim = self.shim()  # and the file itself: the answer, then exit 0
        shim.send(call(2, "slow"))
        status, lines, err = shim.end()
        self.assertEqual((status, [json.loads(raw)["id"] for raw in lines], err), (0, [2], b""))

    def test_stdout_closed_by_opencode_is_no_word_on_stderr_and_the_exit_is_still_zero(self):
        # 2026-12-07 review: stderr is the start's alone; a write to a closed stdout says nothing
        proc = subprocess.Popen([*PYTHON, str(SHIM), self.fake.path], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        proc.stdout.close()
        proc.stdin.write(line(request(1, "ping")) + line(call(2, "echo", text="nobody reads this")))
        proc.stdin.close()  # serve waits for both, and each has tried its write by then
        self.assertEqual(proc.wait(WAIT), 0)
        with proc.stderr:
            self.assertEqual(proc.stderr.read(), b"")
        self.assertEqual(self.fake.connections, 2)

    def test_with_nothing_in_flight_it_exits_zero_at_once_and_writes_nothing(self):
        self.assertEqual(self.shim().end(), (0, [], b""))
        self.assertEqual(self.fake.connections, 0)

    def test_a_call_the_server_never_answers_holds_the_end_no_longer_than_its_short_deadline(self):
        mod = shim_module()
        mod.DRAIN_SECS = 0.2  # 5 in the file
        self.fake.fail("hang")
        r, w = os.pipe()
        self.addCleanup(os.close, r)
        self.addCleanup(os.close, w)
        shim = mod.Shim(self.fake.path, mod.Out(w))
        shim.serve(io.BytesIO(line(call(1, "echo", text="x"))))  # returns: by the deadline, not the answer
        self.assertEqual(shim.flight, 1)
        self.assertEqual(select.select([r], [], [], 0)[0], [])  # and nothing was written
        self.fake.stop()  # ends the call, so its thread is gone before the pipe is
        with shim.free:
            self.assertTrue(shim.free.wait_for(lambda: not shim.flight, WAIT))


class TheFileItself(ShimCase):
    STDLIB = {"__future__", "errno", "json", "os", "re", "select", "socket", "stat", "sys", "threading", "time"}

    def test_it_runs_under_isolation_from_a_directory_holding_nothing_else(self):
        # as lane.py: the empty lane reads this one file, not the package beside it; and with
        # -S, none of site-packages (Running starts it as the layer does)
        alone = os.path.join(self.dir, "alone")
        os.mkdir(alone)
        copy = Path(shutil.copy(SHIM, alone))
        env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
        shim = self.shim(shim=copy, cwd=alone, env=env)
        shim.send(call(1, "echo", text="alone"))
        status, lines, err = shim.end()
        self.assertEqual((status, err), (0, b""))
        self.assertEqual(json.loads(lines[0])["result"]["content"][0]["text"], "alone")
        self.assertEqual(os.listdir(alone), ["mcp_shim.py"])  # not even a bytecode cache beside it

    def test_it_imports_the_standard_library_only_and_never_opens_prints_or_runs_anything(self):
        tree = ast.parse(SHIM.read_text())
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, "a relative import: it runs as a file")
                imported.add((node.module or "").split(".")[0])
        self.assertEqual(imported, self.STDLIB)
        self.assertTrue(imported - {"__future__"} <= set(sys.stdlib_module_names))
        called = {n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
        self.assertEqual(called & {"open", "print", "exec", "eval", "compile", "__import__", "input"}, set())
        attrs = {(n.value.id, n.attr) for n in ast.walk(tree)
                 if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)}
        # one socket, stdin's lines, stdout's bytes, one line on stderr: no file, no process, no log
        # (fsdecode and os.path: macOS's peer check names its socket's directory by its real path,
        # Phase 3m, 2026-12-07: realpath reads links, never a file)
        self.assertEqual({a for m, a in attrs if m == "os"},
                         {"write", "open", "fstat", "close", "O_NOFOLLOW", "O_CLOEXEC", "lstat", "fsencode",
                          "fsdecode", "path", "_exit"})
        self.assertEqual({a for m, a in attrs if m == "sys"}, {"stdin", "argv"})


class TheFake(unittest.TestCase):
    """tests/fake_mcp_socket.py keeps the rules the shim's tests lean on."""

    def setUp(self):
        self.dir = scratch(self)

    def raw(self, path: str, body: bytes, extra: bytes = b"") -> bytes:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(WAIT)
            s.connect(path)
            got = b""
            try:
                s.sendall(b"POST /mcp HTTP/1.1\r\n" + extra + b"Content-Length: %d\r\n\r\n" % len(body) + body)
                while chunk := s.recv(65536):
                    got += chunk
            except (ConnectionResetError, BrokenPipeError):  # closed on us with our request unread
                pass
            return got

    def test_it_stops_with_no_thread_and_no_file_left_even_with_calls_it_never_answered(self):
        before = set(threading.enumerate())
        fake = FakeMcpSocket(self.dir).start()
        self.addCleanup(fake.stop)
        self.assertEqual(os.stat(fake.path).st_mode & 0o777, 0o600)
        self.assertEqual(post(fake.path, request(1, "ping")), (200, {"jsonrpc": "2.0", "id": 1, "result": {}}))
        fake.fail("hang", on="tools/call:echo")
        held = []
        for msg in (call(2, "echo", text="x"), call(3, "slow")):  # one hung, one waiting on release()
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(s.close)
            s.connect(fake.path)
            body = json.dumps(msg).encode()
            s.sendall(b"POST /mcp HTTP/1.1\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
            held.append(s)
        idle = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)  # and one that never sent a byte
        self.addCleanup(idle.close)
        idle.connect(fake.path)
        self.assertTrue(fake.wait(lambda: len(fake.received) == 3 and fake.open == 3))
        self.assertGreaterEqual(len(fake.threads()), 4)  # the listener's and those three's
        fake.stop()
        self.assertEqual(fake.threads(), [])
        self.assertEqual(set(threading.enumerate()) - before, set())
        self.assertEqual(os.listdir(self.dir), [])
        self.assertEqual([s.recv(10) for s in held], [b"", b""])  # cut, never answered

    def test_as_the_real_one_it_drops_a_client_that_half_closed_and_refuses_an_origin_and_a_33rd_connection(self):
        with FakeMcpSocket(self.dir) as fake:
            body = json.dumps(request(1, "ping")).encode()
            slow = json.dumps(call(0, "slow")).encode()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(WAIT)
                s.connect(fake.path)
                s.sendall(b"POST /mcp HTTP/1.1\r\nContent-Length: %d\r\n\r\n" % len(slow) + slow)
                s.shutdown(socket.SHUT_WR)  # before the answer is on its way: release() comes after
                self.assertTrue(fake.wait_received(1))
                fake.release()
                self.assertEqual(s.recv(10), b"")
            self.assertTrue(fake.wait_closed(1))
            self.assertTrue(fake.received[0].eof_before_answer)
            self.assertIsNone(fake.received[0].status)
            self.assertTrue(self.raw(fake.path, body, b"Origin: http://evil.example\r\n").startswith(b"HTTP/1.1 403 "))
            self.assertTrue(self.raw(fake.path, body, b"Authorization: Bearer anything\r\n").startswith(b"HTTP/1.1 200 "))
            self.assertEqual(self.raw(fake.path, json.dumps(note("notifications/initialized")).encode()),
                             b"HTTP/1.1 202 Accepted\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            held = [socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) for _ in range(fake.CAP)]
            try:
                for s in held:
                    s.connect(fake.path)
                self.assertTrue(fake.wait(lambda: fake.open == fake.CAP))
                self.assertEqual(self.raw(fake.path, body), b"")  # closed at once, unanswered
                self.assertEqual(fake.refused, 1)
            finally:
                for s in held:
                    s.close()


class ARealEmacs(unittest.TestCase):
    def test_the_shim_initializes_lists_and_calls_a_tool_of_a_real_solo_emacs(self):
        # the wire is emacs-os-mcp's: one run against its own server, a throwaway `emacs -Q` its
        # tools/solo-emacs starts (never the user's Emacs). Skipped where there is neither.
        directory = scratch(self)
        with solo_emacs(directory) as path:
            shim = Running(self, path)
            shim.send(request(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                                "clientInfo": {"name": "workbench-test", "version": "1"}}))
            first = shim.read()
            self.assertEqual(first["id"], 1)
            self.assertIn("serverInfo", first["result"])
            shim.send(note("notifications/initialized"), request(2, "tools/list"))
            tools = [t["name"] for t in shim.read()["result"]["tools"]]
            self.assertIn("eval", tools)
            self.assertNotIn("emacs_list", tools)  # solo: it knows no other Emacs
            shim.send(call(3, "eval", code="(+ 40 2)"))
            result = shim.read()["result"]
            self.assertFalse(result.get("isError"))
            self.assertIn("42", "".join(c.get("text", "") for c in result["content"]))
            self.assertEqual(shim.end(), (0, [], b""))
        down = Running(self, path)  # that Emacs is gone, and its socket with it
        down.send(call(4, "eval", code="1"))
        self.assertTrue(down.read()["result"]["isError"])
        self.assertEqual(down.end(), (0, [], b""))


if __name__ == "__main__":
    unittest.main()
