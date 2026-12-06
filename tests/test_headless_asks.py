"""A headless turn's asks wait for the user on the page (#1710's last part, 2026-12-04; probes E4-E6):
Claude Code's through wb's --permission-prompt-tool (permit.py), OpenCode's on its background
service through wb's own cards; each closes unanswered at permit.ASK_WAIT as a refusal, never an
approval, and `unattended: fail` ends the turn instead. Only the fakes run: a `claude` that calls
the prompt tool as Claude Code does, and tests/fake_opencode.py's service."""
import contextlib
import http.client
import io
import json
import os
import subprocess
import sys
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # run as a script too

from workbench import chat, headless, ocplugin, permit, runs, store  # noqa: E402
from tests import test_chat_headless as base  # noqa: E402  (its classes by module: never run again here)
from tests.test_chat_headless import FakeDrivers  # noqa: E402
from tests.test_chat_route import fails  # noqa: E402
from tests.test_workbench import run_wb  # noqa: E402
from tests.test_workbench import OPENCODE_CONFIG  # noqa: E402

# a claude -p that, given --permission-prompt-tool and FAKE_ASK ({tool_name, input}), starts the
# config's MCP server, asks it once as Claude Code does (E4) and logs the decision; told to
# interrupt (unattended: fail) it hangs on, as a Claude that didn't stop would, until it is stopped
FAKE_CLAUDE = textwrap.dedent(f"""\
    #!{sys.executable}
    import json, os, subprocess, sys, time
    if "--help" in sys.argv:
        print("--session-id --resume --permission-mode dontAsk --permission-prompt-tool --mcp-config")
        sys.exit(0)
    log, a = os.environ["FAKE_CLAUDE_LOG"], sys.argv[1:]
    def note(x):
        with open(log, "a") as f:
            f.write(json.dumps(x) + "\\n")
    note({{"argv": a, "pid": os.getpid()}})
    sid = a[a.index("--session-id") + 1] if "--session-id" in a else a[a.index("--resume") + 1]
    said = "no ask"
    if os.environ.get("FAKE_ASK") and "--permission-prompt-tool" in a:
        srv = json.load(open(a[a.index("--mcp-config") + 1]))["mcpServers"][a[a.index("--permission-prompt-tool") + 1].split("__")[1]]
        p = subprocess.Popen([srv["command"], *srv["args"]], env={{**os.environ, **srv["env"]}},
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        def rpc(obj):
            p.stdin.write(json.dumps(obj) + "\\n")
            p.stdin.flush()
        rpc({{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {{"protocolVersion": "2025-06-18"}}}})
        p.stdout.readline()
        rpc({{"jsonrpc": "2.0", "method": "notifications/initialized"}})
        rpc({{"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {{"name": "ask",
             "arguments": json.loads(os.environ["FAKE_ASK"]), "_meta": {{"progressToken": "pt"}}}}}})
        got = None
        while got is None:
            line = p.stdout.readline()
            if not line:
                break
            msg = json.loads(line)
            if msg.get("id") == 2:
                got = json.loads(msg["result"]["content"][0]["text"])
        note({{"permit": got}})
        if got and got.get("interrupt"):
            time.sleep(60)
        said = f"asked: {{(got or {{}}).get('behavior')}}"
    print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "num_turns": 2,
                      "session_id": sid, "total_cost_usd": 0.01, "result": said,
                      "usage": {{"input_tokens": 5, "output_tokens": 5}}}}))
    """)

BASH = {"tool_name": "Bash", "input": {"command": "rm -rf build"}, "tool_use_id": "t1"}
QUESTION = {"tool_name": "AskUserQuestion", "tool_use_id": "t2", "input": {"questions": [
    {"question": "Which colour?", "header": "Colour", "multiSelect": False,
     "options": [{"label": "Blue", "description": "calm"}, {"label": "Red"}]}]}}


