"""The Console's rows and the commands behind its buttons (the design of 2026-12-06: the owner
asked for a Console in Settings, "like almost any serious dashboard app for a backend server"):
Stop, Start, Restart, Start at boot, Update and the log's level, each one wb command, run by the
web's own child without taking down the page it answers for, and each a line of the operator's
log (console.py)."""
import io
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import types
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from workbench import chat, cli, console, gitops, routes, settings, store
from tests import test_settings as ts  # the module: its test classes would run here too

# made up for this file, with no shape a scrubber knows: only cutting the link keeps it out
CANARY = "Zq9-canary-console-" + "k4" * 12
ACTIONS = ("console-stop", "console-start", "web-restart", "console-update")


class Console(ts.Rows):
    """A test's own state, its web app on a port nothing answers, and no service manager but a
    fake that says nothing runs."""

    def setUp(self):
        super().setUp()
        bin_ = Path(self.tmp.name) / "fakebin"   # never the user's manager: nothing is active, nothing restarts
        bin_.mkdir()
        self.ran_log = Path(self.tmp.name) / "manager-calls"
        for name in ("systemctl", "loginctl", "launchctl"):
            (bin_ / name).write_text(f'#!/bin/sh\necho "{name} $@" >> {self.ran_log}\necho "SECRET_FROM_THE_MANAGER=hunter2"\nexit 1\n')
            (bin_ / name).chmod(0o755)
        for p in (mock.patch.dict(os.environ, PATH=os.pathsep.join([str(bin_), os.environ["PATH"]])),
                  mock.patch.object(chat, "_macos", return_value=False)):
            p.start()
            self.addCleanup(p.stop)
        with socket.socket() as sock:                       # never 8090, where the user's own may answer
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        chat.set_port(self.port)

    def wb(self, *argv, **env) -> tuple[int, str, str]:
        """(exit status, stdout, stderr) of wb ARGV in this process, under ``env``."""
        out, err, code = io.StringIO(), io.StringIO(), 0
        with mock.patch.dict(os.environ, env), redirect_stdout(out), redirect_stderr(err):
            try:
                cli.main(list(argv))
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else 1
        return code, out.getvalue(), err.getvalue()

    def click(self, argv, timeout, by="web", via=None):
        """settings._call in this process, as the web's own child runs a row's command."""
        return self.wb(*argv, **{settings.ACTOR: f"web:{via}" if via else "web"})

    def press(self, key: str, value: str, via=None) -> dict:
        """The page's press of a Console row: settings.apply, its wb child in this process."""
        with mock.patch.object(settings, "_call", self.click):
            return settings.apply(key, value, via=via)

    def log(self) -> str:
        p = console.path()
        return p.read_text() if p.exists() else ""

    def bodies(self) -> list[str]:
        """Each line of the log from its level on, without its pid: `N server off by=web`."""
        return [" ".join(ln.split(" ", 3)[1:]).replace(f"[{os.getpid()}]", "", 1) for ln in self.log().splitlines()]

    def said(self, src: str) -> list[str]:
        """The NORMAL lines ``src`` wrote, without `N <src> `. `server` is chat.py's word too (the
        switch, a server started or stopped, the restart are said there, at their choke points):
        a test asks whether a line of this file's is in it (assertIn, mine), never for the whole of
        it, nor for an empty log (the review, 2026-12-06: nine tests failed once chat.py spoke)."""
        return [b.removeprefix(f"N {src} ") for b in self.bodies() if b.startswith(f"N {src} ")]

    def mine(self, *heads: str) -> list[str]:
        """The `server` lines that start with one of ``heads``: this file's own, by their words."""
        return [x for x in self.said("server") if x.startswith(heads)]

    def records(self, words: str) -> list[str]:
        """The records of the wb commands whose words start with ``words`` (`server off by=web exit=0 s=0.02`)."""
        return [x for x in self.said("wb") if x.startswith(words + " ")]

    def changes(self) -> list[dict]:
        p = chat.changes_path()
        return [json.loads(ln) for ln in p.read_text().splitlines()] if p.exists() else []

    def own_server(self) -> subprocess.Popen:
        """A process serve.pid names as the server `wb server on` started: its command line holds
        the words `chat serve`, which is how wb knows its own."""
        fake = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", "chat", "serve"])
        self.addCleanup(lambda: (fake.kill(), fake.wait()))
        store.write_json(chat.chat_dir() / "serve.pid", {"pid": fake.pid, "port": self.port, "start": chat._started(fake.pid)})
        return fake


