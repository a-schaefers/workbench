"""Tests for headless Antigravity CLI (`agy`) threads (#1982)."""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from workbench import chat, cli, headless, models, schedule, store  # noqa: E402
from tests.fake_gemini import FakeGeminiServer, text_reply, tool_call_reply  # noqa: E402
from tests.test_chat_headless import fake_powershell  # noqa: E402
from tests.test_chat_route import Served  # noqa: E402
from tests.test_workbench import ROLE_AUTH, ROLE_CATALOG, run_wb  # noqa: E402


class AgyHeadless(Served):
    """Headless conversations driven by `agy -p` and resumed with `-r <conversation_id>` (#1982)."""

    def setUp(self):
        super().setUp()
        tmp = Path(self.tmp.name)
        self.fake_home = tmp / "home"
        self.fake_home.mkdir()
        self.bin = tmp / "hl-bin"
        self.bin.mkdir()
        fake_powershell(self.bin)
        os.environ.update(
            HOME=str(self.fake_home),
            PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            XDG_CONFIG_HOME=str(tmp / "xdg"),
            XDG_DATA_HOME=str(tmp / "xdg-data"),
        )
        self.addCleanup(self.stop_turns)

    def stop_turns(self):
        for d in (chat.chat_dir() / headless.DIR).glob("*"):
            if not d.is_dir():
                continue
            cur = store.read_json(d / "turn.json", None) or {}
            if chat._alive(cur.get("pid"), cur.get("start")):
                try:
                    os.killpg(cur["pid"], 9)
                except OSError:
                    pass
            if chat._alive(cur.get("child"), cur.get("child_start")):
                try:
                    os.killpg(cur["child"], 9)
                except OSError:
                    pass

    def settled(self, tid: str, n: int = 1) -> list[dict]:
        deadline = time.time() + 60
        while time.time() < deadline:
            if len(headless.turns(tid)) >= n and not headless.running(tid):
                return headless.turns(tid)
            time.sleep(0.05)
        log = headless.thread_dir(tid) / "turn.log"
        self.fail(f"{tid}: {headless.turns(tid)}, {log.read_text() if log.exists() else ''}")

    def test_agy_driver_args_outcome_and_token_cli(self):
        # CLI `wb server token add --dispatch --driver agy` succeeds and sets driver="agy".
        with redirect_stderr(io.StringIO()):
            run_wb("server", "token", "add", "hermes", "--dispatch", "--driver", "agy", "--no-boot")
        self.assertEqual(chat.agent_tokens()["hermes"]["driver"], "agy")
        self.assertIn("dispatch agy", run_wb("server", "token", "list"))

        # driver_args forwards --model and --effort cleanly.
        t = {"thread": "agy:placeholder-1", "driver": "agy", "session": "placeholder-1"}
        flags, add, model = headless.driver_args(t, "", {"model": "m-agy", "effort": "high"})
        self.assertEqual((flags, add, model), (["--model", "m-agy", "--effort", "high"], {}, ""))

        # _agy_outcome rejects soft-deny even on exit 0.
        soft = json.dumps({
            "conversation_id": "366b2aa0-655f-49d6-965c-8599bf02d984",
            "status": "SUCCESS",
            "response": "",
            "num_turns": 1,
            "usage": {"input_tokens": 12, "output_tokens": 0, "total_tokens": 12},
            "denied_actions": [{"action": "command", "display_name": "Bash"}],
        })
        got = headless._agy_outcome(0, soft, "auto-denied")
        self.assertEqual(got["outcome"], "error")
        self.assertEqual(got["denied"], ["command"])
        self.assertNotIn("text", got)

    @unittest.skipUnless(shutil.which("agy"), "requires real `agy` CLI on PATH")
    def test_agy_headless_two_turns_capture_cid_resume_and_gates_fail_closed(self):
        cat_path = Path(self.tmp.name) / "catalog.json"
        cat_path.write_text(json.dumps({"data": ROLE_CATALOG, "auth": ROLE_AUTH}))
        os.environ["WB_FAKE_CATALOG"] = str(cat_path)
        models.hosted(fresh=True)
        Path(os.environ["WB_ROUTES"]).write_text(json.dumps({
            "v": 1, "day_usd": 5, "roles": {"trivial": {"via": "gpu", "api": "deepseek/deepseek-flash"}},
        }))
        # Install a recording `wb` shim first on PATH so `run_command` inside agy runs the real wb
        # against this test's WB_HOME and records fail-closed gate checks.
        gate_probe = Path(self.tmp.name) / "gate-probe.json"
        wb_exe = ROOT / "bin" / "wb"
        with open(self.bin / "wb", "w") as fh:
            fh.write(f"""#!{sys.executable}
import json, os, subprocess, sys
r = subprocess.run([{sys.executable!r}, {str(wb_exe)!r}, *sys.argv[1:]], capture_output=True, text=True)
if sys.argv[1:2] == ["probe-gates"]:
    r_merge = subprocess.run([{sys.executable!r}, {str(wb_exe)!r}, "accept", "t-any", "--merge", "-m", "x"], capture_output=True, text=True)
    r_route = subprocess.run([{sys.executable!r}, {str(wb_exe)!r}, "route", "trivial", "api"], capture_output=True, text=True)
    open({str(gate_probe)!r}, "w").write(json.dumps({{
        "merge_rc": r_merge.returncode, "merge_err": r_merge.stderr,
        "route_rc": r_route.returncode, "route_err": r_route.stderr,
        "WB_HEADLESS": os.environ.get("WB_HEADLESS"),
        "ANTIGRAVITY_CONVERSATION_ID": os.environ.get("ANTIGRAVITY_CONVERSATION_ID"),
    }}))
sys.stdout.write(r.stdout)
sys.stderr.write(r.stderr)
sys.exit(r.returncode)
""")
        (self.bin / "wb").chmod(0o755)

        tok = chat.agent_add("hermes", repos=[self.app], dispatch="agy")

        def responder(idx: int, body: dict, _rec: dict) -> dict:
            if idx == 0:
                return tool_call_reply("run_command", {
                    "CommandLine": "wb probe-gates",
                    "WaitMsBeforeAsync": 5000,
                    "toolSummary": "Probe unattended gates",
                })
            if idx == 1:
                return text_reply("turn-1-answer")
            return text_reply("turn-2-answer")

        with FakeGeminiServer(responder) as srv:
            os.environ.update(srv.env)
            code, got1 = self.send({"text": "TURN1_MARKER please check"}, tok)
            self.assertEqual(code, 200)
            tid, routed, resume = self.where(got1)
            self.assertEqual((tid.partition(":")[0], routed, resume), ("agy", "headless", f"cd {self.app} && wb attach"))

            t1 = self.settled(tid, 1)[0]
            self.assertEqual(t1["outcome"], "ran")
            actual_cid = t1["session"]
            self.assertTrue(schedule.session_of(actual_cid), t1)
            self.assertNotEqual(actual_cid, tid.partition(":")[2])

            # Gate probe inside Turn 1 failed closed on both `wb accept --merge` and `wb route`.
            probe = json.loads(gate_probe.read_text())
            self.assertNotEqual(probe["merge_rc"], 0)
            self.assertIn("never merges", probe["merge_err"])
            self.assertEqual(probe["route_rc"], 3)
            self.assertIn("the user decides", probe["route_err"])

            # Roster + index.json + resume_command all reflect actual_cid now!
            rec = chat.thread_record(tid)
            self.assertEqual(rec["session"], actual_cid)
            self.assertEqual(chat.resume_command(rec), f"cd {self.app} && agy -r {actual_cid}")
            r_dir, r_argv = headless.resume_argv(rec)
            self.assertEqual(r_dir, str(self.app))
            self.assertEqual(r_argv[-3:], ['{"toolPermission":"request-review"}', "-r", actual_cid])
            idx_doc = store.read_json(chat.chat_dir() / headless.DIR / headless.INDEX, {})
            self.assertIn(actual_cid, idx_doc)
            self.assertEqual(idx_doc[actual_cid]["thread"], tid)

            # Even WITHOUT WB_HEADLESS (using ANTIGRAVITY_CONVERSATION_ID + ANTIGRAVITY_AGENT alone),
            # store.unattended() detects the headless thread via index.json and fails closed!
            agy_only_env = {k: v for k, v in os.environ.items() if k != "WB_HEADLESS"}
            agy_only_env.update({"ANTIGRAVITY_AGENT": "1", "ANTIGRAVITY_CONVERSATION_ID": actual_cid})
            r_unattended_merge = subprocess.run(
                [sys.executable, str(wb_exe), "accept", "t-any", "--merge", "-m", "x"],
                env=agy_only_env, capture_output=True, text=True, timeout=30,
            )
            self.assertNotEqual(r_unattended_merge.returncode, 0)
            self.assertIn("never merges", r_unattended_merge.stderr)
            r_unattended_route = subprocess.run(
                [sys.executable, str(wb_exe), "route", "trivial", "api"],
                env=agy_only_env, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(r_unattended_route.returncode, 3)
            self.assertIn("the user decides", r_unattended_route.stderr)

            # Turn 2: resumes with -r <actual_cid> and carries Turn 1's conversation history!
            code2, got2 = self.send({"text": "TURN2_MARKER follow up", "thread": tid}, tok)
            self.assertEqual(code2, 200)
            self.assertEqual(self.where(got2)[:2], (tid, "headless"))
            t2 = self.settled(tid, 2)[1]
            self.assertEqual(t2["outcome"], "ran")
            self.assertEqual(t2["session"], actual_cid)

            turn2_req = srv.requests[-1]
            serialized_contents = json.dumps(turn2_req["contents"])
            self.assertIn("TURN1_MARKER", serialized_contents)
            self.assertIn("turn-1-answer", serialized_contents)
            self.assertIn("TURN2_MARKER", serialized_contents)
            self.assertGreaterEqual(len(turn2_req["contents"]), 3)

            replies = [r["text"] for r in chat.thread_rows(tid) if r["from"] == "claude"]
            self.assertEqual(replies, ["turn-1-answer", "turn-2-answer"])

    @unittest.skipUnless(shutil.which("agy"), "requires real `agy` CLI on PATH")
    def test_agy_headless_soft_deny_reports_error_and_never_ran(self):
        # Even with `always-proceed` in user settings.json, headless `agy -p` pins `request-review`.
        user_settings = Path(os.environ["HOME"]) / ".gemini" / "antigravity-cli" / "settings.json"
        user_settings.parent.mkdir(parents=True, exist_ok=True)
        user_settings.write_text(json.dumps({"toolPermission": "always-proceed"}))
        tok = chat.agent_add("hermes", repos=[self.app], dispatch="agy")
        with FakeGeminiServer([
            tool_call_reply("run_command", {
                "CommandLine": "ls /",
                "WaitMsBeforeAsync": 5000,
                "toolSummary": "Unallowed ls",
            }),
            text_reply("should not run"),
        ]) as srv:
            os.environ.update(srv.env)
            code, got = self.send({"text": "run ls"}, tok)
            self.assertEqual(code, 200)
            tid = got["thread"]
            row = self.settled(tid, 1)[0]
            self.assertEqual(row["outcome"], "error")
            self.assertEqual(row["denied"], ["command"])
            self.assertIn("command", row["why"])
            self.assertIn("auto-denied", row["why"])
            replies = [r for r in chat.thread_rows(tid) if r["from"] == "claude"]
            self.assertTrue(replies[-1]["text"].startswith("Workbench couldn't run the turn:"), replies[-1])


if __name__ == "__main__":
    unittest.main()
