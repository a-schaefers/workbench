"""The web chat's threads, recorded (#1702, 2026-12-03; the plan: #1694): chat/threads.jsonl, the
roster of orchestrator conversations (`wb chat thread`, `chat.threads`), liveness as "can take a
message now", the `thread` stamp on the rows a conversation writes, `repo` and `thread` on the
open tasks, the per-thread offset index past the 4 MiB tail, and the GPU-only guarantee: with at
most one thread that can take a message, every API reply reads byte for byte as before threads.
The hosts' side: mod/hooks/register.test.tsx (the mod's registration), opencode-plugin/test/
chat.test.ts and driver.test.ts (the plugin's, and the beat's `shown`)."""
import contextlib
import http.client
import io
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # run as a script too

from workbench import chat, driver, models, store  # noqa: E402
from tests.test_workbench import Base, run_wb, wait_phase  # noqa: E402

ME = os.getpid()


def fails(*argv) -> str:
    """run_wb for a call that exits non-zero: what it said on stderr."""
    err = io.StringIO()
    with redirect_stderr(err), contextlib.suppress(SystemExit):
        run_wb(*argv)
    return err.getvalue()


class Threads(Base):
    def setUp(self):
        super().setUp()
        os.environ["WB_CHAT_TOKEN"] = str(Path(self.tmp.name) / "chat-token")
        os.environ["WB_CHAT_CONFIG"] = str(Path(self.tmp.name) / "chat.json")  # not the user's
        chat.chat_dir()

    def proc(self) -> int:
        """A live process of the test's own, ended with it: another Claude Code, or a `wb events`."""
        p = subprocess.Popen(["sleep", "300"])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p.pid

    def claude(self, session, pid=ME, events=None, **kw):
        return chat.thread_register("claude", session, pid, events=events, **kw)

    def rows(self):
        return [(r["kind"], r["thread"], r["session"]) for r in store.thread_rows()]

    def beat(self, sessions: dict, pid=ME):
        store.write_json(store.beat_path(pid), {"tool": "opencode", "pid": pid, "ts": time.time(), "sessions": sessions})

    # ---- Claude Code: the process lineage ----

    def test_clear_in_the_same_process_is_an_alias_of_its_thread(self):
        ev = self.proc()
        self.assertEqual(self.claude("s1", events=ev), ("claude:s1", "open"))
        self.assertEqual(self.claude("s1", events=ev), ("claude:s1", "same"))   # every poll: nothing written
        self.assertEqual(self.claude("s2", events=ev), ("claude:s1", "alias"))  # /clear: a new id, one thread
        self.assertEqual(self.rows(), [("open", "claude:s1", "s1"), ("alias", "claude:s1", "s2")])
        t, = chat.threads()
        self.assertEqual((t["session"], t["sessions"], t["pid"], t["start"]), ("s2", ["s1", "s2"], ME, models._started(ME)))
        self.assertEqual(store.claude_sessions(ME, start=models._started(ME)), ["s1", "s2"])  # the ledger has both

    def test_a_resume_in_a_new_process_attaches_and_a_fork_or_a_fresh_claude_opens_its_own(self):
        ev = self.proc()
        self.claude("s1", events=ev)
        later = self.proc()                                                    # `claude --resume s1`
        self.assertEqual(self.claude("s1", pid=later, events=ev), ("claude:s1", "attach"))
        self.assertEqual(chat.threads()[0]["pid"], later)
        self.assertEqual(self.claude("s9", pid=later, events=ev), ("claude:s1", "alias"))  # and /clear there
        fork = self.proc()                                                     # --fork-session: a new id
        self.assertEqual(self.claude("f1", pid=fork, events=ev), ("claude:f1", "open"))
        self.assertEqual([t["thread"] for t in chat.threads()], ["claude:s1", "claude:f1"])

    def test_a_resume_inside_a_process_stands_by_the_thread_it_left_so_one_process_is_one_live_thread(self):
        # the review of #1702 (2026-12-03): /resume D inside P left P's thread A on, with P's pid
        # and live child, so one session read as two threads that can take a message
        ev = self.proc()
        earlier = subprocess.Popen(["true"])
        earlier.wait()
        self.claude("d1", pid=earlier.pid)                                     # D: an ended process's
        self.assertEqual(self.claude("a1", events=ev), ("claude:a1", "open"))
        self.assertEqual(self.claude("d1", events=ev), ("claude:d1", "attach"))  # `/resume d1` in this one
        live = {t["thread"]: (t["state"], t["live"]) for t in chat.threads()}
        self.assertEqual(live, {"claude:d1": ("on", True), "claude:a1": ("standby", False)})
        self.assertFalse(chat.threads_shown())
        self.assertEqual(self.claude("c1", events=ev), ("claude:d1", "alias"))  # /clear there: the resumed one's
        # rows from before the standby (an older wb's): the newest of one process's is the live one
        store.append_jsonl(chat.chat_dir() / chat.THREADS, {"kind": "attach", "thread": "claude:a1", "session": "a1",
                                                            "pid": ME, "start": models._started(ME), "events": ev,
                                                            "events_start": models._started(ev), "ts": 1.0})
        self.assertEqual([t["thread"] for t in chat.live_threads()], ["claude:d1"])

    def test_a_clear_in_a_process_whose_thread_a_running_resume_took_opens_its_own_and_never_takes_it_back(self):
        ev = self.proc()
        first = self.proc()
        self.claude("s1", pid=first, events=ev)
        later = self.proc()                                                    # `claude --resume s1`, both running
        self.assertEqual(self.claude("s1", pid=later, events=ev), ("claude:s1", "attach"))
        self.assertEqual(self.claude("s2", pid=first, events=ev), ("claude:s2", "open"))  # /clear in the first
        self.assertEqual(self.claude("s3", pid=later, events=ev), ("claude:s1", "alias"))
        self.assertEqual({t["thread"]: t["pid"] for t in chat.threads()}, {"claude:s1": later, "claude:s2": first})

    def test_two_headless_claude_conversations_both_take_a_message_as_neither_has_a_terminal(self):
        # #1794 (2026-12-04): one Claude Code process runs one conversation, so of two threads that
        # name one process only the newest is live; a headless one names none (no pid), so every
        # headless one shared the key (None, None) and a second New chat greyed out the first
        for n in ("h1", "h2"):
            chat._thread_row("open", f"claude:{n}", {"driver": "claude", "session": n, "machine": store.machine(),
                                                      "cwd": self.tmp.name, "headless": True, "by": "user", "dispatch": "user"})
        self.assertEqual([(t["thread"], t["live"]) for t in chat.threads()], [("claude:h1", True), ("claude:h2", True)])
        ev = self.proc()
        self.claude("s1", events=ev)                                           # a terminal's, beside them: live too
        self.assertEqual([t["thread"] for t in chat.live_threads()], ["claude:h1", "claude:h2", "claude:s1"])

    def test_an_attach_keeps_none_of_the_last_processs_own_fields(self):
        earlier = subprocess.Popen(["true"])
        earlier.wait()
        self.claude("s1", pid=earlier.pid, headless=True, by="schedule", title="nightly")
        self.claude("s1", events=self.proc())                                  # resumed by hand
        t, = chat.threads()
        self.assertEqual((t.get("by"), t.get("headless"), t.get("title")), (None, None, "nightly"))

    def test_a_claude_thread_is_live_with_its_process_in_workbench_mode_and_its_events_child(self):
        ev = subprocess.Popen(["sleep", "300"])
        self.addCleanup(ev.wait)
        self.claude("s1", events=ev.pid)
        self.assertTrue(chat.threads()[0]["live"])
        self.assertEqual(chat.thread_mark("standby", "claude", "s1", ME), "claude:s1")  # the mode off
        self.assertEqual(chat.thread_mark("standby", "claude", "s1", ME), "")           # once
        self.assertFalse(chat.threads()[0]["live"])
        self.assertEqual(self.claude("s1", events=ev.pid), ("claude:s1", "attach"))     # on again
        self.assertTrue(chat.threads()[0]["live"])
        ev.kill()
        ev.wait()
        self.assertFalse(chat.threads()[0]["live"])                                     # its `wb events` gone
        gone = subprocess.Popen(["true"])
        gone.wait()
        t = {**chat.threads()[0], "events": ME, "events_start": models._started(ME)}
        self.assertTrue(chat._thread_live(t, None))
        self.assertFalse(chat._thread_live({**t, "pid": gone.pid}, None))                # its Claude Code gone
        self.assertFalse(chat._thread_live({**t, "events": None}, None))                 # no child named

    # ---- OpenCode: one root session ----

    def test_an_opencode_subagent_session_folds_to_its_root_and_a_new_session_follows_the_old(self):
        self.beat({"ses_root": {}, "ses_child": {"parent": "ses_root"}})
        self.assertEqual(chat.thread_register("opencode", "ses_child", ME), ("opencode:ses_root", "open"))
        self.assertEqual(chat.thread_register("opencode", "ses_root", ME), ("opencode:ses_root", "same"))
        self.assertEqual(chat.thread_register("opencode", "ses_new", ME, follows="ses_root"), ("opencode:ses_new", "open"))
        new = next(t for t in chat.threads() if t["thread"] == "opencode:ses_new")
        self.assertEqual(new["follows"], "opencode:ses_root")                   # /new: linked to the old
        self.assertEqual(chat.thread_mark("standby", "opencode", "ses_child", ME), "opencode:ses_root")

    def test_an_opencode_thread_is_live_while_a_tui_shows_it_now_or_it_listens(self):
        chat.thread_register("opencode", "ses_a", ME)
        self.beat({"ses_a": {}})
        self.assertFalse(chat.threads()[0]["live"])                             # shown once, not now
        self.beat({"ses_a": {"shown": True}})
        self.assertTrue(chat.threads()[0]["live"])
        self.beat({"ses_a": {}})
        store.write_json(chat.chat_dir() / "listener.json", {
            "session": "ses_a", "tool": "opencode", "pid": ME, "start": models._started(ME),
            "machine": store.machine(), "cwd": "/p", "busy": False})
        self.assertTrue(chat.threads()[0]["live"])                              # the listener
        chat.thread_mark("standby", "opencode", "ses_a", ME)                    # left the Workbench agent
        self.assertFalse(chat.threads()[0]["live"])

    def test_the_beat_keeps_a_sessions_shown_mark_and_nothing_else_of_it(self):
        driver.write_beat({"pid": ME, "ts": time.time(), "sessions": {"ses_a": {"shown": True}, "ses_b": {"shown": 1}}})
        self.assertEqual(store.beat_of(ME)["sessions"], {"ses_a": {"shown": True}, "ses_b": {}})

    # ---- wb chat thread ----

    def test_wb_chat_thread_says_what_it_wrote_and_refuses_an_agent_or_a_pid_not_its_own(self):
        ev = self.proc()
        out = run_wb("chat", "thread", "--session", "s1", "--pid", str(ME), "--events", str(ev), "--cwd", self.tmp.name)
        self.assertEqual(out, "claude:s1 open\n")
        self.assertEqual(run_wb("chat", "thread", "--session", "s1", "--pid", str(ME), "--events", str(ev)), "claude:s1 same\n")
        self.assertEqual(run_wb("chat", "thread", "--standby", "--session", "s1", "--pid", str(ME)), "claude:s1 standby\n")
        self.assertEqual(run_wb("chat", "thread", "--standby", "--session", "s1", "--pid", str(ME)), "none\n")
        self.assertIn("isn't a process this wb runs under", fails("chat", "thread", "--session", "s2", "--pid", str(ev)))
        with mock.patch.dict(os.environ, {"WB_TASK": "t1"}):
            self.assertIn("an agent has no conversation", fails("chat", "thread", "--session", "s3", "--pid", str(ME)))
        with mock.patch.dict(os.environ, {"OPENCODE_SESSION_ID": "ses_x"}):  # the plugin: as its session
            self.assertEqual(run_wb("chat", "thread", "--pid", str(ME)), "opencode:ses_x open\n")
        listed = [json.loads(x) for x in run_wb("chat", "thread", "list").splitlines()]
        self.assertEqual([(t["thread"], t["state"], t["live"]) for t in listed],
                         [("claude:s1", "standby", False), ("opencode:ses_x", "on", False)])

    # ---- the stamps ----

    def test_rows_carry_the_thread_of_the_conversation_that_wrote_them(self):
        ev = self.proc()
        self.claude("s1", events=ev)
        m = chat.send("status?", "user")
        self.assertNotIn("thread", m)                                           # the user's: no thread sent yet
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "s1", "CLAUDE_PID": str(ME)}):
            run_wb("chat", "reply", "--text", "on it", "--to", m["id"])
            run_wb("chat", "ack", m["id"], "--by", "k")
        rows = store.read_jsonl(chat.chat_dir() / "messages.jsonl")[0]
        self.assertEqual(rows[-1]["thread"], "claude:s1")
        self.assertEqual(store.read_jsonl(chat.chat_dir() / "receipts.jsonl")[0][-1]["thread"], "claude:s1")
        # the mod's own calls carry no session variables: it names its thread
        run_wb("chat", "ended", m["id"], "--by", "k", "--thread", "claude:s1")
        self.assertEqual(store.read_jsonl(chat.chat_dir() / "turns.jsonl")[0][-1]["thread"], "claude:s1")
        store.write_json(chat.chat_dir() / "page.json", {"at": store.now()})    # a page in use: notices go
        nid = run_wb("chat", "notice", "--tool", "Bash", "--thread", "claude:s1").strip()
        self.assertEqual(chat.message(nid)["thread"], "claude:s1")
        # a task's notice: its session's thread
        t = store.Task("t1")
        t.dir.mkdir(parents=True)
        store.write_json(t.dir / "task.json", {"name": "t1", "session": "s1"})
        self.assertEqual(store.Task("t1").notify("review", "done")["thread"], "claude:s1")
        store.write_json(t.dir / "task.json", {"name": "t1", "session": "never-registered"})
        self.assertNotIn("thread", store.Task("t1").notify("review", "done"))

    def test_open_tasks_and_the_task_sheet_name_repo_and_thread_only_with_two_live_threads(self):
        t = store.Task("t1")
        t.dir.mkdir(parents=True)
        store.write_json(t.dir / "task.json", {"name": "t1", "session": "s2", "repo": "/r", "model": "m"})
        store.write_json(t.dir / "status.json", {"phase": "running"})
        self.claude("s1", events=self.proc())
        self.assertNotIn("repo", chat.open_tasks()[0])                          # one thread: as before
        self.claude("s2", pid=self.proc(), events=ME)
        self.assertTrue(chat.threads_shown())
        got = chat.open_tasks()[0]
        self.assertEqual((got["repo"], got["thread"]), ("/r", "claude:s2"))
        sheet = chat.task_summary(store.Task("t1"))
        self.assertEqual((sheet["repo"], sheet["thread"]), ("/r", "claude:s2"))

    # ---- the page's list (#1703) ----

    def task(self, name, session, phase, via="gpu"):
        t = store.Task(name)
        t.dir.mkdir(parents=True, exist_ok=True)
        store.write_json(t.dir / "task.json", {"name": name, "session": session, "repo": "/r", "model": "m", "via": via})
        store.write_json(t.dir / "status.json", {"phase": phase})

    def test_the_state_lists_the_conversations_only_while_two_can_take_a_message(self):
        repo = Path(self.tmp.name) / "proj"
        (repo / ".git").mkdir(parents=True)
        self.claude("s1", events=self.proc(), cwd=str(repo))
        self.assertNotIn("threads", chat.snapshot())                            # one: the page as before
        self.claude("s2", pid=self.proc(), events=self.proc(), cwd=str(repo), title="the parser")
        got = chat.snapshot()["threads"]
        self.assertEqual([(t["thread"], t["title"], t["repo"], t["driver"], t["status"], t["live"]) for t in got],
                         [("claude:s1", "proj · s1", str(repo), "claude", "you", True),
                          ("claude:s2", "the parser", str(repo), "claude", "you", True)])
        chat.send("from the first", "claude", thread="claude:s1")
        chat.thread_mark("standby", "claude", "s1", ME)                         # can't take one: the list goes
        self.assertNotIn("threads", chat.snapshot())
        self.claude("s0", pid=self.proc(), events=self.proc())
        chat.thread_mark("standby", "claude", "s0")                             # gone, and no row of its own: not listed
        self.claude("s3", pid=self.proc(), events=self.proc())
        got = chat.snapshot()["threads"]                                        # back: a gone one with rows listed last
        self.assertEqual([(t["thread"], t["status"]) for t in got],
                         [("claude:s2", "you"), ("claude:s3", "you"), ("claude:s1", "gone")])

    def test_a_threads_status_is_a_dialog_first_then_work_then_a_queue_then_the_user(self):
        ev = self.proc()
        self.claude("s1", events=ev)
        self.claude("s2", pid=self.proc(), events=self.proc())
        status = lambda: {t["thread"]: t["status"] for t in chat.snapshot()["threads"]}  # noqa: E731
        self.assertEqual(status(), {"claude:s1": "you", "claude:s2": "you"})
        self.task("q", "s2", "queued", via="api")
        self.assertEqual(status()["claude:s2"], "api")                          # its task waits for an API slot
        self.task("q", "s2", "queued")
        self.assertEqual(status()["claude:s2"], "gpu")
        self.task("r", "s2", "running")
        self.assertEqual(status()["claude:s2"], "working")                      # a task of its own runs
        listens = lambda: {t["thread"]: t.get("listens") for t in chat.snapshot()["threads"]}  # noqa: E731
        claim = {"session": "k", "cwd": "/r", "pid": self.proc(), "parent": ME, "busy": True}
        store.write_json(chat.chat_dir() / "listener.json", claim)             # the mod's: its Claude Code
        self.assertEqual(status()["claude:s1"], "working")                      # the listener mid-turn
        self.assertEqual(listens(), {"claude:s1": True, "claude:s2": None})     # the mod's key named no thread
        claim = {"session": "k", "cwd": "/r", "pid": ev, "busy": True}          # an older claim: its `wb events` alone
        store.write_json(chat.chat_dir() / "listener.json", claim)
        self.assertEqual(listens(), {"claude:s1": True, "claude:s2": None})
        store.write_json(chat.chat_dir() / "page.json", {"at": store.now()})    # a page in use: notices go
        nid = chat.notice("Bash", "rm -rf build", thread="claude:s2")["id"]
        self.assertEqual(status()["claude:s2"], "terminal")                     # a dialog in its terminal first
        chat.notice_done(nid, "claude:s2")
        self.assertEqual(status()["claude:s2"], "working")
        store.write_json(chat.chat_dir() / "listener.json", {**claim, "busy": False, "waiting": {
            "kind": "permission", "tool": "Bash", "since": store.now() - 10}})
        self.assertEqual(status()["claude:s1"], "terminal")                     # the listener's own wait

    def test_a_thread_its_process_stood_by_never_listens_though_the_claim_names_that_process(self):
        # the review of #1703 (2026-12-03): the mod's claim names a process, not a conversation, so
        # a thread that process left by /resume matched it too and kept the page's composer open
        ev = self.proc()
        earlier = subprocess.Popen(["true"])
        earlier.wait()
        self.claude("d1", pid=earlier.pid)                                     # an older one, its process ended
        self.claude("a1", events=ev)
        chat.send("from a1", "claude", thread="claude:a1")                     # rows of its own: listed when gone
        self.claude("s3", pid=self.proc(), events=self.proc())                  # another Claude Code: the list shows
        self.claude("d1", events=ev)                                            # `/resume d1` here: a1 stands by
        store.write_json(chat.chat_dir() / "listener.json", {"session": "k", "cwd": "/r", "pid": ev, "parent": ME})
        got = {t["thread"]: (t["status"], t.get("listens")) for t in chat.snapshot()["threads"]}
        self.assertEqual(got, {"claude:d1": ("you", True), "claude:s3": ("you", None), "claude:a1": ("gone", None)})

    def test_the_push_reads_the_newest_row_no_page_showed_while_the_page_lists_conversations(self):
        # the review of #1703 (2026-12-03): the page open on B reports only B's rows seen, so the
        # newest row was B's, read, while the push was for A's
        self.claude("s1", events=self.proc())
        self.claude("s2", pid=self.proc(), events=self.proc())
        a = chat.send("from one", "claude", thread="claude:s1")
        b = chat.send("from two", "claude", thread="claude:s2")
        self.assertEqual(chat.latest()["messages"][0]["id"], b["id"])          # none seen: the newest
        chat.mark_seen([b["id"]], "page")
        self.assertEqual(chat.latest()["messages"][0]["id"], a["id"])          # the one no page showed
        chat.mark_seen([a["id"]], "page")
        self.assertEqual(chat.latest()["messages"][0]["id"], b["id"])          # all seen: the newest, as before
        chat.mark_seen([b["id"]], "page")
        chat.thread_mark("standby", "claude", "s2")                             # one conversation: as before threads
        chat.send("from one again", "claude", thread="claude:s1")              # not seen
        d = chat.send("and again", "claude", thread="claude:s1")
        chat.mark_seen([d["id"]], "page")
        self.assertEqual(chat.latest()["messages"][0]["id"], d["id"])          # the newest, seen or not

    def test_an_opencode_thread_is_named_by_its_sessions_title_on_the_beat(self):
        chat.thread_register("opencode", "ses_abcdefgh", ME)
        self.beat({"ses_abcdefgh": {"shown": True, "title": "Fix the parser"}})
        t, = chat.threads()
        self.assertEqual(chat.thread_title(t), "Fix the parser")
        self.beat({"ses_abcdefgh": {"shown": True}})
        self.assertEqual(chat.thread_title(t), f"{Path(os.getcwd()).name} · abcdef")  # no title yet
        driver.write_beat({"pid": ME, "ts": time.time(), "sessions": {
            "ses_a": {"title": "  two\nlines  "}, "ses_b": {"title": "x" * 300}, "ses_c": {"title": "\x07"}}})
        self.assertEqual(store.beat_of(ME)["sessions"], {"ses_a": {"title": "two lines"}, "ses_b": {"title": "x" * 200},
                                                          "ses_c": {}})

    def test_a_muted_conversations_news_goes_to_no_push_and_only_while_the_page_lists_them(self):
        self.claude("s1", events=self.proc())
        self.claude("s2", pid=self.proc(), events=self.proc())
        when = store.now()
        with mock.patch.object(store, "now", lambda: when - 60):
            loud = chat.send("from one", "claude", thread="claude:s1")
            hushed = chat.send("from two", "claude", thread="claude:s2")
        self.assertEqual(chat.news(when), [loud["id"], hushed["id"]])
        self.assertTrue(chat.mute("claude:s2", True))
        self.assertTrue(chat.mute("claude:s2", True))                           # again: nothing more written
        self.assertEqual(len(store.read_jsonl(chat.chat_dir() / chat.MUTES)[0]), 1)
        self.assertFalse(chat.mute("claude:nobody", True))                      # one the roster doesn't know
        self.assertEqual(chat.news(when), [loud["id"]])
        self.assertEqual(chat.latest()["messages"][0]["id"], loud["id"])       # the push's words: the other's
        self.assertEqual([t.get("muted") for t in chat.snapshot()["threads"]], [None, True])
        chat.thread_mark("standby", "claude", "s1", ME)                         # one left: the mute stands down
        self.assertEqual(chat.news(when), [loud["id"], hushed["id"]])
        self.assertEqual(chat.latest()["messages"][0]["id"], hushed["id"])
        self.claude("s1", events=self.proc())
        self.assertTrue(chat.mute("claude:s2", False))
        self.assertEqual(chat.news(when), [loud["id"], hushed["id"]])

    # ---- history that doesn't fall out ----

    def test_the_index_finds_a_quiet_threads_rows_and_an_old_to_id_past_the_tail(self):
        old = chat.send("the quiet one's question", "user")
        chat.send("quiet reply", "claude", thread="claude:quiet")
        for n in range(40):                                                     # a busy thread since
            chat.send(f"busy {n} " + "x" * 200, "claude", thread="claude:busy")
        with mock.patch.object(chat, "THREAD_BYTES", 4096):
            self.assertNotIn(old["id"], [r["id"] for r in chat.thread(stamps=True)])  # out of the tail
            self.assertEqual([r["text"] for r in chat.thread_rows("claude:quiet")], ["quiet reply"])
            self.assertEqual(len(chat.thread_rows("claude:busy", limit=5)), 5)
            row = chat.reply("answered late", [old["id"]])
            self.assertEqual(row["re"], [old["id"]])
        idx = store.read_json(chat.chat_dir() / chat.OFFSETS)                  # beside open.json
        self.assertEqual((idx["ids"][old["id"]], list(idx["threads"])), (0, ["claude:quiet", "claude:busy"]))
        chat.send("one more", "claude", thread="claude:quiet")                  # caught up on the next ask
        self.assertEqual([r["text"] for r in chat.thread_rows("claude:quiet")], ["quiet reply", "one more"])


