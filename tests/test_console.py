"""The operator's log (console.py, the design of 2026-12-06: the owner asked for a Console in
Settings and two log levels, normal and verbose, neither of which logs what should not be
logged): its file, its scrubber, the record of every wb command, and `wb logs`."""
import fcntl
import fnmatch
import http.client
import io
import ipaddress
import json
import os
import re
import select
import shlex
import shutil
import subprocess
import sys
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from workbench import chat, cli, console, context, gitops, keyhole, patches, privacy, runner, store
from workbench.watch import Watcher
from tests import test_workbench as tw  # the module: its test classes would run here too

ROOT = Path(__file__).resolve().parent.parent
LINE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}[+-]\d\d:\d\d [NV] [a-z0-9_-]+\[\d+\] \S.*")

# Every one made up for this file, in the shapes the real ones have. None may reach the log.
CHAT_TOKEN = "Zq9-canary-chat-token-" + "w7" * 10          # by value only: it has no shape
AGENT_TOKEN = "wba-" + "canaryAgent" + "x1" * 16
USER_TOKEN = "wbu-" + "canaryDelegate" + "y2" * 14
INSTALL_KEY = "wbi-1765000000-" + "c0ffee11" * 8
COOKIE = "1765000000.canaryNonce." + "ab12cd34" * 8
PROOF = "feedface" * 8
PROVIDER_KEY = "sk-ant-api03-canaryProviderKey0001"
ROUTER_KEY = "sk-or-v1-canaryRouterKey0002"
GITHUB_TOKEN = "ghp_canaryGithubToken0123456789abcd"
# a made-up token, written in pieces: whole, GitHub's push protection refused the branch (2026-12-07)
GITLAB_TOKEN = "gl" + "pat-" + "canaryGitl" + "ab00000001"
URL_PASSWORD = "canaryUrlPassword"
ENV_SECRET = "canary env value, no shape 77"                # by value: MY_SERVICE_API_KEY
REGISTERED = "canary-registered:55"                         # by value: console.secret
BEARER = "canaryBearerCredential123"
BASIC = "Y2FuYXJ5OnBhc3N3b3JkMTIz"
VAPID = "canaryJwtHead.canaryJwtBody.canaryJwtSig"
QUERY_TOKEN, QUERY_KEY = "canaryQueryToken1", "canaryQueryKey2"
ASSIGNED = "canaryAssignedPassword"
HEADER_KEY = "canaryHeaderKey9"
LONG_RUN = "canaryForeignKey" + "Q8" * 14                   # no shape but its length: foreign's rule
PROMPT = "CANARY-PROMPT the user's private task text, after the two dashes"
MESSAGE = "CANARY-MESSAGE what the user said"
COMMIT = "CANARY-COMMIT a commit message"
TITLE = "CANARY-TITLE a thread title"
SYSTEM = "CANARY-SYSTEM a system prompt"
ONE_WORD = "CANARY-ONE-WORD"                                # text with no space in it
HEADER = "X-Custom: CANARY-HEADER"
NOTE = "CANARY-NOTE the user likes short reports"
# by value, and not as a line holds them: pasted with its newline (the usual CI mistake), padded,
# with a tab inside, with a quote and a space
ENV_NEWLINE, ENV_PADDED = "canaryNl-secret99", "canaryPadded-secret77"
ENV_TAB, ENV_QUOTED = "canaryTabA\tcanaryTabB", 'canaryQuotedA"mid canaryQuotedB'
PAIR = "canaryPairValue7"                                   # one word, no shape: only its name says secret
CANARIES = (CHAT_TOKEN, AGENT_TOKEN, USER_TOKEN, INSTALL_KEY, COOKIE, PROOF, PROVIDER_KEY, ROUTER_KEY,
            GITHUB_TOKEN, GITLAB_TOKEN, URL_PASSWORD, ENV_SECRET, REGISTERED, BEARER, BASIC, VAPID,
            QUERY_TOKEN, QUERY_KEY, ASSIGNED, HEADER_KEY, LONG_RUN, PROMPT, MESSAGE, COMMIT, TITLE,
            SYSTEM, HEADER, NOTE, ONE_WORD, "CANARY", "canaryNl", "canaryPadded", "canaryTab", "canaryQuoted",
            PAIR, "canaryWord")


def wb(*argv) -> tuple[int, str, str]:
    """(exit status, stdout, stderr) of wb ARGV, in-process."""
    out, err, code = io.StringIO(), io.StringIO(), 0
    with redirect_stdout(out), redirect_stderr(err):
        try:
            cli.main(list(argv))
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 1
    return code, out.getvalue(), err.getvalue()


class Log(tw.Base):
    """A test's own state directory, and its log read back."""

    def logs(self) -> Path:
        return console.path().parent

    def text(self) -> str:
        return "".join(p.read_text() for p in (self.logs() / console.OLD, self.logs() / console.LOG) if p.exists())

    def lines(self, *srcs: str) -> list[str]:
        """The log's lines: every one, or with ``srcs`` those of these parts alone. A test of one
        part's lines reads that part's: counted among every line of the log, the command's record
        broke the day another part said its own line for the same command (`settings changed
        key=splash` beside `wb splash off`, the 2026-12-07 merge). What may never be in the log
        is looked for in text(), the whole of it, whoever wrote the line."""
        got = self.text().splitlines()
        return [ln for ln in got if re.match(r"\S+ [NV] (\S+)\[\d+\]", ln).group(1) in srcs] if srcs else got

    def bodies(self, *srcs: str) -> list[str]:
        """Each line (lines) without its stamp and pid: `N wb status by=terminal …`."""
        return [re.sub(r"^\S+ ([NV]) ([a-z0-9_-]+)\[\d+\]", r"\1 \2", ln) for ln in self.lines(*srcs)]

    def verbose(self) -> None:
        console.set_level("verbose", by="test")

    def plant(self) -> None:
        """The secrets a process knows by value: the chat token's file, a credential in the
        environment, one registered."""
        Path(os.environ["WB_CHAT_TOKEN"]).write_text(CHAT_TOKEN + "\n")
        os.environ["MY_SERVICE_API_KEY"] = ENV_SECRET  # Base restores the environment
        os.environ.update(CI_DEPLOY_TOKEN=ENV_NEWLINE + "\n", PADDED_API_KEY=f"  {ENV_PADDED}  ",
                          TAB_SECRET=ENV_TAB, DB_PASSWORD=ENV_QUOTED)
        console.secret(REGISTERED)
        self.addCleanup(console._SECRETS.discard, REGISTERED)


