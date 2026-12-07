"""The operator's log (console.py, the design of 2026-12-06: two levels, normal and verbose, and
neither logs what should not be logged) as wb patch, Posting to GitHub, the tools' updates and the
studio write it: patches.py (`patch`), upstream.py (`upstream`), toolupdates.py (`tools`) and
studio.py (`studio`). Each choke point's line at its level, each send to GitHub with its
repository and its URL's host and path, the main refusals, and the canaries: a token, a title, a
body, an undo command, a server's command line, How you work and the user's words pass through
the logged paths and are not in the log."""
import http.client
import inspect
import io
import json
import os
import re
import subprocess
import sys
import unittest
import urllib.error
import urllib.request
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from workbench import cli, console, gitops, patches, studio, toolupdates, upstream
from tests import test_console as tc  # the modules: their test classes would run here too
from tests import test_workbench as tw

URL = "https://github.com/a-schaefers/workbench.git"
BODY = f"## What and why\n{tc.PROMPT}\n"  # a pull request's or a post's body: private until sent
UNDO = f"true {tc.ONE_WORD}"               # an undo command: a shell line the driver wrote
PAGE_WORD = "canaryWordTool"               # a word How you work has in backticks, which no tool answers to


def git(d, *a) -> str:
    return subprocess.run(["git", "-C", str(d), *a], check=True, capture_output=True, text=True).stdout.strip()


def quiet(fn, *a, **kw):
    """fn's result, what it printed kept off the test's own output."""
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        return fn(*a, **kw)


def ran(code=0, out="", err=""):
    return subprocess.CompletedProcess([], code, out, err)


class Lines(tc.Log):
    """The log read back by level and part."""

    def said(self, mark: str, src: str) -> list[str]:
        """The lines of level ``mark`` (N or V) that ``src`` wrote, without stamp, pid and marks."""
        head = f"{mark} {src} "
        return [b[len(head):] for b in self.bodies() if b.startswith(head)]

    def one(self, mark: str, src: str, starts: str) -> str:
        """The one such line that starts with ``starts``."""
        hits = [ln for ln in self.said(mark, src) if ln.startswith(starts)]
        self.assertEqual(len(hits), 1, f"{starts!r} in {self.said(mark, src)}")
        return hits[0]

    def clean(self, *more: str) -> None:
        """No canary in the log, at whatever level it was written."""
        text = self.text()
        for c in (*tc.CANARIES, *more):
            self.assertNotIn(c, text)


