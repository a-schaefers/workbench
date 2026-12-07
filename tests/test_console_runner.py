"""The operator's log as a task's runner and its keyhole write it (console.py, the design of
2026-12-06: two levels, normal and verbose, neither of which logs what should not be logged):
the runner's life, each round, the agent's start and exit, the tests, a guard's stop, a sweep's
count; the keyhole's start, refusals, holds, requests and close; the ask relay, the session
commands, a watcher's fallback; and no secret or private text in any of them."""
import fcntl
import http.client
import io
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import unittest
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from workbench import ask_mcp, cli, console, keyhole, progress, runner, store, transcript, watch
from tests import test_workbench as tw  # the module: its test classes would run here too

# Made up for this file. None may reach the log.
SPEC = "CANARY-SPEC write the answer to answer.txt"
TEST = "grep -qx 42 answer.txt  # CANARY-TEST"
ENV_VALUE = "canary-env-value-no-shape-31"          # CANARY_RUNNER_API_KEY's, in the runner's environment
BODY = "CANARY-BODY the agent's prompt, in a request's body"
ASKED = "CANARY-ASKED/another-model"
QUESTION = "CANARY-QUESTION may I delete the fixtures?"
ANSWER = "CANARY-ANSWER no, keep them"
STDERR = "CANARY-STDERR session store is locked"


class Log(tw.Base):
    """A test's own state directory, and its log read back."""

    def setUp(self):
        super().setUp()
        # as in a task's runner, whose main sets it: runner.py's lines say `runner` there, and
        # `wb` when a wb command calls its functions (runner.speaker). Set for each test: a
        # runner.main run in this process would leave it for the tests after
        said = mock.patch.object(runner, "_RUNNER", True)
        said.start()
        self.addCleanup(said.stop)

    def text(self) -> str:
        d = console.path().parent
        return "".join(p.read_text() for p in (d / console.OLD, d / console.LOG) if p.exists())

    def bodies(self) -> list[str]:
        """Each line without its stamp and pid: `N runner started task=t-1 …`."""
        return [re.sub(r"^\S+ ([NV]) ([a-z0-9_-]+)\[\d+\]", r"\1 \2", ln) for ln in self.text().splitlines()]

    def said(self, start: str) -> list[str]:
        """The lines that open with ``start`` (`N runner agent started task=t-1 `)."""
        return [b for b in self.bodies() if b.startswith(start)]

    def one(self, start: str) -> str:
        got = self.said(start)
        self.assertEqual(len(got), 1, f"{start!r} in:\n" + "\n".join(self.bodies()))
        return got[0]

    def verbose(self) -> None:
        console.set_level("verbose", by="test")

    def queued(self, name: str, *extra, scenario: str = "ok") -> store.Task:
        """A task started with no runner spawned: the test runs its runner in this process."""
        with mock.patch.object(cli, "spawn_runner"):
            self.start(name, scenario, "--no-self-review", "--no-base-check", *extra)
        return store.Task(name)

    def run_runner(self, name: str) -> str:
        """runner.main for ``name`` in this process, its stdout (runner.log's lines) returned;
        the SIGTERM handler it installs put back after."""
        before = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, before)
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["runner", name]), redirect_stdout(out):
            runner.main()
        return out.getvalue()


