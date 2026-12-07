"""The builders' pathways (2026-12-07; the owner: "you just provide the architecture and pathways for
builders"): `wb sandbox-run`, a program that calls Workbench run in an empty lane whose network is
the web app's port alone, and the Connect page's Sandboxes blocks, each run here as a builder would
paste it: a sandboxed conversation through the HTTP API, the smallest MCP server a profile can serve
(under the real shim and ping), and the calling program in its lane.

The real lane needs Landlock ABI 9 (context.PROFILE_ABI): those tests are skipped below it, as in a
CI runner whose kernel is older; every refusal is tested on any kernel, the machine's rules stubbed."""
import contextlib
import hashlib
import io
import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # run as a script too

from workbench import chat, cli, context, headless, lane, mcp_shim, netns, profiles, sandbox_run, store  # noqa: E402
from tests.test_chat_sandbox import Sandbox  # noqa: E402
from tests.test_workbench import ROOT, run_wb  # noqa: E402

HELD = lane.kind() == "landlock" and lane.abi() >= context.PROFILE_ABI
NO_LANE = f"a sandbox's lane needs Landlock ABI {context.PROFILE_ABI} (this kernel: {lane.kind()} {lane.abi()})"
# Phase 3b's namespace (netns.py), asked of this kernel as context.profile_net_why asks it: a CI
# runner that refuses an unprivileged one skips its test, saying why
NO_NET = netns.probe() if HELD and sys.platform.startswith("linux") else "not a Linux that holds the lane"
NAMESPACE_LINE = "wb sandbox-run: no network namespace here ("

# What the program in the lane tries, as JSON on stdout: its environment's names, the token's hash,
# where it runs, the web app's health with its token, a second local port, a dotfile of the home, the
# token's own file, and a write in its home; then exit 7 (passed through by wb)
PROBE = r"""
import hashlib, json, os, socket, sys, urllib.request
other, dotfile, tokfile = int(sys.argv[1]), sys.argv[2], sys.argv[3]
def tried(f):
    try:
        f()
        return "ok"
    except OSError as e:
        return e.errno
out = {"env": sorted(os.environ), "cwd": os.getcwd(), "home": os.environ["HOME"],
       "token_sha": hashlib.sha256(os.environ.get("WORKBENCH_TOKEN", "").encode()).hexdigest()}
req = urllib.request.Request(os.environ["WORKBENCH_URL"] + "/api/v1/health",
                             headers={"Authorization": "Bearer " + os.environ.get("WORKBENCH_TOKEN", "")})
out["health"] = json.load(urllib.request.urlopen(req, timeout=10)).get("caller")
out["other"] = tried(lambda: socket.create_connection(("127.0.0.1", other), timeout=5).close())
out["dotfile"] = tried(lambda: open(dotfile).read())
out["tokfile"] = tried(lambda: open(tokfile).read())
out["home_write"] = tried(lambda: open(os.path.join(os.environ["HOME"], "made"), "w").write("x"))
out["ns"] = os.readlink("/proc/self/ns/net")
with open("/proc/self/net/dev") as f:
    out["links"] = [ln.split(":", 1)[0].strip() for ln in f.read().splitlines()[2:] if ":" in ln]
if len(sys.argv) > 4:  # the web app's port at another host (TEST-NET-1): the lane's rule sees the port alone
    port = int(os.environ["WORKBENCH_URL"].rsplit(":", 1)[1])
    out["far"] = tried(lambda: socket.create_connection(("192.0.2.1", port), timeout=3).close())
print(json.dumps(out))
sys.exit(7)
"""


