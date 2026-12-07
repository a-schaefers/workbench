"""The operator's log (console.py, the design of 2026-12-06) as the deep workflows, the schedules,
the decision model, the OpenCode driver's heartbeat and the role cards write it: what is said at
normal, what only at verbose, and what never (a prompt, a backlog, a why that quotes a child, a
key). Each on a state directory of its own; one run is driven for real, on the fake OpenCode
(Driven), the rest start no driver."""
import fcntl
import io
import json
import os
import re
import signal
import subprocess
import sys
import textwrap
import time
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from workbench import cards, cli, console, decide, driver, models, routes, runs, schedule, skills, store
from workbench.watch import wait_exit
from tests import test_console as tc  # the module: its classes would run here too
from tests.test_workbench import run_wb

ROOT = Path(__file__).resolve().parent.parent
# Made up for this file, as test_console's are. None may reach the log.
BACKLOG = "CANARY-BACKLOG fix the customer's invoice export, as Dana asked"
CHILD_SAID = "CANARY-CHILD what the headless driver printed"
WHY = "CANARY-WHY t1 failed: AssertionError in the user's test_billing"
PARAM = "CANARY-PARAM-areas"
KEY = tc.PROVIDER_KEY
CANARIES = (BACKLOG, CHILD_SAID, WHY, PARAM, KEY, tc.PROMPT, tc.NOTE, tc.MESSAGE, tc.TITLE, "CANARY")
AUDIT = {"v": 1, "name": "aud", "params": {"areas": "list"}, "stages": [
    {"id": "find", "card": "find", "items": "{params.areas}", "prompt": "Audit area {item} now."},
    {"id": "claude", "final": True, "from": "find"}]}


class Log(tc.Log):
    def said(self, mark: str, src: str) -> list[str]:
        """The log's lines of ``src`` at ``mark`` (N or V), each without its stamp, level and source."""
        head = f"{mark} {src} "
        return [b[len(head):] for b in self.bodies() if b.startswith(head)]

    def clean(self) -> None:
        text = self.text()
        for c in CANARIES:
            self.assertNotIn(c, text)

    def a_run(self, name: str = "r1", phase: str = "stopped") -> runs.Run:
        r = runs.Run(name)
        r.dir.mkdir(parents=True)
        store.write_json(r.dir / "run.json", {"name": name, "flow": AUDIT, "repo": str(self.repo)})
        r.set_status(phase=phase, why="")
        return r


