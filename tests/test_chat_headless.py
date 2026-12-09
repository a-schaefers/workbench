"""Headless threads (#1710, 2026-12-03; the plan: #1694): a token the user lets dispatch (`wb chat
token add <name> --dispatch`) whose send names a project with no live conversation opens one wb
runs headless, one turn at a time (`claude -p --session-id`, then `--resume`; `opencode run
--session`, never `--auto`), its messages kept from the hosts, its answer and spend its own.
Only the fakes run: a `claude` on PATH that records each call, and tests/fake_opencode.py."""
import contextlib
import http.client
import io
import json
import os
import shlex
import signal
import subprocess
import sys
import textwrap
import threading
import time
import unittest
import uuid
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # run as a script too

from workbench import chat, cli, headless, models, routes, ocplugin, store, studio, upstream  # noqa: E402
from tests.test_chat_route import Served, fails  # noqa: E402
from tests.test_workbench import (OPENCODE_CONFIG, ROLE_AUTH, ROLE_CATALOG, Base, run_wb,  # noqa: E402
                                  wait_phase)

# a claude that logs each call (argv, cwd, some of its environment, when it began and ended),
# waits for FAKE_CLAUDE_GATE on its first call when that is set, and prints claude -p's stream-json
# (its init names the model it runs: --model's, else fixture-own); a --model of FAKE_CLAUDE_NO_MODEL
# is one the API hasn't, ended as Claude Code 2.1.332 ends it (the driver's eighth review, 2026-12-05)
FAKE_CLAUDE = textwrap.dedent(f"""\
    #!{sys.executable}
    import json, os, sys, time
    if "--help" in sys.argv:
        print("  --session-id <uuid>  -r, --resume [value]  --permission-mode <mode> (choices: dontAsk)")
        sys.exit(0)
    if "-p" not in sys.argv:  # interactive, as wb's tmux host runs it (#1748's PR 5): registers as its mod does
        a = sys.argv[1:]
        sid = a[a.index("--session-id") + 1] if "--session-id" in a else a[a.index("--resume") + 1]
        with open(os.environ["FAKE_CLAUDE_LOG"], "a") as f:
            f.write(json.dumps({{"tui": a, "cwd": os.getcwd(), "pid": os.getpid(),
                                "env": {{k: os.environ.get(k) for k in ("WB_HEADLESS", "PWD", "TMUX")}}}}) + "\\n")
        time.sleep(float(os.environ.get("FAKE_TUI_DELAY") or 0))  # a Claude Code slow to start (#1772)
        if os.environ.get("FAKE_TUI_REGISTER", "1") == "1":
            sys.path.insert(0, {str(Path(__file__).resolve().parent.parent)!r})
            from workbench import cli
            try:
                cli.main(["chat", "thread", "--session", sid, "--pid", str(os.getpid()), "--events",
                          str(os.getpid()), "--cwd", os.getcwd()])
            except SystemExit:
                pass
        while True:
            time.sleep(1)
    log = os.environ["FAKE_CLAUDE_LOG"]
    n = sum(1 for _ in open(log)) if os.path.exists(log) else 0
    began = time.time()
    with open(log, "a") as f:
        f.write(json.dumps({{"began": began, "pid": os.getpid()}}) + "\\n")
    # stream-json (#1748, E14): an event a line, a tool call before the gate, the result last
    on = sys.argv[sys.argv.index("--model") + 1] if "--model" in sys.argv else "fixture-own"
    print(json.dumps({{"type": "system", "subtype": "init", "model": on}}), flush=True)
    print(json.dumps({{"type": "assistant", "message": {{"id": f"msg{{n}}", "content": [
        {{"type": "tool_use", "name": "Bash", "input": {{"command": "wb wait t-ab12"}}}}]}}}}), flush=True)
    gate = os.environ.get("FAKE_CLAUDE_GATE")
    while gate and n == 0 and not os.path.exists(gate):
        time.sleep(0.05)
    a = sys.argv[1:]
    sid = a[a.index("--session-id") + 1] if "--session-id" in a else a[a.index("--resume") + 1]
    with open(log, "a") as f:
        f.write(json.dumps({{"argv": a, "cwd": os.getcwd(), "began": began, "ended": time.time(),
                            "env": {{k: os.environ.get(k) for k in ("WB_HEADLESS", "AI_AGENT", "WB_ACTOR", "PWD")}}}}) + "\\n")
    if os.environ.get("FAKE_CLAUDE_IN_USE") and "--session-id" in a:  # the session exists (E15)
        print(f"Error: Session ID {{sid}} is already in use.", file=sys.stderr)
        sys.exit(1)
    if os.environ.get("FAKE_CLAUDE_LIMIT"):  # the 5-hour limit (2026-12-05): refused, its window's reset said
        print(json.dumps({{"type": "rate_limit_event", "rate_limit_info": {{"status": "rejected",
                          "resetsAt": int(os.environ["FAKE_CLAUDE_LIMIT"]), "rateLimitType": "five_hour"}}}}))
        print(json.dumps({{"type": "assistant", "error": "rate_limit", "message": {{"id": "msg-limit", "content": [
            {{"type": "text", "text": "You've hit your 5-hour limit"}}]}}}}))
        print(json.dumps({{"type": "result", "subtype": "success", "is_error": True, "num_turns": 1, "session_id": sid,
                          "result": "You've hit your 5-hour limit · resets 3:10pm", "usage": {{}}}}))
        sys.exit(1)
    if os.environ.get("FAKE_CLAUDE_NO_MODEL") == on:
        print(json.dumps({{"type": "result", "subtype": "success", "is_error": True, "api_error_status": 404,
                          "session_id": sid, "total_cost_usd": 0, "num_turns": 1,
                          "result": f"There's an issue with the selected model ({{on}}). It may not exist or you may not have access to it."}}))
        sys.exit(1)
    print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "num_turns": 3,
                      "session_id": sid, "total_cost_usd": 0.05, "result": "Done: added --json.",
                      "permission_denials": [{{"tool_name": "Edit", "tool_use_id": "t1", "tool_input": {{}}}}],
                      "usage": {{"input_tokens": 10, "output_tokens": 20}}}}))
    """)


# Windows' powershell.exe as keep_awake sees it on WSL (hardware.powershell: PATH first): holds
# cli.WINDOWS_AWAKE until its stdin closes, at once; anything else (a GPU read) answers nothing
FAKE_POWERSHELL = """#!/bin/sh
case "$*" in *SetThreadExecutionState*) exec cat >/dev/null ;; esac
"""


def fake_powershell(d: Path) -> None:
    """FAKE_POWERSHELL as ``d``/powershell.exe (``d`` on PATH before Windows' own)."""
    (d / "powershell.exe").write_text(FAKE_POWERSHELL)
    (d / "powershell.exe").chmod(0o755)


# a tmux that never runs one (#1748's PR 5): each call logged; `new-session` starts its command
# (the fake claude above) detached with the session's -c and -e, the pane's text is
# FAKE_TMUX_DIR/<name>.pane (else FAKE_TMUX_SCREEN, else an idle Claude Code), attached terminals
# <name>.attached; `kill-session` ends the command
FAKE_TMUX = textwrap.dedent(f"""\
    #!{sys.executable}
    import json, os, signal, subprocess, sys
    d = os.environ["FAKE_TMUX_DIR"]
    a = sys.argv[1:]
    with open(os.path.join(d, "calls.jsonl"), "a") as f:
        f.write(json.dumps(a) + "\\n")
    if a == ["-V"]:
        print("tmux 3.8")
        sys.exit(0)
    if a[:2] != ["-L", "wb"]:  # wb's own server, never the user's
        sys.exit(64)
    cmd, rest = a[2], a[3:]
    name = rest[rest.index("-t") + 1].lstrip("=").rstrip(":") if "-t" in rest else ""
    def alive(name):
        try:
            s = json.load(open(os.path.join(d, name + ".json")))
            os.kill(s["pid"], 0)
            return s
        except (OSError, ValueError):
            return None
    def text(name, ext, default):
        p = os.path.join(d, name + ext)
        return open(p).read() if os.path.exists(p) else default
    if cmd == "new-session":
        name, env = rest[rest.index("-s") + 1], dict(os.environ)
        for i, x in enumerate(rest[:rest.index("--")]):
            if x == "-e":
                k, _, v = rest[i + 1].partition("=")
                env[k] = v
        p = subprocess.Popen(rest[rest.index("--") + 1:], cwd=rest[rest.index("-c") + 1], env=env,
                             start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        json.dump({{"pid": p.pid}}, open(os.path.join(d, name + ".json"), "w"))
    elif cmd == "has-session":
        sys.exit(0 if alive(name) else 1)
    elif cmd == "capture-pane":
        if not alive(name):
            sys.exit(1)
        print(text(name, ".pane", os.environ.get("FAKE_TMUX_SCREEN") or "> \\n  ? for shortcuts"))
    elif cmd == "display-message":
        s = alive(name)
        if not s:
            sys.exit(1)
        print(rest[-1].replace("#{{session_attached}}", text(name, ".attached", "0").strip())
              .replace("#{{pane_pid}}", str(s["pid"])))
    elif cmd == "kill-session":
        s = alive(name)
        if not s:
            sys.exit(1)
        os.kill(s["pid"], signal.SIGTERM)
        os.unlink(os.path.join(d, name + ".json"))
    elif cmd != "attach-session":
        sys.exit(1)
    """)


# an `agy` that never runs one either (#2042): each call logged (`--help` included), a turn prints
# the JSON schedule.agy_outcome reads, its `conversation_id` the one FAKE_AGY_CONVERSATION names
# (the fake's first turn), and waits for FAKE_AGY_GATE when set, before it says anything
FAKE_AGY = textwrap.dedent(f"""\
    #!{sys.executable}
    import json, os, sys, time
    d = os.environ["FAKE_AGY_DIR"]
    with open(os.path.join(d, "calls.jsonl"), "a") as f:
        f.write(json.dumps(sys.argv[1:]) + "\\n")
    if "--help" in sys.argv:
        sys.exit(0)
    if "-p" in sys.argv and os.environ.get("FAKE_AGY_GATE"):
        parent = os.getppid()
        deadline = time.monotonic() + float(os.environ.get("FAKE_AGY_GATE_DEADLINE") or 120)
        while not os.path.exists(os.path.join(d, "gate")):
            if time.monotonic() >= deadline or os.getppid() in (0, 1) or os.getppid() != parent:
                sys.exit(0)
            time.sleep(0.05)
    name = os.environ.get("FAKE_AGY_CONVERSATION") or "366b2aa0-655f-49d6-965c-8599bf02d984"
    print(json.dumps({{"conversation_id": name, "status": "SUCCESS", "response": "Done: agy.",
                      "num_turns": 1, "usage": {{"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}}}}))
    """)


def without_real_drivers(path: str, shadow: Path) -> str:
    """``path`` with no real `claude`, `opencode`, `tmux` or `agy` on it: a directory holding one is
    replaced by ``shadow``'s links to everything else in it, so only the fakes ever run (#1711: a
    test of #1710's let the real claude run through PATH once its fake was gone; #1748's PR 5: no
    test starts a real tmux server; #2042: none a real `agy`)."""
    out = []
    for i, d in enumerate(path.split(os.pathsep)):
        if not any(os.access(os.path.join(d or ".", x), os.X_OK) for x in ("claude", "opencode", "tmux", "agy")):
            out.append(d)
            continue
        alt = shadow / str(i)
        alt.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            for e in os.scandir(d):
                if e.name not in ("claude", "opencode", "tmux", "agy"):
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
        (self.bin / "agy").write_text(FAKE_AGY)  # #2042: its turn's JSON, the conversation id it names
        (self.bin / "agy").chmod(0o755)
        self.agy_dir = tmp / "agy-calls"
        self.agy_dir.mkdir()
        os.environ.update(FAKE_AGY_DIR=str(self.agy_dir), FAKE_AGY_CONVERSATION=str(uuid.uuid4()))
        os.environ.pop("FAKE_AGY_GATE", None)  # a test's own (#2042): never one left set to hold a turn
        # keep_awake's Windows side on WSL (#777): a turn starts one, and the real powershell.exe
        # reads the pipe that ends with the turn only after its start-up and Add-Type, cold up to
        # past tearDown's 15 s (the nightly's wsl job, run 47361350863, 2026-12-04: a process's
        # first two tests here failed naming it); this one ends with the turn, as a warm one does
        fake_powershell(self.bin)
        self.log = tmp / "claude-calls.jsonl"
        os.environ.update(PATH=f"{self.bin}{os.pathsep}{without_real_drivers(os.environ['PATH'], tmp / 'no-drivers')}",
                          FAKE_CLAUDE_LOG=str(self.log),
                          CLAUDE_CONFIG_DIR=str(tmp / "claude-config"))  # Claude Code's trust: the test's, never the user's
        self.addCleanup(self.stop_turns)

    def stop_turns(self):
        """No turn outlives its test: each was waited on, else it is ended here. A cleanup, so
        after tearDown: until 2026-12-07 Base.tearDown had put the user's environment back by
        then, and this looked through the user's own conversations (and would have ended a turn
        of theirs) and never the test's; in the test's own it meets index.json.lock too."""
        for d in (chat.chat_dir() / headless.DIR).glob("*"):
            if not d.is_dir():
                continue
            cur = store.read_json(d / "turn.json", None) or {}
            if chat._alive(cur.get("pid"), cur.get("start")):
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(cur["pid"], signal.SIGKILL)
            if chat._alive(cur.get("child"), cur.get("child_start")):         # a turn its driver left (#1801)
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(cur["child"], signal.SIGKILL)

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
        # one wb opened for an agent is opened through wb attach, which waits for its turn (#1748: two
        # `claude --resume` writers fork it); the raw command is wb attach's own, and thread attach's
        self.assertEqual((tid.partition(":")[0], routed, resume), ("claude", "headless", f"cd {self.app} && wb attach"))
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

    def test_a_held_message_to_a_busy_headless_conversation_can_be_withdrawn_and_never_runs(self):
        # #1919: POST /api/send with held=True on a headless thread never enters open.json, so
        # withdraw() returned "not waiting" (HTTP 409) and headless.drive ran it as the next turn.
        gate = Path(self.tmp.name) / "gate"
        os.environ["FAKE_CLAUDE_GATE"] = str(gate)
        wbu = chat.agent_add("helper", as_user=True, repos=[self.app], dispatch="claude")
        first = self.send({"text": "one", "repo": self.app}, wbu)[1]
        tid, mid1 = first["thread"], first["message"]["id"]
        deadline = time.time() + 30
        while not self.log.exists() and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(self.log.exists())

        def api(method: str, path: str, body=None, tok=None) -> tuple[int, dict]:
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            c.request(method, path, json.dumps(body) if body is not None else None, {
                "Host": f"localhost:{self.port}", "Content-Type": "application/json",
                "Authorization": f"Bearer {tok or chat.token()}"})
            r = c.getresponse()
            out = (r.status, json.loads(r.read() or b"{}"))
            c.close()
            return out

        code, two = self.send({"text": "never run this", "thread": tid}, wbu)
        self.assertEqual(code, 200)
        mid2 = two["message"]["id"]
        self.assertNotIn(mid2, chat.open_work()["messages"])
        st = api("GET", "/api/state")[1]
        row2 = next(m for m in st["messages"] if m["id"] == mid2)
        self.assertIsNone(row2["received"])
        self.assertNotIn("withdrawn", row2)
        self.assertEqual(api("POST", "/api/withdraw", {"id": mid1}, wbu)[0], 409)   # Turn 1 already took mid1
        code, got = api("POST", "/api/withdraw", {"id": mid2}, wbu)
        self.assertEqual((code, got["withdrawn"]), (200, True))
        self.assertEqual(headless.waiting(tid), [])
        st = api("GET", "/api/state")[1]
        row2 = next(m for m in st["messages"] if m["id"] == mid2)
        self.assertIsNone(row2["received"])
        self.assertIsInstance(row2["withdrawn"], float)
        self.assertEqual(api("POST", "/api/withdraw", {"id": mid2}, wbu)[0], 409)   # already withdrawn
        gate.touch()
        turns = self.settled(tid, 1)
        time.sleep(0.2)                                                             # no second turn starts
        self.assertEqual([t["ids"] for t in turns], [[mid1]])
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(headless.turns(tid), turns)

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
        self.assertEqual((routed, resume), ("headless", f"cd {self.app} && wb attach"))
        self.assertEqual(chat.resume_command(chat.thread_record(tid)), f"cd {self.app} && opencode -s {sid}")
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

    def test_a_set_model_claude_cant_find_runs_the_turn_on_its_own_and_reads_as_refused(self):
        # the driver's eighth review, 2026-12-05: a typo'd model failed every turn ("Workbench couldn't
        # run the turn: success."), and GET /api/driver said it ran next
        os.environ["FAKE_CLAUDE_NO_MODEL"] = "opsu"
        tok = chat.agent_add("hermes", repos=[self.app], dispatch="claude")
        tid = self.send({"text": "one"}, tok)[1]["thread"]
        self.settled(tid)
        chat.driver_set({"thread": tid}, model="opsu")
        ts = chat.driver_setting({"thread": tid})["ts"]
        self.send({"text": "two", "thread": tid}, tok)
        second = self.settled(tid, 2)[1]
        self.assertEqual((second["outcome"], second["refused"], second["set_ts"], second["model"]),
                         ("ran", "opsu", ts, "fixture-own"))
        model = lambda a: a[a.index("--model") + 1] if "--model" in a else None  # noqa: E731
        self.assertEqual([model(c["argv"]) for c in self.calls()], [None, "opsu", None])  # once more, without it
        answers = [r["text"] for r in chat.thread_rows(tid) if r["from"] == "claude" and not r.get("note")]
        self.assertEqual(answers[-1], "Done: added --json.")
        self.assertEqual(chat.driver_view({"thread": tid}), {"tool": "claude", "model": "fixture-own", "effort": None})
        # an effort since: the set model tried again, as the hosts do (one refusal rule: the driver's
        # ninth review, 2026-12-05), and refused again
        chat.driver_set({"thread": tid}, effort="high")
        self.assertEqual(chat.driver_view({"thread": tid}), {"tool": "claude", "model": "opsu", "effort": "high"})
        self.send({"text": "three", "thread": tid}, tok)
        third = self.settled(tid, 3)[2]
        self.assertEqual([model(c["argv"]) for c in self.calls()][3:], ["opsu", None])
        self.assertEqual((third["outcome"], third["refused"], third["effort"]), ("ran", "opsu", "high"))
        self.assertEqual(chat.driver_view({"thread": tid}), {"tool": "claude", "model": "fixture-own", "effort": "high"})

    def test_a_set_opencode_model_it_cant_find_runs_the_turn_on_the_pin_and_reads_as_refused(self):
        # the driver's eighth review, 2026-12-05: `opencode run -m typo/model` exited 1 on every turn
        Path(os.environ["WB_OPENCODE_CONFIG"]).write_text(json.dumps({**OPENCODE_CONFIG, "model": "deepx/coder"}))
        runs = Path(self.tmp.name) / "oc-runs.jsonl"
        os.environ.update(FAKE_SCENARIO="say", FAKE_RUNS=str(runs), WB_FAKE_API="deepx/typo=nokey")
        tok = chat.agent_add("hermes", dispatch="opencode")
        tid = self.send({"text": "status?", "repo": self.app}, tok)[1]["thread"]
        self.settled(tid)
        chat.driver_set({"thread": tid}, model="deepx/typo")
        ts = chat.driver_setting({"thread": tid})["ts"]
        self.send({"text": "more", "thread": tid}, tok)
        second = self.settled(tid, 2)[1]
        self.assertEqual((second["outcome"], second["refused"], second["set_ts"], second["model"]),
                         ("ran", "deepx/typo", ts, "deepx/coder"))
        self.assertEqual(chat.driver_view({"thread": tid}), {"tool": "opencode", "model": "deepx/coder", "effort": None})
        self.send({"text": "again", "thread": tid}, tok)                     # not tried again on this setting
        self.settled(tid, 3)
        ran = [json.loads(x)["model"] for x in runs.read_text().splitlines()]
        self.assertEqual(ran[1:], ["deepx/typo", "deepx/coder", "deepx/coder"])

    def test_a_set_opencode_model_it_cant_find_never_falls_back_on_a_local_pin(self):
        # the driver's ninth review, 2026-12-05: the run again on the session's own took a local pin
        # unchecked, a second orchestrator on the GPU behind a typo'd model
        cfg = Path(os.environ["WB_OPENCODE_CONFIG"])
        cfg.write_text(json.dumps({**OPENCODE_CONFIG, "model": "deepx/coder"}))
        runs = Path(self.tmp.name) / "oc-runs.jsonl"
        os.environ.update(FAKE_SCENARIO="say", FAKE_RUNS=str(runs), WB_FAKE_API="deepx/typo=nokey")
        tok = chat.agent_add("hermes", dispatch="opencode")
        tid = self.send({"text": "status?", "repo": self.app}, tok)[1]["thread"]
        self.settled(tid)
        cfg.write_text(json.dumps({**OPENCODE_CONFIG, "model": "ollama/qwen3.8-27b"}))   # pinned local since
        chat.driver_set({"thread": tid}, model="deepx/typo")
        ts = chat.driver_setting({"thread": tid})["ts"]
        self.send({"text": "more", "thread": tid}, tok)
        second = self.settled(tid, 2)[1]
        self.assertEqual((second["outcome"], second["refused"], second["set_ts"], second.get("model")),
                         ("error", "deepx/typo", ts, None))
        self.assertIn("is local", second["why"])
        self.assertEqual([json.loads(x)["model"] for x in runs.read_text().splitlines()][1:], ["deepx/typo"])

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
        self.assertIn("goes with wb server token add", fails("chat", "token", "add", "x", "--driver", "claude"))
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
        self.assertIn("Workbench couldn't run the turn: claude (Claude Code) isn't on this PATH", said["replies"][-1]["text"])
        self.assertFalse(headless.doctor_lines()[0][0])

    def test_a_turn_refused_at_the_usage_limit_answers_the_agent_with_an_error_row_its_wait_ends_on(self):
        # 2026-12-05: Claude Code's 5-hour limit left four of an agent's messages owed for good
        tok = chat.agent_add("hermes", dispatch="claude")
        os.environ["FAKE_CLAUDE_LIMIT"] = "1800003000"
        self.addCleanup(os.environ.pop, "FAKE_CLAUDE_LIMIT", None)
        code, got = self.send({"text": "go", "repo": self.app}, tok)
        tid, mid = got["thread"], got["message"]["id"]
        turn = self.settled(tid)[0]
        self.assertEqual((turn["outcome"], turn["error"], turn["resets_at"]), ("error", "usage_limit", 1800003000.0))
        said = chat.wait_state(mid, "hermes")
        row = said["replies"][-1]
        self.assertEqual((said["done"], row["kind"], row["code"], row["retry"], row["resets_at"], row["re"]),
                         (True, "error", "usage_limit", "manual", 1800003000.0, [mid]))
        self.assertEqual(row["text"], "Workbench couldn't run the turn: You've hit your 5-hour limit · resets 3:10pm.")
        self.assertEqual(chat.owed_list(tid), [])                                  # settled: the agent sends it again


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
                         [(tid, f"cd {self.app} && wb attach", None, 0.05)])   # what wb's turns cost stays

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


