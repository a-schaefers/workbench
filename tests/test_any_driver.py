"""Workbench under any driver (the owner, 2026-12-02: "we assume its claude a lot ... opencode is
first class and a workbench orchestrator may technically be anything"): a driver that is neither
Claude Code nor OpenCode is a model's call at the gates (store.caller_kind's `other`), the web
app's and a schedule's children stay the user's, `! ` and "Claude" are said only under Claude
Code, a caller wb can't match to the listener never threads onto its message, and the spend lines
never say "Claude 0 tokens" for tasks OpenCode drove."""
import argparse
import io
import json
import os
import sys
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # run as a script too

from workbench import (chat, cli, headless, models, patches, results, router, routes, runner, runs,  # noqa: E402
                       savings, schedule, settings, store, story, studio, transcript, upstream)
from tests.test_workbench import Base, run_wb  # noqa: E402

ME = os.getpid()
USAGE = {"turns": 2, "calls": 5, "input": 1000, "cache_write_5m": 0,
         "cache_write_1h": 10000, "cache_read": 200000, "output": 3000}  # 56K weighted


def exit_of(*argv) -> tuple[int, str]:
    """run_wb for a call that exits: its code and what it said on stderr."""
    err = io.StringIO()
    with redirect_stderr(err):
        try:
            run_wb(*argv)
        except SystemExit as e:
            return e.code, err.getvalue()
    return 0, err.getvalue()


class AnotherDriver(Base):
    def test_a_shell_with_only_a_generic_agent_mark_is_another_drivers_and_its_gates_stay_shut(self):
        for env, kind in (({"AI_AGENT": "hermes"}, "other"), ({"AGENT": "1"}, "other"),
                          ({"AGENT": "0"}, "terminal"), ({"AI_AGENT": ""}, "terminal"),
                          # agy's shell sets ANTIGRAVITY_AGENT=1 (#1972/#1974): now its own driver kind
                          ({"ANTIGRAVITY_AGENT": "1"}, "agy"), ({"ANTIGRAVITY_AGENT": "0"}, "terminal"),
                          ({"AI_AGENT": "x", "OPENCODE_SESSION_ID": "ses_a"}, "opencode"),
                          ({"AI_AGENT": "x", "CLAUDECODE": "1"}, "claude"),
                          ({"AI_AGENT": "x", "WB_TASK": "t-x"}, "agent")):
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                self.assertEqual(store.caller_kind(), kind)
                self.assertEqual(store.under_model(), kind != "terminal")
        with mock.patch.dict(os.environ, {"AI_AGENT": "hermes"}):
            # the mod's one-shot yes is Claude Code's: another driver's call never takes it
            ok = store.home() / routes.ROUTE_OK
            store.write_json(ok, {"at": time.time(), "argv": ["route"], "change": "x"})
            self.assertIsNone(store.take_approval(routes.ROUTE_OK, routes.ROUTE_OK_SECS))
            self.assertTrue(ok.exists())
            said = cli.gate_refusal("a role changes", "wb route trivial api x/y")
            self.assertTrue(said.endswith("the user runs it in a terminal of their own: wb route trivial api x/y"), said)
            for host in ("Claude Code", "OpenCode", "the mod", "plugin"):
                self.assertNotIn(host, said)
            # what Asking first doesn't ask about runs for any driver (#1720, the nagcheck,
            # 2026-12-03: every gated change was refused here): set, said; asked, refused
            code, err = exit_of("deepmode", "side", "api")
            self.assertEqual(code, 0, err)
            self.assertEqual(routes.run_side(), "api")
            studio.set_ask("spend", "always")
            code, err = exit_of("deepmode", "side", "api")
            self.assertEqual(code, 3, err)
            self.assertIn("is the user's to set here", err)
            self.assertIn('if the user says not to ask about this again: wb studio ask spend never --said "<their '
                          'words>"', err)
            self.assertEqual(upstream.set_mode("auto"), f"Posting to GitHub: {upstream.SAID['auto']}")
        with mock.patch.dict(os.environ, {"AI_AGENT": "hermes", "WB_TASK": "t-x"}):   # an agent: never
            with self.assertRaises(upstream.UpstreamError):
                upstream.set_mode("daily")
        self.assertIn("other", routes.BY)
        self.assertEqual(cli._by_word("other"), "another driver")       # it read "you"
        with mock.patch.dict(os.environ, {"AI_AGENT": "hermes"}):       # Studio's look: it read "you", "Claude"
            self.assertEqual((studio.who(), studio.driver_name()), ("another driver", "the orchestrator agent"))

    def test_the_web_apps_and_a_schedules_children_drop_the_generic_marks_and_agents_never_get_them(self):
        with mock.patch.dict(os.environ, {"AI_AGENT": "hermes", "AGENT": "1", "ANTIGRAVITY_AGENT": "1"}):
            env = settings.child_env()
            self.assertFalse({"AI_AGENT", "AGENT", "ANTIGRAVITY_AGENT"} & set(env))
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(settings.actor(), "web")                # the user's click, never refused
            self.assertFalse({"AI_AGENT", "AGENT", "ANTIGRAVITY_AGENT"} & set(schedule._fire_env("night")))
        self.assertLessEqual(set(store.AGENT_MARKS), set(chat.CLAUDE_VARS) & set(schedule.CLAUDE_MARKS))
        self.assertLessEqual(set(store.AGENT_MARKS), set(runner.DRIVER_ENV))

    def test_only_claude_code_is_told_its_bang_prefix_and_its_name(self):
        for env, runs, who in (
                ({}, "the user runs, in a terminal: gh auth login", "the orchestrator agent"),
                ({"AI_AGENT": "hermes"}, "the user runs, in a terminal of their own: gh auth login",
                 "the orchestrator agent"),
                ({"CLAUDECODE": "1"}, "the user runs: ! gh auth login", "Claude"),
                ({"OPENCODE_SESSION_ID": "ses_a"}, f"the user runs, {patches.PANE_OR_TERMINAL}: gh auth login",
                 "OpenCode's model")):
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                self.assertEqual(patches._user_runs("gh auth login"), runs)
                self.assertEqual(patches.driver_name(), who)


