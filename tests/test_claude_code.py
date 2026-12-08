"""The Claude Code subscription as a sandbox engine (#1895, claude_code.py, 2026-12-07): a sandbox
profile's role on `claude-code/<a full Claude model id>` runs its turns as one `claude -p` each in
the profile's lane, its one server through the shim, the keyhole holding the subscription's token
and swapping it in for the per-turn one; its usage is a plan's, never dollars under the day cap.

The `claude` is the fake's (tests/fake_claude.py), put on PATH as `claude` by a wrapper that
carries its FAKE_* settings (the turn's environment is made from nothing). The lane is drawn as
context draws it but not entered, as test_sandbox_turn's and test_door's are."""
import io
import json
import os
import stat
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from workbench import chat, claude_code, cli, console, context, headless, keyhole, meter, models, routes, runner, store
from tests import test_door as td
from tests import test_sandbox_turn as st
from tests import test_workbench as tw

FAKE = tw.ROOT / "tests" / "fake_claude.py"
ID = "claude-code/claude-sonnet-5-5"   # a test fixture's id: Sonnet's as Claude Code 2.1.332 names it
# a canary in a token's shape: never a real one in a test
TOKEN = "sk-ant-oat01-" + "CANARYcc" * 10 + "-wxyzAA"


class FakeClaude:
    """The fake `claude` on PATH, its runs in ``self.runs`` (fake_claude.py's FAKE_RUNS), and the
    subscription's token stored where `wb setup --claude-code` stores it."""

    def fake_claude(self, token: bool = True, **fake) -> None:
        tmp = Path(self.tmp.name)
        self.bin = tmp / "claude-bin"
        self.bin.mkdir(exist_ok=True)
        self.runs = tmp / "claude-runs.jsonl"
        env = {"FAKE_RUNS": str(self.runs), **{k: str(v) for k, v in fake.items()}}
        sets = " ".join(f"{k}={json.dumps(v)}" for k, v in env.items())
        (self.bin / "claude").write_text(f"#!/bin/sh\nexec env {sets} {sys.executable} {FAKE} \"$@\"\n")
        (self.bin / "claude").chmod(0o755)
        os.environ["PATH"] = f"{self.bin}{os.pathsep}{os.environ.get('PATH', os.defpath)}"
        os.environ.pop(claude_code.TOKEN_ENV, None)  # the developer's own, if any: never the tests'
        if token:
            claude_code.store_token(TOKEN)

    def claude_runs(self) -> list[dict]:
        return [json.loads(x) for x in self.runs.read_text().splitlines()] if self.runs.exists() else []


