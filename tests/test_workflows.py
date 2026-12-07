#!/usr/bin/env python3
"""Holds the merge gate to what ARCHITECTURE.md (*Shipping to main*) says it is.

Plain text checks (no YAML library): every action pinned to a commit, every
workflow with its own permissions, `check` never path-filtered and required by
main's ruleset, the plugin without a version (so installs track main), and
owner-merge.yml approving only the owner's pull requests without ever running
their code.
"""
import json
import os
import re
import subprocess
import shutil
import signal
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
# scripts/suite.sh's wait -n -p; macOS's bash is 3.2 (the nightly ran this file there until 2026-12-05)
_bash_51 = bool(shutil.which("bash")) and subprocess.run(
    ["bash", "-c", "((BASH_VERSINFO[0] * 100 + BASH_VERSINFO[1] >= 501))"]).returncode == 0
WORKFLOWS = ROOT / ".github" / "workflows"
RULESET = ROOT / ".github" / "rulesets" / "main.json"
OWNER_ID = "26800291"  # a-schaefers
GITHUB_ACTIONS_APP = 15368


def text(name: str) -> str:
    return (WORKFLOWS / name).read_text()


class Pins(unittest.TestCase):
    def test_every_action_is_pinned_to_a_commit(self):
        for path in sorted(WORKFLOWS.glob("*.yml")):
            for line in path.read_text().splitlines():
                m = re.search(r"\buses:\s*(\S+)(.*)", line)
                if not m or line.lstrip().startswith("#"):
                    continue
                ref = m.group(1)
                with self.subTest(file=path.name, uses=ref):
                    self.assertRegex(ref, r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$", "pin a commit, not a tag")
                    self.assertRegex(m.group(2), r"#\s*v\d", "say which version the commit is")

    def test_every_workflow_sets_its_permissions(self):
        for path in sorted(WORKFLOWS.glob("*.yml")):
            with self.subTest(file=path.name):
                self.assertRegex(path.read_text(), r"(?m)^permissions:")


class NightlyRetry(unittest.TestCase):
    """2026-12-05: a different timing-sensitive test failed each night on a slow runner, and the
    owner prefers green over chasing one-off flakes ("i cant afford you fixing nightly jobs for hours
    every single night"): a failed job runs once more, and a test is fixed when it fails twice."""

    def test_a_nightly_with_a_failed_job_runs_its_failed_jobs_once_more_and_never_in_a_loop(self):
        retry = text("nightly.yml").split("\n  retry-failed:\n", 1)[1]
        self.assertIn("needs: [check, macos, wsl]", retry)
        self.assertIn("github.run_attempt == 1", retry)                       # once: the re-run skips it
        self.assertIn("!cancelled()", retry)                                  # a cancelled run asks nothing
        self.assertIn("contains(needs.*.result, 'failure')", retry)
        self.assertIn("contains(needs.*.result, 'cancelled')", retry)         # a job GitHub never started
        self.assertNotIn("unstarted", text("nightly.yml"))
        self.assertIn("gh workflow run nightly-retry.yml", retry)
        self.assertIn("actions: write", retry)
        again = text("nightly-retry.yml")
        self.assertIn("workflow_dispatch:", again)                            # the event policy's own
        self.assertNotRegex(again.split("\njobs:")[0], r"(?m)^  (workflow_run|repository_dispatch):")
        self.assertIn("case \"$RUN\" in ''|*[!0-9]*)", again)                # a number, or nothing runs
        self.assertIn("RUN: ${{ inputs.run_id }}", again)                     # through env, never the shell's text
        self.assertNotIn("${{ inputs.run_id }}\"", again.split("run: |", 1)[1])
        self.assertIn("/rerun-failed-jobs", again)
        self.assertIn('--jq .status)" = completed ] && break', again)         # after the run has ended


class RequiredCheck(unittest.TestCase):
    def test_check_runs_on_every_pull_request(self):
        on = text("check.yml").split("\njobs:")[0]
        self.assertIn("pull_request:", on)
        self.assertNotRegex(on, r"paths(-ignore)?:", "a required check must report on every pull request")
        self.assertRegex(text("check.yml"), r"(?m)^  check:$")

    def test_ruleset_requires_it_from_github_actions(self):
        rules = {r["type"]: r.get("parameters", {}) for r in json.loads(RULESET.read_text())["rules"]}
        checks = rules["required_status_checks"]["required_status_checks"]
        self.assertIn({"context": "check", "integration_id": GITHUB_ACTIONS_APP}, checks)

    def test_check_is_green_only_when_every_shard_the_mod_the_kernel_and_the_opencode_plugin_are(self):
        # check.yml's suite in six shards (2026-11-21: 28 to 32 minutes in one job): a matrix job
        # reports as `suite (1)`…, so `check` is the one name the ruleset waits for. Skipped
        # passes a required check, so it runs always() and fails unless all four succeeded (the
        # OpenCode plugin's job since #1328)
        gate = job("check.yml", "check")
        self.assertIn("needs: [suite, mod, kernel, opencode-plugin]", gate)
        self.assertIn("if: always()", gate)
        for want in ("${{ needs.suite.result }}", "${{ needs.mod.result }}", "${{ needs.kernel.result }}",
                     "${{ needs.opencode-plugin.result }}", '[ "$SUITE" = success ]', '[ "$MOD" = success ]',
                     '[ "$KERNEL" = success ]', '[ "$PLUGIN" = success ]'):
            self.assertIn(want, gate)
        self.assertNotIn("continue-on-error", text("check.yml"))
        suite = job("check.yml", "suite")
        for want in ("fail-fast: false", "WB_TEST_SHARD: ${{ matrix.shard }}/6",
                     'run: exec scripts/suite.sh "$WB_TEST_SHARD" 4\n'):
            self.assertIn(want, suite)
        self.assertIn("claude plugin validate mod && claude plugin test mod", job("check.yml", "mod"))

    def test_the_kernel_job_rebuilds_against_the_commit(self):
        # #1356: the committed mod/hooks/kernel.js must be what kernel/src builds with the pinned
        # toolchain (its props under OpenCode's Bun, installed first)
        kernel = job("check.yml", "kernel")
        steps = ["scripts/install-opencode.sh", "actions/cache@", "python3 scripts/kernel.py fetch",
                 "python3 scripts/kernel.py check"]
        at = [kernel.find(s) for s in steps]
        self.assertNotIn(-1, at, steps)
        self.assertEqual(at, sorted(at), "in this order: Bun, the cache, fetch, check")
        self.assertIn("hashFiles('kernel/toolchain.json', 'kernel/spago.lock')", kernel)
        self.assertNotIn("paths:", kernel)

    def test_the_web_apps_scripts_are_rebuilt_in_the_gate_and_the_browser_tests_type_checked_before_they_run(self):
        # #1323: app.js, stats.js, settings.js and sw.js are generated from chat_static/src/*.ts
        # and committed; the gate fails when the commit isn't what the pinned TypeScript builds
        kernel = job("check.yml", "kernel")
        steps = ["python3 scripts/web.py build", "git diff --exit-code -- workbench/chat_static",
                 'test -z "$(git status --porcelain -- workbench/chat_static)"']
        at = [kernel.find(s) for s in steps]
        self.assertNotIn(-1, at, steps)
        self.assertEqual(at, sorted(at))
        chat = job("chat.yml", "browsers")
        steps = ['"@types/node@$NODE_TYPES_VERSION"', 'python3 scripts/web.py tests "$RUNNER_TEMP/pw/node_modules"',
                 "node tests/e2e_chat.mts"]
        at = [chat.find(s) for s in steps]
        self.assertNotIn(-1, at, steps)
        self.assertEqual(at, sorted(at), "the types installed, the tests checked, then run")
        for trigger in ("'tests/e2e_*'", "'scripts/web.py'", "'scripts/install-tsc.sh'"):
            self.assertEqual(text("chat.yml").count(trigger), 2, trigger)  # push and pull_request

    def test_the_browser_test_runs_when_a_module_whose_output_the_page_draws_changes(self):
        # #1528 (2026-11-26): e2e_settings drives settings.rows(), the runs strip reads
        # runs.snapshot, e2e_stats runs wb stats and wb top --json, and chat.py serves savings and
        # story; a change to one ran no browser test till a later PR touched chat_static/
        on = text("chat.yml").split("\npermissions:", 1)[0]
        push, pull = on.split("\n  pull_request:", 1)
        for name in ("settings", "runs", "stats", "top", "savings", "story"):
            for trigger in (push, pull):
                self.assertIn(f"- 'workbench/{name}.py'", trigger, name)
        for trigger in (push, pull):
            self.assertIn("- 'mod/types/wire.d.ts'", trigger)

    def test_the_opencode_plugin_job_runs_its_tests_and_types_under_the_pinned_opencodes_bun(self):
        # #1328: the plugin's tests ran only inside the kernel's job, as an afterthought; its own
        # job, as the mod has, runs the commands wb patch upstream names for a plugin patch, and
        # the goldens must hold under OpenCode's Bun as under Claude Code (#1356)
        from workbench import patches
        plugin = job("check.yml", "opencode-plugin")
        steps = ['scripts/install-opencode.sh "$OPENCODE_VERSION" "$OPENCODE_SHA256"',
                 *patches.PLUGIN_TESTS.split(" && ")]
        at = [plugin.find(s) for s in steps]
        self.assertNotIn(-1, at, steps)
        self.assertEqual(at, sorted(at), "in this order: OpenCode, the tests, the types")
        self.assertNotIn("paths:", plugin)
        self.assertNotIn("continue-on-error", plugin)
        self.assertNotIn("opencode test", job("check.yml", "kernel"))

    def test_the_macos_nightly_checks_the_kernel_after_its_tests_and_opencode_yml_runs_the_goldens(self):
        # #1356: the bundle's bytes must not depend on the platform, and BUN_BE_BUN, undocumented,
        # must still hold on the newest OpenCode
        mac = job("nightly.yml", "macos")
        steps = ["actions/cache@", "python3 scripts/kernel.py fetch", "python3 scripts/kernel.py check"]
        at = [mac.find(s) for s in steps]
        self.assertNotIn(-1, at, steps)
        self.assertEqual(at, sorted(at))
        self.assertGreater(at[0], mac.find("python3 -X faulthandler -m unittest -v"), "after the tests")
        self.assertNotIn("matrix", mac)  # one job (2026-12-05)
        self.assertIn("hashFiles('kernel/toolchain.json', 'kernel/spago.lock')", mac)
        oc = job("opencode.yml", "check")
        self.assertIn("BUN_BE_BUN=1 opencode test opencode-plugin/test", oc)
        self.assertLess(oc.find("scripts/install-opencode.sh newest"), oc.find("BUN_BE_BUN=1 opencode test"))


def job(workflow: str, name: str) -> str:
    """One job's lines, up to the next job."""
    m = re.search(rf"(?ms)^  {name}:\n(.*?)(?=^  \S|\Z)", text(workflow).split("\njobs:\n", 1)[1])
    return m.group(1) if m else ""


class ReleaseGates(unittest.TestCase):
    """The 2026-11-19 audit: the macOS job could fail unseen and ran without OpenCode, nothing ran
    WSL, and no release recorded which of the platforms the README names were run."""

    def test_the_nightly_runs_macos_with_opencode_and_a_failure_shows(self):
        mac = job("nightly.yml", "macos")
        self.assertIn("runs-on: macos-latest", mac)
        self.assertNotIn("continue-on-error", mac)
        self.assertIn("scripts/install-opencode.sh", mac)
        pin = lambda t: re.search(r"OPENCODE_VERSION: '([\d.]+)'", t)[1]  # noqa: E731
        self.assertEqual(pin(mac), pin(text("check.yml")))

    def test_the_nightly_runs_wsl2_debian_as_a_user_who_isnt_root(self):
        wsl = job("nightly.yml", "wsl")
        for want in ("runs-on: windows-", "wsl --set-default-version 2", "--distribution Debian",
                     "bash scripts/ci-wsl.sh"):
            self.assertIn(want, wsl)
        self.assertNotIn("continue-on-error", wsl)
        self.assertEqual(re.search(r"OPENCODE_SHA256: '(\w+)'", wsl)[1],
                         re.search(r"OPENCODE_SHA256: '(\w+)'", text("check.yml"))[1])  # Linux x64's
        script = (ROOT / "scripts" / "ci-wsl.sh").read_text()
        for want in ("sudo -u ci", "install-opencode.sh", 'exec scripts/suite.sh "${WB_TEST_SHARD:-1/1}" 4',
                     "exec python3 -X faulthandler -m unittest -v $PLATFORM_TESTS"):
            self.assertIn(want, script)

    def test_the_macos_and_wsl_nightlies_run_only_the_platform_tests_in_one_job_each(self):
        # 2026-12-05: each night a different timing-sensitive test failed on a slow runner, mostly a
        # macOS shard (run 47452329315), and the owner asked for CI stripped down "so that things
        # pass more often": the tests about the OS, one job each, the rest on Linux
        names = text("nightly.yml").split("PLATFORM_TESTS: >-\n", 1)[1].split("\n\n", 1)[0].split()
        self.assertEqual(names[0], "tests.test_portable")
        for name in ("Watch", "GitGuard", "Lane", "Hardware", "RealOpenCode", "RealOpenCodeRun"):
            self.assertIn(f"tests.test_workbench.{name}", names)
        loader = unittest.TestLoader()
        for name in names:  # each one a module or class with tests, not a typo (a _FailedTest)
            with self.subTest(name=name):
                pending, flat = [loader.loadTestsFromName(name)], []
                while pending:
                    t = pending.pop()
                    if isinstance(t, unittest.TestSuite):
                        pending.extend(t)
                    else:
                        flat.append(t)
                self.assertTrue(flat)
                self.assertFalse([t for t in flat if type(t).__name__ == "_FailedTest"], name)
        mac, wsl = job("nightly.yml", "macos"), job("nightly.yml", "wsl")
        for got in (mac, wsl):
            self.assertNotIn("matrix", got)
            self.assertNotIn("WB_TEST_SHARD", got)
        self.assertIn("run: python3 -X faulthandler -m unittest -v $PLATFORM_TESTS\n", mac)
        self.assertIn("PLATFORM_TESTS", wsl.split("WSLENV:")[1].split("\n")[0])
        script = (ROOT / "scripts" / "ci-wsl.sh").read_text()
        self.assertIn("PLATFORM_TESTS", script.split("--preserve-env=")[1].split(" ")[0])

    def test_every_nightly_job_names_each_test_and_fails_a_hang_and_a_deadline_before_its_timeout(self):
        # #950 (the outside review of 1.90.24): the macOS job ran past its 60 minutes and was
        # cancelled on every run, and unittest reports failures only at the end, so ~40 failures
        # and an 18-minute hang went unseen
        self.assertIn("WB_TEST_HANG_SECS:", job("nightly.yml", "macos"))
        for workflow, name in (("nightly.yml", "check"), ("nightly.yml", "wsl"), ("check.yml", "suite"),
                               ("opencode.yml", "check")):
            with self.subTest(workflow=workflow, job=name):
                self.assertIn("WB_TEST_HANG_SECS:", job(workflow, name))
        self.assertIn("WB_TEST_HANG_SECS", job("nightly.yml", "wsl").split("WSLENV:")[1].split("\n")[0])
        self.assertIn("WB_TEST_HANG_SECS", (ROOT / "scripts" / "ci-wsl.sh").read_text())
        # and a deadline, before each job's own timeout cancels it unnamed: suite.sh's, or the
        # process's own on macOS and WSL (tests/__init__.py); into WSL too, where it never reached
        # suite.sh (2026-12-04)
        for workflow, name in (("nightly.yml", "check"), ("nightly.yml", "wsl"), ("nightly.yml", "macos"),
                               ("check.yml", "suite"), ("opencode.yml", "check")):
            with self.subTest(workflow=workflow, job=name):
                got = job(workflow, name)
                secs = int(re.search(r"SUITE_DEADLINE: '(\d+)'", got)[1])
                self.assertLess(secs, int(re.search(r"timeout-minutes: (\d+)", got)[1]) * 60)
        # macOS's and WSL's are the unittest process's own (tests/__init__.py): short of the
        # timeout by the job's setup and the dump
        for name in ("macos", "wsl"):
            with self.subTest(job=name):
                got = job("nightly.yml", name)
                secs = int(re.search(r"SUITE_DEADLINE: '(\d+)'", got)[1])
                self.assertGreaterEqual(int(re.search(r"timeout-minutes: (\d+)", got)[1]) * 60 - secs, 10 * 60)
        self.assertIn("SUITE_DEADLINE", job("nightly.yml", "wsl").split("WSLENV:")[1].split("\n")[0])
        script = (ROOT / "scripts" / "ci-wsl.sh").read_text()
        self.assertIn("SUITE_DEADLINE", script.split("--preserve-env=")[1].split(" ")[0])

    def test_the_nightlys_linux_suite_runs_whole_in_shards_of_four_processes(self):
        # it ran the suite in one process and was cancelled at its 60 minutes in the last two runs
        # before 2.1 (run 45707953076, 2026-11-25); still the whole suite (2026-12-05): its point is
        # the newest Claude Code's mod test
        got = job("nightly.yml", "check")
        for want in ("shard: [1, 2, 3]", "fail-fast: false", "WB_TEST_SHARD: ${{ matrix.shard }}/3"):
            self.assertIn(want, got)
        self.assertIn('run: exec scripts/suite.sh "$WB_TEST_SHARD" 4\n', got)
        self.assertNotIn("python3 -m unittest", got)

    def test_the_newest_opencode_suite_runs_in_shards_and_its_goldens_on_one(self):
        # in one process it outgrew its 60 minutes: five runs in a row cancelled (2026-11-26 to 27)
        oc = job("opencode.yml", "check")
        for want in ("shard: [1, 2, 3]", "fail-fast: false", "WB_TEST_SHARD: ${{ matrix.shard }}/3",
                     'run: exec scripts/suite.sh "$WB_TEST_SHARD" 4\n'):
            self.assertIn(want, oc)
        self.assertNotIn("python3 -m unittest", oc)
        gold = oc.find("BUN_BE_BUN=1 opencode test")
        self.assertIn("if: matrix.shard == 1", oc[oc.rfind("\n      - ", 0, gold):gold])
        # the mod's test once, not once a shard
        self.assertEqual(job("nightly.yml", "check").count("if: matrix.shard == 1\n"), 3)
        self.assertIn("claude plugin validate mod && claude plugin test mod", job("nightly.yml", "check"))

    def test_the_release_checklist_names_each_platform_and_the_nightly(self):
        checklist = (ROOT / "docs" / "release-checklist.md").read_text()
        for want in ("gh workflow run nightly.yml", "`macos`", "`wsl`", "Linux", "Apple silicon",
                     "WSL2", "/mnt/c", "skip is not a pass", "docs/releases/<version>.md"):
            self.assertIn(want, checklist)
        self.assertIn("docs/release-checklist.md", (ROOT / "ARCHITECTURE.md").read_text())

    def test_the_release_checklist_runs_what_the_readme_offers_at_the_tag(self):
        # #422 (the audit of 1.8): the 1.8 tag's README offered audio, and `wb audio` landed after it
        checklist = (ROOT / "docs" / "release-checklist.md").read_text()
        self.assertIn("## What the README offers", checklist)
        self.assertIn("runs at the tagged commit", checklist)
        self.assertIn("--help` exits 0", checklist)

    def test_the_release_checklist_records_the_evidence_against_the_candidate(self):
        # #482 (the audit of 1.8): the by-hand runs that would earn 9/10, each on the exact SHA
        checklist = (ROOT / "docs" / "release-checklist.md").read_text()
        self.assertIn("| Run | Result | SHA | OS, filesystem | Versions | Hardware |", checklist)
        for want in ("--no-sign", "blobless", "LFS", "8,192", "Landlock ABI 9", "https tunnel or proxy",
                     "IPv6-only", "real phones", "Python 3.11", "1.7 state directory", "Metal",
                     "mounted Windows volume", "AMD", "NVIDIA", "shared Ollama", "never a gate"):
            self.assertIn(want, checklist)


class Marketplace(unittest.TestCase):
    def test_the_plugin_has_no_version_so_installs_track_main(self):
        # a version would hold every install on its cached copy until the string changed, which
        # took a bump in every pull request (2026-11-18); without one, Claude Code uses the commit
        manifest = json.loads((ROOT / "mod" / ".claude-plugin" / "plugin.json").read_text())
        entries = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text())["plugins"]
        self.assertNotIn("version", manifest)
        self.assertFalse([e for e in entries if "version" in e])


