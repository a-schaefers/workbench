"""Posting to GitHub (workbench/upstream.py; the owner, 2026-11-27: "i walk away from the computer,
so i cannot approve your requests to post ... work stalls"): auto, daily (the default) or never,
and the outbox a post waits in, never a dialog mid-work."""
import contextlib
import io
import json
import shutil
import os
import plistlib
import re
import subprocess
import sys
import time
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from contextlib import redirect_stderr
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # run as a script too

from workbench import cli, patches, settings, store, studio, toolupdates, upstream  # noqa: E402
from tests.test_workbench import FAKE_GH, Base, run_wb  # noqa: E402


REAL_GET_JSON = toolupdates._get_json  # ToolUpdates fakes it in setUp; one test reads its own timing


def ok(stdout="https://github.com/x/y/issues/9\n"):
    return subprocess.CompletedProcess([], 0, stdout, "")


class PostingToGitHub(Base):
    def setUp(self):
        super().setUp()
        self.body = Path(self.tmp.name) / "body.md"
        self.body.write_text("what went wrong, and how to see it\n")
        self.gh = mock.patch.object(upstream, "gh", return_value=ok())
        self.ran = self.gh.start()
        self.addCleanup(self.gh.stop)

    def post(self, *extra):
        return run_wb("upstream", "post", "issue", "--title", "The push fails", "--body-file", str(self.body),
                      "--repo", "x/y", *extra)

    def test_the_default_is_once_a_day_and_an_unreadable_mode_is_never_read_as_auto(self):
        self.assertEqual(upstream.mode(), "daily")
        upstream.path().write_text("{not json")
        self.assertEqual(upstream.mode(), "daily")
        upstream.path().write_text(json.dumps({"mode": "auto"}))
        self.assertEqual(upstream.mode(), "auto")

    def test_the_driver_sets_the_mode_on_the_users_words_and_an_agent_never(self):
        # #1720 (the nagcheck, 2026-12-03): "stop asking me about GitHub posts" was refused to
        # Claude and the user sent to Settings; an agent's call still never answers for them
        with mock.patch.dict(os.environ, {"WB_TASK": "t-a"}):
            with self.assertRaises(SystemExit):
                run_wb("upstream", "mode", "auto")
        self.assertEqual(upstream.mode(), "daily")
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            self.assertIn("without asking", run_wb("upstream", "mode", "auto"))
        self.assertEqual(upstream.mode(), "auto")
        run_wb("upstream", "mode", "daily")                               # the user's own terminal
        self.assertEqual(upstream.mode(), "daily")

    def test_a_never_ask_github_line_makes_daily_post_at_once_and_always_ask_holds_auto_back(self):
        # #1720: How you work's Asking lines read into the mode the posts go by
        from workbench import studio
        self.assertEqual(upstream.effective_mode(), "daily")              # the default level asks
        studio.set_ask("github", "never")
        self.assertEqual(upstream.effective_mode(), "auto")
        studio.set_ask("github", "always")
        upstream.path().write_text(json.dumps({"mode": "auto"}))
        self.assertEqual(upstream.effective_mode(), "ask")
        upstream.path().write_text(json.dumps({"mode": "never"}))
        studio.set_ask("github", "never")
        upstream.path().write_text(json.dumps({"mode": "never"}))         # set_ask wrote auto through
        self.assertEqual(upstream.effective_mode(), "never")              # Never outranks the line

    def test_in_daily_mode_claudes_post_waits_in_the_outbox_and_nothing_is_sent(self):
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            out = self.post()
        self.assertIn("queued, not posted yet", out)
        self.ran.assert_not_called()
        (row,) = upstream.items()
        self.assertEqual((row["kind"], row["repo"], row["title"]), ("issue", "x/y", "The push fails"))
        self.body.write_text("changed after\n")                       # the body was copied in
        self.assertEqual(upstream.body_path(row["id"]).read_text(), "what went wrong, and how to see it\n")
        # Claude can't flush it without the user's yes
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}), self.assertRaises(SystemExit):
            run_wb("upstream", "send")
        self.ran.assert_not_called()

    def test_a_post_the_user_asked_for_this_turn_goes_on_the_hosts_yes_and_without_one_says_nobody_asked(self):
        # #1720 (the nagcheck, 2026-12-03): a post the user asked for waited for tomorrow's ask;
        # send --now has their host ask at once (upstream-ok.json). Without that yes no host asked:
        # wb said "the user didn't approve it now", which nobody had asked them (#1781, 2026-12-04)
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            out = self.post()
            self.assertIn("If the user asked for this post: wb upstream send ", out)
            (row,) = upstream.items()
            said = run_wb("upstream", "send", row["id"], "--now")           # no yes in the file: kept
            self.assertIn("kept in the outbox, not posted: the user wasn't asked", said)
            self.assertNotIn("didn't approve", said)
            self.ran.assert_not_called()
            store.write_json(store.home() / upstream.OK, {"ids": [row["id"]], "at": store.now()})
            self.assertIn(f"sent {row['id']}", run_wb("upstream", "send", row["id"], "--now"))
        self.assertEqual(self.ran.call_count, 1)
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            self.post()
        (row,) = upstream.items()
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1", "WB_TASK": "t-a"}), \
                redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):  # an agent: refused
            run_wb("upstream", "send", row["id"], "--now")
        self.assertIn("an agent posts nothing upstream", err.getvalue())
        self.assertEqual(self.ran.call_count, 1)

    def test_with_github_not_asked_about_claudes_post_goes_at_once(self):
        from workbench import studio
        studio.set_ask("github", "never", said="just post them")
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            out = self.post()
        self.assertNotIn("queued, not posted yet", out)
        self.assertEqual(self.ran.call_count, 1)
        self.assertEqual(upstream.items(), [])

    def test_the_daily_yes_sends_exactly_the_posts_it_named_once(self):
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            self.post()
            self.post()
        ids = [r["id"] for r in upstream.items()]
        store.write_json(store.home() / upstream.OK, {"ids": ids[:1], "at": store.now()})
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}), self.assertRaises(SystemExit):
            run_wb("upstream", "send")                                 # a yes to one is no yes to two
        self.ran.assert_not_called()
        store.write_json(store.home() / upstream.OK, {"ids": ids, "at": store.now()})
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            out = run_wb("upstream", "send", *ids)
        self.assertEqual(self.ran.call_count, 2)
        self.assertIn("sent", out)
        self.assertEqual(upstream.items(), [])
        argv = self.ran.call_args_list[0].args
        self.assertEqual(argv[:6], ("issue", "create", "-R", "x/y", "--title", "The push fails"))

    def test_in_auto_mode_claudes_post_goes_at_once_and_in_never_mode_it_stays_a_draft(self):
        upstream.path().write_text(json.dumps({"mode": "auto"}))
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            self.assertIn("sent", self.post())
        self.ran.assert_called_once()
        self.assertEqual(upstream.items(), [])
        upstream.path().write_text(json.dumps({"mode": "never"}))
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            self.assertIn("kept as a draft, not posted", self.post())
            with self.assertRaises(SystemExit):
                run_wb("upstream", "send")
        self.assertEqual(self.ran.call_count, 1)
        self.assertEqual(len(upstream.items()), 1)

    def test_an_agent_posts_nothing_and_a_failed_post_stays_with_its_error(self):
        with mock.patch.dict(os.environ, {"WB_TASK": "t-1"}), self.assertRaises(SystemExit):
            self.post()
        self.assertEqual(upstream.items(), [])
        self.ran.return_value = subprocess.CompletedProcess([], 1, "", "HTTP 422: Validation Failed")
        out = self.post()                                              # the user's own: sent at once
        self.assertIn("not sent", out)
        (row,) = upstream.items()
        self.assertIn("422", row["error"])

    def test_the_hosts_ask_once_a_day_and_only_while_something_waits(self):
        self.assertEqual(json.loads(run_wb("upstream", "ask", "--json"))["items"], [])
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            self.post()
        first = json.loads(run_wb("upstream", "ask", "--json"))["items"]
        self.assertEqual(len(first), 1)
        self.assertIn("The push fails", first[0]["line"])
        self.assertEqual(json.loads(run_wb("upstream", "ask", "--json"))["items"], [])  # asked today
        upstream.path().write_text(json.dumps({"mode": "auto"}))
        store.write_json(store.home() / "upstream-asked.json", {"day": "2000-01-01"})
        self.assertEqual(json.loads(run_wb("upstream", "ask", "--json"))["items"], [])  # only in daily

    def test_settings_shows_the_mode_and_the_outbox_and_its_commands_read_back(self):
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            self.post()
        rows = {r["key"]: r for r in settings.rows(fresh=True)}
        self.assertEqual(rows["upstream"]["value"], "daily")
        self.assertEqual([c["value"] for c in rows["upstream"]["choices"]], ["auto", "daily", "never"])
        self.assertIn("The push fails", rows["outbox"]["text"])
        self.assertEqual(settings._argv(rows["upstream"], "never"), ["upstream", "mode", "never"])
        self.assertEqual(settings._argv(rows["outbox"], "send"), ["upstream", "send"])
        self.assertEqual(settings.key_for(["upstream", "mode", "never"]), ("upstream", "never"))
        self.assertEqual(settings.key_for(["upstream", "drop"]), ("outbox", "drop"))
        self.assertIn("upstream", settings.LOGGED)


def refused(*argv) -> str:
    """What wb said on stderr as it exited nonzero."""
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        try:
            run_wb(*argv)
        except SystemExit as e:
            if e.code not in (0, None):
                return err.getvalue()
    raise AssertionError(f"wb {' '.join(argv)} wasn't refused")


def fake_gh(test, tmp: Path) -> Path:
    """LocalPatches' fake gh (FAKE_GH: it records each call, answers gh auth status from a file,
    makes a fork as a bare repo) first on PATH, and every github.com URL led to a dead path unless
    a test maps one (the longest insteadOf wins), so nothing reaches GitHub. The calls' file."""
    bindir = tmp / "fakebin"
    bindir.mkdir(exist_ok=True)
    (bindir / "gh").write_text(f"#!{sys.executable}\n" + FAKE_GH)
    (bindir / "gh").chmod(0o755)
    calls = tmp / "gh-calls"
    os.environ.update(FAKE_GH_CALLS=str(calls), FAKE_GH_AUTH=str(tmp / "gh-auth.json"),
                      FAKE_GH_FORK=str(tmp / "fork.git"), FAKE_GH_API=str(tmp / "gh-api.json"),
                      GH_CONFIG_DIR=str(tmp / "gh-config"))
    for k in ("FAKE_GH_FAIL", "FAKE_GH_PR_STATE", "FAKE_GH_PR_MERGE"):
        os.environ.pop(k, None)
    nowhere = str(tmp / "nowhere") + "/"
    os.environ.update(GIT_CONFIG_COUNT="2", GIT_CONFIG_KEY_0=f"url.{nowhere}.insteadOf",
                      GIT_CONFIG_VALUE_0="https://github.com/", GIT_CONFIG_KEY_1=f"url.{nowhere}.insteadOf",
                      GIT_CONFIG_VALUE_1="git@github.com:")
    os.environ["PATH"] = f"{bindir}{os.pathsep}{os.environ['PATH']}"
    return calls


