"""Headless threads (#1710, 2026-12-03; the plan: #1694): a token the user lets dispatch (`wb chat
token add <name> --dispatch`) whose send names a project with no live conversation opens one wb
runs headless, one turn at a time (`claude -p --session-id`, then `--resume`; `opencode run
--session`, never `--auto`), its messages kept from the hosts, its answer and spend its own.
Only the fakes run: a `claude` on PATH that records each call, and tests/fake_opencode.py."""
import contextlib
import io
import json
import os
import signal
import sys
import textwrap
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # run as a script too

from workbench import chat, headless, models, store  # noqa: E402
from tests.test_chat_route import Served, fails  # noqa: E402
from tests.test_workbench import OPENCODE_CONFIG, run_wb  # noqa: E402

# a claude that logs each call (argv, cwd, some of its environment, when it began and ended),
# waits for FAKE_CLAUDE_GATE on its first call when that is set, and prints claude -p's result
FAKE_CLAUDE = textwrap.dedent(f"""\
    #!{sys.executable}
    import json, os, sys, time
    if "--help" in sys.argv:
        print("  --session-id <uuid>  -r, --resume [value]  --permission-mode <mode> (choices: dontAsk)")
        sys.exit(0)
    log = os.environ["FAKE_CLAUDE_LOG"]
    n = sum(1 for _ in open(log)) if os.path.exists(log) else 0
    began = time.time()
    with open(log, "a") as f:
        f.write(json.dumps({{"began": began}}) + "\\n")
    gate = os.environ.get("FAKE_CLAUDE_GATE")
    while gate and n == 0 and not os.path.exists(gate):
        time.sleep(0.05)
    a = sys.argv[1:]
    sid = a[a.index("--session-id") + 1] if "--session-id" in a else a[a.index("--resume") + 1]
    with open(log, "a") as f:
        f.write(json.dumps({{"argv": a, "cwd": os.getcwd(), "began": began, "ended": time.time(),
                            "env": {{k: os.environ.get(k) for k in ("WB_HEADLESS", "AI_AGENT", "WB_ACTOR", "PWD")}}}}) + "\\n")
    print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "num_turns": 3,
                      "session_id": sid, "total_cost_usd": 0.05, "result": "Done: added --json.",
                      "permission_denials": [{{"tool_name": "Edit", "tool_use_id": "t1", "tool_input": {{}}}}],
                      "usage": {{"input_tokens": 10, "output_tokens": 20}}}}))
    """)


def without_real_drivers(path: str, shadow: Path) -> str:
    """``path`` with no real `claude` or `opencode` on it: a directory holding one is replaced by
    ``shadow``'s links to everything else in it, so only the fakes ever run (#1711: a test of
    #1710's let the real claude run through PATH once its fake was gone)."""
    out = []
    for i, d in enumerate(path.split(os.pathsep)):
        if not any(os.access(os.path.join(d or ".", x), os.X_OK) for x in ("claude", "opencode")):
            out.append(d)
            continue
        alt = shadow / str(i)
        alt.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            for e in os.scandir(d):
                if e.name not in ("claude", "opencode"):
                    with contextlib.suppress(OSError):
                        (alt / e.name).symlink_to(e.path)
        out.append(str(alt))
    return os.pathsep.join(out)


class FakeDrivers(Served):
    """A chat server, a fake `claude` that logs each call first on a PATH with no real driver, and
    the headless turns ended with the test; no tests of its own."""

    def setUp(self):
        super().setUp()
        tmp = Path(self.tmp.name)
        self.bin = tmp / "hl-bin"
        self.bin.mkdir()
        (self.bin / "claude").write_text(FAKE_CLAUDE)
        (self.bin / "claude").chmod(0o755)
        self.log = tmp / "claude-calls.jsonl"
        os.environ.update(PATH=f"{self.bin}{os.pathsep}{without_real_drivers(os.environ['PATH'], tmp / 'no-drivers')}",
                          FAKE_CLAUDE_LOG=str(self.log))
        self.addCleanup(self.stop_turns)

    def stop_turns(self):
        """No turn outlives its test: each was waited on, else it is ended here."""
        for d in (chat.chat_dir() / headless.DIR).glob("*"):
            cur = store.read_json(d / "turn.json", None) or {}
            if chat._alive(cur.get("pid"), cur.get("start")):
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(cur["pid"], signal.SIGKILL)

    def calls(self) -> list[dict]:
        rows = [json.loads(x) for x in self.log.read_text().splitlines()] if self.log.exists() else []
        return [r for r in rows if "argv" in r]

    def settled(self, tid, n=1) -> list[dict]:
        """Thread ``tid``'s turns once ``n`` have run and none runs."""
        deadline = time.time() + 60
        while time.time() < deadline:
            if len(headless.turns(tid)) >= n and not headless.running(tid):
                return headless.turns(tid)
            time.sleep(0.05)
        self.fail(f"{tid}: {headless.turns(tid)}, {(headless.thread_dir(tid) / 'turn.log').read_text()}")


