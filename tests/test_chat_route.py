"""Where a send that names a project or a conversation goes (#1709, 2026-12-03; the plan: #1694):
`repo` and `thread` on POST /api/send, `chat.route` (one live conversation in the project, the most
recently active of several, else the queue), a token's repositories (`wb chat token add --repo`)
and the conversations lent to it (`wb chat token lend`), and the send's answer `{thread, routed,
resume}`. Delivering a stamped row into its conversation alone is the hosts' (#1704)."""
import contextlib
import http.client
import io
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # run as a script too

from workbench import chat, models, store  # noqa: E402
from tests.test_workbench import Base, run_wb  # noqa: E402


def fails(*argv) -> str:
    """run_wb for a call that exits non-zero: what it said on stderr."""
    err = io.StringIO()
    with redirect_stderr(err), contextlib.suppress(SystemExit):
        run_wb(*argv)
    return err.getvalue()


class Served(Base):
    """A chat server on port 0 and two projects; no tests of its own."""

    def setUp(self):
        super().setUp()
        os.environ["WB_CHAT_TOKEN"] = str(Path(self.tmp.name) / "chat-token")
        os.environ["WB_CHAT_CONFIG"] = str(Path(self.tmp.name) / "chat.json")  # not the user's
        chat.chat_dir()
        self.app, self.lib = self.project("app"), self.project("lib")
        servers, _ = chat.make_servers(0)
        self.srv = servers[0]
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.srv.RequestHandlerClass.hub.close()
        super().tearDown()

    def project(self, name) -> str:
        d = Path(self.tmp.name) / "src" / name
        (d / ".git").mkdir(parents=True)
        (d / "pkg").mkdir()
        return str(d.resolve())

    def proc(self) -> int:
        """A live process of the test's own, ended with it: a Claude Code, or its `wb events`."""
        p = subprocess.Popen(["sleep", "300"])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p.pid

    def live(self, session, cwd, **kw) -> str:
        """A Claude Code conversation that can take a message now, in ``cwd``: its thread."""
        return chat.thread_register("claude", session, self.proc(), events=self.proc(), cwd=cwd, **kw)[0]

    def send(self, body, tok=None, key=None) -> tuple[int, dict]:
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("POST", "/api/send", json.dumps(body), {
            "Host": f"localhost:{self.port}", "Content-Type": "application/json",
            "Authorization": f"Bearer {tok or chat.token()}", **({"Idempotency-Key": key} if key else {})})
        r = c.getresponse()
        out = (r.status, json.loads(r.read() or b"{}"))
        c.close()
        return out

    def where(self, got) -> tuple:
        return got.get("thread"), got.get("routed"), got.get("resume")