class TheRoute(FakeClaude, tw.Base):
    catalog = tw.ApiHarness.catalog
    wb = tw.RoleResolution.wb
    begin = tw.RoleResolution.begin

    def setUp(self):
        super().setUp()
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        os.environ["HOME"] = str(self.home)

    def test_a_claude_code_id_is_a_model_of_its_own_and_an_alias_is_none(self):
        m = models.lookup(ID)
        self.assertEqual((m.kind, m.provider, m.name), ("api", "claude-code", "claude-sonnet-5-5"))
        self.assertTrue(meter.is_plan(m))
        for alias in ("claude-code/sonnet", "claude-code/opus", "claude-code/claude-sonnet", "claude-code/"):
            self.assertIsNone(models.lookup(alias), alias)

    def test_without_claude_or_its_token_the_model_cant_run_and_the_refusal_names_both_ways_out(self):
        m = models.lookup(ID)
        os.environ["PATH"] = str(Path(self.tmp.name) / "empty")
        os.environ.pop(claude_code.TOKEN_ENV, None)
        why = models.status(m)["why"]
        self.assertFalse(models.status(m)["available"])
        for said in ("isn't installed", "no Claude Code subscription token", "wb setup --claude-code",
                     "or put the role on an API or GPU model"):
            self.assertIn(said, why)
        self.fake_claude(token=False)
        why = models.status(m)["why"]
        self.assertNotIn("isn't installed", why)
        self.assertIn("no Claude Code subscription token", why)
        claude_code.store_token(TOKEN)
        self.assertTrue(models.status(m)["available"], models.status(m))

    def test_the_engine_never_asks_which_orchestrator_started_the_turn(self):
        # the owner's parity rule (2026-12-07): an OpenCode orchestrator, the web app or wb
        # sandbox-run gets the engine exactly as Claude Code does
        self.fake_claude()
        m = models.lookup(ID)
        for marks in ({"CLAUDECODE": "1"}, {"OPENCODE": "1", "AGENT": "1"}, {}):
            with mock.patch.dict(os.environ, marks):
                self.assertEqual(claude_code.missing(), "", marks)
                self.assertTrue(models.status(m)["available"], marks)

    def test_a_coding_task_on_a_claude_code_role_is_refused_before_anything_is_written(self):
        self.fake_claude()
        with mock.patch("workbench.routes.resolve", lambda *a, **k: (models.lookup(ID), {}, "", {"via": "api"})):
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(out), self.assertRaises(SystemExit) as e:
                tw.cli.pick_model("significant", "m", None)
        self.assertEqual(e.exception.code, 3)
        self.assertIn("never a coding task", out.getvalue())

    def test_a_busy_gpu_never_moves_a_coding_task_onto_a_claude_code_role_or_prints_a_warning(self):
        # #1916 (2026-12-08): via="gpu", busy="api", api="claude-code/..." moved a coding task onto
        # claude-code/* when the GPU was busy; _busy_api treats it as "doesn't apply" (queues on
        # the GPU as before, with no warning line)
        self.fake_claude()
        self.catalog(tw.ROLE_CATALOG, tw.ROLE_AUTH)
        store.write_json(Path(os.environ["WB_ROUTES"]), routes.normalize({
            "busy": "api", "roles": {"trivial": {"via": "gpu", "api": ID, "busy": "api"}}}))
        self.assertEqual(cli._busy_api("trivial", tw.BusyGpu.asked(), self.repo, None), "")
        with mock.patch.object(cli, "spawn_runner", lambda task: 0), \
                mock.patch.object(cli, "_gpu_wait", lambda m, me=None: (
                    {"gpu0": {"task": "other", "model": m.id}}, True)):
            code, out, err = self.begin("t-busy-cc", "--role", "trivial")
        self.assertEqual(code, 0, err)
        task = store.Task("t-busy-cc")
        self.assertEqual((task.spec["via"], task.spec.get("busy"), task.status["phase"]), ("gpu", None, "queued"))
        self.assertIn(task.spec["model"], models.discover())
        self.assertNotIn("claude-code/", task.spec["model"])
        self.assertNotIn(routes.BUSY_LINE, out)
        self.assertNotIn("the GPU is busy, and the", out)
        self.assertNotIn(ID, out)
        self.assertIn("waits as queued", out)

    def test_a_claude_code_fallback_is_refused_by_wb_route_and_never_takes_a_coding_task(self):
        # #1916 (2026-12-08): wb route refuses claude-code/* as a role fallback, and an existing
        # routes.json holding one never moves a coding task onto it at wb start or in the runner
        self.fake_claude()
        self.catalog(tw.ROLE_CATALOG, tw.ROLE_AUTH)
        code, _, err = self.wb("route", "trivial", "deepseek/deepseek-flash", "--day-usd", "5")
        self.assertEqual(code, 0, err)
        for fb in (ID, "claude-code/sonnet"):
            with self.subTest(fb=fb):
                code, _, err = self.wb("route", "trivial", "fallback", fb)
                self.assertEqual(code, 3)
                self.assertIn("can't be a fallback", err)
                self.assertNotIn("fallback", routes.read()["roles"]["trivial"])
        with self.assertRaisesRegex(routes.RoutesError, "can't be a fallback"):
            routes.change(routes.read(), "trivial", fallback=ID)

        # Even in an existing routes.json, neither _fallback_pick, _fallback_start, nor
        # runner._fallback_move moves a coding task onto claude-code/*
        store.write_json(Path(os.environ["WB_ROUTES"]), routes.normalize({
            "day_usd": 10, "roles": {"trivial": {"via": "api", "api": "deepseek/deepseek-flash", "fallback": ID}}}))
        models.note_api("deepseek", "no_credit", "HTTP 402: Insufficient balance")
        primary = models.lookup("deepseek/deepseek-flash")
        got = routes.fallback_pick(routes.read(), "trivial", "trivial", [], "t-fb-cc", primary)
        self.assertIsInstance(got, str)
        self.assertIn("never a coding task", got)
        with mock.patch.object(cli, "spawn_runner", lambda task: 0), \
                mock.patch.object(cli.router, "choose", lambda *a, **k: (None, "no GPU")):
            code, out, err = self.begin("t-fb-cc", "--role", "trivial")
        self.assertEqual(code, 3)
        self.assertIn(f"note: {got}", out + err)
        self.assertFalse(store.Task("t-fb-cc").dir.exists())

        task = store.Task("t-move-cc")
        task.dir.mkdir(parents=True)
        store.write_json(task.dir / "task.json", {
            "name": "t-move-cc", "role": "trivial", "via": "api", "model": "deepseek/deepseek-flash",
            "provider": "deepseek", "repo": str(self.repo)})
        self.assertIsNone(runner._fallback_move(task, 1, {"guard": "quota", "stuck": "out of credit"}))
        self.assertEqual(task.spec["model"], "deepseek/deepseek-flash")
        events, _ = store.read_jsonl(task.dir / "events.jsonl")
        fb_events = [e for e in events if e.get("kind") == "fallback"]
        self.assertEqual(len(fb_events), 1)
        self.assertFalse(fb_events[0]["moved"])
        self.assertIn("never a coding task", fb_events[0]["text"])