class Scrubbed(Log):
    def test_no_canary_reaches_the_file_from_any_call_at_verbose(self):
        # the design's rule (2026-12-06): the scrubber and the never-pass helpers are the same at
        # both levels; verbose adds events, never payloads. Each canary goes in by the way a
        # careless call site would pass it
        self.plant()
        self.verbose()
        url = f"https://deploy:{URL_PASSWORD}@git.example.com/x.git?token={QUERY_TOKEN}&k={QUERY_KEY}"
        child = ["opencode", "run", "--agent", "wb-code", "--title", TITLE, "--append-system-prompt", SYSTEM,
                 "-m", COMMIT, f"--text={MESSAGE}", "-H", HEADER, "--token", AGENT_TOKEN, "--", PROMPT]
        said = (f"token {CHAT_TOKEN} agent {AGENT_TOKEN} delegate {USER_TOKEN} app {INSTALL_KEY} "
                f"wb_session_0123456789ab={COOKIE} X-WB-Session: {PROOF} key {PROVIDER_KEY} and {ROUTER_KEY} "
                f"gh {GITHUB_TOKEN} gl {GITLAB_TOKEN} {url} env {ENV_SECRET} held {REGISTERED} "
                f"Authorization: Bearer {BEARER} or Basic {BASIC} or vapid t={VAPID}, k=public "
                f"password={ASSIGNED} x-api-key: {HEADER_KEY}")
        wrote = [0]
        for put in (console.say, console.detail):
            def write(*args, **fields):
                wrote[0] += 1
                put(*args, **fields)
            write("test", said)
            write("test", "fields", token=CHAT_TOKEN, agent=AGENT_TOKEN, url=url, key=PROVIDER_KEY,
                  cookie=f"wb_session_0123456789ab={COOKIE}", env=ENV_SECRET, held=REGISTERED,
                  auth=f"Bearer {BEARER}", gh=GITHUB_TOKEN)
            # by value before the line is made one: the secret as the environment holds it, and as
            # a line would (the reviewers, 2026-12-06: each of these was written)
            write("test", f"key is {ENV_NEWLINE} or {ENV_PADDED} or {ENV_TAB} or {ENV_QUOTED}")
            write("test", f"said as a line has it: {ENV_TAB.replace(chr(9), ' ')}", nl=ENV_NEWLINE + "\n",
                  padded=f"  {ENV_PADDED}  ", tab=ENV_TAB, pw=ENV_QUOTED, text=ENV_QUOTED, src=ENV_NEWLINE)
            write("test", f"Authorization: Token {PAIR}")
            write("test", "a config", cfg={"password": PAIR, "token": PAIR}, body=json.dumps({"api_key": PAIR}))
            write("test", console.argv(child), exit=0)
            write("test", console.argv(["claude", "-p", "--", ONE_WORD]))
            write("test", console.argv(["git", "-c", f"http.extraheader=AUTHORIZATION: basic {BASIC}", "push", url]))
            write("test", console.argv(["sh", "-c", f"curl -H 'x-api-key: {HEADER_KEY}' {url} # {NOTE}"]))
            write("test", console.argv(["env", f"MY_KEY={ENV_SECRET}", "wb", "note", "t", "--text", NOTE]))
            # text of one word, which no rule for spaces hides: each by the rule that names it
            write("test", console.argv(["env", "who=canaryWordHead", "wb", "status"]))
            write("test", console.argv(["make", "CC=canaryWordEnv", "-E", "lower=canaryWordSet", "all"]))
            write("test", console.argv(["git", "-c", "credential.helper=canaryWordPair", "-chttp.extraheader=canaryWordGlued",
                                        "commit", "-mcanaryWordMessage", "-am", "canaryWordBundle"]))
            write("test", console.argv(["git", "--config-env", "http.extraheader=canaryWordSpaced", "fetch"]))
            write("test", console.argv(["tool", "--hf-token", "canaryWordA", "--client-secret", "canaryWordB", "-passin",
                                        "pass:canaryWordC", "--Message", "canaryWordD", "--TEXT=canaryWordE", "--prompt",
                                        "canaryWordF", "--data-raw", "canaryWordG", "--raw-field", "body=canaryWordH",
                                        "--api_key", "canaryWordI", "--config-env=http.extraheader=canaryWordJ"]))
            write("test", console.argv(["curl", "-sH", "X-K:canaryWordK", "--user", "u:canaryWordL", "-d", "canaryWordM"]))
            # and a command line as one string, split as a shell splits it
            write("test", console.argv(f"git commit -m '{COMMIT}' --author 'canaryWord N'"))
            write("test", console.argv(f'wb chat reply --text "{MESSAGE}"'))
            write("test", console.argv(f"sh -c 'echo {NOTE}; ls"))  # a quote never closed
            write("test", console.err(subprocess.TimeoutExpired(child, 5)))
            write("test", console.err(subprocess.CalledProcessError(3, ["gh", "pr", "create", "--title", TITLE])))
            write("test", console.err(ValueError(f"Invalid header value b'Bearer {BEARER}' ({LONG_RUN})")))
            write("test", console.err(OSError(f"{url} answered HTTP 401: {said}")))
            write("test", console.foreign(f"\n401 unauthorized: key {LONG_RUN} is not valid for {said}\n{NOTE}"))
            write("test", console.foreign(said.encode()), size=console.size(PROMPT))
            write("test", console.foreign(json.dumps({"error": "invalid_grant", "refresh_token": PAIR, "password": PAIR})))
        got = self.text()
        self.assertEqual(len(got.splitlines()), wrote[0] + 1, got)  # every call wrote its line (and the level's)
        for canary in CANARIES:
            self.assertNotIn(canary, got)
        # and what stands in their place says what was there
        self.assertIn(console.REDACTED, got)
        self.assertIn(f"opencode run --agent wb-code --title <{len(TITLE)} chars> --append-system-prompt "
                      f"<{len(SYSTEM)} chars> -m <{len(COMMIT)} chars> --text=<{len(MESSAGE)} chars> "
                      f"-H <{len(HEADER)} chars> --token <{len(AGENT_TOKEN)} chars> -- <{len(PROMPT)} chars> exit=0", got)
        self.assertIn("timed out after 5 s (opencode)", got)
        self.assertIn("exit 3 (gh)", got)
        self.assertIn("https://[redacted]@git.example.com/x.git?…", got)
        self.assertIn(f'size="{len(PROMPT)} chars, 1 line"', got)
        self.assertIn("env who=<14 chars> wb status", got)
        self.assertIn("make CC=<13 chars> -E lower=<13 chars> all", got)
        self.assertIn("git -c credential.helper=<14 chars> -chttp.extraheader=<15 chars> commit -m<17 chars> -am <16 chars>", got)
        self.assertIn("curl -sH <15 chars> --user <13 chars> -d <11 chars>", got)
        self.assertIn(f"git commit -m <{len(COMMIT)} chars> --author <12 chars>", got)
        self.assertIn(f"wb chat reply --text <{len(MESSAGE)} chars>", got)
        self.assertIn(f"sh <{len(NOTE) + 13} chars>", got)
        self.assertIn('auth="[redacted]" gh=[redacted]', got)
        self.assertIn("key is [redacted] or [redacted] or [redacted] or [redacted]", got)
        self.assertIn("Authorization: [redacted]", got)
        self.assertIn("cfg=\"{'password': [redacted], 'token': [redacted]}\" body=\"{'api_key': [redacted]}\"", got)
        # tail scrubs again as it reads: nothing in what the Console is handed either, nor a
        # secret the process came to hold after the line was written
        later = "canary-known-later:91"
        console.say("test", f"a child said {later}")
        self.assertIn(later, self.text())
        console.secret(later)
        self.addCleanup(console._SECRETS.discard, later)
        shown = json.dumps(console.tail(n=100))
        for canary in (*CANARIES, later):
            self.assertNotIn(canary, shown)
        self.assertIn("a child said [redacted]", shown)

    def test_what_wb_itself_writes_stays_readable(self):
        # the any-long-run rule is foreign's alone (chat.mirror_text's note): every commit hash,
        # session id and path would go. And `key=` is a Settings row's key, not a credential
        sha, session = "9e71ca59" * 5, "0f2c1d3e-4b5a-6978-8a9b-0c1d2e3f4a5b"
        console.say("test", f"accepted {sha}", session=session, key="web-boot", tokens="1,204",
                    path=console.where(Path.home() / ".local/state/workbench/tasks/t1"))
        self.assertEqual(self.bodies(), [f"N test accepted {sha} session={session} key=web-boot tokens=1,204 "
                                         "path=~/.local/state/workbench/tasks/t1"])
        self.assertNotIn(sha, console.foreign(f"fatal: bad object {sha}"))

    def test_a_plain_word_in_a_credential_variable_takes_no_word_out_of_the_log(self):
        # by value, GCM_CREDENTIAL_STORE=cache took the word out of every ~/.cache path, and a
        # *_TOKEN_TTL=3600 every such number (why the vendor prefixes of privacy.SECRET_ENV are
        # not console.SECRET_ENV's either: GITHUB_ACTIONS=true)
        os.environ.update(GCM_CREDENTIAL_STORE="cache", SERVICE_TOKEN_TTL="3600", GITHUB_ACTIONS="true",
                          TOKENIZERS_PARALLELISM="false", OTHER_PASSWORD="hunter2")
        console.say("test", "read ~/.cache in 3600 s: true or false, never hunter2")
        self.assertEqual(self.bodies(), ["N test read ~/.cache in 3600 s: true or false, never [redacted]"])

    def test_a_path_variable_of_wbs_own_is_a_path_not_a_secret_whatever_its_name(self):
        # 2026-12-07: WB_CHAT_TOKEN (store.PATH_VARS) has a credential's name and a path's value;
        # by value the path left every line (`push key made path=[redacted]-push`)
        where = os.path.join(os.environ["WB_HOME"], "private", "chat-token")
        os.environ.update(WB_CHAT_TOKEN=where, OTHER_TOKEN="hunter2-hunter2")
        console.say("test", "the key is beside its file", path=where + "-push", never="hunter2-hunter2")
        (body,) = self.bodies()
        self.assertIn(f"path={console.where(where)}-push"[:20], body.replace(where, console.where(where)))
        self.assertIn("chat-token-push", body)
        self.assertNotIn("hunter2", body)

    def test_the_shapes_cover_keyholes_chats_patches_and_the_runners(self):
        # the drift guard: console.py imports nothing, so it copies the shapes; a shape added at
        # its source fails here until it is copied
        self.assertEqual(console.KEYLIKE, tuple(keyhole.KEYLIKE[0:2]))
        self.assertEqual(console.LONG_RUN, keyhole.KEYLIKE[2])
        self.assertEqual(console.MIRROR_SECRETS, tuple(chat.MIRROR_SECRETS))
        self.assertEqual(console.TOKEN, patches.TOKEN.pattern)
        self.assertEqual(console.USERINFO, runner.USERINFO.pattern)
        self.assertTrue(privacy.SECRET_ENV.pattern.startswith(console.SECRET_ENV + "|"), privacy.SECRET_ENV.pattern)
        self.assertEqual(console._SECRET_NAME.flags & re.I, privacy.SECRET_ENV.flags & re.I)
        self.assertEqual(console.ENV_KEEP, privacy.ENV_KEEP)
        for copied in (*console.KEYLIKE, *console.MIRROR_SECRETS, console.TOKEN, r"(?<!\w)" + console.USERINFO):
            self.assertIn(copied, [shape for shape, _ in console._SHAPES])
        # and each source's own example goes, whatever alternative took it
        for sample in ("sk-ant-api03-abcDEF123", "sk-or-v1-abc123", "sk-abcd…wxyz", "xai-abcd1234", "gsk-abcd1234",
                       "Bearer abc.def", "ghp_abcdef0123", "github_pat_abc_123", "ghr_abc123",
                       chat.AGENT_PREFIX + "a" * 43, chat.USER_PREFIX + "b" * 43, chat.INSTALL_PREFIX + "1765-" + "c" * 64,
                       "AKIAABCDEFGHIJKLMNOP", "AIza" + "d" * 35, "xoxb-1234567890-abc",
                       "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----"):
            self.assertEqual(console.scrub(f"a {sample} b"), f"a {console.REDACTED} b", sample)
        for url in ("postgres://user:hunter2@db/x", "https://oauth2:glsecret@gitlab.com/x.git"):
            self.assertTrue(runner.USERINFO.search(url))
            self.assertNotIn(url.split(":")[2].split("@")[0], console.scrub(url))
        self.assertEqual(console.scrub(f"{chat.SESSION_COOKIE}_0123456789ab=1.2.3; Path=/"),
                         f"{chat.SESSION_COOKIE}_0123456789ab={console.REDACTED}; Path=/")
        self.assertEqual(console.scrub(f"{chat.SESSION_HEADER}: {'ab' * 32}"), f"{chat.SESSION_HEADER}: {console.REDACTED}")
        # the chat token's file, where chat keeps it
        self.assertEqual(console._token_path(), str(chat.token_path()))
        with mock.patch.dict(os.environ):
            del os.environ["WB_CHAT_TOKEN"]
            self.assertEqual(console._token_path(), str(chat.token_path()))

    def test_a_new_chat_token_is_scrubbed_once_its_file_changes(self):
        token = Path(os.environ["WB_CHAT_TOKEN"])
        token.write_text(CHAT_TOKEN + "\n")
        self.assertEqual(console.scrub(f"#token is {CHAT_TOKEN}"), f"#token is {console.REDACTED}")
        newer = CHAT_TOKEN[::-1]
        token.write_text(newer + "\n")
        os.utime(token, ns=(1, 1))  # a stamp of its own, whatever the clock's grain
        self.assertEqual(console.scrub(f"now {newer}"), f"now {console.REDACTED}")

    def test_a_secret_pair_loses_its_value_under_every_name(self):
        # the reviewers (2026-12-06): the pair shapes knew ten names and only `=`, so SECRET_KEY=…,
        # passphrase=…, {"refresh_token": "…"} and X-Auth-Token: … were written whole, and a value
        # was replaced only up to its first comma
        query = ("token", "install", "k", "key", "api_key", "api-key", "access_token", "sig", "signature", "secret",
                 "password", "client_secret", "code", "auth", "X-Amz-Credential")
        named = ("token", "secret", "password", "passwd", "api_key", "api-key", "apikey", "access_key", "signature",
                 "passphrase", "credential", "private_key", "SECRET_KEY", "MY_SERVICE_TOKEN", "DB_PASS", "X_PWD",
                 "APP_DSN", "ID_JWT", "GH_PAT", "refresh_token", "id_token", "client_secret", "OPENAI_KEY",
                 "AWS_ACCESS_KEY_ID", "accesskey", "private_key_pem", "privatekey", "credentials", "SECRETS")
        for name in query:
            console.say("test", f"GET /cb?{name}={PAIR}&next=1 and /cb?a=1&{name}={PAIR}#x and /#{name}={PAIR}")
        for name in named:
            console.say("test", f"{name}={PAIR} export {name}='{PAIR}' {name} = \"{PAIR} more\"", **{name: PAIR})
            console.say("test", json.dumps({name: PAIR, "n": 1}), cfg={name: PAIR}, got=repr({name: PAIR}))
        console.say("test", f'token=abc,{PAIR} password="ab\\"{PAIR} and more" body \\"token\\": \\"{PAIR}\\"')
        for header in ("X-Auth-Token", "PRIVATE-TOKEN", "X-Hub-Signature", "Proxy-Authorization", "x-goog-api-key"):
            console.say("test", f"{header}: {PAIR}")
        console.say("test", f"Cookie: a={PAIR}; b={PAIR}", got=f"Set-Cookie: session={PAIR}; Path=/; HttpOnly")
        got = self.text()
        self.assertEqual(len(self.lines()), len(query) + 2 * len(named) + 1 + 5 + 1, got)
        self.assertNotIn(PAIR, got)
        # the names stay, to say what was there
        for name in query:  # a query's pair ends at its &, and the next one stays
            self.assertIn(f"GET /cb?{name}=[redacted]&next=1 and /cb?a=1&{name}=[redacted]#x and /#{name}=[redacted]", got)
        self.assertIn("SECRET_KEY=[redacted] export SECRET_KEY=[redacted] SECRET_KEY = [redacted] SECRET_KEY=[redacted]", got)
        self.assertIn('{"refresh_token": [redacted], "n": 1}', got)
        self.assertIn("token=[redacted] password=[redacted] body", got)
        self.assertIn("X-Auth-Token: [redacted]", got)
        # text wb did not make: a pair written `name: value` too, and the bare names
        for name in (*named, "pwd", "pass", "auth", "key", "tokens", "cookie", "sig"):
            for form in (f"{name}: {PAIR}", f"{name}={PAIR}", f'"{name}":"{PAIR}"', f"error: bad {name}: {PAIR}, retry"):
                self.assertNotIn(PAIR, console.foreign(form), form)
        # which are fields of wb's own lines, and free there: a Settings row's key, a count of tokens
        console.say("test", "kept", key="web-boot", k="v", tokens="1,204", in_tokens=5, pwd="/srv", auth="user",
                    sig="TERM", **{"pass": 2})
        self.assertEqual(self.bodies()[-1], "N test kept key=web-boot k=v tokens=1,204 in_tokens=5 pwd=/srv auth=user "
                                            "sig=TERM pass=2")
        # and what was elided or replaced before stays as it is
        self.assertEqual(console.scrub("--api-key=<5 chars> token=[redacted] x"), "--api-key=<5 chars> token=[redacted] x")

    def test_a_long_run_costs_the_scrubber_a_look_a_character(self):
        # the reviewers (2026-12-06): `\w+://` was tried from every character of a word run and
        # gave the whole run back each time: 6 s for a refusal quoting one 40,000-character word,
        # 3.8 s for a tail of 200 long lines, the square of the length
        for shape, _ in (*console._SHAPES, *console._HARD_SHAPES):
            self.assertIsNone(re.search(r"(?<!\(\?<!\\w\))\\w\+://", shape), shape)
        self.assertIsNotNone(re.search(r"(?<!\(\?<!\\w\))\\w\+://", console.USERINFO))  # what the check sees
        began = time.monotonic()
        for run in ("x" * 100_000, "ab12" * 25_000, "aZ9_-" * 20_000, "token" * 20_000, "wb_session" * 10_000):
            self.assertEqual(console.scrub(run), run)
            self.assertEqual(console.scrub(run, hard=True), console.REDACTED)
        self.assertLess(time.monotonic() - began, 30)  # a second or so; squared, minutes

    def test_the_credential_names_are_matched_once_however_large_the_environment(self):
        # the reviewers (2026-12-06): the cache of names was cleared at 256, so a shell of nix,
        # conda or direnv had every name matched again on every line
        os.environ.update({f"WB_TEST_PLAIN_{i}": f"value-{i}" for i in range(400)})
        console.say("test", "first")
        matched = []

        class Counting:
            def search(self, name):
                matched.append(name)
                return re.search(console.SECRET_ENV, name, re.I)
        with mock.patch.object(console, "_SECRET_NAME", Counting()):
            console.say("test", "second")
            console.scrub("third")
            self.assertEqual(matched, [])
            os.environ["WB_TEST_LATER_TOKEN"] = "canaryWordLater"  # one set since: its name, once
            self.assertEqual(console.scrub("now canaryWordLater"), "now [redacted]")
            self.assertEqual(matched, ["WB_TEST_LATER_TOKEN"])

    def test_only_what_is_long_enough_to_be_a_secret_is_one_by_value(self):
        token = Path(os.environ["WB_CHAT_TOKEN"])
        token.write_text("fifteen-chars-x\n")  # no token of chat's is this short: a word, not a secret
        os.environ.update(SHORT_TOKEN="abc", PADDED_TOKEN="  ab  ")
        for no in ("abc", " ab ", None, 12345678, b"ab", ""):
            console.secret(no)
        console.secret(b"canaryWordBytes")  # the keyhole holds its key as bytes
        console.secret("  canaryWordPadded\n")
        self.addCleanup(console._SECRETS.clear)
        self.assertEqual(console.scrub("abc ab fifteen-chars-x 12345678 canaryWordBytes canaryWordPadded."),
                         "abc ab fifteen-chars-x 12345678 [redacted] [redacted].")
        token.write_text("sixteen-chars-xy\n")
        os.utime(token, ns=(1, 1))
        self.assertEqual(console.scrub("sixteen-chars-xy fifteen-chars-x"), "[redacted] fifteen-chars-x")

    def test_argv_cuts_the_prompt_elides_text_and_keeps_names_and_paths(self):
        self.assertEqual(console.argv(["wb", "start", "t1", "--spec", "/my specs/a.md", "--model", "big", "--test",
                                       "pytest -k x", "--param", "who=the user's name", "--url",
                                       "https://u:p@h.example:8080/v1?key=1", "--stop", "--when-idle"]),
                         'wb start t1 --spec "/my specs/a.md" --model big --test <11 chars> --param who=<15 chars> '
                         "--url https://h.example:8080 --stop --when-idle")
        # a --url's port is kept only when it is one: what stands there in a mistyped URL is as
        # likely the password (the 2026-12-07 smoke test: `--url http://host:<the word>/v1` shown whole)
        self.assertEqual([console.argv(["wb", "model", "add", "a/b", "--url", u]).split("--url ")[1] for u in (
            f"http://images.invalid:{URL_PASSWORD}/v1", f"http://deploy:{URL_PASSWORD}@images.invalid:11434/v1",
            f"http://a:{URL_PASSWORD}:8080/v1", "http://[::1]:8080/v1", f"http://[::1]:{URL_PASSWORD}/v1", "http://[fe80::1]/v1",
            f"{URL_PASSWORD}@images.invalid/v1")],
            ["http://images.invalid", "http://images.invalid:11434", "http://a", "http://[::1]:8080", "http://[::1]",
             "http://[fe80::1]", f"<{len(URL_PASSWORD) + 18} chars>"])
        self.assertEqual(console.argv(["claude", "-p", "--", "one", "two"]), "claude -p -- <7 chars>")
        self.assertEqual(console.argv(["wb", "steer", "t", "--text", "--careful"]), "wb steer t --text --careful")
        self.assertEqual(console.argv(["wb", "steer", "t", "--text", "- a list item"]), "wb steer t --text <13 chars>")
        self.assertEqual(console.argv(["wb", "image", console.elide("a cat"), "--brief", console.elide("x")]),
                         "wb image <5 chars> --brief <1 char>")
        self.assertEqual(console.argv(["curl", "http://localhost:8090/#token=abc"]), "curl http://localhost:8090/?…")
        self.assertEqual(console.argv(["x", "y" * 201]), "x <201 chars>")
        # one string is split as a shell splits it: a quoted value is one word, and lost only its
        # first (the reviewers, 2026-12-06); one that can't be split keeps its program alone
        self.assertEqual(console.argv("git commit -m 'one two three' --amend"), "git commit -m <13 chars> --amend")
        self.assertEqual(console.argv(b"sh -c 'echo x; ls'"), "sh -c <10 chars>")
        self.assertEqual(console.argv("sh -c 'never closed"), "sh <16 chars>")
        self.assertEqual(console.argv("git"), "git")

    def test_argv_reads_a_one_letter_flag_as_its_program_does(self):
        # the reviewers (2026-12-06): one flat list of flags hid the verb of a restart, every
        # runner's module, the model and the branch, which is what a child's line is read for
        for line in (["systemctl", "--user", "restart", "wb-chat.service"], ["journalctl", "--user", "-u", "wb-chat"],
                     ["python3.14", "-X", "utf8", "-m", "workbench.runner", "t1"],
                     ["opencode", "run", "--agent", "wb-code", "-m", "prov/model"],
                     ["git", "worktree", "add", "-b", "wb/t1", "/p"], ["git", "push", "-u", "origin", "b"],
                     ["git", "add", "-f", "-N", "--"], ["sudo", "-E", "systemctl", "restart", "x"],
                     ["/usr/bin/systemctl", "--user", "restart", "wb-chat.service"], ["ssh", "-p", "22", "host"]):
            self.assertEqual(console.argv(line), " ".join(line))
        for line, shown in ((["/usr/bin/git", "commit", "-qm", "oneword"], "/usr/bin/git commit -qm <7 chars>"),
                            (["gh", "pr", "create", "-t", "oneword", "-b", "body"], "gh pr create -t <7 chars> -b <4 chars>"),
                            (["curl", "--user", "u:p", "-H", "X:y", "u"], "curl --user <3 chars> -H <3 chars> u"),
                            (["claude", "-p", "oneword"], "claude -p <7 chars>"),
                            (["claude", "-p", "--model", "x"], "claude -p --model x"),
                            (["python3", "/x/bin/wb", "accept", "t", "-m", "oneword"], "python3 /x/bin/wb accept t -m <7 chars>"),
                            # a program nobody named: every one-letter flag of the list, the careful side
                            (["unknown", "-m", "oneword", "-f", "-N", "--user", "u"], "unknown -m <7 chars> -f -N --user <1 char>"),
                            (["git", "log", "--format=%H %s", "-n", "3"], "git log --format=<5 chars> -n 3")):
            self.assertEqual(console.argv(line), shown)
        self.assertLessEqual(console.AMBIGUOUS, console.VALUE_FLAGS)

    def test_err_size_and_where_say_what_a_line_may(self):
        self.assertEqual(console.err(subprocess.TimeoutExpired("claude -p -- secret", 2.5)), "timed out after 2.5 s (claude)")
        self.assertEqual(console.err(subprocess.CalledProcessError(128, ["/usr/bin/git", "push", "https://u:p@h/x"])),
                         "exit 128 (git)")
        self.assertEqual(console.err(FileNotFoundError(2, "No such file or directory", str(Path.home() / "x"))),
                         "FileNotFoundError: [Errno 2] No such file or directory: ~/x")
        self.assertEqual(console.err(KeyError()), "KeyError")
        self.assertEqual(console.err(RuntimeError("first\nsecond")), "RuntimeError: first")
        self.assertEqual(console.size("a\nb\n"), "4 chars, 2 lines")
        self.assertEqual(console.size("x" * 1204), "1,204 chars, 1 line")
        self.assertEqual(console.size(""), "0 chars, 0 lines")
        self.assertEqual(console.where(Path.home()), "~")
        self.assertEqual(console.where("/etc/hosts"), "/etc/hosts")
        # foreign text: its first line, what prints, cut to n; nothing is no text
        self.assertEqual(console.foreign("\n a\x07b " + "cd " * 20 + "\nsecond", 10), "a b cd cd ")
        self.assertEqual(len(console.foreign("word " * 100)), 200)
        self.assertEqual((console.foreign(None), console.foreign(""), console.foreign("x", 0), console.where(None)),
                         ("", "", "", ""))

    def test_an_exception_whose_message_is_the_url_it_was_given_is_said_by_its_type_alone(self):
        # the 2026-12-07 merge: a URL with a password and no port makes http.client say
        # `nonnumeric port: 'pw@host'`, no scheme before it, so no shape for the scrubber, and the
        # models lane's line for each request wrote an image server's password at verbose. Each
        # error here is the standard library's own, raised by the call wb makes
        def raised(call, *a):
            try:
                call(*a)
            except Exception as e:  # noqa: BLE001: whatever the library raises is the subject
                return e
            self.fail(f"{call} took {a}")
        host = f"deploy:{URL_PASSWORD}@images.invalid"
        quoting = (raised(http.client.HTTPConnection, host),                              # InvalidURL: nonnumeric port
                   raised(urllib.request.urlopen, f"{URL_PASSWORD}@images.invalid/v1"),   # unknown url type: '<all of it>'
                   raised(lambda u: urllib.parse.urlsplit(u).port, f"http://images.invalid:{URL_PASSWORD}/v1"),
                   raised(urllib.parse.urlsplit, f"http://deploy:{URL_PASSWORD}@images\u2100.invalid/v1"),  # netloc '…'
                   raised(ipaddress.ip_address, f"{URL_PASSWORD}.invalid"),
                   # no word of its message says URL: known by where it was raised (urllib.parse)
                   raised(urllib.parse.parse_qs, BEARER, False, True),                    # bad query field: '…'
                   raised(urllib.request.urlopen, f"{URL_PASSWORD}:x@images.invalid/v1"),  # URLError: the user name as a scheme
                   # ones wb builds itself (a test's, a wrapper's): no traceback says where from
                   http.client.BadStatusLine(f"HTTP/1.1 {URL_PASSWORD}"),
                   ValueError(f"Invalid header value b'Bearer {BEARER}'"),
                   ValueError(f"unknown url type: 'updates:{URL_PASSWORD}@feeds.example.org/cast.xml'"))
        self.assertEqual([console.err(e) for e in quoting],
                         ["InvalidURL", "ValueError", "ValueError", "ValueError", "ValueError", "ValueError", "URLError",
                          "BadStatusLine", "ValueError", "ValueError"])
        for e in quoting:  # each one quoted it (a scheme in lower case)
            self.assertRegex(str(e).lower(), f"{URL_PASSWORD}|{BEARER}".lower())
            console.say("test", "a request failed", err=console.err(e))
        self.assertEqual(len(self.lines()), len(quoting))
        for canary in (URL_PASSWORD, BEARER):
            self.assertNotIn(canary.lower(), self.text().lower())
        # and what says where or why, never what it was given, keeps its words
        self.assertEqual(console.err(raised(json.loads, "{")),
                         "JSONDecodeError: Expecting property name enclosed in double quotes: line 1 column 2 (char 1)")
        self.assertEqual(console.err(ValueError("gpu.json: not an object")), "ValueError: gpu.json: not an object")
        self.assertEqual(console.err(urllib.error.URLError(OSError(-2, "Name or service not known"))),
                         "URLError: <urlopen error [Errno -2] Name or service not known>")
        self.assertEqual(console.err(http.client.RemoteDisconnected("Remote end closed connection without response")),
                         "RemoteDisconnected")