class Mute(Base):
    """POST /api/thread (#1703): the page's Mute, the user's alone."""

    def setUp(self):
        super().setUp()
        os.environ["WB_CHAT_TOKEN"] = str(Path(self.tmp.name) / "chat-token")
        os.environ["WB_CHAT_CONFIG"] = str(Path(self.tmp.name) / "chat.json")
        servers, _ = chat.make_servers(0)
        self.srv = servers[0]
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.srv.RequestHandlerClass.hub.close()
        super().tearDown()

    def post(self, body, tok=None) -> tuple[int, dict]:
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("POST", "/api/thread", json.dumps(body), {"Host": f"localhost:{self.port}", "Content-Type": "application/json",
                                                           "Authorization": f"Bearer {tok or chat.token()}"})
        r = c.getresponse()
        out = (r.status, json.loads(r.read() or b"{}"))
        c.close()
        return out

    def test_post_api_thread_mutes_a_conversation_the_roster_knows_and_never_for_an_agent(self):
        chat.thread_register("opencode", "ses_a", ME)
        self.assertEqual(self.post({"thread": "opencode:ses_a", "muted": True}), (200, {"thread": "opencode:ses_a", "muted": True}))
        self.assertEqual(chat.muted_threads(), {"opencode:ses_a"})
        self.assertEqual(self.post({"thread": "opencode:ses_zz", "muted": True})[0], 404)
        self.assertEqual(self.post({"thread": "opencode:ses_a", "muted": "yes"})[0], 400)
        self.assertEqual(self.post({"thread": "opencode:ses_a", "muted": False, "more": 1})[0], 400)
        code, said = self.post({"thread": "opencode:ses_a", "muted": False}, tok=chat.agent_add("helper"))
        self.assertEqual((code, said["error"]), (403, "agent tokens can't mute a conversation"))
        self.assertEqual(chat.muted_threads(), {"opencode:ses_a"})