class Ruleset(unittest.TestCase):
    def test_main_takes_pull_requests_only_with_an_approval(self):
        ruleset = json.loads(RULESET.read_text())
        rules = {r["type"]: r.get("parameters", {}) for r in ruleset["rules"]}
        self.assertEqual(ruleset["enforcement"], "active")
        self.assertEqual(ruleset["conditions"]["ref_name"]["include"], ["~DEFAULT_BRANCH"])
        self.assertEqual(ruleset["bypass_actors"], [], "no bypass: the owner and every agent alike")
        self.assertIn("deletion", rules)
        self.assertIn("non_fast_forward", rules)
        self.assertEqual(rules["pull_request"]["required_approving_review_count"], 1)
        self.assertTrue(rules["pull_request"]["dismiss_stale_reviews_on_push"])


class OwnerMerge(unittest.TestCase):
    def setUp(self):
        self.text = text("owner-merge.yml")
        self.code = "\n".join(l for l in self.text.splitlines() if not l.lstrip().startswith("#"))

    def test_runs_mains_copy_and_never_the_pull_requests_code(self):
        self.assertIn("pull_request_target:", self.code)
        self.assertNotRegex(self.code, r"\buses:", "no checkout, no action: nothing from the branch runs")
        self.assertNotRegex(self.code, r"\bgit\b|\bnpm\b|\bnode\b|python", "no code from the branch")

    def test_reads_nothing_from_the_event_but_numbers_hashes_and_ids(self):
        used = set(re.findall(r"\$\{\{\s*([^}]+?)\s*\}\}", self.code))
        allowed = {
            "github.event.pull_request.number",
            "github.event.pull_request.head.sha",
            "github.repository",
            "github.token",
        }
        self.assertLessEqual(used, allowed, "event text (a title, a branch name) must never reach a shell")

    def test_approves_only_the_owners_own_pull_request(self):
        cond = re.search(r"if: >-\n((?:\s{6}.+\n)+)", self.code).group(1)
        self.assertIn(f"github.event.pull_request.user.id == {OWNER_ID}", cond)
        self.assertIn(f"github.event.sender.id == {OWNER_ID}", cond)
        self.assertIn("github.event.pull_request.head.repo.full_name == github.repository", cond)
        self.assertIn("!github.event.pull_request.draft", cond)
        self.assertEqual(cond.count("&&"), 3, "every condition must hold")

    def test_approves_and_merges_only_the_head_it_was_woken_for(self):
        self.assertIn('commit_id="$HEAD"', self.code)
        for merge in re.findall(r"gh pr merge [^\n]*--merge[^\n]*", self.code):
            self.assertIn('--match-head-commit "$HEAD"', merge)


