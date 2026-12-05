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

    def test_claude_codes_refusal_at_its_limit_is_read_as_usage_limit_with_its_reset(self):
        evs = [{"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": 1800003000}},
               {"type": "assistant", "error": "rate_limit", "message": {}}]
        self.assertEqual(headless._claude_error(evs), {"error": "usage_limit", "resets_at": 1800003000.0})
        self.assertEqual(headless._claude_error(evs[:1]), {"error": "usage_limit", "resets_at": 1800003000.0})  # the event alone
        self.assertEqual(headless._claude_error([{"type": "assistant", "error": "overloaded"}]), {"error": "overloaded"})
        self.assertEqual(headless._claude_error([{"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}},
                                                 {"type": "assistant", "error": "rate_limit"}]), {"error": "rate_limit"})


if __name__ == "__main__":
    unittest.main()