class Runs(Log):
    """A run: its driver's life, its phases, its journal's rows and its wb children."""

    def drive(self, name: str) -> str:
        old = signal.getsignal(signal.SIGTERM)  # drive installs its own
        self.addCleanup(signal.signal, signal.SIGTERM, old)
        err = io.StringIO()
        with redirect_stderr(err):
            runs.drive(name)
        return err.getvalue()

    def test_a_driver_says_its_start_and_its_end_with_the_phase_it_leaves_the_run_in(self):
        self.a_run("r1", "stopped")  # not open: the first pass ends the driver
        self.assertEqual(self.drive("r1"), "")
        machine = store.machine()
        self.assertEqual(self.said("N", "run"), [f"driver started run=r1 phase=stopped machine={machine}",
                                                 "driver exited run=r1 how=done phase=stopped"])
        self.assertTrue(all(tc.LINE.fullmatch(ln) for ln in self.lines()), self.lines())
        # and nothing of it in the run's own directory, which its Watcher watches
        self.assertEqual(sorted(p.name for p in runs.run_dir("r1").iterdir()), ["run.json", "status.json"])

    def test_a_driver_a_signal_ends_says_so_and_that_the_run_is_left_open(self):
        self.a_run("r1", "running")
        with mock.patch.object(runs, "_resume_items"), mock.patch.object(runs, "tick", side_effect=runs._on_term), \
                self.assertRaises(SystemExit):
            self.drive("r1")
        self.assertEqual(self.said("N", "run")[-1], "driver exited run=r1 how=signal phase=running")

    def test_a_second_driver_is_refused_on_stderr_as_before_and_in_the_log(self):
        self.a_run("r1", "running")
        with store.locked(store.task_lock("r1", "drive")):
            self.assertEqual(self.drive("r1"), "run r1: another driver holds it\n")
        self.assertEqual(self.said("N", "run"), ["driver refused: another driver holds the run run=r1"])

    def test_a_crashed_driver_is_said_with_its_error_scrubbed_and_the_phase_it_set(self):
        self.a_run("r1", "running")
        with mock.patch.object(runs, "_resume_items"), \
                mock.patch.object(runs, "tick", side_effect=RuntimeError(f"no such key {KEY}")):
            self.assertIn("RuntimeError", self.drive("r1"))  # the traceback, in driver.log as before
        said = self.said("N", "run")
        self.assertEqual(said[1:], ['driver crashed run=r1 err="RuntimeError: no such key [redacted]"',
                                    "phase failed run=r1 was=running", "notice run_failed run=r1",
                                    "driver exited run=r1 how=crashed phase=failed"])
        self.assertNotIn(KEY, self.text())

    def test_each_wb_child_is_a_verbose_line_and_a_normal_one_when_it_fails_never_its_text(self):
        r = self.a_run()
        done = lambda code: subprocess.CompletedProcess([], code, "", f"wb: {WHY}")  # noqa: E731
        text = ["feedback", "t1", "--text", tc.PROMPT]
        with mock.patch.object(runs.subprocess, "run", return_value=done(0)):
            self.assertEqual(runs._wb(text, r).returncode, 0)
            self.assertEqual(self.said("N", "run") + self.said("V", "run"), [])  # normal: a child that worked is no line
            self.verbose()
            runs._wb(text, r)
            runs._wb(["start", "r1-code-1", "--spec", "/s/code-1.md", "--item", "1.2#a1", "--test", tc.NOTE,
                      "--setup", tc.MESSAGE], r)
        self.assertRegex(self.said("V", "run")[0], r"^wb feedback t1 --text <\d+ chars> run=r1 exit=0 ms=\d+$")
        self.assertRegex(self.said("V", "run")[1], r"^wb start r1-code-1 --spec /s/code-1\.md --item 1\.2#a1 "
                                                   r"--test <\d+ chars> --setup <\d+ chars> run=r1 exit=0 ms=\d+$")
        console.set_level("normal", by="test")
        with mock.patch.object(runs.subprocess, "run", return_value=done(3)):
            runs._wb(["discard", "t1", "--reason", tc.NOTE], r)
        with mock.patch.object(runs.subprocess, "run", side_effect=subprocess.TimeoutExpired(["wb", tc.PROMPT], 115)):
            self.assertEqual(runs._wb(["accept", "t1"], r).returncode, 124)
        normal = self.said("N", "run")
        self.assertRegex(normal[0], r"^wb discard t1 --reason <\d+ chars> run=r1 exit=3 ms=\d+$")
        self.assertRegex(normal[1], r"^wb accept t1 run=r1 exit=124 ms=\d+ timeout=115s$")
        self.clean()

    def test_a_childs_last_line_is_scrubbed_before_it_is_a_why(self):
        r = subprocess.CompletedProcess([], 3, "", f"note\nwb: the provider refused {KEY}\n")
        self.assertEqual(runs._last_line(r), "the provider refused [redacted]")
        self.assertEqual(runs._last_line(subprocess.CompletedProcess([], 124, "", "wb start timed out")),
                         "wb start timed out")

    def test_a_journal_row_is_a_line_with_its_ids_and_never_its_why(self):
        r = self.a_run()
        r.log(kind="item", stage="find", key="1", n=1, task="r1-find-1")
        r.log(kind="output", stage="find", key="1", state="filtered", why=f"verdict is {WHY}", task="r1-find-1")
        r.log(kind="null", stage="find", key="2", why=WHY, task="r1-find-2")
        r.log(kind="not_run", stage="find", key="3", why=WHY)
        r.log(kind="held", task="r1-find-4", by="driver", code=3, why=WHY, day="2026-12-06", cap=5.0, model="p/m")
        r.log(kind="amend", budget_usd=3.5, skip=["find", "fix"])
        r.log(kind="resuming", task="r1-find-4", by="driver")       # its `resumed` says it: verbose
        r.log(kind="notice", notice="run_checkpoint", item="r1-find-2")  # the journal's mark of one: verbose
        r.log(kind="start", flow="aud", flow_sha="abc")              # cmd_start's own line
        self.assertEqual(self.said("N", "run"), [
            "item started run=r1 stage=find key=1 n=1 task=r1-find-1",
            "item ended run=r1 stage=find key=1 task=r1-find-1 state=filtered",
            "item ended run=r1 stage=find key=2 task=r1-find-2 state=null",
            "item not run run=r1 stage=find key=3",
            "item held run=r1 task=r1-find-4 by=driver code=3 day=2026-12-06 cap=5.0 model=p/m",
            "amended run=r1 skip=find,fix budget_usd=3.5"])
        self.assertEqual(len(r.journal()), 9)  # the journal as it was: every row, its why with it
        self.assertEqual(r.journal()[2]["why"], WHY)
        self.verbose()
        r.log(kind="resuming", task="r1-find-4", by="resume")
        r.log(kind="notice", notice="run_checkpoint", stage="find")
        self.assertEqual(self.said("V", "run"), ["item resuming run=r1 task=r1-find-4 by=resume",
                                                 "notice mark run=r1 stage=find notice=run_checkpoint"])
        self.clean()

    def test_a_phase_that_changes_is_one_line_with_wbs_word_for_the_why_never_the_why(self):
        r = self.a_run("r1", "running")
        self.assertEqual(self.said("N", "run"), [])  # a new run's first phase is cmd_start's line
        r.set_status(spent_usd=1.0)                  # no phase in it
        r.set_status(phase="running", why="")        # the phase it has
        self.assertIsNone(r.set_status_if(lambda st: False, phase="paused", why="x"))
        r.set_status_if(lambda st: True, phase="checkpoint", why=f"r1-find-2 ended with no result: {WHY}", cause="item")
        r.set_status(phase="running", why="")
        r.set_status_if(runs._going, phase="paused", why=f"{runs.BUDGET_SAID}$2.00 spent of $2.00")
        r.set_status(phase="paused", why="x")
        r.set_status(phase="stopped", why=runs.WEB_STOP)
        self.assertEqual(self.said("N", "run"), ["phase checkpoint run=r1 was=running cause=item",
                                                 "phase running run=r1 was=checkpoint",
                                                 "phase paused run=r1 was=running because=budget",
                                                 "phase stopped run=r1 was=paused because=web"])
        self.assertEqual(runs._why_word(f"significant role: the day cap; {runs.meter.RESETS}"), "day-cap")
        self.assertEqual(runs._why_word("the run's GPU budget: 30 of 30 minutes used"), "gpu-budget")
        self.assertEqual(r.status["why"], runs.WEB_STOP)  # the status as it was
        self.clean()

    def test_a_notice_is_said_by_its_kind_never_its_text(self):
        r = self.a_run("r1", "paused")
        row = r.notify("run_paused", f"paused: {WHY}. Done work is kept")
        self.assertIn(WHY, row["text"])  # the notice as it was
        self.assertEqual(self.said("N", "run"), ["notice run_paused run=r1"])
        self.clean()

    def test_a_refused_wb_run_command_says_the_same_on_stderr_and_why_in_its_record(self):
        self.assertEqual(tc.wb("run", "status", "nosuch"), (1, "", "wb: no run 'nosuch' (wb run status lists them)\n"))
        self.assertRegex(self.said("N", "wb")[-1], r'^run status nosuch by=terminal exit=1 s=\d+\.\d\d '
                                                   r'said="no run \'nosuch\' \(wb run status lists them\)"$')
        self.assertEqual(tc.wb("run", "stop", "nosuch")[::2], (1, "wb: no run 'nosuch' (wb run status lists them)\n"))

    def test_a_run_started_says_its_flow_repo_and_budget_and_its_driver_spawned(self):
        plan = Path(self.tmp.name) / "aud.json"
        plan.write_text(json.dumps(AUDIT))
        proc = mock.Mock(pid=4242)
        with mock.patch.object(cli, "detach", return_value=proc) as detach:
            out = run_wb("run", "start", "aud", "--plan", str(plan), "--param", f"areas={PARAM},beta",
                         "--repo", str(self.repo), "--budget-usd", "2")
        self.assertIn("driver pid 4242", out)
        self.assertEqual(detach.call_args.args[0][-2:], ["drive", "aud"])
        said = self.said("N", "run")
        self.assertRegex(said[0], r"^started run=aud flow=aud source=user sha=[0-9a-f]{12} repo=\S+ base=[0-9a-f]{12} "
                                  r"budget_usd=2\.0$")
        self.assertEqual(said[1], "driver spawned run=aud pid=4242")
        self.assertRegex(self.said("N", "wb")[-1], r"^run start aud .* exit=0 ")
        self.clean()  # the param's value neither in the run's lines nor in the command's record

    def test_a_driver_that_outlives_its_stop_is_said_and_one_that_ends_is_not(self):
        r = self.a_run("r1", "stopped")
        r.set_status(pid=4242)
        self.verbose()
        with mock.patch.object(runs, "driver_alive", return_value=True), mock.patch.object(runs.os, "kill") as kill:
            with mock.patch("workbench.watch.wait_exit", return_value=True):  # it ended: every stop, and no line
                runs._stop_driver(r)
            kill.assert_called_once_with(4242, signal.SIGTERM)
            self.assertEqual(self.said("N", "run") + self.said("V", "run"), [])
            with mock.patch("workbench.watch.wait_exit", return_value=False):
                runs._stop_driver(r)
            self.assertEqual(self.said("N", "run"), ["driver still alive 10 s after its SIGTERM run=r1 pid=4242"])
            # a signal that could not be sent was dropped unsaid: verbose, and the wait goes on
            kill.side_effect = PermissionError(1, "Operation not permitted")
            with mock.patch("workbench.watch.wait_exit", return_value=True):
                runs._stop_driver(r)
        self.assertEqual(self.said("V", "run"), ["driver's SIGTERM not sent run=r1 pid=4242 "
                                                 'err="PermissionError: [Errno 1] Operation not permitted"'])
        self.assertEqual(len(self.said("N", "run")), 1)

    def test_an_items_question_refused_in_a_run_and_a_half_started_item_failed_are_said(self):
        from workbench import ask_mcp
        r = self.a_run("r1", "running")
        store.write_json(r.dir / "run.json", {"name": "r1", "flow": AUDIT, "params": {"areas": ["alpha", "beta"]},
                                              "repo": str(self.repo)})
        asking, cut = store.Task("r1-find-1"), store.Task("r1-find-2")
        for n, t in enumerate((asking, cut), 1):
            t.dir.mkdir(parents=True)
            store.write_json(t.dir / "task.json", {"name": t.name, "run": "r1", "report": True})
            store.append_jsonl(r.dir / "journal.jsonl", {"kind": "item", "stage": "find", "key": str(n), "n": n,
                                                         "task": t.name})
        asking.set_status(phase="asking", asking="0123abcd")
        ask_mcp.ask_dir(asking).mkdir()
        store.write_json(ask_mcp.ask_dir(asking) / "0123abcd.json", {"question": tc.MESSAGE})
        old = time.time() - cli.REAP_GRACE - 5
        os.utime(cut.dir / "task.json", (old, old))  # its wb start was cut off: a task.json and no status
        with mock.patch.object(cli, "reap"), mock.patch.object(runs, "_take"):
            self.assertTrue(runs.tick(r))
            self.assertTrue(runs.tick(r))  # a pass that finds nothing new says nothing
        self.assertFalse(ask_mcp.is_open(asking, "0123abcd"))
        self.assertEqual(cut.status["phase"], "failed")
        self.assertEqual(self.said("N", "run"), [
            "item's question refused: no one answers in a run run=r1 task=r1-find-1 id=0123abcd",
            "half-started item failed: its wb start was cut off before its first status task=r1-find-2"])
        self.clean()

    def test_a_closed_run_archived_is_said_and_one_the_archive_has_by_name_at_verbose(self):
        r = self.a_run("r1", "closed")
        self.assertEqual(runs.archive(-1), 1)
        self.assertFalse(r.dir.exists())
        self.assertEqual(self.said("N", "run"), ["archived run=r1"])
        again = self.a_run("r1", "closed")  # its name was taken by hand again: it stays where it is
        self.assertEqual(runs.archive(-1), 0)
        self.assertEqual(self.said("V", "run"), [])
        self.verbose()
        self.assertEqual(runs.archive(-1), 0)
        self.assertTrue(again.dir.exists())
        self.assertEqual(self.said("V", "run"), ["not archived: the archive has a run of its name run=r1"])
        self.assertEqual(self.said("N", "run"), ["archived run=r1"])

    def test_a_flow_import_whose_clone_times_out_says_how_long_and_never_gits_argv(self):
        # the review of 2026-12-06: str() of the timeout is git clone's whole argv, the URL's
        # userinfo (a token) with it, and it was the refusal's line on stderr; put back, no test saw it
        url = f"https://{tc.GITHUB_TOKEN}@git.example.test/flows.git"
        gone = subprocess.TimeoutExpired(["git", "clone", "--depth", "1", url, "/tmp/imports/flows"], 60)
        with mock.patch.object(skills, "fetch", side_effect=gone):
            code, out, err = tc.wb("flow", "import", url)
        self.assertEqual((code, out, err), (1, "", "wb: timed out after 60 s (git)\n"))
        self.assertRegex(self.said("N", "wb")[-1], r'^flow import .* exit=1 s=\d+\.\d\d said="timed out after 60 s \(git\)"$')
        self.assertNotIn(tc.GITHUB_TOKEN, self.text())
        # what fetch itself refuses with is the line as before
        with mock.patch.object(skills, "fetch", side_effect=RuntimeError("git clone failed: no such repository")):
            self.assertEqual(tc.wb("flow", "import", "acme/flows")[2], "wb: git clone failed: no such repository\n")

    def test_a_bundle_installed_is_said_with_how_many_files_it_put_and_replaced(self):
        tmp = Path(self.tmp.name)
        root = tmp / "bundle"
        (root / "flows").mkdir(parents=True)
        (root / "flows" / "aud.json").write_text(json.dumps(AUDIT))
        with mock.patch.dict(os.environ, {"WB_FLOWS": str(tmp / "flows"), "WB_ROLES": str(tmp / "roles")}):
            self.assertEqual(len(runs.install_bundle(root)), 1)
            with self.assertRaises(RuntimeError):  # yours already: nothing taken, nothing said
                runs.install_bundle(root)
            runs.install_bundle(root, force=True)
        self.assertEqual(self.said("N", "run"), [f"bundle installed files=1 replaced=0 src={console.where(root)}",
                                                 f"bundle installed files=1 replaced=1 src={console.where(root)}"])

    def test_the_counts_are_a_verbose_line_only_for_a_pass_that_changed_them(self):
        # the task's rule (2026-12-06): never a line a pass. The driver passes every few seconds
        # and at each change in its directories; status.json is written only when a count moved
        r = self.a_run("r1", "running")
        store.write_json(r.dir / "run.json", {"name": "r1", "flow": AUDIT, "params": {"areas": ["alpha", "beta"]},
                                              "repo": str(self.repo)})
        runs._write_status(r, runs.state(r))  # its two items, pending: written, and at normal never said
        self.assertEqual(r.status["stages"]["find"]["running"], 2)
        self.assertEqual(self.said("N", "run") + self.said("V", "run"), [])
        self.verbose()
        for _ in range(3):
            runs._write_status(r, runs.state(r))  # passes that changed nothing
        # the counts' lines alone: `card used`, said once a process for each role card read, is
        # here or not by which test ran first (CI's shard 5, 2026-12-07)
        self.assertEqual([ln for ln in self.said("V", "run") if ln.startswith("counts ")], [])
        r.log(kind="item", stage="find", key="1", n=1, task="r1-find-1")
        r.log(kind="null", stage="find", key="1", why=WHY, task="r1-find-1")
        for _ in range(3):
            runs._write_status(r, runs.state(r))
        store.write_json(r.output_file("find", 2), {"key": "2", "result": {"findings": [], "covered": []}})
        r.log(kind="item", stage="find", key="2", n=2, task="r1-find-2")
        r.log(kind="output", stage="find", key="2", state="done", why="", task="r1-find-2")
        for _ in range(3):
            runs._write_status(r, runs.state(r))
        self.assertEqual([ln for ln in self.said("V", "run") if ln.startswith("counts ")], [
            "counts run=r1 usd=0 gpu_min=0.0 stages=find:running=1,null=1",
            "counts run=r1 usd=0 gpu_min=0.0 stages=find:done=1,null=1"])
        self.clean()

    def test_an_items_notice_taken_for_the_run_is_one_verbose_line_however_often_it_is_looked_at(self):
        r = self.a_run("r1", "running")
        for n in (1, 2):
            t = store.Task(f"r1-find-{n}")
            t.dir.mkdir(parents=True)
            store.write_json(t.dir / "task.json", {"name": t.name, "run": "r1"})
        store.append_jsonl(r.dir / "notify.jsonl", {"ts": time.time(), "task": "r1-find-1", "kind": "review", "text": WHY})
        runs._ack_items(r)
        self.assertEqual(self.said("N", "run") + self.said("V", "run"), [])
        self.assertGreater(cli._acked(store.Task("r1-find-1")), 0)  # taken all the same
        store.append_jsonl(r.dir / "notify.jsonl", {"ts": time.time(), "task": "r1-find-1", "kind": "failed", "text": WHY})
        store.append_jsonl(r.dir / "notify.jsonl", {"ts": time.time(), "task": "r1-find-2", "kind": "stuck", "text": WHY})
        self.verbose()
        real = cli.claim_ack
        with mock.patch.object(cli, "claim_ack", side_effect=lambda t, ts: t.name != "r1-find-2" and real(t, ts)):
            for _ in range(3):  # every pass of the driver looks; another taker had the second first
                runs._ack_items(r)
        self.assertEqual(self.said("V", "run"), ["item's notice taken for the run run=r1 task=r1-find-1 kind=failed"])
        self.clean()

    def test_a_decision_the_ledger_cannot_take_is_a_verbose_line_and_the_item_goes_on(self):
        run = runs.Run("dec")
        store.write_json(run.dir / "run.json", {"name": "dec", "flow": runs.settled(runs.load_flow("audit")),
                                                "repo": str(self.repo), "base": "HEAD",
                                                "params": {"areas": ["src"], "focus": "lost data", "drop_at": "0.8"}})
        run.set_status(phase="running")
        finding = {"title": "t", "claim": WHY, "where": "src/a.py:3", "evidence": "e"}
        store.write_json(run.output_file("find", 1), {"key": "1", "result": {"findings": [finding, {**finding, "title": "u"}]}})
        run.log(kind="item", stage="find", key="1", n=1, task="dec-find-1")
        run.log(kind="output", stage="find", key="1", state="done", why="", task="dec-find-1")
        full = OSError(28, "No space left on device")
        self.verbose()
        with mock.patch.object(decide, "mode_or_off", return_value=("record", "")), \
                mock.patch.object(decide, "ask", return_value={"drop": {"type": "noul", "noul": 0.1}}), \
                mock.patch.object(decide, "record", side_effect=full), \
                mock.patch.object(decide, "outcome", side_effect=full):
            self.assertTrue(runs._decide_pass(run, runs.stage_by(run.flow, "dedup"), runs.state(run)))
            st = runs.state(run)
            self.assertEqual([i.state for i in st["dedup"]], ["done", "done"])  # the ledger is a measurement
            runs._decide_outcome(run, runs.stage_by(run.flow, "verify"), st["verify"][0], "done")
        err = 'err="OSError: [Errno 28] No space left on device"'
        self.assertEqual([ln for ln in self.said("V", "run") if "recorded" in ln], [
            f"decision not recorded run=dec stage=dedup key=1.1 {err}",
            f"decision not recorded run=dec stage=dedup key=1.2 {err}",
            f"decision's outcome not recorded run=dec stage=dedup key=1.1 {err}"])
        self.assertEqual([ln for ln in self.said("N", "run") if "recorded" in ln], [])
        self.clean()

    def test_a_flow_file_a_listing_passes_over_is_said_once_at_verbose(self):
        flows = Path(self.tmp.name) / "flows"
        flows.mkdir()
        (flows / "broken.json").write_text("{ not json")
        runs._SAID_ONCE.clear()
        with mock.patch.dict(os.environ, {"WB_FLOWS": str(flows)}):
            self.assertIn(("broken", "yours", "(unreadable)"), runs.flow_names())
            self.assertEqual(self.said("V", "run"), [])
            self.verbose()
            runs.flow_names()
            runs.flow_names()  # a listing read again: nothing new to say
        said = self.said("V", "run")
        self.assertEqual(len(said), 1, said)
        self.assertRegex(said[0], r"^flow file passed over file=\S+/flows/broken\.json err=\"JSONDecodeError: ")


