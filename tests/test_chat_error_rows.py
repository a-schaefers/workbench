"""A turn that failed tells its senders (2026-12-05): `wb chat reply --error CODE --text LINE
[--resets-at S] [--retry auto|manual] --to ID…`, the hosts' error row (`kind: "error"`). Claude
Code's 5-hour limit ended four turns holding an agent's messages and nothing was posted: every
client waited for good. The row ends a wait (`done`); `manual` settles the message, `auto` keeps it
owed for the real answer the host posts once it runs it again. OpenCode's errors in the same words
(headless.opencode_error, the plugin's errorCode)."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # run as a script too

from workbench import chat, headless  # noqa: E402
from tests.test_chat_route import Served  # noqa: E402
from tests.test_workbench import run_wb  # noqa: E402


class ErrorRows(Served):

    def agent_message(self, text="status?") -> tuple[str, str]:
        """An agent's message taken by a live conversation in the app: (its id, the thread)."""
        tid = self.live("s-app", self.app)
        code, got = self.send({"text": text, "repo": self.app}, chat.agent_add("hermes", repos=[self.app]))
        self.assertEqual(code, 200)
        mid = got["message"]["id"]
        chat.ack(mid, "s-app", "now", tid)
        return mid, tid

    def test_a_failed_turns_error_row_ends_the_agents_wait_and_settles_the_message(self):
        mid, tid = self.agent_message()
        self.assertEqual([o["id"] for o in chat.owed_list(tid)], [mid])
        out = run_wb("chat", "reply", "--error", "usage_limit", "--text", "You've hit your 5-hour limit\n  · resets 3:10pm",
                     "--resets-at", "1800003000", "--to", mid, "--thread", tid)
        self.assertEqual(out.strip(), f"error sent to the web chat: {mid}")
        said = chat.wait_state(mid, "hermes")
        row = said["replies"][-1]
        # one line, the host's own words; to the agent alone, as a turn's answer is addressed
        self.assertEqual((said["done"], row["kind"], row["code"], row["retry"], row["resets_at"], row["text"], row["to"], row["re"]),
                         (True, "error", "usage_limit", "manual", 1800003000.0,
                          "You've hit your 5-hour limit · resets 3:10pm", ["hermes"], [mid]))
        self.assertTrue(row["auto"])                                              # a host's post: never a turn's answer
        self.assertEqual(chat.owed_list(tid), [])

    def test_a_retried_error_ends_the_wait_but_keeps_the_message_owed_for_its_real_answer(self):
        mid, tid = self.agent_message()
        run_wb("chat", "reply", "--error", "overloaded", "--text", "Overloaded", "--retry", "auto", "--to", mid, "--thread", tid)
        self.assertTrue(chat.wait_state(mid, "hermes")["done"])
        self.assertEqual([o["id"] for o in chat.owed_list(tid)], [mid])            # the host runs it again
        self.assertEqual(chat.owed([mid], "ses-x"), [mid])                         # OpenCode's --if-owed: still owed
        run_wb("chat", "reply", "--turn-answer", "--text", "Done.", "--to", mid, "--thread", tid)  # its second reply, taken
        self.assertEqual([r["text"] for r in chat.wait_state(mid, "hermes")["replies"]], ["Overloaded", "Done."])
        self.assertEqual(chat.owed_list(tid), [])

    def test_an_error_row_names_its_messages_and_takes_the_hosts_word_one_line_and_a_retry_it_knows(self):
        mid, tid = self.agent_message()
        for argv in (["--error", "rate_limit", "--text", "x"],                     # no message named
                     ["--error", "Rate Limit!", "--text", "x", "--to", mid],
                     ["--error", "rate_limit", "--text", "x", "--to", mid, "--resets-at", "-5"],
                     ["--retry", "auto", "--text", "x", "--to", mid]):             # --retry without --error
            with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
                run_wb("chat", "reply", *argv)
        row = chat.failed_reply("x" * 900, [mid], "unknown", thread=tid)
        self.assertEqual(len(row["text"]), chat.ERROR_TEXT_MAX)
        self.assertNotIn("resets_at", row)

    def test_opencodes_errors_read_in_claude_codes_words(self):
        said = headless.opencode_error
        self.assertEqual([said({"name": "APIError", "data": {"message": "Too many requests", "statusCode": 429}}),
                          said({"name": "APIError", "data": {"message": "You exceeded your current quota", "statusCode": 429}}),
                          said({"name": "APIError", "data": {"message": "Overloaded", "statusCode": 529}}),
                          said({"name": "APIError", "data": {"message": "bad gateway", "statusCode": 502}}),
                          said({"name": "ProviderAuthError", "data": {"providerID": "p", "message": "no key"}}),
                          said({"name": "APIError", "data": {"statusCode": 402}}),
                          said({"name": "MessageOutputLengthError", "data": {}}),
                          said("something else")],
                         ["rate_limit", "usage_limit", "overloaded", "server_error", "authentication_failed",
                          "billing_error", "max_output_tokens", "unknown"])

    def test_opencode_24s_typed_errors_read_in_claude_codes_words_with_the_retry_as_a_reset(self):
        # the batch's first review, 2026-12-05: 2.4 sends {type, message, status?, retryAfterMs?},
        # never 1.x's name and data.statusCode, so nearly every 2.4 failure read `unknown`
        said = headless.opencode_error
        self.assertEqual([said({"type": "provider.rate-limit", "message": "slow down"}),
                          said({"type": "provider.rate-limit", "message": "You exceeded your current quota", "status": 429}),
                          said({"type": "provider.quota", "status": 400, "message": "Your credit balance is too low"}),
                          said({"type": "provider.free-limit", "message": "x"}),
                          said({"type": "provider.auth", "message": "no key"}),
                          said({"type": "output-limit", "message": "x"}),
                          said({"type": "provider.internal", "status": 500, "message": "x"}),
                          said({"type": "provider.internal", "status": 529, "message": "x"}),
                          said({"type": "provider.invalid-request", "status": 400, "message": "x"}),
                          said({"type": "provider.no-route", "message": "x"}),
                          said({"type": "unknown", "message": "boom"})],
                         ["rate_limit", "usage_limit", "billing_error", "usage_limit", "authentication_failed",
                          "max_output_tokens", "server_error", "overloaded", "invalid_request", "model_not_found", "unknown"])
        with mock.patch.object(headless.store, "now", lambda: 1_800_000_000.0):
            self.assertEqual(headless.opencode_failure({"type": "provider.rate-limit", "message": "x", "retryAfterMs": 30_000}),
                             {"error": "rate_limit", "resets_at": 1_800_000_030.0})
        self.assertEqual(headless.opencode_failure({"type": "provider.internal", "retryAfterMs": 5}), {"error": "server_error"})

    def test_a_failed_turn_on_opencodes_service_carries_its_error_code_and_reset(self):
        # the batch's first review, 2026-12-05: the code was read only from `opencode run`'s error
        # line, so on the service (the default host) a 429 or a spent quota told the sender `unknown`
        msgs = [{"type": "user", "metadata": {"wb": {}}, "time": {"created": 1000}},
                {"type": "assistant", "time": {"created": 1001}, "tokens": {"input": 5, "output": 1},
                 "error": {"type": "provider.rate-limit", "status": 429, "message": "Too many requests",
                           "retryAfterMs": 60_000}}]
        with mock.patch.object(headless, "_svc", lambda *a, **k: {"data": msgs[::-1]}), \
                mock.patch.object(headless.store, "now", lambda: 1_800_000_000.0):
            row = headless.service_outcome("ses_x", 1000)
        self.assertEqual((row.get("outcome"), row["why"], row["error"], row["resets_at"]),
                         (None, "Too many requests", "rate_limit", 1_800_000_060.0))

    def end(self, mid: str, tid: str, **row) -> dict:
        """headless._end for a turn of thread ``tid`` that took ``mid`` and ended as ``row`` says
        (its outcome, why, error, unattended), as _close journals it: the reply its sender got."""
        began = chat.store.now()
        said = row.pop("said")
        t = {"thread": tid, "session": "s-app", "driver": "opencode"}
        headless._end(t, {"row": {"ts": began, "ids": [mid], "driver": "opencode", **row, "end": chat.store.now()},
                          "said": said, "answers": [mid], "ended": [mid]})
        return [r for r in chat.wait_state(mid, "hermes")["replies"] if mid in (r.get("re") or [])][-1]

    def test_a_headless_turn_stopped_in_opencode_or_ended_by_an_unanswered_ask_is_no_hosts_error(self):
        # the batch's first review, 2026-12-05: every outcome but `ran` posted an error row `unknown`,
        # an Esc in the attached TUI and wb's own `unattended: fail` among them
        tid = self.live("s-app", self.app)
        tok = chat.agent_add("hermes", repos=[self.app])

        def message(text: str) -> str:
            mid = self.send({"text": text, "repo": self.app}, tok)[1]["message"]["id"]
            chat.ack(mid, "s-app", "now", tid)
            return mid
        for n, row in enumerate(({"outcome": "interrupted", "why": "interrupted in OpenCode",
                                  "said": "Workbench couldn't run the turn: interrupted in OpenCode."},
                                 {"outcome": "error", "why": "an ask nobody answered", "unattended": "fail",
                                  "said": headless.FAIL_REPLY.format(why="an ask nobody answered")})):
            mid = message(f"status {n}?")
            got = self.end(mid, tid, **row)
            self.assertNotIn("kind", got)
            self.assertEqual(got["text"], row["said"])
        mid = message("and now?")                                                # one that failed on its host
        got = self.end(mid, tid, outcome="error", why="Too many requests", error="rate_limit", resets_at=1_800_000_060.0,
                       said="Workbench couldn't run the turn: Too many requests.")
        self.assertEqual((got["kind"], got["code"], got["retry"], got["resets_at"]), ("error", "rate_limit", "manual", 1_800_000_060.0))

    def test_claude_codes_refusal_at_its_limit_is_read_as_usage_limit_with_its_reset(self):
        evs = [{"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": 1800003000}},
               {"type": "assistant", "error": "rate_limit", "message": {}}]
        self.assertEqual(headless._claude_error(evs), {"error": "usage_limit", "resets_at": 1800003000.0})
        self.assertEqual(headless._claude_error(evs[:1]), {"error": "usage_limit", "resets_at": 1800003000.0})  # the event alone
        self.assertEqual(headless._claude_error([{"type": "assistant", "error": "overloaded"}]), {"error": "overloaded"})
        self.assertEqual(headless._claude_error([{"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}},
                                                 {"type": "assistant", "error": "rate_limit"}]), {"error": "rate_limit"})

    def test_a2a_reads_a_failed_turns_task_as_failed_before_and_after_its_turn_ends(self):
        # the batch's first review, 2026-12-05: A2A read only turn ends, so a failed turn's task said
        # WORKING until that session's next turn (hours behind a usage limit), then COMPLETED with
        # the error line as its reply
        mid, tid = self.agent_message()
        run_wb("chat", "reply", "--error", "usage_limit", "--text", "You've hit your 5-hour limit",
               "--resets-at", "1800003000", "--to", mid, "--thread", tid)
        for ended in (False, True):                                               # before its turn's end and after
            if ended:
                chat.turn_ended([mid], thread=tid)
            task = chat.a2a_task(mid, "hermes")
            self.assertEqual((task["status"]["state"], task["metadata"]["workbench"]["status"],
                              task["status"]["message"]["parts"][0]["text"], task["metadata"]["workbench"]["error"]),
                             ("TASK_STATE_FAILED", "failed", "You've hit your 5-hour limit",
                              {"code": "usage_limit", "retry": "manual", "resets_at": 1800003000.0}))
            self.assertNotIn("artifacts", task)                                   # an error is no reply

    def test_a2a_keeps_a_task_its_host_retries_working_and_completes_it_on_the_real_answer(self):
        # the batch's first review, 2026-12-05: `retry: auto` ends a wait, but the answer is to come
        mid, tid = self.agent_message()
        run_wb("chat", "reply", "--error", "overloaded", "--text", "Overloaded", "--retry", "auto", "--to", mid, "--thread", tid)
        chat.turn_ended([mid], thread=tid)
        task = chat.a2a_task(mid, "hermes")
        self.assertEqual((task["status"]["state"], task["metadata"]["workbench"]["status"]), ("TASK_STATE_WORKING", "retrying"))
        run_wb("chat", "reply", "--turn-answer", "--text", "Done.", "--to", mid, "--thread", tid)  # the host ran it again
        chat.turn_ended([mid], thread=tid)
        task = chat.a2a_task(mid, "hermes")
        self.assertEqual((task["status"]["state"], task["artifacts"][0]["parts"][0]["text"]), ("TASK_STATE_COMPLETED", "Done."))
        self.assertNotIn("error", task["metadata"]["workbench"])


if __name__ == "__main__":
    unittest.main()
