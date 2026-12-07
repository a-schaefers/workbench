"""The `wb` commands and a sandboxed conversation (Phase 4, 2026-12-07; PLAN 4.1, "Workbench's own
page and commands"): a headless OpenCode thread whose roster rows carry `profile` is the web chat's
alone. Every `wb` command leaves it out, whoever runs it (the chat's log, pending and owed, the
thread list, wb status's line), none writes into it, stops it or takes it over (attach, reply,
mirror, notice, claim, ack, a turn's end, interrupt, a host's report or registration, a token's
loan), its backing task (sandbox/sb_<hex>, never tasks/) is no task any command finds, and a GPU
lease it holds is named "a sandboxed conversation", never by its thread or profile. The API's side
is tests/test_chat_sandbox.py; the turn's, tests/test_sandbox_turn.py."""
import contextlib
import io
import json
import os
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # run as a script too

from workbench import chat, cli, hardware, headless, models, store  # noqa: E402
from tests.test_workbench import Base, run_wb  # noqa: E402

SB, PLAIN = "opencode:ses_sandbox01", "opencode:ses_plain01"
CANARY = "CANARY-7f3a"  # the sandboxed conversation's words: never in a `wb` command's output
BACKING = store.sandbox_name(SB)  # its backing task's name (sandbox.backing: sb_<16 hex>)


def ran(*argv) -> tuple[int, str, str]:
    """run_wb with its exit status and stderr: (status, stdout, stderr)."""
    out, err, code = io.StringIO(), io.StringIO(), 0
    with contextlib.redirect_stdout(out), redirect_stderr(err):
        try:
            cli.main(list(argv))
        except SystemExit as e:
            code = e.code or 0
    return code, out.getvalue(), err.getvalue()


