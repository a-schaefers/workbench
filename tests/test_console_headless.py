"""The operator's log (workbench/console.py, the design of 2026-12-06) in the headless
conversations (headless.py, src `headless`), their prompt tool (permit.py, `permit`), Web Push
(webpush.py, `push`) and the views' watch list (live.py, `live`).

Normal: a conversation opened, its driver's start and end, each turn's start and end, each refusal,
each child that failed; an ask raised and how it ended; a push that failed, a subscription's coming
and going; a watch list that couldn't be made. Verbose: each child at its choke point, each
request, each send. Never, at either level: a message, a title, a prompt, what a driver or a
service printed, an ask's command, a push endpoint beyond its host, a key. And two leaks into
turns.jsonl and host.json fixed with it: the tail of a turn's stream, and `str()` of a timed-out
child, which is its whole argv (the prompt). Only the fakes run: tests/test_chat_headless.py's
`claude`, tests/test_headless_asks.py's, and children this file writes."""
import contextlib
import io
import json
import os
import re
import signal
import ssl
import subprocess
import sys
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # run as a script too

from workbench import chat, cli, console, headless, live, ocplugin, permit, routes, store, webpush  # noqa: E402
from tests import test_chat_headless as hl   # noqa: E402  (their classes by module: never run again here)
from tests import test_headless_asks as asks  # noqa: E402
from tests import test_workbench as tw       # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SRCS = ("headless", "permit", "push", "live")

# Every one made up for this file. None may reach the log.
MESSAGE = "CANARY-MESSAGE add the flag, and the password is hunter2-CANARY"
PROMPT = "CANARY-PROMPT a turn's whole prompt, after the two dashes"
TITLE = "CANARY-TITLE"                                        # one word: only its flag says it is text
STREAM = "CANARY-STREAM what the model wrote in the turn's last event"
STDOUT, STDERR = "CANARY-STDOUT what a driver printed", "CANARY-STDERR the last words of a driver"
COMMAND = "rm -rf CANARY-COMMAND"
PROVIDER_KEY = "sk-ant-api03-canaryProviderKey0001"
DEVICE = "CANARYdevice" + "Zx9" * 20                          # a push endpoint's path: the capability
ENDPOINT = f"https://fcm.googleapis.com/fcm/send/{DEVICE}"
SHORT_DEVICE = "CANARYshortDevice"                            # one under 32 characters: no rule but ours
SHORT_ENDPOINT = f"https://updates.push.services.mozilla.com/wpush/v2/{SHORT_DEVICE}"
BROWSER = "CANARY-BROWSER Mozilla/5.0 (a phone)"
URL_PASSWORD = "CANARYservicePassword"
CANARIES = (MESSAGE, PROMPT, TITLE, STREAM, STDOUT, STDERR, COMMAND, PROVIDER_KEY, DEVICE, SHORT_DEVICE, BROWSER,
            URL_PASSWORD, "CANARY", "hunter2")


class Logged:
    """The log of a test's own state directory, read back; the modules' memories of what they
    said last (a line when it changes) empty at its start."""

    def setUp(self):
        super().setUp()
        tmp = Path(self.tmp.name)
        os.environ.setdefault("WB_CHAT_TOKEN", str(tmp / "chat-token"))   # the test's, never the user's
        os.environ.setdefault("WB_CHAT_CONFIG", str(tmp / "chat.json"))
        for seen in (headless._SEEN, headless._WHY, webpush._SEEN):
            seen.clear()
        live._FAILED[0] = live._WATCHED[0] = permit._HEARD[0] = None
        # the log's directory decided before any test patches subprocess or the clock
        console.say("test", "begins")

    def verbose(self) -> None:
        console.set_level("verbose", by="test")

    def text(self) -> str:
        p = console.path()
        return "".join(x.read_text() for x in (p.with_name(console.OLD), p) if x.exists())

    def rows(self) -> list[dict]:
        return [r for r in console.tail(n=console.TAIL_MAX)["lines"] if r["src"] in SRCS]

    def said(self, level: str | None = None) -> list[str]:
        """Each line of this lane's as `N headless turn started thread=…`; ``level``: one alone."""
        return [f"{'V' if r['level'] == 'verbose' else 'N'} {r['src']} {r['text']}" for r in self.rows()
                if level in (None, r["level"])]

    def one(self, start: str, level: str | None = None) -> str:
        """The one line that starts so."""
        got = [x for x in self.said(level) if x.startswith(start)]
        self.assertEqual(len(got), 1, f"{start!r} in {self.said()}")
        return got[0]

    def one_holding(self, part: str) -> str:
        """The one line that holds ``part``."""
        got = [x for x in self.said() if part in x]
        self.assertEqual(len(got), 1, f"{part!r} in {self.said()}")
        return got[0]

    def none(self, start: str) -> None:
        self.assertEqual([x for x in self.said() if x.startswith(start)], [], start)

    def wait_for(self, start: str, secs: float = 30) -> str:
        """The line that starts so, once another process (a driver, the prompt tool) or a thread wrote it."""
        deadline = time.time() + secs
        while time.time() < deadline:
            if got := [x for x in self.said() if x.startswith(start)]:
                return got[0]
            time.sleep(0.02)
        self.fail(f"no line {start!r} in {self.said()}")

    def assertClean(self) -> None:
        text = self.text()
        self.assertTrue(text)
        for c in CANARIES:
            self.assertNotIn(c, text)


def children(run=None, **how):
    """headless's own `subprocess` with ``run`` (or a Mock made of ``how``) for its run: the module's
    name alone is patched, so no other thread's child (a server's, a test's before this one) is
    answered by the test's."""
    shim = types.SimpleNamespace(**{k: getattr(subprocess, k) for k in (
        "TimeoutExpired", "SubprocessError", "CalledProcessError", "CompletedProcess", "Popen", "PIPE", "DEVNULL")},
        run=run or mock.Mock(**how))
    return mock.patch.object(headless, "subprocess", shim)


def service(urlopen=None, **how):
    """webpush's own `urllib` with ``urlopen`` (or a Mock made of ``how``) for its request's: as children."""
    shim = types.SimpleNamespace(error=urllib.error, request=types.SimpleNamespace(
        Request=urllib.request.Request, urlopen=urlopen or mock.Mock(**how)))
    return mock.patch.object(webpush, "urllib", shim)


def reaped(pid: int) -> None:
    """Orphan ``pid`` (a fake tmux's Claude Code, the fake's service) waited on as it ends. In the
    PID namespace these tests run in locally (the design's section 6) the test process is its init,
    and an orphan nobody waits on stays a zombie, alive by its pid and start for the whole of every
    wait on its end (10 s each). Anywhere else it is no child of this process (ChildProcessError at
    once) and init reaps it."""
    def wait() -> None:
        with contextlib.suppress(OSError):
            os.waitpid(pid, 0)
    threading.Thread(target=wait, daemon=True).start()


def field(line: str, name: str) -> str:
    """A line's `name=value` (a quoted value whole)."""
    m = re.search(rf'(?:^| ){name}=("[^"]*"|\S+)', line)
    return m.group(1).strip('"') if m else ""