class ListenerOfNoOne(Base):
    def setUp(self):
        super().setUp()
        os.environ["WB_CHAT_TOKEN"] = str(Path(self.tmp.name) / "chat-token")
        os.environ["WB_CHAT_CONFIG"] = str(Path(self.tmp.name) / "chat.json")  # not the user's
        chat.chat_dir()

    def claim(self, **kw):
        store.write_json(chat.chat_dir() / "listener.json", {
            "cwd": "/p", "pid": ME, "start": models._started(ME), "machine": store.machine(), **kw})

    def taken(self, session):
        m = chat.send("status?", "user")
        run_wb("chat", "ack", m["id"], "--by", session)
        return m["id"]

    def test_a_caller_wb_cannot_match_to_a_named_listener_reports_to_the_user(self):
        # a terminal's or another driver's `wb chat reply` threaded onto the listening session's
        # message: sent to that agent alone, pushed to no phone (#1129's kind, 2026-12-02)
        self.claim(session="s1", parent=9000)                              # Claude Code's, its pid named
        mid = self.taken("s1")
        for env, by in (({}, "s1"), ({"AI_AGENT": "hermes"}, None)):
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                r = chat.reply("a report")
            # threaded onto nothing; stamped the listener's turn only from a process with no marks
            # at all, as the mod's own is (its consent-waiting line, the 2026-12-02 review)
            self.assertEqual((r.get("re"), r.get("to"), r.get("turn_by")), (None, None, by))
        r = chat.reply("the turn's own answer", [mid], auto=True)          # the mod's, whatever its env
        self.assertEqual((r["re"], r["turn_by"]), ([mid], "s1"))
        with mock.patch.dict(os.environ, {"CLAUDE_PID": "4242"}):           # the mod under an outer claude
            self.assertEqual(chat.reply("Claude is waiting.", ["user"], auto=True)["turn_by"], "s1")
        with mock.patch.dict(os.environ, {"CLAUDE_PID": "9000"}):          # the listener's own
            self.assertEqual(chat.reply("Summary.")["re"], [mid])
        self.claim(session="ses_a", tool="opencode", driver="opencode")    # OpenCode's, its session named
        mid = self.taken("ses_a")
        self.assertIsNone(chat.reply("a terminal's report").get("re"))
        with mock.patch.dict(os.environ, {"OPENCODE_SESSION_ID": "ses_a"}):
            self.assertEqual(chat.reply("On it.")["re"], [mid])
        # an OpenCode session that isn't the listener's posting its turn's own answer (its plugin runs
        # it as that session): never the listener's turn, or its agent waited on another session's
        # turn end (the 2026-12-02 review)
        with mock.patch.dict(os.environ, {"OPENCODE_SESSION_ID": "ses_b"}):
            self.assertNotIn("turn_by", chat.reply("its answer", [mid], auto=True))
        self.claim(session="s0")                                           # an older mod's: names no one
        mid = self.taken("s0")
        self.assertEqual(chat.reply("as before")["re"], [mid])