class Rows(Console):
    def rows(self) -> dict:
        settings.drop()
        return {r["key"]: r for r in settings.rows(fresh=True)}

    def test_the_console_groups_rows_are_stop_or_start_restart_boot_update_and_the_log_level_each_with_its_wb_call(self):
        rows = self.rows()
        mine = [r for r in rows.values() if r["group"] == "console"]
        self.assertEqual([r["key"] for r in mine], list(settings.CONSOLE_KEYS))
        self.assertEqual([(r["key"], r["kind"], [c["value"] for c in r["choices"]]) for r in mine],
                         [("console-stop", "action", ["stop"]), ("console-start", "action", ["start"]),
                          ("web-restart", "action", ["restart"]), ("web-boot", "choice", ["off", "on"]),
                          ("console-update", "action", ["check", "update"]), ("log-level", "choice", ["normal", "verbose"])])
        self.assertEqual([r["label"] for r in mine], ["Stop the web app", "Start the web app", "Restart the web app",
                                                      "Start at boot", "Update Workbench", "Log level"])
        # the bar's buttons as the design names them (section 5): seen on the real page, 2026-12-07,
        # Restart alone read "Restart now", its name from the Web app card where it was the one button
        self.assertEqual([c["label"] for r in mine if r["kind"] == "action" for c in r["choices"]],
                         ["Stop", "Start", "Restart", "Check for updates", "Update"])
        for r in mine:  # every button and choice is one wb command, written out apart from settings._argv
            for c in r["choices"]:
                with self.subTest(key=r["key"], value=c["value"]):
                    self.assertEqual(settings._argv(r, c["value"]), ts.expected(r["key"], c["value"]))
                    self.assertTrue(c["label"] and c["says"])
        self.assertEqual([settings._argv(rows[k], v) for k, v in (("console-stop", "stop"), ("console-start", "start"),
                                                                  ("console-update", "check"), ("console-update", "update"),
                                                                  ("log-level", "verbose"))],
                         [["server", "off"], ["server", "on"], ["update", "--check"], ["update", "--when-idle"],
                          ["logs", "level", "verbose"]])
        self.assertNotIn("web-off", rows)                     # the note that sent the user to a terminal
        self.assertEqual((rows["log-level"]["value"], rows["web-boot"]["value"]), ("normal", "off"))
        json.dumps(mine)
        with self.assertRaises(ValueError):
            settings._argv(rows["console-stop"], "restart")   # a button takes its own word only
        # and `wb settings` names the group for the driver
        self.assertEqual(cli.SETTINGS_GROUPS["console"], "Console")
        self.assertIn("\nConsole\n  console-stop: ", "\n".join(cli.settings_lines(list(rows.values()))))

    def test_stop_is_drawn_while_the_web_app_is_on_and_start_while_it_is_off_never_both(self):
        hidden = lambda: {k: self.rows()[k].get("hidden") for k in ("console-stop", "console-start", "web-restart")}
        self.assertEqual(hidden(), {"console-stop": None, "console-start": True, "web-restart": None})
        chat.set_on(False)
        self.assertEqual(hidden(), {"console-stop": True, "console-start": None, "web-restart": None})
        # a press reads the row as it stands now, never from the table's cache of ten seconds
        chat.set_on(True)
        self.assertIsNone(settings._row("console-stop").get("hidden"))
        chat.set_on(False)
        self.assertTrue(settings._row("console-stop").get("hidden"))
        self.assertTrue(all(settings.console_only(k) for k in settings.CONSOLE_KEYS))
        self.assertFalse(settings.console_only("theme"))

    def test_the_console_group_is_not_ahead_of_the_roles_and_a_role_of_the_users_own_still_follows_the_built_ins(self):
        self.assertIn("console", settings.GROUPS)
        self.assertEqual(settings.GROUPS[:3], routes.ROLES)
        doc = json.loads(self.routes.read_text())
        doc["roles"]["docs-fr"] = {"via": "gpu", "custom": True, "label": "French docs", "like": "writing"}
        self.routes.write_text(json.dumps(doc))

        def groups() -> list[str]:
            settings.drop()
            return list(dict.fromkeys(r["group"] for r in settings.rows(fresh=True)))
        got = groups()
        self.assertEqual(got[:5], [*routes.ROLES, "docs-fr", "addrole"])
        # the map's hazard (2026-12-06): its place was `len(ROLES) - 0.5`, right only while the roles
        # were GROUPS' first entries. With a group ahead of them it sorted between two built-ins
        ahead = ("console", *(g for g in settings.GROUPS if g != "console"))
        with mock.patch.object(settings, "GROUPS", ahead):
            got = groups()
        self.assertEqual(got[:6], ["console", *routes.ROLES, "docs-fr", "addrole"])

    def test_update_says_how_far_behind_the_last_check_found_this_copy_and_nothing_to_press_on_opencodes_install(self):
        row = self.rows()["console-update"]
        self.assertIn("Not checked for an update yet.", row["text"])
        self.assertEqual((row["behind"], row["checked"]), (None, None))
        self.assertIn(f"Workbench {cli.__version__}", row["text"])
        self.assertEqual(row["brief"], "not checked")
        at = time.mktime((2026, 12, 6, 14, 3, 0, 0, 0, -1))
        store.write_json(store.home() / "update.json", {"checked_at": at, "behind": 3, "kind": "clone"})
        row = self.rows()["console-update"]
        self.assertIn("3 new commits to install, as of 2026-12-06 14:03.", row["text"])
        self.assertEqual(row["brief"], "3 behind")
        self.assertEqual((row["version"], row["behind"], row["checked"]), (cli.__version__, 3, at))   # for a page's own words
        store.write_json(store.home() / "update.json", {"checked_at": at, "behind": 1})
        self.assertIn("1 new commit to install", self.rows()["console-update"]["text"])
        store.write_json(store.home() / "update.json", {"checked_at": at, "behind": 0})
        row = self.rows()["console-update"]
        self.assertIn("Up to date as of 2026-12-06 14:03.", row["text"])
        self.assertEqual([c["value"] for c in row["choices"]], ["check", "update"])
        # OpenCode's install: wb update pulls nothing there, so the row says who updates it and offers no button
        with mock.patch.object(cli, "_install_kind", return_value="opencode"):
            row = self.rows()["console-update"]
            self.assertEqual((row["choices"], row["brief"]), ([], "OpenCode updates it"))
            self.assertIn("installed by OpenCode. OpenCode updates it", row["text"])
            self.assertNotIn("to install", row["text"])
            with self.assertRaises(ValueError):
                settings.apply("console-update", "update")

    def test_each_console_command_line_reads_back_as_its_row_and_a_line_that_is_no_buttons_as_none(self):
        rows = self.rows()
        for key in settings.CONSOLE_KEYS:
            for c in rows[key]["choices"]:
                with self.subTest(key=key, value=c["value"]):
                    self.assertEqual(settings.key_for(settings._argv(rows[key], c["value"])), (key, c["value"]))
        for argv, hit in ((["server", "off"], ("console-stop", "stop")), (["chat", "off"], ("console-stop", "stop")),
                          (["server", "on"], ("console-start", "start")), (["chat", "on"], ("console-start", "start")),
                          (["update", "--check"], ("console-update", "check")),
                          (["update", "--when-idle"], ("console-update", "update")),
                          (["logs", "level", "normal"], ("log-level", "normal")),
                          (["server", "boot", "off"], ("web-boot", "off"))):
            self.assertEqual(settings.key_for(argv), hit, argv)
        # one row a line, and only the row's own line: a port moved, the hosts' weekly check, the
        # terminal's update, the level asked, the page's detached calls
        for argv in (["server", "on", "8090"], ["server", "on", "--boot"], ["update"], ["update", "--stop"],
                     ["update", "--check", "--if-due"], ["update", "--idle-wait"], ["logs", "level"], ["logs"],
                     ["logs", "level", "loud"], ["logs", "-n", "5"], ["server", "boot", "on", "--delay", "3"],
                     ["server", "restart", "--delay", "3"], ["server"]):
            self.assertIsNone(settings.key_for(argv), argv)
        self.assertIn("logs", settings.LOGGED)                # and cli.main asks for it: the level is a setting
        self.assertIsNotNone(cli._setting_write(["logs", "level", "verbose"]))
        self.assertIsNone(cli._setting_write(["update", "--when-idle"]))   # a button: nothing to log, no import