class Route(Served):

    def test_a_request_naming_a_project_goes_to_its_one_live_conversation_from_the_agent(self):
        tid = self.live("s-app", self.app)
        self.live("s-lib", self.lib)
        tok = chat.agent_add("hermes")
        code, got = self.send({"text": "add --json", "repo": self.app + "/pkg"}, tok)   # a subdirectory names its repo
        self.assertEqual(code, 200)
        self.assertEqual(self.where(got), (tid, "thread", f"cd {self.app} && claude --resume s-app"))
        row = chat.message(got["message"]["id"])
        self.assertEqual((row["from"], row["role"], row["thread"], row["repo"]), ("hermes", "agent", tid, self.app))
        self.assertEqual(chat.row_thread(row), tid)                             # shown in that thread, from hermes

    def test_of_several_live_conversations_in_the_project_the_most_recently_active_takes_it(self):
        older = self.live("s-1", self.app)
        newer = self.live("s-2", self.app)
        self.assertEqual(chat.route(self.app)["thread"], newer)                 # the newest roster row
        with mock.patch.object(store, "now", lambda: time.time() + 5):          # then the older one speaks
            chat.send("done with the parser", "claude", thread=older)
        self.assertEqual(chat.route(self.app)["thread"], older)
        self.assertEqual(chat.route(self.app)["thread"], older)                 # the same answer every time

    def test_a_project_with_no_live_conversation_goes_to_the_queue_as_before(self):
        chat.thread_register("claude", "s-gone", self.proc(), cwd=self.app)     # no `wb events`: not live
        code, got = self.send({"text": "status?", "repo": self.app}, chat.agent_add("hermes"))
        self.assertEqual((code, self.where(got)), (200, (None, "listener", None)))
        row = chat.message(got["message"]["id"])
        self.assertEqual((row.get("thread"), row["repo"]), (None, self.app))
        self.assertEqual(chat.route(None), {"thread": None, "routed": "listener", "resume": None, "repo": None})

    def test_only_a_tokens_send_or_one_naming_a_place_says_where_it_went(self):
        code, got = self.send({"text": "hi"})                                   # the page's: as before threads
        self.assertEqual(code, 200)
        self.assertFalse({"thread", "routed", "resume"} & set(got))
        code, got = self.send({"text": "hi"}, chat.agent_add("hermes"))
        self.assertEqual(self.where(got), (None, "listener", None))
        code, got = self.send({"text": "hi"}, chat.agent_add("me-cli", as_user=True))
        self.assertEqual(self.where(got), (None, "listener", None))

    def test_a_retried_send_answers_where_the_first_one_went(self):
        tid = self.live("s-app", self.app)
        tok = chat.agent_add("hermes")
        first = self.send({"text": "go", "repo": self.app, "cid": "c1"}, tok, key="k1")[1]
        chat.thread_mark("standby", "claude", "s-app")                          # gone since: still where it went
        again = self.send({"text": "go", "repo": self.app, "cid": "c1"}, tok, key="k1")[1]
        self.assertEqual((again["message"]["id"], self.where(again)), (first["message"]["id"], self.where(first)))
        self.assertEqual(self.where(again)[:2], (tid, "thread"))

    def test_an_agent_names_only_a_conversation_it_opened_or_the_user_lent_it(self):
        tid = self.live("s-app", self.app)
        tok = chat.agent_add("hermes")
        code, got = self.send({"text": "go", "thread": tid}, tok)
        self.assertEqual((code, got["code"]), (403, "not_yours"))
        self.assertIn("wb server token lend hermes --thread <id>", got["error"])
        self.assertTrue(chat.token_lend("hermes", tid))
        code, got = self.send({"text": "go", "thread": tid}, tok)
        self.assertEqual((code, self.where(got)[:2]), (200, (tid, "thread")))
        self.assertTrue(chat.token_lend("hermes", tid, on=False))
        self.assertEqual(self.send({"text": "go", "thread": tid}, tok)[0], 403)  # taken back
        self.assertEqual(self.send({"text": "go", "thread": tid}, chat.agent_add("me", as_user=True))[0], 200)  # the user's own
        self.assertEqual(self.send({"text": "go", "thread": "claude:nobody"}, tok)[0], 404)
        self.assertEqual(self.send({"text": "go", "thread": tid, "repo": self.app}, tok)[0], 400)
        self.assertEqual(self.send({"text": "go", "repo": "src/app"}, tok)[0], 400)  # not absolute

    def test_a_conversation_opened_for_a_token_is_its_own_and_said_headless(self):
        tid = self.live("s-h", self.app, headless=True, by="hermes")
        code, got = self.send({"text": "next step", "thread": tid}, chat.agent_add("hermes"))
        self.assertEqual((code, self.where(got)[:2]), (200, (tid, "headless")))
        chat.thread_register("claude", "s-fire", self.proc(), events=self.proc(), cwd=self.lib, headless=True, by="schedule")
        with self.assertRaisesRegex(ValueError, "a name the thread uses"):
            chat.agent_add("schedule")                                          # a fire's `by` is no token's

    def test_a_token_scoped_to_repositories_reaches_only_them(self):
        tid = self.live("s-app", self.app)
        self.live("s-lib", self.lib)
        tok = chat.agent_add("hermes", repos=[self.app])
        self.assertEqual(chat.agent_tokens()["hermes"]["repos"], [self.app])
        chat.agent_add("pkg", repos=[self.app + "/pkg"])
        self.assertEqual(chat.agent_tokens()["pkg"]["repos"], [self.app + "/pkg"])  # as named, never the repo above
        code, got = self.send({"text": "go"}, tok)                              # naming none: its one
        self.assertEqual((code, self.where(got)[:2]), (200, (tid, "thread")))
        code, got = self.send({"text": "go", "repo": self.lib}, tok)
        self.assertEqual((code, got["code"]), (403, "out_of_scope"))
        chat.token_lend("hermes", "claude:s-lib")
        self.assertEqual(self.send({"text": "go", "thread": "claude:s-lib"}, tok)[1]["code"], "out_of_scope")
        chat.thread_mark("standby", "claude", "s-app")                          # nothing there to take it
        code, got = self.send({"text": "go"}, tok)
        self.assertEqual((code, got["code"]), (409, "no_thread"))               # never another project's listener
        store.write_json(chat.chat_dir() / "listener.json", {"session": "k", "pid": os.getpid(),
                         "start": models._started(os.getpid()), "cwd": self.app, "ts": store.now()})
        self.assertEqual(self.where(self.send({"text": "go"}, tok)[1]), (None, "listener", None))  # one listens there
        two = chat.agent_add("both", repos=[self.app, self.lib])
        self.assertEqual(self.send({"text": "go"}, two)[0], 400)                # which one?

    def test_wb_chat_token_scopes_lends_and_lists_and_only_the_user_lends(self):
        tid = self.live("s-app", self.app)
        with redirect_stderr(io.StringIO()):
            run_wb("chat", "token", "add", "hermes", "--repo", self.app)
        self.assertEqual(chat.agent_tokens()["hermes"]["repos"], [self.app])
        self.assertIn("goes with wb server token add", fails("chat", "token", "list", "--repo", self.app))
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            self.assertIn("only by the user", fails("chat", "token", "lend", "hermes", "--thread", tid))
        self.assertIn("no conversation", fails("chat", "token", "lend", "hermes", "--thread", "claude:nope"))
        self.assertIn("no token named", fails("chat", "token", "lend", "nobody", "--thread", tid))
        self.assertEqual(run_wb("chat", "token", "lend", "hermes", "--thread", tid), f"lent {tid} to hermes\n")
        self.assertIn(f"repos {self.app}  lent {tid}", run_wb("chat", "token", "list"))
        self.assertEqual(chat.agent_tokens()["hermes"]["threads"], [tid])
        run_wb("chat", "token", "unlend", "hermes", "--thread", tid)
        self.assertNotIn("threads", chat.agent_tokens()["hermes"])
        self.assertEqual([t.get("repos") for t in chat.tokens_view()], [[self.app]])