class Base(Sandbox):
    """A chat server (Sandbox's: its tokens, `cmdr` a delegate's and `hermes` an agent's), a home of
    the test's own with a dotfile canary and the Connect page's token directory in it, and the web
    app's port where chat.port() finds it."""

    def setUp(self):
        super().setUp()
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        os.environ["HOME"] = str(self.home)  # Base puts the environment back
        self.dotfile = self.home / ".canary-rc"
        self.dotfile.write_text("canary-5d1e: a dotfile of the home\n")
        store.write_json(chat.chat_dir() / "serve.pid", {"port": self.port})
        self.assertEqual(chat.port(), self.port)
        self.tokens = chat.tokens_dir()
        self.tokens.mkdir(mode=0o700)
        self.cmdr_file = self.tokens / "cmdr"
        self.cmdr_file.write_text(self.cmdr + "\n")
        self.cmdr_file.chmod(0o600)

    def wb(self, *argv, env=None) -> subprocess.CompletedProcess:
        """`wb` run as the user runs it, in a process of its own (the program's output is its)."""
        return subprocess.run([sys.executable, str(ROOT / "bin" / "wb"), *argv], capture_output=True, text=True,
                              timeout=120, env={**os.environ, **(env or {})})

    def refused(self, *argv) -> tuple[int, str]:
        """wb in-process for a call that is refused: (exit status, what it said)."""
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as e:
            run_wb(*argv)
        return e.exception.code, err.getvalue()

    def marker_argv(self) -> tuple[Path, list[str]]:
        made = Path(self.tmp.name) / "it-ran"
        return made, ["--", sys.executable, "-c", f"open({str(made)!r}, 'w').write('x')"]