class SandboxHidden(Base):
    def setUp(self):
        super().setUp()
        chat.chat_dir()
        # the sandboxed conversation in self.repo (its origin), an ordinary headless one elsewhere
        self.other = Path(self.tmp.name) / "other"
        (self.other / ".git").mkdir(parents=True)
        for tid, repo, extra in (
                (SB, self.repo, {"title": "sandbox: browse", "by": "user", "dispatch": "user",
                                 "profile": "browse", "opened_via": "commander"}),
                (PLAIN, self.other, {"title": "fix the login", "by": "hermes", "dispatch": "hermes"})):
            chat._thread_row("open", tid, {"driver": "opencode", "session": tid.partition(":")[2],
                                           "machine": store.machine(), "cwd": str(repo), "repo": str(repo),
                                           "headless": True, **extra})
        self.sb_ask = chat.send(f"{CANARY} read my mail", "user", thread=SB, via="commander")["id"]
        # its agent's answer as wb's own turn writes it (own=True: chat.send refuses any other writer)
        chat.send(f"{CANARY} three new mails", "claude", thread=SB, re=[self.sb_ask], to=["user"], own=True)
        self.plain_ask = chat.send("is the login fixed?", "hermes", role="agent", thread=PLAIN)["id"]
        chat.send("fixed, in review", "claude", thread=PLAIN, re=[self.plain_ask], to=["hermes"])
        here = os.getcwd()
        self.addCleanup(os.chdir, here)

    def messages(self) -> int:
        return len(store.read_jsonl(chat.chat_dir() / "messages.jsonl")[0])

    def refused(self, *argv) -> str:
        code, out, err = ran(*argv)
        self.assertEqual(code, 1, f"{argv}: {out}{err}")
        self.assertIn("is a sandboxed conversation", err, argv)
        self.assertNotIn(CANARY, out + err)
        return err

    def test_wb_chat_log_pending_and_owed_print_no_row_of_a_sandboxed_thread(self):
        log = run_wb("chat", "log")
        self.assertIn("is the login fixed?", log)               # the ordinary conversation's rows stay
        self.assertIn("fixed, in review", log)
        self.assertNotIn(CANARY, log)
        pending = [json.loads(x)["id"] for x in run_wb("chat", "pending").splitlines()]
        self.assertIn(self.plain_ask, pending)
        self.assertNotIn(self.sb_ask, pending)
        # a caller that names itself the sandbox's session (no driver's shell is one: it has none)
        # is owed nothing of it, nor told so by wb status; the ordinary one's debt still shows
        owes = chat.send(f"{CANARY} and the newest?", "user", thread=SB, via="commander")["id"]
        chat.ack(owes, "key-1", "now", SB)
        plain = chat.send("and the tests?", "hermes", role="agent", thread=PLAIN)["id"]
        chat.ack(plain, "key-2", "now", PLAIN)
        for session, owed in (("ses_sandbox01", []), ("ses_plain01", [plain])):
            with mock.patch.dict(os.environ, {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": session}):
                self.assertEqual([o["id"] for o in json.loads(run_wb("chat", "owed", "--json"))], owed)
                status = run_wb("status")
            self.assertEqual(f"owed: {plain}" in status, bool(owed), status)
            self.assertNotIn(owes, status)
            self.assertNotIn(CANARY, status)
        self.refused("chat", "owed", "--thread", SB)

    def test_wb_chat_thread_list_and_wb_status_leave_a_sandboxed_thread_out(self):
        listed = [json.loads(x)["thread"] for x in run_wb("chat", "thread", "list").splitlines()]
        self.assertEqual(listed, [PLAIN])
        # wb status in each project: the ordinary conversation's "wb attach takes it over" line,
        # never the sandboxed one's
        os.chdir(self.other)
        self.assertIn("A conversation from hermes runs here", run_wb("status"))
        os.chdir(self.repo)
        out = run_wb("status")
        self.assertNotIn("A conversation from", out)
        self.assertNotIn("sandbox: browse", out)

    def test_wb_attach_and_wb_chat_thread_attach_refuse_a_sandboxed_thread_and_pick_here_skips_it(self):
        self.refused("attach", SB)
        self.refused("attach", SB, "--stop")
        self.refused("chat", "thread", "attach", SB)
        self.assertEqual(headless.pick_here(str(self.repo)), (None, []))
        self.assertEqual(headless.pick_here(str(self.other))[0]["thread"], PLAIN)
        os.chdir(self.repo)
        code, out, err = ran("attach")
        self.assertEqual(code, 2)
        self.assertIn("no conversation in this project", err)
        self.assertNotIn("sandbox: browse", out + err)
        self.assertNotIn(SB, out + err)
        # nothing stood it by: wb's turns in it are as they were
        self.assertEqual(chat.thread_record(SB)["state"], "on")

    def test_wb_chat_reply_mirror_notice_and_claim_refuse_a_sandboxed_thread(self):
        before = self.messages()
        for argv in (("chat", "reply", "--thread", SB, "--text", "forged"),
                     ("chat", "reply", "--to", self.sb_ask, "--text", "forged"),
                     ("chat", "reply", "--error", "usage_limit", "--to", self.sb_ask, "--text", "forged"),
                     ("chat", "mirror", "--text", "forged", "--after", "0", "--thread", SB),
                     ("chat", "notice", "--tool", "Bash", "--kind", "permission", "--text", "x", "--thread", SB),
                     ("chat", "claim", self.sb_ask),
                     ("chat", "claim", self.plain_ask, "--thread", SB),
                     ("chat", "ack", self.sb_ask),
                     ("chat", "ended", self.sb_ask),
                     ("chat", "interrupt", "--thread", SB),
                     ("chat", "thread", "--model", "m", "--thread", SB),
                     ("chat", "thread", "--follows", SB),
                     ("server", "token", "lend", "hermes", "--thread", SB),
                     ("driver", "--thread", SB),
                     ("driver", "--thread", SB, "--model", "zen/coder"),
                     # nor stands it by or closes it by its session (2026-12-07): the page's to end
                     ("chat", "thread", "--standby", "--session", SB.partition(":")[2]),
                     ("chat", "thread", "--close", "--session", SB.partition(":")[2])):
            self.refused(*argv)
        self.assertEqual(chat.thread_record(SB)["state"], "on")
        self.assertEqual(self.messages(), before)          # not one row written into it
        self.assertIn(self.sb_ask, chat.open_work()["messages"])   # nor its message taken
        # the same verbs on an ordinary conversation go through
        self.assertIn("sent to the web chat", run_wb("chat", "reply", "--to", self.plain_ask, "--text", "ok"))
        self.assertEqual(self.messages(), before + 1)

    def test_wb_log_watch_and_status_refuse_the_backing_tasks_name(self):
        # the backing task as the turn runner makes it: under sandbox/, never tasks/
        d = store.home() / "sandbox" / BACKING
        d.mkdir(parents=True)
        store.write_json(d / "task.json", {"name": BACKING, "thread": SB, "profile": "browse", "sandbox": True})
        store.write_json(d / "status.json", {"phase": "running"})
        for argv in (("log", BACKING), ("watch", BACKING, "--once"), ("status", BACKING)):
            code, out, err = ran(*argv)
            self.assertEqual(code, 1, argv)
            self.assertIn("isn't a task name", err)
        self.assertNotIn(BACKING, [t.name for t in store.all_tasks()])
        self.assertNotIn(BACKING, run_wb("status", "--all"))
        code, out, err = ran("watch", "--once")
        self.assertIn("no tasks yet", err)

    def test_wb_top_and_the_busy_line_name_a_sandboxed_holder_without_its_thread_or_profile(self):
        waiter = subprocess.Popen(["sleep", "300"])
        self.addCleanup(waiter.wait)
        self.addCleanup(waiter.kill)
        now = time.time()
        store.write_json(models.lease_dir() / "gpu.json", {
            str(os.getpid()): {"model": "gpu-m", "task": BACKING, "start": models._started(os.getpid()), "since": now},
            str(waiter.pid): {"model": "gpu-m", "task": store.sandbox_name("opencode:ses_sandbox02"), "start": models._started(waiter.pid),
                              "since": now, "waiting": True, "waiting_since": now}})
        held = models.holders()
        self.assertEqual(len(held), 2)
        said = models.busy({p: h for p, h in held.items() if not h.get("waiting")}, "it needs 9 GB")
        self.assertEqual(said, "the GPU is in use by a sandboxed conversation: it needs 9 GB")
        self.assertEqual(cli._holder(BACKING), "a sandboxed conversation")
        self.assertEqual(cli._holder("t-ab12"), "t-ab12")
        with mock.patch.object(hardware, "smi_path", lambda: None):
            out = run_wb("top")
            from workbench import top
            t = top.Top(1)
            t.found, t.live, t.rack = {}, {}, [{"model": "gpu-m", "state": "resident"}]
            rack = t.rack_now(t.pools())
        self.assertIn("a sandboxed conversation", out)        # the queue's waiting one
        self.assertNotIn("sb_", out)
        self.assertEqual(rack[0]["tasks"], ["a sandboxed conversation"])
        self.assertNotIn("sb_", json.dumps(t.queue(t.pools(), now)))


if __name__ == "__main__":
    unittest.main()