class TheSetup(FakeClaude, tw.Base):
    def setUp(self):
        super().setUp()
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        os.environ["HOME"] = str(self.home)

    def setup(self) -> tuple[int, str]:
        """`wb setup --claude-code` as a terminal would run it: its stdin an empty pipe (the user
        typed nothing), stdout captured."""
        r, w = os.pipe()
        os.close(w)
        self.addCleanup(os.close, r)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(claude_code, "_terminal", lambda: True), redirect_stdout(out), redirect_stderr(err):
            code = claude_code.setup(stdin_fd=r)
        return code, out.getvalue() + err.getvalue()

    def test_setup_stores_the_token_0600_and_never_prints_or_logs_any_of_it(self):
        self.fake_claude(token=False, FAKE_TOKEN=TOKEN)
        code, said = self.setup()
        self.assertEqual(code, 0, said)
        p = claude_code.token_path()
        self.assertEqual(p.read_text().strip(), TOKEN)
        self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
        self.assertIn("stored", said)
        self.assertIn("Long-lived authentication token created", said)  # the sign-in's own lines shown
        for part in (TOKEN, TOKEN[13:40], TOKEN[-20:], "CANARYcc"):
            self.assertNotIn(part, said)
        log = console.path()
        self.assertNotIn("CANARYcc", log.read_text() if log.exists() else "")

    def test_setup_outside_a_terminal_or_with_no_token_back_stores_nothing(self):
        self.fake_claude(token=False, FAKE_TOKEN="no token here", FAKE_SETUP_EXIT=1)
        code, said = self.setup()
        self.assertEqual(code, 1)
        self.assertIn("nothing stored", said)
        self.assertFalse(claude_code.token_path().exists())
        out = io.StringIO()
        with mock.patch.object(claude_code, "_terminal", lambda: False), redirect_stderr(out):
            self.assertEqual(claude_code.setup(), 2)
        self.assertIn("your own terminal", out.getvalue())