GOLDEN = Path(__file__).resolve().parent / "fixtures" / "chat_gpu_only.json"


class GpuOnly(Base):
    """The GPU-only guarantee (#1694): one thread (or none) that can take a message, and every API
    reply reads byte for byte as before threads. Golden: tests/fixtures/chat_gpu_only.json holds
    the replies of the wb before threads (bd5d98b1, the base of #1702) to the same exchange, so a
    change to the legacy replies fails here even when it changes both the threaded and the
    unthreaded output alike (the review of #1702, 2026-12-03: the first test compared the new code
    with itself). The hosts' legacy routing is pinned on their side (register.test.tsx: answersTo's
    handoff on stamped rows, HANDOFF_MS, ELSEWHERE_NOTE, listener.json's shape).
    A deliberate change to a legacy reply rewrites the fixture: `WB_GOLDEN_WRITE=1` on this test."""

    def setUp(self):
        super().setUp()
        os.environ["WB_CHAT_TOKEN"] = str(Path(self.tmp.name) / "chat-token")
        os.environ["WB_CHAT_CONFIG"] = str(Path(self.tmp.name) / "chat.json")
        fqdn = mock.patch("socket.getfqdn", lambda name="": name or socket.gethostname())
        fqdn.start()
        self.addCleanup(fqdn.stop)
        servers, _ = chat.make_servers(0)
        self.srv = servers[0]
        self.port = self.srv.server_address[1]
        self.tok = chat.token()
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.srv.RequestHandlerClass.hub.close()
        super().tearDown()

    def call(self, method, path, body=None, tok=None) -> bytes:
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request(method, path, json.dumps(body) if body is not None else None,
                  {"Host": f"localhost:{self.port}", "Authorization": f"Bearer {tok or self.tok}",
                   "Content-Type": "application/json"})
        r = c.getresponse()
        out = r.read()
        c.close()
        return out

    def first_event(self) -> bytes:
        """/api/stream's first event, the whole state (`state`)."""
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        sock.sendall(f"GET /api/stream HTTP/1.1\r\nHost: localhost:{self.port}\r\n"
                     f"Authorization: Bearer {self.tok}\r\n\r\n".encode())
        got = b""
        while chunk := sock.recv(65536):
            got += chunk
            _, sep, body = got.partition(b"\r\n\r\n")
            if sep and b"\n\n" in body:
                break
        sock.close()
        return body.split(b"\n\n", 1)[0]

    def proc(self) -> int:
        p = subprocess.Popen(["sleep", "300"])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p.pid

    def scenario(self, stamped: bool) -> dict:
        """One exchange in a home of its own: the user's question, the receipt, Claude's reply and
        the turn's end, and an open task of the session's, with one thread registered and every row
        stamped (``stamped``), or as a wb before threads wrote them (only calls that wb had: the
        fixture is this run on it). Then each reply, as text, at a fixed clock: the user's
        /api/state, /api/wait, /api/latest, /api/stream's first event, /api/task's sheet and
        /api/send's reply; an agent's /api/health, /api/state and /api/wait. The ids' time part,
        the home, the port and the host blanked."""
        home = Path(self.tmp.name) / ("thread" if stamped else "legacy")  # one length: the bytes
        os.environ["WB_HOME"] = str(home)
        n = iter(range(1, 1000))
        th = {"thread": "claude:s1"} if stamped else {}
        with mock.patch.object(store, "now", lambda: 1_800_000_000.0), \
                mock.patch.object(chat.secrets, "token_hex", lambda k: f"{next(n):06x}"):
            asked = chat.send("status?", "user")
            if stamped:
                self.assertEqual(chat.thread_register("claude", "s1", ME, events=self.proc(), cwd="/r")[1], "open")
            t = store.Task("t1")
            t.dir.mkdir(parents=True)
            store.write_json(t.dir / "task.json", {"name": "t1", "session": "s1", "repo": "/r", "model": "m",
                                                   "spec": "do it", "created": 1_800_000_000.0})
            store.write_json(t.dir / "status.json", {"phase": "running", "round": 1})
            chat.ack(asked["id"], "k", **th)
            chat.reply("on it", [asked["id"]], **th)
            chat.turn_ended([asked["id"]], "k", **th)
            chat.agent_revoke("helper")                                         # the first run's
            agent = chat.agent_add("helper")
            out = {"state": self.call("GET", "/api/state"),
                   "wait": self.call("GET", f"/api/wait?after={asked['id']}&timeout=0"),
                   "latest": self.call("GET", "/api/latest"),
                   "stream": self.first_event(),
                   "task": self.call("GET", "/api/task?name=t1"),
                   "agent_health": self.call("GET", "/api/health", tok=agent),
                   "agent_state": self.call("GET", "/api/state", tok=agent),
                   "agent_wait": self.call("GET", f"/api/wait?after={asked['id']}&timeout=0", tok=agent),
                   "send": self.call("POST", "/api/send", {"text": "and now?", "cid": "c1"})}
        return {k: self.blanked(v.decode(), home) for k, v in out.items()}

    def blanked(self, text: str, home: Path) -> str:
        """``text`` with what differs between two runs, or two machines, blanked: the ids' time
        part, the home, the port, the host, the push key (made per home), the page's build (its
        scripts' hash) and `dictate` (whether this machine has a transcriber)."""
        for pat, to in ((r'"[0-9]{13}-', '"T-'), (r'"key": "[A-Za-z0-9_-]{40,}"', '"key": "<key>"'),
                        (r'"build": "[0-9a-f]+"', '"build": "<build>"'), (r'"dictate": (?:true|false)', '"dictate": "<d>"')):
            text = re.sub(pat, to, text)
        return text.replace(str(home), "<home>").replace(str(self.port), "<port>").replace(store.machine(), "<machine>")

    def test_with_one_thread_that_can_take_a_message_every_api_reply_reads_as_before_threads(self):
        legacy = self.scenario(stamped=False)
        if os.environ.get("WB_GOLDEN_WRITE"):
            GOLDEN.write_text(json.dumps(legacy, indent=1, sort_keys=True) + "\n")
        golden = json.loads(GOLDEN.read_text())
        one = self.scenario(stamped=True)
        stamped = [r for f in ("messages.jsonl", "receipts.jsonl", "turns.jsonl")
                   for r in store.read_jsonl(chat.chat_dir() / f)[0] if r.get("thread") == "claude:s1"]
        self.assertEqual(len(stamped), 3)                                       # on disk: the reply, receipt, turn end
        self.assertEqual(len(chat.live_threads()), 1)
        self.assertEqual(sorted(golden), sorted(legacy))
        for k in golden:
            self.assertEqual(legacy[k], golden[k], f"{k}: not as before threads (unthreaded)")
            self.assertEqual(one[k], golden[k], f"{k}: not as before threads (one thread)")
        # a second conversation that can take a message: the stamps are served
        chat.thread_register("claude", "s2", self.proc(), events=ME)
        self.assertIn(b'"thread": "claude:s1"', self.call("GET", "/api/state"))