class StopAndStart(Console):
    def test_stop_from_the_page_turns_the_switch_off_and_keeps_the_server_it_answers_for(self):
        fake = self.own_server()
        got = self.press("console-stop", "stop")
        self.assertEqual((got["ok"], got["said"]), (True, cli.STOPPED_HERE))
        self.assertFalse(chat.is_on())                                        # the switch is off
        # the server stays: serve.pid still names it (stop_started takes the pid out as it signals)
        self.assertEqual(store.read_json(chat.chat_dir() / "serve.pid", None)["pid"], fake.pid)
        self.assertIsNone(fake.poll())
        self.assertEqual(self.mine("off"), ["off: its server stays up for the page by=web"])
        self.assertEqual(self.changes(), [])                                  # a press is no setting
        self.assertIn("Start turns it on again", got["said"])
        # and Start is there to press: the switch back on, the same server
        with mock.patch.object(chat, "ensure", return_value={"state": "up", "url": chat.url(self.port)}):
            got = self.press("console-start", "start")
        self.assertEqual((got["ok"], got["said"]), (True, cli.STARTED_HERE))
        self.assertTrue(chat.is_on())
        self.assertIsNone(fake.poll())

    def test_stop_and_the_log_level_pressed_through_the_webs_real_child_answer_in_one_line(self):
        # no stand-in: settings.apply's own wb child (bin/wb, WB_ACTOR=web), as the server runs it
        fake = self.own_server()
        got = settings.apply("console-stop", "stop")
        self.assertEqual(got, {"ok": True, "said": cli.STOPPED_HERE})
        self.assertFalse(chat.is_on())
        self.assertEqual(store.read_json(chat.chat_dir() / "serve.pid", None)["pid"], fake.pid)
        self.assertIsNone(fake.poll())
        got = settings.apply("log-level", "verbose", via="hermes")            # a token that speaks for the user may
        self.assertEqual(got, {"ok": True, "said": "log level verbose (was normal)"})
        self.assertEqual([(r["key"], r["from"], r["to"], r["by"], r.get("via")) for r in self.changes()],
                         [("log-level", "normal", "verbose", "web", "hermes")])
        text = self.log()
        self.assertRegex(text, r"N server\[\d+\] off: its server stays up for the page by=web\n")
        self.assertRegex(text, r"N console\[\d+\] level verbose was=normal by=web:hermes\n")
        self.assertRegex(text, r"N wb\[\d+\] server off by=web exit=0 ")   # and the command's own record

    def test_off_in_a_terminal_still_stops_the_server_wb_started(self):
        fake = self.own_server()
        code, out, err = self.wb("server", "off")
        self.assertEqual((code, out, err), (0, "web chat off: stopped the server it started\n", ""))
        self.assertEqual(fake.wait(timeout=10), -signal.SIGTERM)
        self.assertFalse(chat.is_on())
        self.assertEqual(self.wb("server", "off"), (0, "web chat off\n", ""))  # nothing runs: as it was
        # the switch and the server stopped are said once, where they happen (chat.set_on,
        # stop_started): no second line of them from the command, whose record says who ran it
        # (the review, 2026-12-06: three normal lines for one off)
        self.assertEqual(self.mine("off"), [])
        self.assertEqual(len(self.records("server off by=terminal exit=0")), 2)

    def test_off_with_a_server_wb_did_not_start_still_up_says_that_one_stays(self):
        # what the switch's own line cannot know: after the off a server still answers (a unit's, one run by hand)
        with mock.patch.object(chat, "running", return_value=True):
            code, out, err = self.wb("server", "off")
        self.assertEqual(code, 0, err)
        self.assertIn("a server still runs", out)
        self.assertEqual(self.mine("off"), ['off: a server still runs by=terminal kept_by="systemd\'s wb-chat"'])

    def test_start_from_the_page_never_says_the_link_with_its_token(self):
        Path(os.environ["WB_CHAT_TOKEN"]).write_text(CANARY + "\n")
        chat.set_on(False)
        link = chat.url(self.port)
        self.assertIn(CANARY, link)
        with mock.patch.object(chat, "ensure", return_value={"state": "up", "url": link}):
            code, out, err = self.wb("server", "on", WB_ACTOR="web")
            got = self.press("console-start", "start")
            started = {"state": "started", "url": link}
            with mock.patch.object(chat, "ensure", return_value=started):
                code2, out2, err2 = self.wb("server", "on", WB_ACTOR="web")
            # at the user's own terminal the link is whole, as it was
            with mock.patch.object(cli, "logout_stops", return_value=[]):
                self.assertEqual(self.wb("server", "on"), (0, f"web chat on: {link}\n", ""))
        self.assertEqual((code, out, err), (0, cli.STARTED_HERE + "\n", ""))
        self.assertEqual((code2, out2, err2), (0, cli.STARTED_HERE + "\n", ""))
        self.assertEqual(got, {"ok": True, "said": cli.STARTED_HERE})
        for text in (out, out2, json.dumps(got), self.log(), json.dumps(self.changes())):
            self.assertNotIn(CANARY, text)
            self.assertNotIn("#", text)
        # no line of the command's own for the switch or the server (chat.py's say those): its record
        self.assertEqual(self.mine("on"), [])
        self.assertEqual(len(self.records("server on by=web exit=0")), 3)
        self.assertTrue(chat.is_on())

    def test_a_link_a_console_command_printed_whole_is_still_cut_before_the_page_hears_it(self):
        # belt and braces: whatever a later wb prints for the Console's rows, apply never passes a key on
        Path(os.environ["WB_CHAT_TOKEN"]).write_text(CANARY + "\n")
        line = f"web chat on: http://localhost:{self.port}/#token={CANARY}\n"
        for key, value in (("console-start", "start"), ("console-stop", "stop"), ("web-restart", "restart")):
            with self.subTest(key=key), mock.patch.object(settings, "_call", return_value=(0, line, "")):
                got = settings.apply(key, value)
            self.assertEqual(got["said"], f"web chat on: http://localhost:{self.port}/")
        with mock.patch.object(settings, "_call", return_value=(1, "", f"wb: it said {CANARY} in passing\n")):
            self.assertNotIn(CANARY, json.dumps(settings.apply("console-start", "start")))

    def test_stop_and_start_are_refused_in_an_agents_shell_an_unattended_turn_and_for_a_token_that_speaks_for_the_user(self):
        for verb, does in (("off", "stops"), ("on", "starts")):
            chat.set_on(verb == "off")                                        # what the verb would change
            with mock.patch.object(chat, "ensure") as ensured, mock.patch.object(chat, "stop_started") as stopped:
                with self.subTest(verb=verb, who="agent"):
                    self.assertEqual(self.wb("server", verb, WB_TASK="some-task"),
                                     (1, "", f"wb: wb server {verb}: an agent's shell never {does} the user's web app\n"))
                for var, who in (("WB_HEADLESS", "a headless conversation (t1)"), ("WB_SCHEDULE", "a scheduled run (t1)")):
                    with self.subTest(verb=verb, who=var):
                        code, out, err = self.wb("server", verb, **{var: "t1"})
                        self.assertEqual((code, out), (1, ""))
                        self.assertIn(f"{who}: nobody at the computer can say yes for the user here, so the web app "
                                      f"{does} only on their own word", err)
                        self.assertIn(f"(wb server {verb})", err)
                with self.subTest(verb=verb, who="delegate"):
                    self.assertEqual(self.wb("server", verb, WB_ACTOR="web:hermes"),
                                     (1, "", f"wb: wb server {verb}: only the user {does} their web app, never a token "
                                             "that speaks for them (hermes)\n"))
                    key, value = ("console-stop", "stop") if verb == "off" else ("console-start", "start")
                    got = self.press(key, value, via="hermes")
                    self.assertEqual(got["ok"], False)
                    self.assertIn("never a token that speaks for them (hermes)", got["said"])
                ensured.assert_not_called()
                stopped.assert_not_called()
            self.assertEqual(chat.is_on(), verb == "off")                     # nothing changed
        # the old `wb chat on|off` forms are the same command, gated alike
        self.assertEqual(self.wb("chat", "off", WB_TASK="t")[2], "wb: wb server off: an agent's shell never stops the user's web app\n")
        self.assertEqual(self.mine("off", "on"), [])                          # nothing acted: the refusals are wb's record
        self.assertEqual(sum("an agent's shell never" in ln for ln in self.said("wb")), 3)


class Recorded(Console):
    def test_the_buttons_are_no_rows_of_the_change_log_and_the_log_level_is_one(self):
        with mock.patch.object(cli, "detach") as detached, \
                mock.patch.object(chat, "ensure", return_value={"state": "up", "url": chat.url(self.port)}), \
                mock.patch.object(chat, "restart_refused", return_value=None):
            for key, value in (("web-restart", "restart"), ("console-stop", "stop"), ("console-start", "start")):
                with self.subTest(key=key):
                    self.assertTrue(self.press(key, value)["ok"])
        self.assertEqual(detached.call_count, 1)                              # the restart
        # Update's two buttons the same (its press over a real clone: Update, below)
        for value in ("check", "update"):
            self.assertIsNone(settings.logged("console-update", value, None, "updating Workbench", by="web"))
        self.assertEqual(self.changes(), [])
        self.assertFalse((chat.chat_dir() / settings.REV).exists())           # no page was told of a change
        self.assertTrue(all(k.startswith(settings.NOT_RECORDED) for k in ACTIONS))
        self.assertTrue(set(ACTIONS) <= set(settings.ACTIONS))
        # each press is in the operator's log instead, by who asked
        for line in ("restart asked by=web in_s=3", "off: its server stays up for the page by=web"):
            self.assertIn(line, self.said("server"))
        self.assertEqual(len(self.records("server on by=web exit=0")), 1)    # Start: the command's record
        self.assertEqual(self.said("settings"), [])                          # and no "changed" line: none is a setting
        # the level is a setting: logged once, by the web, from what it was
        got = self.press("log-level", "verbose")
        self.assertEqual((got["ok"], got["said"]), (True, "log level verbose (was normal)"))
        self.assertEqual([(r["key"], r["label"], r["from"], r["to"], r["by"]) for r in self.changes()],
                         [("log-level", "Log level", "normal", "verbose", "web")])
        self.assertEqual((console.level(), settings.current("log-level")), ("verbose", "verbose"))
        self.assertEqual(settings._row("log-level")["value"], "verbose")
        self.assertIn("level verbose was=normal by=web", self.said("console"))
        self.assertEqual(self.said("settings"), [])                           # the level's change is that line: one a change
        self.press("log-level", "verbose")                                    # set to what it is: no change to tell
        self.assertEqual(len(self.changes()), 1)
        self.assertEqual(self.wb("logs", "level", "normal")[0], 0)            # typed at a terminal: the same row
        self.assertEqual([(r["key"], r["from"], r["to"], r["by"]) for r in self.changes()][1:],
                         [("log-level", "verbose", "normal", "terminal")])
        self.assertIsNone(settings.current("console-stop"))                   # a button has no value

    def test_a_recorded_button_is_told_to_the_driver_in_the_words_the_mods_setting_said_uses(self):
        # the review (2026-12-06): this change had reworded it ("The user pressed Optimize (start)"),
        # on the OpenCode path alone (wb settings offers), while the Claude Code mod's settingSaid
        # kept its sentence: one press, two tellings. A text told to the driver is not the Console's
        # to reword; the pair changes together or not at all (ARCHITECTURE.md, Couplings)
        row = {"key": "optimize", "label": "Optimize", "from": None, "to": "start", "said": "optimize: measuring"}
        self.assertEqual(settings.change_said(row),
                         "The user changed Optimize from off to start on the web app. wb said: optimize: measuring")
        mod = (ts.tw.ROOT / "mod/hooks/register.tsx").read_text()
        self.assertIn("return `The user changed ${one(r.label, 80) || one(r.key, 80)} from ${valueWord(r.from)} "
                      "to ${valueWord(r.to)} ` +\n    `on the web app.${said ? ` wb said: ${said}` : ''}`", mod)
        self.assertIn("optimize", settings.ACTIONS)                           # logged() still records it with no `from`

    def test_the_driver_runs_an_update_itself_never_through_wb_settings_set(self):
        with mock.patch.object(settings, "_call") as called:
            with self.assertRaises(ValueError) as e:
                settings.apply("console-update", "update", by="claude")
            called.assert_not_called()
        self.assertIn("run wb update --when-idle yourself", str(e.exception))