class Children(Lines):
    """Each child process at its choke point: a verbose line with its command line, exit status and
    milliseconds; a normal line when it failed, timed out or didn't start."""

    def test_patches_imports_the_log_at_its_top_and_never_inside_a_function(self):
        # wb patch init deletes the copy wb runs from (Claude Code removes the old marketplace
        # clone): nothing may be imported from it afterwards, the log's module neither (2026-12-06)
        src = inspect.getsource(patches)
        self.assertIs(patches.console, console)
        self.assertEqual(len(re.findall(r"(?m)^from \. import console, ", src)), 1)
        self.assertEqual(re.findall(r"(?m)^[ \t]+(?:from \.+ import [^\n]*\bconsole\b|from \.+console import|"
                                    r"import workbench\.console).*$", src), [])

    def test_a_git_call_is_a_verbose_line_and_no_line_at_all_at_normal(self):
        # 2026-12-06: patches._git has 160 call sites; normal adds no line a call
        head = patches._out(self.repo, "rev-parse", "HEAD")
        self.assertEqual(self.said("N", "patch") + self.said("V", "patch"), [])
        self.verbose()
        self.assertEqual(patches._out(self.repo, "rev-parse", "HEAD"), head)
        line = self.one("V", "patch", "git rev-parse HEAD ")
        self.assertRegex(line, r"cwd=\S+ exit=0 ms=\d+$")
        # an exit status that is the call's answer (check=False) is no failure: verbose still
        self.assertEqual(patches._out(self.repo, "rev-parse", "-q", "--verify", "refs/heads/none", check=False), "")
        self.assertRegex(self.one("V", "patch", "git rev-parse -q --verify "), r" exit=1 ms=\d+")
        self.assertEqual(self.said("N", "patch"), [])

    def test_a_commit_message_and_what_follows_two_dashes_are_sizes_in_a_git_line(self):
        self.verbose()
        (self.repo / "new.txt").write_text("x\n")
        patches._git(self.repo, "add", "--", "new.txt")
        patches._git(self.repo, "commit", "-q", "-m", tc.COMMIT)
        self.assertIn("git add -- <7 chars>", self.one("V", "patch", "git add "))
        self.assertIn(f"-m <{len(tc.COMMIT)} chars>", self.one("V", "patch", "git commit "))
        self.clean()

    def test_a_git_call_that_fails_is_a_normal_line_and_neither_it_nor_the_error_holds_a_credential(self):
        # the secrets map of 2026-12-06: _git raised git's stderr whole, a remote's URL as git has
        # it (user:password@) and a token in it, to the caller's stderr
        err = (f"fatal: unable to access 'https://oauth2:{tc.URL_PASSWORD}@gitlab.example.org/x.git/': "
               f"The requested URL returned error: 403 {tc.GITHUB_TOKEN}\n").encode()
        with mock.patch.object(patches.subprocess, "run", return_value=ran(128, b"", err)), \
                self.assertRaises(gitops.GitError) as caught:
            patches._git(self.repo, "fetch", "-q", "origin")
        e = caught.exception
        self.assertEqual(str(e), "git fetch: fatal: unable to access 'https://gitlab.example.org/x.git/': "
                                 "The requested URL returned error: 403 <token>")
        self.assertEqual((e.argv, e.err), (("fetch", "-q", "origin"), str(e).removeprefix("git fetch: ")))
        line = self.one("N", "patch", "failed: git fetch -q origin ")
        self.assertRegex(line, r" exit=128 ms=\d+ err=\"fatal: unable to access")
        self.clean()

    def test_a_git_call_that_times_out_or_cannot_start_is_a_normal_line(self):
        late = subprocess.TimeoutExpired(["git", "fetch"], 600)
        with mock.patch.object(patches.subprocess, "run", side_effect=late), self.assertRaises(gitops.GitError):
            patches._git(self.repo, "fetch", "-q", "origin", timeout=600)
        self.one("N", "patch", "timed out: git fetch -q origin ")
        with mock.patch.object(patches.subprocess, "run", side_effect=FileNotFoundError(2, "No such file", "git")), \
                self.assertRaises(OSError):
            patches._git(self.repo, "status")
        self.assertIn('err="No such file"', self.one("N", "patch", "did not start: git status "))

    def test_a_gh_call_is_a_verbose_line_without_its_title_its_query_or_ghs_token(self):
        calls = [ran(0, "https://github.com/a/b/pull/7\n"), ran(1, "", f"HTTP 502 token {tc.GITHUB_TOKEN}\n")]
        with mock.patch.object(patches.subprocess, "run", side_effect=list(calls)):
            patches._gh("pr", "create", "-R", "a/b", "--title", tc.TITLE, "--body-file", "/tmp/body.md")
            patches._gh("api", "repos/a/b/forks?sort=newest&per_page=100")
        self.assertEqual(self.said("N", "patch") + self.said("V", "patch"), [])  # its status is its answer
        self.verbose()
        with mock.patch.object(patches.subprocess, "run", side_effect=list(calls)):
            patches._gh("pr", "create", "-R", "a/b", "--title", tc.TITLE, "--body-file", "/tmp/body.md")
            patches._gh("api", "repos/a/b/forks?sort=newest&per_page=100")
        line = self.one("V", "patch", "gh pr create ")
        self.assertIn(f"-R a/b --title <{len(tc.TITLE)} chars> --body-file /tmp/body.md exit=0", line)
        line = self.one("V", "patch", "gh api ")
        self.assertRegex(line, r"^gh api repos/a/b/forks exit=1 ms=\d+ err=")
        self.assertNotIn("sort=newest", self.text())
        self.clean()

    def test_a_gh_call_that_times_out_is_a_normal_line(self):
        with mock.patch.object(patches.subprocess, "run", side_effect=subprocess.TimeoutExpired(["gh"], 20)), \
                self.assertRaises(subprocess.TimeoutExpired):
            patches._gh("pr", "view", "7", "-R", "a/b", timeout=20)
        self.one("N", "patch", "timed out: gh pr view 7 -R a/b ")

    def test_an_install_step_that_fails_is_a_normal_line_and_its_error_holds_no_token(self):
        with mock.patch.object(patches.subprocess, "run", return_value=ran(1, "", f"no such marketplace {tc.GITHUB_TOKEN}\n")):
            err = patches._run(["claude", "plugin", "marketplace", "add", "/src"], self.repo)
        self.assertEqual(err, "no such marketplace <token>")
        self.assertRegex(self.one("N", "patch", "failed: claude plugin marketplace add /src "), r" exit=1 ms=\d+ err=")
        self.verbose()
        with mock.patch.object(patches.subprocess, "run", return_value=ran()):
            self.assertIsNone(patches._run(["claude", "plugin", "update", "workbench@workbench"], self.repo))
        self.one("V", "patch", "claude plugin update workbench@workbench ")
        self.clean()

    def test_a_package_managers_child_is_verbose_and_one_that_hangs_is_said_at_normal(self):
        # 2026-12-06: _run answered None for a manager that hung and for one that isn't there alike
        self.assertEqual(toolupdates._run([sys.executable, "-c", "raise SystemExit(3)"], 30).returncode, 3)
        self.assertEqual(self.said("N", "tools") + self.said("V", "tools"), [])
        self.verbose()
        toolupdates._run([sys.executable, "-c", "raise SystemExit(3)"], 30, {"PAINT_TOKEN": tc.PAIR})
        self.assertRegex(self.one("V", "tools", ""), r"-c <\d+ chars> exit=3 ms=\d+$")
        with mock.patch.object(toolupdates.subprocess, "run", side_effect=subprocess.TimeoutExpired(["snap"], 5)):
            self.assertIsNone(toolupdates._run(["snap", "refresh", "--list"], 5))
        self.one("N", "tools", "timed out: snap refresh --list ")
        with mock.patch.object(toolupdates.subprocess, "run", side_effect=FileNotFoundError(2, "No such file", "snap")):
            self.assertIsNone(toolupdates._run(["snap", "list"], 5))
        self.one("N", "tools", "did not start: snap list ")
        self.clean()

    def test_an_index_request_is_a_verbose_line_with_its_host_path_and_status_and_never_its_query(self):
        class Answer(io.BytesIO):
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        feed = f"https://user:{tc.URL_PASSWORD}@feeds.example.org/app/cast.xml?token={tc.QUERY_TOKEN}"
        self.verbose()
        with mock.patch.object(toolupdates.urllib.request, "urlopen", return_value=Answer(b"<rss/>")):
            self.assertEqual(toolupdates._get_bytes(feed, 5, "text/xml"), b"<rss/>")
        self.assertRegex(self.one("V", "tools", "GET "), r"^GET host=feeds\.example\.org path=/app/cast\.xml ms=\d+ "
                                                          r"status=200 bytes=6$")
        gone = urllib.error.HTTPError(feed, 404, "Not Found", {}, None)
        with mock.patch.object(toolupdates.urllib.request, "urlopen", side_effect=gone), \
                self.assertRaises(toolupdates.ToolError):
            toolupdates._get_bytes("https://registry.example.org/paint-mcp", 5, "application/json")
        self.assertRegex(self.said("V", "tools")[-1], r"^GET host=registry\.example\.org path=/paint-mcp ms=\d+ status=404$")
        self.assertEqual(self.said("N", "tools"), [])  # outdated says an index that wasn't reached, once
        self.clean()

    def test_a_feed_with_a_password_in_its_url_is_asked_through_the_real_urlopen_and_the_password_is_nowhere(self):
        # the review of 2026-12-06: an app's update feed is its bundle's own SUFeedURL, and a
        # private one carries basic-auth userinfo. urllib hands `user:pw@host` to http.client,
        # whose InvalidURL says `nonnumeric port: 'pw@host'`: an HTTPException, which _get_bytes
        # did not catch, so outdated wrote it at normal as the index's why, and the request had no
        # line at all. No network here: http.client refuses that host before it connects
        feed = f"https://updates:{tc.URL_PASSWORD}@feeds.example.org/app/cast.xml?token={tc.QUERY_TOKEN}"
        self.verbose()
        direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # whatever proxy this machine names
        with mock.patch.object(urllib.request, "_opener", direct), self.assertRaises(toolupdates.ToolError) as caught:
            toolupdates._get_bytes(feed, 5, "text/xml")
        self.assertEqual(str(caught.exception), "its URL or its answer couldn't be read")
        self.assertRegex(self.one("V", "tools", "GET "),
                         r"^GET host=feeds\.example\.org path=/app/cast\.xml ms=\d+ err=InvalidURL$")
        # and a ValueError, which quotes the URL whole: its type on the line, and no word of it in the error
        whole = ValueError(f"unknown url type: 'updates:{tc.URL_PASSWORD}@feeds.example.org/app/cast.xml'")
        with mock.patch.object(toolupdates.urllib.request, "urlopen", side_effect=whole), \
                self.assertRaises(toolupdates.ToolError) as caught:
            toolupdates._get_bytes(feed, 5, "text/xml")
        self.assertEqual(str(caught.exception), "its URL or its answer couldn't be read")
        self.assertRegex(self.said("V", "tools")[-1], r"^GET host=feeds\.example\.org path=/app/cast\.xml ms=\d+ err=ValueError$")
        # a host that isn't there is still said as the system says it
        with mock.patch.object(toolupdates.urllib.request, "urlopen",
                               side_effect=urllib.error.URLError(OSError(-2, "Name or service not known"))), \
                self.assertRaises(toolupdates.ToolError) as caught:
            toolupdates._get_bytes(feed, 5, "text/xml")
        self.assertEqual(str(caught.exception), "offline: [Errno -2] Name or service not known")
        self.assertRegex(self.said("V", "tools")[-1],
                         r' ms=\d+ err="URLError: <urlopen error \[Errno -2\] Name or service not known>"$')
        self.assertEqual(self.said("N", "tools"), [])
        self.clean()

    def test_an_exception_that_quotes_its_url_is_said_by_its_type_alone(self):
        # patches.err_said, which the four modules log a request's or a probe's exception through
        quoted = (http.client.InvalidURL(f"nonnumeric port: '{tc.URL_PASSWORD}@gpu.example.org'"),
                  ValueError(f"unknown url type: 'updates:{tc.URL_PASSWORD}@feeds.example.org/cast.xml'"))
        self.assertEqual([patches.err_said(e) for e in quoted], ["InvalidURL", "ValueError"])
        self.assertEqual(patches.err_said(ValueError("Expecting value: line 1 column 1 (char 0)")),
                         "ValueError: Expecting value: line 1 column 1 (char 0)")
        self.assertEqual(patches.err_said(FileNotFoundError(2, "No such file or directory", "/nowhere/x")),
                         "FileNotFoundError: [Errno 2] No such file or directory: /nowhere/x")

    def test_a_childs_stderr_is_one_line_in_the_log_and_a_commits_subject_is_cut_from_it(self):
        # the review of 2026-12-06: patches.scrub() joins every line into one, so the log's `err`
        # was the first 200 characters of ALL of stderr: on a conflict the commit's subject and
        # git's hints
        conflict = (f"error: could not apply ddf4435... {tc.COMMIT}\nhint: After resolving the conflicts, mark them "
                    f"with\nhint: 'git add/rm <pathspec>'\nCould not apply ddf4435... {tc.COMMIT}\n")
        self.assertEqual(patches.child_said(conflict.encode()), "error: could not apply ddf4435")
        self.assertEqual(patches.child_said(f"dropping {'a' * 40} {tc.COMMIT} -- patch contents already upstream\n"),
                         f"dropping {'a' * 12}")
        # the line that says why, not the first one: a rejected push opens with where it went
        self.assertEqual(patches.child_said("To github.com:a/b.git\n ! [rejected]        main -> main (fetch first)\n"
                                            "error: failed to push some refs to 'github.com:a/b.git'\nhint: Updates were\n"),
                         "error: failed to push some refs to 'github.com:a/b.git'")
        self.assertEqual(patches.child_said(f"fatal: unable to access 'https://oauth2:{tc.URL_PASSWORD}@gitlab.example.org/"
                                            f"x.git/': 403 {tc.GITHUB_TOKEN}\n"),
                         "fatal: unable to access 'https://gitlab.example.org/x.git/': 403 <token>")
        self.assertEqual((patches.child_said(None), patches.child_said(b""), patches.child_said("\n \n")), ("", "", ""))
        # and through the choke point: a git call that fails says git's one line
        with mock.patch.object(patches.subprocess, "run", return_value=ran(1, b"", conflict.encode())):
            patches._git(self.repo, "cherry-pick", "ddf4435", check=False)       # its status is its answer
            with self.assertRaises(gitops.GitError) as caught:
                patches._git(self.repo, "cherry-pick", "ddf4435")
        self.assertIn(tc.COMMIT, str(caught.exception))   # the caller's stderr keeps git's words; the record's answer not
        self.assertNotIn(tc.COMMIT, caught.exception.err)
        self.assertRegex(self.one("N", "patch", "failed: git cherry-pick ddf4435 "),
                         r' exit=1 ms=\d+ err="error: could not apply ddf4435"$')
        self.verbose()
        with mock.patch.object(patches.subprocess, "run", return_value=ran(1, b"", conflict.encode())):
            patches._git(self.repo, "cherry-pick", "ddf4435", check=False)
        self.assertRegex(self.one("V", "patch", "git cherry-pick ddf4435 "),
                         r' exit=1 ms=\d+ err="error: could not apply ddf4435"$')
        self.clean("hint:")

    def test_a_patchs_own_test_is_a_verbose_line_with_its_verdict_and_never_what_it_printed(self):
        code = f"print({tc.ONE_WORD!r}); raise SystemExit(1)"
        self.assertEqual(patches._trial([sys.executable, "-c", code], self.repo, dict(os.environ)), ("fail", tc.ONE_WORD))
        self.assertEqual(self.said("N", "patch") + self.said("V", "patch"), [])
        self.verbose()
        # the line it printed is for the pull request's body: the log has the verdict
        self.assertEqual(patches._trial([sys.executable, "-c", code], self.repo, dict(os.environ)), ("fail", tc.ONE_WORD))
        self.assertRegex(self.one("V", "patch", ""), rf"^\S+ -c <{len(code)} chars> cwd=\S+ exit=1 ms=\d+ verdict=fail$")
        self.clean()

    def test_github_not_saying_whether_the_login_may_push_is_a_normal_line_with_ghs_first_line(self):
        with mock.patch.object(patches.subprocess, "run", return_value=ran(1, "", f"HTTP 502: Bad Gateway\n{tc.NOTE}\n")):
            self.assertFalse(patches._can_push("a/b"))
        self.assertEqual(self.one("N", "patch", "GitHub didn't say"),
                         "GitHub didn't say whether the login may push: a fork instead repo=a/b exit=1 "
                         'err="HTTP 502: Bad Gateway"')
        with self.assertRaises(patches.PatchError):
            patches._workflow_scope({"protocol": "https", "scopes": ["repo"]}, "pr/fix-thing", ".github/workflows/ci.yml")
        self.assertEqual(self.said("N", "patch")[-1], "send refused: the change touches .github/workflows/ and gh's "
                                                      "login lacks the workflow scope, nothing was sent branch=pr/fix-thing")
        self.clean()

    def test_githubs_api_asked_without_gh_is_a_verbose_line_with_its_path_and_status(self):
        self.verbose()
        refused = urllib.error.HTTPError("https://api.github.com/x", 403, "Forbidden", {}, None)
        with mock.patch.object(upstream.shutil, "which", return_value=None), \
                mock.patch.object(upstream.urllib.request, "urlopen", side_effect=refused):
            got = upstream._api("repos/a/b/commits?path=skills/x&per_page=10", upstream.time.monotonic() + 5)
        self.assertEqual(got, (None, "GitHub: HTTP 403"))
        self.assertRegex(self.one("V", "upstream", "GET "), r"^GET host=api\.github\.com path=/repos/a/b/commits ms=\d+ "
                                                             r"status=403$")
        self.assertNotIn("per_page", self.text())

    def test_upstreams_gh_call_is_a_verbose_line_and_its_timeout_a_normal_one(self):
        self.verbose()
        with mock.patch.object(upstream.subprocess, "run", return_value=ran(0, "https://github.com/x/y/issues/9\n")):
            upstream.gh("issue", "create", "-R", "x/y", "--title", tc.TITLE, "--body-file", "/tmp/b.md")
        self.assertIn(f"--title <{len(tc.TITLE)} chars>", self.one("V", "upstream", "gh issue create "))
        with mock.patch.object(upstream.subprocess, "run", side_effect=subprocess.TimeoutExpired(["gh"], 120)), \
                self.assertRaises(subprocess.TimeoutExpired):
            upstream.gh("issue", "comment", "7", "-R", "x/y", "--body-file", "/tmp/b.md")
        self.one("N", "upstream", "timed out: gh issue comment 7 -R x/y ")
        self.clean()