if __name__ == "__main__":
    unittest.main()


class SuiteHooks(unittest.TestCase):
    """tests/__init__.py's CI hooks (#950): a hang named and failed, and the suite in shards."""

    def test_a_test_hung_past_wb_test_hang_secs_fails_named_with_its_stack_and_the_suite_goes_on(self):
        script = ("import sys, time, unittest\n"
                  "sys.path.insert(0, sys.argv[1])\n"
                  "import tests  # the hooks\n"
                  "class Hangs(unittest.TestCase):\n"
                  "    def test_hangs(self):\n"
                  "        time.sleep(60)\n"
                  "    def test_hangs_where_an_oserror_is_caught(self):\n"
                  "        try:\n"
                  "            time.sleep(60)\n"
                  "        except OSError:\n"
                  "            pass\n"
                  "    def test_then_this(self):\n"
                  "        pass\n"
                  "unittest.main(argv=['x', '-v'])\n")
        began = time.monotonic()
        r = subprocess.run([sys.executable, "-c", script, str(ROOT)], capture_output=True, text=True,
                           env={**os.environ, "WB_TEST_HANG_SECS": "1"}, timeout=50)
        self.assertLess(time.monotonic() - began, 30)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("tests.Hung: __main__.Hangs.test_hangs hung past WB_TEST_HANG_SECS (1 s)", r.stderr)
        # a hang inside an `except OSError` fails too: as a TimeoutError it was caught there, in
        # socket.getfqdn on the macOS nightly, and the test passed after 600 s (2026-11-22)
        self.assertIn("tests.Hung: __main__.Hangs.test_hangs_where_an_oserror_is_caught hung past", r.stderr)
        self.assertIn("in test_hangs", r.stderr)                       # its stack, dumped
        self.assertIn("test_then_this (__main__.Hangs.test_then_this) ... ok", r.stderr)
        self.assertIn("Ran 3 tests", r.stderr)

    def test_what_runs_after_a_hung_test_is_watched_once_more_and_named_when_it_hangs_too(self):
        # the alarm fired once and was not armed again: a tearDown or cleanup blocked on what the
        # hang left (a `p.wait()` on its process) sat unnamed to the job's timeout (check.yml run
        # 47345542145's diagnosis, 2026-12-04)
        script = ("import sys, time, unittest\n"
                  "sys.path.insert(0, sys.argv[1])\n"
                  "import tests  # the hooks\n"
                  "class TearDown(unittest.TestCase):\n"
                  "    def tearDown(self):\n"
                  "        stuck_in_teardown()\n"
                  "    def test_hangs(self):\n"
                  "        time.sleep(60)\n"
                  "class Cleanup(unittest.TestCase):\n"
                  "    def test_hangs(self):\n"
                  "        self.addCleanup(stuck_in_cleanup)\n"
                  "        time.sleep(60)\n"
                  "    def test_then_this(self):\n"
                  "        pass\n"
                  "def stuck_in_teardown():\n"
                  "    time.sleep(60)\n"
                  "def stuck_in_cleanup():\n"
                  "    time.sleep(60)\n"
                  "unittest.main(argv=['x', '-v'])\n")
        env = {k: v for k, v in os.environ.items() if k != "SUITE_DEADLINE"}
        began = time.monotonic()
        r = subprocess.run([sys.executable, "-c", script, str(ROOT)], capture_output=True, text=True,
                           env={**env, "WB_TEST_HANG_SECS": "1"}, timeout=50)
        self.assertLess(time.monotonic() - began, 30)
        self.assertNotEqual(r.returncode, 0)
        for test in ("__main__.TearDown.test_hangs", "__main__.Cleanup.test_hangs"):
            self.assertIn(f"tests.Hung: {test} hung past WB_TEST_HANG_SECS (1 s)\n", r.stderr)
            self.assertIn(f"tests.Hung: {test} hung past WB_TEST_HANG_SECS (1 s) again, after its Hung", r.stderr)
        self.assertIn("in stuck_in_teardown", r.stderr)  # each stack, dumped
        self.assertIn("in stuck_in_cleanup", r.stderr)
        self.assertIn("test_then_this (__main__.Cleanup.test_then_this) ... ok", r.stderr)
        self.assertIn("Ran 3 tests", r.stderr)

    def test_a_hang_no_tests_alarm_sees_stops_the_process_at_suite_deadline_with_every_stack(self):
        # past every test's alarm (an import, a tearDownModule, a thread joined at exit) only
        # suite.sh's deadline named a hang, and the macOS nightly runs unittest without suite.sh
        # (2026-12-04): the process's own backstop, with WB_TEST_HANG_SECS set
        script = ("import sys, time, unittest\n"
                  "sys.path.insert(0, sys.argv[1])\n"
                  "import tests  # the hooks\n"
                  "def stuck_in_teardown_of_the_module():\n"
                  "    time.sleep(60)\n"
                  "def tearDownModule():\n"
                  "    stuck_in_teardown_of_the_module()\n"
                  "class Fine(unittest.TestCase):\n"
                  "    def test_passes(self):\n"
                  "        pass\n"
                  "unittest.main(argv=['x', '-v'])\n")
        began = time.monotonic()
        r = subprocess.run([sys.executable, "-c", script, str(ROOT)], capture_output=True, text=True,
                           env={**os.environ, "WB_TEST_HANG_SECS": "60", "SUITE_DEADLINE": "2"}, timeout=50)
        self.assertLess(time.monotonic() - began, 30)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Timeout (0:00:02)!", r.stderr)
        self.assertIn("stuck_in_teardown_of_the_module", r.stderr)  # where, named
        self.assertIn("test_passes (__main__.Fine.test_passes) ... ok", r.stderr)
        # off without WB_TEST_HANG_SECS: a SUITE_DEADLINE in a person's shell stops nothing
        r = subprocess.run([sys.executable, "-c", "import sys, time; sys.path.insert(0, sys.argv[1]); "
                            "import tests; time.sleep(1.5); print('done')", str(ROOT)],
                           capture_output=True, text=True, timeout=50,
                           env={**{k: v for k, v in os.environ.items() if k != "WB_TEST_HANG_SECS"},
                                "SUITE_DEADLINE": "1"})
        self.assertEqual((r.returncode, r.stdout), (0, "done\n"), r.stderr)

    def test_a_console_line_said_with_no_state_directory_of_a_tests_own_fails_it_by_name_and_is_never_written(self):
        # 2026-12-07: 516 lines `models[1] API slot released task=t-1 model=zen/coder …` stood in
        # the developer's own ~/.local/state/workbench/logs/wb.log: a test's cleanup let its leases
        # go after the tests' Base had put the user's environment back. Base puts it back last
        # now; this is the guard for every other way to say a line too late (tests/__init__.py)
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        outside, own = tmp / "outside", tmp / "own"  # the state directory the suite starts with, and a test's
        outside.mkdir()
        own.mkdir()
        script = ("import os, sys, unittest\n"
                  "sys.path.insert(0, sys.argv[1])\n"
                  "import tests  # the hooks\n"
                  "from workbench import console\n"
                  "class A(unittest.TestCase):\n"
                  "    def test_lets_a_lease_go_with_no_state_of_its_own(self):\n"
                  "        self.addCleanup(console.say, 'models', 'API slot released', task='t-1')\n"
                  "class B(unittest.TestCase):\n"
                  "    def test_says_its_line_in_its_own_state(self):\n"
                  "        self.addCleanup(os.environ.__setitem__, 'WB_HOME', os.environ['WB_HOME'])\n"
                  "        os.environ['WB_HOME'] = sys.argv[2]\n"
                  "        console.say('models', 'API slot taken', task='t-2')\n"
                  "    @classmethod\n"
                  "    def tearDownClass(cls):  # past the test's last cleanup, as a thread it left says one\n"
                  "        console.say('server', 'stopped', why='late')\n"
                  "class C(unittest.TestCase):\n"
                  "    def test_the_next_one(self):\n"
                  "        pass\n"
                  "class D(unittest.TestCase):\n"
                  "    def test_then_this(self):\n"
                  "        pass\n"
                  "unittest.main(argv=['x', '-v'])\n")
        env = {k: v for k, v in os.environ.items() if k not in ("WB_TEST_SHARD", "WB_TEST_HANG_SECS", "SUITE_DEADLINE")}
        r = subprocess.run([sys.executable, "-c", script, str(ROOT), str(own)], capture_output=True, text=True,
                           env={**env, "WB_HOME": str(outside), "WB_CHAT_TOKEN": str(tmp / "chat-token")}, timeout=50)
        self.assertNotEqual(r.returncode, 0)
        a, b = "__main__.A.test_lets_a_lease_go_with_no_state_of_its_own", "__main__.B.test_says_its_line_in_its_own_state"
        self.assertIn(f"FAIL: test_lets_a_lease_go_with_no_state_of_its_own ({a})", r.stderr)  # by name
        self.assertRegex(r.stderr, r"AssertionError: 1 console line said with no test's state directory in force "
                         rf"\(WB_HOME was the suite's own, {re.escape(str(outside))}: [^`]*"
                         r"kept out of it: `N models\[\d+\] API slot released task=t-1`\. ")
        self.assertIn(f"test_says_its_line_in_its_own_state ({b}) ... ok", r.stderr)
        # one said between two tests fails the next, naming the one before
        self.assertIn("FAIL: test_the_next_one (__main__.C.test_the_next_one)", r.stderr)
        self.assertRegex(r.stderr, rf"`N server\[\d+\] stopped why=late` \(after {re.escape(b)}\)\. ")
        self.assertIn("test_then_this (__main__.D.test_then_this) ... ok", r.stderr)
        self.assertIn("Ran 4 tests", r.stderr)
        self.assertIn("FAILED (failures=2)", r.stderr)
        # neither line reached the log it was said into, and a test's own line is in its own
        self.assertEqual(sorted(p.name for p in outside.iterdir()), [])
        self.assertRegex((own / "logs" / "wb.log").read_text(), r"^\S+ N models\[\d+\] API slot taken task=t-2\n$")

    def test_the_shards_deal_the_discovered_or_named_suite_test_by_test_with_none_lost(self):
        def ids(shard=None, named=False):
            env = {k: v for k, v in os.environ.items() if k not in ("WB_TEST_SHARD", "SUITE_DEADLINE")}
            if shard:
                env["WB_TEST_SHARD"] = shard
            with mock.patch.dict(os.environ, env, clear=True):
                suite = unittest.TestLoader().loadTestsFromName("tests") if named else \
                    unittest.TestLoader().discover(str(ROOT), top_level_dir=str(ROOT))
            out, todo = [], [suite]
            while todo:
                t = todo.pop()
                if isinstance(t, unittest.TestSuite):
                    todo.extend(t)
                else:
                    out.append(t.id())
            return out
        whole = ids()
        for n in (5, 6):  # any count, and check.yml's
            with self.subTest(shards=n):
                parts = [ids(f"{k}/{n}") for k in range(1, n + 1)]
                self.assertEqual(sorted(sum(parts, [])), sorted(whole))     # each test once
                self.assertLessEqual(max(map(len, parts)) - min(map(len, parts)), 1)
                # every class sliced across the shards: dealt whole, Lifecycle's 147 slow tests
                # weighed on one shard (2026-11-21)
                for cls in {i.rsplit(".", 1)[0] for i in whole}:
                    each = [sum(i.rsplit(".", 1)[0] == cls for i in p) for p in parts]
                    self.assertLessEqual(max(each) - min(each), 1, cls)
                # the package named, `python3 -m unittest tests`: the same shards, dealt once (the
                # review of #950: its load_tests ran twice, nested, and each shard ran about a
                # third of its own)
                for k, part in zip(range(1, n + 1), parts):
                    self.assertEqual(sorted(ids(f"{k}/{n}", named=True)), sorted(part))
        self.assertEqual(sorted(ids(named=True)), sorted(whole))

    @unittest.skipUnless(_bash_51, "scripts/suite.sh needs bash 5.1 (wait -n -p): check.yml's Linux has it")
    def test_suite_sh_runs_each_test_of_its_shard_once_across_its_processes_and_fails_with_any(self):
        # check.yml's shards in four processes each (2026-11-25: one process left its runner's
        # CPUs half idle, and the slowest shard was every pull request's 10-minute wait)
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "tests").mkdir()
        shutil.copy(ROOT / "tests" / "__init__.py", tmp / "tests" / "__init__.py")
        (tmp / "ran").mkdir()
        body = "".join(f"    def test_{i:02}(self):\n        ran(self)\n" for i in range(24))
        (tmp / "tests" / "test_many.py").write_text(
            "import os, unittest\n"
            "def ran(test):\n"
            "    name = test.id().rsplit('.', 1)[1]\n"
            "    os.close(os.open(os.path.join('ran', name), os.O_CREAT | os.O_EXCL))  # twice: raises\n"
            "    if os.path.exists(os.path.join('fail', name)):\n"
            "        test.fail('told to fail: ' + name)\n"
            "class Many(unittest.TestCase):\n" + body)
        script = str(ROOT / "scripts" / "suite.sh")
        env = {k: v for k, v in os.environ.items() if k not in ("WB_TEST_SHARD", "SUITE_DEADLINE")}
        r = subprocess.run(["bash", script, "2/3", "4"], cwd=tmp, env=env, capture_output=True,
                           text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(sorted(p.name for p in (tmp / "ran").iterdir()),
                         [f"test_{i:02}" for i in range(24) if i % 3 == 1])  # shard 2/3's, once each
        for sub in ("2/12", "5/12", "8/12", "11/12"):
            self.assertIn(f"=== WB_TEST_SHARD={sub}: exit 0", r.stdout)
        # one process failing fails the shard, its log printed under its own shard
        shutil.rmtree(tmp / "ran")
        (tmp / "ran").mkdir()
        (tmp / "fail").mkdir()
        (tmp / "fail" / "test_04").touch()  # index 4: 4 mod 12 = 4, so 5/12's
        r = subprocess.run(["bash", script, "2/3", "4"], cwd=tmp, env=env, capture_output=True,
                           text=True, timeout=120)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        failed = r.stdout.split("=== WB_TEST_SHARD=5/12: exit 1\n", 1)[1].split("=== ", 1)[0]
        self.assertIn("told to fail: test_04", failed)
        self.assertEqual(len(list((tmp / "ran").iterdir())), 8)  # the others still ran
        self.assertEqual(subprocess.run(["bash", script, "4/3", "4"], cwd=tmp, env=env,
                                        capture_output=True).returncode, 64)

    @unittest.skipUnless(_bash_51, "scripts/suite.sh needs bash 5.1 (wait -n -p): check.yml's Linux has it")
    def test_suite_sh_retries_a_failed_test_once_alone_and_names_it_flaky_but_fails_a_steady_one(self):
        # the owner, 2026-12-04: a flaky test held the README's pull request ("make it robust, keep
        # it fast"): one retry of what failed, named as flaky, never a hidden pass
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "tests").mkdir()
        shutil.copy(ROOT / "tests" / "__init__.py", tmp / "tests" / "__init__.py")
        (tmp / "tests" / "test_flaky.py").write_text(
            "import os, unittest\n"
            "class Flaky(unittest.TestCase):\n"
            "    def test_once(self):\n"
            "        if not os.path.exists('tried'):\n"
            "            open('tried', 'w').close()\n"
            "            self.fail('first try fails')\n"
            "    def test_steady(self):\n"
            "        if os.path.exists('steady'):\n"
            "            self.fail('fails every time')\n"
            "    def test_fine(self):\n"
            "        pass\n")
        script = str(ROOT / "scripts" / "suite.sh")
        env = {k: v for k, v in os.environ.items() if k not in ("WB_TEST_SHARD", "GITHUB_STEP_SUMMARY", "SUITE_DEADLINE")}
        env["GITHUB_STEP_SUMMARY"] = str(tmp / "summary")
        # a deadline far off: its timer must hold no pipe of the shard's (its sleep kept this read
        # open to the timeout under check.yml's SUITE_DEADLINE, #1805's CI, 2026-12-04)
        r = subprocess.run(["bash", script, "1/1", "2"], cwd=tmp, env={**env, "SUITE_DEADLINE": "600"},
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("=== retry, alone: tests.test_flaky.Flaky.test_once", r.stdout)
        self.assertIn("::warning title=Flaky test::tests.test_flaky.Flaky.test_once failed in shard 1/1",
                      r.stdout)
        self.assertIn("tests.test_flaky.Flaky.test_once", (tmp / "summary").read_text())
        # a test that fails again alone fails the shard, its retry printed
        (tmp / "tried").unlink()
        (tmp / "steady").touch()
        r = subprocess.run(["bash", script, "1/1", "2"], cwd=tmp, env=env, capture_output=True,
                           text=True, timeout=120)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("fails every time", r.stdout.split("=== retry, alone:", 1)[1])
        self.assertNotIn("::warning", r.stdout)
        # past SUITE_RETRY_MAX failures, no retry: a broken change fails at once
        (tmp / "tried").unlink()
        r = subprocess.run(["bash", script, "1/1", "2"], cwd=tmp, env={**env, "SUITE_RETRY_MAX": "1"},
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertNotIn("=== retry", r.stdout)

    @unittest.skipUnless(_bash_51, "scripts/suite.sh needs bash 5.1 (wait -n -p): check.yml's Linux has it")
    def test_suite_sh_past_its_deadline_prints_each_processs_stack_and_log_and_fails(self):
        # fixes-r1's shard 4 ran 35 minutes and was cancelled with nothing said of where (2026-12-04):
        # a hang outside any one test (a teardown, a thread) that the per-test alarm never sees
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "tests").mkdir()
        shutil.copy(ROOT / "tests" / "__init__.py", tmp / "tests" / "__init__.py")
        (tmp / "tests" / "test_stuck.py").write_text(
            "import os, time, unittest\n"
            "def stuck_in_teardown_of_the_module():\n"
            "    time.sleep(120)\n"
            "def tearDownModule():\n"
            "    stuck_in_teardown_of_the_module()\n"
            "class Stuck(unittest.TestCase):\n"
            "    def test_passes(self):\n"
            "        print('deadline here:', os.environ.get('SUITE_DEADLINE'), flush=True)\n")
        env = {k: v for k, v in os.environ.items() if k not in ("WB_TEST_SHARD", "SUITE_DEADLINE")}
        env.update(SUITE_DEADLINE="3", WB_TEST_HANG_SECS="60")
        started = time.monotonic()
        r = subprocess.run(["bash", str(ROOT / "scripts" / "suite.sh"), "1/1", "1"], cwd=tmp, env=env,
                           capture_output=True, text=True, timeout=60)
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("still running after 3s", r.stdout)
        self.assertIn("=== WB_TEST_SHARD=1/1: past SUITE_DEADLINE", r.stdout)
        self.assertIn("stuck_in_teardown_of_the_module", r.stdout)  # the stack names where
        # suite.sh's alone: a process's own (tests/__init__.py) stopped it first, unshown
        self.assertIn("deadline here: None", r.stdout)

    @unittest.skipUnless(_bash_51, "scripts/suite.sh needs bash 5.1 (wait -n -p): check.yml's Linux has it")
    def test_suite_sh_cancelled_prints_every_log_so_far_and_stops_its_processes(self):
        # a cancel's signal reaches suite.sh only through check.yml's exec: the step's shell never
        # passes SIGINT or SIGTERM on, and suite.sh was SIGKILLed with no log printed (its review,
        # 2026-11-25)
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "tests").mkdir()
        shutil.copy(ROOT / "tests" / "__init__.py", tmp / "tests" / "__init__.py")
        (tmp / "tests" / "test_slow.py").write_text(
            "import os, sys, time, unittest\n"
            "class Slow(unittest.TestCase):\n" + "".join(
                f"    def test_{i}(self):\n"
                f"        print('started {i}', os.getpid(), file=sys.stderr, flush=True)\n"
                "        open(os.path.join('pids', str(os.getpid())), 'w').close()\n"
                "        time.sleep(120)\n" for i in range(2)))
        (tmp / "pids").mkdir()
        env = {k: v for k, v in os.environ.items() if k not in ("WB_TEST_SHARD", "SUITE_DEADLINE")}
        # SIGINT back to its default first: run by suite.sh itself in CI, this test is a background
        # job's child, and a background job ignores SIGINT, which a shell started with it ignored
        # can't trap (#1370's CI, 2026-11-25: the cancel never reached suite.sh, timed out at 30 s).
        # The runner's step shell is no background job, so its suite.sh gets SIGINT as here.
        step = subprocess.Popen(["bash", "-c", f"exec {ROOT / 'scripts' / 'suite.sh'} 1/1 2"], cwd=tmp,
                                env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
        self.addCleanup(lambda: step.poll() is None and step.kill())
        deadline = time.monotonic() + 60
        while len(list((tmp / "pids").iterdir())) < 2 and time.monotonic() < deadline:
            time.sleep(0.1)
        pids = [int(p.name) for p in (tmp / "pids").iterdir()]
        self.assertEqual(len(pids), 2)
        step.send_signal(signal.SIGINT)  # the runner's cancel: the step's process alone
        out, _ = step.communicate(timeout=30)
        self.assertEqual(step.returncode, 1, out)
        for sub, i in (("1/2", 0), ("2/2", 1)):
            self.assertIn(f"=== WB_TEST_SHARD={sub}: cancelled\nstarted {i}", out)
        deadline = time.monotonic() + 10
        while any(_alive(p) for p in pids) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertFalse([p for p in pids if _alive(p)], "suite.sh left its processes running")


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:  # a zombie is dead, waiting on its reaper
        return Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1][:1] != "Z"
    except OSError:
        return not Path("/proc/self").exists()