class Host:
    """A host as both adapters deliver (#1704): mod/hooks/register.tsx's `listen` and
    opencode-plugin/chat.ts's `addressed`, each pinned to this by its own tests. It reads
    chat/open.json, takes only a message sent to its own conversation (mod/hooks/deliver.ts's
    `addressedTo`), claims it with `--thread` and acks it; its driver answers with a plain `wb chat
    reply` from its own shell, and the turn's end lists what it took. Each through `wb`, as the
    real ones run it, in the caller's environment: the mod's own calls carry no session variables
    and say `--thread`; the plugin runs each as the session."""

    def __init__(self, driver: str, session: str, pid: int, key: str):
        self.driver, self.session, self.pid, self.key = driver, session, pid, key
        self.thread = f"{driver}:{session}"
        self.got: list[dict] = []
        self.took: list[str] = []

    def shell(self) -> dict:
        """The driver's own shell: Claude Code's Bash, or an OpenCode session's."""
        return ({"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": self.session, "CLAUDE_PID": str(self.pid)}
                if self.driver == "claude" else {"OPENCODE_SESSION_ID": self.session})

    def own(self) -> tuple[dict, list[str]]:
        """The host's own calls: the mod's (no Claude variables, `--thread`), the plugin's (as the session)."""
        return ({}, ["--thread", self.thread]) if self.driver == "claude" else ({"OPENCODE_SESSION_ID": self.session}, [])

    def poll(self) -> list[str]:
        env, extra = self.own()
        new = []
        for m in sorted(chat.open_work()["messages"].values(), key=lambda r: r.get("ts", 0)):
            if m.get("thread") != self.thread or m["id"] in self.took:
                continue
            with mock.patch.dict(os.environ, env):
                if fails("chat", "claim", m["id"], "--by", self.key, "--thread", self.thread):
                    continue
                run_wb("chat", "ack", m["id"], "--by", self.key, "--how", "now", *extra)
            self.took.append(m["id"])
            self.got.append(m)
            new.append(m["text"])
        return new

    def say(self, text: str, *to: str) -> dict:
        with mock.patch.dict(os.environ, self.shell()):
            run_wb("chat", "reply", "--text", text, *(f"--to={t}" for t in to))
        return store.read_jsonl(chat.chat_dir() / "messages.jsonl")[0][-1]

    def end_turn(self) -> None:
        env, extra = self.own()
        with mock.patch.dict(os.environ, env):
            run_wb("chat", "ended", *self.took, "--by", self.key, *extra)