def roster_kinds(tid: str) -> list[str]:
    return [r["kind"] for r in store.thread_rows() if r["thread"] == tid]


class Lineage(FakeDrivers):
    """Always-on dispatch (#1748, 2026-12-03): a conversation wb opened for a token stays that
    token's (`dispatch`), wb runs it again once a terminal that took it over is gone, and a turn on
    OpenCode's service, where WB_HEADLESS can't reach, is still known as the conversation's."""

    def opened(self, tok, text="go") -> tuple[str, str]:
        got = self.send({"text": text, "repo": self.app}, tok)[1]
        self.settled(got["thread"])
        return got["thread"], got["message"]["id"]

    def test_a_tokens_send_a_day_later_carries_its_own_conversation_on(self):
        tok = chat.agent_add("hermes", dispatch="claude")
        tid, _ = self.opened(tok)
        with mock.patch.object(headless, "IDLE_HOURS", 0):                     # a day later: no longer live
            self.assertFalse(next(t for t in chat.threads() if t["thread"] == tid)["live"])
            got = self.send({"text": "and now", "repo": self.app}, tok)[1]
        self.assertEqual((got["thread"], got["routed"]), (tid, "headless"))    # the same conversation, never a new one
        self.settled(tid, 2)
        self.assertEqual([t["thread"] for t in chat.threads(live=False)], [tid])
        self.assertIn("--resume", self.calls()[1]["argv"])

    def test_an_attached_then_exited_thread_gets_one_dispatch_row_on_the_next_send(self):
        tok = chat.agent_add("hermes", dispatch="claude")
        tid, _ = self.opened(tok)
        sid = tid.partition(":")[2]
        term, events = (subprocess.Popen(["sleep", "300"]) for _ in range(2))  # its terminal, and its wb events
        self.addCleanup(term.kill), self.addCleanup(events.kill)
        self.assertEqual(chat.thread_register("claude", sid, term.pid, events=events.pid, cwd=self.app), (tid, "attach"))
        held = self.send({"text": "while you're here", "repo": self.app}, tok)[1]
        self.assertEqual((held["thread"], held["routed"]), (tid, "thread"))   # the terminal's
        self.assertIn(held["message"]["id"], chat.open_work()["messages"])
        term.kill(), term.wait(), events.kill(), events.wait()                  # the terminal closed
        t = chat.thread_record(tid)
        self.assertTrue(chat.dispatched(t) and t["dispatch"] == "hermes")       # the lineage outlived the attach
        back = self.send({"text": "carry on", "thread": tid}, tok)[1]
        self.assertEqual((back["thread"], back["routed"]), (tid, "headless"))
        turns = self.settled(tid, 2)
        self.assertEqual(turns[1]["ids"], [held["message"]["id"], back["message"]["id"]])  # none lost
        self.send({"text": "more", "thread": tid}, tok)
        self.settled(tid, 3)
        self.assertEqual(roster_kinds(tid), ["open", "attach", "dispatch"])     # one hand-back row
        self.assertIsNone(chat.thread_record(tid).get("pid"))

    def test_a_clear_or_resume_in_the_terminal_that_took_a_tokens_conversation_never_hands_it_the_users_new_one(self):
        # #1774 (2026-12-04): the user's /clear (or in-process /resume) in the Claude Code that
        # attached the token's conversation was aliased into it, `dispatch` kept, so the token's
        # next send ran `claude -p --resume <the user's own session>` with the agent's message
        tok = chat.agent_add("hermes", dispatch="claude")
        tid, _ = self.opened(tok)
        sid = tid.partition(":")[2]
        term, events = (subprocess.Popen(["sleep", "300"]) for _ in range(2))
        self.addCleanup(term.kill), self.addCleanup(events.kill)
        self.assertEqual(chat.thread_register("claude", sid, term.pid, events=events.pid, cwd=self.app), (tid, "attach"))
        mine = "0b5e7c1a-2f3d-4e5f-8a9b-0c1d2e3f4a5b"                          # the user's /clear in that terminal
        new, kind = chat.thread_register("claude", mine, term.pid, events=events.pid, cwd=self.app)
        self.assertEqual((new, kind), (f"claude:{mine}", "open"))              # a thread of its own, never an alias
        self.assertNotIn("dispatch", chat.thread_record(new))
        t = chat.thread_record(tid)
        self.assertEqual((t["session"], t["state"], t.get("pid")), (sid, "on", None))   # wb's again, no host
        older = "1c2d3e4f-5a6b-4c7d-8e9f-a0b1c2d3e4f5"                         # then a /resume to an older one of the user's
        self.assertEqual(chat.thread_register("claude", older, term.pid, events=events.pid, cwd=self.app)[0], new)
        term.kill(), term.wait(), events.kill(), events.wait()                  # the terminal closed
        self.assertIsNone(chat.thread_state_for(new, "hermes"))                # never reported as the token's
        back = self.send({"text": "carry on", "repo": self.app}, tok)[1]
        self.assertEqual((back["thread"], back["routed"]), (tid, "headless"))
        self.settled(tid, 2)
        argv = self.calls()[-1]["argv"]
        self.assertEqual(argv[argv.index("--resume") + 1], sid)                # its own conversation, resumed
        self.assertEqual(chat.thread_record(tid)["session"], sid)

    def test_a_tokens_conversation_the_terminal_left_is_wbs_again_while_that_terminal_still_runs(self):
        # #1774's second review (2026-12-04): only stood by, the token's thread kept the terminal's
        # pid, so while that Claude Code ran (now in the user's new conversation) a send naming
        # the thread waited there for good, said "taken over at the computer", and one naming the
        # project went to the user's new conversation, answered from it
        tok = chat.agent_add("hermes", dispatch="claude")
        tid, _ = self.opened(tok)
        sid = tid.partition(":")[2]
        term, events = self.proc(), self.proc()
        self.assertEqual(chat.thread_register("claude", sid, term, events=events, cwd=self.app), (tid, "attach"))
        mine = "3e4f5a6b-7c8d-4e9f-a0b1-c2d3e4f5a6b7"                          # the user's /clear, the terminal still open
        self.assertEqual(chat.thread_register("claude", mine, term, events=events, cwd=self.app),
                         (f"claude:{mine}", "open"))
        t = chat.thread_record(tid)
        self.assertEqual((t["state"], t.get("pid"), chat.live_host(t), chat.dispatched(t)), ("on", None, False, True))
        self.assertEqual(roster_kinds(tid), ["open", "attach", "standby", "dispatch"])
        self.assertNotIn("Taken over", chat.thread_state_for(tid, "hermes")["say"])
        got = self.send({"text": "status?", "repo": self.app}, tok)[1]       # its project: its own, never the user's
        self.assertEqual((got["thread"], got["routed"]), (tid, "headless"))
        self.settled(tid, 2)
        back = self.send({"text": "and now", "thread": tid}, tok)[1]         # named: run, never held for the terminal
        self.assertEqual((back["thread"], back["routed"]), (tid, "headless"))
        self.settled(tid, 3)
        for c in self.calls()[1:]:
            self.assertEqual(c["argv"][c["argv"].index("--resume") + 1], sid)
        with self.assertRaises(chat.ClaimRefused):                             # never the user's conversation's to take
            chat.claim(back["message"]["id"], "listener", f"claude:{mine}")
        self.assertEqual(roster_kinds(tid), ["open", "attach", "standby", "dispatch"])   # one hand-back row

    def test_a_process_that_resumed_a_tokens_conversation_unregistered_opens_its_next_one_as_its_own(self):
        # #1774: `claude --resume <its id>` with workbench mode off leaves it first in the
        # process's ledger, never registered; the mode on after a /clear took the ledger's first
        # as the thread to attach, and the new session became the token's conversation
        tok = chat.agent_add("hermes", dispatch="claude")
        tid, _ = self.opened(tok)
        sid, term = tid.partition(":")[2], self.proc()
        store.note_claude_session(sid, str(term))                              # the ledger's first, the token's
        mine = "2d3e4f5a-6b7c-4d8e-9fa0-b1c2d3e4f5a6"
        self.assertEqual(chat.thread_register("claude", mine, term, events=self.proc(), cwd=self.app),
                         (f"claude:{mine}", "open"))
        t = chat.thread_record(tid)
        self.assertEqual((t["session"], t.get("pid"), chat.dispatched(t)), (sid, None, True))

    def test_a_standby_younger_than_the_grace_holds_the_thread_for_its_terminal(self):
        tok = chat.agent_add("hermes", dispatch="claude")
        tid, _ = self.opened(tok)
        self.assertIsNone(headless.stop(tid, 0))                                # wb chat thread attach
        got = self.send({"text": "wait for it", "thread": tid}, tok)[1]
        self.assertEqual(got["routed"], "thread")                               # the resume is still launching
        self.assertNotIn("dispatch", roster_kinds(tid))
        with mock.patch.object(chat, "STANDBY_GRACE", 0):                       # no terminal came
            got = self.send({"text": "anyone?", "thread": tid}, tok)[1]
            self.assertEqual(got["routed"], "headless")
            self.settled(tid, 2)
        self.assertEqual(roster_kinds(tid), ["open", "standby", "dispatch"])

    def test_an_opencode_session_id_alone_is_known_as_the_conversation_and_refused_merge(self):
        tok = chat.agent_add("hermes", dispatch="claude")
        tid, _ = self.opened(tok)
        sid = tid.partition(":")[2]
        index = store.read_json(chat.chat_dir() / headless.DIR / headless.INDEX, {})
        self.assertEqual((index[sid]["thread"], index[sid]["by"]), (tid, "hermes"))
        for k in ("WB_HEADLESS", "CLAUDE_CODE_SESSION_ID", "OPENCODE_SESSION_ID"):
            os.environ.pop(k, None)
        with mock.patch.dict(os.environ, {"OPENCODE_SESSION_ID": sid}):        # the service's shell: no WB_HEADLESS
            self.assertEqual(headless.caller_thread()["thread"], tid)
            self.assertIn(f"a headless conversation ({tid}) never merges", fails("accept", "t-any", "--merge"))
            with mock.patch.dict(os.environ, {"WB_TASK": "t-1"}):              # an agent is no conversation
                self.assertIsNone(headless.caller_thread())
        with mock.patch.dict(os.environ, {"OPENCODE_SESSION_ID": "ses_another"}):
            self.assertIsNone(headless.caller_thread())
            self.assertNotIn("never merges", fails("accept", "t-any", "--merge"))

    def test_another_sessions_adopt_is_refused_while_the_conversations_own_id_adopts(self):
        from workbench import cli
        tok = chat.agent_add("hermes", dispatch="claude")
        tid, _ = self.opened(tok)
        sid = tid.partition(":")[2]
        with mock.patch.dict(os.environ, {"WB_HEADLESS": tid, "CLAUDE_CODE_SESSION_ID": sid}):
            self.assertEqual(cli._owner_keys()["headless_thread"], tid)       # wb start's task.json
        gone = subprocess.Popen(["true"]); gone.wait()                          # its turn's claude -p, ended
        t = store.Task("t-hl")
        t.dir.mkdir(parents=True)
        spec = {"name": "t-hl", "created_at": store.now(), "repo": self.app, "cwd": self.app, "session": sid,
                "claude_pid": gone.pid, "headless_thread": tid}
        store.write_json(t.dir / "task.json", spec)
        t.set_status(phase="review", round=1)
        self.assertFalse(cli._owner_gone(spec))                                 # its owner is the conversation
        self.assertEqual(cli._scope([store.Task("t-hl")], self.app, ["s-near"])[0], [])   # no session near takes it
        claimer = subprocess.Popen(["sleep", "60"]); self.addCleanup(claimer.kill)
        said = fails("adopt", "t-hl", "--session", "s-near", "--pid", str(claimer.pid))
        self.assertIn(f"t-hl belongs to the conversation from hermes wb runs headless ({tid}): "
                      f"cd {self.app} && wb attach takes it over", said)
        self.assertIn("adopted t-hl", run_wb("adopt", "t-hl", "--session", sid, "--pid", str(claimer.pid)))
        chat.thread_mark("close", "claude", sid)                                # once closed, it is anyone's
        self.assertTrue(cli._owner_gone({**spec, "claude_pid": gone.pid}))

    def test_the_conversations_own_host_adopts_none_of_the_users_tasks_and_sees_its_own_threads_work_alone(self):
        # #1815 (2026-12-04): the fence above kept other sessions off a conversation's tasks, and
        # nothing kept the conversation off theirs: its tmux host adopted the user's ended session's
        # task near its project, and its turns' `wb status` listed the user's tasks and runs as its own
        import argparse
        from workbench import runs
        tok = chat.agent_add("hermes", dispatch="claude")
        tid, _ = self.opened(tok)
        sid = tid.partition(":")[2]
        gone = subprocess.Popen(["true"]); gone.wait()                          # every recorded process ended
        for name, extra in (("t-user", {"session": "s-user", "claude_pid": gone.pid}), ("t-hand", {}),
                            ("t-own", {"session": "s-turn", "claude_pid": gone.pid, "headless_thread": tid})):
            t = store.Task(name)
            t.dir.mkdir(parents=True)
            store.write_json(t.dir / "task.json", {"name": name, "created_at": store.now(), "repo": self.app,
                                                   "cwd": self.app, **extra})
            t.set_status(phase="review", round=1)
        for name, extra in (("r-user", {}), ("r-own", {"session": "s-turn", "headless_thread": tid})):
            runs.run_dir(name).mkdir(parents=True)
            store.write_json(runs.run_dir(name) / "run.json", {"name": name, "repo": self.app, "cwd": self.app, **extra})
        claimer = subprocess.Popen(["sleep", "60"]); self.addCleanup(claimer.kill)
        names = lambda xs: sorted(x.name for x in xs)                          # noqa: E731
        with mock.patch.dict(os.environ, {"WB_HEADLESS": tid, "CLAUDE_CODE_SESSION_ID": sid}):
            said = fails("adopt", "t-user", "--session", sid, "--pid", str(claimer.pid))
            self.assertIn(f"t-user isn't this conversation's: a conversation wb runs for an agent ({tid}) "
                          "takes none of the user's tasks", said)
            mine, others = cli._scope([store.Task(n) for n in ("t-user", "t-hand", "t-own")], self.app, [sid])
            self.assertEqual((names(mine), names(others)), (["t-own"], ["t-hand", "t-user"]))
            scoped = runs._runs_in_scope(argparse.Namespace(repo=self.app, session=[sid], all_sessions=False))
            self.assertEqual(names(scoped), ["r-own"])
            self.assertIn("adopted t-own", run_wb("adopt", "t-own", "--session", sid, "--pid", str(claimer.pid)))
        self.assertIn("adopted t-user", run_wb("adopt", "t-user", "--session", "s-near", "--pid", str(claimer.pid)))
        self.assertEqual(names(cli._scope([store.Task("t-hand")], self.app, ["s-near"])[0]), ["t-hand"])


