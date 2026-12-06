"""A conversation's controls (2026-12-05): POST /api/compact, GET /api/usage, GET /api/activity,
GET and POST /api/mode, `event: usage` and `event: activity` on the stream, and POST /api/active
{away}. Routed as an interrupt (chat.interrupt_target: its reach, 403s and 404 `no_thread`); usage
and mode come from what the hosts report (the listener claim, `wb chat thread --usage --mode
--modes`: chat/hosts.json), compact and a mode switch are asked of the host through
chat/control.json and answered with `wb chat control <id> <verdict>`. The Emacs commander sends
these; any client may. Names of modes and agents here are fixtures."""
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # run as a script too

from workbench import chat, store, story  # noqa: E402
from tests.test_chat_route import Served  # noqa: E402
from tests.test_workbench import run_wb  # noqa: E402

ME = os.getpid()


class Host:
    """A conversation's host in a thread of the test: each control request it is asked, answered
    with ``verdict`` (None: never), as the mod and the OpenCode plugin answer with `wb chat control`."""

    def __init__(self, test, verdict: str | None, why: str | None = None):
        self.asked: list[dict] = []
        self.verdict, self.why, self.done = verdict, why, threading.Event()
        t = threading.Thread(target=self.run, daemon=True)
        t.start()
        test.addCleanup(t.join, 5)
        test.addCleanup(self.done.set)

    def run(self):
        seen = set()
        while not self.done.is_set():
            for r in chat._controls():
                if r["id"] in seen:
                    continue
                seen.add(r["id"])
                self.asked.append(r)
                if self.verdict:
                    chat.control_answered(r["id"], self.verdict, self.why)
            time.sleep(0.02)