class Runner(Log):
    def test_a_runner_says_its_start_each_round_the_agents_pid_and_exit_the_tests_and_its_own_exit(self):
        # 2026-12-06: the runner's start and exit, the agent's pid and exit code, a checkout and
        # the tests' end were said nowhere an operator reads (status `pid`, runner.log, tests.txt)
        self.spec.write_text(SPEC + "\n")
        os.environ["CANARY_RUNNER_API_KEY"] = ENV_VALUE
        task = self.queued("t-life", "--test", TEST)
        self.run_runner("t-life")
        self.assertEqual(task.status["phase"], "review", task.status)
        lines = self.bodies()
        order = ["N runner started task=t-life code=", "N runner driving task=t-life model=",
                 "N runner checked out the worktree task=t-life ", "N runner round started task=t-life round=1 ",
                 "N runner agent started task=t-life round=1 pid=", "N runner agent exited task=t-life round=1 pid=",
                 "N runner round ended task=t-life round=1 how=done ",
                 "N runner tests ran task=t-life round=1 ok=True exit=0 ",
                 # the phase is said once, by the one place every transition passes (store): the
                 # runner's own `the task is ready for review` is a verbose line (the 2026-12-07 merge)
                 "N store task phase task=t-life from=testing to=review round=1",
                 "N store notice task=t-life kind=review",
                 "N runner exited task=t-life phase=review "]
        at = [next((i for i, ln in enumerate(lines) if ln.startswith(start)), None) for start in order]
        self.assertNotIn(None, at, "\n".join(lines))
        self.assertEqual(at, sorted(at), "\n".join(lines))            # in the order they happened
        for start in order:                                           # and each of them once
            self.one(start)
        started, ended = self.one(order[4]), self.one(order[5])
        pid = re.search(r" pid=(\d+) ", started)[1]
        self.assertIn(f" pid={pid} exit=0 ", ended)                   # the same child, and how it ended
        self.assertIn(" session=new lane=", started)
        self.assertRegex(ended, r" tools=\d+ errors=0 retries=0 in_tokens=\d+ out_tokens=\d+")
        self.assertEqual(len(self.said("N runner exited ")), 1)
        self.assertEqual(self.said("N runner the task is ready for review"), [])  # the phase's line said it
        # normal: no verbose line, and nothing of the spec, the test command or the environment
        text = self.text()
        self.assertFalse([ln for ln in lines if ln.startswith("V ")], "\n".join(lines))
        for canary in ("CANARY", ENV_VALUE, "answer.txt", "grep "):
            self.assertNotIn(canary, text)
        self.assertTrue(all(" task=t-life" in ln for ln in lines if ln.startswith("N runner ")), "\n".join(lines))

    def test_at_verbose_the_agents_command_line_has_no_prompt_and_a_lane_command_no_text(self):
        # the design's NEVER rule: verbose adds events, never payloads. The round's prompt is the
        # last word of OpenCode's command line, the test command the user's own text, and the
        # agent's environment is logged by name
        self.spec.write_text(SPEC + "\n")
        os.environ["CANARY_RUNNER_API_KEY"] = ENV_VALUE
        self.queued("t-argv", "--test", TEST)
        self.verbose()
        self.run_runner("t-argv")
        argv = [ln for ln in self.said("V runner ") if " run --standalone --agent " in ln]
        self.assertEqual(len(argv), 1, "\n".join(self.bodies()))
        self.assertRegex(argv[0], r" --title <\d+ chars> ")           # the task's title elided too
        self.assertRegex(argv[0], r" -- <[\d,]+ chars> task=t-argv round=1 run=[0-9a-f]{32} lane=\w+ (?:abi=\d+ )?lane_words=\d+ ")
        self.assertRegex(argv[0], r" prompt=\"[\d,]+ chars, \d+ lines?\"$")
        ran = self.one("V runner ran a command in the lane task=t-argv ")
        self.assertRegex(ran, r" exit=0 ms=\d+ limit_s=\d+ bytes=\d+ lane=\w+ command=\"<\d+ chars>\"$")
        env = [ln for ln in self.said("V runner the agent's environment task=t-argv ")]
        self.assertTrue(env and all("CANARY_RUNNER_API_KEY" in ln for ln in env), "\n".join(self.bodies()))
        events = self.one("V runner the round's events task=t-argv round=1 ")
        self.assertRegex(events, r" step_finish=\d+ ")                # counts of OpenCode's event types
        self.assertRegex(events, r" tool_use=\d+")
        text = self.text()
        for canary in ("CANARY-SPEC", "CANARY-TEST", ENV_VALUE, "grep -qx", "Write the answer"):
            self.assertNotIn(canary, text)
        # a line per decision or child, never one per event of the agent's
        self.assertFalse([ln for ln in self.bodies() if "answer.txt" in ln], "\n".join(self.bodies()))

    def test_a_guards_stop_is_said_by_its_name_and_clocks_and_never_by_the_agents_call(self):
        # the repeat guard's text quotes the call the agent repeated: the agent's own words
        task = self.queued("t-loop", scenario="loop")
        self.run_runner("t-loop")
        self.assertEqual(task.status["phase"], "stuck", task.status)
        stop = self.one("N runner a guard stopped the round task=t-loop round=1 guard=repeat ")
        self.assertRegex(stop, r" quiet_s=\d+ ran_s=\d+ hush_s=\d+ wall_s=\d+ ")
        self.one("N runner round ended task=t-loop round=1 how=stuck ")
        self.one("N runner the round ended the task as stuck task=t-loop round=1 guard=repeat ")
        self.one("N runner exited task=t-loop phase=stuck ")
        why = task.status["last"]                                      # "the same call 4 times in a row: …"
        self.assertIn("the same call", why)
        self.assertNotIn(why.split(": ", 1)[1], self.text())

    def test_a_crashed_runner_says_the_exceptions_kind_and_never_a_childs_command_line(self):
        # str() of a TimeoutExpired is the whole argv, the round's prompt in it: the traceback
        # stays runner.log's, and the log's line is console.err's
        task = self.queued("t-crash")

        def boom(*_, **__):  # a fresh one a call: an instance kept would keep the runner's frame, and its lock
            raise subprocess.TimeoutExpired(["opencode", "run", "--", SPEC], 30)
        with mock.patch.object(runner, "drive", side_effect=boom):
            self.run_runner("t-crash")
        crashed = self.one("N runner crashed task=t-crash ")
        self.assertIn('err="timed out after 30', crashed)
        self.assertIn("runner.log", crashed)                           # where the traceback is
        self.one("N runner exited task=t-crash phase=failed ")
        self.assertNotIn("CANARY", self.text())
        self.assertIn("CANARY-SPEC", (task.dir / "runner.log").read_text())  # runner.log as it was

    def test_a_crash_that_quotes_a_key_leaves_no_key_in_runner_log_the_status_or_the_notice(self):
        # 2026-12-06 (the secrets map): the crash's traceback went whole into runner.log, its
        # last line into status `last` and its end into the notice, and an exception's message
        # is its library's (http.client quotes the header it refused, the key in it). The key
        # is replaced; everything else of the traceback is as it was
        task = self.queued("t-key")
        key = "sk-ant-api03-canaryCrashKey0009"

        def boom(*_, **__):
            raise ValueError(f"Invalid header value b'Bearer {key}'")
        with mock.patch.object(runner, "drive", side_effect=boom):
            self.run_runner("t-key")
        log = (task.dir / "runner.log").read_text()
        self.assertIn("Traceback (most recent call last):", log)
        self.assertIn("ValueError: Invalid header value b'[redacted]'", log)
        self.assertEqual(task.status["last"], "ValueError: Invalid header value b'[redacted]'")
        notices = json.dumps(store.read_jsonl(store.home() / "notify.jsonl")[0])
        self.assertIn("the runner crashed", notices)
        self.assertIn("[redacted]", notices)
        for text in (log, json.dumps(task.status), notices, self.text()):
            self.assertNotIn(key, text)
        self.one("N runner crashed task=t-key ")

    def test_a_runner_stopped_says_whether_wb_stopped_it_or_a_signal_did(self):
        # the event `stopped` said it beside the agent's text; the operator's log says which
        for name, stopping, said in (("t-wbstop", True, "N runner stopped by wb task=t-wbstop"),
                                     ("t-signal", None, "N runner stopped by a signal (a shutdown, a logout "
                                                        "or a kill), not by wb: left stuck task=t-signal")):
            task = self.queued(name)

            def stopped(task, stopping=stopping):
                task.set_status(phase="running", round=1, stopping=stopping)
                raise runner.Stopped()
            with mock.patch.object(runner, "drive", side_effect=stopped):
                self.run_runner(name)
            self.assertEqual(self.one(said + " "), said + " round=1")
            self.assertRegex(self.one(f"N runner exited task={name} "), r" phase=(running|stuck) s=[\d.]+$")
        self.assertEqual(store.Task("t-signal").status["phase"], "stuck")

    def test_a_review_whose_diff_could_not_be_made_says_so(self):
        # 2026-12-06: review_diff's `except: return ""`: the notice went out with no diff, unsaid
        task = self.queued("t-nodiff")                                  # no worktree: git can't snapshot it
        self.assertEqual(runner.review_diff(task, 1), "")
        line = self.one("N runner the review's notice carries no diff: it couldn't be made task=t-nodiff ")
        self.assertIn(" round=1 err=", line)

    @unittest.skipIf(sys.platform == "darwin", "GNU cp's --parents")
    def test_at_verbose_a_copy_is_a_line_a_cp_and_never_a_line_a_path(self):
        # an in-tree build's ignored paths are thousands: one cp a batch, one line a cp
        task = self.queued("t-cp")
        src, dest = Path(self.tmp.name) / "from", Path(self.tmp.name) / "to"
        (src / "build").mkdir(parents=True)
        dest.mkdir()
        for n in ("a.o", "b.o", "c.o"):
            (src / "build" / n).write_text(n)
        runner._copy_all(src, dest, ["build/a.o", "build/b.o", "build/c.o"], task)
        self.assertEqual(self.said("V runner cp "), [])                 # normal: nothing
        self.verbose()
        (dest / "build" / "a.o").unlink()
        runner._copy_all(src, dest, ["build/a.o", "build/b.o", "build/c.o"], task)
        self.assertRegex(self.one("V runner cp "), r"^V runner cp -a --reflink=auto --parents task=t-cp "
                                                   r"to=\S+ paths=3 exit=0 ms=\d+$")
        self.assertEqual(sorted(p.name for p in (dest / "build").iterdir()), ["a.o", "b.o", "c.o"])
        runner._copy(src / "build" / "a.o", dest / "one.o", task)       # a --copy path: its own cp
        one = [ln for ln in self.said("V runner cp ") if re.search(r"/one\.o task=t-cp exit=0 ms=\d+$", ln)]
        self.assertEqual(len(one), 1, "\n".join(self.bodies()))
        self.assertNotIn("b.o", self.text())                            # a batch's paths are counted

    def test_a_failed_checkout_says_why_in_wbs_words_and_gits_answer_as_foreign_text(self):
        # the notice's own text holds git's answer and the repo's paths: the log's line says a
        # few words of wb's, and the exception through console.err (a remote's password goes)
        task = self.queued("t-co")

        def fail(*_, **__):
            raise runner.gitops.GitError("fatal: could not read from https://deploy:canaryUrlPw9@git.example.com/x.git")
        with mock.patch.object(runner.gitops, "create_worktree", side_effect=fail):
            self.run_runner("t-co")
        self.assertEqual(task.status["phase"], "failed", task.status)
        line = self.one("N runner the checkout failed, before any round task=t-co ")
        self.assertIn(' why="making the worktree failed" err="GitError: fatal: could not read from ', line)
        self.assertIn("git.example.com", line)
        self.assertNotIn("canaryUrlPw9", self.text())
        self.one("N runner exited task=t-co phase=failed ")
        self.assertEqual(self.said("N runner round started "), [])

    def test_a_second_runner_says_it_exits_in_the_log_and_on_its_stdout_as_before(self):
        task = self.queued("t-two")
        path = runner.lock_file("t-two", "runner")
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a+") as held:                                 # another runner's lock
            fcntl.flock(held, fcntl.LOCK_EX)
            out = self.run_runner("t-two")
        self.assertEqual(out, "another runner drives t-two; this one exits\n")  # byte for byte
        self.one("N runner another runner drives the task: this one exits task=t-two")
        self.assertEqual(self.said("N runner started "), [])
        self.assertEqual(task.status.get("phase"), "queued")

    @unittest.skipUnless(os.path.isfile("/proc/self/environ"), "sweep reads /proc")
    def test_a_sweep_says_how_many_processes_it_killed_and_nothing_when_it_killed_none(self):
        task = self.queued("t-sweep")
        self.assertEqual(runner.sweep(task), 0)
        self.assertEqual(self.said("N runner leftover processes killed "), [])
        left = subprocess.Popen([sys.executable, "-c", "import time; print('up', flush=True); time.sleep(600)"],
                                env={**os.environ, "WB_TASK": "t-sweep", "WB_HOME": str(store.home())},
                                stdout=subprocess.PIPE, text=True)
        self.addCleanup(left.wait)
        self.addCleanup(left.kill)
        self.assertEqual(left.stdout.readline().strip(), "up")
        self.assertEqual(runner.sweep(task), 1)
        self.assertEqual(self.one("N runner leftover processes killed "),
                         'N runner leftover processes killed task=t-sweep n=1 of="the task"')
        left.stdout.close()

    def test_a_command_the_lane_could_not_run_is_said_at_normal_without_what_it_printed(self):
        # lane.py logs nothing itself (it runs as a file, in the lane): its 126 and 127 are the
        # runner's to say, by its own first line of output, never the line
        task = self.queued("t-lane")
        refused = f"{runner.lane.REFUSED} (CANARY-ERRNO); not running /bin/sh\n"
        # a lane that answers as lane.py does when the kernel refuses it: its line, and 126
        as_lane = [sys.executable, "-c", "import sys; sys.stderr.write(sys.argv[1]); sys.exit(126)", refused]
        with mock.patch.object(runner.context, "lane_wrap", lambda task, ports=None: lambda cmd: as_lane):
            code, output = runner.run_in_lane(task, "true", 30, cwd=Path(self.tmp.name))
        self.assertEqual((code, output), (126, refused))
        self.assertEqual(self.one("N runner the lane could not run a command "),
                         'N runner the lane could not run a command task=t-lane exit=126 why="the lane was refused"')
        self.assertNotIn("CANARY", self.text())