class Driven(Log):
    """A run driven for real, on the fake OpenCode: the detached driver's own lines, start to exit."""

    def setUp(self):
        super().setUp()
        os.environ["FAKE_SCENARIO"] = "ok"

    def tearDown(self):
        for n in runs.all_runs():  # the drivers first, while WB_HOME is still the test's
            runs._stop_driver(runs.Run(n))
        super().tearDown()

    def test_a_run_driven_to_its_end_is_in_the_log_from_its_drivers_start_to_its_exit(self):
        found = {"id": "A1", "file": "README.md", "line": 1, "claim": WHY, "evidence": "README.md:1",
                 "fix": "say so", "severity": "medium", "score": 7}
        os.environ["FAKE_RESULT_BY"] = json.dumps({"Audit area alpha": {"findings": [found], "covered": ["README.md"]}})
        plan = Path(self.tmp.name) / "aud.json"
        plan.write_text(json.dumps(AUDIT))
        run_wb("run", "start", "aud", "--plan", str(plan), "--param", "areas=alpha", "--repo", str(self.repo))
        run = runs.Run("aud")
        self.assertTrue(wait_exit(run.status["spawned"], 180), run.status)  # the driver ends with the run: no poll
        self.assertEqual(run.status["phase"], "review", run.journal())
        driver = next(re.search(r"run\[(\d+)\] driver started", ln) for ln in self.lines() if "driver started" in ln)[1]
        mine = [re.sub(r"^\S+ ", "", ln).replace(f"run[{driver}] ", "", 1) for ln in self.lines() if f" run[{driver}] " in ln]
        self.assertEqual(mine, [f"N driver started run=aud phase=running machine={store.machine()}",
                                "N item started run=aud stage=find key=1 n=1 task=aud-find-1",
                                "N item ended run=aud stage=find key=1 task=aud-find-1 state=done",
                                "N phase review run=aud was=running",
                                "N notice run_done run=aud",
                                "N driver exited run=aud how=done phase=review"])
        # the item's own commands are the children's records: its start, then the accept of its report
        words = [ln.split(" by=")[0] for ln in self.said("N", "wb")]
        self.assertEqual([w.split(" ")[:2] for w in words if w.startswith(("start aud-find-1", "accept aud-find-1"))],
                         [["start", "aud-find-1"], ["accept", "aud-find-1"]])
        self.assertIn(WHY, json.dumps(runs.report_of("aud")))  # the finding is in the run's report, and nowhere in the log
        self.clean()