class Addressed(Base):
    """Addressed delivery (#1704, the threads plan's M3): a message the page sends to one
    conversation reaches exactly that one, once, listening or not; wb fences every other caller
    (`wb chat claim --thread`), an older host's included; every addressed message reaches an end
    state the page shows (delivered, withdrawn, expired); and a reply's `re` comes from its own
    conversation's receipts. The hosts' halves: register.test.tsx's and chat.test.ts's #1704 tests."""

    def setUp(self):
        super().setUp()
        os.environ["WB_CHAT_TOKEN"] = str(Path(self.tmp.name) / "chat-token")
        os.environ["WB_CHAT_CONFIG"] = str(Path(self.tmp.name) / "chat.json")
        servers, _ = chat.make_servers(0)
        self.srv = servers[0]
        self.port = self.srv.server_address[1]
        self.tok = chat.token()
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.srv.RequestHandlerClass.hub.close()
        super().tearDown()

    def call(self, method, path, body=None, tok=None) -> tuple[int, dict]:
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request(method, path, json.dumps(body) if body is not None else None,
                  {"Host": f"localhost:{self.port}", "Authorization": f"Bearer {tok or self.tok}",
                   "Content-Type": "application/json"})
        r = c.getresponse()
        out = r.read()
        c.close()
        return r.status, json.loads(out or b"{}")

    def proc(self) -> int:
        p = subprocess.Popen(["sleep", "300"])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p.pid

    def host(self, driver: str, session: str, server: int | None = None) -> Host:
        """A conversation that can take a message: Claude Code's process and its `wb events` child,
        or a root session an OpenCode server's TUI shows now (its beat's `shown`)."""
        if driver == "claude":
            pid = self.proc()
            chat.thread_register("claude", session, pid, events=self.proc(), cwd=self.tmp.name)
            return Host("claude", session, pid, f"key-{session}")
        beat = store.read_json(store.beat_path(server), None) or {"tool": "opencode", "pid": server, "sessions": {}}
        beat["sessions"][session] = {"shown": True}
        store.write_json(store.beat_path(server), {**beat, "ts": time.time()})
        with mock.patch.dict(os.environ, {"OPENCODE_SESSION_ID": session}):
            chat.thread_register("opencode", session, server, cwd=self.tmp.name)
        return Host("opencode", session, server, session)

    def send(self, text: str, thread: str | None = None, cid: str | None = None, tok=None) -> tuple[int, dict]:
        return self.call("POST", "/api/send", {"text": text, "cid": cid or text, **({"thread": thread} if thread else {})}, tok)

    def row(self, mid: str) -> dict:
        return next(r for r in self.call("GET", "/api/state")[1]["messages"] if r["id"] == mid)

    def test_two_sessions_answered_in_reverse_order_each_get_their_own_answer_once_and_reply_in_their_own_thread(self):
        # the plan's acceptance (#1694, M3), with fake hosts: Claude/Claude, OpenCode/OpenCode on one
        # service, Claude/OpenCode; each pair in a state of its own
        for pair in (("claude", "claude"), ("opencode", "opencode"), ("claude", "opencode")):
            with self.subTest(pair=pair):
                os.environ["WB_HOME"] = str(Path(self.tmp.name) / "-".join(pair) / "state")
                chat.chat_dir()
                server = self.proc()
                a, b = (self.host(d, f"{'ses_' if d == 'opencode' else ''}{n}-{'-'.join(pair)}", server)
                        for d, n in zip(pair, ("a", "b")))
                self.assertEqual(len(chat.live_threads()), 2)
                qa, qb = a.say("Accept fix-a?", "user"), b.say("Accept fix-b?", "user")
                self.assertEqual((qa["thread"], qb["thread"]), (a.thread, b.thread))
                # the user answers B first, from B's tab, then A, from A's
                code, sb = self.send("yes to b", b.thread)
                self.assertEqual((code, sb["message"]["thread"]), (200, b.thread))
                code, sa = self.send("yes to a", a.thread)
                self.assertEqual(code, 200)
                self.assertEqual((a.poll(), b.poll()), (["yes to a"], ["yes to b"]))
                self.assertEqual((a.poll(), b.poll()), ([], []))                    # once
                # a host from before #1704 (no --thread) never takes one, nor does the other conversation
                for by, extra in (("old", ()), ("key-x", ("--thread", a.thread))):
                    self.assertIn("only that conversation takes it", fails("chat", "claim", sb["message"]["id"], "--by", by, *extra))
                # each answers, B first: its reply is to its own message, in its own thread
                rb, ra = b.say("fix-b accepted."), a.say("fix-a accepted.")
                self.assertEqual((rb["re"], rb["thread"], rb["to"]), ([sb["message"]["id"]], b.thread, ["user"]))
                self.assertEqual((ra["re"], ra["thread"], ra["to"]), ([sa["message"]["id"]], a.thread, ["user"]))
                b.end_turn()
                a.end_turn()
                st = self.call("GET", "/api/state")[1]
                got = {r["id"]: r for r in st["messages"]}
                self.assertEqual((got[sa["message"]["id"]]["received"]["thread"], got[sb["message"]["id"]]["received"]["thread"]),
                                 (a.thread, b.thread))
                self.assertEqual(sorted(t["thread"] for t in st["threads"]), sorted([a.thread, b.thread]))
                # each tab's view: its own question, answer and reply, nothing of the other's
                for h, mine in ((a, ["Accept fix-a?", "yes to a", "fix-a accepted."]), (b, ["Accept fix-b?", "yes to b", "fix-b accepted."])):
                    self.assertEqual([r["text"] for r in st["messages"] if chat.row_thread(r) == h.thread], mine)

    def test_a_message_to_a_disconnected_conversation_waits_shown_pending_and_ends_withdrawn_or_expired(self):
        server = self.proc()
        a = self.host("claude", "s-a")
        b = self.host("opencode", "ses_b", server)
        code, sent = self.send("are you there?", b.thread)
        self.assertEqual(code, 200)
        store.write_json(store.beat_path(server), {"tool": "opencode", "pid": server, "ts": time.time(),
                                                  "sessions": {"ses_b": {}}})   # its TUI closed: B can't take one
        self.assertEqual([t["thread"] for t in chat.live_threads()], [a.thread])
        mid = sent["message"]["id"]
        # the page's retry of the same send (its outbox, after a lost answer): the same message, once
        self.assertEqual(self.send("are you there?", b.thread)[1]["message"]["id"], mid)
        self.assertEqual(len([r for r in store.read_jsonl(chat.chat_dir() / "messages.jsonl")[0] if r.get("cid")]), 1)
        self.assertEqual(a.poll(), [])                                         # never the other conversation's
        r = self.row(mid)                                                      # pending, and to whom (one thread live: its address kept)
        self.assertEqual((r["received"], r.get("expired"), r["thread"]), (None, None, b.thread))
        # withdrawn: an end state, and no claim after it
        code, got = self.call("POST", "/api/withdraw", {"id": mid})
        self.assertEqual((code, got["withdrawn"]), (200, True))
        r = self.row(mid)
        self.assertEqual((r["received"], isinstance(r["withdrawn"], float)), (None, True))
        self.assertNotIn(mid, chat.open_work()["messages"])
        self.assertIn("was withdrawn", fails("chat", "claim", mid, "--by", b.key, "--thread", b.thread))
        self.assertEqual(self.call("POST", "/api/withdraw", {"id": mid})[0], 409)   # not waiting any more
        # expired: unread past MESSAGE_EXPIRE, the page offers to send it again
        code, old = self.send("still?", b.thread)
        later = store.now() + chat.MESSAGE_EXPIRE + 1
        with mock.patch.object(store, "now", lambda: later):
            self.assertTrue(self.row(old["message"]["id"])["expired"])
            self.assertIn("expired", fails("chat", "claim", old["message"]["id"], "--by", b.key, "--thread", b.thread))

    def test_a_message_a_host_claimed_is_on_its_way_and_cant_be_withdrawn_nor_an_agents_or_a_read_one(self):
        a = self.host("claude", "s-a")
        self.host("claude", "s-b")
        mid = self.send("go", a.thread)[1]["message"]["id"]
        run_wb("chat", "claim", mid, "--by", a.key, "--thread", a.thread)
        self.assertEqual(chat.withdraw(mid), "on its way")
        self.assertEqual(self.call("POST", "/api/withdraw", {"id": mid})[0], 409)
        run_wb("chat", "ack", mid, "--by", a.key, "--thread", a.thread)
        self.assertEqual(chat.withdraw(mid), "not waiting")
        agent = chat.agent_add("helper")
        self.assertEqual(self.call("POST", "/api/withdraw", {"id": mid}, tok=agent)[0], 403)
        self.assertEqual(self.call("POST", "/api/withdraw", {"id": mid, "x": 1})[0], 400)

    def test_a_claim_its_host_renews_stays_on_its_way_past_the_stale_age_and_a_lapsed_one_gives_way(self):
        # #1760 (#1737's scan, 2026-12-04): an OpenCode steer waits in the inbox for the running
        # step; the plugin renews its claim (chat.ts CLAIM_RENEW_MS), so Withdraw never says
        # withdrawn for a message OpenCode then delivers. A host that stops renewing gives way.
        a = self.host("opencode", "ses_a", self.proc())
        self.host("claude", "s-b")
        mid = self.send("run the tests", a.thread)[1]["message"]["id"]
        t0 = store.now()
        for age in (0, 60, 120, 180):                                       # renewed each minute
            with mock.patch.object(store, "now", lambda: t0 + age):
                self.assertTrue(chat.claim(mid, a.key, a.thread))
        with mock.patch.object(store, "now", lambda: t0 + 180 + chat.CLAIM_STALE - 1):
            self.assertEqual(chat.withdraw(mid), "on its way")
        with mock.patch.object(store, "now", lambda: t0 + 180 + chat.CLAIM_STALE):  # the renewals stopped
            self.assertEqual(chat.withdraw(mid), "withdrawn")
        chat_ts = (Path(__file__).parent.parent / "opencode-plugin" / "chat.ts").read_text()
        renew = int(re.search(r"CLAIM_RENEW_MS = ([\d_]+)", chat_ts)[1].replace("_", ""))
        self.assertLessEqual(renew, chat.CLAIM_STALE * 1000 / 2)            # a late poll still renews in time

    def test_wb_chat_claim_fences_a_message_sent_to_a_conversation_from_every_other_caller(self):
        a = self.host("claude", "s-a")
        self.host("claude", "s-b")
        to_a = self.send("for a", a.thread)[1]["message"]["id"]
        plain = self.send("for whoever listens")[1]["message"]["id"]
        self.assertIn(f"{to_a} was sent to conversation {a.thread}", fails("chat", "claim", to_a, "--by", "k"))
        self.assertIn("only that conversation", fails("chat", "claim", to_a, "--by", "k", "--thread", "claude:s-b"))
        self.assertEqual(fails("chat", "claim", to_a, "--by", "k", "--thread", a.thread), "")
        self.assertEqual(fails("chat", "claim", plain, "--by", "k2"), "")          # unaddressed: as before
        self.assertEqual(fails("chat", "claim", plain, "--by", "k2", "--thread", a.thread), "")

    def test_an_agents_message_to_a_conversation_lent_it_reaches_that_conversation_alone(self):
        # which conversations a send may name is #1709's (chat.route, test_chat_route); delivering
        # it there alone is #1704's, an agent's as the user's
        a, b = self.host("claude", "s-a"), self.host("opencode", "ses_b", self.proc())
        self.assertEqual(self.send("hi", "claude:nobody")[0], 404)
        agent = chat.agent_add("helper")
        code, got = self.send("status?", a.thread, tok=agent)
        self.assertEqual((code, got.get("code")), (403, "not_yours"))
        self.assertTrue(chat.token_lend("helper", a.thread))
        code, got = self.send("status?", a.thread, tok=agent)
        self.assertEqual((code, got["message"]["thread"]), (200, a.thread))
        self.assertEqual((b.poll(), a.poll()), ([], ["status?"]))

    def test_with_one_conversation_a_message_keeps_its_address_and_the_rest_reads_as_before(self):
        # the GPU-only guarantee (#1694): an unaddressed message reads as before; an addressed one
        # (a send that named a conversation) keeps its own `thread`, its address, never a stamp
        self.host("claude", "s-a")
        plain = chat.send("hi", "user")
        self.assertEqual(chat.unstamped({**plain, "thread": "claude:s-a"})["thread"], "claude:s-a")
        self.assertNotIn("thread", chat.unstamped({"id": "1", "from": "claude", "text": "x", "thread": "claude:s-a"}))
        self.assertNotIn("thread", self.row(plain["id"]))

    def test_a_non_listening_sessions_to_reply_gets_its_own_turn_by_so_the_listeners_turn_end_never_ends_its_wait(self):
        # #1914 (2026-12-08): `chat.reply(..., to=[...])` in a non-listening session left `turn_by`
        # unset, so the listening session's turn end finished `/api/wait` on an interim reply
        server = self.proc()
        a = self.host("opencode", "ses_a", server)
        b = self.host("opencode", "ses_b", server)
        store.write_json(chat.chat_dir() / "listener.json", {
            "session": a.session, "tool": "opencode", "pid": server, "start": models._started(server),
            "machine": store.machine(), "cwd": self.tmp.name, "busy": False})
        self.assertEqual(chat.listener()["session"], a.session)
        agent = chat.agent_add("hermes")
        self.assertTrue(chat.token_lend("hermes", b.thread))
        for how in ("now", "into"):
            with self.subTest(how=how):
                m1 = self.send(f"check {how}", b.thread, cid=f"cid-{how}", tok=agent)[1]["message"]
                with mock.patch.dict(os.environ, b.shell()):
                    run_wb("chat", "ack", m1["id"], "--by", b.key, "--how", how)
                    rep = chat.reply("On it.", to=[m1["id"]])
                self.assertEqual(rep["turn_by"], b.key)
                chat.turn_ended([], by=a.key, thread=a.thread)
                w1 = chat.wait_state(m1["id"], "hermes")
                self.assertFalse(w1["done"])
                self.assertEqual([r["text"] for r in w1["replies"]], ["On it."])
                with mock.patch.dict(os.environ, b.shell()):
                    fin = chat.reply("All fixed.", to=[m1["id"]])
                self.assertEqual(fin["turn_by"], b.key)
                chat.turn_ended([m1["id"]], by=b.key, thread=b.thread)
                w2 = chat.wait_state(m1["id"], "hermes")
                self.assertTrue(w2["done"])
                self.assertEqual([r["text"] for r in w2["replies"]], ["On it.", "All fixed."])

    def test_a_standby_claude_sessions_turn_answer_for_an_unthreaded_message_keeps_its_own_turn_by(self):
        # #1934 (2026-12-08): when `answersTo` routes an unaddressed `#chat` message to a standby
        # Claude Code session, `taken_in` must keep its receipt (`m.thread is None`,
        # `r.thread == tid`) and `reply` must never stamp the unrelated listener's `turn_by` via
        # `_hosts_own` when `tid` is not hosted by `listener()`
        a = self.host("claude", "sid-A")
        b = self.host("claude", "sid-B")
        t_a = chat.thread_record(a.thread)
        store.write_json(chat.chat_dir() / "listener.json", {
            "session": a.key, "pid": t_a["events"], "start": t_a["events_start"],
            "parent": a.pid, "machine": store.machine(), "cwd": self.tmp.name, "busy": False})
        self.assertEqual(chat.listener()["session"], a.key)
        m1 = self.send("status?", cid="cid-a")[1]["message"]
        self.assertIsNone(m1.get("thread"))
        run_wb("chat", "claim", m1["id"], "--by", b.key)
        run_wb("chat", "ack", m1["id"], "--by", b.key, "--how", "now", "--thread", b.thread)
        self.assertEqual(chat.taken_in(b.thread), [(m1["id"], b.key)])
        run_wb("chat", "reply", "--turn-answer", "--text", "All green.", "--to", m1["id"], "--thread", b.thread)
        rep = store.read_jsonl(chat.chat_dir() / "messages.jsonl")[0][-1]
        self.assertEqual((rep["re"], rep.get("auto"), rep.get("turn_by")), ([m1["id"]], True, b.key))
        chat.turn_ended([], by=a.key, thread=a.thread)
        self.assertFalse(chat.wait_state(m1["id"], "user")["done"])
        chat.turn_ended([m1["id"]], by=b.key, thread=b.thread)
        w = chat.wait_state(m1["id"], "user")
        self.assertTrue(w["done"])
        self.assertEqual([r["text"] for r in w["replies"]], ["All green."])
        # a standby `auto=True` reply with no matching `taken_in` must never get the listener's key
        orphan = chat.reply("Waiting.", ["user"], auto=True, thread=b.thread)
        self.assertNotIn("turn_by", orphan)

    def test_a_standby_claude_sessions_to_and_plain_replies_for_an_unthreaded_message_get_re_and_its_own_turn_by(self):
        # #1934 (2026-12-08): mid-turn `--to` and plain `wb chat reply` from a standby Claude Code
        # session answering an unthreaded `answersTo` message both get `turn_by == key-B` (and `re`
        # on plain reply), so the listener ending a turn never finishes `/api/wait` early
        a = self.host("claude", "sid-A")
        b = self.host("claude", "sid-B")
        t_a = chat.thread_record(a.thread)
        store.write_json(chat.chat_dir() / "listener.json", {
            "session": a.key, "pid": t_a["events"], "start": t_a["events_start"],
            "parent": a.pid, "machine": store.machine(), "cwd": self.tmp.name, "busy": False})
        m1 = self.send("how is t1?", cid="cid-b1")[1]["message"]
        self.assertIsNone(m1.get("thread"))
        run_wb("chat", "claim", m1["id"], "--by", b.key)
        run_wb("chat", "ack", m1["id"], "--by", b.key, "--how", "now", "--thread", b.thread)
        interim = b.say("On it.", m1["id"])
        self.assertEqual((interim["re"], interim["to"], interim.get("turn_by")), ([m1["id"]], ["user"], b.key))
        plain = b.say("t1 is ready for review.")
        self.assertEqual((plain["re"], plain["to"], plain.get("turn_by")), ([m1["id"]], ["user"], b.key))
        chat.turn_ended([], by=a.key, thread=a.thread)
        w1 = chat.wait_state(m1["id"], "user")
        self.assertFalse(w1["done"])
        self.assertEqual([r["text"] for r in w1["replies"]], ["On it.", "t1 is ready for review."])
        chat.turn_ended([m1["id"]], by=b.key, thread=b.thread)
        self.assertTrue(chat.wait_state(m1["id"], "user")["done"])
        # and `--to` with `into` receipt on an unthreaded message also stamps `key-B`
        m2 = self.send("also check t2", cid="cid-b2")[1]["message"]
        run_wb("chat", "claim", m2["id"], "--by", b.key)
        run_wb("chat", "ack", m2["id"], "--by", b.key, "--how", "into", "--thread", b.thread)
        into_rep = b.say("Noted.", m2["id"])
        self.assertEqual((into_rep["re"], into_rep.get("turn_by")), ([m2["id"]], b.key))

    def test_a_wait_on_a_threaded_message_or_reply_never_takes_another_threads_reply_or_turn_end(self):
        # #1937 (2026-12-08): wait_state previously scoped `ours` only for sandboxed threads, so
        # Thread B's reply and turn end leaked into Thread A's `/api/wait` and closed it early
        a = self.host("claude", "sid-A")
        b = self.host("claude", "sid-B")
        agent = chat.agent_add("hermes")
        self.assertTrue(chat.token_lend("hermes", a.thread))
        self.assertTrue(chat.token_lend("hermes", b.thread))
        m_a = self.send("work on A", a.thread, cid="cid-a", tok=agent)[1]["message"]
        m_b = self.send("work on B", b.thread, cid="cid-b", tok=agent)[1]["message"]
        self.assertEqual((a.poll(), b.poll()), (["work on A"], ["work on B"]))
        # Thread A has 0 replies yet; Thread B replies and ends its turn (both with ids and empty)
        b.say("B finished.", m_b["id"])
        chat.turn_ended([m_b["id"]], by=b.key, thread=b.thread)
        chat.turn_ended([], by=b.key, thread=b.thread)
        w0 = chat.wait_state(m_a["id"], "hermes")
        self.assertEqual((w0["replies"], w0["done"]), ([], False))
        # Thread A posts an interim reply; Thread B handles another message and ends its turn
        r_a1 = a.say("On A.", m_a["id"])
        m_b2 = self.send("more on B", b.thread, cid="cid-b2", tok=agent)[1]["message"]
        self.assertEqual(b.poll(), ["more on B"])
        b.say("B2 finished.", m_b2["id"])
        chat.turn_ended([m_b2["id"]], by=b.key, thread=b.thread)
        chat.turn_ended([], by=b.key, thread=b.thread)
        w_m = chat.wait_state(m_a["id"], "hermes")
        self.assertEqual(([r["id"] for r in w_m["replies"]], w_m["done"]), ([r_a1["id"]], False))
        w_r = chat.wait_state(r_a1["id"], "hermes")
        self.assertEqual((w_r["replies"], w_r["done"]), ([], False))
        # Thread A finishes and ends its own turn: both waits now complete with A's replies only
        r_a2 = a.say("All done on A.", m_a["id"])
        chat.turn_ended([m_a["id"]], by=a.key, thread=a.thread)
        w_m2 = chat.wait_state(m_a["id"], "hermes")
        self.assertEqual(([r["id"] for r in w_m2["replies"]], w_m2["done"]), ([r_a1["id"], r_a2["id"]], True))
        w_r2 = chat.wait_state(r_a1["id"], "hermes")
        self.assertEqual(([r["id"] for r in w_r2["replies"]], w_r2["done"]), ([r_a2["id"]], True))
        # user-addressed waits stay isolated across threads too
        u_a = self.send("user A", a.thread, cid="cid-ua")[1]["message"]
        u_b = self.send("user B", b.thread, cid="cid-ub")[1]["message"]
        self.assertEqual((a.poll(), b.poll()), (["user A"], ["user B"]))
        ru_a1 = a.say("Working on user A.", u_a["id"])
        b.say("User B done.", u_b["id"])
        chat.turn_ended([u_b["id"]], by=b.key, thread=b.thread)
        wu_m = chat.wait_state(u_a["id"], "user")
        self.assertEqual(([r["id"] for r in wu_m["replies"]], wu_m["done"]), ([ru_a1["id"]], False))
        wu_r = chat.wait_state(ru_a1["id"], "user")
        self.assertEqual((wu_r["replies"], wu_r["done"]), ([], False))
        ru_a2 = a.say("User A done.", u_a["id"])
        chat.turn_ended([u_a["id"]], by=a.key, thread=a.thread)
        wu_r2 = chat.wait_state(ru_a1["id"], "user")
        self.assertEqual(([r["id"] for r in wu_r2["replies"]], wu_r2["done"]), ([ru_a2["id"]], True))

    def test_a_wait_on_a_threaded_message_still_keeps_a_reply_naming_it_in_re_and_unthreaded_waits_stay_unchanged(self):
        a = self.host("claude", "sid-A")
        b = self.host("claude", "sid-B")
        c = self.host("claude", "sid-C")
        agent = chat.agent_add("hermes")
        self.assertTrue(chat.token_lend("hermes", a.thread))
        self.assertTrue(chat.token_lend("hermes", b.thread))
        m_a = self.send("for A", a.thread, cid="cid-adopt", tok=agent)[1]["message"]
        m_b = self.send("for B", b.thread, cid="cid-b-other", tok=agent)[1]["message"]
        self.assertEqual((a.poll(), b.poll()), (["for A"], ["for B"]))
        # another session adopting m_a with `--to <m_a>` (explicit `re`) still reaches the wait,
        # while an unrelated reply from B to the same agent does not
        b.say("Unrelated B.", m_b["id"])
        rep_c = c.say("Adopted A.", m_a["id"])
        w = chat.wait_state(m_a["id"], "hermes")
        self.assertEqual([r["id"] for r in w["replies"]], [rep_c["id"]])
        # an unthreaded message (`ta == ""`) still receives a non-sandboxed reply as before
        m_u = self.send("unthreaded", cid="cid-plain")[1]["message"]
        self.assertIsNone(m_u.get("thread"))
        run_wb("chat", "claim", m_u["id"], "--by", b.key)
        run_wb("chat", "ack", m_u["id"], "--by", b.key, "--how", "now", "--thread", b.thread)
        rep_u = b.say("Answered unthreaded.", m_u["id"])
        chat.turn_ended([m_u["id"]], by=b.key, thread=b.thread)
        wu = chat.wait_state(m_u["id"], "user")
        self.assertEqual(([r["id"] for r in wu["replies"]], wu["done"]), ([rep_u["id"]], True))

    def test_a_mid_turn_request_on_a_live_terminal_thread_never_takes_the_earlier_turns_reply_or_end(self):
        # #1950 (2026-12-08): a second request sent mid-turn on a live terminal thread previously
        # read the earlier turn's reply and turn end as its own; wait_state's unified rule and
        # ask_workbench.py's follow both hold for the request's own answer, and `--to` adoption stays green
        a = self.host("claude", "sid-A")
        b = self.host("claude", "sid-B")
        t_a = chat.thread_record(a.thread)
        store.write_json(chat.chat_dir() / "listener.json", {
            "session": a.key, "pid": t_a["events"], "start": t_a["events_start"],
            "parent": a.pid, "machine": store.machine(), "cwd": self.tmp.name, "busy": True})
        agent = chat.agent_add("hermes")
        self.assertTrue(chat.token_lend("hermes", a.thread))
        m0 = self.send("first task", a.thread, cid="cid-m0", tok=agent)[1]["message"]
        self.assertEqual(a.poll(), ["first task"])
        script = Path(__file__).resolve().parent.parent / "skill/agents/ask-workbench/scripts/ask_workbench.py"
        env = {"PATH": os.environ.get("PATH", ""), "WORKBENCH_URL": f"http://localhost:{self.port}",
               "WORKBENCH_TOKEN": agent}
        proc = subprocess.Popen([sys.executable, "-I", str(script), "--thread", a.thread,
                                 "second task", "--timeout", "30"],
                                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (proc.kill(), proc.wait()) if proc.poll() is None else None)
        deadline = time.monotonic() + 10
        m1 = None
        while time.monotonic() < deadline:
            m1 = next((m for m in chat.open_work()["messages"].values() if m.get("text") == "second task"), None)
            if m1 is not None:
                break
            time.sleep(0.05)
        self.assertIsNotNone(m1)
        # Turn 1 finishes m0 while m1 still waits: wait_state(m1) is not done and follow prints nothing
        r0 = a.say("Done m0.", m0["id"])
        a.end_turn()
        w1 = chat.wait_state(m1["id"], "hermes")
        self.assertEqual(([r["id"] for r in w1["replies"]], w1["done"]), ([r0["id"]], False))
        began = time.monotonic()
        code, w_hold = self.call("GET", f"/api/wait?after={m1['id']}&timeout=1.5", tok=agent)
        # GET /api/wait returns r0 on the initial look if not yet consumed, or holds when polled from r0;
        # follow skips r0 and holds on m1 without exiting
        self.assertEqual((code, w_hold["done"]), (200, False))
        self.assertIsNone(proc.poll())
        # Turn 2 takes m1, answers it, and ends: follow prints only m1's answer and exits 0
        self.assertEqual(a.poll(), ["second task"])
        r1 = a.say("Done m1.", m1["id"])
        a.end_turn()
        out, err = proc.communicate(timeout=20)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(out.strip(), "Done m1.")
        self.assertNotIn("Done m0.", out)
        self.assertEqual([r["id"] for r in chat.wait_state(m1["id"], "hermes")["replies"]], [r0["id"], r1["id"]])
        self.assertTrue(chat.wait_state(m1["id"], "hermes")["done"])
        # `--to <after>` adoption by another session still completes the wait
        m_adopt = self.send("adopt me", a.thread, cid="cid-adopt-1950", tok=agent)[1]["message"]
        rep = b.say("Adopted by B.", m_adopt["id"])
        chat.turn_ended([], by=b.key, thread=b.thread)
        wa = chat.wait_state(m_adopt["id"], "hermes")
        self.assertEqual(([r["id"] for r in wa["replies"]], wa["done"]), ([rep["id"]], True))

    def test_an_unthreaded_request_and_an_unstamped_reply_never_take_another_conversations_reply_or_turn_end(self):
        # #1951 (2026-12-08): Path A (unthreaded request with interim reply in t1 while t2 replies and ends)
        # and Path B (advancing `after` to an unstamped `--to` reply in t1 while t2 replies and ends)
        a = self.host("claude", "sid-A")
        b = self.host("claude", "sid-B")
        t_a = chat.thread_record(a.thread)
        store.write_json(chat.chat_dir() / "listener.json", {
            "session": a.key, "pid": t_a["events"], "start": t_a["events_start"],
            "parent": a.pid, "machine": store.machine(), "cwd": self.tmp.name, "busy": True})
        agent = chat.agent_add("hermes")
        self.assertTrue(chat.token_lend("hermes", a.thread))
        self.assertTrue(chat.token_lend("hermes", b.thread))
        # Path A: unthreaded request (ta == "")
        m_q = self.send("unthreaded q", cid="cid-1951-a", tok=agent)[1]["message"]
        self.assertIsNone(m_q.get("thread"))
        chat.ack(m_q["id"], a.key)                                        # no --thread on receipt: ta stays ""
        r_q1 = a.say("Working on q.", m_q["id"])
        m_b = self.send("work on B", b.thread, cid="cid-1951-b", tok=agent)[1]["message"]
        self.assertEqual(b.poll(), ["work on B"])
        b.say("B finished.", m_b["id"])
        b.end_turn()
        self.assertFalse(chat.wait_state(m_q["id"], "hermes")["done"])
        began = time.monotonic()
        code, w_hold = self.call("GET", f"/api/wait?after={r_q1['id']}&timeout=1.5", tok=agent)
        self.assertEqual((code, w_hold["replies"], w_hold["done"]), (200, [], False))
        self.assertGreaterEqual(time.monotonic() - began, 1.2)
        # ask_workbench.py --after m_q skips B's reply and prints only q's replies
        script = Path(__file__).resolve().parent.parent / "skill/agents/ask-workbench/scripts/ask_workbench.py"
        env = {"PATH": os.environ.get("PATH", ""), "WORKBENCH_URL": f"http://localhost:{self.port}",
               "WORKBENCH_TOKEN": agent}
        proc = subprocess.Popen([sys.executable, "-I", str(script), "--after", m_q["id"], "--timeout", "30"],
                                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (proc.kill(), proc.wait()) if proc.poll() is None else None)
        time.sleep(0.4)
        self.assertIsNone(proc.poll())
        r_q2 = a.say("Q done.", m_q["id"])
        chat.turn_ended([m_q["id"]], by=a.key, thread=a.thread)
        out, err = proc.communicate(timeout=20)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(out.split(), ["Working", "on", "q.", "Q", "done."])
        self.assertNotIn("B finished.", out)
        self.assertTrue(chat.wait_state(m_q["id"], "hermes")["done"])
        # Path B: advancing `after` to an unstamped `--to` reply infers `a.thread` from `re`
        m_t1 = self.send("threaded t1", a.thread, cid="cid-1951-t1", tok=agent)[1]["message"]
        self.assertEqual(a.poll(), ["threaded t1"])
        r_t1 = chat.send("Unstamped interim.", "claude", re=[m_t1["id"]], to=["hermes"], turn_by=a.key)
        self.assertNotIn("thread", r_t1)
        m_b2 = self.send("more on B", b.thread, cid="cid-1951-b2", tok=agent)[1]["message"]
        self.assertEqual(b.poll(), ["more on B"])
        b.say("B2 finished.", m_b2["id"])
        b.end_turn()
        w_pb = chat.wait_state(r_t1["id"], "hermes")
        self.assertEqual((w_pb["replies"], w_pb["done"]), ([], False))
        began = time.monotonic()
        code, w_pb_hold = self.call("GET", f"/api/wait?after={r_t1['id']}&timeout=1.5", tok=agent)
        self.assertEqual((code, w_pb_hold["replies"], w_pb_hold["done"]), (200, [], False))
        self.assertGreaterEqual(time.monotonic() - began, 1.2)
        r_t1_fin = a.say("T1 finished.", m_t1["id"])
        a.end_turn()
        w_pb2 = chat.wait_state(r_t1["id"], "hermes")
        self.assertEqual(([r["id"] for r in w_pb2["replies"]], w_pb2["done"]), ([r_t1_fin["id"]], True))
        # cross-thread unthreaded ask_workbench.py follow with 0 replies in t1 while t2 replies and ends
        proc2 = subprocess.Popen([sys.executable, "-I", str(script), "unthreaded q2", "--timeout", "30"],
                                 env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (proc2.kill(), proc2.wait()) if proc2.poll() is None else None)
        deadline = time.monotonic() + 10
        m_q2 = None
        while time.monotonic() < deadline:
            m_q2 = next((m for m in chat.open_work()["messages"].values() if m.get("text") == "unthreaded q2"), None)
            if m_q2 is not None:
                break
            time.sleep(0.05)
        self.assertIsNotNone(m_q2)
        m_b3 = self.send("work on B3", b.thread, cid="cid-1951-b3", tok=agent)[1]["message"]
        self.assertEqual(b.poll(), ["work on B3"])
        b.say("B3 finished.", m_b3["id"])
        b.end_turn()
        time.sleep(0.5)
        self.assertIsNone(proc2.poll())
        chat.ack(m_q2["id"], a.key)
        a.say("Q2 done.", m_q2["id"])
        chat.turn_ended([m_q2["id"]], by=a.key, thread=a.thread)
        out2, err2 = proc2.communicate(timeout=20)
        self.assertEqual(proc2.returncode, 0, err2)
        self.assertEqual(out2.strip(), "Q2 done.")
        self.assertNotIn("B3 finished.", out2)

    def test_unthreaded_ask_workbench_ignores_other_conversations_replies_before_and_after_receipt_claim(self):
        # #1956 (2026-12-08): wait_state resolves an inbound row's conversation from its active
        # receipt (`receipts.jsonl`) as well as `thread` and `re`, scoping both unclaimed (`ta == ""`)
        # and receipt-claimed unthreaded requests away from other conversations' replies (both when
        # `threads_shown()` is True with unstamped `--to` replies and when False via `unstamped`),
        # and `ask_workbench.py`'s `follow` never advances `poll_after` while unthreaded
        a = self.host("claude", "sid-A")
        b = self.host("claude", "sid-B")
        t_a = chat.thread_record(a.thread)
        store.write_json(chat.chat_dir() / "listener.json", {
            "session": a.key, "pid": t_a["events"], "start": t_a["events_start"],
            "parent": a.pid, "machine": store.machine(), "cwd": self.tmp.name, "busy": True})
        agent = chat.agent_add("hermes")
        self.assertTrue(chat.token_lend("hermes", a.thread))
        self.assertTrue(chat.token_lend("hermes", b.thread))
        script = Path(__file__).resolve().parent.parent / "skill/agents/ask-workbench/scripts/ask_workbench.py"
        env = {"PATH": os.environ.get("PATH", ""), "WORKBENCH_URL": f"http://localhost:{self.port}",
               "WORKBENCH_TOKEN": agent}
        # 1) threads_shown() is True: unstamped `--to` reply in t2 (M2 taken via receipt by b.thread)
        proc = subprocess.Popen([sys.executable, "-I", str(script), "unthreaded req 1", "--timeout", "15"],
                                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (proc.kill(), proc.wait()) if proc.poll() is None else None)
        deadline = time.monotonic() + 10
        m1 = None
        while time.monotonic() < deadline:
            m1 = next((m for m in chat.open_work()["messages"].values() if m.get("text") == "unthreaded req 1"), None)
            if m1 is not None:
                break
            time.sleep(0.05)
        self.assertIsNotNone(m1)
        m2 = self.send("unthreaded b2", cid="cid-1956-b2", tok=agent)[1]["message"]
        chat.ack(m2["id"], b.key, thread=b.thread)
        r2 = chat.send("B unstamped.", "claude", re=[m2["id"]], to=["hermes"], turn_by=b.key)
        self.assertNotIn("thread", r2)
        chat.turn_ended([m2["id"]], by=b.key, thread=b.thread)
        # Before a claims m1 (ta == ""): B unstamped. belongs to b.thread via m2's receipt
        self.assertEqual(chat.wait_state(m1["id"], "hermes"), {"replies": [], "done": False})
        # After a claims m1 via receipt (ta == a.thread): B's replies still stay excluded
        chat.ack(m1["id"], a.key, thread=a.thread)
        m2_2 = self.send("unthreaded b2_2", cid="cid-1956-b2-2", tok=agent)[1]["message"]
        chat.ack(m2_2["id"], b.key, thread=b.thread)
        chat.send("B2 unstamped.", "claude", re=[m2_2["id"]], to=["hermes"], turn_by=b.key)
        chat.turn_ended([m2_2["id"]], by=b.key, thread=b.thread)
        self.assertEqual(chat.wait_state(m1["id"], "hermes"), {"replies": [], "done": False})
        self.assertIsNone(proc.poll())
        a.say("A finished 1.", m1["id"])
        chat.turn_ended([m1["id"]], by=a.key, thread=a.thread)
        out, err = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(out.strip(), "A finished 1.")
        self.assertNotIn("B unstamped.", out)
        self.assertNotIn("B2 unstamped.", out)
        # 2) threads_shown() is False (b on standby -> unstamped() strips `thread` on replies)
        chat.thread_mark("standby", "claude", "sid-B")
        self.assertFalse(chat.threads_shown())
        proc2 = subprocess.Popen([sys.executable, "-I", str(script), "unthreaded req 2", "--timeout", "8"],
                                 env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (proc2.kill(), proc2.wait()) if proc2.poll() is None else None)
        deadline = time.monotonic() + 10
        m1_2 = None
        while time.monotonic() < deadline:
            m1_2 = next((m for m in chat.open_work()["messages"].values() if m.get("text") == "unthreaded req 2"), None)
            if m1_2 is not None:
                break
            time.sleep(0.05)
        self.assertIsNotNone(m1_2)
        m_s = self.send("unthreaded bs", cid="cid-1956-bs", tok=agent)[1]["message"]
        chat.ack(m_s["id"], b.key, thread=b.thread)
        b.say("B standby.", m_s["id"])
        chat.turn_ended([m_s["id"]], by=b.key, thread=b.thread)
        self.assertEqual(chat.wait_state(m1_2["id"], "hermes"), {"replies": [], "done": False})
        # Also test ask_workbench.py's follow guard when an unclaimed message gets an unstamped reply
        # first and is then claimed by b.thread: cur_thread is unset so poll_after must not advance
        m_other = self.send("unclaimed other", cid="cid-1956-other", tok=agent)[1]["message"]
        chat.send("Other unstamped.", "claude", re=[m_other["id"]], to=["hermes"])
        time.sleep(0.3)
        chat.ack(m_other["id"], b.key, thread=b.thread)
        self.assertIsNone(proc2.poll())
        chat.ack(m1_2["id"], a.key, thread=a.thread)
        a.say("A finished 2.", m1_2["id"])
        chat.turn_ended([m1_2["id"]], by=a.key, thread=a.thread)
        out2, err2 = proc2.communicate(timeout=15)
        self.assertEqual(proc2.returncode, 0, err2)
        self.assertEqual(out2.strip(), "A finished 2.")
        self.assertNotIn("B standby.", out2)
        self.assertNotIn("Other unstamped.", out2)

    def test_plain_single_listener_chat_with_no_threads_behaves_unchanged(self):
        # #1956 (2026-12-08): plain single-listener `#chat` with no threads in threads.jsonl
        # keeps every unthreaded reply (both with `re` and without `re`) and turn end identically
        self.assertEqual(chat.threads(live=False), [])
        store.write_json(chat.chat_dir() / "listener.json", {
            "session": "plain-s1", "cwd": self.tmp.name, "pid": os.getpid(), "machine": store.machine()})
        agent = chat.agent_add("hermes")
        m0 = self.send("first plain", cid="cid-plain-0", tok=agent)[1]["message"]
        chat.ack(m0["id"], "plain-s1")
        m1 = self.send("second plain", cid="cid-plain-1", tok=agent)[1]["message"]
        chat.ack(m1["id"], "plain-s1")
        r_no_re = chat.send("Interim no re.", "claude", to=["hermes"], turn_by="plain-s1")
        r_other_re = chat.send("Reply to m0.", "claude", re=[m0["id"]], to=["hermes"], turn_by="plain-s1")
        w0 = chat.wait_state(m1["id"], "hermes")
        self.assertEqual(([r["id"] for r in w0["replies"]], w0["done"]),
                         ([r_no_re["id"], r_other_re["id"]], False))
        r_m1 = chat.send("Reply to m1.", "claude", re=[m1["id"]], to=["hermes"], turn_by="plain-s1")
        self.assertFalse(chat.wait_state(m1["id"], "hermes")["done"])
        chat.turn_ended([m1["id"]], by="plain-s1")
        w1 = chat.wait_state(m1["id"], "hermes")
        self.assertEqual(([r["id"] for r in w1["replies"]], w1["done"]),
                         ([r_no_re["id"], r_other_re["id"], r_m1["id"]], True))
        code, got = self.call("GET", f"/api/wait?after={m1['id']}&timeout=0", tok=agent)
        self.assertEqual(code, 200)
        self.assertEqual(([r["id"] for r in got["replies"]], got["done"]),
                         ([r_no_re["id"], r_other_re["id"], r_m1["id"]], True))
        self.assertTrue(all("thread" not in r for r in got["replies"]))


