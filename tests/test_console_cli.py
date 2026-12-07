"""The operator's log inside the wb commands (cli.py; the design of 2026-12-06: normal logs
everything that should be logged, verbose everything that can be, neither what should not be):
what main's one record of a command cannot say. The runner spawned, a dead one reaped (once), a
SIGKILL, queue admission, a dead start dropped, adopt, takeover, accept's commit and merge,
discard, gc's result, the keep-awake child, detach and each child at verbose, doctor's failures.
Sites: what a line never holds, each through the command that could carry it (a commit's message,
other commits' subjects, a prompt, a URL's password, a setting's value, a notice's text)."""
import io
import json
import os
import subprocess
import sys
import time
import types
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from workbench import audio, cli, console, gitops, images, runner, settings, skills, store, videos
from tests import test_console as tc    # the modules: their test classes would run here too
from tests import test_workbench as tw

SPEC = "CANARY-SPEC the user's private task text"
FEEDBACK = "CANARY-FEEDBACK what the reviewer told the agent"
SUBJECT = "CANARY-SUBJECT a commit's own words"
REASON = "CANARY-REASON why it was dropped"
GRANT = "CANARY-GRANT npm run *"  # a command's pattern: a command line can hold a credential
NOTICE = "CANARY-NOTICE a review's report, the diff in it"
SLUG_PASSWORD = "hunter2CANARYpw"  # in a URL's userinfo, and in the name skills.fetch gives its copy
OURS = (SPEC, FEEDBACK, SUBJECT, REASON, GRANT, NOTICE, SLUG_PASSWORD, "CANARY")


def a_dead_pid() -> int:
    """The pid of a process that ran and is gone (waited for: no zombie keeps the number)."""
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


