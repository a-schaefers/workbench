"""The web app on by default (#1281, the owner, 2026-11-24: "just turn on by default"): the switch
reads on until `wb chat off`, chat.ensure brings the server up (`wb chat url`, the mod), wb setup
installs the service, and the server never runs wb as Claude."""
import contextlib
import io
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # run as a script too

from workbench import chat, cli, schedule, store  # noqa: E402
from tests.test_workbench import (  # noqa: E402
    REAL_BOOT_OFF, REAL_BOOT_SETUP, REAL_UNIT_ACTIVE, ROOT, Base, ThreadingHTTPServer, run_wb,
)


def free_port() -> int:
    with socket.socket() as sk:
        sk.bind(("127.0.0.1", 0))
        return sk.getsockname()[1]


class ChatDefault(Base):
    def setUp(self):
        super().setUp()
        os.environ["WB_CHAT_TOKEN"] = str(Path(self.tmp.name) / "chat-token")
        os.environ["WB_CHAT_CONFIG"] = str(Path(self.tmp.name) / "chat.json")  # not the user's
        # the unit is never the owner's: a test's ensure starts no systemd or launchd service
        keeps = mock.patch.object(chat, "_unit_keeps_it", return_value=False)
        keeps.start()
        self.addCleanup(keeps.stop)

    def stop(self, pid: int):
        """The server ensure started, gone before the test's directory is (#1225)."""
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)
        deadline = time.time() + 10
        with contextlib.suppress(ChildProcessError):
            while os.waitpid(pid, os.WNOHANG) == (0, 0) and time.time() < deadline:
                time.sleep(0.1)
        with contextlib.suppress(ProcessLookupError, ChildProcessError):
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)

    def url_json(self) -> dict:
        buf = io.StringIO()
        with redirect_stdout(buf):
            try:
                cli.main(["chat", "url", "--json"])
                code = 0
            except SystemExit as e:
                code = e.code
        self.assertEqual(code, 0)
        return json.loads(buf.getvalue())

    def test_with_no_switch_file_the_web_app_is_on_and_only_wb_chat_off_turns_it_off(self):
        switch = chat.chat_dir() / "switch.json"
        self.assertFalse(switch.exists())
        self.assertTrue(chat.is_on())
        run_wb("chat", "off", "--port", str(free_port()))
        self.assertEqual(store.read_json(switch), {"on": False, "v": 2})  # 2.0's own off, marked (#1405)
        self.assertFalse(chat.is_on())                                     # the user's off stays off
        port = free_port()
        self.assertEqual(chat.ensure(port), {"url": chat.url(port), "state": "off"})
        self.assertFalse((chat.chat_dir() / "serve.pid").exists())        # nothing started
        self.assertEqual(cli.chat_line(), (None, "web app off (wb server on)"))

    def test_doctor_only_looks_and_makes_no_chat_token_where_none_is(self):
        # #1281's review (2026-11-24): on by default, doctor's line went through who_answers to
        # chat.token(), which made the token file, so every doctor test wrote one into its HOME
        self.assertEqual(Path(os.environ["WB_CHAT_TOKEN"]), Path(self.tmp.name) / "chat-token")
        token = chat.token_path()
        self.assertFalse(token.exists())
        port = chat.port()
        with mock.patch.object(chat, "who_answers") as probed:
            self.assertEqual(cli.chat_line(), (False, f"web app down: no server answers on port {port} (wb server on)"))
        probed.assert_not_called()
        self.assertFalse(token.exists())

    def test_ensure_starts_a_server_that_never_runs_wb_as_claude_then_finds_it_up(self):
        # a server started from a Claude session (the mod's `wb chat url`) would run every web
        # click's wb command as Claude, behind the mod's dialogs
        os.environ.update(CLAUDECODE="1", CLAUDE_PID=str(os.getpid()), CLAUDE_CODE_SESSION_ID="s-1")
        port = free_port()
        got = chat.ensure(port)
        pid = store.read_json(chat.chat_dir() / "serve.pid")["pid"]
        self.addCleanup(self.stop, pid)
        self.assertEqual(got, {"url": chat.url(port), "state": "started"}, got)
        self.assertTrue(chat.running(port))
        environ = Path(f"/proc/{pid}/environ")
        if environ.exists():
            names = {kv.split(b"=", 1)[0].decode() for kv in environ.read_bytes().split(b"\0") if kv}
            self.assertIn("WB_HOME", names)                                  # the rest is kept
            self.assertFalse(names & {"CLAUDECODE", "CLAUDE_PID", "CLAUDE_CODE_SESSION_ID"}, names)
        self.assertEqual(chat.ensure(port), {"url": chat.url(port), "state": "up"})
        self.assertEqual(store.read_json(chat.chat_dir() / "serve.pid")["pid"], pid)  # not a second
        self.assertEqual(self.url_json(), {"url": chat.url(port), "state": "up"})  # the mod's read
        self.assertEqual(cli.chat_line(), (True, f"web app answers on localhost:{port} (started by wb)"))
        self.assertIn("stopped the server it started", run_wb("chat", "off", "--port", str(port)))
        self.assertEqual(self.url_json(), {"url": chat.url(port), "state": "off"})
        # the port is kept without the pid: once the server had exited, off's link named the default
        # (the macOS nightly, 2026-11-25; Linux passed only while the server was a zombie)
        self.assertEqual(store.read_json(chat.chat_dir() / "serve.pid"), {"port": port})

    def test_wb_chat_on_a_port_keeps_it_and_moves_the_running_server_there_1616(self):
        # #1616 (the owner, 2026-11-27): the port is the user's to choose, `wb chat on <port>`,
        # kept for the server, the service and the link; 8090 by default, never 8080 (llama.cpp's)
        from workbench import models
        self.assertEqual(chat.PORT, 8090)
        self.assertNotIn(chat.PORT, [p for p, _ in models.SERVER_PORTS])
        self.assertEqual((chat.chosen_port(), chat.port()), (8090, 8090))
        first, second = free_port(), free_port()
        out = run_wb("chat", "on", str(first))
        self.addCleanup(lambda: self.stop(pid) if (pid := (store.read_json(chat.chat_dir() / "serve.pid", None)
                                                            or {}).get("pid")) else None)
        self.assertIn(chat.url(first), out)
        old = store.read_json(chat.chat_dir() / "serve.pid")["pid"]
        self.assertEqual((chat.chosen_port(), chat.port()), (first, first))
        self.assertTrue(chat.running(first))
        out = run_wb("chat", "on", str(second))                    # moved: the old server stops
        self.assertIn(chat.url(second), out)
        self.addCleanup(self.stop, old)
        deadline = time.time() + 10                                 # the move stopped it, not the test
        while chat.running(first) and time.time() < deadline:
            time.sleep(0.1)
        self.assertFalse(chat.running(first))
        self.assertTrue(chat.running(second))
        self.assertEqual((chat.chosen_port(), chat.port()), (second, second))
        self.assertEqual(self.url_json(), {"url": chat.url(second), "state": "up"})
        run_wb("chat", "off")
        self.assertEqual(store.read_json(chat.chat_dir() / "switch.json"), {"on": False, "v": 2, "port": second})
        self.assertEqual(chat.port(), second)                           # kept across off
        for bad, said in (("eighty", "a port number"), ("70000", "from 1 to 65535")):
            err = io.StringIO()
            with redirect_stderr(err), self.assertRaises(SystemExit):
                run_wb("chat", "on", bad)
            self.assertIn(said, err.getvalue())
        # the service serves the kept port: a move restarts it onto the new one
        with mock.patch.object(chat, "_unit_keeps_it", return_value=True), \
                mock.patch.object(chat, "_start_unit") as unit:
            chat.move(first)
        unit.assert_called_once_with(restart=True)
        self.assertEqual(chat.chosen_port(), first)

    def test_a_foreign_listener_blocks_the_web_app_and_doctor_says_why(self):
        class Other(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()

            def log_message(self, *a):
                pass
        other = ThreadingHTTPServer(("127.0.0.1", 0), Other)
        threading.Thread(target=other.serve_forever, daemon=True).start()
        self.addCleanup(other.server_close)
        self.addCleanup(other.shutdown)
        port = other.server_address[1]
        got = chat.ensure(port)
        self.assertEqual((got["state"], got["why"]), ("blocked", chat.blocked_why(port)))
        # named, when this account's (2026-11-28): here the test itself holds it
        self.assertIn(f"another program holds port {port} (pid {os.getpid()}: ", got["why"])
        self.assertTrue(got["why"].endswith(": stop it, or wb server on <free port> moves the web app there"))
        self.assertFalse((chat.chat_dir() / "serve.pid").exists())        # nothing started
        store.write_json(chat.chat_dir() / "serve.pid", {"pid": 1, "port": port})  # chat.port()'s
        self.assertEqual(cli.chat_line(), (False, f"web app down: {chat.blocked_why(port)} (wb server on)"))
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit):
            run_wb("chat", "on", "--port", str(port))
        # a port something else answers isn't kept, and the switch is put back (#1616, #690)
        self.assertIn(f"web chat not up: another program holds port {port}", err.getvalue())
        self.assertEqual(chat.chosen_port(), chat.PORT)
        self.assertTrue(chat.is_on())
        # the user's own port held: their "on" is kept, and it comes up once the port is free
        # (2026-11-28: a stray test server held 8090, `wb chat on 8090` put the switch back to
        # off, and a second `wb chat on` was needed once it was gone)
        chat.set_on(False)
        chat.set_port(port)
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit):
            run_wb("chat", "on", str(port))
        self.assertIn(f"web chat on, not up yet: another program holds port {port}", err.getvalue())
        self.assertIn("it comes up by itself once the port is free", err.getvalue())
        self.assertTrue(chat.is_on())
        self.assertEqual(chat.ensure(port)["state"], "blocked")             # no link meanwhile (#690)

    def test_ensure_starts_the_unit_that_keeps_the_chat_and_says_when_it_doesnt_answer(self):
        port, servers = free_port(), []

        def unit():  # systemd starting wb-chat.service: a server on the unit's port
            srv = chat.make_servers(port)[0][0]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            servers.append(srv)
        self.addCleanup(lambda: [(s.shutdown(), s.server_close(), s.RequestHandlerClass.hub.close())
                                 for s in servers])
        with mock.patch.object(chat, "PORT", port), mock.patch.object(chat, "_unit_keeps_it", return_value=True), \
                mock.patch.object(chat, "_start_unit", side_effect=unit) as started:
            self.assertEqual(chat.ensure(port)["state"], "started")
            self.assertEqual(started.call_count, 1)
            self.assertFalse((chat.chat_dir() / "serve.pid").exists())    # no server of wb's beside it
            self.assertEqual(cli.chat_line(), (True, f"web app answers on localhost:{port} ({chat.service_name()})"))
        other = free_port()
        with mock.patch.object(chat, "PORT", other), mock.patch.object(chat, "_unit_keeps_it", return_value=True), \
                mock.patch.object(chat, "_start_unit"), mock.patch.object(chat, "wait_up", return_value=False), \
                mock.patch.object(chat, "start", return_value=4242) as fell:
            got = chat.ensure(other)
        self.assertEqual(got["state"], "failed")
        self.assertTrue(got["why"].startswith(f"{chat.service_name()} didn't answer within"), got)
        self.assertIn("nor did wb's own server", got["why"])
        fell.assert_called_once_with(other)

    def test_ensure_starts_wbs_own_server_once_when_the_unit_never_answers(self):
        # #1343 (bar round 9): a unit that exits 78 (a Python 3.11+ not on systemd's PATH) is
        # stopped for good but still enabled, and ensure only ever started it again, so `wb chat
        # url`, `wb chat on` and the mod's poll left the web app down for good
        port = free_port()
        with mock.patch.object(chat, "PORT", port), mock.patch.object(chat, "_unit_keeps_it", return_value=True), \
                mock.patch.object(chat, "_start_unit") as unit, \
                mock.patch.object(chat, "wait_up", side_effect=[False, True]) as waited, \
                mock.patch.object(chat, "start", return_value=4242) as fell:
            got = chat.ensure(port)
        self.assertEqual(got["state"], "started", got)
        self.assertEqual(got["why"], f"{chat.service_name()} didn't answer within {chat.START_WAIT} s "
                                     f"({chat.service_hint('status')}): wb started its own server")
        self.assertEqual((unit.call_count, fell.call_count), (1, 1))
        self.assertEqual([c.args for c in waited.call_args_list], [(port, None), (port, 4242)])