class Lines(Console):
    """What settings.py itself says in the operator's log (the review, 2026-12-06: it wrote no line
    at all): a change that went through, and the wb children it runs."""

    def test_a_change_that_went_through_is_a_line_with_its_row_who_and_values_and_a_texts_size_only(self):
        done = {"said": "done"}
        settings.record({"kind": "choice", "label": "Splash", "value": "on"}, "splash", "off", done, "web")
        settings.record({"kind": "number", "label": "API day cap", "value": 5}, "cap", 10, done, "terminal")
        settings.record({"kind": "choice", "label": "API model", "value": None}, "api-trivial", "deepseek/deepseek-flash", done, "claude")
        settings.record({"kind": "action", "label": "Optimize"}, "optimize", "start", done, "web")   # a button: no `was`
        with mock.patch.dict(os.environ, WB_ACTOR="web:hermes"):              # a token that speaks for the user
            settings.record({"kind": "choice", "label": "Theme", "value": "dark"}, "theme", "light", done, "web")
        self.assertEqual(self.said("settings"), ["changed key=splash by=web was=on to=off",
                                                 "changed key=cap by=terminal was=5 to=10",
                                                 "changed key=api-trivial by=claude to=deepseek/deepseek-flash",
                                                 "changed key=optimize by=web to=start",
                                                 "changed key=theme by=web:hermes was=dark to=light"])
        # text the user wrote is never a line's: its size (a role's Used for, a value of several words)
        secret = "small fixes and CANARYWORD typos\nsecond line"
        settings.record({"kind": "choice", "label": "Used for", "value": "oneword"}, "usedfor-trivial", secret, done, "web")
        settings.record({"kind": "choice", "label": "Add a role", "value": None}, "add-role", "French docs CANARYWORD", done, "web")
        settings.record({"kind": "page", "label": "How you work", "value": "not written"}, settings.STUDIO_PAGE, "6 lines", done, "web")
        self.assertEqual(self.said("settings")[5:], [
            'changed key=usedfor-trivial by=web was="7 chars, 1 line" to="44 chars, 2 lines"',
            'changed key=add-role by=web to="22 chars, 1 line"',
            'changed key=studio.page by=web was="not written" to="6 lines"'])
        self.assertNotIn("CANARYWORD", self.log())
        self.assertEqual(len(self.changes()), 8)                              # one line a row of the change log
        # nothing changed, nothing said: a choice set to what it was, a button that is no setting
        self.assertIsNone(settings.record({"kind": "choice", "value": "off"}, "splash", "off", done, "web"))
        self.assertIsNone(settings.record({"kind": "action"}, "console-stop", "stop", done, "web"))
        self.assertEqual((len(self.said("settings")), len(self.changes())), (8, 8))

    def test_a_change_whose_row_could_not_be_written_is_a_line_and_the_change_stands(self):
        # cli.main's log of a row's own command line swallowed the OSError (the log never fails the
        # change it logs): the setting changed, and no page, driver or line said so
        with mock.patch.object(settings, "logged", side_effect=OSError(28, "No space left on device")):
            self.assertEqual(self.wb("splash", "off")[0], 0)
        self.assertFalse(cli.splash_on())
        self.assertRegex(self.said("settings")[-1], r"^a change went through, but its row wasn't written key=splash "
                                                    r'by=terminal why="OSError: .*No space left on device"$')

    def test_a_child_that_times_out_or_cannot_start_is_a_line_and_each_child_is_one_at_verbose(self):
        # the review's experiment: a wb that outlasts its limit is killed before it writes its own
        # record, and the page said "took longer" over an empty log
        slow = Path(self.tmp.name) / "slow-wb"
        slow.write_text("import time\ntime.sleep(60)\n")
        with mock.patch.object(settings, "WB", slow), mock.patch.object(settings, "WRITE_TIMEOUT_S", 0.3):
            got = settings.apply("console-stop", "stop", via="hermes")
        self.assertEqual((got["ok"], got["said"]), (False, "wb server took longer than 0.3 s"))
        self.assertEqual(self.said("settings")[-1], 'wb child timed out: killed cmd="wb server off" after_s=0.3 by=web:hermes')
        with mock.patch.object(settings.sys, "executable", str(Path(self.tmp.name) / "no-such-python")):
            got = settings.apply("log-level", "verbose")
        self.assertEqual(got["ok"], False)
        self.assertIn("wb couldn't run: ", got["said"])
        self.assertRegex(self.said("settings")[-1], r'^wb child could not start cmd="wb logs level verbose" '
                                                    r'why="FileNotFoundError: .*" by=web$')
        self.assertEqual(len(self.said("settings")), 2)
        # a child that ran is a verbose line (its own record says how it ended): never at normal
        self.assertEqual(settings._call(["logs", "level"], 15)[:2], (0, "normal\n"))
        self.assertFalse(any(b.startswith("V settings ") for b in self.bodies()))
        console.set_level("verbose", by="test")
        self.assertEqual(settings._call(["logs", "level"], 15, "claude")[0], 0)
        self.assertEqual(settings._call(["route", "trivial", "--used-for", "words the user wrote"], 15)[0], 0)
        lines = [b.removeprefix("V settings ") for b in self.bodies() if b.startswith("V settings ")]
        self.assertRegex(lines[0], r"^wb logs level exit=0 ms=\d+ by=terminal$")   # run as its caller: the caller's kind
        self.assertRegex(lines[1], r"^wb route trivial --used-for <20 chars> exit=0 ms=\d+ by=web$")
        self.assertNotIn("words the user wrote", self.log())

    def test_check_for_updates_gets_longer_than_its_fetch_may_take_and_every_other_row_the_write_limit(self):
        # the review (2026-12-06): both were 60 s, so a remote that did not answer had the child
        # killed just before it said "origin didn't answer in 60s"
        self.assertGreater(settings.CHECK_TIMEOUT_S, cli.FETCH_SECS)
        self.assertLess(settings.CHECK_TIMEOUT_S, 120)                        # inside the mod's limit for a wb command
        seen = []

        def call(argv, timeout, by="web", via=None):
            seen.append((argv, timeout))
            return 0, "up to date\n", ""
        with mock.patch.object(settings, "_call", call):
            settings.apply("console-update", "check")
            settings.apply("console-stop", "stop")
        self.assertEqual(seen, [(["update", "--check"], settings.CHECK_TIMEOUT_S), (["server", "off"], settings.WRITE_TIMEOUT_S)])