ASK = Path(__file__).resolve().parent.parent / "skill/agents/ask-workbench/scripts"


class Clients(Served):
    """The agents' clients pass the project and say where the request went (#1709)."""

    def env(self, tok) -> dict:
        return {"PATH": os.environ.get("PATH", ""), "WORKBENCH_URL": f"http://localhost:{self.port}",
                "WORKBENCH_TOKEN": tok}

    def test_ask_workbench_sends_the_repo_with_nobody_listening_and_names_the_conversation(self):
        tid = self.live("s-app", self.app)
        p = subprocess.run([sys.executable, "-I", str(ASK / "ask_workbench.py"), "In app: add --json",
                            "--repo", self.app, "--timeout", "1"], env=self.env(chat.agent_add("hermes")),
                           capture_output=True, text=True, timeout=60)
        self.assertIn(f"[to {tid}; open it with: cd {self.app} && claude --resume s-app]", p.stderr)
        self.assertNotIn("no driver is listening (no Claude", p.stderr)          # sent: its conversation takes it
        self.assertEqual([(m["repo"], m["thread"]) for m in chat.thread(stamps=True)], [(self.app, tid)])

    def test_the_mcp_servers_ask_takes_a_repo_and_answers_where_it_went(self):
        tid = self.live("s-app", self.app)
        proc = subprocess.Popen([sys.executable, "-I", str(ASK / "mcp_server.py")], env=self.env(chat.agent_add("hermes")),
                                text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (proc.kill(), proc.wait(), proc.stdout.close(), proc.stdin.close()))

        def rpc(i, method, params):
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params}) + "\n")
            proc.stdin.flush()
            return json.loads(proc.stdout.readline())["result"]
        rpc(1, "initialize", {"protocolVersion": "2025-06-18"})
        ask = next(t for t in rpc(2, "tools/list", {})["tools"] if t["name"] == "ask_workbench")
        self.assertLessEqual({"repo", "thread"}, set(ask["inputSchema"]["properties"]))
        r = rpc(3, "tools/call", {"name": "ask_workbench", "arguments": {"text": "add --json", "repo": self.app}})
        self.assertFalse(r.get("isError"), r)
        self.assertEqual({k: r["structuredContent"][k] for k in ("thread", "routed")}, {"thread": tid, "routed": "thread"})
        self.assertIn(f"to conversation {tid}; the user opens it with cd {self.app}", r["content"][0]["text"])
        r = rpc(4, "tools/call", {"name": "ask_workbench", "arguments": {"text": "x", "repo": "src/app"}})
        self.assertIn("absolute path", r["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