def service_lines(out: str) -> list[str]:
    """wb setup's lines about the web app's service: every line naming the web app but the story's
    `link.where`, where its link is, which setup ends with while the chat is on (#1355)."""
    # on WSL setup adds schedule.WSL_IDLE under the service line (#1511): a note of its own, not the
    # service's (the WSL nightly, 2026-11-27)
    return [x for x in out.splitlines() if "web app" in x and not x.startswith("--  Open the web app")
            and x != f"--  {schedule.WSL_IDLE}"]


class SetupService(Base):
    """wb setup installs the web app's service (#1281); --no-service skips it."""
    def setUp(self):
        super().setUp()
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        self.bin = Path(self.tmp.name) / "fakebin"
        self.bin.mkdir()
        self.calls = Path(self.tmp.name) / "systemctl.calls"
        manager = Path(self.tmp.name) / "manager-home"
        manager.write_text(str(self.home))
        (self.bin / "systemctl").write_text(
            "#!/bin/sh\n"
            f'echo "$*" >> "{self.calls}"\n'
            f'[ "$2" = show-environment ] && {{ echo "HOME=$(cat "{manager}")"; echo PATH=/usr/bin; exit 0; }}\n'
            '[ "$2" = is-enabled ] && exit 1\n'
            "exit 0\n")
        (self.bin / "systemctl").chmod(0o755)
        self.manager = manager
        os.environ.update(HOME=str(self.home), PATH=os.pathsep.join([str(self.bin), os.environ["PATH"]]))
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        os.environ.pop("XDG_CONFIG_HOME", None)
        for patch in (mock.patch.object(chat, "_macos", return_value=False),
                      mock.patch.object(cli.optimize, "start", return_value=[])):  # not this test's
            patch.start()
            self.addCleanup(patch.stop)

    def setup(self, *a):
        buf = io.StringIO()
        with redirect_stdout(buf), self.assertRaises(SystemExit) as e:
            cli.main(["setup", *a])
        return e.exception.code, buf.getvalue()

    def ran(self) -> list[str]:
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def answers(self, up: bool):
        """Whether the service's chat answers once started: the fake systemctl starts nothing."""
        patch = mock.patch.object(chat, "wait_up", return_value=up)
        patch.start()
        self.addCleanup(patch.stop)

    def test_setup_with_no_service_touches_no_unit_directory(self):
        code, out = self.setup("--no-service")
        self.assertEqual(code, 0, out)
        self.assertFalse((self.home / ".config/systemd").exists())
        self.assertFalse((self.home / "Library").exists())
        self.assertEqual(self.ran(), [])
        self.assertEqual(service_lines(out), [])

    def test_setup_links_the_unit_and_enables_it_once_and_again_safely(self):
        # the server `wb chat on` started stops first, so the unit gets the port
        fake = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "chat", "serve"])
        self.addCleanup(lambda: (fake.kill(), fake.wait()))
        store.write_json(chat.chat_dir() / "serve.pid", {"pid": fake.pid, "port": 1, "start": chat._started(fake.pid)})
        self.answers(True)
        code, out = self.setup()
        self.assertEqual(code, 0, out)
        unit = self.home / ".config/systemd/user/wb-chat.service"
        self.assertTrue(unit.is_symlink())
        self.assertEqual(unit.resolve(), (ROOT / "systemd/wb-chat.service").resolve())
        self.assertEqual(self.ran()[-3:], ["--user daemon-reload", "--user enable wb-chat", "--user restart wb-chat"])
        lines = service_lines(out)
        self.assertEqual(lines, [f"ok  web app kept up by systemd's wb-chat ({unit} → "
                                 f"{ROOT / 'systemd/wb-chat.service'} (linked))"])
        self.assertEqual(fake.wait(timeout=10), -signal.SIGTERM)
        code, out = self.setup()                                            # again: nothing new
        self.assertEqual(code, 0, out)
        self.assertEqual(service_lines(out),
                         [f"ok  web app kept up by systemd's wb-chat ({unit} → {ROOT / 'systemd/wb-chat.service'})"])
        self.assertEqual(self.ran().count("--user enable wb-chat"), 2)
        self.assertEqual(self.ran()[-1], "--user start wb-chat")          # the drop-in unchanged: no restart

    def test_setup_gives_the_unit_its_own_python_path_and_wb_variables(self):
        # #1342 and #1343 (bar round 9): the unit ran with the user manager's PATH, so a pyenv,
        # conda or uv Python 3.11+ was missing (bin/wb exited 78, the unit down for good) and so
        # were OpenCode in ~/.opencode/bin and probe in ~/.local/bin (the web Settings said
        # OpenCode isn't installed); nor did it get the WB_* variables the user exports
        self.answers(True)
        shell = Path(self.tmp.name) / "shell 100%"
        os.environ["PATH"] = os.pathsep.join([str(self.bin), str(shell), "relative/bin", os.environ["PATH"]])
        code, out = self.setup()
        self.assertEqual(code, 0, out)
        dropin = self.home / ".config/systemd/user" / cli.SERVICE_DROPIN
        text = dropin.read_text()
        self.assertTrue(text.startswith(f"# {cli.SERVICE_MARK}"), text)
        env = cli.service_env("/usr/bin")
        self.assertEqual(env["PATH"].split(os.pathsep)[:3], [os.path.dirname(sys.executable), str(self.bin), str(shell)])
        self.assertNotIn("relative/bin", env["PATH"].split(os.pathsep))
        self.assertIn("/usr/bin", env["PATH"].split(os.pathsep))
        self.assertEqual(env["WB_HOME"], str(store.home()))
        self.assertIn(f'Environment="PATH={os.path.dirname(sys.executable)}{os.pathsep}{self.bin}{os.pathsep}'
                      f'{str(shell).replace("%", "%%")}{os.pathsep}', text)       # % is systemd's specifier
        self.assertIn(f'Environment="WB_HOME={store.home()}"', text)
        self.assertIn(f'Environment="WB_ROUTES={os.environ["WB_ROUTES"]}"', text)
        self.assertNotIn("CLAUDE", text.replace("CLAUDE_CONFIG_DIR", ""))   # never Claude Code's session

    def test_setup_stops_a_unit_that_never_answers_and_starts_wbs_own_server(self):
        # #1343 (bar round 9): enable --now returns 0 when ExecStart exits at once (78), and
        # setup said "ok  web app kept up" over a web app it had just taken down for good
        self.answers(False)
        with mock.patch.object(chat, "ensure", return_value={"state": "started", "url": "u"}) as ensured:
            code, out = self.setup()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.ran()[-1], "--user disable --now wb-chat")
        ensured.assert_called_once_with(chat.port())
        self.assertEqual(service_lines(out),
                         [f"--  web app service: systemd's wb-chat didn't answer within {chat.START_WAIT} s, so setup "
                          "stopped it (systemctl --user disable --now wb-chat) and wb started its own server "
                          "instead; journalctl --user -u wb-chat says why, then wb setup again"])

    def test_setup_leaves_a_manager_of_another_home_and_the_users_off_alone(self):
        self.manager.write_text("/elsewhere")                    # a test's HOME, or sudo's
        code, out = self.setup()
        self.assertEqual(code, 0, out)
        self.assertFalse((self.home / ".config/systemd").exists())
        self.assertEqual(self.ran(), ["--user show-environment"])
        self.assertEqual(service_lines(out), [])  # no word of the service
        self.manager.write_text(str(self.home))
        chat.set_on(False)
        code, out = self.setup()
        self.assertIn("--  web app off: no service installed (wb server on, then wb setup)", out)
        self.assertFalse((self.home / ".config/systemd").exists())


