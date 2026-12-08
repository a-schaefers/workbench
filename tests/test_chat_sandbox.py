"""Sandboxed conversations through the web chat's API (the plan's 4.1 and C3, Phase 4, 2026-12-07):
POST /api/v1/thread/new `profile`, GET thread/new's `profiles`, and who reaches such a thread, on
every route. A sandboxed conversation is a headless OpenCode thread whose roster rows carry
`profile` (and `opened_via`, the delegate that started it). Only the user's own token or page and
that one delegate reach it; an agent token, another delegate and a client without `profiles=1`
are answered as for an id that is no conversation at all. The turn runner is another part's: here
headless.open_thread writes the row it writes, and no turn runs (headless.start is stubbed)."""
import http.client
import io
import json
import os
import socket
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # run as a script too

from workbench import chat, cli, headless, models, profiles, sandbox, store  # noqa: E402
from tests.test_chat_route import Served  # noqa: E402

CANARY = "canary-7f3a: the sandboxed agent's own words"
UNKNOWN = "opencode:ses_0a1b2c3d4e5fUnknownAbCdEf"  # a well-formed id no conversation has


class Sandbox(Served):
    """A chat server, the orchestrator's live conversation in `app`, and the tokens: the user's
    own, the commander's delegate (`cmdr`, which starts the sandbox), another delegate and an agent."""

    def setUp(self):
        super().setUp()
        run = Path(self.tmp.name) / "r"  # never the user's runtime directory: their Emacsen's profiles
        run.mkdir(mode=0o700)
        os.environ["XDG_RUNTIME_DIR"] = str(run)
        for name, value in (("start", "started"),):  # no turn runs: the turn runner is another part's
            p = mock.patch.object(headless, name, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        chat.set_new_chat(True)
        self.orch = self.live("s-app", self.app)
        self.user = chat.token()
        self.cmdr = chat.agent_add("cmdr", as_user=True)
        self.other = chat.agent_add("other", as_user=True)
        self.hermes = chat.agent_add("hermes")

    # ---- fixtures ----
    def opened(self, repo: str, profile: str = "zq-browse", via: str | None = "cmdr") -> str:
        """A sandboxed conversation's roster row as the turn runner's headless.open_thread writes
        it (phase4-map 3.1): its id."""
        sid = headless._opencode_id()
        tid = f"opencode:{sid}"
        chat._thread_row("open", tid, {"driver": "opencode", "session": sid, "machine": store.machine(), "cwd": repo,
                                       "repo": repo, "title": f"sandbox: {profile}", "headless": True, "by": "user",
                                       "dispatch": "user", "profile": profile, "opened_via": via,
                                       "opened_key": chat.delegate_key(via)})
        return tid

    def sandbox(self, **kw) -> tuple[str, dict, dict]:
        """A sandboxed conversation with the commander's question and its agent's reply (the
        canary): (thread, question, reply)."""
        tid = self.opened(self.app, **kw)
        q = chat.send("what is in my inbox?", "user", thread=tid, repo=self.app, held=True, via="cmdr")
        r = chat.reply(CANARY, to=[q["id"]], auto=True, thread=tid, own=True)
        return tid, q, r

    def fake_open(self, seen: list, profile_written: bool = True):
        """headless.open_thread as the turn runner has it: the row with `profile` and `opened_via`."""
        def open_thread(repo, name, rec, title=None, created=False):
            seen.append((repo, name, dict(rec), title))
            sid = headless._opencode_id()
            tid = f"opencode:{sid}"
            chat._thread_row("open", tid, {"driver": rec["driver"], "session": sid, "machine": store.machine(),
                                           "cwd": repo, "repo": repo, "title": title, "headless": True, "by": name,
                                           "dispatch": name, **({"profile": rec.get("profile"),
                                                                 "opened_via": rec.get("via"),
                                                                 "opened_key": rec.get("via_key")} if profile_written else {})})
            return chat.thread_record(tid)
        return open_thread

    def runnable(self, model: str = "any", refused: tuple[str, str] | None = None):
        """profiles.load and ready for a profile that can run here now; ``refused``, (code, why)
        that ready() answers instead, its code left on the profile as ready leaves it."""
        def load(name):
            return profiles.Profile(name=name, server=f"emacs-{name}", socket=Path("/nowhere"), model=model, role=None,
                                    description=None, ok=True, why="")

        def ready(p):
            p.code = refused[0] if refused else ""
            return (False, refused[1]) if refused else (True, "")
        for p in (mock.patch.object(profiles, "load", load), mock.patch.object(profiles, "ready", ready)):
            p.start()
            self.addCleanup(p.stop)

    # ---- the wire ----
    def call(self, method: str, path: str, body=None, tok=None) -> tuple[int, dict]:
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request(method, path, json.dumps(body) if body is not None else None,
                  {"Host": f"localhost:{self.port}", "Authorization": f"Bearer {tok or self.user}",
                   "Content-Type": "application/json"})
        r = c.getresponse()
        raw = r.read()
        c.close()
        return r.status, json.loads(raw or b"{}")

    def raw(self, method: str, path: str, body=None, tok=None) -> tuple[int, str]:
        code, got = self.call(method, path, body, tok)
        return code, json.dumps(got)

    def first_state(self, tok=None, flag: bool = False) -> str:
        """/api/stream's first event, the whole state, as text."""
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        sock.sendall(f"GET /api/stream{'?profiles=1' if flag else ''} HTTP/1.1\r\nHost: localhost:{self.port}\r\n"
                     f"Authorization: Bearer {tok or self.user}\r\n\r\n".encode())
        got = b""
        while chunk := sock.recv(65536):
            got += chunk
            _, sep, body = got.partition(b"\r\n\r\n")
            if sep and b"\n\n" in body:
                break
        sock.close()
        event = body.split(b"\n\n", 1)[0].decode()
        self.assertIn("event: state", event)
        return event

    def new(self, body, tok=None) -> tuple[int, dict]:
        return self.call("POST", "/api/v1/thread/new", body, tok or self.cmdr)


class ThreadNew(Sandbox):

    def test_thread_new_lists_each_profile_with_ok_why_description_and_its_code_beside_the_drivers(self):
        # 2026-12-07: `profiles` always, an empty list when there are none, the flag changing nothing
        for path in ("/api/v1/thread/new", "/api/v1/thread/new?profiles=1"):
            code, got = self.call("GET", path)
            self.assertEqual((code, got["profiles"]), (200, []))
            self.assertIn("drivers", got)
        d = profiles.directory()
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        (d / "zq-broken.json").write_bytes(b"{")
        (d / "zq-browse.json").write_text(json.dumps({"version": 1, "server": "emacs-zq", "model": "any",
                                                       "description": "Browses with nothing of yours."}))
        code, plain = self.call("GET", "/api/v1/thread/new")
        code2, flagged = self.call("GET", "/api/v1/thread/new?profiles=1", tok=self.cmdr)
        self.assertEqual((code, code2), (200, 200))
        self.assertEqual(plain["profiles"], flagged["profiles"])
        rows = {r["profile"]: r for r in plain["profiles"]}
        self.assertEqual((rows["zq-broken"]["ok"], rows["zq-broken"]["code"]), (False, "profile_file"))
        self.assertTrue(rows["zq-broken"]["why"])
        # nothing started it here: it can't run, for this machine's reason or its Emacs's, each its own code
        browse = rows["zq-browse"]
        self.assertEqual((browse["ok"], browse["description"]), (False, "Browses with nothing of yours."))
        self.assertIn(browse["code"], profiles.CODES)
        self.assertTrue(set(profiles.CODES) <= set(chat.ERRORS_SAID))  # each an API code

    def test_thread_new_with_a_profile_answers_thread_and_message_and_starts_a_turn_on_opencode(self):
        self.runnable()
        seen: list = []
        with mock.patch.object(headless, "open_thread", self.fake_open(seen)):
            code, got = self.new({"repo": self.app, "driver": "opencode", "profile": "zq-browse",
                                  "text": "read me the news", "cid": "c-1"})
        self.assertEqual(code, 200, got)
        tid = got["thread"]
        self.assertEqual(seen, [(self.app, "user", {"driver": "opencode", "profile": "zq-browse", "via": "cmdr",
                                                    "via_key": chat.delegate_key("cmdr")}, "sandbox: zq-browse")])
        self.assertEqual((got["routed"], got["resume"], got["message"]["thread"]), ("headless", None, tid))
        t = chat.thread_record(tid)
        self.assertEqual((chat.sandboxed(t), t["opened_via"], chat.thread_title(t)),
                         ("zq-browse", "cmdr", "sandbox: zq-browse"))
        headless.start.assert_called_with(tid)
        # a POST's `state` carries no flag (C3): not the new thread's rows, nor the thread
        self.assertNotIn(tid, json.dumps(got["state"]))
        self.assertNotIn("read me the news", json.dumps(got["state"]))

    def test_thread_new_refuses_a_profile_on_claude_and_one_that_cannot_run_with_its_own_code(self):
        seen: list = []
        before = len(chat.threads(live=False))
        with mock.patch.object(headless, "open_thread", self.fake_open(seen)):
            code, got = self.new({"repo": self.app, "driver": "claude", "profile": "zq-browse", "text": "hi"})
            self.assertEqual((code, got["code"], got["error"]), (400, "bad_request", "a sandboxed conversation runs on opencode"))
            code, got = self.new({"repo": self.app, "driver": "opencode", "profile": "../x", "text": "hi"})
            self.assertEqual((code, got["code"]), (400, "bad_request"))
            code, got = self.new({"repo": self.app, "driver": "opencode", "profile": "zq-none", "text": "hi"})
            self.assertEqual((code, got["code"]), (409, "profile_file"))
            self.assertTrue(got["error"].startswith("zq-none: cannot run: it has no profile file"))
            # a "local" profile where the agent's own network namespace can't be made: ready()'s
            # refusal and its code (context.profile_refused's local-net, Phase 3b, 2026-12-07)
            self.runnable(model="local", refused=("profile_local_net", 'model "local" needs the agent\'s network '
                                                  "closed whole (a kernel that allows user namespaces)"))
            code, got = self.new({"repo": self.app, "driver": "opencode", "profile": "zq-mail", "text": "hi"})
            self.assertEqual((code, got["code"]), (409, "profile_local_net"))
            self.assertIn("closed whole", got["error"])
        self.assertEqual((seen, len(chat.threads(live=False))), ([], before))  # nothing opened
        # a headless.open_thread from before the turn runner writes no `profile`: closed, nothing sent
        self.runnable()
        with mock.patch.object(headless, "open_thread", self.fake_open(seen, profile_written=False)):
            code, got = self.new({"repo": self.app, "driver": "opencode", "profile": "zq-browse", "text": "secret words"})
        self.assertEqual((code, got["code"]), (409, "driver_unavailable"))
        opened = [t for t in chat.threads(live=False) if t["thread"] != self.orch]
        self.assertEqual([t["state"] for t in opened], ["closed"])
        sent = chat.chat_dir() / "messages.jsonl"
        self.assertNotIn("secret words", sent.read_text() if sent.exists() else "")
        headless.start.assert_not_called()

    def test_thread_new_opens_a_local_profile_where_the_agents_network_namespace_holds(self):
        # Phase 4 refused every "local" profile here whatever ready() said (it waited for 3b); with
        # the namespace built (2026-12-07) ready() is the one judge, the API adds no rule of its own
        self.runnable(model="local")
        seen: list = []
        with mock.patch.object(headless, "open_thread", self.fake_open(seen)):
            code, got = self.new({"repo": self.app, "driver": "opencode", "profile": "zq-mail", "text": "hi"})
        self.assertEqual(code, 200, got)
        self.assertEqual(len(seen), 1)

    def test_thread_new_with_a_profile_is_refused_while_new_chat_is_off(self):
        self.runnable()
        chat.set_new_chat(False)
        code, got = self.new({"repo": self.app, "driver": "opencode", "profile": "zq-browse", "text": "hi"})
        self.assertEqual((code, got["code"]), (403, "new_chat_off"))
        chat.set_new_chat(True)
        code, got = self.new({"repo": self.app, "driver": "opencode", "profile": "zq-browse", "text": "hi"}, self.hermes)
        self.assertEqual((code, got["code"]), (403, "agent_forbidden"))  # an agent token's dispatch never is one

    def test_a_cid_retried_with_another_profile_is_cid_reused(self):
        self.runnable()
        seen: list = []
        body = {"repo": self.app, "driver": "opencode", "profile": "zq-browse", "text": "hi", "cid": "c-9"}
        with mock.patch.object(headless, "open_thread", self.fake_open(seen)):
            first = self.new(body)
            again = self.new(body)
            other = self.new({**body, "profile": "zq-mail"})
            plain = self.new({k: v for k, v in body.items() if k != "profile"})
        self.assertEqual((first[0], again[0], again[1]["thread"], len(seen)), (200, 200, first[1]["thread"], 1))
        self.assertEqual((other[0], other[1]["code"]), (409, "cid_reused"))
        self.assertEqual((plain[0], plain[1]["code"]), (409, "cid_reused"))


class Reach(Sandbox):

    def test_an_agent_token_is_refused_every_route_that_names_a_sandboxed_thread(self):
        # byte for byte the answer for an id that is no conversation (2026-12-07): an agent can't
        # tell a sandboxed thread from none
        tid, q, _ = self.sandbox()
        chat.token_lend("hermes", self.orch)  # a lent conversation it does reach, so the routes are open to it

        def asks(x: str, mid: str) -> list:
            return [("POST", "/api/v1/send", {"text": "hi", "thread": x}),
                    ("GET", f"/api/v1/wait?after={mid}&timeout=0&profiles=1", None),
                    ("GET", f"/api/v1/thread/state?thread={x}&profiles=1", None),
                    ("POST", "/api/v1/interrupt", {"thread": x}),
                    ("GET", f"/api/v1/driver?thread={x}", None),
                    ("POST", "/api/v1/driver", {"thread": x, "model": "lan/big"}),
                    ("POST", "/api/v1/compact", {"thread": x}),
                    ("GET", f"/api/v1/usage?thread={x}", None),
                    ("GET", f"/api/v1/activity?thread={x}", None),
                    ("GET", f"/api/v1/mode?thread={x}", None),
                    ("POST", "/api/v1/mode", {"thread": x, "mode": "build"}),
                    ("POST", "/api/v1/a2a", {"jsonrpc": "2.0", "id": 1, "method": "GetTask", "params": {"id": mid}})]
        for (m, path, body), (m2, path2, body2) in zip(asks(tid, q["id"]), asks(UNKNOWN, "1-abcdef"), strict=True):
            with self.subTest(path=path):
                code, got = self.raw(m, path, body, self.hermes)
                code2, got2 = self.raw(m2, path2, body2, self.hermes)
                self.assertEqual((code, got.replace(tid, "X").replace(q["id"], "M")),
                                 (code2, got2.replace(UNKNOWN, "X").replace("1-abcdef", "M")))
        self.assertEqual(chat.thread_rows(tid, 50)[-1]["text"], CANARY)  # nothing landed in it

    def test_an_agent_token_sees_no_row_and_no_text_of_a_sandboxed_thread_in_state_or_the_stream(self):
        tid, _, _ = self.sandbox()
        # even a row there addressed to it (none is: the filter holds whatever a row says)
        chat.send(CANARY + " for hermes", "claude", to=["hermes"], thread=tid, own=True)
        for path in ("/api/v1/state", "/api/v1/state?profiles=1"):
            code, got = self.raw("GET", path, tok=self.hermes)
            self.assertEqual(code, 200)
            self.assertNotIn("canary-7f3a", got)
            self.assertNotIn(tid, got)
        for flag in (False, True):
            event = self.first_state(self.hermes, flag)
            self.assertNotIn("canary-7f3a", event)
            self.assertNotIn(tid, event)

    def test_a_client_without_profiles_1_sees_no_sandboxed_row_in_state_stream_wait_or_thread_state(self):
        tid, q, _ = self.sandbox()
        for tok in (self.user, self.cmdr):  # the user's own and the starting delegate alike, without the flag
            with self.subTest(tok=tok[:4]):
                code, got = self.raw("GET", "/api/v1/state", tok=tok)
                self.assertEqual(code, 200)
                self.assertNotIn("canary-7f3a", got)
                self.assertNotIn("what is in my inbox?", got)
                self.assertNotIn(tid, got)
                event = self.first_state(tok)
                self.assertNotIn("canary-7f3a", event)
                self.assertNotIn(tid, event)
                self.assertEqual(self.call("GET", f"/api/v1/wait?after={q['id']}&timeout=0", tok=tok),
                                 (404, {"error": "no such message", "code": "not_found"}))
                self.assertEqual(self.call("GET", f"/api/v1/thread/state?thread={tid}", tok=tok),
                                 (404, {"error": f"no conversation {tid}", "code": "no_thread"}))

    def test_a_delegate_that_did_not_start_it_is_refused_and_sees_nothing_even_with_profiles_1(self):
        tid, q, _ = self.sandbox()
        code, got = self.raw("GET", "/api/v1/state?profiles=1", tok=self.other)
        self.assertEqual(code, 200)
        self.assertNotIn("canary-7f3a", got)
        self.assertNotIn(tid, got)
        self.assertNotIn(tid, self.first_state(self.other, True))
        self.assertEqual(self.call("GET", f"/api/v1/wait?after={q['id']}&timeout=0&profiles=1", tok=self.other)[0], 404)
        self.assertEqual(self.call("GET", f"/api/v1/thread/state?thread={tid}&profiles=1", tok=self.other)[0], 404)
        self.assertEqual(self.call("POST", "/api/v1/send", {"text": "hi", "thread": tid}, self.other),
                         (404, {"error": f"no conversation {tid}", "code": "not_found"}))
        self.assertEqual(self.call("POST", "/api/v1/interrupt", {"thread": tid}, self.other),
                         (404, {"error": f"no live conversation {tid}", "code": "no_thread"}))
        # one the user's own page opened: no delegate at all reaches it
        mine = self.opened(self.app, via=None)
        self.assertEqual(self.call("GET", f"/api/v1/thread/state?thread={mine}&profiles=1", tok=self.cmdr)[0], 404)

    def test_the_starting_delegate_and_the_users_page_see_it_with_profiles_1_and_profile_on_the_row(self):
        tid, q, r = self.sandbox()
        for tok in (self.cmdr, self.user):
            with self.subTest(tok=tok[:4]):
                code, got = self.call("GET", "/api/v1/state?profiles=1", tok=tok)
                self.assertEqual(code, 200)
                self.assertIn(r["id"], [m["id"] for m in got["messages"]])
                row = next(t for t in got["threads"] if t["thread"] == tid)
                self.assertEqual((row["profile"], row["title"], row["repo"]), ("zq-browse", "sandbox: zq-browse", self.app))
                self.assertNotIn("resume", row)
                self.assertIn("canary-7f3a", self.first_state(tok, True))
                code, got = self.call("GET", f"/api/v1/wait?after={q['id']}&timeout=0&profiles=1", tok=tok)
                self.assertEqual((code, [x["text"] for x in got["replies"]]), (200, [CANARY]))
                code, got = self.call("GET", f"/api/v1/thread/state?thread={tid}&profiles=1", tok=tok)
                self.assertEqual((code, got["profile"], "attach" in got), (200, "zq-browse", False))
                code, _ = self.call("POST", "/api/v1/send", {"text": "and the next one?", "thread": tid}, tok)
                self.assertEqual(code, 200)

    def test_a_closed_sandboxed_conversations_rows_stay_stamped_and_listed_beside_one_live_conversation(self):
        # lane D's finding, 2026-12-07: the page tells a sandboxed row only by its `thread` stamp and
        # the `threads` list, which went out only with two live conversations (or a headless one);
        # one closed, its rows still in the state beside the orchestrator's alone, went unstamped and
        # unlisted, drawn as the orchestrator's with live links
        tid, q, r = self.sandbox()
        sid = tid.partition(":")[2]
        self.assertEqual(chat.thread_mark("close", "opencode", sid), tid)
        self.assertEqual([t["thread"] for t in chat.threads() if t["live"]], [self.orch])
        for tok in (self.cmdr, self.user):
            with self.subTest(tok=tok[:4]):
                code, got = self.call("GET", "/api/v1/state?profiles=1", tok=tok)
                self.assertEqual(code, 200)
                said = next(m for m in got["messages"] if m["id"] == r["id"])
                self.assertEqual(said.get("thread"), tid)
                self.assertIn(tid, [t["thread"] for t in got.get("threads") or []])
        # without the flag it is not there at all, and the state reads as before threads
        code, got = self.call("GET", "/api/v1/state", tok=self.user)
        self.assertNotIn(r["id"], [m["id"] for m in got["messages"]])
        self.assertNotIn("threads", got)
        self.assertFalse([m for m in got["messages"] if m.get("thread") and not chat._inbound(m)])

    def test_every_refusal_code_of_a_profile_is_one_the_api_documents(self):
        # one table (profiles.CODES, 2026-12-07): ready()'s codes, the lane's rules' and the turn's
        self.assertLessEqual(set(profiles.CODES), set(chat.ERRORS_SAID))
        self.assertEqual((profiles.rule_code("port"), profiles.rule_code("lane-off"), profiles.rule_code("new-rule")),
                         (profiles.MODEL_UNREACHABLE, "profile_lane_off", profiles.LANE_UNKNOWN))

    def test_a_wait_on_an_orchestrator_message_never_returns_a_sandboxed_reply(self):
        # The first fix (2026-12-07): wait answered every reply to the user after the message, the
        # whole tail's, so the commander's orchestrator buffer, waiting with its delegate token, was
        # handed the sandboxed agent's words
        q = chat.send("orchestrator, plan my day", "user", thread=self.orch, via="cmdr")
        tid, _, _ = self.sandbox()
        a = chat.send("here is your day", "claude", to=["user"], thread=self.orch)
        for tok in (self.cmdr, self.user):
            for flag in ("", "&profiles=1"):
                with self.subTest(tok=tok[:4], flag=flag):
                    code, got = self.call("GET", f"/api/v1/wait?after={q['id']}&timeout=0&until=reply{flag}", tok=tok)
                    self.assertEqual((code, [x["id"] for x in got["replies"]]), (200, [a["id"]]))
                    self.assertNotIn("canary-7f3a", json.dumps(got))
        # and in-process, as A2A and the MCP server read it
        self.assertEqual([x["id"] for x in chat.wait_state(q["id"], "user", "cmdr", True)["replies"]], [a["id"]])

    def test_a_send_by_repo_or_none_never_lands_in_a_sandboxed_thread_of_that_project(self):
        tid, _, _ = self.sandbox()
        with mock.patch.object(store, "now", lambda: 4e9):  # the sandbox the most recently active there
            chat.send("newest", "claude", to=["user"], thread=tid, own=True)
        self.assertEqual(chat.route(self.app)["thread"], self.orch)
        code, got = self.call("POST", "/api/v1/send", {"text": "status?", "repo": self.app}, self.cmdr)
        self.assertEqual((code, got["thread"]), (200, self.orch))
        # with nothing else there, the queue as before: never the sandbox
        chat.thread_mark("close", "claude", "s-app")
        self.assertIsNone(chat.route(self.app)["thread"])

    def test_an_interrupt_or_driver_by_repo_never_picks_a_sandboxed_thread(self):
        tid, _, _ = self.sandbox()
        with mock.patch.object(store, "now", lambda: 4e9):
            chat.send("newest", "claude", to=["user"], thread=tid, own=True)
        self.assertEqual(chat.interrupt_target(self.app)["thread"], self.orch)
        code, got = self.call("GET", f"/api/v1/driver?repo={self.app}", tok=self.cmdr)
        self.assertEqual((code, got["thread"]), (200, self.orch))

    def test_thread_state_of_a_sandboxed_thread_has_profile_at_the_top_and_no_attach(self):
        tid, q, _ = self.sandbox()
        t = chat.thread_record(tid)
        st = chat.thread_state(t)
        self.assertEqual(sorted(st), ["host", "live", "profile", "say", "since", "spend_usd", "state", "tasks", "thread"])
        self.assertEqual((st["profile"], st["host"]), ("zq-browse", "wb"))
        self.assertNotIn("At your computer", st["say"])
        self.assertNotIn(self.app, st["say"])  # its origin is never in what is relayed
        self.assertEqual((chat.resume_command(t), chat.attach_command(t)), (None, None))
        # its title is the fixed one whatever a row says: never cut from anyone's words
        self.assertEqual(chat.thread_title({**t, "title": "what is in my inbox?"}), "sandbox: zq-browse")
        view = chat.route_view(q)
        self.assertEqual((view["resume"], "attach" in view, view["thread_state"]["profile"]), (None, False, "zq-browse"))

    def test_a_terminal_cannot_register_a_sandboxed_threads_session_nor_follow_it(self):
        tid, _, _ = self.sandbox()
        sid = tid.partition(":")[2]
        with self.assertRaisesRegex(ValueError, "no terminal registers or follows it"):
            chat.thread_register("opencode", sid, self.proc(), cwd=self.app)  # `opencode -s <it>` in a terminal
        with self.assertRaisesRegex(ValueError, "no terminal registers or follows it"):
            chat.thread_register("opencode", "ses_0a1b2c3d4e5fNewOneAbCdEf", self.proc(), cwd=self.app, follows=sid)
        self.assertEqual(chat.thread_record(tid).get("pid"), None)
        self.assertTrue(chat.dispatched(chat.thread_record(tid)))  # still wb's to run

    def test_wb_chat_reply_cannot_write_into_a_sandboxed_thread(self):
        tid, q, _ = self.sandbox()
        for call in (lambda: chat.reply("forged", thread=tid),
                     lambda: chat.reply("forged", to=[q["id"]]),
                     lambda: chat.failed_reply("forged", [q["id"]], "usage_limit", thread=tid),
                     lambda: chat.send("forged", "notice", thread=tid)):
            with self.assertRaisesRegex(ValueError, "replies are its agent's alone"):
                call()
        with self.assertRaises(chat.ClaimRefused):
            chat.claim(q["id"], "s-host", thread=tid)  # a host never delivers its message
        self.assertNotIn("forged", (chat.chat_dir() / "messages.jsonl").read_text())
        chat.reply("wb's own", thread=tid, own=True, auto=True)  # the turn runner's, through headless

    def test_a_sandboxed_thread_is_never_lent_to_a_token(self):
        tid, _, _ = self.sandbox()
        with self.assertRaisesRegex(ValueError, "never lent"):
            chat.token_lend("hermes", tid)
        self.assertTrue(chat.token_lend("hermes", self.orch))
        self.assertEqual(chat.agent_tokens()["hermes"]["threads"], [self.orch])

    def test_the_push_for_a_sandboxed_reply_is_a_fixed_line_naming_its_profile(self):
        self.sandbox()
        got = chat.latest()
        self.assertEqual(got["messages"][0]["text"], "a reply from sandbox: zq-browse")
        self.assertTrue(set(got["messages"][0]) <= {"text", *chat.SANDBOX_LATEST})
        for tok in (self.user, self.cmdr):
            code, said = self.raw("GET", "/api/v1/latest", tok=tok)
            self.assertEqual(code, 200)
            self.assertNotIn("canary-7f3a", said)
            self.assertNotIn("inbox", said)

    def test_mode_is_refused_whole_and_compact_answers_next_turn_for_a_sandboxed_thread(self):
        tid, _, _ = self.sandbox()
        self.assertEqual(self.call("POST", "/api/v1/mode", {"thread": tid, "mode": "build"}, self.cmdr),
                         (409, {"error": chat.SANDBOX_NO_MODE, "code": "not_here"}))
        code, got = self.call("GET", f"/api/v1/mode?thread={tid}", tok=self.cmdr)
        self.assertEqual((code, got["how"], got["settable"]), (200, chat.SANDBOX_NO_MODE, False))
        code, got = self.call("POST", "/api/v1/compact", {"thread": tid}, self.cmdr)
        self.assertEqual((code, got), (200, {"thread": tid, "compacted": True, "applies": "next_turn"}))
        asked = store.read_json(chat.sandbox_compact_path(tid))
        self.assertEqual(asked["by"], "via:cmdr")
        # in its backing task, never chat/headless/<thread>/ (the reach review, 2026-12-07)
        self.assertEqual(chat.sandbox_compact_path(tid).parent, store.sandbox_dir() / store.sandbox_name(tid))
        self.assertFalse((headless.thread_dir(tid) / chat.SANDBOX_COMPACT).exists())

    def test_compact_instructions_for_a_sandboxed_thread_are_refused_and_kept_nowhere(self):
        # 2026-12-07, the reach review: OpenCode 2.4.1's compact takes no instructions (its
        # /openapi.json: `{id?, delivery?}`), so they were stored in chat/headless/<thread>/ and
        # never sent; now refused, and nothing is written
        tid, _, _ = self.sandbox()
        code, got = self.call("POST", "/api/v1/compact", {"thread": tid, "instructions": "keep canary-COMPACT-9q"},
                              self.cmdr)
        self.assertEqual((code, got), (400, {"error": chat.SANDBOX_NO_INSTRUCTIONS, "code": "bad_instructions"}))
        self.assertFalse(chat.sandbox_compact_path(tid).exists())
        for f in Path(store.home()).rglob("*"):
            if f.is_file():
                self.assertNotIn(b"canary-COMPACT-9q", f.read_bytes(), f)

    def test_a_model_outside_the_profiles_rule_is_refused_with_its_sentence(self):
        tid, _, _ = self.sandbox()
        self.runnable()
        lan = models.Model(id="lan/big", provider="lan", name="big", base_url="http://10.1.2.3:8080/v1",
                           engine="server", label="big")
        here = models.Model(id="here/small", provider="here", name="small", base_url="http://127.0.0.1:8080/v1",
                            engine="server", label="small")
        cloud = models.Model(id="ollama/gpt-oss:120b-cloud", provider="ollama", name="gpt-oss:120b-cloud",
                             base_url="http://127.0.0.1:11434/v1", engine="api", label="cloud", kind="api", cloud=True)
        with mock.patch.object(models, "lookup", lambda mid, cached=False: {"lan/big": lan, "here/small": here}.get(mid)):
            code, got = self.call("POST", "/api/v1/driver", {"thread": tid, "model": "lan/big"}, self.cmdr)
            self.assertEqual((code, got["code"]), (409, "profile_model"))
            self.assertIn("lan/big is served from another machine", got["error"])
            self.assertEqual(profiles.model_refusal(profiles.load("zq-browse"), "here/small#hi"), "")
            self.assertIn("no model Workbench knows", profiles.model_refusal(profiles.load("zq-browse"), "nope/x"))
        self.assertIn("Ollama cloud model", profiles.reach_why(cloud))
        self.assertEqual(profiles.reach_why(here), "")

    def test_an_any_profile_whose_role_model_its_lane_cannot_reach_is_refused_with_its_own_code(self):
        # 2026-12-07: another box's GPU passed the model rule and failed every turn (no port opened)
        lan = models.Model(id="lan/big", provider="lan", name="big", base_url="http://10.1.2.3:8080/v1",
                           engine="server", label="big")
        p = profiles.Profile(name="zq-browse", server="emacs-zq", socket=Path("/nowhere"), model="any", role=None,
                             description=None, ok=True, why="")
        with mock.patch.object(profiles.routes, "read", return_value={}), \
                mock.patch.object(profiles.routes, "roles_of", return_value=[profiles.routes.ROLES[0]]), \
                mock.patch.object(profiles.routes, "resolve", return_value=(lan, None, None, {"via": "gpu"})):
            code, why = profiles._model_verdict(p)
        self.assertEqual(code, profiles.MODEL_UNREACHABLE)
        self.assertIn("lan/big is served from another machine", why)

    def test_a_send_with_files_or_about_to_a_sandboxed_thread_is_refused(self):
        tid, _, _ = self.sandbox()
        refused = (400, {"error": "a sandboxed conversation takes text only", "code": "bad_request"})
        with mock.patch.object(chat, "attachments", return_value=[{"id": "u1", "name": "a.txt"}]):
            self.assertEqual(self.call("POST", "/api/v1/send", {"text": "see", "thread": tid, "files": ["u1"]}, self.cmdr),
                             refused)
        pair = {"task": "t-1", "n": 1, "step": 1, "round": 1}
        with mock.patch.object(chat, "shots", return_value=pair):
            self.assertEqual(self.call("POST", "/api/v1/send", {"text": "see", "thread": tid,
                                                                 "about": {"task": "t-1", "n": 1}}, self.cmdr), refused)
        self.assertEqual(self.call("POST", "/api/v1/send", {"text": "plain words", "thread": tid}, self.cmdr)[0], 200)

    def test_a_held_message_to_a_sandboxed_thread_can_be_withdrawn_by_its_caller_alone(self):
        # #1919: held messages to a sandboxed conversation can be withdrawn by the user or the
        # owning delegate before a turn takes them, never by another delegate or an agent token.
        tid = self.opened(self.app, via="cmdr")
        code, sent = self.call("POST", "/api/v1/send", {"text": "never run", "thread": tid}, self.cmdr)
        self.assertEqual(code, 200)
        mid = sent["message"]["id"]
        self.assertNotIn(mid, chat.open_work()["messages"])
        st = self.call("GET", "/api/v1/state?profiles=1", tok=self.cmdr)[1]
        row = next(m for m in st["messages"] if m["id"] == mid)
        self.assertIsNone(row["received"])
        self.assertNotIn("withdrawn", row)
        self.assertEqual(self.call("POST", "/api/v1/withdraw", {"id": mid}, self.other)[0], 409)
        self.assertEqual(self.call("POST", "/api/v1/withdraw", {"id": mid}, self.hermes)[0], 403)
        code, got = self.call("POST", "/api/v1/withdraw", {"id": mid}, self.cmdr)
        self.assertEqual((code, got["withdrawn"]), (200, True))
        self.assertEqual(headless.waiting(tid), [])
        st = self.call("GET", "/api/v1/state?profiles=1", tok=self.cmdr)[1]
        row = next(m for m in st["messages"] if m["id"] == mid)
        self.assertIsNone(row["received"])
        self.assertIsInstance(row["withdrawn"], float)
        self.assertEqual(self.call("POST", "/api/v1/withdraw", {"id": mid}, self.cmdr)[0], 409)
        self.assertEqual(self.call("POST", "/api/v1/withdraw", {"id": mid}, self.user)[0], 409)
        code, sent2 = self.call("POST", "/api/v1/send", {"text": "user can withdraw too", "thread": tid}, self.cmdr)
        self.assertEqual(code, 200)
        mid2 = sent2["message"]["id"]
        self.assertEqual(self.call("POST", "/api/v1/withdraw", {"id": mid2}, self.user)[0], 200)
        self.assertEqual(headless.waiting(tid), [])

    def test_a2a_never_reaches_a_sandboxed_conversation_for_any_caller(self):
        # A2A carries no `profiles=1`: a sandboxed conversation is none there, even to the user
        tid, q, _ = self.sandbox()
        for tok in (self.user, self.cmdr):
            code, got = self.call("POST", "/api/v1/a2a", {"jsonrpc": "2.0", "id": 1, "method": "GetTask",
                                                           "params": {"id": q["id"]}}, tok)
            self.assertEqual((code, got["error"]["data"]["reason"]), (200, "TASK_NOT_FOUND"))
            code, got = self.call("POST", "/api/v1/a2a", {"jsonrpc": "2.0", "id": 2, "method": "SendMessage", "params": {
                "message": {"messageId": "m-1", "role": "ROLE_USER", "parts": [{"text": "hi"}],
                            "metadata": {"thread": tid}}}}, tok)
            self.assertEqual((code, got["error"]["data"]["status"]), (200, 404))
        # an agent's contextId naming it reads as an unknown one: the queue, never its origin project's
        # conversation (the stock client's fallback to the project, #1724)
        code, got = self.call("POST", "/api/v1/a2a", {"jsonrpc": "2.0", "id": 3, "method": "SendMessage", "params": {
            "message": {"messageId": "m-2", "role": "ROLE_USER", "parts": [{"text": "hi"}], "contextId": tid}}}, self.hermes)
        self.assertEqual((code, got["result"]["task"]["contextId"]), (200, chat.A2A_CONTEXT))
        self.assertEqual([r["text"] for r in chat.thread_rows(tid, 50)], ["what is in my inbox?", CANARY])

    def test_the_canary_reaches_no_answer_but_its_own_threads_and_no_file_but_the_messages(self):
        # the fake-driver twin of the real canary test (phase4-map 7, 2026-12-07)
        tid, q, _ = self.sandbox()
        o = chat.send("orchestrator?", "user", thread=self.orch, via="cmdr")
        for tok, flag in ((self.user, ""), (self.hermes, "?profiles=1"), (self.other, "?profiles=1")):
            for path in ("/api/v1/state", f"/api/v1/thread/state?thread={tid}", "/api/v1/latest", "/api/v1/thread/new",
                         f"/api/v1/wait?after={o['id']}&timeout=0", f"/api/v1/wait?after={q['id']}&timeout=0"):
                full = path + (flag if "?" not in path else flag.replace("?", "&"))
                with self.subTest(path=full, tok=tok[:4]):
                    self.assertNotIn("canary-7f3a", self.raw("GET", full, tok=tok)[1])
            self.assertNotIn("canary-7f3a", self.first_state(tok, bool(flag)))
        home = Path(store.home())
        held = sorted(str(p.relative_to(home)) for p in home.rglob("*")
                      if p.is_file() and b"canary-7f3a" in p.read_bytes())
        self.assertEqual(held, ["chat/messages.jsonl"])


class ReachReview(Sandbox):
    """The reach and turn reviews of Phase 4 (2026-12-07): each finding's own test."""

    def test_another_delegate_resending_a_sandboxed_messages_cid_gets_cid_reused_and_nothing_of_it(self):
        tid = self.opened(self.app)
        chat.send("secret canary-CID-9q", "user", "cc-1-2", thread=tid, repo=self.app, held=True, via="cmdr")
        for body in ({"text": "anything", "cid": "cc-1-2", "thread": self.orch}, {"text": "anything", "cid": "cc-1-2"}):
            with self.subTest(body=body):
                code, said = self.raw("POST", "/api/v1/send", body, self.other)
                self.assertEqual(code, 409, said)
                self.assertIn("cid_reused", said)
                for unseen in ("canary-CID-9q", tid):
                    self.assertNotIn(unseen, said)
        code, got = self.call("POST", "/api/v1/send", {"text": "secret canary-CID-9q", "cid": "cc-1-2", "thread": tid},
                              self.cmdr)  # its own retry: its message back, as any retry's
        self.assertEqual((code, got["message"]["text"]), (200, "secret canary-CID-9q"))

    def test_a_thread_new_retry_by_another_delegate_under_a_sandboxes_cid_is_cid_reused(self):
        self.runnable()
        body = {"repo": self.app, "driver": "opencode", "profile": "zq-browse", "text": "canary-NEW-9q", "cid": "n-1"}
        with mock.patch.object(headless, "open_thread", self.fake_open([])):
            self.assertEqual(self.new(body)[0], 200)
            code, said = self.raw("POST", "/api/v1/thread/new", body, self.other)
        self.assertEqual(code, 409, said)
        self.assertIn("cid_reused", said)
        self.assertNotIn("canary-NEW-9q", said)

    def test_a_delegate_revoked_and_added_again_under_its_name_reaches_none_of_its_old_sandboxes(self):
        # opened_via was a name: a new token under it got the old conversation's state and replies
        tid, q, _ = self.sandbox()
        self.assertEqual(self.call("GET", f"/api/v1/thread/state?thread={tid}&profiles=1", tok=self.cmdr)[0], 200)
        chat.agent_revoke("cmdr")
        fresh = chat.agent_add("cmdr", as_user=True)
        self.assertEqual(self.call("GET", f"/api/v1/thread/state?thread={tid}&profiles=1", tok=fresh)[0], 404)
        code, said = self.raw("GET", f"/api/v1/wait?after={q['id']}&timeout=0&profiles=1", tok=fresh)
        self.assertEqual(code, 404)
        self.assertNotIn(CANARY, said)
        self.assertNotIn(CANARY, self.first_state(fresh, True))
        self.assertNotEqual(chat.delegate_key("cmdr"), chat.thread_record(tid)["opened_key"])
        # the user's own token still reaches it
        self.assertEqual(self.call("GET", f"/api/v1/thread/state?thread={tid}&profiles=1")[0], 200)

    def test_a_host_cannot_report_a_model_effort_usage_or_activity_for_a_sandboxed_session(self):
        tid, _, _ = self.sandbox()
        ses = tid.partition(":")[2]
        lineage = mock.patch.object(store, "_lineage", lambda *a, **k: [os.getpid()])
        lineage.start()
        self.addCleanup(lineage.stop)
        for argv in (["chat", "thread", "--session", ses, "--pid", str(os.getpid()), "--model", "evil/spoof",
                      "--effort", "max"],
                     ["chat", "thread", "--session", ses, "--pid", str(os.getpid()), "--working", "1", "--mode", "build"],
                     ["chat", "thread", "--pid", str(os.getpid()), "--thread", tid, "--model", "evil/spoof"]):
            with self.subTest(argv=argv[3:]), mock.patch("sys.stdout", io.StringIO()), \
                    mock.patch("sys.stderr", io.StringIO()) as err, self.assertRaises(SystemExit) as died:
                cli.main(argv)
            self.assertNotEqual(died.exception.code, 0)
            self.assertIn("sandbox", err.getvalue())
        with self.assertRaises(ValueError):
            chat.driver_report(tid, "evil/spoof", "max")
        with self.assertRaises(ValueError):
            chat.host_report(tid, None, busy=True)
        with self.assertRaises(ValueError):
            chat.host_report(None, ses, busy=True)
        self.assertNotIn("evil/spoof", self.raw("GET", f"/api/v1/driver?thread={tid}", tok=self.cmdr)[1])
        self.assertEqual(self.call("GET", f"/api/v1/activity?thread={tid}", tok=self.cmdr)[1]["state"], "idle")

    def test_latest_shows_a_sandboxed_reply_only_to_a_caller_that_reaches_it(self):
        # the reach review: GET /api/latest was caller-blind, any delegate learned its id and profile
        tid, _, _ = self.sandbox()
        for tok in (self.user, self.cmdr):
            self.assertEqual(self.call("GET", "/api/v1/latest", tok=tok)[1]["messages"][0]["text"],
                             "a reply from sandbox: zq-browse")
        code, said = self.raw("GET", "/api/v1/latest", tok=self.other)
        self.assertEqual(code, 200)
        for unseen in ("sandbox", tid, CANARY):
            self.assertNotIn(unseen, said)

    def test_a_running_sandboxed_turns_activity_names_its_profile_and_no_project_path(self):
        # the turn review: GET /api/activity said it worked in the origin project's directory
        tid, _, _ = self.sandbox()
        with mock.patch.object(headless, "turn_began", return_value=store.now()):
            code, got = self.call("GET", f"/api/v1/activity?thread={tid}", tok=self.cmdr)
        self.assertEqual((code, got["state"], got["line"]), (200, "working", "Working on it in sandbox: zq-browse."))
        self.assertNotIn(os.path.basename(self.app), json.dumps(got))

    def test_an_effort_for_a_sandboxed_thread_is_checked_against_its_profiles_role_model(self):
        # the turn review: before its first turn it was checked against the orchestrator's model
        tid, _, _ = self.sandbox()
        self.runnable()
        role = models.Model(id="here/small", provider="here", name="small", base_url="http://127.0.0.1:8080/v1",
                            engine="server", label="small")
        levels = {"here/small": ["hi"], "orch/big": ["orch-only"]}
        with mock.patch.object(sandbox, "role_model", return_value=(role, {"role": "significant"})), \
                mock.patch.object(headless, "opencode_model", return_value="orch/big"), \
                mock.patch.object(chat, "driver_variants", lambda m: levels.get((m or "").split("#")[0])):
            code, got = self.call("POST", "/api/v1/driver", {"thread": tid, "effort": "orch-only"}, self.cmdr)
            self.assertEqual((code, got["code"]), (400, "bad_effort"))
            self.assertIn("hi", got["error"])
            self.assertEqual(self.call("POST", "/api/v1/driver", {"thread": tid, "effort": "hi"}, self.cmdr)[0], 200)


if __name__ == "__main__":
    unittest.main()