class Written(Log):
    def test_a_line_is_one_line_whatever_it_is_given(self):
        console.say("server", "started", port=8090, kept_by="systemd", note="two words", gone=None, said='a "q"')
        console.say("Run Driver!", "first\nsecond\r\nthird\x00\x1b[31m\u2028end", why="a\nb")
        console.say("test", "x" * 10_000, tail="y" * 10_000)
        console.say("", 5, n=3.5)
        # a field of any name: src= and text= raised TypeError at the call (the reviewers, 2026-12-06)
        console.say("media", "made", text="t", src="/a/b", raw=b"ab c", **{"a b": 1, "c=d": 2, "é": 3})
        console.detail("git", "copied", src="/a", text="unseen at normal")
        got = self.lines()
        self.assertEqual(len(got), 5, got)
        for ln in got:
            self.assertRegex(ln, LINE)
            self.assertLessEqual(len(ln), console.LINE_MAX)
            self.assertFalse(re.search("[\x00-\x1f\x7f\u2028]", ln), ln)
        self.assertEqual(self.bodies()[0], "N server started port=8090 kept_by=systemd note=\"two words\" said=\"a 'q'\"")
        self.assertEqual(self.bodies()[1], "N rundriver first second  third  [31m end why=\"a b\"")
        self.assertEqual(self.bodies()[3], "N wb 5 n=3.5")
        self.assertEqual(self.bodies()[4], 'N media made text=t src=/a/b raw="ab c" a_b=1 c_d=2 _=3')
        self.assertIn(f"[{os.getpid()}] ", got[0])
        self.assertEqual(self.text()[-1], "\n")
        self.assertEqual(oct(self.logs().stat().st_mode & 0o777), "0o700")
        self.assertEqual(oct(console.path().stat().st_mode & 0o777), "0o600")

    def test_detail_writes_only_at_verbose_and_the_level_cache_follows_a_change(self):
        clock = [1000.0]
        with mock.patch.object(console, "_clock", lambda: clock[0]):
            self.assertEqual(console.level(), "normal")
            console.detail("test", "unseen")
            self.assertFalse(self.logs().exists())  # a level asked, a line not written: nothing made
            # as another process sets it (wb logs level verbose, the web app's row): followed
            # within LEVEL_SECS, never at once (a hot path pays a lookup, not a stat)
            store.write_json(self.logs() / console.LEVEL, {"level": "verbose", "by": "web", "ts": 1})
            self.assertFalse(console.verbose())
            clock[0] += console.LEVEL_SECS - 0.1
            self.assertFalse(console.verbose())
            clock[0] += 0.2
            self.assertTrue(console.verbose())
            console.detail("test", "seen")
            store.write_json(self.logs() / console.LEVEL, {"level": "normal", "by": "web", "ts": 2})
            os.utime(self.logs() / console.LEVEL, ns=(5, 5))
            clock[0] += console.LEVEL_SECS + 0.1
            console.detail("test", "unseen again")
            self.assertEqual(self.bodies(), ["V test seen"])
            # unreadable is normal
            (self.logs() / console.LEVEL).write_text("{not json")
            clock[0] += console.LEVEL_SECS + 0.1
            self.assertEqual(console.level(), "normal")

    def test_set_level_is_kept_with_who_set_it_and_says_one_normal_line(self):
        console.set_level("verbose", by="web:hermes")
        row = store.read_json(self.logs() / console.LEVEL)
        self.assertEqual((row["level"], row["by"]), ("verbose", "web:hermes"))
        self.assertIsInstance(row["ts"], float)
        self.assertTrue(console.verbose())  # this process at once
        console.set_level("normal")
        self.assertEqual(self.bodies(), ["N console level verbose was=normal by=web:hermes",
                                         "N console level normal was=verbose"])
        with self.assertRaises(ValueError):
            console.set_level("debug")
        self.assertEqual(sorted(p.name for p in self.logs().iterdir()), [console.LEVEL, console.LOG])
        # a command's own write, unlike a line: on a machine with no state directory yet it makes one
        fresh = Path(os.environ["WB_HOME"]).parent / "fresh"
        os.environ["WB_HOME"] = str(fresh)
        console.set_level("verbose", by="terminal")
        self.assertEqual((console.level(), self.bodies()), ("verbose", ["N console level verbose was=normal by=terminal"]))

    def test_nothing_reaches_stdout_or_stderr(self):
        # both are parsed (the mod JSON-parses them joined, Settings takes the last line as what
        # wb said): in a process of its own, so a write to the descriptors themselves shows too
        code = ("from workbench import console\n"
                "console.say('test', 'a line', n=1); console.detail('test', 'unseen')\n"
                "console.set_level('verbose', by='test'); console.detail('test', 'seen')\n"
                "console.say('test', console.err(ValueError('x')), a=console.argv(['git', 'status']))\n"
                "console.foreign(b'\\xff\\x00'); console.tail(); console.tail(after='nonsense')\n"
                "import os; os.environ['WB_HOME'] = '/proc/nowhere/state'\n"
                "console.say('test', 'lost'); console.detail('test', 'lost'); console.tail(); console.level()\n")
        ran = subprocess.run([sys.executable, "-X", "utf8", "-c", code], cwd=ROOT, capture_output=True, timeout=120)
        self.assertEqual((ran.returncode, ran.stdout, ran.stderr), (0, b"", b""))
        self.assertEqual(self.bodies(), ["N test a line n=1", "N console level verbose was=normal by=test", "V test seen",
                                         "N test ValueError: x a=\"git status\""])

    def test_a_log_that_cannot_be_written_never_raises_and_makes_no_state_directory(self):
        home = Path(os.environ["WB_HOME"])
        # no state directory: none is made for a line (wb doctor once made the user's token by looking)
        os.environ["WB_HOME"] = str(home.parent / "absent")
        console.say("test", "lost")
        console.detail("test", "lost")
        self.assertEqual(console.tail(), {"lines": [], "next": "0.0", "reset": False})
        self.assertFalse((home.parent / "absent").exists())
        # a file where the directory would be
        os.environ["WB_HOME"] = str(home.parent / "blocked")
        (home.parent / "blocked").mkdir()
        (home.parent / "blocked" / console.DIR).write_text("in the way\n")
        console.say("test", "lost")
        self.assertEqual((home.parent / "blocked" / console.DIR).read_text(), "in the way\n")
        # a directory that may not be written (an agent's lane, a read-only mount)
        os.environ["WB_HOME"] = str(home)
        console.say("test", "kept")
        self.logs().chmod(0o500)
        self.addCleanup(self.logs().chmod, 0o700)
        console.path().chmod(0o400)
        console.say("test", "lost")
        self.logs().chmod(0o700)
        console.path().chmod(0o600)
        # a full disk, at the write itself
        with mock.patch.object(console.os, "write", side_effect=OSError(28, "No space left on device")):
            console.say("test", "lost")
        # and a value that can't be said
        class Unsayable:
            def __str__(self):
                raise RuntimeError("no")
        console.say("test", Unsayable(), field=Unsayable())
        console.say("test", "kept too")
        self.assertEqual(self.bodies(), ["N test kept", "N test kept too"])
        # a state directory removed under a process that wrote there (a test's, a late writer's):
        # never made again
        os.environ["WB_HOME"] = str(home.parent / "removed")
        (home.parent / "removed").mkdir()
        console.say("test", "kept")
        self.assertTrue(console.path().exists())
        shutil.rmtree(home.parent / "removed")
        console.say("test", "lost")
        self.assertFalse((home.parent / "removed").exists())

    def test_a_shared_state_directory_keeps_each_machines_log_apart(self):
        # on a network home several machines share $WB_HOME (store.machine_dir): the log is one
        # machine's, in its own directory, which is made only where the state directory is
        home = Path(os.environ["WB_HOME"])
        with mock.patch.object(store, "network_fs", lambda real: "nfs4"):
            os.environ["WB_HOME"] = str(home.parent / "absent")
            console.say("test", "lost")
            self.assertFalse((home.parent / "absent").exists())
            os.environ["WB_HOME"] = str(home)
            console.say("test", "kept")
            self.assertEqual(console.path(), home / "machines" / store.machine() / console.DIR / console.LOG)
            self.assertEqual(self.bodies(), ["N test kept"])
            self.assertTrue(fnmatch.fnmatch(str(self.logs().relative_to(home)), cli.LOG_DIRS[1]))
            self.assertEqual(wb("logs", "-n", "1")[1].split("] ")[1], "kept\n")
            # as the next process finds it: a home with machines/ in it is asked of store at a look too
            console._DIRS.clear()
            self.assertEqual(console.path(), home / "machines" / store.machine() / console.DIR / console.LOG)
            self.assertFalse((home / console.DIR).exists())

    def test_a_look_at_the_level_never_asks_the_mount_table(self):
        # the reviewers (2026-12-06): every wb command asks the level, and on macOS the answer
        # went through store.network_fs (a `mount` child) and store.machine (an `ioreg` one): a
        # fork and exec added to each of the hosts' polls
        asked, real = [], store.network_fs
        with mock.patch.object(store, "network_fs", lambda path: asked.append(path) or real(path)), \
                mock.patch.object(store, "machine", lambda: asked.append("machine") or "box"):
            console.level()
            console.detail("test", "unseen")
            console.tail()
            console.path()
            self.assertEqual(wb("logs", "level")[1], "normal\n")
            self.assertEqual(asked, [])
            console.say("test", "first")  # the first line of a home says whose it is: once
            self.assertEqual(asked, [os.path.realpath(store.home())])
            console._DIRS.clear()
            console._LEVELS.clear()  # as the next process finds it: the log's directory is there
            console.say("test", "second")
            self.assertEqual((wb("splash", "off")[0], console.level()), (0, "normal"))
            self.assertEqual(asked, [os.path.realpath(store.home())])
        self.assertEqual([b.split(" by=")[0] for b in self.bodies("test", "wb")],
                         ["N test first", "N test second", "N wb splash off"])

    def test_a_file_another_writer_just_rotated_is_not_rotated_again(self):
        # two writers find the file over the size; the second, once it holds the lock, looks again
        console.say("test", "the new file's first line")
        console._rotate(str(self.logs()))
        self.assertFalse((self.logs() / console.OLD).exists())
        self.assertEqual(self.bodies(), ["N test the new file's first line"])

    def test_rotation_keeps_one_older_file(self):
        with mock.patch.object(console, "MAX_BYTES", 600):
            for i in range(60):
                console.say("test", f"line {i:02d}")
        self.assertEqual(sorted(p.name for p in self.logs().iterdir()), [console.ROTATE_LOCK, console.LOG, console.OLD])
        newer = [ln.split()[-1] for ln in console.path().read_text().splitlines()]
        older = [ln.split()[-1] for ln in (self.logs() / console.OLD).read_text().splitlines()]
        # the newest lines, in order, across the two; what came before the older file is gone
        self.assertEqual(older + newer, [f"{i:02d}" for i in range(60)][-len(older + newer):])
        self.assertEqual(newer[-1], "59")
        self.assertTrue(older and len(older + newer) < 60, (older, newer))
        self.assertLessEqual((self.logs() / console.OLD).stat().st_size, 600 + 80)
        self.assertEqual(oct(console.path().stat().st_mode & 0o777), "0o600")

    def test_a_writer_that_finds_another_rotating_writes_where_it_is(self):
        console.say("test", "first")
        held = os.open(self.logs() / console.ROTATE_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, held)
        fcntl.flock(held, fcntl.LOCK_EX)
        with mock.patch.object(console, "MAX_BYTES", 10):
            console.say("test", "second")  # over the size, the lock another's: no wait, no rename
        self.assertFalse((self.logs() / console.OLD).exists())
        self.assertEqual(self.bodies(), ["N test first", "N test second"])

    def test_tail_gives_a_cursor_and_says_reset_once_the_file_is_another(self):
        self.assertEqual(console.tail(), {"lines": [], "next": "0.0", "reset": False})
        for i in range(5):
            console.say("test", f"line {i}", n=i)
        got = console.tail(n=2)
        self.assertEqual([(r["level"], r["src"], r["pid"], r["text"]) for r in got["lines"]],
                         [("normal", "test", os.getpid(), "line 3 n=3"), ("normal", "test", os.getpid(), "line 4 n=4")])
        self.assertRegex(got["lines"][0]["ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}[+-]\d\d:\d\d$")
        self.assertFalse(got["reset"])
        # nothing new: the same cursor back
        self.assertEqual(console.tail(after=got["next"]), {"lines": [], "next": got["next"], "reset": False})
        self.verbose()
        console.detail("test", "line 5")
        more = console.tail(after=got["next"])
        self.assertEqual([(r["level"], r["text"]) for r in more["lines"]],
                         [("normal", "level verbose was=normal by=test"), ("verbose", "line 5")])
        # a cursor from before the first line was written loses nothing; n at most, then onward
        first = console.tail(after="0.0", n=3)
        self.assertEqual(([r["text"][:6] for r in first["lines"]], first["reset"]), (["line 0", "line 1", "line 2"], False))
        rest = console.tail(after=first["next"], n=100)
        self.assertEqual([r["text"][:6] for r in rest["lines"]], ["line 3", "line 4", "level ", "line 5"])
        self.assertEqual(rest["next"], more["next"])
        # a plain byte offset is a cursor too
        one = console.tail(after=0, n=1)
        self.assertEqual(one["lines"][0]["text"], "line 0 n=0")
        # past the file, or nothing of ours: from the oldest line, and said so
        size = console.path().stat().st_size
        for stale in (f"{more['next'].split('.')[0]}.{size + 1}", "nonsense", -4):
            lost = console.tail(after=stale, n=2)
            self.assertEqual(([r["text"][:6] for r in lost["lines"]], lost["reset"]), (["line 0", "line 1"], True), stale)
        # a rotation: the cursor's file is the older one now. What was written to it since the
        # last look comes first, then the new file's lines: nothing lost, and no reset (the
        # reviewers, 2026-12-06: a follower lost the burst that crossed the size)
        console.say("test", "before the rotation")
        os.replace(console.path(), self.logs() / console.OLD)
        console.say("test", "after the rotation")
        turned = console.tail(after=more["next"])
        self.assertEqual(([r["text"] for r in turned["lines"]], turned["reset"]),
                         (["before the rotation", "after the rotation"], False))
        self.assertEqual(console.tail(after=turned["next"]), {"lines": [], "next": turned["next"], "reset": False})
        # n at most across the two: the older file's cursor until it is read out
        step = console.tail(after=first["next"], n=2)
        self.assertEqual(([r["text"][:6] for r in step["lines"]], step["reset"]), (["line 3", "line 4"], False))
        self.assertEqual(step["next"].split(".")[0], first["next"].split(".")[0])
        rest = console.tail(after=step["next"], n=4)
        self.assertEqual(([r["text"][:6] for r in rest["lines"]], rest["reset"], rest["next"]),
                         (["level ", "line 5", "before", "after "], False, turned["next"]))
        exact = console.tail(after=step["next"], n=3)  # the older file's last line ends an answer: its cursor still
        self.assertEqual([r["text"] for r in console.tail(after=exact["next"])["lines"]], ["after the rotation"])
        # with no cursor, the older file fills what the newer is short of
        self.assertEqual([r["text"][:6] for r in console.tail(n=3)["lines"]], ["line 5", "before", "after "])
        with mock.patch.object(console, "TAIL_MAX", 2):  # the most one answer holds, whatever is asked
            self.assertEqual([r["text"][:6] for r in console.tail(n=100)["lines"]], ["before", "after "])
        self.assertEqual(len(console.tail(n="many")["lines"]), 9)  # no number: the default
        # a cursor past the older file's end, or of a file that is neither (two rotations behind):
        # from the oldest line of the current file, and said so
        console.say("test", "and a second line")
        for stale in (f"{more['next'].split('.')[0]}.{size + 10_000}", "0badc0de.12"):
            lost = console.tail(after=stale)
            self.assertEqual(([r["text"] for r in lost["lines"]], lost["reset"]),
                             (["after the rotation", "and a second line"], True), stale)
        os.unlink(self.logs() / console.OLD)
        early = console.tail(after=one["next"])
        self.assertLess(int(one["next"].split(".")[1]), console.path().stat().st_size)
        self.assertEqual(([r["text"] for r in early["lines"]], early["reset"]),
                         (["after the rotation", "and a second line"], True))
        # a line still being written isn't one yet
        with open(console.path(), "a") as fh:
            fh.write("2026-12-06T00:00:00.000+00:00 N test[1] half a li")
        self.assertEqual([r["text"] for r in console.tail(after=turned["next"])["lines"]], ["and a second line"])
        self.assertEqual([r["text"] for r in console.tail(n=1)["lines"]], ["and a second line"])


class Commands(Log):
    """Every wb command's record (cli.main, cli.READS): src `wb`, the lines these tests count and
    read (Log.lines). The whole log is text()."""

    def lines(self, *srcs: str) -> list[str]:
        return super().lines(*(srcs or ("wb",)))

    def test_a_state_change_is_logged_at_normal_and_a_read_only_at_verbose(self):
        self.assertEqual(wb("status")[0], 0)
        self.assertEqual(wb("notes")[0], 0)
        self.assertFalse(self.logs().exists())  # a read at normal: no line, and no directory made
        code, out, err = wb("splash", "off")
        self.assertEqual((code, err), (0, ""))
        self.assertRegex(self.bodies()[-1], r"^N wb splash off by=terminal exit=0 s=\d+\.\d\d$")
        self.assertEqual(wb("splash")[1], out)  # the same report, and only that: nothing more printed
        self.assertEqual(len(self.lines()), 1)  # `wb splash` alone only looks
        self.verbose()
        wb("status")
        wb("splash")
        self.assertRegex(self.bodies()[-2], r"^V wb status by=terminal exit=0 s=\d+\.\d\d$")
        self.assertRegex(self.bodies()[-1], r"^V wb splash by=terminal exit=0 s=")
        for ln in self.text().splitlines():  # every line, whoever wrote it
            self.assertRegex(ln, LINE)

    def test_a_refusal_is_logged_at_normal_with_its_message_and_leaves_as_it_did(self):
        with redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as left:
            cli.main(["status", "nope"])
        self.assertEqual(left.exception.code, 1)  # SystemExit, unchanged
        self.assertEqual(err.getvalue(), "wb: no task named 'nope' (wb status lists them)\n")
        self.assertRegex(self.bodies()[-1], r"^N wb status nope by=terminal exit=1 s=\d+\.\d\d "
                                            r"said=\"no task named 'nope' \(wb status lists them\)\"$")
        # a usage error is argparse's exit: its status, no words of the command line
        self.assertEqual(wb("frobnicate", MESSAGE)[0], 2)
        self.assertRegex(self.bodies()[-1], r"^N wb \? by=terminal exit=2 s=")
        self.assertEqual(wb("status", "--frobnicate")[0], 2)
        self.assertRegex(self.bodies()[-1], r"^N wb status by=terminal exit=2 s=")
        # a long refusal is cut, and scrubbed like any line; cut before it is scrubbed too, so
        # that a refusal quoting megabytes costs the command no time (the reviewers, 2026-12-06)
        with mock.patch.object(cli, "cmd_status", lambda a: cli.die(f"key {PROVIDER_KEY} " + "x " * 400_000, 3)), \
                mock.patch.object(console, "scrub", wraps=console.scrub) as scrubbed:
            self.assertEqual(wb("status")[0], 3)
        said = re.search(r'said="([^"]*)"', self.bodies()[-1]).group(1)
        self.assertEqual((len(said), said[:19]), (cli.SAID_MAX, "key [redacted] x x "))
        self.assertLessEqual(max(len(c.args[0]) for c in scrubbed.call_args_list), console.LINE_MAX * 4)
        # an exit status that is a read's answer, with no refusal said, is no failure
        with mock.patch.object(cli, "cmd_status", lambda a: sys.exit(1)):
            self.assertEqual(wb("status")[0], 1)
        self.assertEqual(len(self.lines()), 4)

    def test_a_commands_text_never_reaches_its_record(self):
        self.verbose()
        self.assertEqual(wb("notes", "add", NOTE)[0], 0)
        self.assertEqual(self.bodies()[-1].split(" by=")[0], f"N wb notes add <{len(NOTE)} chars>")
        self.assertEqual(wb("steer", "t-none", "--text", MESSAGE, "--now")[0], 1)
        self.assertEqual(self.bodies()[-1].split(" by=")[0], f"N wb steer t-none --text <{len(MESSAGE)} chars> --now")
        # an abbreviated flag is the flag to argparse, and so to the record
        self.assertEqual(wb("feedback", "t-none", "--mess", MESSAGE, "--spec-g", NOTE)[0], 1)
        self.assertEqual(self.bodies()[-1].split(" by=")[0],
                         f"N wb feedback t-none --message <{len(MESSAGE)} chars> --spec-gap <{len(NOTE)} chars>")
        # text with no space in it, in a flag console.argv has never heard of and as a note
        self.assertEqual(wb("shot", "t-none", "--capture", ONE_WORD, "--viewport", "640x480")[0], 1)
        self.assertEqual(self.bodies()[-1].split(" by=")[0],
                         f"N wb shot t-none --capture <{len(ONE_WORD)} chars> --viewport 640x480")
        self.assertEqual(wb("notes", "add", ONE_WORD)[0], 0)
        self.assertEqual(self.bodies()[-1].split(" by=")[0], f"N wb notes add <{len(ONE_WORD)} chars>")
        wb("video", PROMPT, "--list", "--size", "64x64", "--n", "2")
        self.assertEqual(self.bodies()[-1].split(" by=")[0][2:],
                         f"wb video <{len(PROMPT)} chars> --n 2 --size 64x64 --list")
        wb("status", "--session", "0f2c1d3e-4b5a", "--repo", str(self.repo), "--all")
        self.assertEqual(self.bodies()[-1].split(" by=")[0],
                         f"V wb status --all --repo {self.repo} --session 0f2c1d3e-4b5a")
        for canary in CANARIES:
            self.assertNotIn(canary, self.text())

    def words(self, *argv) -> str:
        """A command line's words as its record says them: parsed, nothing run."""
        p = cli.parser()
        return cli._command_words(p, p.parse_args(list(argv)), list(argv))[0]

    def test_a_positional_is_shown_only_when_it_reads_as_a_name(self):
        # the reviewers (2026-12-06): compact JSON has no space, so How you work's text and a
        # role's Used for were shown as a Settings row's value; and a positional that is a
        # flag's name made the next one that flag's path
        page = json.dumps({"text": "CANARY-terse-rule", "base": "ab12"}, separators=(",", ":"))
        self.assertEqual(self.words("settings", "set", "studio.page", page), f"settings set studio.page <{len(page)} chars>")
        self.assertEqual(self.words("settings", "set", "role-x-about", ONE_WORD),
                         f"settings set role-x-about <{len(ONE_WORD)} chars>")
        self.assertEqual(self.words("settings", "set", "web-boot", "off"), "settings set web-boot off")
        self.assertEqual(self.words("settings", "set", "day-cap", "5"), "settings set day-cap 5")
        self.assertEqual(self.words("allow", "t-none", "--", "--out", MESSAGE), f"allow t-none <5 chars> <{len(MESSAGE)} chars>")
        self.assertEqual(self.words("status", "an/odd:name@1.2"), "status an/odd:name@1.2")
        self.assertEqual(self.words("status", "naïve"), "status <5 chars>")
        # a prompt, a script, a note and How it will choose's lines are text whatever they look like
        for line in (("image", ONE_WORD), ("video", ONE_WORD), ("audio", ONE_WORD), ("studio", "learn", ONE_WORD),
                     ("notes", "add", ONE_WORD)):
            self.assertEqual(self.words(*line), " ".join(line[:-1]) + f" <{len(ONE_WORD)} chars>")
        self.assertEqual(self.words("studio", "choose", ONE_WORD, "two"), f"studio choose <{len(ONE_WORD) + 4} chars>")
        self.assertEqual(self.words("notes", "drop", "3", "4"), "notes drop 3 4")

    def test_the_record_says_the_command_as_it_was_given(self):
        # the reviewers (2026-12-06): --no-self-review was recorded as --self-review, and a
        # flag of a command and of its verb twice
        self.assertEqual(self.words("start", "t1", "--spec", "s.md", "--no-self-review"), "start t1 --spec s.md --no-self-review")
        self.assertEqual(self.words("start", "t1", "--spec", "s.md", "--self-review"), "start t1 --spec s.md --self-review")
        self.assertEqual(self.words("run", "amend", "r1", "--no-overnight"), "run amend r1 --no-overnight")
        self.assertEqual(self.words("settings", "offers", "--json"), "settings offers --json")
        # and never as the command left its arguments: handlers change them (`wb chat url --json`
        # gained --port 8090, `wb accept` --merge), and a read must stay the read it was asked as
        self.verbose()

        def changes(a):
            a.all, a.session, a.name, a.cmd = True, "ses_handler", "other", "splash"
        with mock.patch.object(cli, "cmd_status", changes):
            self.assertEqual(wb("status")[0], 0)
        self.assertEqual(self.bodies()[-1].split(" by=")[0], "V wb status")

    def test_a_refusal_never_says_what_the_records_words_left_out(self):
        # the reviewers (2026-12-06): said= put back the text the words had elided, at normal
        def commit(a):  # (1) a failed git call's message is its whole argv, and git's answer
            gitops.git(self.repo, "commit", "-q", "-m", COMMIT)
        with mock.patch.object(cli, "cmd_status", commit):
            code, _, err = wb("status")
        self.assertEqual(code, 1)
        self.assertTrue(err.startswith(f"wb: git commit -q -m {COMMIT}: "), err)  # printed as it was
        self.assertRegex(self.bodies()[-1], rf'^N wb status by=terminal exit=1 s=\S+ said="git commit -q -m <{len(COMMIT)} chars>: \S')
        # (2) a refusal that quotes the command: How you work's text
        page = json.dumps({"text": f"{NOTE}, and never on Fridays", "base": ""})
        os.environ["WB_SCHEDULE"] = "nightly"
        code, _, err = wb("settings", "set", "studio.page", page)
        del os.environ["WB_SCHEDULE"]
        self.assertEqual(code, 3)
        self.assertIn(f"wb settings set studio.page {page}", err)
        self.assertEqual(self.bodies()[-1].split(" by=")[0], f"N wb settings set studio.page <{len(page)} chars>")
        self.assertIn(f"wb settings set studio.page <{len(page)} chars>", self.bodies()[-1].split(' said="')[1])
        # (3) one that quotes an argument
        name = "CANARY-task name"
        code, _, err = wb("steer", name, "--text", "x")
        self.assertEqual((code, name in err), (1, True))
        self.assertEqual(self.bodies()[-1].split(" by=")[0], f"N wb steer <{len(name)} chars> --text <1 char>")
        self.assertIn(f"<{len(name)} chars>", self.bodies()[-1].split(' said="')[1])
        # in whatever form it quotes it: shell-quoted, as a repr, across lines
        text = "CANARY it's\ntwo lines"
        for quoted in (shlex.quote(text), repr(text), json.dumps(text), " ".join(text.split())):
            with mock.patch.object(cli, "cmd_steer", lambda a: cli.die(f"can't send {quoted} to {a.name}")):
                self.assertEqual(wb("steer", "t-none", "--text", text)[0], 1)
            self.assertRegex(self.bodies()[-1].split(' said="')[1], r"^can't send \S?<2\d chars>\S? to t-none\"$")
        # each line of several, and a flag's value the words show only as its size
        with mock.patch.object(cli, "cmd_notes", lambda a: cli.die(f"{a.args[1]}: no such note")):
            self.assertEqual(wb("notes", "drop", "CANARY first one", "CANARY second")[0], 1)
        self.assertTrue(self.bodies()[-1].endswith('said="<13 chars>: no such note"'), self.bodies()[-1])
        with mock.patch.object(cli, "cmd_status", lambda a: cli.die(f"no session {a.session}")):
            self.assertEqual(wb("status", "--session", "CANARY two words")[0], 1)
        self.assertRegex(self.bodies()[-1], r'^N wb status --session <16 chars> by=terminal exit=1 s=\S+ '
                                            r'said="no session \[<16 chars>\]"$')
        # (4) and what a message carries of a child or a server is text wb did not make: a key
        # with no shape but its length
        with mock.patch.object(cli, "cmd_status", lambda a: cli.die(f"the provider said: invalid key {LONG_RUN}\npassword: {PAIR}")):
            self.assertEqual(wb("status")[0], 1)
        self.assertTrue(self.bodies()[-1].endswith('said="the provider said: invalid key [redacted] password: [redacted]"'))
        # a secret known by value, quoted with the newline it was pasted with
        self.plant()
        with mock.patch.object(cli, "cmd_status", lambda a: cli.die(f"bad token {os.environ['CI_DEPLOY_TOKEN']}here, and {ENV_TAB}")):
            self.assertEqual(wb("status")[0], 1)
        self.assertTrue(self.bodies()[-1].endswith('said="bad token [redacted] here, and [redacted]"'), self.bodies()[-1])
        for canary in CANARIES:
            self.assertNotIn(canary, self.text())

    def test_what_the_hosts_poll_is_a_read_and_what_changes_state_is_not(self):
        # the reviewers (2026-12-06): both hosts ask `wb chat url --json` each minute, and the
        # server's verbs were reads only under `wb server`: one to three normal lines a minute
        # for ever; `wb chat away` the same before each wake; and `wb route cap 5 --json`, a
        # change, left no line. Parsed only: nothing runs
        p = cli.parser()

        def on(table, line) -> bool:
            return cli._on(table, p.parse_args(line.split()))
        for line in ("status", "ack t1 1.5", "wait --timeout 60", "events", "top", "doctor", "logs", "logs level verbose",
                     "chat url --json", "server url --json", "server", "chat token", "chat token list", "server token list",
                     "chat away", "chat pending", "chat owed", "chat listener", "chat listener ses_1 --pid 1", "chat thread",
                     "chat log", "chat", "chat ack m1", "chat ask list", "chat boot", "chat live", "chat theme", "chat mirror",
                     "server mirror", "route", "route --json", "route significant api --dry-run", "route learn", "route driver",
                     "models --json", "watch t --json", "driver", "driver beat", "settings", "settings offers --json",
                     "settings help web-boot --json", "update --check", "update --check --if-due", "scout --due",
                     "scout --if-due", "splash"):
            self.assertTrue(on(cli.READS, line), line)
        for line in ("route cap 5", "route cap 5 --json", "route all api --json", "route trivial gpu", "route driver prov/model",
                     "chat mirror --text x", "chat mirror on", "server mirror on", "chat boot on", "server boot off",
                     "chat on", "chat off", "server restart", "chat token add hermes", "chat theme claude-dark",
                     "chat reply --text x", "chat back", "chat claim m1", "splash off", "update", "update --when-idle",
                     "settings set web-boot off", "driver --model x", "notes add x", "discard t1"):
            self.assertFalse(on(cli.READS, line), line)
        for line in ("events", "wait", "top", "attach t1", "watch t1", "log t1 -f", "logs -f", "server serve", "chat serve"):
            self.assertTrue(on(cli.LONG_LIVED, line), line)
        for line in ("status", "watch t1 --once", "watch t1 --json", "log t1", "logs", "server url", "chat url --json"):
            self.assertFalse(on(cli.LONG_LIVED, line), line)

    def test_an_exit_status_that_is_the_commands_answer_is_no_refusal(self):
        # the reviewers (2026-12-06): the OpenCode plugin's wait runs `wb wait --timeout` again
        # and again, a second host's `wb chat listener` stands by each minute, and a notice or a
        # message another session took first: each "no" was a normal line
        self.assertEqual(wb("wait", "--timeout", "0")[0], 2)  # no open tasks to wait for
        with mock.patch.object(cli, "cmd_ack", lambda a: cli.die(f"{a.name}: already acknowledged", 3)):
            self.assertEqual(wb("ack", "t1", "1.5")[0], 3)
        with mock.patch.object(chat, "hold", lambda *a, **k: (False, {"cwd": "/home/u/project"})):
            code, _, err = wb("chat", "listener", "ses_1", "--pid", "1")
        self.assertEqual((code, err[:16]), (1, "wb: standing by:"))
        with mock.patch.object(chat, "claim", lambda *a, **k: False):
            code, _, err = wb("chat", "claim", "m1")
        self.assertEqual((code, err), (1, "wb: m1 is another session's to submit\n"))
        self.assertEqual(self.lines(), [])
        # any other status of theirs is a refusal, and a crash a crash
        self.assertEqual(wb("ack", "t-none", "1.5")[0], 1)
        self.assertRegex(self.bodies()[-1], r'^N wb ack t-none 1\.5 by=terminal exit=1 s=\S+ said="no task named ')
        self.assertEqual(wb("wait", "--frobnicate")[0], 2)  # argparse's 2, not wait's
        self.assertRegex(self.bodies()[-1], r"^N wb wait by=terminal exit=2 ")
        with mock.patch.object(cli, "cmd_wait", lambda a: cli.die("no such backlog")):
            self.assertEqual(wb("wait")[0], 1)
        self.assertRegex(self.bodies()[-1], r'^N wb wait by=terminal exit=1 s=\S+ said="no such backlog"$')

        def bug(*a, **k):
            raise TypeError("a bug")
        with mock.patch.object(chat, "hold", bug), self.assertRaises(TypeError):
            cli.main(["chat", "listener", "ses_1", "--pid", "1"])  # a crash leaves with 1 too: never an answer
        self.assertRegex(self.bodies()[-1], r'^N wb chat listener ses_1 --pid 1 by=terminal exit=1 s=\S+ '
                                            r'said="crashed: TypeError: a bug"$')
        self.assertEqual(len(self.lines()), 4)
        # at verbose the answer is there to read
        self.verbose()
        self.assertEqual(wb("wait", "--timeout", "0")[0], 2)
        self.assertRegex(self.bodies()[-1], r'^V wb wait by=terminal exit=2 s=\S+ said="no open tasks to wait for')

    def test_a_read_interrupted_or_whose_reader_quit_is_no_failure(self):
        def stop(a):
            raise KeyboardInterrupt

        def gone(a):
            raise BrokenPipeError(32, "Broken pipe")
        with mock.patch.object(cli, "cmd_status", stop), self.assertRaises(KeyboardInterrupt):
            cli.main(["status"])
        with mock.patch.object(cli, "cmd_status", gone):
            self.assertEqual(wb("status"), (1, "", "wb: [Errno 32] Broken pipe\n"))  # `wb status | head -1`, as before
        self.assertEqual(self.lines(), [])
        # a change cut short is said
        with mock.patch.object(cli, "cmd_splash", stop), self.assertRaises(KeyboardInterrupt):
            cli.main(["splash", "off"])
        self.assertRegex(self.bodies()[-1], r"^N wb splash off by=terminal exit=130 s=\S+ said=interrupted$")
        with mock.patch.object(cli, "cmd_splash", gone):
            self.assertEqual(wb("splash", "off")[0], 1)
        self.assertRegex(self.bodies()[-1], r'^N wb splash off by=terminal exit=1 s=\S+ said="\[Errno 32\] Broken pipe"$')
        # another failure of a read's is one
        with mock.patch.object(cli, "cmd_status", lambda a: Path("/proc/nowhere/x").read_text()):
            self.assertEqual(wb("status")[0], 1)
        self.assertRegex(self.bodies()[-1], r'^N wb status by=terminal exit=1 s=\S+ said="/proc/nowhere/x: No such file or directory"$')
        self.assertEqual(len(self.lines()), 3)
        self.verbose()
        with mock.patch.object(cli, "cmd_status", stop), self.assertRaises(KeyboardInterrupt):
            cli.main(["status"])
        self.assertRegex(self.bodies()[-1], r"^V wb status by=terminal exit=130 s=\S+ said=interrupted$")

    def test_the_record_says_who_ran_it(self):
        os.environ["WB_ACTOR"] = "web"
        wb("splash", "off")
        os.environ["WB_ACTOR"] = "web:hermes"
        wb("splash", "on")
        os.environ["CLAUDECODE"] = "1"  # a model setting WB_ACTOR changes nothing (store.web_child)
        wb("splash", "off")
        del os.environ["CLAUDECODE"], os.environ["WB_ACTOR"]
        os.environ["OPENCODE_SESSION_ID"] = "ses_1"
        wb("status", "nope")
        os.environ["WB_TASK"] = "t1"
        wb("status", "nope")
        self.assertEqual([re.search(r" by=(\S+) ", b).group(1) for b in self.bodies()],
                         ["web", "web:hermes", "claude", "opencode", "agent"])

    def test_wb_complete_logs_nothing_and_imports_no_log(self):
        self.verbose()
        before = self.text()
        self.assertEqual(wb("complete", "st"), (0, "", ""))
        self.assertEqual(wb("complete", "status", "")[0], 0)
        self.assertEqual(self.text(), before)
        # every TAB starts bin/wb's fast path, which never reaches cli: nor the log's module
        ran = subprocess.run([sys.executable, "-X", "utf8", "-c", "import sys\nfrom workbench.completion import live\n"
                              "live(['st'])\nprint([m for m in ('workbench.console', 'workbench.cli') if m in sys.modules])"],
                             cwd=ROOT, capture_output=True, text=True, timeout=120)
        self.assertEqual((ran.stdout, ran.stderr), ("[]\n", ""))
        self.assertEqual(self.text(), before)

    def test_a_bug_is_raised_on_in_process_and_recorded_as_a_crash(self):
        def bug(a):
            raise TypeError(f"unsupported {LONG_RUN}\nsecond line")
        with mock.patch.object(cli, "cmd_status", bug), self.assertRaises(TypeError):
            cli.main(["status"])  # the tests' way in: the crash itself, never a SystemExit (#1005)
        self.assertRegex(self.bodies()[-1], r'^N wb status by=terminal exit=1 s=\d+\.\d\d '
                                            r'said="crashed: TypeError: unsupported \[redacted\]"$')
        # an exception that quotes an argument the record's words left out: not put back
        def quotes(a):
            raise KeyError(a.text)
        with mock.patch.object(cli, "cmd_steer", quotes), self.assertRaises(KeyError):
            cli.main(["steer", "t-none", "--text", MESSAGE])
        self.assertTrue(self.bodies()[-1].endswith(f'said="crashed: KeyError: <{len(MESSAGE)} chars>"'), self.bodies()[-1])
        self.assertNotIn("CANARY", self.text())
        # from a shell it is the traceback and exit 1, as before, and the same record
        ran = subprocess.run([sys.executable, "-X", "utf8", "-c",
                              "import sys\nfrom workbench import cli\n"
                              "def bug(a):\n    raise TypeError('from a shell')\n"
                              "cli.cmd_status = bug\nsys.argv = ['wb', 'status']\ncli.main()\n"],
                             cwd=ROOT, capture_output=True, text=True, timeout=120)
        self.assertEqual((ran.returncode, ran.stdout), (1, ""))
        self.assertIn("TypeError: from a shell", ran.stderr)
        self.assertIn("wb crashed: a bug in workbench.", ran.stderr.splitlines()[-1])
        self.assertRegex(self.bodies()[-1], r'^N wb status by=terminal exit=1 s=\d+\.\d\d said="crashed: TypeError: from a shell"$')

    def test_a_parser_that_never_parsed_is_no_command(self):
        # tests/test_docs.py builds the parser through cli.main with parse_args replaced, and with
        # no state directory of its own: it must write no line into the user's
        class Built(Exception):
            pass

        def catch(self, *a, **k):
            raise Built(self)
        with mock.patch.object(cli.argparse.ArgumentParser, "parse_args", catch), self.assertRaises(Built):
            cli.main([])
        self.assertFalse(self.logs().exists())

    def test_a_long_lived_command_says_when_it_starts_at_verbose(self):
        self.verbose()

        class Once:  # a watcher whose first wait is the reader's Ctrl-C
            def __init__(self, *dirs, **k):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                pass

            def wait(self, timeout=None):
                raise KeyboardInterrupt
        with mock.patch.object(cli, "Watcher", Once):
            self.assertEqual(wb("logs", "-f", "-n", "1")[0], 0)
        self.assertEqual([b.split(" by=")[0] for b in self.bodies()[-2:]],
                         ["V wb logs -n 1 --follow: started", "V wb logs -n 1 --follow"])


class Logs(Log):
    """`wb logs`."""

    def test_wb_logs_prints_the_last_lines(self):
        self.assertEqual(wb("logs"), (0, f"nothing logged yet ({console.where(console.path())})\n", ""))
        for i in range(30):
            console.say("test", f"line {i:02d}")
        code, out, err = wb("logs")
        self.assertEqual((code, err, len(out.splitlines())), (0, "", 20))
        self.assertRegex(out.splitlines()[-1], rf"^\d{{4}}-\d\d-\d\d \d\d:\d\d:\d\d N test\[{os.getpid()}\] line 29$")
        self.assertEqual([ln.split()[-1] for ln in wb("logs", "-n", "3")[1].splitlines()], ["27", "28", "29"])
        self.assertEqual(wb("logs", "-n", "0")[0], 2)
        shown = wb("logs", "-n", "500")[1].splitlines()  # every line there is, and the refusal just made
        self.assertEqual((sum(" test[" in ln for ln in shown), sum(" wb[" in ln for ln in shown)), (30, 1))
        self.assertRegex(shown[-1], r" N wb\[\d+\] logs -n 0 by=terminal exit=2 ")

    def test_wb_logs_into_a_reader_that_quit_ends_quietly(self):
        # the reviewers (2026-12-06): `wb logs -n 3000 | head -1` said "wb: [Errno 32] Broken
        # pipe", left with status 120 and wrote that failure into the log it was reading
        for i in range(5):
            console.say("test", f"line {i}")

        class Gone(io.StringIO):
            def write(self, text):
                raise BrokenPipeError(32, "Broken pipe")
        err = io.StringIO()
        with redirect_stdout(Gone()), redirect_stderr(err):
            cli.main(["logs", "-n", "5"])  # no SystemExit: status 0
            sys.stdout.close()  # the stand-in the command left there
        self.assertEqual(err.getvalue(), "")
        self.assertEqual((len(self.lines("test")), self.lines("wb")), (5, []))  # no failure of its own written

    def test_wb_logs_level_says_and_sets_the_level_with_one_normal_line(self):
        self.assertEqual(wb("logs", "level"), (0, "normal\n", ""))
        os.environ["WB_ACTOR"] = "web"
        self.assertEqual(wb("logs", "level", "verbose"), (0, "log level verbose (was normal)\n", ""))
        self.assertEqual(wb("logs", "level"), (0, "verbose\n", ""))
        self.assertEqual(store.read_json(self.logs() / console.LEVEL)["by"], "web")
        # one normal line, who set it; the command's own record is a verbose one
        self.assertEqual([b for b in self.bodies() if b.startswith("N ")], ["N console level verbose was=normal by=web"])
        self.assertEqual(wb("logs", "level", "verbose"), (0, "log level verbose (as it was)\n", ""))
        self.assertEqual(wb("logs", "level", "normal")[1], "log level normal (was verbose)\n")
        self.assertEqual(wb("logs", "level", "debug")[0], 2)
        self.assertEqual(wb("logs", "level", "-f"),
                         (2, "", "wb: wb logs level [normal|verbose]: -n and -f go with wb logs\n"))
        self.assertEqual(console.level(), "normal")

    def test_an_agents_shell_reads_the_level_and_never_sets_it(self):
        os.environ["WB_TASK"] = "t1"
        self.assertEqual(wb("logs", "level", "verbose"),
                         (3, "", "wb: wb logs level: an agent's shell never sets the user's log level\n"))
        self.assertEqual(wb("logs", "level"), (0, "normal\n", ""))
        self.assertFalse((self.logs() / console.LEVEL).exists())
        self.assertRegex(self.bodies()[-1], r"^N wb logs level verbose by=agent exit=3 ")

    def test_wb_logs_follow_prints_each_new_line_when_its_directory_changes(self):
        console.say("test", "before")
        watched = []

        class Fake:  # the watcher's wakes, in the test's hands: a line, a rotation, the reader's Ctrl-C
            def __init__(self, *dirs, **k):
                watched.extend(dirs)
                self.dirs, self.polled, self.waits = {1: dirs[0]}, {}, 0

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                pass

            def wait(self, timeout=None):
                self.waits += 1
                if self.waits == 1:
                    console.say("test", "while following")
                elif self.waits == 2:  # the burst that crosses the size: its lines in both files
                    console.say("test", "just before a rotation")
                    os.replace(console.path(), console.path().with_name(console.OLD))
                    console.say("test", "after a rotation")
                else:
                    raise KeyboardInterrupt
        with mock.patch.object(cli, "Watcher", Fake):
            code, out, err = wb("logs", "-f")
        self.assertEqual((code, err, watched), (0, "", [self.logs()]))
        self.assertEqual([ln.split("] ")[1] for ln in out.splitlines() if ln],
                         ["before", "while following", "just before a rotation", "after a rotation"])

    def test_wb_logs_follow_is_woken_by_the_line_itself(self):
        # the real watcher, on the log's own directory: each line read is the event waited on
        console.say("test", "before")
        proc = subprocess.Popen([sys.executable, "-X", "utf8", str(ROOT / "bin" / "wb"), "logs", "-f"],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(tw.kill_group, proc)
        seen = [b""]

        def line() -> str:  # the next line it prints: read as it comes, never past it
            while b"\n" not in seen[0]:
                self.assertTrue(select.select([proc.stdout], [], [], 120)[0], "wb logs -f printed nothing in 120 s")
                got = os.read(proc.stdout.fileno(), 65536)
                self.assertTrue(got, "wb logs -f ended")
                seen[0] += got
            first, _, seen[0] = seen[0].partition(b"\n")
            return first.decode().split("] ", 1)[-1]
        self.assertEqual(line(), "before")
        for said in ("one", "two"):
            console.say("test", said)
            self.assertEqual(line(), said)

    def test_wb_events_is_never_woken_by_a_log_line(self):
        # a host woken by a line calls wb, whose record is a line: a loop (cli.EVENT_SKIP)
        home = store.home()
        (home / "tasks").mkdir()
        with Watcher(home, recursive=True, skip=cli.EVENT_SKIP) as w:
            if not w.native:
                self.skipTest("needs inotify: a polled watcher has no order to its news")
            self.verbose()  # the first line makes the directory, the level's file with it
            for i in range(3):
                console.detail("test", f"line {i}")
            (home / "tasks" / "sentinel").write_text("x")  # written after the lines: news that does wake
            woke = w.wait(60)
            self.assertNotIn(self.logs(), w.dirs.values())
        # nothing of what was written in the directory; its making is the watcher's news, and
        # not wb events' (cli._news)
        self.assertEqual({str(p.relative_to(home)) for p in woke}, {"logs", "tasks/sentinel"})
        self.assertEqual(cli._news(woke, home), {"tasks/sentinel"})
        self.assertEqual(cli._news([home / "machines" / "box" / "logs", home / "tasks" / "t" / ".x.tmp",
                                    home / "notify.jsonl.lock", home / "notify.jsonl"], home), {"notify.jsonl"})
        self.assertTrue(all(pat in cli.EVENT_SKIP for pat in cli.LOG_DIRS))
        self.assertEqual(self.logs().name, cli.LOG_DIRS[0])


class Lane(Log):
    def test_no_agents_lane_reads_or_writes_the_log_directory(self):
        # the log is workbench's own state (context.private_paths hides $WB_HOME whole), and of
        # that a lane takes back only its task's directory and rules: an agent that could write
        # the log could forge or flood it, one that could read it reads every other task's news
        os.environ["WB_GPU_DIR"] = str(Path(self.tmp.name) / "gpu")  # the lease's directory is hidden too: not it
        console.say("test", "a line")
        logs, home = os.path.realpath(self.logs()), os.path.realpath(store.home())
        self.assertTrue(any(logs.startswith(h + os.sep) for h in context.private_paths()))
        self.assertIn("stays out of every lane", context.lane_refusal(logs))  # nor by wb allow --path
        task = store.Task("t-lane")
        store.write_json(task.dir / "task.json", {"repo": str(self.repo)})
        task.worktree.mkdir()

        def covers(p) -> bool:  # a lane entry at the log, under it, or above it inside the state directory
            p = os.path.realpath(p)
            return p.startswith(logs + os.sep) or (p == home or p.startswith(home + os.sep)) and \
                (logs == p or logs.startswith(p + os.sep))
        self.assertEqual([p for p in context.writable(task) if covers(p)], [])
        self.assertEqual([p for p in context.readable(task) if covers(p)], [])
        # and Seatbelt's read rules, the last match winning: the state directory's refusal
        last = [(effect, p) for effect, p in context.read_rules(task) if logs == p or logs.startswith(p + os.sep)][-1]
        self.assertEqual(last, ("deny", home))


if __name__ == "__main__":
    unittest.main()