class NewProject(FakeDrivers):
    """A new project from a dispatch (#1748): a token the user lets make projects under a directory
    (`--new-under`) names one that doesn't exist; wb makes it, and its first turn writes CLAUDE.md."""

    def setUp(self):
        super().setUp()
        self.root = Path(self.tmp.name) / "repos"
        self.root.mkdir()

    def test_a_send_naming_a_new_project_under_new_under_makes_it_with_one_commit_and_says_created(self):
        tok = chat.agent_add("hermes", dispatch="claude", new_under=[str(self.root)])
        want = self.root / "my_new_project"
        code, got = self.send({"text": "a CLI that greets", "repo": str(want)}, tok)
        self.assertEqual((code, got["routed"], got.get("created")), (200, "headless", True))
        self.assertTrue((want / ".git").is_dir())
        log = subprocess.run(["git", "-C", str(want), "log", "--format=%s"], capture_output=True, text=True).stdout
        self.assertEqual(log.splitlines(), ["Initial commit"])
        self.settled(got["thread"])
        first = self.calls()[0]["argv"][-1]
        self.assertTrue(first.startswith(f"A headless workbench conversation in {want}"))
        self.assertIn("This project is new: wb made it, empty, for this conversation. First write its CLAUDE.md", first)
        self.assertEqual(chat.thread_record(got["thread"])["created"], True)
        again = self.send({"text": "and a test", "repo": str(want)}, tok)[1]  # its own, made once
        self.assertEqual((again["thread"], again.get("created")), (got["thread"], True))
        self.settled(got["thread"], 2)
        self.assertNotIn("This project is new", self.calls()[1]["argv"][-1])

    def test_a_new_project_elsewhere_badly_named_or_without_new_under_is_refused(self):
        tok = chat.agent_add("hermes", dispatch="claude", new_under=[str(self.root)])
        elsewhere = Path(self.tmp.name) / "other" / "x"
        code, got = self.send({"text": "go", "repo": str(elsewhere)}, tok)
        self.assertEqual((code, got.get("code")), (403, "not_allowed_here"))
        self.assertIn(f"only under {self.root.resolve()}", got["error"])
        for bad in (".x", "-x", "a b"):
            code, got = self.send({"text": "go", "repo": str(self.root / bad)}, tok)
            self.assertEqual((code, got.get("code")), (400, "bad_name"), bad)
        code, got = self.send({"text": "go", "repo": str(self.root / "x")}, chat.agent_add("plain", dispatch="claude"))
        self.assertEqual((code, got.get("code")), (403, "not_allowed_here"))
        self.assertEqual(list(self.root.iterdir()), [])                       # nothing made
        scoped = chat.agent_add("scoped", repos=[str(self.root)], dispatch="claude", new_under=[str(self.root)])
        code, got = self.send({"text": "go"}, scoped)
        self.assertEqual((code, got.get("code")), (400, "name_the_project"))
        with self.assertRaises(ValueError):
            chat.agent_add("nodispatch", new_under=[str(self.root)])
        from workbench import cli
        with mock.patch.object(cli, "_identity", lambda d: False):
            code, got = self.send({"text": "go", "repo": str(self.root / "y")}, tok)
        self.assertEqual((code, got.get("code")), (409, "cannot_create"))
        self.assertIn("user.name", got["error"])

    def test_a_new_project_under_a_home_kept_in_git_is_made_never_the_home_itself(self):
        # #1775 (2026-12-04): named_repo walked up from the missing ~/repos/newproj to ~'s .git,
        # so ~ "existed", nothing was made, and the token's conversation opened in the home
        home = Path(self.tmp.name) / "home"
        (home / "repos").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(home)], check=True)
        ident = {f"GIT_{w}_{k}": v for w in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "T"), ("EMAIL", "t@localhost"))}
        with mock.patch.dict(os.environ, {"HOME": str(home), **ident}):
            tok = chat.agent_add("hermes", dispatch="claude", new_under=["~/repos"])
            code, got = self.send({"text": "build X", "repo": "~/repos/newproj"}, tok)
            want = home / "repos" / "newproj"
            self.assertEqual((code, got["routed"], got.get("created")), (200, "headless", True))
            self.assertTrue((want / ".git").is_dir())
            t = chat.thread_record(got["thread"])
            self.assertEqual((t["repo"], t["cwd"]), (str(want), str(want)))
            self.settled(got["thread"])
            self.assertTrue(self.calls()[0]["argv"][-1].startswith(f"A headless workbench conversation in {want}"))
            (home / "repos" / "empty").mkdir()                                 # an empty directory there too
            code, got = self.send({"text": "go", "repo": str(home / "repos" / "empty")}, tok)
            self.assertEqual((code, got.get("created")), (200, True))
            self.assertTrue((home / "repos" / "empty" / ".git").is_dir())
            self.settled(got["thread"])
            scoped = chat.agent_add("scoped", repos=["~/repos"], dispatch="claude", new_under=["~/repos"])
            code, got = self.send({"text": "go"}, scoped)
            self.assertEqual((code, got.get("code")), (400, "name_the_project"))   # never ~ out of scope
        mono = Path(self.tmp.name) / "mono"
        (mono / "work").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(mono)], check=True)
        with self.assertRaisesRegex(ValueError, f"in the git repository {mono}"):   # wb init makes nothing there
            chat.agent_add("inmono", dispatch="claude", new_under=[str(mono / "work")])

    def test_no_path_under_a_home_kept_in_git_opens_a_dispatch_in_the_home(self):
        # #1775's review (2026-12-04): only a path directly under a new_under was read before the
        # walk up, so ~/repos/newproj/sub and ~/repos/notes (files, no repository) still named ~
        # and the token's conversation opened in the home; each is refused now, nothing opened
        home = Path(self.tmp.name) / "home"
        (home / "repos" / "notes").mkdir(parents=True)
        (home / "repos" / "notes" / "todo.txt").write_text("x\n")
        (home / "repos" / "a" / "b").mkdir(parents=True)                       # empty, but not directly under
        subprocess.run(["git", "init", "-q", str(home)], check=True)
        ident = {f"GIT_{w}_{k}": v for w in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "T"), ("EMAIL", "t@localhost"))}
        with mock.patch.dict(os.environ, {"HOME": str(home), **ident}):
            tok = chat.agent_add("hermes", dispatch="claude", new_under=["~/repos"])
            for where in ("~/repos/newproj/sub", "~/elsewhere/x", "~/repos/notes", "~/repos/a/b"):
                code, got = self.send({"text": "build X", "repo": where}, tok)
                self.assertEqual((code, got.get("code")), (403, "not_allowed_here"), where)
                self.assertIn(str(Path(where).expanduser()), got["error"])
            self.assertEqual(chat.threads(live=False), [])                     # no conversation, in ~ or anywhere
            self.assertFalse((home / "repos" / "newproj").exists() or (home / "repos" / "notes" / ".git").exists())
            code, got = self.send({"text": "go", "repo": "~/repos/made"}, tok)
            self.assertEqual((code, got.get("created")), (200, True))
            self.settled(got["thread"])
            (home / "repos" / "made" / "src").mkdir()
            code, again = self.send({"text": "more", "repo": "~/repos/made/src"}, tok)   # a subdirectory names its project
            self.assertEqual((code, again["thread"]), (200, got["thread"]))
            self.assertEqual(chat.thread_record(got["thread"])["repo"], str(home / "repos" / "made"))
            self.settled(got["thread"], 2)

    def test_a_dispatching_token_with_no_new_under_never_opens_a_conversation_in_a_home_kept_in_git(self):
        # #1775's second review (2026-12-04): only a token with new_under read the walk up first,
        # so a typo or a missing project from one without it named ~ (the dotfiles repository):
        # 200, its headless conversation opened in the home; with a home not kept in git, 403
        home = Path(self.tmp.name) / "home"
        (home / "notes").mkdir(parents=True)
        (home / "notes" / "todo.txt").write_text("x\n")
        (home / "repos" / "real").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(home)], check=True)
        subprocess.run(["git", "init", "-q", str(home / "repos" / "real")], check=True)
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            tok = chat.agent_add("hermes", dispatch="claude")
            code, got = self.send({"text": "build X", "repo": "~/repos/newproj"}, tok)
            self.assertEqual((code, got.get("code")), (403, "not_allowed_here"))
            self.assertIn("this token may create no project", got["error"])
            code, got = self.send({"text": "build X", "repo": "~/notes"}, tok)
            self.assertEqual((code, got.get("code")), (403, "not_allowed_here"))
            self.assertNotIn("directly under", got["error"])
            self.assertEqual(chat.threads(live=False), [])                     # nothing opened, in ~ or anywhere
            self.assertFalse((home / "repos" / "newproj").exists())
            code, got = self.send({"text": "go", "repo": "~/repos/real"}, tok)  # a project of its own still runs
            self.assertEqual((code, got["routed"]), (200, "headless"))
            self.assertEqual(chat.thread_record(got["thread"])["repo"], str(home / "repos" / "real"))
            self.settled(got["thread"])

    def test_token_set_names_where_and_a_models_shell_never_does(self):
        tok = chat.agent_add("hermes", dispatch="claude")
        self.assertEqual(chat.token_roots(chat.agent_tokens()["hermes"]), [])
        self.assertIn(f"hermes may make new projects under {self.root.resolve()}",
                      run_wb("chat", "token", "set", "hermes", "--new-under", str(self.root)))
        code, got = self.send({"text": "go", "repo": str(self.root / "fresh")}, tok)
        self.assertEqual((code, got.get("created")), (200, True))
        self.settled(got["thread"])
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            self.assertIn("only the user lets an agent's conversation make projects",
                          fails("chat", "token", "set", "hermes", "--no-new-under"))
        self.assertIn("hermes makes no new projects", run_wb("chat", "token", "set", "hermes", "--no-new-under"))
        chat.agent_add("plain")
        self.assertIn("doesn't dispatch", fails("chat", "token", "set", "plain", "--new-under", str(self.root)))


class Recover(FakeDrivers):
    """Reboot and power loss (#1748): a turn a restart cut is said to its sender and ended, once,
    and nothing re-runs by itself unless the user asked (`resume_after_restart`)."""

    def cut(self, tok) -> tuple[str, str]:
        """A first turn that hangs, then dies with the machine: its thread and message."""
        os.environ["FAKE_CLAUDE_GATE"] = str(Path(self.tmp.name) / "never")
        got = self.send({"text": "build the parser", "repo": self.app}, tok)[1]
        tid, mid = got["thread"], got["message"]["id"]
        d = headless.thread_dir(tid)
        deadline = time.time() + 30
        while not (self.log.exists() and (store.read_json(d / "turn.json", None) or {}).get("ids")) and time.time() < deadline:
            time.sleep(0.05)
        cur = store.read_json(d / "turn.json", None)
        self.assertEqual(cur["ids"], [mid])
        self.assertEqual((cur["boot"], cur["pgid"]), (store.boot_id(), cur["pid"]))
        os.killpg(cur["pid"], signal.SIGKILL)                                   # the power went: the driver
        for row in map(json.loads, self.log.read_text().splitlines()):         # and its claude
            with contextlib.suppress(ProcessLookupError):
                os.kill(row["pid"], signal.SIGKILL)
        deadline = time.time() + 10
        while chat._alive(cur["pid"], cur["start"]) and time.time() < deadline:
            time.sleep(0.05)
        store.write_json(d / "turn.json", {**cur, "boot": "another-boot"})     # and the machine came back
        os.environ.pop("FAKE_CLAUDE_GATE")
        return tid, mid

    def test_a_turn_from_another_boot_gets_one_interrupted_row_one_reply_and_a_turn_end_and_starts_no_turn(self):
        tok = chat.agent_add("hermes", dispatch="claude")
        tid, mid = self.cut(tok)
        self.assertEqual(headless.recover(), [tid])
        self.assertEqual(headless.recover(), [])                               # once
        last = headless.turns(tid)[-1]
        self.assertEqual((last["outcome"], last["why"], last["ids"]), ("interrupted", "restart", [mid]))
        said = chat.wait_state(mid, "hermes")
        self.assertTrue(said["done"])
        self.assertEqual(len(said["replies"]), 1)
        self.assertTrue(said["replies"][0]["text"].startswith("Workbench: a restart cut off the turn that began at "))
        self.assertIn("Send anything to carry on", said["replies"][0]["text"])
        self.assertFalse((headless.thread_dir(tid) / "turn.json").exists())
        self.assertFalse(headless.running(tid))
        self.assertEqual(self.calls(), [])                                      # nothing re-ran
        nxt = self.send({"text": "go on", "thread": tid}, tok)[1]
        self.settled(tid, 2)
        prompt = self.calls()[0]["argv"][-1]
        self.assertIn("Your last turn in this conversation was cut off (restart) and never finished", prompt)
        self.assertIn("[agent hermes] build the parser", prompt)
        self.assertTrue(prompt.rstrip().endswith(f"[message {nxt['message']['id']}: answer with wb chat reply --to {nxt['message']['id']}]"))
        self.assertFalse((headless.thread_dir(tid) / "interrupted.json").exists())   # quoted once

    def test_an_already_in_use_first_turn_is_retried_with_resume(self):
        os.environ["FAKE_CLAUDE_IN_USE"] = "1"
        tok = chat.agent_add("hermes", dispatch="claude")
        got = self.send({"text": "go", "repo": self.app}, tok)[1]
        turn = self.settled(got["thread"])[0]
        first, second = self.calls()
        self.assertIn("--session-id", first["argv"])
        self.assertEqual(second["argv"][second["argv"].index("--resume") + 1], got["thread"].partition(":")[2])
        self.assertEqual(second["argv"][-1], first["argv"][-1])                 # the same prompt
        self.assertEqual(turn["outcome"], "ran")

    def test_carry_on_after_a_restart_starts_exactly_one_turn_that_answers_the_cut_message(self):
        tok = chat.agent_add("hermes", dispatch="claude")
        tid, mid = self.cut(tok)
        run_wb("chat", "carry-on", "on")
        self.assertEqual(headless.recover(), [tid])
        turns = self.settled(tid, 2)
        self.assertEqual([t["outcome"] for t in turns], ["interrupted", "ran"])
        self.assertEqual(len(self.calls()), 1)
        self.assertIn("[agent hermes] build the parser", self.calls()[0]["argv"][-1])
        texts = [r["text"] for r in chat.wait_state(mid, "hermes")["replies"]]
        self.assertIn("A new turn carries on now", texts[0])
        self.assertEqual(texts[-1], "Done: added --json.")

    def test_a_message_sent_during_attach_standby_starts_once_standby_grace_passes_and_recover_runs(self):
        # #1947: recover skipped threads without turn.json, leaving a message that arrived during
        # attach standby (or before an attached terminal exited) unstarted once dispatched again
        tok = chat.agent_add("hermes", dispatch="claude")
        first = self.send({"text": "one", "repo": self.app}, tok)[1]
        tid = first["thread"]
        self.settled(tid, 1)
        self.assertFalse((headless.thread_dir(tid) / "turn.json").exists())
        holder = os.getpid()
        self.assertIsNone(headless.stop(tid, 0, holder=holder))
        headless.release(tid, holder)
        self.assertFalse(chat.dispatched(chat.thread_record(tid)))
        got = self.send({"text": "during standby", "thread": tid}, tok)[1]
        mid = got["message"]["id"]
        self.assertEqual(got["routed"], "thread")
        self.assertIn(mid, chat.open_work()["messages"])
        self.assertEqual(headless.recover(), [])                               # still within STANDBY_GRACE
        self.assertFalse(headless.running(tid))
        self.assertEqual(len(self.calls()), 1)
        with mock.patch.object(chat, "STANDBY_GRACE", 0):
            self.assertEqual(headless.recover(), [])
        self.assertTrue(headless.running(tid) or len(headless.turns(tid)) >= 2)
        turns = self.settled(tid, 2)
        self.assertEqual(turns[1]["ids"], [mid])
        self.assertNotIn(mid, chat.open_work()["messages"])
        said = chat.wait_state(mid, "hermes")
        self.assertTrue(said["done"])
        self.assertEqual(said["replies"][-1]["text"], "Done: added --json.")
        self.assertEqual(roster_kinds(tid), ["open", "standby", "standby", "dispatch"])

    def test_a_new_thread_with_no_turn_dir_starts_when_recover_finds_its_waiting_message(self):
        # #1947: even before any headless turn directory exists, recover starts a dispatched
        # thread whose waiting message arrived while a host or stand-by held it
        tok = chat.agent_add("hermes", dispatch="claude")
        with mock.patch.object(headless, "index_put", lambda _t: None):
            t = headless.open_thread(self.app, "hermes", {"dispatch": True, "driver": "claude"})
        tid = t["thread"]
        self.assertFalse((headless.chat.chat_dir() / headless.DIR).exists())
        headless._standby(t)
        self.assertFalse(chat.dispatched(chat.thread_record(tid)))
        mid = self.send({"text": "first while stood by", "thread": tid}, tok)[1]["message"]["id"]
        self.assertIn(mid, chat.open_work()["messages"])
        self.assertEqual(headless.recover(), [])
        with mock.patch.object(chat, "STANDBY_GRACE", 0):
            self.assertEqual(headless.recover(), [])
        self.assertTrue(headless.running(tid) or headless.turns(tid))
        turns = self.settled(tid, 1)
        self.assertEqual(turns[0]["ids"], [mid])
        self.assertNotIn(mid, chat.open_work()["messages"])
        self.assertTrue(chat.wait_state(mid, "hermes")["done"])


class ThreadState(FakeDrivers):
    """What an agent learns (#1748): a send's answer, GET /api/thread/state and /api/wait carry the
    conversation's state, the way in at the computer (`wb attach`) and one sentence to relay."""

    def get(self, path, tok) -> tuple[int, dict]:
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", path, headers={"Host": f"localhost:{self.port}", "Authorization": f"Bearer {tok}"})
        r = c.getresponse()
        out = (r.status, json.loads(r.read() or b"{}"))
        c.close()
        return out

    cut = Recover.cut

    def test_the_send_answer_says_running_with_the_attach_command_and_a_sentence_to_relay(self):
        tok = chat.agent_add("hermes", dispatch="claude")
        os.environ["FAKE_CLAUDE_GATE"] = str(Path(self.tmp.name) / "gate")
        code, got = self.send({"text": "build it", "repo": self.app}, tok)
        self.assertEqual(code, 200)
        st = got["thread_state"]                                               # `state` stays the chat's snapshot
        self.assertEqual((st["state"], st["host"], got["attach"], got["resume"], "messages" in got["state"]),
                         ("running", "wb", f"cd {self.app} && wb attach", f"cd {self.app} && wb attach", True))
        self.assertEqual(got["say"], f"Working on it in {chat._tilde(self.app)}. At your computer: cd {self.app} && wb attach")
        self.assertEqual(st["say"], got["say"])
        self.assertNotIn("tasks", st)
        tid = got["thread"]
        code, st = self.get(f"/api/thread/state?thread={tid}", tok)           # while the fake sleeps
        self.assertEqual((code, st["state"], st["tasks"], st["thread"]), (200, "running", [], tid))
        Path(os.environ.pop("FAKE_CLAUDE_GATE")).write_text("")
        self.settled(tid)
        code, st = self.get(f"/api/thread/state?thread={tid}", tok)
        self.assertEqual((st["state"], st["spend_usd"]), ("done", 0.05))
        self.assertTrue(st["say"].startswith(f"Done for now in {chat._tilde(self.app)}. Send more to carry on"))
        code, waited = self.get(f"/api/wait?after={got['message']['id']}&timeout=0", tok)
        self.assertEqual(waited["thread_state"]["state"], "done")
        other = chat.agent_add("zed", dispatch="claude")
        self.assertEqual(self.get(f"/api/thread/state?thread={tid}", other)[0], 404)   # never another's
        self.assertEqual(self.get("/api/thread/state?thread=claude:nope", tok)[0], 404)
        self.assertEqual(self.get(f"/api/thread/state?thread={tid}", chat.token())[0], 200)  # the user's any
        run_wb("chat", "token", "lend", "zed", "--thread", tid)
        self.assertEqual(self.get(f"/api/thread/state?thread={tid}", other)[0], 200)   # lent
        self.assertTrue(chat.agent_may("GET", "/api/thread/state"))

    def test_a_cut_turn_reads_interrupted_and_a_new_project_says_so(self):
        tok = chat.agent_add("hermes", dispatch="claude")
        tid, _ = self.cut(tok)
        headless.recover()
        st = chat.thread_state(chat.thread_record(tid))
        self.assertEqual(st["state"], "interrupted")
        self.assertEqual(st["say"], f"Cut off by a restart in {chat._tilde(self.app)}: send anything to carry on. "
                                    f"At your computer: cd {self.app} && wb attach")
        said = chat.wait_state(chat.thread_rows(tid)[0]["id"], "hermes")["replies"][0]["text"]
        self.assertIn(f"At the computer, cd {self.app} && wb attach continues it.", said)
        root = Path(self.tmp.name) / "repos"
        root.mkdir()
        made = chat.agent_add("maker", dispatch="claude", new_under=[str(root)])
        got = self.send({"text": "go", "repo": str(root / "fresh")}, made)[1]
        self.assertTrue(got["say"].startswith(f"New project {chat._tilde(str((root / 'fresh').resolve()))}. Working on it"))
        self.settled(got["thread"])


    def test_the_agents_clients_relay_say_by_state_and_by_the_mcp_tool(self):
        from tests.test_chat_route import ASK
        tok = chat.agent_add("hermes", dispatch="claude")
        got = self.send({"text": "go", "repo": self.app}, tok)[1]
        tid = got["thread"]
        self.settled(tid)
        env = {"PATH": os.environ["PATH"], "WORKBENCH_URL": f"http://localhost:{self.port}", "WORKBENCH_TOKEN": tok}
        p = subprocess.run([sys.executable, "-I", str(ASK / "ask_workbench.py"), "--state", tid], env=env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual((p.returncode, p.stdout.strip()), (0, chat.thread_state(chat.thread_record(tid))["say"]))
        self.assertIn(f"[{tid}: done, run by wb]", p.stderr)
        other = {**env, "WORKBENCH_TOKEN": chat.agent_add("zed")}
        p = subprocess.run([sys.executable, "-I", str(ASK / "ask_workbench.py"), "--state", tid], env=other,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 2)
        proc = subprocess.Popen([sys.executable, "-I", str(ASK / "mcp_server.py")], env=env, text=True,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (proc.kill(), proc.wait(), proc.stdout.close(), proc.stdin.close()))

        def rpc(i, method, params):
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params}) + "\n")
            proc.stdin.flush()
            return json.loads(proc.stdout.readline())["result"]
        rpc(1, "initialize", {"protocolVersion": "2025-06-18"})
        r = rpc(2, "tools/call", {"name": "thread_state", "arguments": {"thread": tid}})
        self.assertFalse(r.get("isError"), r)
        self.assertEqual(r["structuredContent"]["state"], "done")
        self.assertTrue(r["content"][0]["text"].endswith(r["structuredContent"]["say"]))