class KeyholeLog(tw._KeyholeTest, Log):
    def ask(self, kh, path="/chat/completions", body=None, headers=None):
        """(status, body) of one POST to the keyhole on a connection of its own, closed after;
        back once its handler thread has ended, so its line is written (or was never to be)."""
        conn = http.client.HTTPConnection("127.0.0.1", kh.port, timeout=30)
        heads = {"Authorization": f"Bearer {kh.token}", "Content-Type": "application/json", **(headers or {})}
        heads = {k: v for k, v in heads.items() if v is not None}
        data = json.dumps(body if body is not None else {"model": kh.model.name, "stream": True}).encode()
        try:
            conn.request("POST", urllib.parse.urlsplit(kh.base).path + path, body=data, headers=heads)
            r = conn.getresponse()
            got = r.status, r.read().decode()
        finally:
            conn.close()
        self.handlers_ended()
        return got

    def handlers_ended(self) -> None:
        for th in threading.enumerate():  # the keyhole's handler, and the upstream's: each ends with its connection
            if "process_request_thread" in th.name:
                th.join(10)
                self.assertFalse(th.is_alive(), th.name)

    def started(self, **kw):
        """A keyhole started as the runner starts one (its key from `opencode auth export`),
        its runner.log lines returned with it."""
        m = self.model()
        self.fake_auth({m.provider: {"export": [self.key_row(m.provider, {"type": "key", "key": self.CANARY})]}})
        out = io.StringIO()
        with redirect_stdout(out):
            kh = keyhole.start(self.task, m, log=runner.keyhole_log(self.task), **kw)
        self.addCleanup(kh.close)
        return kh, out

    def test_the_keyhole_says_its_start_through_the_runners_log_its_refusals_once_a_kind_and_its_close(self):
        # 2026-12-06: a wrong token, a path that is no model's, another model: each was answered
        # to the client and left no trace; an agent's shell probing the port was invisible
        kh, out = self.started()
        start = f"keyhole: deepinfra on 127.0.0.1:{kh.port} for {kh.model.id}\n"
        self.assertEqual(out.getvalue(), start)                        # runner.log's line, byte for byte
        self.assertEqual(self.one("N keyhole deepinfra on "), "N keyhole " + start[9:-1] + " task=t-kh")
        self.assertEqual(self.ask(kh, headers={"Authorization": "Bearer wrong"})[0], 401)
        self.assertEqual(self.ask(kh, headers={"Authorization": "Bearer wrong"})[0], 401)
        self.assertEqual(self.ask(kh, path="/embeddings/" + ASKED)[0], 404)
        with redirect_stdout(out):
            self.assertEqual(self.ask(kh, body={"model": ASKED})[0], 403)
        self.assertEqual(self.ask(kh)[0], 200)
        refused = self.said("N keyhole refused a request ")
        self.assertEqual(len(refused), 3, "\n".join(self.bodies()))    # the second 401 is counted, not said
        self.assertIn(" method=POST route=/chat/completions status=401 why=token ", refused[0])
        self.assertIn(" route=other status=404 why=path ", refused[1])  # never the path as it came
        self.assertEqual(refused[2], f"N keyhole refused a request naming <{len(ASKED)} chars> "
                                     f"(this task runs {kh.model.id}) task=t-kh")
        self.assertIn(f"keyhole: refused {ASKED} (this task runs {kh.model.id})\n", out.getvalue())  # as before
        kh.close()
        self.assertEqual(self.one("N keyhole closed "),
                         f"N keyhole closed task=t-kh model={kh.model.id} port={kh.port} in_flight=0 "
                         "requests=5 refused=4 failed=0 cut=0")
        text = self.text()
        self.assert_no_canary(text)
        for secret in (kh.token, ASKED, "wrong"):
            self.assertNotIn(secret, text)
        self.assertFalse([ln for ln in self.bodies() if ln.startswith("V ")])

    def test_a_keyhole_line_said_again_is_a_verbose_line_and_runner_log_takes_each(self):
        # each refusal is the agent's to repeat (a model's name made up anew for every request):
        # the first of a line at normal, the same line again at verbose; runner.log as before
        out = io.StringIO()
        with redirect_stdout(out):
            log = runner.keyhole_log(self.task)
            log("keyhole: refused aaaa/one (this task runs p/m)")
            log("keyhole: refused bbbb/two (this task runs p/m)")     # another name: the same line
            self.verbose()
            log("keyhole: refused cccc/six (this task runs p/m)")
            log("keyhole: a request failed (ValueError)")              # another line: its first
        self.assertEqual(out.getvalue(), "keyhole: refused aaaa/one (this task runs p/m)\n"
                                         "keyhole: refused bbbb/two (this task runs p/m)\n"
                                         "keyhole: refused cccc/six (this task runs p/m)\n"
                                         "keyhole: a request failed (ValueError)\n")
        said = "keyhole refused a request naming <8 chars> (this task runs p/m) task=t-kh"
        self.assertEqual([ln for ln in self.bodies() if " keyhole refused " in ln], ["N " + said, "V " + said])
        self.one("N keyhole a request failed (ValueError) task=t-kh")

    def test_at_verbose_a_keyhole_request_is_one_line_with_its_status_and_tokens_and_no_body(self):
        # one line a request, never one a chunk; the body is the agent's prompt, the answer the
        # model's words, the headers the key
        self.up.chunks = 5
        self.verbose()
        kh, _ = self.started()
        code, answer = self.ask(kh, body={"model": kh.model.name, "stream": True,
                                          "messages": [{"role": "user", "content": BODY}]})
        self.assertEqual(code, 200)
        self.assertIn("part 4", answer)                                # five chunks came through
        line = self.one("V keyhole request ")
        self.assertRegex(line, rf"^V keyhole request task=t-kh model={re.escape(kh.model.id)} method=POST "
                               r"route=/chat/completions status=200 ms=\d+ passes=1 upstream=127\.0\.0\.1 "
                               r"bytes_in=\d+ bytes_out=\d+ in_tokens=7 out_tokens=3$")
        self.assertEqual(len([ln for ln in self.bodies() if ln.startswith("V keyhole ") and " route=" in ln]), 1)
        self.assertRegex(self.one("V keyhole serving "), r" provider=deepinfra upstream=127\.0\.0\.1 key=stored "
                                                         r"protocol=bearer$")  # last: the scrubber's word
        child = self.one("V keyhole " + sys.executable)                # `opencode auth export`, as argv cuts it
        self.assertRegex(child, r" auth export deepinfra --standalone exit=0 ms=\d+$")
        # the model the provider says it served: its own word, said when it first appears
        self.assertEqual(self.one("N keyhole the provider names the model it serves "),
                         "N keyhole the provider names the model it serves task=t-kh "
                         f"asked={kh.model.id} served=served-model")
        text = self.text()
        self.assert_no_canary(text)
        for private in (kh.token, "CANARY-BODY", "part 4", "Bearer"):
            self.assertNotIn(private, text)

    def test_a_requests_ms_starts_at_its_first_line_and_never_counts_the_wait_for_it_on_a_kept_connection(self):
        # the review of 2026-12-06: the keyhole keeps a connection open (HTTP/1.1) and its handler
        # waits there for the next request's first line; the clock was stamped before that wait,
        # so two POSTs 1.5 s apart to an upstream answering in 15 ms said ms=15, then ms=1512:
        # every request after a tool's run told the tool's time as the provider's. Here an hour
        # passes on the keyhole's clock while its handler waits for the connection's second
        # request (no sleep), and neither request took an hour
        ahead = [0.0]

        class Clock:
            """keyhole's `time`: the real one, its monotonic clock ahead by what the test says."""
            def __getattr__(self, name):
                return getattr(time, name)

            @staticmethod
            def monotonic():
                return time.monotonic() + ahead[0]

        class Waited:
            """A handler's reader: the hour has passed when its connection's second request comes."""
            def __init__(self, f):
                self.f, self.requests = f, 0

            def __getattr__(self, name):
                return getattr(self.f, name)

            def readline(self, *a):
                line = self.f.readline(*a)
                if line.startswith(b"POST "):
                    self.requests += 1
                    if self.requests == 2:
                        ahead[0] = 3600.0
                return line

        self.verbose()
        kh, _ = self.started()
        handler = kh._server.RequestHandlerClass
        setup = handler.setup

        def waited(h):
            setup(h)
            h.rfile = Waited(h.rfile)
        data = json.dumps({"model": kh.model.name, "stream": True}).encode()
        heads = {"Authorization": f"Bearer {kh.token}", "Content-Type": "application/json"}
        with mock.patch.object(handler, "setup", waited), mock.patch.object(keyhole, "time", Clock()):
            conn = http.client.HTTPConnection("127.0.0.1", kh.port, timeout=30)
            try:
                for _ in range(2):                                      # both on the one connection
                    conn.request("POST", urllib.parse.urlsplit(kh.base).path + "/chat/completions",
                                 body=data, headers=heads)
                    r = conn.getresponse()
                    self.assertEqual(r.status, 200)
                    r.read()
            finally:
                conn.close()
            self.handlers_ended()
            kh.close()                                                  # on the clock it ran by
        self.assertEqual(ahead, [3600.0])                               # the second came on the first's connection
        lines = self.said("V keyhole request ")
        self.assertEqual(len(lines), 2, "\n".join(self.bodies()))
        for line in lines:
            self.assertLess(int(re.search(r" ms=(\d+) ", line)[1]), 60_000, line)

    def test_a_providers_error_is_said_by_its_status_and_host_and_never_by_its_body(self):
        # a provider echoes the key in its error (OpenAI's 401 does): the status and the host
        self.up.mode, self.up.status = "status", 500
        self.up.message = f"CANARY-UPSTREAM bad key {self.CANARY} in Authorization: Bearer {self.CANARY}"
        kh, _ = self.started()
        kh._hold = 0  # no hold: the answer goes back at once
        self.assertEqual(self.ask(kh)[0], 500)
        self.assertEqual(self.ask(kh)[0], 500)
        failed = self.one("N keyhole a request failed ")              # the first of its kind; both counted
        self.assertRegex(failed, r" route=/chat/completions status=500 why=upstream ms=\d+ passes=1 upstream=127\.0\.0\.1 ")
        began = self.one("N keyhole a provider hold began ")
        self.assertIn(" provider=deepinfra kind=outage status=500 ", began)
        kh.close()
        self.assertIn(" requests=2 refused=0 failed=2 cut=0", self.one("N keyhole closed "))
        text = self.text()
        self.assert_no_canary(text)
        self.assertNotIn("CANARY", text)

    def test_a_request_refused_at_the_days_spend_cap_is_said_once_as_the_caps(self):
        kh, _ = self.started(room=lambda body, size: -1.0)             # the meter: no room left
        self.assertEqual(self.ask(kh)[0], 400)
        self.assertEqual(self.ask(kh)[0], 400)
        line = self.one("N keyhole refused a request ")
        self.assertIn(" route=/chat/completions status=400 why=cap ", line)
        self.assertEqual(self.up.seen, [])                              # neither went out
        kh.close()
        self.assertIn(" requests=2 refused=2 failed=0 cut=0", self.one("N keyhole closed "))

    def test_a_failing_meter_hook_is_said_once_and_the_request_still_answered(self):
        # 2026-12-06: `except Exception: pass` around the meter's hooks: a response's spend not
        # booked, or a request sent with the day cap unchecked, and nothing said so
        def broken(*a):
            raise RuntimeError(f"CANARY-HOOK {self.CANARY}")
        kh, _ = self.started(on_usage=broken, room=broken)
        self.assertEqual(self.ask(kh)[0], 200)
        self.assertEqual(self.ask(kh)[0], 200)
        self.assertIn(" err=", self.one("N keyhole the meter's usage hook failed: a response's spend is not booked "))
        self.one("N keyhole the meter's room check failed: a request went out with the day cap unchecked ")
        self.assert_no_canary(self.text())

    def test_a_keyhole_closed_after_its_state_directory_is_put_back_writes_into_no_other_log(self):
        # 2026-12-06: a test's cleanups run after its environment is restored, and the log's path
        # is read anew for each line: this file's first runs wrote 28 `closed task=t-kh` lines
        # into the user's own log. A keyhole, its runner's log= and a runner's beat keep to the
        # state directory they were started in
        kh, out = self.started()
        mine = os.environ["WB_HOME"]
        other = Path(self.tmp.name) / "another-home"
        other.mkdir()
        os.environ["WB_HOME"] = str(other)                              # as after tearDown
        with redirect_stdout(out):
            kh.log("keyhole: a request failed (ValueError)")            # runner.log's line still
            kh.close()
        self.assertIn("keyhole: a request failed (ValueError)\n", out.getvalue())
        self.assertEqual([str(p) for p in other.rglob("*")], [])        # nothing made there
        os.environ["WB_HOME"] = mine
        self.assertEqual(self.said("N keyhole closed "), [])
        self.assertEqual(self.said("N keyhole a request failed"), [])

    def test_a_key_and_a_keyholes_token_are_known_to_the_log_by_value_from_their_first_moment(self):
        # a key with no shape (a provider's own format) is caught only because the keyhole says
        # it holds it; a key that is no secret (OpenCode Zen's `public`) is never registered, or
        # the word would go from every line
        plain = "canaryPlainKey-no-shape-77"
        keyhole.Key("acme", plain)
        keyhole.Key("opencode", keyhole.PUBLIC, secret=False)
        self.addCleanup(console._SECRETS.discard, plain)
        kh = self.keyhole()
        console.say("runner", f"a careless line: {plain} and {kh.token} and {self.CANARY}",
                    held=plain, also=kh.token, public="public")
        line = self.one("N runner a careless line: ")
        self.assertEqual(line, "N runner a careless line: [redacted] and [redacted] and [redacted] "
                               "held=[redacted] also=[redacted] public=public")