class Headless(FakeDrivers):
    def test_a_dispatching_tokens_send_with_nobody_there_opens_a_headless_claude_conversation_it_resumes(self):
        tok = chat.agent_add("hermes", repos=[self.app], dispatch="claude")
        with mock.patch.dict(os.environ, {"AI_AGENT": "someone", "WB_ACTOR": "web"}):  # the server's own: never the turn's
            code, got = self.send({"text": "add --json\nto the CLI"}, tok)
        self.assertEqual(code, 200)
        tid, routed, resume = self.where(got)
        sid = tid.partition(":")[2]
        self.assertEqual((tid.partition(":")[0], routed, resume), ("claude", "headless", f"cd {self.app} && claude --resume {sid}"))
        mid = got["message"]["id"]
        self.assertNotIn(mid, chat.open_work()["messages"])                    # held: no host delivers it
        (chat.chat_dir() / "open.json").unlink()
        self.assertNotIn(mid, chat.open_work()["messages"])                    # nor once open.json is rebuilt
        turn = self.settled(tid)[0]
        call = self.calls()[0]
        argv = call["argv"]
        self.assertEqual(argv[argv.index("--session-id") + 1], sid)
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")   # asks refused, never asked
        self.assertFalse({"--dangerously-skip-permissions", "bypassPermissions", "--resume"} & set(argv))
        self.assertEqual(argv[-2], "--")
        self.assertTrue(argv[-1].startswith(f"A headless workbench conversation in {self.app}: agent hermes wrote"))
        self.assertIn(f"[agent hermes] add --json\n  to the CLI\n[message {mid}: answer with wb chat reply --to {mid}]", argv[-1])
        self.assertEqual((call["cwd"], call["env"]), (self.app, {"WB_HEADLESS": tid, "AI_AGENT": None,
                                                                  "WB_ACTOR": None, "PWD": self.app}))
        self.assertEqual((turn["outcome"], turn["ids"], turn["usd"], turn["denied"]), ("ran", [mid], 0.05, ["Edit"]))
        answer = [r for r in chat.thread_rows(tid) if r["from"] == "claude"]
        self.assertEqual([(r["text"], r["re"], r["to"], r["auto"]) for r in answer],
                         [("Done: added --json.", [mid], ["hermes"], True)])
        self.assertEqual(chat.wait_state(mid, "hermes")["done"], True)       # the agent's wait ends
        t = chat.thread_record(tid)
        self.assertEqual((t["headless"], t["by"], t["title"], t.get("pid")), (True, "hermes", "from hermes", None))
        listed = [json.loads(x) for x in run_wb("chat", "thread", "list").splitlines()]
        self.assertEqual([(x["thread"], x["live"], x["headless"], x["resume"], x["spend_usd"]) for x in listed],
                         [(tid, True, True, resume, 0.05)])
        code, got = self.send({"text": "and a test"}, tok)                    # its own conversation takes the next
        self.assertEqual(self.where(got)[:2], (tid, "headless"))
        self.settled(tid, 2)
        argv = self.calls()[1]["argv"]
        self.assertEqual(argv[argv.index("--resume") + 1], sid)
        self.assertNotIn("--session-id", argv)
        self.assertTrue(argv[-1].startswith("[agent hermes] and a test"))
        self.assertEqual(headless.spend(tid), 0.1)

    def test_a_message_sent_mid_turn_waits_for_it_and_one_turn_runs_at_a_time(self):
        gate = Path(self.tmp.name) / "gate"
        os.environ["FAKE_CLAUDE_GATE"] = str(gate)
        tok = chat.agent_add("hermes", dispatch="claude")
        first = self.send({"text": "one", "repo": self.app}, tok)[1]
        tid = first["thread"]
        deadline = time.time() + 30
        while not self.log.exists() and time.time() < deadline:               # the first turn has begun
            time.sleep(0.05)
        two = self.send({"text": "two", "repo": self.app}, tok)[1]
        three = self.send({"text": "three", "thread": tid}, tok)[1]
        self.assertEqual({two["thread"], three["thread"], two["routed"]}, {tid, "headless"})
        self.assertEqual(headless.start(tid), "running")                       # one writer: no second turn
        self.assertTrue(headless.running(tid))
        gate.touch()
        turns = self.settled(tid, 2)
        self.assertEqual([t["ids"] for t in turns], [[first["message"]["id"]], [two["message"]["id"], three["message"]["id"]]])
        one, both = self.calls()
        self.assertGreaterEqual(both["began"], one["ended"])                    # never two at once
        self.assertIn("[agent hermes] two", both["argv"][-1])
        self.assertIn("[agent hermes] three", both["argv"][-1])
        self.assertIn("--resume", both["argv"])

    def test_opencode_runs_it_as_the_workbench_agent_on_its_own_session_and_never_approves_an_ask(self):
        cfg = Path(os.environ["WB_OPENCODE_CONFIG"])
        cfg.write_text(json.dumps({**OPENCODE_CONFIG, "model": "deepx/coder"}))
        runs = Path(self.tmp.name) / "oc-runs.jsonl"
        os.environ.update(FAKE_SCENARIO="say", FAKE_RUNS=str(runs))
        tok = chat.agent_add("hermes", dispatch="opencode")
        code, got = self.send({"text": "status?", "repo": self.app}, tok)
        tid, routed, resume = self.where(got)
        sid = tid.partition(":")[2]
        self.assertRegex(sid, r"^ses_[0-9a-f]{12}[0-9A-Za-z]{14}$")            # OpenCode's own shape
        self.assertEqual((routed, resume), ("headless", f"cd {self.app} && opencode -s {sid}"))
        self.assertEqual(self.settled(tid)[0]["outcome"], "ran")
        code, got = self.send({"text": "more", "thread": tid}, tok)
        self.settled(tid, 2)
        first, second = [json.loads(x) for x in runs.read_text().splitlines()]
        self.assertEqual(first["argv"][:3], ["run", "--standalone", "--agent"])
        for call in (first, second):
            a = call["argv"]
            self.assertEqual((a[a.index("--session") + 1], call["model"], call["agent"], call["pwd"]),
                             (sid, "deepx/coder", "workbench", self.app))
            self.assertNotIn("--auto", a)                                       # an ask is rejected, never approved
            rules = json.loads(call["content"])["agents"]["workbench"]["permissions"]
            self.assertEqual(rules[0], {"action": "*", "resource": "*", "effect": "deny"})
        self.assertIn("--title", first["argv"])
        self.assertNotIn("--title", second["argv"])
        self.assertTrue(first["prompt"].startswith(f"A headless workbench conversation in {self.app}"))
        self.assertEqual(second["prompt"], "[agent hermes] more\n[message " + got["message"]["id"]
                         + ": answer with wb chat reply --to " + got["message"]["id"] + "]")
        said = [r["text"] for r in chat.thread_rows(tid) if r["from"] == "claude"]
        self.assertEqual(said, ["I will inspect the files."] * 2)
        self.assertEqual(chat.thread_rows(tid)[-1]["driver"], {"tool": "opencode"})

    def test_a_local_orchestrator_model_never_starts_one(self):
        Path(os.environ["WB_OPENCODE_CONFIG"]).write_text(json.dumps({**OPENCODE_CONFIG, "model": "ollama/qwen3.8-27b"}))
        tok = chat.agent_add("hermes", dispatch="opencode")
        self.assertIn("is local", headless.unavailable("opencode"))
        code, got = self.send({"text": "status?", "repo": self.app}, tok)
        self.assertEqual((code, self.where(got)), (200, (None, "listener", None)))  # the queue, as before
        self.assertEqual(chat.threads(), [])
        code, got = self.send({"text": "status?"}, chat.agent_add("scoped", repos=[self.app], dispatch="opencode"))
        self.assertEqual((code, got["code"]), (409, "no_thread"))

    def test_only_a_token_the_user_lets_dispatch_opens_one_and_no_agent_joins_anothers(self):
        plain = chat.agent_add("plain")
        self.assertEqual(self.where(self.send({"text": "go", "repo": self.app}, plain)[1]), (None, "listener", None))
        tid = self.send({"text": "go", "repo": self.app}, chat.agent_add("hermes", dispatch="claude"))[1]["thread"]
        self.settled(tid)
        self.assertEqual(self.where(self.send({"text": "go", "repo": self.app}, plain)[1]), (None, "listener", None))
        other = self.send({"text": "go", "repo": self.app}, chat.agent_add("other", dispatch="claude"))[1]["thread"]
        self.assertNotIn(other, (None, tid))                                     # its own, never hermes's
        self.settled(other)
        self.assertEqual(self.send({"text": "go", "thread": tid}, plain)[1]["code"], "not_yours")
        with redirect_stderr(io.StringIO()):
            run_wb("chat", "token", "add", "cli", "--dispatch", "--driver", "opencode")
        self.assertEqual({k: chat.agent_tokens()["cli"][k] for k in ("dispatch", "driver")}, {"dispatch": True, "driver": "opencode"})
        self.assertIn("cli  agent", run_wb("chat", "token", "list"))
        self.assertIn("dispatch opencode", run_wb("chat", "token", "list"))
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            self.assertIn("only the user lets", fails("chat", "token", "add", "sneaky", "--dispatch"))
        self.assertNotIn("sneaky", chat.agent_tokens())
        self.assertIn("goes with wb chat token add", fails("chat", "token", "add", "x", "--driver", "claude"))
        with mock.patch.dict(os.environ, {"WB_HEADLESS": tid}):
            self.assertIn("never merges", fails("accept", "t-any", "--merge"))

    def test_a_turn_that_cant_run_says_so_to_the_agent_and_doctor_names_each_dispatching_token(self):
        self.assertEqual(headless.doctor_lines(), [])                           # none dispatches: nothing new
        tok = chat.agent_add("hermes", dispatch="claude")
        self.assertEqual(headless.doctor_lines(), [(True, "headless conversations for hermes (claude)")])
        tid = self.send({"text": "go", "repo": self.app}, tok)[1]["thread"]
        self.settled(tid)
        (self.bin / "claude").unlink()                                          # gone since: and never a real one
        os.environ["PATH"] = os.pathsep.join(d for d in os.environ["PATH"].split(os.pathsep)
                                             if not os.access(os.path.join(d or ".", "claude"), os.X_OK))
        mid = self.send({"text": "again", "thread": tid}, tok)[1]["message"]["id"]
        turn = self.settled(tid, 2)[1]
        self.assertEqual((turn["outcome"], turn["why"]), ("error", "claude (Claude Code) isn't on this PATH"))
        said = chat.wait_state(mid, "hermes")
        self.assertEqual(said["done"], True)
        self.assertIn("turn didn't run: claude (Claude Code) isn't on this PATH", said["replies"][-1]["text"])
        self.assertFalse(headless.doctor_lines()[0][0])