class PullRequestsToOtherRepos(Base):
    """A fix to a skill or MCP server's own repo (2026-12-02): `wb upstream track` records the
    clone, `wb upstream post pr` queues its pull request in the outbox under Posting to GitHub's
    mode, and the send is patches.open_pr from that clone, never workbench's."""
    URL = "https://github.com/owner/skills.git"

    def setUp(self):
        super().setUp()
        tmp = Path(self.tmp.name)
        self.gh_calls = fake_gh(self, tmp)
        self.fork = tmp / "fork.git"
        self.auth("someone")
        self.up = tmp / "upstream"                                   # the repo on "GitHub"
        self.g(tmp, "init", "-q", "-b", "main", str(self.up))
        self.ident(self.up)
        self.commit(self.up, "SKILL.md", "how to\n", "the skill")
        self.clone = tmp / "clone"
        self.g(tmp, "clone", "-q", str(self.up), str(self.clone))
        self.ident(self.clone)
        self.g(self.clone, "remote", "set-url", "origin", self.URL)
        self.g(self.clone, "config", f"url.{self.up}.insteadOf", self.URL)
        self.g(self.clone, "switch", "-q", "-c", "fix-x")
        self.fix = self.commit(self.clone, "SKILL.md", "how to, fixed\n", "Fix the how-to")
        self.g(self.clone, "switch", "-q", "main")
        self.body = tmp / "body.md"
        self.body.write_text("The how-to said the wrong flag.\n")
        never = mock.patch.object(patches, "send", side_effect=AssertionError("workbench's send"))
        never.start()
        self.addCleanup(never.stop)

    def auth(self, login):
        row = {"state": "success", "active": True, "host": "github.com", "login": login, "tokenSource": "keyring",
               "scopes": "repo", "gitProtocol": "https"}
        Path(os.environ["FAKE_GH_AUTH"]).write_text(json.dumps({"hosts": {"github.com": [row]}}))

    def g(self, d, *a):
        return subprocess.run(["git", "-C", str(d), *a], check=True, capture_output=True, text=True).stdout.strip()

    def ident(self, d):
        self.g(d, "config", "user.email", "t@t")
        self.g(d, "config", "user.name", "t")

    def commit(self, d, name, text, msg):
        (d / name).write_text(text)
        self.g(d, "add", name)
        self.g(d, "commit", "-qm", msg)
        return self.g(d, "rev-parse", "HEAD")

    def gh_argv(self):
        rows = [json.loads(r) for r in self.gh_calls.read_text().splitlines()] if self.gh_calls.exists() else []
        return [r["argv"] for r in rows if r["argv"][:2] != ["auth", "status"]]

    def post(self, *extra, d=None):
        return run_wb("upstream", "post", "pr", "--dir", str(d or self.clone), "--branch", "fix-x",
                      "--title", "Fix the how-to", "--body-file", str(self.body), *extra)

    def test_a_pull_request_to_another_repo_waits_in_the_outbox_under_a_model_in_daily_mode(self):
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            out = self.post()
        self.assertIn(f"tracked owner/skills in {self.clone}", out)  # tracked first
        self.assertIn("queued, not posted yet", out)
        self.assertEqual(self.gh_argv(), [])
        (row,) = upstream.items()
        self.assertEqual({k: row[k] for k in ("kind", "repo", "dir", "branch", "sha", "base", "by")},
                         {"kind": "pr", "repo": "owner/skills", "dir": str(self.clone), "branch": "fix-x",
                          "sha": self.fix, "base": "main", "by": "claude"})
        self.assertIn("pull request fix-x on owner/skills: Fix the how-to", upstream.line(row))
        self.assertIn("pull request fix-x on owner/skills", run_wb("upstream"))
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}), self.assertRaises(SystemExit):
            run_wb("upstream", "send")                               # Claude can't flush it alone
        self.assertEqual(self.gh_argv(), [])

    def test_the_outbox_sends_another_repos_pull_request_from_its_own_clone_not_workbenchs(self):
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            self.post("--draft")
        Path(os.environ["FAKE_GH_API"]).write_text(json.dumps(
            {"repos/someone/skills": [0, json.dumps({"full_name": "someone/skills",
                                                      "parent": {"full_name": "owner/skills"}})]}))
        self.g(self.clone, "config", f"url.{self.fork}.insteadOf", "https://github.com/someone/skills.git")
        out = run_wb("upstream", "send")                             # the user's own terminal
        self.assertIn("pushed fix-x to someone/skills (forked from owner/skills)", out)
        self.assertIn("sent ", out)
        self.assertEqual(upstream.items(), [])
        self.assertEqual(self.g(self.fork, "rev-parse", "fix-x"), self.fix)
        self.assertEqual(self.gh_argv(), [
            ["api", "repos/owner/skills"],                           # may the login push there? no
            ["repo", "fork", "owner/skills", "--clone=false", "--remote=false"],
            ["api", "repos/someone/skills"],
            ["pr", "create", "-R", "owner/skills", "--base", "main", "--head", "someone:fix-x",
             "--title", "Fix the how-to", "--body-file", str(upstream.outbox() / f"{self.sent_id(out)}.md"),
             "--draft"]])

    def sent_id(self, out):
        return next(w for line in out.splitlines() if line.startswith("sent ") for w in [line.split()[1].rstrip(":")])

    def test_a_queued_pull_request_whose_branch_moved_since_it_was_queued_is_not_sent(self):
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            self.post()
        self.g(self.clone, "switch", "-q", "fix-x")
        moved = self.commit(self.clone, "more.txt", "more\n", "More after the yes was asked for")
        out = run_wb("upstream", "send")
        self.assertIn("not sent", out)
        (row,) = upstream.items()                                    # kept, with why
        self.assertIn(f"moved since it was queued ({self.fix[:7]} -> {moved[:7]})", row["error"])
        self.assertEqual(self.gh_argv(), [])
        self.assertFalse(self.fork.exists())

    def test_never_mode_keeps_it_a_branch(self):
        upstream.path().write_text(json.dumps({"mode": "never"}))
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            self.assertIn("kept as a draft, not posted", self.post())
            with self.assertRaises(SystemExit):
                run_wb("upstream", "send")
        self.assertEqual(self.gh_argv(), [])
        self.assertEqual(self.g(self.clone, "rev-parse", "fix-x"), self.fix)
        self.assertEqual(self.g(self.up, "branch", "--list", "fix-x"), "")

    def test_the_users_own_repo_gets_a_branch_and_no_fork(self):
        self.auth("owner")
        out = self.post()                                            # the user's own terminal: sent at once
        self.assertIn("pushed fix-x to owner/skills\n", out)
        self.assertEqual(self.g(self.up, "rev-parse", "fix-x"), self.fix)
        self.assertFalse(self.fork.exists())
        self.assertEqual([a[:2] for a in self.gh_argv()], [["pr", "create"]])
        self.assertIn("owner:fix-x", self.gh_argv()[0])

    def test_a_collaborator_gets_a_branch_on_upstream_and_no_fork(self):
        Path(os.environ["FAKE_GH_API"]).write_text(json.dumps(
            {"repos/owner/skills": [0, json.dumps({"full_name": "owner/skills", "permissions": {"push": True}})]}))
        out = self.post()                                            # "someone" may push to owner/skills
        self.assertIn("pushed fix-x to owner/skills\n", out)
        self.assertEqual(self.g(self.up, "rev-parse", "fix-x"), self.fix)
        self.assertFalse(self.fork.exists())
        self.assertEqual([a[:2] for a in self.gh_argv()], [["api", "repos/owner/skills"], ["pr", "create"]])
        self.assertIn("owner:fix-x", self.gh_argv()[1])

    def test_a_pull_request_never_moves_upstreams_own_branch_nor_comes_from_branch_local(self):
        # the 2026-12-02 review: `--branch main` from the owner's clone fast-forwarded upstream's main
        self.auth("owner")
        self.g(self.up, "config", "receive.denyCurrentBranch", "updateInstead")  # it takes a push, as GitHub does
        before = self.g(self.up, "rev-parse", "main")
        self.g(self.clone, "merge", "-q", "--ff-only", "fix-x")
        self.g(self.clone, "branch", "local", "fix-x")
        (self.up / "other.txt").write_text("theirs\n")              # upstream has a branch of its own
        self.g(self.up, "switch", "-q", "-c", "theirs")
        self.g(self.up, "add", "other.txt")
        self.g(self.up, "commit", "-qm", "Theirs")
        self.g(self.up, "switch", "-q", "main")
        self.g(self.clone, "fetch", "-q", "origin")
        self.g(self.clone, "branch", "theirs", "fix-x")
        for branch in ("main", "local", "theirs"):
            with self.subTest(branch):
                said = refused("upstream", "post", "pr", "--dir", str(self.clone), "--branch", branch,
                               "--title", "Fix", "--body-file", str(self.body))
                self.assertIn("nothing was posted", said)
                self.assertIn("pr/<slug> from origin/main", said)
        self.g(self.clone, "remote", "set-head", "origin", "-d")    # upstream's main not fetched: still its base
        self.g(self.clone, "update-ref", "-d", "refs/remotes/origin/main")
        self.assertIn("origin has a main of its own", refused(
            "upstream", "post", "pr", "--dir", str(self.clone), "--branch", "main", "--title", "Fix",
            "--body-file", str(self.body)))
        self.assertEqual(upstream.items(), [])
        with self.assertRaises(patches.PatchError) as e:            # a row queued some other way: refused at the send too
            patches.open_pr(self.clone, "owner/skills", "main", "main", self.fix, "Fix", str(self.body))
        self.assertIn("nothing was sent: origin has a main of its own", str(e.exception))
        self.assertEqual(self.g(self.up, "rev-parse", "main"), before)
        self.assertEqual(self.gh_argv(), [])

    def test_a_change_to_github_workflows_is_refused_before_the_fork_even_with_upstreams_base_unfetched(self):
        self.g(self.clone, "switch", "-q", "fix-x")
        (self.clone / ".github/workflows").mkdir(parents=True)
        self.commit(self.clone, ".github/workflows/ci.yml", "on: push\n", "Run the tests")
        self.g(self.clone, "switch", "-q", "main")
        first = self.g(self.clone, "rev-list", "--max-parents=0", "HEAD")
        for fetched in (True, False):
            with self.subTest(fetched=fetched):
                if not fetched:                                      # only an older ref of upstream's is here
                    self.g(self.clone, "remote", "set-head", "origin", "-d")
                    self.g(self.clone, "update-ref", "-d", "refs/remotes/origin/main")
                    self.g(self.clone, "update-ref", "refs/remotes/origin/old", first)
                out = self.post()                                    # the user's terminal: sent at once, or not
                self.assertIn("not sent", out)
                self.assertIn("workflow scope", upstream.items()[-1]["error"])
                run_wb("upstream", "drop")
        self.assertEqual(self.gh_argv(), [])                         # no fork, no push, no pull request
        self.assertFalse(self.fork.exists())

    def test_an_unreadable_record_of_tracked_clones_is_never_written_over_nor_a_pull_request_sent_twice(self):
        self.auth("owner")
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            self.post()                                              # tracked, and queued
        upstream.repos_path().write_text("{not json")
        self.assertIn("is unreadable", refused("upstream", "track", str(self.clone)))
        self.assertEqual(upstream.repos_path().read_text(), "{not json")
        out = run_wb("upstream", "send")
        self.assertIn("sent, but not recorded on the clone", out)
        self.assertEqual(upstream.items(), [])                       # gone from the outbox: never sent again
        self.assertEqual(upstream.repos_path().read_text(), "{not json")
        self.assertEqual([a[:2] for a in self.gh_argv()], [["pr", "create"]])

    def test_a_remote_off_github_is_refused_with_the_format_patch_way(self):
        self.g(self.clone, "remote", "set-url", "origin", "https://projects.example.org/x/skills.git")
        said = refused("upstream", "track", str(self.clone))
        self.assertIn("isn't on GitHub", said)
        self.assertIn("format-patch -1 <commit> -o ~/Downloads", said)
        self.assertEqual(upstream.tracked(), {})
        with self.assertRaises(SystemExit):
            self.post()
        self.assertEqual(upstream.items(), [])

    def test_an_agent_can_neither_track_nor_post(self):
        post = ("upstream", "post", "pr", "--dir", str(self.clone), "--branch", "fix-x", "--title", "T",
                "--body-file", str(self.body))
        with mock.patch.dict(os.environ, {"WB_TASK": "t-1"}):
            for argv in (("upstream", "track", str(self.clone)), post):
                self.assertIn("ask_reviewer", refused(*argv))
        self.assertEqual((upstream.tracked(), upstream.items()), ({}, []))
        with mock.patch.dict(os.environ, {"WB_TASK": "t-1"}), self.assertRaises(patches.PatchError):
            patches.open_pr(self.clone, "owner/skills", "main", "fix-x", self.fix, "T", str(self.body))
        self.assertEqual(self.gh_argv(), [])

    def test_only_the_users_terminal_untracks(self):
        run_wb("upstream", "track", str(self.clone))
        for env in ({"CLAUDECODE": "1"}, {"OPENCODE_SESSION_ID": "ses_1"}):
            with mock.patch.dict(os.environ, env):
                self.assertIn(upstream.ONLY_USER_UNTRACK, refused("upstream", "untrack", str(self.clone)))
        self.assertIn(str(self.clone), upstream.tracked())
        self.assertIn("untracked owner/skills", run_wb("upstream", "untrack", str(self.clone)))
        self.assertEqual(upstream.tracked(), {})

    def test_tracking_records_the_real_path_and_never_writes_the_clone(self):
        (self.clone / "sub").mkdir()
        link = Path(self.tmp.name) / "link"
        link.symlink_to(self.clone / "sub")

        def snapshot():
            return {(str(p), p.stat().st_mtime_ns, p.stat().st_size) for p in self.clone.rglob("*")}
        before, head = snapshot(), self.g(self.clone, "symbolic-ref", "HEAD")
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            out = run_wb("upstream", "track", str(link))
        self.assertIn("tracked owner/skills", out)
        self.assertEqual(list(upstream.tracked()), [os.path.realpath(self.clone)])
        rec = upstream.tracked()[os.path.realpath(self.clone)]
        self.assertEqual((rec["repo"], rec["by"]), ("owner/skills", "claude"))
        self.assertEqual(snapshot(), before)                         # not one file of the clone written
        self.assertEqual(self.g(self.clone, "symbolic-ref", "HEAD"), head)
        self.assertNotIn("local", self.g(self.clone, "branch", "--list"))

    def test_the_summary_marks_a_held_commit_upstream_already_has_as_landed(self):
        self.g(self.clone, "switch", "-q", "-c", "local", "--track", "origin/main")
        self.commit(self.clone, "a.txt", "a\n", "Mine, upstream took it")
        self.commit(self.clone, "b.txt", "b\n", "Mine, still held")
        self.commit(self.clone, "c.txt", "c\n", "Mine, held too")
        (self.up / "a.txt").write_text("a\n")                         # upstream lands the first, as its own commit
        self.g(self.up, "add", "a.txt")
        self.g(self.up, "commit", "-qm", "Theirs: the same change")
        self.g(self.clone, "fetch", "-q", "origin")
        run_wb("upstream", "track", str(self.clone))
        self.assertIn(f"tracked owner/skills {self.clone} local: 3 held (1 landed), 1 behind", run_wb("upstream"))

    def test_a_sent_pull_request_is_recorded_on_its_clone(self):
        self.auth("owner")
        self.post()
        (sent,) = upstream.tracked()[str(self.clone)]["sent"]
        self.assertEqual({k: sent[k] for k in ("branch", "sha", "number", "url")},
                         {"branch": "fix-x", "sha": self.fix, "number": 7,
                          "url": "https://github.com/a-schaefers/workbench/pull/7"})  # what the fake prints
        self.assertIn("PR #7 sent", run_wb("upstream"))

    def test_workbenchs_own_queued_pull_request_is_sent_as_before(self):
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            row = upstream.add("pr", "a-schaefers/workbench", str(self.body), title="Fix wb", slug="fix-wb")
        with mock.patch.object(patches, "open_pr", side_effect=AssertionError("a tracked clone's send")), \
                mock.patch.object(cli, "_install_kind", return_value="clone"), \
                mock.patch.object(patches, "send", return_value=None) as send:
            self.assertIn(f"sent {row['id']}: sent", run_wb("upstream", "send"))
        send.assert_called_once_with(cli.PKG_ROOT, "clone", "fix-wb", "Fix wb", str(upstream.body_path(row["id"])),
                                     draft=False, anyway=False, approved=True)

    def test_auto_mode_says_it_covers_workbench_and_the_repos_you_have_tracked(self):
        self.assertIn("Workbench, and repos you've tracked (wb upstream)", upstream.SAID["auto"])
        upstream.path().write_text(json.dumps({"mode": "auto"}))
        self.auth("owner")
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            self.assertIn("pushed fix-x to owner/skills", self.post())  # auto: sent, no one asked
        self.assertEqual(upstream.items(), [])