class TheKeyhole(FakeClaude, tw._KeyholeTest):
    """keyhole.start for a claude-code model, its upstream the test's: the subscription's token
    from wb's file, Bearer, the client's anthropic-beta kept."""

    BETA = "claude-code-20250219,oauth-2025-04-20"

    def setUp(self):
        super().setUp()
        home = Path(self.tmp.name) / "home"
        home.mkdir()
        os.environ["HOME"] = str(home)
        self.fake_claude()
        up = mock.patch.object(claude_code, "UPSTREAM", f"http://127.0.0.1:{self.up.server_port}/v1")
        up.start()
        self.addCleanup(up.stop)
        self.kh = keyhole.start(self.task, models.lookup(ID), log=self.lines.append)
        self.addCleanup(self.kh.close)

    def messages(self, body=None, query="?beta=true", headers=None):
        return self.post(self.kh, "/messages" + query, body or {"model": "claude-sonnet-5-5", "stream": True,
                                                                 "max_tokens": 10, "messages": []},
                         headers={"anthropic-beta": self.BETA, "anthropic-version": "2023-06-01", **(headers or {})})

    def test_the_keyhole_swaps_the_turns_token_for_the_subscriptions_and_keeps_the_oauth_beta(self):
        status, _, body = self.messages(headers={"x-api-key": "sk-ant-api03-planted"})
        self.assertEqual(status, 200, body)
        [seen] = self.up.seen
        heads = {k.lower(): v for k, v in seen["headers"].items()}
        self.assertEqual(seen["path"], "/v1/messages?beta=true")
        self.assertEqual(heads["authorization"], f"Bearer {TOKEN}")
        self.assertEqual(heads["anthropic-beta"], self.BETA)
        self.assertNotIn("x-api-key", heads)  # the client's own auth headers, all dropped
        self.assertNotIn(self.kh.token, json.dumps(seen))
        self.assertNotIn(TOKEN, body)

    def test_the_keyhole_refuses_another_model_another_query_and_every_get(self):
        status, _, _ = self.messages({"model": "claude-opus-5-5", "stream": True, "messages": []})
        self.assertGreaterEqual(status, 400)
        status, _, _ = self.messages(query="?beta=true&x=1")
        self.assertEqual(status, 400)
        status, _, _ = self.post(self.kh, "/models", method="GET", headers={"anthropic-beta": self.BETA})
        self.assertEqual(status, 404)
        status, _, _ = self.post(self.kh, "/complete?beta=true", {"model": "claude-sonnet-5-5"})
        self.assertEqual(status, 404)
        self.assertEqual(self.up.seen, [])  # none of them reached the provider

    def test_the_keyhole_wont_start_without_the_token_and_says_both_ways_out(self):
        claude_code.token_path().unlink()
        with self.assertRaises(keyhole.KeyholeError) as e:
            keyhole.start(self.task, models.lookup(ID))
        self.assertIn("wb setup --claude-code", str(e.exception))
        self.assertIn("or put the role on an API or GPU model", runner.keyhole_failure(e.exception, "claude-code"))
        self.assertNotIn("opencode auth", runner.keyhole_failure(e.exception, "claude-code"))


class ClaudeLane(FakeClaude):
    """SandboxCase's lane stand-in, taking the programs a claude-code turn's lane reads."""

    def setUp(self):
        super().setUp()
        self.lanes = []
        self.fake_claude()
        self.routed(models.lookup(ID))

    def wrap(self, task, p, ports=(), programs=None):
        drawn = context.profile_lane(task, p, ports, programs)
        self.lanes.append({"drawn": drawn, "programs": programs, "ports": list(ports)})

        def wrap(cmd, client_port=None):
            self.wrapped.append(list(cmd))
            return list(cmd)
        return wrap, drawn