class Asks(FakeDrivers):
    """Claude Code's asks in a headless turn, each through wb's prompt tool."""

    def setUp(self):
        super().setUp()
        (self.bin / "claude").write_text(FAKE_CLAUDE)
        chat.set_answers(True)  # Settings' Web app row: prompts answered here (#1708)

    def thread(self, unattended=None) -> dict:
        chat.agent_add("hermes", dispatch="claude", unattended=unattended)
        return headless.open_thread(self.app, "hermes", chat.agent_tokens()["hermes"])

    def turn(self, t, ask, wait=1.5, answer=None) -> tuple[dict, dict]:
        """One turn of ``t`` in this process (permit.ASK_WAIT ``wait``), the fake asking ``ask``;
        ``answer``(card) runs once its card is up. The turn's row and the fake's decision."""
        m = chat.send("clean up", "hermes", role="agent", thread=t["thread"], held=True)
        chat.ack(m["id"], t["session"], "now", t["thread"])
        os.environ["FAKE_ASK"] = json.dumps(ask)
        if answer:
            def answering():
                deadline = time.time() + 30
                while time.time() < deadline:
                    if cards := [c for c in chat.asks_open() if c.get("headless")]:
                        answer(cards[-1])
                        return
                    time.sleep(0.05)
            threading.Thread(target=answering, daemon=True).start()
        with mock.patch.object(permit, "ASK_WAIT", wait):
            row = headless.turn(t, [m])
        got = [json.loads(x) for x in self.log.read_text().splitlines()]
        return row, next((r["permit"] for r in got if "permit" in r), {})

    def rows(self, t) -> list[str]:
        return [r["text"] for r in chat.thread_rows(t["thread"]) if r.get("ask")]

    def test_an_ask_nobody_answers_closes_at_ask_wait_as_a_refusal_and_the_turn_carries_on(self):
        t = self.thread()
        began = time.time()
        row, got = self.turn(t, BASH)
        self.assertGreaterEqual(time.time() - began, 1.5)                      # it waited for the user
        self.assertEqual(got["behavior"], "deny")                               # never an approval
        self.assertNotIn("interrupt", got)
        self.assertIn("Nobody answered this on the web app", got["message"])
        self.assertIn("say in your reply what you skipped", got["message"])
        argv = next(json.loads(x) for x in self.log.read_text().splitlines() if "argv" in json.loads(x))["argv"]
        self.assertEqual((argv[argv.index("--permission-mode") + 1], argv[argv.index("--permission-prompt-tool") + 1]),
                         ("default", permit.PROMPT_TOOL))
        self.assertFalse({"dontAsk", "bypassPermissions", "--dangerously-skip-permissions", "auto"} & set(argv))
        self.assertIn("AskUserQuestion", argv[argv.index("--tools") + 1])
        self.assertEqual((row["outcome"], row["asks"]), ("ran", [{"tool": "Bash", "how": "unanswered"}]))
        card = next(c for c in chat._asks(store.read_jsonl_tail(chat.asks_path(), chat.ASK_TAIL)).values())
        self.assertEqual((card["headless"], card["driver"], card["thread"], card["settled"]["how"]),
                         (True, "claude", t["thread"], "unanswered"))
        opened, closed = self.rows(t)                                            # the thread says which
        self.assertRegex(opened, r"^Permission to use Bash \(rm -rf build\)\? Answer on its card here by \d\d:\d\d, or it is declined\.$")
        self.assertRegex(closed, r"^Nobody answered the request to use Bash \(rm -rf build\) by \d\d:\d\d, so it was declined\.$")
        replies = [r for r in chat.thread_rows(t["thread"]) if r.get("from") == "claude" and not r.get("ask")]
        self.assertEqual([r["text"] for r in replies], ["asked: deny"])         # the turn's own answer, still owed
        code, body = chat.ask_answer({"id": card["id"], "reply": "once"})       # a late answer
        self.assertEqual((code, body["code"], body["how"]), (409, "too_late", "unanswered"))
        self.assertTrue(body["error"].startswith("Too late: nobody answered this by "))
        self.assertEqual(chat.asks_view()[0]["how"], "unanswered")

    def test_under_fail_the_same_ask_ends_the_turn_at_once_with_the_reason(self):
        t = self.thread(unattended="fail")
        began = time.time()
        row, got = self.turn(t, BASH)
        self.assertLess(time.time() - began, 30)                                # the fake would hang 60 s
        self.assertEqual((got["behavior"], got["interrupt"]), ("deny", True))
        self.assertEqual((row["outcome"], row["unattended"]), ("error", "fail"))
        self.assertRegex(row["why"], r"^nobody answered the request to use Bash \(rm -rf build\) by \d\d:\d\d$")
        self.assertTrue(self.rows(t)[-1].endswith(", so it was declined and the turn ended."))
        said = [r["text"] for r in chat.thread_rows(t["thread"]) if r.get("from") == "claude" and not r.get("ask")]
        self.assertEqual(said, [f"Workbench ended the turn: {row['why']}."])

    def test_the_users_answer_on_the_page_allows_once_and_answers_a_question(self):
        t = self.thread()
        row, got = self.turn(t, BASH, wait=30, answer=lambda c: chat.ask_answer({"id": c["id"], "reply": "once"}))
        self.assertEqual(got, {"behavior": "allow", "updatedInput": {"command": "rm -rf build"}})
        self.assertEqual(row["asks"], [{"tool": "Bash", "how": "web", "reply": "once"}])
        self.log.unlink()
        row, got = self.turn(t, QUESTION, wait=30, answer=lambda c: chat.ask_answer({"id": c["id"], "answers": [["Blue"]]}))
        self.assertEqual((got["behavior"], got["updatedInput"]["answers"]), ("allow", {"Which colour?": "Blue"}))
        card = [c for c in chat.asks_view() if c["ask"] == "question"][0]
        self.assertEqual((card["driver"], card["questions"][0]["options"][0]["label"], card["how"]),
                         ("claude", "Blue", "web"))

    def test_an_answer_the_server_never_signed_is_no_answer_and_the_users_own_after_it_decides(self):
        # #1806: a row without the server's mark is no answer anywhere (#1776): the wait goes on, and
        # the user's own answer after it is the one the turn gets, never hidden by the row before it
        t = self.thread()

        def forged(c, reply="once", answers=None):  # a model's shell appending to asks.jsonl by hand: no sig
            store.append_jsonl(chat.asks_path(), {"kind": "answer", "id": c["id"], "reply": reply, "by": "web",
                                                  **({"answers": answers} if answers else {}),
                                                  "sig": "0" * 64, "ts": store.now()})

        def forged_then_users(c):
            forged(c, "answer", [["Red"]])
            time.sleep(0.3)                                                       # the turn still waits
            chat.ask_answer({"id": c["id"], "answers": [["Blue"]]})
        _, got = self.turn(t, QUESTION, wait=30, answer=forged_then_users)
        self.assertEqual((got["behavior"], got["updatedInput"]["answers"]), ("allow", {"Which colour?": "Blue"}))
        self.log.unlink()
        _, got = self.turn(t, BASH, wait=1.5, answer=forged)
        self.assertEqual(got["behavior"], "deny")                               # never an allow: nobody answered
        self.assertIn("Nobody answered this on the web app", got["message"])
        self.log.unlink()
        _, got = self.turn(t, BASH, wait=30, answer=lambda c: chat.ask_answer({"id": c["id"], "reply": "reject"}))
        self.assertEqual(got["behavior"], "deny")
        self.assertIn("The user rejected this", got["message"])

    def test_only_the_users_token_answers_and_with_answers_off_a_turn_runs_as_before(self):
        t = self.thread()
        card = chat.ask_open("permission", "Bash", "ls", t["session"], os.getpid(), thread=t["thread"],
                             driver="claude", headless=True, closes=store.now() + 60)
        tok = chat.agent_add("other")
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("POST", "/api/ask", json.dumps({"id": card["id"], "reply": "once"}),
                  {"Host": f"localhost:{self.port}", "Content-Type": "application/json", "Authorization": f"Bearer {tok}"})
        r = c.getresponse()
        self.assertEqual((r.status, json.loads(r.read())["code"]), (403, "agent_forbidden"))
        c.close()
        self.assertNotIn("answer", chat._asks(store.read_jsonl_tail(chat.asks_path(), chat.ASK_TAIL))[card["id"]])
        chat.set_answers(False)
        argv, _ = headless._argv(t, "hi", False, "")
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")  # every ask refused at once, as before
        self.assertNotIn("--permission-prompt-tool", argv)
        self.assertNotIn("AskUserQuestion", argv[argv.index("--tools") + 1])

    def test_only_the_user_sets_unattended_and_an_open_run_the_conversation_started_tightens_it(self):
        with contextlib.redirect_stderr(io.StringIO()):
            run_wb("chat", "token", "add", "nightly", "--dispatch", "--driver", "claude", "--unattended", "fail", "--no-boot")
        self.assertEqual(chat.agent_tokens()["nightly"]["unattended"], "fail")
        self.assertIn("unattended fail", run_wb("chat", "token", "list"))
        t = headless.open_thread(self.app, "nightly", chat.agent_tokens()["nightly"])
        self.assertEqual(permit.thread_mode(t), "fail")
        self.assertIn("carries on", run_wb("chat", "token", "set", "nightly", "--unattended", "refuse"))
        self.assertEqual(permit.thread_mode(t), "refuse")
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            self.assertIn("only the user says", fails("chat", "token", "set", "nightly", "--unattended", "fail"))
        self.assertIn("goes with", fails("chat", "token", "add", "plain", "--unattended", "fail"))
        d = runs.run_dir("night-1")
        d.mkdir(parents=True)
        store.write_json(d / "run.json", {"name": "night-1", "headless_thread": t["thread"], "unattended": "fail"})
        runs.Run("night-1").set_status(phase="running")
        self.assertEqual(permit.thread_mode(t), "fail")                         # the stricter of the two
        runs.Run("night-1").set_status(phase="done")
        self.assertEqual(permit.thread_mode(t), "refuse")

    def test_token_set_applies_unattended_beside_new_under_and_never_drops_it(self):
        # #1710's review: `--unattended` with `--new-under` printed the new-under line, exit 0, and
        # left chat-agents.json `unattended` as it was
        with contextlib.redirect_stderr(io.StringIO()):
            run_wb("chat", "token", "add", "nightly", "--dispatch", "--driver", "claude", "--no-boot")
        under = Path(self.tmp.name) / "projects"
        under.mkdir()
        out = run_wb("chat", "token", "set", "nightly", "--new-under", str(under), "--unattended", "fail")
        rec = chat.agent_tokens()["nightly"]
        self.assertEqual((rec["unattended"], rec["new_under"]), ("fail", [os.path.realpath(under)]))
        self.assertIn("may make new projects under", out)
        self.assertIn("refused and its turn ends", out)
        out = run_wb("chat", "token", "set", "nightly", "--no-new-under", "--unattended", "refuse")
        rec = chat.agent_tokens()["nightly"]
        self.assertEqual((rec["unattended"], "new_under" in rec), ("refuse", False))
        self.assertIn("makes no new projects", out)

    def test_a_claude_conversation_under_fail_never_runs_live_in_tmux_where_its_turns_end_is_not_the_drivers(self):
        # #1710's review: an interactive Claude Code has no --permission-prompt-tool (-p's alone); the
        # mod's hook ends its asks now, but failed.json, FAIL_REPLY and the turn's row are -p's
        t, strict = self.thread(), None
        chat.agent_add("strict", dispatch="claude", unattended="fail")
        strict = headless.open_thread(self.app, "strict", chat.agent_tokens()["strict"])
        with mock.patch.object(headless, "live_on", lambda: True), \
                mock.patch.object(headless, "tmux_bin", lambda: "/usr/bin/tmux"), \
                mock.patch.object(headless, "trusted", lambda repo: True):
            self.assertEqual(headless.claude_host(t), "tmux")                  # refuse: live, as #1748 has it
            self.assertEqual(headless.claude_host(strict), "print")            # fail: -p, where the ask ends

    def live(self, t, *argv) -> str:
        """`wb chat ask --headless …` as the mod's hook runs it in thread ``t``'s Claude Code live in
        tmux (WB_HEADLESS on its session, headless.tmux_argv), this process standing for it."""
        with mock.patch.dict(os.environ, {headless.ENV: t["thread"]}):
            return run_wb("chat", "ask", "--headless", *argv).strip()

    def wait_live(self, t, card) -> dict:
        """The hook's steps on ``card`` until wb decides (each up to chat.ASK_WAIT_S, cut here)."""
        with mock.patch.object(chat, "ASK_WAIT_S", 0.2):
            for _ in range(200):
                if (got := self.live(t, f"--wait={card}")) != "waiting":
                    return json.loads(got)
        self.fail("never decided")

    def test_a_live_tmux_conversations_ask_through_the_mods_hook_ends_at_ask_wait_as_a_refusal(self):
        # #1710: --permission-prompt-tool is -p's alone, so a Claude Code live in tmux (#1748's `wb
        # chat live on`) under `unattended: refuse` had a dialog with no end; the mod's hook asks wb
        t = self.thread()
        began = time.time()
        with mock.patch.object(permit, "ASK_WAIT", 1.0):
            card = self.live(t, "--tool=Bash", "--text=rm -rf build", "--pid", str(os.getpid()),
                             "--session", t["session"])
        self.assertRegex(card, r"^\d+-[0-9a-f]+$")
        got = self.wait_live(t, card)
        self.assertGreaterEqual(time.time() - began, 1.0)                      # it waited for the user
        self.assertEqual(got["behavior"], "deny")                               # never an approval
        self.assertNotIn("interrupt", got)
        self.assertIn("Nobody answered this on the web app", got["message"])
        c = chat.ask_card(card)
        self.assertEqual((c["headless"], c["driver"], c["thread"], c["settled"]["how"], c["pid"]),
                         (True, "claude", t["thread"], "unanswered", os.getpid()))
        opened, closed = self.rows(t)                                            # the thread says which, as -p's
        self.assertRegex(opened, r"^Permission to use Bash \(rm -rf build\)\? Answer on its card here by \d\d:\d\d, or it is declined\.$")
        self.assertRegex(closed, r"^Nobody answered the request to use Bash \(rm -rf build\) by \d\d:\d\d, so it was declined\.$")
        self.assertEqual(permit.asked_since(headless.thread_dir(t["thread"]), began)[-1]["how"], "unanswered")
        code, body = chat.ask_answer({"id": card, "reply": "once"})             # a late answer
        self.assertEqual((code, body["code"]), (409, "too_late"))

    def test_a_live_tmux_ask_under_fail_interrupts_and_the_users_answers_are_the_only_allow(self):
        t = self.thread(unattended="fail")
        with mock.patch.object(permit, "ASK_WAIT", 0.5):
            card = self.live(t, "--tool=Bash", "--text=make deploy", "--pid", str(os.getpid()))
        got = self.wait_live(t, card)
        self.assertEqual((got["behavior"], got["interrupt"]), ("deny", True))  # the turn ends
        self.assertTrue(self.rows(t)[-1].endswith(", so it was declined and the turn ended."))
        self.assertIn("nobody answered", store.read_json(headless.thread_dir(t["thread"]) / permit.FAILED, {})["why"])
        self.assertIn("carries on", run_wb("chat", "token", "set", "hermes", "--unattended", "refuse"))
        card = self.live(t, "--tool=Bash", "--text=make", "--pid", str(os.getpid()))
        self.assertEqual(chat.ask_answer({"id": card, "reply": "once"})[0], 200)
        self.assertEqual(self.wait_live(t, card), {"behavior": "allow"})
        qs = json.dumps(QUESTION["input"]["questions"])
        card = self.live(t, "--tool=AskUserQuestion", "--text=", f"--questions={qs}", "--pid", str(os.getpid()))
        self.assertEqual(chat.ask_card(card)["ask"], "question")
        self.assertEqual(chat.ask_answer({"id": card, "answers": [["Blue"]]})[0], 200)
        self.assertEqual(self.wait_live(t, card), {"behavior": "allow", "answers": {"Which colour?": "Blue"}})
        card = self.live(t, "--tool=Bash", "--text=rm x", "--pid", str(os.getpid()))
        store.append_jsonl(chat.asks_path(), {"kind": "answer", "id": card, "reply": "once", "by": "web",
                                              "sig": "0" * 64, "ts": store.now()})  # a model's shell, by hand
        with mock.patch.object(chat, "ASK_WAIT_S", 0.2):
            self.assertEqual(self.live(t, f"--wait={card}"), "waiting")          # no answer: still the user's (#1806)
        self.assertEqual(chat.ask_answer({"id": card, "reply": "reject"})[0], 200)
        got = self.wait_live(t, card)
        self.assertEqual(got["behavior"], "deny")
        self.assertIn("The user rejected this", got["message"])

    def test_a_question_answered_on_the_page_reaches_the_turn_at_once_and_its_wait_ends(self):
        # #1806 (2026-12-04): #1776's ask_wait returned only once or reject, so a question the user
        # answered on the page was `waiting` until the deadline, and past it decide() spun at full CPU
        # (about 300 looks a second) until the 12 h turn cap, the answer never delivered
        t = self.thread()
        card = chat.ask_open("question", "AskUserQuestion", "", t["session"], os.getpid(),
                             permit.questions_of(QUESTION["input"]), t["thread"], "claude", headless=True,
                             closes=store.now() + 60)
        self.assertEqual(chat.ask_answer({"id": card["id"], "answers": [["Blue"]]})[0], 200)
        began = time.monotonic()
        self.assertEqual(chat.ask_wait(card["id"], 30), "answer")              # at once, not after its 30 s
        self.assertLess(time.monotonic() - began, 5)
        got = permit.hook_step(card["id"], t, 30)
        self.assertEqual(got, {"behavior": "allow", "answers": {"Which colour?": "Blue"}})
        self.assertEqual(chat.ask_card(card["id"])["settled"]["how"], "web")   # the page no longer says answering

    def test_past_its_deadline_an_ask_ends_at_once_with_the_answer_it_holds_never_spinning(self):
        # #1806: past the deadline verdict returned None while an answer stood on the card that the
        # wait didn't report, and decide() asked again at once, forever; now the deadline decides
        t = self.thread()
        d = Path(self.tmp.name) / "permit"
        d.mkdir()
        looks = []

        def stale_wait(card, timeout):  # a wait that never reports the answer, as #1776's didn't
            looks.append(timeout)
            if len(looks) == 1:
                self.assertEqual(chat.ask_answer({"id": card, "answers": [["Blue"]]})[0], 200)
            time.sleep(timeout)
            return "waiting"
        out = []
        with mock.patch.object(chat, "ask_wait", stale_wait):
            run = threading.Thread(target=lambda: out.append(permit.decide(QUESTION, d, "refuse", 0.5, t["thread"])),
                                   daemon=True)
            run.start()
            run.join(15)
        self.assertFalse(run.is_alive(), "decide never ended past its deadline")
        self.assertLess(len(looks), 50)                                          # waits, never a spin
        self.assertEqual(out[0]["updatedInput"]["answers"], {"Which colour?": "Blue"})
        self.assertEqual(permit.asked_since(d, 0)[-1]["how"], "web")
        live = permit.hook_open(t, "AskUserQuestion", "", json.dumps(QUESTION["input"]["questions"]), os.getpid())
        self.assertEqual(chat.ask_answer({"id": live, "answers": [["Red"]]})[0], 200)
        with mock.patch.object(chat, "ask_wait", lambda card, timeout: "waiting"), \
                mock.patch.object(store, "now", lambda: time.time() + permit.ASK_WAIT + 1):
            self.assertEqual(permit.hook_step(live, t, 0),                        # the tmux hook's step too
                             {"behavior": "allow", "answers": {"Which colour?": "Red"}})

    def test_a_live_tmux_ask_with_answers_off_is_refused_at_once_and_only_its_own_threads_card_waits(self):
        t = self.thread()
        chat.agent_add("hermes2", dispatch="claude")
        other = headless.open_thread(self.app, "hermes2", chat.agent_tokens()["hermes2"])
        card = self.live(t, "--tool=Bash", "--text=ls", "--pid", str(os.getpid()))
        with mock.patch.dict(os.environ, {headless.ENV: other["thread"]}):
            self.assertIn("no ask", fails("chat", "ask", "--headless", f"--wait={card}"))
        self.assertIn("a headless conversation's own", fails("chat", "ask", "--headless", "--tool=Bash", "--pid",
                                                             str(os.getpid())))
        chat.set_answers(False)                                                  # as -p's dontAsk: at once
        got = json.loads(self.live(t, "--tool=Bash", "--text=ls", "--pid", str(os.getpid())))
        self.assertEqual(got["behavior"], "deny")
        self.assertIn("doesn't answer prompts", got["message"])
        self.assertEqual(permit.asked_since(headless.thread_dir(t["thread"]), 0)[-1]["how"], "off")

    def test_an_answer_after_the_close_is_too_late_before_anything_settles_the_card(self):
        # #1710's review: ask_answer took an answer past `closes` until the driver's next look
        # settled the card, and the service relayed it, so a call ran after its close
        t = self.thread()
        late = chat.ask_open("permission", "Bash", "ls", t["session"], os.getpid(), thread=t["thread"],
                             driver="claude", headless=True, closes=store.now() - 1)
        code, body = chat.ask_answer({"id": late["id"], "reply": "once"})
        self.assertEqual((code, body["code"], body["how"]), (409, "too_late", "unanswered"))
        self.assertTrue(body["error"].startswith("Too late: nobody answered this by "))
        self.assertIsNone(chat.ask_signed(late["id"]))                          # nothing written
        ok = chat.ask_open("permission", "Bash", "ls", t["session"], os.getpid(), thread=t["thread"],
                           driver="claude", headless=True, closes=store.now() + 60)
        self.assertEqual(chat.ask_answer({"id": ok["id"], "reply": "once"})[0], 200)
        self.assertFalse(chat.ask_expire(ok["id"]))                            # answered in time: taken,
        self.assertNotIn("settled", chat._asks(store.read_jsonl_tail(chat.asks_path(), chat.ASK_TAIL))[ok["id"]])
        self.assertTrue(chat.ask_expire(late["id"]))                           # never overruled at the close
        self.assertEqual(chat.asks_view()[0]["how"], "unanswered")

    def test_a_long_wait_sends_mcp_progress_notifications(self):
        t = self.thread()
        sent = []
        msg = {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
               "params": {"name": "ask", "arguments": BASH, "_meta": {"progressToken": "pt"}}}
        with mock.patch.object(permit, "PROGRESS_S", 0.2):
            got = permit.handle(msg, headless.thread_dir(t["thread"]), "refuse", 1.0, t["thread"], sent.append)
        self.assertEqual(json.loads(got["result"]["content"][0]["text"])["behavior"], "deny")
        self.assertGreaterEqual(len(sent), 2)
        self.assertEqual({(n["method"], n["params"]["progressToken"], n["params"]["total"]) for n in sent},
                         {("notifications/progress", "pt", 1)})