class Inside(tc.Log):
    """What happens inside a command, each said once where it happens."""

    def said(self, mark: str, text: str) -> list[str]:
        """The log's lines of level ``mark`` (N or V) from wb whose text starts with ``text``."""
        return [b for b in self.bodies() if b.startswith(f"{mark} wb {text}")]

    def half_made(self, name: str) -> store.Task:
        """A task as wb start leaves it with no runner started: queued, no pid."""
        with mock.patch.object(cli, "spawn_runner"):
            self.start(name, "ok")
        return store.Task(name)

    def test_a_start_says_its_runner_and_an_accept_its_commit_and_its_merge(self):
        self.start("t-in", "ok", "--test", tw.TEST_CMD)
        tw.wait_phase("t-in", {"review"})
        spawned = self.said("N", "runner spawned")
        self.assertEqual(len(spawned), 1, self.bodies())
        self.assertRegex(spawned[0], r"^N wb runner spawned task=t-in pid=\d+ model=\S+ role=\S+ side=gpu "
                                     r"round=1 for=start by=terminal$")
        # the machine kept awake for it, or said that nothing here can: one line a run either way
        self.assertEqual(len(self.said("N", "keep-awake ")), 1, self.bodies())
        self.assertEqual(self.said("V", ""), [])  # nothing of the verbose level at normal
        tw.run_wb("accept", "t-in", "-m", "feat: answer", "--merge")
        tip = store.Task("t-in").status["tip"]
        commit = self.said("N", "accept: committed")
        self.assertEqual(len(commit), 1, self.bodies())
        self.assertRegex(commit[0], r"^N wb accept: committed task=t-in commit=[0-9a-f]{7,40} "
                                    r"branch=delegate/t-in merge=merge into=main by=terminal$")
        self.assertTrue(tip.startswith(commit[0].split("commit=")[1].split()[0]))
        # the merge is said once at normal, by git, which names the commit, the head before it and
        # the repo; accept's own line of it is a verbose one (the 2026-12-07 merge: said twice)
        self.assertEqual(self.said("N", "accept: merged"), [], self.bodies())
        merged = [b for b in self.bodies("git") if b.startswith("N git merged ")]
        self.assertEqual(len(merged), 1, self.bodies())
        self.assertRegex(merged[0], r"^N git merged task=t-in how=merge commit=[0-9a-f]{7,40} into=main was=[0-9a-f]{12} repo=\S+$")
        self.assertEqual([b for b in self.bodies("git") if b.startswith("N git committed")], [])  # accept's line says it
        # the command's own record is still the last line, after what happened inside it
        self.assertRegex(self.bodies()[-1], r"^N wb accept t-in --message <\d+ chars> --merge by=terminal exit=0 ")

    def test_an_accept_whose_merge_is_refused_says_so_beside_its_line_on_stderr(self):
        self.start("t-nm", "ok", "--test", tw.TEST_CMD)
        tw.wait_phase("t-nm", {"review"})
        (self.repo / "README.md").write_text("the user's own edit, uncommitted\n")  # the checkout isn't clean
        code, _, err = tc.wb("accept", "t-nm", "-m", SUBJECT, "--merge")
        self.assertEqual(code, cli.NOT_MERGED)
        self.assertIn("wb: not merged: ", err)  # its bytes as before
        refused = self.said("N", "accept: not merged")
        self.assertEqual(len(refused), 1, self.bodies())
        self.assertRegex(refused[0], r"^N wb accept: not merged task=t-nm into=main how=merge err=")
        self.assertEqual(self.said("N", "accept: merged"), [])
        self.assertEqual(len(self.said("N", "accept: committed")), 1)
        self.assertNotIn("CANARY", self.text())  # never the commit's subject

    def test_reap_says_it_once_and_only_when_it_failed_the_task(self):
        task = self.half_made("t-dead")
        self.assertEqual(tc.wb("status")[0], 0)  # inside REAP_GRACE: nothing reaped, nothing said
        self.assertEqual(self.said("N", "reaped"), [])
        tw.backdate("t-dead")
        self.assertEqual(tc.wb("status")[0], 0)  # a read, and it reaps: the reap is said at normal
        self.assertEqual(task.status["phase"], "failed")
        self.assertEqual(self.said("N", "reaped"),
                         ["N wb reaped: the runner is dead, the task failed task=t-dead cause=died round=1 by=terminal"])
        for _ in range(3):  # every later look finds it failed already: the hosts poll, the log does not repeat
            self.assertFalse(cli.reap(task))
            tc.wb("status")
        self.assertEqual(len(self.said("N", "reaped")), 1, self.bodies())
        self.assertNotIn("died without a report", self.text())  # the notice's text stays in notify.jsonl

    def test_reap_says_the_agent_it_killed(self):
        task = self.half_made("t-left")
        task.set_status(agent_pid=4243)
        tw.backdate("t-left")
        with mock.patch.object(cli.models, "runs", return_value=True), \
                mock.patch.object(store, "killpg") as killed:
            self.assertTrue(cli.reap(task))
        killed.assert_called_once_with(4243, cli.signal.SIGKILL)
        self.assertEqual(self.said("N", "killed the agent"),
                         ["N wb killed the agent its dead runner left running (SIGKILL to its group) task=t-left pgid=4243"])

    def stopped(self, task, exits: bool):
        """cli._stop_runner on a runner that is there (no process is signalled: each call is a stand-in)."""
        task.set_status(pid=4242, agent_pid=4243)
        with mock.patch.object(cli, "runner_alive", return_value=True), mock.patch.object(cli.os, "kill") as term, \
                mock.patch.object(cli, "wait_exit", return_value=exits), mock.patch.object(store, "killpg") as killed, \
                mock.patch.object(runner, "sweep"), mock.patch.object(cli.meter, "book_left"), \
                mock.patch.object(runner, "hands_off"):
            cli._stop_runner(task)
        term.assert_called_once_with(4242, cli.signal.SIGTERM)
        return killed

    def test_a_runner_that_ignores_sigterm_is_killed_and_the_log_says_so(self):
        task = self.half_made("t-deaf")
        self.assertFalse(self.stopped(task, exits=True).called)
        self.assertEqual(self.said("N", "the runner ignored"), [])  # stopped on SIGTERM: nothing at normal
        killed = self.stopped(task, exits=False)
        self.assertEqual([c.args[0] for c in killed.call_args_list], [4242, 4243])
        self.assertEqual(self.said("N", "the runner ignored"),
                         ["N wb the runner ignored SIGTERM for 15 s: SIGKILL to its group and its agent's task=t-deaf pid=4242"])
        self.verbose()
        self.stopped(task, exits=True)
        self.assertRegex(self.bodies()[-1], r"^V wb runner stopped on SIGTERM task=t-deaf pid=4242 ms=\d+$")

    def test_detach_says_its_child_at_verbose_and_one_that_cannot_start_at_normal(self):
        scope = mock.patch.object(cli, "runner_scope", return_value=())  # no probe of this machine's logind
        scope.start()
        self.addCleanup(scope.stop)
        argv = [sys.executable, "-c", "pass", "--", tc.PROMPT]
        cli.detach(argv).wait()
        self.assertEqual(self.lines(), [])  # at normal a detached child that started is its own line's (the runner's)
        with self.assertRaises(FileNotFoundError):
            cli.detach([str(Path(self.tmp.name) / "no-such-program"), "--token", tc.AGENT_TOKEN, "--", tc.PROMPT])
        self.assertRegex(self.bodies()[-1], r'^N wb could not start a detached process argv=".*no-such-program --token '
                                            r'<\d+ chars> -- <\d+ chars>" err="FileNotFoundError: \[Errno 2\] ')
        self.verbose()
        proc = cli.detach(argv, cwd=self.tmp.name)
        proc.wait()
        self.assertRegex(self.bodies()[-1], rf'^V wb detached argv="\S+ -c <\d+ chars> -- <\d+ chars>" pid={proc.pid} '
                                            r"scope=False cwd=\S+ awake=False$")
        for canary in (tc.PROMPT, tc.AGENT_TOKEN, "CANARY"):
            self.assertNotIn(canary, self.text())

    def test_the_keep_awake_child_is_said_when_it_starts_and_when_nothing_can_start_one(self):
        with mock.patch.object(cli, "awake_how", return_value=""):
            self.assertFalse(cli.keep_awake(4242, f"task {tc.ONE_WORD}"))
        self.assertEqual(self.bodies()[-1], "N wb keep-awake not started: nothing here keeps the machine from "
                                            "idle-sleeping for=4242")
        with mock.patch.object(cli, "awake_how", return_value="caffeinate"), \
                mock.patch.object(cli.subprocess, "Popen", return_value=types.SimpleNamespace(pid=777)) as popen:
            self.assertTrue(cli.keep_awake(4242, f"task {tc.ONE_WORD}"))
        self.assertEqual(popen.call_args.args[0], ["caffeinate", "-i", "-w", "4242"])
        self.assertEqual(self.bodies()[-1], "N wb keep-awake started how=caffeinate pid=777 for=4242")
        with mock.patch.object(cli, "awake_how", return_value="caffeinate"), \
                mock.patch.object(cli.subprocess, "Popen", side_effect=PermissionError(13, "Permission denied")):
            self.assertFalse(cli.keep_awake(4242, f"task {tc.ONE_WORD}"))
        self.assertEqual(self.bodies()[-1], 'N wb keep-awake not started how=caffeinate for=4242 '
                                            'err="PermissionError: [Errno 13] Permission denied"')
        self.assertNotIn("CANARY", self.text())  # never the inhibitor's --why

    def test_a_child_is_a_verbose_line_and_one_that_timed_out_a_normal_one(self):
        r = cli._run_logged([sys.executable, "-c", "import sys; sys.exit(3)"], capture_output=True)
        self.assertEqual(r.returncode, 3)
        self.assertEqual(self.lines(), [])  # a status is often the answer: no failure, nothing at normal
        late = subprocess.TimeoutExpired(["git", "clone", f"https://user:{tc.URL_PASSWORD}@example.com/x.git", "--", tc.PROMPT], 5)
        with mock.patch.object(cli.subprocess, "run", side_effect=late), self.assertRaises(subprocess.TimeoutExpired):
            cli._run_logged(late.cmd, capture_output=True)
        self.assertRegex(self.bodies()[-1], r'^N wb child failed argv="git clone https://\[redacted\]@example.com/x.git '
                                            r'-- <\d+ chars>" err="timed out after 5 s \(git\)" ms=\d+$')
        self.verbose()
        cli._run_logged([sys.executable, "-c", "import sys; sys.exit(3)"], capture_output=True)
        self.assertRegex(self.bodies()[-1], r'^V wb child argv="\S+ -c <\d+ chars>" exit=3 ms=\d+$')
        with mock.patch.object(cli.subprocess, "run", side_effect=FileNotFoundError(2, "No such file or directory", "loginctl")):
            self.assertEqual(cli._loginctl("show-session", "-p", "KillUserProcesses", "--value"), "")
        self.assertRegex(self.bodies()[-1], r'^V wb child failed argv="loginctl show-session -p KillUserProcesses --value" '
                                            r'err="FileNotFoundError: \[Errno 2\] No such file or directory: loginctl" ms=\d+$')
        for canary in (tc.URL_PASSWORD, tc.PROMPT, "CANARY"):
            self.assertNotIn(canary, self.text())

    def test_a_scope_probe_that_fails_is_said_once_at_normal(self):
        failed = subprocess.CompletedProcess(["systemd-run"], 1, b"", b"Failed to connect to bus")
        with mock.patch.object(cli, "in_service", return_value=True), \
                mock.patch.object(cli.shutil, "which", return_value="/usr/bin/systemd-run"), \
                mock.patch.object(cli.subprocess, "run", return_value=failed) as ran:
            self.assertEqual(cli.runner_scope(), ())
            self.assertEqual(cli.runner_scope(), ())  # cached: asked once a process, said once
        self.assertEqual(ran.call_count, 1)
        self.assertEqual(len(self.said("N", "no systemd scope for detached processes")), 1, self.bodies())
        self.assertNotIn("Failed to connect", self.text())  # never a child's output

    def test_a_start_that_waits_says_what_for_and_one_that_runs_at_once_only_at_verbose(self):
        m = types.SimpleNamespace(id="ollama/a-model", kind="gpu")
        ready = {"available": True, "why": ""}
        cli._log_admission("t-q", m, False, "", False, None, ready, False)
        self.assertEqual(self.lines(), [])
        cli._log_admission("t-q", m, False, "t-a, t-b", False, None, ready, False)
        self.assertEqual(self.bodies()[-1], 'N wb queued behind the GPU\'s holders task=t-q model=ollama/a-model holders="t-a, t-b"')
        cli._log_admission("t-q", m, False, "", False, None,
                           {"available": False, "why": f"can't reach its server (said {tc.LONG_RUN})"}, False)
        self.assertEqual(self.bodies()[-1], "N wb queued although its model can't run now task=t-q model=ollama/a-model "
                                            'why="can\'t reach its server (said [redacted])"')  # as foreign text
        cli._log_moved("t-q", "significant", m, "the GPU side", "the role's API model can't run now")
        self.assertEqual(self.bodies()[-1], "N wb start moved to the GPU side: the role's API model can't run now "
                                            "task=t-q role=significant model=ollama/a-model")
        self.verbose()
        cli._log_admission("t-q", m, False, "", False, None, ready, False)
        self.assertEqual(self.bodies()[-1], "V wb admitted: nothing holds it task=t-q model=ollama/a-model")
        self.assertNotIn(tc.LONG_RUN, self.text())

    def test_gc_says_its_counts_and_each_dead_start_it_dropped(self):
        half = store.tasks_dir() / "t-half"
        half.mkdir(parents=True)
        store.write_json(half / cli.STARTING, {"repo": str(self.repo), "pid": a_dead_pid(), "at": store.now(),
                                               "machine": store.machine()})
        self.assertEqual(tc.wb("gc")[0], 0)
        self.assertFalse(half.exists())
        dropped = self.said("N", "dropped a dead half-made start")
        self.assertEqual(len(dropped), 1, self.bodies())
        self.assertRegex(dropped[0], r"^N wb dropped a dead half-made start task=t-half pid=\d+ repo=\S+ worktree=False branch=False$")
        ran = self.said("N", "gc: done")
        self.assertEqual(len(ran), 1, self.bodies())
        self.assertRegex(ran[0], r"^N wb gc: done days=30 by=terminal archived=0 notices=0 runs=0 rules=0 runtime=0 scratch=0 "
                                 r"starts=1 uploads=0 sandboxes=0 slimmed=0 old_notices=0 leftovers=0 branches=0 refs=0$")
        self.assertEqual(json.loads((store.home() / "gc.json").read_text())["starts"], 1)  # as gc.json keeps it
        # a pass that removes nothing (every accept and discard runs one) is a verbose line: its
        # thirteen zeros were the log's most common normal line (the 2026-12-07 merge)
        self.assertEqual(tc.wb("gc")[0], 0)
        self.assertEqual(len(self.said("N", "gc: done")), 1, self.bodies())
        self.verbose()
        self.assertEqual(tc.wb("gc")[0], 0)
        self.assertRegex(self.said("V", "gc: done")[-1], r"^V wb gc: done days=30 by=terminal archived=0 .* refs=0$")

    def test_adopt_says_the_move_and_never_that_the_task_is_this_sessions_already(self):
        task = self.half_made("t-ad")
        old = a_dead_pid()
        store.write_json(task.dir / "task.json", {**task.spec, "session": "ses-old", "claude_pid": old,
                                                  "claude_machine": store.machine()})
        mine = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
        self.addCleanup(mine.wait)
        self.addCleanup(mine.stdin.close)
        for _ in range(2):  # the mod asks again and again
            self.assertEqual(tc.wb("adopt", "t-ad", "--session", "ses-new", "--pid", str(mine.pid))[0], 0)
        self.assertEqual(self.said("N", "adopted"), [
            f"N wb adopted: the task is this session's now task=t-ad driver=claude session=ses-new pid={mine.pid} was_pid={old}"])

    def test_a_takeover_and_a_discard_say_what_became_of_the_task(self):
        self.start("t-to", "ok", "--test", tw.TEST_CMD)
        tw.wait_phase("t-to", {"review"})
        tw.run_wb("takeover", "t-to")
        self.assertEqual(self.said("N", "taken over"), [
            "N wb taken over: its agent stopped, the worktree is the driver's now task=t-to by=terminal was=review"])
        tw.run_wb("discard", "t-to", "--reason", REASON)
        self.assertEqual(self.said("N", "discarded"), ["N wb discarded task=t-to by=terminal branch=deleted"])
        self.assertNotIn("CANARY", self.text())  # never --reason's words

    def test_a_batch_that_goes_on_past_a_refusal_says_each_one(self):
        self.half_made("t-b1")
        self.half_made("t-b2")
        code, _, err = tc.wb("resume", "t-b1", "t-b2")
        self.assertEqual(code, 1)
        self.assertIn("wb: not resumed: t-b1, t-b2", err)
        self.assertEqual(self.said("N", "resume refused"), [
            f'N wb resume refused for one of a batch: the rest go on task={n} said="{n} is queued; wb resume continues '
            'a stopped task"' for n in ("t-b1", "t-b2")])

    def test_a_bail_out_says_which_tasks_it_stopped(self):
        self.half_made("t-s1")
        self.half_made("t-s2")
        code, out, _ = tc.wb("stop", "--all")
        self.assertEqual((code, out[:9]), (0, "stopped: "))
        self.assertEqual(self.said("N", "stop --all: "),
                         ["N wb stop --all: agents stopped, their worktrees kept n=2 tasks=t-s1,t-s2 by=terminal"])
        self.assertEqual(tc.wb("stop", "--all")[1], "stopped: nothing was running\n")
        self.assertEqual(len(self.said("N", "stop --all: ")), 1)  # nothing stopped: its record alone

    def test_a_change_of_the_roles_says_who_made_it_and_never_its_line(self):
        code, out, _ = tc.wb("route", "cap", "5")
        self.assertEqual((code, out[:9]), (0, "changed: "))
        # an ungated change: what changed is routes.py's line, the row's is Settings', who ran it
        # the record's, so this one is verbose (the 2026-12-07 merge: four normal lines a change)
        self.assertEqual(self.said("N", "routes.json changed"), [], self.bodies())
        self.assertEqual([b.split(" by=")[0] for b in self.bodies("routes", "settings", "wb")],
                         ["N routes roles changed cap=$5", "N settings changed key=cap", "N wb route cap 5"])
        self.verbose()
        code, out, _ = tc.wb("route", "cap", "4")
        self.assertEqual((code, out[:9]), (0, "changed: "))
        self.assertEqual(self.said("V", "routes.json changed"), ["V wb routes.json changed by=terminal gated=False"],
                         self.bodies())
        self.assertEqual(tc.wb("route", "cap", "4")[1][:10], "unchanged:")  # nothing written: nothing said
        self.assertEqual(len(self.said("V", "routes.json changed")), 1)
        # a raised cap is a gated change: how it was let through is news, a normal line
        self.assertEqual(tc.wb("route", "cap", "6")[0], 0)
        self.assertEqual(self.said("N", "routes.json changed"),
                         ["N wb routes.json changed by=terminal gated=True topics=spend"], self.bodies())

    def test_a_directory_that_cannot_be_removed_is_said(self):
        left = Path(self.tmp.name) / "left"
        left.mkdir()
        cli._rmtree_said(left, "a refused start's directory")  # removed: nothing to say
        self.assertFalse(left.exists())
        self.assertEqual(self.lines(), [])
        left.mkdir()
        with mock.patch.object(cli.shutil, "rmtree"):  # as ignore_errors leaves one it could not remove
            cli._rmtree_said(left, "a refused start's directory")
        self.assertRegex(self.bodies()[-1], r"^N wb a refused start's directory could not be removed: left behind path=\S+/left$")

    def test_a_media_command_says_its_end_at_normal_and_its_start_at_verbose_never_the_brief(self):
        out = Path(self.tmp.name) / "images" / "now"
        cli._log_media("image", "starts", "an-engine", 4, out, "", brief=console.size(tc.PROMPT))
        self.assertEqual(self.lines(), [])
        cli._log_media("image", "ended", "an-engine", 4, out, "api.example.com")
        self.assertRegex(self.bodies()[-1], r"^N wb image generation ended engine=an-engine n=4 out=\S+/images/now "
                                            r"online=api.example.com$")
        self.verbose()
        cli._log_media("image", "starts", "an-engine", 4, out, "", brief=console.size(tc.PROMPT))
        self.assertRegex(self.bodies()[-1], r'^V wb image generation starts engine=an-engine n=4 out=\S+ brief="\d+ chars, 1 line"$')
        # a timed-out engine's own words are its whole command line, the prompt filled in: never the record's
        late = subprocess.TimeoutExpired(["an-engine", "--prompt", tc.PROMPT], 600)
        self.assertEqual(cli._child_said(late), "timed out after 600 s (an-engine)")
        self.assertIsNone(cli._child_said(RuntimeError("the engine failed")))
        self.assertNotIn("CANARY", self.text())

    def test_doctor_says_each_bad_line_at_normal(self):
        # what a child said, quoted in a line of doctor's: a key with no shape but its length
        with mock.patch.object(cli, "_tool_version", return_value=(False, f"not found (with {tc.LONG_RUN})")):
            code, out, _ = tc.wb("doctor")
        self.assertEqual(code, 1)
        bad = self.said("N", "doctor: BAD")
        self.assertEqual(len(bad), sum(ln.startswith("BAD") for ln in out.splitlines()), self.bodies())
        self.assertRegex(bad[0], r'^N wb doctor: BAD said="opencode not found \(with \[redacted\]\): install OpenCode 2\.x')
        self.assertEqual(self.said("N", "doctor: ok"), [])  # what holds is verbose
        self.assertNotIn(tc.LONG_RUN, self.text())