class AskRelay(Log):
    def asked(self, task: store.Task, qid: str, **q) -> None:
        d = ask_mcp.ask_dir(task)
        d.mkdir(parents=True, exist_ok=True)
        store.write_json(d / f"{qid}.json", {"id": qid, "ts": store.now(), "round": 1, **q})

    def test_a_question_raised_answered_refused_or_closed_is_said_by_its_id_and_never_by_its_words(self):
        # 2026-12-06: a refused question and one that timed out left no event at all; the
        # question's and the answer's words are the agent's and the user's
        task = self.queued("t-ask", "--ask-budget", "1")
        task.set_status(phase="running", round=1)
        opened: dict = {}
        self.asked(task, "aaaaaaaa", question=QUESTION, context="CANARY-CONTEXT")
        ask_mcp.relay(task, opened)
        self.assertEqual(self.one("N runner the agent asked a question "),
                         "N runner the agent asked a question task=t-ask id=aaaaaaaa round=1 asked=1 open=1")
        self.asked(task, "bbbbbbbb", question=QUESTION + " again")     # past the budget of 1
        self.asked(task, "cccccccc", question="")                       # no question in it
        ask_mcp.relay(task, opened)
        refused = self.said("N runner an agent's question was refused ")
        self.assertEqual([re.search(r' id=(\w+) round=1 why="([^"]+)"', ln).groups() for ln in refused],
                         [("bbbbbbbb", "the question budget is used"), ("cccccccc", "no question in it")])
        ask_mcp.write_answer(task, "aaaaaaaa", ANSWER)
        ask_mcp.relay(task, opened)
        self.assertRegex(self.one("N runner a question was answered "), r" id=aaaaaaaa round=1 waited_s=\d+$")
        self.asked(task, "dddddddd", question="a permission", command="rm -rf CANARY-COMMAND")
        ask_mcp.relay(task, opened)
        self.one("N runner the agent asked for a permission task=t-ask id=dddddddd ")
        ask_mcp.close(task, opened)                                     # its round ended
        self.assertEqual(self.one("N runner a question was closed with no answer "),
                         'N runner a question was closed with no answer task=t-ask id=dddddddd why="its round ended"')
        self.assertEqual(opened, {})
        self.assertNotIn("CANARY", self.text())

    def test_the_ask_server_in_the_lane_never_loads_the_log(self):
        # the design's hard constraint: ask_mcp's agent side never imports console.py (its lane
        # can't write the log, and its stdout is OpenCode's protocol), nor does watch.py for it
        code = ("import sys, workbench.ask_mcp, workbench.watch\n"
                "w = workbench.watch.Watcher()\n"
                "workbench.watch._detail('no inotify here: directories are looked at instead')\n"
                "print(sorted(m for m in sys.modules if m.endswith('.console')))")
        out = subprocess.run([sys.executable, "-c", code], cwd=runner.PKG_ROOT, text=True,
                             capture_output=True, check=True)
        self.assertEqual((out.stdout.strip(), out.stderr), ("[]", ""))
        self.assertIn("workbench/console.py", runner.CHILD_CODE)       # should store ever load it there