class Turns(Logged, hl.FakeDrivers):
    """A conversation wb runs, start to end, with its real driver process and the fake `claude`."""

    def begun(self, tid: str) -> dict:
        """Thread ``tid``'s turn.json once its driver's turn runs (the fake waits at its gate)."""
        d = headless.thread_dir(tid)
        deadline = time.time() + 30
        while time.time() < deadline:
            cur = store.read_json(d / "turn.json", None) or {}
            if self.log.exists() and cur.get("ids") and cur.get("child"):
                return cur
            time.sleep(0.02)
        self.fail(f"{tid}: no turn began")

    def test_a_turn_says_its_conversation_its_driver_and_its_start_and_end_and_nothing_that_was_said(self):
        tok = chat.agent_add("hermes", repos=[self.app], dispatch="claude")
        tid = self.send({"text": MESSAGE}, tok)[1]["thread"]
        self.settled(tid)
        self.wait_for("N headless driver exited")
        self.assertEqual(self.said("verbose"), [])                              # normal: no verbose line
        names = [x.split(" thread=")[0] for x in self.said()]
        self.assertEqual(sorted(names), sorted(["N headless conversation opened", "N headless driver started",
                                                "N headless turn started", "N headless turn ended",
                                                "N headless driver exited"]))  # five lines a turn, no more
        # in the driver's own order (the server's `driver started` is another process's line)
        self.assertEqual([n for n in names if n != "N headless driver started"],
                         ["N headless conversation opened", "N headless turn started", "N headless turn ended",
                          "N headless driver exited"])
        opened, started, began, ended, exited = (self.one(f"N headless {x}") for x in (
            "conversation opened", "driver started", "turn started", "turn ended", "driver exited"))
        self.assertEqual(opened, f"N headless conversation opened thread={tid} driver=claude by=hermes "
                                 f"repo={console.where(self.app)}")
        # the driver's own lines are written by the process `driver started` names
        pids = {r["text"].split(" thread=")[0]: r["pid"] for r in self.rows()}
        self.assertEqual(started, f"N headless driver started thread={tid} pid={pids['turn started']}")
        self.assertEqual({pids["turn started"], pids["turn ended"]}, {pids["driver exited"]})
        self.assertNotEqual(pids["driver started"], pids["driver exited"])
        self.assertEqual(began, f"N headless turn started thread={tid} driver=claude host=print msgs=1 session=new")
        self.assertRegex(ended, rf"^N headless turn ended thread={tid} driver=claude outcome=ran exit=0 "
                                r"s=\d+\.\d usd=0\.05 msgs=1$")
        self.assertRegex(exited, rf"^N headless driver exited thread={tid} exit=0 s=\d+\.\d$")
        self.assertNotIn("Done: added --json.", self.text())                    # nor what the driver answered
        self.assertNotIn("wb wait t-ab12", self.text())                         # nor a step of its stream
        self.assertNotIn("from hermes", self.text())                            # nor the thread's title
        self.assertClean()

    def test_at_verbose_each_child_is_a_line_with_its_prompt_cut(self):
        self.verbose()
        tok = chat.agent_add("hermes", repos=[self.app], dispatch="claude")
        got = self.send({"text": MESSAGE}, tok)[1]
        tid, mid = got["thread"], got["message"]["id"]
        self.settled(tid)
        self.wait_for("N headless driver exited")
        self.wait_for("V headless driver reaped")                              # start's thread: the exit it threw away
        spawned = self.one("V headless " + sys.executable)
        self.assertIn(f" -X utf8 -m workbench.headless {tid} pid=", spawned)
        self.assertEqual(self.one("V headless batch taken"), f"V headless batch taken thread={tid} msgs=1 ids={mid}")
        # why its turn ran as -p, and why its driver went: each a decision (the review of 2026-12-06)
        self.assertEqual(self.one("V headless a Claude turn here"),
                         f'V headless a Claude turn here runs as claude -p thread={tid} why="live is off"')
        self.assertEqual(self.one("V headless driver done"), f"V headless driver done: nothing waits thread={tid}")
        child = self.one("V headless turn's driver: ")
        self.assertIn("/claude -p --output-format stream-json", child)
        self.assertIn(f"--session-id {tid.partition(':')[2]} -- <", child)       # the prompt: its size alone
        self.assertIn(f" cwd={console.where(self.app)}", child)
        self.assertRegex(self.one("V headless turn's driver exited"),
                         rf"^V headless turn's driver exited thread={tid} pid={field(child, 'pid')} exit=0 ms=\d+$")
        self.assertRegex(self.one("V headless driver reaped"), rf"thread={tid} pid=\d+ exit=0$")
        self.none("N headless driver ended badly")
        self.none("N headless child failed")
        self.assertNotIn("A headless workbench conversation in", self.text())    # the prompt's opening
        self.assertClean()

    def test_a_stopped_turn_says_what_stopped_it_and_its_driver_its_own_end(self):
        self.verbose()
        os.environ["FAKE_CLAUDE_GATE"] = str(Path(self.tmp.name) / "never")
        tok = chat.agent_add("hermes", repos=[self.app], dispatch="claude")
        tid = self.send({"text": MESSAGE}, tok)[1]["thread"]
        cur = self.begun(tid)
        self.assertIs(headless.kill(tid, why="interrupted", said=chat.INTERRUPTED), True)
        self.assertEqual(self.one("N headless turn stopped"),
                         f"N headless turn stopped thread={tid} why=interrupted signalled=2 msgs=1")
        # the driver took the SIGTERM as its exit and said so itself, before kill's wait for it ended
        self.assertRegex(self.one("N headless driver stopped"), rf"thread={tid} exit=143 s=\d+\.\d$")
        self.assertRegex(self.wait_for("V headless driver reaped"), rf"thread={tid} pid={cur['pid']} exit=143$")
        self.none("N headless driver ended badly")                              # said once, by the driver
        self.assertIn(f"V headless signalled a turn's processes pgid={cur['pid']} sig=SIGTERM", self.said())
        self.none("N headless turn ended")                                      # a stopped turn's line is the stop's
        self.assertClean()

    def test_a_driver_killed_outright_is_said_by_its_reaper_and_its_cut_turn_by_recover(self):
        tok = chat.agent_add("hermes", dispatch="claude")
        tid, _mid = hl.Recover.cut(self, tok)                                   # SIGKILL: the driver says nothing
        self.assertRegex(self.wait_for("N headless driver ended badly"), rf"thread={tid} pid=\d+ exit=-9$")
        self.none("N headless driver exited")
        self.verbose()
        self.assertEqual(headless.recover(), [tid])
        self.assertEqual(self.one("N headless turn cut"),
                         f"N headless turn cut thread={tid} driver=claude outcome=interrupted why=restart msgs=1 tasks=0")
        # at verbose: each dead driver's turn.json by its directory and verdict, and the pass that found one
        self.assertEqual(self.one("V headless recover: "),
                         f"V headless recover: a dead driver's turn.json settled dir={tid.replace(':', '-')} verdict=cut")
        self.assertEqual(self.one("V headless recover pass"), "V headless recover pass looked=1 cut=1 waiting=0")
        self.assertEqual(headless.recover(), [])
        self.one("N headless turn cut")                                         # once
        self.one("V headless recover pass")                                     # a pass that found nothing: no line
        self.assertClean()

    def test_a_turn_whose_driver_cant_run_here_is_refused_in_a_line(self):
        chat.agent_add("hermes", dispatch="claude")
        t = headless.open_thread(self.app, "hermes", chat.agent_tokens()["hermes"])
        tid = t["thread"]
        m = chat.send(MESSAGE, "hermes", role="agent", thread=tid, held=True)
        chat.ack(m["id"], t["session"], "now", tid)
        (self.bin / "claude").unlink()
        row = headless.turn(t, [m])
        self.assertEqual((row["outcome"], row["why"]), ("error", "claude (Claude Code) isn't on this PATH"))
        self.assertEqual(self.one("N headless turn refused"),
                         f"N headless turn refused: its driver can't run here thread={tid} driver=claude msgs=1 "
                         "why=\"claude (Claude Code) isn't on this PATH\"")
        self.assertRegex(self.one("N headless turn ended"), rf"thread={tid} driver=claude outcome=error s=\d+\.\d msgs=1$")
        self.none("N headless turn started")
        # and no new conversation opens for it
        self.assertIsNone(headless.open_thread(self.app, "hermes", chat.agent_tokens()["hermes"]))
        self.assertEqual(self.one("N headless conversation not opened"),
                         "N headless conversation not opened: its driver can't run here driver=claude by=hermes "
                         "why=\"claude (Claude Code) isn't on this PATH\"")
        self.assertClean()

    def taken(self, t: dict) -> dict:
        """A message held for thread ``t`` and taken by a turn (its `now` receipt), as the driver takes one."""
        m = chat.send(MESSAGE, "hermes", role="agent", thread=t["thread"], held=True)
        chat.ack(m["id"], t["session"], "now", t["thread"])
        return m

    def test_a_turn_whose_driver_hangs_past_its_hours_or_cant_start_is_said_in_wbs_own_words(self):
        chat.agent_add("hermes", dispatch="claude")
        t = headless.open_thread(self.app, "hermes", chat.agent_tokens()["hermes"])
        tid = t["thread"]

        def hangs(_tid, argv, env, cwd):
            raise subprocess.TimeoutExpired(argv, headless.TURN_HOURS * 3600)   # its str() is the argv: the prompt
        with mock.patch.object(headless, "_run", side_effect=hangs):
            row = headless.turn(t, [self.taken(t)])
        self.assertEqual((row["outcome"], row["why"]), ("error", f"stopped after {headless.TURN_HOURS} h"))
        self.assertEqual(self.one("N headless turn's driver stopped"),
                         f"N headless turn's driver stopped: past its hours thread={tid} driver=claude hours={headless.TURN_HOURS}")
        with mock.patch.object(headless, "_run", side_effect=FileNotFoundError(2, "No such file or directory", "claude")):
            row = headless.turn(t, [self.taken(t)])
        self.assertEqual((row["outcome"], row["why"]), ("error", f"{self.bin / 'claude'}: No such file or directory"))
        self.assertEqual(self.one("N headless turn's driver didn't start"),
                         f"N headless turn's driver didn't start thread={tid} driver=claude "
                         'err="FileNotFoundError: [Errno 2] No such file or directory: claude"')
        # each still a turn that began and ended, by its outcome alone
        self.assertEqual([x.split(" thread=")[0] for x in self.said()],
                         ["N headless conversation opened", "N headless turn started",
                          "N headless turn's driver stopped: past its hours", "N headless turn ended",
                          "N headless turn started", "N headless turn's driver didn't start", "N headless turn ended"])
        for ended in (x for x in self.said() if x.startswith("N headless turn ended")):
            self.assertRegex(ended, rf"^N headless turn ended thread={tid} driver=claude outcome=error s=\d+\.\d msgs=1$")
        self.assertClean()

    def test_at_verbose_a_session_that_exists_and_a_model_the_engine_refuses_are_each_a_decision_said(self):
        self.verbose()
        os.environ.update(FAKE_CLAUDE_IN_USE="1", FAKE_CLAUDE_NO_MODEL="opsu")
        tok = chat.agent_add("hermes", repos=[self.app], dispatch="claude")
        tid = self.send({"text": MESSAGE}, tok)[1]["thread"]
        self.settled(tid)
        # its first turn's --session-id was refused as in use (E15): once more, resumed
        self.assertEqual(self.one("V headless retry"),
                         f"V headless retry: the session exists, resumed instead thread={tid} exit=1")
        chat.driver_set({"thread": tid}, model="opsu")
        self.send({"text": MESSAGE, "thread": tid}, tok)
        self.settled(tid, 2)
        self.assertEqual(self.one("V headless the engine has no such model"),
                         f"V headless the engine has no such model: once more on the session's own thread={tid} "
                         "refused=opsu exit=1")
        self.none("V headless the set model was refused before")
        self.send({"text": MESSAGE, "thread": tid}, tok)
        self.settled(tid, 3)
        self.assertEqual(self.one("V headless the set model was refused before"),
                         f"V headless the set model was refused before: the session's own thread={tid} refused=opsu")
        self.one("V headless the engine has no such model")                     # not tried again: not said again
        began = [x for x in self.said("normal") if x.startswith("N headless turn started")]
        self.assertEqual(began, [f"N headless turn started thread={tid} driver=claude host=print msgs=1 session=new",
                                 f"N headless turn started thread={tid} driver=claude host=print msgs=1 session=resumed "
                                 "model=opsu",
                                 f"N headless turn started thread={tid} driver=claude host=print msgs=1 session=resumed "
                                 "refused=opsu"])
        ended = [x for x in self.said("normal") if x.startswith("N headless turn ended")]
        self.assertEqual([field(x, "refused") for x in ended], ["", "opsu", "opsu"])
        self.assertEqual([field(x, "outcome") for x in ended], ["ran"] * 3)
        self.assertClean()

    def test_a_driver_killed_after_its_turn_answered_is_settled_from_what_it_left_and_said_ended_not_cut(self):
        hl.crash_hook(self)                                                     # #1802's crash points
        tok = chat.agent_add("hermes", dispatch="claude")
        tid, mid, _cur = hl.crashed(self, tok, "row", MESSAGE)                  # dead between its journal and its row
        self.wait_for("N headless driver ended badly")
        self.verbose()
        self.assertEqual(headless.recover(), [])                                # nothing cut
        self.assertEqual(self.one("N headless a dead driver's turn had ended"),
                         f"N headless a dead driver's turn had ended: its answer sent, nothing run again thread={tid}")
        self.assertEqual(self.one("V headless recover: "),
                         f"V headless recover: a dead driver's turn.json settled dir={tid.replace(':', '-')} verdict=ended")
        self.none("V headless recover pass")                                    # a pass that cut nothing: no line
        self.none("N headless turn cut")
        self.one("N headless turn ended")                                       # once, by the driver before it died
        self.assertEqual(len(headless.turns(tid)), 1)
        self.assertEqual(headless.recover(), [])
        self.one("N headless a dead driver's turn had ended")
        self.assertClean()