class Sends(Lines):
    """wb patch upstream and wb patch send against a stand-in GitHub (LocalPatches' fake gh): the
    fork, the push and the pull request, each a normal line with its repository and URL."""

    def setUp(self):
        super().setUp()
        tmp = Path(self.tmp.name)
        self.origin, self.clone, self.fork = tmp / "origin", tmp / "clone", tmp / "fork.git"
        git(tmp, "clone", "-q", str(self.repo), str(self.origin))
        (self.origin / "bin").mkdir()  # the new clone's wb, for wb patch init's steps: it only answers
        (self.origin / "bin/wb").write_text("#!/bin/sh\nexit 0\n")
        (self.origin / "bin/wb").chmod(0o755)
        git(self.origin, "add", "bin")
        git(self.origin, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "wb")
        git(tmp, "clone", "-q", str(self.origin), str(self.clone))
        git(self.clone, "config", "user.email", "t@t")
        git(self.clone, "config", "user.name", "t")
        git(self.clone, "switch", "-q", "-c", "local", "--track", "origin/main")
        git(self.clone, "remote", "set-url", "origin", URL)
        git(self.clone, "config", f"url.{self.origin}.insteadOf", URL)
        git(self.clone, "config", f"url.{self.fork}.insteadOf", "https://github.com/someone/workbench.git")
        self.bindir = bindir = tmp / "fakebin"
        bindir.mkdir()
        (bindir / "gh").write_text(f"#!{sys.executable}\n" + tw.FAKE_GH)
        (bindir / "gh").chmod(0o755)
        (tmp / "gh-auth.json").write_text(json.dumps({"hosts": {"github.com": [{
            "state": "success", "active": True, "host": "github.com", "login": "someone", "tokenSource": "keyring",
            "scopes": "gist, read:org, repo", "gitProtocol": "https"}]}}))
        nowhere = str(tmp / "nowhere") + "/"  # every other github.com URL leads nowhere
        os.environ.update(FAKE_GH_CALLS=str(tmp / "gh-calls"), FAKE_GH_AUTH=str(tmp / "gh-auth.json"),
                          FAKE_GH_FORK=str(self.fork), FAKE_GH_API=str(tmp / "gh-api.json"),
                          GH_CONFIG_DIR=str(tmp / "gh-config"), GIT_CONFIG_COUNT="2",
                          GIT_CONFIG_KEY_0=f"url.{nowhere}.insteadOf", GIT_CONFIG_VALUE_0="https://github.com/",
                          GIT_CONFIG_KEY_1=f"url.{nowhere}.insteadOf", GIT_CONFIG_VALUE_1="git@github.com:",
                          PATH=f"{bindir}{os.pathsep}{os.environ['PATH']}")
        for k in ("FAKE_GH_FAIL", "FAKE_GH_PR_STATE", "FAKE_GH_PR_MERGE", "FAKE_GH_PR_HEAD"):
            os.environ.pop(k, None)

    def prepared(self, slug="fix-thing") -> Path:
        """A patch on local whose subject is private, prepared as pr/<slug>, its body filled in."""
        (self.clone / "mine.txt").write_text("mine\n")
        git(self.clone, "add", "mine.txt")
        git(self.clone, "commit", "-qm", f"{tc.COMMIT}\n\nScope: everybody")
        quiet(patches.upstream, self.clone, "clone", git(self.clone, "rev-parse", "HEAD"), slug)
        body = patches.body_path(slug)
        body.write_text(BODY)
        return body

    def test_a_send_says_the_fork_the_push_and_the_pull_request_and_never_the_title_the_body_or_a_subject(self):
        self.verbose()  # everything that can be logged, and still none of what should not be
        body = self.prepared()
        head = git(self.clone, "rev-parse", "refs/heads/pr/fix-thing")
        line = self.one("N", "patch", "prepared a branch for upstream")
        self.assertIn("branch=pr/fix-thing", line)
        self.assertIn("repo=a-schaefers/workbench", line)
        quiet(patches.send, self.clone, "clone", "fix-thing", tc.TITLE, str(body))
        self.assertEqual(self.one("N", "patch", "forked on GitHub"),
                         "forked on GitHub repo=a-schaefers/workbench url=github.com/someone/workbench")
        self.assertEqual(self.one("N", "patch", "pushed to GitHub"),
                         f"pushed to GitHub repo=someone/workbench branch=pr/fix-thing sha={head[:12]} "
                         "url=github.com/someone/workbench forked_from=a-schaefers/workbench")
        self.assertEqual(self.one("N", "patch", "pull request opened"),
                         "pull request opened repo=a-schaefers/workbench base=main head=pr/fix-thing "
                         "url=github.com/a-schaefers/workbench/pull/7")
        self.assertEqual(git(self.fork, "rev-parse", "pr/fix-thing"), head)  # it went where the log says
        self.assertTrue(any(ln.startswith("gh pr create ") for ln in self.said("V", "patch")))
        self.clean("mine.txt\n")

    def test_a_send_that_fails_says_its_step_and_what_was_done_without_ghs_token(self):
        body = self.prepared()
        os.environ["FAKE_GH_FAIL"] = "pr"  # gh's own error holds a token (github_pat_…)
        with self.assertRaises(patches.PatchError) as caught:
            quiet(patches.send, self.clone, "clone", "fix-thing", tc.TITLE, str(body))
        self.assertNotIn("github_pat_", str(caught.exception))
        line = self.one("N", "patch", "send failed")
        self.assertIn('step="gh pr create" repo=a-schaefers/workbench branch=pr/fix-thing', line)
        self.assertIn('done="forked a-schaefers/workbench to someone/workbench; pushed pr/fix-thing to '
                      'someone/workbench"', line)
        self.assertEqual([ln for ln in self.said("N", "patch") if ln.startswith("pull request opened")], [])
        self.clean("github_pat_", "11ABCDEF_xyz789")

    def test_a_queued_pull_request_whose_gh_times_out_is_logged_without_its_title(self):
        # the review of 2026-12-06: str() of a timed-out `gh pr create` is its whole argv, the
        # pull request's title in it. open_pr put that into its error, and the outbox's send wrote
        # the error at normal (and into the row's `error`, so its `last try`)
        body = self.prepared()
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            quiet(patches.send, self.clone, "clone", "fix-thing", tc.TITLE, str(body))  # Posting to GitHub: daily
        item = upstream.items()[0]["id"]
        real = subprocess.run

        def run(argv, *a, **kw):
            if list(argv[:3]) == ["gh", "pr", "create"]:
                raise subprocess.TimeoutExpired(argv, kw.get("timeout"))
            return real(argv, *a, **kw)

        def send_pr(row, body):  # cli._send_queued_pr, for a patch of workbench's own
            patches.send(self.clone, "clone", row["slug"], row["title"], body, approved=True)
        with mock.patch.object(subprocess, "run", side_effect=run):
            out = quiet(upstream.send, [item], send_pr)
        self.assertTrue(out[0].startswith("not sent"), out)
        self.assertEqual(self.one("N", "upstream", "send failed"),
                         f"send failed: the post stays in the outbox id={item} kind=pr repo=a-schaefers/workbench "
                         'err="gh pr create failed: timed out after 120 s (gh)"')
        self.assertRegex(self.one("N", "patch", "send failed"),
                         r'^send failed step="gh pr create" repo=a-schaefers/workbench branch=pr/fix-thing done="forked .*" '
                         r'err="timed out after 120 s \(gh\)"$')
        self.assertIn(f"--title <{len(tc.TITLE)} chars>", self.one("N", "patch", "timed out: gh pr create "))
        error = upstream.items()[0]["error"]
        self.assertTrue(error.startswith("gh pr create failed: timed out after 120 s (gh); done already: "), error)
        self.assertNotIn(tc.TITLE, error)
        self.clean()

    def test_a_patch_that_conflicts_is_logged_by_its_sha_never_its_subject_or_gits_hints(self):
        # the review of 2026-12-06, on the real git: a pick and a scratch rebase that conflict
        (self.origin / "mine.txt").write_text("theirs\n")
        git(self.origin, "add", "mine.txt")
        git(self.origin, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "upstream's own mine.txt")
        git(self.clone, "fetch", "-q", "origin")
        self.verbose()
        self.prepared()  # the patch's subject is tc.COMMIT; its pick onto upstream conflicts
        self.assertIn(" conflict=yes ", self.one("N", "patch", "prepared a branch for upstream"))
        picks = [ln for ln in self.said("V", "patch") if " cherry-pick " in ln and " exit=1 " in ln]
        self.assertEqual(len(picks), 1, picks)
        self.assertRegex(picks[0], r' exit=1 ms=\d+ err="error: could not apply [0-9a-f]{7,12}"$')
        with self.assertRaises(patches.PatchError) as caught:
            patches.rebase_patches(self.clone)
        # the refusal names the patch by its subject, for the user; what it hands the log does not
        self.assertIn(tc.COMMIT, str(caught.exception))
        self.assertRegex(caught.exception.said, r"^the local patch [0-9a-f]{7,12} no longer applies on upstream's "
                                                r"[0-9a-f]{7}: nothing changed$")
        rebases = [ln for ln in self.said("V", "patch") if " rebase -q --no-autosquash " in ln]
        self.assertEqual(len(rebases), 1, rebases)
        self.assertRegex(rebases[0], r' exit=1 ms=\d+ err="error: could not apply [0-9a-f]{7,12}"$')
        self.assertRegex(self.one("N", "patch", "rebase stopped"), r" patch=[0-9a-f]{7,12} onto=[0-9a-f]{12} clone=\S+$")
        self.clean("hint:", "upstream's own")

    def test_a_zip_of_patches_is_logged_by_its_file_and_counts_never_an_author_or_the_contact(self):
        (self.clone / "mine.txt").write_text("mine\n")
        git(self.clone, "add", "mine.txt")
        git(self.clone, "-c", f"user.name={tc.NOTE}", "-c", f"user.email={tc.PAIR}@example.org", "commit", "-qm", tc.COMMIT)
        base = git(self.clone, "rev-parse", "HEAD^")
        with mock.patch.object(patches, "zip_out", return_value=Path(self.tmp.name) / "zips"):  # never ~/Downloads
            dest = quiet(patches.zip_patches, self.clone, "clone")
        with zipfile.ZipFile(dest) as z:  # the author went through it: the zip names them, the log never
            readme = next(z.read(n).decode() for n in z.namelist() if n.endswith("README.txt"))
        self.assertIn(f"{tc.NOTE} <{tc.PAIR}@example.org>", readme)
        self.assertEqual(self.one("N", "patch", "wrote a .zip"),
                         f"wrote a .zip of patches: nothing sent file={console.where(dest)} patches=1 base={base[:12]}")
        self.clean(patches.UPSTREAM_CONTACT, "example.org")

    def test_ghs_state_is_a_verbose_line_without_the_login_or_the_hint(self):
        auth = Path(os.environ["FAKE_GH_AUTH"])
        doc = json.loads(auth.read_text())
        doc["hosts"]["github.com"][0]["tokenSource"] = "GH_TOKEN"  # its hint names the login
        auth.write_text(json.dumps(doc))
        st = patches.gh_state(self.clone)
        self.assertEqual((st["login"], st["hint"][:22]), ("someone", "an environment token ("))
        self.assertEqual(self.said("N", "patch") + self.said("V", "patch"), [])  # wb doctor asks on every run
        self.verbose()
        patches.gh_state(self.clone)
        self.assertEqual(self.one("V", "patch", "gh's state"),
                         "gh's state state=ready protocol=https scopes=3 login_from=GH_TOKEN")
        self.assertNotIn("someone", self.text())
        self.assertNotIn("overrides", self.text())
        self.clean()

    def test_a_sent_pull_request_closed_unmerged_is_a_normal_line_by_its_number_and_sha(self):
        body = self.prepared()
        quiet(patches.send, self.clone, "clone", "fix-thing", tc.TITLE, str(body))
        patch = git(self.clone, "rev-parse", "HEAD")
        os.environ["FAKE_GH_PR_STATE"] = "CLOSED"
        self.assertEqual(len(patches.closed_lines(self.clone, patches.settle_sent(self.clone))), 1)
        self.assertEqual(self.one("N", "patch", "a sent pull request was closed"),
                         f"a sent pull request was closed without merging: kept the local patch pr=7 patch={patch[:12]}")
        self.clean()

    def test_a_models_send_waits_in_the_outbox_or_is_refused_and_the_log_says_which(self):
        body = self.prepared()
        os.environ["CLAUDECODE"] = "1"
        quiet(patches.send, self.clone, "clone", "fix-thing", tc.TITLE, str(body))  # Posting to GitHub: daily
        line = self.one("N", "upstream", "queued in the outbox")
        self.assertRegex(line, r"^queued in the outbox id=[0-9a-f]{8} kind=pr repo=a-schaefers/workbench by=claude "
                               r'body="\d+ chars, 2 lines"$')
        upstream.path().write_text(json.dumps({"mode": "ask"}))  # the dialog per send, and no yes for this one
        with self.assertRaises(patches.PatchError):
            quiet(patches.send, self.clone, "clone", "fix-thing", tc.TITLE, str(body))
        self.assertEqual(self.one("N", "patch", "send refused"),
                         "send refused: a model's call with no yes of the user's for this send, nothing was sent "
                         "branch=pr/fix-thing repo=a-schaefers/workbench by=claude")
        upstream.path().write_text(json.dumps({"mode": "never"}))
        with self.assertRaises(patches.PatchError):
            quiet(patches.send, self.clone, "clone", "fix-thing", tc.TITLE, str(body))
        self.assertIn("send refused: Posting to GitHub is Never, nothing was sent branch=pr/fix-thing",
                      self.said("N", "patch")[-1])
        self.assertFalse(self.fork.exists())  # nothing forked, pushed or opened
        self.clean()

    def test_a_sent_pull_request_that_merged_or_could_not_be_asked_about_is_a_normal_line(self):
        body = self.prepared()
        quiet(patches.send, self.clone, "clone", "fix-thing", tc.TITLE, str(body))
        patch = git(self.clone, "rev-parse", "HEAD")
        os.environ["FAKE_GH_PR_STATE"] = "fail"  # gh's error holds a token (ghp_…)
        self.assertEqual(len(patches.settle_sent(self.clone).lines), 1)
        self.assertRegex(self.one("N", "patch", "couldn't ask GitHub"),
                         r"^couldn't ask GitHub about a sent pull request: kept the local patch "
                         r"repo=a-schaefers/workbench pr=7 why=\"HTTP 502")
        os.environ["FAKE_GH_PR_STATE"] = "MERGED"
        self.assertEqual(patches.settle_sent(self.clone).skip, {patch})
        self.assertEqual(self.one("N", "patch", "a sent pull request merged"),
                         "a sent pull request merged: its local patch leaves the rebase repo=a-schaefers/workbench "
                         f"pr=7 patch={patch[:12]}")
        self.clean("ghp_", "abcDEF123456")

    def marketplace(self) -> Path:
        """Claude Code's own clone of the origin, and a `claude` that deletes it at the switch, as
        Claude Code does (FAKE_CLAUDE_FAIL: the step that fails)."""
        tmp = Path(self.tmp.name)
        market = tmp / "cc/plugins/marketplaces/workbench"
        git(tmp, "clone", "-q", str(self.origin), str(market))
        git(market, "config", "user.email", "t@t")
        git(market, "config", "user.name", "t")
        (self.bindir / "claude").write_text(
            '#!/bin/sh\ncase "$*" in "$FAKE_CLAUDE_FAIL"*) echo "claude: it failed" >&2; exit 1;; esac\n'
            f'case "$*" in "plugin marketplace add"*) rm -rf "{market}";; esac\n')
        (self.bindir / "claude").chmod(0o755)
        os.environ["FAKE_CLAUDE_FAIL"] = "never"
        return market

    def test_init_says_the_clone_is_ready_before_the_switch_and_done_once_the_old_clone_is_gone(self):
        # the first line is written before the switch, which deletes the marketplace clone (the
        # copy a real wb patch init runs from): what the later lines need is in memory by then
        market, dest = self.marketplace(), Path(self.tmp.name) / "source"
        quiet(patches.init, market, dest)
        self.assertFalse(market.exists())
        got = [ln.split(" dest=")[0] for ln in self.said("N", "patch") if ln.startswith("init")]
        self.assertEqual(got, ["init: the clone is ready, switching the install to it",
                               "init done: workbench runs from the clone"])
        self.assertRegex(self.one("N", "patch", "init done"), r" dest=\S+ branch=local carried=0$")

    def test_an_init_step_that_fails_is_a_normal_line_and_no_done_line_follows(self):
        market, dest = self.marketplace(), Path(self.tmp.name) / "source"
        os.environ["FAKE_CLAUDE_FAIL"] = "plugin update"
        with self.assertRaises(patches.PatchError):
            quiet(patches.init, market, dest)
        self.assertRegex(self.one("N", "patch", "failed: claude plugin update workbench@workbench "),
                         r" exit=1 ms=\d+ err=\"claude: it failed\"$")
        self.assertEqual([ln for ln in self.said("N", "patch") if ln.startswith("init done")], [])

    def test_a_marketplace_clones_local_changes_are_rescued_and_the_refusal_is_in_the_log(self):
        market = self.marketplace()
        (market / "mine.txt").write_text("mine\n")
        git(market, "add", "mine.txt")
        git(market, "commit", "-qm", tc.COMMIT)
        self.assertIn("nothing was updated", patches.marketplace_refusal(market))
        self.assertRegex(self.one("N", "patch", "rescued a clone's local changes"),
                         r" commits=1 merges=0 uncommitted=0 staged=0 stashes=0 branches=0$")
        self.one("N", "patch", "update refused: the marketplace clone has local changes its re-clone would wipe")
        self.clean()

    def test_a_patch_dropped_and_a_branch_moved_are_normal_lines_by_sha(self):
        (self.clone / "mine.txt").write_text("mine\n")
        git(self.clone, "add", "mine.txt")
        git(self.clone, "commit", "-qm", tc.COMMIT)
        sha, base = git(self.clone, "rev-parse", "HEAD"), git(self.clone, "rev-parse", "HEAD^")
        quiet(patches.drop, self.clone, "clone", sha)
        self.assertIn(f"was={sha[:12]} tip={base[:12]} before={patches.BEFORE}", self.one("N", "patch", "branch moved"))
        self.assertIn(f"patch dropped patch={sha[:12]}", self.one("N", "patch", "patch dropped"))
        self.clean()