class SpendByDriver(Base):
    def rows(self, *rows):
        for r in rows:
            store.append_jsonl(store.home() / "results.jsonl", {"ts": store.now(), "outcome": "accepted", **r})

    def test_a_period_opencode_drove_never_says_claude_0_tokens_and_says_once_its_own_arent_measured(self):
        self.rows({"gpu_wh": 600.0, "driver": "opencode", "size": "trivial"})
        out = run_wb("spend")
        self.assertEqual(out.splitlines(), ["the last 7 days: 1 GPU task(s) · GPU 600 Wh",
                                            "note: OpenCode's own tokens aren't measured (it drove 1 of these task(s))"])
        share = savings.share(store.results(), "week", store.now() - 7 * 86400, [], {}, "linux")
        self.assertIn("- tasks: 1\n- by size: trivial 1 (1 accepted)\n"
                      "- OpenCode's own tokens aren't measured (1 task(s) it drove)\n", share + "\n")
        self.assertNotIn("Claude", out + share)
        self.rows({"kind": "api", "provider": "deepinfra", "driver": "opencode",
                   "api": {"cost": 0.1, "source": "opencode"}})
        out = run_wb("spend")
        self.assertEqual(out.count("OpenCode's own tokens aren't measured"), 1)  # once, under both lines
        self.assertIn("it drove 2 of these task(s)", out)
        self.assertEqual({k: chat.week_spend()[k] for k in ("claude", "opencode")}, {"claude": 0, "opencode": 2})
        self.rows({"gpu_wh": 1.0, "claude": USAGE, "driver": "claude"})   # Claude Code's: its figure
        self.assertIn("2 GPU task(s) · Claude 56K tokens · GPU 601 Wh", run_wb("spend"))

    def test_a_backlog_opencode_drove_says_once_its_own_tokens_arent_measured(self):
        t = store.Task("t-night")
        t.dir.mkdir(parents=True)
        store.write_json(t.dir / "task.json", {"name": "t-night", "repo": "/r", "model": "m", "size": "trivial",
                                               "created_at": store.now(), "backlog": "night-1"})
        t.set_status(phase="discarded")
        self.rows({"task": "t-night", "gpu_wh": 5.0, "driver": "opencode", "size": "trivial"})
        out = run_wb("backlog", "night-1")
        self.assertEqual(out.splitlines()[-1],
                         "note: OpenCode's own tokens aren't measured (it drove 1 of these task(s))")
        self.assertNotIn("Claude", out)

    def test_a_task_opencode_drove_records_its_driver(self):
        t = store.Task("t-oc")
        t.dir.mkdir(parents=True)
        store.write_json(t.dir / "task.json", {"name": "t-oc", "repo": "/r", "model": "m", "size": "trivial",
                                               "created_at": store.now(), "session": "ses_a",
                                               "driver": {"tool": "opencode"}})
        t.set_status(phase="review")
        row = results.record(t, "discarded")
        self.assertEqual(row["driver"], "opencode")
        self.assertNotIn("claude", row)                                    # unmeasured, never a 0

    def test_a_row_with_no_driver_usage_is_unknown_to_the_routers_cost_never_free(self):
        acc = {"outcome": "accepted"}
        self.assertEqual(router._per_step([{**acc, "claude": USAGE}]), (56000.0, 1))
        # an OpenCode-driven task's (no `claude`) and an empty or zero usage add no evidence: read as
        # a measured 0, they made their model "cost Claude least" (2026-12-02)
        self.assertEqual(router._per_step([{**acc, "claude": USAGE}, {**acc, "driver": "opencode"},
                                           {**acc, "claude": {}}, {**acc, "claude": dict.fromkeys(USAGE, 0)}]),
                         (56000.0, 1))
        self.assertEqual(router._per_step([{**acc, "driver": "opencode"}, {**acc, "claude": {}}]), (None, 0))