SHA = "a" * 40
NEWER = [{"sha": "c" * 40, "commit": {"committer": {"date": "2026-12-01T10:00:00Z"}, "message": "Rework the cut\n\nmore"}},
         {"sha": "b" * 40, "commit": {"committer": {"date": "2026-11-30T10:00:00Z"}, "message": "Rename a flag"}},
         {"sha": SHA, "commit": {"committer": {"date": "2026-11-20T10:00:00Z"}, "message": "The base"}}]
# gh for the drift tests: it records each call and answers `gh api <endpoint>` from FAKE_DRIFT_API
# ({endpoint: [exit, stdout]}); FAKE_DRIFT_LOGGED_OUT makes it gh without a login
FAKE_DRIFT_GH = r"""import json, os, sys
a = sys.argv[1:]
with open(os.environ["FAKE_DRIFT_CALLS"], "a") as f:
    f.write(json.dumps(a) + "\n")
if os.environ.get("FAKE_DRIFT_LOGGED_OUT"):
    sys.exit("To get started with GitHub CLI, please run:  gh auth login")
code, out = json.load(open(os.environ["FAKE_DRIFT_API"])).get(a[-1], [1, "gh: Not Found (HTTP 404)"])
(sys.stdout if code == 0 else sys.stderr).write(out + "\n")
sys.exit(code)
"""


class UpstreamDrift(Base):
    """`wb upstream drift PATH…` (2026-12-02, the owner: a skill derived from another notes the
    upstream revision it was made from; check whether upstream changed that path since, quickly,
    and never block a job on the network)."""
    SKILL = ("---\nname: cut-lite\ndescription: Cut videos.\nmetadata:\n"
             f"  upstream: owner/skills@{SHA} cut/\n  app: Cutter 0.21.0 (47fe401)\n---\n# Cut\n")

    def setUp(self):
        super().setUp()
        tmp = Path(self.tmp.name)
        self.skill = tmp / "cut-lite"
        (self.skill / "scripts").mkdir(parents=True)
        (self.skill / "references").mkdir()
        (self.skill / "SKILL.md").write_text(self.SKILL)
        (self.skill / "scripts/cut.py").write_text(
            f"#!/usr/bin/env python3\n# upstream: owner/skills@{SHA} cut/\n# app: Cutter 0.21.0 (47fe401)\nprint()\n")
        (self.skill / "references/gotchas.md").write_text(
            f"<!-- upstream: owner/skills@{SHA} cut/ -->\n<!-- app: Cutter 0.21.0 (47fe401) -->\n# Gotchas\n")
        self.asked = []
        self.answers = {f"repos/owner/skills/commits?path=cut&per_page=10": NEWER}

        def api(endpoint, deadline):
            self.asked.append(endpoint)
            return (self.answers[endpoint], None) if endpoint in self.answers else (None, "GitHub: not found")
        self.api = mock.patch.object(upstream, "_api", side_effect=api)

    def test_the_parser_reads_a_skill_md_frontmatter_a_scripts_header_and_a_references_comment(self):
        for f in ("SKILL.md", "scripts/cut.py", "references/gotchas.md"):
            with self.subTest(f):
                self.assertEqual(upstream.declared((self.skill / f).read_text()),
                                 ([("owner/skills", SHA, "cut/")], ["Cutter 0.21.0 (47fe401)"]))

    def test_the_parser_reads_the_yaml_list_form_and_only_a_files_header(self):
        listed = (f"---\nname: x\nmetadata:\n  upstream:\n    - owner/skills@{SHA} cut/\n"
                  f"    - other/tools@{'d' * 40} tools/trim.py\n  app: Cutter 0.21.0\n---\n")
        self.assertEqual(upstream.declared(listed)[0],
                         [("owner/skills", SHA, "cut/"), ("other/tools", "d" * 40, "tools/trim.py")])
        late = "\n" * 15 + f"# upstream: owner/skills@{SHA} cut/\n"     # line 16 of a file without frontmatter
        self.assertEqual(upstream.declared(late), ([], []))
        self.assertEqual(upstream.declared(f"# upstream: owner/skills@{SHA[:12]} cut/\n"), ([], []))  # a full sha only

    def test_an_app_line_counts_only_beside_an_upstream_source(self):
        # the 2026-12-02 review: any file's own `app:` line was reported as an app to compare
        self.assertEqual(upstream.declared("app: my-service\nport: 8080\n"), ([], []))
        self.assertEqual(upstream.declared("---\napp: my-service\n---\n"), ([], []))
        listed = f"# upstream: owner/skills@{SHA} cut/\n# app:\n#  - not an app\n"
        self.assertEqual(upstream.declared(listed), ([("owner/skills", SHA, "cut/")], []))

    def test_a_skill_folder_checks_each_distinct_source_once(self):
        with self.api:
            out = run_wb("upstream", "drift", str(self.skill))
        self.assertEqual(self.asked, ["repos/owner/skills/commits?path=cut&per_page=10"])  # three files, one source
        lines = out.splitlines()
        self.assertEqual(len(lines), 2)                                # the source, the app
        self.assertIn("SKILL.md (+2 more): owner/skills cut/: 2 commits since aaaaaaa (newest 2026-12-01: "
                      "Rework the cut); diff: gh api repos/owner/skills/compare/aaaaaaaaaaaa...cccccccccccc", lines[0])
        self.assertIn("app Cutter 0.21.0 (47fe401) (compare with the installed app's own version)", lines[1])

    def test_a_sha_older_than_the_paths_newest_ten_is_compared_by_its_date(self):
        old = "e" * 40
        (self.skill / "SKILL.md").write_text(self.SKILL.replace(SHA, old))
        self.answers[f"repos/owner/skills/commits/{old}"] = {"sha": old, "commit": {
            "committer": {"date": "2026-11-25T00:00:00Z"}}}
        with self.api:
            out = upstream.drift([self.skill / "SKILL.md"])
        self.assertIn("2 commits since eeeeeee", out[0])                 # the two after Nov 25, not the base

    def test_a_second_run_within_a_day_answers_from_the_cache(self):
        with self.api:
            first = upstream.drift([self.skill])
            again = upstream.drift([self.skill])
        self.assertEqual(first, again)
        self.assertEqual(len(self.asked), 1)
        checks = json.loads((store.home() / "upstream-drift.json").read_text())["checks"]
        self.assertEqual(list(checks), [f"owner/skills@{SHA} cut/"])
        checks[f"owner/skills@{SHA} cut/"]["at"] -= upstream.DRIFT_SECS + 1  # a day later: asked again
        store.write_json(store.home() / "upstream-drift.json", {"checks": checks})
        with self.api:
            upstream.drift([self.skill])
        self.assertEqual(len(self.asked), 2)

    def test_gh_answers_when_it_is_logged_in_else_urllib_unauthenticated(self):
        tmp = Path(self.tmp.name)
        bindir = tmp / "drift-bin"
        bindir.mkdir()
        (bindir / "gh").write_text(f"#!{sys.executable}\n" + FAKE_DRIFT_GH)
        (bindir / "gh").chmod(0o755)
        endpoint = "repos/owner/skills/commits?path=cut&per_page=10"
        (tmp / "drift-api.json").write_text(json.dumps({endpoint: [0, json.dumps(NEWER)]}))
        os.environ.update(PATH=f"{bindir}{os.pathsep}{os.environ['PATH']}", FAKE_DRIFT_CALLS=str(tmp / "drift-calls"),
                          FAKE_DRIFT_API=str(tmp / "drift-api.json"))
        opened = []

        def urlopen(req, timeout):
            opened.append((req.full_url, dict(req.header_items())))
            return io.BytesIO(json.dumps(NEWER[1:]).encode())
        with mock.patch.object(upstream.urllib.request, "urlopen", side_effect=urlopen):
            self.assertIn("2 commits since", upstream.drift([self.skill])[0])  # gh's answer
            self.assertEqual(opened, [])
            self.assertEqual(json.loads((tmp / "drift-calls").read_text().splitlines()[0])[-1], endpoint)
            (store.home() / "upstream-drift.json").unlink()
            os.environ["FAKE_DRIFT_LOGGED_OUT"] = "1"
            self.assertIn("1 commit since", upstream.drift([self.skill])[0])   # urllib's
        ((url, headers),) = opened
        self.assertEqual(url, "https://api.github.com/" + endpoint)
        self.assertFalse({k.lower() for k in headers} & {"authorization", "cookie"})  # no token sent

    def test_offline_is_not_checked_and_never_a_nonzero_exit(self):
        with mock.patch.object(upstream.shutil, "which", return_value=None), \
                mock.patch.object(upstream.urllib.request, "urlopen",
                                  side_effect=urllib.error.URLError("Temporary failure in name resolution")):
            out = run_wb("upstream", "drift", str(self.skill))       # no SystemExit
        self.assertIn("owner/skills cut/: not checked (offline: Temporary failure in name resolution)", out)
        self.assertFalse((store.home() / "upstream-drift.json").exists())  # a failure is never cached
        with self.api:
            self.assertIn("2 commits since", upstream.drift([self.skill])[0])

    def test_a_repo_off_github_is_not_checked_and_a_bad_path_is_the_only_error(self):
        (self.skill / "SKILL.md").write_text(self.SKILL.replace("owner/skills@", "projects.example.org/x/skills@"))
        with self.api:
            out = upstream.drift([self.skill / "SKILL.md"])
        self.assertIn("projects.example.org/x/skills cut/: not checked (not on GitHub)", out[0])
        self.assertEqual(self.asked, [])
        plain = Path(self.tmp.name) / "plain.txt"
        plain.write_text("nothing declared\n")
        self.assertIn("declares no upstream: line", run_wb("upstream", "drift", str(plain)))
        self.assertIn("wb upstream drift PATH", refused("upstream", "drift"))
        self.assertIn("no such file or folder", refused("upstream", "drift", str(Path(self.tmp.name) / "missing")))

    def test_the_summary_counts_a_tracked_clones_changed_sources_from_the_cache_alone(self):
        subprocess.run(["git", "init", "-q", str(self.skill)], check=True)
        subprocess.run(["git", "-C", str(self.skill), "remote", "add", "origin", "https://github.com/me/cut-lite.git"],
                       check=True)
        run_wb("upstream", "track", str(self.skill))
        with self.api:
            upstream.drift([self.skill])
            self.asked.clear()
            out = run_wb("upstream")
        self.assertEqual(self.asked, [])                              # no network
        self.assertIn(f"tracked me/cut-lite {self.skill} no branch local, 1 upstream source changed", out)
        for f in ("SKILL.md", "scripts/cut.py", "references/gotchas.md"):  # the sha bumped: followed
            (self.skill / f).write_text((self.skill / f).read_text().replace(SHA, "f" * 40))
        self.assertNotIn("upstream source changed", run_wb("upstream"))


def npm_doc(**ages) -> dict:
    """An npm registry document: each version (1_2_0=…) released that many days ago."""
    now = time.time()
    times = {v.replace("_", "."): datetime.fromtimestamp(now - d * 86400, timezone.utc).isoformat().replace(
        "+00:00", "Z") for v, d in ages.items()}
    return {"dist-tags": {"latest": max(times, key=toolupdates.vkey)}, "versions": {v: {} for v in times},
            "time": times}


def appimage_elf(upd_info: str) -> bytes:
    """A 64-bit little-endian ELF with AppImage's magic (bytes 8 to 10, `AI` type 2) and an .upd_info
    section holding ``upd_info``: what toolupdates reads of an AppImage, no runtime in it."""
    import struct
    names = b"\0.shstrtab\0.upd_info\0"
    info = upd_info.encode().ljust(1024, b"\0")
    shoff = 64 + len(names) + len(info)
    head = b"\x7fELF" + bytes([2, 1, 1, 0]) + b"AI\x02" + bytes(5)
    head += struct.pack("<HHIQQQIHHHHHH", 2, 62, 1, 0, 0, shoff, 0, 64, 0, 0, 64, 3, 1)
    sec = lambda name, off, size: struct.pack("<IIQQQQIIQQ", name, 3 if name == 1 else 7, 0, 0, off, size, 0, 0, 1, 0)  # noqa: E731
    return head + names + info + bytes(64) + sec(1, 64, len(names)) + sec(11, 64 + len(names), len(info))


