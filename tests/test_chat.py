"""Antigravity CLI (`agy`) web chat host support (#1978): `wb wait --chat`,
`agy:<conversationId>` thread registration & `#1704` addressed delivery, `wb chat listener
--tool agy` host-PID claim & drop, and `wb chat reply --if-owed --turn-answer`.
"""
import contextlib
import io
import json
import os
import sys
import threading
import time
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workbench import chat, models, store  # noqa: E402
from tests.test_workbench import Base, run_wb  # noqa: E402

ME = os.getpid()


def call_wb(*argv) -> tuple[int, str, str]:
    """Run `run_wb(*argv)` in-process and return `(exit_code, stdout, stderr)`."""
    err = io.StringIO()
    with redirect_stderr(err):
        try:
            return 0, run_wb(*argv), err.getvalue()
        except SystemExit as e:
            return int(e.code) if isinstance(e.code, int) else 1, "", err.getvalue()


class AgyChat(Base):
    def setUp(self):
        super().setUp()
        os.environ["WB_CHAT_TOKEN"] = str(Path(self.tmp.name) / "chat-token")
        os.environ["WB_CHAT_CONFIG"] = str(Path(self.tmp.name) / "chat.json")
        chat.chat_dir()

    def agy_env(self, conv_id: str):
        return mock.patch.dict(os.environ, {
            "ANTIGRAVITY_AGENT": "1",
            "ANTIGRAVITY_CONVERSATION_ID": conv_id,
        })

    def lineage_ctx(self):
        # Inside `unshare --pid --fork --mount-proc`, python3 runs as PID 1 and store._lineage() stops at pid > 1.
        return mock.patch.object(store, "_lineage", return_value=[ME]) if ME == 1 else contextlib.nullcontext()

    def test_wb_wait_chat_wakes_on_addressed_or_listener_message_without_claiming_it(self):
        repo = Path(self.repo)
        # Register conv-1 and conv-2 so both threads are live.
        with self.lineage_ctx():
            with self.agy_env("conv-1"):
                code, out, err = call_wb("chat", "thread", "--driver", "agy", "--session", "conv-1",
                                         "--pid", str(ME), "--cwd", str(repo))
                self.assertEqual(code, 0, err)
                self.assertEqual(out.strip(), "agy:conv-1 open")
            with self.agy_env("conv-2"):
                code, out, err = call_wb("chat", "thread", "--driver", "agy", "--session", "conv-2",
                                         "--pid", str(ME), "--cwd", str(repo))
                self.assertEqual(code, 0, err)
                self.assertEqual(out.strip(), "agy:conv-2 open")

        # Incompatible flag guards.
        code, _, err = call_wb("wait", "some-task", "--chat")
        self.assertEqual(code, 1)
        self.assertIn("go with a bare wb wait", err)
        code, _, err = call_wb("wait", "--backlog", "nightly", "--chat")
        self.assertEqual(code, 1)
        self.assertIn("cannot be combined", err)

        # (a) Addressed user message to agy:conv-1 wakes conv-1 without claiming or altering open.json.
        m_user = chat.send("hello from phone", "user", thread="agy:conv-1")
        open_path = chat.chat_dir() / "open.json"
        open_before = open_path.read_bytes()

        with self.agy_env("conv-1"):
            code, out, err = call_wb("wait", "--chat", "--timeout", "1")
            self.assertEqual(code, 0, err)
            self.assertEqual(out.strip(), f"[chat] {m_user['id']} user")

        # Byte-for-byte unchanged open.json, and nothing claimed/acked.
        self.assertEqual(open_path.read_bytes(), open_before)
        self.assertFalse((chat.chat_dir() / "claims.json").exists())
        self.assertFalse((chat.chat_dir() / "receipts.jsonl").exists())

        # (c) Non-listening conv-2 does NOT wake on conv-1's addressed message.
        with self.agy_env("conv-2"):
            code, out, err = call_wb("wait", "--chat", "--timeout", "1")
            self.assertEqual(code, 2)
            self.assertIn("timed out", err)

        # Ack m_user so open.json clears, then test addressed agent message formatting.
        chat.ack(m_user["id"], "agy", "now", thread="agy:conv-1")
        m_agent = chat.send("carbon asks", "carbon", role="agent", thread="agy:conv-1")
        agent_before = open_path.read_bytes()
        with self.agy_env("conv-1"):
            code, out, err = call_wb("wait", "--chat", "--timeout", "1")
            self.assertEqual(code, 0, err)
            self.assertEqual(out.strip(), f"[chat] {m_agent['id']} agent:carbon")
        self.assertEqual(open_path.read_bytes(), agent_before)
        chat.ack(m_agent["id"], "agy", "now", thread="agy:conv-1")

        # (b) Unaddressed message wakes only the session holding listener.json, not conv-2.
        with self.agy_env("conv-1"):
            code, out, err = call_wb("chat", "listener", "conv-1", "--pid", str(ME), "--tool", "agy", "--cwd", str(repo))
            self.assertEqual(code, 0, err)

        m_unaddr = chat.send("unaddressed message", "user")
        unaddr_before = open_path.read_bytes()
        with self.agy_env("conv-2"):
            code, _, err = call_wb("wait", "--chat", "--timeout", "1")
            self.assertEqual(code, 2)
            self.assertIn("timed out", err)
        with self.agy_env("conv-1"):
            code, out, err = call_wb("wait", "--chat", "--timeout", "1")
            self.assertEqual(code, 0, err)
            self.assertEqual(out.strip(), f"[chat] {m_unaddr['id']} user")
        self.assertEqual(open_path.read_bytes(), unaddr_before)
        chat.ack(m_unaddr["id"], "agy", "now", thread="agy:conv-1")

        # (d) Live Watcher wake when message arrives after wb wait --chat blocks.
        def send_later():
            time.sleep(0.15)
            chat.send("delayed wake", "user", thread="agy:conv-2")

        t = threading.Thread(target=send_later, daemon=True)
        t.start()
        with self.agy_env("conv-2"):
            code, out, err = call_wb("wait", "--chat", "--timeout", "5")
            self.assertEqual(code, 0, err)
            self.assertRegex(out.strip(), r"^\[chat\] \d+-[0-9a-f]+ user$")
        t.join(timeout=2)

    def test_agy_addressed_thread_delivers_only_to_matching_agy_conversation(self):
        repo = Path(self.tmp.name) / "proj"
        repo.mkdir()
        with self.lineage_ctx(), self.agy_env("conv-a"):
            code, out, err = call_wb("chat", "thread", "--driver", "agy", "--session", "conv-a",
                                     "--pid", str(ME), "--cwd", str(repo))
            self.assertEqual(code, 0, err)
            self.assertEqual(out.strip(), "agy:conv-a open")
            # Re-registering same session/pid reports `same`.
            code, out, err = call_wb("chat", "thread", "--driver", "agy", "--session", "conv-a",
                                     "--pid", str(ME), "--cwd", str(repo))
            self.assertEqual(code, 0, err)
            self.assertEqual(out.strip(), "agy:conv-a same")

        self.assertEqual(store.thread_of("conv-a"), "agy:conv-a")
        roster = {t["thread"]: t for t in chat.threads()}
        self.assertIn("agy:conv-a", roster)
        self.assertTrue(roster["agy:conv-a"]["live"])
        self.assertEqual(roster["agy:conv-a"]["driver"], "agy")
        self.assertEqual(chat.resume_command(roster["agy:conv-a"]),
                         f"cd {repo} && agy -r conv-a")

        # Routing to agy:conv-a works; unknown agy thread raises 404.
        routed = chat.route(thread="agy:conv-a")
        self.assertEqual(routed["thread"], "agy:conv-a")
        self.assertEqual(routed["routed"], "thread")
        with self.assertRaises(chat.RouteRefused) as ctx:
            chat.route(thread="agy:missing")
        self.assertEqual(ctx.exception.status, 404)

        # #1704 fencing: claim with wrong thread fails while matching --thread agy:conv-a succeeds.
        m1 = chat.send("for conv-a only", "user", thread="agy:conv-a")
        code, _, err = call_wb("chat", "claim", m1["id"], "--by", "conv-other", "--thread", "agy:conv-other")
        self.assertEqual(code, 1)
        self.assertIn("only that conversation", err)
        code, _, err = call_wb("chat", "claim", m1["id"], "--by", "conv-a", "--thread", "agy:conv-a")
        self.assertEqual(code, 0, err)

        # Listener hold & drop with --tool agy.
        with self.agy_env("conv-a"):
            code, out, err = call_wb("chat", "listener", "conv-a", "--pid", str(ME),
                                     "--tool", "agy", "--busy", "--cwd", str(repo))
            self.assertEqual(code, 0, err)
            self.assertEqual(out.strip(), "listening")
            lst = chat.listener()
            self.assertEqual(lst["tool"], "agy")
            self.assertEqual(lst["session"], "conv-a")
            self.assertEqual(lst["cwd"], str(repo))
            self.assertTrue(lst["busy"])
            self.assertEqual(chat.listener_driver(lst), {"tool": "agy"})
            self.assertTrue(chat.caller_listens())
            self.assertTrue(chat._listens_in(roster["agy:conv-a"], lst))

        with self.agy_env("conv-other"):
            self.assertFalse(chat.caller_listens())

        # Ack and test --if-owed --turn-answer fallback vs skipped when explicit reply exists.
        with self.agy_env("conv-a"):
            code, _, err = call_wb("chat", "ack", m1["id"], "--by", "conv-a", "--how", "now",
                                   "--thread", "agy:conv-a", "--away")
            self.assertEqual(code, 0, err)
            self.assertEqual(chat.taken(), [m1["id"]])
            self.assertGreater(chat.away_at(), 0)
            code, out, err = call_wb("chat", "reply", "--thread", "agy:conv-a",
                                     "--turn-answer", "--if-owed", "--to", m1["id"], "--text", "turn answer text")
            self.assertEqual(code, 0, err)
            self.assertIn(m1["id"], out)
            code, _, err = call_wb("chat", "ended", m1["id"], "--by", "conv-a", "--thread", "agy:conv-a")
            self.assertEqual(code, 0, err)
            self.assertEqual(chat.taken(), [])

            # Verify row written with agy_session, driver.tool == "agy", auto == True, thread == "agy:conv-a".
            rows = [r for r in chat.thread_rows("agy:conv-a") if r.get("from") == "claude"]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["agy_session"], "conv-a")
            self.assertEqual(rows[0]["driver"], {"tool": "agy"})
            self.assertTrue(rows[0]["auto"])

            # Second message explicitly replied to via `wb chat reply`: `--if-owed` skips fallback.
            m2 = chat.send("second question", "user", thread="agy:conv-a")
            call_wb("chat", "claim", m2["id"], "--by", "conv-a", "--thread", "agy:conv-a")
            call_wb("chat", "ack", m2["id"], "--by", "conv-a", "--how", "now", "--thread", "agy:conv-a")
            code, _, err = call_wb("chat", "reply", "--thread", "agy:conv-a", "--to", "user", "--text", "explicit reply")
            self.assertEqual(code, 0, err)
            code, out, err = call_wb("chat", "reply", "--thread", "agy:conv-a",
                                     "--turn-answer", "--if-owed", "--to", m2["id"], "--text", "fallback skipped")
            self.assertEqual(code, 0, err)
            self.assertEqual(out.strip(), "not owed: the session replied")
            call_wb("chat", "ended", m2["id"], "--by", "conv-a", "--thread", "agy:conv-a")

        # Two agy conversations: a message taken `now` by non-listener conv-b is NOT in `taken()` for listener conv-a
        # (neither when stamped `--by conv-b` nor if stamped `--by agy`).
        with self.lineage_ctx(), self.agy_env("conv-b"):
            code, _, err = call_wb("chat", "thread", "--driver", "agy", "--session", "conv-b",
                                   "--pid", str(ME), "--cwd", str(repo))
            self.assertEqual(code, 0, err)
            mb = chat.send("for non-listener conv-b", "user", thread="agy:conv-b")
            code, _, err = call_wb("chat", "claim", mb["id"], "--by", "conv-b", "--thread", "agy:conv-b")
            self.assertEqual(code, 0, err)
            code, _, err = call_wb("chat", "ack", mb["id"], "--by", "conv-b", "--how", "now", "--thread", "agy:conv-b")
            self.assertEqual(code, 0, err)
            mc = chat.send("legacy by-agy stamp on conv-b", "user", thread="agy:conv-b")
            code, _, err = call_wb("chat", "claim", mc["id"], "--by", "agy", "--thread", "agy:conv-b")
            self.assertEqual(code, 0, err)
            code, _, err = call_wb("chat", "ack", mc["id"], "--by", "agy", "--how", "now", "--thread", "agy:conv-b")
            self.assertEqual(code, 0, err)
        self.assertEqual(chat.taken(), [])
        self.assertEqual(chat.taken("conv-b"), [mb["id"]])
        self.assertEqual(chat.taken_in("agy:conv-b"), [(mb["id"], "conv-b"), (mc["id"], "agy")])

        # Drop listener and standby thread.
        code, out, err = call_wb("chat", "listener", "--drop", "--pid", str(ME), "--tool", "agy")
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip(), "dropped")
        self.assertIsNone(chat.listener())

        with self.agy_env("conv-a"):
            code, out, err = call_wb("chat", "thread", "--standby", "--driver", "agy",
                                     "--session", "conv-a", "--pid", str(ME))
            self.assertEqual(code, 0, err)
            self.assertEqual(out.strip(), "agy:conv-a standby")
        roster_after = {t["thread"]: t for t in chat.threads()}
        self.assertFalse(roster_after["agy:conv-a"]["live"])
        self.assertEqual(roster_after["agy:conv-a"]["state"], "standby")


if __name__ == "__main__":
    unittest.main()