class Pieces(Logged, tw.Base):
    """headless.py's choke points and fixed leaks, each alone: no server, no driver."""

    def thread(self, driver: str = "claude") -> dict:
        repo = Path(self.tmp.name) / "src" / "app"
        (repo / ".git").mkdir(parents=True, exist_ok=True)
        with mock.patch.object(headless, "unavailable", return_value=""):
            return headless.open_thread(str(repo.resolve()), "hermes", {"driver": driver, "dispatch": True})

    def test_a_claude_turn_with_no_result_keeps_its_stream_out_of_the_turns_row(self):
        # the map's leak (2026-12-06): with nothing on stderr, 200 characters of the turn's last event
        # (the model's text, a tool's input) went into turns.jsonl `why` and the reply to the sender
        stream = "\n".join(json.dumps(e) for e in (
            {"type": "system", "subtype": "init", "model": "fixture-own"},
            {"type": "assistant", "message": {"id": "m1", "content": [{"type": "text", "text": STREAM}]}}))
        bare = {"why": "claude -p exited 1 without a JSON result"}              # no colon with nothing after it
        self.assertEqual(headless._claude_outcome(1, stream, ""), bare)
        self.assertEqual(headless._claude_outcome(1, stream, None), bare)       # type: ignore[arg-type]
        # a stream cut mid-event (the turn killed as it wrote one): the cut line is the model's too
        cut = stream + "\n" + json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": STREAM}]}})[:-9]
        self.assertEqual(headless._claude_outcome(1, cut + "\nand what follows it\n", ""), bare)
        # Claude Code's own plain words stay, after an event of its stream too: the first fix kept
        # stdout only when no line of it parsed, and the reply ended "without a JSON result: ." (its
        # review, 2026-12-06)
        init = json.dumps({"type": "system", "subtype": "init", "model": "fixture-own"})
        self.assertEqual(headless._claude_outcome(1, f"{init}\nError: something Claude Code printed plain\n", "")["why"],
                         "claude -p exited 1 without a JSON result: Error: something Claude Code printed plain")
        self.assertEqual(headless._plain(f"{init}\n\nfirst\n{init}\nsecond\n"), "first\nsecond")
        self.assertEqual((headless._plain(""), headless._plain(None)), ("", ""))  # type: ignore[arg-type]
        # its stderr first, or a stdout that is no stream
        self.assertEqual(headless._claude_outcome(1, stream, "Error: Session ID 1 is already in use.\n")["why"],
                         "claude -p exited 1 without a JSON result: Error: Session ID 1 is already in use.")
        self.assertEqual(headless._claude_outcome(2, "error: unknown option '--effort'\n", "")["why"],
                         "claude -p exited 2 without a JSON result: error: unknown option '--effort'")
        # with the credentials out
        why = headless._claude_outcome(1, "", f"401 invalid x-api-key {PROVIDER_KEY}")["why"]
        self.assertNotIn(PROVIDER_KEY, why)
        self.assertIn("401 invalid", why)
        # and a result's own error line, an OpenCode error's and the service's the same
        refused = json.dumps({"type": "result", "subtype": "success", "is_error": True, "session_id": "s",
                              "result": f"API Error: 401 the key {PROVIDER_KEY} was refused"})
        self.assertEqual(headless._claude_outcome(1, refused, "")["why"], "API Error: 401 the key [redacted] was refused")
        with mock.patch.object(headless.schedule, "opencode_outcome", return_value={"why": f"no such key {PROVIDER_KEY}"}):
            self.assertEqual(headless._opencode_outcome(1, "", "")["why"], "no such key [redacted]")
        answer = {"data": [{"type": "assistant", "time": {"created": 5, "completed": 6},
                            "error": {"type": "provider.auth", "message": f"bad key {PROVIDER_KEY}"}}]}
        with mock.patch.object(headless, "_svc", return_value=answer):
            self.assertEqual(headless.service_outcome("ses_x", 0)["why"], "bad key [redacted]")

    def test_a_timed_out_service_request_never_puts_its_prompt_in_the_turns_row_or_the_log(self):
        # str() of a TimeoutExpired is the whole argv: `opencode api session.prompt -d <the prompt>`
        # became the turn's `why` and its reply (found for the operator's log, 2026-12-06)
        def timed_out(argv, **kw):
            raise subprocess.TimeoutExpired(argv, kw["timeout"])
        with children(side_effect=timed_out):
            with self.assertRaises(headless.ServiceError) as cm:
                headless._svc("session.prompt", {"text": PROMPT, "metadata": {"wb": True}}, sessionID="ses_abc")
        self.assertEqual(str(cm.exception), f"opencode api session.prompt: timed out after {headless.SERVICE_TIMEOUT} s")
        self.assertEqual(cm.exception.op, "session.prompt")
        # a body of one word is no text to console.argv (`-d` is not a text flag of opencode's): elided before it
        self.assertEqual(console.argv(headless._shown(["opencode", "api", "session.prompt", "-d", TITLE, "--data", TITLE])),
                         f"opencode api session.prompt -d <{len(TITLE)} chars> --data <{len(TITLE)} chars>")
        # a flag's value whatever it looks like (the two dashes too), and no word after the real two dashes
        self.assertEqual(headless._shown(["opencode", "run", "--title", "--", "--", "--title", TITLE, "-d"]),
                         ["opencode", "run", "--title", "<2 chars>", "--", "--title", TITLE, "-d"])
        line = self.one("N headless child failed: ")
        self.assertIn(" api session.prompt --param=sessionID=", line)
        self.assertRegex(line, r" -d <[\d,]+ chars> ")                          # the body: its size alone
        self.assertRegex(line, rf'ms=\d+ err="timed out after {headless.SERVICE_TIMEOUT} s \(\S+\)"$')
        # what the service says of a refusal goes into the row with the credentials out, and no line carries it
        refused = subprocess.CompletedProcess([], 1, "", f"Error: unauthorized, key {PROVIDER_KEY} for {STDERR}\n")
        with children(return_value=refused):
            with self.assertRaises(headless.ServiceError) as cm:
                headless._svc("session.interrupt", sessionID="ses_abc")
        self.assertEqual(str(cm.exception), f"OpenCode's service refused session.interrupt: Error: unauthorized, "
                                            f"key [redacted] for {STDERR}")
        self.assertRegex([x for x in self.said() if "session.interrupt" in x][0],
                         r"^N headless child failed: .+ api session.interrupt --param=sessionID=.+ exit=1 ms=\d+$")
        self.assertClean()

    def test_a_read_asked_in_a_loop_is_a_line_when_its_answer_changes_and_a_request_each_time(self):
        self.verbose()
        answers = [subprocess.CompletedProcess([], code, '{"data": {}}', "") for code in (0, 0, 0, 1, 1, 0)]
        with children(side_effect=answers):
            for _ in answers:
                with contextlib.suppress(headless.ServiceError):
                    headless._svc("session.active")
        polls = [x for x in self.said() if " api session.active" in x]
        self.assertEqual([(x[0], field(x, "exit")) for x in polls], [("V", "0"), ("V", "1"), ("V", "0")])
        # a read's refusal is its answer (no such session yet): never a failed child at normal
        self.none("N headless child failed")
        ok = subprocess.CompletedProcess([], 0, "{}", "")
        with children(return_value=ok):
            for _ in range(2):
                headless._svc("session.update", {"permissions": [], "title": TITLE}, sessionID="ses_abc")
        sent = [x for x in self.said() if " api session.update" in x]
        self.assertEqual(len(sent), 2)                                          # a request: each one said
        self.assertRegex(sent[0], r"^V headless .+ api session.update --param=sessionID=.+ -d <[\d,]+ chars> exit=0 ms=\d+$")
        self.assertClean()

    def test_a_tmux_that_cant_run_is_said_and_its_start_never_quotes_its_command_line(self):
        t = self.thread()
        tid = t["thread"]
        with mock.patch.object(headless, "tmux_bin", return_value="/usr/bin/tmux"):
            with children(side_effect=PermissionError(13, "Permission denied")):
                self.assertIsNone(headless._tmux("kill-session", "-t", "=wb-abc"))
                for _ in range(3):                                              # asked for every state the page builds
                    self.assertFalse(headless.tmux_alive("wb-abc"))
            self.assertEqual([x.split(" ms=")[0] for x in self.said() if "child failed" in x],
                             ["N headless child failed: /usr/bin/tmux -L wb kill-session -t =wb-abc",
                              "N headless child failed: /usr/bin/tmux -L wb has-session -t =wb-abc"])
            self.assertIn('err="PermissionError: [Errno 13] Permission denied"', self.said()[-1])

            # tmux new-session timed out: host.json said "tmux didn't start: Command '[…]' timed out",
            # the argv whole, with the appended system prompt and wb's paths in the environment
            def hangs(argv, **kw):
                raise subprocess.TimeoutExpired(argv, 30)
            with mock.patch.object(cli, "detach", side_effect=hangs):
                why = headless.tmux_start(t, [{"id": "m1", "from": "hermes", "role": "agent", "text": MESSAGE}])
        self.assertEqual(why, "tmux didn't start: timed out after 30 s")
        self.assertEqual(headless.host_record(tid)["why"], why)
        self.assertEqual(self.one("N headless tmux host didn't start"),
                         f"N headless tmux host didn't start: the batch runs as claude -p thread={tid} how=spawn")
        spawn = self.one("N headless child failed: /usr/bin/tmux -L wb new-session")
        self.assertRegex(spawn, r" -- <[\d,]+ chars> ms=\d+ err=\"timed out after 30 s \(tmux\)\"$")
        for private in ("interactively in a tmux session", "--append-system-prompt", "--session-id"):
            self.assertNotIn(private, self.text())
        self.assertClean()

    def test_a_start_wb_refuses_or_cant_make_is_said_once_while_it_lasts(self):
        with self.assertRaises(ValueError):
            headless.start("claude:no-such-conversation")
        self.assertEqual(self.one("N headless start refused"),
                         "N headless start refused: no headless conversation wb runs thread=claude:no-such-conversation")
        tid = self.thread()["thread"]
        for _ in range(3):  # the page's state and recover each try again
            with mock.patch.object(cli, "detach", side_effect=OSError(12, "Cannot allocate memory")):
                with self.assertRaises(OSError):
                    headless.start(tid)
        self.assertEqual(self.one("N headless driver didn't start"),
                         f"N headless driver didn't start thread={tid} err=\"OSError: [Errno 12] Cannot allocate memory\"")
        # a driver that dies before it can say so (exit 3: no line of its own) is said by its reaper
        dies = lambda argv, **kw: subprocess.Popen([sys.executable, "-c", "raise SystemExit(3)"])  # noqa: E731
        with mock.patch.object(cli, "detach", side_effect=dies):
            self.assertEqual(headless.start(tid), "started")
        started = self.one("N headless driver started")
        self.assertRegex(self.wait_for("N headless driver ended badly"), rf"thread={tid} pid={field(started, 'pid')} exit=3$")
        (headless.thread_dir(tid) / "turn.json").unlink(missing_ok=True)
        with mock.patch.object(cli, "detach", side_effect=OSError(12, "Cannot allocate memory")):
            with self.assertRaises(OSError):
                headless.start(tid)
        self.assertEqual(len([x for x in self.said() if "driver didn't start" in x]), 2)  # after a start: news again
        # whatever start raises it says: only its spawn was under the `except`, so a recover or a
        # directory that failed reached the chat server's print unsaid (the review of 2026-12-06)
        other = self.thread()["thread"]
        with mock.patch.object(headless, "recover", side_effect=OSError(28, "No space left on device")):
            for _ in range(2):
                with self.assertRaises(OSError):
                    headless.start(other)
        self.assertEqual(self.one(f"N headless driver didn't start thread={other}"),
                         f"N headless driver didn't start thread={other} err=\"OSError: [Errno 28] No space left on device\"")
        with mock.patch.object(Path, "mkdir", side_effect=PermissionError(13, "Permission denied")), \
                mock.patch.object(headless, "recover"):
            with self.assertRaises(PermissionError):
                headless.start(other)
        self.assertEqual([field(x, "err") for x in self.said() if f"driver didn't start thread={other}" in x],
                         ["OSError: [Errno 28] No space left on device", "PermissionError: [Errno 13] Permission denied"])

    def test_the_reaper_says_only_an_exit_the_driver_could_not_say_itself(self):
        class Proc:
            pid = 4242

            def __init__(self, code):
                self.code = code

            def wait(self):
                return self.code
        self.verbose()
        for code in (0, 143, 129, -9, 1):
            headless._reap("claude:abc", Proc(code), store.home())
        self.assertEqual([x for x in self.said() if "driver" in x],
                         ["V headless driver reaped thread=claude:abc pid=4242 exit=0",
                          "V headless driver reaped thread=claude:abc pid=4242 exit=143",
                          "V headless driver reaped thread=claude:abc pid=4242 exit=129",
                          "N headless driver ended badly thread=claude:abc pid=4242 exit=-9",
                          "N headless driver ended badly thread=claude:abc pid=4242 exit=1"])
        # another state directory by the time it exits (a test's next one): that log is not its
        headless._reap("claude:late", Proc(-9), Path(self.tmp.name) / "another-home")
        self.assertNotIn("claude:late", self.text())

    def test_a_recover_that_keeps_failing_is_printed_each_pass_as_before_and_said_once(self):
        bad = RuntimeError(f"bad turn.json, key {PROVIDER_KEY}")
        err = io.StringIO()
        # three passes that fail, then the test's way out of the loop (no Exception: the loop passes it)
        with mock.patch.object(headless, "recover", side_effect=[bad, bad, bad, KeyboardInterrupt()]), \
                mock.patch.object(headless, "RECOVER_S", 0), redirect_stderr(err):
            with self.assertRaises(KeyboardInterrupt):
                headless.recover_loop()
        self.assertEqual(err.getvalue(), f"headless recover: bad turn.json, key {PROVIDER_KEY}\n" * 3)  # its bytes, as before
        self.assertEqual(self.one("N headless recover failed"),
                         'N headless recover failed err="RuntimeError: bad turn.json, key [redacted]"')
        self.assertClean()

    def test_the_services_start_is_said_with_its_outcome_and_never_its_url(self):
        class Started:
            def wait(self, timeout=None):
                return 0
        url = f"http://opencode:{URL_PASSWORD}@127.0.0.1:4096"
        with mock.patch.object(headless, "service_url", side_effect=["", "", url]), \
                mock.patch.object(cli, "detach", return_value=Started()):
            self.assertEqual(headless.service_up(), url)
        self.assertRegex(self.one("N headless OpenCode's background service"),
                         r"^N headless OpenCode's background service started exit=0 ms=\d+$")
        for _ in range(3):  # recover asks again every pass while a service turn waits
            with mock.patch.object(headless, "service_url", return_value=""), \
                    mock.patch.object(cli, "detach", side_effect=FileNotFoundError(2, "No such file or directory", "opencode")):
                self.assertEqual(headless.service_up(), "")
        self.assertRegex(self.one("N headless OpenCode's background service didn't start"),
                         r'err="FileNotFoundError: \[Errno 2\] No such file or directory: opencode" ms=\d+$')
        with mock.patch.object(headless, "service_url", return_value=""), mock.patch.object(cli, "detach", return_value=Started()):
            self.assertEqual(headless.service_up(), "")
        self.assertRegex(self.one("N headless OpenCode's background service isn't up after its start"), r" exit=0 ms=\d+$")
        self.assertEqual(self.said("verbose"), [])
        self.verbose()                                                          # and its command line, at verbose alone
        with mock.patch.object(headless, "service_url", side_effect=["", "", url]), \
                mock.patch.object(cli, "detach", return_value=Started()):
            self.assertEqual(headless.service_up(), url)
        self.assertRegex(self.one("V headless "), r" service start exit=0 ms=\d+$")
        self.assertClean()

    def test_a_service_that_refuses_a_turn_or_goes_quiet_under_one_is_said_by_request_and_never_its_words(self):
        t = self.thread("opencode")
        tid, sid = t["thread"], t["session"]
        refusal = headless._refusal("session.prompt", f"OpenCode's service refused session.prompt: {STDERR}")
        with mock.patch.object(headless, "_service_turn", side_effect=refusal):
            row = headless._service_row(t, PROMPT, False, "deepx/coder")
        self.assertEqual(row, {"host": "service", "why": str(refusal)})          # the row's, for the reply: as before
        self.assertEqual(self.one("N headless OpenCode's service refused the turn"),
                         f"N headless OpenCode's service refused the turn thread={tid} op=session.prompt")
        # a restart under a turn: one line as it stops answering, one as it answers again, not one a poll
        done = {"data": [{"type": "assistant", "time": {"created": 5, "completed": 6}, "tokens": {"input": 1, "output": 2},
                          "content": [{"type": "text", "text": STREAM}]}]}
        calls = []

        def svc(op, data=None, **params):
            calls.append(op)
            if len(calls) <= 3:
                raise headless._refusal(op, f"opencode api {op}: {STDERR}")
            return {"data": {}} if op == "session.active" else done
        headless.thread_dir(tid).mkdir(parents=True, exist_ok=True)
        with mock.patch.object(headless, "_svc", side_effect=svc), mock.patch.object(headless, "POLL_S", 0):
            got = headless._service_wait(tid, sid, 0)
        self.assertEqual((got["outcome"], got["text"]), ("ran", STREAM))          # the turn's answer, as before
        self.assertEqual(calls[:4], ["session.active"] * 4)
        self.assertEqual([x for x in self.said() if "service" in x][1:],
                         [f"N headless OpenCode's service doesn't answer mid-turn thread={tid} op=session.active",
                          f"N headless OpenCode's service answers again thread={tid}"])
        self.assertClean()

    def test_a_conversation_stood_by_for_a_terminal_is_said(self):
        tid = self.thread()["thread"]
        m = self.held(tid)
        self.verbose()
        self.assertIs(headless.kill(tid), False)                                # a stop asked with no turn to stop
        self.assertEqual(self.one("V headless stop asked"), f"V headless stop asked: no turn runs thread={tid}")
        self.none("N headless turn stopped")
        self.assertIsNone(headless.stop(tid, 0, holder=4242))
        self.assertEqual(self.one("N headless conversation stood by"),
                         f"N headless conversation stood by for a terminal: wb starts no turn in it thread={tid} holder=4242")
        # what waited is the hosts' now: a count, never a message
        self.assertIn(m["id"], chat.open_work()["messages"])
        self.assertEqual(self.one("V headless messages handed"),
                         "V headless messages handed to the hosts: a terminal has the conversation msgs=1")
        for _ in range(2):                                                      # its terminal's wait is over, once
            headless.release(tid, 4242)
        self.assertEqual(self.one("V headless stand-by renewed"),
                         f"V headless stand-by renewed: its terminal's wait is over thread={tid} holder=4242")
        with self.assertRaises(ValueError):                                     # and wb starts none in it
            headless.start(tid)
        self.assertEqual(self.one("N headless start refused"),
                         f"N headless start refused: no headless conversation wb runs thread={tid}")

    def test_a_turns_driver_is_a_line_at_verbose_alone_and_what_it_printed_never(self):
        tid = "claude:run-alone"
        d = headless.thread_dir(tid)
        d.mkdir(parents=True)
        driver = Path(self.tmp.name) / "driver"
        driver.write_text(f"#!/bin/sh\necho '{STDOUT}'\necho '{STDERR}' >&2\nexit 3\n")
        driver.chmod(0o755)
        argv = [str(driver), "run", "--session", "ses_abc", "--title", TITLE, "--", PROMPT]
        p = headless._run(tid, argv, dict(os.environ), self.tmp.name)
        self.assertEqual((p.returncode, p.stdout.strip(), p.stderr.strip()), (3, STDOUT, STDERR))  # the turn's, as before
        self.assertEqual(self.said(), [])                                       # normal: the turn's own lines say it
        self.verbose()
        headless._run(tid, argv, dict(os.environ), self.tmp.name)
        began = self.one("V headless turn's driver: ")
        self.assertRegex(began, rf"driver run --session ses_abc --title <{len(TITLE)} chars> -- <{len(PROMPT)} chars> "
                                rf"thread={tid} pid=\d+ cwd=")
        self.assertRegex(self.one("V headless turn's driver exited"),
                         rf'thread={tid} pid={field(began, "pid")} exit=3 ms=\d+ stderr="{len(STDERR) + 1} chars, 1 line"$')
        # a title that is one word shaped like a flag (a New chat whose first message is `--help`):
        # console.argv reads it as the next flag and wrote it as it was (its review, 2026-12-06)
        flag = f"--{TITLE.lower()}"                                             # lower case: the shape of a flag
        self.assertIn(flag, console.argv(["opencode", "run", "--title", flag, "--", PROMPT]))  # the rule this guards against
        headless._run(tid, [str(driver), "run", "--session", "ses_abc", "--title", flag, "--", PROMPT], dict(os.environ),
                      self.tmp.name)
        self.assertRegex([x for x in self.said() if x.startswith("V headless turn's driver: ")][-1],
                         rf"driver run --session ses_abc --title <{len(flag)} chars> -- <{len(PROMPT)} chars> thread=")
        self.assertNotIn(TITLE.lower(), self.text())
        self.assertClean()

    def held(self, tid: str) -> dict:
        """A message held for thread ``tid``: no host's, no receipt yet."""
        return chat.send(MESSAGE, "hermes", role="agent", thread=tid, held=True)

    def gone(self) -> int:
        """The pid of a process of the test's own that has exited."""
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        return p.pid

    def runs(self) -> subprocess.Popen:
        """A live process in a group of its own, ended with the test."""
        p = subprocess.Popen(["sleep", "300"], start_new_session=True)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p

    def test_a_message_that_expires_before_any_turn_takes_it_is_said_once_by_its_id_and_age(self):
        # held for a conversation whose driver never took it, it got an `expired` receipt and was
        # dropped from every later batch without a word (the review of 2026-12-06)
        tid = self.thread()["thread"]
        m = self.held(tid)
        self.assertEqual([x["id"] for x in headless.waiting(tid)], [m["id"]])
        self.none("N headless a message expired")
        with mock.patch.object(store, "now", return_value=m["ts"] + 7.5 * 3600):
            for _ in range(3):                                                  # each look after: it has its receipt
                self.assertEqual(headless.waiting(tid), [])
        self.assertEqual(self.one("N headless a message expired"),
                         f"N headless a message expired before any turn took it thread={tid} id={m['id']} hours=7.5")
        self.assertClean()

    def test_a_conversation_whose_host_has_gone_is_said_wbs_again_once(self):
        tid = self.thread()["thread"]
        self.assertEqual(headless.redispatch(tid)["thread"], tid)               # wb's already: no row, no line
        self.none("N headless conversation is wb's")
        self.assertIsNone(headless.stop(tid, 0))                                # stood by for a terminal that never came
        with mock.patch.object(chat, "STANDBY_GRACE", 0):
            for _ in range(2):
                self.assertEqual(headless.redispatch(tid)["thread"], tid)
        self.assertEqual(self.one("N headless conversation is wb's"),
                         f"N headless conversation is wb's to run again: its host has gone thread={tid}")

    def test_a_group_wb_may_not_signal_is_said_and_one_gone_already_is_no_news(self):
        self.verbose()
        refused = 'N headless couldn\'t signal a turn\'s processes pgid=4242 sig=SIGTERM ' \
                  'err="PermissionError: [Errno 1] Operation not permitted"'
        with mock.patch.object(store, "killpg", side_effect=PermissionError(1, "Operation not permitted")) as sent:
            for _ in range(3):                                                  # recover tries again every pass: one line
                self.assertIs(headless._killpg(4242, signal.SIGTERM), False)
        self.assertEqual(sent.call_args_list, [mock.call(4242, signal.SIGTERM)] * 3)
        with mock.patch.object(store, "killpg", side_effect=ProcessLookupError()):
            self.assertIs(headless._killpg(4242, signal.SIGKILL), False)        # gone already: _run ends every turn so
        with mock.patch.object(store, "killpg") as sent:
            for none in (None, 0, 1, "4242", True):
                self.assertIs(headless._killpg(none, signal.SIGKILL), False)    # never a group: nothing sent, nothing said
        sent.assert_not_called()
        self.assertEqual(self.said(), [refused])
        with mock.patch.object(store, "killpg") as sent:
            self.assertIs(headless._killpg(4242, signal.SIGTERM), True)         # it could be, after all
        sent.assert_called_once_with(4242, signal.SIGTERM)
        with mock.patch.object(store, "killpg", side_effect=PermissionError(1, "Operation not permitted")):
            headless._killpg(4242, signal.SIGTERM)
        self.assertEqual(self.said(), [refused, "V headless signalled a turn's processes pgid=4242 sig=SIGTERM",
                                       refused])                                # after one that was sent: news again

    def test_a_takeover_in_opencode_is_said_and_one_the_service_didnt_take_too(self):
        t = self.thread("opencode")
        tid = t["thread"]
        with mock.patch.object(headless, "service_pid", return_value=4242):
            with mock.patch.object(headless, "_svc") as asked:
                self.assertFalse(headless.took_over(tid, 7))                    # not the service's registration
            asked.assert_not_called()
            self.assertEqual([x for x in self.said() if "in OpenCode" in x], [])
            with mock.patch.object(headless, "_svc", return_value={}) as asked:
                self.assertTrue(headless.took_over(tid, 4242))
            asked.assert_called_once_with("session.update", {"permissions": headless.TAKEOVER_RULES}, sessionID=t["session"])
            refusal = headless._refusal("session.update", f"OpenCode's service refused session.update: {STDERR}")
            with mock.patch.object(headless, "_svc", side_effect=refusal):
                self.assertFalse(headless.took_over(tid, 4242))
        self.assertEqual([x for x in self.said() if "in OpenCode" in x], [
            f"N headless taken over in OpenCode: the session's rules are the user's from its next turn thread={tid}",
            f"N headless takeover in OpenCode: the service didn't take the user's rules thread={tid}"])
        self.assertClean()

    def test_an_ask_of_a_service_turn_that_cant_be_carded_is_said_by_its_kind_and_never_its_words(self):
        t = self.thread("opencode")
        tid, sid = t["thread"], t["session"]
        headless.thread_dir(tid).mkdir(parents=True, exist_ok=True)
        chat.set_answers(True)
        pending = [{"id": "per_1", "kind": "permission", "action": "bash", "resources": [COMMAND]},
                   {"id": "frm_1", "kind": "question", "fields": [{"key": "q1", "title": TITLE, "description": MESSAGE}]}]
        fails = [ValueError(f"no card for {COMMAND}"), OSError(28, "No space left on device")]
        with mock.patch.object(headless, "service_pid", return_value=None), mock.patch.object(headless, "PLUGIN_GRACE", 0), \
                mock.patch.object(headless, "service_gone", return_value=False), \
                mock.patch.object(permit.Ask, "post", side_effect=fails):
            asks_ = headless._ServiceAsks(t, sid)
            self.assertEqual(asks_.poll(pending), "")                           # no card: each closes unanswered, as before
            self.assertEqual(sorted(asks_.open), ["frm_1", "per_1"])
            asks_.finish()
        self.assertEqual([x for x in self.said() if x.startswith("N headless an ask")], [
            f"N headless an ask couldn't be posted thread={tid} kind=permission err=ValueError",   # its words may quote the ask
            f'N headless an ask couldn\'t be posted thread={tid} kind=question err="OSError: [Errno 28] No space left on device"'])
        # and the turn's end takes them with it: each ask's end is said, by kind and tool alone
        self.assertEqual([x for x in self.said() if x.startswith("N permit")], [
            f"N permit ask ended kind=permission tool=bash thread={tid} driver=opencode mode=refuse how=cancelled",
            f"N permit ask ended kind=question tool=question thread={tid} driver=opencode mode=refuse how=cancelled"])
        self.assertClean()

    def test_a_service_turn_wb_itself_ends_or_refuses_says_so_in_wbs_own_words(self):
        # the review of 2026-12-06: the operator read `turn started host=service`, then `turn ended
        # outcome=error`, and nothing between; the -p path said its own of each
        t = self.thread("opencode")
        tid, sid = t["thread"], t["session"]
        headless.thread_dir(tid).mkdir(parents=True, exist_ok=True)
        local = lambda driver, model=None: (  # noqa: E731
            f"the orchestrator model {model} is local: a headless conversation would be a second orchestrator on the GPU"
            if model == "deepx/local" else "")
        active = lambda op, data=None, **params: {"data": {sid: {}}}  # noqa: E731
        idle = lambda op, data=None, **params: {"data": {}}  # noqa: E731
        with mock.patch.object(headless, "POLL_S", 0), mock.patch.object(headless, "service_outcome", return_value=None), \
                mock.patch.object(headless, "opencode_model", return_value="deepx/coder"), \
                mock.patch.object(headless, "unavailable", side_effect=local):
            # the session still runs past the turn's hours: interrupted
            with mock.patch.object(headless, "_svc", side_effect=active) as asked, mock.patch.object(headless, "TURN_HOURS", 0):
                self.assertEqual(headless._service_wait(tid, sid, 0), {"why": "stopped after 0 h"})
            self.assertEqual(asked.call_args_list[-1], mock.call("session.interrupt", sessionID=sid))
            # idle, and no answer to wb's prompt
            with mock.patch.object(headless, "_svc", side_effect=idle), mock.patch.object(headless, "QUIET_S", -1):
                self.assertEqual(headless._service_wait(tid, sid, 0), {"why": "OpenCode's service ran no turn for the prompt"})
            # the user's own turn there never ended: wb's never began
            with mock.patch.object(headless, "_service_hold", return_value=None), mock.patch.object(headless, "_svc") as asked:
                self.assertEqual(headless._service_turn(t, PROMPT, True, "deepx/coder"),
                                 {"why": f"the user's own turn in OpenCode still ran after {headless.TURN_HOURS} h"})
            asked.assert_not_called()                                           # no prompt sent
            # a model set while it was held, which can't run here
            with mock.patch.object(headless, "_service_hold", return_value=5), mock.patch.object(headless, "_svc") as asked, \
                    mock.patch.object(chat, "driver_setting", return_value={"model": "deepx/local", "ts": 7.0}):
                self.assertEqual(headless._service_turn(t, PROMPT, True, "deepx/coder"), {"why": local("opencode", "deepx/local")})
            asked.assert_not_called()
            # a set model OpenCode doesn't offer, and the session's own is local
            with mock.patch.object(headless, "_svc", side_effect=idle) as asked, \
                    mock.patch.object(headless, "opencode_model", return_value="deepx/local"), \
                    mock.patch.object(headless, "_unlisted", return_value="deepx/typo isn't a model OpenCode offers here"), \
                    mock.patch.object(chat, "driver_setting", return_value={"model": "deepx/typo", "ts": 7.0}):
                self.assertEqual(headless._service_turn(t, PROMPT, False, "deepx/typo"),
                                 {"why": local("opencode", "deepx/local"), "refused": "deepx/typo", "set_ts": 7.0})
            self.assertEqual([c.args[0] for c in asked.call_args_list], ["session.get"])  # asked whether it exists, no more
        why = f'why="{local("opencode", "deepx/local")}"'
        self.assertEqual([x for x in self.said() if x.startswith("N headless service turn")], [
            f"N headless service turn interrupted: past its hours thread={tid} hours=0",
            f"N headless service turn ended: the service ran no turn for the prompt thread={tid} quiet_s=-1",
            f"N headless service turn not begun: the user's own turn in OpenCode still ran past its hours thread={tid} "
            f"hours={headless.TURN_HOURS}",
            f"N headless service turn refused: its model can't run here thread={tid} model=deepx/local {why}",
            f"N headless service turn refused: its model can't run here thread={tid} model=deepx/local refused=deepx/typo {why}"])
        self.assertClean()

    def test_at_verbose_a_service_turns_decisions_are_said_by_names_counts_and_sizes(self):
        self.verbose()
        t = self.thread("opencode")
        tid, sid, repo = t["thread"], t["session"], chat._where(t)
        headless.thread_dir(tid).mkdir(parents=True, exist_ok=True)
        # where a turn here runs: when the answer changes, not each time it is asked
        hosts = [("standalone", "OpenCode doesn't load the Workbench plugin")] * 2 + [("service", "")] * 2
        with mock.patch.object(headless, "_opencode_host", side_effect=hosts):
            self.assertEqual([headless.opencode_host(repo) for _ in hosts], hosts)
        self.assertEqual([x for x in self.said() if "an OpenCode turn here" in x], [
            f"V headless an OpenCode turn here runs --standalone repo={console.where(repo)} "
            'why="OpenCode doesn\'t load the Workbench plugin"',
            f"V headless an OpenCode turn here runs on the service repo={console.where(repo)}"])
        # the session runs a turn of the user's: held, said once, and once as it ends
        sent, runs = [], iter([True, True, True, False])

        def svc(op, data=None, **params):
            sent.append((op, data))
            if op == "session.active":
                return {"data": {sid: {}} if next(runs) else {}}
            return {"data": {"id": sid} if exists else {}}
        ran = {"outcome": "ran", "text": STREAM}
        exists = True
        with mock.patch.object(headless, "POLL_S", 0), mock.patch.object(headless, "_svc", side_effect=svc), \
                mock.patch.object(headless, "opencode_model", return_value="deepx/coder"), \
                mock.patch.object(headless, "unavailable", return_value=""), \
                mock.patch.object(headless, "_unlisted", return_value=""), \
                mock.patch.object(headless, "_service_wait", return_value=dict(ran)):
            self.assertEqual(headless._service_turn(t, PROMPT, False, "deepx/coder"), ran)
            exists = False
            self.assertEqual(headless._service_turn(t, PROMPT, False, "deepx/coder"), {**ran, "model": "deepx/coder"})
            with mock.patch.object(chat, "driver_setting", return_value={"model": "deepx/other", "effort": "high", "ts": 7.0}):
                got = headless._service_turn(t, PROMPT, False, "deepx/other#high")
        self.assertEqual(got, {**ran, "model": "deepx/other#high", "set_ts": 7.0, "back": "deepx/coder"})
        self.assertEqual([x for x in self.said() if "the user's" in x], [
            f"V headless held: the session runs a turn of the user's session={sid}",
            f"V headless the user's turn in OpenCode ended: wb's goes on session={sid}"])
        rules, size = len(headless.dispatch_rules()), console.size(PROMPT)
        self.assertEqual([x for x in self.said() if x.startswith("V headless service turn: ")], [
            f'V headless service turn: its session\'s next thread={tid} rules={rules} prompt="{size}"',
            f'V headless service turn: a new session thread={tid} model=deepx/coder rules={rules} prompt="{size}"',
            f"V headless service turn: a new session thread={tid} model=deepx/other#high set_model=deepx/other effort=high "
            f'back=deepx/coder rules={rules} prompt="{size}"'])
        self.assertEqual([op for op, _ in sent if op == "session.prompt"], ["session.prompt"] * 3)
        self.assertEqual(sent[-1], ("session.prompt", {"text": PROMPT, "metadata": {"wb": True}}))  # sent whole, as before
        self.assertClean()

    def test_a_turn_that_outlives_its_dead_driver_past_its_hours_is_ended_and_said(self):
        t = self.thread()
        tid, d = t["thread"], headless.thread_dir(t["thread"])
        d.mkdir(parents=True, exist_ok=True)
        old = store.now() - headless.TURN_HOURS * 3600 - 60
        child = self.runs()                                                     # its claude -p, still running
        cur = {"pid": self.gone(), "start": "never", "ts": old, "turn_ts": old, "boot": store.boot_id(),
               "child": child.pid, "child_start": chat._started(child.pid), "ids": []}
        # a group wb may not signal: said so, once, and never `killed` (its review, 2026-12-06:
        # both lines each RECOVER_S for as long as it lived, of a kill that failed)
        with mock.patch.object(store, "killpg", side_effect=PermissionError(1, "Operation not permitted")) as sent:
            for _ in range(2):
                self.assertEqual(headless._recover_turn(d, cur), "")
        self.assertEqual(sent.call_args_list, [mock.call(child.pid, signal.SIGKILL)] * 2)
        self.assertEqual(self.one("N headless couldn't signal"),
                         f"N headless couldn't signal a turn's processes pgid={child.pid} sig=SIGKILL "
                         'err="PermissionError: [Errno 1] Operation not permitted"')
        self.none("N headless a turn outlived")
        with mock.patch.object(headless, "_killpg", return_value=True) as killed:
            for _ in range(2):                                                  # a zombie's group takes every signal
                self.assertEqual(headless._recover_turn(d, cur), "")            # settled at the next pass, once it is gone
        self.assertEqual(killed.call_args_list, [mock.call(child.pid, signal.SIGKILL)] * 2)
        self.assertEqual(self.one("N headless a turn outlived"),
                         f"N headless a turn outlived its driver past its hours: killed thread={tid} hours={headless.TURN_HOURS}")
        # one on OpenCode's service, which still runs it (or is down): interrupted there, and cut
        s = self.thread("opencode")
        sid, sd = s["thread"], headless.thread_dir(s["thread"])
        sd.mkdir(parents=True, exist_ok=True)
        m = self.held(sid)
        chat.ack(m["id"], s["session"], "now", sid)
        cur = {"pid": self.gone(), "start": "never", "ts": old, "turn_ts": old, "boot": store.boot_id(), "host": "service",
               "since_ms": 5, "ids": [m["id"]]}
        store.write_json(sd / "turn.json", cur)
        with mock.patch.object(headless, "_service_settle", return_value=None), \
                mock.patch.object(headless, "_svc", return_value={}) as asked:
            self.assertEqual(headless._recover_turn(sd, cur), "cut")
        asked.assert_called_once_with("session.interrupt", sessionID=s["session"])
        self.assertEqual(self.one("N headless a service turn outlived"),
                         f"N headless a service turn outlived its driver past its hours: interrupted thread={sid} "
                         f"hours={headless.TURN_HOURS}")
        self.assertEqual(self.one("N headless turn cut"),
                         f"N headless turn cut thread={sid} driver=opencode host=service outcome=interrupted why=died "
                         "msgs=1 tasks=0")
        self.assertFalse((sd / "turn.json").exists())
        self.assertClean()

    def test_a_driver_says_its_own_end_a_crash_with_the_credentials_out(self):
        # in this process, with no handler installed: _main's lines alone
        with mock.patch.object(headless.signal, "signal") as handled:
            with mock.patch.object(headless, "drive", side_effect=RuntimeError(f"bad turn.json, key {PROVIDER_KEY}")):
                with self.assertRaises(RuntimeError):
                    headless._main("claude:abc")
            with mock.patch.object(headless, "drive", side_effect=SystemExit(143)):
                with self.assertRaises(SystemExit):
                    headless._main("claude:abc")
            with mock.patch.object(headless, "drive", return_value=0):
                self.assertEqual(headless._main("claude:abc"), 0)
        self.assertEqual([c.args[0] for c in handled.call_args_list], [signal.SIGTERM, signal.SIGHUP] * 3)
        lines = self.said()
        self.assertEqual(len(lines), 3)
        self.assertRegex(lines[0], r'^N headless driver crashed thread=claude:abc err="RuntimeError: bad turn.json, key '
                                   r'\[redacted\]" s=\d+\.\d$')
        self.assertRegex(lines[1], r"^N headless driver stopped thread=claude:abc exit=143 s=\d+\.\d$")
        self.assertRegex(lines[2], r"^N headless driver exited thread=claude:abc exit=0 s=\d+\.\d$")
        self.assertClean()

    def test_a_start_while_a_turn_runs_is_a_line_at_verbose_alone(self):
        tid = self.thread()["thread"]
        d = headless.thread_dir(tid)
        d.mkdir(parents=True, exist_ok=True)
        driver = self.runs()
        store.write_json(d / "turn.json", {"pid": driver.pid, "start": chat._started(driver.pid), "ts": store.now(),
                                           "boot": store.boot_id(), "pgid": driver.pid})
        runs = f"V headless start: a turn runs, which takes what waits thread={tid}"
        with mock.patch.object(cli, "detach") as spawned:
            self.assertEqual(headless.start(tid), "running")
            self.assertEqual([x for x in self.said() if "start" in x], [])
            self.verbose()
            for _ in range(3):                                                  # the page asks for each state it builds
                self.assertEqual(headless.start(tid), "running")
        spawned.assert_not_called()
        self.assertEqual([x for x in self.said() if "start" in x], [runs])     # once while it lasts
        (d / "turn.json").unlink()
        # after a start it is news again: another turn
        made: list = []
        with mock.patch.object(cli, "detach", side_effect=lambda argv, **kw: made.append(self.runs()) or made[-1]):
            self.assertEqual(headless.start(tid), "started")
            for _ in range(2):
                self.assertEqual(headless.start(tid), "running")                # its own driver's, alive
        self.assertEqual(len(made), 1)
        self.assertEqual([x for x in self.said() if "start: a turn" in x], [runs, runs])
        made[0].kill()                                                          # the test's own child, by its handle
        self.wait_for("N headless driver ended badly")                          # its reaper's line, before the test ends
        (d / "turn.json").unlink()

    def test_a_routes_file_that_cant_be_read_is_one_verbose_line_while_it_lasts(self):
        bad = routes.RoutesError(f"routes.json: bad, key {PROVIDER_KEY}")

        def fails(times: int) -> None:
            with mock.patch.object(routes, "read", side_effect=bad):
                for _ in range(times):                                          # asked for every list the page builds
                    headless.opencode_model()
        fails(2)
        self.assertEqual(self.said(), [])                                       # no pin, as before: no news at normal
        self.verbose()
        fails(3)
        self.assertEqual(self.one("V headless routes.json"),
                         'V headless routes.json couldn\'t be read: no driver pin err="RoutesError: routes.json: bad, key [redacted]"')
        headless.opencode_model()                                               # read again
        fails(1)
        self.assertEqual(len([x for x in self.said() if "routes.json couldn't" in x]), 2)  # after it passed: news again
        self.assertClean()

    def test_a_tmux_host_that_doesnt_start_is_said_by_how_in_one_word_of_wbs_own_and_never_what_tmux_said(self):
        # the four ways past its spawn (the review of 2026-12-06: only `how=spawn` was reached by a test)
        t = self.thread()
        tid = t["thread"]
        msgs = [{"id": "m1", "from": "hermes", "role": "agent", "text": MESSAGE}]

        class Session:
            def __init__(self, code=0, err=""):
                self.returncode, self.err = code, err

            def communicate(self, timeout=None):
                return "", self.err
        with mock.patch.object(headless, "tmux_bin", return_value="/usr/bin/tmux"), \
                mock.patch.object(headless, "_tmux") as asked:
            with mock.patch.object(cli, "detach", return_value=Session(1, f"{STDERR}: duplicate session, key {PROVIDER_KEY}\n")):
                why = headless.tmux_start(t, msgs)
            # host.json's, for the page: what tmux said, with the credentials out
            self.assertEqual(why, f"tmux new-session exited 1: {STDERR}: duplicate session, key [redacted]")
            self.assertEqual(headless.host_record(tid)["why"], why)
            asked.assert_not_called()
            with mock.patch.object(cli, "detach", return_value=Session()):
                with mock.patch.object(headless, "tmux_alive", return_value=False):
                    self.assertEqual(headless.tmux_start(t, msgs), "its Claude Code exited as it started")
                asked.assert_not_called()
                with mock.patch.object(headless, "tmux_alive", return_value=True), \
                        mock.patch.object(headless, "pane_text", return_value=STDOUT), \
                        mock.patch.object(headless, "screen", return_value="trust"):
                    self.assertIn("asks whether this folder is trusted", headless.tmux_start(t, msgs))
                self.assertEqual(headless.host_record(tid)["trust"], "needed")
                asked.assert_called_once_with("kill-session", "-t", f"={headless.tmux_name(t)}")  # never answered
                with mock.patch.object(headless, "REGISTER_WAIT", 0):
                    self.assertIn("didn't register within 0 s", headless.tmux_start(t, msgs))
        self.assertEqual([x for x in self.said() if x.startswith("N headless tmux host didn't start")],
                         [f"N headless tmux host didn't start: the batch runs as claude -p thread={tid} how={how}"
                          for how in ("exit", "exited", "trust trust=needed", "unregistered")])
        # and the one whose tmux refused is a failed child too, its command line cut at the two dashes
        self.assertRegex(self.one("N headless child failed"),
                         r"^N headless child failed: /usr/bin/tmux -L wb new-session .* -- <[\d,]+ chars> exit=1 ms=\d+$")
        self.assertEqual(self.said("verbose"), [])
        self.assertClean()

    def test_at_verbose_where_a_claude_turn_runs_is_said_with_the_input_that_decided_it(self):
        # `turn started host=print` gave no reason, and OpenCode's decision had its line (the review of 2026-12-06)
        t, oc = self.thread(), self.thread("opencode")
        tid = t["thread"]

        def where(live=True, tmux="/usr/bin/tmux", trusted=True, mode="refuse", host=None, of=t) -> str:
            with mock.patch.object(headless, "live_on", return_value=live), \
                    mock.patch.object(headless, "tmux_bin", return_value=tmux), \
                    mock.patch.object(headless, "trusted", return_value=trusted), \
                    mock.patch.object(permit, "thread_mode", return_value=mode), \
                    mock.patch.object(headless, "host_record", return_value=host or {}):
                return headless.claude_host(of)
        now = store.now()
        cases = [({"live": False}, "print", "live is off"),
                 ({"tmux": ""}, "print", "no tmux here"),
                 ({"trusted": False}, "print", "Claude Code doesn't trust its project yet"),
                 ({"mode": "fail"}, "print", "unattended: fail has its prompt tool only as -p"),
                 ({"host": {"host": "print", "ts": now}}, "print", "its tmux host didn't start a moment ago"),
                 ({"host": {"host": "print", "trust": "needed", "ts": now}}, "tmux", ""),   # the user may have answered
                 ({"host": {"host": "print", "ts": now - headless.TMUX_RETRY - 60}}, "tmux", ""),
                 ({}, "tmux", "")]
        self.assertEqual([where(**how) for how, _, _ in cases], [got for _, got, _ in cases])  # its answers, as before
        self.assertEqual(self.said("verbose"), [])
        self.verbose()
        self.assertEqual([where(**how) for how, _, _ in cases], [got for _, got, _ in cases])
        self.assertEqual(where(of=oc), "print")                                 # not Claude's: no decision, no line
        self.assertEqual(self.said("verbose"), [
            f"V headless a Claude turn here runs live in tmux thread={tid}" if got == "tmux" else
            f'V headless a Claude turn here runs as claude -p thread={tid} why="{why}"' for _, got, why in cases])

    def test_at_verbose_a_hosts_claude_code_that_outlives_its_session_is_said_killed(self):
        # a signal sent, as _killpg says its own: the two forced kills had no line (the review of 2026-12-06)
        self.verbose()
        t = self.thread()
        tid, name = t["thread"], headless.tmux_name(t)
        d = headless.thread_dir(tid)
        d.mkdir(parents=True, exist_ok=True)

        def host() -> subprocess.Popen:
            p = self.runs()                                                     # its Claude Code: the test's own child
            store.write_json(d / headless.HOST, {"host": "tmux", "name": name, "pid": p.pid, "start": chat._started(p.pid),
                                                 "boot": store.boot_id(), "ts": store.now()})
            return p
        with mock.patch.object(headless, "_tmux"):
            p = host()
            with mock.patch.object(headless, "tmux_alive", return_value=True):
                self.assertTrue(headless.tmux_stop(t, wait=0))                  # no grace: still alive past it
            self.assertEqual(p.wait(), -signal.SIGKILL)
            q = host()
            with mock.patch.object(headless, "tmux_alive", return_value=False):
                self.assertFalse(headless._end_starting(t, 0, wait=0))
            self.assertEqual(q.wait(), -signal.SIGKILL)
        self.assertEqual([x for x in self.said() if "outlived its session" in x], [
            f"V headless a tmux host's Claude Code outlived its session: killed thread={tid} pid={p.pid} sig=SIGKILL",
            f"V headless a tmux host's Claude Code outlived its session: killed thread={tid} pid={q.pid} sig=SIGKILL"])
        self.assertEqual(self.one("N headless tmux host ended"), f"N headless tmux host ended thread={tid} name={name}")
        self.assertFalse((d / headless.HOST).exists())

    def test_at_verbose_a_driver_with_nothing_to_run_says_why_it_went(self):
        tid = self.thread()["thread"]
        d = headless.thread_dir(tid)
        d.mkdir(parents=True, exist_ok=True)
        mine = {"pid": os.getpid(), "start": chat._started(os.getpid()), "ts": store.now(), "boot": store.boot_id()}
        self.assertEqual(headless.drive(tid), 0)
        self.assertEqual(self.said("verbose"), [])
        self.verbose()
        self.assertEqual(headless.drive(tid), 0)                                # no turn.json naming it: not its to run
        store.write_json(d / "turn.json", mine)
        self.assertEqual(headless.drive(tid), 0)                                # its own, and nothing waits
        self.assertFalse((d / "turn.json").exists())
        self.assertEqual(self.said("verbose"), [f"V headless driver done: turn.json names another, or none thread={tid}",
                                                f"V headless driver done: nothing waits thread={tid}"])

    def test_the_help_and_the_version_wb_asks_a_driver_for_are_children_said_as_any_other(self):
        fake = Path(self.tmp.name) / "claude"
        fake.write_text(f"#!/bin/sh\necho '  --effort <level>'\necho '{STDOUT}'\n")
        fake.chmod(0o755)
        with mock.patch.dict(headless._HELP, clear=True):
            self.assertTrue(headless._claude_has_effort(str(fake)))
            self.assertEqual(self.said(), [])                                   # its answer: verbose alone
            headless._HELP.clear()
            self.verbose()
            for _ in range(2):                                                  # read once per its mtime
                self.assertTrue(headless._claude_has_effort(str(fake)))
            self.assertRegex(self.one(f"V headless {fake} --help"), r" --help exit=0 ms=\d+$")
            headless._HELP.clear()

            def hangs(argv, **kw):
                raise subprocess.TimeoutExpired(argv, kw["timeout"])
            with children(side_effect=hangs):
                self.assertFalse(headless._claude_has_effort(str(fake)))        # the effort by its environment alone
        self.assertRegex(self.one("N headless child failed"),
                         rf'^N headless child failed: {re.escape(str(fake))} --help ms=\d+ err="timed out after 30 s \(claude\)"$')
        # wb doctor's two: the flags a turn passes, and tmux's version
        chat.agent_add("hermes", dispatch="claude")
        flags = "--session-id --resume --permission-mode dontAsk --permission-prompt-tool --mcp-config"
        with mock.patch.object(headless, "unavailable", return_value=""), \
                mock.patch.object(headless, "tmux_bin", return_value="/usr/bin/tmux"), \
                mock.patch.object(headless, "live_on", return_value=True):
            with children(return_value=subprocess.CompletedProcess([], 0, f"{flags}\n{STDOUT}\n", "")):
                self.assertEqual(headless.doctor_lines(), [(True, "headless conversations for hermes (claude)")])
            with children(return_value=subprocess.CompletedProcess([], 0, "tmux 3.5a\n", "")):
                self.assertEqual(headless.tmux_line()[0], True)
            with children(side_effect=PermissionError(13, "Permission denied")):
                self.assertEqual(headless.doctor_lines()[0][0], False)          # wb doctor's own line says which flags
                self.assertEqual(headless.tmux_line()[0], True)
        self.assertRegex(self.one("V headless claude --help"), r"^V headless claude --help exit=0 ms=\d+$")
        self.assertRegex(self.one("V headless /usr/bin/tmux -V"), r"^V headless /usr/bin/tmux -V exit=0 ms=\d+$")
        self.assertEqual([x.split(" ms=")[0] for x in self.said("normal") if "child failed" in x][1:],
                         ["N headless child failed: claude --help", "N headless child failed: /usr/bin/tmux -V"])
        self.assertClean()