class Outbox(Lines):
    """Posting to GitHub: a post queued, sent, failed, dropped or refused, the mode and the daily ask."""

    def setUp(self):
        super().setUp()
        self.body = Path(self.tmp.name) / "body.md"
        self.body.write_text(BODY)

    def queued(self) -> str:
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            return upstream.add("issue", "x/y", str(self.body), title=tc.TITLE)["id"]

    def test_a_post_is_queued_then_sent_with_its_url_and_never_its_title_or_body(self):
        item = self.queued()
        self.assertEqual(self.one("N", "upstream", "queued"),
                         f'queued in the outbox id={item} kind=issue repo=x/y by=claude body="{len(BODY)} chars, 2 lines"')
        with mock.patch.object(upstream, "gh", return_value=ran(0, "https://github.com/x/y/issues/9\n")):
            self.assertEqual(upstream.send([], None), [f"sent {item}: https://github.com/x/y/issues/9"])
        self.assertEqual(self.one("N", "upstream", "sent to GitHub"),
                         f"sent to GitHub id={item} kind=issue repo=x/y url=github.com/x/y/issues/9 by=terminal")
        self.assertEqual([ln for ln in self.said("N", "upstream") if ln.startswith("dropped")], [])  # sent, not dropped
        self.clean()

    def test_a_post_that_fails_stays_and_the_log_says_why_without_ghs_token(self):
        item = self.queued()
        said = f"HTTP 403: Resource not accessible by personal access token {tc.GITHUB_TOKEN}\n"
        with mock.patch.object(upstream, "gh", return_value=ran(1, "", said)):
            self.assertIn("not sent", upstream.send([item], None)[0])
        self.assertEqual(self.one("N", "upstream", "send failed"),
                         f"send failed: the post stays in the outbox id={item} kind=issue repo=x/y "
                         'err="HTTP 403: Resource not accessible by personal access token <token>"')
        self.assertEqual([r["id"] for r in upstream.items()], [item])
        self.clean()

    def test_a_post_gh_refuses_in_many_lines_is_logged_by_its_first_and_one_that_times_out_without_its_title(self):
        # the review of 2026-12-06: gh's stderr went into the log collapsed whole, and str() of a gh
        # that timed out is its argv, the title in it
        item = self.queued()
        with mock.patch.object(upstream, "gh", return_value=ran(1, "", f"HTTP 422: Validation Failed\n{tc.NOTE}\n")):
            upstream.send([item], None)
        self.assertEqual(self.said("N", "upstream")[-1],
                         f'send failed: the post stays in the outbox id={item} kind=issue repo=x/y '
                         'err="HTTP 422: Validation Failed"')
        with mock.patch.object(upstream.subprocess, "run", side_effect=lambda argv, **kw: (_ for _ in ()).throw(
                subprocess.TimeoutExpired(argv, kw["timeout"]))):
            upstream.send([item], None)
        self.assertEqual(self.said("N", "upstream")[-1],
                         f'send failed: the post stays in the outbox id={item} kind=issue repo=x/y '
                         'err="timed out after 120 s (gh)"')
        self.clean()

    def test_a_sent_pull_request_that_cannot_be_recorded_on_its_clone_is_a_normal_line(self):
        with mock.patch.object(upstream, "_repos", side_effect=OSError(28, "No space left on device")):
            quiet(upstream.note_sent, self.repo, {"branch": "fix", "sha": "a" * 40},
                  f"https://github.com/x/y/pull/9?token={tc.QUERY_TOKEN}")
        self.assertRegex(self.one("N", "upstream", "a pull request was sent"),
                         r"^a pull request was sent, but not recorded on its clone dir=\S+ url=github\.com/x/y/pull/9 "
                         r'err="OSError: \[Errno 28\] No space left on device"$')
        self.clean()

    def test_a_send_nobody_approved_is_refused_in_the_log_and_an_agents_too(self):
        item = self.queued()
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}), self.assertRaises(upstream.UpstreamError):
            upstream.send([item], None)
        self.assertEqual(self.one("N", "upstream", "send refused"),
                         "send refused: the posts wait for the user's yes by=claude posts=1 mode=daily yes=none")
        with mock.patch.dict(os.environ, {"WB_TASK": "t-a"}), self.assertRaises(upstream.UpstreamError):
            upstream.send([item], None)
        self.assertEqual(self.said("N", "upstream")[-1], "send refused: an agent posts nothing upstream posts=1")
        with mock.patch.dict(os.environ, {"WB_TASK": "t-a"}), self.assertRaises(upstream.UpstreamError):
            upstream.add("issue", "x/y", str(self.body), title=tc.TITLE)
        self.assertEqual(self.said("N", "upstream")[-1],
                         "post refused: an agent posts nothing upstream kind=issue repo=x/y")
        self.clean()

    def test_the_mode_a_drop_and_the_daily_ask_are_each_one_normal_line(self):
        item = self.queued()
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            self.assertEqual([r["id"] for r in upstream.ask()], [item])
            self.assertEqual(upstream.ask(), [])  # asked today
        self.assertEqual([ln for ln in self.said("N", "upstream") if ln.startswith("daily ask")],
                         ["daily ask: the user is asked about the outbox posts=1"])
        self.assertEqual(upstream.drop([item]), [item])
        self.assertEqual(self.one("N", "upstream", "dropped"), f"dropped from the outbox, unsent ids={item} by=terminal")
        upstream.set_mode("auto")
        self.assertEqual(self.one("N", "upstream", "posting to GitHub"), "posting to GitHub mode=auto was=daily by=terminal")
        with mock.patch.dict(os.environ, {"WB_TASK": "t-a"}), self.assertRaises(upstream.UpstreamError):
            upstream.set_mode("never")
        self.assertEqual(self.said("N", "upstream")[-1], "mode not changed: an agent never answers for the user mode=never")
        self.clean()

    def test_a_clone_tracked_and_forgotten_is_a_normal_line_with_its_repository(self):
        git(self.repo, "remote", "add", "origin", f"https://oauth2:{tc.URL_PASSWORD}@github.com/acme/paint.git")
        quiet(upstream.track, self.repo)
        self.assertRegex(self.one("N", "upstream", "tracked a clone"), r"^tracked a clone repo=acme/paint dir=\S+ by=terminal$")
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}), self.assertRaises(upstream.UpstreamError):
            upstream.untrack(self.repo)
        self.assertEqual(self.said("N", "upstream")[-1],
                         "untrack refused: only the user's own terminal forgets a clone by=claude")
        upstream.untrack(self.repo)
        self.assertRegex(self.said("N", "upstream")[-1], r"^untracked a clone repo=acme/paint dir=\S+$")
        self.clean()

    def test_a_drift_check_that_does_not_reach_github_is_one_normal_line_however_many_sources(self):
        # the review of 2026-12-06: a normal line a source, at every check (a failed answer is
        # never cached, so the next run asks, and says, again)
        dirs = []
        for name in ("paint", "draw", "sound", "ink", "clay"):
            skill = Path(self.tmp.name) / f"{name}-lite" / "SKILL.md"
            skill.parent.mkdir()
            skill.write_text(f"---\nname: {name}-lite\nmetadata:\n  upstream: acme/{name}@{'a' * 40} skills/{name}/\n"
                             f"---\n{tc.NOTE}\n")
            dirs.append(str(skill.parent))
        with mock.patch.object(upstream, "_api", return_value=(None, "GitHub's rate limit")):
            out = upstream.drift(dirs)
        self.assertEqual(len(out), 5)
        self.assertIn("not checked (GitHub's rate limit)", out[0])
        self.assertEqual(self.said("N", "upstream"), [
            "drift: sources weren't checked not_checked=5 of=5 why=\"GitHub's rate limit\" "
            'repos="acme/paint, acme/draw, acme/sound (+2 more)"'])
        self.verbose()  # each source is a verbose line
        boom = http.client.InvalidURL(f"URL can't contain control characters. '/repos/acme/paint/commits?path={tc.ONE_WORD} x'")
        with mock.patch.object(upstream, "_api", side_effect=[(None, "GitHub's rate limit"), boom]):
            upstream.drift(dirs[:2])
        self.assertEqual(self.said("V", "upstream"), [
            "drift: a source wasn't checked repo=acme/paint since=aaaaaaaaaaaa why=\"GitHub's rate limit\"",
            "drift: a source wasn't checked repo=acme/draw since=aaaaaaaaaaaa why=InvalidURL"])
        self.assertEqual(self.said("N", "upstream")[-1],
                         "drift: sources weren't checked not_checked=2 of=2 why=\"GitHub's rate limit; InvalidURL\" "
                         'repos="acme/paint, acme/draw"')
        self.assertEqual(len(self.said("N", "upstream")), 2)  # a line a check
        self.clean()


