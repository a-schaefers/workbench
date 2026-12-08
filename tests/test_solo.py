"""Orchestrator only (2026-12-07, the owner's "do it" of 2026-12-06): the Agents switch's fourth
stop. Subagents pause, an hour unless said, and the pause ends by itself once its time is read past
($WB_HOME/subagents.json, routes.solo). One gate, routes.admit, is asked by every path that starts a
subagent: wb start (a door card's too), feedback, next, resume, a run's items, a schedule's fire,
wb bench run, and the runner before each round it starts itself. A round already running finishes;
the orchestrator takes an open task over with no coding question."""
import io
import json
import os
import subprocess
import time
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from workbench import chat, cli, door, models, routes, runner, runs, schedule, settings, store
from tests.test_workbench import TEST_CMD, Base, run_wb


def wb(*argv) -> tuple[int, str]:
    """`wb <argv>` in this process: its exit status and what it said, both streams."""
    out, err, code = io.StringIO(), io.StringIO(), 0
    with redirect_stdout(out), redirect_stderr(err):
        try:
            cli.main(list(argv))
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 1
    return code, out.getvalue() + err.getvalue()


class Solo(Base):
    def setUp(self):
        super().setUp()
        os.environ["FAKE_SCENARIO"] = "ok"

    def pause(self, word="solo"):
        code, out = wb("route", "all", word)
        self.assertEqual(code, 0, out)
        self.assertIsNotNone(routes.solo())
        return out

    def task(self, name, scenario="ok", *extra) -> store.Task:
        """A GPU task written as wb start writes it, its runner left for the test to drive here."""
        os.environ["FAKE_SCENARIO"] = scenario
        with mock.patch.object(cli, "spawn_runner"):
            code, out = wb("start", name, "--spec", str(self.spec), "--repo", str(self.repo), "--model", "mimo",
                           "--no-base-check", *extra)
        self.assertEqual(code, 0, out)
        return store.Task(name)

    def at_review(self, name) -> store.Task:
        task = self.task(name)
        runner.drive(task)
        task.set_status(pid=None)
        self.assertEqual(task.status["phase"], "review", task.status)
        return task

    def notices(self, name, kind="stuck"):
        got, _ = store.read_jsonl(store.home() / "notify.jsonl")
        return [r for r in got if r.get("task") == name and r["kind"] == kind]