class WbAttach(FakeDrivers):
    """`wb attach` (#1748): this project's conversation, wb's turn followed or stopped first, then
    the conversation opened in this process (registered as its host) or its command printed."""

    def here(self):
        return contextlib.chdir(self.app)

    def opened(self, tok, text="go", gate=False) -> tuple[str, str]:
        if gate:
            os.environ["FAKE_CLAUDE_GATE"] = str(Path(self.tmp.name) / "gate")
        got = self.send({"text": text, "repo": self.app}, tok)[1]
        if not gate:
            self.settled(got["thread"])
        else:
            deadline = time.time() + 30
            while not headless.now_step(got["thread"]) and time.time() < deadline:
                time.sleep(0.05)
        return got["thread"], got["message"]["id"]

    def attach(self, *argv) -> tuple[str, str, int]:
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out), redirect_stderr(err):
            try:
                cli.main(["attach", *argv])
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else 1
        return out.getvalue(), err.getvalue(), code

    def test_no_id_picks_this_projects_conversation_and_print_ends_with_its_resume(self):
        tok = chat.agent_add("hermes", dispatch="claude")
        tid, _ = self.opened(tok)
        sid = tid.partition(":")[2]
        with self.here():
            out, _, code = self.attach("--print")
        lines = out.splitlines()
        self.assertEqual(code, 0)
        self.assertTrue(lines[0].startswith("app · from hermes · idle"), lines[0])
        self.assertEqual(lines[1], f"{tid}: wb runs no more turns in it; a message to it now waits for this terminal")
        self.assertEqual(lines[-1], f"cd {self.app} && claude --permission-mode default --resume {sid}")
        self.assertFalse(chat.dispatched(chat.thread_record(tid)))              # stood by
        with contextlib.chdir(self.lib):
            out, err, code = self.attach("--print")
        self.assertEqual((code, err.strip()), (2, "wb attach: no conversation in this project (cd into one, or wb attach <thread>)"))
        with mock.patch.object(chat, "STANDBY_GRACE", 0):
            second = chat.agent_add("zed", dispatch="claude")
            other, _ = self.opened(second)                                     # another agent's, the same project
            with self.here():
                out, err, code = self.attach("--print")
        self.assertEqual(code, 2)
        self.assertIn("several conversations here; name one:", err)
        self.assertIn(f"1. wb attach ", err)
        self.assertIn(tid, err)
        self.assertIn(other, err)

    def test_stop_ends_the_running_turn_with_one_stopped_row_and_one_reply(self):
        tok = chat.agent_add("hermes", dispatch="claude")
        tid, mid = self.opened(tok, gate=True)
        driver = store.read_json(headless.thread_dir(tid) / "turn.json", {})
        claude = [r["pid"] for r in map(json.loads, self.log.read_text().splitlines()) if "pid" in r]
        with self.here():
            out, _, code = self.attach("--stop", "--print")
        self.assertEqual(code, 0)
        self.assertIn(f"{tid}: its turn is stopped; what it was asked waits here", out)
        rows = headless.turns(tid)
        self.assertEqual([(r["outcome"], r["ids"]) for r in rows], [("stopped", [mid])])
        said = chat.wait_state(mid, "hermes")
        self.assertEqual(([r["text"] for r in said["replies"]], said["done"]), ([headless.STOP_REPLY], True))
        self.assertFalse((headless.thread_dir(tid) / "turn.json").exists())
        for pid in (driver["pid"], *claude):
            deadline = time.time() + 5
            while chat._alive(pid, None) and time.time() < deadline:
                time.sleep(0.05)
            self.assertFalse(chat._alive(pid, None), pid)                     # the driver and its claude ended
        self.assertEqual(len(self.calls()), 0)                                 # it never finished

    def test_stop_hands_what_came_mid_turn_to_the_terminal_and_the_stop_reply_says_it_waits_there(self):
        # #1771: a message held for wb's next turn while --stop ended this one went nowhere (the
        # driver that hands off was killed), and its sender's wait ended on the stop reply alone
        tok = chat.agent_add("hermes", dispatch="claude")
        tid, a = self.opened(tok, gate=True)
        code, b = self.send({"text": "and Y", "thread": tid}, tok)
        self.assertEqual(b["routed"], "headless")                              # held for wb's next turn
        b = b["message"]["id"]
        self.assertNotIn(b, chat.open_work()["messages"])
        with self.here():
            out, err, code = self.attach("--stop", "--print")
        self.assertEqual(code, 0, err)
        self.assertIn(f"{tid}: its turn is stopped; what it was asked waits here", out)
        self.assertIn(b, chat.open_work()["messages"])                         # the terminal's mod delivers it
        self.assertEqual(chat.open_work()["messages"][b]["thread"], tid)
        self.assertEqual([(r["outcome"], r["ids"]) for r in headless.turns(tid)], [("stopped", [a])])
        said = [r for r in chat.thread_rows(tid) if r["from"] == "claude"]
        self.assertEqual([(r["text"], r["re"]) for r in said], [(headless.STOP_REPLY + headless.STOP_HANDED, [a])])
        self.assertEqual(len(self.calls()), 0)                                 # no wb turn took it
        self.assertFalse(headless.running(tid))
        self.assertEqual(said[0]["handed"], [b])

    def test_a_wait_on_what_stop_handed_to_the_terminal_goes_on_until_the_terminal_answers_it(self):
        # #1771 (the review of its first fix): the stop reply to A, and the stopped turn's end, made
        # the agent's wait on B done before anything had answered B
        tok = chat.agent_add("hermes", dispatch="claude")
        tid, a = self.opened(tok, gate=True)
        b = self.send({"text": "and Y", "thread": tid}, tok)[1]["message"]["id"]
        with self.here():
            self.assertEqual(self.attach("--stop", "--print")[2], 0)
        self.assertTrue(chat.wait_state(a, "hermes")["done"])                   # A: stopped, its wait over
        got = chat.wait_state(b, "hermes")
        self.assertEqual([r["text"] for r in got["replies"]], [headless.STOP_REPLY + headless.STOP_HANDED])
        self.assertFalse(got["done"])                                          # B: shown it waits, still waited on
        sid = tid.partition(":")[2]
        chat.ack(b, sid, "now", tid)                                           # the terminal's turn takes it
        chat.reply("Done: Y.", to=[b], thread=tid, turn_by=sid)
        self.assertFalse(chat.wait_state(b, "hermes")["done"])
        chat.turn_ended([b], by=sid, thread=tid)
        got = chat.wait_state(b, "hermes")
        self.assertEqual((got["replies"][-1]["text"], got["done"]), ("Done: Y.", True))

    def test_a_running_turn_is_followed_and_still_running_says_how_to_stop_it(self):
        tok = chat.agent_add("hermes", dispatch="claude")
        tid, _ = self.opened(tok, gate=True)
        with self.here():
            out, err, code = self.attach("--wait", "0.6")
        self.assertEqual(code, 1)
        self.assertIn("working", out.splitlines()[0])
        self.assertIn("(now: Bash wb wait t-ab12)", out.splitlines()[0])
        self.assertIn("   Bash wb wait t-ab12", out)                            # its steps, followed
        self.assertIn("wb attach --stop ends it now, or run this again once it ends", err)
        self.assertNotIn("--resume", out)                                       # no command while wb writes
        Path(os.environ.pop("FAKE_CLAUDE_GATE")).write_text("")
        self.settled(tid)

    def test_the_stand_by_holds_while_attach_follows_a_turn_past_the_grace_and_what_came_meanwhile_waits_for_the_terminal(self):
        # #1770: the stand-by lapsed at STANDBY_GRACE while wb attach still followed the turn, so the
        # agent's send was held for wb again and ran in a second -p turn the user never asked for
        tok = chat.agent_add("hermes", dispatch="claude")
        tid, _ = self.opened(tok, gate=True)
        gate = Path(os.environ.pop("FAKE_CLAUDE_GATE"))
        got: dict = {}

        def attach():
            got["out"], got["err"], got["code"] = self.attach(tid, "--print", "--wait", "60")
        th = threading.Thread(target=attach)
        with mock.patch.object(chat, "STANDBY_GRACE", 0):                      # its 120 s have passed
            th.start()
            try:
                deadline = time.time() + 10
                while (chat.thread_record(tid) or {}).get("state") != "standby" and time.time() < deadline:
                    time.sleep(0.05)
                self.assertFalse(chat.dispatched(chat.thread_record(tid)))    # held while it follows
                code, two = self.send({"text": "two", "thread": tid}, tok)
                self.assertEqual((code, two["routed"]), (200, "thread"))       # the terminal's, never rehosted
                self.assertIn(two["message"]["id"], chat.open_work()["messages"])
            finally:
                gate.touch()
                th.join(60)
            self.settled(tid)
            self.assertEqual(got["code"], 0, got["err"])
            self.assertTrue(got["out"].rstrip().endswith(f"--resume {tid.partition(':')[2]}"), got["out"])
            self.assertEqual(len(headless.turns(tid)), 1)                      # no second turn of wb's
            self.assertEqual(len(self.calls()), 1)
            self.assertIn(two["message"]["id"], chat.open_work()["messages"])  # for the terminal's mod
            self.assertNotIn("attaching", chat.thread_record(tid))
            self.assertTrue(chat.dispatched(chat.thread_record(tid)))         # held only while it waited

    def test_it_never_execs_in_a_models_shell_and_on_a_terminal_registers_itself_as_the_host_first(self):
        tok = chat.agent_add("hermes", dispatch="claude")
        tid, _ = self.opened(tok)
        sid = tid.partition(":")[2]
        ran = []
        tty = mock.patch.object(sys.stdin, "isatty", lambda: True), mock.patch.object(sys.stdout, "isatty", lambda: True)
        with self.here(), tty[0], mock.patch.object(os, "execvp", lambda f, a: ran.append(a)):
            with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
                out, _, _ = self.attach()
            self.assertEqual(ran, [])
            self.assertTrue(out.rstrip().endswith(f"--resume {sid}"))
            with mock.patch("sys.stdout") as fake_out:
                fake_out.isatty.return_value = True
                cli.main(["attach"])
        self.assertEqual(ran, [["claude", "--permission-mode", "default", "--resume", sid]])
        t = chat.thread_record(tid)
        self.assertEqual((t.get("pid"), t["dispatch"]), (os.getpid(), "hermes"))  # this process hosts it now
        self.assertFalse(chat.dispatched(t))
        with mock.patch.dict(os.environ, {"WB_TASK": "t-1"}):
            self.assertIn("an agent has no terminal", self.attach()[1])

    def test_a_terminal_registering_while_wbs_turn_runs_is_told_it_forks_and_status_names_the_conversation(self):
        tok = chat.agent_add("hermes", dispatch="claude")
        with self.here():
            self.assertNotIn("A conversation from", run_wb("status"))
        tid, _ = self.opened(tok, gate=True)
        with self.here():
            self.assertIn("A conversation from hermes runs here (running): wb attach takes it over.", run_wb("status"))
        sid = tid.partition(":")[2]
        out = run_wb("chat", "thread", "--session", sid, "--pid", str(os.getpid()), "--cwd", self.app)
        lines = out.splitlines()
        self.assertRegex(lines[0], r"^--  a headless turn still runs here \(since \d\d:\d\d\): typing now forks "
                                   r"the conversation; wait, or wb attach --stop$")
        self.assertEqual(lines[-1], f"{tid} attach")
        Path(os.environ.pop("FAKE_CLAUDE_GATE")).write_text("")
        self.settled(tid)
        self.assertEqual(run_wb("chat", "thread", "--session", sid, "--pid", str(os.getpid()), "--cwd", self.app).strip(),
                         f"{tid} same")

    def test_an_opencode_conversation_prints_its_session_command_after_the_stand_by(self):
        repo = self.app
        with mock.patch.object(headless, "unavailable", lambda d: ""):     # no turn runs: only its command
            t = headless.open_thread(repo, "hermes", {"dispatch": True, "driver": "opencode"})
        sid = t["thread"].partition(":")[2]
        out, _, code = self.attach(t["thread"], "--print")
        self.assertEqual(code, 0)
        self.assertIn(f"{t['thread']}: wb runs no more turns in it", out)
        self.assertTrue(out.rstrip().endswith(f" -s {sid}"), out)
        self.assertTrue(out.splitlines()[-1].startswith(f"cd {repo} && "))



class AgyAttach(FakeDrivers):
    """An Antigravity headless conversation's way back (#2042): its first turn (`agy -p`, the
    placeholder id in wb's roster) names agy's own conversation when it ends, and `wb attach` and
    `wb chat thread attach` resume that one, never the placeholder; a thread whose first turn
    recorded none is refused and handed back to wb. The fake `agy` is FakeDrivers'."""

    def setUp(self):
        self._cwd = os.getcwd()
        super().setUp()

    def tearDown(self):
        # cmd_attach calls os.chdir(cwd) before os.execvp; restore cwd before tmp cleanup
        with contextlib.suppress(OSError):
            os.chdir(self._cwd)
        # a turn handed back or started in the test waits on the gate: opened, it ends at once, and
        # the next test never inherits FAKE_AGY_GATE
        with contextlib.suppress(OSError):
            (self.agy_dir / "gate").write_text("")
        os.environ.pop("FAKE_AGY_GATE", None)
        super().tearDown()

    def agy(self) -> list[list[str]]:
        f = self.agy_dir / "calls.jsonl"
        return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []

    def first_turn(self, text="one") -> tuple[str, str, str]:
        """A dispatching token's agy conversation whose first turn runs until FAKE_AGY_GATE: its
        thread (agy:<placeholder>), the conversation id the fake names when it ends, and the token."""
        os.environ["FAKE_AGY_GATE"] = "1"
        tok = chat.agent_add("hermes", dispatch="agy")
        code, got = self.send({"text": text, "repo": self.app}, tok)
        self.assertEqual(code, 200)
        tid = got["thread"]
        deadline = time.time() + 30
        while not (any("-p" in a for a in self.agy())
                   and (store.read_json(headless.thread_dir(tid) / "turn.json", {}) or {}).get("child")) \
                and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(any("-p" in a for a in self.agy()))
        return tid, os.environ["FAKE_AGY_CONVERSATION"], tok

    def end_first_turn(self, tid) -> None:
        (self.agy_dir / "gate").write_text("")
        self.settled(tid)

    def attach(self, *argv, tty: bool = False) -> tuple[str, str, int]:
        out, err = io.StringIO(), io.StringIO()
        if tty:
            out.isatty = lambda: True  # type: ignore[method-assign]
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                cli.main(["attach", *argv])
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else 1
        return out.getvalue(), err.getvalue(), code

    def thread_attach(self, tid) -> tuple[str, str, int]:
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                cli.main(["chat", "thread", "attach", tid])
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else 1
        return out.getvalue(), err.getvalue(), code

    def test_agy_attach_turn1_prints_the_conversation_captured_when_the_first_turn_ended(self):
        tid, cid, _ = self.first_turn()
        placeholder = tid.partition(":")[2]
        self.assertEqual(chat.thread_record(tid)["session"], placeholder)       # before its turn ends
        got: dict = {}

        def attach():
            got["out"], got["err"], got["code"] = self.attach(tid, "--print", "--wait", "60")
        th = threading.Thread(target=attach)
        th.start()
        try:
            deadline = time.time() + 10
            while not chat.attaching(chat.thread_record(tid)) and time.time() < deadline:
                time.sleep(0.05)
            self.assertTrue(chat.attaching(chat.thread_record(tid)), "it stood the thread by")
            # it waits for the turn that began (taken by the driver, which runs it under the gate)
            self.assertTrue(headless.running(tid))                              # it waits for Turn 1
        finally:
            self.end_first_turn(tid)
            th.join(60)
        self.assertEqual(got["code"], 0, got["err"])
        self.assertEqual(chat.thread_record(tid)["session"], cid)               # _agy_capture_session's alias
        self.assertNotEqual(cid, placeholder)
        last = got["out"].splitlines()[-1]
        self.assertEqual(last, f"cd {self.app} && {self.bin}/agy --settings "
                               f"'{{\"toolPermission\":\"request-review\"}}' -r {cid}")
        self.assertNotIn(placeholder, last)

    def test_agy_attach_turn1_execs_the_conversation_captured_when_the_first_turn_ended(self):
        tid, cid, _ = self.first_turn()
        placeholder = tid.partition(":")[2]
        got: dict = {}
        ran = []

        def attach():
            with mock.patch.object(sys.stdin, "isatty", lambda: True), \
                    mock.patch.object(store, "under_model", lambda: False), \
                    mock.patch.object(os, "execvp", lambda f, a: ran.append(a)):
                got["out"], got["err"], got["code"] = self.attach(tid, "--wait", "60", tty=True)
        th = threading.Thread(target=attach)
        th.start()
        try:
            deadline = time.time() + 10
            while not chat.attaching(chat.thread_record(tid)) and time.time() < deadline:
                time.sleep(0.05)
        finally:
            self.end_first_turn(tid)
            th.join(60)
        self.assertEqual(got["code"], 0, got["err"])
        self.assertEqual(len(ran), 1, ran)
        self.assertEqual(ran[0][-2:], ["-r", cid])                              # agy's, never the placeholder
        self.assertNotIn(placeholder, ran[0])
        self.assertEqual(chat.thread_record(tid)["session"], cid)               # this process hosts it

    def test_agy_attach_turn1_chat_thread_attach_prints_the_conversation_captured_when_it_ended(self):
        tid, cid, _ = self.first_turn()
        placeholder = tid.partition(":")[2]
        got: dict = {}

        def attach():
            got["out"], got["err"], got["code"] = self.thread_attach(tid)
        th = threading.Thread(target=attach)
        th.start()
        try:
            deadline = time.time() + 10
            while not chat.attaching(chat.thread_record(tid)) and time.time() < deadline:
                time.sleep(0.05)
        finally:
            self.end_first_turn(tid)
            th.join(60)
        self.assertEqual(got["code"], 0, got["err"])
        last = got["out"].splitlines()[-1]
        self.assertEqual(last, f"cd {self.app} && agy -r {cid}")
        self.assertNotIn(placeholder, last)

    def test_agy_attach_turn1_stopped_refuses_cleanly_and_hands_the_thread_back_to_wb(self):
        tid, cid, tok = self.first_turn()
        placeholder = tid.partition(":")[2]
        code, two = self.send({"text": "two", "thread": tid}, tok)
        self.assertEqual((code, two["routed"]), (200, "headless"))              # held while Turn 1 runs
        out, err, code = self.attach(tid, "--stop", "--wait", "30", "--print")
        self.assertEqual(code, 1)
        self.assertIn(f"wb attach: no Antigravity conversation exists in {tid} yet; "
                      "run this again once its first turn ends", err)
        self.assertNotIn("-r", out)                                             # never `agy -r <placeholder>`
        self.assertEqual(chat.thread_record(tid)["session"], placeholder)       # never captured by it
        self.assertTrue(chat.dispatched(chat.thread_record(tid)))               # handed back, never left in standby
        # handed back, never stranded: the stopped turn is said, and wb's next turn runs what came
        # mid-turn (the gate still holds it), which records agy's own conversation when it ends
        stopped = headless.turns(tid)[0]
        self.assertEqual(stopped["outcome"], "stopped")
        # wb's next turn began after it (it waits on the gate too; turns.jsonl has none until it ends)
        deadline = time.time() + 30
        while not (sum("-p" in a for a in self.agy()) >= 2
                   and (store.read_json(headless.thread_dir(tid) / "turn.json", {}) or {}).get("child")) \
                and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(headless.running(tid), headless.turns(tid))             # handed back, never stranded
        self.assertGreaterEqual(sum("-p" in a for a in self.agy()), 2)
        # the handed-back second turn, which the gate held, ends and records agy's own conversation
        (self.agy_dir / "gate").write_text("")
        self.assertEqual([r["outcome"] for r in self.settled(tid, 2)], ["stopped", "ran"])
        self.assertEqual(chat.thread_record(tid)["session"], cid)
        out, err, code = self.attach(tid, "--print")
        self.assertEqual(code, 0, err)
        last = out.splitlines()[-1]
        self.assertEqual(last, f"cd {self.app} && {self.bin}/agy --settings "
                               f"'{{\"toolPermission\":\"request-review\"}}' -r {cid}")
        self.assertNotIn(placeholder, last)

    def test_agy_attach_turn1_never_strands_an_uncaptured_thread_in_standby(self):
        with mock.patch.object(headless, "unavailable", lambda d: ""):
            t = headless.open_thread(self.app, "hermes", {"dispatch": True, "driver": "agy"})
        tid = t["thread"]
        placeholder = tid.partition(":")[2]
        self.assertTrue(chat.dispatched(chat.thread_record(tid)))
        out, err, code = self.thread_attach(tid)
        self.assertEqual(code, 1)
        self.assertIn(f"wb chat thread attach: no Antigravity conversation exists in {tid} yet; "
                      "run this again once its first turn ends", err)
        self.assertNotIn("agy -r", out)
        self.assertEqual(chat.thread_record(tid)["session"], placeholder)
        self.assertTrue(chat.dispatched(chat.thread_record(tid)))               # handed back, never left in standby
        self.assertFalse(any("-r" in a and a[a.index("-r") + 1] == placeholder for a in self.agy()))

    def test_agy_attach_turn1_an_interactive_conversation_is_never_taken_for_an_uncaptured_one(self):
        cid = str(uuid.uuid4())
        sid = f"agy:{cid}"
        self.assertEqual(chat.thread_register("agy", cid, self.proc(), cwd=self.app), (sid, "open"))
        rec = chat.thread_record(sid)
        self.assertEqual((rec["session"], rec.get("dispatch"), rec.get("headless")), (cid, None, None))
        self.assertFalse(cli._agy_uncaptured(rec))
        with contextlib.chdir(self.app):
            out, err, code = self.attach("--print")
        self.assertEqual(code, 0, err)
        self.assertEqual(out.splitlines()[-1], f"cd {self.app} && {self.bin}/agy --settings "
                                               f"'{{\"toolPermission\":\"request-review\"}}' -r {cid}")
        out, err, code = self.thread_attach(sid)
        self.assertEqual(code, 0, err)
        self.assertEqual(out.splitlines()[-1], f"cd {self.app} && agy -r {cid}")