class Schedules(Log):
    """A schedule added, removed and fired: its lines, its children's, and what a fire never says."""

    def setUp(self):
        super().setUp()
        tmp = Path(self.tmp.name)
        self.bin = tmp / "sched-bin"
        self.bin.mkdir()
        (self.bin / "systemctl").write_text('#!/bin/sh\necho "${FAKE_SYSTEMCTL_SAYS:-the unit is masked}" >&2\n'
                                            'exit "${FAKE_SYSTEMCTL_EXIT:-0}"\n')
        # systemd's own reading of an --at that is no [DAYS] HH:MM: it takes it, or (FAKE_ANALYZE_EXIT) says no
        (self.bin / "systemd-analyze").write_text('#!/bin/sh\n[ "${FAKE_ANALYZE_EXIT:-0}" = 0 ] || '
                                                  'echo "Failed to parse calendar specification" >&2\n'
                                                  'exit "${FAKE_ANALYZE_EXIT:-0}"\n')
        # a claude that prints a result as claude -p does, or (FAKE_CLAUDE_FAILS) what a broken one does
        (self.bin / "claude").write_text(textwrap.dedent(f"""\
            #!{sys.executable}
            import json, os, sys
            if os.environ.get("FAKE_CLAUDE_FAILS"):
                print({CHILD_SAID!r})
                print("auth failed for " + {KEY!r} + " " + {CHILD_SAID!r}, file=sys.stderr)
                sys.exit(1)
            print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "num_turns": 2,
                              "session_id": "0b9c3f6e-1d2a-4c55-9e1f-7a8b9c0d1e2f", "result": {CHILD_SAID!r},
                              "usage": {{"input_tokens": 1, "output_tokens": 2}}}}))
            """))
        for p in self.bin.iterdir():
            p.chmod(0o755)
        os.environ.update(PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}", XDG_CONFIG_HOME=str(tmp / "xdg"),
                          WB_FLOWS=str(tmp / "flows"))
        (tmp / "flows").mkdir()
        (tmp / "flows" / "night.json").write_text(json.dumps(
            {"v": 1, "name": "night", "budget_usd": 0, "params": {"areas": {"type": "list", "default": []}},
             "stages": [{"id": "find", "card": "find", "items": "{params.areas}"},
                        {"id": "claude", "final": True, "from": "find"}]}))
        self.backlog = tmp / "backlog.md"
        self.backlog.write_text(BACKLOG + "\n")
        for patch in (mock.patch.object(schedule, "_macos", return_value=False),
                      mock.patch.object(cli, "keep_awake", return_value=False)):  # no inhibitor on the test's pid
            patch.start()
            self.addCleanup(patch.stop)

    def add(self, name="night", *extra) -> str:
        return run_wb("schedule", "add", name, "--file", str(self.backlog), "--repo", str(self.repo),
                      "--at", "Sun 02:00", "--driver", "claude", *extra)

    def fire(self, name="night") -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = schedule.fire(name)
        return code, out.getvalue(), err.getvalue()

    def test_a_schedule_added_and_removed_is_said_and_each_systemctl_call_at_verbose(self):
        self.add()
        unit = f"night-{schedule.profile_tag()}"
        self.assertEqual(self.said("N", "schedule"), [
            f'added name=night at="Sun 02:00" repo={console.where(self.repo)} file={console.where(self.backlog)} '
            f"driver=claude unit={unit}"])
        self.assertEqual(self.said("V", "schedule"), [])
        self.verbose()
        self.assertIn("removed schedule night", run_wb("schedule", "rm", "night"))
        self.assertEqual(self.said("N", "schedule")[-1], "removed name=night timer=removed")
        calls = self.said("V", "schedule")
        self.assertRegex(calls[0], rf"^systemctl --user disable --now wb-schedule-{unit}\.timer exit=0 ms=\d+$")
        self.assertRegex(calls[1], r"^systemctl --user daemon-reload exit=0 ms=\d+$")

    def test_a_systemctl_that_fails_is_a_normal_line_and_the_refusal_is_recorded(self):
        os.environ["FAKE_SYSTEMCTL_EXIT"] = "1"
        code, _, err = tc.wb("schedule", "add", "night", "--file", str(self.backlog), "--repo", str(self.repo),
                             "--at", "Sun 02:00", "--driver", "claude")
        self.assertEqual(code, 1)
        self.assertIn("no systemd user manager takes the timer here (--user daemon-reload: the unit is masked)", err)
        said = self.said("N", "schedule")
        self.assertRegex(said[0], r'^systemctl --user daemon-reload exit=1 ms=\d+ said="the unit is masked"$')
        self.assertNotIn("added", " ".join(said))
        self.assertIn("exit=1", self.said("N", "wb")[-1])
        self.assertEqual(schedule.names(), [])

    def test_what_systemctl_said_is_in_the_log_as_foreign_text_and_on_stderr_as_before(self):
        # the review of 2026-12-06: a bus error can quote a key with no shape; console.foreign's
        # any-long-run rule is what takes it out, and without it in _run no test said so
        os.environ.update(FAKE_SYSTEMCTL_EXIT="1", FAKE_SYSTEMCTL_SAYS=f"Failed to connect to bus: {tc.LONG_RUN}")
        code, _, err = tc.wb("schedule", "add", "night", "--file", str(self.backlog), "--repo", str(self.repo),
                             "--at", "Sun 02:00", "--driver", "claude")
        self.assertEqual(code, 1)
        self.assertIn(tc.LONG_RUN, err)  # the refusal's own line, byte for byte
        self.assertRegex(self.said("N", "schedule")[0], r'^systemctl --user daemon-reload exit=1 ms=\d+ '
                                                        r'said="Failed to connect to bus: \[redacted\]"$')
        self.assertNotIn(tc.LONG_RUN, self.text())

    def test_a_childs_no_that_is_an_answer_is_a_verbose_line_and_one_that_cannot_start_a_normal_one(self):
        # `quiet`: systemd-analyze's no to an --at, launchctl bootout's with no earlier unit
        os.environ["FAKE_ANALYZE_EXIT"] = "1"
        when = "every blue moon"
        with self.assertRaises(schedule.ScheduleError) as e:
            schedule.parse_at(when)
        self.assertIn("nor an OnCalendar systemd takes: Failed to parse calendar specification", str(e.exception))
        self.assertEqual(schedule._run(["systemctl", "--user", "stop", "x.timer"], quiet=True)[0], 0)
        os.environ["FAKE_SYSTEMCTL_EXIT"] = "5"
        self.assertEqual(schedule._run(["systemctl", "--user", "stop", "x.timer"], quiet=True),
                         (5, "the unit is masked"))
        self.assertEqual(self.said("N", "schedule") + self.said("V", "schedule"), [])
        self.verbose()
        with self.assertRaises(schedule.ScheduleError):
            schedule.parse_at(when)
        schedule._run(["systemctl", "--user", "stop", "x.timer"], quiet=True)
        os.environ["FAKE_ANALYZE_EXIT"] = "0"
        self.assertEqual(schedule.parse_at(when)["calendar"], when)
        said = self.said("V", "schedule")
        self.assertEqual(len(said), 3, said)
        self.assertRegex(said[0], r"^systemd-analyze calendar <15 chars> exit=1 ms=\d+$")
        self.assertRegex(said[1], r'^systemctl --user stop x\.timer exit=5 ms=\d+ said="the unit is masked"$')
        self.assertRegex(said[2], r"^systemd-analyze calendar <15 chars> exit=0 ms=\d+$")
        self.assertEqual(self.said("N", "schedule"), [])
        # a child that can't start is no answer: normal, quiet or not, with why and never its words
        gone = str(self.bin / "no-such-launchctl")
        self.assertEqual(schedule._run([gone, "bootout", "gui/501/x"], quiet=False)[0], 127)
        self.assertRegex(self.said("N", "schedule")[0], r'no-such-launchctl bootout gui/501/x exit=127 ms=\d+ '
                                                        r'err="FileNotFoundError: \[Errno 2\] No such file or directory')

    def test_a_unit_under_its_old_name_removed_is_said(self):
        self.add()
        unit = f"night-{schedule.profile_tag()}"
        self.assertEqual(len(self.said("N", "schedule")), 1)  # added: no earlier unit, nothing removed
        for p in schedule.unit_files("night"):  # as written before #1797, under the name alone
            p.write_text("[Unit]\n")
        with mock.patch.object(schedule, "_ours", return_value=False):
            schedule._drop_old("night", unit)  # another profile's: left, unsaid
        self.assertEqual(len(self.said("N", "schedule")), 1)
        with mock.patch.object(schedule, "_ours", return_value=True):
            schedule._drop_old("night", unit)
            schedule._drop_old("night", unit)  # gone now
        self.assertEqual(self.said("N", "schedule")[1:], [f"its unit under the old name removed name=night unit=night now={unit}"])
        self.assertFalse(any(p.exists() for p in schedule.unit_files("night")))

    def test_a_fire_of_no_schedule_says_the_same_on_stderr_and_in_the_log(self):
        self.assertEqual(self.fire("nosuch"), (1, "", "wb schedule fire: no schedule 'nosuch'\n"))
        self.assertEqual(self.said("N", "schedule"), ["fire: no such schedule name=nosuch"])

    def test_a_fire_skipped_while_the_last_one_runs_is_said_with_why(self):
        self.add()
        lock = schedule.lock_path("night")
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(lock, "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            self.assertEqual(self.fire()[0], 0)
        self.assertEqual(self.said("N", "schedule")[-1], 'fire skipped name=night why="the last fire is still running"')

    def test_a_backlog_fire_says_its_start_and_its_outcome_and_never_the_backlog_or_the_drivers_words(self):
        self.add()
        self.verbose()
        code, out, err = self.fire()
        self.assertEqual((code, err), (0, ""), out)
        batch = f"night-{time.strftime('%Y-%m-%d')}"
        normal = self.said("N", "schedule")
        self.assertEqual(normal[-2:], [
            "fire begins name=night what=backlog driver=claude",
            f"fire ran name=night batch={batch} exit=0 session=0b9c3f6e-1d2a-4c55-9e1f-7a8b9c0d1e2f tasks=0"])
        child = [ln for ln in self.said("V", "schedule") if "claude -p" in ln]
        self.assertRegex(child[0], r"claude -p --output-format json --max-turns 300 .* -- <[\d,]+ chars>: started "
                                   r"name=night turns=300 hours=12$")
        self.assertRegex(child[1], r"claude -p .* -- <[\d,]+ chars> exit=0 ms=\d+ name=night stdout_chars=\d+ "
                                   r"stderr_chars=0$")
        # the driver's whole output is the schedule's own file, as before; the log has none of it
        self.assertIn(CHILD_SAID, (schedule.sched_dir("night") / "last.json").read_text())
        self.clean()

    def test_a_failed_drivers_words_reach_neither_the_log_nor_unscrubbed_the_row(self):
        self.add()
        os.environ["FAKE_CLAUDE_FAILS"] = "1"
        code, out, err = self.fire()
        self.assertEqual((code, err), (1, ""), out)
        row = schedule.runs("night")[-1]
        self.assertEqual(row["why"], f"claude -p exited 1 without a JSON result: auth failed for [redacted] {CHILD_SAID}")
        normal = self.said("N", "schedule")
        self.assertRegex(normal[-2], r"claude -p .* -- <[\d,]+ chars> exit=1 ms=\d+ name=night stdout_chars=\d+ "
                                     r"stderr_chars=\d+$")
        self.assertEqual(normal[-1], f"fire error name=night batch={row['batch']} exit=1 tasks=0 "
                                     'why="no JSON result from the driver"')
        self.assertNotIn(KEY, out + json.dumps(schedule.runs("night")))
        self.clean()

    def test_a_fire_that_cannot_start_its_driver_says_why_on_stderr_as_before_and_in_the_log(self):
        self.add()
        self.backlog.unlink()
        code, out, err = self.fire()
        self.assertEqual((code, out, err), (1, "", f"night: the backlog file: [Errno 2] No such file or directory: "
                                                   f"'{self.backlog}'\n"))
        batch = f"night-{time.strftime('%Y-%m-%d')}"
        self.assertEqual(self.said("N", "schedule")[-2:], [
            "fire begins name=night what=backlog driver=claude",
            f'fire error name=night batch={batch} why="the backlog file: FileNotFoundError: [Errno 2] No such file '
            f'or directory: {console.where(self.backlog)}"'])
        self.backlog.write_text(BACKLOG + "\n")
        with mock.patch.object(schedule.shutil, "which", return_value=None):
            code, out, err = self.fire()
        self.assertEqual((code, out, err), (1, "", "night: claude (Claude Code) isn't on the unit's PATH\n"))
        self.assertRegex(self.said("N", "schedule")[-1], r"^fire error name=night batch=night-\S+ "
                                                         r"why=\"claude \(Claude Code\) isn't on the unit's PATH\"$")
        self.clean()

    def test_a_fires_conversation_that_cannot_be_a_thread_is_said_on_stderr_as_before_and_in_the_log(self):
        sid, err = "0b9c3f6e-1d2a-4c55-9e1f-7a8b9c0d1e2f", io.StringIO()
        with mock.patch.object(store, "thread_of", side_effect=OSError(28, "No space left on device")), redirect_stderr(err):
            self.assertEqual(schedule.fire_thread("night", {"repo": str(self.repo)}, "claude", sid), "")
        self.assertEqual(err.getvalue(), "night: its conversation isn't a thread: [Errno 28] No space left on device\n")
        self.assertEqual(self.said("N", "schedule"), ["fire's conversation isn't a thread name=night "
                                                      'err="OSError: [Errno 28] No space left on device"'])

    def test_an_opencode_fires_why_is_scrubbed_whether_an_error_event_or_its_stderr_said_it(self):
        # the review of 2026-12-06: both whys are a row's (kept, printed by wb schedule list) and
        # every headless turn's (headless.py reads this function); each leak put back passed every test
        by_value = "canaryWord-no-shape-91"  # an environment's secret: nothing in it says key
        os.environ["ACME_API_KEY"] = by_value
        event = json.dumps({"type": "error", "error": {"type": "unknown", "message": f"401: invalid x-api-key {KEY}"}})
        row = schedule.opencode_outcome(1, event + "\n", "")
        self.assertEqual(row["why"], "401: invalid x-api-key [redacted]")
        event = json.dumps({"type": "error", "error": {"message": f"the provider refused {by_value}"}})
        self.assertEqual(schedule.opencode_outcome(1, event + "\n", "")["why"], "the provider refused [redacted]")
        self.assertEqual(schedule.opencode_outcome(1, "", f"Error: {KEY}\n"),
                         {"why": "opencode run exited 1 without an event: Error: [redacted]"})
        self.assertEqual(schedule.opencode_outcome(1, f"Error: no key but {by_value}\n", "")["why"],
                         "opencode run exited 1 without an event: Error: no key but [redacted]")
        # scrubbed before the cut: a key the 200th character falls in has no shape left
        self.assertEqual(schedule.opencode_outcome(1, "", "x" * 190 + f" {KEY}")["why"],
                         "opencode run exited 1 without an event: " + "x" * 190 + " [redacted")
        event = json.dumps({"type": "error", "error": {"message": "y" * 190 + f" {KEY}"}})
        self.assertEqual(schedule.opencode_outcome(1, event, "")["why"], "y" * 190 + " [redacted")
        self.assertEqual(schedule.opencode_outcome(1, "", "boom\n"), {"why": "opencode run exited 1 without an event: boom"})

    def test_a_fires_spend_check_and_a_model_it_cannot_look_up_are_verbose_lines(self):
        Path(os.environ["WB_ROUTES"]).write_text(json.dumps({"v": 1, "day_usd": 5, "roles": {"significant": {
            "via": "api", "api": "acme/big"}}}))
        with mock.patch.object(models, "lookup", side_effect=RuntimeError(f"the catalog: {CHILD_SAID}\n{KEY}")):
            self.assertIsNone(schedule.spend_skip())
            self.assertEqual(self.said("N", "schedule") + self.said("V", "schedule"), [])
            self.verbose()
            self.assertIsNone(schedule.spend_skip())
            self.assertIsNone(schedule.spend_skip({"trivial"}))  # a flow's roles: the others aren't checked
        said = self.said("V", "schedule")
        self.assertEqual(len(said), 2, said)
        self.assertRegex(said[0], r"^a role's model can't be looked up: checked without it role=significant "
                                  r'model=acme/big err="RuntimeError: the catalog: ')
        self.assertEqual(said[1], "spend check role=significant model=acme/big verdict=room")
        self.assertNotIn(KEY, self.text())
        Path(os.environ["WB_ROUTES"]).write_text(json.dumps({"v": 1, "roles": {"significant": {
            "via": "api", "api": "acme/big"}}}))  # no day cap: skipped
        with mock.patch.object(models, "lookup", return_value=None):
            self.assertIn("significant role", schedule.spend_skip())
        self.assertEqual(self.said("V", "schedule")[2:], ["spend check role=significant model=acme/big verdict=skip"])

    def test_plugins_that_cannot_be_read_and_a_flow_that_cannot_be_read_for_its_roles_are_verbose_lines(self):
        from workbench import ocplugin
        run_wb("schedule", "add", "nightly", "--flow", "night", "--repo", str(self.repo), "--at", "Sun 02:00")
        (Path(os.environ["WB_FLOWS"]) / "night.json").write_text("{ not json")
        real = subprocess.run

        def child(argv, *a, **kw):
            if "start" not in argv:
                return real(argv, *a, **kw)
            return subprocess.CompletedProcess(argv, 1, "", "wb: the flow night can't be read\n")
        broken = mock.patch.object(ocplugin, "installs", side_effect=RuntimeError("opencode.json: not JSON"))
        with mock.patch.object(schedule.subprocess, "run", side_effect=child), broken:
            self.assertEqual(self.fire("nightly")[0], 1)
            self.assertFalse(schedule.plugin_loaded())
            self.assertEqual(self.said("V", "schedule"), [])
            self.verbose()
            self.assertEqual(self.fire("nightly")[0], 1)
            self.assertFalse(schedule.plugin_loaded())
        said = self.said("V", "schedule")
        self.assertRegex(said[0], r"^the flow can't be read for its roles: none checked name=nightly err=\"RuntimeError: ")
        self.assertEqual(said[-1], "OpenCode's plugins can't be read: taken as without the Workbench plugin "
                                   'err="RuntimeError: opencode.json: not JSON"')

    def test_a_flow_fires_child_is_said_and_its_timeout_never_writes_its_argv(self):
        run_wb("schedule", "add", "nightly", "--flow", "night", "--repo", str(self.repo), "--at", "Sun 02:00",
               "--param", f"areas={PARAM}")
        real = subprocess.run

        def child(said):
            def run(argv, *a, **kw):
                if "start" not in argv:
                    return real(argv, *a, **kw)
                if said is None:
                    raise subprocess.TimeoutExpired(argv, 115)
                return subprocess.CompletedProcess(argv, 1, "", said)
            return run
        day = time.strftime("%y%m%d")
        with mock.patch.object(schedule.subprocess, "run", side_effect=child(f"wb: the provider refused {KEY}\n")):
            self.assertEqual(self.fire("nightly")[0], 1)
        self.assertEqual(schedule.runs("nightly")[-1]["why"], "the provider refused [redacted]")
        normal = self.said("N", "schedule")
        self.assertRegex(normal[-2], rf"/bin/wb run start nightly-{day} --flow night --repo \S+ --overnight "
                                     r"--budget-usd 0 --param areas=<\d+ chars> exit=1 ms=\d+ name=nightly$")
        self.assertEqual(normal[-1], f'fire error name=nightly run=nightly-{day} flow=night why="wb run start: exit 1"')
        with mock.patch.object(schedule.subprocess, "run", side_effect=child(None)):
            code, out, _ = self.fire("nightly")
        self.assertEqual((code, schedule.runs("nightly")[-1]["why"]), (1, "wb run start timed out"))
        self.assertIn("exit=124", self.said("N", "schedule")[-2])
        self.assertNotIn(PARAM, out + json.dumps(schedule.runs("nightly")))  # str(TimeoutExpired) was the argv
        self.clean()


class Resp:
    """What models._open answers with."""
    status = 200

    def __init__(self, body: bytes):
        self.body = body

    def read(self) -> bytes:
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Decides(Log):
    """The decision model: where an ask went and how it ended; never the state, a question or an answer."""

    CFG = {"mode": "record", "url": "http://user:hunter2@127.0.0.1:9/v1/systemone?key=abc", "model": "tiny-decider"}
    Q = {"drop": {"type": "noul", "instructions": tc.NOTE}}

    def setUp(self):
        super().setUp()
        decide._SAID.clear()  # what this process said last of an endpoint and of the GPU's holders
        self.addCleanup(decide._SAID.clear)

    def ask(self, cfg=None, **kw):
        return decide.ask(tc.PROMPT, self.Q, cfg=cfg or self.CFG, place=self.repo, **kw)

    def test_an_ask_answered_is_a_verbose_line_of_host_path_status_and_sizes(self):
        body = json.dumps({"answers": {"drop": {"type": "noul", "noul": 0.93, "legend": tc.MESSAGE}}}).encode()
        with mock.patch.object(models, "_open", return_value=Resp(body)):
            self.assertEqual(self.ask()["drop"]["noul"], 0.93)
            self.assertEqual(self.said("N", "decide") + self.said("V", "decide"), [])
            self.verbose()
            self.ask()
        self.assertRegex(self.said("V", "decide")[0], r'^asked via=url host=127\.0\.0\.1:9 path=/v1/systemone '
                                                      r'model=tiny-decider status=200 questions=1 images=0 '
                                                      r'state="\d+ chars, 1 line" ms=\d+$')
        self.assertNotIn("hunter2", self.text())
        self.clean()

    def test_an_ask_the_server_fails_is_a_normal_line_with_the_status_never_the_bodys_words(self):
        err = urllib.error.HTTPError("http://127.0.0.1:9/", 500, "Server Error", {},
                                     io.BytesIO(json.dumps({"error": f"cannot parse {tc.MESSAGE}"}).encode()))
        with mock.patch.object(models, "_open", side_effect=err), self.assertRaises(decide.DecideError) as e:
            self.ask()
        self.assertIn(tc.MESSAGE, str(e.exception))  # the caller's one line, as before
        self.assertRegex(self.said("N", "decide")[0], r'^ask failed via=url host=127\.0\.0\.1:9 path=/v1/systemone '
                                                      r'model=tiny-decider status=500 why="an HTTP error" questions=1 '
                                                      r'images=0 state="\d+ chars, 1 line" ms=\d+$')
        with mock.patch.object(models, "_open", side_effect=urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))), \
                self.assertRaises(decide.DecideError):
            self.ask()
        self.assertIn('why=unreachable err="ConnectionRefusedError: [Errno 111] Connection refused"',
                      self.said("N", "decide")[1])
        with mock.patch.object(models, "_open", side_effect=KeyError(tc.MESSAGE)), self.assertRaises(KeyError):
            self.ask()  # a bug: its type alone, raised on
        self.assertIn("err=KeyError", self.said("N", "decide")[2])
        self.clean()

    def test_the_providers_key_is_known_by_value_before_a_line_could_carry_it(self):
        key = "canaryWord-no-shape-77"  # a self-hosted server's: nothing in it says key
        self.addCleanup(console._SECRETS.discard, key)
        cfg = {"mode": "record", "url": "http://decide.example.test/v1/systemone", "model": "m", "hosted": True,
               "provider": "acme"}
        with mock.patch.object(models, "auth_key", return_value=key), \
                mock.patch.object(decide, "on_this_machine", return_value=False), \
                mock.patch.object(models, "_open", side_effect=urllib.error.URLError(f"the proxy refused {key}")), \
                self.assertRaises(decide.DecideError):
            self.ask(cfg)
        self.assertIn('host=decide.example.test path=/v1/systemone model=m why=unreachable '
                      'err="the proxy refused [redacted]"', self.said("N", "decide")[0])
        self.assertNotIn(key, self.text())

    def command(self) -> dict:
        script = Path(self.tmp.name) / "fake-decide.py"
        script.write_text(textwrap.dedent(f"""\
            import json, os, sys
            if os.environ.get("FAKE_DECIDE_FAILS"):
                sys.exit("fake-decide.py: cannot read " + {CHILD_SAID!r})
            print(json.dumps({{"type": "RUN_FINISHED", "result": {{"structured": {{"answers": {{
                "drop": {{"type": "noul", "answer": 0.2}}}}}}}}}}))
            """))
        return {"mode": "record", "command": f"{sys.executable} {script} --api-key {tc.ONE_WORD}"}

    def test_a_commands_ask_shows_its_first_two_words_and_its_exit_never_its_argv(self):
        cfg = self.command()
        self.verbose()
        self.assertEqual(self.ask(cfg)["drop"]["noul"], 0.2)
        self.assertRegex(self.said("V", "decide")[0], r'^asked via=command cmd="\S*python\S* \S+/fake-decide\.py" exit=0 '
                                                      r'questions=1 images=0 state="\d+ chars, 1 line" ms=\d+$')
        os.environ["FAKE_DECIDE_FAILS"] = "1"
        with self.assertRaises(decide.DecideError):
            self.ask(cfg)
        self.assertRegex(self.said("N", "decide")[0], r'^ask failed via=command cmd="[^"]+" exit=1 '
                                                      r'why="the command failed" questions=1 ')
        self.clean()

    def test_what_it_ranked_is_ids_and_numbers_at_verbose_and_a_config_change_is_said(self):
        with mock.patch.dict(os.environ, {"WB_ROUTES": str(Path(self.tmp.name) / "routes.json")}):
            decide.write({"mode": "record", "url": "http://127.0.0.1:9/v1/systemone", "model": "tiny-decider"})
            self.assertEqual(self.said("N", "decide"), ["config changed changed=mode,model,url mode=record"])
            decide.record("flow", decide.key_of("r1", "triage", "1"), {"noul": 0.9},
                          {"pick": "drop", "run": "r1", "stage": "triage", "threshold": 0.8, "dropped": True})
            self.assertEqual(self.said("V", "decide"), [])
            self.verbose()
            key = decide.key_of("r1", "triage", "2")
            decide.record("flow", key, {"noul": 0.4, "legend": tc.MESSAGE},
                          {"pick": "keep", "run": "r1", "stage": "triage", "threshold": 0.8, "dropped": False})
            decide.outcome("flow", key, "confirmed")
        self.assertEqual(self.said("V", "decide"), [
            f"ranked point=flow key={key} pick=keep p=0.4 mode=record run=r1 stage=triage threshold=0.8 dropped=False",
            f"outcome point=flow key={key} actual=confirmed"])
        self.clean()

    def test_the_status_check_is_a_verbose_line_when_its_answer_changes_not_at_every_look(self):
        decide._SAID.clear()
        cfg = {**self.CFG, "url": "http://user:hunter2@127.0.0.1:9/?key=abc"}
        down = urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))
        with mock.patch.object(models, "_open", side_effect=down):
            self.assertEqual(decide.reachable(cfg), "unreachable ([Errno 111] Connection refused)")
            self.assertEqual(self.said("V", "decide"), [])
            self.verbose()
            for _ in range(3):  # Settings asks each time it is drawn
                decide.reachable(cfg)
        with mock.patch.object(models, "_open", return_value=Resp(b"")):
            self.assertEqual(decide.reachable(cfg), "reachable")
            decide.reachable(cfg)
        said = self.said("V", "decide")
        self.assertEqual(len(said), 2, said)
        self.assertRegex(said[0], r'^status check: unreachable host=127\.0\.0\.1:9 path=/ ms=\d+ '
                                  r'err="ConnectionRefusedError: \[Errno 111\] Connection refused"$')
        self.assertRegex(said[1], r"^status check: reachable host=127\.0\.0\.1:9 path=/ ms=\d+ status=200$")
        self.assertNotIn("hunter2", self.text())

    def test_gpu_holders_that_cannot_be_read_are_said_when_that_is_news_not_at_every_ask(self):
        # the review of 2026-12-06: every ask of a decide stage passes _busy_gpu (runs._decide_pass's
        # item loop) and each is still answered, so 60 pending items wrote the line 60 times a pass
        body = json.dumps({"answers": {"drop": {"type": "noul", "noul": 0.1}}}).encode()
        cant = ("the GPU's holders can't be read: asked as if none held it "
                'err="ValueError: gpu.json: not an object"')
        bad = mock.patch.object(models, "holders", side_effect=ValueError("gpu.json: not an object"))
        with mock.patch.object(models, "_open", side_effect=lambda *a, **kw: Resp(body)):
            with bad:
                self.assertEqual(decide._busy_gpu("http://127.0.0.1:9/v1/systemone", "tiny-decider"), "")
                for _ in range(5):  # a stage's items, an ask each: asked as if none held it
                    self.assertEqual(self.ask()["drop"]["noul"], 0.1)
            self.assertEqual(self.said("N", "decide"), [cant])
            with mock.patch.object(models, "holders", side_effect=AttributeError("'list' object has no attribute 'values'")):
                self.ask()
                self.ask()
            self.assertEqual(len(self.said("N", "decide")), 2)  # another error is news, once
            self.assertIn("err=\"AttributeError: ", self.said("N", "decide")[1])
            with mock.patch.object(models, "holders", return_value={}):
                self.ask()
                self.ask()
            self.assertEqual(self.said("N", "decide")[2:], ["the GPU's holders are read again"])
            with bad:
                self.ask()
                self.ask()
            self.assertEqual(self.said("N", "decide")[3:], [cant])  # and unreadable again is said again
        self.clean()

    def test_an_ask_a_leased_gpu_holds_off_is_a_verbose_line_and_never_a_failure(self):
        busy = "t1 holds the GPU and tiny-decider isn't loaded: not asked, so it never evicts the leased model"
        with mock.patch.object(decide, "_busy_gpu", return_value=busy), mock.patch.object(models, "_open") as sent:
            with self.assertRaises(decide.DecideBusy):
                self.ask()
            self.assertEqual(self.said("N", "decide") + self.said("V", "decide"), [])  # normal: a pass's wait, no line
            self.verbose()
            with self.assertRaises(decide.DecideBusy) as e:
                self.ask()
        sent.assert_not_called()
        self.assertEqual(str(e.exception), busy)
        said = self.said("V", "decide")
        self.assertEqual(len(said), 1, said)
        self.assertRegex(said[0], r"^not asked: a task holds the GPU and the model isn't loaded via=url "
                                  r'host=127\.0\.0\.1:9 path=/v1/systemone model=tiny-decider questions=1 images=0 '
                                  r'state="\d+ chars, 1 line" ms=\d+$')
        self.assertEqual(self.said("N", "decide"), [])
        self.clean()

    def test_a_pick_the_ledger_cannot_take_is_ranked_all_the_same_and_said_at_verbose(self):
        a, b = (Path(self.tmp.name) / n for n in ("take-1.png", "take-2.png"))
        answer = {"pick": {"type": "choice", "choice": "take2", "probabilities": {"take1": 0.2, "take2": 0.8}}}
        with mock.patch.object(decide, "mode_or_off", return_value=("record", "")), \
                mock.patch.object(decide, "ask", return_value=answer), \
                mock.patch.object(decide, "record", side_effect=OSError(28, "No space left on device")):
            self.assertEqual(decide.pick_takes([a, b], tc.PROMPT), ("record", [(0.8, b), (0.2, a)], ""))
            self.assertEqual(self.said("N", "decide") + self.said("V", "decide"), [])
            self.verbose()
            self.assertEqual(decide.pick_takes([a, b], tc.PROMPT)[2], "")
        self.assertEqual(self.said("V", "decide"), ['pick not recorded takes=2 err="OSError: [Errno 28] No space left on device"'])
        self.assertEqual(self.said("N", "decide"), [])
        self.clean()