class Gate(Solo):
    def test_wb_start_refuses_a_new_task_while_subagents_are_paused_and_writes_nothing(self):
        self.pause()
        code, out = wb("start", "t-new", "--spec", str(self.spec), "--repo", str(self.repo), "--model", "mimo")
        self.assertEqual(code, 3, out)
        self.assertIn(f"{routes.SOLO_SAID} until ", out)
        self.assertIn("do this work yourself, directly, instead of starting a subagent", out)
        self.assertFalse(store.Task("t-new").exists)

    def test_a_door_cards_start_is_refused_before_its_turn_is_set_up(self):
        self.pause()
        with mock.patch.object(door, "card_of", return_value=object()), mock.patch.object(door, "start") as started:
            code, out = wb("start", "ask-1", "--card", "browse-report", "--spec", str(self.spec), "--repo", str(self.repo))
        self.assertEqual(code, 3, out)
        self.assertIn(routes.SOLO_SAID, out)
        started.assert_not_called()

    def test_feedback_next_and_resume_refuse_a_round_of_an_open_task_and_name_the_takeover(self):
        task = self.at_review("t-open")
        tip = lambda: subprocess.run(["git", "-C", str(task.worktree), "rev-parse", "HEAD"],  # noqa: E731
                                     capture_output=True, text=True, check=True).stdout
        head = tip()
        steps = task.status.get("steps", 1)
        nxt = Path(self.tmp.name) / "next.md"
        nxt.write_text("Write 43 too.\n")
        self.pause()
        for argv in (("feedback", "t-open", "--text", "again"), ("next", "t-open", "--spec", str(nxt), "-m", "the first step")):
            with self.subTest(argv=argv[0]):
                code, out = wb(*argv)
                self.assertEqual(code, 3, out)
                self.assertIn("no round of t-open runs now; wb takeover t-open and finish it yourself", out)
        self.assertEqual((task.status["phase"], task.status.get("steps", 1), tip()),
                         ("review", steps, head))                       # no step committed, no round written
        self.assertFalse(task.round_dir(2).exists())
        task.set_status(phase="stuck", last=routes.SOLO_STOPPED, infra=routes.SOLO)
        code, out = wb("resume", "t-open")
        self.assertEqual(code, 3, out)
        self.assertIn("no round of t-open runs now", out)
        code, out = wb("resume", "--all")
        self.assertEqual(code, 3, out)
        self.assertIn(routes.SOLO_SAID, out)
        self.assertNotIn("no round of", out)                            # one line for the batch, before any task
        self.assertEqual(task.status["phase"], "stuck")

    def test_a_run_pauses_at_its_next_item_and_wb_run_start_and_resume_are_refused(self):
        flow = {"v": 1, "name": "sr", "stages": [{"id": "find", "card": "find", "items": ["a", "b"]},
                                                 {"id": "claude", "final": True, "from": "find"}]}
        plan = Path(self.tmp.name) / "sr.json"
        plan.write_text(json.dumps(flow))
        with mock.patch.object(runs, "spawn", return_value=0):        # the passes run here
            code, out = wb("run", "start", "sr", "--plan", str(plan), "--repo", str(self.repo))
        self.assertEqual(code, 0, out)
        self.pause()
        run = runs.Run("sr")
        runs.tick(run)
        self.assertEqual(run.status["phase"], "paused")
        self.assertTrue(run.status["why"].startswith(routes.SOLO_SAID), run.status)
        self.assertFalse([r for r in run.journal() if r.get("kind") == "item"])   # no item started
        runs.tick(run)                                                  # paused: said once, nothing more
        told = [r for r in store.notices(runs=True) if r.get("run") == "sr" and "task" not in r]
        self.assertEqual(len(told), 1, told)
        self.assertEqual(wb("run", "resume", "sr")[0], 3)
        with mock.patch.object(runs, "spawn", return_value=0):
            self.assertEqual(wb("run", "start", "sr2", "--plan", str(plan), "--repo", str(self.repo))[0], 3)
        self.assertIn(routes.SOLO, runs.held_infra())                   # an item it stopped is held, never null

    def test_a_scheduled_fire_is_skipped_with_a_row_and_its_driver_never_runs(self):
        self.pause()
        os.environ["WB_SCHEDULE"] = "night"                             # as the unit runs it: nobody to answer
        with mock.patch.object(schedule, "read", return_value={"name": "night", "file": "x", "repo": str(self.repo)}), \
                mock.patch.object(schedule, "_fire") as fired, mock.patch.object(schedule, "_fire_flow") as flowed:
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(schedule.fire("night"), 0)
        fired.assert_not_called()
        flowed.assert_not_called()
        (row,) = schedule.runs("night")
        self.assertEqual(row["outcome"], "skipped")
        self.assertIn("nothing starts until then; tell the user in one line", row["why"])

    def test_wb_bench_run_is_refused_before_any_replay(self):
        self.pause()
        with mock.patch.object(cli.bench, "start") as started:
            code, out = wb("bench", "run")
        self.assertEqual(code, 3, out)
        started.assert_not_called()

    def test_a_generator_roles_start_is_no_subagents_and_is_not_asked(self):
        self.pause()
        with mock.patch.object(routes, "generator_of", return_value=("image", "x")), \
                mock.patch.object(cli, "_start_generator") as gen:
            code, out = wb("start", "img-1", "--spec", str(self.spec), "--repo", str(self.repo))
        self.assertEqual(code, 0, out)
        gen.assert_called_once()


class Runner(Solo):
    def test_a_queued_task_stops_before_round_one_and_wb_resume_all_goes_on_once_subagents_are_back(self):
        task = self.task("t-q")
        self.pause()
        runner.drive(task)
        task.set_status(pid=None)
        st = task.status
        self.assertEqual((st["phase"], st["infra"], st["last"], st["round"]), ("stuck", routes.SOLO, routes.SOLO_STOPPED, 1))
        ev, _ = store.read_jsonl(task.dir / "events.jsonl")
        self.assertFalse([e for e in ev if e["kind"] in ("round", "step")])   # OpenCode never ran
        (notice,) = self.notices("t-q")
        self.assertEqual(notice["cause"], routes.SOLO)
        self.assertIn("round 1 didn't run: Subagents are paused until ", notice["text"])
        self.assertIn("wb takeover t-q and finish it yourself", notice["text"])
        self.assertEqual(wb("route", "all", "both")[0], 0)              # back: the pause ends
        self.assertIsNone(routes.solo())
        with mock.patch.object(cli, "spawn_runner") as spawned:
            code, out = wb("resume", "--all")
        self.assertEqual(code, 0, out)
        self.assertEqual([c.args[0].name for c in spawned.call_args_list], ["t-q"])

    def test_the_round_running_finishes_and_its_auto_fix_never_starts_its_model_let_go(self):
        task = self.task("t-fix", "fix", "--test", TEST_CMD, "--auto-fix", "2")
        real = runner.run_tests

        def tests_then_pause(*a, **kw):                                 # round 1 has run: the pause now
            if not routes.solo():
                routes.solo_set(3600, "terminal")
            return real(*a, **kw)
        with mock.patch.object(runner, "run_tests", tests_then_pause), \
                mock.patch.object(models.GpuLease, "unload_own", autospec=True) as unloaded:
            runner.drive(task)
        task.set_status(pid=None)
        st = task.status
        self.assertEqual((st["phase"], st["infra"], st["round"]), ("stuck", routes.SOLO, 2))
        ev, _ = store.read_jsonl(task.dir / "events.jsonl")
        self.assertTrue([e for e in ev if e.get("round") == 1 and e["kind"] == "step"])    # round 1 ran to its end
        self.assertFalse([e for e in ev if e.get("round") == 2 and e["kind"] in ("round", "step")])
        unloaded.assert_called_once()
        (notice,) = self.notices("t-fix")
        self.assertIn("round 2 didn't run", notice["text"])
        self.assertIn("Round 1's report (wb report t-fix --round 1):", notice["text"])