class TheTurn(ClaudeLane, st.SandboxCase):
    def test_a_turn_runs_claude_with_no_built_in_tool_one_server_and_nothing_of_anyones_settings(self):
        row = self.turn("hello there")
        self.assertEqual(row.get("outcome"), "ran", row)
        [run] = self.claude_runs()
        argv = run["argv"]
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "")
        self.assertEqual(argv[argv.index("--model") + 1], "claude-sonnet-5-5")
        self.assertEqual(argv[argv.index("--allowedTools") + 1], f"mcp__{self.p.server}")
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")
        self.assertIn("--strict-mcp-config", argv)
        self.assertIn("--session-id", argv)
        servers = json.loads(Path(argv[argv.index("--mcp-config") + 1]).read_text())["mcpServers"]
        self.assertEqual(list(servers), [self.p.server])
        self.assertEqual(servers[self.p.server]["args"][-1], str(self.p.socket))
        self.assertIn("hello there", run["stdin"])  # the prompt on stdin, never in argv
        self.assertNotIn("hello there", json.dumps(argv))
        self.assertEqual(self.lanes[0]["programs"], [str(self.bin / "claude")])
        self.assertEqual(self.answers()[-1]["text"], "hello from claude")
        self.assertEqual(headless.turns(self.tid)[-1]["driver"], "claude")

    def test_the_next_turn_resumes_the_same_claude_session(self):
        self.turn("first")
        self.turn("second")
        first, second = (r["argv"] for r in self.claude_runs())
        self.assertEqual(first[first.index("--session-id") + 1], second[second.index("--resume") + 1])
        self.assertNotIn("--session-id", second)

    def test_no_credential_reaches_the_lanes_environment_argv_or_files(self):
        # the runner's own environment holds them all, an orchestrator's mark too: none goes on
        os.environ.update({claude_code.TOKEN_ENV: TOKEN, "ANTHROPIC_API_KEY": "sk-ant-api03-CANARYcc" + "k" * 40,
                           "CLAUDECODE": "1", "OPENCODE": "1", "AI_AGENT": "opencode"})
        self.assertEqual(self.turn().get("outcome"), "ran")
        [run] = self.claude_runs()
        env = run["env"]
        self.assertNotIn("CANARYcc", json.dumps(env))
        self.assertNotIn("CANARYcc", json.dumps(run["argv"]))
        self.assertTrue(env[claude_code.TOKEN_ENV])  # the per-turn token alone, the keyhole's
        self.assertTrue(env["ANTHROPIC_BASE_URL"].startswith("http://127.0.0.1:"))
        for k in ("CLAUDECODE", "ANTHROPIC_API_KEY", "OPENCODE", "AI_AGENT"):
            self.assertNotIn(k, env)
        for k in claude_code.MODEL_VARS:
            self.assertEqual(env[k], "claude-sonnet-5-5", k)
        self.assertEqual(env["CLAUDE_CODE_DISABLE_THINKING"], "1")  # the role's thinking off
        drawn = self.lanes[0]["drawn"]
        self.assertTrue(env["CLAUDE_CONFIG_DIR"].startswith(drawn["env"]["HOME"]))
        token_file = str(claude_code.token_path())
        for p in drawn["reads"] + drawn["writes"]:
            self.assertFalse(token_file == p or token_file.startswith(p.rstrip("/") + "/"), p)
        for d in [context.rules_dir(self.task), context.opencode_home(self.task)]:
            for f in Path(d).rglob("*"):
                if f.is_file():
                    self.assertNotIn(b"CANARYcc", f.read_bytes(), f)

    def test_a_claude_code_turn_is_never_billed_against_the_day_cap(self):
        store.write_json(Path(os.environ["WB_ROUTES"]), {"v": 1, "day_usd": 1, "roles": {}})
        store.append_jsonl(meter.ledger_path(), {"kind": "step", "usd": 2.0, "ts": store.now(), "day": meter.day(),
                                                 "task": "t-other", "provider": "meterco", "model": "meterco/priced-1"})
        row = self.turn()
        self.assertEqual(row.get("outcome"), "ran", row)  # at the cap, and it ran
        [turn] = headless.turns(self.tid)
        self.assertNotIn("usd", turn)
        self.assertEqual(turn["estimate_usd"], 0.0123)  # Claude Code's own figure, an estimate
        self.assertEqual(headless.spend(self.tid), 0)
        m = models.lookup(ID)
        self.assertIsNone(meter.refusal(m, "significant"))
        mt = meter.for_task(self.task, m)
        self.assertIsNone(mt.room({"model": "claude-sonnet-5-5"}, 10_000_000))

    def test_a_finished_claude_code_turn_whose_driver_died_is_recovered_from_events_not_cut(self):
        # #1918: a sandboxed thread's roster row names "opencode", so recover read a finished
        # claude -p turn's turn.events.jsonl as OpenCode and discarded the answer as interrupted
        msg = self.send("hello there")
        d = headless.thread_dir(self.tid)
        d.mkdir(parents=True, exist_ok=True)
        store.write_json(d / "turn.json", {"pid": os.getpid(), "start": chat._started(os.getpid()),
                                           "ts": store.now(), "boot": store.boot_id(), "pgid": os.getpid()})
        t = chat.thread_record(self.tid)
        headless._take(d, store.read_json(d / "turn.json"), t, [msg])

        def die(*_a, **_k):
            raise SystemExit("killed after claude -p")
        with mock.patch.object(headless, "_close", die), self.assertRaises(SystemExit):
            headless.turn(t, [msg])
        cur = store.read_json(d / "turn.json")
        self.assertEqual(cur["driver"], "claude")
        store.write_json(d / "turn.json", {**cur, "pid": 2 ** 22 - 1})  # driver gone
        self.assertEqual(headless.recover(self.tid), [])
        said = [r for r in self.answers() if msg["id"] in (r.get("re") or [])]
        self.assertEqual(len(said), 1)
        self.assertEqual(said[0]["text"], "hello from claude")
        self.assertNotIn("cut off", said[0]["text"])
        row = headless.turns(self.tid)[-1]
        self.assertEqual((row["outcome"], row["driver"]), ("ran", "claude"))
        self.assertEqual(row["session"], t["session"])
        self.assertEqual(row["estimate_usd"], 0.0123)
        self.assertNotIn("usd", row)
        self.assertEqual(headless.spend(self.tid), 0)
        self.assertFalse((self.task.dir / headless.CUT_FILE).exists())

    def test_a_mid_stream_cut_claude_code_turn_is_recovered_as_interrupted_with_claude_driver(self):
        # #1918: when claude -p died before writing a `result` event, recover still marks it cut
        msg = self.send("think hard")
        d = headless.thread_dir(self.tid)
        d.mkdir(parents=True, exist_ok=True)
        store.write_json(d / "turn.json", {"pid": os.getpid(), "start": chat._started(os.getpid()),
                                           "ts": store.now(), "boot": store.boot_id(), "pgid": os.getpid()})
        t = chat.thread_record(self.tid)
        headless._take(d, store.read_json(d / "turn.json"), t, [msg])

        def die(*_a, **_k):
            raise SystemExit("killed before result")
        with mock.patch.object(headless, "_close", die), self.assertRaises(SystemExit):
            headless.turn(t, [msg])
        events = self.task.dir / headless.EVENTS
        lines = [line for line in events.read_text().splitlines()
                 if json.loads(line).get("type") != "result"]
        self.assertTrue(lines)
        events.write_text("\n".join(lines) + "\n")
        cur = store.read_json(d / "turn.json")
        self.assertEqual(cur["driver"], "claude")
        store.write_json(d / "turn.json", {**cur, "pid": 2 ** 22 - 1})
        self.assertEqual(headless.recover(self.tid), [self.tid])
        said = [r for r in self.answers() if msg["id"] in (r.get("re") or [])]
        self.assertEqual(len(said), 1)
        self.assertTrue(said[0]["text"].startswith("Workbench: a crash cut off the turn"), said[0]["text"])
        for unseen in ("attach", "At the computer", "wb "):
            self.assertNotIn(unseen, said[0]["text"])
        row = headless.turns(self.tid)[-1]
        self.assertEqual((row["outcome"], row["driver"]), ("interrupted", "claude"))
        self.assertTrue((self.task.dir / headless.CUT_FILE).exists())