class ControlsApi(Served):

    def call(self, method, path, body=None, tok=None) -> tuple[int, dict]:
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        c.request(method, path, json.dumps(body) if body is not None else None, {
            "Host": f"localhost:{self.port}", "Content-Type": "application/json",
            "Authorization": f"Bearer {tok or chat.token()}"})
        r = c.getresponse()
        out = (r.status, json.loads(r.read() or b"{}"))
        c.close()
        return out

    def listening(self) -> str:
        """A live Claude Code conversation in the app whose mod listens: its thread."""
        claude, events = self.proc(), self.proc()
        tid = chat.thread_register("claude", "s-app", claude, events=events, cwd=self.app)[0]
        store.write_json(chat.chat_dir() / "listener.json", {
            "session": "key-1", "pid": events, "parent": claude, "cwd": self.app, "ts": store.now()})
        return tid

    def opencode(self, **report) -> None:
        """OpenCode listening in the app with no thread on the roster (its session key, `ses_a`),
        its plugin having reported ``report`` for that session."""
        store.write_json(store.beat_path(ME), {"tool": "opencode", "pid": ME, "ts": time.time(),
                                               "sessions": {"ses_a": {"model": "p/m1", "dir": self.app}}})
        self.assertEqual(run_wb("chat", "listener", "ses_a", "--pid", str(ME)).strip(), "listening")
        if report:
            chat.host_report(None, "ses_a", **report)

    def test_the_listening_conversations_usage_and_mode_come_from_its_claim_for_an_agent_token(self):
        tid = self.listening()
        f = chat.chat_dir() / "listener.json"
        usage = {"context": {"used": 50_000, "limit": 200_000, "percent": 25},
                 "limits": [{"kind": "five_hour", "percent": 12.5, "resets_at": "2027-01-01T00:00:00Z"},
                            {"kind": "seven_day", "percent": 40}]}
        store.write_json(f, {**json.loads(f.read_text()), "usage": usage, "mode": "plan"})
        tok = chat.agent_add("emacs-os-commander", repos=[self.app])
        code, got = self.call("GET", "/api/v1/usage", tok=tok)
        self.assertEqual((code, got["thread"], got["context"]), (200, tid, usage["context"]))
        # the host's own names for its windows, a missing reset as null
        self.assertEqual(got["limits"], [usage["limits"][0], {"kind": "seven_day", "percent": 40, "resets_at": None}])
        code, got = self.call("GET", f"/api/v1/mode?repo={self.app}", tok=tok)
        # `how`: what a POST would answer, shown without one
        self.assertEqual((code, got), (200, {"thread": tid, "mode": "plan", "settable": False, "how": chat.NOT_SETTABLE,
                                             "modes": ["default", "acceptEdits", "plan", "bypassPermissions"]}))
        code, got = self.call("POST", "/api/v1/mode", {"thread": tid, "mode": "default"})  # the user's, by thread
        self.assertEqual((code, got["code"], got["error"]), (409, "not_settable", chat.NOT_SETTABLE))
        # a lib it can't reach, and a conversation nothing runs: as an interrupt's
        self.assertEqual(self.call("GET", f"/api/v1/usage?repo={self.lib}", tok=tok)[1]["code"], "out_of_scope")
        self.assertEqual(self.call("GET", "/api/v1/activity?thread=claude:nope")[1]["code"], "no_thread")

    def test_another_conversations_host_reports_its_usage_and_mode_through_wb_chat_thread(self):
        self.listening()
        other = self.live("s-lib", self.lib)
        usage = {"context": {"used": 1000, "limit": 4000}, "limits": None}
        self.assertEqual(run_wb("chat", "thread", "--thread", other, "--pid", str(ME), "--usage", json.dumps(usage),
                                "--mode", "acceptEdits").strip(), f"{other} reported")
        code, got = self.call("GET", f"/api/v1/usage?repo={self.lib}")
        # the percent worked out when the host gave none
        self.assertEqual((code, got), (200, {"thread": other, "context": {"used": 1000, "limit": 4000, "percent": 25},
                                             "limits": None}))
        self.assertEqual(self.call("GET", f"/api/v1/mode?repo={self.lib}")[1]["mode"], "acceptEdits")
        mtime = (chat.chat_dir() / chat.HOSTS_FILE).stat().st_mtime_ns
        run_wb("chat", "thread", "--thread", other, "--pid", str(ME), "--mode", "acceptEdits")
        self.assertEqual((chat.chat_dir() / chat.HOSTS_FILE).stat().st_mtime_ns, mtime)  # no change: no write
        with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
            run_wb("chat", "thread", "--thread", other, "--pid", str(ME), "--usage", "[1]")

    def test_the_agent_the_chat_switched_a_conversation_to_is_kept_beside_its_report_until_cleared(self):
        # the batch's eighth review, 2026-12-05: OpenCode's plugin kept the chat's switch in memory
        # only, and a restart cut a conversation the chat had switched to plan off the web chat
        self.listening()
        other = self.live("s-lib", self.lib)
        run_wb("chat", "thread", "--thread", other, "--pid", str(ME), "--mode", "plan")
        self.assertEqual(run_wb("chat", "thread", "--thread", other, "--pid", str(ME), "--chat-mode", "plan").strip(),
                         f"{other} reported")
        row = lambda: {k: v for k, v in chat.hosts_doc()["threads"][other].items() if k != "ts"}  # noqa: E731
        self.assertEqual(row(), {"mode": "plan", "chat_mode": "plan"})
        self.assertEqual(self.call("GET", f"/api/v1/mode?repo={self.lib}")[1]["mode"], "plan")  # never served
        run_wb("chat", "thread", "--thread", other, "--pid", str(ME), "--usage", json.dumps({"context": None, "limits": None}))
        self.assertEqual(row()["chat_mode"], "plan")                                            # a report keeps it
        run_wb("chat", "thread", "--thread", other, "--pid", str(ME), "--chat-mode", "")
        self.assertEqual(row(), {"mode": "plan", "usage": {"context": None, "limits": None}})

    def test_a_chat_mode_reported_under_the_listener_key_goes_with_the_thread_that_conversation_registers(self):
        # the batch's ninth review, 2026-12-05: the chat's switch, reported as the listening session
        # before its thread was on the roster, stayed under sessions[ses_a]; the thread's first report
        # made a row without it, and a restarted plugin read only that row: cut off the web chat again
        self.opencode(chat_mode="plan", mode="plan")
        tid = chat.thread_register("opencode", "ses_a", ME, cwd=self.app)[0]
        chat.host_report(tid, None, mode="build", busy=False)
        doc = chat.hosts_doc()
        self.assertEqual(doc["sessions"], {})
        self.assertEqual({k: v for k, v in doc["threads"][tid].items() if k not in ("ts", "since")},
                         {"chat_mode": "plan", "mode": "build", "busy": False})  # a later report merges beside it

    def test_another_terminals_turn_reads_working_from_its_hosts_busy_report_while_that_host_lives(self):
        # the batch's first review, 2026-12-05: a second terminal's conversation (not the listener)
        # read idle for its whole turn: only the listener's claim and wb's headless turns said busy
        self.listening()
        other = self.live("s-lib", self.lib)
        run_wb("chat", "thread", "--thread", other, "--pid", str(ME), "--working", "1")
        code, got = self.call("GET", f"/api/v1/activity?repo={self.lib}")
        began = got["since"]
        self.assertEqual((code, got["thread"], got["state"], got["line"]),
                         (200, other, "working", story.text("state.working", story.driver_of("claude"),
                                                            where=chat._tilde(self.lib))))
        self.assertIsInstance(began, float)
        run_wb("chat", "thread", "--thread", other, "--pid", str(ME), "--working", "1")   # again: since kept
        self.assertEqual(self.call("GET", f"/api/v1/activity?repo={self.lib}")[1]["since"], began)
        run_wb("chat", "thread", "--thread", other, "--pid", str(ME), "--working", "0")
        got = self.call("GET", f"/api/v1/activity?repo={self.lib}")[1]
        self.assertEqual((got["state"], got["line"]), ("idle", ""))
        self.assertGreaterEqual(got["since"], began)                             # idle since that turn's end
        run_wb("chat", "thread", "--thread", other, "--pid", str(ME), "--working", "1")
        with mock.patch.object(chat, "live_host", lambda t: False):            # its terminal is gone: no word of it
            self.assertEqual(chat.activity_view({"thread": other})["state"], "idle")

    def test_a_compaction_is_answered_by_the_conversations_host_with_its_instructions(self):
        tid = self.listening()
        host = Host(self, "now")
        code, got = self.call("POST", "/api/v1/compact", {"repo": self.app, "instructions": "keep the plan"})
        self.assertEqual((code, got), (200, {"thread": tid, "compacted": True, "applies": "now"}))
        self.assertEqual([(r["kind"], r["thread"], r["instructions"]) for r in host.asked], [("compact", tid, "keep the plan")])
        self.assertEqual(chat._controls(), [])                                    # answered: withdrawn
        host.verdict = "next_turn"
        self.assertEqual(self.call("POST", "/api/v1/compact", {})[1], {"thread": tid, "compacted": True, "applies": "next_turn"})
        host.verdict = "nothing"
        self.assertEqual(self.call("POST", "/api/v1/compact", {})[1], {"thread": tid, "compacted": False, "applies": "now"})
        code, got = self.call("POST", "/api/v1/compact", {"instructions": "x" * (chat.INSTRUCTIONS_MAX + 1)})
        self.assertEqual((code, got["code"]), (400, "bad_instructions"))

    def test_a_compaction_no_host_answers_is_409_no_answer_and_its_request_withdrawn(self):
        self.listening()
        host = Host(self, None)
        with mock.patch.object(chat, "CONTROL_WAIT", 0.3):
            code, got = self.call("POST", "/api/v1/compact", {})
        self.assertEqual((code, got["code"]), (409, "no_answer"))
        self.assertIn("predate compacting from here", got["error"])
        self.assertEqual(len(host.asked), 1)
        self.assertEqual(chat._controls(), [])
        with self.assertRaises(ValueError):                                      # a late answer finds no request
            chat.control_answered(host.asked[0]["id"], "now")

    def test_a_hosts_answer_landing_as_the_wait_ends_is_the_askers_or_refused_never_both(self):
        # the batch's third review, 2026-12-05: the host checked the request was live, the asker gave
        # up and withdrew it (409 no_answer), then the host's answer was recorded and carried out
        tid = self.listening()
        real, got = store.append_jsonl, {}

        def slow(path, row, *a, **kw):                                           # the host's write, late
            if Path(path).name == chat.CONTROLS:
                time.sleep(0.8)
            return real(path, row, *a, **kw)

        def host():
            while not chat._controls():
                time.sleep(0.01)
            time.sleep(0.2)                                                      # well inside the wait
            try:
                got["host"] = chat.control_answered(chat._controls()[0]["id"], "now")
            except ValueError as e:
                got["host"] = e

        t = threading.Thread(target=host, daemon=True)
        with mock.patch.object(store, "append_jsonl", slow):
            t.start()
            asked = chat.control_ask({"thread": tid}, "compact", wait=0.5)
            t.join(5)
        self.assertEqual(asked and asked["verdict"], "now")                      # the asker's, not a 409
        self.assertEqual(got["host"]["verdict"], "now")
        self.assertEqual(chat._controls(), [])
        late = []                                                                # the other order: refused
        rid_seen = threading.Event()

        def late_host():
            while not chat._controls():
                time.sleep(0.01)
            late.append(chat._controls()[0]["id"])
            rid_seen.set()

        threading.Thread(target=late_host, daemon=True).start()
        self.assertIsNone(chat.control_ask({"thread": tid}, "compact", wait=0.3))
        self.assertTrue(rid_seen.wait(5))
        with self.assertRaises(ValueError):
            chat.control_answered(late[0], "now")

    def test_the_activity_of_a_conversation_not_listening_reads_its_open_dialog_without_the_threads_tails(self):
        # the batch's third review, 2026-12-05: every stream wake parsed messages' and receipts' 4 MiB
        # tails again, and turns.jsonl whole, for a conversation that isn't the listener
        self.listening()
        other = self.live("s-lib", self.lib)
        chat.active(desk=True)                                                   # a page in use: notices are written
        boom = mock.Mock(side_effect=AssertionError("parsed the thread's tails"))
        with mock.patch.object(chat, "thread", boom), mock.patch.object(chat, "newest_receipts", boom), \
                mock.patch("workbench.headless.turns", boom):
            self.assertEqual(chat.activity_view({"thread": other})["state"], "idle")   # no dialog: no receipts read
        row = chat.notice("Bash", "rm -rf build", thread=other)
        with mock.patch.object(chat, "thread", boom), mock.patch("workbench.headless.turns", boom):
            got = chat.activity_view({"thread": other})
        self.assertEqual((got["state"], got["tool"], got["what"]), ("waiting", "Bash", "rm -rf build"))
        self.assertTrue(chat.notice_done(row["id"], thread=other))
        self.assertEqual(chat.activity_view({"thread": other})["state"], "idle")        # settled in the terminal

    def test_a_headless_conversation_answers_compact_and_a_mode_switch_with_409_not_here(self):
        self.listening()
        other = self.live("s-lib", self.lib)
        real = chat.dispatched
        with mock.patch.object(chat, "dispatched", lambda t: bool(t) and t.get("thread") == other or real(t)):
            code, got = self.call("POST", "/api/v1/compact", {"thread": other})
            self.assertEqual((code, got["code"]), (409, "not_here"))
            self.assertEqual(self.call("POST", "/api/v1/mode", {"thread": other, "mode": "plan"})[1]["code"], "not_here")
            self.assertEqual(self.call("GET", f"/api/v1/mode?thread={other}")[1],
                             {"thread": other, "mode": None, "modes": [], "settable": False,
                              "how": chat.NOT_HERE.format(what="switch its mode")})
        self.assertEqual(chat._controls(), [])                                    # nobody was asked

    def test_opencodes_mode_is_its_agent_and_an_agent_token_switches_only_to_build_plan_or_workbench(self):
        self.opencode(mode="workbench", modes=["build", "plan", "workbench", "mine", "wb-code"])
        tok = chat.agent_add("emacs-os-commander")
        code, got = self.call("GET", "/api/v1/mode", tok=tok)
        # wb's own task agents are never offered
        self.assertEqual((code, got), (200, {"thread": None, "mode": "workbench", "settable": True,
                                             "modes": ["build", "plan", "workbench", "mine"]}))
        code, got = self.call("POST", "/api/v1/mode", {"mode": "mine"}, tok)
        self.assertEqual((code, got["code"], got["error"]),
                         (403, "user_only", "an agent token switches only to build, plan or workbench: mine needs a user token"))
        code, got = self.call("POST", "/api/v1/mode", {"mode": "turbo"})
        self.assertEqual((code, got["code"], got["error"]),
                         (400, "bad_mode", "turbo is no mode here: build, plan, workbench or mine"))
        host = Host(self, "switched")
        code, got = self.call("POST", "/api/v1/mode", {"mode": "plan"}, tok)
        self.assertEqual((code, got), (200, {"thread": None, "mode": "plan", "applies": "next_turn"}))
        self.assertEqual([(r["kind"], r["session"], r["mode"], r["pid"]) for r in host.asked], [("mode", "ses_a", "plan", ME)])
        # and back to the Workbench agent (the batch's third review, 2026-12-05: a token that switched
        # to plan could never switch back, the conversation kept on plan without the Workbench prompt)
        code, got = self.call("POST", "/api/v1/mode", {"mode": "workbench"}, tok)
        self.assertEqual((code, got), (200, {"thread": None, "mode": "workbench", "applies": "next_turn"}))
        self.assertEqual(self.call("POST", "/api/v1/mode", {"mode": "mine"})[0], 200)  # the user's token: any
        said = [r["text"] for r in chat.thread(50) if r.get("auto") and r.get("note") == "mode"]  # answering no message
        self.assertEqual(said[-3:], ["Mode: plan, from the next prompt (by emacs-os-commander)",
                                     "Mode: workbench, from the next prompt (by emacs-os-commander)",
                                     "Mode: mine, from the next prompt (by you)"])
        host.verdict, host.why = "refused", "the session is gone"
        code, got = self.call("POST", "/api/v1/mode", {"mode": "build"})
        self.assertEqual((code, got["code"], got["error"]), (409, "refused", "its host refused: the session is gone"))

    def test_an_agent_token_named_as_a_cli_caller_is_still_named_in_the_mode_row(self):
        # the batch's fourth review, 2026-12-05: a token named `terminal` read "by you", one named
        # `opencode` or `other` "by the orchestrator", as the driver's did before its second review
        self.opencode(mode="build", modes=["build", "plan", "workbench"])
        host = Host(self, "switched")
        for name in ("terminal", "opencode", "other"):
            code, _ = self.call("POST", "/api/v1/mode", {"mode": "plan"}, chat.agent_add(name))
            self.assertEqual(code, 200)
            said = [r["text"] for r in chat.thread(50) if r.get("auto") and r.get("note") == "mode"]
            self.assertEqual(said[-1], f"Mode: plan, from the next prompt (by {name})")
        self.assertEqual([r["by"] for r in host.asked], ["agent:terminal", "agent:opencode", "agent:other"])

    def test_activity_says_the_page_lines_words_and_the_stream_sends_activity_and_usage_as_they_change(self):
        tid = self.listening()
        f = chat.chat_dir() / "listener.json"
        claim = {**json.loads(f.read_text()), "busy": True, "since": 1_800_000_000.5}
        store.write_json(f, claim)
        code, got = self.call("GET", "/api/v1/activity")
        line = story.text("state.working", "claude-code", where=chat._tilde(self.app))
        self.assertEqual((code, got), (200, {"thread": tid, "state": "working", "line": line, "tool": None,
                                             "what": None, "since": 1_800_000_000.5}))
        store.write_json(f, {**claim, "waiting": {"kind": "permission", "tool": "Bash", "since": 1_800_000_001.0,
                                                  "what": "rm -rf build"}})
        got = self.call("GET", "/api/v1/activity")[1]
        self.assertEqual((got["state"], got["tool"], got["what"], got["since"]), ("waiting", "Bash", "rm -rf build", 1_800_000_001.0))
        self.assertTrue(got["line"].startswith(story.text("state.waiting", "claude-code", what="")[:20]))
        tok = chat.agent_add("hermes", repos=[self.app])
        s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        self.addCleanup(s.close)
        s.sendall((f"GET /api/v1/stream HTTP/1.1\r\nHost: localhost:{self.port}\r\n"
                   f"Authorization: Bearer {tok}\r\n\r\n").encode())
        got = b""
        while b"event: usage" not in got:                                        # on connect, beside the state
            got += s.recv(65536)
        data = lambda kind: json.loads(got.split(f"event: {kind}\ndata: ".encode())[-1].split(b"\n", 1)[0])  # noqa: E731
        self.assertEqual((data("activity")["state"], data("usage")["context"]), ("waiting", None))
        store.write_json(f, {**claim, "busy": False, "since": 1_800_000_002.0,
                             "usage": {"context": {"used": 10, "limit": 100}, "limits": None}})
        end = time.monotonic() + 10
        while not (got.count(b"event: activity") > 1 and got.count(b"event: usage") > 1) and time.monotonic() < end:
            got += s.recv(65536)
        self.assertEqual(data("activity"), {"thread": tid, "state": "idle", "line": "", "tool": None, "what": None,
                                            "since": 1_800_000_002.0})
        self.assertEqual(data("usage"), {"thread": tid, "context": {"used": 10, "limit": 100, "percent": 10}, "limits": None})

    def test_the_stream_says_once_that_the_conversation_it_reported_is_gone(self):
        # the batch's first review, 2026-12-05: a terminal that quit mid-turn left a stream's last
        # `event: activity` (working) and usage standing for good: nothing was sent once no
        # conversation was reached
        tid = self.listening()
        f = chat.chat_dir() / "listener.json"
        store.write_json(f, {**json.loads(f.read_text()), "busy": True, "since": 1_800_000_000.5,
                             "usage": {"context": {"used": 10, "limit": 100}, "limits": None}})
        s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        self.addCleanup(s.close)
        s.sendall((f"GET /api/v1/stream HTTP/1.1\r\nHost: localhost:{self.port}\r\n"
                   f"Authorization: Bearer {chat.token()}\r\n\r\n").encode())
        got = b""
        while b"event: activity" not in got:
            got += s.recv(65536)
        data = lambda kind: json.loads(got.split(f"event: {kind}\ndata: ".encode())[-1].split(b"\n", 1)[0])  # noqa: E731
        self.assertEqual((data("activity")["state"], data("usage")["context"]["used"]), ("working", 10))
        store.write_json(f, {})                                                   # workbench mode left mid-turn
        end = time.monotonic() + 10
        while got.count(b"event: activity") < 2 and time.monotonic() < end:
            got += s.recv(65536)
        time.sleep(1.5)                                                           # a wake or more later: no more of them
        s.settimeout(0.5)
        try:
            while chunk := s.recv(65536):
                got += chunk
        except TimeoutError:
            pass
        self.assertEqual(data("activity"), {"thread": tid, "state": "idle", "line": "", "tool": None, "what": None,
                                            "since": None})
        self.assertEqual(data("usage"), {"thread": tid, "context": None, "limits": None})
        self.assertEqual(data("driver"), {"thread": tid, "driver": {"tool": None, "model": None, "effort": None}})
        self.assertEqual(got.count(b"event: activity"), 2)                       # once, not at every wake

    def test_post_active_away_marks_the_user_away_or_back_and_the_bare_form_keeps_its_meaning(self):
        self.assertEqual(self.call("POST", "/api/v1/active", {"away": True}), (200, {"away": True}))
        self.assertEqual(store.read_json(chat.chat_dir() / "away.json")["by"], "api")
        self.assertGreater(chat.away_at(), 0)
        self.assertEqual(self.call("POST", "/api/v1/active", {"away": False}), (200, {"away": False}))
        self.assertEqual(chat.away_at(), 0)
        self.assertEqual(self.call("POST", "/api/v1/active", {}), (200, {}))      # from localhost: a page in use, never away
        self.assertEqual(chat.away_at(), 0)
        self.assertEqual(self.call("POST", "/api/v1/active", {"away": "yes"})[0], 400)
        code, got = self.call("POST", "/api/v1/active", {"away": True}, chat.agent_add("hermes"))
        self.assertEqual((code, got["code"]), (403, "agent_forbidden"))           # the user's word alone
        self.assertEqual(chat.away_at(), 0)

    def test_post_active_away_with_the_chat_off_writes_nothing_and_answers_not_away(self):
        # the batch's third review, 2026-12-05: it answered {away: true} with nothing away, and turning
        # the chat on within AWAY_FOR made the user away at once (active() writes away only while on)
        chat.set_on(False)
        self.assertEqual(self.call("POST", "/api/v1/active", {"away": True}), (200, {"away": False}))
        self.assertEqual(chat.away_at(), 0)
        chat.set_on(True)
        self.assertFalse(chat.away())
        self.assertEqual(self.call("POST", "/api/v1/active", {"away": True}), (200, {"away": True}))
        chat.set_on(False)
        self.assertEqual(self.call("POST", "/api/v1/active", {"away": False}), (200, {"away": False}))
        self.assertEqual(chat.away_at(), 0)                                      # back is still heard

    @unittest.skipUnless(shutil.which("curl"), "no curl here")
    def test_the_connect_pages_four_requests_run_from_the_project_and_the_route_table_names_them(self):
        tid = self.listening()
        Host(self, "now")
        tf = Path(self.tmp.name) / "hermes.token"
        tf.write_text(chat.agent_add("hermes", repos=[self.app]) + "\n")
        block = chat.connect_blocks(f"http://localhost:{self.port}", "m", "s")["controls_curl"]
        env = {"PATH": os.environ.get("PATH", ""), "HOME": self.tmp.name, "WORKBENCH_TOKEN_FILE": str(tf), "PWD": self.app}
        got = [json.loads(subprocess.run(["sh", "-c", line], env=env, cwd=self.app, capture_output=True, text=True,
                                         timeout=60, check=True).stdout) for line in block.splitlines()]
        self.assertEqual([g["thread"] for g in got], [tid] * 4)
        self.assertEqual(got[3], {"thread": tid, "compacted": True, "applies": "now"})
        rows = {(r["method"], r["path"]): r for r in chat.route_table()}
        for method, path in (("POST", "compact"), ("GET", "usage"), ("GET", "activity"), ("GET", "mode"), ("POST", "mode")):
            self.assertTrue(rows[(method, f"/api/v1/{path}")]["agent"] and rows[(method, f"/api/v1/{path}")]["says"])

    def test_a_token_scoped_to_several_projects_names_one_for_a_conversations_controls(self):
        # the batch's fourth review, 2026-12-05: the line said a token scoped to projects got "its
        # own" conversation, while one scoped to several gets a 400 with nothing named
        self.listening()
        other = Path(self.tmp.name) / "other-app"
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        code, got = self.call("GET", "/api/v1/usage", tok=chat.agent_add("two", repos=[self.app, str(other)]))
        self.assertEqual((code, got["error"]), (400, "this token reaches several repositories: name one with repo"))

    def test_a_field_the_state_drops_goes_as_null_in_the_next_patch_and_an_unknown_threads_state_is_no_thread(self):
        # the commander's questions (2026-12-05): a patch without `asks` read as unchanged after
        # the web's answers went off, and GET /api/thread/state said only 404
        sent: dict = {}
        chat.patch(sent, {"asks": [{"id": "a1"}], "threads": [{"thread": "claude:x"}], "listener": {}, "now": 1})
        self.assertEqual(chat.patch(sent, {"listener": {}, "now": 2}), {"listener": {}, "asks": None, "threads": None, "now": 2})
        self.assertIsNone(chat.patch(sent, {"listener": {}, "now": 3}))              # said once
        code, got = self.call("GET", "/api/v1/thread/state?thread=claude:nope")
        self.assertEqual((code, got["code"]), (404, "no_thread"))


if __name__ == "__main__":
    unittest.main()
