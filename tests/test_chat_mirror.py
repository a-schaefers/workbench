"""The mirror (#1706, 2026-12-03; the threads plan, #1694): with the user's switch on (`wb chat mirror
on`, chat.json `mirror`, off by default), each turn's final answer goes into its conversation, so the
chat shows the conversation and not only what the orchestrator remembered to send. The hosts post it
at the turn's end (`wb chat mirror --text … --after <bytes>`); wb writes nothing when the turn wrote
into its conversation already, replaces anything key-shaped, and keeps the row out of pushes, waits
and agents' views. The hosts' halves: mod/hooks/register.test.tsx's and opencode-plugin/test/
chat.test.ts's #1706 tests; the page's, tests/e2e_chat.mts's mirrored row."""
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # run as a script too

from workbench import chat, headless, keyhole, settings, store  # noqa: E402
from tests.test_workbench import Base, run_wb  # noqa: E402
from tests.test_chat_threads import fails  # noqa: E402

ME = os.getpid()


def said(*argv, env: dict | None = None) -> str:
    """What `wb <argv>` printed, in ``env`` (a host's own call, or a driver's shell)."""
    with mock.patch.dict(os.environ, env or {}):
        return run_wb(*argv).strip()


class Mirror(Base):
    def setUp(self):
        super().setUp()
        os.environ["WB_CHAT_TOKEN"] = str(Path(self.tmp.name) / "chat-token")
        os.environ["WB_CHAT_CONFIG"] = str(Path(self.tmp.name) / "chat.json")  # not the user's
        for k in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_PID", "OPENCODE_SESSION_ID", "AI_AGENT", "AGENT", "WB_TASK"):
            os.environ.pop(k, None)
        chat.chat_dir()

    def rows(self) -> list[dict]:
        return store.read_jsonl(chat.chat_dir() / "messages.jsonl")[0]

    def size(self) -> int:
        p = chat.chat_dir() / "messages.jsonl"
        return p.stat().st_size if p.exists() else 0

    def claude(self, session="s1") -> str:
        """A Claude Code conversation, registered as the mod does: its thread."""
        return chat.thread_register("claude", session, ME, events=ME)[0]

    def opencode(self, session="ses_a") -> str:
        with mock.patch.dict(os.environ, {"OPENCODE_SESSION_ID": session}):
            return chat.thread_register("opencode", session, ME)[0]

    # the hosts' own calls: the mod's carry no session variable, its --thread and --driver; the plugin runs as the session
    def mod_mirror(self, text, after, thread, turn="t1") -> str:
        return said("chat", "mirror", f"--text={text}", "--after", str(after), "--turn", turn, "--driver", "claude",
                    "--thread", thread)

    def plugin_mirror(self, text, after, session, turn="msg_1") -> str:
        return said("chat", "mirror", f"--text={text}", "--after", str(after), "--turn", turn,
                    env={"OPENCODE_SESSION_ID": session})

    def test_the_mirror_is_off_by_default_and_posts_nothing_then(self):
        self.assertFalse(chat.mirror_on())
        tid = self.claude()
        self.assertEqual(self.mod_mirror("All done.", 0, tid), "off")
        self.assertEqual(self.rows(), [])
        self.assertEqual(said("chat", "mirror"), "each turn's answer mirrored into the web chat: off (default)")
        # the hosts learn it from `wb chat url --json`, which says nothing of it while off
        with mock.patch.object(chat, "ensure", lambda port: {"url": "http://localhost:1/#k", "state": "up"}):
            self.assertNotIn("mirror", json.loads(said("chat", "url", "--json")))
            chat.set_mirror(True)
            self.assertIs(json.loads(said("chat", "url", "--json"))["mirror"], True)

    def test_the_switch_is_the_users_kept_in_chat_json_with_its_other_keys_and_refused_in_a_models_shell(self):
        Path(os.environ["WB_CHAT_CONFIG"]).write_text(json.dumps({"theme": "claude-dark"}))
        self.assertEqual(said("chat", "mirror", "on"), "each turn's answer mirrored into the web chat: on")
        self.assertEqual(json.loads(Path(os.environ["WB_CHAT_CONFIG"]).read_text()), {"theme": "claude-dark", "mirror": True})
        for shell in ({"CLAUDECODE": "1"}, {"OPENCODE_SESSION_ID": "ses_x"}, {"WB_TASK": "t"}):
            with self.subTest(shell=shell), mock.patch.dict(os.environ, shell):
                self.assertIn("the user's switch", fails("chat", "mirror", "off"))
        self.assertTrue(chat.mirror_on())
        self.assertIn("wb server mirror [on|off]", fails("chat", "mirror", "maybe"))
        # Settings' Web app row runs it
        self.assertEqual(settings.key_for(["chat", "mirror", "off"]), ("web-mirror", "off"))
        row = {r["key"]: r for r in settings.rows(fresh=True)}["web-mirror"]
        self.assertEqual((row["group"], row["value"], [c["value"] for c in row["choices"]]), ("web", "on", ["off", "on"]))

    def test_a_turn_that_wrote_nothing_into_the_chat_is_mirrored_into_its_own_conversation_for_both_drivers(self):
        chat.set_mirror(True)
        a, b = self.claude("s1"), self.opencode("ses_b")
        at = self.size()
        got = self.mod_mirror("Fixed the parser; tests pass.", at, a, turn="turn-7")
        self.assertRegex(got, r"^mirrored \d+-[0-9a-f]{6}$")
        row = self.rows()[-1]
        self.assertEqual({k: row.get(k) for k in ("from", "text", "mirror", "auto", "to", "turn", "thread", "driver")},
                         {"from": "claude", "text": "Fixed the parser; tests pass.", "mirror": True, "auto": True,
                          "to": ["user"], "turn": "turn-7", "thread": a, "driver": {"tool": "claude"}})
        at = self.size()
        self.assertRegex(self.plugin_mirror("Renamed the flag.", at, "ses_b"), r"^mirrored ")
        row = self.rows()[-1]
        self.assertEqual((row["thread"], row["driver"]["tool"], row["opencode_session"], row["mirror"]),
                         (b, "opencode", "ses_b", True))
        # an agent's shell never posts one
        with mock.patch.dict(os.environ, {"WB_TASK": "t"}):
            self.assertIn("never an agent's", fails("chat", "mirror", "--text=x", "--after", "0"))

    def test_a_turn_that_replied_or_whose_answer_the_host_posted_is_never_mirrored_twice(self):
        chat.set_mirror(True)
        a = self.claude("s1")
        # the turn replied with `wb chat reply` from its own shell
        at = self.size()
        said("chat", "reply", "--text", "Here's the plan.", "--to=user",
             env={"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "s1", "CLAUDE_PID": str(ME)})
        n = len(self.rows())
        self.assertEqual(self.mod_mirror("Here's the plan. (terminal)", at, a), "replied")
        # the host's own answer to an owed web message, posted at the turn's end before the mirror
        at = self.size()
        msg = chat.send("status?", "user")
        said("chat", "reply", "--turn-answer", "--text=Working on it.", f"--to={msg['id']}", "--thread", a)
        self.assertEqual(self.mod_mirror("Working on it.", at, a), "replied")
        # the same turn's mirror again (a retry): once
        at = self.size()
        self.assertRegex(self.mod_mirror("Next step done.", at, a, turn="t9"), r"^mirrored ")
        self.assertEqual(self.mod_mirror("Next step done.", at, a, turn="t9"), "replied")
        self.assertEqual([r["text"] for r in self.rows()[n:] if r.get("from") == "claude"], ["Working on it.", "Next step done."])

    def test_another_conversations_reply_meanwhile_doesnt_keep_this_turns_answer_out(self):
        chat.set_mirror(True)
        a, b = self.claude("s1"), self.opencode("ses_b")
        at = self.size()
        said("chat", "reply", "--text", "B's report.", "--to=user", env={"OPENCODE_SESSION_ID": "ses_b"})
        self.assertEqual(self.rows()[-1]["thread"], b)
        self.assertRegex(self.mod_mirror("A's answer.", at, a), r"^mirrored ")
        # a writer with no conversation can't tell whose a row is: any row of Claude's since keeps it out
        at = self.size()
        said("chat", "reply", "--text", "a terminal's report", "--to=user")
        self.assertEqual(said("chat", "mirror", "--text=x", "--after", str(at)), "replied")

    def test_only_the_answer_goes_with_anything_key_shaped_replaced_and_cut_as_a_turns_answer(self):
        chat.set_mirror(True)
        a = self.claude("s1")
        mine = chat.token()
        sha = "0123456789abcdef0123456789abcdef01234567"
        text = (f"Set OPENAI_API_KEY=sk-proj-abcdefghij0123456789 and the token ghp_{'a' * 36}; "
                f"the chat's key is {mine}; Authorization: Bearer abc.def.ghi; agent wba-{'x' * 43}; "
                f"commit {sha} in session 3f2a9c1e-7b4d-4e8a-9c0f-1a2b3c4d5e6f.")
        self.mod_mirror(text, self.size(), a)
        got = self.rows()[-1]["text"]
        for secret in ("sk-proj-abcdefghij0123456789", "ghp_", mine, "abc.def.ghi", "wba-"):
            self.assertNotIn(secret, got)
        self.assertEqual(got.count(keyhole.REDACTED), 5)
        self.assertIn(sha, got)                                     # a commit hash and a session id stay
        self.assertIn("3f2a9c1e-7b4d-4e8a-9c0f-1a2b3c4d5e6f", got)
        self.mod_mirror("x" * 9000, self.size(), a, turn="t2")
        got = self.rows()[-1]["text"]
        self.assertEqual((len(got), got.endswith(chat.TURN_ANSWER_CUT)), (chat.TURN_ANSWER_MAX, True))

    def test_a_mirrored_answer_is_no_push_no_reply_a_wait_gets_and_in_no_agents_view(self):
        chat.set_mirror(True)
        a = self.claude("s1")
        chat.agent_add("hermes")
        asked = chat.send("what changed?", "hermes", role="agent")
        user = chat.send("and for me?", "user")
        self.mod_mirror("Refactored the router.", self.size(), a)
        row = self.rows()[-1]
        self.assertTrue(row["mirror"])
        self.assertNotIn(row["id"], chat.news(row["ts"] + chat.PUSH_DELAY + 1))
        self.assertNotIn(row["id"], [m["id"] for m in chat.latest()["messages"]])
        self.assertEqual(chat.wait_state(user["id"], "user")["replies"], [])
        self.assertEqual(chat.wait_state(asked["id"], "hermes")["replies"], [])
        self.assertNotIn(row["id"], [m["id"] for m in chat.agent_snapshot("hermes")["messages"]])
        self.assertIn(row["id"], [m["id"] for m in chat.thread()])  # the user's page has it
        # nor does it answer what a headless turn owes (#1710's `_owed`)
        self.assertEqual(headless._owed(a, [user], row["ts"] - 1), [user["id"]])


if __name__ == "__main__":
    unittest.main()