class OpenCodeService(FakeDrivers):
    """OpenCode on its background service (#1748's PR 4): wb's turns run in a session wb names on
    the service, live in the user's `opencode -s`; typing there takes it over, and --standalone
    stays for a repo with its own config or no service. Only the fake's service, under the test's
    own XDG_STATE_HOME and FAKE_SERVICE: never the user's."""

    def setUp(self):
        super().setUp()
        tmp = Path(self.tmp.name)
        self.svc = tmp / "svc"
        self.svc.mkdir()
        os.environ.update(XDG_STATE_HOME=str(tmp / "xdg-state"), FAKE_SERVICE=str(self.svc), FAKE_SCENARIO="say",
                          FAKE_RUNS=str(tmp / "oc-runs.jsonl"))
        Path(os.environ["WB_OPENCODE_CONFIG"]).write_text(json.dumps(
            {**OPENCODE_CONFIG, "model": "deepx/coder", "plugins": [ocplugin.GIT_SPEC]}))  # the Workbench agent's there
        # up before any turn: its start is this process's cli.detach (the suite's patched scope),
        # never a detached driver's
        self.assertTrue(headless.service_up())

    def tearDown(self):
        self.stop_service()
        super().tearDown()

    def stop_service(self):
        if pid := headless.service_pid():
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)
            deadline = time.time() + 10
            while chat._alive(pid) and time.time() < deadline:
                time.sleep(0.05)
        (Path(os.environ["XDG_STATE_HOME"]) / "opencode" / "service.json").unlink(missing_ok=True)

    def prompts(self) -> list[dict]:
        f = self.svc / "prompts.jsonl"
        return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []

    def session(self, sid) -> dict:
        return json.loads((self.svc / "sessions.json").read_text())[sid]

    def standalone_runs(self) -> list[dict]:
        f = Path(os.environ["FAKE_RUNS"])
        return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []

    def opened(self, tok, text="status?", repo=None) -> tuple[str, str]:
        got = self.send({"text": text, "repo": repo or self.app}, tok)[1]
        return got["thread"], got["message"]["id"]

    def test_the_service_starts_with_no_mark_of_wb_claude_code_or_a_driver_in_its_environment(self):
        if not Path("/proc/self/environ").exists():
            self.skipTest("no /proc here")
        marks = {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "s-1", "CLAUDE_PID": "1", "AI_AGENT": "claude-code",
                 "AGENT": "1", "OPENCODE_SESSION_ID": "ses_0123456789abABCDEFGHIJKLmn", "WB_HEADLESS": "claude:x",
                 "WB_ACTOR": "web", "WB_SCHEDULE": "nightly", "WB_RUN": "r-1",
                 "OPENCODE_CONFIG_CONTENT": "{}", "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
                 "CLAUDE_CODE_MESSAGING_TOKEN": "tok", "CLAUDE_EFFORT": "high"}   # the private run's (2026-12-03)
        self.stop_service()                                                     # started here, with these marks
        with mock.patch.dict(os.environ, {**marks, "KEEP_ME": "yes"}):
            self.assertEqual(headless.opencode_host(self.app), ("service", ""))
        pid = headless.service_pid()
        environ = dict(x.split("=", 1) for x in Path(f"/proc/{pid}/environ").read_bytes().decode().split("\0") if "=" in x)
        self.assertEqual(sorted(set(marks) & set(environ)), [])                 # every session's shell inherits it
        self.assertEqual((environ.get("KEEP_ME"), environ.get("FAKE_SERVICE")), ("yes", str(self.svc)))

    def test_a_turn_runs_on_the_service_in_wbs_session_as_the_workbench_agent_under_dispatch_rules(self):
        tok = chat.agent_add("hermes", dispatch="opencode")
        tid, _ = self.opened(tok)
        sid = tid.partition(":")[2]
        first = self.settled(tid)[0]
        self.assertEqual((first["outcome"], first["host"], first["usd"], first["session"]), ("ran", "service", 0.0012, sid))
        got = self.session(sid)
        self.assertEqual((got["agent"], got["model"], got["location"], got["metadata"]),
                         ("workbench", {"providerID": "deepx", "id": "coder"}, {"directory": self.app}, {"wb_thread": tid}))
        self.send({"text": "more", "thread": tid}, tok)
        self.settled(tid, 2)
        p1, p2 = self.prompts()
        for p in (p1, p2):
            self.assertEqual((p["session"], p["metadata"], p["permissions"]), (sid, {"wb": True}, headless.dispatch_rules()))
        self.assertEqual(p1["permissions"][0], {"action": "*", "resource": "*", "effect": "deny"})
        self.assertTrue(p1["text"].startswith(f"A headless workbench conversation in {self.app}"))
        self.assertIn(f"({headless.HOW['service']})", p1["text"])                 # never `opencode run`'s line
        said = [r["text"] for r in chat.thread_rows(tid) if r["from"] == "claude"]
        self.assertEqual(len(said), 2)
        self.assertTrue(all(x.startswith("answered: [message ") for x in said), said)   # each turn's answer
        self.assertEqual(self.standalone_runs(), [])                            # never --standalone

    def test_a_model_set_after_the_sessions_first_turn_is_switched_to_before_the_next_prompt(self):
        # its review (2026-12-05): session.create's model went to the first turn alone, and every
        # later one ran on it while its row said the setting
        tok = chat.agent_add("hermes", dispatch="opencode")
        tid, _ = self.opened(tok)
        sid = tid.partition(":")[2]
        first = self.settled(tid)[0]
        self.assertEqual((first["model"], "set_ts" in first), ("deepx/coder", False))
        chat.driver_set({"thread": tid}, model="deepx/other")
        ts = chat.driver_setting({"thread": tid})["ts"]
        self.send({"text": "more", "thread": tid}, tok)
        second = self.settled(tid, 2)[1]
        switches = [json.loads(x) for x in (self.svc / "switches.jsonl").read_text().splitlines()]
        self.assertEqual(switches, [{"session": sid, "model": {"providerID": "deepx", "id": "other"}}])
        self.assertEqual(self.session(sid)["model"], {"providerID": "deepx", "id": "other"})
        self.assertEqual((second["model"], second["set_ts"]), ("deepx/other", ts))
        self.send({"text": "again", "thread": tid}, tok)
        self.settled(tid, 3)
        self.assertEqual(len((self.svc / "switches.jsonl").read_text().splitlines()), 1)  # on it now: once

    def test_an_effort_set_alone_goes_on_the_sessions_own_model_and_never_switches_it_to_the_pin(self):
        # the driver's fourth review, 2026-12-05: an effort alone was put on the routes pin
        # (driver_args' base), so a session the user had moved to another model went to the pin
        tok = chat.agent_add("hermes", dispatch="opencode")
        tid, _ = self.opened(tok)
        sid = tid.partition(":")[2]
        self.settled(tid)
        sessions = json.loads((self.svc / "sessions.json").read_text())
        sessions[sid]["model"] = {"providerID": "deepx", "id": "users"}         # a /models pick in the TUI
        (self.svc / "sessions.json").write_text(json.dumps(sessions))
        ts = store.now()
        store.write_json(chat.chat_dir() / chat.DRIVER_FILE, {"threads": {tid: {
            "model": None, "effort": "high", "ts": ts, "by": "user"}}, "sessions": {}})
        self.send({"text": "more", "thread": tid}, tok)
        second = self.settled(tid, 2)[1]
        switches = [json.loads(x) for x in (self.svc / "switches.jsonl").read_text().splitlines()]
        self.assertEqual(switches, [{"session": sid, "model": {"providerID": "deepx", "id": "users", "variant": "high"}}])
        self.assertEqual((second["model"], second["set_ts"]), ("deepx/users#high", ts))

    def test_a_model_opencode_doesnt_offer_is_never_switched_to_and_a_clear_switches_back(self):
        # the driver's eighth review, 2026-12-05: a service turn switched to any model unchecked (OpenCode
        # takes it and refuses every prompt), and a clear left the session on the set model for good
        catalog = Path(self.tmp.name) / "catalog.json"
        catalog.write_text(json.dumps([{"providerID": "deepx", "id": i, "variants": []} for i in ("coder", "other")]))
        os.environ["WB_FAKE_CATALOG"] = str(catalog)
        tok = chat.agent_add("hermes", dispatch="opencode")
        tid, _ = self.opened(tok)
        sid = tid.partition(":")[2]
        self.settled(tid)
        switches = lambda: [json.loads(x)["model"]["id"] for x in  # noqa: E731
                            (self.svc / "switches.jsonl").read_text().splitlines()] if (self.svc / "switches.jsonl").exists() else []
        chat.driver_set({"thread": tid}, model="deepx/typo")
        ts = chat.driver_setting({"thread": tid})["ts"]
        self.send({"text": "two", "thread": tid}, tok)
        second = self.settled(tid, 2)[1]
        self.assertEqual(switches(), [])
        self.assertEqual((second["model"], second["refused"], second["set_ts"]), ("deepx/coder", "deepx/typo", ts))
        self.assertEqual(chat.driver_view({"thread": tid}), {"tool": "opencode", "model": "deepx/coder", "effort": None})
        chat.driver_set({"thread": tid}, model="deepx/other")
        self.send({"text": "three", "thread": tid}, tok)
        self.assertEqual(self.settled(tid, 3)[2]["model"], "deepx/other")
        chat.driver_set({"thread": tid}, model="")                           # cleared: back to the session's own
        self.send({"text": "four", "thread": tid}, tok)
        fourth = self.settled(tid, 4)[3]
        self.assertEqual(switches(), ["other", "coder"])
        self.assertEqual((self.session(sid)["model"], fourth["model"], "back" in fourth),
                         ({"providerID": "deepx", "id": "coder"}, "deepx/coder", False))

    def test_a_model_opencode_doesnt_offer_is_kept_refused_on_a_session_wb_ran_no_model_on(self):
        # the driver's ninth review, 2026-12-05: a session wb had run no model on (its turns before ran
        # standalone) dropped the refusal, and every read said the refused model ran next; a session
        # not made yet fell back on a local pin unchecked
        catalog = Path(self.tmp.name) / "catalog.json"
        catalog.write_text(json.dumps([{"providerID": "deepx", "id": "coder", "variants": []}]))
        os.environ["WB_FAKE_CATALOG"] = str(catalog)
        tok = chat.agent_add("hermes", dispatch="opencode")
        tid, _ = self.opened(tok)
        sid = tid.partition(":")[2]
        self.settled(tid)
        log = headless.thread_dir(tid) / "turns.jsonl"
        rows = [json.loads(x) for x in log.read_text().splitlines()]
        log.write_text("".join(json.dumps({k: v for k, v in r.items() if k not in ("host", "model")}) + "\n" for r in rows))
        chat.driver_set({"thread": tid}, model="deepx/typo")
        ts = chat.driver_setting({"thread": tid})["ts"]
        self.send({"text": "two", "thread": tid}, tok)
        second = self.settled(tid, 2)[1]
        self.assertEqual((second.get("model"), second.get("refused"), second.get("set_ts")), ("deepx/coder", "deepx/typo", ts))
        self.assertEqual(chat.driver_view({"thread": tid}), {"tool": "opencode", "model": "deepx/coder", "effort": None})
        # a session not made yet (none on the service, no turn of it run) and the pin local since
        log.write_text("".join(json.dumps({k: v for k, v in json.loads(x).items() if k not in ("host", "model", "session")})
                               + "\n" for x in log.read_text().splitlines()))
        sessions = json.loads((self.svc / "sessions.json").read_text())
        sessions.pop(sid)
        (self.svc / "sessions.json").write_text(json.dumps(sessions))
        Path(os.environ["WB_OPENCODE_CONFIG"]).write_text(json.dumps(
            {**OPENCODE_CONFIG, "model": "ollama/qwen3.8-27b", "plugins": [ocplugin.GIT_SPEC]}))
        chat.driver_set({"thread": tid}, model="deepx/typo2")
        self.send({"text": "three", "thread": tid}, tok)
        third = self.settled(tid, 3)[2]
        self.assertEqual((third.get("refused"), third.get("model")), ("deepx/typo2", None))
        self.assertIn("is local", third["why"])
        self.assertNotIn(sid, json.loads((self.svc / "sessions.json").read_text()))

    def test_an_ask_reads_waiting_and_an_aborted_turn_reads_interrupted(self):
        tok = chat.agent_add("hermes", dispatch="opencode")
        chat.set_answers(True)  # an ask under rules that ask waits (with answers off wb refuses it at once: #1710)
        os.environ.update(FAKE_SERVICE_OUTCOME="ask", FAKE_SERVICE_TURN="8")
        tid, _ = self.opened(tok)
        deadline, state = time.time() + 20, ""
        while time.time() < deadline and state != "waiting":
            state = chat.thread_state(chat.thread_record(tid))["state"]
            time.sleep(0.2)
        self.assertEqual(state, "waiting")
        self.assertTrue(chat.thread_state(chat.thread_record(tid))["say"].startswith("Waiting for an answer at the computer"))
        self.settled(tid)
        os.environ.update(FAKE_SERVICE_OUTCOME="aborted", FAKE_SERVICE_TURN="0.3")
        _, mid = self.opened(tok, "again")
        last = self.settled(tid, 2)[-1]
        self.assertEqual((last["outcome"], last["why"]), ("interrupted", "interrupted in OpenCode"))
        self.assertEqual(chat.thread_state(chat.thread_record(tid))["state"], "interrupted")
        self.assertIn("couldn't run the turn: interrupted in OpenCode", chat.wait_state(mid, "hermes")["replies"][0]["text"])

    def test_typing_in_a_tui_takes_it_over_with_the_agents_own_rules_and_wb_takes_it_back_once_none_shows_it(self):
        tok = chat.agent_add("hermes", dispatch="opencode")
        tid, _ = self.opened(tok)
        sid = tid.partition(":")[2]
        self.settled(tid)
        svc = headless.service_pid()
        store.write_json(store.beat_path(svc), {"tool": "opencode", "pid": svc, "ts": time.time(),
                                                "sessions": {sid: {"shown": True}}})   # a TUI shows it
        with mock.patch.object(store, "_lineage", lambda: [os.getpid(), svc]), \
                mock.patch.dict(os.environ, {"OPENCODE_SESSION_ID": sid}):       # the plugin, in the service
            out = run_wb("chat", "thread", "--pid", str(svc), "--cwd", self.app)
        self.assertEqual(out.strip(), f"{tid} attach")                          # no fork warning: one server
        self.assertEqual(self.session(sid)["permissions"], headless.TAKEOVER_RULES)
        self.assertEqual(headless.TAKEOVER_RULES, [])                           # a list, never null (E5)
        t = chat.thread_record(tid)
        self.assertFalse(chat.dispatched(t))
        self.assertEqual(chat.thread_state(t)["state"], "terminal")
        got = self.send({"text": "while you're there", "thread": tid}, tok)[1]
        self.assertEqual(got["routed"], "thread")                               # the TUI's, not a wb turn
        store.write_json(store.beat_path(svc), {"tool": "opencode", "pid": svc, "ts": time.time(),
                                                "sessions": {sid: {}}})          # the TUI closed
        self.assertTrue(chat.dispatched(chat.thread_record(tid)))
        self.assertEqual(self.send({"text": "and now", "thread": tid}, tok)[1]["routed"], "headless")
        self.settled(tid, 2)
        self.assertEqual(self.prompts()[-1]["permissions"], headless.dispatch_rules())   # wb's rules again

    def test_wb_attach_execs_opencode_s_live_with_no_stand_by_and_stop_interrupts_the_turn_there(self):
        tok = chat.agent_add("hermes", dispatch="opencode")
        os.environ["FAKE_SERVICE_TURN"] = "60"
        tid, mid = self.opened(tok)
        sid = tid.partition(":")[2]
        deadline = time.time() + 20
        while not self.prompts() and time.time() < deadline:
            time.sleep(0.1)
        ran = []
        with contextlib.chdir(self.app), mock.patch.object(sys.stdin, "isatty", lambda: True), \
                mock.patch("sys.stdout") as tty, mock.patch.object(os, "execvp", lambda f, a: ran.append(a)):
            tty.isatty.return_value = True
            cli.main(["attach"])
        self.assertEqual(ran[0][-2:], ["-s", sid])
        self.assertNotIn("standby", [r["kind"] for r in store.thread_rows() if r["thread"] == tid])
        self.assertTrue(headless.running(tid))                                  # wb's turn goes on, live
        self.assertTrue(chat.dispatched(chat.thread_record(tid)))
        with contextlib.chdir(self.app):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cli.main(["attach", "--stop", "--print"])
        self.assertIn(f"{tid}: its turn is stopped", out.getvalue())
        self.assertTrue(out.getvalue().rstrip().endswith(f"-s {sid}"))
        self.assertEqual(headless.turns(tid)[-1]["outcome"], "stopped")
        last = [m for m in self.session(sid)["messages"] if m["type"] == "assistant"][-1]
        self.assertEqual(last["error"]["type"], "aborted")                      # interrupted on the service
        self.assertEqual([r["text"] for r in chat.wait_state(mid, "hermes")["replies"]], [headless.STOP_REPLY])

    def test_stop_on_the_service_starts_wbs_next_turn_for_what_came_mid_turn_and_its_wait_ends_on_that_answer(self):
        # #1771's second review: --stop killed the one driver that would run a message held mid-turn
        # (the thread stays wb's on the service, so nothing handed it off): it sat in no host's
        # open.json and no turn's, and the stop reply, with the stopped turn's end, made its wait done
        tok = chat.agent_add("hermes", dispatch="opencode")
        os.environ["FAKE_SERVICE_TURN"] = "60"
        tid, a = self.opened(tok)
        deadline = time.time() + 20
        while not self.prompts() and time.time() < deadline:
            time.sleep(0.1)
        got = self.send({"text": "and Y", "thread": tid}, tok)[1]
        self.assertEqual(got["routed"], "headless")                              # held for wb's next turn
        b = got["message"]["id"]
        os.environ["FAKE_SERVICE_TURN"] = "3"                                    # the next turn's
        with contextlib.chdir(self.app), contextlib.redirect_stdout(io.StringIO()):
            cli.main(["attach", "--stop", "--print"])
        stop = [r for r in chat.thread_rows(tid) if r["from"] == "claude"]
        self.assertEqual([(r["text"], r["re"], r.get("handed")) for r in stop],
                         [(headless.STOP_REPLY + headless.STOP_NEXT, [a], [b])])
        self.assertTrue(chat.wait_state(a, "hermes")["done"])                   # A: stopped, its wait over
        self.assertFalse(chat.wait_state(b, "hermes")["done"])                  # B: never answered by the stop
        self.assertTrue(chat.dispatched(chat.thread_record(tid)))               # still wb's, live
        self.assertNotIn(b, chat.open_work()["messages"])
        rows = self.settled(tid, 2)
        self.assertEqual([(r["outcome"], r["ids"]) for r in rows], [("stopped", [a]), ("ran", [b])])
        got = chat.wait_state(b, "hermes")
        self.assertTrue(got["replies"][-1]["text"].startswith("answered: [message "), got["replies"])
        self.assertTrue(got["done"])

    def test_a_project_with_its_own_opencode_config_or_no_service_runs_standalone(self):
        (Path(self.app) / "opencode.json").write_text("{}")
        self.assertEqual(headless.opencode_host(self.app), ("standalone", "the project has its own opencode.json"))
        tok = chat.agent_add("hermes", dispatch="opencode")
        tid, _ = self.opened(tok)
        self.assertEqual(self.settled(tid)[0]["outcome"], "ran")
        self.assertEqual(self.standalone_runs()[0]["argv"][:2], ["run", "--standalone"])
        self.assertEqual(self.prompts(), [])
        self.assertEqual(headless.doctor_lines(), [(True, "headless conversations for hermes (opencode, live on OpenCode's background service)")])
        self.stop_service()
        os.environ["FAKE_SERVICE_DOWN"] = "1"
        self.assertEqual(headless.opencode_host(self.lib), ("standalone", "OpenCode's background service didn't start"))
        self.assertEqual(headless.doctor_lines(), [(True, "headless conversations for hermes (opencode, --standalone until "
                                                          "OpenCode's background service runs (opencode service start))")])
        # doctor reads the service, never starts it
        self.assertIsNone(headless.service_pid())

    def test_a_service_that_refuses_the_prompt_gives_one_didnt_run_reply(self):
        os.environ["FAKE_SERVICE_FAIL"] = "session.prompt"
        tok = chat.agent_add("hermes", dispatch="opencode")
        tid, mid = self.opened(tok)
        row = self.settled(tid)[0]
        self.assertEqual((row["outcome"], row["host"]), ("error", "service"))
        replies = [r["text"] for r in chat.wait_state(mid, "hermes")["replies"]]
        self.assertEqual(len(replies), 1)
        self.assertTrue(replies[0].startswith("Workbench couldn't run the turn: "
                                              "OpenCode's service refused session.prompt"), replies[0])

    def test_recover_answers_a_turn_the_service_finished_and_says_a_cut_ones_question_was_lost(self):
        tok = chat.agent_add("hermes", dispatch="opencode")
        for n, (outcome, asking, repo) in enumerate((("ok", 0, self.app), ("aborted", 1, self.lib)), 1):
            os.environ.update(FAKE_SERVICE_OUTCOME=outcome, FAKE_SERVICE_TURN="0.2")
            tid, mid = self.opened(tok, f"go {outcome}", repo)
            d = headless.thread_dir(tid)
            deadline = time.time() + 20
            while len(self.prompts()) < n and time.time() < deadline:            # prompted, and polling
                time.sleep(0.05)
            cur = store.read_json(d / "turn.json", None)
            os.killpg(cur["pid"], signal.SIGKILL)                               # wb's driver died, the service didn't
            while chat._alive(cur["pid"], cur["start"]) and time.time() < deadline:
                time.sleep(0.05)
            store.write_json(d / "turn.json", {**cur, "asking": asking})
            time.sleep(0.4)                                                     # the service's turn ends
            headless.recover(tid)
            last = headless.turns(tid)[-1]
            said = chat.wait_state(mid, "hermes")["replies"][-1]["text"]
            if outcome == "ok":
                self.assertEqual((last["outcome"], last["host"], last["usd"]), ("ran", "service", 0.0012))
                self.assertTrue(said.startswith("answered: "), said)
            else:
                self.assertEqual(last["outcome"], "interrupted")
                self.assertIn(headless.QUESTION_LOST, said)
            self.assertFalse((d / "turn.json").exists())

    def test_a_prompt_typed_mid_turn_takes_it_over_and_its_answer_is_never_wbs_reply_nor_its_spend(self):
        # #1773: the user's `opencode -s` prompt during wb's running turn ran in the same session; wb
        # waited for the session to idle and posted the newest answer, the user's, to the agent, billed
        tok = chat.agent_add("hermes", dispatch="opencode")
        os.environ["FAKE_SERVICE_TURN"] = "2"
        tid, mid = self.opened(tok, "what is 2+2")
        sid = tid.partition(":")[2]
        deadline = time.time() + 20
        while not self.prompts() and time.time() < deadline:
            time.sleep(0.05)
        time.sleep(0.3)                                                         # wb's answer is under way
        with mock.patch.dict(os.environ, {"FAKE_SERVICE_TURN": "60"}):          # the user's runs on long after
            headless._svc("session.prompt", {"text": "summarise my private notes"}, sessionID=sid)  # the TUI's: unmarked
        row = self.settled(tid)[0]
        self.assertTrue(row["taken_over"])
        self.assertEqual((row["outcome"], row["usd"], row["opencode"]["steps"]), ("ran", 0.0012, 1))   # wb's alone
        self.assertIn(sid, headless._svc("session.active").get("data") or {})  # ended at wb's answer, not the user's
        replies = [r["text"] for r in chat.wait_state(mid, "hermes")["replies"]]
        self.assertEqual(len(replies), 1)
        self.assertTrue(replies[0].startswith("answered: [message "), replies)
        self.assertNotIn("private notes", replies[0])
        user = [m for m in self.session(sid)["messages"] if m["type"] == "assistant"][-1]
        self.assertNotIn("error", user)                                         # the user's turn never interrupted

    def test_the_next_turn_waits_out_the_users_typed_turn_and_never_joins_it(self):
        # #1773's review: turn 1 ended at wb's answer while the user's typed turn ran on, the thread still
        # wb's (the plugin's chat off: no registration), and turn 2's prompt joined the user's turn
        # (steer): its answer, the user's private one, went to the agent, and its steps to the thread
        tok = chat.agent_add("hermes", dispatch="opencode")
        os.environ["FAKE_SERVICE_TURN"] = "2"
        tid, _ = self.opened(tok, "what is 2+2")
        sid = tid.partition(":")[2]
        deadline = time.time() + 20
        while not self.prompts() and time.time() < deadline:
            time.sleep(0.05)
        time.sleep(0.3)
        with mock.patch.dict(os.environ, {"FAKE_SERVICE_TURN": "7"}):           # the user's runs on past turn 1
            headless._svc("session.prompt", {"text": "summarise my private notes"}, sessionID=sid)
        self.assertTrue(self.settled(tid)[0]["taken_over"])
        self.assertIn(sid, headless._svc("session.active").get("data") or {})  # the user's still runs
        self.assertTrue(chat.dispatched(chat.thread_record(tid)))
        mid = self.send({"text": "and 3+3", "thread": tid}, tok)[1]["message"]["id"]   # at once
        row = self.settled(tid, 2)[-1]
        self.assertEqual((row["outcome"], row["usd"], row["opencode"]["steps"], "taken_over" in row),
                         ("ran", 0.0012, 1, False))                             # its own step alone
        replies = [r["text"] for r in chat.wait_state(mid, "hermes")["replies"]]
        self.assertEqual(len(replies), 1)
        self.assertNotIn("private notes", replies[0])
        self.assertTrue(replies[0].startswith("answered: [message "), replies[0])
        msgs = self.session(sid)["messages"]
        users = [m for m in msgs if m["type"] == "user"]
        self.assertEqual([m["metadata"] for m in users], [{"wb": True}, {}, {"wb": True}])
        ran = [m for m in msgs if m["type"] == "assistant"]
        self.assertGreaterEqual(users[2]["time"]["created"], ran[1]["done_at"])  # prompted once the user's ended
        self.assertFalse(any(m.get("interrupted") for m in ran))                # the user's never interrupted

    def test_a_prompt_typed_just_before_wbs_prompt_lands_is_the_users_turn_and_wb_replies_taken_reply(self):
        # #1773's review: one typed between the session reading idle and wb's prompt is in the turn's
        # messages (since is taken before that read), and wb's prompt joined its turn
        msgs = [{"type": "user", "id": "u1", "text": "the user's", "time": {"created": 100}},
                {"type": "user", "id": "u2", "text": "wb's", "metadata": {"wb": True}, "time": {"created": 101}},
                {"type": "assistant", "id": "a3", "time": {"created": 102, "completed": 900}, "cost": 0.5,
                 "content": [{"type": "text", "text": "the user's answer"}]}]
        with mock.patch.object(headless, "_svc", lambda *a, **k: {"data": msgs[::-1]}):
            got = headless.service_outcome("ses_x", 100)
        self.assertEqual((got["outcome"], got["text"], got["taken_over"], got.get("usd")),
                         ("ran", headless.TAKEN_REPLY, True, None))
        # a driver cut while held (no since_ms) left nothing of wb's on the service: never read as its
        with mock.patch.object(headless, "_svc", lambda *a, **k: self.fail("read the service")):
            self.assertEqual(headless._service_settle({"session": "ses_x"}, {"host": "service"}), {})

    def test_a_service_turn_taken_over_before_wbs_prompt_had_an_answer_replies_taken_reply(self):
        # #1773: what follows the typed prompt is the user's, even with nothing of wb's before it
        msgs = [{"type": "user", "id": "u1", "text": "wb's", "metadata": {"wb": True}, "time": {"created": 100}},
                {"type": "user", "id": "u2", "text": "the user's", "time": {"created": 101}},
                {"type": "assistant", "id": "a3", "time": {"created": 102, "completed": 900}, "cost": 0.5,
                 "content": [{"type": "text", "text": "the user's answer"}]}]
        older = {"type": "user", "id": "u0", "text": "before", "time": {"created": 50}}
        with mock.patch.object(headless, "_svc", lambda *a, **k: {"data": [older, *msgs][::-1]}):
            got = headless.service_outcome("ses_x", 100)
        self.assertEqual((got["outcome"], got["text"], got["taken_over"], got.get("usd")),
                         ("ran", headless.TAKEN_REPLY, True, None))
        plain = [msgs[0], {**msgs[2], "content": [{"type": "text", "text": "wb's answer"}]}]
        with mock.patch.object(headless, "_svc", lambda *a, **k: {"data": [older, *plain][::-1]}):
            got = headless.service_outcome("ses_x", 100)                         # nothing typed: as before
        self.assertEqual((got["text"], got["usd"], "taken_over" in got), ("wb's answer", 0.5, False))

    def test_a_typed_prompt_and_its_step_in_the_same_millisecond_cut_before_the_step(self):
        # #1773's second review: the list comes newest first, ties by id descending; a sort on
        # time.created alone kept the user's step ahead of the typed prompt that started it, so the
        # user's answer was wb's reply and billed to its thread
        msgs = [{"type": "user", "id": "u1", "text": "wb's", "metadata": {"wb": True}, "time": {"created": 100}},
                {"type": "assistant", "id": "a2", "time": {"created": 101, "completed": 150}, "cost": 0.1,
                 "content": [{"type": "text", "text": "wb's answer"}]},
                {"type": "user", "id": "u3", "text": "summarise my private notes", "time": {"created": 200}},
                {"type": "assistant", "id": "a4", "time": {"created": 200, "completed": 900}, "cost": 0.9,
                 "content": [{"type": "text", "text": "answer to private notes"}]}]
        with mock.patch.object(headless, "_svc", lambda *a, **k: {"data": msgs[::-1]}):
            got = headless.service_outcome("ses_x", 100)
        self.assertEqual((got["outcome"], got["taken_over"], got["opencode"]["steps"], got["usd"], got["text"]),
                         ("ran", True, 1, 0.1, "wb's answer"))

    def test_a_service_turns_driver_killed_after_its_row_books_its_spend_once_and_answers_once(self):
        # #1802: recover read the service again and wrote the turn's ran row twice, its spend doubled
        crash_hook(self)
        tok = chat.agent_add("hermes", dispatch="opencode")
        tid, mid, cur = crashed(self, tok, "reply", "status?")
        self.assertEqual(cur["host"], "service")
        headless.recover(tid)
        headless.recover(tid)
        self.assertEqual([(t["outcome"], t["usd"]) for t in headless.turns(tid)], [("ran", 0.0012)])
        self.assertEqual(headless.spend(tid), 0.0012)
        said = [r["text"] for r in chat.wait_state(mid, "hermes")["replies"]]
        self.assertEqual(len(said), 1)
        self.assertTrue(said[0].startswith("answered: "), said)
        self.assertTrue(chat.wait_state(mid, "hermes")["done"])

    def test_a_cut_service_turn_is_booked_with_what_its_finished_steps_cost(self):
        # #1801's finding 5: a restart's cut turn was booked with no usd, its finished steps lost
        tok = chat.agent_add("hermes", dispatch="opencode")
        tid, mid = self.opened(tok)
        self.settled(tid)
        dead = subprocess.Popen([sys.executable, "-c", ""])
        dead.wait()
        now = store.now()
        ms = int(now * 1000)
        store.write_json(headless.thread_dir(tid) / "turn.json", {
            "pid": dead.pid, "start": "gone", "ts": now, "boot": store.boot_id(), "pgid": dead.pid,
            "ids": [mid], "turn_ts": now, "host": "service", "since_ms": ms})   # its driver died mid-turn
        steps = [{"type": "assistant", "time": {"created": ms + 1, "completed": ms + 2}, "cost": 0.01,
                  "tokens": {"input": 5, "output": 1}},
                 {"type": "assistant", "time": {"created": ms + 3}, "cost": 0.02,   # a restart cut it: never finished
                  "tokens": {"input": 7, "output": 2}}]

        def svc(op, data=None, **params):
            return {"data": {} if op == "session.active" else steps[::-1]}
        with mock.patch.object(headless, "_svc", svc):
            self.assertEqual(headless.recover(tid), [tid])
        last = headless.turns(tid)[-1]
        self.assertEqual((last["outcome"], last["usd"], last["opencode"]["steps"]), ("interrupted", 0.03, 2))
        self.assertEqual(headless.spend(tid), round(0.0012 + 0.03, 4))

    def test_a_service_turn_cut_by_a_reboot_waits_for_the_service_and_is_then_booked_and_answered(self):
        # #1801's review (2026-12-04): the service has no unit (E10), so after a reboot it is down
        # when the chat server first recovers; the turn was settled as {} then, its finished steps
        # never booked and a finished turn's answer never sent (carry-on paid for it again)
        tok = chat.agent_add("hermes", dispatch="opencode")
        tid, mid = self.opened(tok)
        self.settled(tid)
        for finished in (False, True):
            now = store.now()
            ms = int(now * 1000)
            steps = [{"type": "assistant", "time": {"created": ms + 1, "completed": ms + 2}, "cost": 0.04,
                      "content": [{"type": "text", "text": "finished before the reboot"}]}] if finished else \
                [{"type": "assistant", "time": {"created": ms + 1, "completed": ms + 2}, "cost": 0.01,
                  "tokens": {"input": 5, "output": 1}},
                 {"type": "assistant", "time": {"created": ms + 3}, "cost": 0.02, "tokens": {"input": 7, "output": 2}}]
            want = ("ran", 0.04) if finished else ("interrupted", 0.03)
            before = len(headless.turns(tid))
            store.write_json(headless.thread_dir(tid) / "turn.json", {
                "pid": 1, "start": "gone", "ts": now, "boot": "another-boot", "pgid": 1,
                "ids": [mid], "turn_ts": now, "host": "service", "since_ms": ms})   # cut by a reboot

            def down(op, data=None, **params):
                raise headless.ServiceError("OpenCode's service refused it: not running")
            with mock.patch.object(headless, "_svc", down), mock.patch.object(headless, "service_url", lambda: ""), \
                    mock.patch.object(headless, "service_up", lambda: ""):
                self.assertEqual(headless.recover(tid), [])                     # down: nothing settled yet
            self.assertTrue((headless.thread_dir(tid) / "turn.json").exists())
            self.assertEqual(len(headless.turns(tid)), before)

            def up(op, data=None, **params):
                return {"data": {} if op == "session.active" else steps[::-1]}
            with mock.patch.object(headless, "_svc", up):
                headless.recover(tid)
            last = headless.turns(tid)[-1]
            self.assertEqual((len(headless.turns(tid)), last["outcome"], last["usd"]), (before + 1, *want))
            self.assertFalse((headless.thread_dir(tid) / "turn.json").exists())
        said = [r["text"] for r in chat.thread_rows(tid) if r["from"] == "claude"]
        self.assertEqual(said[-1], "finished before the reboot")                # the finished turn's answer, sent

    def test_a_service_turn_the_service_refuses_to_say_about_is_still_cut_at_once(self):
        # up and refusing (a session gone): waiting learns nothing more, so it is cut as before
        tok = chat.agent_add("hermes", dispatch="opencode")
        tid, mid = self.opened(tok)
        self.settled(tid)
        now = store.now()
        store.write_json(headless.thread_dir(tid) / "turn.json", {
            "pid": 1, "start": "gone", "ts": now, "boot": "another-boot", "pgid": 1,
            "ids": [mid], "turn_ts": now, "host": "service", "since_ms": int(now * 1000)})

        def refused(op, data=None, **params):
            raise headless.ServiceError("OpenCode's service refused session.message.list: not found")
        with mock.patch.object(headless, "_svc", refused):
            self.assertEqual(headless.recover(tid), [tid])
        self.assertEqual((headless.turns(tid)[-1]["outcome"], headless.turns(tid)[-1]["why"]), ("interrupted", "restart"))


