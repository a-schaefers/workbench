"""Every view of the web app live (live.py; the owner, 2026-12-04: "nobody should ever have to
manually hit refresh, for any reason, whatsoever"): a file a `wb` command writes is news for the
views that show it (live.topics), the stream says it as `event: changed` {topics}, and a
reconnect starts with the whole state again. A real `wb chat serve` on a temp WB_HOME."""
import http.client
import json
import socket
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # run as a script too

from workbench import chat, live, routes, store, studio  # noqa: E402
from tests import test_chat_admin  # noqa: E402
from tests.test_workbench import ROOT, Base, run_wb  # noqa: E402


class Topics(Base):
    def test_each_file_a_wb_command_writes_is_news_for_the_views_that_show_it(self):
        table = live.sources()
        home = store.home()
        said = lambda *paths: live.topics(paths, table)  # noqa: E731
        everything = set(live.VIEWS) | {live.STATE}
        self.assertEqual(said(routes.path()), everything)                                   # wb route
        self.assertEqual(said(chat.config_path()), everything)                              # wb chat theme
        self.assertEqual(said(chat.agents_path()), everything)                              # a token made
        self.assertEqual(said(studio.page_path()), {"settings", "studio"})                  # wb studio page
        self.assertEqual(said(studio.notes_path()), {"settings", "studio"})                 # wb notes add
        self.assertEqual(said(home / "results.jsonl"), {"stats", live.STATE})               # wb accept
        self.assertEqual(said(home / "splash.json"), {"settings"})                          # wb splash
        self.assertEqual(said(home / "service-models.json"), {"settings", "studio"})        # wb services refresh
        self.assertEqual(said(home / "runs" / "night" / "status.json"), {"settings", live.STATE})  # a run's phase
        self.assertEqual(said(home / "runs"), {"settings", live.STATE})                     # the first run's
        self.assertEqual(said(chat.chat_dir() / "messages.jsonl"), {"connect"})             # a token's latest
        # what changes all day and no view shows wakes nothing: a lease, a heartbeat, an atomic
        # write's temporary name (its rename is the news), a lock
        self.assertEqual(said(home / "gpu.json", home / "notify.jsonl", home / ".routes.json.1.tmp",
                              routes.path().parent / ".routes.json.77.tmp", home / "locks" / "studio.lock"), set())
        # a watched directory itself (gone, or the watch's queue overflowed): all it could say
        self.assertEqual(said(home / "studio"), {"settings", "studio"})


class Polled(Base):
    def test_without_inotify_a_views_file_is_counted_by_looking_as_on_macos(self):
        from workbench import watch
        saved = watch._libc
        watch._libc = False                                   # macOS: no inotify, the hub looks
        self.addCleanup(setattr, watch, "_libc", saved)
        hub = chat.Hub()
        self.addCleanup(hub.close)
        time.sleep(1.5)                                       # its first look
        before = dict(hub.revs)
        run_wb("notes", "add", "Looked for, not told")        # $WB_HOME/notes.md
        deadline = time.time() + 10
        while hub.revs["studio"] == before["studio"] and time.time() < deadline:
            time.sleep(0.1)
        self.assertGreater(hub.revs["studio"], before["studio"])
        self.assertEqual(hub.revs["connect"], before["connect"])  # nothing Connect shows