class ChatRestart(Base):
    """`wb server restart` (2026-12-04, the owner after wb update: "make a wb chat restart command"):
    the unit that keeps the web app restarted, over a systemctl that logs each call and answers
    is-enabled and is-active from the test's file; never the user's manager."""
    def setUp(self):
        super().setUp()
        tmp = Path(self.tmp.name)
        self.bin = tmp / "fakebin"
        self.bin.mkdir()
        self.calls, self.unit = tmp / "systemctl.calls", tmp / "unit"
        (self.bin / "systemctl").write_text(
            "#!/bin/sh\n"
            f'echo "$*" >> "{self.calls}"\n'
            f'case "$2" in is-enabled) grep -qx enabled "{self.unit}";; is-active) grep -qx active "{self.unit}";;\n'
            "*) exit 0;; esac\n")
        (self.bin / "systemctl").chmod(0o755)
        os.environ["PATH"] = os.pathsep.join([str(self.bin), os.environ["PATH"]])
        self.unit.write_text("")
        self.port = free_port()
        chat.set_port(self.port)  # never 8090, where the user's own may answer
        for patch in (mock.patch.object(chat, "_macos", return_value=False),
                      mock.patch.object(chat, "unit_active", REAL_UNIT_ACTIVE)):
            patch.start()
            self.addCleanup(patch.stop)

    def restart(self) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            try:
                cli.main(["chat", "restart"])
                code = 0
            except SystemExit as e:
                code = e.code
        return code, out.getvalue()

    def ran(self) -> list[str]:
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def test_restart_restarts_the_unit_enabled_or_started_by_hand_and_says_so_once_it_answers(self):
        for state in ("enabled\nactive\n", "active\n"):
            self.calls.unlink(missing_ok=True)
            self.unit.write_text(state)
            with mock.patch.object(chat, "wait_up", return_value=True) as up:  # the fake starts nothing
                code, out = self.restart()
            self.assertEqual((code, out), (0, f"restarted the web app on 127.0.0.1:{self.port}\n"))
            self.assertIn("--user restart wb-chat", self.ran())
            up.assert_called_once_with(self.port, None)
        with mock.patch.object(chat, "wait_up", return_value=False):          # restarted, never back
            code, out = self.restart()
        self.assertEqual(code, 1)
        self.assertIn(f"restarted systemd's wb-chat, but the web app didn't answer on port {self.port} within "
                      f"{chat.START_WAIT} s (systemctl --user status wb-chat)", out)

    def test_restart_with_the_web_app_off_starts_nothing_not_even_an_enabled_stopped_unit(self):
        # the review of 2026-12-04: an enabled unit stopped after `wb chat off` was started by the
        # restart, which then said "restarted"
        chat.set_on(False)
        for state in ("", "enabled\n"):
            self.unit.write_text(state)
            with mock.patch.object(chat, "ensure") as ensured:
                code, out = self.restart()
            self.assertEqual((code, out), (1, "wb: wb server restart: the web app is off: wb server on turns it on\n"))
            ensured.assert_not_called()
            self.assertFalse([c for c in self.ran() if "is-" not in c], state)  # only the questions

    def test_restart_with_the_web_app_on_but_down_starts_it_and_says_it_wasnt_running(self):
        # the review of 2026-12-04: on by default, after a crash or on fresh state, "the web app is
        # off" was untrue, and nothing came up
        self.unit.write_text("enabled\n")                                      # enabled, stopped
        with mock.patch.object(chat, "ensure", return_value={"state": "started", "url": "u"}) as ensured:
            code, out = self.restart()
        self.assertEqual((code, out), (0, f"the web app wasn't running: started it on 127.0.0.1:{self.port}\n"))
        ensured.assert_called_once_with(self.port)
        self.assertNotIn("--user restart wb-chat", self.ran())
        with mock.patch.object(chat, "ensure", return_value={"state": "failed", "url": "u", "why": "no python"}):
            code, out = self.restart()
        self.assertEqual((code, out), (1, "wb: wb server restart: the web app wasn't running and didn't start: no python\n"))

    def test_restart_of_a_web_app_served_by_hand_says_where_to_restart_it_and_touches_nothing(self):
        with mock.patch.object(chat, "running", return_value=True), mock.patch.object(chat, "ensure") as ensured:
            code, out = self.restart()
        self.assertEqual((code, out), (1, f"wb: wb server restart: the web app on port {self.port} was started by hand "
                                          "(wb server serve): restart it where it runs\n"))
        ensured.assert_not_called()
        self.assertFalse([c for c in self.ran() if "is-" not in c])

    def test_index_html_is_served_with_its_build_in_a_meta_before_the_real_head_end(self):
        # the page reads its own build there (2026-12-04): files changed between its load and its
        # first state reload it too
        page = b"<html><head><title>t</title></head><body><p>&lt;/head&gt;</p></body></html>"
        self.assertEqual(chat.built(page), page.replace(
            b"</head>", f'<meta name="wb-build" content="{chat.build()}">\n</head>'.encode(), 1))
        self.assertRegex(chat.build(), r"^[0-9a-f]+$")

    def test_restart_in_an_agents_shell_is_refused_and_asks_no_manager(self):
        self.unit.write_text("enabled\nactive\n")
        os.environ["WB_TASK"] = "some-task"
        self.addCleanup(os.environ.pop, "WB_TASK", None)
        code, out = self.restart()
        self.assertEqual((code, out), (1, "wb: wb server restart: an agent's shell never restarts the user's web app\n"))
        self.assertEqual(self.ran(), [])

    def test_restart_stops_the_server_wb_started_and_starts_it_again_on_its_port_even_beside_a_running_unit(self):
        # the review of 2026-12-04: wb's own server, which ensure starts when the unit never answers
        # (#1343), holds the port; restarting the unit read that untouched server's answer as success
        self.unit.write_text("enabled\nactive\n")
        fake = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "chat", "serve"])
        self.addCleanup(lambda: (fake.kill(), fake.wait()))
        threading.Thread(target=fake.wait, daemon=True).start()               # reaped once stopped
        store.write_json(chat.chat_dir() / "serve.pid", {"pid": fake.pid, "port": self.port,
                                                          "start": chat._started(fake.pid)})
        with mock.patch.object(chat, "ensure", return_value={"state": "started", "url": "u"}) as ensured:
            code, out = self.restart()
        self.assertEqual((code, out), (0, f"restarted the web app on 127.0.0.1:{self.port}\n"))
        self.assertEqual(fake.wait(timeout=10), -signal.SIGTERM)
        ensured.assert_called_once_with(self.port)
        self.assertNotIn("--user restart wb-chat", self.ran())

    def wb(self, *argv) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            try:
                cli.main(list(argv))
                code = 0
            except SystemExit as e:
                code = e.code
        return code, out.getvalue()

    # Settings' Restart the web app (2026-12-04, the owner): its child dies with the server it answers
    # for, so it detaches the restart and answers the click at once; what the restart would refuse is
    # said at the click, where someone hears it
    def test_the_web_apps_own_restart_is_detached_and_answered_at_once_and_a_hand_run_server_refused_there(self):
        self.unit.write_text("enabled\nactive\n")
        os.environ["WB_ACTOR"] = "web"
        self.addCleanup(os.environ.pop, "WB_ACTOR", None)
        with mock.patch.object(cli, "detach") as detached:
            code, out = self.wb("server", "restart")
        self.assertEqual((code, out), (0, cli.RESTART_SOON + "\n"))
        argv = detached.call_args.args[0]
        self.assertEqual(argv[-4:], ["server", "restart", "--delay", str(cli.RESTART_DELAY)])
        self.assertEqual([c for c in self.ran() if "is-" not in c], [])          # nothing restarted here
        # the detached call itself restarts, never detaching again (its --delay), after its delay.
        # cli.time.sleep is the one time.sleep: Python 3.11's subprocess waits on the fake systemctl
        # by sleeping 1 ms, doubling to 50 ms, so a busy runner saw 38 and 495 sleeps where one was
        # asserted (CI runs 47490652371, 47513040595, 2026-12-05): only the delay's own is counted,
        # with whether the restart had already run when it slept
        delays = []
        def sleep(secs):
            if secs == 3.0:
                delays.append("--user restart wb-chat" in self.ran())
        with mock.patch.object(cli, "detach") as again, mock.patch.object(chat, "wait_up", return_value=True), \
                mock.patch.object(cli.time, "sleep", side_effect=sleep):
            code, out = self.wb("server", "restart", "--delay", "3")
        self.assertEqual((code, out), (0, f"restarted the web app on 127.0.0.1:{self.port}\n"))
        again.assert_not_called()
        self.assertEqual(delays, [False])                                     # once, before the restart
        self.assertIn("--user restart wb-chat", self.ran())
        # one served by hand: said at the click, nothing detached
        self.unit.write_text("")
        with mock.patch.object(chat, "running", return_value=True), mock.patch.object(cli, "detach") as detached:
            code, out = self.wb("server", "restart")
        self.assertEqual((code, out), (1, f"wb: wb server restart: the web app on port {self.port} was started by hand "
                                          "(wb server serve): restart it where it runs\n"))
        detached.assert_not_called()
        self.assertEqual(self.wb("server", "theme", "--delay", "1")[0], 1)    # --delay is restart's alone

    # Settings' Restart under wb's own server (no unit): the new `wb chat serve` kept WB_ACTOR=web
    # (or a delegate's web:<name>) for good, so every child it started unlabelled read as Settings'
    # (the review, 2026-12-04)
    def test_a_restart_from_settings_never_hands_the_web_childs_actor_to_the_server_it_starts(self):
        self.unit.write_text("enabled\nactive\n")
        with mock.patch.dict(os.environ, WB_ACTOR="web:x"), mock.patch.object(cli, "detach") as detached:
            self.assertEqual(self.wb("server", "restart")[0], 0)
            self.assertNotIn("WB_ACTOR", detached.call_args.kwargs["env"])
            self.assertEqual(detached.call_args.kwargs["env"]["PATH"], os.environ["PATH"])  # the rest kept
            dead = subprocess.Popen(["true"])
            dead.wait()
            detached.return_value = mock.Mock(pid=dead.pid)
            chat.start(self.port)
        self.addCleanup((chat.chat_dir() / "serve.pid").unlink, missing_ok=True)
        env = detached.call_args.kwargs["env"]
        self.assertNotIn("WB_ACTOR", env)
        self.assertEqual(env["PATH"], os.environ["PATH"])

    # Settings' web-restart is refused in a headless conversation or a scheduled run, and `wb server
    # restart` wasn't: another agent's dispatched request cut off its own conversation (the review,
    # 2026-12-04)
    def test_restart_in_a_headless_conversation_or_a_scheduled_run_is_refused_and_asks_no_manager(self):
        self.unit.write_text("enabled\nactive\n")
        for var, who in (("WB_HEADLESS", "a headless conversation (t1)"), ("WB_SCHEDULE", "a scheduled run (t1)")):
            with self.subTest(var=var), mock.patch.dict(os.environ, {var: "t1"}), \
                    mock.patch.object(cli, "detach") as detached:
                code, out = self.wb("server", "restart")
                self.assertEqual(code, 1)
                self.assertIn(f"{who}: nobody at the computer can say yes", out)
                self.assertIn("(wb server restart)", out)
                detached.assert_not_called()
        self.assertEqual(self.ran(), [])

    def test_a_restart_delay_that_isnt_seconds_from_0_to_60_is_a_usage_error_not_a_traceback(self):
        for bad in ("nan", "inf", "-1", "61", "soon"):
            with self.subTest(bad=bad), mock.patch.object(cli.time, "sleep") as slept:
                code, out = self.wb("server", "restart", "--delay", bad)
                self.assertEqual(code, 2)
                self.assertNotIn("Traceback", out)
                slept.assert_not_called()
        self.assertEqual(self.ran(), [])

    def test_wb_server_restart_and_the_old_wb_chat_restart_are_one_command_gated_alike(self):
        self.unit.write_text("enabled\nactive\n")
        with mock.patch.dict(os.environ, WB_TASK="some-task"):
            self.assertEqual(self.wb("server", "restart"), self.wb("chat", "restart"))
            self.assertEqual(self.wb("server", "restart"),
                             (1, "wb: wb server restart: an agent's shell never restarts the user's web app\n"))
        self.assertEqual(self.ran(), [])
        with mock.patch.dict(os.environ, CLAUDECODE="1"), mock.patch.object(chat, "wait_up", return_value=True):
            self.assertEqual(self.wb("server", "restart"), (0, f"restarted the web app on 127.0.0.1:{self.port}\n"))