class TmuxHost(FakeDrivers):
    """Claude live in tmux (#1748's PR 5): with `wb chat live on`, tmux found and the project trusted,
    a Claude conversation wb runs is an interactive `claude` in a session of wb's own tmux server,
    its messages delivered by its mod, joined by `wb attach`; never a dialog answered, never keys
    typed, and without tmux nothing differs. Only fakes: FAKE_TMUX and FAKE_CLAUDE's interactive mode."""

    def setUp(self):
        super().setUp()
        tmp = Path(self.tmp.name)
        self.tmux = tmp / "tmux-state"
        self.tmux.mkdir()
        (self.bin / "tmux").write_text(FAKE_TMUX)
        (self.bin / "tmux").chmod(0o755)
        cfg = Path(os.environ["CLAUDE_CONFIG_DIR"])
        cfg.mkdir()
        (cfg / ".claude.json").write_text(json.dumps({"projects": {self.app: {"hasTrustDialogAccepted": True}}}))
        os.environ["FAKE_TMUX_DIR"] = str(self.tmux)
        chat._set_conf("claude_host", "tmux", "live")
        self.addCleanup(self.end_hosts)

    def end_hosts(self):
        """No fake Claude Code outlives its test."""
        for f in self.tmux.glob("*.json"):
            with contextlib.suppress(OSError, ValueError, KeyError):
                os.kill(json.loads(f.read_text())["pid"], signal.SIGKILL)

    def tmux_calls(self) -> list[list[str]]:
        f = self.tmux / "calls.jsonl"
        return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []

    def hosted(self, tid) -> dict:
        """host.json once the driver has handed the batch over (or run it as -p) and exited."""
        deadline = time.time() + 60
        while time.time() < deadline:
            h = headless.host_record(tid)
            if h and not headless.running(tid):
                return h
            time.sleep(0.05)
        self.fail(f"{tid}: {h}, {(headless.thread_dir(tid) / 'turn.log').read_text()}")

    def attach(self, *argv) -> tuple[str, str, int]:
        return WbAttach.attach(self, *argv)

    def test_a_dispatch_runs_in_wbs_own_tmux_with_default_permissions_and_its_mod_delivers_it(self):
        tok = chat.agent_add("hermes", dispatch="claude")
        code, got = self.send({"text": "status?", "repo": self.app}, tok)
        tid, mid = got["thread"], got["message"]["id"]
        sid = tid.partition(":")[2]
        h = self.hosted(tid)
        self.assertEqual((h["host"], h["name"]), ("tmux", f"wb-{sid}"))
        new = [c for c in self.tmux_calls() if c[2:3] == ["new-session"]]
        self.assertEqual(len(new), 1)
        argv = new[0]
        self.assertEqual(argv[:5], ["-L", "wb", "new-session", "-d", "-s"])    # wb's own server, detached
        self.assertEqual(argv[argv.index("-c") + 1], self.app)
        self.assertIn(f"WB_HEADLESS={tid}", argv)
        cmd = argv[argv.index("--") + 1:]
        self.assertEqual(Path(cmd[0]).name, "claude")
        self.assertEqual(cmd[cmd.index("--session-id") + 1], sid)
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "default")  # never the user's own default
        self.assertFalse({"dontAsk", "auto", "--auto", "bypassPermissions", "acceptEdits",
                          "--dangerously-skip-permissions", "-p"} & set(cmd))
        self.assertTrue(cmd[cmd.index("--append-system-prompt") + 1].startswith(
            f"A workbench conversation in {self.app} that agent hermes opened"))
        self.assertFalse(any(x.startswith("[agent") for x in cmd))             # no prompt: the mod delivers
        self.assertFalse(any("send-keys" in c for c in self.tmux_calls()))   # wb never types into it
        self.assertEqual(self.calls(), [])                                    # no claude -p turn ran
        tui = [json.loads(x) for x in self.log.read_text().splitlines() if '"tui"' in x]
        self.assertEqual((tui[0]["cwd"], tui[0]["env"]["WB_HEADLESS"]), (self.app, tid))
        t = chat.thread_record(tid)
        self.assertEqual((t["pid"], t["dispatch"]), (tui[0]["pid"], "hermes"))  # its Claude Code hosts it
        self.assertFalse(chat.dispatched(t))
        held = chat.open_work()["messages"][mid]                              # handed to its mod, addressed
        self.assertEqual((held["thread"], held["text"]), (tid, "status?"))
        self.assertIsNone(chat.message(mid).get("received"))                  # wb took nothing for it
        self.assertEqual(chat.thread_state(t)["state"], "running")            # waiting for its mod
        chat.ack(mid, "key", "now", tid)                                      # the mod delivered it
        st = chat.thread_state(t)
        self.assertEqual((st["state"], st["host"], st["tmux"]), ("running", "wb", f"wb-{sid}"))
        (self.tmux / f"wb-{sid}.pane").write_text("Bash command\n ls -la\n Do you want to proceed?\n ❯ 1. Yes\n   4. No\n")
        st = chat.thread_state(t)
        self.assertEqual((st["state"], st["say"]), ("waiting", "Waiting for an answer at the computer in "
                                                               f"{self.app}. At your computer: cd {self.app} && wb attach"))
        code, again = self.send({"text": "and?", "repo": self.app}, tok)       # the same conversation, live
        self.assertEqual((again["thread"], again["routed"]), (tid, "thread"))
        self.assertIn(again["message"]["id"], chat.open_work()["messages"])
        self.assertEqual(len([c for c in self.tmux_calls() if c[2:3] == ["new-session"]]), 1)

    def test_attach_joins_the_tmux_session_mid_turn_and_opens_it_here_once_idle(self):
        tok = chat.agent_add("hermes", dispatch="claude")
        got = self.send({"text": "go", "repo": self.app}, tok)[1]
        tid = got["thread"]
        sid = tid.partition(":")[2]
        h = self.hosted(tid)
        pane = self.tmux / f"wb-{sid}.pane"
        pane.write_text("✻ Cultivating… (3s)\n  ⏸ manual mode on · esc to interrupt\n")
        with contextlib.chdir(self.app):
            out, _, code = self.attach("--print")
        self.assertEqual((code, out.splitlines()[-1]), (0, f"{self.bin / 'tmux'} -L wb attach-session -t =wb-{sid}"))
        self.assertTrue(chat._alive(h["pid"], h["start"]))                     # joined, never ended
        ran = []
        with contextlib.chdir(self.app), mock.patch.object(sys.stdin, "isatty", lambda: True), \
                mock.patch.dict(os.environ, {"TMUX": "/tmp/tmux-1/default,1,0"}), mock.patch("sys.stdout") as tty, \
                mock.patch.object(os, "execvpe", lambda f, a, e: ran.append((a, "TMUX" in e))), \
                mock.patch.object(os, "execvp", lambda f, a: ran.append((a, None))):
            tty.isatty.return_value = True
            cli.main(["attach"])                                               # in the user's own tmux too
        self.assertEqual(ran, [([str(self.bin / "tmux"), "-L", "wb", "attach-session", "-t", f"=wb-{sid}"], False)])
        chat.ack(got["message"]["id"], sid, "now", tid)                       # its mod took the batch and answered
        chat.turn_ended([got["message"]["id"]], by=sid, thread=tid)
        pane.write_text("❯ \n  ⏸ manual mode on · ? for shortcuts\n")              # idle: opened in this terminal
        with contextlib.chdir(self.app):
            out, _, code = self.attach("--print")
        self.assertEqual(code, 0)
        self.assertIn(["-L", "wb", "kill-session", "-t", f"=wb-{sid}"], self.tmux_calls())
        self.assertFalse(chat._alive(h["pid"], h["start"]))                    # its Claude Code ended
        self.assertEqual(out.splitlines()[-1], f"cd {self.app} && claude --permission-mode default --resume {sid}")
        self.assertFalse(headless.host_record(tid))

    def test_a_trust_dialog_in_the_pane_kills_the_session_and_the_turn_runs_as_print(self):
        os.environ["FAKE_TMUX_SCREEN"] = ("Quick safety check: Is this a project you created or one you trust?\n"
                                          " ❯ No, exit\n   Yes, I trust this folder\n")
        os.environ["FAKE_TUI_REGISTER"] = "0"
        tok = chat.agent_add("hermes", dispatch="claude")
        tid = self.send({"text": "go", "repo": self.app}, tok)[1]["thread"]
        turn = self.settled(tid)[0]
        sid = tid.partition(":")[2]
        self.assertIn(["-L", "wb", "kill-session", "-t", f"=wb-{sid}"], self.tmux_calls())
        self.assertFalse(any("send-keys" in c for c in self.tmux_calls()))     # never answered
        h = headless.host_record(tid)
        self.assertEqual((h["host"], h["trust"]), ("print", "needed"))
        argv = self.calls()[0]["argv"]
        self.assertEqual((turn["outcome"], argv[argv.index("--permission-mode") + 1]), ("ran", "dontAsk"))
        self.assertEqual(headless.claude_host(chat.thread_record(tid)), "tmux")  # trusted since: tried again

    def test_an_untrusted_project_or_no_tmux_runs_print_and_nothing_differs(self):
        # a git repository under a trusted directory isn't trusted itself (E19): Claude Code asks there
        (Path(os.environ["CLAUDE_CONFIG_DIR"]) / ".claude.json").write_text(json.dumps(
            {"projects": {str(Path(self.app).parent): {"hasTrustDialogAccepted": True}}}))
        tok = chat.agent_add("hermes", dispatch="claude")
        tid = self.send({"text": "go", "repo": self.app}, tok)[1]["thread"]
        self.assertEqual(self.settled(tid)[0]["outcome"], "ran")
        self.assertEqual(self.tmux_calls(), [])                               # not even asked
        (self.bin / "tmux").unlink()                                          # no tmux, the project trusted
        (Path(os.environ["CLAUDE_CONFIG_DIR"]) / ".claude.json").write_text(
            json.dumps({"projects": {self.lib: {"hasTrustDialogAccepted": True}}}))
        other = self.send({"text": "go", "repo": self.lib}, tok)[1]["thread"]
        self.assertEqual(self.settled(other)[0]["outcome"], "ran")
        self.assertEqual([c["argv"][c["argv"].index("--permission-mode") + 1] for c in self.calls()], ["dontAsk"] * 2)
        self.assertEqual((headless.host_record(tid), headless.host_record(other)), ({}, {}))
        self.assertIsNone(headless.tmux_line()[0])                            # doctor: a note, never BAD
        self.assertIn("tmux isn't on this PATH", run_wb("chat", "live"))

    def test_a_host_that_never_registers_is_ended_and_the_thread_runs_print_for_a_while(self):
        os.environ["FAKE_TUI_REGISTER"] = "0"
        with mock.patch.object(headless, "unavailable", lambda d: ""):
            t = headless.open_thread(self.app, "hermes", {"dispatch": True, "driver": "claude"})
        sid = t["thread"].partition(":")[2]
        with mock.patch.object(headless, "REGISTER_WAIT", 1.0):
            why = headless.tmux_start(t, [])
        self.assertIn("didn't register within", why)
        self.assertIn(["-L", "wb", "kill-session", "-t", f"=wb-{sid}"], self.tmux_calls())
        self.assertEqual(headless.host_record(t["thread"])["host"], "print")
        self.assertEqual(headless.claude_host(t), "print")
        self.assertTrue(headless.tmux_line()[0])                              # found and on: ok

    def starting(self, delay: str, tok: str | None = None) -> tuple[str, str]:
        """A dispatch whose tmux host is still starting (its Claude Code registers ``delay`` s in)."""
        os.environ["FAKE_TUI_DELAY"] = delay
        got = self.send({"text": "go", "repo": self.app}, tok or chat.agent_add("hermes", dispatch="claude"))[1]
        tid = got["thread"]
        deadline = time.time() + 30
        while not headless.tmux_starting(tid) and time.time() < deadline:
            time.sleep(0.02)
        self.assertTrue(headless.tmux_starting(tid))
        self.assertEqual(headless.tmux_hosted(chat.thread_record(tid)), "")   # host.json not written yet
        return tid, got["message"]["id"]

    def tuis(self) -> list[dict]:
        return [json.loads(x) for x in self.log.read_text().splitlines() if '"tui"' in x] if self.log.exists() else []

    def test_attach_while_the_tmux_host_starts_joins_it_there_and_never_resumes_a_second_claude_beside_it(self):
        # #1772: attach during the host's start-up took the -p path, followed the driver, and once
        # the pane registered exec'd `claude --resume` beside the live tmux Claude Code: two writers.
        # Its review: the pane shows its idle prompt as it registers (the mod takes the batch the
        # driver handed it at its next poll), and the first fix ended that session there
        os.environ["FAKE_TMUX_SCREEN"] = "❯ \n  ⏸ manual mode on · ? for shortcuts\n"
        tid, mid = self.starting("1.5")
        sid = tid.partition(":")[2]
        with contextlib.chdir(self.app):
            out, err, code = self.attach("--print")
        lines = out.splitlines()
        self.assertEqual(code, 0, err)
        self.assertIn(cli.TMUX_STARTING.format(tid=tid), lines)
        self.assertEqual(lines[-1], f"{self.bin / 'tmux'} -L wb attach-session -t =wb-{sid}")
        self.assertNotIn("--resume", out)
        h = self.hosted(tid)
        self.assertTrue(chat._alive(h["pid"], h["start"]))                     # the one writer, alive
        self.assertEqual((len(self.tuis()), self.calls()), (1, []))            # one Claude Code, no -p turn
        self.assertIn(mid, chat.open_work()["messages"])                       # its mod delivers the batch
        chat.ack(mid, "key", "now", tid)                                      # it took it; its turn not begun
        with contextlib.chdir(self.app):
            out, err, code = self.attach("--print")
        self.assertEqual((code, out.splitlines()[-1]), (0, lines[-1]), err)   # busy: joined, never ended
        self.assertTrue(chat._alive(h["pid"], h["start"]))

    def test_a_tmux_host_that_comes_up_while_attach_follows_is_joined_and_thread_attach_names_it(self):
        # #1772: the driver took the live branch after attach's first look; re-read once the wait ends
        os.environ["FAKE_TMUX_SCREEN"] = "✻ Cultivating… (3s)\n  ⏸ manual mode on · esc to interrupt\n"
        tok = chat.agent_add("hermes", dispatch="claude")
        tid, _ = self.starting("1.0", tok)
        sid = tid.partition(":")[2]
        join = shlex.join(headless.tmux_attach_argv(f"wb-{sid}"))
        with mock.patch.object(headless, "tmux_starting", lambda _tid: False):   # its first look missed it
            out, err, code = said("chat", "thread", "attach", tid)
        self.assertEqual((code, out.splitlines()[-1]), (0, join), err)
        self.assertNotIn("--resume", out)
        self.assertEqual((len(self.tuis()), self.calls()), (1, []))
        headless.tmux_stop(chat.thread_record(tid))                           # ended: the next send starts another
        self.assertEqual(self.starting("1.0", tok)[0], tid)
        with mock.patch.object(headless, "tmux_starting", lambda _tid: False), contextlib.chdir(self.app):
            out, err, code = self.attach("--print")
        self.assertEqual((code, out.splitlines()[-1]), (0, join), err)        # wb attach re-reads it too
        self.assertNotIn("--resume", out)
        self.assertEqual((len(self.tuis()), self.calls()), (2, []))

    def test_stop_while_the_tmux_host_starts_ends_its_session_and_hands_the_batch_to_the_terminal(self):
        # #1772: --stop killed the driver inside tmux_start, so host.json never came and the session
        # outlived it, a Claude Code nothing ended, and the batch, never taken, stayed held
        os.environ["FAKE_TUI_REGISTER"] = "0"
        tid, mid = self.starting("0")
        sid = tid.partition(":")[2]
        deadline = time.time() + 10
        while not self.tuis() and time.time() < deadline:
            time.sleep(0.02)
        pane = self.tuis()[0]["pid"]
        driver = store.read_json(headless.thread_dir(tid) / "turn.json", {})["pid"]
        with contextlib.chdir(self.app):
            out, err, code = self.attach("--stop", "--print")
        self.assertEqual(code, 0, err)
        self.assertEqual(out.splitlines()[-1], f"cd {self.app} && claude --permission-mode default --resume {sid}")
        self.assertIn(["-L", "wb", "kill-session", "-t", f"=wb-{sid}"], self.tmux_calls())
        for pid in (pane, driver):
            deadline = time.time() + 5
            while chat._alive(pid, None) and time.time() < deadline:
                time.sleep(0.05)
            self.assertFalse(chat._alive(pid, None), pid)                     # its Claude Code and driver ended
        self.assertEqual((headless.host_record(tid), headless.running(tid)), ({}, False))
        self.assertIn(mid, chat.open_work()["messages"])                       # the terminal's mod delivers it
        self.assertEqual(self.calls(), [])                                    # never run as -p

    def test_a_message_its_mod_takes_as_idle_attach_ends_the_session_is_answered_as_stopped(self):
        # the #1772 review: a take between _attach_tmux's look (nothing owed) and its kill-session
        # was ended by no one, so the agent's wait on it never ended
        tok = chat.agent_add("hermes", dispatch="claude")
        got = self.send({"text": "go", "repo": self.app}, tok)[1]
        tid, first = got["thread"], got["message"]["id"]
        sid = tid.partition(":")[2]
        self.hosted(tid)
        chat.ack(first, sid, "now", tid)
        chat.turn_ended([first], by=sid, thread=tid)                          # answered: the pane is idle
        late = []
        real = headless.tmux_stop

        def taken_meanwhile(t, why="", **kw):
            m = self.send({"text": "and?", "repo": self.app}, tok)[1]["message"]["id"]
            chat.ack(m, sid, "now", tid)                                       # its mod took it just now
            late.append(m)
            return real(t, why, **kw)
        with contextlib.chdir(self.app), mock.patch.object(headless, "tmux_stop", taken_meanwhile):
            out, err, code = self.attach("--print")
        self.assertEqual((code, out.splitlines()[-1]),
                         (0, f"cd {self.app} && claude --permission-mode default --resume {sid}"), err)
        st = chat.wait_state(late[0], "hermes")
        self.assertEqual(([r["text"] for r in st["replies"]], st["done"]), ([headless.STOP_REPLY], True))
        self.assertEqual(headless.turns(tid)[-1]["outcome"], "stopped")

    def test_stop_as_the_starting_pane_registers_leaves_the_thread_stood_by_for_the_terminal(self):
        # the #1772 review: the pane's registration, after the stand-by, was the roster's newest row;
        # once kill ended that pane the thread read as wb's again, release left it so (the row has a
        # pid), and the next agent message ran a -p turn beside the terminal
        with mock.patch.object(headless, "unavailable", lambda d: ""):
            t = headless.open_thread(self.app, "hermes", {"dispatch": True, "driver": "claude"})
        tid, sid = t["thread"], t["session"]
        m = chat.send("go", "hermes", role="agent", thread=tid, held=True)
        driver = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
        self.addCleanup(driver.kill)
        store.write_json(headless.thread_dir(tid) / "turn.json",
                         {"pid": driver.pid, "start": chat._started(driver.pid), "ts": store.now(),
                          "pgid": driver.pid, "host": "tmux"})
        name = headless.tmux_name(t)
        headless._tmux("new-session", "-d", "-s", name, "-c", self.app, "--",
                       sys.executable, "-c", "import time; time.sleep(60)")
        pane = json.loads((self.tmux / f"{name}.json").read_text())["pid"]
        real = headless.kill

        def registers_first(tid_, **kw):
            chat.thread_register("claude", sid, pane, cwd=self.app)           # its mod, after the stand-by
            return real(tid_, **kw)
        with mock.patch.object(headless, "kill", registers_first), contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(cli._attach_take_over(chat.thread_record(tid), 0, "wb attach", "again", stop=True))
        driver.wait(10)
        deadline = time.time() + 5
        while chat._alive(pane, None) and time.time() < deadline:
            time.sleep(0.05)
        self.assertFalse(chat._alive(pane, None))                              # its Claude Code ended
        rec = chat.thread_record(tid)
        self.assertEqual((rec["state"], rec.get("pid"), rec.get("attaching")), ("standby", None, None))
        self.assertFalse(chat.dispatched(rec))                                 # the terminal's, not wb's
        self.assertTrue(headless._stood_by(rec))
        self.assertIn(m["id"], chat.open_work()["messages"])                   # the terminal's mod delivers it

    def test_stop_as_the_starting_pane_registers_answers_what_its_mod_took_as_stopped(self):
        # the #1772 second review: the pane registered, its mod took C (a `now` receipt), then kill
        # ended it; no turn row listed C (the live branch's turn.json has no ids) and no host.json let
        # recover cut it, so the agent's wait on C never became done
        with mock.patch.object(headless, "unavailable", lambda d: ""):
            t = headless.open_thread(self.app, "hermes", {"dispatch": True, "driver": "claude"})
        tid, sid = t["thread"], t["session"]
        m = chat.send("go", "hermes", role="agent", thread=tid, held=True)
        driver = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
        self.addCleanup(driver.kill)
        store.write_json(headless.thread_dir(tid) / "turn.json",
                         {"pid": driver.pid, "start": chat._started(driver.pid), "ts": store.now(),
                          "pgid": driver.pid, "host": "tmux"})
        name = headless.tmux_name(t)
        headless._tmux("new-session", "-d", "-s", name, "-c", self.app, "--",
                       sys.executable, "-c", "import time; time.sleep(60)")
        pane = json.loads((self.tmux / f"{name}.json").read_text())["pid"]
        real, took = headless.kill, []

        def registers_and_takes(tid_, **kw):
            chat.thread_register("claude", sid, pane, cwd=self.app)           # its mod, after the stand-by
            c = chat.send("and C", "hermes", role="agent", thread=tid)
            chat.ack(c["id"], sid, "now", tid)                                 # ... which takes C
            took.append(c["id"])
            return real(tid_, **kw)
        with mock.patch.object(headless, "kill", registers_and_takes), contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(cli._attach_take_over(chat.thread_record(tid), 0, "wb attach", "again", stop=True))
        driver.wait(10)
        c = took[0]
        self.assertEqual([(r["outcome"], r["ids"]) for r in headless.turns(tid) if r["ids"]], [("stopped", [c])])
        self.assertEqual(headless._taken_open(tid), {})
        st = chat.wait_state(c, "hermes")
        self.assertEqual(([r["text"] for r in st["replies"]], st["done"]),
                         ([headless.STOP_REPLY + headless.STOP_HANDED], True))
        self.assertEqual(st["replies"][0]["handed"], [m["id"]])
        self.assertIn(m["id"], chat.open_work()["messages"])                   # the batch: the terminal's
        self.assertFalse(chat.wait_state(m["id"], "hermes")["done"])           # never done by C's stop

    def test_a_host_that_fails_to_start_after_a_stand_by_hands_the_batch_to_the_terminal_and_runs_no_print_turn(self):
        # #1772: the driver's -p fallback took the batch even when an attach had stood the thread by
        with mock.patch.object(headless, "unavailable", lambda d: ""):
            t = headless.open_thread(self.app, "hermes", {"dispatch": True, "driver": "claude"})
        tid = t["thread"]
        m = chat.send("go", "hermes", role="agent", thread=tid, held=True)
        store.write_json(headless.thread_dir(tid) / "turn.json",
                         {"pid": os.getpid(), "start": chat._started(os.getpid()), "ts": store.now()})

        def failed(t, msgs):
            headless.stop(tid, 0)                                              # an attach, while it starts
            return "its Claude Code didn't register"
        with mock.patch.object(headless, "tmux_start", failed), mock.patch.object(headless, "turn") as turn:
            self.assertEqual(headless.drive(tid), 0)
        turn.assert_not_called()
        self.assertIn(m["id"], chat.open_work()["messages"])
        self.assertIsNone(chat.message(m["id"]).get("received"))              # wb took nothing for it
        self.assertFalse((headless.thread_dir(tid) / "turn.json").exists())

    def test_a_host_gone_with_a_turn_it_took_is_cut_once_and_an_idle_one_is_ended(self):
        tok = chat.agent_add("hermes", dispatch="claude")
        got = self.send({"text": "go", "repo": self.app}, tok)[1]
        tid, mid = got["thread"], got["message"]["id"]
        h = self.hosted(tid)
        chat.ack(mid, "key", "now", tid)                                      # its mod delivered it
        os.kill(h["pid"], signal.SIGKILL)                                     # and its Claude Code died
        deadline = time.time() + 10
        while chat._alive(h["pid"], h["start"]) and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(headless.recover(), [tid])
        self.assertEqual(headless.recover(), [])                              # once
        self.assertFalse((headless.thread_dir(tid) / headless.HOST).exists())  # wb hosts the next one
        self.assertEqual([(r["outcome"], r["ids"], r["host"]) for r in headless.turns(tid)], [("interrupted", [mid], "tmux")])
        said = chat.wait_state(mid, "hermes")
        self.assertTrue(said["done"])
        self.assertTrue(said["replies"][0]["text"].startswith("Workbench: a crash cut off"))
        self.assertEqual(chat.thread_state(chat.thread_record(tid))["state"], "interrupted")
        nxt = self.send({"text": "again", "repo": self.app}, tok)[1]          # wb hosts it again: a new tmux host
        h2 = self.hosted(nxt["thread"])
        self.assertEqual(nxt["thread"], tid)
        new = [c for c in self.tmux_calls() if c[2:3] == ["new-session"]]
        self.assertIn("--resume", new[-1])                                     # its conversation exists
        self.assertNotIn("--append-system-prompt", new[-1])
        with mock.patch.object(headless, "TMUX_IDLE", -1):                    # idle, nobody attached, nothing owed
            chat.ack(nxt["message"]["id"], "key", "now", tid)
            chat.turn_ended([nxt["message"]["id"]], by="key", thread=tid)
            headless.recover()
        self.assertFalse(chat._alive(h2["pid"], h2["start"]))
        self.assertEqual(len(headless.turns(tid)), 1)                         # ended, not cut
        self.assertFalse((headless.thread_dir(tid) / headless.HOST).exists())