class Sessions(Log):
    def forget(self) -> None:
        """What this process said of a failing session command already, put back after the test;
        and none of it now, as in a process just started."""
        before = set(transcript._said)
        self.addCleanup(lambda: (transcript._said.clear(), transcript._said.update(before)))
        transcript._said.clear()

    def test_a_failing_session_export_is_said_once_with_its_exit_and_its_stderr_scrubbed(self):
        # 2026-12-06: OpenCode's first line of stderr went to runner.log and the terminal as it
        # came; and a timed-out export was said nowhere (a busy store read as an empty session)
        key = "sk-ant-api03-canarySessionKey0007"
        failed = subprocess.CompletedProcess([], 1, stdout="", stderr=f"{STDERR} key {key}\nmore\n")
        self.forget()
        err = io.StringIO()
        # asked by a task's runner (its main sets runner._RUNNER): a normal line, once a reason
        with mock.patch.object(transcript.subprocess, "run", return_value=failed), redirect_stderr(err), \
                mock.patch.object(runner, "_RUNNER", True):
            self.assertEqual(transcript.export("ses_canary1"), {})
            self.assertIsNone(transcript.export("ses_canary1", strict=True))
        self.assertEqual(err.getvalue(), f"opencode session export failed: {STDERR} key [redacted]\n")  # once
        line = self.one("N runner opencode session export failed ")
        self.assertIn(" exit=1 said=", line)
        self.assertNotIn(key, self.text())
        slow = subprocess.TimeoutExpired(["opencode", "session", "export", "ses_canary1", "--", SPEC], 30)
        with mock.patch.object(transcript.subprocess, "run", side_effect=slow), redirect_stderr(err), \
                mock.patch.object(runner, "_RUNNER", True):
            self.assertEqual(transcript.export("ses_canary1"), {})
            self.assertEqual(transcript.export("ses_canary1"), {})
        gave = self.one("N runner opencode session export gave no answer to read ")
        self.assertIn('err="timed out after 30', gave)
        self.assertNotIn("CANARY-SPEC", self.text())

    def test_a_wb_command_whose_session_export_fails_says_so_at_verbose_only_however_often_it_is_asked(self):
        # the review of 2026-12-06: "once per process" is every time under a poll. The mod runs
        # `wb watch <task> --json --last N` every 5 s for the focused task, a process each: a
        # session that couldn't be exported was a normal line every 5 s, about 720 an hour, and
        # rotated real events out of the log in hours. A wb command's is a verbose line (a
        # poll's failure, as cli.READS); its stderr print stays for a person at a terminal
        failed = subprocess.CompletedProcess([], 1, stdout="", stderr="Error: Session not found: ses_canary3\n")
        slow = subprocess.TimeoutExpired(["opencode", "session", "export", "ses_canary3", "--", SPEC], 30)
        err = io.StringIO()

        def polled():  # one `wb watch --json`: a process of its own, with nothing said yet
            self.forget()
            with redirect_stderr(err), mock.patch.object(runner, "_RUNNER", False):
                with mock.patch.object(transcript.subprocess, "run", return_value=failed):
                    self.assertEqual(transcript.export("ses_canary3"), {})
                with mock.patch.object(transcript.subprocess, "run", side_effect=slow):
                    self.assertEqual(transcript.export("ses_canary3"), {})
        for _ in range(3):
            polled()
        self.assertEqual(self.bodies(), [])                              # at normal: no line, however often
        self.assertEqual(err.getvalue(),
                         "opencode session export failed: Error: Session not found: ses_canary3\n" * 3)
        self.verbose()
        polled()
        self.assertIn(" exit=1 said=", self.one("V wb opencode session export failed "))
        self.assertIn('err="timed out after 30', self.one("V wb opencode session export gave no answer to read "))
        self.assertEqual([b for b in self.bodies() if b.startswith("N ") and "opencode session" in b], [])
        self.assertNotIn("CANARY-SPEC", self.text())

    def test_at_verbose_a_session_command_is_one_line_with_its_exit_and_never_what_it_printed(self):
        self.verbose()
        ok = subprocess.CompletedProcess([], 0, stdout=json.dumps({"messages": [{"text": "CANARY-SESSION"}]}),
                                         stderr="")
        with mock.patch.object(transcript.subprocess, "run", return_value=ok), \
                mock.patch.object(runner, "_RUNNER", True):
            self.assertEqual(transcript.export("ses_canary2")["messages"][0]["text"], "CANARY-SESSION")
        line = self.one("V runner " + sys.executable)
        self.assertRegex(line, r" session export ses_canary2 --standalone store=\"the user's\" exit=0 ms=\d+ bytes=\d+$")
        self.assertNotIn("CANARY", self.text())