class DriverWords(unittest.TestCase):
    """What wb tells a user names the driver it knows, else no one (the owner, 2026-12-02: "we
    assume its claude a lot ... opencode is first class"): every line below said Claude."""
    OC = {"driver": {"tool": "opencode"}, "session": "ses_a"}
    CC = {"session": "s-1"}

    def task(self, spec: dict) -> store.Task:
        t = mock.Mock(spec=store.Task)
        t.spec = spec
        return t

    def test_a_tasks_lines_name_its_own_driver_and_none_without_one(self):
        for spec, who, nxt, line in ((self.OC, "OpenCode", "OpenCode reviews next", "■ done: OpenCode reviews next"),
                                     (self.CC, "Claude", "Claude reviews next", "■ done: Claude reviews next"),
                                     ({}, "", "ready for review", "■ done: ready for review")):
            with self.subTest(spec=spec):
                t = self.task(spec)
                self.assertEqual(transcript.driver_who(t), who)
                self.assertEqual(runner.next_by(t), nxt)
                self.assertEqual(transcript.phase_line("review", who)[1], line)
                self.assertEqual(transcript._user_message("the spec", False, who)[0],
                                 f"{who or 'the reviewer'} → agent · spec")
        self.assertEqual(runner.next_by(self.task({}), "picks"), "ready to pick")
        self.assertEqual(runner.reviewer(self.task(self.OC)), "OpenCode")

    def test_the_callers_words_say_its_name_and_a_neutral_one_for_any_other(self):
        for env, who in (({"CLAUDECODE": "1"}, "Claude"), ({"OPENCODE_SESSION_ID": "ses_a"}, "OpenCode"),
                         ({"ANTIGRAVITY_CONVERSATION_ID": "conv-1"}, "Antigravity"),
                         ({"AI_AGENT": "hermes"}, "your orchestrator"), ({}, "your orchestrator")):
            clean = {k: v for k, v in os.environ.items()
                     if k not in ("CLAUDECODE", "OPENCODE_SESSION_ID", "WB_TASK", *runner.DRIVER_ENV)}
            with self.subTest(env=env), mock.patch.dict(os.environ, {**clean, **env}, clear=True):
                label, says = cli.coding_said("decide")
                self.assertEqual(label, f"Let {who} decide")
                self.assertTrue(says.startswith(who[:1].upper() + who[1:] + " uses its judgment"), says)
                self.assertEqual(cli._actor(), who if who != "your orchestrator" else "the reviewer")
        self.assertEqual(cli._by_word("opencode"), "OpenCode")      # it read "the driver"
        self.assertEqual((story.who("claude"), story.who("opencode"), story.who(None), story.who("x", "y")),
                         ("Claude", "OpenCode", "the driver", "y"))

    def test_a_thread_row_with_no_driver_is_claude_codes_only_before_2_2(self):
        self.assertEqual(cli._row_writer({"driver": {"tool": "opencode"}}), "OpenCode")
        self.assertEqual(cli._row_writer({"claude_pid": 7}), "Claude")
        self.assertEqual(cli._row_writer({}), "the driver")

    def test_the_settings_words_name_the_pages_driver_and_both_with_none_known(self):
        for key, who in (("claude-code", "Claude"), ("opencode", "OpenCode"), ("any", "Claude or OpenCode")):
            with self.subTest(key=key):
                stops = settings._named(settings.CODING, story.DRIVERS[key]["who"])
                self.assertEqual(stops[2][1], f"Let {who} decide (default)")
                self.assertNotIn("{", repr(settings._named(settings.REVIEW, who)))
        with mock.patch.object(chat, "driver_state", return_value={"driver": "any"}):
            for oc, cc, key in ((True, False, "opencode"), (False, True, "claude-code"), (False, False, "any"),
                                (True, True, "any")):
                with self.subTest(oc=oc, cc=cc), mock.patch.object(settings, "_opencode_path", return_value=oc), \
                        mock.patch.object(cli, "mod_listed", return_value=cc):
                    self.assertEqual(settings._driver_key(), key)

    def test_a_stop_from_before_the_words_changed_still_reads_as_one_from_outside(self):
        for last in (runner.SIGNAL_STOP, "the runner was stopped by a signal (a shutdown, a logout or a kill), not by Claude",
                     cli.UPDATE_STOP, "stopped for a workbench update (wb update --stop), not by Claude"):
            with self.subTest(last=last):
                self.assertTrue(cli._interrupted(last))
                self.assertIsNotNone(cli.stopped_outside({"phase": "stuck", "last": last}))