# a driver that dies at one point of its turn (#1802's crash points, 2026-12-04): FAKE_CRASH_AT names
# it, `<point>` or `<point>:<n>` for its n-th time, and the driver SIGKILLs itself there: `take` before
# turn.json names a batch's ids, `ack` before a message's receipt, `journal` before turn.json's `end`, `row` before its turns.jsonl row, `reply`
# before its answer, `ended` before its turn end. Loaded by every process with this on PYTHONPATH.
CRASH_HOOK = textwrap.dedent(f"""\
    import os, signal, sys
    at = os.environ.get("FAKE_CRASH_AT")
    if at and os.environ.get("WB_HEADLESS"):
        sys.path.insert(0, {str(Path(__file__).resolve().parent.parent)!r})
        from workbench import chat, store
        point, _, nth = at.partition(":")
        seen = [0]
        def crash(name, real, when=lambda *a, **k: True):
            def hooked(*a, **k):
                if name == point and when(*a, **k):
                    seen[0] += 1
                    if seen[0] == int(nth or 1):
                        os.kill(os.getpid(), signal.SIGKILL)
                return real(*a, **k)
            return hooked
        chat.ack = crash("ack", chat.ack)
        chat.reply = crash("reply", chat.reply)
        chat.turn_ended = crash("ended", chat.turn_ended)
        store.write_json = crash("take", crash("journal", store.write_json,
                                 lambda path, data, *a, **k: str(path).endswith("turn.json") and "end" in data),
                                 lambda path, data, *a, **k: str(path).endswith("turn.json") and "ids" in data)
        store.append_jsonl = crash("row", store.append_jsonl,
                                   lambda path, *a, **k: str(path).endswith("turns.jsonl") and "headless" in str(path))
    """)