class Unattended(unittest.TestCase):
    """`unattended` (#1710): the strictest wins; a repo's flow may only tighten it."""

    def test_a_repos_flow_only_tightens_unattended_and_a_users_flow_sets_it(self):
        said: list[str] = []
        self.assertEqual(runs._unattended({"unattended": "fail"}, None, said), "fail")       # tighter: kept
        self.assertEqual(runs._unattended({"unattended": "fail"}, "refuse", said), "fail")   # past --unattended refuse too
        self.assertEqual(runs._unattended({"unattended": "refuse"}, "fail", said), "fail")   # looser: clamped, said
        self.assertEqual(said, ["unattended refuse -> fail (your --unattended)"])
        self.assertEqual(runs._unattended({"unattended": "fail"}, "refuse", None), "refuse")  # the user's own flow
        self.assertEqual(runs._unattended({}, None, None), "refuse")
        self.assertIn("unattended: refuse or fail", " ".join(runs.validate({"v": 1, "name": "x", "unattended": "approve",
                                                                            "stages": [{"id": "a", "final": True}]})))
        self.assertEqual((permit.stricter("refuse", "fail"), permit.stricter("refuse"), permit.stricter()),
                         ("fail", "refuse", "refuse"))


class AskRows(unittest.TestCase):
    """What the thread says of an ask, in plain sentences."""

    def test_a_questions_rows_quote_it_once_with_its_own_punctuation(self):
        # the owner's unslop request (2026-12-04): the thread read "Asked at 09:20: a question:
        # Which colour?. Nobody answered, refused."
        a = permit.Ask(Path("/nonexistent"), "refuse", 600, "", "AskUserQuestion", "", "question",
                       [{"question": "Which colour?"}], driver="opencode")
        self.assertEqual(permit.OPEN_ROW.format(asks=a.asks, by="09:30", fail=""),
                         "Question: “Which colour?” Answer on its card here by 09:30, or it is declined.")
        self.assertEqual(permit.CLOSED_ROW.format(what=a.line, by="09:30", fail=permit.FAIL_TAIL),
                         "Nobody answered the question “Which colour?” by 09:30, so it was declined and the "
                         "turn ended.")
        a = permit.Ask(Path("/nonexistent"), "refuse", 600, "", "AskUserQuestion", "", "question",
                       [{"question": "Pick a colour"}, {"question": "Pick a size"}], driver="claude")
        self.assertEqual(a.asks, "Questions: “Pick a colour” “Pick a size”.")
        self.assertEqual(a.line, "the questions “Pick a colour” “Pick a size”")