class Boot(Console):
    def real(self):
        """cli.boot_setup and boot_off as they are (the suite's base keeps every test off them),
        over this file's manager, which answers nothing."""
        return (mock.patch.object(cli, "boot_setup", ts.tw.REAL_BOOT_SETUP), mock.patch.object(cli, "boot_off", ts.tw.REAL_BOOT_OFF))

    def test_start_at_boot_from_the_page_keeps_the_choice_at_once_and_leaves_the_service_manager_to_a_detached_call(self):
        ran = []
        on, off = self.real()
        with mock.patch.object(cli, "detach") as detached, on, off, \
                mock.patch.object(cli, "_boot_setup", side_effect=lambda: ran.append("setup") or ["ok  kept up"]), \
                mock.patch.object(cli, "_boot_off", side_effect=lambda: ran.append("off") or "web app: no longer started at boot"):
            got = self.press("web-boot", "on")
            self.assertEqual((got["ok"], got["said"]), (True, cli.BOOT_SOON["on"]))
            self.assertEqual(ran, [])                                         # nothing of the manager's under the click
            argv = detached.call_args.args[0]
            self.assertEqual(argv[-5:], ["server", "boot", "on", "--delay", str(cli.RESTART_DELAY)])
            self.assertEqual(argv[2:4], ["--asked-by", "web"])                # who asked, handed on
            self.assertNotIn("WB_ACTOR", detached.call_args.kwargs["env"])
            self.assertEqual(detached.call_args.kwargs["env"]["PATH"], os.environ["PATH"])
            self.assertEqual(settings.current("web-boot"), "on")              # chat.json has it: the row reads back
            self.assertEqual(settings._row("web-boot")["value"], "on")
            self.assertEqual([(r["key"], r["from"], r["to"], r["by"]) for r in self.changes()],
                             [("web-boot", "off", "on", "web")])              # a setting: logged once, by the web
            self.assertEqual(self.said("settings"), ["changed key=web-boot by=web was=off to=on"])
            # the detached call does the manager's part after its delay, and says how it went, by who asked
            delays = []
            with mock.patch.object(cli.time, "sleep", side_effect=lambda s: delays.append((s, list(ran)))):
                self.assertEqual(self.wb(*argv[2:]), (0, "ok  kept up\n", ""))
            self.assertEqual((delays, ran), ([(3.0, [])], ["setup"]))
            self.assertEqual(detached.call_count, 1)                          # it never detaches again
            self.assertEqual(len(self.changes()), 1)                          # nor logs a second row
            self.assertEqual(self.mine("boot "), ["boot on asked by=web in_s=3",
                                                  'boot on by=web steps_ok=1 notes=0 said="ok  kept up"'])
            # its own record names the asker too, never the terminal nobody typed it at (the review, 2026-12-06)
            self.assertEqual(len(self.records("server boot on --asked-by web --delay 3.0 by=web exit=0")), 1)
            # off the same way
            got = self.press("web-boot", "off")
            self.assertEqual((got["ok"], got["said"]), (True, cli.BOOT_SOON["off"]))
            self.assertEqual(detached.call_args.args[0][-5:], ["server", "boot", "off", "--delay", "3"])
            self.assertEqual((settings.current("web-boot"), ran), ("off", ["setup"]))
            # at a terminal it runs at once, as it did
            self.assertEqual(self.wb("server", "boot", "off"), (0, "web app: no longer started at boot\n", ""))
            self.assertEqual(ran, ["setup", "off"])
            self.assertEqual(detached.call_count, 2)
        self.assertEqual(self.mine("boot ")[-1], 'boot off by=terminal said="web app: no longer started at boot"')
        self.assertEqual(self.wb("server", "theme", "--delay", "1")[0], 1)    # --delay is restart's and boot's
        self.assertEqual(self.wb("server", "boot", "--delay", "1")[0], 1)     # and never the bare look's

    def test_start_at_boot_pressed_while_stopped_is_refused_and_never_turns_the_web_app_back_on(self):
        # the review (2026-12-06): Stop, then Start at boot: On, and three seconds later the detached
        # boot_setup had switched the web app on again, said nowhere. Stop stays stopped until Start
        self.press("console-stop", "stop")
        on, off = self.real()
        with mock.patch.object(cli, "detach") as detached, on, off:
            got = self.press("web-boot", "on")
            self.assertEqual(got["ok"], False)
            self.assertIn(cli.BOOT_STOPPED, got["said"])
            detached.assert_not_called()
            self.assertEqual((chat.is_on(), settings.current("web-boot")), (False, "off"))
            self.assertEqual(self.changes(), [])
            # Stop pressed after the click, before its detached call ran: that call leaves the switch
            # too, and the log has the service's own answer
            code, out, err = self.wb("--asked-by", "web", "server", "boot", "on", "--delay", "0")
            self.assertEqual((code, err), (0, ""))
            self.assertIn("web app off: no service installed", out)
            self.assertFalse(chat.is_on())
            self.assertRegex(self.mine("boot on")[-1], r'^boot on by=web steps_ok=0 notes=\d said="--  web app off: no service installed')
            self.assertEqual(self.mine("on:"), [])
            # Off is no start: pressed while stopped it goes through
            self.assertTrue(self.press("web-boot", "off")["ok"])
            # at a terminal (and for `wb server token add --dispatch`) it turns the web app on, as it
            # did, and now says so with its reason and who
            code, out, err = self.wb("server", "boot", "on")
            self.assertEqual(code, 0, err)
            self.assertTrue(chat.is_on())
            self.assertEqual(self.mine("on:"), ["on: start at boot needs the web app on by=terminal"])
            self.assertRegex(self.mine("boot on")[-1], r"^boot on by=terminal steps_ok=0 notes=1 said=")
            # boot_setup's other callers have its line too
            with mock.patch.object(chat, "ensure", return_value={"state": "up", "url": chat.url(self.port)}), \
                    mock.patch.object(cli, "logout_stops", return_value=[]):
                n = len(self.mine("boot on by=terminal"))
                self.assertEqual(self.wb("server", "on", "--boot")[0], 0)
            self.assertEqual(len(self.mine("boot on by=terminal")), n + 1)

    def test_each_service_manager_command_is_a_verbose_line_with_its_exit_and_time_and_never_what_it_printed(self):
        good, said = cli._service_run(["systemctl", "--user", "is-enabled", "wb-chat"])
        self.assertEqual((good, said), (False, "SECRET_FROM_THE_MANAGER=hunter2"))   # the caller still reads it
        self.assertNotIn("is-enabled", self.log())                            # at normal: a look is no line
        console.set_level("verbose", by="test")
        cli._service_run(["systemctl", "--user", "show-environment"])
        cli._service_run(["no-such-manager-command", "x"])
        lines = [b for b in self.bodies() if b.startswith("V server ")]
        self.assertTrue(any(re.fullmatch(r"V server systemctl --user show-environment exit=1 ms=\d+", x) for x in lines), lines)
        self.assertTrue(any(re.match(r"V server no-such-manager-command x failed=\"?FileNotFoundError.* ms=\d+", x) for x in lines), lines)
        self.assertNotIn("hunter2", self.log())
        # one that failed where it had to work is a normal line, by the caller that reads it so
        console.set_level("normal", by="test")
        line = cli._failed(["systemctl", "--user", "enable", "wb-chat"], "Failed to enable unit:\nUnit wb-chat.service not found.")
        self.assertEqual(line, "--  web app service: systemctl --user enable wb-chat failed: Unit wb-chat.service not found.")
        self.assertEqual(self.mine("service command failed")[-1], 'service command failed cmd="systemctl --user enable wb-chat" '
                                                                  'said="Unit wb-chat.service not found."')

    def test_a_failed_service_step_says_whether_the_server_wb_had_stopped_for_it_came_back(self):
        # the review (2026-12-06): install_service stops wb's own server for the unit, a step fails,
        # it starts that server again and dropped the answer: after `service command failed` nothing
        # said whether the web app was up
        argv = ["systemctl", "--user", "start", "wb-chat"]
        with mock.patch.object(chat, "ensure", return_value={"state": "started", "url": ""}) as ensured:
            cli._failed(argv, "Job failed.", stopped=True)
        ensured.assert_called_once_with(chat.port())
        self.assertEqual(self.mine("service command failed")[-1],
                         'service command failed cmd="systemctl --user start wb-chat" said="Job failed." own_server=started')
        with mock.patch.object(chat, "ensure", return_value={"state": "failed", "why": "OSError: address in use", "url": ""}):
            line = cli._failed(argv, "Job failed.", stopped=True)
        self.assertEqual(line, "--  web app service: systemctl --user start wb-chat failed: Job failed.")   # setup's line, as it was
        self.assertEqual(self.mine("service command failed")[-1],
                         'service command failed cmd="systemctl --user start wb-chat" said="Job failed." '
                         'own_server="didn\'t start" why="OSError: address in use"')
        with mock.patch.object(chat, "ensure") as ensured:                    # nothing was stopped: nothing to start
            cli._failed(argv, "Job failed.")
        ensured.assert_not_called()
        self.assertNotIn("own_server", self.mine("service command failed")[-1])

    def test_boot_off_says_the_manager_command_that_failed(self):
        with self.real()[1]:
            said = cli.boot_off()
        self.assertTrue(said.startswith("--  web app: no longer marked to start at boot, but the service manager said: "))
        self.assertEqual(self.mine("service command failed"), ['service command failed cmd="systemctl --user disable wb-chat" '
                                                               'said=SECRET_FROM_THE_MANAGER=[redacted]'])
        self.assertRegex(self.mine("boot off")[-1], r'^boot off by=terminal said="--  web app: no longer marked to start at boot, ')
        self.assertNotIn("hunter2", self.log())
        self.assertEqual(self.ran_log.read_text().splitlines(), ["systemctl --user disable wb-chat"])