class Asked(Logged, hl.FakeDrivers):
    """An ask of a headless turn's, through the prompt tool's real process (the asks' fake claude)."""

    def setUp(self):
        super().setUp()
        (self.bin / "claude").write_text(asks.FAKE_CLAUDE)
        chat.set_answers(True)

    def test_an_ask_is_said_as_it_is_raised_and_as_it_ends_by_kind_tool_and_card_and_never_its_text(self):
        t = asks.Asks.thread(self)
        tid = t["thread"]
        ask = {"tool_name": "Bash", "input": {"command": COMMAND}, "tool_use_id": "t1"}
        row, got = asks.Asks.turn(self, t, ask, wait=30, answer=lambda c: chat.ask_answer({"id": c["id"], "reply": "once"}))
        self.assertEqual((got["behavior"], row["asks"]), ("allow", [{"tool": "Bash", "how": "web", "reply": "once"}]))
        self.wait_for("N permit server exited")                                 # its host closed it: the fake claude ended
        card = next(iter(chat._asks(store.read_jsonl_tail(chat.asks_path(), chat.ASK_TAIL)).values()))["id"]
        where = console.where(headless.thread_dir(tid))
        self.assertEqual([x for x in self.said() if x.startswith("N permit")], [
            f"N permit server started thread={tid} dir={where} mode=refuse wait=30.0",
            f"N permit ask raised: it waits for the user on the web app kind=permission tool=Bash card={card} "
            f"thread={tid} driver=claude mode=refuse wait=30.0",
            f"N permit ask ended kind=permission tool=Bash card={card} thread={tid} driver=claude mode=refuse "
            "how=web reply=once",
            f"N permit server exited: its host closed it thread={tid} asks=1"])
        self.assertRegex(self.one("N headless turn ended"), r" outcome=ran exit=0 s=\d+\.\d usd=0\.01 asks=1 msgs=1$")
        # the server's own lines are its process's: stdout is the protocol's, stderr its host's
        mine = {r["pid"] for r in self.rows() if r["src"] == "permit"}
        self.assertEqual(len(mine), 1)
        self.assertNotIn(os.getpid(), mine)
        self.assertClean()

    def test_an_ask_nobody_answers_is_said_declined_and_one_with_the_webs_answers_off_refused(self):
        t = asks.Asks.thread(self)
        tid = t["thread"]
        ask = {"tool_name": "Bash", "input": {"command": COMMAND}, "tool_use_id": "t1"}
        row, got = asks.Asks.turn(self, t, ask, wait=1)
        self.assertEqual((got["behavior"], row["asks"]), ("deny", [{"tool": "Bash", "how": "unanswered"}]))
        self.assertRegex(self.one("N permit ask ended: nobody answered, declined"),
                         rf"^N permit ask ended: nobody answered, declined kind=permission tool=Bash card=\S+ thread={tid} "
                         r"driver=claude mode=refuse how=unanswered$")
        self.none("N permit ask ended kind=")                                   # one line an end
        chat.set_answers(False)
        d = headless.thread_dir(tid)
        got = permit.decide({"tool_name": "Bash", "input": {"command": COMMAND}}, d, "refuse", 600, tid)
        self.assertEqual(got, {"behavior": "deny", "message": permit.DENY["off"]})
        self.assertEqual(self.one("N permit ask ended kind="),
                         f"N permit ask ended kind=permission tool=Bash thread={tid} driver=claude mode=refuse how=off")
        self.assertClean()


