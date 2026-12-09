"""Tests for Antigravity CLI (`agy`) host setup, ownership guard, import closure, doctor/refresh, and isolation (#1979)."""

from __future__ import annotations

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
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from workbench import agyplugin, cli, runner, store  # noqa: E402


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
            **os.environ,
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


if __name__ == "__main__":
    unittest.main()
