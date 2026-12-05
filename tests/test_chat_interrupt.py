"""wb chat interrupt (2026-12-05): POST /api/interrupt and `wb chat interrupt` stop the turn a
conversation runs. wb writes one request (chat/interrupt.json) that the conversation's host carries
out natively (the mod's `$.turn.abort`, the OpenCode plugin's `session.interrupt`) and answers with
`wb chat interrupt <id> stopped|idle`; a headless conversation wb runs is ended by headless.kill.
A stopped turn's messages get chat.INTERRUPTED, so none stays owed. The Emacs commander's C-c C-c
reads `{stopped}`, and an unknown conversation's 404 `no_thread`, never the bare `not_found` it
takes for a Workbench with no interrupt."""
import http.client
import json
import os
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

    def host(self, verdict, seen: list):
        """The conversation's host: answers the first request it sees with ``verdict``."""
        def run():
            end = time.monotonic() + 10
            while time.monotonic() < end:
                req = store.read_json(chat.chat_dir() / chat.INTERRUPT_FILE, None)
                if isinstance(req, dict):
                    seen.append(req)
                    chat.interrupt_answered(req["id"], verdict, req.get("thread"))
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

    def test_the_commanders_request_by_project_stops_that_conversations_turn_and_answers_its_message(self):
        tid = self.live("s-app", self.app)
        mid = self.taken(tid)
        seen = []
        self.host("stopped", seen)
        code, got = self.post({"repo": self.app + "/"}, chat.agent_add("emacs-os-commander"))
        self.assertEqual((code, got), (200, {"stopped": True, "answered": True, "thread": tid}))
        self.assertEqual((seen[0]["thread"], seen[0]["ids"], seen[0]["by"]), (tid, [mid], "emacs-os-commander"))
        said = [r for r in chat.thread_rows(tid, 100) if r.get("from") == "claude"]
        self.assertEqual([(r["text"], r["re"], r.get("auto")) for r in said], [(chat.INTERRUPTED, [mid], True)])

    def test_a_message_an_earlier_silent_turn_left_owed_is_answered_as_interrupted_too_never_one_queued_behind(self):
        # the hosts drop every debt of the turn they stop (the OpenCode plugin's review, 2026-12-05):
        # one an earlier turn ended without answering would have gone unanswered for good
        tid = self.live("s-app", self.app)
        old = self.taken(tid, "earlier question")
        chat.turn_ended([old], by="key-1", thread=tid)                          # that turn said nothing
        new = self.taken(tid)
        later = chat.send("and then this", "hermes", thread=tid, role="agent")
        chat.ack(later["id"], "key-1", "queued", tid)                           # behind the turn: the next one's
        seen = []
        self.host("stopped", seen)
        self.post({"thread": tid})
        self.assertEqual(sorted(seen[0]["ids"]), sorted([old, new]))
        said = [r for r in chat.thread_rows(tid, 100) if r.get("from") == "claude"]
        self.assertEqual(sorted(said[0]["re"]), sorted([old, new]))

    def test_an_idle_conversation_answers_that_nothing_was_running_and_nothing_is_replied(self):
        tid = self.live("s-app", self.app)
        self.taken(tid)                                                         # its turn ended as the request came
        self.host("idle", [])
        self.assertEqual(self.post({"thread": tid}), (200, {"stopped": False, "answered": True, "thread": tid}))
        self.assertFalse([r for r in chat.thread_rows(tid, 100) if r.get("from") == "claude"])

    def test_a_host_that_never_answers_reads_as_not_answered_once_the_wait_ends(self):
        tid = self.live("s-app", self.app)
        with mock.patch.object(chat, "INTERRUPT_WAIT", 0.2):
            self.assertEqual(self.post({"thread": tid}), (200, {"stopped": False, "answered": False, "thread": tid}))

    def test_an_unknown_conversation_or_a_project_with_none_is_404_no_thread_never_the_bare_not_found(self):
        code, got = self.post({"thread": "claude:nobody"})
        self.assertEqual((code, got["code"]), (404, "no_thread"))
        code, got = self.post({"repo": self.lib})
        self.assertEqual((code, got["code"]), (404, "no_thread"))
        code, got = self.post({})                                               # nobody listens
        self.assertEqual((code, got["code"]), (404, "no_thread"))
        self.assertEqual(self.post({"repo": self.app, "thread": "claude:x"})[0], 400)
        self.assertEqual(self.post({"text": "stop"})[0], 400)

    def test_an_agent_stops_only_a_conversation_it_may_send_to(self):
        tid = self.live("s-app", self.app)
        code, got = self.post({"thread": tid}, chat.agent_add("hermes"))
        self.assertEqual((code, got["code"]), (403, "not_yours"))
        code, got = self.post({"repo": self.app}, chat.agent_add("scoped", repos=[self.lib]))
        self.assertEqual((code, got["code"]), (403, "out_of_scope"))

    def test_a_headless_conversation_wb_runs_is_ended_by_wb_with_the_interrupted_reply(self):
        tid = self.live("s-app", self.app)
        with mock.patch.object(chat, "dispatched", lambda t: bool(t) and t.get("thread") == tid), \
                mock.patch.object(headless, "kill", return_value=True) as kill:
            self.assertEqual(self.post({"thread": tid}), (200, {"stopped": True, "answered": True, "thread": tid}))
        kill.assert_called_once_with(tid, why="interrupted", said=chat.INTERRUPTED)
        self.assertIsNone(store.read_json(chat.chat_dir() / chat.INTERRUPT_FILE, None))  # no host asked

    def test_a_hosts_second_answer_or_one_to_no_request_replies_nothing_more(self):
        tid = self.live("s-app", self.app)
        mid = self.taken(tid)
        self.host("stopped", [])
        self.post({"thread": tid})
        rid = store.read_json(chat.chat_dir() / chat.INTERRUPT_FILE, None)["id"]
        self.assertEqual(run_wb("chat", "interrupt", rid, "stopped", "--thread", tid).strip(), "ok")
        self.assertEqual(len([r for r in chat.thread_rows(tid, 100) if mid in (r.get("re") or [])]), 1)
        self.assertEqual(run_wb("chat", "interrupt", rid, "idle").strip(), "ok")    # the first answer stands
        self.assertEqual([r["verdict"] for r in store.read_jsonl_tail(chat.chat_dir() / chat.INTERRUPTS, 1 << 16)],
                         ["stopped"])
        self.assertIn("no interrupt asked now", fails("chat", "interrupt", "0123456789abcdef", "stopped"))
        self.assertIn("stopped|idle", fails("chat", "interrupt", rid, "maybe"))

    def test_wb_chat_interrupt_stops_the_named_conversation_and_says_so(self):
        tid = self.live("s-app", self.app)
        self.host("stopped", [])
        self.assertEqual(run_wb("chat", "interrupt", "--thread", tid).strip(), f"{tid}: stopped")
        self.assertIn("no conversation listens now", fails("chat", "interrupt"))
        with mock.patch.dict(os.environ, {"WB_TASK": "t1"}):
            self.assertIn("an agent stops no conversation", fails("chat", "interrupt", "--thread", tid))


if __name__ == "__main__":
    unittest.main()