class Stream(Base):
    def setUp(self):
        super().setUp()
        self.port = test_chat_admin.free_port()
        self.server = subprocess.Popen([sys.executable, str(ROOT / "bin" / "wb"), "chat", "serve", "--port", str(self.port)],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop)
        deadline = time.time() + 20
        while not chat.running(self.port):
            self.assertIsNone(self.server.poll())
            self.assertLess(time.time(), deadline, "the server never answered")
            time.sleep(0.1)
        self.user = chat.token()

    def stop(self):
        self.server.terminate()
        try:
            self.server.wait(10)
        except subprocess.TimeoutExpired:
            self.server.kill()
            self.server.wait()

    def open_stream(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        c.request("GET", "/api/stream", headers={"Host": f"localhost:{self.port}", "Authorization": f"Bearer {self.user}"})
        r = c.getresponse()
        self.assertEqual(r.status, 200)
        self.addCleanup(c.close)
        first = self.event(r)
        self.assertEqual(first[0], "state")
        return r, first[1]

    def event(self, r, until: float = 20.0) -> tuple[str, dict]:
        """The stream's next event (a ping, the blank nudge skipped): (name, data)."""
        deadline = time.monotonic() + until
        name, data = "message", ""
        while time.monotonic() < deadline:
            line = r.fp.readline().decode()
            if not line:
                raise AssertionError("the stream ended")
            line = line.rstrip("\n")
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                data += line[5:].strip()
            elif not line and data:
                return name, json.loads(data)
        raise AssertionError("no event in time")

    def hears(self, r, want: set[str]) -> set[str]:
        """The topics of the `changed` events up to the first that, with those before it, names
        each of ``want`` (state patches skipped): a write's files may come in more than one wake."""
        got: set[str] = set()
        deadline = time.monotonic() + 20
        while not want <= got:
            if time.monotonic() > deadline:
                raise AssertionError(f"heard {sorted(got)}, not {sorted(want)}")
            name, data = self.event(r, deadline - time.monotonic())
            if name == "changed":
                got |= set(data["topics"])
        return got

    def test_a_note_and_a_role_change_by_wb_are_said_on_the_open_stream_as_their_views(self):
        r, _ = self.open_stream()
        time.sleep(0.5)  # the hub's watches in place (it started with the server)
        run_wb("notes", "add", "Keep the commits small")             # studio/notes.json
        self.assertEqual(self.hears(r, {"studio"}), {"settings", "studio"})
        run_wb("route", "cap", "7.25")                               # routes.json: every view may show it
        self.hears(r, {"settings", "studio", "stats", "connect"})
        # a task accepted: Stats alone, on a stream opened once the rest was said
        time.sleep(0.5)
        r2, _ = self.open_stream()
        store.append_jsonl(store.home() / "results.jsonl", {"ts": store.now(), "outcome": "accepted"})
        self.assertEqual(self.hears(r2, {"stats"}), {"stats"})

    def test_a_directory_made_after_the_server_started_is_watched_and_news_at_once(self):
        # $WB_HOME/studio is made by the first `wb studio learn` (or a look), often after the
        # server: a watch on a directory that wasn't there would never hear of it
        self.assertFalse((store.home() / "studio").exists())
        r, _ = self.open_stream()
        time.sleep(0.5)
        run_wb("studio", "learn", "Krita exports PNG at 300 dpi")    # makes studio/, writes notes.json
        self.hears(r, {"studio"})
        run_wb("studio", "learn", "Blender renders with Cycles here")  # in the directory, watched now
        self.hears(r, {"studio"})

    def test_a_reconnect_starts_with_the_whole_state_and_never_an_old_change(self):
        # what changed while the line was down is in the reconnect's first event, the whole state
        # (the page then reads the view on screen again: app.ts's liveView), never a `changed`
        # it missed
        r, first = self.open_stream()
        self.assertEqual(first.get("theme"), chat.theme())
        r.close()
        cfg = store.read_json(chat.config_path(), {}) or {}
        store.write_json(chat.config_path(), {**cfg, "theme": "claude-light"})
        time.sleep(0.5)
        r2, again = self.open_stream()
        self.assertEqual(again["theme"], "claude-light")
        self.assertIn("messages", again)                               # whole, not a patch
        run_wb("notes", "add", "After the reconnect")
        self.assertEqual(self.hears(r2, {"studio"}), {"settings", "studio"})  # only what came after it

    def test_an_agents_stream_hears_no_views(self):
        agent = chat.agent_add("helper")
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)  # quiet this long: nothing came
        self.addCleanup(c.close)
        c.request("GET", "/api/stream", headers={"Host": f"localhost:{self.port}", "Authorization": f"Bearer {agent}"})
        r = c.getresponse()
        self.assertEqual(self.event(r)[0], "state")
        time.sleep(0.5)
        run_wb("notes", "add", "Not for agents")
        run_wb("route", "cap", "3")
        try:
            while True:
                line = r.fp.readline()
                if not line:
                    break
                self.assertNotIn(b"event: changed", line)
        except (socket.timeout, TimeoutError):
            pass


if __name__ == "__main__":
    import unittest
    unittest.main()