class ToolUpdates(Base):
    """Keeping the tools the driver uses up to date (the owner, 2026-12-02: "keeping them up to date
    automatically as part our basic systems including upstream PRs"): `wb upstream outdated` from
    what `wb studio` finds, the ledger and its undo, the health check, studio's daily line and the
    Settings row. No network: the indexes are a fake opener, the remotes local repos."""

    def setUp(self):
        super().setUp()
        tmp = Path(self.tmp.name)
        self.claude = tmp / "claude-config"
        (self.claude / "skills").mkdir(parents=True)
        self.project = tmp / "game"
        (self.project / ".git").mkdir(parents=True)
        os.environ.update(CLAUDE_CONFIG_DIR=str(self.claude), XDG_CONFIG_HOME=str(tmp / "xdg-config"))
        self.servers = {}
        self.asked = []
        self.index = {}

        def get(url, timeout):
            self.asked.append(url)
            if url not in self.index:
                raise toolupdates.ToolError("not found there")
            got = self.index[url]
            if isinstance(got, Exception):
                raise got
            return got
        net = mock.patch.object(toolupdates, "_get_json", side_effect=get)
        net.start()
        self.addCleanup(net.stop)

    def serve(self, **servers):
        self.servers.update(servers)
        (self.claude / ".claude.json").write_text(json.dumps({"mcpServers": self.servers}))

    def outdated(self, fresh=False) -> dict:
        doc = toolupdates.outdated(self.project, fresh=fresh)
        return {r["name"]: r for r in doc["items"]}

    def g(self, d, *a, days=None):
        env = dict(os.environ)
        if days is not None:
            stamp = f"{int(time.time() - days * 86400)} +0000"
            env.update(GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)
        return subprocess.run(["git", "-C", str(d), "-c", "user.email=t@t", "-c", "user.name=t", *a], check=True,
                              capture_output=True, text=True, env=env).stdout.strip()

    def test_the_install_kind_is_read_from_the_commands_shape(self):
        k = toolupdates.classify
        self.assertEqual(k(["npx", "-y", "@acme/paint-mcp@1.2.3", "--port", "0"]),
                         {"kind": "npm", "pkg": "@acme/paint-mcp", "installed": "1.2.3"})
        self.assertEqual(k(["/usr/bin/env", "FOO=1", "bunx", "paint-mcp@latest"]),
                         {"kind": "npm", "pkg": "paint-mcp", "installed": None})       # floats
        self.assertEqual(k(["pnpm", "dlx", "paint-mcp"])["kind"], "npm")
        self.assertEqual(k(["uvx", "--from", "sound-mcp[cli]==0.4.1", "sound-mcp"]),
                         {"kind": "pypi", "pkg": "sound-mcp", "installed": "0.4.1"})
        self.assertEqual(k(["pipx", "run", "sound-mcp"]), {"kind": "pypi", "pkg": "sound-mcp", "installed": None})
        self.assertIn("a container image", k(["docker", "run", "-i", "acme/paint"])["why"])
        self.assertEqual(k(["npx", "-y", "github:acme/paint"])["kind"], "other")
        self.assertIn("isn't on PATH", k(["no-such-tool-here"])["why"])

    def test_an_npx_server_is_offered_the_newest_release_a_week_old_and_a_younger_one_waits(self):
        self.serve(paint={"command": "npx", "args": ["-y", "paint-mcp@1.0.0"]})
        self.index[toolupdates.NPM + "paint-mcp"] = npm_doc(**{"1_0_0": 60, "1_1_0": 20, "1_2_0": 2, "2_0_0-rc_1": 1})
        row = self.outdated()["paint"]
        self.assertEqual((row["state"], row["to"]), ("update", "1.1.0"))
        self.assertIn("paint (MCP server, npm, Claude Code): 1.0.0 → 1.1.0 (1.2.0 waits until ", row["line"])
        self.index[toolupdates.NPM + "paint-mcp"] = npm_doc(**{"1_0_0": 60, "1_2_0": 2})
        row = self.outdated(fresh=True)["paint"]
        self.assertEqual(row["state"], "waiting")
        self.assertIn("1.0.0, waiting: 1.2.0 waits until ", row["line"])

    def test_the_indexes_are_asked_once_a_day_and_a_package_both_drivers_run_once(self):
        self.serve(paint={"command": "npx", "args": ["-y", "paint-mcp@1.0.0"]})
        Path(os.environ["WB_OPENCODE_CONFIG"]).write_text(json.dumps({"mcp": {"servers": {
            "paint": {"type": "local", "command": ["npx", "-y", "paint-mcp@1.0.0"]}}}}))
        self.index[toolupdates.NPM + "paint-mcp"] = npm_doc(**{"1_0_0": 60, "1_1_0": 20})
        row = self.outdated()["paint"]
        self.assertEqual(row["drivers"], ["Claude Code", "OpenCode"])
        self.assertEqual(len(self.asked), 1)
        self.outdated()
        self.assertEqual(len(self.asked), 1)                           # the day's cache
        doc = json.loads(toolupdates.cache_path().read_text())
        doc["checks"]["npm:paint-mcp"]["at"] -= toolupdates.CACHE_SECS + 1
        toolupdates.cache_path().write_text(json.dumps(doc))
        self.outdated()
        self.assertEqual(len(self.asked), 2)                           # a day later: asked again

    def test_the_live_trials_servers_read_as_their_packages_a_rebuilt_flatpak_says_so_and_workbench_is_left_out(self):
        # the live trial of 2026-12-03 on the owner's machine: a uvx line with uv's own valued
        # options read `first-index` as the package; a server unpacked into a folder (node
        # <dir>/dist/index.js, a package.json, no checkout) read "installed by hand"; a Flatpak
        # rebuilt at the same version said "0.3.0 → 0.3.0"; workbench's own clone was a tool
        uvx = ["uvx", "--isolated", "--index-strategy", "first-index", "--keyring-provider", "disabled",
               "--exclude-newer", "2026-11-16T18:00:00Z", "--link-mode", "copy", "--a-later-uv-option", "x",
               "--from", "godot-ai==4.4.2",
               "godot-ai", "attach", "--port", "8000"]
        self.assertEqual(toolupdates.classify(uvx), {"kind": "pypi", "pkg": "godot-ai", "installed": "4.4.2"})
        tmp = Path(self.tmp.name)
        pkg = tmp / "servers" / "tiled-mcp"
        (pkg / "dist").mkdir(parents=True)
        (pkg / "dist" / "index.js").write_text("")
        (pkg / "package.json").write_text(json.dumps({"name": "tiled-mcp", "version": "0.1.0"}))
        node = shutil.which("node") or shutil.which("python3")
        got = toolupdates.classify([node, str(pkg / "dist" / "index.js")])
        if os.path.basename(node).startswith("node"):
            self.assertEqual((got["kind"], got["pkg"], got["installed"]), ("npm", "tiled-mcp", "0.1.0"))
        (pkg / "package.json").write_text(json.dumps({"name": "x", "version": "1.0.0", "private": True}))
        self.assertEqual(toolupdates.classify([node, str(pkg / "dist" / "index.js")])["kind"], "other")
        it = {"name": "AniCraft", "what": "app", "kind": "flatpak", "id": "ai.x.anicraft", "installed": "0.3.0"}
        self.assertEqual(toolupdates.judge(it, {"updates": {"ai.x.anicraft": "0.3.0"}}, None, time.time()),
                         {"state": "update", "to": "0.3.0 (a new build)"})
        self.assertEqual(toolupdates.judge(it, {"updates": {}}, None, time.time()), {"state": "ok"})
        skills = self.claude / "skills"
        (skills / "workbench").symlink_to(toolupdates.OWN / "skill" / "workbench")
        self.assertNotIn(toolupdates.OWN.name, [i["name"] for i in toolupdates.inventory(self.project)
                                               if i["kind"] == "git"])

    def test_node_from_a_tool_managers_clone_is_never_the_servers_checkout_but_a_projects_venv_and_build_are(self):
        # the nightly of 2026-12-03 on macOS: /opt/homebrew is Homebrew's own git clone, so `node`
        # (its Cellar, which the clone ignores) read as a checkout of /opt/homebrew and the server
        # was offered Homebrew's commits; nvm, pyenv and asdf are clones that ignore their installs too
        tmp = Path(self.tmp.name)
        def repo(d, ignore, tracked=()):
            d.mkdir(parents=True, exist_ok=True)
            self.g(d, "init", "-q")
            (d / ".gitignore").write_text(ignore)
            for t in tracked:
                (d / t).parent.mkdir(parents=True, exist_ok=True)
                (d / t).write_text("x\n")
            self.g(d, "add", "-A")
            self.g(d, "commit", "-qm", "init")
            return d
        def exe(p):
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("#!/bin/sh\n")
            p.chmod(0o755)
            return p
        def package(d, name):
            (d / "dist").mkdir(parents=True)
            (d / "dist" / "index.js").write_text("")
            (d / "package.json").write_text(json.dumps({"name": name, "version": "0.1.0"}))
            return str(d / "dist" / "index.js")
        brew = repo(tmp / "homebrew", "/*\n!/.gitignore\n!/bin\n/bin/*\n!/bin/brew\n!/Library/\n",
                    ["bin/brew", "Library/Homebrew/brew.sh"])
        (brew / "bin" / "node").symlink_to(exe(brew / "Cellar" / "node" / "9.9.9" / "bin" / "node"))
        nvm_node = exe(repo(tmp / ".nvm", "/versions\n", ["nvm.sh"]) / "versions" / "node" / "v22" / "bin" / "node")
        unpacked = package(tmp / "servers" / "tiled-mcp", "tiled-mcp")
        global_pkg = package(brew / "lib" / "node_modules" / "paint-mcp", "paint-mcp")
        proj = repo(tmp / "proj", ".venv/\ndist/\n", ["server.py"])
        venv_py = exe(proj / ".venv" / "bin" / "python")
        (proj / ".venv" / "pyvenv.cfg").write_text("home = /usr/bin\n")
        (proj / "dist").mkdir()
        (proj / "dist" / "index.js").write_text("")
        k = toolupdates.classify
        with mock.patch.dict(os.environ, {"PATH": f"{brew / 'bin'}{os.pathsep}{os.environ['PATH']}"}):
            got = k(["node", unpacked])
            self.assertEqual((got["kind"], got.get("pkg")), ("npm", "tiled-mcp"))
            got = k([str(nvm_node), unpacked])
            self.assertEqual((got["kind"], got.get("pkg")), ("npm", "tiled-mcp"))
            got = k(["node", global_pkg])                              # npm -g under Homebrew's prefix
            self.assertEqual((got["kind"], got.get("pkg")), ("npm", "paint-mcp"))
            self.assertNotEqual(k(["node"]).get("kind"), "git")
            real = os.path.realpath(proj)
            self.assertEqual(k([str(venv_py), "-m", "server"]), {"kind": "git", "dir": real})
            self.assertEqual(k(["node", str(proj / "dist" / "index.js")]), {"kind": "git", "dir": real})

    def test_an_unpinned_uvx_server_is_offered_a_pin_from_pypi(self):
        Path(os.environ["WB_OPENCODE_CONFIG"]).write_text(json.dumps({"mcp": {"servers": {
            "sound": {"type": "local", "command": ["uvx", "sound-mcp"]}}}}))
        day = lambda d: datetime.fromtimestamp(time.time() - d * 86400, timezone.utc).isoformat()  # noqa: E731
        self.index[toolupdates.PYPI + "sound-mcp/json"] = {"releases": {
            "1.0": [{"upload_time_iso_8601": day(90)}], "2.0": [{"upload_time_iso_8601": day(30)}],
            "2.1": [{"upload_time_iso_8601": day(10), "yanked": True}], "3.0b1": [{"upload_time_iso_8601": day(9)}]}}
        row = self.outdated()["sound"]
        self.assertEqual((row["state"], row["to"]), ("update", "2.0"))
        self.assertIn("sound (MCP server, pypi, OpenCode): unpinned → 2.0, pin it", row["line"])

    def test_an_index_that_cant_be_reached_is_not_checked_and_never_cached(self):
        self.serve(paint={"command": "npx", "args": ["-y", "paint-mcp@1.0.0"]})
        self.index[toolupdates.NPM + "paint-mcp"] = toolupdates.ToolError("offline: no route to host")
        row = self.outdated()["paint"]
        self.assertEqual(row["line"], "paint (MCP server, npm, Claude Code): not checked (offline: no route to host)")
        self.assertNotIn("npm:paint-mcp", json.loads(toolupdates.cache_path().read_text())["checks"])
        self.outdated()
        self.assertEqual(len(self.asked), 2)                           # asked again next time

    def test_a_server_run_from_a_checkout_is_fetched_without_hooks_and_offered_commits_a_week_old(self):
        tmp = Path(self.tmp.name)
        remote, work, server = tmp / "remote.git", tmp / "work", tmp / "server"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
        subprocess.run(["git", "clone", "-q", str(remote), str(work)], check=True, capture_output=True)
        (work / "index.js").write_text("1\n")
        self.g(work, "add", ".")
        self.g(work, "commit", "-qm", "first", days=40)
        self.g(work, "push", "-q", "origin", "HEAD:main")
        subprocess.run(["git", "clone", "-q", str(remote), str(server)], check=True, capture_output=True)
        for n, days in ((2, 20), (3, 2)):
            (work / "index.js").write_text(f"{n}\n")
            self.g(work, "commit", "-qam", f"change {n}", days=days)
        aged = self.g(work, "rev-parse", "HEAD~1")
        self.g(work, "push", "-q", "origin", "HEAD:main")
        ran = tmp / "hook-ran"
        hook = server / ".git" / "hooks" / "reference-transaction"
        hook.write_text(f"#!/bin/sh\ntouch {ran}\n")
        hook.chmod(0o755)
        self.serve(sprites={"command": "node", "args": [str(server / "index.js")]})
        row = self.outdated()["sprites"]
        self.assertFalse(ran.exists())                                 # no hook of theirs ran
        self.assertEqual((row["kind"], row["state"], row["to"]), ("git", "update", aged[:7]))
        self.assertIn("→ " + aged[:7] + " (1 commit; 1 newer wait until ", row["line"])
        self.assertEqual((server / "index.js").read_text(), "1\n")     # their files and branch as they were

    def test_a_skill_linked_into_a_clone_is_the_clones_and_a_skills_folder_in_dotfiles_is_a_copy(self):
        tmp = Path(self.tmp.name)
        clone = tmp / "skills-clone"
        (clone / "cut").mkdir(parents=True)
        (clone / "cut" / "SKILL.md").write_text("---\nname: cut\ndescription: Cut.\n---\n")
        subprocess.run(["git", "init", "-q", str(clone)], check=True)
        (self.claude / "skills" / "cut").symlink_to(clone / "cut")
        (self.claude / "skills" / "mine").mkdir()
        (self.claude / "skills" / "mine" / "SKILL.md").write_text("---\nname: mine\ndescription: Mine.\n---\n")
        subprocess.run(["git", "init", "-q", str(self.claude)], check=True)   # the user's dotfiles repo
        items = {it["key"]: it for it in toolupdates.inventory(self.project)}
        self.assertEqual(items[f"git:{clone}"]["also"], ["cut"])
        self.assertEqual(items["copy:mine"]["kind"], "copy")
        self.assertNotIn(f"git:{self.claude}", items)

    def test_a_hold_is_said_beside_its_release_until_a_newer_one_comes(self):
        self.serve(paint={"command": "npx", "args": ["-y", "paint-mcp@1.0.0"]})
        self.index[toolupdates.NPM + "paint-mcp"] = npm_doc(**{"1_0_0": 60, "1_1_0": 20})
        self.assertIn("held paint 1.1.0: opens a port on 0.0.0.0",
                      run_wb("upstream", "hold", "paint", "1.1.0", "--why", "opens a port on 0.0.0.0"))
        row = self.outdated()["paint"]
        self.assertEqual(row["line"], "paint (MCP server, npm, Claude Code): held: opens a port on 0.0.0.0 (1.1.0)")
        self.index[toolupdates.NPM + "paint-mcp"] = npm_doc(**{"1_0_0": 60, "1_1_0": 20, "1_1_1": 8})
        row = self.outdated(fresh=True)["paint"]
        self.assertEqual((row["state"], row["to"]), ("update", "1.1.1"))

    def test_a_hold_on_one_release_never_holds_a_later_one_however_alike_its_version(self):
        # `to[:7]` matched 10.11.12's hold to 10.11.13 and 2025.1.3's to 2025.1.10 (the review of
        # 2026-12-03); a checkout's sha still matches however short either is written
        self.serve(paint={"command": "npx", "args": ["-y", "paint-mcp@10.11.11"]})
        self.index[toolupdates.NPM + "paint-mcp"] = npm_doc(**{"10_11_11": 60, "10_11_12": 20})
        run_wb("upstream", "hold", "paint", "10.11.12", "--why", "phones home")
        self.assertEqual(self.outdated()["paint"]["state"], "held")
        self.index[toolupdates.NPM + "paint-mcp"] = npm_doc(**{"10_11_11": 60, "10_11_12": 20, "10_11_13": 8})
        row = self.outdated(fresh=True)["paint"]
        self.assertEqual((row["state"], row["to"]), ("update", "10.11.13"))
        same = toolupdates._same_release
        self.assertFalse(same("npm", "2025.1.10", "2025.1.3"))
        self.assertFalse(same("npm", "abcdef12", "abcdef1"))           # a version, however hex
        self.assertTrue(same("git", "abcdef1", "abcdef1234567890"))
        self.assertFalse(same("git", "abcdef2", "abcdef1234567890"))

    def test_a_library_skill_followed_upstream_is_said_changed_no_longer(self):
        # the seed's sha never moved: `wb skill patch` writes no trailer, so a seed once changed
        # upstream was said changed every day after (the review of 2026-12-03)
        lib = Path(os.environ["WB_SKILLS"])
        (lib / "cut").mkdir(parents=True)
        self.g(lib, "init", "-q")
        (lib / "cut" / "SKILL.md").write_text("---\nname: cut\ndescription: Cut.\n---\n")
        self.g(lib, "add", "-A")
        self.g(lib, "commit", "-qm", "cut: imported\n\nSource: https://github.com/acme/skills/tree/main/cut@aaaaaaa1, MIT",
               days=30)
        asked = []

        def gh(repo, sha, path, deadline):
            asked.append(sha)
            return {"commits": 0 if sha in ("bbbbbbb2", "ccccccc3") else 2, "more": False, "head": "ccccccc3",
                    "date": "2026-11-20", "subject": "faster cuts"}
        with mock.patch.object(upstream, "_ask_github", side_effect=gh):
            row = self.outdated()["cut"]
            self.assertEqual((row["state"], row["sha"]), ("read", "aaaaaaa1"))
            # followed by hand, `Source:` in a one-line message's subject
            (lib / "cut" / "SKILL.md").write_text("---\nname: cut\ndescription: Cut faster.\n---\n")
            self.g(lib, "commit", "-qam", "cut: followed upstream, Source: https://github.com/acme/skills/tree/main/cut@bbbbbbb2",
                   days=2)
            row = self.outdated()["cut"]
            self.assertEqual((row["state"], row["sha"]), ("ok", "bbbbbbb2"))
            # or nothing worth re-applying: the driver's record moves it all the same
            with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
                run_wb("upstream", "record", "cut", "--from", "bbbbbbb2", "--to", "ccccccc3", "--how", "true")
            row = self.outdated()["cut"]
            self.assertEqual((row["state"], row["sha"]), ("ok", "ccccccc3"))
        self.assertEqual(asked, ["aaaaaaa1", "bbbbbbb2", "ccccccc3"])

    def test_an_index_still_asking_at_the_budget_never_holds_the_exit(self):
        # a pool's threads are joined at exit: a dribbling index kept `wb upstream outdated` 12 s
        # past a 2 s budget (the review of 2026-12-03)
        root = str(Path(__file__).resolve().parent.parent)
        code = ("import sys, time; sys.path.insert(0, sys.argv[1]); from workbench import toolupdates as t; "
                "got = t._run_all([('slow', time.sleep, (30,)), ('quick', lambda: {'v': 1}, ())], 1.0); "
                "print(sorted(got))")
        t0 = time.monotonic()
        r = subprocess.run([sys.executable, "-c", code, root], capture_output=True, text=True, timeout=60)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "['quick']"), r.stderr)
        self.assertLess(time.monotonic() - t0, 15)

    def test_an_answer_dribbled_past_its_time_is_not_waited_for(self):
        class Slow:  # a byte each 0.2 s for 5 s: each read is in time, the whole answer isn't
            left = 25

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, n):
                time.sleep(0.2)
                self.left -= 1
                return b" " if self.left > 0 else b""
        with mock.patch.object(toolupdates.urllib.request, "urlopen", return_value=Slow()):
            t0 = time.monotonic()
            with self.assertRaisesRegex(toolupdates.ToolError, "no whole answer in 1 s"):
                REAL_GET_JSON("https://index.invalid/x", 1.0)
        self.assertLess(time.monotonic() - t0, 3)

    def test_the_ledger_records_an_update_and_its_undo_runs_from_the_drivers_shell_once(self):
        mark = Path(self.tmp.name) / "undone"
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            out = run_wb("upstream", "record", "paint", "--from", "1.0.0", "--to", "1.1.0", "--how", f"touch {mark}")
        uid = re.search(r"recorded ([0-9a-f]{6}): paint 1\.0\.0 → 1\.1\.0", out).group(1)
        self.assertIn(f"{uid}  ", run_wb("upstream", "revert"))
        self.assertIn(f"undo {uid} (paint 1.1.0 → 1.0.0: touch {mark})", run_wb("upstream", "revert", uid))
        self.assertFalse(mark.exists())                                # printed, not run
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            out = run_wb("upstream", "revert", uid, "--run", "--why", "its health check failed")
        self.assertTrue(mark.exists())
        self.assertIn(f"undone {uid}", out)
        held = json.loads(toolupdates.cache_path().read_text())["held"]["paint"]
        self.assertEqual((held["version"], held["why"]), ("1.1.0", "its health check failed"))
        self.assertIn("undone already", refused("upstream", "revert", uid, "--run"))
        rows = [json.loads(x) for x in toolupdates.ledger_path().read_text().splitlines()]
        self.assertEqual([(r["name"], r["from"], r["to"], r.get("reverts")) for r in rows],
                         [("paint", "1.0.0", "1.1.0", None), ("paint", "1.1.0", "1.0.0", uid)])

    def test_an_agent_and_the_web_servers_children_neither_check_record_pin_nor_undo(self):
        # the two that change the machine (the review of 2026-12-03): revert --run runs the
        # ledger's undo through a shell, pin writes OpenCode's config
        mark = Path(self.tmp.name) / "undone"
        row = store.append_jsonl(toolupdates.ledger_path(), {"id": "abc123", "name": "paint", "from": "1.0.0",
                                                            "to": "1.1.0", "how": f"touch {mark}", "at": store.now()})
        cfg = Path(os.environ["WB_OPENCODE_CONFIG"])
        doc = json.loads(cfg.read_text())
        doc["mcp"] = {"servers": {"paint": {"type": "local", "command": ["npx", "-y", "paint-mcp@1.0.0"]}}}
        cfg.write_text(json.dumps(doc))
        before = cfg.read_text()
        for env in ({"WB_TASK": "t1"}, {"WB_ACTOR": "web"}):
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                for argv in (("upstream", "outdated"), ("upstream", "health", "paint"),
                             ("upstream", "record", "paint", "--from", "1", "--to", "2", "--how", "true"),
                             ("upstream", "hold", "paint", "2", "--why", "x"),
                             ("upstream", "revert", row["id"], "--run"),
                             ("upstream", "pin", "paint", "--from", "paint-mcp@1.0.0", "--to", "paint-mcp@1.1.0")):
                    self.assertIn("the driver's own shell runs this", refused(*argv))
        self.assertEqual(self.asked, [])
        self.assertFalse(mark.exists())
        self.assertEqual(cfg.read_text(), before)
        self.assertEqual(len(toolupdates.ledger()), 1)
        self.assertFalse(toolupdates.cache_path().exists())

    def test_health_starts_a_server_as_its_config_does_and_prints_no_environment_value(self):
        fake = str(Path(__file__).resolve().parent / "fake_mcp.py")
        # the server starts only with its config's environment, ${VAR} expanded as Claude Code does
        needs = (f"import os, runpy, sys; sys.argv = [{fake!r}, 'lookup', 'search']; "
                 f"os.environ.get('NEEDED') == 'here' or sys.exit(3); runpy.run_path({fake!r}, run_name='__main__')")
        os.environ["TOOL_TEST_NEEDED"] = "here"
        self.serve(lookup={"command": sys.executable, "args": ["-c", needs],
                           "env": {"NEEDED": "${TOOL_TEST_NEEDED}", "WB_TEST_SECRET_TOKEN": "s3cr3t-value"}},
                   mute={"command": sys.executable, "args": ["-c", "import time; time.sleep(30)"]})
        out = run_wb("upstream", "health", "lookup")
        self.assertRegex(out, r"healthy: lookup \(MCP server, Claude Code\): 2 tools in \d")
        self.assertNotIn("s3cr3t", out)
        with mock.patch.object(toolupdates, "HEALTH_SECS", 1.0):
            err = io.StringIO()
            with contextlib.redirect_stdout(err), self.assertRaises(SystemExit) as e:
                cli.main(["upstream", "health", "mute"])
        self.assertEqual(e.exception.code, 1)
        self.assertIn("unhealthy: mute (MCP server, Claude Code): initialize: no answer in 1 s", err.getvalue())

    def test_health_parses_a_skill_and_asks_a_command_its_version(self):
        (self.claude / "skills" / "cut").mkdir()
        (self.claude / "skills" / "cut" / "SKILL.md").write_text("---\nname: cut\ndescription: Cut videos.\n---\n")
        (self.claude / "skills" / "broken").mkdir()
        (self.claude / "skills" / "broken" / "SKILL.md").write_text("no front matter\n")
        bindir = Path(self.tmp.name) / "bin"
        bindir.mkdir()
        (bindir / "sprite-cli").write_text("#!/bin/sh\necho sprite-cli 4.2\n")
        (bindir / "sprite-cli").chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": f"{bindir}:{os.environ['PATH']}"}):
            self.assertEqual(toolupdates.health("cut", self.project), (["healthy: cut (skill): SKILL.md parses"], True))
            self.assertFalse(toolupdates.health("broken", self.project)[1])
            self.assertEqual(toolupdates.health("sprite-cli", self.project),
                             (["healthy: sprite-cli (command): answers --version: sprite-cli 4.2"], True))

    def test_wb_studio_says_the_tools_line_from_the_cache_at_most_once_a_day(self):
        self.assertEqual(toolupdates.studio_line(), "Tools: not checked today (wb upstream outdated)")
        self.assertIsNone(toolupdates.studio_line())                   # once a day
        doc = toolupdates.read_cache()
        doc.update(at=store.now(), counts={"update": 2, "read": 1}, said_day="2000-01-01")
        toolupdates.cache_path().write_text(json.dumps(doc))
        self.assertEqual(toolupdates.studio_line(mark=False), "Tools: 3 updates (wb upstream outdated)")
        doc["counts"] = {"update": 0, "read": 0}
        toolupdates.cache_path().write_text(json.dumps(doc))
        self.assertIsNone(toolupdates.studio_line())                   # nothing due: nothing said
        self.assertEqual(self.asked, [])                               # never the network

    def test_keep_tools_up_to_date_is_a_settings_row_written_through_wb_studio_and_logged(self):
        row = next(r for r in settings.rows(fresh=True) if r["key"] == "tool-updates")
        self.assertEqual((row["label"], row["value"], [c["value"] for c in row["choices"]]),
                         ("Keep tools up to date", "auto", ["auto", "ask", "off"]))
        self.assertIn("Keep tools up to date: tell me first, was automatically", run_wb("studio", "updates", "ask"))
        self.assertEqual(json.loads((Path(os.environ["WB_STUDIO"]) / "studio.json").read_text())["tool_updates"], "ask")
        rows, _ = store.read_jsonl(store.home() / "settings-changes.jsonl")
        self.assertEqual({k: rows[-1][k] for k in ("key", "label", "from", "to")},
                         {"key": "tool-updates", "label": "Keep tools up to date", "from": "auto", "to": "ask"})
        doc = toolupdates.outdated(self.project)
        self.assertEqual(doc["mode"], "ask")
        # its words name the driver from the driver's state, never the install's guess (the review
        # of 2026-12-03: "Claude updates…" under OpenCode)
        for drv, who in (("opencode", "OpenCode"), ("claude-code", "Claude")):
            with mock.patch.object(settings.chat, "driver_state", return_value={"driver": drv}):
                row = next(r for r in settings.rows(fresh=True) if r["key"] == "tool-updates")
            self.assertTrue(row["choices"][0]["says"].startswith(f"{who} updates the tools it uses"), row["choices"][0])
        self.assertTrue(toolupdates.report(doc)[0].startswith("Tools (keep up to date: tell me first): 0 updates"))

    def test_an_opencode_servers_pin_moves_through_wbs_own_config_writer_and_only_one_word(self):
        cfg = Path(os.environ["WB_OPENCODE_CONFIG"])
        doc = json.loads(cfg.read_text())
        doc["mcp"] = {"servers": {"paint": {"type": "local", "command": ["npx", "-y", "paint-mcp@1.0.0"],
                                            "environment": {"TOKEN": "{env:PAINT_TOKEN}"}}}}
        cfg.write_text(json.dumps(doc))
        out = run_wb("upstream", "pin", "paint", "--from", "paint-mcp@1.0.0", "--to", "paint-mcp@1.1.0")
        self.assertIn("its undo: wb upstream pin paint --from paint-mcp@1.1.0 --to paint-mcp@1.0.0", out)
        got = json.loads(cfg.read_text())
        self.assertEqual(got["mcp"]["servers"]["paint"]["command"], ["npx", "-y", "paint-mcp@1.1.0"])
        self.assertEqual(got["provider"], doc["provider"])            # the rest of the file as it was
        self.assertEqual(got["mcp"]["servers"]["paint"]["environment"], {"TOKEN": "{env:PAINT_TOKEN}"})
        self.assertIn("words 'paint-mcp@9.9.9', not one", refused("upstream", "pin", "paint", "--from", "paint-mcp@9.9.9",
                                                                  "--to", "x"))
        self.assertEqual(json.loads(cfg.read_text()), got)              # a refusal writes nothing

    def test_a_derived_skill_whose_upstream_changed_is_one_to_read_and_reapply_by_hand(self):
        skill = self.claude / "skills" / "cut-lite"
        skill.mkdir()
        (skill / "SKILL.md").write_text(UpstreamDrift.SKILL)
        api = mock.patch.object(upstream, "_api", return_value=(NEWER, None))
        with api:
            row = self.outdated()["cut-lite"]
        self.assertEqual(row["state"], "read")
        self.assertIn("owner/skills cut/: 2 since aaaaaaa (re-apply by hand: wb upstream drift", row["line"])


    # --- apps and commands that aren't Flatpaks (the owner, 2026-12-03: "it would be nice to support
    # non flatpak versions as well though, like if the apps were just found plain on the normal path
    # … if homebrew installed it or if pacman or apt had installed it")

    def native(self, apps=(), commands=(), fakes=None) -> tuple[Path, Path]:
        """found.json naming ``apps`` (name, Exec) and ``commands``; their desktop entries in a
        folder of the test's; a PATH of only git and the fake managers ``fakes`` ({name: sh body}),
        each logging its argv (and HOMEBREW_NO_AUTO_UPDATE) to calls.log."""
        tmp = Path(self.tmp.name)
        bindir, apps_dir, log = tmp / "fakebin", tmp / "applications", tmp / "calls.log"
        bindir.mkdir(exist_ok=True)
        apps_dir.mkdir(exist_ok=True)
        if not (bindir / "git").exists():
            (bindir / "git").symlink_to(shutil.which("git"))
        for name, body in (fakes or {}).items():
            (bindir / name).write_text(f'#!/bin/sh\necho "{name} $* ${{HOMEBREW_NO_AUTO_UPDATE:-}}" >> {log}\n{body}\n')
            (bindir / name).chmod(0o755)
        items = []
        for name, exe in apps:
            (apps_dir / f"{name.lower().replace(' ', '-')}.desktop").write_text(
                f"[Desktop Entry]\nType=Application\nName={name}\nExec={exe}\nCategories=Graphics;2DGraphics;\n")
            items.append({"name": name, "group": "pictures", "how": ["app"]})
        items += [{"name": c, "group": "video", "how": ["command"]} for c in commands]
        store.write_json(studio.found_path(), {"v": 1, "items": items})
        patcher = mock.patch.object(studio, "apps", lambda text="": studio.desktop_apps([apps_dir], text))
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.dict(os.environ, {"PATH": str(bindir)})
        patcher.start()
        self.addCleanup(patcher.stop)
        for k in [k for k in os.environ if k.startswith("HOMEBREW_")]:
            # a runner's own brew never answers for the fakes, and its HOMEBREW_NO_AUTO_UPDATE=1
            # landed in calls.log as one more word of pacman's argv (CI's shard 1, 2026-12-03)
            patcher = mock.patch.dict(os.environ)
            patcher.start()
            self.addCleanup(patcher.stop)
            os.environ.pop(k)
        return bindir, log

    def exe(self, rel: str, data: bytes = b"#!/bin/sh\n") -> Path:
        f = Path(self.tmp.name) / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)
        f.chmod(0o755)
        return Path(os.path.realpath(f))  # what the managers are asked: macOS's /var is /private/var

    def test_an_app_pacman_installed_names_the_users_own_upgrade_and_each_manager_is_asked_once(self):
        usr = Path(os.path.realpath(self.tmp.name)) / "usr" / "bin"
        blender, aseprite, sfxr = self.exe("usr/bin/blender"), self.exe("usr/bin/aseprite"), self.exe("usr/bin/sfxr-qt")
        ffmpeg, ffprobe, mixxx = self.exe("usr/bin/ffmpeg"), self.exe("usr/bin/ffprobe"), self.exe("usr/bin/mixxx")
        ldtk = self.exe("opt/ldtk/ldtk")
        owned = {blender: "blender 4.5.1-1", aseprite: "aseprite-git 1.3.18.r15.g809ca08-1",
                 sfxr: "sfxr-qt-bin 1.5.1-2", ffmpeg: "ffmpeg 2:9.1-1", ffprobe: "ffmpeg 2:9.1-1", mixxx: "mixxx 2.5.6-8"}
        qo = "\n".join(f'  {f}) echo "{f} is owned by {o}";;' for f, o in owned.items())
        bindir, log = self.native(
            apps=[("Blender", "blender %f"), ("Aseprite", f"env GDK_BACKEND=x11 {aseprite} %U"), ("SFXR Qt", "sfxr-qt"),
                  ("Mixxx", 'sh -c "pasuspender -- mixxx || mixxx"'), ("LDtk", f"{ldtk} %U")],
            commands=["ffmpeg", "ffprobe"],
            fakes={"pacman": f'if [ "$1" = -Qmq ]; then printf "aseprite-git\\nsfxr-qt-bin\\n"; exit 0; fi\n'
                             f'shift; for p; do case "$p" in\n{qo}\n  *) echo "error: No package owns $p" >&2;;\n'
                             f'esac; done',
                   "checkupdates": 'echo "blender 4.5.1-1 -> 4.5.2-1"; echo "cef 1-1 -> 2-1"',
                   "yay": 'echo "sfxr-qt-bin 1.5.1-2 -> 1.6.0-1 [3d]"'})
        for name in ("blender", "sfxr-qt", "ffmpeg", "ffprobe", "mixxx"):
            (bindir / name).symlink_to(usr / name)
        rows = self.outdated()
        self.assertEqual((rows["Blender"]["kind"], rows["Blender"]["state"]), ("pacman", "user"))
        self.assertEqual(rows["Blender"]["line"],
                         "Blender (app, pacman): 4.5.1-1 → 4.5.2-1, the user runs: sudo pacman -Syu")
        self.assertEqual(rows["SFXR Qt"]["line"], "SFXR Qt (app, aur): 1.5.1-2 → 1.6.0-1, the user runs: yay -Syu")
        self.assertIn("aseprite-git is built from its repo's newest commit: it follows the repo (yay -Syu --devel",
                      rows["Aseprite"]["line"])
        self.assertEqual((rows["ffmpeg"]["state"], rows["ffmpeg"]["also"]), ("ok", ["ffprobe"]))  # one package, once
        self.assertEqual(rows["Mixxx"]["pkg"], "mixxx")               # the app's word in its shell line
        self.assertIn(f"LDtk (app): not checked (installed by hand ({ldtk}): the driver reads the app's own site)",
                      rows["LDtk"]["line"])
        calls = log.read_text().splitlines()
        self.assertEqual(sorted(c.split()[0] for c in calls), ["checkupdates", "pacman", "pacman", "yay"], calls)
        qo = next(c for c in calls if c.startswith("pacman -Qo"))
        self.assertEqual(len([w for w in qo.split() if w.startswith("/")]), 7)  # all seven files in one call
        self.assertNotIn("-Sy", log.read_text())
        doc = toolupdates.read_cache()
        self.assertEqual(doc["counts"]["user"], 2)
        self.assertNotIn("updates", toolupdates.studio_line(mark=False) or "")   # the user's: no daily nudge
        self.outdated()
        self.assertEqual(sum(c.startswith("checkupdates") for c in log.read_text().splitlines()), 1)  # a day's cache
        (bindir / "checkupdates").unlink()
        rows = self.outdated(fresh=True)
        self.assertEqual(rows["Blender"]["line"],
                         "Blender (app, pacman): not checked (checkupdates isn't installed: pacman-contrib)")

    def test_on_debian_dpkg_owns_the_app_apt_lists_its_update_and_a_snap_refreshes_itself(self):
        krita = self.exe("usr/bin/krita")
        snap_root = Path(self.tmp.name) / "snap"
        inkscape = snap_root / "bin" / "inkscape"
        inkscape.parent.mkdir(parents=True)
        inkscape.symlink_to(self.exe("usr/bin/snap-launcher"))       # /snap/bin/<name> links to snapd itself
        bindir, log = self.native(
            apps=[("Krita", f"{krita} %U"), ("Inkscape", f"env BAMF_DESKTOP_FILE_HINT=x.desktop {inkscape} %F")],
            fakes={"dpkg-query": f'if [ "$1" = -S ]; then echo "krita:amd64: {krita}"; '
                                 f'echo "dpkg-query: no path found matching pattern" >&2; exit 1; fi\n'
                                 f'echo "krita 1:5.2.2+dfsg-2"',
                   "apt": 'echo "WARNING: apt does not have a stable CLI interface." >&2; echo "Listing..."\n'
                          'echo "krita/noble-updates 1:5.2.3+dfsg-1 amd64 [upgradable from: 1:5.2.2+dfsg-2]"',
                   "snap": 'if [ "$1" = list ]; then printf "Name Version Rev Tracking Publisher Notes\\n'
                           'inkscape 1.4 100 latest/stable inkscape* -\\n"; exit 0; fi\n'
                           'printf "Name Version Rev Size Publisher Notes\\ninkscape 1.4.1 110 120MB inkscape* -\\n"'})
        with mock.patch.object(toolupdates, "SNAP_ROOTS", (f"{snap_root}/",)):
            rows = self.outdated()
        self.assertEqual(rows["Krita"]["line"], "Krita (app, dpkg): 1:5.2.2+dfsg-2 → 1:5.2.3+dfsg-1, the user runs: "
                                                "sudo apt update && sudo apt install --only-upgrade krita "
                                                "(as of the last apt update)")
        self.assertEqual(rows["Inkscape"]["line"], "Inkscape (app, snap): 1.4 → 1.4.1, snapd refreshes it itself "
                                                   "(sudo snap refresh inkscape now)")
        self.assertNotIn("refresh inkscape", log.read_text())        # only `snap refresh --list`

    def test_a_homebrew_formula_is_the_drivers_to_upgrade_with_no_undo_and_a_mac_apps_feed_is_its_own(self):
        prefix = Path(self.tmp.name) / "brew"
        real = self.exe("brew/Cellar/ffmpeg/7.1_1/bin/ffmpeg")
        (prefix / "bin").mkdir(parents=True)
        (prefix / "bin" / "ffmpeg").symlink_to(real)
        bindir, log = self.native(commands=["ffmpeg"], fakes={
            "brew": f'case "$1" in --prefix) echo {prefix};; list) echo "visual-studio-code 1.99.0";;\n'
                    'outdated) echo \'{"formulae": [{"name": "ffmpeg", "installed_versions": ["7.1_1"], '
                    '"current_version": "7.1.2"}], "casks": []}\';; esac'})
        (bindir / "ffmpeg").symlink_to(prefix / "bin" / "ffmpeg")
        row = self.outdated()["ffmpeg"]
        self.assertEqual(row["line"], "ffmpeg (command, brew): 7.1_1 → 7.1.2 (no undo: brew keeps no older version): "
                                      "HOMEBREW_NO_INSTALL_CLEANUP=1 brew upgrade ffmpeg")
        self.assertTrue(all(c.endswith(" 1") for c in log.read_text().splitlines()))  # never brew's auto-update
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            out = run_wb("upstream", "record", "ffmpeg", "--from", "7.1_1", "--to", "7.1.2", "--how", "none")
        uid = re.search(r"recorded ([0-9a-f]{6})", out).group(1)
        self.assertEqual(toolupdates.revert(uid, run=True),
                         ([f"no undo for {uid}: ffmpeg 7.1.2 can't be put back to 7.1_1 (its installer keeps no "
                           "older version)"], 1))
        # macOS bundles, read by studio's own finder: a cask's, a Sparkle feed's, the App Store's
        root = Path(self.tmp.name) / "Applications"
        for name, extra in (("Visual Studio Code", {}), ("Paint Tool", {"SUFeedURL": "https://paint.invalid/cast.xml"}),
                            ("Store App", {})):
            b = root / f"{name}.app" / "Contents"
            b.mkdir(parents=True)
            with open(b / "Info.plist", "wb") as fh:
                plistlib.dump({"CFBundleName": name, "CFBundleShortVersionString": "2.0",
                               "LSApplicationCategoryType": "public.app-category.graphics-design", **extra}, fh)
        (root / "Store App.app" / "Contents" / "_MASReceipt").mkdir()
        (root / "Store App.app" / "Contents" / "_MASReceipt" / "receipt").write_bytes(b"x")
        srcs = {a["name"]: a for a in studio.mac_apps([root])}
        casks = toolupdates._brew_casks()
        kinds = {n: toolupdates._mac_item({"name": n, "what": "app"}, srcs[n], casks)[1] for n in srcs}
        self.assertEqual((kinds["Visual Studio Code"]["kind"], kinds["Visual Studio Code"]["pkg"]),
                         ("brew", "visual-studio-code"))
        self.assertEqual(kinds["Store App"]["why"], "from the App Store: it updates it")
        cast = (b'<rss xmlns:sparkle="http://www.andymatuschak.org/xml-namespaces/sparkle"><channel>'
                b'<item><pubDate>Mon, 01 Dec 2026 10:00:00 +0000</pubDate>'
                b'<enclosure url="https://paint.invalid/2.1.zip" sparkle:shortVersionString="2.1"/></item>'
                b'<item><enclosure url="https://paint.invalid/2.0.zip" sparkle:shortVersionString="2.0"/></item>'
                b'</channel></rss>')
        with mock.patch.object(toolupdates, "_get_bytes", return_value=cast):
            ans = toolupdates.ask_sparkle("https://paint.invalid/cast.xml", 5)
        it = kinds["Paint Tool"]
        self.assertEqual(toolupdates.line(it, toolupdates.judge(it, ans, None, time.time())),
                         "Paint Tool (app, sparkle): 2.0 → 2.1, its own updater takes it (Check for Updates in the app)")

    def test_an_appimage_names_its_github_release_and_swaps_beside_a_previous_copy_it_can_undo(self):
        img = self.exe("Apps/pixelorama-v1.0.2", appimage_elf("gh-releases-zsync|acme|pixel|latest|pixel-*-x86_64.AppImage.zsync"))
        bare = self.exe("Apps/sketch-2.0.AppImage", appimage_elf(""))
        self.native(apps=[("Pixelorama", str(img)), ("Sketch", str(bare))])
        day = lambda d: datetime.fromtimestamp(time.time() - d * 86400, timezone.utc).isoformat()  # noqa: E731
        asset = lambda v: [{"name": f"pixel-{v}-x86_64.AppImage",  # noqa: E731
                            "browser_download_url": f"https://github.com/acme/pixel/releases/download/v{v}/pixel-{v}-x86_64.AppImage"}]
        self.index["https://api.github.com/repos/acme/pixel/releases?per_page=20"] = [
            {"tag_name": "v1.1.0-rc1", "prerelease": True, "published_at": day(1), "assets": []},
            {"tag_name": "v1.0.4", "published_at": day(2), "assets": asset("1.0.4")},
            {"tag_name": "v1.0.3", "published_at": day(20), "assets": asset("1.0.3")},
            {"tag_name": "v1.0.2", "published_at": day(60), "assets": asset("1.0.2")}]
        rows = self.outdated()
        row = rows["Pixelorama"]
        self.assertEqual((row["kind"], row["state"], row["to"]), ("appimage", "update", "1.0.3"))
        self.assertIn("1.0.2 → 1.0.3 (1.0.4 waits until ", row["line"])
        self.assertIn(f"curl -fsSL --proto =https -o {img}.new https://github.com/acme/pixel/releases/download/v1.0.3/"
                      f"pixel-1.0.3-x86_64.AppImage && chmod +x {img}.new && mv -f {img} {img}.previous && "
                      f"mv {img}.new {img}; undo: mv -f {img}.previous {img}", row["line"])
        self.assertIn("an AppImage with no update information", rows["Sketch"]["line"])
        # the file keeps its name: the driver's record says which version it is now
        os.utime(img, (time.time() - 60, time.time() - 60))
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            run_wb("upstream", "record", "Pixelorama", "--from", "1.0.2", "--to", "1.0.3", "--how", row["undo"])
        row = self.outdated()["Pixelorama"]
        self.assertEqual((row["installed"], row["state"]), ("1.0.3", "waiting"))

    # --- the review of 2026-12-03 on apps that aren't Flatpaks

    def test_an_apps_health_after_its_update_reads_its_files_and_never_runs_it(self):
        img = self.exe("Apps/pixelorama-v1.0.2", appimage_elf("gh-releases-zsync|acme|pixel|latest|pixel-*.AppImage.zsync"))
        ran = Path(self.tmp.name) / "ran"
        tool = self.exe("opt/tool/tool", f"#!/bin/sh\ntouch {ran}\n".encode())
        self.native(apps=[("Pixelorama", str(img)), ("Tool", str(tool))])
        self.outdated()
        self.assertEqual(toolupdates.health("Pixelorama", self.project),
                         ([f"healthy: Pixelorama (app, appimage): {img} is in place and executable (an app isn't run)"], True))
        self.assertTrue(toolupdates.health("Tool", self.project)[1])
        self.assertFalse(ran.exists())                     # an app is never started to check it
        img.write_bytes(b"<html>Not Found</html>")         # a download that saved an error page
        self.assertEqual(toolupdates.health("Pixelorama", self.project),
                         ([f"unhealthy: Pixelorama (app, appimage): {img} is no longer a program (no ELF header)"], False))
        with self.assertRaises(toolupdates.ToolError):
            toolupdates.health("Nothing By This Name", self.project)

    def test_every_item_outdated_names_is_one_health_checks_a_clone_and_a_library_skill_too(self):
        # #1759: a clone's item is named for its folder (`skillpack`), which no server, skill or
        # command is, so `wb upstream health skillpack` exited 1 after a good update and the
        # driver reverted and held it; a library skill's name was no skill here either
        tmp = Path(self.tmp.name)
        pack = tmp / "clones" / "skillpack"
        (pack / "drawing").mkdir(parents=True)
        (pack / "drawing" / "SKILL.md").write_text("---\nname: drawing\ndescription: Draw.\n---\n")
        self.g(pack, "init", "-q")
        self.g(pack, "add", "-A")
        self.g(pack, "commit", "-qm", "drawing")
        (self.claude / "skills" / "drawing").symlink_to(pack / "drawing")
        brushes = tmp / "clones" / "brushes"                           # a clone `wb upstream track` keeps
        brushes.mkdir()
        self.g(brushes, "init", "-q")
        (brushes / "README").write_text("brushes\n")
        self.g(brushes, "add", "-A")
        self.g(brushes, "commit", "-qm", "brushes")
        upstream.repos_path().write_text(json.dumps({"repos": {str(brushes): {"repo": "acme/brushes"}}}))
        lib = Path(os.environ["WB_SKILLS"])
        (lib / "ink-wash").mkdir(parents=True)
        self.g(lib, "init", "-q")
        (lib / "ink-wash" / "SKILL.md").write_text("---\nname: ink-wash\ndescription: Wash.\n---\n")
        self.g(lib, "add", "-A")
        self.g(lib, "commit", "-qm", "ink-wash: imported\n\nSource: https://github.com/acme/skills/tree/main/ink-wash@aaaaaaa1")
        with mock.patch.object(upstream, "_ask_github", return_value={"commits": 0}):
            rows = self.outdated()
        kinds = {n: (r["what"], r["kind"]) for n, r in rows.items()}
        self.assertEqual({n: kinds.get(n) for n in ("skillpack", "brushes", "ink-wash")},
                         {"skillpack": ("clone", "git"), "brushes": ("clone", "git"),
                          "ink-wash": ("library skill", "seed")})
        head = self.g(pack, "rev-parse", "--short=7", "HEAD")
        self.assertEqual(toolupdates.health("skillpack", self.project),
                         ([f"healthy: skillpack (clone, git): {head} checked out, nothing unmerged; "
                           "skill drawing parses"], True))
        self.assertTrue(toolupdates.health("brushes", self.project)[1])
        self.assertEqual(toolupdates.health("ink-wash", self.project),
                         (["healthy: ink-wash (library skill): SKILL.md parses"], True))
        # a rebase left half done in the live checkout, and a skill the update broke
        self.g(pack, "checkout", "-qb", "theirs")
        (pack / "drawing" / "SKILL.md").write_text("---\nname: drawing\ndescription: Theirs.\n---\n")
        self.g(pack, "commit", "-qam", "theirs")
        self.g(pack, "checkout", "-q", "-")
        (pack / "drawing" / "SKILL.md").write_text("---\nname: drawing\ndescription: Ours.\n---\n")
        self.g(pack, "commit", "-qam", "ours")
        subprocess.run(["git", "-C", str(pack), "merge", "-q", "theirs"], capture_output=True)
        lines, good = toolupdates.health("skillpack", self.project)
        self.assertFalse(good)
        self.assertIn("unhealthy: skillpack (clone, git): 1 unmerged file", lines[0])
        self.g(pack, "merge", "--abort")
        (pack / "drawing" / "SKILL.md").write_text("no front matter\n")
        self.assertEqual(toolupdates.health("skillpack", self.project)[1], False)
        # a skill linked from a project is found from that project only: then it is read in the clone
        (self.claude / "skills" / "drawing").unlink()
        self.assertEqual(toolupdates.health("skillpack", self.project),
                         (["unhealthy: skillpack (clone, git): skill drawing: SKILL.md has no name or description "
                           "in its front matter"], False))
        (pack / "drawing" / "SKILL.md").write_text("---\nname: drawing\ndescription: Draw.\n---\n")
        self.assertTrue(toolupdates.health("skillpack", self.project)[1])
        toolupdates.cache_path().unlink()                              # outdated not run since: tracked still found
        self.assertTrue(toolupdates.health("brushes", self.project)[1])

    def test_two_clones_of_one_folder_name_are_both_checked_and_either_broken_fails_the_name(self):
        # the review of #1759 (2026-12-04): the clones cache kept one clone per folder name, so with
        # a skill linked from a/skills and a tracked b/skills, a merge the update left half done in
        # a/skills read healthy (b's check alone) and the bad update was kept; many skill repos
        # are named `skills`
        tmp = Path(self.tmp.name)
        a = tmp / "a" / "skills"
        (a / "drawing").mkdir(parents=True)
        (a / "drawing" / "SKILL.md").write_text("---\nname: drawing\ndescription: Draw.\n---\n")
        self.g(a, "init", "-q")
        self.g(a, "add", "-A")
        self.g(a, "commit", "-qm", "drawing")
        (self.claude / "skills" / "drawing").symlink_to(a / "drawing")
        b = tmp / "b" / "skills"
        b.mkdir(parents=True)
        self.g(b, "init", "-q")
        (b / "README").write_text("b\n")
        self.g(b, "add", "-A")
        self.g(b, "commit", "-qm", "b")
        upstream.repos_path().write_text(json.dumps({"repos": {str(b): {"repo": "acme/skills"}}}))
        with mock.patch.object(upstream, "_ask_github", return_value={"commits": 0}):
            self.outdated()
        self.assertEqual(sorted(c["dir"] for c in toolupdates.read_cache()["clones"]["skills"]),
                         sorted([str(a), str(b)]))
        ha, hb = (self.g(d, "rev-parse", "--short=7", "HEAD") for d in (a, b))
        self.assertEqual(sorted(toolupdates.health("skills", self.project)[0]),
                         sorted([f"healthy: skills (clone, git, {a}): {ha} checked out, nothing unmerged; "
                                 "skill drawing parses",
                                 f"healthy: skills (clone, git, {b}): {hb} checked out, nothing unmerged"]))
        self.g(a, "checkout", "-qb", "theirs")                          # the update to a/skills, half done
        (a / "drawing" / "SKILL.md").write_text("---\nname: drawing\ndescription: Theirs.\n---\n")
        self.g(a, "commit", "-qam", "theirs")
        self.g(a, "checkout", "-q", "-")
        (a / "drawing" / "SKILL.md").write_text("---\nname: drawing\ndescription: Ours.\n---\n")
        self.g(a, "commit", "-qam", "ours")
        subprocess.run(["git", "-C", str(a), "merge", "-q", "theirs"], capture_output=True)
        lines, good = toolupdates.health("skills", self.project)
        self.assertFalse(good)
        self.assertTrue(any(x.startswith(f"unhealthy: skills (clone, git, {a}): 1 unmerged file") for x in lines))
        # a tracked clone the cache lacks (outdated not run since it was tracked) joins the cached ones
        cache = toolupdates.read_cache()
        cache["clones"] = {"skills": [{"dir": str(b), "also": []}]}
        toolupdates.cache_path().write_text(json.dumps(cache))
        upstream.repos_path().write_text(json.dumps({"repos": {str(a): {"repo": "acme/a"},
                                                               str(b): {"repo": "acme/skills"}}}))
        self.assertFalse(toolupdates.health("skills", self.project)[1])

    def test_a_name_that_is_a_clone_and_a_command_too_is_healthy_only_when_both_are(self):
        # the review of #1759 (2026-12-04): the clone's check returned alone, so a command of the
        # same name that an update broke (often a script in that very clone) read healthy and
        # the bad update was kept; every thing of that name is checked, one unhealthy is enough
        tmp = Path(self.tmp.name)
        clone = tmp / "src" / "mytool"
        clone.mkdir(parents=True)
        self.g(clone, "init", "-q")
        (clone / "mytool.sh").write_text("#!/bin/sh\necho mytool 1.0\n")
        (clone / "mytool.sh").chmod(0o755)
        self.g(clone, "add", "-A")
        self.g(clone, "commit", "-qm", "mytool")
        upstream.repos_path().write_text(json.dumps({"repos": {str(clone): {"repo": "acme/mytool"}}}))
        bindir = tmp / "bin"
        bindir.mkdir()
        (bindir / "mytool").symlink_to(clone / "mytool.sh")
        head = self.g(clone, "rev-parse", "--short=7", "HEAD")
        with mock.patch.dict(os.environ, {"PATH": f"{bindir}:{os.environ['PATH']}"}), \
                mock.patch.object(toolupdates, "HEALTH_SECS", 2.0):
            self.assertEqual(toolupdates.health("mytool", self.project),
                             ([f"healthy: mytool (clone, git): {head} checked out, nothing unmerged",
                               "healthy: mytool (command): answers --version: mytool 1.0"], True))
            (clone / "mytool.sh").write_text("#!/bin/sh\necho broken >&2\nexit 1\n")   # the update broke it
            self.assertEqual(toolupdates.health("mytool", self.project),
                             ([f"healthy: mytool (clone, git): {head} checked out, nothing unmerged",
                               "unhealthy: mytool (command): no answer to --version or --help in 2 s"], False))
            with self.assertRaises(SystemExit) as e, contextlib.redirect_stdout(io.StringIO()):
                cli.main(["upstream", "health", "mytool"])
            self.assertEqual(e.exception.code, 1)                       # exit 1: the driver reverts

    def test_a_skill_cloned_into_a_folder_named_for_its_program_never_runs_that_program(self):
        # the second review of #1759 (2026-12-04): any clone of the name ran the command on PATH, so a
        # skill cloned into ~/clones/tmux ran /usr/bin/tmux, which exits 1 to --version and --help;
        # the name read unhealthy and the driver reverted a good update. A command beside a clone is
        # run only when its file is in that clone or outdated listed it as a command.
        tmp = Path(self.tmp.name)
        pack = tmp / "clones" / "tmux"
        pack.mkdir(parents=True)
        (pack / "SKILL.md").write_text("---\nname: tmux\ndescription: Drive tmux.\n---\n")
        self.g(pack, "init", "-q")
        self.g(pack, "add", "-A")
        self.g(pack, "commit", "-qm", "tmux skill")
        (self.claude / "skills" / "tmux").symlink_to(pack)
        bindir = tmp / "bin"
        bindir.mkdir()
        (bindir / "tmux").write_text("#!/bin/sh\necho 'usage: tmux [-V]' >&2\nexit 1\n")
        (bindir / "tmux").chmod(0o755)
        head = self.g(pack, "rev-parse", "--short=7", "HEAD")
        with mock.patch.dict(os.environ, {"PATH": f"{bindir}:{os.environ['PATH']}"}), \
                mock.patch.object(toolupdates, "HEALTH_SECS", 2.0), \
                mock.patch.object(upstream, "_ask_github", return_value={"commits": 0}):
            self.outdated()
            self.assertNotIn("tmux", toolupdates.read_cache().get("commands") or [])
            self.assertEqual(toolupdates.health("tmux", self.project),
                             (["healthy: tmux (skill): SKILL.md parses",
                               f"healthy: tmux (clone, git): {head} checked out, nothing unmerged; skill tmux parses"],
                              True))
            with contextlib.redirect_stdout(io.StringIO()):
                try:
                    cli.main(["upstream", "health", "tmux"])
                except SystemExit as e:
                    self.assertIn(e.code, (0, None))

    def test_a_command_beside_a_skill_of_its_name_is_checked_only_when_outdated_lists_it(self):
        # the review of #1759: a skill named like a system command (cut) never runs it, but one the
        # tools list names as a command is the driver's to update, and a broken one fails the name
        (self.claude / "skills" / "sprite").mkdir()
        (self.claude / "skills" / "sprite" / "SKILL.md").write_text("---\nname: sprite\ndescription: Sprites.\n---\n")
        self.native(fakes={"sprite": "exit 1"})
        with mock.patch.object(toolupdates, "HEALTH_SECS", 2.0):
            self.assertEqual(toolupdates.health("sprite", self.project),
                             (["healthy: sprite (skill): SKILL.md parses"], True))
            self.native(commands=["sprite"], fakes={"sprite": "exit 1"})
            self.outdated()
            self.assertIn("sprite", toolupdates.read_cache()["commands"])
            self.assertEqual(toolupdates.health("sprite", self.project),
                             (["healthy: sprite (skill): SKILL.md parses",
                               "unhealthy: sprite (command): no answer to --version or --help in 2 s"], False))

    def test_a_sparkle_feed_is_compared_like_with_like_and_a_beta_channel_is_left_out(self):
        def cast(*items):
            body = "".join(f"<item>{x}</item>" for x in items)
            return f'<rss xmlns:sparkle="{toolupdates.SPARKLE}"><channel>{body}</channel></rss>'.encode()

        def judged(it, feed):
            with mock.patch.object(toolupdates, "_get_bytes", return_value=feed):
                ans = toolupdates.ask_sparkle("https://app.invalid/cast.xml", 5)
            return toolupdates.line(it, toolupdates.judge(it, ans, None, time.time()))
        root = Path(self.tmp.name) / "Applications"
        for name, ver in (("Short App", {"CFBundleShortVersionString": "2.3.1", "CFBundleVersion": "1234"}),
                          ("Build App", {"CFBundleVersion": "1234"})):
            b = root / f"{name}.app" / "Contents"
            b.mkdir(parents=True)
            with open(b / "Info.plist", "wb") as fh:
                plistlib.dump({"CFBundleName": name, "SUFeedURL": "https://app.invalid/cast.xml",
                               "LSApplicationCategoryType": "public.app-category.graphics-design", **ver}, fh)
        srcs = {a["name"]: a for a in studio.mac_apps([root])}
        short = toolupdates._mac_item({"name": "Short App", "what": "app"}, srcs["Short App"], {"short-app": "2.3.1"})[1]
        self.assertEqual(short["kind"], "sparkle")         # its own feed, though a cask installed it
        # a feed of builds only: 1234 is this app's own build, not a version above 2.3.1
        with mock.patch.object(toolupdates, "_get_bytes", return_value=cast('<enclosure sparkle:version="1234"/>')):
            ans = toolupdates.ask_sparkle("https://app.invalid/cast.xml", 5)
        self.assertEqual(toolupdates.judge(short, ans, None, time.time()), {"state": "ok"})
        self.assertEqual(judged(short, cast('<enclosure sparkle:version="1240"/>', '<enclosure sparkle:version="1234"/>')),
                         "Short App (app, sparkle): 1234 → 1240, its own updater takes it (Check for Updates in the app)")
        # a beta channel's item is offered only to those who opted in
        beta = cast('<sparkle:channel>beta</sparkle:channel><enclosure sparkle:shortVersionString="5.0b2"/>',
                    '<enclosure sparkle:shortVersionString="2.3.1" sparkle:version="1234"/>')
        with mock.patch.object(toolupdates, "_get_bytes", return_value=beta):
            self.assertEqual(toolupdates.judge(short, toolupdates.ask_sparkle("https://app.invalid/cast.xml", 5), None,
                                               time.time()), {"state": "ok"})
        # an app with only a build against a feed of marketing versions: nothing alike to compare
        build = toolupdates._mac_item({"name": "Build App", "what": "app"}, srcs["Build App"], {})[1]
        self.assertEqual(judged(build, cast('<enclosure sparkle:shortVersionString="2.4"/>')),
                         "Build App (app, sparkle): not checked (its feed and the app name no version of the same kind)")

    def test_apps_not_checked_for_one_reason_share_one_report_line_and_brew_is_asked_once(self):
        apps = [(f"Hand {i}", str(self.exe(f"opt/hand{i}/hand{i}"))) for i in range(10)]
        lone = self.exe("Apps/lone-1.0.AppImage", appimage_elf(""))
        bindir, log = self.native(apps=[*apps, ("Lone", str(lone))],
                                  fakes={"brew": 'case "$1" in --prefix) exit 1;; esac'})
        doc = toolupdates.outdated(self.project)
        lines = toolupdates.report(doc)
        self.assertIn("  not checked (installed by hand: the driver reads each app's own site): Hand 0, Hand 1, Hand 2, "
                      "Hand 3, Hand 4, Hand 5, Hand 6, Hand 7, +3 more", lines)
        self.assertEqual(sum("not checked" in x for x in lines[1:]), 1)      # Lone joins the others' line
        rows = {r["name"]: r for r in doc["items"]}
        self.assertEqual(rows["Lone"]["group"], toolupdates.BY_HAND_GROUP)  # one of the eleven
        self.assertIn(f"installed by hand ({apps[0][1]})", rows["Hand 0"]["why"])  # --json keeps each one's why
        self.assertEqual(sum(c.startswith("brew --prefix") for c in log.read_text().splitlines()), 1)
        # alone, an app keeps its own line, path and all
        doc["items"] = [r for r in doc["items"] if r["name"] == "Hand 0"]
        self.assertEqual(toolupdates.report(doc)[1:], [f"  {rows['Hand 0']['line']}"])
        # macOS's own commands are Software Update's, not installed by hand
        sips = self.exe("System/bin/sips")
        with mock.patch.object(toolupdates.sys, "platform", "darwin"), \
                mock.patch.object(toolupdates, "MACOS_ROOTS", (f"{sips.parent}/",)):
            (_, it), = toolupdates._native([{"name": "sips", "what": "command", "exe": str(sips)}])
        self.assertEqual(it["why"], "part of macOS: Software Update updates it")

    def test_a_tapped_brew_formula_is_found_by_its_cellar_name_and_a_pinned_one_is_the_users(self):
        prefix = Path(self.tmp.name) / "brew"
        (prefix / "bin").mkdir(parents=True)
        for name in ("ffmpeg", "magick"):
            (prefix / "bin" / name).symlink_to(self.exe(f"brew/Cellar/{name}/7.1_3/bin/{name}"))
        bindir, log = self.native(commands=["ffmpeg", "magick"], fakes={
            "brew": f'case "$1" in --prefix) echo {prefix};;\n'
                    'outdated) echo \'{"formulae": [{"name": "homebrew-ffmpeg/ffmpeg/ffmpeg", "installed_versions": '
                    '["7.1_3"], "current_version": "7.1.1"}, {"name": "magick", "installed_versions": ["7.1_3"], '
                    '"current_version": "7.2", "pinned": true}], "casks": []}\';; esac'})
        for name in ("ffmpeg", "magick"):
            (bindir / name).symlink_to(prefix / "bin" / name)
        rows = self.outdated()
        self.assertEqual((rows["ffmpeg"]["state"], rows["ffmpeg"]["to"]), ("update", "7.1.1"))
        self.assertEqual(rows["magick"]["line"],
                         "magick (command, brew): not checked (pinned by the user (brew pin magick): 7.2 is out)")

    def test_an_appimage_a_package_installed_is_that_packages_to_update(self):
        img = self.exe("opt/appimages/Joplin.AppImage", appimage_elf("gh-releases-zsync|laurent|joplin|latest|*.AppImage.zsync"))
        self.native(apps=[("Joplin", str(img))], fakes={
            "pacman": f'if [ "$1" = -Qmq ]; then echo joplin-appimage; exit 0; fi\n'
                      f'echo "{img} is owned by joplin-appimage 3.0.1-1"',
            "yay": 'echo "joplin-appimage 3.0.1-1 -> 3.1.0-1"'})
        row = self.outdated()["Joplin"]
        self.assertEqual(row["line"], "Joplin (app, aur): 3.0.1-1 → 3.1.0-1, the user runs: yay -Syu")
        self.assertEqual(self.asked, [])                    # never its GitHub releases: pacman's file, not ours to swap

    def test_an_appimage_undo_is_refused_once_a_later_update_replaced_its_previous_copy(self):
        img = Path(self.tmp.name) / "pixel.AppImage"
        undo = f"mv -f {img}.previous {img}"
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            first = toolupdates.record("Pixelorama", "1.0.2", "1.0.3", undo)
            later = toolupdates.record("Pixelorama", "1.0.3", "1.0.4", undo)
            said, code = toolupdates.revert(first["id"], run=True)
        self.assertEqual(code, 1)
        self.assertIn(f"updated again since ({later['id']}, 1.0.3 → 1.0.4)", said[0])
        self.assertIn(f"undo {later['id']} first", said[0])
        self.assertFalse(any(r.get("reverts") for r in toolupdates.ledger()))   # nothing run, nothing recorded

    def test_on_fedora_rpm_names_the_epoch_and_a_wrapped_dnf_row_is_read(self):
        krita, shared = self.exe("usr/bin/krita"), self.exe("usr/bin/shared")
        self.native(apps=[("Krita", f"{krita} %U"), ("Shared", str(shared))], fakes={
            # rpm: a file two packages own (multilib) prints two lines; asked alone, each path answers
            # (the epoch only when the query format asks for it, as rpm does)
            "rpm": f'e=; case "$3" in *EPOCH*) e=1:;; esac; shift 3\n'
                   f'if [ $# -gt 1 ]; then echo "krita ${{e}}5.2.2-1"; echo "shared 2-1"; echo "shared 2-1"; exit 0; fi\n'
                   f'case "$1" in {krita}) echo "krita ${{e}}5.2.2-1";; *) echo "shared 2-1"; echo "shared 2-1";; esac',
            "dnf": 'printf "krita.x86_64\\n    1:5.2.3-1.fc40    updates\\n'
                   'Obsoleting Packages\\nold.x86_64    1-1    updates\\n    old.i686    1-1    @System\\n"; exit 100'})
        rows = self.outdated()
        self.assertEqual(rows["Krita"]["line"], "Krita (app, rpm): 1:5.2.2-1 → 1:5.2.3-1.fc40, the user runs: "
                                                "sudo dnf upgrade krita")
        self.assertEqual((rows["Shared"]["kind"], rows["Shared"]["state"]), ("rpm", "ok"))
        # a version that couldn't be read is "?", never "unpinned" (an npm word)
        self.assertEqual(toolupdates.line({"name": "Inkscape", "what": "app", "kind": "snap"},
                                          {"state": "user", "to": "1.4.1", "says": "snapd refreshes it itself"}),
                         "Inkscape (app, snap): ? → 1.4.1, snapd refreshes it itself")


if __name__ == "__main__":
    unittest.main()