class Refusals(Base):
    """Every refusal, on any kernel: exit 3, one sentence, the program never run."""

    def test_it_is_refused_from_a_models_or_an_agents_shell_and_unattended_the_program_never_run(self):
        made, argv = self.marker_argv()
        for var, value in (("CLAUDECODE", "1"), ("WB_TASK", "t-1"), ("OPENCODE_SESSION_ID", "ses_x"),
                           ("AI_AGENT", "some-agent"), ("WB_SCHEDULE", "nightly"), ("WB_HEADLESS", "claude:x")):
            with self.subTest(var=var), mock.patch.dict(os.environ, {var: value}):
                code, said = self.refused("sandbox-run", "--token", "cmdr", *argv)
                self.assertEqual(code, 3)
                self.assertIn(cli.SANDBOX_RUN_REFUSED, said)
                self.assertFalse(made.exists())

    def test_it_fails_closed_without_landlock_abi_9_on_macos_or_with_the_lane_off(self):
        made, argv = self.marker_argv()
        cases = {"no Landlock": dict(kind=None, abi=0), "ABI 8": dict(kind="landlock", abi=8),
                 "ABI 4": dict(kind="landlock", abi=4), "macOS": dict(kind="seatbelt", abi=0, mac=True),
                 "the lane off": dict(kind="landlock", abi=11, off=True)}
        for name, c in cases.items():
            with self.subTest(name), mock.patch.object(lane, "kind", return_value=c["kind"]), \
                    mock.patch.object(lane, "abi", return_value=c["abi"]), \
                    mock.patch.object(context, "_macos", return_value=c.get("mac", False)), \
                    mock.patch.object(context, "lane_on", return_value=not c.get("off")):
                self.assertTrue(sandbox_run.refusal())
                code, said = self.refused("sandbox-run", *argv)
                self.assertEqual(code, 3, said)
                self.assertIn(sandbox_run.refusal(), said)
                self.assertFalse(made.exists())

    def test_a_commands_json_that_does_not_parse_is_a_refusal_not_a_lane_read_as_on(self):
        made, argv = self.marker_argv()
        Path(os.environ["WB_COMMANDS"]).write_text("{")
        with mock.patch.object(lane, "kind", return_value="landlock"), mock.patch.object(lane, "abi", return_value=11):
            code, said = self.refused("sandbox-run", *argv)
        self.assertEqual(code, 3, said)
        self.assertIn("can't tell whether the lane is on", said)
        self.assertFalse(made.exists())
        _, d = self.call("GET", "/api/connect")                     # the Connect page says the same
        self.assertIn("can't tell whether the lane is on", d["found"]["sandbox"])

    def test_a_token_with_no_name_its_file_missing_or_another_tokens_is_refused_and_never_printed(self):
        made, argv = self.marker_argv()
        with mock.patch.object(sandbox_run, "refusal", return_value=None):
            code, said = self.refused("sandbox-run", "--token", "nobody", *argv)
            self.assertEqual((code, "no token named nobody" in said), (3, True), said)
            code, said = self.refused("sandbox-run", "--token", "other", *argv)   # made, never saved
            self.assertEqual((code, "can't be read from" in said), (3, True), said)
            (self.tokens / "other").write_text(self.cmdr + "\n")                   # another token's
            code, said = self.refused("sandbox-run", "--token", "other", *argv)
            self.assertEqual((code, "doesn't hold other's token" in said), (3, True), said)
            self.assertNotIn(self.cmdr, said)
            self.assertNotIn(self.cmdr[4:], said)
            # the user's own key is no token of wb server token's: never given
            (self.tokens / "mine").write_text(self.user + "\n")
            code, said = self.refused("sandbox-run", "--token", "mine", *argv)
            self.assertEqual((code, "no token named mine" in said), (3, True), said)
            self.assertFalse(made.exists())

    def test_a_dir_or_read_in_a_place_of_credentials_or_workbenchs_own_or_the_whole_home_is_refused(self):
        made, argv = self.marker_argv()
        with mock.patch.object(sandbox_run, "refusal", return_value=None):
            for flag, place in (("--dir", self.tokens), ("--read", self.tokens), ("--dir", self.home),
                                ("--read", store.home()), ("--dir", self.home / "nowhere")):
                with self.subTest(flag=flag, place=place):
                    code, said = self.refused("sandbox-run", flag, str(place), *argv)
                    self.assertEqual(code, 3, said)
            self.assertFalse(made.exists())

    def test_the_programs_exit_status_is_wbs_and_its_log_line_names_the_program_alone(self):
        # the lane stood in for (its own tests run it on a kernel that holds it): what is run is the
        # program, its exit status wb's own, and the log says its name and status, never its arguments
        # (the namespace stood in for too: no probe's word, so the lane alone, said in one line)
        err = io.StringIO()
        with mock.patch.object(sandbox_run, "refusal", return_value=None), \
                mock.patch.object(context, "profile_net_why", return_value="stubbed"), \
                mock.patch.object(lane, "wrap", lambda writes, cmd, *a, **k: cmd), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as e:
                run_wb("sandbox-run", "--", sys.executable, "-c", "import sys; sys.exit(42)  # secret-arg-9c")
        self.assertEqual(e.exception.code, 42)
        self.assertEqual([ln for ln in err.getvalue().splitlines() if NAMESPACE_LINE in ln],
                         [NAMESPACE_LINE + "stubbed); the program runs on the lane's port rule alone, which sees "
                          "the port and not the address"])
        log = (store.home() / "logs" / "wb.log").read_text()
        name = os.path.basename(sys.executable)
        self.assertIn(f"a program ran in its lane program={name} exit=42", log)
        self.assertNotIn("secret-arg-9c", log)
        self.assertEqual(list((store.home() / sandbox_run.RUN_DIR).iterdir()), [])  # its home removed

    def test_no_program_is_a_usage_error_and_one_not_found_is_refused(self):
        with mock.patch.object(sandbox_run, "refusal", return_value=None):
            self.assertEqual(self.refused("sandbox-run")[0], 2)
            self.assertEqual(self.refused("sandbox-run", "--", "no-such-program-3f")[0], 3)
            self.assertEqual(self.refused("sandbox-run", "--token-file", "x", "--", "true")[0], 2)