class Tools(Lines):
    """Keeping the tools up to date: an update recorded, undone or not, a version held, a check's
    counts and the indexes it didn't reach, a refusal; never an undo command or a server's words."""

    def test_an_update_recorded_held_and_undone_is_said_without_its_undo_command(self):
        row = toolupdates.record("paint", "1.0.0", "1.1.0", UNDO)
        self.assertEqual(self.one("N", "tools", "update recorded"),
                         f'update recorded id={row["id"]} name=paint was=1.0.0 to=1.1.0 undo="<{len(UNDO)} chars>" by=terminal')
        toolupdates.hold("paint", "1.2.0", f"its postinstall fetches a binary {tc.ONE_WORD}")
        self.assertRegex(self.one("N", "tools", "version held name=paint version=1.2.0"), r' why="<\d+ chars>" by=terminal$')
        lines, code = toolupdates.revert(row["id"], run=True)
        self.assertEqual(code, 0, lines)
        line = self.one("N", "tools", "update undone")
        self.assertRegex(line, rf'^update undone id={row["id"]} as_id=[0-9a-f]{{6}} name=paint was=1.1.0 to=1.0.0 '
                               rf'undo="<{len(UNDO)} chars>" ms=\d+ by=terminal$')
        self.assertEqual(self.said("N", "tools")[-1][:39], "version held name=paint version=1.1.0 w")
        self.clean()

    def test_an_undo_that_fails_is_said_with_its_exit_and_never_what_it_printed(self):
        bad = f"echo {tc.ONE_WORD}; exit 3"
        row = toolupdates.record("paint", "1.0.0", "1.1.0", bad)
        lines, code = toolupdates.revert(row["id"], run=True)
        self.assertEqual((code, lines[0]), (1, f"not undone: exit 3 from {bad}"))
        self.assertRegex(self.one("N", "tools", "not undone"),
                         rf'^not undone: the undo command failed id={row["id"]} name=paint undo="<{len(bad)} chars>" '
                         r"exit=3 ms=\d+$")
        self.assertEqual([ln for ln in self.said("N", "tools") if ln.startswith("update undone")], [])
        self.clean()

    def test_an_agents_call_is_refused_in_the_log(self):
        with mock.patch.dict(os.environ, {"WB_TASK": "t-a"}), self.assertRaises(toolupdates.ToolError):
            toolupdates.record("paint", "1.0.0", "1.1.0", UNDO)
        self.assertEqual(self.one("N", "tools", "refused"),
                         "refused: only the driver's own shell keeps its tools up to date by=agent")
        self.assertEqual(toolupdates.ledger(), [])
        self.clean()

    def test_a_check_is_one_normal_line_with_its_counts_and_why_indexes_gave_no_answer_never_a_servers_words(self):
        # the review of 2026-12-06: a normal line an index that gave no answer, at every check (a
        # failed answer is never cached): the registry down and 12 servers were 13 lines a check
        tmp = Path(self.tmp.name)
        claude, project = tmp / "claude-config", tmp / "game"
        (claude / "skills").mkdir(parents=True)
        (project / ".git").mkdir(parents=True)
        os.environ.update(CLAUDE_CONFIG_DIR=str(claude), XDG_CONFIG_HOME=str(tmp / "xdg-config"))
        names = ("clay", "draw", "ink", "paint", "sound")
        (claude / ".claude.json").write_text(json.dumps({"mcpServers": {name: {
            "command": "npx", "args": ["-y", f"{name}-mcp@1.0.0", "--api-key", tc.PROVIDER_KEY],
            "env": {"PAINT_TOKEN": tc.PAIR}} for name in names}}))

        def no_answer(url, *a, **kw):
            if "sound-mcp" in url:  # not a refusal of wb's own: http.client's, its words the URL's password
                raise http.client.InvalidURL(f"nonnumeric port: '{tc.URL_PASSWORD}@registry.example.org'")
            raise toolupdates.ToolError("rate-limited")
        with mock.patch.object(toolupdates, "_get_json", side_effect=no_answer):
            doc = toolupdates.outdated(project)
            self.assertEqual(sorted(r["name"] for r in doc["items"] if r["what"] == "MCP server"), list(names))
            first = self.said("N", "tools")
            self.assertEqual(len(first), 1, first)  # ONE line, however many indexes
            self.assertRegex(first[0], r'^update check items=\d+ asked=5 not_reached=5 why="[^"]+" indexes="[^"]+" '
                                       r"by=terminal skip=\d+$")
            fields = dict(re.findall(r'(\w+)="([^"]*)"', first[0]))
            self.assertEqual(sorted(fields["why"].split("; ")), ["failed: InvalidURL", "rate-limited"])
            shown, more = fields["indexes"].removesuffix(" (+2 more)"), fields["indexes"].endswith(" (+2 more)")
            self.assertTrue(more and set(shown.split(", ")) < {f"npm:{n}-mcp" for n in names}, fields["indexes"])
            self.assertEqual(self.said("V", "tools"), [])
            self.verbose()
            toolupdates.outdated(project)  # asked again, said again: one more normal line
        self.assertEqual(len(self.said("N", "tools")), 2)
        missed = sorted(ln for ln in self.said("V", "tools") if ln.startswith("an index wasn't reached"))
        self.assertEqual(missed, [f"an index wasn't reached key=npm:{n}-mcp why=" +
                                  ('"failed: InvalidURL"' if n == "sound" else "rate-limited") for n in names])
        self.assertIn('item name=paint what="MCP server" kind=npm state=skip index="not reached"', self.said("V", "tools"))
        self.clean()

    def test_a_probed_server_that_does_not_answer_is_a_normal_line_naming_its_program_alone(self):
        # a word of its command line with no shape a scrubber knows, and the whole line pinned: a
        # line that named the words stayed green while its only canaries were a key by shape and
        # an environment pair (the review of 2026-12-06)
        # its stdout closed a moment before it exits: the exit is waited for, never polled once
        # (CI, 2026-12-07: "exited (None)", as the end of its output beat the kernel's reaping)
        argv = [sys.executable, "-c", "import os, time; os.close(1); time.sleep(0.3); raise SystemExit(2)",
                tc.ONE_WORD, "--api-key", tc.PROVIDER_KEY]
        ok, said = toolupdates._mcp_probe(argv, {"PAINT_TOKEN": tc.PAIR}, 30)
        self.assertEqual((ok, said), (False, "initialize: it exited (2) before answering"))
        self.assertRegex(self.one("N", "tools", ""),
                         r'^an MCP server failed its probe why="initialize: it exited \(2\) before answering" '
                         rf"prog={re.escape(os.path.basename(sys.executable))} args=5 ms=\d+$")
        self.clean()

    def test_a_health_check_says_its_verdict_and_never_a_word_of_the_servers_command_line(self):
        tmp = Path(self.tmp.name)
        claude, project = tmp / "claude-config", tmp / "game"
        claude.mkdir()
        (project / ".git").mkdir(parents=True)
        os.environ.update(CLAUDE_CONFIG_DIR=str(claude), XDG_CONFIG_HOME=str(tmp / "xdg-config"))
        (claude / ".claude.json").write_text(json.dumps({"mcpServers": {"paint": {
            "command": sys.executable, "args": ["-c", "raise SystemExit(2)", tc.ONE_WORD, "--api-key", tc.PROVIDER_KEY],
            "env": {"PAINT_TOKEN": tc.PAIR}}}}))
        lines, ok = toolupdates.health("paint", project)
        self.assertFalse(ok, lines)
        self.assertEqual(self.said("N", "tools")[-1], "health: unhealthy name=paint checks=1")
        self.assertEqual(len([ln for ln in self.said("N", "tools") if ln.startswith("an MCP server failed its probe")]), 1)
        self.clean()

    def test_a_pin_rewritten_is_logged_by_the_servers_name_and_file_never_a_word_of_its_command(self):
        cfg = Path(os.environ["WB_OPENCODE_CONFIG"])
        doc = json.loads(cfg.read_text())
        doc["mcp"] = {"servers": {"paint": {"type": "local", "command": ["npx", "-y", "paint-mcp@1.0.0", "--api-key",
                                                                         tc.PROVIDER_KEY]}}}
        cfg.write_text(json.dumps(doc))
        new = f"paint-mcp@{tc.ONE_WORD}"
        self.assertIn(f"paint-mcp@1.0.0 → {new}", toolupdates.pin("paint", "paint-mcp@1.0.0", new))
        self.assertEqual(json.loads(cfg.read_text())["mcp"]["servers"]["paint"]["command"][2], new)
        self.assertEqual(self.said("N", "tools"),
                         [f"an OpenCode server's pin rewritten name=paint file={console.where(cfg)} by=terminal"])
        self.clean("paint-mcp@")