class Expiry(Solo):
    def test_the_pause_ends_when_its_time_is_read_past_and_nothing_is_written(self):
        out = self.pause("solo:30m")
        self.assertIn("changed: Agents: Both → Orchestrator only until ", out)
        doc = json.loads(routes.solo_path().read_text())
        self.assertAlmostEqual(doc["until"] - doc["since"], 1800, delta=1)
        until = doc["until"]
        self.assertIsNotNone(routes.solo(now=until - 1))
        self.assertIsNone(routes.solo(now=until))                       # its time reached: subagents run
        with mock.patch.object(routes.store, "now", return_value=until + 1):
            self.assertEqual(routes.admit("t"), "")
            with mock.patch.object(cli, "spawn_runner"):
                code, out = wb("start", "t-after", "--spec", str(self.spec), "--repo", str(self.repo), "--model", "mimo")
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(routes.solo_path().read_text()), doc)   # the read wrote nothing

    def test_an_hour_by_default_hold_until_turned_back_and_a_wrong_length_refused(self):
        self.pause()
        doc = json.loads(routes.solo_path().read_text())
        self.assertAlmostEqual(doc["until"] - doc["since"], routes.SOLO_SECS, delta=1)
        out = self.pause("solo:hold")
        self.assertIn("then back to Both with wb route all both)", out)
        self.assertIsNone(json.loads(routes.solo_path().read_text())["until"])
        self.assertIsNotNone(routes.solo(now=time.time() + 10 * 86400))
        self.assertEqual(wb("route", "all", "solo:3d")[0], 1)
        self.assertIsNotNone(routes.solo())                             # the refused word changed nothing


class Switch(Solo):
    def test_the_switch_is_ungated_said_in_a_dry_run_and_never_an_agents_or_a_schedules(self):
        code, out = wb("route", "--dry-run", "--json", "all", "solo")
        self.assertEqual(code, 0, out)
        said = json.loads(out)
        self.assertFalse(said["gate"])
        self.assertIn("Orchestrator only", said["change"])
        self.assertIsNone(routes.solo())                                # a dry run writes nothing
        for env in ({"WB_TASK": "t-1"}, {"WB_SCHEDULE": "night"}):
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                self.assertEqual(wb("route", "all", "solo")[0], 3)
                self.assertIsNone(routes.solo())

    def test_going_back_ends_the_pause_and_another_stop_sets_use_too(self):
        self.pause()
        code, out = wb("route", "all", "both")
        self.assertEqual(code, 0, out)
        self.assertIn("changed: Agents: Orchestrator only → Both (subagents start again", out)
        self.assertIsNone(routes.solo())
        self.pause()
        code, out = wb("route", "all", "gpu")
        self.assertEqual(code, 0, out)
        self.assertIsNone(routes.solo())
        self.assertEqual(routes.read()["use"], "gpu")

    def test_wb_route_says_the_pause_first_and_its_json_carries_it_beside_use(self):
        self.pause()
        self.assertTrue(run_wb("route").startswith("Agents: Orchestrator only until "))
        doc = json.loads(run_wb("route", "--json"))
        self.assertEqual((doc["use"], doc["subagents"]["paused"]), ("both", True))


class Takeover(Solo):
    def test_a_takeover_needs_no_coding_yes_while_paused_and_its_allowance_lets_the_edits_through(self):
        task = self.at_review("t-take")
        store.write_json(store.home() / "coding.json", {"mode": "only"})
        code, out = wb("takeover", "t-take")
        self.assertEqual(code, 3, out)                                  # Only when I say, unpaused: refused
        self.pause()
        code, out = wb("takeover", "t-take")
        self.assertEqual(code, 0, out)
        self.assertTrue(task.status["taken_over"])
        allowed = cli.coding_allowed(task)
        self.assertEqual((allowed["said"], allowed["edit"]), (routes.SOLO_ALLOW, "the whole task: subagents are paused"))


class Console(Solo):
    def test_the_console_says_running_then_paused_until_and_the_agents_row_is_the_fourth_stop(self):
        self.assertEqual(chat.console_status(1)["subagents"], {"paused": False})
        self.assertEqual(settings.current("agents"), "both")
        self.pause()
        sub = chat.console_status(1)["subagents"]
        self.assertTrue(sub["paused"])
        self.assertGreater(sub["until"], time.time())
        self.assertTrue(sub["said"].startswith("until "))
        self.assertEqual(settings.current("agents"), routes.SOLO)
        row = {r["key"]: r for r in settings.rows(fresh=True)}["agents"]
        self.assertEqual((row["value"], row["back"]), ("solo", "both"))
        self.assertFalse(row.get("hidden"))                             # drawn while it stands, GPU-only too
        self.assertIn("solo", [c["value"] for c in row["choices"]])