class TheDoorOnClaude(ClaudeLane, td.DoorCase):
    def result(self, obj, fix=None, scenario="door") -> None:
        more = {"FAKE_SCENARIO": scenario, "FAKE_RESULT": obj if isinstance(obj, str) else json.dumps(obj)}
        if fix is not None:
            more["FAKE_RESULT_FIX"] = json.dumps(fix)
        self.fake_claude(**more)

    def setUp(self):
        super().setUp()
        self.result(td.BROWSE_OK)

    def test_the_structured_output_is_checked_outside_the_lane_and_the_agents_words_never_pass(self):
        self.assertEqual(self.start()[0], 0)
        task = self.drive()
        self.assertEqual(task.status["phase"], "review", task.status)
        self.assertEqual(json.loads((task.dir / runner.RESULT).read_text()), td.BROWSE_OK)
        [run] = self.claude_runs()
        self.assertEqual(json.loads(run["argv"][run["argv"].index("--json-schema") + 1]), runner.result_schema(task))
        self.assertNotIn("canary", task.report(1))
        self.assertNotIn("canary", json.dumps(task.status))

    def test_a_machine_with_claude_code_and_no_opencode_starts_the_door_and_opens_the_conversation(self):
        # the owner, 2026-12-07: both products at parity; a claude-code role's turns are `claude -p`
        # alone, so OpenCode missing refuses neither the door nor a sandboxed conversation
        from workbench import cards, profiles, sandbox
        with mock.patch.dict(os.environ, {"WB_OPENCODE_BIN": "/nonexistent/opencode"}), \
                mock.patch.object(headless.schedule, "_opencode_bin", return_value=None):
            code, out = self.start()
            self.assertEqual(code, 0, out)
            name = cards.load("browse-report").profile
            self.assertFalse(sandbox.needs_opencode(profiles.load(name)))
            self.assertFalse(headless._profile_on_opencode(name))

    def test_a_result_that_fails_its_schema_gets_one_repair_round_resuming_the_same_session(self):
        self.result({"answer": "nine", "sources": ["not a url"]}, fix=td.BROWSE_OK)
        self.assertEqual(self.start()[0], 0)
        task = self.drive()
        self.assertEqual(task.status["phase"], "review", task.status)
        self.assertEqual(json.loads((task.dir / runner.RESULT).read_text()), td.BROWSE_OK)
        first, second = self.claude_runs()
        session = first["argv"][first["argv"].index("--session-id") + 1]
        self.assertEqual(second["argv"][second["argv"].index("--resume") + 1], session)
        self.assertTrue(second["stdin"].startswith("rejected: $.sources[0]: doesn't match its pattern"))

    def test_a_schema_claude_code_passed_is_still_refused_here(self):
        # what Claude Code checked inside the lane is the agent's side: schema.check decides
        bad = {"answer": "nine", "sources": ["not a url"]}
        self.result(bad, fix=bad)
        self.assertEqual(self.start()[0], 0)
        task = self.drive()
        self.assertEqual(task.status["phase"], "failed")
        self.assertFalse((task.dir / runner.RESULT).exists())
        self.assertEqual(len(self.claude_runs()), 2)

    def test_a_cards_server_tools_are_allowed_alone_and_the_servers_others_disallowed(self):
        (self.roles / "schemas" / "web-q.json").write_text(json.dumps(
            json.loads((tw.ROOT / "agent" / "schemas" / "browse-report.json").read_text())))
        (self.roles / "web-q.md").write_text("---\ndescription: a test's\nprofile: browse\nschema: web-q\n"
                                             "server_tools: [browse_open]\n---\nAnswer the question.\n")
        with mock.patch.object(claude_code, "server_tools", lambda sock: ["browse_open", "browse_eval"]):
            self.assertEqual(self.start(card="web-q")[0], 0)
            task = self.drive()
        self.assertEqual(task.status["phase"], "review", task.status)
        [run] = self.claude_runs()
        argv = run["argv"]
        self.assertEqual(argv[argv.index("--allowedTools") + 1], f"mcp__{self.p.server}__browse_open")
        self.assertEqual(argv[argv.index("--disallowedTools") + 1], f"mcp__{self.p.server}__browse_eval")

    def test_the_status_counts_claudes_tool_calls_and_never_says_what_they_read(self):
        self.fake_claude(FAKE_SCENARIO="door", FAKE_RESULT=json.dumps(td.BROWSE_OK), FAKE_TOOLS=3, FAKE_FAILED=1)
        self.assertEqual(self.start()[0], 0)
        task = self.drive()
        self.assertEqual((task.status["tools"], task.status["phase"]), (3, "review"))
        self.assertNotIn("canary", json.dumps(task.status))


if __name__ == "__main__":
    unittest.main()