class Studio(Lines):
    """The studio: How you work as versions and line counts, an Asking line as its topic, a note as
    its id, a look as names and counts, a gate's verdict at verbose, a refusal."""

    def test_how_you_work_is_logged_as_versions_and_line_counts_never_its_text(self):
        text = f"I like pixel art.\n{tc.NOTE}\nUse `{PAGE_WORD}` for sprites.\n"
        old, new, added, dropped, _ = studio.write_page(text, "")
        self.assertEqual(self.one("N", "studio", "How you work saved"),
                         f'How you work saved version={new} was="not written" lines=3 added=3 dropped=0 by=terminal')
        with self.assertRaises(studio.Clash):
            studio.write_page(text + "more\n", "")  # written over a newer page
        self.assertEqual(self.one("N", "studio", "How you work not saved"),
                         "How you work not saved: it changed since the version the writer read "
                         f'base="not written" now={new} by=terminal')
        studio.write_page(text, new)  # the same text again: nothing at normal
        self.assertEqual(len(self.said("N", "studio")), 2)
        self.clean()

    def test_an_asking_line_is_logged_by_its_topic_and_the_users_words_as_their_size(self):
        studio.set_ask("github", "never", said=tc.MESSAGE)
        line = self.one("N", "studio", "Asking line written")
        self.assertEqual(line, "Asking line written topic=github mode=never page=changed "
                               'through="Settings › Posting to GitHub: Automatic" custom=yes '
                               f'said="<{len(tc.MESSAGE)} chars>" by=terminal')
        self.assertIn(tc.MESSAGE, studio.page()[0])  # the page keeps the words; the log their size
        studio.set_ask("github", "default")
        self.assertIn("Asking line removed topic=github mode=default page=changed", self.said("N", "studio")[-1])
        # a line the newer Settings choice overrules goes, said by its topic
        studio.set_ask("github", "never", said=tc.MESSAGE)
        self.assertIn("never ask about github", studio.settle_line("github", True))
        self.assertEqual(self.said("N", "studio")[-1], "an Asking line removed from How you work: the newer Settings "
                                                       "choice decides topic=github was=never by=terminal")
        self.clean()

    def test_a_roles_line_is_logged_by_its_role_never_the_model_it_names_or_the_users_words(self):
        value = f"API provider/{tc.ONE_WORD}"
        self.assertEqual(studio.set_role_line("role", "writing", value, said=tc.MESSAGE), f"role writing: {value}")
        self.assertIn(tc.MESSAGE, studio.page()[0])  # the page keeps the model and the words; the log neither
        self.assertEqual(self.said("N", "studio"), ["a Roles line written in How you work kind=role role=writing by=terminal"])
        studio.set_role_line("role", "writing", None)
        self.assertEqual(self.said("N", "studio")[-1], "a Roles line removed from How you work kind=role role=writing "
                                                       "by=terminal")
        self.clean("provider/")

    def test_a_probe_that_fails_is_skipped_at_verbose_only_and_one_that_quotes_a_url_by_its_type(self):
        # the module's rule: a probe that fails is skipped, and the look goes on. Never at normal:
        # a look runs them all, at every wb studio
        from workbench import driver, models
        bad = Path(self.tmp.name) / "settings.json"
        bad.write_text("{not json")
        quoted = http.client.InvalidURL(f"nonnumeric port: '{tc.URL_PASSWORD}@gpu.example.org'")

        def probes():
            self.assertEqual(studio._json_file(bad), {})
            self.assertIsNone(studio.service_of(Path(self.tmp.name) / "none" / "SKILL.md"))
            with mock.patch.dict(os.environ, {"OPENCODE_SESSION_ID": "ses_canary"}), \
                    mock.patch.object(driver, "session_row", return_value={"model": "provider/some-model"}), \
                    mock.patch.object(models, "lookup", side_effect=quoted):
                self.assertIsNone(studio.sees_images())
            studio._child(["magick", "in.png[0]", "png32:out.png"], studio._CLOCK(), 0)
        probes()
        self.assertEqual(self.said("N", "studio") + self.said("V", "studio"), [])
        self.verbose()
        probes()
        self.assertEqual(self.said("N", "studio"), [])
        got = self.said("V", "studio")
        self.assertRegex(got[0], r'^a probe was skipped what="a driver\'s config file" at=\S+ err="JSONDecodeError: ')
        self.assertRegex(got[1], r'^a probe was skipped what="a how-to\'s SKILL.md" at=\S+ '
                                 r'err="FileNotFoundError: \[Errno 2\] No such file or directory: \S+"$')
        self.assertEqual(got[2], 'a probe was skipped what="whether the driver\'s model takes images" err=InvalidURL')
        self.assertRegex(got[3], r"^magick in\.png\[0\] png32:out\.png exit=0 ms=\d+$")
        # a child of wb studio check that never ended is a failure: normal
        studio._child(["ffprobe", "-v", "error", "clip.mp4"], studio._CLOCK(), e=subprocess.TimeoutExpired(["ffprobe"], 60))
        self.assertRegex(self.one("N", "studio", ""), r"^timed out: ffprobe -v error clip\.mp4 ms=\d+$")
        self.clean()

    def test_a_gates_verdict_is_a_verbose_line_that_names_what_decided_and_never_the_users_note(self):
        self.assertTrue(studio.asks("github")[0])
        self.assertEqual(self.said("N", "studio") + self.said("V", "studio"), [])  # every gate asks: never at normal
        studio.set_ask("delete", "never", said=tc.MESSAGE)
        self.verbose()
        self.assertTrue(studio.asks("github")[0])
        self.assertEqual(studio.asks("delete")[0], False)
        self.assertIn(tc.MESSAGE, studio.asks("delete")[1])  # the verdict's why quotes them: not the line
        got = self.said("V", "studio")
        self.assertEqual(got[0], 'ask verdict topic=github ask=yes by="the level" how=every')
        self.assertEqual(got[1], 'ask verdict topic=delete ask=no by="the user\'s line" how=no')
        self.clean()

    def test_a_note_is_logged_by_its_id_and_size(self):
        note, fresh = studio.learn(f"the palette is in art/main.gpl {tc.ONE_WORD}")
        self.assertTrue(fresh)
        self.assertRegex(self.one("N", "studio", "a note kept"),
                         rf'^a note kept id={note["id"]} size="\d+ chars, 1 line" notes=1 by=terminal$')
        studio.drop(note["id"])
        self.assertEqual(self.said("N", "studio")[-1], f"a note dropped id={note['id']} notes=0 by=terminal")
        self.clean()

    def test_a_look_says_what_it_found_that_the_last_did_not_by_name_and_count(self):
        tmp = Path(self.tmp.name)
        claude, project = tmp / "claude-config", tmp / "game"
        claude.mkdir()
        (project / ".git").mkdir(parents=True)
        os.environ.update(CLAUDE_CONFIG_DIR=str(claude), XDG_CONFIG_HOME=str(tmp / "xdg-config"),
                          XDG_DATA_HOME=str(tmp / "xdg-data"), XDG_DATA_DIRS=str(tmp / "xdg-dirs"))
        studio.write_page(f"Use `{PAGE_WORD}` for sprites.\n{tc.NOTE}\n", "")
        with mock.patch.object(studio.shutil, "which", return_value=None), \
                mock.patch.object(studio, "apps", return_value=[]):  # this machine's own apps aside
            doc, written = studio.look(project)
            self.assertTrue(written)
            self.assertIn(PAGE_WORD, [it["name"] for it in doc["items"]])  # the page's word, found nowhere
            here = sum(1 for it in doc["items"] if not it.get("missing"))  # wb's own engines
            self.assertRegex(self.one("N", "studio", "the first look"), rf"^the first look items={here} by=terminal ms=\d+ ")
            studio.look(project)  # nothing new: no second normal line
            self.assertEqual(len([ln for ln in self.said("N", "studio") if "look" in ln[:20]]), 1)
            (claude / ".claude.json").write_text(json.dumps({"mcpServers": {"paint": {
                "command": "npx", "args": ["-y", "paint-mcp", "--api-key", tc.PROVIDER_KEY]}}}))
            self.verbose()
            studio.look(project)
            line = self.one("N", "studio", "a look found the tools changed")
            self.assertRegex(line, rf"^a look found the tools changed items={here + 1} new=1 new_names=paint by=terminal "
                                   r"ms=\d+ ")
            self.assertIn("connected=1", line)
            studio.look(project)
            self.assertRegex(self.one("V", "studio", "a look "), rf"^a look items={here + 1} written=yes by=terminal ms=\d+ ")
        self.clean(PAGE_WORD)

    def test_an_agents_write_and_a_models_without_the_users_words_are_refused_in_the_log(self):
        with mock.patch.dict(os.environ, {"WB_TASK": "t-a"}):
            code, _, err = tc.wb("studio", "level", "never")
        self.assertEqual(code, 1, err)
        self.assertEqual(self.one("N", "studio", "refused"),
                         "refused: an agent never changes what the user is asked what=level")
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            code, _, err = tc.wb("studio", "ask", "github", "never")  # a model's call without the user's words
        self.assertEqual(code, 2, err)
        self.assertEqual(self.one("N", "studio", "Asking line refused"),
                         "Asking line refused: a model's call without the user's words (--said) topic=github "
                         "mode=never by=claude")
        self.assertEqual(studio.ask_level(), "normal")

    def test_the_level_the_limit_and_the_tools_switch_are_each_a_normal_line(self):
        studio.choose_level("careful")
        self.assertEqual(self.one("N", "studio", "Asking first "), "Asking first to=careful dropped=0 by=terminal")
        studio.set_limit(2.5)
        self.assertEqual(self.one("N", "studio", "the paid limit"), "the paid limit to=2.5 by=terminal")
        studio.set_updates_mode("ask")
        self.assertEqual(self.one("N", "studio", "keeping"), "keeping the tools up to date to=ask by=terminal")