class Sites(tc.Log):
    """The reviewers' second pass (2026-12-06): each claim of what a line never holds was tested
    on its helper alone, so six leaks put back at the call sites passed. Here each is run through
    the command that could carry it, and the line or the record is read whole."""

    said = Inside.said

    def at_review(self, name: str) -> store.Task:
        self.start(name, "ok", "--test", tw.TEST_CMD)
        tw.wait_phase(name, {"review"})
        return store.Task(name)

    def record(self, words: str) -> str:
        """The last line, which must be the record of the command ``words``."""
        last = self.bodies()[-1]
        self.assertTrue(last.startswith(f"N wb {words} "), last)
        return last

    def test_a_squash_whose_commit_git_refuses_says_not_merged_and_never_the_commits_message(self):
        # the reviewers' experiment: the squash's commit is `git commit -m <accept's message>`, and
        # gitops.merge's "failed and was backed out" sentence quotes that call whole with no argv
        # of its own, so `accept: not merged` held the commit's subject
        self.at_review("t-sq")
        tw.run_wb("next", "t-sq", "--spec", str(self.spec), "-m", "Step one")
        tw.wait_phase("t-sq", {"review"})  # a second step that changes nothing: accept commits nothing new
        (self.repo / "moved.txt").write_text("main moves on\n")  # else the squash is a fast-forward
        gitops.git(self.repo, "add", "moved.txt")
        gitops.git(self.repo, "commit", "-qm", "main moves on")
        lock = self.repo / ".git" / "refs" / "heads" / "main.lock"
        lock.write_text("")  # as a git that died left it: the squash's commit cannot move main
        code, _, err = tc.wb("accept", "t-sq", "-m", f"{SUBJECT}\n\nCANARY-BODY its second paragraph",
                             "--merge-as", "squash")
        lock.unlink()
        self.assertEqual(code, cli.NOT_MERGED)
        self.assertIn(f"-m {SUBJECT}", err)  # stderr as before: the call that failed, as gitops says it
        refused = self.said("N", "accept: not merged")
        self.assertEqual(len(refused), 1, self.bodies())
        self.assertRegex(refused[0], r'^N wb accept: not merged task=t-sq into=main how=squash '
                                     r'err="squashing delegate/t-sq failed and was backed out: git .*-m <\d+ chars>: ')
        # gitops.merge's other sentence keeps only the first line of the call that failed (its
        # back-out failed too): the message's subject without the rest of it, hidden as well
        message = f"{SUBJECT}\n\nCANARY-BODY its second paragraph"
        half = gitops.GitError(f"squashing delegate/t-sq failed (git commit -q --cleanup=verbatim -m {SUBJECT}), "
                               "and the checkout could not be put back")
        self.assertEqual(cli._log_why(half, [message]), "squashing delegate/t-sq failed (git commit -q --cleanup=verbatim "
                                                        f"-m <{len(SUBJECT)} chars>), and the checkout could not be put back")
        self.assertNotIn("CANARY", self.text())

    def test_a_sentence_of_gitops_that_lists_commits_is_said_without_their_subjects(self):
        # put_on_branch's refusal names the commits the branch holds by `%h %s`: other commits'
        # subjects, in a GitError with no argv, which went into the record and the line whole
        task = self.at_review("t-pb")
        g = lambda *a: gitops.git(self.repo, *a)  # noqa: E731
        main = g("rev-parse", "HEAD").strip()
        g("checkout", "-q", "-b", "side")
        (self.repo / "side.txt").write_text("side\n")
        g("add", "side.txt")
        g("commit", "-qm", SUBJECT)
        g("checkout", "-q", "main")
        with self.assertRaises(gitops.GitError) as listed:  # gitops' own sentence, as it makes it
            gitops.put_on_branch(self.repo, "side", main, task.worktree)
        self.assertIn(SUBJECT, str(listed.exception))
        with mock.patch.object(gitops, "put_on_branch", side_effect=listed.exception):
            code, _, err = tc.wb("accept", "t-pb", "-m", "feat: answer")
        self.assertEqual(code, 1)
        self.assertIn(SUBJECT, err)  # its bytes as before
        last = self.record("accept t-pb")
        self.assertRegex(last, r'exit=1 s=\S+ said="side has 1 commit\(s\) the accepted \S+ lacks '
                               r'\(their subjects are not said here\)"$')
        self.assertEqual(self.said("N", "accept failed at its commit"), [])  # it was at review: nothing stopped for it
        # and in a line of its own: an accept --force of a running task, whose failed commit leaves it stuck
        live = self.at_review("t-pf")
        live.set_status(phase="running", pid=None)
        with mock.patch.object(gitops, "put_on_branch", side_effect=listed.exception), \
                mock.patch.object(cli, "_stop_aside", return_value=None):
            self.assertEqual(tc.wb("accept", "t-pf", "-m", "feat: answer", "--force")[0], 1)
        stuck = self.said("N", "accept failed at its commit")
        self.assertEqual(len(stuck), 1, self.bodies())
        self.assertRegex(stuck[0], r'task=t-pf err="side has 1 commit\(s\) the accepted \S+ lacks '
                                   r'\(their subjects are not said here\)"$')
        self.assertEqual(live.status["phase"], "stuck")
        self.assertNotIn("CANARY", self.text())

    def test_a_commit_git_refuses_is_recorded_as_its_call_without_the_message(self):
        self.at_review("t-gc")
        gave = []

        def refuse(worktree, message, *a, **k):  # as gitops.git raises for a commit git refused
            gave.append(message)
            args = ["commit", "-q", "-m", message]
            raise gitops.GitError(f"git {' '.join(args)}: error: gpg failed to sign the data", argv=args,
                                  err="error: gpg failed to sign the data")

        def unanswered(worktree, message, *a, **k):  # as gitops.commit says a signer nobody answered: no argv
            gave.append(message)
            raise gitops.GitError(f"not committed: {gitops.UNLOCK} (git commit -q -m {message}: no answer in 60s)")
        for words in (("next", "t-gc", "--spec", str(self.spec), "-m", SUBJECT), ("accept", "t-gc", "-m", SUBJECT)):
            for commit_all, said in ((refuse, "git commit -q -m <{n} chars>: error: gpg failed to sign the data"),
                                     (unanswered, "not committed: " + " ".join(gitops.UNLOCK.split())
                                      + " (git commit -q -m <{n} chars>: no answer in 60s)")):
                with mock.patch.object(gitops, "commit_all", commit_all):
                    code, _, err = tc.wb(*words)
                self.assertEqual(code, 1, err)
                self.assertIn(SUBJECT, err)  # its bytes as before: git's whole call
                # the message as git had it, trailers and all, is one `<N chars>`: the record's own
                # fallback would hide only the -m the command was given and leave the trailers standing
                self.assertTrue(self.record(f"{words[0]} t-gc").endswith(f'exit=1 s={self.bodies()[-1].split(" s=")[1].split()[0]} '
                                                                         f'said="{said.format(n=len(gave[-1]))}"'), self.bodies()[-1])
                self.assertGreater(len(gave[-1]), len(SUBJECT))
        self.assertNotIn("CANARY", self.text())

    def test_a_timed_out_engine_is_recorded_as_a_timeout_and_never_as_its_command_line(self):
        # str() of a TimeoutExpired is the engine's whole command line: the prompt as the engine
        # was given it (not as wb was: no hiding by value finds it) and whatever key it holds
        self.verbose()
        late = subprocess.TimeoutExpired(["an-engine", "--prompt", f"masterpiece, {tc.PROMPT.upper()}",
                                          "--key", tc.ROUTER_KEY], 600)
        for kind, mod in (("image", images), ("audio", audio), ("video", videos)):
            with mock.patch.object(cli, "_role_engine", return_value="an-engine"), \
                    mock.patch.object(cli, "_media_entry", return_value=("an-engine", {})), \
                    mock.patch.object(cli, "_online", return_value=""), \
                    mock.patch.object(mod, "generate", side_effect=late) as ran:
                code, _, err = tc.wb(kind, tc.PROMPT, "--n", "2")
            self.assertEqual((code, ran.call_count), (1, 1), err)
            self.assertIn("timed out after 600 seconds", err)  # stderr as before
            bodies = self.bodies()
            self.assertRegex(bodies[-1], rf'^N wb {kind} <\d+ chars> .*exit=1 s=\S+ said="timed out after 600 s \(an-engine\)"$')
            starts = [b for b in bodies if b.startswith(f"V wb {kind} generation starts ")]
            self.assertEqual(len(starts), 1, bodies)
            self.assertRegex(starts[0], rf'^V wb {kind} generation starts engine=an-engine n=2 out=\S+ .*'
                                        rf'brief="{len(tc.PROMPT)} chars, 1 line"')
            self.assertEqual([b for b in bodies if f"{kind} generation ended" in b], [])
        text = self.text()
        for canary in (tc.PROMPT, tc.PROMPT.upper(), tc.ROUTER_KEY, "CANARY"):
            self.assertNotIn(canary, text)

    def test_a_skill_import_never_says_its_url_s_password_nor_its_copy_s_name(self):
        # skills.fetch names the copy after its URL, userinfo and all, the `:` and `@` made `-`:
        # a password with no shape left to scrub, which gc and a refused import's line then named
        url = f"https://deploy:{SLUG_PASSWORD}@git.example.com/team/skills.git"
        slug = f"deploy-{SLUG_PASSWORD}-git.example.com-team-skills.git"
        imports = store.home() / "imports"
        late = subprocess.TimeoutExpired(["git", "clone", "-q", "--depth", "1", "--", url, str(imports / slug)], 300)
        with mock.patch.object(skills, "fetch", side_effect=late):
            code, _, err = tc.wb("skill", "import", url)
        self.assertEqual(code, 1)
        self.assertIn("timed out after 300 seconds", err)
        self.assertTrue(self.record("skill import").endswith('said="timed out after 300 s (git)"'), self.bodies()[-1])
        # a dangerous one is refused and its copy removed; one that could not be says where, never which
        root = imports / slug
        (root / "skill").mkdir(parents=True)
        (root / "skill" / "SKILL.md").write_text("---\nname: a-skill\ndescription: A skill.\n---\nDo it.\n")
        with mock.patch.object(skills, "fetch", return_value=(root, {"source": url, "rev": ""}, [root / "skill"])), \
                mock.patch.object(cli.scan, "verdict", return_value="dangerous"), \
                mock.patch.object(cli.shutil, "rmtree"):  # as ignore_errors leaves one it could not remove
            code, _, err = tc.wb("skill", "import", url)
        self.assertEqual((code, err), (1, "wb: refused: don't take anything from this skill\n"))
        left = self.said("N", "a refused skill import's copy")
        self.assertEqual(len(left), 1, self.bodies())
        self.assertRegex(left[0], r"^N wb a refused skill import's copy could not be removed: left behind under=\S+/imports$")
        # gc, 90 days on: the copy by its age
        self.verbose()
        old = time.time() - 90 * 86400
        os.utime(root, (old, old))
        with mock.patch.object(cli.shutil, "rmtree", side_effect=PermissionError(13, "Permission denied", str(root))):
            self.assertEqual(cli._drop_leftovers(30), 0)
        self.assertEqual(self.bodies()[-1], 'V wb gc: a skill import\'s copy not removed days=90 '
                                            'err="PermissionError: Permission denied"')
        self.assertEqual(cli._drop_leftovers(30), 1)
        self.assertFalse(root.exists())
        self.assertEqual(self.bodies()[-1], "V wb gc: an old skill import's copy removed days=90")
        text = self.text()
        for canary in (SLUG_PASSWORD, slug, "CANARY"):
            self.assertNotIn(canary, text)

    def test_a_refused_setting_is_said_without_the_value_asked_for(self):
        # the row's own wb, a child, quotes the whole command in its refusal: How you work's text
        refusal = f"wb: nobody here can say yes: wb settings set how-you-work {tc.NOTE}"
        with mock.patch.object(settings, "apply", return_value={"ok": False, "said": refusal}):
            code, _, err = tc.wb("settings", "set", "how-you-work", tc.NOTE)
        self.assertEqual((code, err), (3, refusal + "\n"))  # its bytes as before
        self.assertEqual(self.said("N", "settings set refused"), [
            'N wb settings set refused key=how-you-work by=terminal '
            f'said="wb: nobody here can say yes: wb settings set how-you-work <{len(tc.NOTE)} chars>"'])
        with mock.patch.object(settings, "dry_run", return_value=(3, "", refusal + "\n")):
            code, _, err = tc.wb("settings", "set", "how-you-work", tc.NOTE, "--dry-run")
        self.assertEqual((code, err), (3, refusal + "\n"))
        self.assertEqual(self.said("N", "settings dry run refused"), [
            'N wb settings dry run refused key=how-you-work exit=3 '
            f'said="wb: nobody here can say yes: wb settings set how-you-work <{len(tc.NOTE)} chars>"'])
        self.assertNotIn("CANARY", self.text())

    def test_a_wait_says_which_notice_it_delivered_and_never_its_text(self):
        self.at_review("t-w")
        path = store.home() / "notify.jsonl"  # a review's notice carries the report, the diff in it
        rows = [json.loads(ln) for ln in path.read_text().splitlines()]
        self.assertEqual([(r["task"], r["kind"]) for r in rows], [("t-w", "review")])
        path.write_text("".join(json.dumps({**r, "text": NOTICE}) + "\n" for r in rows))
        self.verbose()
        code, out, _ = tc.wb("wait", "t-w", "--timeout", "1")
        self.assertEqual((code, out), (0, f"[review] t-w\n{NOTICE}\n"))
        self.assertEqual(self.said("V", "wait delivered"), ["V wb wait delivered a notice task=t-w kind=review"])
        self.assertNotIn("CANARY", self.text())

    def test_files_a_commit_leaves_out_that_cannot_be_listed_are_said(self):
        # read as none: nothing was copied to left-out/, no line named one, and an accept removed
        # the worktree with the only copy, with no word anywhere (the reviewers, 2026-12-06)
        task = self.at_review("t-lo")
        asked = ["ls-files", "--others", "--ignored", "--exclude-standard", "-z", "--", ":(literal)CANARY plan.csv"]
        broken = gitops.GitError(f"git {' '.join(asked)}: fatal: index file corrupt", argv=asked,
                                 err="fatal: index file corrupt")
        before = len(self.lines())
        self.assertEqual(cli._left_out(task, [], False), [])
        self.assertEqual(len(self.lines()), before)  # one that lists says nothing
        with mock.patch.object(gitops, "ignored_files", side_effect=broken):
            self.assertEqual(cli._left_out(task, [], False), [])
        self.assertEqual(self.bodies()[-1], "N wb the files a commit leaves out could not be listed: none is copied or "
                                            'said task=t-lo err="git ls-files --others --ignored --exclude-standard -z -- '
                                            f'<{len(asked[-1])} chars>: fatal: index file corrupt"')
        with mock.patch.object(runner, "hand_left", side_effect=PermissionError(13, "Permission denied")):
            self.assertEqual(cli._left_out(task, [], False), [])
        self.assertEqual(self.bodies()[-1], "N wb the files a commit leaves out could not be listed: none is copied or "
                                            'said task=t-lo err="PermissionError: [Errno 13] Permission denied"')
        self.assertEqual(len(self.lines()), before + 2)
        self.assertNotIn("CANARY", self.text())

    def no_refs(self, code: int):
        """gitops._run, its for-each-ref answering nothing with exit ``code`` (128: git could not read the repo)."""
        real = gitops._run

        def run(cwd, args, *a, **k):
            if args[0] == "for-each-ref":
                return subprocess.CompletedProcess(["git", *args], code, b"", b"fatal: not a git repository\nand more\n"
                                                   if code else b"")
            return real(cwd, args, *a, **k)
        return mock.patch.object(gitops, "_run", run)

    def test_gc_says_the_branches_and_refs_it_recorded_as_gone_loudly_when_git_could_not_list_them(self):
        # a listing that failed read as no ref at all: each task's branch_gone or accepted_ref_gone
        # was set for good, so gc never deleted that branch or ref, and no line said why
        for name in ("t-g1", "t-g2"):
            self.at_review(name)
            tw.run_wb("accept", name, "-m", "feat: answer")  # a plain accept: delegate/<task> stays
        one, two = store.Task("t-g1"), store.Task("t-g2")
        before = len(self.lines())
        self.assertEqual(cli._merged_branches(), 0)  # neither landed: both asked again, nothing recorded
        self.assertEqual(len(self.lines()), before)
        with self.no_refs(128):
            self.assertEqual(cli._merged_branches(), 0)
        self.assertEqual(self.bodies()[-1], "N wb gc: delegate branches read as gone: their tasks are not looked at again "
                                            f'repo={console.where(self.repo)} n=2 tasks=t-g1,t-g2 refs_read=0 exit=128 '
                                            'err="fatal: not a git repository"')
        self.assertIs(one.status["branch_gone"], True)  # as before: the line is all that changed
        self.assertEqual(gitops.git(self.repo, "rev-parse", "--verify", "-q", "refs/heads/delegate/t-g1",
                                    check=False).strip(), one.status["tip"])
        for t in (one, two):
            t.set_status(accepted_ref_gone=None)  # as one accepted before #799
        with self.no_refs(128):
            self.assertEqual(cli._released_refs(), 0)
        self.assertEqual(self.bodies()[-1], "N wb gc: accepted refs read as gone: their tasks are not looked at again "
                                            f'repo={console.where(self.repo)} n=2 tasks=t-g1,t-g2 refs_read=0 exit=128 '
                                            'err="fatal: not a git repository"')
        # git answered and they are not there (the user deleted the branch): verbose
        for t in (one, two):
            t.set_status(branch_gone=None, accepted_ref_gone=None)
        gitops.git(self.repo, "branch", "-D", "delegate/t-g1")
        before = len(self.lines())
        self.assertEqual(cli._merged_branches(), 0)
        self.assertEqual(cli._released_refs(), 0)
        self.assertEqual(len(self.lines()), before)  # nothing at normal
        self.assertIs(one.status["branch_gone"], True)
        self.assertFalse(two.status.get("branch_gone"))
        for t in (one, two):
            t.set_status(branch_gone=None, accepted_ref_gone=None)
        self.verbose()
        self.assertEqual(cli._merged_branches(), 0)
        self.assertEqual(self.bodies()[-1], "V wb gc: delegate branches read as gone: their tasks are not looked at again "
                                            f"repo={console.where(self.repo)} n=1 tasks=t-g1 refs_read=1 exit=0")
        self.assertEqual(cli._released_refs(), 0)
        self.assertEqual(self.bodies()[-1], "V wb gc: accepted refs read as gone: their tasks are not looked at again "
                                            f"repo={console.where(self.repo)} n=2 tasks=t-g1,t-g2 refs_read=0 exit=0")