class Server(Logged, tw.Base):
    """permit.py as the stdio MCP server Claude Code starts: its stdout is JSON-RPC, its stderr its host's."""

    def test_the_prompt_tool_logs_to_the_file_alone_its_stdout_stays_the_protocol(self):
        self.verbose()
        d = Path(self.tmp.name) / "thread"
        rpc = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
               {"jsonrpc": "2.0", "method": "notifications/initialized"},
               {"jsonrpc": "2.0", "id": 2, "method": "ping"}, {"jsonrpc": "2.0", "id": 3, "method": "ping"},
               {"jsonrpc": "2.0", "id": 4, "method": "tools/list"},
               {"jsonrpc": "2.0", "id": 5, "method": "resources/list"}]
        p = subprocess.run([sys.executable, "-X", "utf8", "-m", "workbench.permit", "--dir", str(d), "--mode", "fail",
                            "--wait", "45", "--thread", "claude:abc"], input="".join(json.dumps(x) + "\n" for x in rpc),
                           capture_output=True, text=True, cwd=ROOT, timeout=120)
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        answers = [json.loads(x) for x in p.stdout.splitlines()]                # every line of it the protocol's
        self.assertEqual([(a["jsonrpc"], a["id"]) for a in answers], [("2.0", i) for i in (1, 2, 3, 4, 5)])
        self.assertEqual(answers[4]["error"]["code"], -32601)
        self.assertEqual(self.said(), [
            f"N permit server started thread=claude:abc dir={console.where(d)} mode=fail wait=45.0",
            "V permit request method=initialize",
            "V permit notification method=notifications/initialized",
            "V permit request method=ping",                                    # a host's pings in a row: one line
            "V permit request method=tools/list",
            "V permit request method=resources/list",
            "V permit a method this server doesn't have: refused method=resources/list",
            "N permit server exited: its host closed it thread=claude:abc asks=0"])

    def test_a_call_it_cant_serve_is_refused_in_a_line_and_a_failed_ask_never_an_allow(self):
        d = Path(self.tmp.name) / "thread"
        call = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "other tool " + COMMAND}}
        self.assertEqual(permit.handle(call, d, "refuse", 600, "claude:abc")["error"]["code"], -32602)
        self.assertRegex(self.one("N permit a tool this server"),
                         r"^N permit a tool this server doesn't have was called: refused tool=\"<\d+ chars>\"$")
        call = {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {
            "name": permit.TOOL_NAME, "arguments": {"tool_name": "Bash", "input": {"command": COMMAND}}}}
        with mock.patch.object(permit, "decide", side_effect=RuntimeError(f"no card for {COMMAND}")):
            got = json.loads(permit.handle(call, d, "refuse", 600, "claude:abc")["result"]["content"][0]["text"])
        self.assertEqual(got, {"behavior": "deny", "message": "Workbench couldn't ask the user (RuntimeError): refused."})
        # by its type alone, as the refusal names it: an exception's words may quote the ask
        self.assertEqual(self.one("N permit an ask failed"), "N permit an ask failed: refused thread=claude:abc err=RuntimeError")
        self.assertEqual(self.said("verbose"), [])
        self.assertClean()

    def test_an_ask_that_cant_be_carded_is_refused_and_said_by_its_type(self):
        d = Path(self.tmp.name) / "thread"
        ask = {"tool_name": "Bash", "input": {"command": COMMAND}}
        with mock.patch.object(permit.Ask, "post", side_effect=ValueError(f"no card for {COMMAND}")):
            self.assertEqual(permit.decide(ask, d, "refuse", 600, "claude:abc"),
                             {"behavior": "deny", "message": permit.DENY["off"]})   # as with the web's answers off
        # the mod's hook in a Claude Code live in tmux, the same
        t = {"thread": "claude:abc", "session": "abc"}
        with mock.patch.object(permit.Ask, "post", side_effect=OSError(28, "No space left on device")), \
                mock.patch.object(permit, "thread_mode", return_value="fail"):
            self.assertEqual(json.loads(permit.hook_open(t, "Bash", COMMAND, None, 4242)),
                             {"behavior": "deny", "message": permit.DENY["off"]})
        self.assertEqual(self.said(), [
            "N permit an ask couldn't be posted: refused thread=claude:abc kind=permission err=ValueError",
            "N permit ask ended kind=permission tool=Bash thread=claude:abc driver=claude mode=refuse how=off",
            "N permit an ask couldn't be posted: refused thread=claude:abc kind=permission "
            'err="OSError: [Errno 28] No space left on device"',
            "N permit ask ended kind=permission tool=Bash thread=claude:abc driver=claude mode=fail how=off"])
        self.assertClean()

    def test_under_fail_the_stop_of_the_turns_claude_code_is_said_as_it_went(self):
        self.verbose()
        sent: list = []

        def host(kill, parent=4242):
            """permit's own `os` with this parent and this kill: no process of the test's is signalled."""
            return mock.patch.object(permit, "os", types.SimpleNamespace(getppid=lambda: parent, kill=kill))

        def gone(pid, sig):
            sent.append((pid, sig))
            raise ProcessLookupError()

        def refuses(pid, sig):
            sent.append((pid, sig))
            raise PermissionError(1, "Operation not permitted")
        with host(gone):
            permit._stop_turn(5)                                                # Claude Code took the denial's `interrupt`
        with host(lambda pid, sig: sent.append((pid, sig))):
            permit._stop_turn(0)                                                # it didn't, within its grace
        with host(refuses):
            permit._stop_turn(0)
        with host(refuses, parent=1):
            permit._stop_turn(0)                                                # no host left: nothing to stop or say
        self.assertEqual(sent, [(4242, 0), (4242, signal.SIGTERM), (4242, signal.SIGTERM)])
        self.assertEqual(self.said(), [
            "V permit fail: Claude Code ended the turn itself parent=4242",
            "N permit fail: an ask nobody answered, the turn's Claude Code stopped parent=4242 sig=SIGTERM",
            'N permit fail: the turn\'s Claude Code couldn\'t be stopped parent=4242 err="PermissionError: [Errno 1] '
            'Operation not permitted"'])

    def test_a_request_that_fails_is_its_hosts_error_and_a_line_by_its_type(self):
        d = Path(self.tmp.name) / "thread"
        rpc = json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/list"}) + "\n"
        out = io.StringIO()
        with mock.patch.object(permit, "handle", side_effect=RuntimeError(f"no card for {COMMAND}")), \
                mock.patch.object(sys, "stdin", io.StringIO(rpc)), mock.patch.object(sys, "stdout", out):
            self.assertEqual(permit.main(["--dir", str(d), "--thread", "claude:abc"]), 0)
        answer = json.loads(out.getvalue())                                     # its host is told, as before
        self.assertEqual((answer["id"], answer["error"]["code"]), (4, -32603))
        self.assertEqual(self.said(), [
            f"N permit server started thread=claude:abc dir={console.where(d)} mode=refuse wait={permit.ASK_WAIT}",
            "N permit a request failed thread=claude:abc err=RuntimeError",   # its words may quote the ask
            "N permit server exited: its host closed it thread=claude:abc asks=0"])
        self.assertClean()

    def test_an_answer_that_came_just_before_an_asks_close_is_taken_and_said_at_verbose(self):
        d = Path(self.tmp.name) / "thread"
        d.mkdir()
        self.verbose()
        ask = permit.Ask(d, "refuse", 0, "claude:abc", "Bash", COMMAND)        # at its deadline
        ask.card = "ask-1"
        with mock.patch.object(permit.Ask, "expire", return_value=False), \
                mock.patch.object(chat, "ask_signed", return_value={"reply": "once"}), \
                mock.patch.object(permit, "close") as closed:
            self.assertEqual(permit.verdict(ask, "waiting"), {"behavior": "allow"})
        closed.assert_called_once_with("ask-1", "web", "once")
        self.assertEqual(self.said(), [
            "V permit an answer came just before the ask's close: taken card=ask-1",
            "N permit ask ended kind=permission tool=Bash card=ask-1 thread=claude:abc driver=claude mode=refuse "
            "how=web reply=once"])
        self.assertClean()

    def test_at_verbose_the_prompt_tools_config_is_said_as_it_is_written_by_its_path_alone(self):
        d = Path(self.tmp.name) / "thread"
        self.assertEqual(permit.config(d, "fail", "claude:abc", 45), d / permit.CONFIG)
        self.assertEqual(self.said(), [])
        self.verbose()
        permit.config(d, "no such mode", "claude:abc")
        self.assertEqual(self.said(), [f"V permit the prompt tool's config written path={console.where(d / permit.CONFIG)} "
                                       f"thread=claude:abc mode={permit.DEFAULT}"])
        # the file names wb's paths for the server's environment: a line names the file
        self.assertIn("WB_HOME", (d / permit.CONFIG).read_text())
        self.assertNotIn("WB_HOME", "".join(self.said()))