class Who(Lines):
    """Who a line says made a change (`by=`): the caller's kind, and the web app's own child as the
    web's, as the command's own record says it (cli._ran_by)."""

    def test_a_web_press_and_a_delegates_change_are_logged_as_the_webs_never_the_terminals(self):
        # the review of 2026-12-06: under WB_ACTOR=web:<name> (Settings' child for a delegate's
        # token) store.caller_kind() is `terminal`, so the lines read `posting to GitHub mode=auto
        # was=daily by=terminal` beside a command record that said by=web:<name>: the owner's own
        # terminal, for a change a delegate made from the web
        self.assertEqual(patches.ran_by(), "terminal")
        with mock.patch.dict(os.environ, {"WB_ACTOR": "web"}):
            upstream.set_mode("auto")
            studio.set_limit(3)
        self.assertEqual(self.one("N", "upstream", "posting"), "posting to GitHub mode=auto was=daily by=web")
        self.assertEqual(self.one("N", "studio", "the paid limit"), "the paid limit to=3 by=web")
        with mock.patch.dict(os.environ, {"WB_ACTOR": "web:helper"}):
            self.assertEqual(patches.ran_by(), cli._ran_by())
            upstream.set_mode("daily")
            studio.choose_level("careful")
            with self.assertRaises(toolupdates.ToolError):  # the web's child keeps no tools up to date
                toolupdates.hold("paint", "1.2.0", "a red flag")
        self.assertEqual(self.said("N", "upstream")[-1], "posting to GitHub mode=daily was=auto by=web:helper")
        self.assertEqual(self.said("N", "studio")[-1], "Asking first to=careful dropped=0 by=web:helper")
        self.assertEqual(self.said("N", "tools"),
                         ["refused: only the driver's own shell keeps its tools up to date by=web:helper"])
        # the mark counts only at a terminal's: a model that sets it is still the model
        for env, who in (({"WB_ACTOR": "web", "CLAUDECODE": "1"}, "claude"), ({"WB_ACTOR": "web", "WB_TASK": "t-a"}, "agent")):
            with mock.patch.dict(os.environ, env):
                self.assertEqual((patches.ran_by(), cli._ran_by()), (who, who))

    def test_every_by_of_the_four_modules_goes_through_the_one_rule(self):
        # a line that reads store.caller_kind() itself says `terminal` for the web's child
        for mod in (patches, upstream, toolupdates, studio):
            src = inspect.getsource(mod)
            self.assertEqual(re.findall(r"\bby=store\.caller_kind\(\)", src), [], mod.__name__)
            self.assertTrue(re.search(r"\bby=(?:_by|ran_by)\(\)", src), mod.__name__)


if __name__ == "__main__":
    unittest.main()