class Drivers(Log):
    """The OpenCode driver's heartbeat: a line when it says something new, never one a beat."""

    def beat(self, **sessions):
        with mock.patch.object(store, "_lineage", return_value=[4242]):
            return driver.write_beat({"pid": 4242, "ts": time.time(), "sessions": sessions})

    def test_a_heartbeat_is_a_verbose_line_only_when_it_changes_and_never_a_title_or_directory(self):
        row = {"model": "ollama/qwen", "title": tc.TITLE, "dir": "/home/u/CANARY-project", "used": time.time()}
        self.beat(ses_a=row)
        self.assertEqual(self.said("N", "driver") + self.said("V", "driver"), [])  # normal: never
        self.verbose()
        self.beat(ses_a=row)                       # as the beat before it: nothing new
        self.beat(ses_a={**row, "used": time.time() + 30})
        self.assertEqual(self.said("V", "driver"), [])
        self.beat(ses_a=row, ses_b={"model": "deepinfra/big", "variant": "high"}, bad=7)
        self.beat(ses_a=row, ses_b={"model": "deepinfra/big", "variant": "high"}, bad=7)
        self.assertEqual(self.said("V", "driver"), ["heartbeat changed pid=4242 sessions=2 "
                                                    "models=deepinfra/big#high,ollama/qwen dropped=1"])
        store.beat_path(4242).unlink()
        self.beat(ses_a=row)
        self.assertEqual(self.said("V", "driver")[-1], "first heartbeat pid=4242 sessions=1 models=ollama/qwen")
        self.assertEqual(store.read_json(store.beat_path(4242), {})["sessions"]["ses_a"]["title"], tc.TITLE)
        self.clean()

    def test_a_routes_file_that_cannot_be_read_is_a_verbose_line_where_the_drivers_lines_go_on_without_it(self):
        Path(os.environ["WB_ROUTES"]).write_text("{ not json")
        self.assertEqual(driver.agents_models(), {})
        self.assertEqual(self.said("N", "driver") + self.said("V", "driver"), [])
        self.verbose()
        self.assertEqual(driver.agents_models(), {})
        self.assertEqual(driver.info("ses_a", row={})["pin"], routes.DRIVER_SESSION)
        self.assertEqual(driver.doctor_lines(), [])
        said = self.said("V", "driver")
        self.assertEqual([ln.split(" err=")[0] for ln in said], [
            "routes.json can't be read: the agents' models left out",
            "routes.json can't be read: the driver's pin left out",
            "routes.json can't be read: the driver's pin left out"])
        self.assertRegex(said[0], r' err="RoutesError: not JSON: ')
        self.assertEqual(self.said("N", "driver"), [])

    def test_local_only_marks_that_cannot_be_read_are_a_verbose_line_and_no_note(self):
        from workbench import privacy
        broken = RuntimeError(f"commands.json isn't JSON near {KEY}")
        with mock.patch.object(privacy, "local_only_place", side_effect=broken):
            self.assertEqual(driver.notes("acme/big", None, "api", str(self.repo)), [])
            self.assertEqual(self.said("N", "driver") + self.said("V", "driver"), [])
            self.verbose()
            self.assertEqual(driver.notes("acme/big", None, "api", str(self.repo)), [])
            driver.notes("acme/big", None, "gpu", str(self.repo))  # a GPU driver: the marks aren't read
        self.assertEqual(self.said("V", "driver"), ["the local-only marks can't be read: no note of them "
                                                    'err="RuntimeError: commands.json isn\'t JSON near [redacted]"'])
        self.assertNotIn(KEY, self.text())

    def test_notes_said_once_are_a_verbose_line_of_their_kinds_never_their_keys(self):
        self.verbose()
        notes = [{"key": "own:p/m", "text": "t"}, {"key": f"local:p/m:/home/u/{tc.ONE_WORD}", "text": "t"}]
        self.assertEqual(len(driver.once(notes)), 2)
        self.assertEqual(driver.once(notes), [])
        self.assertEqual(self.said("V", "driver"), ["notes said once n=2 kinds=local,own"])
        self.clean()


