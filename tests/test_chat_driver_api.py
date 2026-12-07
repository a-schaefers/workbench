"""The driver's model and effort (2026-12-05): GET and POST /api/driver and `wb driver --model
--effort [--thread]` keep a registered conversation's setting in chat/driver.json (`threads` by
thread id; one listening but not on the roster yet is 409 `not_registered`), chosen as an
interrupt's (chat.interrupt_target: its reach, 403s and 404 `no_thread`). Its host applies it from the next
turn (the mod, the OpenCode plugin); a headless turn wb runs takes it in its argv
(headless.driver_args). The Emacs commander's /model and /effort send exactly these requests and
read `event: driver` on the stream. Workbench names no model: the names here are fixtures."""
import http.client
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # run as a script too

from workbench import chat, cli, headless, models, store  # noqa: E402
from tests.test_chat_route import Served  # noqa: E402
from tests.test_workbench import run_wb  # noqa: E402

ME = os.getpid()


class DriverApi(Served):

    def call(self, method, path, body=None, tok=None) -> tuple[int, dict]:
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        c.request(method, path, json.dumps(body) if body is not None else None, {
            "Host": f"localhost:{self.port}", "Content-Type": "application/json",
            "Authorization": f"Bearer {tok or chat.token()}"})
        r = c.getresponse()
        out = (r.status, json.loads(r.read() or b"{}"))
        c.close()
        return out

    def listening(self, tid_session="s-app", **driver) -> str:
        """A live Claude Code conversation in the app whose mod listens, its claim reporting
        ``driver`` (what its last step ran on): its thread."""
        claude, events = self.proc(), self.proc()
        tid = chat.thread_register("claude", tid_session, claude, events=events, cwd=self.app)[0]
        store.write_json(chat.chat_dir() / "listener.json", {
            "session": "key-1", "pid": events, "parent": claude, "cwd": self.app, "ts": store.now(),
            **({"driver": {"tool": "claude", **driver}} if driver else {})})
        return tid

    def claim(self, **driver) -> None:
        """The listening mod's claim rewritten with a later step's ``driver``."""
        f = chat.chat_dir() / "listener.json"
        store.write_json(f, {**json.loads(f.read_text()), "driver": {"tool": "claude", **driver}})

    def said(self, tid) -> list[str]:
        return [r["text"] for r in chat.thread_rows(tid, 100) if r.get("from") == "claude" and r.get("auto")]

    def test_the_commanders_model_then_effort_are_kept_for_that_conversation_and_said_in_it(self):
        tid = self.listening(model="fixture-a", effort="medium")
        tok = chat.agent_add("emacs-os-commander")
        code, got = self.call("GET", f"/api/v1/driver?repo={self.app}/", tok=tok)
        self.assertEqual(code, 200)
        self.assertEqual((got["thread"], got["driver"]), (tid, {"tool": "claude", "model": "fixture-a", "effort": "medium"}))
        self.assertEqual((got["efforts"], got["free_text"]), (list(chat.CLAUDE_EFFORTS), True))
        self.assertEqual(got["models"], [{"id": "fixture-a", "source": "current"}])
        code, got = self.call("POST", "/api/v1/driver", {"repo": self.app, "model": "fixture-b"}, tok)
        # a model change resets the effort to that model's own: none named here
        self.assertEqual((code, got), (200, {"thread": tid, "driver": {"tool": "claude", "model": "fixture-b", "effort": None},
                                             "applies": "next_turn"}))
        code, got = self.call("POST", "/api/v1/driver", {"repo": self.app, "effort": "xhigh"}, tok)
        self.assertEqual(got["driver"], {"tool": "claude", "model": "fixture-b", "effort": "xhigh"})
        row = chat.driver_doc()["threads"][tid]
        self.assertEqual((row["model"], row["effort"], row["by"]), ("fixture-b", "xhigh", "agent:emacs-os-commander"))
        self.assertEqual(self.said(tid), ["Model: fixture-b, from the next turn (by emacs-os-commander)",
                                          "Model: fixture-b · effort: xhigh, from the next turn (by emacs-os-commander)"])
        with mock.patch.object(store, "now", lambda: time.time() + chat.PUSH_DELAY + 1):
            self.assertEqual(chat.news(), [])                                     # no phone buzzes for it
        code, got = self.call("GET", f"/api/v1/driver?repo={self.app}", tok=tok)
        self.assertEqual([(m["id"], m["source"]) for m in got["models"]], [("fixture-b", "current")])  # once each
        self.call("POST", "/api/v1/driver", {"repo": self.app, "model": "fixture-c"})  # the user's own: "you"
        self.assertEqual(self.said(tid)[-1], "Model: fixture-c, from the next turn (by you)")
        code, got = self.call("GET", f"/api/v1/driver?repo={self.app}")
        self.assertEqual([(m["id"], m["source"]) for m in got["models"]], [("fixture-c", "current"), ("fixture-b", "history")])
        # health and the state's listener say what the next turn runs on
        self.assertEqual(self.call("GET", "/api/v1/health")[1]["driver"], {"tool": "claude", "model": "fixture-c"})

    def test_the_users_list_comes_after_the_history_and_any_other_name_is_taken(self):
        self.listening()
        chat.driver_models_path().write_text(json.dumps({"claude": ["fixture-mine", "fixture-b"], "opencode": ["p/x"]}))
        self.call("POST", "/api/v1/driver", {"repo": self.app, "model": "fixture-b"})
        self.call("POST", "/api/v1/driver", {"repo": self.app, "model": "anything-at-all"})
        _, got = self.call("GET", f"/api/v1/driver?repo={self.app}")
        self.assertEqual([(m["id"], m["source"]) for m in got["models"]],
                         [("anything-at-all", "current"), ("fixture-b", "history"), ("fixture-mine", "list")])

    def test_a_refused_level_or_a_model_without_levels_is_400_with_a_line_that_reads_alone(self):
        self.listening()
        code, got = self.call("POST", "/api/v1/driver", {"repo": self.app, "effort": "turbo"})
        self.assertEqual((code, got["code"], got["error"]),
                         (400, "bad_effort", "turbo is no effort level here: low, medium, high, xhigh or max"))
        oc = models.Model(id="p/m1", provider="p", name="m1", base_url="http://localhost:1/v1", engine="server",
                          label="M1", config={"variants": {"fast": {}, "deep": {}}})
        bare = models.Model(id="p/m2", provider="p", name="m2", base_url="http://localhost:1/v1", engine="server",
                            label="M2", config={})
        store.write_json(store.beat_path(ME), {"tool": "opencode", "pid": ME, "ts": time.time(),
                                               "sessions": {"ses_a": {"model": "p/m1", "variant": "fast"}}})
        (chat.chat_dir() / "listener.json").unlink()                              # Claude Code gone: OpenCode listens
        self.assertEqual(run_wb("chat", "listener", "ses_a", "--pid", str(ME)).strip(), "listening")
        with mock.patch.object(models, "discover", return_value={"p/m1": oc, "p/m2": bare}):
            code, got = self.call("GET", "/api/v1/driver")                       # neither: the listener's, by key
            self.assertEqual((code, got["thread"], got["driver"], got["efforts"]),
                             (200, None, {"tool": "opencode", "model": "p/m1", "effort": "fast"}, ["fast", "deep"]))
            self.assertIn({"id": "p/m2", "label": "M2", "source": "catalog"}, got["models"])
            code, got = self.call("POST", "/api/v1/driver", {"model": "p/m1#deep"})  # not on the roster yet
            self.assertEqual((code, got["code"]), (409, "not_registered"))
            tid = chat.thread_register("opencode", "ses_a", ME, cwd=self.app)[0]
            code, got = self.call("POST", "/api/v1/driver", {"effort": "max"})
            self.assertEqual((code, got["code"], got["error"]), (400, "bad_effort", "max is no effort level here: fast or deep"))
            code, got = self.call("POST", "/api/v1/driver", {"model": "p/m2#deep"})
            self.assertEqual((code, got["code"], got["error"]), (400, "no_effort", "p/m2 has no effort levels"))
            code, got = self.call("POST", "/api/v1/driver", {"model": "m2"})
            self.assertEqual((code, got["code"]), (400, "bad_model"))
            code, got = self.call("POST", "/api/v1/driver", {"model": "p/m1#deep"})  # the variant is the effort
            self.assertEqual((code, got["thread"], got["driver"]),
                             (200, tid, {"tool": "opencode", "model": "p/m1", "effort": "deep"}))
        self.assertEqual(chat.driver_doc()["threads"][tid]["effort"], "deep")

    def test_a_malformed_request_is_400_and_a_conversation_out_of_reach_is_as_an_interrupts(self):
        self.listening()
        for body in ({"repo": self.app}, {"repo": self.app, "model": 3}, {"repo": self.app, "model": ""},
                     {"repo": self.app, "model": "x" * 201}, {"repo": self.app, "model": "a\nb"},
                     {"repo": self.app, "effort": None}, {"repo": self.app, "model": "m", "text": "hi"}):
            self.assertEqual(self.call("POST", "/api/v1/driver", body)[0], 400, body)
        self.assertEqual(self.call("POST", "/api/v1/driver", {"repo": self.app, "model": "x" * 200})[0], 200)
        code, got = self.call("GET", f"/api/v1/driver?repo={self.lib}")
        self.assertEqual((code, got["code"]), (404, "no_thread"))
        code, got = self.call("POST", "/api/v1/driver", {"repo": self.app, "model": "m"},
                              chat.agent_add("scoped", repos=[self.lib]))
        self.assertEqual((code, got["code"]), (403, "out_of_scope"))
        self.assertEqual(self.call("GET", "/api/v1/driver?who=me")[0], 400)

    def test_the_stream_says_each_change_of_the_callers_conversation_as_an_event_driver(self):
        tid = self.listening(model="fixture-a")
        tok = chat.agent_add("hermes", repos=[self.app])
        s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        self.addCleanup(s.close)
        s.sendall((f"GET /api/v1/stream HTTP/1.1\r\nHost: localhost:{self.port}\r\n"
                   f"Authorization: Bearer {tok}\r\n\r\n").encode())
        got = b""
        while b"event: driver" not in got:                                    # on connect, beside the state
            got += s.recv(65536)
        self.assertIn(b"event: state", got)
        first = json.loads(got.split(b"event: driver\ndata: ", 1)[1].split(b"\n", 1)[0])
        self.assertEqual(first["driver"]["model"], "fixture-a")
        self.call("POST", "/api/v1/driver", {"repo": self.app, "effort": "low"})
        end = time.monotonic() + 10
        while got.count(b"event: driver") < 2 and time.monotonic() < end:
            got += s.recv(65536)
        line = got.split(b"event: driver\ndata: ")[2].split(b"\n", 1)[0]
        self.assertEqual(json.loads(line), {"thread": tid, "driver": {"tool": "claude", "model": "fixture-a", "effort": "low"}})
        self.assertNotIn(b"event: changed", got)                                  # an agent's stream has no views

    def test_the_streams_driver_is_worked_out_once_a_wake_for_each_caller_not_once_a_stream(self):
        # the driver's sixth review, 2026-12-05: every open stream ran interrupt_target and driver_view
        # (two roster folds, liveness checks) on every wake, sixteen streams sixteen times over
        tid = self.listening(model="fixture-a")
        chat.agent_add("hermes", repos=[self.app])
        hub = self.srv.RequestHandlerClass.hub
        def stream(agent=None):
            h = type("Stream", (), {})()
            h.hub, h.agent, h.delegate = hub, agent, None
            h._driver_target = lambda repo, thread: chat.Handler._driver_target(h, repo, thread)
            h._stream_driver = lambda target=None: chat.Handler._stream_driver(h, target)
            return h
        def driver(h, v):  # the stream's driver event, worked out with its usage and activity (the batch)
            return chat.Handler._stream_controls(h, v)["driver"]
        v = 10 ** 9
        with mock.patch.object(chat, "driver_view", wraps=chat.driver_view) as worked:
            mine = [driver(stream(), v) for _ in range(3)]
            self.assertEqual(worked.call_count, 1)                                    # three of the user's streams
            self.assertEqual(mine, [{"thread": tid, "driver": {"tool": "claude", "model": "fixture-a", "effort": None}}] * 3)
            self.assertEqual(driver(stream("hermes"), v)["thread"], tid)
            self.assertEqual(worked.call_count, 2)                                    # an agent's reach is its own
            chat.driver_set({"thread": tid}, model="fixture-b")
            before = worked.call_count
            self.assertEqual(driver(stream(), v + 1)["driver"]["model"], "fixture-b")
            self.assertEqual(worked.call_count, before + 1)                           # the next wake reads again
        self.assertEqual({k[0] for k in hub.drivers}, {v + 1})                        # an older wake's are dropped

    def test_the_snapshots_listening_driver_is_worked_out_once_a_wake_across_every_stream(self):
        # the driver's twenty-first review, 2026-12-06: once driver.json had held a row, every open
        # stream's snapshot ran interrupt_target and driver_view again on every wake
        tid = self.listening(model="fixture-a")
        chat.driver_set({"thread": tid}, model="fixture-b")
        chat.agent_add("hermes", repos=[self.app])
        hub = self.srv.RequestHandlerClass.hub
        def stream(agent=None):
            h = type("Stream", (), {})()
            h.hub, h.agent, h.delegate = hub, agent, None
            h.knows_profiles = False  # the handler's `profiles=1` (2026-12-07): every Handler has it
            h._listening = lambda version: chat.Handler._listening(h, version)
            return h
        v = 10 ** 9
        with mock.patch.object(chat, "listening_driver", wraps=chat.listening_driver) as worked:
            snaps = [chat.Handler._snap(stream(), v), chat.Handler._snap(stream("hermes"), v)]
            self.assertEqual(worked.call_count, 1)                                    # two streams, one lookup
            self.assertEqual([x["listener"]["driver"]["model"] for x in snaps], ["fixture-b"] * 2)
            chat.driver_set({"thread": tid}, model="fixture-c")
            self.assertEqual(chat.Handler._snap(stream(), v + 1)["listener"]["driver"]["model"], "fixture-c")
            self.assertEqual(worked.call_count, 2)                                    # the next wake reads again
            chat.Handler._snap(stream())                                              # a state that is no stream's: its own
            self.assertEqual(worked.call_count, 3)
        self.assertEqual(set(hub.listening), {v + 1})                                 # an older wake's are dropped

    def test_the_connect_pages_listening_names_the_setting_over_the_hosts_report(self):
        # the driver's twenty-first review, 2026-12-06: the card said the host's last report ("Now on
        # fixture-a, effort high") while health and the stream said the model set since
        tid = self.listening(model="fixture-a", effort="high")
        self.assertEqual(chat.connect_data(self.port)["found"]["listening"],
                         {"tool": "claude", "model": "fixture-a", "effort": "high"})
        chat.driver_set({"thread": tid}, model="fixture-b")
        self.assertEqual(chat.connect_data(self.port)["found"]["listening"], {"tool": "claude", "model": "fixture-b"})
        self.assertEqual(self.call("GET", "/api/v1/health")[1]["driver"], {"tool": "claude", "model": "fixture-b"})

    def test_a_driver_note_never_fills_a_push(self):
        # the driver's twenty-first review, 2026-12-06: marked seen, news() never pushed it, but
        # /api/latest (the push's words) took the newest row of Claude's, the note a POST had just made
        tid = self.listening(model="fixture-a")
        reply = chat.send("Two tasks run.", "claude")
        chat.driver_set({"thread": tid}, model="fixture-b")
        self.assertEqual(self.said(tid)[-1], "Model: fixture-b, from the next turn (by you)")
        self.assertEqual([m["id"] for m in chat.latest()["messages"]], [reply["id"]])

    def test_wb_driver_sets_a_named_conversation_clears_it_and_never_runs_in_an_agents_shell(self):
        tid = self.listening(model="fixture-a", effort="high")
        self.assertEqual(run_wb("driver", "--thread", tid, "--model", "fixture-b").strip(),
                         f"{tid}: Model: fixture-b, from the next turn")
        self.assertEqual(run_wb("driver", "--thread", tid, "--effort", "max").strip(),
                         f"{tid}: Model: fixture-b · effort: max, from the next turn")
        self.assertEqual(chat.driver_doc()["threads"][tid]["by"], "terminal")
        # cleared, the host's own again: a model change, so the effort set with it goes too
        self.assertEqual(run_wb("driver", "--thread", tid, "--model", "").strip(),
                         f"{tid}: Model: fixture-a · effort: high, from the next turn")
        self.assertNotIn(tid, chat.driver_doc()["threads"])                    # nothing set: no row
        self.assertEqual(chat.driver_setting({"thread": tid}), {})
        run_wb("driver", "--thread", tid, "--effort", "low")
        self.assertEqual(run_wb("driver", "--thread", tid, "--effort", "").strip(),
                         f"{tid}: Model: fixture-a · effort: high, from the next turn")
        self.assertNotIn(tid, chat.driver_doc()["threads"])
        self.assertTrue(run_wb("driver", "--thread", tid).startswith(f"{tid}: Model: fixture-a · effort: high (efforts: low,"))
        with mock.patch.dict(os.environ, {"WB_TASK": "t-1"}), self.assertRaises(SystemExit), \
                mock.patch("sys.stderr"):
            run_wb("driver", "--thread", tid, "--model", "fixture-b")
        self.assertNotIn(tid, chat.driver_doc()["threads"])
        # an orchestrator's own conversation not on the roster yet: POST's 409 `not_registered`, its line
        # (the driver's fourteenth review, 2026-12-05)
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "s-unregistered",
                                          "CLAUDE_PID": ""}), self.assertRaises(SystemExit) as out, \
                mock.patch("sys.stderr", err):
            run_wb("driver", "--model", "fixture-b")
        self.assertEqual((out.exception.code, err.getvalue().strip()), (1, f"wb: wb driver: {chat.DRIVER_NOT_REGISTERED}"))
        self.assertNotIn(tid, chat.driver_doc()["threads"])

    def test_the_note_of_a_change_mid_turn_answers_no_message_the_turn_still_owes(self):
        # its review (2026-12-05): the note, a row to the user with no `re`, read as the turn's
        # answer, and the turn's own answer was dropped
        tid = self.listening()
        m = chat.send("status?", "user", thread=tid)
        self.call("POST", "/api/v1/driver", {"thread": tid, "effort": "high"})
        note = next(r for r in chat.thread_rows(tid, 100) if r.get("from") == "claude")
        self.assertEqual((note.get("auto"), note.get("note")), (True, "driver"))
        self.assertEqual(headless._owed(tid, [m], m["ts"]), [m["id"]])
        self.assertFalse(chat.addressed(note, "user"))
        self.assertFalse(chat.answers(note, m, m["ts"], (tid,)))

    def test_the_effort_a_host_reports_after_a_model_set_by_alias_is_read_once_it_ran_on_the_setting(self):
        # the mod reports the API's resolved id, never the alias typed: names alone left the
        # effort null for good (its review, 2026-12-05)
        tid = self.listening(model="fixture-full-1", effort="medium")
        self.call("POST", "/api/v1/driver", {"thread": tid, "model": "alias"})
        self.assertEqual(chat.driver_view({"thread": tid})["effort"], None)       # not run yet: its own default
        self.claim(model="fixture-full-2", effort="high")                        # the report moved: it ran
        self.assertEqual(chat.driver_view({"thread": tid}), {"tool": "claude", "model": "alias", "effort": "high"})
        self.call("POST", "/api/v1/driver", {"thread": tid, "model": "alias-2"})
        ts = chat.driver_setting({"thread": tid})["ts"]
        self.claim(model="fixture-full-2", effort="high", set_ts=ts - 1)          # a step on the setting before
        self.assertEqual(chat.driver_view({"thread": tid})["effort"], None)
        self.claim(model="fixture-full-2", effort="high", set_ts=ts)              # the same names, on this setting
        self.assertEqual(chat.driver_view({"thread": tid})["effort"], "high")

    def test_a_model_and_effort_set_together_read_the_effort_the_host_says_it_ran_on_that_setting(self):
        # the mod claims null for an effort equal to its step's own (it can't tell it applied), and GET
        # still named the set effort while the host ran the model's default (the driver's ninth review, 2026-12-05)
        tid = self.listening(model="fixture-full-1", effort="medium")
        self.call("POST", "/api/v1/driver", {"thread": tid, "model": "fixture-full-2", "effort": "high"})
        self.assertEqual(chat.driver_view({"thread": tid})["effort"], "high")       # not run yet: the setting
        ts = chat.driver_setting({"thread": tid})["ts"]
        self.claim(model="fixture-full-2", set_ts=ts)                               # ran, effort unknown
        self.assertEqual(chat.driver_view({"thread": tid})["effort"], None)
        self.claim(model="fixture-full-2", effort="high", set_ts=ts)                # ran at the set effort
        self.assertEqual(chat.driver_view({"thread": tid})["effort"], "high")

    def test_a_cleared_model_reads_the_newest_headless_turn_that_ran_and_not_an_older_ones(self):
        tid = self.live("s-hl", self.app)
        log = headless.thread_dir(tid) / "turns.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        rows = [{"outcome": "ran", "model": "fixture-b", "effort": "high"}, {"outcome": "ran"}, {"outcome": "error"}]
        log.write_text("".join(json.dumps(r) + "\n" for r in rows))
        self.assertEqual(chat.driver_view({"thread": tid}), {"tool": "claude", "model": None, "effort": None})

    def test_a_hosts_report_of_a_conversation_that_doesnt_listen_is_read_after_its_claim(self):
        tid = self.live("s-rep", self.app)
        self.assertEqual(run_wb("chat", "thread", "--session", "s-rep", "--pid", str(ME),
                                "--model", "fixture-r", "--effort", "high").strip(), f"{tid} reported")
        code, got = self.call("GET", f"/api/v1/driver?thread={tid}")
        self.assertEqual((code, got["driver"]), (200, {"tool": "claude", "model": "fixture-r", "effort": "high"}))
        mine = self.listening("s-mine", model="fixture-a", effort="low")         # a listener's claim comes first
        run_wb("chat", "thread", "--session", "s-mine", "--pid", str(ME), "--model", "fixture-r")
        self.assertEqual(chat.driver_view({"thread": mine})["model"], "fixture-a")
        for argv in (("--session", "s-none", "--model", "m"), ("--session", "s-rep", "--model", "a\nb"),
                     ("--session", "s-rep", "--pid", "1", "--model", "m")):
            argv = argv if "--pid" in argv else (*argv, "--pid", str(ME))
            with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
                run_wb("chat", "thread", *argv)
        self.assertEqual(json.loads((chat.chat_dir() / chat.DRIVER_RAN).read_text())[tid]["model"], "fixture-r")

    def test_an_agent_token_named_as_a_cli_caller_is_still_named_in_the_note(self):
        # the driver's second review, 2026-12-05: a token named `terminal` read "by you", one named
        # `opencode` or `other` "by the orchestrator"
        tid = self.listening(model="fixture-a")
        for name in ("terminal", "opencode", "other"):
            code, _ = self.call("POST", "/api/v1/driver", {"repo": self.app, "model": f"fixture-{name}"}, chat.agent_add(name))
            self.assertEqual(code, 200)
            self.assertEqual(self.said(tid)[-1], f"Model: fixture-{name}, from the next turn (by {name})")
            self.assertEqual(chat.driver_doc()["threads"][tid]["by"], f"agent:{name}")
        self.assertEqual((chat.driver_said_by("terminal"), chat.driver_said_by("opencode")), ("you", "the orchestrator"))

    def test_a_set_model_the_host_refused_reads_as_what_it_runs_instead(self):
        # the driver's second review, 2026-12-05: a typo'd model stayed in GET /api/driver, health
        # and `event: driver` while every turn ran on the session's own
        tid = self.listening(model="fixture-a", effort="medium")
        self.call("POST", "/api/v1/driver", {"thread": tid, "model": "opsu"})
        ts = chat.driver_setting({"thread": tid})["ts"]
        self.claim(model="fixture-a", effort="medium", set_ts=ts - 1, refused="opsu")  # an older setting's refusal
        self.assertEqual(chat.driver_view({"thread": tid})["model"], "opsu")
        self.claim(model="fixture-a", effort="medium", set_ts=ts, refused="opsu")      # this one's
        self.assertEqual(chat.driver_view({"thread": tid}), {"tool": "claude", "model": "fixture-a", "effort": "medium"})
        self.assertEqual(self.call("GET", f"/api/v1/driver?thread={tid}")[1]["driver"]["model"], "fixture-a")
        self.assertEqual(self.call("GET", "/api/v1/health")[1]["driver"]["model"], "fixture-a")
        self.call("POST", "/api/v1/driver", {"thread": tid, "model": "fixture-b"})      # a new setting: its own again
        self.assertEqual(chat.driver_view({"thread": tid})["model"], "fixture-b")
        # a conversation that doesn't listen: its host's roster report says the refusal the same way
        rep = self.live("s-rep", self.app)
        self.call("POST", "/api/v1/driver", {"thread": rep, "model": "opsu"})
        ts = chat.driver_setting({"thread": rep})["ts"]
        self.assertEqual(run_wb("chat", "thread", "--session", "s-rep", "--pid", str(ME), "--model", "fixture-r",
                                "--set-ts", repr(ts), "--refused", "opsu").strip(), f"{rep} reported")
        self.assertEqual(chat.driver_view({"thread": rep})["model"], "fixture-r")

    def test_an_effort_set_after_a_refusal_reads_as_the_set_model_again_until_a_host_refuses_it_again(self):
        # the driver's ninth review, 2026-12-05: one refusal rule for every host, a refusal standing only
        # until the next change. wb's own kept it across an effort change, so an effort set after one
        # read as applied while no host ran it, and one cleared after it still read as the old effort
        tid = self.listening(model="fixture-a", effort="medium")
        self.call("POST", "/api/v1/driver", {"thread": tid, "model": "opsu", "effort": "high"})
        self.claim(model="fixture-a", effort="high", set_ts=chat.driver_setting({"thread": tid})["ts"], refused="opsu")
        self.assertEqual(chat.driver_view({"thread": tid}), {"tool": "claude", "model": "fixture-a", "effort": "high"})
        code, got = self.call("POST", "/api/v1/driver", {"thread": tid, "effort": "low"})
        self.assertEqual((code, got["driver"]), (200, {"tool": "claude", "model": "opsu", "effort": "low"}))
        self.assertEqual(self.said(tid)[-1], "Model: opsu · effort: low, from the next turn (by you)")
        self.claim(model="fixture-a", effort="low", set_ts=chat.driver_setting({"thread": tid})["ts"], refused="opsu")
        self.assertEqual(chat.driver_view({"thread": tid}), {"tool": "claude", "model": "fixture-a", "effort": "low"})
        chat.driver_set({"thread": tid}, effort="")                                # cleared: the set model, its own level
        self.assertEqual(chat.driver_view({"thread": tid}), {"tool": "claude", "model": "opsu", "effort": None})
        self.assertNotIn("model_ts", chat.driver_doc()["threads"][tid])

    def test_a_refused_setting_reads_with_the_effort_the_host_runs_instead(self):
        # the driver's third review, 2026-12-05: OpenCode refused {p/gone, max} and switched the
        # session back to p/m#high, yet GET /api/driver and health said p/m · max; an effort alone
        # it refused was never read as refused at all (the setting names no model)
        tid = self.listening(model="fixture-a", effort="medium")
        self.call("POST", "/api/v1/driver", {"thread": tid, "model": "opsu", "effort": "max"})
        ts = chat.driver_setting({"thread": tid})["ts"]
        self.claim(model="fixture-a", effort="high", set_ts=ts, refused="opsu")
        self.assertEqual(chat.driver_view({"thread": tid}), {"tool": "claude", "model": "fixture-a", "effort": "high"})
        self.assertEqual(self.call("GET", "/api/v1/health")[1]["driver"], {"tool": "claude", "model": "fixture-a", "effort": "high"})
        run_wb("driver", "--thread", tid, "--model", "", "--effort", "max")       # an effort alone (the rule is the host's)
        ts = chat.driver_setting({"thread": tid})["ts"]
        self.claim(model="fixture-a", effort="high", set_ts=ts - 1, refused="fixture-a#max")  # an older setting's
        self.assertEqual(chat.driver_view({"thread": tid})["effort"], "max")
        self.claim(model="fixture-a", effort="high", set_ts=ts, refused="fixture-a#max")      # this one's
        self.assertEqual(chat.driver_view({"thread": tid}), {"tool": "claude", "model": "fixture-a", "effort": "high"})

    def test_a_cleared_setting_reads_as_the_sessions_own_until_its_host_reports_a_turn_on_it(self):
        # the driver's third review, 2026-12-05: a clear left the report of a step on the cleared
        # setting standing, so the answer, the note, health and the header named the cleared model
        # while the next Claude turn ran the session's own
        tid = self.listening(model="fixture-own", effort="medium")
        self.call("POST", "/api/v1/driver", {"thread": tid, "model": "fixture-set"})
        self.claim(model="fixture-set-1", effort="high", set_ts=chat.driver_setting({"thread": tid})["ts"])
        self.assertEqual(chat.driver_view({"thread": tid}), {"tool": "claude", "model": "fixture-set", "effort": "high"})
        self.assertEqual(run_wb("driver", "--thread", tid, "--model", "").strip(),
                         f"{tid}: Model: its own default, from the next turn")
        self.assertEqual(self.said(tid)[-1], "Model: its own default, from the next turn (by you)")
        self.assertEqual(chat.driver_view({"thread": tid}), {"tool": "claude", "model": None, "effort": None})
        self.assertEqual(self.call("GET", "/api/v1/health")[1]["driver"], {"tool": "claude"})
        self.claim(model="fixture-own", effort="medium")                         # a turn on its own: it says
        self.assertEqual(chat.driver_view({"thread": tid})["model"], "fixture-own")
        run_wb("driver", "--thread", tid, "--effort", "low")                    # efforts alone: no model cleared
        self.claim(model="fixture-own", effort="low", set_ts=chat.driver_setting({"thread": tid})["ts"])
        run_wb("driver", "--thread", tid, "--effort", "max")
        self.assertEqual(chat.driver_view({"thread": tid}), {"tool": "claude", "model": "fixture-own", "effort": "max"})
        # the model cleared and an effort kept: its own model at that effort
        self.call("POST", "/api/v1/driver", {"thread": tid, "model": "fixture-set"})
        self.claim(model="fixture-set-1", effort="high", set_ts=chat.driver_setting({"thread": tid})["ts"])
        run_wb("driver", "--thread", tid, "--model", "", "--effort", "low")
        self.assertEqual(chat.driver_view({"thread": tid}), {"tool": "claude", "model": None, "effort": "low"})
        self.assertEqual(self.call("GET", "/api/v1/health")[1]["driver"], {"tool": "claude", "effort": "low"})
        # headless turns: Claude's and OpenCode's off the service go back to their own, a service
        # session wb switched to its `back` (back's variant, else an effort set since: the driver's
        # ninth review, 2026-12-05, where it read as staying on the set model), one never switched keeps it
        for driver, host, back, want in (("claude", None, None, None), ("opencode", None, None, None),
                                         ("opencode", "service", None, ("prov/set", "high")),
                                         ("opencode", "service", "prov/back#low", ("prov/back", "low"))):
            hl = chat.thread_register(driver, f"ses_hl{driver}{host}{bool(back)}", self.proc(), cwd=self.app)[0]
            log = headless.thread_dir(hl) / "turns.jsonl"
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_text(json.dumps({"outcome": "ran", "model": "prov/set", "effort": "high", "set_ts": 5,
                                       **({"host": host} if host else {}), **({"back": back} if back else {})}) + "\n")
            got = chat.driver_view({"thread": hl})
            self.assertEqual((got["model"], got["effort"]) if want else got["model"], want, (driver, host, back))
            if back:  # an effort set after the clear goes on back's model, as the next service turn puts it
                now = store.now()
                store.write_json(chat.chat_dir() / chat.DRIVER_FILE, {"threads": {hl: {
                    "model": None, "effort": "max", "ts": now, "cleared": now, "by": "user"}}, "sessions": {}})
                self.assertEqual(chat.driver_view({"thread": hl})["model"], "prov/back")
                self.assertEqual(chat.driver_view({"thread": hl})["effort"], "max")

    def test_an_effort_sent_with_a_model_clear_is_checked_on_the_model_the_next_turn_runs(self):
        # the driver's tenth review, 2026-12-05: it was checked on the cleared model, so an effort only
        # the model the session goes back to has was refused, and one only the cleared model had was
        # taken, then refused by OpenCode at the turn: the clear never carried out
        levels = {"prov/set": ["max"], "prov/back": ["fast"], "prov/own": ["deep"]}
        for host, back, ok, bad in (("service", "prov/back#low", "fast", "max"), (None, None, "deep", "max")):
            hl = chat.thread_register("opencode", f"ses_clr{host}", self.proc(), cwd=self.app)[0]
            log = headless.thread_dir(hl) / "turns.jsonl"
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_text(json.dumps({"outcome": "ran", "model": "prov/set", "set_ts": 5,
                                       **({"host": host} if host else {}), **({"back": back} if back else {})}) + "\n")
            with mock.patch.object(chat, "driver_variants", side_effect=lambda m: levels.get((m or "").split("#")[0])), \
                    mock.patch.object(headless, "opencode_model", return_value="prov/own"):
                for effort in (bad, ok):
                    store.write_json(chat.chat_dir() / chat.DRIVER_FILE, {"threads": {hl: {
                        "model": "prov/set", "effort": None, "ts": 5, "by": "user"}}, "sessions": {}})
                    if effort == bad:
                        with self.assertRaises(chat.RouteRefused) as no:
                            chat.driver_set({"thread": hl}, model="", effort=bad)
                        self.assertEqual(no.exception.code, "bad_effort", host)
                    else:
                        view = chat.driver_set({"thread": hl}, model="", effort=ok)
                        self.assertEqual(view["effort"], ok, host)
                        if back:
                            self.assertEqual(view["model"], "prov/back")

    def test_an_effort_alone_after_a_refusal_is_checked_on_the_set_model_the_next_turn_tries_again(self):
        # the driver's eleventh review, 2026-12-05: it was checked on the model the host ran in place of
        # the refused one, while the setting it wrote (a new ts) tried the set model again at that effort:
        # an effort only the set model had was refused, one only the other had taken, then refused by
        # OpenCode at the turn; GET's efforts listed the other's too
        levels = {"prov/x": ["high"], "prov/prev": ["pv"]}
        tid = chat.thread_register("opencode", "ses_refx", self.proc(), cwd=self.app)[0]
        store.write_json(chat.chat_dir() / chat.DRIVER_FILE, {"threads": {tid: {
            "model": "prov/x", "effort": None, "ts": 5, "by": "user"}}, "sessions": {}})
        chat.driver_report(tid, "prov/prev", "pv", set_ts=5, refused="prov/x")
        with mock.patch.object(chat, "driver_variants", side_effect=lambda m: levels.get((m or "").split("#")[0])):
            self.assertEqual(chat.driver_view({"thread": tid})["model"], "prov/prev")
            self.assertEqual(chat.driver_choices({"thread": tid})["efforts"], ["high"])
            with self.assertRaises(chat.RouteRefused) as no:
                chat.driver_set({"thread": tid}, effort="pv")
            self.assertEqual(no.exception.code, "bad_effort")
            self.assertEqual(chat.driver_set({"thread": tid}, effort="high"),
                             {"tool": "opencode", "model": "prov/x", "effort": "high"})

    def test_a_hosts_report_older_than_wbs_newest_turn_in_the_thread_is_not_what_get_reads(self):
        # the driver's eighteenth review, 2026-12-06: an OpenCode plugin still holding a conversation wb
        # had taken back read wb's own service switch as a /models pick and reported it to driver-ran.json,
        # which was read ahead of wb's newer turns: GET said a model the next service turn switched away from
        tid = chat.thread_register("opencode", "ses_back", self.proc(), cwd=self.app)[0]
        now = store.now()
        store.write_json(chat.chat_dir() / chat.DRIVER_RAN, {tid: {
            "model": "prov/pick", "set_ts": 5, "refused": "prov/set", "ts": now - 60}})
        log = headless.thread_dir(tid) / "turns.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(json.dumps({"outcome": "ran", "model": "prov/set", "set_ts": 5, "host": "service",
                                   "back": "prov/back", "ts": now - 30, "end": now - 20}) + "\n")
        code, got = self.call("GET", f"/api/v1/driver?thread={tid}")
        self.assertEqual((code, got["driver"]["model"]), (200, "prov/back"))
        # a host's report after that turn is read, even one saying what the old row said
        chat.driver_report(tid, "prov/pick", None, set_ts=5, refused="prov/set")
        self.assertEqual(chat.driver_view({"thread": tid})["model"], "prov/pick")

    def test_an_effort_alone_after_a_model_clear_off_the_service_is_checked_on_the_model_the_turn_runs(self):
        # the driver's eleventh review, 2026-12-05: a headless OpenCode conversation off its service goes
        # back to opencode_model() once the model is cleared, yet an effort sent after the clear was
        # refused no_effort ("set a model first") and GET's efforts were null
        levels = {"prov/set": ["max"], "prov/own": ["deep"]}
        hl = chat.thread_register("opencode", "ses_clroff", self.proc(), cwd=self.app)[0]
        log = headless.thread_dir(hl) / "turns.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(json.dumps({"outcome": "ran", "model": "prov/set", "set_ts": 5}) + "\n")
        store.write_json(chat.chat_dir() / chat.DRIVER_FILE, {"threads": {hl: {
            "model": "prov/set", "effort": None, "ts": 5, "by": "user"}}, "sessions": {}})
        with mock.patch.object(chat, "driver_variants", side_effect=lambda m: levels.get((m or "").split("#")[0])), \
                mock.patch.object(headless, "opencode_model", return_value="prov/own"):
            chat.driver_set({"thread": hl}, model="")
            self.assertEqual(chat.driver_choices({"thread": hl})["efforts"], ["deep"])
            with self.assertRaises(chat.RouteRefused) as no:
                chat.driver_set({"thread": hl}, effort="max")
            self.assertEqual(no.exception.code, "bad_effort")
            self.assertEqual(chat.driver_set({"thread": hl}, effort="deep")["effort"], "deep")

    def test_a_setting_for_a_conversation_not_on_the_roster_yet_is_409_not_registered_and_writes_nothing(self):
        # the driver's fourteenth review, 2026-12-05: a setting kept by listener key (no thread on the
        # roster yet) reached the next conversation of the same process, came back from under a
        # clear's tombstone a day later, and was read by a mod no longer listening: settings live
        # only on a registered conversation's thread row
        claude, events = self.proc(), self.proc()
        store.write_json(chat.chat_dir() / "listener.json", {
            "session": "key-1", "pid": events, "parent": claude, "cwd": self.app, "ts": store.now(),
            "driver": {"tool": "claude", "model": "fixture-own", "effort": "medium"}})
        for body in ({"model": "fixture-b"}, {"repo": self.app, "effort": "low"}):
            code, got = self.call("POST", "/api/v1/driver", body)
            self.assertEqual((code, got["code"], got["error"]), (409, "not_registered", chat.DRIVER_NOT_REGISTERED), body)
        self.assertFalse((chat.chat_dir() / chat.DRIVER_FILE).exists())          # nothing written
        # GET: the host's report, no thread
        code, got = self.call("GET", "/api/v1/driver")
        self.assertEqual((code, got["thread"], got["driver"]),
                         (200, None, {"tool": "claude", "model": "fixture-own", "effort": "medium"}))
        self.assertEqual(self.call("GET", "/api/v1/health")[1]["driver"]["model"], "fixture-own")
        # a target worked out before the registration and set after it: still refused, by its target
        target = chat.interrupt_target()
        tid = chat.thread_register("claude", "s-app", claude, events=events, cwd=self.app)[0]
        with self.assertRaises(chat.RouteRefused) as no:
            chat.driver_set(target, model="fixture-b")
        self.assertEqual((no.exception.status, no.exception.code), (409, "not_registered"))
        self.assertEqual(chat.driver_doc(), {"threads": {}})
        code, got = self.call("POST", "/api/v1/driver", {"model": "fixture-b"})   # registered: set
        self.assertEqual((code, got["thread"]), (200, tid))
        self.assertEqual(list(chat.driver_doc()["threads"]), [tid])

    def test_wb_driver_from_a_stood_by_conversations_own_shell_is_not_registered_and_its_row_never_shown(self):
        # the driver's nineteenth review, 2026-12-06: a Claude Code session out of workbench mode (its
        # thread stood by, the mod reading no row) took `wb driver --model` from its own Bash, said
        # "from the next turn" and wrote a row nothing applies; the show read that row as its driver
        claude, events = self.proc(), self.proc()
        tid = chat.thread_register("claude", "s-own", claude, events=events, cwd=self.app)[0]
        chat.driver_set({"thread": tid}, model="fixture-a")
        env = {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "s-own", "CLAUDE_PID": "", "OPENCODE_SESSION_ID": ""}
        with mock.patch.dict(os.environ, env):
            self.assertIn("Model: fixture-a", run_wb("driver"))               # on: its row
            self.assertEqual(chat.thread_mark("standby", "claude", "s-own", claude), tid)
            self.assertEqual(chat.thread_record(tid)["state"], "standby")
            before = (chat.chat_dir() / chat.DRIVER_FILE).read_bytes()
            err = io.StringIO()
            with self.assertRaises(SystemExit) as out, mock.patch("sys.stderr", err):
                run_wb("driver", "--model", "fixture-x")
            self.assertEqual((out.exception.code, err.getvalue().strip()), (1, f"wb: wb driver: {chat.DRIVER_NOT_REGISTERED}"))
            self.assertEqual((chat.chat_dir() / chat.DRIVER_FILE).read_bytes(), before)   # nothing written
            self.assertEqual(run_wb("driver").strip(), "driver: Claude Code (fixed)")   # never the stood-by row

    def test_a_headless_conversations_shell_sets_only_its_own_conversations_model(self):
        # the driver's twentieth review, 2026-12-06: a headless turn's shell (CLAUDECODE, no WB_TASK)
        # ran `wb driver --thread <the user's conversation> --model`, and with no token's record
        # interrupt_target checked no scope: another agent's words set any conversation's model
        other = self.listening(model="fixture-a")
        claude, events = self.proc(), self.proc()
        own = chat.thread_register("claude", "s-own", claude, events=events, cwd=self.app)[0]
        chat.driver_set({"thread": other}, model="fixture-b")
        env = {"CLAUDECODE": "1", "WB_HEADLESS": own, "CLAUDE_CODE_SESSION_ID": "s-own", "CLAUDE_PID": "",
               "OPENCODE_SESSION_ID": ""}
        refused = "wb: " + cli.USER_DECIDES.format(who=f"a headless conversation ({own})",
                                                   what="setting another conversation's model", command="wb driver")
        with mock.patch.dict(os.environ, env):
            before = (chat.chat_dir() / chat.DRIVER_FILE).read_bytes()
            for argv in (("--model", "fixture-x"), ("--effort", "max"), ("--model", "")):
                err = io.StringIO()
                with self.assertRaises(SystemExit) as out, mock.patch("sys.stderr", err):
                    run_wb("driver", "--thread", other, *argv)
                self.assertEqual((out.exception.code, err.getvalue().strip()), (1, refused), argv)
                self.assertEqual((chat.chat_dir() / chat.DRIVER_FILE).read_bytes(), before)   # nothing written
            self.assertTrue(run_wb("driver", "--thread", other).startswith(f"{other}: Model: fixture-b"))  # shown
            self.assertEqual(run_wb("driver", "--model", "fixture-own").strip(), f"{own}: Model: fixture-own, from the next turn")
            self.assertEqual(run_wb("driver", "--thread", own, "--effort", "high").strip(),
                             f"{own}: Model: fixture-own · effort: high, from the next turn")
        self.assertEqual(chat.driver_doc()["threads"][other]["model"], "fixture-b")

    def test_while_a_mods_events_restart_get_names_the_setting_it_runs_and_post_is_409(self):
        # the driver's fourteenth review, 2026-12-05: a restarted `wb events` leaves the thread not live
        # while the mod still holds it and runs its row; the target is the listener key: GET names the
        # setting it runs while it is still a row (the sixteenth, 2026-12-05: the listener's own
        # thread's row, as when it is live), and says the session's own once that row is cleared
        claude, old = self.proc(), subprocess.Popen(["sleep", "300"])
        tid = chat.thread_register("claude", "s-app", claude, events=old.pid, cwd=self.app)[0]
        old.kill()
        old.wait()
        store.write_json(chat.chat_dir() / chat.DRIVER_FILE, {"threads": {tid: {
            "model": "fixture-a", "effort": None, "ts": 5, "by": "user"}}})
        store.write_json(chat.chat_dir() / "listener.json", {
            "session": "key-1", "pid": self.proc(), "parent": claude, "cwd": self.app, "ts": store.now(),
            "driver": {"tool": "claude", "model": "fixture-a-1", "effort": "high", "set_ts": 5}})
        self.assertEqual(chat.interrupt_target(), {"thread": None, "session": "key-1"})
        code, got = self.call("GET", "/api/v1/driver")
        self.assertEqual((code, got["thread"], got["driver"]), (200, None, {"tool": "claude", "model": "fixture-a", "effort": "high"}))
        self.assertEqual(chat.driver_view({"thread": tid}), got["driver"])          # as when it is live
        self.assertEqual(self.call("GET", "/api/v1/health")[1]["driver"]["model"], "fixture-a")
        self.assertEqual(self.call("POST", "/api/v1/driver", {"model": "fixture-b"})[1]["code"], "not_registered")
        chat.driver_set({"thread": tid}, model="")                              # cleared by thread
        self.assertEqual(self.call("GET", "/api/v1/driver")[1]["driver"]["model"], None)
        self.assertEqual(self.call("GET", "/api/v1/health")[1]["driver"], {"tool": "claude"})

    def test_while_a_mods_events_restart_a_setting_replaced_since_its_step_reads_as_the_replaced_row(self):
        # the driver's fifteenth review, 2026-12-05: the claim names the row its last step ran (ts 5),
        # a POST by thread replaced it (ts 10), then `wb events` restarted: no row holds ts 5, and GET
        # and health said the session's own default while the mod runs the replaced row's model.
        # The driver's sixteenth review, 2026-12-05: they then said the claim's fixture-a-1/high, the
        # step before; the mod's readDriver reads its thread's row, so GET reads that row too
        claude, old = self.proc(), subprocess.Popen(["sleep", "300"])
        tid = chat.thread_register("claude", "s-app", claude, events=old.pid, cwd=self.app)[0]
        old.kill()
        old.wait()
        store.write_json(chat.chat_dir() / chat.DRIVER_FILE, {"threads": {tid: {
            "model": "fixture-b", "effort": None, "ts": 10, "by": "user"}}})
        store.write_json(chat.chat_dir() / "listener.json", {
            "session": "key-1", "pid": self.proc(), "parent": claude, "cwd": self.app, "ts": store.now(),
            "driver": {"tool": "claude", "model": "fixture-a-1", "effort": "high", "set_ts": 5}})
        self.assertEqual(chat.interrupt_target(), {"thread": None, "session": "key-1"})
        code, got = self.call("GET", "/api/v1/driver")
        self.assertEqual((code, got["thread"], got["driver"]), (200, None, {"tool": "claude", "model": "fixture-b", "effort": None}))
        self.assertEqual(self.call("GET", "/api/v1/health")[1]["driver"], {"tool": "claude", "model": "fixture-b"})
        self.assertEqual(chat.driver_view(chat.interrupt_target()), got["driver"])   # the stream's `event: driver`
        self.assertEqual(self.call("POST", "/api/v1/driver", {"model": "fixture-c"})[1]["code"], "not_registered")
        self.assertEqual(chat.driver_setting({"thread": tid})["model"], "fixture-b")   # read, never written
        chat.driver_set({"thread": tid}, model="")                              # now cleared
        self.assertEqual(self.call("GET", "/api/v1/driver")[1]["driver"], {"tool": "claude", "model": None, "effort": None})
        self.assertEqual(self.call("GET", "/api/v1/health")[1]["driver"], {"tool": "claude"})

    def test_the_not_registered_line_says_when_a_conversation_registers(self):
        # the driver's fifteenth review, 2026-12-05: outside workbench mode or with the chat off a
        # conversation never registers, and "set it again once it has" sent it to retry forever
        line = chat.DRIVER_NOT_REGISTERED
        self.assertIn("workbench mode with the web chat on", line)
        self.assertNotIn("once it has", line)

    def test_an_older_files_listener_key_rows_are_never_read(self):
        # the driver's fourteenth review, 2026-12-05: driver.json's `sessions` is gone; one an older wb
        # wrote is ignored, never read as a conversation's setting, and goes at the next write
        tid = self.listening(model="fixture-own")
        store.write_json(chat.chat_dir() / chat.DRIVER_FILE, {"threads": {}, "sessions": {"key-1": {
            "model": "fixture-old", "effort": "high", "ts": store.now(), "by": "user"}}})
        self.assertEqual(chat.driver_setting({"thread": tid}), {})
        self.assertEqual(chat.driver_view({"thread": tid})["model"], "fixture-own")
        chat.driver_set({"thread": tid}, effort="low")
        self.assertEqual(set(store.read_json(chat.chat_dir() / chat.DRIVER_FILE, None)), {"threads"})

    def test_an_agent_tokens_setting_never_reaches_another_tokens_conversation_not_live_yet(self):
        # the driver's thirteenth review, 2026-12-05: a conversation wb runs in tmux for another token,
        # its `wb events` restarted and not registered again (not live, still listening), took an agent's
        # setting by key. The fourteenth, 2026-12-05: a target by key is never written at all
        claude, old = self.proc(), subprocess.Popen(["sleep", "300"])
        tid = chat.thread_register("claude", "s-x", claude, events=old.pid, cwd=self.app)[0]
        old.kill()
        old.wait()
        store.write_json(chat.chat_dir() / "listener.json", {
            "session": "key-x", "pid": self.proc(), "parent": claude, "cwd": self.app, "ts": store.now()})
        theirs = {"threads": {tid: {"model": "fixture-theirs", "effort": None, "ts": store.now(), "by": "user"}}}
        store.write_json(chat.chat_dir() / chat.DRIVER_FILE, theirs)
        tok = chat.agent_add("hermes")
        with mock.patch.object(headless, "tmux_hosted", lambda t: "wb-1" if t and t.get("thread") == tid else ""):
            for body in ({"model": "fixture-mine"}, {"repo": self.app, "model": "fixture-mine"}):
                code, got = self.call("POST", "/api/v1/driver", body, tok)
                self.assertEqual((code, got.get("code")), (404, "no_thread"), body)
            self.assertEqual(self.call("GET", "/api/v1/driver", tok=tok)[0], 404)
            # a target by key that reached it anyway (the claim's thread unseen when it was worked out)
            with self.assertRaises(chat.RouteRefused) as no:
                chat.driver_set({"thread": None, "session": "key-x"}, model="fixture-mine", by="agent:hermes")
            self.assertEqual(no.exception.code, "not_registered")
            self.assertEqual((chat.driver_doc(), self.said(tid)), (theirs, []))

    def test_an_effort_set_after_a_model_clear_reads_the_sessions_own_model_not_the_cleared_one(self):
        # the driver's fourth review, 2026-12-05: the clear popped the row with its `was`, and an
        # effort set before the next turn read the claim of a step on the cleared model again
        tid = self.listening(model="fixture-own", effort="medium")
        self.call("POST", "/api/v1/driver", {"thread": tid, "model": "fixture-set"})
        self.claim(model="fixture-set-1", effort="high", set_ts=chat.driver_setting({"thread": tid})["ts"])
        run_wb("driver", "--thread", tid, "--model", "")
        self.assertNotIn(tid, chat.driver_doc()["threads"])
        code, got = self.call("POST", "/api/v1/driver", {"thread": tid, "effort": "low"})
        self.assertEqual((code, got["driver"]), (200, {"tool": "claude", "model": None, "effort": "low"}))
        self.assertEqual(self.said(tid)[-1], "Model: its own default · effort: low, from the next turn (by you)")
        self.assertEqual(self.call("GET", "/api/v1/health")[1]["driver"], {"tool": "claude", "effort": "low"})
        self.claim(model="fixture-own", effort="low", set_ts=chat.driver_setting({"thread": tid})["ts"])
        self.assertEqual(chat.driver_view({"thread": tid}), {"tool": "claude", "model": "fixture-own", "effort": "low"})

    def test_a_driver_request_naming_both_repo_and_thread_is_refused_in_the_drivers_words(self):
        # the driver's fourth review, 2026-12-05: it was refused as "an interrupt names repo or
        # thread, not both", which the commander showed to a client that only set a model
        tid = self.listening()
        for code, got in (self.call("GET", f"/api/v1/driver?repo={self.app}&thread={tid}"),
                          self.call("POST", "/api/v1/driver", {"repo": self.app, "thread": tid, "model": "m"})):
            self.assertEqual((code, got["error"]), (400, "name the conversation by repo or by thread, not both"))
        self.assertEqual(chat.driver_doc()["threads"], {})

    def test_an_opencode_beat_keeps_the_refused_model_beside_what_the_session_runs(self):
        # the driver's second review, 2026-12-05: write_beat dropped `refused`, so wb went on
        # reporting the model OpenCode had refused and reverted
        from workbench import driver
        driver.write_beat({"pid": ME, "ts": time.time(), "sessions": {
            "ses_r": {"model": "prov/a", "set_ts": 5, "refused": "prov/typo"},
            "ses_s": {"model": "prov/a", "refused": "prov/typo"}}})                # no set_ts: no refusal kept
        got = store.beat_of(ME)["sessions"]
        self.assertEqual((got["ses_r"].get("refused"), got["ses_r"].get("set_ts")), ("prov/typo", 5))
        self.assertNotIn("refused", got["ses_s"])

    def test_a_headless_opencode_turn_is_judged_on_the_model_its_setting_runs(self):
        # the driver's second review, 2026-12-05: unavailable() judged opencode_model() alone, so a
        # GPU model set for a headless conversation ran as a second orchestrator outside any lease,
        # and an API model set over an unnamed or local pin was refused
        with mock.patch.object(headless, "unavailable", return_value=""):  # CI has no claude on PATH
            t = headless.open_thread(self.app, "hermes", {"driver": "claude", "dispatch": True})
        t = {**t, "driver": "opencode", "thread": "opencode:ses_x", "session": "ses_x"}
        def turn(pin, setting):
            store.write_json(chat.chat_dir() / chat.DRIVER_FILE, {"threads": {
                t["thread"]: {"model": setting, "effort": None, "ts": 1, "by": "user"}}, "sessions": {}})
            done = subprocess.CompletedProcess([], 0, "", "")
            with mock.patch.object(headless.schedule, "_opencode_bin", return_value=["opencode"]), \
                    mock.patch.object(headless, "opencode_model", return_value=pin), \
                    mock.patch.object(models, "gpu_side", side_effect=lambda m: m.startswith("gpu/")), \
                    mock.patch.object(headless, "on_service", return_value=False), \
                    mock.patch.object(headless, "_run", return_value=done) as run:
                row = headless.turn(t, [{"id": "m-none", "from": "user", "text": "status?"}])
            return row, [c.args[1] for c in run.call_args_list]
        row, ran = turn("api/remote-1", "gpu/local-1")
        self.assertIn("gpu/local-1 is local", row.get("why", ""))
        self.assertEqual(ran, [])
        for pin in ("", "gpu/local-2"):
            row, ran = turn(pin, "api/remote-2")
            self.assertEqual(row.get("exit"), 0)                                 # it ran
            self.assertIn("api/remote-2", ran[0][ran[0].index("-m") + 1])

    def test_a_headless_turn_carries_the_setting_in_its_argv(self):
        t = {"thread": "claude:s-h", "driver": "claude", "session": "s-h"}
        self.assertEqual(headless.driver_args(t, ""), ([], {}, ""))              # nothing set: as before
        store.write_json(chat.chat_dir() / chat.DRIVER_FILE, {"threads": {
            "claude:s-h": {"model": "fixture-b", "effort": "high", "ts": 1, "by": "user"},
            "opencode:ses_h": {"model": None, "effort": "deep", "ts": 1, "by": "user"}}, "sessions": {}})
        with mock.patch.object(headless, "_claude_has_effort", return_value=True):   # the variable too: tenth review
            self.assertEqual(headless.driver_args(t, ""),
                             (["--model", "fixture-b", "--effort", "high"], {headless.EFFORT_ENV: "high"}, ""))
        with mock.patch.object(headless, "_claude_has_effort", return_value=False):   # an older claude reads the variable
            self.assertEqual(headless.driver_args(t, ""), (["--model", "fixture-b"], {headless.EFFORT_ENV: "high"}, ""))
        oc = {"thread": "opencode:ses_h", "driver": "opencode", "session": "ses_h"}
        self.assertEqual(headless.driver_args(oc, "p/m1#fast"), ([], {}, "p/m1#deep"))  # the effort on its own model

    def test_a_headless_claude_turn_runs_at_the_set_effort_over_an_inherited_effort_level(self):
        # the driver's tenth review, 2026-12-05: a CLAUDE_CODE_EFFORT_LEVEL the chat server inherited
        # reached the child and outranks --effort in claude, while the row and GET said the setting's
        t = {"thread": "claude:s-e", "driver": "claude", "session": "s-e"}
        store.write_json(chat.chat_dir() / chat.DRIVER_FILE, {"threads": {
            "claude:s-e": {"model": None, "effort": "max", "ts": 1, "by": "user"}}, "sessions": {}})
        done = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.dict(os.environ, {headless.EFFORT_ENV: "low"}), \
                mock.patch.object(headless, "_claude_has_effort", return_value=True), \
                mock.patch.object(headless, "unavailable", return_value=""), \
                mock.patch.object(headless, "_run", return_value=done) as run:
            row = headless.turn(t, [{"id": "m-eff", "from": "user", "text": "status?"}])
        argv, child = run.call_args.args[1], run.call_args.args[2]
        self.assertEqual(argv[argv.index("--effort") + 1], "max")
        self.assertEqual(child[headless.EFFORT_ENV], "max")
        self.assertEqual(row.get("effort"), "max")

    def test_a_service_turn_runs_on_a_model_set_while_it_waited_on_the_users_turn_with_that_settings_ts(self):
        # the driver's twenty-second review, 2026-12-06: the model was worked out before _service_hold
        # and the setting read after it, so a model set during the wait switched the session to the
        # routes pin while its row said the new setting's ts, and every read said the set model ran
        tid = "opencode:ses_hold"
        t = {"thread": tid, "driver": "opencode", "session": "ses_hold", "repo": self.app}
        f = chat.chat_dir() / chat.DRIVER_FILE

        def hold(sid):  # the user's own turn runs; the commander sets a model meanwhile
            store.write_json(f, {"threads": {tid: {"model": "deepx/set", "effort": None, "ts": 7, "by": "user"}},
                                 "sessions": {}})
            return 1
        svc = mock.Mock(return_value={})
        with mock.patch.object(headless, "_svc", svc), \
                mock.patch.object(headless, "_service_hold", side_effect=hold), \
                mock.patch.object(headless, "opencode_model", return_value="deepx/pin"), \
                mock.patch.object(headless, "turns", return_value=[{"host": "service", "model": "deepx/users"}]), \
                mock.patch.object(headless, "_unlisted", return_value=False), \
                mock.patch.object(headless, "unavailable", return_value=""), \
                mock.patch.object(headless, "_session_model", return_value="deepx/users"), \
                mock.patch.object(headless, "_service_wait", return_value={"outcome": "ran"}), \
                mock.patch.object(headless, "_ServiceAsks"), mock.patch.object(headless, "_mark"):
            got = headless._service_turn(t, "status?", True, "deepx/pin")   # turn() read no setting: the pin
        switched = [c.args[1]["model"] for c in svc.call_args_list if c.args[0] == "session.switchModel"]
        self.assertEqual(switched, [headless._model_ref("deepx/set")])          # never the pin
        self.assertEqual((got["model"], got["set_ts"]), ("deepx/set", 7))

    def test_a_setting_changed_mid_turn_start_never_splits_a_headless_turns_argv_from_its_set_ts(self):
        # the driver's twenty-second review, 2026-12-06: turn() read the setting twice, so a POST
        # between driver_args and set_ts ran model A with B's ts, and GET reported B as having run
        t = {"thread": "claude:s-two", "driver": "claude", "session": "s-two"}
        f = chat.chat_dir() / chat.DRIVER_FILE
        store.write_json(f, {"threads": {"claude:s-two": {"model": "fixture-a", "effort": None, "ts": 1, "by": "user"}},
                             "sessions": {}})
        real = headless.driver_args

        def args_then_post(*a, **k):
            out = real(*a, **k)
            store.write_json(f, {"threads": {"claude:s-two": {"model": "fixture-b", "effort": None, "ts": 2,
                                                              "by": "user"}}, "sessions": {}})
            return out
        done = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.object(headless, "driver_args", side_effect=args_then_post), \
                mock.patch.object(headless, "unavailable", return_value=""), \
                mock.patch.object(headless, "_run", return_value=done) as run:
            row = headless.turn(t, [{"id": "m-two", "from": "user", "text": "status?"}])
        argv = run.call_args.args[1]
        self.assertEqual(argv[argv.index("--model") + 1], "fixture-a")
        self.assertEqual((row.get("model"), row.get("set_ts")), ("fixture-a", 1))

    def test_the_claude_help_decides_between_the_effort_flag_and_its_variable(self):
        d = Path(self.tmp.name) / "bin"
        d.mkdir()
        for name, says in (("new", "  --effort <level>  Effort level"), ("old", "  --model <model>")):
            (d / name).write_text(f"#!/bin/sh\necho '{says}'\n")
            (d / name).chmod(0o755)
        self.assertTrue(headless._claude_has_effort(str(d / "new")))
        self.assertFalse(headless._claude_has_effort(str(d / "old")))

    def test_a_driver_note_set_mid_turn_still_lets_that_turns_answer_be_mirrored(self):
        # the driver's fifth review, 2026-12-05: mirror() read the note as the turn's own answer
        # and kept the real one off the page, the phone and the commander
        chat.set_mirror(True)
        tid = self.listening(model="fixture-a")
        chat.send("fix the parser", "user", thread=tid)                                # the turn's request
        after = (chat.chat_dir() / "messages.jsonl").stat().st_size
        self.call("POST", "/api/v1/driver", {"thread": tid, "model": "fixture-b"})   # mid-turn, by thread
        got = chat.mirror("The real answer.", after, turn="t1", thread=tid)
        self.assertIsInstance(got, dict)
        self.assertEqual((got["text"], got["thread"]), ("The real answer.", tid))
        after = (chat.chat_dir() / "messages.jsonl").stat().st_size
        chat.send("my own reply", "claude", thread=tid)                                # a real one still counts
        self.assertEqual(chat.mirror("Again.", after, turn="t2", thread=tid), "replied")

    def test_setting_an_idle_conversations_model_doesnt_make_it_the_one_a_send_by_repo_takes(self):
        # the driver's fifth review, 2026-12-05: the note made the idle conversation the newest,
        # and the next send or Stop by repo went there instead of the one the user works in
        idle = self.live("s-idle", self.app)
        with mock.patch.object(store, "now", lambda: time.time() + 5):
            chat.send("idle's last word", "claude", thread=idle)
        busy = self.live("s-busy", self.app)
        with mock.patch.object(store, "now", lambda: time.time() + 10):
            chat.send("working on it", "claude", thread=busy)
        self.assertEqual(chat.route(self.app)["thread"], busy)
        with mock.patch.object(store, "now", lambda: time.time() + 20):
            chat.driver_set({"thread": idle}, model="fixture-b")
        self.assertEqual(self.said(idle)[-1], "Model: fixture-b, from the next turn (by you)")
        self.assertEqual(chat.route(self.app)["thread"], busy)
        with mock.patch.object(store, "now", lambda: time.time() + 30):               # its own word still counts
            chat.send("back to it", "claude", thread=idle)
        self.assertEqual(chat.route(self.app)["thread"], idle)

    def test_a_run_of_driver_notes_never_hides_the_busy_conversations_last_message(self):
        # the driver's twenty-fourth review, 2026-12-06: _active_at looked back 20 rows for one that
        # wasn't a note; ten /model plus /effort pairs left none, the busy conversation read as its
        # registration, and a send, a Stop or the next setting by repo went to the idle one
        busy = self.live("s-busy", self.app)
        idle = self.live("s-idle", self.app)
        with mock.patch.object(store, "now", lambda: time.time() + 5):
            chat.send("idle's last word", "claude", thread=idle)
        with mock.patch.object(store, "now", lambda: time.time() + 10):
            chat.send("working on it", "claude", thread=busy)
        with mock.patch.object(store, "now", lambda: time.time() + 20):
            for i in range(13):
                chat.driver_set({"thread": busy}, model=f"fixture-{i}", effort="high")
                chat.driver_set({"thread": busy}, effort="low")
        self.assertGreater(sum(1 for r in chat.thread_rows(busy, 100) if r.get("note")), 20)
        self.assertEqual(chat.route(self.app)["thread"], busy)
        self.assertEqual(chat.interrupt_target(self.app)["thread"], busy)
        # an index from a wb before `active` (its key, and a map it carried along without adding
        # to), or one without the map, is rebuilt, never read as no activity
        f = chat.chat_dir() / chat.OFFSETS
        idx = json.loads(f.read_text())
        for old in ({**idx, "key": idx["key"][:2], "active": {}}, {k: v for k, v in idx.items() if k != "active"}):
            f.write_text(json.dumps(old))
            self.assertEqual(chat.interrupt_target(self.app)["thread"], busy)
            self.assertEqual(json.loads(f.read_text()), idx)

    def test_a_projects_history_offers_each_driver_only_the_models_set_on_that_driver(self):
        # the driver's twenty-fourth review, 2026-12-06: one list per project offered the OpenCode
        # conversation a Claude alias (POST then refused it, 400 bad_model) and the Claude one a
        # provider/id its engine couldn't run; a flat list from before names no driver
        cc = self.live("s-cc", self.app)
        oc = chat.thread_register("opencode", "ses_hist", self.proc(), cwd=self.app)[0]
        hist = chat.chat_dir() / chat.DRIVER_HISTORY
        repo = chat.driver_repo({"thread": cc}, None)
        hist.write_text(json.dumps({repo: ["fixture-old"]}))
        ids = lambda tid: [(m["id"], m["source"]) for m in chat.driver_choices({"thread": tid})["models"]]  # noqa: E731
        with mock.patch.object(chat, "_catalog", return_value=[]), \
                mock.patch.object(chat, "driver_variants", return_value=None):
            self.assertEqual(ids(oc), [])                                      # the flat list: neither's
            for tid, model in ((cc, "fixture-cc"), (oc, "prov/oc"), (cc, "fixture-cc2"), (oc, "prov/oc2")):
                chat.driver_set({"thread": tid}, model=model)
            self.assertEqual(ids(cc), [("fixture-cc2", "current"), ("fixture-cc", "history")])
            self.assertEqual(ids(oc), [("prov/oc2", "current"), ("prov/oc", "history")])
        self.assertEqual(json.loads(hist.read_text()),
                         {repo: {"claude": ["fixture-cc2", "fixture-cc"], "opencode": ["prov/oc2", "prov/oc"]}})

    def test_agents_may_read_and_set_it_and_the_connect_page_names_both_routes(self):
        self.assertTrue(chat.agent_may("GET", "/api/driver") and chat.agent_may("POST", "/api/driver"))
        rows = {(r["method"], r["path"]): r for r in chat.route_table()}
        self.assertEqual(rows[("POST", "/api/v1/driver")]["says"], "set the model or effort its next turn runs on")
        self.assertTrue(rows[("GET", "/api/v1/driver")]["agent"])
        self.assertTrue(chat.connect_blocks("http://localhost:1", "m", "s")["driver_curl"].count("/api/v1/driver") == 3)

    @unittest.skipUnless(shutil.which("curl"), "no curl here")
    def test_the_connect_pages_three_requests_run_from_the_project_against_this_server(self):
        # the driver's ninth review, 2026-12-05: pasted as the page hands it out, the block set a Claude
        # Code conversation's model to the literal MODEL, said it there and kept it in the history
        tid = self.listening(model="fixture-a")
        tf = Path(self.tmp.name) / "hermes.token"
        tf.write_text(chat.agent_add("hermes", as_user=True) + "\n")
        served = chat.connect_blocks(f"http://localhost:{self.port}", "m", "s")["driver_curl"]
        env = {"PATH": os.environ.get("PATH", ""), "HOME": self.tmp.name, "WORKBENCH_TOKEN_FILE": str(tf), "PWD": self.app}
        run = lambda block: [json.loads(subprocess.run(["sh", "-c", line], env=env, cwd=self.app, capture_output=True,  # noqa: E731
                                                       text=True, timeout=60, check=True).stdout) for line in block.splitlines()]
        said = self.said(tid)
        got = run(served)                                                      # as pasted: read, and both refused
        self.assertEqual((got[0]["thread"], got[1]["code"], got[2]["code"]), (tid, "bad_model", "bad_effort"))
        self.assertIn("placeholder", got[1]["error"])
        self.assertEqual((chat.driver_doc()["threads"], self.said(tid)), ({}, said))
        self.assertFalse((chat.chat_dir() / chat.DRIVER_HISTORY).exists())
        got = run(served.replace("<model>", "fixture-b").replace("<effort>", "high"))
        self.assertEqual([g["thread"] for g in got], [tid] * 3)
        self.assertEqual(got[2]["driver"], {"tool": "claude", "model": "fixture-b", "effort": "high"})
        self.assertEqual(self.said(tid)[-1], "Model: fixture-b · effort: high, from the next turn (by hermes)")


if __name__ == "__main__":
    unittest.main()