class Restart(Console):
    def test_the_pages_detached_restart_says_its_outcome_in_the_log_by_who_asked_where_it_was_lost(self):
        port = self.port
        with mock.patch.object(chat, "restart", return_value=(True, chat.RESTARTED.format(bind=chat.BIND, port=port))):
            self.assertEqual(self.wb("--asked-by", "web:hermes", "server", "restart", "--delay", "0")[:2],
                             (0, f"restarted the web app on 127.0.0.1:{port}\n"))
            self.assertEqual(self.wb("server", "restart")[0], 0)              # typed at a terminal: by whom it was
        # the call the click detached is the asker's, in its record (it ran without WB_ACTOR and read
        # `by=terminal`, the review, 2026-12-06); the restart's own line is chat.restart's, at its
        # choke point, never a second one from here
        self.assertEqual(len(self.records("server restart --asked-by web:hermes --delay 0.0 by=web:hermes exit=0")), 1)
        self.assertEqual(len(self.records("server restart by=terminal exit=0")), 1)
        self.assertEqual(self.mine("restarted", "restart failed"), [])
        why = f"restarted systemd's wb-chat, but the web app didn't answer on port {port} within 10 s"
        with mock.patch.object(chat, "restart", return_value=(False, why)):
            code, out, err = self.wb("--asked-by", "web", "server", "restart", "--delay", "0")
        self.assertEqual((code, out, err), (1, "", f"wb: wb server restart: {why}\n"))
        rec = self.records("server restart --asked-by web --delay 0.0 by=web exit=1")
        self.assertEqual(len(rec), 1)
        self.assertIn(f'said="wb server restart: {why}"', rec[0])            # a failed one is in the log, where it was lost
        self.assertEqual(self.mine("restarted", "restart failed"), [])

    def test_a_restart_pressed_by_a_token_that_speaks_for_the_user_names_it_on_its_line_and_hands_it_on(self):
        with mock.patch.object(cli, "detach") as detached, mock.patch.object(chat, "restart_refused", return_value=None):
            got = self.press("web-restart", "restart", via="hermes")
        self.assertEqual((got["ok"], got["said"]), (True, cli.RESTART_SOON))
        argv = detached.call_args.args[0]
        self.assertEqual(argv[-4:], ["server", "restart", "--delay", "3"])
        self.assertEqual(argv[1:4], [str(cli.PKG_ROOT / "bin/wb"), "--asked-by", "web:hermes"])
        self.assertNotIn("WB_ACTOR", detached.call_args.kwargs["env"])        # in its words, never its environment
        self.assertEqual(self.mine("restart asked"), ["restart asked by=web:hermes in_s=3"])

    def test_restart_pressed_after_stop_is_refused_and_the_server_wb_started_stays_up(self):
        # the review (2026-12-06): Stop leaves wb's own server up for the page; Restart then stopped
        # it, ensure started none (the switch is off), and the page was gone with its Start
        fake = self.own_server()
        self.assertTrue(self.press("console-stop", "stop")["ok"])
        with mock.patch.object(cli, "detach") as detached:
            got = self.press("web-restart", "restart")
            self.assertEqual(got["ok"], False)
            self.assertIn(cli.RESTART_STOPPED, got["said"])
            detached.assert_not_called()
            # Stop pressed after the click: the detached call refuses too, and a typed one, in a terminal's words
            self.assertEqual(self.wb("--asked-by", "web", "server", "restart", "--delay", "0"),
                             (1, "", f"wb: wb server restart: {cli.RESTART_STOPPED}\n"))
            self.assertEqual(self.wb("server", "restart"), (1, "", f"wb: wb server restart: {chat.RESTART_OFF}\n"))
            self.assertIsNone(fake.poll())                                    # the server is alive
            self.assertEqual(store.read_json(chat.chat_dir() / "serve.pid", None)["pid"], fake.pid)
            self.assertFalse(chat.is_on())
            # beside a running unit too: chat.restart stops wb's own server first, whatever else runs
            with mock.patch.object(chat, "unit_active", return_value=True):
                self.assertEqual(self.press("web-restart", "restart")["ok"], False)
            detached.assert_not_called()
            # once Start is pressed, Restart is there again
            with mock.patch.object(chat, "ensure", return_value={"state": "up", "url": chat.url(self.port)}):
                self.assertTrue(self.press("console-start", "start")["ok"])
            self.assertTrue(self.press("web-restart", "restart")["ok"])
            self.assertEqual(detached.call_count, 1)
            self.assertIsNone(fake.poll())
            # a server the unit alone runs is the unit's to restart, stopped or not: it comes back
            self.assertTrue(self.press("console-stop", "stop")["ok"])
            store.write_json(chat.chat_dir() / "serve.pid", {"port": self.port})
            with mock.patch.object(chat, "unit_active", return_value=True):
                self.assertTrue(self.press("web-restart", "restart")["ok"])
            self.assertEqual(detached.call_count, 2)

    def test_a_refused_press_is_said_to_the_page_by_its_reason_and_what_to_do_never_by_the_commands_name(self):
        # the real page against a server run by hand (2026-12-07): under the bar it read "Restart the
        # web app: wb server restart: the web app on port 54885 was started by hand.", wb's command
        # where the reason goes and "restart it where it runs" cut off at the command in brackets
        hand = chat.HAND_RUN.format(port=self.port)
        with mock.patch.object(chat, "restart_refused", return_value=hand), mock.patch.object(cli, "detach") as detached:
            got = self.press("web-restart", "restart")
        detached.assert_not_called()
        self.assertEqual((got["ok"], got["said"]), (False, f"wb: wb server restart: {hand}"))  # wb's whole line, for the pane
        self.assertEqual(got["page"], f"Restart the web app wasn't changed: the web app on port {self.port} was started "
                                      "by hand: restart it where it runs.")
        # each verb's refusal the page can hear, as cli words it
        for key, said, page in (
                ("web-restart", f"wb: wb server restart: {cli.RESTART_STOPPED}", "the web app is stopped: Start it, then Restart"),
                ("console-update", f"wb: wb update: {cli.UPDATE_RUNS}", "an update is already running: the log says its steps"),
                ("web-boot", f"wb: wb server boot: {cli.BOOT_STOPPED}",
                 "the web app is stopped: Start it, then set Start at boot (its service is installed only while the web app is on)"),
                ("console-stop", "wb: wb server off: only the user stops their web app, never a token that speaks for them (hermes)",
                 "only the user stops their web app, never a token that speaks for them (hermes)"),
                # no verb's name ahead of it: said as it is, cut at its first command as any row's
                ("web-restart", f"wb: {chat.RESTART_OFF}", "the web app is off"),
                ("console-start", "wb: web chat left off: its server didn't start: no room", "web chat left off: its server didn't start: no room")):
            with self.subTest(said=said):
                self.assertEqual(settings.page_line(key, said), f"{settings.label_of(key)} wasn't changed: {page}.")
        # a row of another group keeps its line as it was: only the Console's are a server verb's
        self.assertEqual(settings.page_line("theme", "wb: wb server theme: no such theme"),
                         "Theme wasn't changed: wb server theme: no such theme.")

    def test_who_asked_goes_only_with_the_calls_a_click_detaches_and_never_makes_a_models_call_the_webs(self):
        self.assertEqual(self.wb("--asked-by", "web", "status"),
                         (1, "", "wb: --asked-by goes with the calls the web app's page detaches (wb server restart, "
                                 "wb server boot, wb update)\n"))
        for bad in ("terminal", "claude", "web:", "web:a b", "web:x/y"):
            with self.subTest(bad=bad):
                self.assertEqual(self.wb("--asked-by", bad, "server", "restart")[0], 2)   # a usage error, nothing run
        self.assertEqual(cli._ASKED, [])                                      # and none kept from one command to the next
        with mock.patch.object(cli, "_ASKED", ["web"]):
            self.assertEqual((cli._ran_by(), cli._asked()), ("web", ["--asked-by", "web"]))
            with mock.patch.dict(os.environ, WB_TASK="some-task"):            # an agent's shell stays an agent's
                self.assertEqual((cli._ran_by(), cli._asked()), ("agent", []))
            with mock.patch.dict(os.environ, WB_ACTOR="web:hermes"):          # the web's own child: its own mark
                self.assertEqual(cli._ran_by(), "web:hermes")
        self.assertEqual((cli._ran_by(), cli._asked()), ("terminal", []))     # somebody typed it: nothing handed on