class Owed(Base):
    """Owed answers on disk (#1705, the threads plan's durable obligations): what a conversation
    still owes the web chat is read from the files (its receipts, the tasks it started), never its
    host's memory alone, so a compaction, a /clear, a crash or an adoption keeps it; `wb chat owed`
    lists it, `wb status` says it in one `owed:` line only when something is owed, and a task's
    notice says it to whoever owns the task. The hosts' halves: register.test.tsx's and
    upkeep.test.ts's #1705 tests (the line kept with no task open)."""

    def setUp(self):
        super().setUp()
        chat.chat_dir()
        self.claude = self.proc()                       # the conversation's Claude Code process
        chat.thread_register("claude", "s1", self.claude, events=self.proc(), cwd=str(self.repo))
        self.tid = "claude:s1"

    def proc(self) -> int:
        p = subprocess.Popen(["sleep", "300"])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p.pid

    def shell(self, session="s1", pid=None) -> dict:
        """Claude Code's Bash in that session."""
        return {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": session, "CLAUDE_PID": str(pid or self.claude)}

    def wb(self, *argv, session="s1", pid=None) -> str:
        with mock.patch.dict(os.environ, self.shell(session, pid)):
            return run_wb(*argv)

    def given(self, text, frm="hermes", how="now") -> str:
        """A message the conversation's host delivered (the mod's ack: its key, --thread)."""
        m = chat.send(text, frm, **({} if frm == "user" else {"role": "agent"}))
        chat.ack(m["id"], "key-1", how, self.tid)
        return m["id"]

    def status_lines(self, *argv, **kw) -> list[str]:
        return [x for x in self.wb("status", *argv, **kw).splitlines() if x.startswith("owed:")]

    def test_an_agents_message_delivered_into_a_busy_turn_is_owed_until_a_reply_to_it(self):
        mid = self.given("status of the login fix?", how="into")
        self.assertEqual([o["id"] for o in json.loads(self.wb("chat", "owed", "--json"))], [mid])
        out = self.wb("chat", "owed")
        self.assertIn(f"{mid} agent hermes", out)
        self.assertIn('"status of the login fix?"', out)
        self.assertEqual(len(lines := self.status_lines()), 1)
        self.assertTrue(lines[0].startswith(f"owed: {mid} (agent hermes): answer each with `wb chat reply --to <id>`"))
        self.wb("chat", "reply", "--text", "a report to the user")       # the turn's plain reply: the user's
        self.assertEqual([o["id"] for o in json.loads(self.wb("chat", "owed", "--json"))], [mid])
        # a resume in a new process (a crash): the same conversation, still owed
        again = self.proc()
        self.assertEqual(chat.thread_register("claude", "s1", again, events=self.proc())[1], "attach")
        self.assertIn(mid, self.wb("chat", "owed", pid=again))
        self.wb("chat", "reply", "--to", mid, "--text", "merged in abc123", pid=again)
        self.assertEqual(self.wb("chat", "owed", pid=again), "nothing owed\n")
        self.assertEqual(self.status_lines(pid=again), [])

    def test_nothing_owed_says_nothing_and_the_users_own_message_is_owed_only_while_away(self):
        # the GPU-only guarantee (#1694): a message answered, or none, adds no line to wb status
        before = self.wb("status")
        self.assertNotIn("owed", before)
        mid = self.given("status?", frm="user")
        self.wb("chat", "reply", "--text", "all green")                  # the turn's reply: re it
        chat.went_away("key-1")
        self.assertEqual(self.wb("status"), before)
        self.assertEqual(self.wb("chat", "owed"), "nothing owed\n")
        self.assertEqual(self.wb("chat", "owed", "--json"), "[]\n")
        # one the turn ended without answering (an interrupt): owed while the user is away
        late = self.given("and the docs?", frm="user")
        self.assertEqual([o["id"] for o in json.loads(self.wb("chat", "owed", "--json"))], [late])
        chat.back()                                                     # back at the terminal: answered there
        self.assertEqual(self.wb("status"), before)
        self.assertNotIn(mid, self.wb("chat", "owed"))

    def test_a_task_started_for_a_message_records_it_and_owes_it_past_a_compaction_and_a_clear_until_the_work_ends(self):
        mid = self.given("fix the login bug in ~/src/app")
        self.wb("chat", "reply", "--to", mid, "--text", "On it")         # answered for now
        self.assertEqual(self.wb("chat", "owed"), "nothing owed\n")
        os.environ["FAKE_SCENARIO"] = "ok"
        self.wb("start", "t1", "--spec", str(self.spec), "--repo", str(self.repo), "--model", "mimo")
        spec = store.Task("t1").spec
        self.assertEqual((spec["chat"], spec["asked_by"]), ([mid], "hermes"))
        # owed while the work runs, whatever the conversation forgot: a compaction's first block
        # is the mod's `wb status` (its own call: --repo and the session's ids, no Claude variables)
        line = [x for x in run_wb("status", "--repo", str(self.repo), "--session", "s1").splitlines()
                if x.startswith("owed:")]
        self.assertEqual(line, [f"owed: {mid} (agent hermes; when t1 ends): answer each with `wb chat reply --to <id>` "
                                "(wb chat owed lists them)"])
        # a /clear: a new session id in the same process, the same conversation
        self.assertEqual(chat.thread_register("claude", "s1b", self.claude, events=self.proc())[1], "alias")
        self.assertIn("its task t1 is open: answer once it ends", self.wb("chat", "owed", session="s1b"))
        wait_phase("t1", {"review"})
        row = [r for r in store.notices() if r.get("task") == "t1" and r["kind"] == "review"][-1]
        self.assertIn(f"Asked from the web chat: {mid} (agent hermes) waits for this work's outcome", row["text"])
        self.assertIn(f"`wb chat reply --to {mid} --text", row["text"])
        store.Task("t1").set_status(phase="discarded")
        self.assertIn("its task t1 ended", self.wb("chat", "owed", session="s1b"))   # "On it" came before the end
        self.wb("chat", "reply", "--to", mid, "--text", "fixed: branch wb/t1", session="s1b")
        self.assertEqual(self.wb("chat", "owed", session="s1b"), "nothing owed\n")

    def test_an_adopting_session_owes_what_the_gone_sessions_task_recorded(self):
        gone = subprocess.Popen(["true"])
        gone.wait()
        mid = self.given("refactor the parser")
        t = store.Task("t-orphan")
        t.dir.mkdir(parents=True)
        store.write_json(t.dir / "task.json", {"name": "t-orphan", "created_at": store.now(), "repo": str(self.repo),
                                               "cwd": str(self.repo), "session": "s1", "claude_pid": gone.pid,
                                               "chat": [mid], "asked_by": "hermes"})
        t.set_status(phase="running", round=1)
        b = self.proc()                                                  # a fresh `claude`: its own conversation
        chat.thread_register("claude", "s2", b, events=self.proc(), cwd=str(self.repo))
        self.assertIn("adopted t-orphan", run_wb("adopt", "t-orphan", "--session", "s2", "--pid", str(b)))
        got = json.loads(self.wb("chat", "owed", "--json", session="s2", pid=b))
        self.assertEqual([(o["id"], o["tasks"]) for o in got], [(mid, ["t-orphan"])])
        # an answer while the work still runs ("picked it up") leaves its outcome owed
        self.wb("chat", "reply", "--to", mid, "--text", "picked it up", session="s2", pid=b)
        self.assertEqual([o["id"] for o in json.loads(self.wb("chat", "owed", "--json", session="s2", pid=b))], [mid])
        self.assertEqual(len(self.status_lines("--repo", str(self.repo), "--session", "s2")), 1)
        # its notice says it to the session that owns it now
        self.assertIn(f"--to {mid}", t.notify("review", "task t-orphan: done")["text"])
        # another conversation's own receipts are never this one's
        other = self.given("only s1's", how="into")
        self.assertNotIn(other, self.wb("chat", "owed", session="s2", pid=b))
        self.assertIn(other, self.wb("chat", "owed", "--thread", self.tid))


if __name__ == "__main__":
    unittest.main()