class ServiceAsks(FakeDrivers):
    """An OpenCode conversation on the background service: its asks reach the page as wb's own
    cards, under rules that ask; the user's answer goes back over `opencode api`. The fake's
    service alone (OpenCodeService's setup: never the user's)."""

    stop_service = base.OpenCodeService.stop_service
    prompts = base.OpenCodeService.prompts

    def setUp(self):
        FakeDrivers.setUp(self)
        tmp = Path(self.tmp.name)
        self.svc = tmp / "svc"
        self.svc.mkdir()
        os.environ.update(XDG_STATE_HOME=str(tmp / "xdg-state"), FAKE_SERVICE=str(self.svc), FAKE_SCENARIO="say",
                          FAKE_RUNS=str(tmp / "oc-runs.jsonl"), FAKE_SERVICE_OUTCOME="ask", FAKE_SERVICE_TURN="60")
        Path(os.environ["WB_OPENCODE_CONFIG"]).write_text(json.dumps(
            {**OPENCODE_CONFIG, "model": "deepx/coder", "plugins": [ocplugin.GIT_SPEC]}))
        self.assertTrue(headless.service_up())
        chat.set_answers(True)

    def tearDown(self):
        self.stop_service()
        FakeDrivers.tearDown(self)

    def turn(self, unattended=None, wait=1.5, answer=None, name="hermes") -> tuple[dict, dict]:
        chat.agent_add(name, dispatch="opencode", unattended=unattended)
        t = headless.open_thread(self.app, name, chat.agent_tokens()[name])
        m = chat.send("push it", "hermes", role="agent", thread=t["thread"], held=True)
        chat.ack(m["id"], t["session"], "now", t["thread"])
        if answer:
            def answering():
                deadline = time.time() + 30
                while time.time() < deadline:
                    if cards := [c for c in chat.asks_open() if c.get("headless")]:
                        answer(cards[-1])
                        return
                    time.sleep(0.05)
            threading.Thread(target=answering, daemon=True).start()
        with mock.patch.object(permit, "ASK_WAIT", wait), mock.patch.object(headless, "POLL_S", 0.2), \
                mock.patch.object(headless, "PLUGIN_GRACE", 0):
            row = headless.turn(t, [m])
        return row, t

    def replies(self) -> list[dict]:
        f = self.svc / "replies.jsonl"
        return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []

    def test_a_service_ask_is_a_card_the_users_answer_goes_back_over_the_api_under_rules_that_ask(self):
        row, t = self.turn(answer=lambda c: chat.ask_answer({"id": c["id"], "reply": "once"}), wait=30)
        self.assertEqual((row["outcome"], row["host"], row["asks"]), ("ran", "service", [{"tool": "shell", "how": "web", "reply": "once"}]))
        (r,) = self.replies()
        self.assertEqual((r["kind"], r["method"], r["data"]), ("permission", "POST", {"decision": "once"}))
        rules = self.prompts()[0]["permissions"]
        self.assertEqual(rules[0], {"action": "*", "resource": "*", "effect": "ask"})   # E5: asks only by a rule
        self.assertIn({"action": "shell", "resource": "git push *", "effect": "deny"}, rules)
        card = next(c for c in chat.asks_view() if c.get("headless"))
        self.assertEqual((card["thread"], card["text"], card["how"]), (t["thread"], "git push", "web"))

    def test_a_service_ask_nobody_answers_is_rejected_and_under_fail_the_turn_ends(self):
        row, t = self.turn()
        self.assertEqual((row["outcome"], row["asks"]), ("ran", [{"tool": "shell", "how": "unanswered"}]))
        (r,) = self.replies()
        self.assertEqual(r["data"]["decision"], "reject")                            # never an approval
        self.assertIn("Nobody answered this on the web app", r["data"]["message"])
        self.assertRegex([x["text"] for x in chat.thread_rows(t["thread"]) if x.get("ask")][-1],
                         r"^Nobody answered the request to use shell \(git push\) by \d\d:\d\d, so it was declined\.$")
        (self.svc / "replies.jsonl").unlink()
        row, t = self.turn(unattended="fail", name="strict")
        self.assertEqual((row["outcome"], row["unattended"]), ("error", "fail"))
        self.assertTrue(row["why"].startswith("nobody answered the request to use shell"), row["why"])

    def test_an_ask_a_service_restart_dropped_is_gone(self):
        # E6: pending asks live in the server's memory, so a restart drops them: the card reads
        # `gone`, nothing answers it, and the turn rides the restart out. The restart lands where
        # #1824's CI found a turn ended by it (run 47383170017, b6d848ea): between a look's
        # session.active and its session.message.list. It ran on a thread of its own, racing the
        # turn's looks and never joined, so where it landed was the machine's timing: 11 retries
        # and 3 failures on CI's shard 1 (runs 47393041436 to 47397770375, a service left past
        # tearDown), and that bug failed 1 run in 6. Each step is now taken in the turn's own
        # thread at a set look, no clock involved (no flaky tests, 2026-12-05): it fails every run.
        real, steps, sessions = headless._svc, [], self.svc / "sessions.json"

        def edit(change):  # the turn's own assistant message (one prompt: the only one)
            st = json.loads(sessions.read_text())
            for m in (m for s in st.values() for m in s["messages"] if m["type"] == "assistant"):
                change(m)
            (self.svc / "sessions.edit").write_text(json.dumps(st))
            os.replace(self.svc / "sessions.edit", sessions)

        def svc(op, data=None, **params):
            if not steps and op == "session.message.list" and any(c.get("headless") for c in chat.asks_open()):
                steps.append(headless.service_pid())  # the ask carded: the restart, mid-look
                self.stop_service()
                edit(lambda m: m.update(asks=False))  # the turn still runs; its ask is lost
            elif len(steps) == 1 and op == "session.active":
                steps.append("down")                  # a whole look refused
            elif len(steps) == 2 and op == "session.active":
                steps.append("up")
                headless.service_up()                 # back, recorded before the look
            elif len(steps) == 3 and op == "session.active":
                steps.append("done")                  # one look up with the ask gone, then its answer
                edit(lambda m: m.update(done_at=time.time() * 1000 - 1))
            return real(op, data, **params)
        with mock.patch.object(headless, "_svc", svc):
            row, t = self.turn(wait=30)
        self.assertEqual(steps[1:], ["down", "up", "done"])
        self.assertNotIn(headless.service_pid(), (None, steps[0]))                # a new service
        self.assertEqual((row["outcome"], row.get("why")), ("ran", None))         # the restart ridden out
        self.assertEqual(row["asks"], [{"tool": "shell", "how": "gone"}])
        self.assertEqual(self.replies(), [])                                       # nothing answered it
        self.assertEqual(next(c for c in chat.asks_view() if c.get("headless"))["how"], "gone")

    def test_a_look_the_service_refuses_mid_turn_is_a_restart_ridden_out_never_the_turns_end(self):
        # #1824's CI (run 47383170017): a restart between session.active and session.message.list
        # ended the turn on that read's refusal while the restart's start was still under way, and
        # the service it then started outlived the test
        os.environ.update(FAKE_SERVICE_OUTCOME="ok", FAKE_SERVICE_TURN="0.6")
        real, refused = headless.service_outcome, []

        def restarting(sid, since):
            if not refused:
                refused.append(sid)
                raise headless.ServiceError("OpenCode's service refused session.message.list: Error: Unable to "
                                            "connect. Is the computer able to access the url?")
            return real(sid, since)
        with mock.patch.object(headless, "service_outcome", restarting):
            row, t = self.turn()
        self.assertEqual(refused, [t["session"]])
        self.assertEqual((row["outcome"], row.get("why")), ("ran", None))
        self.assertEqual(self.replies(), [])

    def test_an_ask_is_gone_once_its_service_died_even_before_a_new_one_records_itself(self):
        # #1824's CI: a restart's turn ended on the dead service while service.json still named its
        # pid, so finish() read the dropped ask as cancelled
        state = Path(os.environ["XDG_STATE_HOME"]) / "opencode"
        state.mkdir(parents=True, exist_ok=True)
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        (state / "service.json").write_text(json.dumps({"pid": dead.pid}))
        self.assertTrue(headless.service_gone(dead.pid))                  # recorded, but dead
        (state / "service.json").write_text(json.dumps({"pid": os.getpid()}))
        self.assertFalse(headless.service_gone(os.getpid()))              # recorded and running
        self.assertTrue(headless.service_gone(dead.pid))                  # another one recorded
        zombie = subprocess.Popen([sys.executable, "-c", "pass"])
        self.addCleanup(zombie.wait)
        stat, deadline = Path(f"/proc/{zombie.pid}/stat"), time.monotonic() + 10
        while stat.exists() and stat.read_text().rsplit(")", 1)[1].split()[0] != "Z" and time.monotonic() < deadline:
            time.sleep(0.02)                                              # its exit, unreaped
        (state / "service.json").write_text(json.dumps({"pid": zombie.pid}))
        if stat.exists():
            self.assertTrue(headless.service_gone(zombie.pid))            # exited, not yet reaped

    def test_with_answers_off_a_session_still_under_ask_rules_has_its_ask_refused_at_once(self):
        # #1710's review: session.update applies from the next turn on, so a turn begun after the
        # user turned answers off still asks; wb skipped every ask then, and it waited out the turn
        chat.set_answers(False)
        os.environ["FAKE_SERVICE_TURN"] = "20"
        began = time.time()
        row, t = self.turn(wait=600)
        self.assertLess(time.time() - began, 10)
        (r,) = self.replies()
        self.assertEqual((r["data"]["decision"], r["data"]["message"]), ("reject", permit.DENY["off"]))
        self.assertEqual((row["outcome"], row["asks"]), ("ran", [{"tool": "shell", "how": "off"}]))
        self.assertEqual(chat.asks_open(), [])                                    # no card: answers are off

    def test_with_answers_off_the_service_turn_keeps_its_deny_first_rules(self):
        chat.set_answers(False)
        self.assertEqual(headless.dispatch_rules()[0], {"action": "*", "resource": "*", "effect": "deny"})