class Hosts(Logged, hl.FakeDrivers):
    """Claude live in wb's own tmux (`wb server live on`): its host's start, its end, and the turn
    it owed, with tests/test_chat_headless.py's fake tmux and its fake claude's interactive mode
    (TmuxHost's set-up, without its tests)."""

    def setUp(self):
        super().setUp()
        tmp = Path(self.tmp.name)
        self.tmux = tmp / "tmux-state"
        self.tmux.mkdir()
        (self.bin / "tmux").write_text(hl.FAKE_TMUX)
        (self.bin / "tmux").chmod(0o755)
        cfg = Path(os.environ["CLAUDE_CONFIG_DIR"])
        cfg.mkdir()
        (cfg / ".claude.json").write_text(json.dumps({"projects": {self.app: {"hasTrustDialogAccepted": True}}}))
        os.environ["FAKE_TMUX_DIR"] = str(self.tmux)
        chat._set_conf("claude_host", "tmux", "live")
        self.addCleanup(lambda: hl.TmuxHost.end_hosts(self))

    def hosted(self, tok: str) -> tuple[str, str, dict]:
        """A dispatch whose tmux host has registered and whose driver has exited: its thread, its
        message and host.json."""
        got = self.send({"text": MESSAGE, "repo": self.app}, tok)[1]
        tid = got["thread"]
        h = hl.TmuxHost.hosted(self, tid)
        # its Claude Code is an orphan: the fake tmux started it and exited
        reaped(h["pid"])
        return tid, got["message"]["id"], h

    def test_a_tmux_host_is_said_as_it_starts_and_as_it_is_ended_with_the_turn_it_owed(self):
        self.verbose()
        tid, mid, h = self.hosted(chat.agent_add("hermes", dispatch="claude"))
        sid = tid.partition(":")[2]
        self.wait_for("N headless driver exited")
        self.assertRegex(self.one("N headless tmux host started"),
                         rf"^N headless tmux host started: Claude Code runs the conversation live thread={tid} "
                         rf"name=wb-{sid} pid={h['pid']} session=new ms=\d+$")
        self.assertEqual(self.one("V headless batch for a tmux host"),
                         f"V headless batch for a tmux host thread={tid} msgs=1 ids={mid}")
        # its command line: Claude Code's own (the appended system prompt) cut at `--`, no variable's value
        new = self.one(f"V headless {self.bin / 'tmux'} -L wb new-session")
        self.assertRegex(new, rf" -d -s wb-{sid} .* -- <[\d,]+ chars> exit=0 ms=\d+$")
        self.assertNotIn(os.environ["WB_HOME"], new)
        self.none("N headless turn started")                                    # no claude -p turn ran
        chat.ack(mid, sid, "now", tid)                                          # its mod took the batch
        t = chat.thread_record(tid)
        self.assertTrue(headless.tmux_stop(t, why="taken over in a terminal"))
        self.assertFalse(headless.tmux_stop(t, why="taken over in a terminal"))  # none left: no second line
        self.assertEqual(self.one("N headless a tmux host's turn ended with it"),
                         f"N headless a tmux host's turn ended with it thread={tid} driver=claude host=tmux outcome=stopped "
                         'why="taken over in a terminal" msgs=1')
        self.assertEqual(self.one("N headless tmux host ended"),
                         f'N headless tmux host ended thread={tid} name=wb-{sid} why="taken over in a terminal"')
        self.assertClean()

    def test_a_tmux_host_that_died_is_said_gone_with_what_it_cut_and_an_idle_one_as_it_is_ended(self):
        tok = chat.agent_add("hermes", dispatch="claude")
        tid, mid, h = self.hosted(tok)
        sid, d = tid.partition(":")[2], headless.thread_dir(tid)
        chat.ack(mid, sid, "now", tid)                                          # its mod took the batch
        os.kill(h["pid"], signal.SIGKILL)                                       # and its Claude Code died
        deadline = time.time() + 10
        while chat._alive(h["pid"], h["start"]) and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(headless.recover(), [tid])
        self.assertEqual(headless.recover(), [])
        self.assertEqual(self.one("N headless a tmux host's turn ended with it"),
                         f"N headless a tmux host's turn ended with it thread={tid} driver=claude host=tmux "
                         "outcome=interrupted why=died msgs=1")
        self.assertEqual(self.one("N headless tmux host gone"), f"N headless tmux host gone thread={tid} why=died cut=1")
        # the next one, idle with nobody attached and nothing owed: ended, its reason at verbose
        nid, nmid, h2 = self.hosted(tok)
        self.assertEqual(nid, tid)
        chat.ack(nmid, sid, "now", tid)
        chat.turn_ended([nmid], by=sid, thread=tid)
        self.verbose()
        with mock.patch.object(headless, "TMUX_IDLE", -1), \
                mock.patch.object(headless, "_end_owed", wraps=headless._end_owed) as owed:
            self.assertEqual(headless.recover(), [])
        owed.assert_not_called()                                                # idle is the log's word, never a turn's `why`
        self.assertFalse(chat._alive(h2["pid"], h2["start"]))
        self.assertEqual(self.one("V headless tmux host idle"),
                         f"V headless tmux host idle, nobody attached: ended thread={tid} idle_s=-1")
        # its reason at normal too, as a word of the log's own: `why` would end what it took as stopped
        self.assertEqual(self.one("N headless tmux host ended"),
                         f"N headless tmux host ended thread={tid} name=wb-{sid} why=idle")
        self.one("N headless a tmux host's turn ended with it")                 # nothing owed: no turn ended with this one
        # and one of another boot, with nothing it owed
        store.write_json(d / headless.HOST, {**h2, "boot": "another-boot"})
        self.assertEqual(headless.recover(), [])
        self.assertEqual([x for x in self.said("normal") if "tmux host gone" in x][-1],
                         f"N headless tmux host gone thread={tid} why=restart cut=0")
        self.assertClean()


