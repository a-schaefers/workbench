"""wb chat interrupt (2026-12-05): POST /api/interrupt and `wb chat interrupt` stop the turn a
conversation runs. wb writes one request (chat/interrupt.json) that the conversation's host carries
out natively (the mod's `$.turn.abort`, the OpenCode plugin's `session.interrupt`) and answers with
`wb chat interrupt <id> stopped|idle [--to <each debt it dropped>]` at the stopped turn's end; a
headless conversation wb runs is ended by headless.kill. The debts a host dropped get
chat.INTERRUPTED, and a turn end, so none stays owed and an agent's wait ends. The Emacs commander's C-c C-c
reads `{stopped}`, and an unknown conversation's 404 `no_thread`, never the bare `not_found` it
takes for a Workbench with no interrupt."""
import contextlib
import http.client
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # run as a script too

from workbench import chat, headless, store  # noqa: E402
from tests.test_chat_route import Served, fails  # noqa: E402
from tests.test_workbench import run_wb  # noqa: E402


class Interrupt(Served):

    def post(self, body, tok=None) -> tuple[int, dict]:
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        c.request("POST", "/api/v1/interrupt", json.dumps(body), {
            "Host": f"localhost:{self.port}", "Content-Type": "application/json",
            "Authorization": f"Bearer {tok or chat.token()}"})
        r = c.getresponse()
        out = (r.status, json.loads(r.read() or b"{}"))
        c.close()
        return out

    def requests(self) -> list[dict]:
        got = store.read_json(chat.chat_dir() / chat.INTERRUPT_FILE, None)
        return (got or {}).get("requests") or []

    def host(self, verdict, seen: list, to=(), want=1):
        """The conversation's host: once ``want`` requests are live, answers each with ``verdict``,
        the first with the debts ``to`` its stopped turn dropped."""
        def run():
            end = time.monotonic() + 10
            while time.monotonic() < end:
                reqs = self.requests()
                if len(reqs) >= want:
                    for n, req in enumerate(reqs):
                        seen.append(req)
                        chat.interrupt_answered(req["id"], verdict, req.get("thread"), to if n == 0 else ())
                    return
                time.sleep(0.02)
        th = threading.Thread(target=run, daemon=True)
        th.start()
        self.addCleanup(th.join, 5)

    def taken(self, tid, text="fix the parser", frm="hermes") -> str:
        """A message the conversation's host delivered into the turn it runs now."""
        m = chat.send(text, frm, thread=tid, **({} if frm == "user" else {"role": "agent"}))
        chat.ack(m["id"], "key-1", "now", tid)
        return m["id"]

    def said(self, tid) -> list[dict]:
        return [r for r in chat.thread_rows(tid, 100) if r.get("from") == "claude"]

    def test_the_commanders_request_by_project_stops_that_conversations_turn_and_its_agents_wait_ends_with_the_reply(self):
        tid = self.live("s-app", self.app)
        mid = self.taken(tid)
        seen = []
        self.host("stopped", seen, to=[mid])
        code, got = self.post({"repo": self.app + "/"}, chat.agent_add("emacs-os-commander"))
        self.assertEqual((code, got), (200, {"stopped": True, "answered": True, "thread": tid}))
        self.assertEqual((seen[0]["thread"], seen[0]["session"], seen[0]["by"]), (tid, None, "emacs-os-commander"))
        self.assertEqual(seen[0]["pid"], chat.thread_record(tid)["pid"])       # only its host acts
        self.assertEqual([(r["text"], r["re"], r.get("auto"), r.get("turn_by")) for r in self.said(tid)],
                         [(chat.INTERRUPTED, [mid], True, "key-1")])
        waited = chat.wait_state(mid, "hermes")                                 # hermes's GET /api/wait
        self.assertEqual(([r["text"] for r in waited["replies"]], waited["done"]), ([chat.INTERRUPTED], True))
        self.assertEqual(self.requests(), [])                                   # answered: gone from the file

    def test_a_message_the_turn_answered_by_a_reply_to_its_sender_gets_no_interrupted_reply(self):
        # its fourth review: `wb chat reply --to user` names no id, and the user's message was
        # answered, then told the turn stopped before it answered
        tid = self.live("s-app", self.app)
        mid, other = self.taken(tid, "status?", frm="user"), self.taken(tid, "and you?")
        chat.reply("two tasks run", to=["user"], thread=tid)                    # no `re`
        self.host("stopped", [], to=[mid, other])
        self.post({"thread": tid})
        self.assertEqual([(r["text"], r.get("re")) for r in self.said(tid)],
                         [("two tasks run", None), (chat.INTERRUPTED, [other])])  # hermes's still owed

    def test_a_late_reply_to_an_interrupted_message_is_refused_and_it_is_owed_nowhere(self):
        # the owner's report, 2026-12-05: an interrupted request resumed on the next message, and
        # the orchestrator ran `wb chat reply --to <the stopped message>` after "Interrupted"
        tid = self.live("s-app", self.app)
        mid, other = self.taken(tid, "play some music"), self.taken(tid, "and the queue?")
        self.host("stopped", [], to=[mid])
        self.post({"thread": tid})
        refusal = f"wb chat reply: {chat.REPLY_STOPPED.format(id=mid)}"
        self.assertEqual(refusal, f"wb chat reply: message {mid} was stopped by an interrupt; it is cancelled, "
                                  "not owed (answer only if it was asked again)")
        rows = len(self.said(tid))
        for extra in ((), ("--turn-answer",)):
            err = io.StringIO()
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ex:
                run_wb("chat", "reply", "--to", mid, "--text", "Playing it now", "--thread", tid, *extra)
            self.assertNotEqual(ex.exception.code, 0)
            self.assertEqual(err.getvalue().strip(), refusal)
        self.assertEqual(len(self.said(tid)), rows)                              # nothing written
        err = io.StringIO()
        with contextlib.redirect_stderr(err):                                    # the other id still goes
            run_wb("chat", "reply", "--to", mid, "--to", other, "--text", "The queue is empty", "--thread", tid)
        self.assertEqual(err.getvalue().strip(), refusal)
        self.assertEqual([(r["text"], r["re"]) for r in self.said(tid)][-1], ("The queue is empty", [other]))
        # and never listed as owed: the Interrupted reply names it
        self.assertEqual(chat.interrupted([mid, other, "user"]), [mid])
        self.assertNotIn(mid, [o["id"] for o in chat.owed_list(tid)])
        self.assertEqual(chat.owed([mid], "s-app"), [])
        self.assertEqual(headless._owed(tid, [chat.inbound_at(mid)], 0), [])

    def test_a_message_a_task_the_stopped_turn_started_still_holds_takes_its_reply(self):
        # the stop note's first review, 2026-12-05: the task runs on and its notice says to reply
        # to the message, which owed_list still lists: the refusal sent that reply nowhere
        tid = self.live("s-app", self.app)
        mid = self.taken(tid, "refactor the parser")
        self.host("stopped", [], to=[mid])
        self.post({"thread": tid})
        self.assertEqual(chat.interrupted([mid]), [mid])
        t = store.Task("t-parser")
        t.dir.mkdir(parents=True)
        store.write_json(t.dir / "task.json", {"name": "t-parser", "created_at": store.now(), "repo": self.app,
                                               "cwd": self.app, "session": "s-app", "chat": [mid]})
        t.set_status(phase="running", round=1)
        self.assertEqual(chat.interrupted([mid]), [])
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            run_wb("chat", "reply", "--to", mid, "--text", "The parser is refactored", "--thread", tid)
        self.assertEqual(err.getvalue(), "")
        self.assertEqual([(r["text"], r["re"]) for r in self.said(tid)][-1], ("The parser is refactored", [mid]))

    def test_the_stopped_lines_python_copy_is_the_hosts_word_for_word(self):
        # the stop note's first review, 2026-12-05: headless turns say what the mod and the plugin
        # say (mod/hooks/deliver.ts), so one wording is pinned in both places
        ts = (Path(__file__).resolve().parents[1] / "mod" / "hooks" / "deliver.ts").read_text()
        for name in ("STOPPED_TOLD", "STOPPED_ACKED", "STOPPED_BARE"):
            got = re.search(rf"export const {name} = `([^`]*)`", ts)
            self.assertIsNotNone(got, name)
            self.assertEqual(getattr(chat, name), got.group(1), name)
        self.assertEqual(chat.stopped_note(["m1", "m2"]), chat.STOPPED_TOLD.replace("<ids>", "m1, m2"))
        self.assertEqual(chat.stopped_note(["m1"], ["m2"]), chat.STOPPED_TOLD.replace("<ids>", "m1") + "\n"
                         + chat.STOPPED_ACKED.replace("<ids>", "m2"))
        self.assertEqual(chat.stopped_note(), chat.STOPPED_BARE)               # the stop note's third review

    def test_a_headless_turn_an_interrupt_stopped_puts_the_line_first_in_the_next_turns_prompt_once(self):
        # the stop note's first review, 2026-12-05: the next turn resumes the -p session, whose
        # transcript holds the request unfinished, and nothing told it the request was cancelled
        tid = self.live("s-app", self.app)
        d = headless.thread_dir(tid)
        d.mkdir(parents=True, exist_ok=True)
        began = store.now() - 5
        mid, acked = self.taken(tid, "play some music"), self.taken(tid, "and the queue?")
        chat.reply("Looking at the queue", to=[acked], thread=tid)
        store.write_json(d / "turn.json", {"pid": os.getpid(), "ts": began, "turn_ts": began, "ids": [mid, acked]})
        with mock.patch.object(headless, "_live", return_value=True), \
                mock.patch.object(chat, "_alive", return_value=False), mock.patch.object(headless, "start"), \
                mock.patch.object(chat, "dispatched", lambda t: bool(t) and t.get("thread") == tid):
            self.assertIs(headless.kill(tid, why="interrupted", said=chat.INTERRUPTED, before=store.now()), True)
        self.assertEqual([(r["text"], r.get("re")) for r in self.said(tid)][-1], (chat.INTERRUPTED, [mid]))
        self.assertEqual({k: v for k, v in store.read_json(d / headless.STOPPED_FILE).items() if k != "ts"},
                         {"told": [mid], "acked": [acked]})
        note = chat.stopped_note([mid], [acked])
        self.assertIn('its sender was told "Interrupted"', note.splitlines()[0])
        self.assertNotIn("told", note.splitlines()[1])
        prompts = []
        def argv(t, p, resumed, model):
            prompts.append(p)
            return ["claude"], {}
        t = chat.thread_record(tid)
        with mock.patch.object(headless, "unavailable", return_value=None), \
                mock.patch.object(headless, "_argv", argv), \
                mock.patch.object(headless, "_run", return_value=subprocess.CompletedProcess([], 1, "", "a test")):
            for text in ("what's next?", "and then?"):
                m = chat.send(text, "user", thread=tid)
                headless.turn(t, [chat.inbound_at(m["id"])])
        # first, ahead of a first turn's opening too: a stopped first turn wrote no session (the stop
        # note's third review, 2026-12-05)
        self.assertTrue(prompts[0].startswith(f"{note}\n\nA headless workbench conversation in "), prompts[0][:200])
        self.assertNotIn("stopped by an interrupt", prompts[1])                 # once
        self.assertFalse((d / headless.STOPPED_FILE).exists())
        self.assertTrue(headless.prompt(t, [], False, stopped={"told": [mid]}).startswith(chat.stopped_note([mid])))

    def test_a_headless_stops_line_waits_for_a_turn_that_can_run_and_a_stopped_turn_with_no_message_gets_the_bare_line(self):
        # the stop note's third review, 2026-12-05: stopped.json was unlinked before the turn knew it
        # could run, so a turn with no driver lost the line for good; and a carry-on turn (no message
        # in its batch) was stopped with no line at all, and resumed on the next message
        tid = self.live("s-app", self.app)
        d = headless.thread_dir(tid)
        d.mkdir(parents=True, exist_ok=True)
        began = store.now() - 5
        store.write_json(d / "turn.json", {"pid": os.getpid(), "ts": began, "turn_ts": began, "ids": []})
        with mock.patch.object(headless, "_live", return_value=True), \
                mock.patch.object(chat, "_alive", return_value=False), mock.patch.object(headless, "start"), \
                mock.patch.object(chat, "dispatched", lambda t: bool(t) and t.get("thread") == tid):
            self.assertIs(headless.kill(tid, why="interrupted", said=chat.INTERRUPTED, before=store.now()), True)
        self.assertEqual({k: v for k, v in store.read_json(d / headless.STOPPED_FILE).items() if k != "ts"},
                         {"told": [], "acked": []})
        prompts = []
        def argv(t, p, resumed, model):
            prompts.append(p)
            return ["claude"], {}
        t = chat.thread_record(tid)
        with mock.patch.object(headless, "_argv", argv), \
                mock.patch.object(headless, "_run", return_value=subprocess.CompletedProcess([], 1, "", "a test")):
            for why in ("claude is not on PATH", ""):
                with mock.patch.object(headless, "unavailable", return_value=why):
                    m = chat.send(f"go on {why or 'now'}", "user", thread=tid)
                    headless.turn(t, [chat.inbound_at(m["id"])])
                self.assertEqual((d / headless.STOPPED_FILE).exists(), bool(why))  # kept until a prompt goes
        self.assertEqual(len(prompts), 1)
        self.assertTrue(prompts[0].startswith(f"{chat.STOPPED_BARE}\n\n"), prompts[0][:200])

    def test_a_headless_stop_whose_next_turn_runs_in_a_terminal_never_tells_a_later_wb_turn(self):
        # the stop note's second review, 2026-12-05: turn() alone reads stopped.json, so a stop of a
        # conversation stood by for a terminal, or one a terminal took after the stop, left the line
        # for wb's next -p turn, days and many terminal turns later
        tid = self.live("s-app", self.app)
        d = headless.thread_dir(tid)
        d.mkdir(parents=True, exist_ok=True)
        def stopped(wbs: bool) -> str:
            began = store.now() - 5
            mid = self.taken(tid, "play some music")
            store.write_json(d / "turn.json", {"pid": os.getpid(), "ts": began, "turn_ts": began, "ids": [mid]})
            with mock.patch.object(headless, "_live", return_value=True), \
                    mock.patch.object(chat, "_alive", return_value=False), mock.patch.object(headless, "start"), \
                    mock.patch.object(chat, "dispatched", lambda t: wbs and bool(t) and t.get("thread") == tid):
                self.assertIs(headless.kill(tid, why="interrupted", said=chat.INTERRUPTED, before=store.now()), True)
            return mid
        stopped(False)                                                          # stood by: a terminal's next
        self.assertFalse((d / headless.STOPPED_FILE).exists())
        stopped(True)
        self.assertTrue((d / headless.STOPPED_FILE).exists())
        time.sleep(0.01)
        chat.thread_register("claude", "s-app", self.proc(), events=self.proc(), cwd=self.app)  # a terminal took it
        prompts = []
        def argv(t, p, resumed, model):
            prompts.append(p)
            return ["claude"], {}
        with mock.patch.object(headless, "unavailable", return_value=None), mock.patch.object(headless, "_argv", argv), \
                mock.patch.object(headless, "_run", return_value=subprocess.CompletedProcess([], 1, "", "a test")):
            m = chat.send("what's next?", "user", thread=tid)
            headless.turn(chat.thread_record(tid), [chat.inbound_at(m["id"])])
        self.assertNotIn("stopped by an interrupt", prompts[0])
        self.assertFalse((d / headless.STOPPED_FILE).exists())

    def test_only_the_debts_the_host_dropped_are_answered_never_one_it_keeps_for_the_next_turn(self):
        # its review: wb's own id set answered a message the mod kept for the next turn, whose
        # real answer then never went out
        tid = self.live("s-app", self.app)
        dropped, kept = self.taken(tid), self.taken(tid, "and this, after the prompt")
        self.host("stopped", [], to=[dropped])
        self.post({"thread": tid})
        self.assertEqual([r["re"] for r in self.said(tid)], [[dropped]])
        self.assertNotIn(kept, [i for r in self.said(tid) for i in r["re"]])

    def test_a_message_the_turn_answered_minutes_before_the_stop_gets_no_second_answer(self):
        tid = self.live("s-app", self.app)
        with mock.patch.object(store, "now", lambda: time.time() - 120):
            mid = self.taken(tid)
            chat.reply("on it", to=[mid], thread=tid)
        self.host("stopped", [], to=[mid])
        self.post({"thread": tid})
        self.assertEqual([r["text"] for r in self.said(tid)], ["on it"])

    def test_two_requests_at_once_are_both_carried_out_and_answered(self):
        # its review: one request file let the second overwrite the first, whose host's answer was
        # then refused after its turn had stopped
        tid = self.live("s-app", self.app)
        mid = self.taken(tid)
        self.host("stopped", [], to=[mid], want=2)
        out = []
        both = [threading.Thread(target=lambda: out.append(self.post({"thread": tid}))) for _ in range(2)]
        for th in both:
            th.start()
        for th in both:
            th.join(20)
        self.assertEqual(sorted(code for code, _ in out), [200, 200])
        self.assertTrue(all(got["stopped"] for _, got in out))
        self.assertEqual([r["re"] for r in self.said(tid)], [[mid]])            # one reply for the one turn

    def test_a_hosts_answer_after_the_askers_wait_still_replies_to_the_debts_it_dropped(self):
        # its second review: a turn that ended past the 5 s wait had dropped its debts, and wb
        # refused the answer that would have replied to them
        tid = self.live("s-app", self.app)
        mid = self.taken(tid)
        with mock.patch.object(chat, "INTERRUPT_WAIT", 0.2):
            self.assertFalse(self.post({"thread": tid})[1]["answered"])
        self.assertEqual(self.requests(), [])                                   # no host acts on it now
        rid = store.read_json(chat.chat_dir() / chat.INTERRUPT_FILE, None)["asked"][0]["id"]
        self.assertEqual(run_wb("chat", "interrupt", rid, "stopped", "--to", mid).strip(), "ok")
        self.assertEqual([r["re"] for r in self.said(tid)], [[mid]])
        with mock.patch.object(store, "now", lambda: time.time() + chat.INTERRUPT_FOR + 1):
            self.assertEqual(chat.interrupt_answered(rid, "stopped")["id"], rid)  # past acting, still answered
        with mock.patch.object(store, "now", lambda: time.time() + chat.INTERRUPT_ANSWER_FOR + 1):
            self.assertIn("no interrupt asked now", fails("chat", "interrupt", rid, "stopped"))

    def test_the_interrupted_reply_and_its_turn_end_are_written_before_the_answer_its_asker_returns_at(self):
        # its sixth review: the asker returned `stopped` while the reply wasn't on disk yet
        tid = self.live("s-app", self.app)
        mid = self.taken(tid)
        req = {"id": "fedcba9876543210", "ts": store.now(), "thread": tid, "session": None, "pid": None, "by": "user"}
        chat._requests(lambda reqs: [*reqs, req])
        seen = []
        real = chat.turn_ended
        def ended(*a, **k):
            seen.append(chat.interrupt_answer(req["id"]))
            return real(*a, **k)
        with mock.patch.object(chat, "turn_ended", ended):
            chat.interrupt_answered(req["id"], "stopped", tid, [mid])
        self.assertEqual(seen, [None])                                          # no answer row yet
        self.assertEqual(chat.interrupt_answer(req["id"])["verdict"], "stopped")

    def test_a_request_whose_asker_died_in_its_wait_still_takes_its_hosts_late_answer(self):
        # its ninth review: a server restart mid-wait left it in `requests`, which aged out at 30 s
        tid = self.live("s-app", self.app)
        mid = self.taken(tid)
        req = {"id": "00112233445566ff", "ts": store.now() - chat.INTERRUPT_FOR - 10, "thread": tid,
               "session": None, "pid": None, "by": "user"}
        store.write_json(chat.chat_dir() / chat.INTERRUPT_FILE, {"requests": [req]})
        self.assertEqual(self.requests(), [req])                                # on disk, too old to act on
        self.assertNotIn(req["id"], [r["id"] for r in chat._requests() if not r.get("asked")])
        chat.interrupt_answered(req["id"], "stopped", tid, [mid])
        self.assertEqual([r["re"] for r in self.said(tid)], [[mid]])

    def test_a_session_key_stop_counts_the_opencode_sessions_own_reply_to_the_sender(self):
        # its fifth review: with no thread named, none of the host's rows matched, and a message the
        # OpenCode session answered with `wb chat reply --to user` was told it never was
        m = chat.send("status?", "user")
        chat.ack(m["id"], "ses_root", "now")
        chat.reply("two tasks run", to=["user"], opencode_session="ses_root")
        req = {"id": "0123456789abcdef", "ts": store.now(), "thread": None, "session": "ses_root", "pid": 4242, "by": "user"}
        chat._requests(lambda reqs: [*reqs, req])
        chat._requests(lambda reqs: [])                                         # its asker gave up: `asked`
        self.assertEqual(chat.interrupt_answered(req["id"], "stopped", None, [m["id"]])["verdict"], "stopped")
        self.assertEqual([r["text"] for r in store.read_jsonl_tail(chat.chat_dir() / "messages.jsonl", 1 << 16)
                          if r.get("from") == "claude"], ["two tasks run"])

    def test_a_second_answer_with_debts_the_first_lacked_replies_to_those(self):
        tid = self.live("s-app", self.app)
        a, b = self.taken(tid), self.taken(tid, "and this")
        self.host("stopped", [], to=[a])
        self.post({"thread": tid})
        rid = store.read_json(chat.chat_dir() / chat.INTERRUPT_FILE, None)["asked"][0]["id"]
        run_wb("chat", "interrupt", rid, "stopped", "--to", a, "--to", b)
        self.assertEqual([r["re"] for r in self.said(tid)], [[a], [b]])         # a once, b now

    def test_by_project_the_conversation_holding_the_callers_message_is_stopped_not_the_newest(self):
        # its second review: a row in the user's own conversation there made it the newest, and
        # the commander's Stop aborted the user's turn while its own ran on; its third: a message
        # handed into a turn already running (`into`) holds it too
        chat.agent_add("emacs-os-commander")
        for n, how in enumerate(("now", "into")):
            with self.subTest(how=how):
                mine = self.live(f"s-{how}", self.app)
                m = chat.send("refactor it", "emacs-os-commander", thread=mine, role="agent")
                chat.ack(m["id"], f"key-{how}", how, mine)
                users = self.live(f"u-{how}", self.app)
                with mock.patch.object(store, "now", lambda: time.time() + 5 + 10 * n):
                    chat.send("done", "claude", thread=users)                   # the user's is newer
                self.assertEqual(chat.interrupt_target(self.app, name="emacs-os-commander",
                                                       rec=chat.agent_tokens()["emacs-os-commander"])["thread"], mine)
                self.assertEqual(chat.interrupt_target(self.app)["thread"], users)  # the user's own: the newest
                chat.turn_ended([m["id"]], by=f"key-{how}")

    def test_an_idle_conversation_answers_that_nothing_was_running_and_nothing_is_replied(self):
        tid = self.live("s-app", self.app)
        self.taken(tid)                                                         # its turn ended as the request came
        self.host("idle", [], to=[])
        self.assertEqual(self.post({"thread": tid}), (200, {"stopped": False, "answered": True, "thread": tid}))
        self.assertFalse(self.said(tid))

    def test_a_host_that_never_answers_reads_as_not_answered_once_the_wait_ends_and_its_request_goes(self):
        tid = self.live("s-app", self.app)
        with mock.patch.object(chat, "INTERRUPT_WAIT", 0.2):
            self.assertEqual(self.post({"thread": tid}), (200, {"stopped": False, "answered": False, "thread": tid}))
        self.assertEqual(self.requests(), [])                                   # no later host acts on it

    def test_an_unknown_closed_or_gone_conversation_or_a_project_with_none_is_404_no_thread(self):
        code, got = self.post({"thread": "claude:nobody"})
        self.assertEqual((code, got["code"]), (404, "no_thread"))
        gone = chat.thread_register("claude", "s-gone", self.proc(), cwd=self.app)[0]  # no `wb events`: not live
        code, got = self.post({"thread": gone})
        self.assertEqual((code, got["code"]), (404, "no_thread"))
        code, got = self.post({"repo": self.lib})
        self.assertEqual((code, got["code"]), (404, "no_thread"))
        code, got = self.post({})                                               # nobody listens
        self.assertEqual((code, got["code"]), (404, "no_thread"))
        self.assertEqual(self.post({"repo": self.app, "thread": "claude:x"})[0], 400)
        self.assertEqual(self.post({"text": "stop"})[0], 400)

    def test_with_nothing_named_the_listeners_live_conversation_is_stopped_never_one_it_ran_before(self):
        # its review: an in-process /resume left the process's older conversation first on the roster
        claude, events = self.proc(), self.proc()
        old = chat.thread_register("claude", "s-old", claude, events=events, cwd=self.app)[0]
        other = self.proc()
        new = chat.thread_register("claude", "s-new", other, events=self.proc(), cwd=self.app)[0]
        chat.thread_register("claude", "s-new", claude, events=events, cwd=self.app)   # resumed in the first process
        store.write_json(chat.chat_dir() / "listener.json", {"session": "key-1", "pid": events, "parent": claude,
                                                             "cwd": self.app, "ts": store.now()})
        self.assertEqual(chat.interrupt_target(), {"thread": new, "session": None})
        self.assertNotEqual(old, new)

    def test_an_agent_stops_only_a_conversation_it_may_send_to(self):
        tid = self.live("s-app", self.app)
        code, got = self.post({"thread": tid}, chat.agent_add("hermes"))
        self.assertEqual((code, got["code"]), (403, "not_yours"))
        code, got = self.post({"repo": self.app}, chat.agent_add("scoped", repos=[self.lib]))
        self.assertEqual((code, got["code"]), (403, "out_of_scope"))

    def test_a_stop_as_the_tmux_host_boots_answers_what_its_pane_took_and_what_still_waited(self):
        # its tenth review: the row for what the pane took made the waiting batch read as answered
        tid = self.live("s-app", self.app)
        store.write_json(headless.thread_dir(tid) / "turn.json",
                         {"pid": self.proc(), "host": "tmux", "ts": store.now() - 1})
        took = self.taken(tid)
        waits = chat.send("and the docs", "zed", thread=tid, role="agent")["id"]
        with mock.patch.object(headless, "STOP_GRACE", 0.2), \
                mock.patch.object(headless, "_end_starting", return_value=False), \
                mock.patch.object(headless, "_hand_off"):
            self.assertTrue(headless.kill(tid, why="interrupted", said=chat.INTERRUPTED, before=store.now()))
        self.assertEqual(sorted(i for r in self.said(tid) for i in r["re"]), sorted([took, waits]))
        self.assertTrue(chat.wait_state(waits, "zed")["done"])

    def test_a_stop_of_a_carry_on_turn_leaves_what_came_during_it_to_the_next_turn(self):
        # its eleventh review: a carry-on turn took an empty batch, and a message sent during it
        # was answered as stopped and never run
        tid = self.live("s-app", self.app)
        store.write_json(headless.thread_dir(tid) / "turn.json",
                         {"pid": self.proc(), "ts": store.now() - 5, "ids": [], "turn_ts": store.now() - 5})
        late = chat.send("and the docs", "zed", thread=tid, role="agent")["id"]
        with mock.patch.object(headless, "STOP_GRACE", 0.2), mock.patch.object(headless, "_hand_off"), \
                mock.patch.object(headless, "start"):
            self.assertTrue(headless.kill(tid, why="interrupted", said=chat.INTERRUPTED, before=store.now()))
        self.assertNotIn(late, [i for r in self.said(tid) for i in r.get("re") or []])
        self.assertNotIn(late, chat.newest_receipts())                          # still the next turn's

    def test_a_dispatching_tokens_missing_project_never_stops_the_users_home_kept_in_git(self):
        # its twelfth review: named_repo climbed from ~/repos/newproj to ~, and the user's
        # conversation there was stopped
        home = Path(self.tmp.name) / "home"
        (home / "repos").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(home)], check=True)
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            self.live("s-home", str(home))
            chat.agent_add("hermes", dispatch="claude", new_under=["~/repos"])
            rec = chat.agent_tokens()["hermes"]
            for repo in ("~/repos/newproj", str(home / "notes")):
                with self.subTest(repo=repo), self.assertRaises(chat.RouteRefused) as got:
                    chat.interrupt_target(repo, name="hermes", rec=rec)
                self.assertEqual(got.exception.code, "no_thread")

    def test_an_agent_never_stops_another_tokens_conversation_wb_runs_live_in_tmux(self):
        # its eighth review: hosted by the Claude Code wb started in tmux, it counted as a terminal's
        tid = self.live("s-app", self.app)
        rec = chat.agent_tokens().get("hermes") or (chat.agent_add("hermes") and chat.agent_tokens()["hermes"])
        self.assertEqual(chat.interrupt_target(self.app, name="hermes", rec=rec)["thread"], tid)  # a terminal's
        with mock.patch.object(headless, "tmux_hosted", lambda t: "wb-1" if t and t.get("thread") == tid else ""):
            with self.assertRaises(chat.RouteRefused) as got:
                chat.interrupt_target(self.app, name="hermes", rec=rec)
            self.assertEqual(got.exception.code, "no_thread")
            self.assertEqual(chat.interrupt_target(self.app)["thread"], tid)    # the user's still

    def test_an_agent_never_reaches_another_tokens_tmux_conversation_through_the_listener(self):
        # its ninth review: the listener paths, {} and a project's fallback, skipped the tmux rule
        claude, events = self.proc(), self.proc()
        tid = chat.thread_register("claude", "s-x", claude, events=events, cwd=self.app)[0]
        store.write_json(chat.chat_dir() / "listener.json", {"session": "key-x", "pid": events, "parent": claude,
                                                             "cwd": self.app, "ts": store.now()})
        chat.agent_add("hermes")
        rec = chat.agent_tokens()["hermes"]
        with mock.patch.object(headless, "tmux_hosted", lambda t: "wb-1" if t and t.get("thread") == tid else ""):
            for repo in (None, self.app):
                with self.subTest(repo=repo), self.assertRaises(chat.RouteRefused) as got:
                    chat.interrupt_target(repo, name="hermes", rec=rec)
                self.assertEqual(got.exception.code, "no_thread")
            self.assertEqual(chat.interrupt_target()["thread"], tid)            # the user's still

    def test_by_project_the_callers_conversation_holding_its_message_unread_yet_comes_first(self):
        # its ninth review: no receipt yet (a headless batch, a tmux host booting), and the user's
        # newer row picked the user's conversation
        chat.agent_add("emacs-os-commander")
        mine = self.live("s-1", self.app)
        chat.send("refactor it", "emacs-os-commander", thread=mine, role="agent")  # no ack
        users = self.live("s-2", self.app)
        with mock.patch.object(store, "now", lambda: time.time() + 5):
            chat.send("done", "claude", thread=users)
        self.assertEqual(chat.interrupt_target(self.app, name="emacs-os-commander",
                                               rec=chat.agent_tokens()["emacs-os-commander"])["thread"], mine)

    def test_a_stop_as_wbs_tmux_host_boots_answers_what_waited_and_never_runs_it(self):
        # its ninth review: the batch had no receipt yet, so it was stopped, then run anyway
        tid = self.live("s-app", self.app)
        early = chat.send("fix the parser", "hermes", thread=tid, role="agent")["id"]
        store.write_json(headless.thread_dir(tid) / "turn.json",
                         {"pid": self.proc(), "host": "tmux", "ts": store.now()})
        cut = store.now()
        with mock.patch.object(store, "now", lambda: cut + 1):
            late = chat.send("and the docs", "hermes", thread=tid, role="agent")["id"]
        with mock.patch.object(headless, "STOP_GRACE", 0.2), \
                mock.patch.object(headless, "_end_starting", return_value=False), \
                mock.patch.object(headless, "_hand_off"):
            self.assertTrue(headless.kill(tid, why="interrupted", said=chat.INTERRUPTED, before=cut))
        self.assertEqual([(r["re"], r.get("auto")) for r in self.said(tid)], [([early], True)])
        self.assertEqual(chat.newest_receipts()[early]["how"], "now")           # taken: no turn runs it
        self.assertNotIn(late, chat.newest_receipts())                          # the next turn's

    def test_a_stop_as_the_tmux_host_boots_after_a_carry_on_turn_still_answers_what_waited(self):
        # its fourteenth review: the carry-on turn's row (after the driver's spawn `ts`) read as the
        # batch's own end, so the batch was acked as taken and never answered or run
        tid = self.live("s-app", self.app)
        spawn = store.now()
        store.append_jsonl(headless.thread_dir(tid) / "turns.jsonl", {"ts": spawn + 0.5, "ids": [], "outcome": "ran"})
        mid = chat.send("fix the parser", "hermes", thread=tid, role="agent")["id"]
        store.write_json(headless.thread_dir(tid) / "turn.json", {"pid": self.proc(), "host": "tmux", "ts": spawn})
        with mock.patch.object(headless, "STOP_GRACE", 0.2), \
                mock.patch.object(headless, "_end_starting", return_value=False), \
                mock.patch.object(headless, "_hand_off"):
            self.assertIs(headless.kill(tid, why="interrupted", said=chat.INTERRUPTED, before=store.now() + 1), True)
        self.assertEqual([(r["re"], r.get("auto")) for r in self.said(tid)], [([mid], True)])
        self.assertTrue(chat.wait_state(mid, "hermes")["done"])

    def test_a_stop_as_wbs_tmux_host_finishes_booting_is_asked_of_that_host_never_answered_idle(self):
        # its fourteenth review: kill found turn.json gone (the pane's Claude Code had registered),
        # and the API said nothing was stopped while the pane's turn ran on
        tid = self.live("s-app", self.app)
        took = []
        seen = []
        self.host("stopped", seen)
        with mock.patch.object(chat, "dispatched", lambda t: bool(t) and t.get("thread") == tid and not took), \
                mock.patch.object(headless, "kill", lambda *a, **k: took.append(1) or False):
            self.assertEqual(self.post({"thread": tid}), (200, {"stopped": True, "answered": True, "thread": tid}))
        self.assertEqual(took, [1])
        self.assertEqual([r["thread"] for r in seen], [tid])                     # its host asked

    def test_an_opencode_conversation_no_tui_shows_is_still_stopped_by_its_server(self):
        # its fifteenth review: its turn ran on in the server after the TUI moved to another
        # session, not "live" (no TUI shows it), and a Stop of it was 404
        tid = chat.thread_register("opencode", "ses_bg", self.proc(), cwd=self.app)[0]
        self.assertFalse(next(t for t in chat.threads() if t["thread"] == tid).get("live"))
        self.assertEqual(chat.interrupt_target(thread=tid)["thread"], tid)
        self.assertEqual(chat.interrupt_target(repo=self.app)["thread"], tid)
        seen = []
        self.host("stopped", seen)
        self.assertEqual(self.post({"thread": tid}), (200, {"stopped": True, "answered": True, "thread": tid}))
        self.assertEqual([r["thread"] for r in seen], [tid])

    def test_a_stop_by_project_takes_the_live_conversation_over_a_newer_one_no_tui_shows(self):
        # its sixteenth review: the background session's newer row won, and the turn the user
        # watched ran on while an idle session was asked to stop
        live = self.live("s-app", self.app)
        bg = chat.thread_register("opencode", "ses_bg", self.proc(), cwd=self.app)[0]
        idx = chat._offsets()
        by = {t["thread"]: t for t in chat.threads()}
        self.assertGreater(chat._active_at(by[bg], idx), chat._active_at(by[live], idx))
        self.assertEqual(chat.interrupt_target(repo=self.app)["thread"], live)

    def test_a_message_waiting_for_a_session_no_tui_shows_never_draws_the_stop_from_the_live_turn(self):
        # its seventeenth review: the user's message to the background session waited for a TUI
        # (no receipt), counted as held, and the Stop went there while the live turn ran on;
        # once that session's running turn took one, it is the one
        live = self.live("s-app", self.app)
        bg = chat.thread_register("opencode", "ses_bg", self.proc(), cwd=self.app)[0]
        chat.send("and the tests?", "user", thread=bg)
        self.assertEqual(chat.interrupt_target(repo=self.app)["thread"], live)
        self.taken(bg, frm="user")
        self.assertEqual(chat.interrupt_target(repo=self.app)["thread"], bg)

    def test_an_agents_stop_by_project_never_reaches_a_session_its_sends_cant(self):
        # its sixteenth review: `_stoppable` let an agent's {repo} stop the user's background
        # OpenCode session, which route() never sends it to
        bg = chat.thread_register("opencode", "ses_bg", self.proc(), cwd=self.app)[0]
        chat.agent_add("hermes")
        rec = chat.agent_tokens()["hermes"]
        self.assertEqual(chat.interrupt_target(repo=self.app)["thread"], bg)        # the user's
        with self.assertRaises(chat.RouteRefused) as got:
            chat.interrupt_target(self.app, name="hermes", rec=rec)
        self.assertEqual(got.exception.code, "no_thread")

    def test_a_headless_conversation_wb_runs_is_ended_by_wb_with_the_interrupted_reply(self):
        tid = self.live("s-app", self.app)
        with mock.patch.object(chat, "dispatched", lambda t: bool(t) and t.get("thread") == tid), \
                mock.patch.object(headless, "kill", return_value=True) as kill:
            self.assertEqual(self.post({"thread": tid}), (200, {"stopped": True, "answered": True, "thread": tid}))
        kill.assert_called_once_with(tid, why="interrupted", said=chat.INTERRUPTED, before=mock.ANY)
        self.assertEqual(self.requests(), [])                                   # no host asked

    def test_a_headless_turn_that_had_answered_as_the_stop_came_reads_answered_never_stopped(self):
        # the thirteenth review (2026-12-05): kill replayed the journaled `end` (the real answer)
        # and still said True, so the API told the client a turn was cut that had answered
        tid = self.live("s-app", self.app)
        d = headless.thread_dir(tid)
        d.mkdir(parents=True, exist_ok=True)
        def wrote_its_row(t, end):
            store.append_jsonl(d / "turns.jsonl", {"ts": store.now(), "ids": [], "outcome": "ran"})
        for end, want in (({"row": {}}, "answered"), (None, True)):
            with self.subTest(end=end):
                (d / "turns.jsonl").unlink(missing_ok=True)
                store.write_json(d / "turn.json", {"pid": os.getpid(), "ts": store.now() - 5,
                                                   "turn_ts": store.now() - 5, **({"end": end} if end else {})})
                with mock.patch.object(headless, "_live", return_value=True), \
                        mock.patch.object(chat, "_alive", return_value=False), \
                        mock.patch.object(headless, "_end", wrote_its_row), \
                        mock.patch.object(headless, "start"):
                    self.assertEqual(headless.kill(tid, why="interrupted", said=chat.INTERRUPTED,
                                                   before=store.now()), want)
        with mock.patch.object(chat, "dispatched", lambda t: bool(t) and t.get("thread") == tid), \
                mock.patch.object(headless, "kill", return_value="answered"):
            self.assertEqual(self.post({"thread": tid}), (200, {"stopped": False, "answered": True, "thread": tid}))

    def test_wbs_own_turn_is_ended_by_wb_even_while_a_terminal_shows_the_conversation(self):
        # its third review: a TUI watching (or an attach's window) made it live, not dispatched,
        # and the request went to a host that runs no turn of it
        tid = self.live("s-app", self.app)
        with mock.patch.object(headless, "running", lambda t: t == tid), \
                mock.patch.object(headless, "kill", return_value=True) as kill:
            self.assertEqual(self.post({"thread": tid})[1]["stopped"], True)
        kill.assert_called_once_with(tid, why="interrupted", said=chat.INTERRUPTED, before=mock.ANY)

    def test_a_hosts_second_answer_or_one_to_no_live_request_replies_nothing_more(self):
        tid = self.live("s-app", self.app)
        mid = self.taken(tid)
        rid = []
        def host():
            end = time.monotonic() + 10
            while time.monotonic() < end and not (reqs := self.requests()):
                time.sleep(0.02)
            rid.append(reqs[0]["id"])
            self.assertEqual(run_wb("chat", "interrupt", rid[0], "stopped", "--to", mid, "--thread", tid).strip(), "ok")
            self.assertEqual(run_wb("chat", "interrupt", rid[0], "idle").strip(), "ok")  # the first answer stands
        th = threading.Thread(target=host, daemon=True)
        th.start()
        self.post({"thread": tid})
        th.join(10)
        self.assertEqual([r["re"] for r in self.said(tid)], [[mid]])
        self.assertEqual([r["verdict"] for r in store.read_jsonl_tail(chat.chat_dir() / chat.INTERRUPTS, 1 << 16)],
                         ["stopped"])
        self.assertIn("no interrupt asked now", fails("chat", "interrupt", "0123456789abcdef", "stopped"))
        self.assertIn("stopped|idle", fails("chat", "interrupt", rid[0], "maybe"))

    def test_wb_chat_interrupt_stops_the_named_conversation_and_says_so_never_its_own(self):
        tid = self.live("s-app", self.app)
        self.host("stopped", [])
        self.assertEqual(run_wb("chat", "interrupt", "--thread", tid).strip(), f"{tid}: stopped")
        self.assertIn("no conversation listens now", fails("chat", "interrupt"))
        with mock.patch.dict(os.environ, {"WB_TASK": "t1"}):
            self.assertIn("an agent stops no conversation", fails("chat", "interrupt", "--thread", tid))
        own = {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "s-app", "CLAUDE_PID": str(chat.thread_record(tid)["pid"])}
        with mock.patch.dict(os.environ, own):                                  # its own Bash: the very turn running it
            self.assertIn("this conversation's own turn", fails("chat", "interrupt", "--thread", tid))


if __name__ == "__main__":
    unittest.main()