class Small(Log):
    def test_a_watcher_without_inotify_says_so_once_a_process_at_verbose(self):
        self.addCleanup(watch._TOLD.clear)
        watch._TOLD.clear()
        with mock.patch.object(watch, "_lib", return_value=False):
            watch.Watcher(Path(self.tmp.name)).close()
            self.assertEqual(self.text(), "")                           # normal: a slower wait is no news
            self.assertEqual(watch._TOLD, set())                        # unsaid, so said once the level asks
            self.verbose()
            watch.Watcher(Path(self.tmp.name)).close()
            watch.Watcher(Path(self.tmp.name)).close()
        self.assertEqual(self.one("V watch "),
                         "V watch no inotify here: directories are looked at instead every_s=0.25")

    def test_a_progress_check_coming_due_is_a_verbose_line_and_a_steer_answering_it_a_normal_one(self):
        task = self.queued("t-due")
        self.verbose()
        self.assertFalse(progress.due(task, 30, 1.0))
        self.assertEqual(self.said("V runner a progress check is due "), [])
        self.assertTrue(progress.due(task, 150, 1.0))
        self.assertEqual(self.one("V runner a progress check is due "),
                         "V runner a progress check is due task=t-due active_s=150 typical_min=1.0 passed=2 checked=0")
        task.set_status(progress_open=True, round=1)
        self.assertTrue(progress.record(task, "hint"))
        self.assertEqual(self.one("N wb a steer answered the task's open progress check "),  # wb steer's
                         "N wb a steer answered the task's open progress check task=t-due kind=hint round=1")

    def test_runner_pys_lines_say_runner_in_a_runner_and_wb_when_a_wb_command_calls_its_functions(self):
        # wb stop sets a self-review's edits aside, wb verify runs a command in the lane, wb
        # watch exports a session: such a line is the command's, under its pid (runner.speaker)
        task = self.queued("t-who")
        with mock.patch.object(runner, "_RUNNER", False):               # as in a wb command's process
            self.assertEqual(runner.review_diff(task, 1), "")
            self.one("N wb the review's notice carries no diff: it couldn't be made task=t-who ")
            with mock.patch.object(runner, "drive"):                    # a runner's main: its own from its first line
                self.run_runner("t-who")
            self.one("N runner started task=t-who ")
            self.one("N runner exited task=t-who ")
        self.assertEqual(self.said("N runner the review's notice "), [])

    def test_the_runner_reads_the_level_each_time_it_logs(self):
        # a runner lives for hours: `wb logs level verbose` reaches it with no restart
        task = self.queued("t-level")
        runner._detail(task, "unheard at normal")
        self.verbose()
        runner._detail(task, "heard at verbose", n=1)
        console.set_level("normal", by="test")
        runner._detail(task, "unheard again")
        self.assertEqual(self.said("V runner "), ["V runner heard at verbose task=t-level n=1"])

    def test_under_a_lock_other_tasks_wait_on_the_runners_lines_are_held_until_it_is_let_go(self):
        # the design's rule: no line under a lock where a slow disk would stall others. A
        # provider's stop and the Agents stop are told under such a lock (_told_stop, _agents_gpu)
        task = self.queued("t-lock")
        path = store.home() / "locks" / "provider-stop-test.lock"
        with self.assertRaises(KeyError), runner._locked(path):
            runner._say(task, "said under the lock", n=1)
            runner._keyhole_said(task, "stopped: every model request is refused from now on", guard="spend")
            self.assertEqual(self.said("N runner said under the lock"), [])
            self.assertEqual(self.said("N keyhole stopped"), [])
            raise KeyError("however the block ends")
        self.assertIsNone(runner._LATER)
        said = [ln for ln in self.bodies() if "under the lock" in ln or "N keyhole" in ln]
        self.assertEqual(said, ["N runner said under the lock task=t-lock n=1",
                                "N keyhole stopped: every model request is refused from now on task=t-lock "
                                "guard=spend"])