class Service(Logged, hl.FakeDrivers):
    """A turn on OpenCode's background service, with the fake's service under the test's own
    XDG_STATE_HOME (OpenCodeService's set-up, without its tests): never the user's."""

    def setUp(self):
        super().setUp()
        tmp = Path(self.tmp.name)
        self.svc = tmp / "svc"
        self.svc.mkdir()
        os.environ.update(XDG_STATE_HOME=str(tmp / "xdg-state"), FAKE_SERVICE=str(self.svc), FAKE_SCENARIO="say",
                          FAKE_RUNS=str(tmp / "oc-runs.jsonl"))
        Path(os.environ["WB_OPENCODE_CONFIG"]).write_text(json.dumps(
            {**tw.OPENCODE_CONFIG, "model": "deepx/coder", "plugins": [ocplugin.GIT_SPEC]}))
        self.assertTrue(headless.service_up())                                  # this process's start, never a driver's

    def tearDown(self):
        if pid := headless.service_pid():
            reaped(pid)                                                         # detached: an orphan too
        hl.OpenCodeService.stop_service(self)
        super().tearDown()

    def test_a_turn_on_the_service_says_its_start_and_end_and_at_verbose_each_request_without_its_body(self):
        self.assertRegex(self.one("N headless OpenCode's background service started"), r" exit=0 ms=\d+$")
        self.verbose()
        tok = chat.agent_add("hermes", dispatch="opencode")
        got = self.send({"text": MESSAGE, "repo": self.app}, tok)[1]
        tid, mid = got["thread"], got["message"]["id"]
        sid = tid.partition(":")[2]
        self.assertEqual(self.settled(tid)[0]["host"], "service")
        self.wait_for("N headless driver exited")
        self.assertEqual(self.one("N headless turn started"),
                         f"N headless turn started thread={tid} driver=opencode host=service msgs=1 session=new "
                         "model=deepx/coder")
        self.assertRegex(self.one("N headless turn ended"),
                         rf"^N headless turn ended thread={tid} driver=opencode host=service outcome=ran s=\d+\.\d "
                         r"usd=0\.0012 msgs=1$")
        self.assertEqual(self.one("V headless an OpenCode turn here"),
                         f"V headless an OpenCode turn here runs on the service repo={console.where(self.app)}")
        self.assertRegex(self.one("V headless service turn: "),
                         rf'^V headless service turn: a new session thread={tid} model=deepx/coder rules=\d+ '
                         r'prompt="[\d,]+ chars, \d+ lines?"$')
        # what its poll saw, when that changed: running, then idle with its answer
        seen = [x for x in self.said() if x.startswith(f"V headless service turn thread={tid}")]
        self.assertEqual(seen[-1], f"V headless service turn thread={tid} session=idle asks=0")
        self.assertLessEqual(len(seen), 2)
        # each request to the service a line: its name and session, its body's size alone
        self.assertRegex(self.one_holding(" api session.create "), r" api session.create -d <[\d,]+ chars> exit=0 ms=\d+$")
        self.assertRegex(self.one_holding(" api session.prompt "),
                         r" api session.prompt --param=sessionID=<\d+ chars> -d <[\d,]+ chars> exit=0 ms=\d+$")
        self.none("N headless child failed")
        # a takeover in a TUI: its rules the user's, said by the server that took the registration
        self.assertTrue(headless.took_over(tid, headless.service_pid()))
        self.assertEqual(hl.OpenCodeService.session(self, sid)["permissions"], headless.TAKEOVER_RULES)
        self.assertEqual(self.one("N headless taken over in OpenCode"),
                         f"N headless taken over in OpenCode: the session's rules are the user's from its next turn "
                         f"thread={tid}")
        self.assertNotIn("A headless workbench conversation in", self.text())    # the prompt's opening
        self.assertNotIn("answered:", self.text())                              # nor what the service answered
        self.assertClean()