class ServerVerbs(Base):
    """`wb server <verb>` runs and configures the web app's server, `wb chat <verb>` moves its messages
    (2026-12-04, the owner: "wb chat is maybe not the best acronym, i think it should change to wb
    server"); the old `wb chat <server verb>` forms keep working, gated exactly alike."""

    def wb(self, *argv) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            try:
                cli.main(list(argv))
                code = 0
            except SystemExit as e:
                code = e.code
        return code, out.getvalue()

    def test_every_server_verb_says_the_same_under_wb_server_and_the_old_wb_chat_form(self):
        with mock.patch.object(cli, "boot_lines", return_value=[]):
            for argv in (["theme"], ["lang"], ["newchat"], ["answers"], ["mirror"], ["carry-on"], ["live"],
                         ["token", "list"], ["boot"], ["theme", "claude-dark"], ["newchat", "off"], ["live", "off"]):
                with self.subTest(argv=argv):
                    got = self.wb("server", *argv)
                    self.assertEqual(got[0], 0, got)
                    self.assertEqual(got, self.wb("chat", *argv))
        self.assertEqual(chat.theme(), "claude-dark")
        self.assertEqual(self.wb("server", "lang", "xx")[1], self.wb("chat", "lang", "xx")[1])
        self.assertIn("wb server lang", self.wb("server", "lang", "xx")[1])     # the refusal names the new form
        self.assertEqual(self.wb("server", "reply", "--text", "x")[0], 2)      # a message is chat's
        code, out = self.wb("server")                                           # bare: doctor's line, a look
        self.assertEqual((code, out), (0, cli.chat_line()[1] + "\n"))

    def test_a_models_or_agents_shell_is_refused_wb_server_exactly_as_the_old_wb_chat_form(self):
        tmp = str(Path(self.tmp.name))
        chat.agent_add("hermes", dispatch="claude")
        gated = (["boot", "on"], ["boot", "off"], ["on", "--boot"], ["token", "add", "x", "--as-user"],
                 ["token", "add", "x", "--dispatch"], ["token", "add", "x", "--dispatch", "--new-under", tmp],
                 ["token", "set", "hermes", "--unattended", "fail"], ["token", "set", "hermes", "--new-under", tmp],
                 ["token", "lend", "hermes", "--thread", "t1"], ["mirror", "on"], ["mirror", "off"], ["newchat", "on"])
        for marks in ({"CLAUDECODE": "1"}, {"OPENCODE_SESSION_ID": "ses_x"}, {"AI_AGENT": "some-harness"},
                      {"WB_TASK": "some-task"}):
            with mock.patch.dict(os.environ, marks):
                for argv in gated:
                    with self.subTest(marks=marks, argv=argv):
                        new, old = self.wb("server", *argv), self.wb("chat", *argv)
                        self.assertEqual(new, old)
                        self.assertNotEqual(new[0], 0, new)
        self.assertNotIn("x", chat.agent_tokens())                                # nothing was made
        self.assertFalse(chat.mirror_on())
        self.assertFalse(chat.new_chat_on())

    def test_wb_chats_help_and_completion_offer_the_messages_and_wb_servers_the_server(self):
        from workbench import completion
        nodes = {n["path"]: n for n in completion.tree()}
        chat_words = nodes[("chat",)]["pos"][0][1].removeprefix("w:").split(",")
        server_words = nodes[("server",)]["pos"][0][1].removeprefix("w:").split(",")
        self.assertEqual(chat_words, list(cli.CHAT_VERBS))
        self.assertEqual(server_words, list(cli.SERVER_VERBS))
        for verb in ("serve", "on", "off", "restart", "url", "token", "boot", "theme"):
            self.assertNotIn(verb, chat_words)
            self.assertIn(verb, cli.ServerVerbs(cli.CHAT_VERBS, cli.SERVER_VERBS))  # still parsed
        help_ = self.wb("chat", "--help")[1]
        self.assertNotIn("--as-user", help_)
        self.assertNotIn("token", help_.split("positional arguments")[0])
        self.assertIn("--as-user", self.wb("server", "--help")[1])
        # the units wb writes run wb server serve; an installed one's wb chat serve still parses
        self.assertIn("ExecStart=%h/.local/bin/wb server serve", (ROOT / "systemd/wb-chat.service").read_text())
        self.assertIn('exec "$HOME/.local/bin/wb" server serve', (ROOT / "launchd/workbench.chat.plist").read_text())
        self.assertEqual(cli.parser().parse_args(["chat", "serve", "--port", "0"]).action, "serve")
        # a hand-made copy of the plist as 2.0 to 2.6.4 shipped it is still wb's to rewrite
        import hashlib
        was = (ROOT / "launchd/workbench.chat.plist").read_bytes().replace(b"server serve", b"chat serve")
        self.assertIn(hashlib.sha256(was).hexdigest(), cli.SHIPPED_PLISTS)