class AgyDriver(Base):
    """Antigravity CLI (`agy`) caller identity, session resolution, approval isolation,
    headless/child scrubbing, and driver-facing text (#1974)."""

    def test_agy_caller_kind_and_session_resolution(self):
        cases = (
            ({"ANTIGRAVITY_CONVERSATION_ID": "conv-1"}, "agy", "conv-1", True),
            ({"ANTIGRAVITY_AGENT": "1"}, "agy", "", True),
            ({"ANTIGRAVITY_CONVERSATION_ID": "bad/id"}, "agy", "", True),
            ({"ANTIGRAVITY_CONVERSATION_ID": "sub-1",
              "ANTIGRAVITY_SOURCE_METADATA": json.dumps({"rootConversationId": "root-1"})},
             "agy", "root-1", True),
            ({"ANTIGRAVITY_CONVERSATION_ID": "conv-1",
              "ANTIGRAVITY_SOURCE_METADATA": "{bad-json"},
             "agy", "conv-1", True),
            ({"ANTIGRAVITY_CONVERSATION_ID": "conv-1",
              "ANTIGRAVITY_SOURCE_METADATA": json.dumps({"rootConversationId": "bad/root"})},
             "agy", "conv-1", True),
            ({"ANTIGRAVITY_CONVERSATION_ID": "conv-1", "WB_TASK": "t-x"}, "agent", "", True),
            ({"ANTIGRAVITY_CONVERSATION_ID": "conv-1", "CLAUDECODE": "1"}, "claude", "", True),
            ({"ANTIGRAVITY_CONVERSATION_ID": "conv-1", "OPENCODE_SESSION_ID": "ses_1"},
             "opencode", "", True),
        )
        for env, kind, sid, under in cases:
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                self.assertEqual(store.caller_kind(), kind)
                self.assertEqual(store.agy_session(), sid)
                self.assertEqual(store.under_model(), under)

    def test_agy_approval_name_is_scoped_and_fails_closed_without_valid_session(self):
        ok = store.home() / routes.ROUTE_OK
        store.write_json(ok, {"at": time.time(), "argv": ["route"], "change": "x"})
        for env in ({"ANTIGRAVITY_AGENT": "1"}, {"ANTIGRAVITY_CONVERSATION_ID": "../bad"}):
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                self.assertIsNone(store.approval_name(routes.ROUTE_OK))
                self.assertIsNone(store.take_approval(routes.ROUTE_OK, routes.ROUTE_OK_SECS))
                self.assertTrue(ok.exists())
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-1"}):
            self.assertEqual(store.approval_name(routes.ROUTE_OK), "route-ok.conv-1.json")
            self.assertEqual(store.approval_name("send-ok.json"), "send-ok.conv-1.json")
            self.assertIsNone(store.take_approval(routes.ROUTE_OK, routes.ROUTE_OK_SECS))
            self.assertTrue(ok.exists())
            scoped = store.home() / "route-ok.conv-1.json"
            store.write_json(scoped, {"at": time.time(), "argv": ["route"], "change": "x"})
            self.assertEqual(store.take_approval(routes.ROUTE_OK, routes.ROUTE_OK_SECS)["change"], "x")
            self.assertFalse(scoped.exists())
            self.assertTrue(ok.exists())
        meta = json.dumps({"rootConversationId": "root-1"})
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "sub-1",
                                          "ANTIGRAVITY_SOURCE_METADATA": meta}):
            self.assertEqual(store.approval_name(routes.ROUTE_OK), "route-ok.root-1.json")

    def test_agy_unattended_and_child_env_scrubbing(self):
        tid = "opencode:conv-hl"
        chat._thread_row("dispatch", tid, {"repo": str(self.repo), "driver": "opencode",
                                           "headless": True, "session": "conv-hl", "dispatch": "bot"})
        index = chat.chat_dir() / headless.DIR / headless.INDEX
        index.parent.mkdir(parents=True, exist_ok=True)
        store.write_json(index, {"conv-hl": {"thread": tid, "repo": str(self.repo),
                                             "by": "bot", "title": ""}})
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-hl"}):
            self.assertEqual(store.unattended(), f"a headless conversation ({tid})")
            self.assertEqual(headless.caller_thread()["thread"], tid)
        meta = json.dumps({"rootConversationId": "conv-hl"})
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "sub-hl",
                                          "ANTIGRAVITY_SOURCE_METADATA": meta}):
            self.assertEqual(store.unattended(), f"a headless conversation ({tid})")
            self.assertEqual(headless.caller_thread()["thread"], tid)
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-hl", "WB_TASK": "t-x"}):
            self.assertEqual(store.unattended(), "")
            self.assertIsNone(headless.caller_thread())

        self.assertEqual(len(store.ANTIGRAVITY_ENV), 10)
        self.assertLessEqual(set(store.ANTIGRAVITY_ENV), set(chat.CLAUDE_VARS))
        self.assertLessEqual(set(store.ANTIGRAVITY_ENV), set(schedule.CLAUDE_MARKS))
        self.assertLessEqual(set(store.ANTIGRAVITY_ENV), set(runner.DRIVER_ENV))
        full_agy = {k: f"val-{k}" for k in store.ANTIGRAVITY_ENV}
        with mock.patch.dict(os.environ, full_agy):
            self.assertFalse(set(store.ANTIGRAVITY_ENV) & set(settings.child_env()))
            self.assertFalse(set(store.ANTIGRAVITY_ENV) & set(schedule._fire_env("night")))

    def test_agy_gates_scope_words_and_hints(self):
        self.assertIn("agy", routes.BY)
        self.assertEqual(cli._by_word("agy"), "Antigravity")
        self.assertEqual(cli.HAND_BACK["agy"], "/workbench-quit-and-hand-back")
        self.assertEqual(patches.TOOL_NAMES["agy"], "agy")
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-1"}):
            said = cli.gate_refusal("a role changes", "wb route trivial api x/y")
            self.assertIn("Antigravity CLI", said)
            self.assertIn("mcp_workbench_wb_route", said)
            self.assertIn("in a terminal of their own: wb route trivial api x/y", said)
            self.assertIn("mcp_workbench_wb_start",
                          cli.gate_refusal("an API model starts", "wb start x --model a/b", "workbench_start"))
            self.assertIn("custom_tool", cli.gate_refusal("x", "wb y", "custom_tool"))

            body = Path(self.tmp.name) / "body.md"
            body.write_text("hi\n")
            with mock.patch.object(patches, "_need_clone"), \
                    mock.patch.object(patches, "_tracked", return_value=("origin", "main")), \
                    mock.patch.object(patches, "_refuse_send"), \
                    mock.patch.object(patches, "_out", side_effect=["https://github.com/o/r.git", ""]), \
                    mock.patch.object(patches, "gh_state", return_value={"state": "ready", "protocol": "https",
                                                                         "scopes": ["repo", "workflow"]}), \
                    mock.patch.object(upstream, "effective_mode", return_value="ask"):
                with self.assertRaises(patches.PatchError) as e:
                    patches.send(Path(self.tmp.name), "clone", "fix-x", "fix: x", str(body))
                msg = str(e.exception)
                self.assertIn("Antigravity CLI", msg)
                self.assertIn("mcp_workbench_wb_patch_send", msg)
                self.assertIn("in a terminal of their own", msg)

            self.assertEqual(cli._caller(argparse.Namespace(repo=None, session=None, all_sessions=False)),
                             (os.getcwd(), ["conv-1"], "agy"))
            self.assertEqual(patches._user_runs("gh auth login"),
                             "the user runs, in a terminal of their own: gh auth login")
            self.assertEqual(patches.driver_name(), "Antigravity")
            self.assertEqual((studio.driver_name(), studio.who()), ("Antigravity", "Antigravity"))
            with mock.patch.object(cli, "spawn_runner"):
                out = self.start("t-agywait", "ok")
            self.assertTrue(out.endswith("\nnext: wb wait t-agywait\n"), out)
            spec = store.Task("t-agywait").spec
            self.assertEqual(spec["session"], "conv-1")
            self.assertEqual(spec["driver"], {"tool": "agy", "machine": store.machine()})
            self.assertEqual(store.driver_of(spec), "agy")
            self.assertIn("t-agywait", run_wb("status"))
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-2"}):
                self.assertIn("open elsewhere (other sessions'): t-agywait", run_wb("status"))

        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "sub-1",
                                          "ANTIGRAVITY_SOURCE_METADATA": json.dumps({"rootConversationId": "root-1"})}):
            self.assertEqual(cli._caller(argparse.Namespace(repo=None, session=None, all_sessions=False)),
                             (os.getcwd(), ["root-1"], "agy"))
        with mock.patch.object(chat, "driver_state", return_value={"driver": "any"}):
            self.assertEqual(settings._driver_key("Antigravity"), "agy")
        self.assertEqual(story.who("agy"), "Antigravity")

    def test_agy_run_start_and_adopt_record_agy_ownership(self):
        # wb run start under agy records session + session_kind: "agy" (#1977)
        plan_file = Path(self.tmp.name) / "flow.json"
        plan_file.write_text(json.dumps({
            "v": 1, "name": "f-agy",
            "stages": [{"id": "code", "kind": "code", "items": ["a"]},
                       {"id": "claude", "final": True, "from": "code"}],
        }))
        with mock.patch.object(runs, "spawn", return_value=0), \
                mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-1",
                                             "CLAUDECODE": "", "CLAUDE_CODE_SESSION_ID": "",
                                             "OPENCODE_SESSION_ID": ""}):
            run_wb("run", "start", "r-agy", "--plan", str(plan_file), "--repo", str(self.repo))
        rspec = runs.Run("r-agy").spec
        self.assertEqual(rspec["session"], "conv-1")
        self.assertEqual(rspec["session_kind"], "agy")

        # wb adopt under agy claims a gone Claude Code task and stamps driver: {"tool": "agy", ...}
        t = store.Task("t-dead-cc")
        t.dir.mkdir(parents=True)
        store.write_json(t.dir / "task.json", {
            "name": "t-dead-cc", "repo": str(self.repo), "model": "m", "size": "trivial",
            "created_at": store.now(), "session": "cc-old", "claude_pid": 999999,
            "claude_start": "0", "claude_machine": store.machine(),
        })
        t.set_status(phase="review")
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-1",
                                          "CLAUDECODE": "", "CLAUDE_CODE_SESSION_ID": "",
                                          "OPENCODE_SESSION_ID": ""}), \
                mock.patch.object(models, "_alive", return_value=False):
            self.assertEqual(cli._adopt_hint("t-dead-cc"), "wb adopt t-dead-cc")
            out = run_wb("adopt", "t-dead-cc")
        self.assertIn("adopted t-dead-cc", out)
        tspec = store.Task("t-dead-cc").spec
        self.assertEqual(tspec["session"], "conv-1")
        self.assertEqual(tspec["driver"], {"tool": "agy", "machine": store.machine()})
        self.assertEqual(store.driver_of(tspec), "agy")
        self.assertNotIn("claude_pid", tspec)

if __name__ == "__main__":
    unittest.main()