@unittest.skipUnless(HELD, NO_LANE)
class InTheLane(Base):
    """The real lane: wb run as the user runs it, the program a Python of the test's own."""

    def test_the_program_reaches_the_web_app_with_its_token_and_nothing_else_and_its_env_is_only_whats_listed(self):
        other = socket.create_server(("127.0.0.1", 0))   # another local service the program must not reach
        self.addCleanup(other.close)
        r = self.wb("sandbox-run", "--token", "cmdr", "--", sys.executable, "-c", PROBE,
                    str(other.getsockname()[1]), str(self.dotfile), str(self.cmdr_file))
        self.assertEqual(r.returncode, 7, r.stderr)        # the program's own status
        got = json.loads(r.stdout)
        self.assertEqual(got["health"], {"tier": "user", "name": "cmdr"})   # the web app, with its token
        self.assertEqual(got["env"], sorted(["PATH", "LANG", "HOME", "TMPDIR", "WORKBENCH_URL", "WORKBENCH_TOKEN"]))
        self.assertEqual(got["token_sha"], hashlib.sha256(self.cmdr.encode()).hexdigest())
        self.assertEqual((got["other"], got["dotfile"], got["tokfile"]), (13, 13, 13))   # EACCES, each
        self.assertEqual(got["home_write"], "ok")
        self.assertEqual(got["cwd"], got["home"])
        self.assertTrue(Path(got["home"]).is_relative_to(store.home() / sandbox_run.RUN_DIR))
        self.assertFalse(Path(got["home"]).exists())       # removed when it ended
        self.assertNotIn(self.cmdr, r.stdout + r.stderr)

    def test_without_a_token_it_gets_the_url_alone_and_dir_is_its_working_directory_read_and_written(self):
        work = Path(self.tmp.name) / "bot"
        work.mkdir()
        (work / "bot.py").write_text("import os, sys\nopen('out.txt', 'w').write(sorted(os.environ).__repr__())\n"
                                     "sys.exit(0 if 'WORKBENCH_TOKEN' not in os.environ else 1)\n")
        r = self.wb("sandbox-run", "--dir", str(work), "--", sys.executable, "bot.py")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("'WORKBENCH_URL'", (work / "out.txt").read_text())

    def probe(self, *more) -> tuple[subprocess.CompletedProcess, dict]:
        other = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(other.close)
        r = self.wb("sandbox-run", "--token", "cmdr", "--", sys.executable, "-c", PROBE,
                    str(other.getsockname()[1]), str(self.dotfile), str(self.cmdr_file), *more)
        self.assertEqual(r.returncode, 7, r.stderr)
        got = json.loads(r.stdout)
        self.assertEqual(got["health"], {"tier": "user", "name": "cmdr"})
        self.assertEqual((got["other"], got["dotfile"], got["tokfile"]), (13, 13, 13))
        return r, got

    @unittest.skipIf(NO_NET, f"no network namespace here: {NO_NET}")
    def test_where_the_kernel_makes_a_namespace_the_program_has_its_loopback_alone_and_no_other_host(self):
        # Phase 3b's namespace (the coordinator, 2026-12-07): the web app's port is a relay's,
        # carried to the web app alone, so the port rule's blindness to addresses stops mattering
        r, got = self.probe("far")
        self.assertNotEqual(got["ns"], os.readlink("/proc/self/ns/net"))   # a namespace of its own
        self.assertEqual(got["links"], ["lo"])
        self.assertEqual(got["far"], 101)                                   # ENETUNREACH: no other host
        self.assertNotIn(NAMESPACE_LINE, r.stderr)
        self.assertFalse(Path(got["home"]).parent.exists())                 # its net/ removed with its home

    @unittest.skipIf(NO_NET, f"no network namespace here: {NO_NET}")
    def test_a_terminals_ctrl_c_is_the_programs_to_answer_and_the_relay_waits_for_it(self):
        # the terminal's ^C reaches wb, the relay and the program alike (one foreground group): the
        # program's answer is wb's exit status, and the relay outlives it, never a traceback first
        prog = ("import signal, sys, time\n"
                "signal.signal(signal.SIGINT, lambda *a: sys.exit(5))\n"
                "print('ready', flush=True)\n"
                "while True: time.sleep(60)\n")
        p = subprocess.Popen([sys.executable, str(ROOT / "bin" / "wb"), "sandbox-run", "--", sys.executable, "-c", prog],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        self.addCleanup(lambda: p.poll() is None and os.killpg(p.pid, 9))
        self.assertEqual(p.stdout.readline(), "ready\n")                 # the program is up, in its lane
        os.killpg(p.pid, signal.SIGINT)
        _, err = p.communicate(timeout=60)
        self.assertEqual(p.returncode, 5, err)
        self.assertNotIn("Traceback", err)

    def test_where_the_namespace_probe_fails_it_says_so_in_one_line_and_runs_on_the_lane_alone(self):
        # the probe's verdict as context.profile_net_why keeps it for this boot: a refusal
        store.write_json(store.home() / context.NET_CACHE, {"key": netns.key(), "ok": False,
                                                            "why": "no namespace (the test's)", "ts": 0})
        r, got = self.probe()
        self.assertEqual(got["ns"], os.readlink("/proc/self/ns/net"))      # the host's network, as before
        self.assertEqual([ln for ln in r.stderr.splitlines() if NAMESPACE_LINE in ln],
                         [NAMESPACE_LINE + "no namespace (the test's)); the program runs on the lane's port "
                          "rule alone, which sees the port and not the address"])


class ConnectBlocks(Base):
    """The Connect page's Sandboxes blocks (chat.connect_blocks), each run or parsed as pasted."""

    def setUp(self):
        super().setUp()
        # a last-use stamp another test's token of the same name wrote this minute, in this process:
        # chat.note_used then skipped `cmdr`'s, red when run after another suite (2026-12-07)
        chat._used_at.clear()

    def blocks(self) -> dict:
        _, d = self.call("GET", "/api/connect", tok=self.user)
        return {k: v.replace("{name}", "cmdr") for k, v in d["blocks"].items()}

    def sh(self, line: str, tf: Path) -> dict:
        env = {"PATH": os.environ.get("PATH", ""), "HOME": str(self.home), "WORKBENCH_TOKEN_FILE": str(tf), "PWD": self.app}
        return json.loads(subprocess.run(["sh", "-c", line], env=env, cwd=self.app, capture_output=True, text=True,
                                         timeout=60, check=True).stdout)

    @unittest.skipUnless(shutil.which("curl"), "no curl here")
    def test_the_sandboxed_conversations_three_requests_run_from_the_project_with_a_delegates_token_never_an_agents(self):
        self.runnable()
        lines = self.blocks()["sandbox_curl"].splitlines()
        self.assertEqual(len(lines), 3)
        agent_file = self.tokens / "hermes"
        agent_file.write_text(self.hermes + "\n")
        seen: list = []
        with mock.patch.object(headless, "open_thread", self.fake_open(seen)):
            self.assertEqual(self.sh(lines[0], self.cmdr_file)["profiles"], [])
            got = self.sh(lines[1], self.cmdr_file)                       # as pasted: <profile> refused
            self.assertEqual(got["code"], "bad_request", got)
            self.assertEqual(seen, [])
            self.assertEqual(self.sh(lines[1].replace("<profile>", "zq-browse"), agent_file)["code"], "agent_forbidden")
            got = self.sh(lines[1].replace("<profile>", "zq-browse"), self.cmdr_file)
        tid, mid = got["thread"], got["message"]["id"]
        self.assertEqual(chat.sandboxed(chat.thread_record(tid)), "zq-browse")
        self.assertEqual(seen[0][2]["via"], "cmdr")
        self.assertEqual(self.sh(lines[2], self.cmdr_file)["code"], "not_found")   # <message id> as pasted
        chat.reply("the sandboxed agent's answer", to=[mid], auto=True, thread=tid, own=True)
        got = self.sh(lines[2].replace("<message id>", mid).replace("timeout=60", "timeout=0"), self.cmdr_file)
        self.assertEqual([x["text"] for x in got["replies"]], ["the sandboxed agent's answer"])
        got = self.sh(lines[2].replace("<message id>", mid).replace("timeout=60", "timeout=0"), agent_file)
        self.assertEqual(got.get("replies", []), [])                    # an agent's token: no such message

    def test_the_smallest_profile_server_answers_profiles_ping_and_the_real_shims_tools_list_and_call(self):
        script = Path(self.tmp.name) / "my_server.py"
        script.write_text(self.blocks()["profile_server"])
        d = Path(os.environ["XDG_RUNTIME_DIR"]) / "my-server"
        d.mkdir(mode=0o700)
        sock = d / "mcp.sock"
        server = subprocess.Popen([sys.executable, str(script), str(sock)], stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True)
        self.addCleanup(server.wait)
        self.addCleanup(server.kill)
        self.assertEqual(server.stdout.readline().strip(), f"serving on {sock}")   # listening once it says so
        self.assertEqual(profiles.ping(sock, launcher=False), "")
        self.assertEqual(context.profile_socket_refusal(str(sock), must_exist=True, name="my-server"), "")
        msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "hello", "arguments": {"name": "Ada"}}}]
        shim = subprocess.run([sys.executable, "-I", "-S", mcp_shim.__file__, str(sock)], capture_output=True, text=True,
                              input="".join(json.dumps(m) + "\n" for m in msgs), timeout=60)
        got = {r["id"]: r for r in map(json.loads, shim.stdout.splitlines())}
        self.assertEqual(sorted(got), [1, 2, 3], shim.stderr)
        self.assertEqual([t["name"] for t in got[2]["result"]["tools"]], ["hello"])
        self.assertEqual(got[3]["result"]["content"][0]["text"], "Hello, Ada!")
        server.kill()
        # nothing on its stderr: a 202's empty body written after the shim had its head and hung up
        # was a broken pipe's traceback there (2026-12-07, one run in six)
        self.assertEqual(server.communicate()[1], "")

    def test_the_profile_blocks_commands_add_a_profile_wb_profiles_finds_up_at_its_socket(self):
        lines = self.blocks()["profile_add"].splitlines()
        self.assertEqual([shlex.split(x)[0] for x in lines], ["mkdir", "python3", "wb", "wb"])
        subprocess.run(["sh", "-c", lines[0]], check=True, env={**os.environ})
        script = Path(self.tmp.name) / "my_server.py"
        script.write_text(self.blocks()["profile_server"])
        sock = os.path.expandvars("$XDG_RUNTIME_DIR/my-server/mcp.sock")
        server = subprocess.Popen([sys.executable, str(script), sock], stdout=subprocess.PIPE, text=True)
        self.addCleanup(server.wait)
        self.addCleanup(server.kill)
        server.stdout.readline()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(shlex.split(os.path.expandvars(lines[2]))[1:])
        self.assertIn("profile my-server", out.getvalue())
        p = profiles.load("my-server")
        self.assertEqual((p.ok, p.server, p.model, str(p.socket)), (True, "my-server", "any", sock))
        # this machine's rules stubbed (every kernel the same): the file, the socket and its ping pass,
        # so what is left, if anything, is the role's model, which a builder's own roles decide
        with mock.patch.object(context, "profile_refusal", lambda p: None):
            ok, why = profiles.ready(p)
        self.assertTrue(ok or p.code in ("profile_model", "profile_model_unreachable"), (p.code, why))

    def test_the_sandbox_run_blocks_lines_parse_and_the_skills_script_reaches_the_web_app_from_its_lane(self):
        lines = self.blocks()["sandbox_run"].splitlines()
        parser_args = [cli_parse(shlex.split(x)[1:]) for x in lines]
        self.assertEqual([a.token for a in parser_args], ["cmdr", "cmdr"])
        self.assertEqual(parser_args[1].dir, "~/my-bot")
        if not HELD:
            self.skipTest(NO_LANE)
        before = chat.agent_tokens()["cmdr"].get("used")
        r = self.wb(*shlex.split(lines[0])[1:])
        self.assertNotIn("unreachable", r.stderr)
        self.assertNotEqual(chat.agent_tokens()["cmdr"].get("used"), before, r.stderr)   # the token reached it


def cli_parse(argv: list[str]):
    """``argv`` as `wb` parses it, nothing run."""
    return cli.parser().parse_args(argv)


if __name__ == "__main__":
    unittest.main()