class SetupLaunchd(Base):
    """wb setup on macOS writes the launchd agent with setup's environment (#1342, #1343)."""
    def setUp(self):
        super().setUp()
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        fakebin = Path(self.tmp.name) / "fakebin"
        fakebin.mkdir()
        self.calls = Path(self.tmp.name) / "launchctl.calls"
        self.full_calls = Path(self.tmp.name) / "launchctl.full"
        self.loaded = Path(self.tmp.name) / "loaded"
        self.disabled = Path(self.tmp.name) / "disabled"
        (fakebin / "launchctl").write_text(
            "#!/bin/sh\n"
            f'echo "$1" >> "{self.calls}"\n'
            f'echo "$*" >> "{self.full_calls}"\n'
            f'[ "$1" = disable ] && {{ touch "{self.disabled}"; exit 0; }}\n'
            f'[ "$1" = enable ] && {{ [ -n "$FAKE_LAUNCHCTL_ENABLE_FAIL" ] && '
            f'{{ echo "enable failed" >&2; exit 1; }}; rm -f "{self.disabled}"; exit 0; }}\n'
            f'[ "$1" = print ] && {{ [ -e "{self.loaded}" ]; exit; }}\n'
            f'[ "$1" = bootstrap ] && {{ [ -e "{self.disabled}" ] && '
            f'{{ echo "Bootstrap failed: 5: Input/output error" >&2; exit 5; }}; '
            f'touch "{self.loaded}"; exit 0; }}\n'
            f'[ "$1" = bootout ] && rm -f "{self.loaded}"\n'
            "exit 0\n")
        (fakebin / "launchctl").chmod(0o755)
        os.environ.update(HOME=str(self.home), PATH=os.pathsep.join([str(fakebin), os.environ["PATH"]]))
        import pwd
        me = pwd.getpwuid(os.getuid())
        for patch in (mock.patch.object(chat, "_macos", return_value=True),
                      mock.patch("pwd.getpwuid", return_value=mock.Mock(pw_dir=str(self.home), pw_name=me.pw_name)),
                      mock.patch.object(chat, "wait_up", return_value=True)):
            patch.start()
            self.addCleanup(patch.stop)
        self.plist = self.home / "Library/LaunchAgents/workbench.chat.plist"

    def ran(self) -> list[str]:
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def ran_full(self) -> list[str]:
        return self.full_calls.read_text().splitlines() if self.full_calls.exists() else []

    def test_setup_writes_the_agent_with_its_python_first_and_rewrites_only_its_own(self):
        import plistlib
        self.assertEqual(cli.install_service(), f"ok  web app kept up by launchd's workbench.chat ({self.plist} (written))")
        agent = plistlib.loads(self.plist.read_bytes())
        env = agent["EnvironmentVariables"]
        self.assertEqual(env["PATH"].split(os.pathsep)[0], os.path.dirname(sys.executable))
        self.assertIn("/opt/homebrew/bin", env["PATH"].split(os.pathsep))     # the shipped PATH still on it
        self.assertEqual(env["WB_HOME"], str(store.home()))
        self.assertIn(cli.SERVICE_MARK.encode(), self.plist.read_bytes())
        self.assertEqual(self.ran(), ["print", "enable", "bootstrap"])
        self.assertEqual(cli.install_service(), f"ok  web app kept up by launchd's workbench.chat ({self.plist})")
        self.assertEqual(self.ran()[3:], ["print", "enable"])                # unchanged and loaded: still re-enabled
        os.environ["WB_SKILLS"] = str(Path(self.tmp.name) / "skills-moved")  # setup's environment changed
        cli.install_service()
        self.assertEqual(self.ran()[5:], ["print", "enable", "bootout", "bootstrap"])  # launchd reads it only when bootstrapped
        self.assertEqual(plistlib.loads(self.plist.read_bytes())["EnvironmentVariables"]["WB_SKILLS"],
                         os.environ["WB_SKILLS"])
        mine = self.plist.read_bytes().replace(cli.SERVICE_MARK.encode(), b"Mine")  # the user's own copy
        self.plist.write_bytes(mine)
        os.environ["WB_SKILLS"] = str(Path(self.tmp.name) / "other")
        cli.install_service()
        self.assertEqual(self.plist.read_bytes(), mine)

    def test_a_hand_installed_1_91_plist_is_rewritten_and_one_the_user_edited_is_kept(self):
        # #1406 (2026-11-25): 1.91's plist said to cp it into LaunchAgents by hand; with no mark and
        # not today's shipped bytes, setup kept it as the user's, without the PATH and WB_* variables
        import hashlib, plistlib, textwrap
        old = textwrap.dedent("""\
        <?xml version="1.0" encoding="UTF-8"?>
        <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
        <!--
          The web chat on macOS (wb chat serve), kept up the way systemd/wb-chat.service keeps it on Linux:
          started at login, started again whenever it exits (#449). Install it as a copy (launchd reads
          LaunchAgents at login):
            cp launchd/workbench.chat.plist ~/Library/LaunchAgents/
            launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/workbench.chat.plist
          and remove it with `launchctl bootout gui/$(id -u)/workbench.chat`. A shell runs ~/.local/bin/wb
          (wb setup's link), since launchd expands neither ~ nor $HOME. PATH puts Homebrew's python3 first:
          /usr/bin/python3 is Apple's 3.9, which bin/wb refuses (exit 78). launchd can't exempt that exit
          from KeepAlive, so a broken install retries every ThrottleInterval seconds: fix it, then
          `launchctl kickstart -k gui/$(id -u)/workbench.chat`. Set WB_HOME or WB_CHAT_* here too if you
          export them.
        -->
        <plist version="1.0">
        <dict>
          <key>Label</key>
          <string>workbench.chat</string>
          <key>ProgramArguments</key>
          <array>
            <string>/bin/sh</string>
            <string>-c</string>
            <string>exec "$HOME/.local/bin/wb" chat serve</string>
          </array>
          <key>EnvironmentVariables</key>
          <dict>
            <key>PATH</key>
            <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
          </dict>
          <key>RunAtLoad</key>
          <true/>
          <key>KeepAlive</key>
          <true/>
          <key>ThrottleInterval</key>
          <integer>10</integer>
        </dict>
        </plist>
        """).encode()  # v1.91.2:launchd/workbench.chat.plist (CI's clone has no tags)
        self.assertIn(hashlib.sha256(old).hexdigest(), cli.SHIPPED_PLISTS)
        self.plist.parent.mkdir(parents=True)
        self.plist.write_bytes(old)
        self.assertEqual(cli.install_service(), f"ok  web app kept up by launchd's workbench.chat ({self.plist} (written))")
        self.assertIn(cli.SERVICE_MARK.encode(), self.plist.read_bytes())
        self.assertEqual(plistlib.loads(self.plist.read_bytes())["EnvironmentVariables"]["WB_HOME"], str(store.home()))
        mine = old.replace(b"<integer>10</integer>", b"<integer>30</integer>")  # edited: theirs
        self.plist.write_bytes(mine)
        self.assertEqual(cli.install_service(), f"ok  web app kept up by launchd's workbench.chat ({self.plist}, yours)")
        self.assertEqual(self.plist.read_bytes(), mine)

    def test_an_agent_that_never_answers_is_booted_out_and_wbs_own_server_started(self):
        # #1343: KeepAlive retried a bin/wb that exits 78 every 10 s, and setup said ok
        with mock.patch.object(chat, "wait_up", return_value=False), \
                mock.patch.object(chat, "ensure", return_value={"state": "started", "url": "u"}):
            said = cli.install_service()
        self.assertEqual(self.ran()[-1], "bootout")
        self.assertTrue(said.startswith("--  web app service: launchd's workbench.chat didn't answer within"), said)
        self.assertIn(f"launchctl bootout gui/{os.getuid()}/workbench.chat", said)

    def test_boot_on_runs_launchctl_enable_when_loaded_and_before_bootstrap_and_routes_failures_through_failed(self):
        # #1949: _boot_off persists `launchctl disable`; boot_setup / _install_launchd must run
        # `launchctl enable` on the loaded/unchanged path (same session) and before `bootstrap`
        # (after logout or plist change), routing failures through _failed.
        target = f"gui/{os.getuid()}/{chat.LAUNCHD_LABEL}"
        with mock.patch.object(cli, "boot_setup", REAL_BOOT_SETUP), \
                mock.patch.object(cli, "boot_off", REAL_BOOT_OFF):
            cli.boot_setup()
            self.assertTrue(self.loaded.exists())
            self.assertFalse(self.disabled.exists())
            before = len(self.ran_full())
            cli.boot_off()
            self.assertTrue(self.disabled.exists())
            self.assertEqual(self.ran_full()[before:], [f"disable {target}"])

            # Same session: agent is still loaded and plist is unchanged -> enable still runs
            before = len(self.ran_full())
            out = cli.boot_setup()
            self.assertFalse(self.disabled.exists())
            self.assertEqual(self.ran_full()[before:], [f"print {target}", f"enable {target}"])
            self.assertTrue(out[0].startswith("ok  web app kept up by launchd's workbench.chat"), out)

            # Unloaded (e.g. after logout): bootstrap rejects a disabled label unless enable runs first
            cli.boot_off()
            self.assertTrue(self.disabled.exists())
            self.loaded.unlink()
            before = len(self.ran_full())
            out = cli.boot_setup()
            self.assertFalse(self.disabled.exists())
            self.assertTrue(self.loaded.exists())
            self.assertEqual(self.ran_full()[before:], [
                f"print {target}", f"enable {target}", f"bootstrap gui/{os.getuid()} {self.plist}",
            ])
            self.assertTrue(out[0].startswith("ok  web app kept up by launchd's workbench.chat"), out)

            # Failing `launchctl enable` routes through _failed (restoring wb's own server if stopped)
            before = len(self.ran_full())
            with mock.patch.dict(os.environ, FAKE_LAUNCHCTL_ENABLE_FAIL="1"), \
                    mock.patch.object(chat, "stop_started", return_value=True), \
                    mock.patch.object(chat, "ensure", return_value={"state": "started", "url": ""}) as ensured, \
                    mock.patch.object(cli, "_failed", wraps=cli._failed) as failed:
                said = cli.install_service()
            failed.assert_called_once_with(["launchctl", "enable", target], "enable failed", True)
            ensured.assert_called_once_with(chat.port())
            self.assertEqual(said, f"--  web app service: launchctl enable {target} failed: enable failed")
            self.assertEqual(self.ran_full()[before:], [f"print {target}", f"enable {target}"])


if __name__ == "__main__":
    unittest.main()
