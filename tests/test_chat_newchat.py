"""New chat (#1713, 2026-12-03; the plan's M7, #1694): the user starts an orchestrator conversation
from the web app, in a project Workbench knows and on a driver installed here, and wb runs it
headless (#1710's machinery). Opt-in (chat.json `new_chat`, Settings' New chat row, `wb chat newchat
on|off`), off by default; POST /api/thread/new is the user's own click, never an agent token's; never
a second orchestrator on the GPU. Only the fakes run: the `claude` test_chat_headless writes, and
tests/fake_opencode.py, with every PATH directory that holds a real `claude` or `opencode` left out."""
import http.client
import json
import os
import shutil
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # run as a script too

from workbench import chat, cli, settings, store  # noqa: E402
from tests import test_chat_headless as headless_tests  # noqa: E402  (a module: its tests aren't run again here)
from tests.test_chat_route import Served, fails  # noqa: E402
from tests.test_workbench import OPENCODE_CONFIG, run_wb  # noqa: E402


class NewChat(Served):
    """A chat server (test_chat_route's), test_chat_headless's fake claude and turn cleanup, and no
    real driver on PATH."""

    stop_turns, calls, settled = (headless_tests.Headless.stop_turns, headless_tests.Headless.calls,
                                     headless_tests.Headless.settled)

    def setUp(self):
        super().setUp()
        tmp = Path(self.tmp.name)
        self.bin = tmp / "hl-bin"
        self.bin.mkdir()
        (self.bin / "claude").write_text(headless_tests.FAKE_CLAUDE)
        (self.bin / "claude").chmod(0o755)
        # a turn starts keep_awake's Windows side on WSL: test_chat_headless's fake powershell.exe,
        # never Windows' own, whose cold start outlived tearDown there (run 47361350863, 2026-12-04)
        headless_tests.fake_powershell(self.bin)
        self.log = tmp / "claude-calls.jsonl"
        os.environ.update(PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}", FAKE_CLAUDE_LOG=str(self.log))
        self.addCleanup(self.stop_turns)
        # a real claude or opencode never runs here: a directory that holds one is left out of PATH,
        # unless it is the system's own (it holds `sh`: /usr/bin, where both may live too), and the
        # fakes' directory, first, holds both names (OpenCode's runs go to WB_OPENCODE_BIN's fake)
        (self.bin / "opencode").write_text(f"#!{sys.executable}\nimport sys\nsys.exit('not the fake: wb ran opencode by PATH')\n")
        (self.bin / "opencode").chmod(0o755)
        os.environ["PATH"] = os.pathsep.join(
            d for d in os.environ["PATH"].split(os.pathsep)
            if d == str(self.bin) or os.access(os.path.join(d or ".", "sh"), os.X_OK)
            or not any(os.access(os.path.join(d or ".", b), os.X_OK) for b in ("claude", "opencode")))
        self.assertEqual((shutil.which("claude"), shutil.which("opencode")),
                         (str(self.bin / "claude"), str(self.bin / "opencode")))
        self.commands = Path(os.environ["WB_COMMANDS"])
        self.commands.write_text(json.dumps({"repos": {self.app: {}}}))  # the project Workbench knows

    def call(self, method, path, body=None, tok=None) -> tuple[int, dict]:
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request(method, path, json.dumps(body) if body is not None else None, {
            "Host": f"localhost:{self.port}", "Content-Type": "application/json",
            "Authorization": f"Bearer {tok or chat.token()}"})
        r = c.getresponse()
        out = (r.status, json.loads(r.read() or b"{}"))
        c.close()
        return out

    def test_off_by_default_the_page_is_told_nothing_and_no_conversation_starts(self):
        code, state = self.call("GET", "/api/state")
        self.assertEqual(code, 200)
        self.assertNotIn("new_chat", state)                                     # the page makes nothing of it
        self.assertFalse(self.call("GET", "/api/thread/new")[1]["on"])
        code, got = self.call("POST", "/api/thread/new", {"repo": self.app, "driver": "claude", "text": "hi"})
        self.assertEqual((code, got["code"]), (403, "new_chat_off"))
        self.assertEqual((chat.threads(live=False), self.calls()), ([], []))
        self.assertEqual(run_wb("chat", "newchat").strip(), "web app New chat: off (default)")

    def test_the_users_click_opens_a_headless_conversation_in_a_known_project_and_its_first_reply_comes_back(self):
        chat.set_new_chat(True)
        self.assertIs(self.call("GET", "/api/state")[1]["new_chat"], True)
        code, opts = self.call("GET", "/api/thread/new")
        self.assertEqual(code, 200)
        self.assertEqual(opts["projects"], [{"repo": self.app, "name": "app"}])  # commands.json's; lib is none
        self.assertEqual((opts["drivers"][0], opts["driver"]), ({"driver": "claude", "ok": True}, "claude"))
        code, got = self.call("POST", "/api/thread/new", {"repo": self.app + "/pkg", "driver": "claude",
                                                          "text": "Add  --json\nto the CLI", "cid": "c-1"})
        self.assertEqual(code, 200, got)
        tid, sid = got["thread"], got["thread"].partition(":")[2]
        self.assertEqual((got["routed"], got["resume"]), ("headless", f"cd {self.app} && wb attach"))  # wb runs it: attach, never a second writer (#1748)
        t = chat.thread_record(tid)
        self.assertEqual((t["headless"], t["by"], t["title"], t["repo"], t.get("pid")),
                         (True, "user", "Add --json to the CLI", self.app, None))
        mid = got["message"]["id"]
        self.assertEqual((got["message"]["from"], got["message"]["thread"]), ("user", tid))
        self.assertNotIn(mid, chat.open_work()["messages"])                     # held: no host delivers it
        turn = self.settled(tid)[0]
        argv = self.calls()[0]["argv"]
        self.assertEqual(argv[argv.index("--session-id") + 1], sid)
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")
        self.assertTrue(argv[-1].startswith(f"A headless workbench conversation in {self.app}: the user started "
                                            "it from the web app (New chat) and wrote the message(s) below"), argv[-1])
        self.assertTrue(argv[-1].endswith("[web chat] Add  --json\nto the CLI"))
        self.assertEqual((turn["ids"], turn["usd"]), ([mid], 0.05))
        said = [r for r in chat.thread_rows(tid) if r["from"] == "claude"]
        self.assertEqual([(r["text"], r["re"]) for r in said], [("Done: added --json.", [mid])])
        # the page lists it, the one conversation that can take a message: headless, its resume and spend
        code, state = self.call("GET", "/api/state")
        self.assertEqual([(x["thread"], x["headless"], x["resume"], x["spend_usd"]) for x in state["threads"]],
                         [(tid, True, got["resume"], 0.05)])
        self.assertIn(tid, {m.get("thread") for m in state["messages"]})
        # the same click again (a retry): the conversation it opened, never a second
        again = self.call("POST", "/api/thread/new", {"repo": self.app, "driver": "claude", "text": "Add  --json\nto the CLI",
                                                      "cid": "c-1"})[1]
        self.assertEqual((again["thread"], again["message"]["id"]), (tid, mid))
        self.assertEqual([x["thread"] for x in chat.threads(live=False)], [tid])
        # an agent's send to the project never joins the user's conversation
        tok = chat.agent_add("hermes", repos=[self.app])
        self.assertNotEqual(self.send({"text": "status?"}, tok)[1].get("thread"), tid)

    def test_a_cid_sent_again_with_another_project_or_message_is_refused_never_answered_with_the_first_conversation(self):
        # #1796 (2026-12-04): Start kept its id across an edit (its answer lost, then another project
        # and other words), and the server took the edited request for a retry: it answered with the
        # first conversation, the page said "Started in" the other project, and its words were lost
        chat.set_new_chat(True)
        self.commands.write_text(json.dumps({"repos": {self.app: {}, self.lib: {}}}))
        first = {"repo": self.app, "driver": "claude", "text": "Alpha work", "cid": "c-1"}
        code, got = self.call("POST", "/api/thread/new", first)
        self.assertEqual(code, 200, got)
        self.settled(got["thread"])
        for edit in ({"repo": self.lib}, {"text": "Beta work"}, {"driver": "opencode"}):
            code, said = self.call("POST", "/api/thread/new", {**first, **edit})
            self.assertEqual((code, said.get("code")), (409, "cid_reused"), edit)
            self.assertIn("another request", said["error"])
        self.assertEqual([t["thread"] for t in chat.threads(live=False)], [got["thread"]])
        # the same request again (its project named by a subdirectory too) is still a retry
        code, again = self.call("POST", "/api/thread/new", {**first, "repo": self.app + "/pkg"})
        self.assertEqual((code, again["thread"], again["message"]["id"]), (200, got["thread"], got["message"]["id"]))

    def test_only_a_project_workbench_knows_and_a_driver_that_can_run_here(self):
        chat.set_new_chat(True)
        for repo in (self.lib, "app", "/"):                                     # never a path typed in
            code, got = self.call("POST", "/api/thread/new", {"repo": repo, "driver": "claude", "text": "hi"})
            self.assertEqual((code, got["code"]), (400, "unknown_project"), repo)
        code, got = self.call("POST", "/api/thread/new", {"repo": self.app, "driver": "claude", "text": "hi", "model": "x"})
        self.assertEqual(code, 400)
        self.assertEqual(self.call("POST", "/api/thread/new", {"repo": self.app, "driver": "codex", "text": "hi"})[0], 400)
        # OpenCode's orchestrator model local: listed off with why, refused (no second orchestrator on the GPU)
        Path(os.environ["WB_OPENCODE_CONFIG"]).write_text(json.dumps({**OPENCODE_CONFIG, "model": "ollama/qwen3.8-27b"}))
        oc = next(d for d in self.call("GET", "/api/thread/new")[1]["drivers"] if d["driver"] == "opencode")
        self.assertFalse(oc["ok"])
        self.assertIn("is local", oc["why"])
        code, got = self.call("POST", "/api/thread/new", {"repo": self.app, "driver": "opencode", "text": "hi"})
        self.assertEqual((code, got["code"]), (409, "driver_unavailable"))
        self.assertIn("second orchestrator on the GPU", got["error"])
        self.assertEqual((chat.threads(live=False), self.calls()), ([], []))
        # the projects: the live conversations', then the tasks', then commands.json's, each once
        self.live("s-lib", self.lib)
        store.Task("t-one").dir.mkdir(parents=True)
        store.write_json(store.Task("t-one").dir / "task.json", {"name": "t-one", "repo": self.app + "/pkg", "created_at": 1})
        self.commands.write_text(json.dumps({"repos": {self.app: {}, "/no/such/dir": {}}}))
        self.assertEqual(chat.known_projects(), [self.lib, self.app])

    def test_an_agent_token_is_refused_and_a_delegate_speaks_as_the_user(self):
        chat.set_new_chat(True)
        agent = chat.agent_add("hermes", dispatch="claude")
        code, got = self.call("POST", "/api/thread/new", {"repo": self.app, "driver": "claude", "text": "hi"}, agent)
        self.assertEqual((code, got["code"]), (403, "agent_forbidden"))
        self.assertIn("a new conversation is the user's own click", got["error"])
        self.assertEqual(self.call("GET", "/api/thread/new", tok=agent)[0], 403)
        self.assertTrue(chat.user_only("POST", "/api/thread/new"))
        self.assertEqual(chat.threads(live=False), [])
        delegate = chat.agent_add("phone", as_user=True)
        code, got = self.call("POST", "/api/thread/new", {"repo": self.app, "driver": "claude", "text": "hi"}, delegate)
        self.assertEqual(code, 200, got)
        self.assertEqual((got["message"]["from"], got["message"]["via"]), ("user", "phone"))
        self.settled(got["thread"])

    def test_only_the_user_turns_it_on_and_settings_new_chat_row_runs_wb_chat_newchat(self):
        self.assertEqual(run_wb("chat", "newchat", "on").strip(), "web app New chat: on")
        self.assertIs(json.loads(Path(os.environ["WB_CHAT_CONFIG"]).read_text())["new_chat"], True)
        self.assertEqual(settings.current("newchat"), "on")
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            self.assertIn(cli.NEWCHAT_REFUSED, fails("chat", "newchat", "on"))
            self.assertEqual(run_wb("chat", "newchat", "off").strip(), "web app New chat: off (default)")
        self.assertNotIn("new_chat", json.loads(Path(os.environ["WB_CHAT_CONFIG"]).read_text()))
        self.assertIn("on or off", fails("chat", "newchat", "maybe"))
        self.assertEqual(settings.key_for(["chat", "newchat", "on"]), ("newchat", "on"))
        self.assertEqual(settings.current("newchat"), "off")


if __name__ == "__main__":
    unittest.main()