def said(*argv) -> tuple[str, str, int]:
    """A wb call's stdout, stderr and exit code."""
    out, err, code = io.StringIO(), io.StringIO(), 0
    with contextlib.redirect_stdout(out), redirect_stderr(err):
        try:
            from workbench import cli
            cli.main(list(argv))
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 1
    return out.getvalue(), err.getvalue(), code


class Attach(FakeDrivers):
    """The way back (#1711, 2026-12-03): every conversation names the command that continues it in
    a terminal, and `wb chat thread attach` takes a headless one over, one writer at a time."""

    def state_threads(self) -> list[dict]:
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", "/api/state", None, {"Host": f"localhost:{self.port}", "Authorization": f"Bearer {chat.token()}"})
        got = json.loads(c.getresponse().read())
        c.close()
        return got.get("threads") or []

    def test_attach_stops_wbs_turns_before_it_prints_the_command_and_the_terminal_then_takes_the_messages(self):
        gate = Path(self.tmp.name) / "gate"
        os.environ["FAKE_CLAUDE_GATE"] = str(gate)
        tok = chat.agent_add("hermes", dispatch="claude")
        first = self.send({"text": "one", "repo": self.app}, tok)[1]
        tid, sid = first["thread"], first["thread"].partition(":")[2]
        deadline = time.time() + 30
        while not self.log.exists() and time.time() < deadline:               # its first turn has begun
            time.sleep(0.05)
        out, err, code = said("chat", "thread", "attach", tid, "--wait", "0.3")
        # one writer: while wb's turn runs, no command, and how long it may still take
        self.assertEqual((out, code), ("", 1))
        self.assertIn(f"wb starts no more turns in {tid}, but its turn has run", err)
        self.assertIn("at the latest): run this again once it ends", err)
        self.assertFalse(chat.dispatched(chat.thread_record(tid)))
        mid = self.send({"text": "two", "thread": tid}, tok)[1]
        self.assertEqual(mid["routed"], "thread")                              # the terminal's, never a turn's
        self.assertIn(mid["message"]["id"], chat.open_work()["messages"])
        gate.touch()
        self.settled(tid)
        out, err, code = said("chat", "thread", "attach", tid)
        self.assertEqual((out.splitlines(), code), ([f"{tid}: wb runs no more turns in it; a message to it now "
                                                    "waits for this terminal", f"cd {self.app} && claude --resume {sid}"], 0))
        self.assertEqual(len(self.calls()), 1)                                 # the second never ran headless
        late = chat.send("raced", "hermes", role="agent", thread=tid, held=True)   # held just before the attach
        self.assertNotIn(late["id"], chat.open_work()["messages"])
        with self.assertRaises(ValueError):
            headless.start(tid)                                                 # the send's start after it
        self.assertIn(late["id"], chat.open_work()["messages"])                 # the hosts', never lost
        # the resumed session registers: the roster's attach, and it is that terminal's conversation
        self.assertEqual(chat.thread_register("claude", sid, self.proc(), events=self.proc(), cwd=self.app), (tid, "attach"))
        t = next(x for x in chat.threads() if x["thread"] == tid)
        self.assertEqual((t["live"], t.get("headless"), chat.dispatched(t)), (True, None, False))
        three = self.send({"text": "three", "repo": self.app}, tok)[1]
        self.assertEqual((three["thread"], three["routed"]), (tid, "thread"))
        self.assertIn(three["message"]["id"], chat.open_work()["messages"])
        self.assertFalse(headless.running(tid))
        self.assertEqual(len(self.calls()), 1)
        listed = [json.loads(x) for x in run_wb("chat", "thread", "list").splitlines()]
        self.assertEqual([(x["thread"], x["resume"], x.get("headless"), x["spend_usd"]) for x in listed],
                         [(tid, f"cd {self.app} && claude --resume {sid}", None, 0.05)])   # what wb's turns cost stays

    def test_every_conversation_names_its_way_back_in_the_list_the_api_and_attach(self):
        claude = self.live("s-app", self.app)
        server = self.proc()
        oc = chat.thread_register("opencode", "ses_0123456789abABCDEFGHIJKLmn", server, cwd=self.lib)[0]
        back = {claude: f"cd {self.app} && claude --resume s-app", oc: f"cd {self.lib} && opencode -s ses_0123456789abABCDEFGHIJKLmn"}
        listed = {x["thread"]: x["resume"] for x in map(json.loads, run_wb("chat", "thread", "list").splitlines())}
        self.assertEqual(listed, back)
        rows = chat.thread_list([{**t, "live": True} for t in chat.threads()], None, [], [])
        self.assertEqual({x["thread"]: x["resume"] for x in rows}, back)        # the page's and the API's list
        self.assertNotIn("headless", rows[0])
        out, err, code = said("chat", "thread", "attach", claude)
        # its Claude Code still runs it: said first, the command still the last line
        self.assertEqual(code, 0)
        self.assertRegex(out, r"^--  Claude \(pid \d+\) still runs it: close it there first")
        self.assertEqual(out.splitlines()[-1], back[claude])
        self.assertIn("no conversation claude:nope", said("chat", "thread", "attach", "claude:nope")[1])
        with mock.patch.dict(os.environ, {"WB_TASK": "t1"}):
            self.assertIn("an agent has no conversation", said("chat", "thread", "attach", claude)[1])

    def test_the_pages_list_carries_each_conversations_resume_while_two_can_take_a_message(self):
        a, b = self.live("s-app", self.app), self.live("s-lib", self.lib)
        got = {t["thread"]: t.get("resume") for t in self.state_threads()}
        self.assertEqual(got, {a: f"cd {self.app} && claude --resume s-app", b: f"cd {self.lib} && claude --resume s-lib"})


if __name__ == "__main__":
    unittest.main()