class Push(Logged, tw.Base):
    """Web Push: a send's outcome by status and its endpoint's host alone."""

    def key(self) -> int:
        # beside a token file that is not WB_CHAT_TOKEN's: the log replaces the value of every
        # variable whose name says TOKEN, so that path reads `[redacted]-push` wherever the temp
        # directory is outside the home (CI's /tmp; here `~/…` hid it: the review of 2026-12-06)
        return webpush.private_key(Path(self.tmp.name) / "push-here")

    class Taken:
        status = 201

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def gone(self, endpoint: str = ENDPOINT):
        return urllib.error.HTTPError(endpoint, 410, "Gone", {}, None)  # type: ignore[arg-type]

    def test_a_send_is_a_line_by_its_status_and_its_endpoints_host_alone(self):
        d = self.key()
        with service(return_value=self.Taken()):
            self.assertEqual(webpush.send(d, ENDPOINT), (201, ""))
        self.none("N push send")                                                # a push taken: verbose alone
        self.none("V push")
        with service(side_effect=self.gone()):
            for _ in range(3):                                                  # the chat tries a failing push again every 30 s
                self.assertEqual(webpush.send(d, ENDPOINT), (410, "HTTP 410 Gone"))
        self.assertRegex(self.one("N push send failed"), r"^N push send failed host=fcm.googleapis.com status=410 ms=\d+$")
        self.verbose()
        unreachable = urllib.error.URLError(OSError(f"can't reach {SHORT_ENDPOINT}"))
        with service(side_effect=unreachable):
            self.assertEqual(webpush.send(d, SHORT_ENDPOINT), (0, f"can't reach {SHORT_ENDPOINT}"))  # the caller's, as before
        self.assertRegex(self.one("N push send failed host=updates"),
                         r"^N push send failed host=updates.push.services.mozilla.com status=0 ms=\d+ err=OSError$")
        with service(side_effect=urllib.error.URLError(TimeoutError("timed out"))):
            webpush.send(d, ENDPOINT)                                           # another status than its last: news
        self.assertRegex([x for x in self.said("normal") if "status=0" in x][-1],
                         r'^N push send failed host=fcm.googleapis.com status=0 ms=\d+ err="TimeoutError: timed out"$')
        with service(side_effect=urllib.error.URLError(TimeoutError("timed out"))):
            webpush.send(d, ENDPOINT)
        self.assertRegex(self.one("V push send failed again"), r"host=fcm.googleapis.com status=0 ms=\d+$")
        with service(return_value=self.Taken()):
            webpush.send(d, ENDPOINT)
        self.assertRegex(self.one("V push sent"), r"^V push sent host=fcm.googleapis.com status=201 ms=\d+$")
        self.assertNotIn("vapid", self.text())                                  # nor the header that signs it
        self.assertNotIn("/fcm/send", self.text())
        self.assertClean()

    def test_a_subscription_is_said_as_it_comes_and_goes_and_the_key_as_it_is_made(self):
        d = self.key()
        made = self.one("N push key made")
        self.assertEqual(made, f"N push key made path={console.where(Path(self.tmp.name) / 'push-here-push')}")
        self.assertEqual(self.key(), d)
        self.one("N push key made")                                             # once
        self.assertNotIn((Path(self.tmp.name) / "push-here-push").read_text().strip(), self.text())
        chat.chat_dir()
        webpush.subscribe(ENDPOINT, BROWSER)
        webpush.subscribe(SHORT_ENDPOINT, BROWSER)
        added = ["N push subscription added host=fcm.googleapis.com subs=1",
                 "N push subscription added host=updates.push.services.mozilla.com subs=2"]
        self.assertEqual([x for x in self.said() if "subscription" in x], added)
        # the page tells its subscription again on every load (app.ts syncPush): no change, no normal
        # line (the review of 2026-12-06: three loads wrote three `subscription added`)
        for _ in range(3):
            webpush.subscribe(ENDPOINT, BROWSER)
        self.assertEqual([x for x in self.said() if "subscription" in x], added)
        self.assertEqual([s["endpoint"] for s in webpush.subscriptions()], [SHORT_ENDPOINT, ENDPOINT])  # kept, once
        webpush.unsubscribe("https://fcm.googleapis.com/fcm/send/never-there")
        self.none("N push subscription removed")                                # none that was there: no line
        self.verbose()
        webpush.subscribe(ENDPOINT, BROWSER)
        self.assertEqual(self.one("V push subscription kept"),
                         "V push subscription kept: its page told it again host=fcm.googleapis.com subs=2")

        def answer(req, **kw):
            if req.full_url == ENDPOINT:
                raise self.gone()
            return self.Taken()
        with service(answer):
            got = webpush.push_all(d)
        self.assertEqual(got, {ENDPOINT: (410, "HTTP 410 Gone"), SHORT_ENDPOINT: (201, "")})
        self.assertEqual([s["endpoint"] for s in webpush.subscriptions()], [SHORT_ENDPOINT])
        self.assertEqual(self.one("N push subscription removed"), "N push subscription removed host=fcm.googleapis.com subs=1")
        self.assertEqual(self.one("V push its push service"),
                         "V push its push service calls the subscription gone: dropped host=fcm.googleapis.com status=410")
        # past the most kept the oldest goes, and that is said as the removal it is
        with mock.patch.object(webpush, "MAX_SUBS", 1):
            webpush.subscribe(ENDPOINT, BROWSER)
        self.assertEqual([s["endpoint"] for s in webpush.subscriptions()], [ENDPOINT])
        self.assertEqual([x for x in self.said("normal") if "subscription" in x][-2:],
                         ["N push subscription added host=fcm.googleapis.com subs=1",
                          "N push subscription removed: more than the most kept host=updates.push.services.mozilla.com subs=1"])
        self.assertClean()

    def test_a_key_file_that_holds_no_key_is_said_once_not_once_a_request(self):
        at = Path(self.tmp.name) / "push-here"
        with mock.patch.object(webpush, "_key_in", return_value=None):          # one nothing can replace
            for _ in range(3):                                                  # every page's state asks for it
                with self.assertRaises(RuntimeError):
                    webpush.private_key(at)
        made = at.with_name("push-here-push")
        self.assertEqual(self.one("N push no usable key"),                      # its own words, whole: no rule takes them
                         f"N push no usable key: notifications are off until the file is deleted path={console.where(made)}")
        self.none("N push key made")
        self.assertNotIn(made.read_text().strip(), self.text())

    def test_a_ca_bundle_that_wont_load_is_said(self):
        bad, mac = Path(self.tmp.name) / "extra-cas.pem", Path(self.tmp.name) / "mac-cas.pem"
        bad.write_text("not a certificate\n")
        mac.write_text("nor this\n")
        self.verbose()
        with mock.patch.object(webpush, "_ctx", []), mock.patch.dict(os.environ, {"NODE_EXTRA_CA_CERTS": str(bad)}):
            self.assertIsInstance(webpush.tls(), ssl.SSLContext)
            webpush.tls()
        self.assertRegex(self.one("N push a CA bundle wouldn't load"),
                         rf'^N push a CA bundle wouldn\'t load path={console.where(bad)} err="?SSLError')
        self.assertRegex(self.one("V push TLS context made"), r"node_extra=failed$")  # once a process: the context is kept
        # a python.org Python on macOS, its own store empty: the system's bundle, which wouldn't load either
        with mock.patch.object(webpush, "_ctx", []), mock.patch.object(webpush, "MAC_CAS", str(mac)), \
                mock.patch.object(webpush, "has_cas", return_value=False), mock.patch.dict(os.environ):
            os.environ.pop("NODE_EXTRA_CA_CERTS", None)
            self.assertIsInstance(webpush.tls(), ssl.SSLContext)
        self.assertRegex(self.one(f"N push a CA bundle wouldn't load path={console.where(mac)}"), r' err="?SSLError')
        self.assertEqual([x for x in self.said("verbose")][-1], "V push TLS context made cas=none mac_bundle=failed")


class Views(Logged, tw.Base):
    """live.py: the views' watch list that couldn't be made."""

    def test_a_watch_list_that_cant_be_made_is_said_once_while_it_lasts(self):
        def fails():
            with mock.patch.object(live, "_sources", side_effect=RuntimeError(f"routes.json: bad, key {PROVIDER_KEY}")):
                with self.assertRaises(RuntimeError):
                    live.sources()
        for _ in range(3):  # the hub starts its watcher again every second
            fails()
        self.assertEqual(self.one("N live"), "N live the views' sources couldn't be listed: no watcher starts "
                                             'err="RuntimeError: routes.json: bad, key [redacted]"')
        table = live.sources()                                                  # it passed
        self.assertEqual(self.said("verbose"), [])
        self.verbose()
        watching = f"V live watching the views' sources dirs={len(table)}"
        for _ in range(3):  # a watcher that dies of anything else is started again every second, and each start asks
            self.assertEqual(live.sources(), table)
        self.assertEqual(self.said("verbose"), [watching])                      # when it changes (its review, 2026-12-06)
        fails()
        self.assertEqual(len([x for x in self.said("normal") if x.startswith("N live")]), 2)  # the same, after it passed: news again
        for _ in range(2):
            live.sources()
        self.assertEqual(self.said("verbose"), [watching] * 2)                  # the list that came back, once
        with mock.patch.object(live, "_sources", return_value={**table, Path(self.tmp.name) / "one-more": (frozenset(), {})}):
            live.sources()                                                      # another count: news
        self.assertEqual(self.said("verbose"), [watching] * 2 + [f"V live watching the views' sources dirs={len(table) + 1}"])
        self.assertClean()


if __name__ == "__main__":
    unittest.main()