def crash_hook(test) -> None:
    """CRASH_HOOK on the drivers' PYTHONPATH, for ``test``."""
    hook = Path(test.tmp.name) / "crash-hook"
    hook.mkdir()
    (hook / "sitecustomize.py").write_text(CRASH_HOOK)
    os.environ["PYTHONPATH"] = os.pathsep.join(x for x in (str(hook), os.environ.get("PYTHONPATH")) if x)


def crashed(test, tok: str, at: str, text: str) -> tuple[str, str, dict]:
    """A message sent to ``test.app``'s conversation, and its turn's driver dead at ``at``: its
    thread, the message and the turn.json it left."""
    os.environ["FAKE_CRASH_AT"] = at
    got = test.send({"text": text, "repo": test.app}, tok)[1]
    tid, mid = got["thread"], got["message"]["id"]
    d = headless.thread_dir(tid)
    cur, deadline = {}, time.time() + 30
    while time.time() < deadline:
        cur = store.read_json(d / "turn.json", None) or {}
        if cur and not chat._alive(cur.get("pid"), cur.get("start")):
            break
        time.sleep(0.05)
    os.environ.pop("FAKE_CRASH_AT")                                              # the next driver lives
    test.assertTrue(cur, (d / "turn.log").read_text())
    test.assertFalse(chat._alive(cur["pid"], cur.get("start")))
    return tid, mid, cur


class CrashPoints(FakeDrivers):
    """A headless turn's driver killed at each point of its turn (#1802, #1801, 2026-12-04): every
    message is answered once or still waits for the next turn, a wait is never done before its
    turn ends, and an answered turn never runs (nor is paid) again."""

    def setUp(self):
        super().setUp()
        crash_hook(self)
        self.tok = chat.agent_add("hermes", dispatch="claude")

    def crashed(self, at: str, text: str = "build the parser") -> tuple[str, str, dict]:
        return crashed(self, self.tok, at, text)

    def answers(self, mid: str) -> list[str]:
        return [r["text"] for r in chat.wait_state(mid, "hermes")["replies"]]

    def test_a_driver_killed_as_it_takes_a_batch_leaves_the_message_waiting_and_recover_runs_it_once(self):
        for n, at in enumerate(("take", "ack"), 1):                            # before its journal, then before its ack
            with self.subTest(at=at):
                tid, mid, cur = self.crashed(at, f"go {at}")
                self.assertEqual(cur.get("ids"), None if at == "take" else [mid])
                self.assertEqual([m["id"] for m in headless.waiting(tid)], [mid])   # never acked: still waits
                self.assertFalse(chat.wait_state(mid, "hermes")["done"])
                self.assertEqual(headless.recover(tid), [])                     # nothing was cut
                turns = self.settled(tid, n)
                self.assertEqual([(t["outcome"], t["ids"]) for t in turns if mid in t["ids"]], [("ran", [mid])])
                self.assertEqual(len(self.calls()), n)
                self.assertEqual(self.answers(mid)[-1:], ["Done: added --json."])
                self.assertTrue(chat.wait_state(mid, "hermes")["done"])

    def test_a_held_message_with_no_driver_reads_running_only_once_a_turn_runs_it(self):
        tid, mid, _ = self.crashed("ack")
        (headless.thread_dir(tid) / "turn.json").unlink()                       # as recover found it: no driver
        st = chat.thread_state(chat.thread_record(tid))
        self.assertEqual(st["state"], "running")
        self.assertTrue(headless.running(tid) or headless.turns(tid))           # because a turn runs it now
        self.assertEqual([t["ids"] for t in self.settled(tid)], [[mid]])
        self.assertEqual(self.answers(mid), ["Done: added --json."])

    def test_a_driver_killed_after_its_row_sends_the_answer_it_had_and_never_runs_the_turn_again(self):
        tid, mid, cur = self.crashed("reply")
        self.assertEqual(cur["end"]["said"], "Done: added --json.")              # its end, journaled
        self.assertEqual(self.answers(mid), [])
        self.assertFalse(chat.wait_state(mid, "hermes")["done"])
        run_wb("chat", "carry-on", "on")                                        # nothing carries on: it ran
        self.assertEqual(headless.recover(tid), [])
        self.assertEqual(headless.recover(tid), [])
        self.assertEqual([(t["outcome"], t["usd"]) for t in headless.turns(tid)], [("ran", 0.05)])
        self.assertEqual(headless.spend(tid), 0.05)
        self.assertEqual(self.answers(mid), ["Done: added --json."])
        self.assertTrue(chat.wait_state(mid, "hermes")["done"])
        self.assertEqual(len(self.calls()), 1)
        self.assertFalse((headless.thread_dir(tid) / "turn.json").exists())

    def test_a_driver_killed_after_its_answer_ends_the_turn_once_and_an_answered_message_never_runs_twice(self):
        tid, mid, _ = self.crashed("ended")
        self.assertEqual(self.answers(mid), ["Done: added --json."])
        self.assertFalse(chat.wait_state(mid, "hermes")["done"])               # its turn hadn't ended
        run_wb("chat", "carry-on", "on")
        self.assertEqual(headless.recover(tid), [])
        time.sleep(0.5)                                                         # a carried-on turn would have begun
        self.assertEqual([t["outcome"] for t in headless.turns(tid)], ["ran"])
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.answers(mid), ["Done: added --json."])
        self.assertTrue(chat.wait_state(mid, "hermes")["done"])
        self.assertEqual(sum(mid in (r.get("ids") or []) for r in chat._turns()), 1)

    def test_a_driver_killed_after_claude_answered_but_before_its_end_settles_the_answer_from_its_events(self):
        for at in ("journal", "row"):
            with self.subTest(at=at):
                tid, mid, _ = self.crashed(at, f"go {at}")
                headless.recover(tid)
                ran = [t for t in headless.turns(tid) if mid in t["ids"]]
                self.assertEqual([(t["outcome"], t["usd"]) for t in ran], [("ran", 0.05)])
                self.assertEqual(self.answers(mid)[-1:], ["Done: added --json."])
                self.assertTrue(chat.wait_state(mid, "hermes")["done"])
        self.assertEqual(len(self.calls()), 2)                                  # one claude each, never again

    def test_a_driver_killed_alone_leaves_its_claude_running_as_the_turn_and_its_answer_is_recorded(self):
        gate = Path(self.tmp.name) / "gate"
        os.environ["FAKE_CLAUDE_GATE"] = str(gate)
        got = self.send({"text": "one", "repo": self.app}, self.tok)[1]
        tid, first = got["thread"], got["message"]["id"]
        d = headless.thread_dir(tid)
        deadline = time.time() + 30
        while not (store.read_json(d / "turn.json", None) or {}).get("child") and time.time() < deadline:
            time.sleep(0.05)
        cur = store.read_json(d / "turn.json", None)
        os.kill(cur["pid"], signal.SIGKILL)                                     # the OOM killer: the driver alone
        while chat._alive(cur["pid"], cur["start"]) and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(chat._alive(cur["child"], cur["child_start"]))
        self.assertTrue(headless.running(tid))
        self.assertEqual(headless.recover(tid), [])                             # never "nothing re-ran"
        self.assertTrue((d / "turn.json").exists())
        second = self.send({"text": "two", "thread": tid}, self.tok)[1]["message"]["id"]
        self.assertEqual(headless.start(tid), "running")                        # no second turn beside it
        self.assertEqual(chat.thread_state(chat.thread_record(tid))["state"], "running")
        gate.touch()
        while chat._alive(cur["child"], cur["child_start"]) and time.time() < deadline:
            time.sleep(0.05)
        headless.recover(tid)                                                   # as the chat server's loop does
        turns = self.settled(tid, 2)
        self.assertEqual([(t["outcome"], t["ids"]) for t in turns], [("ran", [first]), ("ran", [second])])
        self.assertEqual(len(self.calls()), 2)
        one, two = self.calls()
        self.assertGreaterEqual(two["began"], one["ended"])                    # never two at once
        self.assertEqual(self.answers(first)[:1], ["Done: added --json."])
        self.assertEqual(self.answers(second)[-1:], ["Done: added --json."])
        self.assertFalse(any("Cut off" in x for x in self.answers(first)))

    def test_a_wait_on_a_message_held_for_the_next_turn_is_not_done_when_the_turn_before_it_ends(self):
        gate = Path(self.tmp.name) / "gate"
        os.environ.update(FAKE_CLAUDE_GATE=str(gate), FAKE_CRASH_AT="ack:2")    # its driver dies at the next batch's ack
        got = self.send({"text": "one", "repo": self.app}, self.tok)[1]
        tid = got["thread"]
        deadline = time.time() + 30
        while not self.log.exists() and time.time() < deadline:
            time.sleep(0.05)
        second = self.send({"text": "two", "thread": tid}, self.tok)[1]["message"]["id"]
        gate.touch()
        d = headless.thread_dir(tid)
        while time.time() < deadline:
            cur = store.read_json(d / "turn.json", None) or {}
            if cur and not chat._alive(cur.get("pid"), cur.get("start")):
                break
            time.sleep(0.05)
        os.environ.pop("FAKE_CRASH_AT")
        self.assertEqual(sorted(cur), sorted([*headless.DRIVER_FIELDS, "ids", "turn_ts"]))  # nothing of the first turn's
        self.assertEqual(cur["ids"], [second])
        self.assertEqual(self.answers(second), ["Done: added --json."])        # the first turn's reply to hermes
        self.assertFalse(chat.wait_state(second, "hermes")["done"])            # ... is not this message's turn
        headless.recover(tid)
        self.settled(tid, 2)
        self.assertEqual([t["ids"] for t in headless.turns(tid)], [[got["message"]["id"]], [second]])
        self.assertTrue(chat.wait_state(second, "hermes")["done"])


class HeadlessGates(Base):
    """A turn nobody at the computer can answer (#1761, #1762, 2026-12-04): a headless conversation
    another agent opened (WB_HEADLESS), or a scheduled fire (WB_SCHEDULE). What only the user decides
    (a merge, a role, the cap, spend, a setting, an Asking line) fails closed there at any Asking
    first level, and a session at the computer is asked no more than before (#1720)."""

    HEADLESS = {"CLAUDECODE": "1", "WB_HEADLESS": "claude:abc"}

    def setUp(self):
        super().setUp()
        path = Path(self.tmp.name) / "catalog.json"
        path.write_text(json.dumps({"data": ROLE_CATALOG, "auth": ROLE_AUTH}))
        os.environ["WB_FAKE_CATALOG"] = str(path)
        models.hosted(fresh=True)
        # its runners' keep_awake on WSL: the fake that ends with the runner, as FakeDrivers' turns
        bin = Path(self.tmp.name) / "ps-bin"
        bin.mkdir()
        fake_powershell(bin)
        os.environ["PATH"] = f"{bin}{os.pathsep}{os.environ['PATH']}"
        self.routes = Path(os.environ["WB_ROUTES"])
        self.routes.write_text(json.dumps({"v": 1, "day_usd": 5, "roles": {
            "trivial": {"via": "gpu", "api": "deepseek/deepseek-flash"}}}))

    def wb(self, env: dict, *argv):
        out, err, code = io.StringIO(), io.StringIO(), 0
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out), redirect_stderr(err):
            try:
                cli.main(list(argv))
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def test_a_headless_turns_plain_accept_never_merges_though_the_user_said_always_merge(self):
        # #1761: only --merge was refused under WB_HEADLESS; a plain accept still merged through
        # merge_on_accept once Asking first said never (the level, or "never ask: merge")
        self.start("t-one", "ok")
        self.start("t-two", "ok", "--queue")
        for name in ("t-one", "t-two"):
            wait_phase(name, {"review"})
        studio.set_ask_level("never")
        code, out, err = self.wb(self.HEADLESS, "accept", "t-one", "-m", "feat: one")
        self.assertEqual(code, 0, err)
        self.assertNotIn("merged into", out)
        studio.set_ask_level("normal")
        studio.set_ask("merge", "never", said="always merge")
        code, out, err = self.wb(self.HEADLESS, "accept", "t-two", "-m", "feat: two")
        self.assertEqual(code, 0, err)
        self.assertNotIn("merged into", out)
        studio.set_ask("merge", "default")                   # the first accept's one offer: never spent here
        with mock.patch.dict(os.environ, self.HEADLESS):
            self.assertEqual(cli._merge_offer(), "")
        self.assertFalse((store.home() / cli.MERGE_OFFERED).exists())
        self.assertIn("always merge", cli._merge_offer())    # the user's own session still has it

    def test_a_headless_turn_changes_no_role_cap_or_asking_line_and_starts_nothing_on_an_api_model(self):
        # #1762: at the default level neither roles nor spend is asked about, and a headless turn
        # runs as CLAUDECODE or its OpenCode session, so another agent's request changed them unasked
        for env in (self.HEADLESS, {"OPENCODE_SESSION_ID": "ses_x", "WB_HEADLESS": "opencode:ses_x"},
                    {"CLAUDECODE": "1", "WB_SCHEDULE": "night"}, {"WB_SCHEDULE": "night"}):  # a driver unmarked too
            with self.subTest(env=env):
                with mock.patch.dict(os.environ, env):
                    self.assertTrue(routes.asked(["spend"])[0])
                for argv in (("route", "trivial", "api"), ("route", "cap", "100"), ("route", "cap", "3"),
                             ("route", "--dry-run", "--json", "cap", "100"), ("route", "--dry-run", "--json", "cap", "3"),
                             ("settings", "set", "cap", "100"),
                             ("settings", "set", "splash", "off"), ("deepmode", "side", "api")):
                    code, _, err = self.wb(env, *argv)
                    self.assertEqual(code, 3, (argv, err))
                    self.assertIn("the user decides", err)
                    self.assertNotIn("wb studio ask", err)        # no line to stop asking: not theirs to write
                self.assertEqual(json.loads(self.routes.read_text()),
                                 {"v": 1, "day_usd": 5, "roles": {"trivial": {"via": "gpu", "api": "deepseek/deepseek-flash"}}})
                for argv in (("studio", "level", "never"), ("studio", "ask", "spend", "never", "--said", "ok"),
                             ("studio", "limit", "100"), ("studio", "updates", "auto"),
                             ("upstream", "mode", "auto"), ("upstream", "mode", "never")):
                    code, _, err = self.wb(env, *argv)
                    self.assertNotEqual(code, 0, (argv, err))
                    self.assertIn("the user decides", err)
                self.assertEqual((studio.level_said(), studio.asks("spend")[0], studio.limit()), ("normal", False, None))
                self.assertEqual((upstream.mode(), upstream.effective_mode()), ("daily", "daily"))  # the review
                m = models.Model(id="deepseek/deepseek-flash", provider="deepseek", name="deepseek-flash",
                                 base_url="https://api.example/v1", engine="api", label="DeepSeek (API)",
                                 kind="api", key="stored")
                with mock.patch.dict(os.environ, env), self.assertRaises(SystemExit) as e, \
                        redirect_stderr(io.StringIO()) as said:
                    cli.start_gate("t-a", m)
                self.assertEqual(e.exception.code, 3)
                self.assertIn("the user decides", said.getvalue())
                code, out, err = self.wb(env, "route", "--dry-run", "--json", "--start", "t-a", "--spec",
                                         str(self.spec), "--repo", str(self.repo), "--model", m.id)
                self.assertEqual(code, 3, (out, err))                # no dialog: exit 3, and wb start refuses
                self.assertIn("the user decides", err)
        # the same session at the computer is asked no more than before (#1720): made, and said
        code, out, err = self.wb({"CLAUDECODE": "1"}, "route", "cap", "8")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(self.routes.read_text())["day_usd"], 8)
        self.assertEqual(self.wb({"CLAUDECODE": "1"}, "studio", "level", "careful")[0], 0)

    def service_turn(self) -> dict:
        """A dispatched OpenCode conversation's indexed session, as a turn on OpenCode's background
        service sees it: OPENCODE_SESSION_ID alone, no WB_HEADLESS or WB_SCHEDULE (SERVICE_SCRUB)."""
        sid = "ses_svc1810"
        tid = f"opencode:{sid}"
        chat._thread_row("open", tid, {"driver": "opencode", "session": sid, "machine": store.machine(),
                                       "cwd": str(self.repo), "repo": str(self.repo), "title": "t",
                                       "headless": True, "by": "other-agent", "dispatch": "other-agent"})
        headless.index_put(chat.thread_record(tid))
        for k in ("WB_HEADLESS", "WB_SCHEDULE", "CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "WB_TASK"):
            os.environ.pop(k, None)
        return {"OPENCODE_SESSION_ID": sid}

    def test_a_turn_on_opencodes_service_is_unattended_by_its_session_alone(self):
        # #1810, #1816: the service drops WB_HEADLESS, so store.unattended() read the turn as the user's
        env = self.service_turn()
        with mock.patch.dict(os.environ, env):
            self.assertEqual(store.unattended(), "a headless conversation (opencode:ses_svc1810)")
            self.assertTrue(routes.asked(["roles"])[0])
            self.assertTrue(routes.asked(["spend"])[0])
            with mock.patch.dict(os.environ, {"WB_TASK": "t-1"}):              # an agent's call is no conversation
                self.assertEqual(store.unattended(), "")
            with mock.patch.object(store, "opencode_root", return_value=env["OPENCODE_SESSION_ID"]):
                with mock.patch.dict(os.environ, {"OPENCODE_SESSION_ID": "ses_its_subagent"}):  # the task tool's
                    self.assertIn("a headless conversation", store.unattended())
        with mock.patch.dict(os.environ, {"OPENCODE_SESSION_ID": "ses_the_users_own"}):
            self.assertEqual(store.unattended(), "")
        for argv in (("route", "trivial", "api"), ("route", "cap", "100"),
                     ("route", "--dry-run", "--json", "cap", "100"), ("studio", "level", "never")):
            code, _, err = self.wb(env, *argv)
            self.assertEqual(code, 3, (argv, err))
            self.assertIn("a headless conversation (opencode:ses_svc1810)", err)
        self.assertEqual(json.loads(self.routes.read_text())["day_usd"], 5)
        self.assertEqual(self.wb({"OPENCODE_SESSION_ID": "ses_the_users_own"}, "route", "cap", "8")[0], 0)

    def test_a_service_turns_plain_accept_never_merges_and_spends_no_merge_offer(self):
        # #1810: a plain accept merged on the user's standing word ("never ask: merge") there
        self.start("t-svc", "ok")
        wait_phase("t-svc", {"review"})
        env = self.service_turn()
        studio.set_ask_level("never")
        code, out, err = self.wb(env, "accept", "t-svc", "-m", "feat: svc")
        self.assertEqual(code, 0, err)
        self.assertNotIn("merged into", out)
        studio.set_ask_level("normal")
        with mock.patch.dict(os.environ, env):
            self.assertEqual(cli._merge_offer(), "")
        self.assertFalse((store.home() / cli.MERGE_OFFERED).exists())

    def test_a_scheduled_fire_whose_driver_sets_no_mark_posts_nothing_to_github_straight_away(self):
        # #1762's review (2026-12-04): an unmarked driver reads as a terminal, which always sent at once
        body = Path(self.tmp.name) / "body.md"
        body.write_text("a bug")
        with mock.patch.object(upstream, "gh", side_effect=AssertionError("posted to GitHub")):
            code, out, err = self.wb({"WB_SCHEDULE": "night"}, "upstream", "post", "issue", "--title", "T",
                                     "--body-file", str(body), "--repo", "o/r")
        self.assertEqual(code, 0, err)
        self.assertIn("queued, not posted yet", out)
        ids = [r["id"] for r in upstream.items()]
        self.assertEqual(len(ids), 1)
        with mock.patch.dict(os.environ, {"WB_SCHEDULE": "night"}):
            self.assertIn("the posts wait for the user", upstream.may_send(ids))
        self.assertEqual(upstream.may_send(ids), "")             # the user at their terminal still sends
        self.assertEqual(self.wb({}, "upstream", "mode", "auto")[0], 0)   # and still turns auto on


if __name__ == "__main__":
    unittest.main()
