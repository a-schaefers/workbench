"""Tests for Antigravity CLI (`agy`) host setup, ownership guard, import closure, doctor/refresh, and isolation (#1979)."""

from __future__ import annotations

import fcntl
import json
import os
import posixpath
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from workbench import agyplugin, chat, cli, models, runner, store  # noqa: E402


def _scratch_base() -> Path:
    base = Path(os.environ.get("TMPDIR") or (ROOT / ".cache"))
    base.mkdir(parents=True, exist_ok=True)
    return base


def _git(cwd: Path, *args: str) -> str:
    r = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
        stdin=subprocess.DEVNULL,
    )
    return r.stdout


def _make_clone_repo(dest: Path) -> Path:
    """Create a self-contained git repo copy of the current working tree for isolated install/update tests."""
    for sub in ("agy-plugin", "mod", "opencode-plugin", "skill", "workbench", "bin", "agent"):
        shutil.copytree(
            ROOT / sub,
            dest / sub,
            symlinks=True,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".git"),
        )
    for top in ("package.json", "ARCHITECTURE.md", "CLAUDE.md"):
        if (ROOT / top).is_file():
            shutil.copy2(ROOT / top, dest / top)
    _git(dest, "init", "-q", "-b", "main")
    _git(dest, "config", "user.name", "Workbench Test")
    _git(dest, "config", "user.email", "test@workbench.invalid")
    _git(dest, "add", "-A")
    _git(dest, "commit", "-q", "--no-gpg-sign", "-m", "initial")
    return dest


def _parse_relative_imports_independently(ts_text: str) -> list[str]:
    """Independent TS relative-import parser (strips comments, extracts from/import/import() specifiers)."""
    no_comments = re.sub(r"//[^\n]*|/\*[\s\S]*?\*/", "", ts_text)
    specs = re.findall(r"""(?:from\s+|import\s*\(\s*|import\s+)["'](\.\.?/[^"']+)["']""", no_comments)
    refs = re.findall(r"""///\s*<reference\s+path=["'](\.\.?/[^"']+)["']""", ts_text)
    return [*refs, *specs]


class AgyPluginSetupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=_scratch_base())
        self.root_tmp = Path(self.tmp.name)
        self.home = self.root_tmp / "home"
        self.home.mkdir()
        self.wb_home = self.root_tmp / "wb-home"
        self.repo = _make_clone_repo(self.root_tmp / "clone")
        self.env = {
            # an inherited ANTIGRAVITY_AGENT (the suite run from inside agy) would read as a sandbox
            **{k: v for k, v in os.environ.items() if not k.startswith("ANTIGRAVITY_")},
            "HOME": str(self.home),
            "WB_HOME": str(self.wb_home),
            "XDG_CONFIG_HOME": str(self.home / ".config"),
            "XDG_DATA_HOME": str(self.home / ".local/share"),
            "CLAUDE_CONFIG_DIR": str(self.home / ".claude"),
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _run_wb(self, *args: str, extra_env: dict[str, str] | None = None,
                argv: list[str] | None = None) -> subprocess.CompletedProcess[str]:
        """`wb` with `args`, this test's environment and `extra_env` (`argv`: the program's own
        first words, not bin/wb's)."""
        env = {**self.env, **(extra_env or {})}
        return subprocess.run(
            [*(argv or [sys.executable]), *(args if argv else [str(self.repo / "bin/wb"), *args])],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(self.repo),
            stdin=subprocess.DEVNULL,
            timeout=60,
        )

    def test_user_skill_conflict_refused_and_uninstall_preserves_user_skills(self):
        skills = self.home / ".gemini/config/skills"
        conflict = skills / "deepmode"
        conflict.mkdir(parents=True)
        conflict_bytes = b"---\nname: deepmode\ndescription: user own skill\n---\nuser body\n"
        (conflict / "SKILL.md").write_bytes(conflict_bytes)

        custom = skills / "custom"
        custom.mkdir(parents=True)
        custom_bytes = b"---\nname: custom\ndescription: custom user skill\n---\ncustom body\n"
        (custom / "SKILL.md").write_bytes(custom_bytes)

        # Direct agyplugin.install() refuses and leaves zero partial installs
        with mock.patch.dict(os.environ, self.env, clear=True):
            with self.assertRaises(RuntimeError) as ctx:
                agyplugin.install(self.repo)
        self.assertIn(str(conflict), str(ctx.exception))
        self.assertEqual((conflict / "SKILL.md").read_bytes(), conflict_bytes)
        self.assertEqual((custom / "SKILL.md").read_bytes(), custom_bytes)
        self.assertFalse((self.home / ".gemini/config/plugins/workbench").exists())
        self.assertFalse((self.home / ".gemini/config/plugins/workbench").is_symlink())
        self.assertFalse((skills / "workbench").exists())
        self.assertFalse((self.home / ".local/share/workbench/agy-plugin/installed.json").exists())

        # CLI `wb setup --agy --no-service` also refuses cleanly and leaves everything untouched
        res_fail = self._run_wb("setup", "--agy", "--no-service")
        self.assertNotEqual(res_fail.returncode, 0)
        self.assertIn(str(conflict), res_fail.stderr + res_fail.stdout)
        self.assertEqual((conflict / "SKILL.md").read_bytes(), conflict_bytes)
        self.assertFalse((self.home / ".gemini/config/plugins/workbench").exists())
        self.assertFalse((self.home / ".gemini/antigravity-cli/settings.json").exists())

        # Remove conflicting deepmode skill; keep custom user skill; install succeeds
        shutil.rmtree(conflict)
        res_ok = self._run_wb("setup", "--agy", "--no-service")
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr + res_ok.stdout)

        # Sandbox invariant: plugin path MUST be a symlink under ~/.local/share/workbench/agy-plugin/
        link = self.home / ".gemini/config/plugins/workbench"
        self.assertTrue(link.is_symlink())
        resolved = link.resolve()
        self.assertTrue(resolved.is_relative_to((self.home / ".local/share/workbench/agy-plugin").resolve()))
        self.assertEqual(json.loads((resolved / "package.json").read_text())["name"], agyplugin.PACKAGE)

        # Pinned WB_BIN & WB_HOME in mcp_config.json and wb-env.sh
        mcp_cfg = json.loads((resolved / "mcp_config.json").read_text())
        self.assertEqual(mcp_cfg["mcpServers"]["wb"]["env"]["WB_BIN"], str((self.repo / "bin/wb").resolve()))
        self.assertEqual(mcp_cfg["mcpServers"]["wb"]["env"]["WB_HOME"], str(self.wb_home))
        env_sh = (resolved / "wb-env.sh").read_text()
        self.assertIn("WB_BIN=", env_sh)
        self.assertIn(str(self.wb_home), env_sh)

        # Distinct WB_HOME produces a distinct copy dir without clobbering the first
        other_wb_home = self.root_tmp / "wb-home-other"
        with mock.patch.dict(os.environ, {**self.env, "WB_HOME": str(other_wb_home)}, clear=True):
            made_other = agyplugin.make_copy(self.repo)
        self.assertIsNotNone(made_other)
        self.assertNotEqual(made_other[0].resolve(), resolved)
        self.assertTrue((resolved / "mcp_config.json").is_file())
        self.assertEqual(
            json.loads((made_other[0] / "mcp_config.json").read_text())["mcpServers"]["wb"]["env"]["WB_HOME"],
            str(other_wb_home),
        )

        # All 8 managed skills installed with .workbench-skill.json, custom preserved, statusLine configured
        for name in agyplugin.MANAGED_SKILLS:
            sdir = skills / name
            self.assertTrue((sdir / "SKILL.md").is_file(), name)
            marker = json.loads((sdir / agyplugin.SKILL_MARKER).read_text())
            self.assertEqual(marker["managed_by"], "workbench")
            self.assertEqual(marker["skill"], name)
        self.assertTrue((skills / "workbench/references/planning-and-roles.md").is_file())
        self.assertNotIn(".tmp-", (skills / "workbench/SKILL.md").read_text())
        self.assertEqual((custom / "SKILL.md").read_bytes(), custom_bytes)
        settings_file = self.home / ".gemini/antigravity-cli/settings.json"
        self.assertTrue(settings_file.is_file())
        self.assertEqual(
            json.loads(settings_file.read_text())["statusLine"],
            {
                "type": "command",
                "command": str(link / "bin" / "statusline"),
                "stack_with_default": True,
            },
        )
        self.assertFalse((self.home / ".gemini/antigravity-cli/settings.json.bak").exists())

        # Replace deepmode marker with an unmarked user skill after install -> uninstall must preserve it too
        (skills / "deepmode" / agyplugin.SKILL_MARKER).unlink()
        (skills / "deepmode" / "SKILL.md").write_bytes(conflict_bytes)

        # `--uninstall` without `--agy` is refused
        bad_un = self._run_wb("setup", "--uninstall")
        self.assertNotEqual(bad_un.returncode, 0)

        # `wb setup --agy --uninstall` removes plugin link + marked skills + Workbench statusLine, preserves custom & unmarked deepmode
        res_un = self._run_wb("setup", "--agy", "--uninstall")
        self.assertEqual(res_un.returncode, 0, res_un.stderr + res_un.stdout)
        self.assertFalse(link.exists())
        self.assertFalse(link.is_symlink())
        for name in agyplugin.MANAGED_SKILLS:
            if name == "deepmode":
                continue
            self.assertFalse((skills / name).exists(), name)
        self.assertEqual((custom / "SKILL.md").read_bytes(), custom_bytes)
        self.assertEqual((skills / "deepmode/SKILL.md").read_bytes(), conflict_bytes)
        self.assertEqual(json.loads(settings_file.read_text()), {})

    def test_make_copy_exports_exact_relative_import_closure_and_passes_checks(self):
        with mock.patch.dict(os.environ, self.env, clear=True):
            made = agyplugin.make_copy(self.repo)
        self.assertIsNotNone(made)
        copy_agy, _ = made
        copy_root = copy_agy.parent

        # Executable permissions preserved and test/ excluded
        self.assertFalse((copy_agy / "test").exists())
        for exe in ("bin/run", "bin/pretool-fast", "bin/wb-agy-wait", "bin/statusline"):
            self.assertTrue((copy_agy / exe).is_file(), exe)
            self.assertTrue((copy_agy / exe).stat().st_mode & stat.S_IXUSR, exe)
        # `wb pane` (#2002), with the panel and splash it reuses outside `agy-plugin/`: the
        # copy runs it on its own, every import of `pane.ts` there
        self.assertTrue((copy_agy / "pane.ts").is_file())
        for shared in ("opencode-plugin/spans.ts", "opencode-plugin/pane-view.ts", "mod/hooks/splash.ts",
                       "mod/hooks/apprentice.ts", "mod/hooks/tasks.ts", "mod/hooks/modeline.ts"):
            self.assertTrue((copy_root / shared).is_file(), shared)

        # Independent strict transitive import-closure check
        queue = sorted(p for p in (self.repo / "agy-plugin").glob("*.ts"))
        visited: set[str] = set()
        while queue:
            src = queue.pop(0)
            rel = src.relative_to(self.repo).as_posix()
            if rel in visited or not src.is_file():
                continue
            visited.add(rel)
            for spec in _parse_relative_imports_independently(src.read_text()):
                cand = posixpath.normpath(posixpath.join(posixpath.dirname(rel), spec))
                resolved_cands: list[str] = []
                if cand.endswith(".js"):
                    stem = cand[:-3]
                    for t in (f"{stem}.ts", f"{stem}.tsx", f"{stem}.d.ts", cand):
                        if (self.repo / t).is_file():
                            resolved_cands.append(t)
                            break
                    if (self.repo / cand).is_file() and cand not in resolved_cands:
                        resolved_cands.append(cand)
                    if (self.repo / f"{stem}.d.ts").is_file() and f"{stem}.d.ts" not in resolved_cands:
                        resolved_cands.append(f"{stem}.d.ts")
                elif posixpath.splitext(cand)[1] in (".ts", ".tsx", ".d.ts", ".mts", ".cts", ".json"):
                    if (self.repo / cand).is_file():
                        resolved_cands.append(cand)
                else:
                    for t in (f"{cand}.ts", f"{cand}.tsx", f"{cand}.d.ts", f"{cand}.js",
                              f"{cand}/index.ts", f"{cand}/index.d.ts"):
                        if (self.repo / t).is_file():
                            resolved_cands.append(t)
                            break
                for target_rel in resolved_cands:
                    copied_target = copy_root / target_rel
                    self.assertTrue(
                        copied_target.is_file(),
                        f"missing imported file in standalone copy: {target_rel} (imported by {rel} as {spec})",
                    )
                    if target_rel not in visited:
                        queue.append(self.repo / target_rel)

        # Standalone copy passes OpenCode Bun typecheck
        if opencode := shutil.which("opencode"):
            chk = subprocess.run(
                [opencode, "check", "-p", str(copy_agy), "--no-pretty"],
                env={**self.env, "BUN_BE_BUN": "1"},
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(chk.returncode, 0, chk.stderr + chk.stdout)

        # Standalone copy passes `agy plugin validate --strict`
        if agy_bin := shutil.which("agy"):
            val = subprocess.run(
                [agy_bin, "plugin", "validate", "--strict", str(copy_agy)],
                env=self.env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(val.returncode, 0, val.stderr + val.stdout)

        # Off-git fallback also copies cleanly — even when nested inside an ancestor git repo (as CI's TMPDIR under checkout is!)
        for off_git in (self.root_tmp / "offgit", self.repo / ".offgit-nested"):
            shutil.copytree(
                self.repo,
                off_git,
                symlinks=True,
                ignore=shutil.ignore_patterns(".git", ".offgit-nested"),
            )
            try:
                with mock.patch.dict(os.environ, self.env, clear=True):
                    self.assertIsNone(agyplugin.head_tree(off_git))
                    disk_made = agyplugin.make_copy(off_git)
                self.assertIsNotNone(disk_made)
                self.assertTrue((disk_made[0] / "wb-env.sh").is_file())
                self.assertTrue((disk_made[0] / "mcp_config.json").is_file())
                self.assertTrue((disk_made[0].parent / "mod/hooks/core.ts").is_file())
            finally:
                shutil.rmtree(off_git, ignore_errors=True)

    def test_wb_doctor_states_and_refresh_on_head_advance(self):
        # Not installed -> informational only, no BAD
        with mock.patch.dict(os.environ, self.env, clear=True):
            lines_uninstalled = agyplugin.doctor_lines()
        self.assertTrue(all(good is None for good, _ in lines_uninstalled))

        # Install -> doctor reports ok (and wb doctor does not fail on absent Claude Code skill link)
        res_setup = self._run_wb("setup", "--agy", "--no-service")
        self.assertEqual(res_setup.returncode, 0, res_setup.stderr + res_setup.stdout)

        with mock.patch.dict(os.environ, self.env, clear=True):
            lines_ok = agyplugin.doctor_lines()
        self.assertTrue(any(good is True and "agy plugin:" in said for good, said in lines_ok), lines_ok)
        self.assertFalse(any(good is False for good, _ in lines_ok), lines_ok)
        self.assertFalse(any("older than" in said for _, said in lines_ok), lines_ok)

        doc_ok = self._run_wb("doctor")
        self.assertIn("ok  agy plugin:", doc_ok.stdout)
        self.assertNotIn("BAD /workbench isn't in", doc_ok.stdout)

        # Advance clone HEAD in agy-plugin/ -> doctor reports stale / behind HEAD
        rule = self.repo / "agy-plugin/rules/workbench.md"
        rule.write_text(rule.read_text() + "\n")
        _git(self.repo, "add", "agy-plugin/rules/workbench.md")
        _git(self.repo, "commit", "-q", "--no-gpg-sign", "-m", "advance agy-plugin")

        with mock.patch.dict(os.environ, self.env, clear=True):
            lines_stale = agyplugin.doctor_lines()
        self.assertTrue(any(good is None and "behind this clone's HEAD" in said for good, said in lines_stale), lines_stale)
        doc_stale = self._run_wb("doctor")
        self.assertIn("behind this clone's HEAD", doc_stale.stdout)

        # Refresh updates copy back to current
        with mock.patch.dict(os.environ, self.env, clear=True):
            refreshed = agyplugin.refresh(self.repo)
            self.assertTrue(refreshed)
            lines_after = agyplugin.doctor_lines()
        self.assertFalse(any("behind this clone's HEAD" in said for _, said in lines_after), lines_after)

        # `wb update` skips Claude steps when only agy is loaded and refreshes the copy on pull
        origin = self.root_tmp / "origin.git"
        subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(origin)], check=True, stdin=subprocess.DEVNULL)
        _git(self.repo, "remote", "add", "origin", str(origin))
        _git(self.repo, "push", "-q", "-u", "origin", "main")
        pusher = self.root_tmp / "pusher"
        subprocess.run(["git", "clone", "-q", "-b", "main", str(origin), str(pusher)], check=True, stdin=subprocess.DEVNULL)
        _git(pusher, "config", "user.name", "Workbench Test")
        _git(pusher, "config", "user.email", "test@workbench.invalid")
        p_rule = pusher / "agy-plugin/rules/workbench.md"
        p_rule.write_text(p_rule.read_text() + " ")
        _git(pusher, "add", "agy-plugin/rules/workbench.md")
        _git(pusher, "commit", "-q", "--no-gpg-sign", "-m", "upstream agy change")
        _git(pusher, "push", "-q", "origin", "main")
        new_head = _git(pusher, "rev-parse", "HEAD").strip()

        res_up = self._run_wb("update")
        self.assertEqual(res_up.returncode, 0, res_up.stderr + res_up.stdout)
        self.assertIn("updated clone", res_up.stdout)
        with mock.patch.dict(os.environ, self.env, clear=True):
            info = agyplugin.copy_info((self.home / ".gemini/config/plugins/workbench").resolve())
            self.assertIsNotNone(info)
            self.assertEqual(info["commit"], new_head)

        # Missing pinned wb binary -> doctor reports BAD (False)
        (self.repo / "bin/wb").unlink()
        with mock.patch.dict(os.environ, self.env, clear=True):
            lines_broken = agyplugin.doctor_lines()
        self.assertTrue(any(good is False and "missing or not executable" in said for good, said in lines_broken), lines_broken)
        doc_broken = subprocess.run(
            [sys.executable, str(ROOT / "bin/wb"), "doctor"],
            capture_output=True,
            text=True,
            env=self.env,
            cwd=str(ROOT),
            stdin=subprocess.DEVNULL,
            timeout=60,
        )
        self.assertEqual(doc_broken.returncode, 1)
        self.assertIn("BAD agy plugin:", doc_broken.stdout)

    def test_wb_doctor_says_when_agy_sandbox_hides_config(self):
        """Inside `agy --sandbox`, ~/.config is hidden: doctor says so in one line, rather than reading
        no routes.json and no commands.json as a broken install (#2039)."""
        self.wb_home.mkdir(parents=True, exist_ok=True)  # an initialized wb: $WB_HOME exists, ~/.config doesn't
        # an installed agy setup has ~/.gemini, visible inside --sandbox, while ~/.config is hidden;
        # the sandbox hides the OPENCODE_CONFIG a task's layer names too
        (self.home / ".gemini" / "config" / "plugins" / "workbench").mkdir(parents=True)
        sandboxed = {"ANTIGRAVITY_AGENT": "1", "OPENCODE_CONFIG": "",
                     "OPENCODE_CONFIG_CONTENT": "", "OPENCODE_MODELS_PATH": ""}
        seen = self._run_wb("doctor", extra_env=sandboxed)
        self.assertIn("~/.config/workbench isn't visible here (agy --sandbox hides ~/.config "
                      "from sandboxed commands): run wb doctor outside the sandbox", seen.stdout)
        # outside the sandbox the line is not there
        plain = self._run_wb("doctor")
        self.assertNotIn("isn't visible here", plain.stdout)

    def test_agent_isolation_wb_task_noop_and_driver_env(self):
        # All ANTIGRAVITY_* variables are stripped by runner.DRIVER_ENV
        for var in store.ANTIGRAVITY_ENV:
            self.assertIn(var, runner.DRIVER_ENV)

        # Hooks under WB_TASK=t1 return {} and create neither agy-modes.json nor agy-jobs.json
        task_env = {
            **self.env,
            "WB_TASK": "t1",
            "ANTIGRAVITY_AGENT": "1",
            "ANTIGRAVITY_CONVERSATION_ID": "conv-agent-iso",
        }
        run_bin = str(self.repo / "agy-plugin/bin/run")
        for event, payload in (
            ("SessionStart", {"conversationId": "conv-agent-iso", "cwd": str(self.repo)}),
            ("PreInvocation", {"conversationId": "conv-agent-iso", "lastUserInput": "/workbench", "stepIdx": 0}),
            ("Stop", {"conversationId": "conv-agent-iso", "terminationReason": "NO_TOOL_CALL"}),
        ):
            r = subprocess.run(
                [run_bin, "hook", event],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                env=task_env,
                timeout=30,
            )
            self.assertEqual(r.returncode, 0, f"{event}: {r.stderr}")
            self.assertEqual(json.loads(r.stdout), {}, f"{event} stdout={r.stdout!r}")
        self.assertFalse((self.wb_home / "agy-modes.json").exists())
        self.assertFalse((self.wb_home / "agy-jobs.json").exists())

    # the process before wb in a `wb pane` test: `_WB_PANE_UNSET` (unit separated) names the marks
    # unset (an empty var marks too), `_WB_PANE_SET` (KEY=VAL, unit separated) the shell's own;
    # then wb's argv. An empty list has one empty word, skipped here
    _PANE_BOOT = ("import os, sys\n"
                  "sep = chr(31)\n"
                  "for k in filter(None, os.environ.pop('_WB_PANE_UNSET').split(sep)):\n"
                  "    os.environ.pop(k, None)\n"
                  "for kv in filter(None, os.environ.pop('_WB_PANE_SET').split(sep)):\n"
                  "    k, _, v = kv.partition('=')\n"
                  "    os.environ[k] = v\n"
                  "os.execv(os.environ.pop('_WB_PANE_BOOT'),\n"
                  "         os.environ.pop('_WB_PANE_ARGV').split(sep))\n")
    # this run's own marks: this run is a task on OpenCode (`WB_TASK`, `OPENCODE_SESSION_ID`), in
    # the lane (`AGENT`, `AI_AGENT`), and every agent mark and agy mark there is closes `wb pane`'s
    _MARKS = ("WB_TASK", "WB_DRIVER", "WB_HEADLESS", "WB_SCHEDULE", "AI_AGENT", "AGENT", "CLAUDECODE",
              "CLAUDE_CODE_SESSION_ID", "OPENCODE_SESSION_ID", *store.ANTIGRAVITY_ENV)

    def _pane_wb(self, *args: str, **marks: str) -> subprocess.CompletedProcess[str]:
        """`wb pane` as the user's own terminal runs it (`args` its flags): this run's own marks
        unset, and `marks` the shell's — a model's, agy's, an agent's. Nothing of wb's is put back
        (no `WB_PANE`: a model could set it to pass every gate of wb's, store.caller_kind)."""
        sep = "\x1f"
        env = dict(marks)
        return self._run_wb(
            "-c", self._PANE_BOOT, extra_env={
                "WB_BIN": str(self.repo / "bin" / "wb"),  # where the launcher finds its tree, as bin/wb's does
                "_WB_PANE_BOOT": str(self.repo / "bin" / "wb"),
                "_WB_PANE_ARGV": sep.join(["wb", "pane", *args]),
                "_WB_PANE_UNSET": sep.join(self._MARKS),
                "_WB_PANE_SET": sep.join(f"{k}={v}" for k, v in env.items()),
            }, argv=[sys.executable])

    def test_wb_pane_refuses_a_model_shell_and_an_agent_and_a_terminal_it_lacks(self):
        # `wb pane` draws the web app's #token=… link: a model's shell never gets it (#1707)
        for marks in ({"ANTIGRAVITY_CLI_ALIAS": "agy", "ANTIGRAVITY_CONVERSATION_ID": "conv-1"},
                      {"ANTIGRAVITY_AGENT": "1"},
                      {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "s-1"}):
            r = self._pane_wb("--once", **marks)
            self.assertEqual(r.returncode, 2, r.stderr + r.stdout)
            self.assertIn("wb pane is for the user's own terminal", r.stderr)
            self.assertNotIn("#token", r.stdout + r.stderr)
        # a task's, whichever shell read it: `agent` outranks every mark
        r = self._pane_wb("--once", WB_TASK="t1")
        self.assertEqual(r.returncode, 2, r.stderr + r.stdout)
        self.assertIn("not from an agent's shell", r.stderr)
        # a terminal's pane still needs a terminal, unless it is `--once`
        r = self._pane_wb()  # stdout is a pipe
        self.assertEqual(r.returncode, 2, r.stderr + r.stdout)
        self.assertIn("needs a terminal", r.stderr)

    def test_wb_pane_once_prints_the_tasks_page_without_a_terminal(self):
        spec = {"name": "pane-task", "driver": "agy", "cwd": str(self.repo), "repo": str(self.repo),
                "created_at": 1_700_000_000}
        status = {"phase": "running", "updated_at": 1_700_000_060, "last": "Writing the pane"}
        (self.wb_home / "tasks" / "pane-task").mkdir(parents=True)
        store.write_json(self.wb_home / "tasks" / "pane-task" / "task.json", spec)
        store.write_json(self.wb_home / "tasks" / "pane-task" / "status.json", status)
        # the user's plain terminal (`{}`: no mark of a host's), `--once` so no terminal is needed:
        # the active task's rows, the modeline, and no line past the pane's width
        r = self._pane_wb("--once", "--cols", "48", "--rows", "24")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        lines = r.stdout.rstrip("\n").split("\n")
        self.assertEqual(len(lines), 24)
        for line in lines:
            self.assertLessEqual(len(re.sub(r"\x1b\[[0-9;]*m", "", line)), 48)
        self.assertIn("[•_•] Workbench", r.stdout)
        self.assertNotIn("Claude's", r.stdout)
        self.assertIn("pane-task", r.stdout)

    def test_uninstall_ignores_non_slug_skill_names_in_installed_json(self):
        res_setup = self._run_wb("setup", "--agy", "--no-service")
        self.assertEqual(res_setup.returncode, 0, res_setup.stderr + res_setup.stdout)

        outside = self.home / ".gemini/config/outside-marked"
        outside.mkdir(parents=True, exist_ok=True)
        (outside / ".workbench-skill.json").write_text(json.dumps({"managed_by": "workbench"}))
        (outside / "SKILL.md").write_text("---\nname: outside\ndescription: x\n---\n")

        with mock.patch.dict(os.environ, self.env, clear=True):
            inst = agyplugin.read_installed()
            self.assertIsNotNone(inst)
            inst["skills"] = [*inst.get("skills", []), "../outside-marked", "bad/name", ""]
            store.write_json(agyplugin.installed_path(), inst)

        res_un = self._run_wb("setup", "--agy", "--uninstall")
        self.assertEqual(res_un.returncode, 0, res_un.stderr + res_un.stdout)
        self.assertTrue(outside.is_dir(), "traversal entry in installed.json must never be touched")
        self.assertTrue((outside / "SKILL.md").is_file())

    def test_command_skills_and_flow_slash_skills_install_and_uninstall(self):
        flows_dir = self.root_tmp / "flows"
        flows_dir.mkdir(parents=True)
        (flows_dir / "audit-flow.json").write_text(json.dumps({
            "v": 1,
            "name": "audit-flow",
            "description": "Audit recent changes",
            "command": "audit-pr",
            "params": {"target": "list"},
            "stages": [
                {"id": "check", "card": "judge", "schema": "triage", "items": "{params.target}",
                 "flow": "barrier", "prompt": "Audit: {item}"},
                {"id": "claude", "final": True, "from": "check"},
            ],
        }), encoding="utf-8")
        (flows_dir / "user-conflict-flow.json").write_text(json.dumps({
            "v": 1,
            "name": "user-conflict-flow",
            "description": "Collides with user skill",
            "command": "my-custom",
            "params": {"target": "list"},
            "stages": [
                {"id": "check", "card": "judge", "schema": "triage", "items": "{params.target}",
                 "flow": "barrier", "prompt": "Audit: {item}"},
                {"id": "claude", "final": True, "from": "check"},
            ],
        }), encoding="utf-8")

        skills = self.home / ".gemini/config/skills"
        user_custom = skills / "my-custom"
        user_custom.mkdir(parents=True)
        user_bytes = b"---\nname: my-custom\ndescription: user owns this\n---\nkeep me untouched\n"
        (user_custom / "SKILL.md").write_bytes(user_bytes)

        extra_env = {"WB_FLOWS": str(flows_dir)}
        res = self._run_wb("setup", "--agy", "--no-service", extra_env=extra_env)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)

        # Command skills have disable-model-invocation: true and tell the driver to follow [workbench]
        for name in agyplugin.MANAGED_SKILLS:
            text = (skills / name / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn("disable-model-invocation: true", text, name)
            if name != "workbench":
                self.assertIn("Follow the `[workbench]`", text, name)
        self.assertIn("Do not run `wb stop --all` again", (skills / "workbench-quit/SKILL.md").read_text())
        self.assertIn("Do not run `wb takeover --all` again", (skills / "workbench-quit-and-hand-back/SKILL.md").read_text())
        self.assertIn("run `wb update` via `run_command`", (skills / "workbench-update/SKILL.md").read_text())
        self.assertIn("Do not run `wb status` again", (skills / "workbench-status/SKILL.md").read_text())

        # Valid flow slash skill rendered with marker; conflicting user skill preserved untouched
        flow_skill = skills / "audit-pr"
        self.assertTrue((flow_skill / "SKILL.md").is_file())
        flow_md = (flow_skill / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("disable-model-invocation: true", flow_md)
        self.assertIn("wb run start --flow audit-flow", flow_md)
        self.assertIn("mcp_workbench_wb_run", flow_md)
        marker = json.loads((flow_skill / agyplugin.SKILL_MARKER).read_text())
        self.assertEqual(marker["managed_by"], "workbench")
        self.assertEqual(marker["flow"], "audit-flow")

        self.assertEqual((user_custom / "SKILL.md").read_bytes(), user_bytes)
        self.assertFalse((user_custom / agyplugin.SKILL_MARKER).exists())

        inst = json.loads((self.home / ".local/share/workbench/agy-plugin/installed.json").read_text())
        self.assertIn("audit-pr", inst["skills"])
        self.assertNotIn("my-custom", inst["skills"])

        # Uninstall cleans up rendered flow skill too while preserving conflicting user skill
        res_un = self._run_wb("setup", "--agy", "--uninstall", extra_env=extra_env)
        self.assertEqual(res_un.returncode, 0, res_un.stderr + res_un.stdout)
        self.assertFalse(flow_skill.exists())
        self.assertEqual((user_custom / "SKILL.md").read_bytes(), user_bytes)

    def test_statusline_settings_byte_preserving_edit_backup_ownership_and_malformed_refusal(self):
        settings_dir = self.home / ".gemini/antigravity-cli"
        settings_dir.mkdir(parents=True, exist_ok=True)
        settings_path = settings_dir / "settings.json"
        bak_path = settings_dir / "settings.json.bak"

        # 1. Existing multi-key settings.json with unusual spacing, 4-space indent, and \u2022 escape
        original_bytes = (
            b'{\n'
            b'    "a":  [1, 2,   3],\n'
            b'    "label": "hi \\u2022 there"\n'
            b'}\n'
        )
        settings_path.write_bytes(original_bytes)
        settings_path.chmod(0o600)

        res1 = self._run_wb("setup", "--agy", "--no-service")
        self.assertEqual(res1.returncode, 0, res1.stderr + res1.stdout)
        self.assertIn("statusLine configured", res1.stdout)

        # First-time backup created with exact original bytes and 0600 mode preserved on both files
        self.assertEqual(bak_path.read_bytes(), original_bytes)
        self.assertEqual(settings_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(bak_path.stat().st_mode & 0o777, 0o600)
        after1_bytes = settings_path.read_bytes()
        self.assertIn(b'    "a":  [1, 2,   3],\n    "label": "hi \\u2022 there"', after1_bytes)
        doc1 = json.loads(after1_bytes.decode("utf-8"))
        self.assertEqual(doc1["a"], [1, 2, 3])
        self.assertEqual(doc1["label"], "hi \u2022 there")
        self.assertEqual(doc1["statusLine"]["stack_with_default"], True)
        expected_cmd = str(self.home / ".gemini/config/plugins/workbench/bin/statusline")
        self.assertEqual(doc1["statusLine"]["command"], expected_cmd)

        inst = json.loads((self.home / ".local/share/workbench/agy-plugin/installed.json").read_text())
        self.assertEqual(inst["status_line"], doc1["statusLine"])

        # Modify settings.json after install (add key) and re-run setup -> .bak must NOT be overwritten
        modified_bytes = after1_bytes.replace(b'"a":  [1, 2,   3],', b'"a":  [1, 2,   9],')
        settings_path.write_bytes(modified_bytes)
        res2 = self._run_wb("setup", "--agy", "--no-service")
        self.assertEqual(res2.returncode, 0, res2.stderr + res2.stdout)
        self.assertEqual(bak_path.read_bytes(), original_bytes)

        # Restore original modified-free after1 (still 0600), then uninstall -> restores original_bytes & 0600!
        settings_path.write_bytes(after1_bytes)
        settings_path.chmod(0o600)
        res_un1 = self._run_wb("setup", "--agy", "--uninstall")
        self.assertEqual(res_un1.returncode, 0, res_un1.stderr + res_un1.stdout)
        self.assertEqual(settings_path.read_bytes(), original_bytes)
        self.assertEqual(settings_path.stat().st_mode & 0o777, 0o600)

        # 2. Existing user statusLine is left untouched byte-for-byte on both install and uninstall
        user_owned = (
            b'{\n'
            b'  "theme": "dark",\n'
            b'  "statusLine": {"type": "command", "command": "/usr/local/bin/my-status"}\n'
            b'}\n'
        )
        bak_path.unlink()
        settings_path.write_bytes(user_owned)
        res_user = self._run_wb("setup", "--agy", "--no-service")
        self.assertEqual(res_user.returncode, 0, res_user.stderr + res_user.stdout)
        self.assertIn("kept existing statusLine", res_user.stdout)
        self.assertEqual(settings_path.read_bytes(), user_owned)
        self.assertFalse(bak_path.exists())
        inst_user = json.loads((self.home / ".local/share/workbench/agy-plugin/installed.json").read_text())
        self.assertIsNone(inst_user["status_line"])

        res_user_un = self._run_wb("setup", "--agy", "--uninstall")
        self.assertEqual(res_user_un.returncode, 0, res_user_un.stderr + res_user_un.stdout)
        self.assertEqual(settings_path.read_bytes(), user_owned)

        # 3. Install sets Workbench's statusLine (0600 on fresh file); user replaces it -> uninstall keeps user's
        settings_path.unlink()
        res_fresh = self._run_wb("setup", "--agy", "--no-service")
        self.assertEqual(res_fresh.returncode, 0, res_fresh.stderr + res_fresh.stdout)
        self.assertEqual(settings_path.stat().st_mode & 0o777, 0o600)
        custom_after = b'{\n  "statusLine": {"type": "command", "command": "/home/me/custom-sl"}\n}\n'
        settings_path.write_bytes(custom_after)
        res_keep = self._run_wb("setup", "--agy", "--uninstall")
        self.assertEqual(res_keep.returncode, 0, res_keep.stderr + res_keep.stdout)
        self.assertEqual(settings_path.read_bytes(), custom_after)

        # 4. Malformed settings.json (invalid JSON, non-object JSON, symlink) is refused by name, never overwritten
        for bad_name, bad_setup in (
            ("invalid json", lambda: settings_path.write_bytes(b"{not valid json")),
            ("json array", lambda: settings_path.write_bytes(b"[1, 2, 3]\n")),
            ("symlink", lambda: settings_path.symlink_to(self.home / "elsewhere.json")),
        ):
            if settings_path.exists() or settings_path.is_symlink():
                settings_path.unlink()
            bad_setup()
            before = os.readlink(settings_path) if settings_path.is_symlink() else settings_path.read_bytes()
            with mock.patch.dict(os.environ, self.env, clear=True):
                with self.assertRaises(RuntimeError, msg=bad_name) as ctx:
                    agyplugin.install(self.repo)
            self.assertIn(str(settings_path), str(ctx.exception))
            after = os.readlink(settings_path) if settings_path.is_symlink() else settings_path.read_bytes()
            self.assertEqual(before, after, bad_name)

            # uninstall also refuses malformed settings.json by name without overwriting
            res_bad_un = self._run_wb("setup", "--agy", "--uninstall")
            self.assertNotEqual(res_bad_un.returncode, 0, bad_name)
            self.assertIn(str(settings_path), res_bad_un.stderr + res_bad_un.stdout)
            after_un = os.readlink(settings_path) if settings_path.is_symlink() else settings_path.read_bytes()
            self.assertEqual(before, after_un, bad_name)

        if settings_path.exists() or settings_path.is_symlink():
            settings_path.unlink()

        # 5. Missing/non-executable bin/statusline in installed copy is reported BAD by doctor_lines
        res_clean = self._run_wb("setup", "--agy", "--no-service")
        self.assertEqual(res_clean.returncode, 0, res_clean.stderr + res_clean.stdout)
        sl_in_copy = (self.home / ".gemini/config/plugins/workbench").resolve() / "bin" / "statusline"
        sl_in_copy.chmod(0o644)
        with mock.patch.dict(os.environ, self.env, clear=True):
            doc_bad = agyplugin.doctor_lines()
        self.assertTrue(any(good is False and "statusline" in said for good, said in doc_bad), doc_bad)
        sl_in_copy.chmod(0o755)


# A PID namespace of this machine's own (`agy --sandbox`, `unshare --pid`, #2017): a host pid is
# no process there, and wb read every live host task, beat and claim as gone. The tests run wb in a
# real one (a lane or macOS that denies `unshare --user --pid` skips those, and the unit test
# below proves the rules in-process where `unshare` is refused).
PIDNS_SNIPPET = """
import json, os, sys
sys.path.insert(0, sys.argv[1])
from unittest import mock
from workbench import chat, cli, models, store
host = int(os.environ["HOST_PID"])
beat = store.beat_path(host, "agy")
try:
    beat_bytes = beat.read_bytes()  # the `before` repro below unlinks it: this puts it back
except OSError:
    beat_bytes = None
out = {"pid": os.getpid(), "pidns": store.pidns(), "host_pidns": os.environ.get("HOST_PIDNS")}
out["heartbeats"] = [hb["pid"] for hb in store.heartbeats("agy") if hb["pid"] == host]
lst = chat.listener()
out["listener"] = {"session": lst.get("session"), "pid": lst.get("pid")} if lst else None
if os.environ.get("PIDNS_BEFORE"):
    with mock.patch.object(store, "other_pidns", lambda rec: False):  # the code before #2017
        out["before"] = {"alive": models._alive(host),
                         "heartbeats": [hb["pid"] for hb in store.heartbeats("agy") if hb["pid"] == host],
                         "driver": store.driver_state("agy-s1", {"tool": "agy", "pid": host,
                                                                 "pidns": os.environ.get("HOST_PIDNS")})}
    if beat_bytes is not None:
        beat.write_bytes(beat_bytes)
out["driver"] = store.driver_state("agy-s1", {"tool": "agy", "pid": host,
                                              "pidns": os.environ.get("HOST_PIDNS")})
out["alive"] = cli.runner_alive(store.Task("t1"))
cli.reap(store.Task("t1"))
out["phase"] = store.Task("t1").status.get("phase")
print(json.dumps(out))
"""


class TestPidNamespace(unittest.TestCase):
    """Issue #2017: wb in a PID namespace of this machine's (`agy --sandbox`, `unshare --pid`),
    sharing `$WB_HOME` with the host, whose pids it can't signal: a live host runner, driver beat
    or listener claim is no more gone there than another machine's is (#849), while one whose
    lock stopped beating is reaped as any other."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=_scratch_base())
        self.home = Path(self.tmp.name) / "wb-home"
        self.env = mock.patch.dict(os.environ, {**os.environ, "WB_HOME": str(self.home),
                                                "CLAUDE_CODE_SESSION_ID": "", "CLAUDE_PID": "",
                                                "OPENCODE_SESSION_ID": ""})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(self.tmp.cleanup)
        self.host_ns = store.pidns()
        self.sleep = subprocess.Popen(["sleep", "300"])
        self.addCleanup(self.sleep.wait)
        self.addCleanup(self.sleep.kill)
        self.pid = self.sleep.pid
        self.mount_proc = True

    def _reason(self) -> str | None:
        """Why a real unshare can't be had here, or None when it can: no pidns at all (macOS),
        no `unshare`, or one unpermitted (user namespaces off, a seccomp filter, a lane that
        refuses nested `--user`/`--pid`). `--mount-proc` is tried, never required: `os.kill` is
        scoped to the caller's namespace whatever `/proc` shows, so a host pid is no process of a
        plain child's too (only `models._started` would read the host's `/proc`, and no beat here
        carries a `start`). Where the mount is denied (`EPERM`, a lane's no_new_privs) the plain
        namespace still reproduces the bug and proves the fix."""
        if self.host_ns is None:
            return "no PID namespace to read (no procfs ns link)"
        if not shutil.which("unshare"):
            return "unshare isn't on PATH"
        base = ["unshare", "--user", "--map-current-user", "--pid", "--fork"]
        r = subprocess.run([*base, "--mount-proc", "true"], capture_output=True, timeout=30)
        self.mount_proc = r.returncode == 0
        if not self.mount_proc:
            r = subprocess.run([*base, "true"], capture_output=True, timeout=30)
        if r.returncode == 0:
            return None
        return f"unshare refused: {r.stderr.decode(errors='replace').strip()[:200]}"

    def _sandboxed(self, home: Path, before: bool = False) -> dict:
        """PIDNS_SNIPPET inside a real PID namespace, over ``home`` (task t1, its `agy` session
        `agy-s1`, the host's pid and namespace in the environment), with `before` for the
        reproduction on the code that read every host pid as gone: what it read."""
        argv = ["unshare", "--user", "--map-current-user", "--pid", "--fork",
                *(["--mount-proc"] if self.mount_proc else []),
                sys.executable, "-I", "-c", PIDNS_SNIPPET, str(ROOT)]
        env = {**os.environ, "WB_HOME": str(home), "HOST_PID": str(self.pid),
               "HOST_PIDNS": self.host_ns or "", **({"PIDNS_BEFORE": "1"} if before else {})}
        r = subprocess.run(argv, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL,
                           env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout.strip().splitlines()[-1])

    def _foreign_ns(self) -> str:
        """A PID namespace name other than this process's own, to read a record written here as
        another namespace's would be, without `unshare` (the unit tests run where it is denied)."""
        return next(ns for ns in ("pid:[0]", "pid:[1]") if ns != self.host_ns and ns != store.pidns())

    def _task(self, updated: float, home: Path | None = None) -> store.Task:
        """A running task of this machine as its runner leaves it: a live host pid, a status write
        ``updated`` seconds old, a fresh lock, a fresh `agy` beat listing its session, and the
        chat's listener claim on it, under ``home`` (this test's WB_HOME by default)."""
        if updated < cli.REAP_GRACE:
            raise ValueError("a reap waits REAP_GRACE: an aged fixture is one past it")
        if home is not None:
            os.environ["WB_HOME"] = str(home)
            self.addCleanup(os.environ.__setitem__, "WB_HOME", str(self.home))
        t = store.Task("t1")
        t.dir.mkdir(parents=True)
        store.write_json(t.dir / "task.json",
                         {"name": "t1", "session": "agy-s1", "repo": str(ROOT), "model": "m",
                          "spec": "do it", "created": time.time(),
                          "driver": {"tool": "agy", "machine": store.machine(), "pid": self.pid,
                                     "pidns": self.host_ns}})
        t.set_status(phase="running", round=1, pid=self.pid, machine=store.machine(), host=store.host(),
                     pidns=self.host_ns, boot=store.boot_id(), beat=runner.BEAT_SECS)
        old = time.time() - updated
        # as the runner last wrote it ``updated`` seconds ago (a reap's REAP_GRACE reads the field,
        # never the file's mtime): write it with that `updated_at` and mtime
        st = dict(t.status, updated_at=old)
        store.write_json(t.dir / "status.json", st)
        os.utime(t.dir / "status.json", (old, old))
        lock = runner.lock_file(t.name, "runner")
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text(str(self.pid))
        store.write_json(store.beat_path(self.pid, "agy"),
                         {"tool": "agy", "pid": self.pid, "machine": store.machine(), "pidns": self.host_ns,
                          "ts": time.time(), "sessions": {"agy-s1": {"model": "m"}}})
        store.write_json(chat.chat_dir() / "listener.json",
                         {"session": "agy-s1", "tool": "agy", "driver": "agy", "cwd": str(ROOT),
                          "pid": self.pid, "start": None, "machine": store.machine(),
                          "pidns": self.host_ns, "busy": False, "since": time.time()})
        return t

    def test_a_live_host_task_beat_and_listener_are_not_reaped_from_another_pid_namespace(self):
        if why := self._reason():
            self.skipTest(why)
        t = self._task(updated=cli.REAP_GRACE + 15)  # past REAP_GRACE: only its pid can save it
        seen = self._sandboxed(self.home, before=True)
        # what the code before #2017 made of this live host state, in the same namespace, on the
        # reproduction's false evidence: the runner "dead", the beat "gone", the claim unread
        self.assertFalse(seen["before"]["alive"], "the host pid isn't in this namespace")
        self.assertEqual(seen["before"]["heartbeats"], [], "and its beat read as an exited server's")
        self.assertEqual(seen["before"]["driver"], "gone", "its agy host read as gone")
        self.assertNotEqual(seen["pidns"], seen["host_pidns"])
        self.assertTrue(seen["pidns"], "a child namespace of this machine's own")
        self.assertNotEqual(seen["pid"], int(seen["pidns"][5:-1]), "a child namespace's own pid")
        self.assertEqual(seen["phase"], "running", "a live host runner is never reaped here (#2017)")
        self.assertEqual(seen["heartbeats"], [self.pid], "a host beat isn't this namespace's to remove")
        self.assertTrue(store.beat_path(self.pid, "agy").exists(), "the live beat's file is kept")
        self.assertEqual(seen["driver"], "live", "a host agy isn't gone to another namespace's wb")
        self.assertEqual(seen["listener"], {"session": "agy-s1", "pid": self.pid},
                         "the host's listener claim listens here too")

    def test_a_foreign_namespace_task_whose_lock_stopped_beating_is_reaped_across_pidns(self):
        if why := self._reason():
            self.skipTest(why)
        t = self._task(updated=cli.REAP_GRACE + 5)
        old = time.time() - cli.BEAT_DEAD - 60
        for p in (runner.lock_file(t.name, "runner"), t.dir / "status.json"):
            os.utime(p, (old, old))
        with mock.patch.object(store, "pidns", return_value=self._foreign_ns()):
            # the record is another namespace's here: its pid says nothing, its lock must beat
            self.assertTrue(store.elsewhere(t.status), "its pid's namespace is another's")
            self.assertFalse(cli.runner_alive(t),
                             "its lock hasn't beaten in BEAT_DEAD: it is dead here too")
            self.assertTrue(cli.reap(t), "and reaped, as any other dead runner's")
        self.assertEqual(store.Task(t.name).status.get("phase"), "failed")
        # in the real namespace too, a stale beat is reaped there the same way: its own WB_HOME,
        # the host's t1 above already failed
        home = Path(self.tmp.name) / "wb-home-2"
        self._task(updated=cli.REAP_GRACE + 5, home=home)
        for p in (home / "locks" / "t1.runner.lock", home / "tasks" / "t1" / "status.json"):
            os.utime(p, (old, old))
        seen = self._sandboxed(home)
        self.assertFalse(seen["alive"], "its lock hasn't beaten in BEAT_DEAD: it is dead here too")
        self.assertEqual(seen["phase"], "failed", "a foreign namespace's stale runner is reaped")

    def test_a_foreign_pidns_keeps_a_live_beat_task_and_listener_where_unshare_is_denied(self):
        """The unit half of #2017, for a lane (or macOS CI) that denies nested `unshare --user`:
        with this process's namespace read as another's, a live host task, beat and listener
        claim are no more gone here than in the real namespace above — the beat file is kept and
        reads live, the runner is never reaped, and the claim listens (until both beat and claim go stale)."""
        if self.host_ns is None:
            self.host_ns = "pid:[host]"
        t = self._task(updated=cli.REAP_GRACE + 15)
        with mock.patch.object(store, "pidns", return_value=self._foreign_ns()), \
                mock.patch.object(cli.models, "_alive", return_value=False):
            beats = store.heartbeats("agy")
            self.assertEqual([hb["pid"] for hb in beats], [self.pid],
                             "a beat another namespace wrote isn't removed by this one")
            self.assertTrue(store.beat_path(self.pid, "agy").exists(), "its file is kept")
            self.assertEqual(store.driver_state("agy-s1", t.spec["driver"]), "live",
                             "a host agy isn't gone to another namespace's wb")
            self.assertTrue(cli.runner_alive(t), "its lock beats: not dead here")
            self.assertFalse(cli.reap(t), "and not reaped (#2017)")
            lst = chat.listener()
            self.assertEqual((lst or {}).get("session"), "agy-s1", "the host's claim listens here too")
            # once the beat is gone/stale and listener.json is older than HEARTBEAT_FRESH,
            # _server_listens stops claiming the crashed server listens, and _driver_server says
            # unknown (never gone, since only the host namespace can judge its pid)
            store.beat_path(self.pid, "agy").unlink()
            self.assertEqual(store.driver_state("agy-s1", t.spec["driver"]), "unknown")
            stale = time.time() - store.HEARTBEAT_FRESH - 30
            os.utime(chat.chat_dir() / "listener.json", (stale, stale))
            self.assertIsNone(chat.listener(), "a stale foreign-pidns server claim with no beat stops listening")
        self.assertEqual(store.Task(t.name).status.get("phase"), "running")

    def test_thread_register_stamps_pidns_and_live_host_preserves_foreign_pidns(self):
        """Issue #2040: a thread's host pid can't be judged from another PID namespace of this
        machine's, as another machine's can't: `chat.thread_register` stamps the host's `pidns`
        (so `chat.live_host` keeps a foreign host live and wb never runs its conversation again),
        omitted where there is none (macOS), and `store.other_pidns` reads a thread's row."""
        host_ns = self.host_ns or "pid:[host]"
        foreign = self._foreign_ns()
        with mock.patch.object(store, "pidns", return_value=host_ns):
            self.assertEqual(chat.thread_register("agy", "conv-pidns-1", self.pid, cwd=str(self.home)),
                             ("agy:conv-pidns-1", "open"))
        self.assertEqual(chat.thread_record("agy:conv-pidns-1")["pidns"], host_ns)
        with mock.patch.object(store, "pidns", return_value=None):
            chat.thread_register("agy", "conv-pidns-2", self.pid, cwd=str(self.home))
        self.assertNotIn("pidns", chat.thread_record("agy:conv-pidns-2"), "no namespace to read (macOS)")
        with mock.patch.object(store, "pidns", return_value=host_ns):
            chat.thread_register("agy", "conv-pidns-3", self.pid, cwd=str(self.home))
        rec = {**chat.thread_record("agy:conv-pidns-3"), "dispatch": "hermes", "headless": True}
        with mock.patch.object(store, "pidns", return_value=foreign), \
                mock.patch.object(chat, "_alive", return_value=False):
            self.assertTrue(store.other_pidns(rec), "its pidns is reachable now that the row carries it")
            self.assertTrue(chat.live_host(rec), "a foreign namespace's host is never gone here")
            self.assertFalse(chat.dispatched(rec), "so wb runs no turn over it (it isn't unhosted)")
        with mock.patch.object(store, "pidns", return_value=host_ns), \
                mock.patch.object(chat, "_alive", return_value=False):
            self.assertFalse(chat.live_host(rec), "in its own namespace, a dead pid is a dead host")
            self.assertTrue(chat.dispatched(rec), "and wb runs it again")
        # a terminal went: wb's `dispatch` row drops the host's pidns (both from the row and from the fold)
        chat._handed_back(rec, store.now() + 1)
        self.assertNotIn("pidns", chat.thread_record("agy:conv-pidns-3"), "HOST_FIELDS drops it on fold too")

    def test_a_visible_task_of_this_namespace_is_never_reaped_by_a_foreign_pidns_alone(self):
        """A guard on what the unsharing tests above prove, for a sandbox that denies `unshare`
        (skipping them): the fixture's `pidns` is this machine's own, so it is no another
        namespace's record, and `store.elsewhere` names none (its machine is this one's)."""
        t = self._task(updated=cli.REAP_GRACE)
        self.assertFalse(store.other_pidns(t.status), "its own namespace's record")
        self.assertIsNone(store.elsewhere(t.status))
        self.assertFalse(store.other_pidns({"machine": store.machine(), "host": store.host()}))

    def test_elsewhere_names_the_pidns_only_when_it_is_another_and_both_are_known(self):
        """store.pidns reads this process's namespace (None where procfs has none), and
        store.elsewhere names another namespace of this machine's as a place (#2017), this one's
        or an unknown one as none, as another machine's is named by its host (#849)."""
        try:
            self.assertEqual(store.pidns(), os.readlink("/proc/self/ns/pid"))
        except OSError:  # macOS: no ns link at all
            self.assertIsNone(store.pidns())
        with mock.patch.object(store, "pidns", lambda: "pid:[1]"):
            self.assertTrue(store.other_pidns({"pidns": "pid:[2]"}))
            self.assertFalse(store.other_pidns({"pidns": "pid:[1]"}))
            self.assertFalse(store.other_pidns({"pidns": ""}))
            self.assertFalse(store.other_pidns({"pidns": None}))
            self.assertFalse(store.other_pidns({}))  # a record from before #2017
            self.assertEqual(store.elsewhere({"pidns": "pid:[2]", "machine": store.machine()}),
                             store.machine(), "the place, `host` when a record has one")
            self.assertEqual(store.elsewhere({"pidns": "pid:[2]", "machine": store.machine(),
                                              "host": "box1"}), "box1")
            self.assertIsNone(store.elsewhere({"pidns": "pid:[1]", "machine": store.machine()}))
        with mock.patch.object(store, "pidns", lambda: None):  # macOS: no namespace to compare
            self.assertFalse(store.other_pidns({"pidns": "pid:[2]"}))
            self.assertIsNone(store.elsewhere({"pidns": "pid:[2]", "machine": store.machine()}))
        with mock.patch.object(store, "pidns", lambda: "pid:[1]"), \
                mock.patch.object(store, "machine", lambda: "another-box"):
            self.assertEqual(store.elsewhere({"pidns": "pid:[2]", "machine": "this-box", "host": "box2"}),
                             "box2", "another machine's is named by its host, its namespace aside")

    def test_claude_pidns_owner_is_not_gone_and_adopt_refuses_across_pidns(self):
        """A Claude Code task whose `claude_pid` isn't a process in this namespace, while
        `claude_pidns` is another namespace's, isn't `_owner_gone` and `wb adopt` refuses it
        naming `'in another PID namespace'` (#2017)."""
        import io
        from contextlib import redirect_stderr
        host_ns = self.host_ns or "pid:[host]"
        foreign = "pid:[0]" if host_ns != "pid:[0]" else "pid:[1]"
        t = store.Task("t-claude")
        t.dir.mkdir(parents=True)
        store.write_json(t.dir / "task.json", {
            "name": "t-claude", "session": "claude-s1", "repo": str(ROOT), "model": "m",
            "spec": "do it", "created": time.time(),
            "claude_pid": 99999999, "claude_start": "12345",
            "claude_machine": store.machine(), "claude_pidns": host_ns,
        })
        t.set_status(phase="review", round=1, machine=store.machine())
        err = io.StringIO()
        adopter = self.pid
        with mock.patch.object(store, "pidns", return_value=foreign), \
                mock.patch.object(cli.models, "_alive", side_effect=lambda p, *a: p == adopter), \
                mock.patch.object(sys, "argv", ["wb", "adopt", "t-claude", "--pid", str(adopter), "--session", "claude-s2"]), \
                redirect_stderr(err):
            self.assertFalse(cli._owner_gone(t.spec))
            with self.assertRaises(SystemExit) as ctx:
                cli.main()
        self.assertNotEqual(ctx.exception.code, 0)
        self.assertIn("in another PID namespace", err.getvalue())

    def test_foreign_pidns_run_beats_on_drive_lock_and_reaps_when_stale(self):
        """A workflow run whose `status.json` carries another PID namespace's `pidns` stays live
        while `locks/<run>.drive.lock` beats and is reaped once it stops beating past
        `BEAT_DEAD` (#2017)."""
        from workbench import runs
        host_ns = self.host_ns or "pid:[host]"
        foreign = "pid:[0]" if host_ns != "pid:[0]" else "pid:[1]"
        r = runs.Run("r1")
        r.dir.mkdir(parents=True)
        store.write_json(r.dir / "run.json", {"name": "r1", "repo": str(ROOT), "flow": "f", "stages": []})
        now = time.time()
        store.write_json(r.dir / "status.json", {
            "phase": "running", "pid": self.pid, "start": "1",
            "machine": store.machine(), "pidns": host_ns, "updated_at": now - 30,
        })
        lock = store.task_lock("r1", "drive")
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text(str(self.pid))
        with mock.patch.object(store, "pidns", return_value=foreign), \
                mock.patch.object(runs.models, "_alive", return_value=False):
            self.assertTrue(runs.driver_alive(r))
            self.assertFalse(runs.reap(r))
            self.assertEqual(runs.Run("r1").status.get("phase"), "running")
            stale = now - cli.BEAT_DEAD - 60
            os.utime(lock, (stale, stale))
            os.utime(r.dir / "status.json", (stale, stale))
            self.assertFalse(runs.driver_alive(runs.Run("r1")))
            self.assertTrue(runs.reap(runs.Run("r1"), quiet=True))
            self.assertEqual(runs.Run("r1").status.get("phase"), "stopped")

    def test_gpu_lease_holders_preserve_foreign_pidns_entries(self):
        """#2038: a gpu.json entry is another PID namespace's when its `pidns` says so, and is no
        more dead here than another machine's holder is: its pid only means nothing here, so its
        `hold` file's flock says whether its holder lives, a sandbox that exited without releasing
        being dead at once. The lease writes its own namespace's, holds its `hold` while its entry
        stands, and never takes an entry whose pid collides with its own for its own."""
        import select
        host_ns = self.host_ns or "pid:[host]"
        foreign = self._foreign_ns()
        lease = models.GpuLease(None, "t-pidns")
        with mock.patch.object(store, "pidns", return_value=host_ns):
            self.assertEqual(lease._entry()["pidns"], host_ns, "the lease's own PID namespace")
        with mock.patch.object(store, "pidns", return_value=None):  # macOS: no namespace to record
            self.assertNotIn("pidns", lease._entry())
        # The lease never takes an entry another namespace wrote, even at its own pid, for its own
        with mock.patch.object(store, "pidns", return_value=foreign):
            self.assertEqual(lease._entry()["pidns"], foreign, "written in the foreign one")
            self.assertTrue(lease._is_me(lease.me, lease._entry()), "its own, in its own namespace")
        with mock.patch.object(store, "pidns", return_value=host_ns), \
                mock.patch.object(models, "lease_shared", return_value=True), \
                mock.patch.object(models, "LEASE_MODE", 0o660):
            self.assertFalse(lease._is_me(lease.me, {**lease._entry(), "pidns": foreign}),
                             "written in the foreign one, its pid here is another holder's")
        path = models.lease_dir() / "gpu.json"
        me_pid = int(lease.me)
        hold = models._hold_name("gpu", foreign, "4343")
        models.lease_dir().mkdir(parents=True, exist_ok=True)
        (models.lease_dir() / hold).write_bytes(b"")
        parts = lambda pid, ns, task, **kw: {"model": None, "task": task, "pidns": ns, **kw}  # noqa: E731
        store.write_json(path, {lease.me: parts(me_pid, foreign, "t-ours", hold=hold),  # colliding pid, foreign pidns
                                "4242": parts(4242, host_ns, "t-host-2"),
                                "4343": parts(4343, foreign, "t-foreign-dead", hold=hold)})
        judged = lambda: sorted(h["task"] for h in models.holders().values())  # noqa: E731
        # Read as the host's: another namespace's entries are judged by their hold's flock, never
        # by a pid of ours, even one whose pid collides with lease.me; this namespace's dead one
        # (4242) is dropped, and so is an empty hold no live holder flocked (level 72398)
        with mock.patch.object(store, "pidns", return_value=host_ns), \
                mock.patch.object(models, "_alive", side_effect=lambda p, *a: p == me_pid):
            self.assertEqual(judged(), [], "no hold flocked here, and dead pids dropped")
            # a live sandbox holds its hold LOCK_EX: kept here, and lease._leave pops none of it
            child = subprocess.Popen([sys.executable, "-I", "-c",
                                      "import fcntl, os, sys\n"
                                      "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CLOEXEC)\n"
                                      "fcntl.flock(fd, fcntl.LOCK_EX)\n"
                                      "sys.stdout.write('held\\n')\n"
                                      "sys.stdout.flush()\n"
                                      "sys.stdin.buffer.read()\n",
                                      str(models.lease_dir() / hold)],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            self.addCleanup(child.stdout.close)
            self.addCleanup(child.wait)
            self.addCleanup(child.kill)
            self.assertEqual(select.select([child.stdout], [], [], 60)[0], [child.stdout],
                             "the child flocked its hold")
            self.assertTrue(child.stdout.readline())
            self.assertEqual(judged(), ["t-foreign-dead", "t-ours"],
                             "held exclusively across namespaces, live here")
            lease.fh = os.fdopen(models._lease_fd(models.lease_dir() / "gpu.lock"), "r+")
            lease._leave()
            self.assertEqual(sorted(store.read_json(path)), sorted([lease.me, "4343"]),
                             "leaving pops no live foreign namespace's entry, even at lease.me, "
                             "while pruning dead host 4242")
            child.stdin.close()
            child.wait(timeout=60)
            self.assertEqual(judged(), [], "its holder exited: dead at once, its entry kept by no pid")
        # Restore 4242 for the foreign-namespace read: in foreign, 4242 (host_ns) is dead by its
        # pid alone and 4343 (foreign) is dead too, its hold still unlocked
        store.write_json(path, {lease.me: parts(me_pid, foreign, "t-ours"),
                                "4242": parts(4242, host_ns, "t-host-2"),
                                "4343": parts(4343, foreign, "t-foreign-dead", hold=hold)})
        self.assertTrue((models.lease_dir() / hold).exists(), "an unlocked hold file is left in place")
        with mock.patch.object(store, "pidns", return_value=foreign), \
                mock.patch.object(models, "_alive", return_value=False):
            self.assertEqual(judged(), [], "every pid of ours is no process here, no hold flocked")
        # An entry with no hold at all (another wb's, from before #2038) is dead as a missing one
        store.write_json(path, {"4343": parts(4343, foreign, "t-foreign-dead")})
        with mock.patch.object(store, "pidns", return_value=host_ns), \
                mock.patch.object(models, "_alive", return_value=False):
            self.assertEqual(models.holders(), {}, "a foreign entry with no hold is dead")
        store.write_json(path, {lease.me: parts(me_pid, foreign, "t-ours")})
        with mock.patch.object(store, "pidns", return_value=None), \
                mock.patch.object(models, "_alive", side_effect=lambda p, *a: p == me_pid):  # macOS: no namespace to compare
            self.assertEqual(judged(), ["t-ours"], "every entry read by its pid, as before")
        # A dead foreign waiter, the oldest of all, is no place in the queue: a local waiter is first
        local = models.GpuLease(None, "t-pidns-local")
        store.write_json(path, {"4343": parts(4343, foreign, "t-stale-wait", hold=hold, waiting=True,
                                              since=1.0),
                                local.me: parts(int(local.me), host_ns, "t-local", waiting=True,
                                                since=100.0)})
        with mock.patch.object(store, "pidns", return_value=host_ns):
            self.assertTrue(local._first(), "a dead foreign waiter doesn't hold the queue")
        # No own entry here, as in _admit before it writes one: `me` alone is not an entry
        store.write_json(path, {str(me_pid + 1): parts(me_pid + 1, host_ns, "t-early", waiting=True,
                                                       since=1.0)})
        with mock.patch.object(store, "pidns", return_value=host_ns), \
                mock.patch.object(models, "_alive", return_value=True):
            self.assertTrue(local._first(), "a lease with no entry here is first, by no other's ordering")
        path.unlink(missing_ok=True)
        # The lease's own hold: LOCK_EX from before its entry stands, its entry carries it, and both
        # go on leaving (level 72398)
        if store.pidns() is None:
            self.skipTest("no PID namespace to hold a lease file in (macOS)")
        with models.GpuLease(None, "t-hold-life") as g:
            self.assertTrue(g.hold_name, "a lease of a PID namespace's holds a file")
            self.assertTrue(g.hold_name.startswith("gpu.hold."), "in the pool's names")
            self.assertEqual(store.read_json(g.home / "gpu.json")[g.me]["hold"], g.hold_name,
                             "its entry names the file it holds")
            try:
                fd = os.open(g.home / g.hold_name, os.O_RDONLY | os.O_CLOEXEC)
            except OSError:
                self.fail("the lease's hold file is created")
            try:
                with self.assertRaises(BlockingIOError, msg="LOCK_EX for the lease's life"):
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            finally:
                os.close(fd)
            held_file = g.home / g.hold_name
        self.assertNotIn(g.me, store.read_json(g.home / "gpu.json"), "its entry is gone on exit")
        self.assertFalse(held_file.exists(), "and its hold file unlinked")


class TestNoNodeRuntime(unittest.TestCase):
    """#2019: `node` cannot run `cli.ts` (extensionless imports, parameter properties), so it is not
    a TS runtime: setup and doctor reject a node-only `PATH`, and a runtime-less PreToolUse hook denies."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=_scratch_base())
        self.root_tmp = Path(self.tmp.name)
        self.home = self.root_tmp / "home"
        self.home.mkdir()
        self.wb_home = self.root_tmp / "wb-home"
        self.repo = _make_clone_repo(self.root_tmp / "clone")
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "WB_HOME": str(self.wb_home),
            "XDG_CONFIG_HOME": str(self.home / ".config"),
            "XDG_DATA_HOME": str(self.home / ".local/share"),
            "CLAUDE_CONFIG_DIR": str(self.home / ".claude"),
        }
        self.node_bin = self.root_tmp / "node-only-bin"
        self.node_bin.mkdir()
        self._shim(self.node_bin / "node", 0)

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def _shim(path: Path, status: int) -> None:
        path.write_text(f"#!/bin/sh\nexit {status}\n")
        path.chmod(0o755)

    @staticmethod
    def _symlink_tools(dest: Path, *tools: str) -> None:
        for tool in tools:
            if real := shutil.which(tool):
                (dest / tool).symlink_to(real)

    def _runtime_shim(self, marker: Path | None = None) -> Path:
        """An `opencode`-named executable forwarding to the real runtime, in a dir of its own (#2019 review)."""
        real = shutil.which("bun") or shutil.which("opencode")
        self.assertIsNotNone(real, "the install needs a real TS runtime; none on PATH")
        rt_bin = self.root_tmp / "rt-bin"
        rt_bin.mkdir(exist_ok=True)
        # Require bin/run itself to have exported BUN_BE_BUN=1 for an `opencode`-named runtime.
        real_dir = os.path.dirname(real)
        touch = f": > {shlex.quote(str(marker))}\n" if marker is not None else ""
        (rt_bin / "opencode").write_text(
            "#!/bin/sh\n"
            '[ "${BUN_BE_BUN:-}" = "1" ] || { echo "missing BUN_BE_BUN=1" >&2; exit 98; }\n'
            f"{touch}"
            f'PATH="{real_dir}:$PATH" exec "{real}" "$@"\n'
        )
        (rt_bin / "opencode").chmod(0o755)
        return rt_bin / "opencode"

    def test_setup_and_doctor_reject_node_only_path(self):
        # The install shells out to `bin/run`, which needs a real runtime; find one before narrowing PATH.
        runtime = self._runtime_shim()

        with mock.patch.dict(os.environ, {**self.env, "PATH": str(self.node_bin)}, clear=True):
            self.assertIsNone(agyplugin._ts_runtime())
            with self.assertRaises(RuntimeError) as ctx:
                agyplugin.preflight(self.repo)
            self.assertIn("bun or opencode", str(ctx.exception))
            self.assertNotIn("node", str(ctx.exception).lower().replace("opencode", ""))

            # Installed with a real runtime on PATH: the copy pins its absolute path, not a lookup.
            with mock.patch.dict(os.environ, {"PATH": f"{runtime.parent}:{self.node_bin}"}):
                agyplugin.install(self.repo)
            copy_agy = (self.home / ".gemini/config/plugins/workbench").resolve()
            env_sh = (copy_agy / "wb-env.sh").read_text()
            self.assertIn(f"WB_AGY_RUNTIME={shlex.quote(str(runtime))}", env_sh)
            mcp_env = json.loads((copy_agy / "mcp_config.json").read_text())["mcpServers"]["wb"]["env"]
            self.assertEqual(mcp_env["WB_AGY_RUNTIME"], str(runtime))
            inst = agyplugin.read_installed()
            self.assertEqual(inst["runtime"], str(runtime))

            # Only `node` left on PATH, the pinned runtime still on disk: the copy is healthy.
            with mock.patch.dict(os.environ, {"PATH": str(self.node_bin)}):
                lines = agyplugin.doctor_lines()
        self.assertTrue(any(good is True for good, _ in lines), lines)
        self.assertFalse(any(good is False for good, _ in lines), lines)

        # The pinned runtime gone (even with `node` still on PATH): doctor names it BAD.
        runtime.unlink()
        with mock.patch.dict(os.environ, {**self.env, "PATH": str(self.node_bin)}, clear=True):
            lines = agyplugin.doctor_lines()
        self.assertTrue(any(good is False and "pinned TS runtime" in said and str(runtime) in said
                            for good, said in lines), lines)

    def test_bin_run_uses_the_pinned_runtime_with_an_empty_path(self):
        # #2019 review: agy's hooks run outside an interactive shell, with no PATH at all, and a
        # runtime only `wb-env.sh` knows must still run cli.ts rather than deny every tool.
        marker = self.root_tmp / "cli-ran"
        runtime = self._runtime_shim(marker=marker)
        with mock.patch.dict(os.environ, {**self.env, "PATH": f"{runtime.parent}:{self.node_bin}"}, clear=True):
            agyplugin.install(self.repo)
        marker.unlink(missing_ok=True)
        copy = self.home / ".gemini/config/plugins/workbench"
        env = {k: v for k, v in self.env.items() if k not in ("PATH", "WB_AGY_RUNTIME")}
        env["PATH"] = ""
        payload = '{"tool_name":"read_file","tool_input":{"Path":"/tmp/ok.txt"}}'

        def run() -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["/bin/sh", str(copy / "bin/run"), "hook", "PreToolUse"],
                input=payload,
                capture_output=True,
                text=True,
                env=env,
                cwd=str(self.root_tmp),
                timeout=30,
            )

        ok = run()
        self.assertTrue(marker.exists(), "the pinned runtime must run cli.ts, not the deny fallback")
        self.assertEqual(ok.returncode, 0, ok.stderr + ok.stdout)
        self.assertEqual(json.loads(ok.stdout or "{}"), {}, ok.stdout)

        runtime.unlink()
        deny = run()
        self.assertEqual(deny.returncode, 0, deny.stderr + deny.stdout)
        body = json.loads(deny.stdout)
        self.assertEqual(body.get("decision"), "deny", deny.stdout)
        self.assertIn("bun or opencode", body.get("reason", ""))

    def test_bin_scripts_handle_empty_path_and_pretool_fast_loads_pinned_wb_env(self):
        # #2036: agy runs these from hooks and the status line with no PATH at all, and the paths
        # pretool-fast scans for are only in wb-env.sh, which that environment doesn't carry.
        marker = self.root_tmp / "cli-ran"
        runtime = self._runtime_shim(marker=marker)
        # the pinned wb: `agyplugin.options` pins the clone's own `bin/wb`, so that is where the
        # fake goes. It records its call and returns at once (a real `bin/wb wait` waits unbounded)
        wb_marker = self.root_tmp / "wb-called"
        wb_script = self.repo / "bin" / "wb"
        wb_script.write_text(
            "#!/bin/sh\n"
            f": > {shlex.quote(str(wb_marker))}\n"
            "exit 0\n"
        )
        wb_script.chmod(0o755)
        # a name no literal glob of pretool-fast's matches (not under this task's `.../tasks/<task>/
        # worktree/`, which `*/tasks/*` and `*worktree*` do): only wb-env.sh's pinned $WB_ROUTES
        # forwards it. Pinned without existing: `agyplugin.options` never reads the file.
        custom_routes = "/opt/my-wb-cfg/r.cfg"
        install_env = {**self.env, "PATH": f"{runtime.parent}:{self.node_bin}", "WB_ROUTES": custom_routes}
        with mock.patch.dict(os.environ, install_env, clear=True):
            agyplugin.install(self.repo)
        env_sh = (self.home / ".gemini/config/plugins/workbench/wb-env.sh").resolve().read_text()
        self.assertIn(f"WB_BIN={shlex.quote(str(wb_script))}", env_sh)
        self.assertIn(f"WB_ROUTES={shlex.quote(custom_routes)}", env_sh)
        copy = self.home / ".gemini/config/plugins/workbench"
        # a hook's own environment: no pinned paths and no PATH, and not this run's task marks,
        # which would silence the status line (as an inherited ANTIGRAVITY_* reads as agy's)
        env = {k: v for k, v in self.env.items()
               if k not in ("PATH", "WB_HOME", "WB_ROUTES", "WB_BIN", "WB_AGY_RUNTIME",
                            "WB_TASK", "WB_HEADLESS", "WB_SCHEDULE")}
        env["PATH"] = ""

        def run(script: str, payload: str, *args: str) -> subprocess.CompletedProcess[str]:
            marker.unlink(missing_ok=True)
            return subprocess.run(
                [str(copy / "bin" / script), *args],
                input=payload,
                capture_output=True,
                text=True,
                env=env,
                cwd=str(self.root_tmp),
                timeout=30,
            )

        def forwarded(payload: str) -> subprocess.CompletedProcess[str]:
            r = run("pretool-fast", payload, "PreToolUse")
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
            self.assertTrue(marker.exists(), f"not forwarded: {payload}")
            return r

        r = run("pretool-fast", '{"tool_name":"read_file","tool_input":{"Path":"/tmp/benign.txt"}}',
                "PreToolUse")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertEqual(r.stdout, "")
        self.assertFalse(marker.exists(), "a read with no guarded path is not forwarded")
        # the pinned $WB_ROUTES path: pretool-fast's own globs don't match it, so only wb-env.sh's
        # pinned value forwards it, and cli.ts is there to rule on it rather than bin/run's deny
        self.assertNotIn("no bun or opencode", forwarded(
            json.dumps({"tool_name": "edit_file", "tool_input": {"Path": custom_routes}})).stdout)

        (self.wb_home / "agy-modes.json").parent.mkdir(parents=True, exist_ok=True)
        (self.wb_home / "agy-modes.json").write_text('{"modes":{"conv-on":{"on":true}}}\n')
        r = run("statusline", '{"conversation_id":"conv-off"}')
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertEqual(r.stdout, "")
        self.assertFalse(marker.exists(), "an inactive conversation draws no status line")
        r = run("statusline", '{"conversation_id":"conv-on"}')
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertTrue(marker.exists(), "an active conversation's status line is cli.ts's")

        marker.unlink(missing_ok=True)
        waiter = self.wb_home / "agy-waiters" / "conv-wait.json"
        r = subprocess.run(
            [str(copy / "bin/wb-agy-wait"), "--timeout", "0"],
            capture_output=True,
            text=True,
            # the fake wb returns at once (a real `wb wait --timeout 0` waits unbounded)
            env={**env, "ANTIGRAVITY_CONVERSATION_ID": "conv-wait"},
            cwd=str(self.root_tmp),
            stdin=subprocess.DEVNULL,
            timeout=30,
        )
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertTrue(wb_marker.exists(), "the pinned wb binary is the one wb-agy-wait runs")
        self.assertFalse(waiter.exists(), "its waiter marker is cleared once wb wait returns")

    def test_bin_run_denies_pretooluse_and_rejects_node_only_path(self):
        run_bin = ROOT / "agy-plugin/bin/run"
        called = self.root_tmp / "node-called"
        self._shim(self.node_bin / "node", 99)
        (self.node_bin / "node").write_text(f"#!/bin/sh\n: > '{called}'\nexit 99\n")
        # The launcher needs these before the runtime lookup; nothing else is on this PATH.
        self._symlink_tools(self.node_bin, "dirname", "readlink")
        env = {**self.env, "PATH": str(self.node_bin)}

        def run(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["/bin/sh", str(run_bin), *args],
                capture_output=True,
                text=True,
                env=env,
                cwd=str(self.root_tmp),
                stdin=subprocess.DEVNULL,
                timeout=30,
            )

        deny = run("hook", "PreToolUse")
        self.assertEqual(deny.returncode, 0, deny.stderr + deny.stdout)
        self.assertFalse(called.exists(), "node must never be invoked")
        body = json.loads(deny.stdout)
        self.assertEqual(body.get("decision"), "deny")
        self.assertIn("bun or opencode", body.get("reason", ""))

        for event in ("PreInvocation", "Stop", "SessionStart", "PostToolUse"):
            quiet = run("hook", event)
            self.assertEqual(quiet.returncode, 0, event)
            self.assertFalse(called.exists(), event)
            self.assertEqual(json.loads(quiet.stdout), {}, event)

        other = run("mcp")
        self.assertEqual(other.returncode, 1, other.stderr + other.stdout)
        self.assertFalse(called.exists(), "node must never be invoked")
        self.assertIn("no bun or opencode found on PATH", other.stderr)


class TestPruneCopiesLiveCwd(unittest.TestCase):
    """#2016: an update pruned the snapshot an open `agy` session and its stdio MCP server sat in; a
    copy directory some live process's `/proc/*/cwd` still points into is kept until it exits."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=_scratch_base())
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        self.env = mock.patch.dict(os.environ, {**os.environ, "HOME": str(self.home),
                                                "WB_HOME": str(Path(self.tmp.name) / "wb-home"),
                                                "XDG_DATA_HOME": str(self.home / ".local/share")})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(self.tmp.cleanup)

    def _copies(self) -> tuple[Path, Path, Path]:
        """Three valid copies under `copies_dir()`, as `make_copy` leaves them."""
        made = []
        for name in ("copy_a", "copy_b", "copy_c"):
            d = agyplugin.copies_dir() / name
            (d / "agy-plugin").mkdir(parents=True)
            (d / agyplugin.COPY_NOTE).write_text(json.dumps({"key": name}))
            (d / "agy-plugin" / "package.json").write_text(json.dumps({"name": agyplugin.PACKAGE}))
            self.assertIsNotNone(agyplugin.copy_info(d / "agy-plugin"))
            made.append(d)
        return made[0], made[1], made[2]

    @unittest.skipUnless(Path("/proc/self/cwd").exists(), "needs procfs")
    @unittest.skipUnless(shutil.which("sleep"), "needs sleep")
    def test_a_live_process_cwd_in_a_copy_keeps_it_until_it_exits(self):
        copy_a, copy_b, copy_c = self._copies()
        proc = subprocess.Popen(["sleep", "60"], cwd=str(copy_a / "agy-plugin"))
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)

        agyplugin._prune_copies({copy_c})
        self.assertTrue(copy_c.is_dir(), "the copy in keep")
        self.assertTrue(copy_a.is_dir(), "kept while the sleep's /proc/<pid>/cwd is inside it")
        self.assertFalse(copy_b.exists(), "unreferenced copies still pruned")

        proc.terminate()
        proc.wait(timeout=30)
        agyplugin._prune_copies({copy_c})
        self.assertFalse(copy_a.exists(), "pruned once no /proc/*/cwd points into it")
        self.assertTrue(copy_c.is_dir())

    def test_proc_cwds_is_empty_without_a_proc_root(self):
        self.assertEqual(agyplugin._proc_cwds(Path("/nonexistent-proc")), [])

    def test_proc_cwds_reads_pids_and_skips_deleted_or_unreadable_links(self):
        # The logic is exercised even where /proc is absent (macOS): a fake procfs with one pid
        # whose cwd holds a `(deleted)` suffix (a pruned copy) and one with no readable cwd.
        root = Path(self.tmp.name) / "proc"
        real = Path(self.tmp.name) / "real"
        real.mkdir()
        (root / "4241").mkdir(parents=True)
        (root / "4242").mkdir()
        (root / "4243").mkdir()
        os.symlink(str(real), root / "4241" / "cwd")
        os.symlink(f"{real} (deleted)", root / "4242" / "cwd")
        (root / "not-a-pid").mkdir()
        self.assertEqual(agyplugin._proc_cwds(root), [real.resolve()])

    def test_lsof_cwds_keep_an_open_copy_on_macos(self):
        # #2016: macOS has no procfs; `lsof -a -d cwd -Fn` names each cwd, and a pid whose cwd it
        # could not read (`readlink: Permission denied`) is skipped, not fatal.
        copy_a, copy_b, copy_c = self._copies()
        out = (f"p101\nn/usr/bin\np202\nn{copy_a / 'agy-plugin'}\n"
               "p303\nn/proc/303/cwd (readlink: Permission denied)\n")

        expected = [Path("/usr/bin").resolve(), (copy_a / "agy-plugin").resolve()]
        self.assertEqual(agyplugin._lsof_cwds(lambda: out), expected)
        fake_cp = subprocess.CompletedProcess(["lsof", "-a", "-d", "cwd", "-Fn"], 1, stdout=out, stderr="")
        with mock.patch.object(sys, "platform", "darwin"), \
                mock.patch.object(agyplugin.subprocess, "run", return_value=fake_cp) as m_run:
            self.assertEqual(agyplugin._proc_cwds(Path("/nonexistent-proc")), expected)
            self.assertEqual(m_run.call_args[0][0], ["lsof", "-a", "-d", "cwd", "-Fn"])
            self.assertIs(m_run.call_args[1].get("check"), False)
        # `lsof` prints an unreadable cwd as `n<something> (readlink: …)`: never a path of its own.
        self.assertEqual(agyplugin._lsof_cwds(
            lambda: "p404\nn/proc/404/cwd (readlink: Permission denied)\nfcwd\nn/also/deleted (deleted)\n"),
            [])
        with mock.patch.object(agyplugin, "_proc_cwds", return_value=agyplugin._lsof_cwds(lambda: out)):
            agyplugin._prune_copies({copy_c})
        self.assertTrue(copy_a.is_dir(), "the copy the lsof entry's cwd sits in")
        self.assertTrue(copy_c.is_dir(), "the copy in keep")
        self.assertFalse(copy_b.exists(), "unreferenced copies still pruned")

    def test_lsof_cwds_is_empty_when_lsof_fails(self):
        def missing() -> str:
            raise FileNotFoundError("lsof")
        self.assertEqual(agyplugin._lsof_cwds(missing), [])
        with mock.patch.object(sys, "platform", "darwin"):
            self.assertEqual(agyplugin._proc_cwds(Path("/nonexistent-proc"), missing), [])

        def slow() -> str:
            raise subprocess.TimeoutExpired("lsof", 5)
        self.assertEqual(agyplugin._lsof_cwds(slow), [])

    def test_a_nested_cwd_protects_its_top_copy_directory(self):
        copy_a, copy_b, copy_c = self._copies()
        with mock.patch.object(agyplugin, "_proc_cwds",
                               return_value=[copy_a / "agy-plugin" / "bin", copy_b, Path("/tmp")]):
            agyplugin._prune_copies({copy_c})
        self.assertTrue(copy_a.is_dir(), "a cwd in a subdirectory protects the whole copy")
        self.assertTrue(copy_b.is_dir(), "a cwd on a copy directory itself protects it")
        self.assertTrue(copy_c.is_dir())


if __name__ == "__main__":
    unittest.main()