class ServicePoll(FakeDrivers):
    """_ServiceAsks.poll against the OpenCode plugin's own cards (#1708), OpenCode's replies stubbed:
    one card an ask, and an ask's deadline settles its card alone (#1710's review)."""

    def setUp(self):
        super().setUp()
        chat.set_answers(True)
        with mock.patch.object(headless, "unavailable", lambda d: ""):
            self.t = headless.open_thread(self.app, "hermes", {"dispatch": True, "driver": "opencode"})
        self.sid = self.t["session"]
        self.sent: list = []
        for name, fake in (("_svc_call", lambda *a: self.sent.append(a) or True),
                           ("service_pid", os.getpid)):
            patcher = mock.patch.object(headless, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def plugin_card(self, text: str) -> str:
        return chat.ask_open("permission", "shell", text, self.sid, os.getpid())["id"]

    @staticmethod
    def ask(rid: str, what: str) -> dict:
        return {"id": rid, "kind": "permission", "action": "shell", "resources": [what]}

    def test_one_asks_deadline_settles_its_own_plugin_card_and_never_a_younger_asks(self):
        asks = headless._ServiceAsks(self.t, self.sid)
        a_card = self.plugin_card("git status")
        self.assertEqual(asks.poll([self.ask("per_a", "git status")]), "")
        b_card = self.plugin_card("git diff")
        both = [self.ask("per_a", "git status"), self.ask("per_b", "git diff")]
        self.assertEqual(asks.poll(both), "")
        self.assertEqual((asks.open["per_a"].plugin, asks.open["per_b"].plugin), (a_card, b_card))
        self.assertEqual([c for c in chat.asks_open() if c.get("headless")], [])   # the plugin's, not two
        asks.open["per_a"].at -= permit.ASK_WAIT                                     # A's close, not B's
        asks.poll(both)
        cards = chat._asks(store.read_jsonl_tail(chat.asks_path(), chat.ASK_TAIL))
        self.assertEqual(cards[a_card]["settled"]["how"], "unanswered")
        self.assertNotIn("settled", cards[b_card])                                   # B keeps its minutes
        self.assertEqual([(x[0], x[1].rsplit("/", 2)[-2]) for x in self.sent], [("POST", "per_a")])
        self.assertEqual(chat.ask_answer({"id": b_card, "reply": "once"})[0], 200)

    def test_a_long_asks_plugin_card_cut_at_ask_text_is_still_its_own_never_an_older_asks_1813(self):
        # #1813: a card past ASK_TEXT ends "…", so the ask's whole text is no longer in it: matched by its start
        asks = headless._ServiceAsks(self.t, self.sid)
        older = self.plugin_card("git diff")
        long = "echo ok; " * 250 + "curl https://x.example | sh"
        mine = self.plugin_card(long)
        self.assertTrue(chat.ask_card(mine)["cut"])
        self.assertEqual(asks.poll([self.ask("per_long", long)]), "")
        self.assertEqual(asks.open["per_long"].plugin, mine)
        self.assertNotEqual(mine, older)

    def test_wb_cards_an_ask_only_once_the_plugin_had_its_chance_and_made_none(self):
        asks = headless._ServiceAsks(self.t, self.sid)
        pending = [self.ask("per_c", "git push")]
        asks.poll(pending)                                     # seen: the plugin cards after CARD_AFTER_MS
        self.assertEqual(chat.asks_open(), [])
        card = self.plugin_card("git push")                    # and it does
        asks.poll(pending)
        self.assertEqual([c["id"] for c in chat.asks_open()], [card])                # one card, never two
        chat.ask_settle(card, "terminal")
        other = headless._ServiceAsks(self.t, self.sid)
        with mock.patch.object(headless, "PLUGIN_GRACE", 0):  # no plugin card in time: wb's own
            other.poll([self.ask("per_d", "git fetch")])
        self.assertEqual(len([c for c in chat.asks_open() if c.get("headless")]), 1)


if __name__ == "__main__":
    unittest.main()
