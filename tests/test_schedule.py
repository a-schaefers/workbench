"""Tests for Antigravity CLI (`agy`) scheduled runs (#1982)."""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import textwrap
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from workbench import chat, cli, schedule, store  # noqa: E402
from tests.fake_gemini import FakeGeminiServer, text_reply, tool_call_reply  # noqa: E402
from tests.test_workbench import Base, run_wb  # noqa: E402


class AgySchedule(Base):
    """Scheduled backlog runs with `--driver agy` (`agy -p`, #1982)."""

    def setUp(self):
        super().setUp()
        tmp = Path(self.tmp.name)
        self.fake_home = tmp / "home"
        self.fake_home.mkdir()
        self.bin = tmp / "sched-bin"
        self.bin.mkdir()
        self.calls = tmp / "systemctl-calls"
        (self.bin / "systemctl").write_text('#!/bin/sh\necho "$*" >> "$FAKE_SYSTEMCTL_LOG"\nexit 0\n')
        (self.bin / "launchctl").write_text('#!/bin/sh\necho "launchctl $*" >> "$FAKE_SYSTEMCTL_LOG"\nexit 0\n')
        for p in self.bin.iterdir():
            p.chmod(0o755)
        linux = mock.patch.object(schedule, "_macos", return_value=False)
        linux.start()
        self.addCleanup(linux.stop)
        awake = mock.patch.object(cli, "keep_awake", return_value=False)
        awake.start()
        self.addCleanup(awake.stop)
        os.environ.update(
            HOME=str(self.fake_home),
            PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            FAKE_SYSTEMCTL_LOG=str(self.calls),
            XDG_CONFIG_HOME=str(tmp / "xdg"),
            XDG_DATA_HOME=str(tmp / "xdg-data"),
            WB_CHAT_TOKEN=str(tmp / "chat-token"),
            WB_CHAT_CONFIG=str(tmp / "chat.json"),
        )
        self.backlog = tmp / "backlog.md"
        self.backlog.write_text("Fix issues #1 and #2.\n")

    def add(self, name="night", at="Sun 02:00", *extra) -> str:
        return run_wb("schedule", "add", name, "--file", str(self.backlog), "--repo", str(self.repo),
                      "--at", at, "--driver", "agy", *extra)

    def fire(self, name="night") -> int:
        with redirect_stdout(io.StringIO()):
            return schedule.fire(name)

    def test_agy_outcome_soft_deny_and_errors_never_report_ran(self):
        # Exit 0 + status SUCCESS + denied_actions MUST be outcome="error", never "ran".
        soft = json.dumps({
            "conversation_id": "366b2aa0-655f-49d6-965c-8599bf02d984",
            "status": "SUCCESS",
            "response": "",
            "duration_seconds": 0.019,
            "num_turns": 1,
            "usage": {"input_tokens": 12, "output_tokens": 0, "thinking_tokens": 0,
                      "cache_read_tokens": 0, "total_tokens": 12},
            "denied_actions": [{"action": "command", "display_name": "Bash"}],
        })
        err = ('jetski: no output produced — a tool required the "command" permission that headless '
               'mode cannot prompt for, so it was auto-denied.')
        row = schedule.agy_outcome(0, soft, err)
        self.assertEqual(row["outcome"], "error")
        self.assertEqual(row["denied"], ["command"])
        self.assertEqual(row["session"], "366b2aa0-655f-49d6-965c-8599bf02d984")
        self.assertIn("command", row["why"])
        self.assertIn("auto-denied", row["why"])

        # Stderr auto-denied alone even without denied_actions still fails closed.
        no_list = json.dumps({
            "conversation_id": "366b2aa0-655f-49d6-965c-8599bf02d984",
            "status": "SUCCESS",
            "response": "",
            "num_turns": 1,
            "usage": {"input_tokens": 10, "output_tokens": 0, "total_tokens": 10},
        })
        row2 = schedule.agy_outcome(0, no_list, err)
        self.assertEqual(row2["outcome"], "error")
        self.assertEqual(row2["denied"], ["command"])

        # Non-JSON output fails closed.
        row3 = schedule.agy_outcome(1, "", "boom")
        self.assertEqual(row3["outcome"], "error")
        self.assertIn("without a JSON result", row3["why"])

        # Clean success.
        ok = json.dumps({
            "conversation_id": "366b2aa0-655f-49d6-965c-8599bf02d984",
            "status": "SUCCESS",
            "response": "all done",
            "num_turns": 2,
            "usage": {"input_tokens": 12, "output_tokens": 8, "thinking_tokens": 0,
                      "cache_read_tokens": 0, "total_tokens": 20},
        })
        row4 = schedule.agy_outcome(0, ok, "")
        self.assertEqual(row4["outcome"], "ran")
        self.assertEqual(row4["agy"]["turns"], 2)
        self.assertEqual(row4["agy"]["total"], 20)

    def test_agy_fire_settings_rules_and_model_provider_gating(self):
        # Without GOOGLE_GEMINI_BASE_URL, modelProvider is NOT injected (preserves user settings.json).
        os.environ.pop("GOOGLE_GEMINI_BASE_URL", None)
        s_real = json.loads(schedule.agy_fire_settings(str(self.repo), "wb"))
        self.assertNotIn("modelProvider", s_real)
        allow = s_real["permissions"]["allow"]
        self.assertIn("command(wb)", allow)
        self.assertIn("unsandboxed(wb)", allow)
        self.assertIn("mcp(workbench_wb/*)", allow)
        self.assertIn(f"read_file({self.repo})", allow)
        # read_file rules in agy 1.5.21 must never end with /*
        self.assertFalse(any(r.startswith("read_file(") and r.endswith("/*)") for r in allow), allow)
        self.assertEqual(s_real["permissions"]["deny"], ["command(git push)", "command(gh)"])

        # With GOOGLE_GEMINI_BASE_URL, modelProvider="gemini" is set for fake_gemini tests/CI.
        s_fake = json.loads(schedule.agy_fire_settings(str(self.repo), "wb", {"GOOGLE_GEMINI_BASE_URL": "http://127.0.0.1:9"}))
        self.assertEqual(s_fake["modelProvider"], "gemini")

    @unittest.skipUnless(shutil.which("agy"), "requires real `agy` CLI on PATH")
    def test_agy_schedule_add_fire_and_soft_deny_against_real_agy(self):
        out = self.add()
        self.assertIn("each fire: agy -p", out)
        s = schedule.read("night")
        self.assertEqual(s["driver"], "agy")
        self.assertIn("Antigravity", run_wb("schedule", "list"))

        env_out = Path(self.tmp.name) / "agy-cmd-env.txt"
        cmd = (f"{sys.executable} -c \"import json, os; "
               f"open({str(env_out)!r}, 'w').write(json.dumps({{k: os.environ.get(k) for k in "
               f"['WB_SCHEDULE', 'AGY_CLI_DISABLE_AUTO_UPDATE', 'CLAUDECODE', 'OPENCODE_SESSION_ID']}}))\"")
        # Wait: agy allows `command(wb)` and `command(<wb_exe>)`; let's have fake_gemini run `wb status`
        # AND check env passed to `agy` directly by running `wb status` via `run_command`!
        # Wait: to inspect env scrubbed from caller, wrap `wb` or check via a pre-existing `wb` on PATH!
        wb_probe = Path(self.tmp.name) / "wb-probe.json"
        wb_shim = self.bin / "wb"
        wb_shim.write_text(textwrap.dedent(f"""\
            #!{sys.executable}
            import json, os, sys
            open({str(wb_probe)!r}, "w").write(json.dumps({{
                "WB_SCHEDULE": os.environ.get("WB_SCHEDULE"),
                "AGY_CLI_DISABLE_AUTO_UPDATE": os.environ.get("AGY_CLI_DISABLE_AUTO_UPDATE"),
                "CLAUDECODE": os.environ.get("CLAUDECODE"),
                "ANTIGRAVITY_AGENT_caller": os.environ.get("ANTIGRAVITY_AGENT"),
                "ANTIGRAVITY_CONVERSATION_ID": os.environ.get("ANTIGRAVITY_CONVERSATION_ID"),
                "ANTIGRAVITY_LS_ADDRESS": os.environ.get("ANTIGRAVITY_LS_ADDRESS"),
                "argv": sys.argv[1:],
            }}))
            """))
        wb_shim.chmod(0o755)
        del cmd, env_out

        def responder(idx: int, body: dict, _rec: dict) -> dict:
            if idx == 0:
                return tool_call_reply("run_command", {
                    "CommandLine": "wb status",
                    "WaitMsBeforeAsync": 5000,
                    "toolSummary": "Run wb status",
                })
            return text_reply("backlog run done")

        with FakeGeminiServer(responder) as srv:
            with mock.patch.dict(os.environ, {
                **srv.env,
                # Caller marks that _fire_env MUST scrub before launching agy:
                "ANTIGRAVITY_AGENT": "1",
                "ANTIGRAVITY_CONVERSATION_ID": "caller-conv-999",
                "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:9999",
                "CLAUDECODE": "1",
            }):
                rc = self.fire("night")
            self.assertEqual(rc, 0)
            row = schedule.runs("night")[-1]
            self.assertEqual(row["outcome"], "ran")
            self.assertEqual(row["driver"], "agy")
            cid = row["session"]
            self.assertTrue(schedule.session_of(cid), row)
            self.assertGreaterEqual(row["agy"]["turns"], 1)
            self.assertGreater(row["agy"]["total"], 0)

            # Verify wb was invoked inside agy with WB_SCHEDULE="night" and caller marks scrubbed.
            probe = json.loads(wb_probe.read_text())
            self.assertEqual(probe["WB_SCHEDULE"], "night")
            self.assertEqual(probe["AGY_CLI_DISABLE_AUTO_UPDATE"], "true")
            self.assertIsNone(probe["CLAUDECODE"])
            # Note: agy sets ANTIGRAVITY_* for its own run_command shell, NEVER caller's marks:
            self.assertNotEqual(probe["ANTIGRAVITY_LS_ADDRESS"], "127.0.0.1:9999")
            self.assertEqual(probe["ANTIGRAVITY_CONVERSATION_ID"], cid)

            listed = run_wb("schedule", "list")
            self.assertIn(f"resume its driver: cd {self.repo} && agy -r {cid}", listed)
            self.assertIn("Antigravity ", listed)
            t = next(x for x in chat.threads(live=False) if x["thread"] == f"agy:{cid}")
            self.assertEqual((t["title"], t["by"], t["headless"]), ("from schedule night", "schedule", True))
            self.assertEqual(chat.resume_command(t), f"cd {self.repo} && agy -r {cid}")

            # Even if the user's HOME settings.json sets `always-proceed`, `agy_fire_settings`
            # pins `toolPermission: request-review` so unallowed `ls /` is still auto-denied -> outcome="error"!
            user_settings = Path(os.environ["HOME"]) / ".gemini" / "antigravity-cli" / "settings.json"
            user_settings.parent.mkdir(parents=True, exist_ok=True)
            user_settings.write_text(json.dumps({"toolPermission": "always-proceed"}))
            srv.set_script([
                tool_call_reply("run_command", {
                    "CommandLine": "ls /",
                    "WaitMsBeforeAsync": 5000,
                    "toolSummary": "Unallowed ls",
                }),
                text_reply("should not be reached"),
            ])
            with mock.patch.dict(os.environ, srv.env):
                rc_deny = self.fire("night")
            self.assertEqual(rc_deny, 1)
            deny_row = schedule.runs("night")[-1]
            self.assertEqual(deny_row["outcome"], "error")
            self.assertEqual(deny_row["denied"], ["command"])
            self.assertIn("command", deny_row["why"])
            self.assertIn("auto-denied", deny_row["why"])

    def test_install_agy_sh_verifies_sha256_before_extracting(self):
        tmp = Path(self.tmp.name)
        payload = tmp / "agy"
        payload.write_text("#!/bin/sh\necho '1.5.21'\n")
        payload.chmod(0o755)
        tarball = tmp / "cli_linux_x64.tar.gz"
        with tarfile.open(tarball, "w:gz") as tf:
            tf.add(payload, arcname="agy")
        good_sha = hashlib.sha256(tarball.read_bytes()).hexdigest()
        bad_sha = ("0" if good_sha[0] != "0" else "1") + good_sha[1:]

        install_script = str(ROOT / "scripts" / "install-agy.sh")
        bad_dir = tmp / "agy-bad"
        r_bad = subprocess.run(
            ["bash", install_script, "1.5.21-6662629461196800", bad_sha],
            env={**os.environ, "AGY_ARCHIVE": str(tarball), "AGY_DIR": str(bad_dir)},
            capture_output=True, text=True, timeout=30,
        )
        self.assertNotEqual(r_bad.returncode, 0)
        self.assertFalse(bad_dir.exists(), "tampered archive must never extract")

        good_dir = tmp / "agy-good"
        r_ok = subprocess.run(
            ["bash", install_script, "1.5.21-6662629461196800", good_sha],
            env={**os.environ, "AGY_ARCHIVE": str(tarball), "AGY_DIR": str(good_dir)},
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        self.assertEqual(r_ok.stdout.strip(), str(good_dir))
        self.assertTrue((good_dir / "agy").is_file())


if __name__ == "__main__":
    unittest.main()