class Never(tc.Log):
    """Neither level logs what should not be logged: the same flow at verbose, canaries in every text."""

    def test_no_private_text_of_a_tasks_life_reaches_the_log_at_verbose(self):
        self.plant()
        self.verbose()
        self.spec.write_text(f"Write the answer to answer.txt.\n{SPEC}\n")
        self.start("t-can", "fix", "--test", tw.TEST_CMD, "--auto-fix", "0", "--allow", GRANT)
        tw.wait_phase("t-can", {"review"})
        tw.run_wb("allow", "t-can", GRANT, "--text", FEEDBACK)
        tw.run_wb("feedback", "t-can", "--text", f"1. The answer is 42. {FEEDBACK}")
        tw.wait_phase("t-can", {"review"})
        self.assertIn("[review] t-can", tw.run_wb("wait", "t-can", "--timeout", "1"))
        tw.run_wb("accept", "t-can", "-m", SUBJECT)
        self.start("t-can2", "ok", "--test", tw.TEST_CMD)
        tw.wait_phase("t-can2", {"review"})
        tw.run_wb("takeover", "t-can2")
        tw.run_wb("discard", "t-can2", "--reason", REASON)
        # the lines this flow must have written, each without its text
        bodies = self.bodies()
        for text in ("V wb start decided task=t-can ", "N wb runner spawned task=t-can ", "V wb feedback round task=t-can round=2 reviews=1 case=review ",
                     "V wb allow: the task's grants changed task=t-can commands=1 ", "V wb wait delivered a notice task=t-can kind=review",
                     "N wb accept: committed task=t-can ", "V wb accepted: its result row recorded task=t-can ",
                     "N wb taken over: its agent stopped, the worktree is the driver's now task=t-can2 ",
                     "N wb discarded task=t-can2 "):
            self.assertTrue(any(b.startswith(text) for b in bodies), (text, bodies))
        decided = next(b for b in bodies if b.startswith("V wb start decided task=t-can "))
        self.assertRegex(decided, r' spec="\d+ chars, 2 lines" ')  # the spec's size, in its place
        self.assertRegex(decided, r" tests=True ")                 # that it has a test, never the command
        # what else passes through cli's logged paths, each holding what a line may not
        cli.detach([sys.executable, "-c", "pass", "--", tc.PROMPT]).wait()
        commit = gitops.GitError(f"git commit -m {tc.COMMIT}: gpg failed with {tc.GITHUB_TOKEN}",
                                 argv=["commit", "-m", tc.COMMIT], err=f"gpg failed with {tc.GITHUB_TOKEN}")
        console.say("wb", "a failed git call", err=cli._log_why(commit))
        console.say("wb", "a failed call", err=cli._log_why(RuntimeError(f"no answer from https://u:{tc.URL_PASSWORD}@example.com")))
        console.say("wb", "a settings refusal", said=cli._log_said(f"wb: nobody can say yes: wb settings set how-you-work {tc.NOTE}",
                                                                 [tc.NOTE]))
        with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            cli.die(f"the provider said: invalid key {tc.PROVIDER_KEY}", 3)
        console.say("wb", "a batch's refusal", said=cli._log_refusal())
        late = subprocess.TimeoutExpired(["an-engine", "--prompt", tc.PROMPT, "--key", tc.ROUTER_KEY], 600)
        cli._log_child(late.cmd, 0.0, e=late)
        console.say("wb", "a timed-out engine", said=cli._child_said(late))
        m = types.SimpleNamespace(id="prov/a-model", kind="api")
        cli._log_moved("t-can", "significant", m, "the role's fallback", "its provider holds the role's API model",
                       held=console.foreign(f"out of credit (Authorization: Bearer {tc.BEARER})", 120))
        cli._log_admission("t-can", m, True, "", False, None, {"available": False, "why": f"401 for {tc.LONG_RUN}"}, True)
        cli._log_media("audio", "starts", "an-engine", 3, self.tmp.name, "", brief=console.size(tc.MESSAGE),
                       lyrics=console.size(tc.NOTE))
        text = self.text()
        self.assertGreater(len(self.lines()), 30)
        for canary in (*tc.CANARIES, *OURS):
            self.assertNotIn(canary, text)
        self.assertIn('err="git commit -m <', text)  # the call is there, its message elided
        self.assertRegex(text, r"timed out after 600 s \(an-engine\)")


if __name__ == "__main__":
    import unittest
    unittest.main()