class Cards(Log):
    """Role cards: a shipped one copied or reset is said; which file a card is, once, at verbose."""

    def setUp(self):
        super().setUp()
        os.environ["WB_ROLES"] = str(Path(self.tmp.name) / "roles")
        cards._SAID.clear()

    def test_a_shipped_card_copied_and_reset_is_said(self):
        mine = cards.roles_dir() / "build.md"
        cards.copy_shipped(cards.SHIPPED / "build.md", mine)
        cards.copy_shipped(cards.SHIPPED / "build.md", mine, force=True)
        cards.reset_shipped(cards.SHIPPED / "build.md", mine)
        said = self.said("N", "run")
        self.assertRegex(said[0], rf"^shipped copy made yours name=build file={console.where(mine)} sha=[0-9a-f]{{12}}$")
        self.assertRegex(said[1], r"^shipped copy made yours name=build .* sha=[0-9a-f]{12} replaced=True$")
        self.assertEqual(said[2], f"reset to the shipped one name=build kept={console.where(mine)}.bak")

    def test_which_file_a_card_is_is_said_once_and_again_when_it_changes(self):
        cards.load("build")
        self.assertEqual(self.said("V", "run"), [])
        self.verbose()
        for _ in range(3):  # a run's driver loads each stage's card every pass
            cards.load("build")
        self.assertEqual(self.said("V", "run"), [f"card used name=build file={console.where(cards.SHIPPED / 'build.md')} "
                                                 "where=shipped"])
        mine = cards.roles_dir() / "build.md"
        cards.copy_shipped(cards.SHIPPED / "build.md", mine)
        cards.load("build")
        self.assertEqual(self.said("V", "run")[-1], f"card used name=build file={console.where(mine)} where=yours")

    def test_a_card_of_the_users_that_cannot_be_read_is_said_and_a_role_with_no_card_is_not(self):
        self.verbose()
        self.assertIsNone(cards.legacy_role("significant"))  # no card by the name: most roles have none
        self.assertEqual(self.said("V", "run"), [])
        cards.roles_dir().mkdir(parents=True)
        (cards.roles_dir() / "build.md").write_text("---\ntools: everything\n---\nbody\n")
        self.assertIsNone(cards.legacy_role("build"))
        self.assertIsNone(cards.legacy_role("build"))
        said = self.said("V", "run")
        self.assertEqual(len(said), 1, said)
        self.assertRegex(said[0], r'^card can\'t be read: gone on without it name=build err="RuntimeError: ')

    def test_a_copy_or_a_shipped_file_a_listing_cannot_read_is_said_once_at_verbose(self):
        cards.roles_dir().mkdir(parents=True)
        mine = cards.roles_dir() / "build.md"
        mine.write_bytes(b"\xff\xfe not UTF-8")
        flow = cards.roles_dir() / "flow.json"
        flow.write_text("{ not json")
        look = lambda: next(r for r in cards.rows() if r["name"] == "build")  # noqa: E731
        self.assertEqual((look()["where"], look()["description"]), ("yours", "(unreadable)"))
        self.assertIsNone(cards.recorded_from(flow))
        self.assertEqual(self.said("V", "run"), [])
        self.verbose()
        for _ in range(3):  # Settings lists the cards each time it is drawn
            self.assertEqual(look()["mark"], "shadows shipped")
            self.assertIsNone(cards.recorded_from(flow))
        gone = PermissionError(13, "Permission denied")
        with mock.patch.object(Path, "read_bytes", side_effect=gone):
            self.assertEqual(cards.shadow_mark(mine, cards.SHIPPED / "build.md", "abc"), "shadows shipped")
            cards.shadow_mark(mine, cards.SHIPPED / "build.md", "abc")
        said = self.said("V", "run")
        self.assertEqual([ln.split(" err=")[0] for ln in said], [
            f"card can't be read: gone on without it name={console.where(mine)}",
            f"copy can't be read: gone on without it name={console.where(mine)}",
            f"copy can't be read: gone on without it name={console.where(flow)}",
            f"shipped copy can't be read: gone on without it name={console.where(cards.SHIPPED / 'build.md')}"])
        self.assertRegex(said[0], r' err="UnicodeDecodeError: ')
        self.assertRegex(said[2], r' err="JSONDecodeError: ')
        self.assertIn('err="PermissionError: [Errno 13] Permission denied"', said[3])
        self.assertEqual(self.said("N", "run"), [])