class Rounds(Log):
    """The lines of what a round met on the way, in real runs of the fake OpenCode."""

    def test_a_setup_and_a_base_check_are_said_by_how_they_ended_and_never_by_their_commands(self):
        # status `setup_secs`, setup.txt and base-tests.txt alone said them
        with mock.patch.object(cli, "spawn_runner"):
            self.start("t-prep", "ok", "--no-self-review", "--test", TEST, "--setup", "true  # CANARY-SETUP")
        task = store.Task("t-prep")
        self.run_runner("t-prep")
        self.assertEqual(task.status["phase"], "review", task.status)
        setup = self.one("N runner the worktree was set up task=t-prep exit=0 ")
        self.assertRegex(setup, r" s=[\d.]+ command=True log=\S+setup\.txt$")
        base = self.one("N runner checked the acceptance command on the base task=t-prep ")
        self.assertRegex(base, r" ok=False exit=2 s=[\d.]+ limit_s=\d+$")   # grep's: answer.txt isn't there yet
        self.assertLess(self.bodies().index(setup), self.bodies().index(base))
        self.assertNotIn("CANARY", self.text())

    def test_a_full_session_handed_to_a_fresh_one_is_said_at_the_handover_and_at_the_next_rounds_start(self):
        # the agent's last words go on to the fresh session: none of them is in a line
        with mock.patch.object(cli, "spawn_runner"):
            self.start("t-fill", "fill", "--no-self-review", "--no-base-check", "--test", TEST)
        task = store.Task("t-fill")
        self.run_runner("t-fill")
        self.assertEqual(task.status["phase"], "review", task.status)
        full = self.one("N runner the agent's session is full: a fresh one takes over mid-round task=t-fill round=1 ")
        self.assertRegex(full, r" pct=\d+ used=\d+ window=\d+ handover=1 of=\d+$")
        self.one("N runner round ended task=t-fill round=1 how=handover ")
        fresh = self.one("N runner a fresh session takes the round task=t-fill round=2 ")
        self.assertRegex(fresh, r' why="the last session was \d+% full" sessions=1$')
        self.assertRegex(self.one("N runner round started task=t-fill round=2 "), r" session=fresh purpose=\w+$")
        self.one("N store task phase task=t-fill from=testing to=review round=2")
        self.assertEqual(self.said("N runner the task is ready for review"), [])
        self.verbose()                                                # and at verbose, what the review is of
        with mock.patch.object(cli, "spawn_runner"):
            self.start("t-said", "ok", "--no-self-review", "--no-base-check", "--test", TEST)
        self.run_runner("t-said")
        self.one("V runner the task is ready for review task=t-said round=1 tests=pass")
        self.assertNotIn("CANARY", self.text())