class Update(Console):
    """wb update over a real origin and a clone the user owns (tests.test_workbench.Update's stand-in),
    read back from the operator's log."""

    def setUp(self):
        super().setUp()
        tmp = Path(self.tmp.name)
        self.origin, self.copy = tmp / "origin", tmp / "clone"
        self.git(tmp, "clone", "-q", str(self.repo), str(self.origin))
        self.git(tmp, "clone", "-q", str(self.origin), str(self.copy))
        self.news("new.txt")
        os.environ["CLAUDE_CONFIG_DIR"] = str(tmp / "cc")                     # not Claude Code's clone: the user's own
        os.environ.pop("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", None)
        self.calls = tmp / "claude-calls"
        (tmp / "fakebin" / "claude").write_text(f'#!/bin/sh\necho "$@" >> {self.calls}\n')
        (tmp / "fakebin" / "claude").chmod(0o755)
        patcher = mock.patch.object(cli, "PKG_ROOT", self.copy)
        patcher.start()
        self.addCleanup(patcher.stop)

    def git(self, d, *a) -> str:
        return subprocess.run(["git", "-C", str(d), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True,
                              capture_output=True, text=True).stdout

    def news(self, name: str) -> None:
        (self.origin / name).write_text("x")
        self.git(self.origin, "add", name)
        self.git(self.origin, "commit", "-qm", f"news: {name}")

    def test_an_update_says_each_step_and_its_outcome_in_the_log(self):
        before = self.git(self.copy, "rev-parse", "HEAD").strip()[:7]
        code, out, err = self.wb("update")
        self.assertEqual(code, 0, err)
        self.assertIn("updated clone ", out)
        after = self.git(self.copy, "rev-parse", "HEAD").strip()[:7]
        said = self.said("update")
        self.assertEqual(said[0], f"started by=terminal kind=clone version={cli.__version__}")
        self.assertEqual(said[1], "fetched: 1 new commit(s)")
        self.assertEqual(said[2], f"updated (1 commit(s)) kind=clone was={before} now={after}")
        self.assertRegex(said[-1], r"^done s=\d+\.\d$")
        self.assertNotIn("x\n", self.log())                                   # never a child's output
        # nothing new: said so, and done
        self.assertEqual(self.wb("update")[0], 0)
        again = self.said("update")[len(said):]
        self.assertEqual(again[:3], [f"started by=terminal kind=clone version={cli.__version__}", "fetched: nothing new",
                                     f"nothing new at={after}"])
        self.assertRegex(again[-1], r"^done s=\d+\.\d$")

    def test_at_verbose_each_child_is_its_command_with_its_exit_and_time_and_the_plan_says_what_it_decided_on(self):
        self.assertEqual(self.wb("update", "--check")[0], 0)
        self.assertFalse(any(b.startswith("V update ") for b in self.bodies()))   # at normal: none of them
        console.set_level("verbose", by="test")
        # no ssh command of the user's, in the environment or in a git config of this machine's
        plain = {k: v for k, v in os.environ.items() if k not in ("GIT_SSH_COMMAND", "GIT_SSH")}
        with mock.patch.dict(os.environ, {**plain, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}, clear=True):
            self.assertEqual(self.wb("update")[0], 0)
        steps = [b.removeprefix("V update ") for b in self.bodies() if b.startswith("V update ")]
        tip = self.git(self.origin, "rev-parse", "HEAD").strip()

        def at(pattern: str) -> int:
            hits = [i for i, x in enumerate(steps) if re.fullmatch(pattern, x)]
            self.assertEqual(len(hits), 1, (pattern, steps))
            return hits[0]
        git = re.escape(f"git -C {self.copy} ")
        # the update's one call to the network (the review, 2026-12-06: a fetch that hung or failed
        # was no line of its own): the remote by name, whose ssh command, its exit and time
        fetch = at(git + r"fetch -q -- <\d+ chars> exit=0 ms=\d+ remote=origin ssh=BatchMode")
        base = at(git + r"merge-base --is-ancestor HEAD @\{u\} exit=0 ms=\d+")
        plan = at(r"plan kind=clone behind=1 diverged=False on_local=False rebase=False skip=0 claude_steps=True "
                  r"steps=3 live=0 stop=False when_idle=False")
        merge = at(git + rf"merge -q --ff-only {tip} exit=0 ms=\d+")
        market = at(r"claude plugin marketplace update workbench exit=0 ms=\d+")
        plugin = at(r"claude plugin update workbench@workbench exit=0 ms=\d+")
        self.assertEqual([fetch, base, plan, merge, market, plugin], sorted([fetch, base, plan, merge, market, plugin]))
        # a fetch that does not answer: its line says it timed out, never the command line as an exception has it
        run = subprocess.run

        def hangs(argv, **kw):  # the fetch alone: every other child as it is
            if "fetch" in argv:
                raise subprocess.TimeoutExpired(argv, kw["timeout"])
            return run(argv, **kw)
        with mock.patch.object(cli, "FETCH_SECS", 0.2), mock.patch.dict(os.environ, GIT_SSH_COMMAND="ssh -o Whatever=1"), \
                mock.patch.object(cli.subprocess, "run", hangs):
            with self.assertRaises(gitops.GitError) as e:
                cli._fetch_origin()
        self.assertEqual(str(e.exception), "origin didn't answer in 0.2s")
        last = [b for b in self.bodies() if b.startswith("V update ")][-1]
        self.assertRegex(last, r"fetch -q -- <\d+ chars> failed=\"timed out after 0\.2 s \(git\)\" ms=\d+ remote=origin "
                               r"ssh=\"the user's\"$")

    def test_an_update_that_is_refused_or_whose_step_fails_says_why_in_the_log(self):
        (self.copy / "README.md").write_text("edited\n")
        code, out, err = self.wb("update")
        self.assertEqual(code, 1)
        self.assertIn("uncommitted changes", err)
        said = self.said("update")
        self.assertEqual(said[0].split()[0], "started")
        self.assertRegex(said[1], r'^failed by=terminal why=".*has uncommitted changes: commit or stash them, then wb update"$')
        self.assertEqual(len(said), 2)                                        # no step ran, and no "done"
        self.git(self.copy, "checkout", "-q", "README.md")
        # a step that fails: its command and what it said last, as text wb did not make
        (Path(self.tmp.name) / "fakebin" / "claude").write_text(
            "#!/bin/sh\necho first line >&2\necho \"marketplace unknown, password=hunter2\" >&2\nexit 7\n")
        code, out, err = self.wb("update")
        self.assertEqual(code, 1)
        said = self.said("update")[2:]
        self.assertEqual(said[1], "fetched: 1 new commit(s)")
        self.assertEqual(said[2], 'step failed cmd="claude plugin marketplace update workbench" exit=7 '
                                  'said="marketplace unknown, password=[redacted]"')
        self.assertTrue(said[3].startswith('failed by=terminal why="claude plugin marketplace update failed: '), said[3])
        self.assertNotIn("hunter2", self.log())
        self.assertFalse(any(x.startswith("done") for x in said))
        # a fetch that fails: git's call and git's answer apart, never a credential in the remote's URL
        self.git(self.copy, "remote", "set-url", "origin", str(Path(self.tmp.name) / "no-such-remote.git"))
        with self.assertRaises(gitops.GitError) as e:
            cli._fetch_origin()
        self.assertEqual(e.exception.argv, ["fetch", "-q", "--", "origin"])
        self.assertIn("no-such-remote.git", e.exception.err)
        said = "fatal: unable to access 'https://user:hunter2@example.invalid/wb.git/': Could not resolve host"
        with mock.patch.object(cli, "_fetch_origin", side_effect=gitops.GitError(said, argv=["fetch", "-q", "--", "origin"], err=said)):
            code, out, err = self.wb("update")
        self.assertEqual((code, out, err), (1, "", f"wb: couldn't check for an update: {said}\n"))   # the user's line, as it was
        self.assertEqual(self.said("update")[-1], 'failed by=terminal why="couldn\'t check for an update: git fetch -q -- '
                         "<6 chars>: fatal: unable to access 'https://[redacted]@example.invalid/wb.git/': Could not resolve host\"")
        self.assertNotIn("hunter2", self.log())

    def test_update_from_the_page_is_detached_answered_in_one_line_and_pulls_nothing_under_the_click(self):
        with mock.patch.object(cli, "detach") as detached:
            got = self.press("console-update", "update")
        self.assertEqual(got, {"ok": True, "said": cli.UPDATE_SOON})
        argv = detached.call_args.args[0]
        self.assertEqual(argv[-2:], ["update", "--when-idle"])
        self.assertEqual(argv[1:4], [str(self.copy / "bin/wb"), "--asked-by", "web"])   # who asked, handed on
        self.assertNotIn("WB_ACTOR", detached.call_args.kwargs["env"])        # the update it starts is no web child
        self.assertEqual((detached.call_args.kwargs["stdout"], detached.call_args.kwargs["stderr"]),
                         (subprocess.DEVNULL, subprocess.DEVNULL))            # never its output wholesale
        self.assertFalse((self.copy / "new.txt").exists())
        self.assertEqual(self.said("update"), [f"asked by=web kind=clone version={cli.__version__} flags=--when-idle"])
        self.assertEqual(self.changes(), [])
        # what it would refuse at once is said at the click, where someone hears it
        (self.copy / "README.md").write_text("edited\n")
        with mock.patch.object(cli, "detach") as detached:
            got = self.press("console-update", "update")
        self.assertEqual(got["ok"], False)
        self.assertIn("uncommitted changes", got["said"])
        detached.assert_not_called()
        self.git(self.copy, "checkout", "-q", "README.md")
        # the detached call itself (no WB_ACTOR) updates, and says its steps, by who asked: its lines
        # and its record read `by=terminal`, which nobody was at (the review, 2026-12-06)
        code, out, err = self.wb(*argv[2:])
        self.assertEqual(code, 0, err)
        self.assertTrue((self.copy / "new.txt").exists())
        self.assertIn(f"started by=web kind=clone version={cli.__version__} flags=--when-idle", self.said("update"))
        self.assertIn("fetched: 1 new commit(s)", self.said("update"))
        self.assertRegex(self.said("update")[-1], r"^done s=")
        self.assertEqual(len(self.records("update --asked-by web --when-idle by=web exit=0")), 1)
        self.assertFalse(any("by=terminal" in x for x in self.said("update")))

    def test_one_update_runs_at_a_time_a_second_press_or_a_typed_one_is_refused_while_it_does(self):
        # the review (2026-12-06): the click answers in a second and nothing shows for a minute, so
        # it is pressed again: two updates fetched, merged and ran the plugin steps side by side
        with store.locked(cli._update_lock(), blocking=False):                # an update that runs holds it
            with mock.patch.object(cli, "detach") as detached:
                got = self.press("console-update", "update")
                self.assertEqual(got["ok"], False)
                self.assertIn(cli.UPDATE_RUNS, got["said"])
                detached.assert_not_called()
                self.assertEqual(self.press("console-update", "check")["ok"], True)   # a look is no update
            self.assertEqual(self.wb("update"), (1, "", f"wb: wb update: {cli.UPDATE_RUNS}\n"))
            self.assertFalse((self.copy / "new.txt").exists())                # nothing was pulled beside it
            self.assertEqual(self.said("update")[-1], f'failed by=terminal why="wb update: {cli.UPDATE_RUNS}"')
        # the update that runs holds it itself, for as long as it runs; the page's click, which only
        # hands its update on, holds nothing
        held, real = [], cli._update

        def spy(a, web=False):
            held.append((web, cli._update_runs()))
            return real(a, web)
        with mock.patch.object(cli, "_update", spy), mock.patch.object(cli, "detach"):
            self.assertTrue(self.press("console-update", "update")["ok"])
            self.assertEqual(self.wb("update", "--check")[0], 0)
            self.assertEqual(self.wb("update")[0], 0)
        self.assertEqual(held, [(True, False), (False, False), (False, True)])
        self.assertFalse(cli._update_runs())                                  # let go at its end
        self.assertTrue((self.copy / "new.txt").exists())
        # the queued update's waiter waits for the tasks before it takes the lock: `wb update --stop`
        # typed meanwhile is the one that runs
        order = []
        with mock.patch.object(cli, "_idle_wait", lambda: order.append(("wait", cli._update_runs()))), \
                mock.patch.object(cli, "_update", lambda a, web=False: order.append(("update", cli._update_runs())) or False):
            self.assertEqual(self.wb("update", "--idle-wait")[0], 0)
        self.assertEqual(order, [("wait", False), ("update", True)])

    def test_the_pages_update_is_the_owners_alone_and_a_scheduled_runs_own_update_still_runs(self):
        with mock.patch.object(cli, "detach") as detached:
            got = self.press("console-update", "update", via="hermes")
            self.assertEqual(got["ok"], False)
            self.assertIn("wb update: only the user updates their Workbench, never a token that speaks for them (hermes)",
                          got["said"])
            for env, words in (({"WB_TASK": "t"}, "wb update: an agent's shell never updates the user's Workbench"),
                               ({"WB_HEADLESS": "t1"}, "a headless conversation (t1): nobody at the computer can say yes "
                                                       "for the user here, so Workbench updates only on their own word")):
                code, out, err = self.wb("update", "--when-idle", WB_ACTOR="web", **env)
                self.assertEqual((code, out), (1, ""))
                self.assertIn(words, err)
            detached.assert_not_called()
            self.assertFalse((self.copy / "new.txt").exists())
            self.assertEqual(self.press("console-update", "check", via="hermes")["ok"], True)   # a look is anyone's
        # only the page's press: a scheduled backlog's wb update is an expected caller (cli.in_service)
        code, out, err = self.wb("update", WB_SCHEDULE="nightly")
        self.assertEqual(code, 0, err)
        self.assertTrue((self.copy / "new.txt").exists())

    def test_check_from_the_page_asks_origin_changes_nothing_and_is_a_line_only_when_the_count_is_news(self):
        got = self.press("console-update", "check")
        self.assertEqual(got["ok"], True)
        self.assertTrue(got["said"].startswith("update available: 1 new commit(s)"), got)
        self.assertFalse((self.copy / "new.txt").exists())
        self.assertEqual(store.read_json(store.home() / "update.json", {})["behind"], 1)
        self.assertIn("1 new commit to install", settings._row("console-update")["text"])
        self.assertEqual(self.said("update"), ["checked: 1 new commit(s) by=web"])
        self.press("console-update", "check")                                 # the same answer: no second line
        self.assertEqual(len(self.said("update")), 1)
        self.assertEqual(self.changes(), [])
        self.news("more.txt")
        self.press("console-update", "check")
        self.assertEqual(self.said("update")[-1], "checked: 2 new commit(s) by=web was=1")

    def test_a_queued_update_says_so_and_its_waiter_says_what_it_waits_on_once(self):
        spawned = []

        def detach(argv, **kw):
            spawned.append(argv)
            return types.SimpleNamespace(pid=os.getpid())                     # alive, as the waiter would be
        with mock.patch.object(store, "all_tasks", lambda: [types.SimpleNamespace(name="t-up", spec={})]), \
                mock.patch.object(cli, "runner_alive", lambda t: True), mock.patch.object(cli, "detach", detach):
            self.assertIn("update queued: ", self.wb("update", "--when-idle")[1])
            self.assertEqual(self.said("update")[-1], f"queued: it runs once the running tasks finish tasks=1 waiter={os.getpid()}")
            self.assertEqual(spawned[-1][-2:], ["update", "--idle-wait"])     # typed: nobody's name handed on
            self.assertNotIn("--asked-by", spawned[-1])
            self.assertIn("update queued already", self.wb("update", "--when-idle")[1])
            self.assertTrue(self.said("update")[-1].startswith("queued already: "))
            self.assertFalse(any(x.startswith("done") for x in self.said("update")))
        # a page's update that queues hands its asker on to the waiter, which updates as the page's
        (store.home() / cli.UPDATE_IDLE).unlink()
        with mock.patch.object(store, "all_tasks", lambda: [types.SimpleNamespace(name="t-up", spec={})]), \
                mock.patch.object(cli, "runner_alive", lambda t: True), mock.patch.object(cli, "detach", detach):
            self.assertIn("update queued: ", self.wb("--asked-by", "web:hermes", "update", "--when-idle")[1])
        self.assertEqual(spawned[-1][-4:], ["--asked-by", "web:hermes", "update", "--idle-wait"])
        # the waiter: a line when the count it waits on changes, never one a look
        alive = iter([True, True, True, False])
        with mock.patch.object(store, "all_tasks", lambda: [types.SimpleNamespace(name="t-up", spec={})]), \
                mock.patch.object(cli, "runner_alive", lambda t: next(alive)), mock.patch.object(cli.time, "sleep"):
            cli._idle_wait()
        self.assertEqual([x for x in self.said("update") if x.startswith("waiting")], ["waiting for the running tasks tasks=1"])
