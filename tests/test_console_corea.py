"""What store.py, models.py, hardware.py, router.py, roster.py, tuning.py and routes.py tell the
operator's log (console.py, the design of 2026-12-06: the owner asked for two log levels, normal
and verbose, neither of which logs what should not be logged): each choke point's line at its
level, each leak fixed on the way, and no secret or private text in any of them."""
import base64
import http.client
import io
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from workbench import console, hardware, models, optimize, roster, router, routes, runner, store, tuning
from tests import test_console as tc  # the module: its Log base and its canaries, never its tests

KEY = tc.PROVIDER_KEY          # a provider key, by shape
PRIVATE = tc.PROMPT            # the user's text: it has no shape, so it must never be passed
UPSTREAM = "CANARY-UPSTREAM your account acct_canaryWord is out of credit"  # a provider's answer's line


class Watch:
    """models.Watcher for a wait a test ends: ``turn`` runs at each wait, in place of the sleep.
    A wait that outlives it fails the test instead of hanging it."""

    def __init__(self, turn, turns: int = 3):
        self.turn, self.left = turn, turns

    def __call__(self, *paths):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def wait(self, timeout=None):
        if self.left <= 0:
            raise AssertionError("still waiting: the turn did not end the wait")
        self.left -= 1
        self.turn()


class Lines(tc.Log):
    def setUp(self):
        super().setUp()
        store._TOLD.clear()  # what this process last told the log: each test starts untold
        self.addCleanup(store._TOLD.clear)

    def normal(self, src: str) -> list[str]:
        """The normal lines of ``src``, each without its stamp, pid and source."""
        return [b[len(f"N {src} "):] for b in self.bodies() if b.startswith(f"N {src} ")]

    def detail(self, src: str) -> list[str]:
        return [b[len(f"V {src} "):] for b in self.bodies() if b.startswith(f"V {src} ")]

    def clean(self) -> None:
        text = self.text()
        for canary in (*tc.CANARIES, "CANARY-UPSTREAM", "acct_canaryWord"):
            self.assertNotIn(canary, text)

    def task(self, name: str = "t-log", **spec) -> store.Task:
        t = store.Task(name)
        store.write_json(t.dir / "task.json", {"repo": str(self.repo), "created_at": store.now(), **spec})
        return t

    def real_models(self) -> None:
        """Off the fake models (Base's WB_FAKE_MODELS), so the load, unload and probe paths run:
        each test stubs what would reach a server."""
        os.environ.pop("WB_FAKE_MODELS")

    def model(self, mid: str = "ollama/coder", engine: str = "ollama", **more) -> models.Model:
        pid, _, name = mid.partition("/")
        return models.Model(id=mid, provider=pid, name=name, base_url="http://127.0.0.1:9/v1", engine=engine,
                            label=name, **more)

    def holder(self, lock: bool = False) -> subprocess.Popen:
        """Another live process, as a lease's holder is one (gpu.json's entries are by pid); with
        ``lock`` it holds gpu.lock shared, as a task that has the GPU does. Up once it says so."""
        code = ("import fcntl, os, sys\n"
                "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o644) if len(sys.argv) > 1 else None\n"
                "fd is None or fcntl.flock(fd, fcntl.LOCK_SH)\n"
                "print('held', flush=True)\nsys.stdin.read()")
        models.lease_dir().mkdir(parents=True, exist_ok=True)
        p = subprocess.Popen([sys.executable, "-c", code, *([str(models.lease_dir() / "gpu.lock")] if lock else [])],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.wait)
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.stdin.close)
        self.assertEqual(p.stdout.readline(), "held\n")
        return p

    def holds(self, **entries) -> None:
        """gpu.json with these holders beside whoever is there: pid → its entry."""
        path = models.lease_dir() / "gpu.json"
        store.write_json(path, {**(store.read_json(path, {}) or {}), **{str(k).lstrip("p"): v for k, v in entries.items()}})


class Store(Lines):
    def test_a_phase_transition_is_one_normal_line_with_task_from_and_to_and_never_the_status_text(self):
        # the design's one place for every state change of a task (2026-12-06): Task.set_status
        t = self.task()
        t.set_status(phase="queued", last=PRIVATE)
        t.set_status(last=tc.MESSAGE)                       # the runner's status line: no transition
        t.set_status(phase="running", round=2, last=PRIVATE)
        self.assertIsNone(t.set_status_if(lambda st: st["phase"] == "review", phase="accepted"))
        self.assertEqual(t.set_status_if(lambda st: st["phase"] == "running", phase="stuck", last=PRIVATE)["phase"], "stuck")
        self.assertEqual(self.normal("store"), ["task phase task=t-log from=none to=queued",
                                                "task phase task=t-log from=queued to=running round=2",
                                                "task phase task=t-log from=running to=stuck round=2"])
        self.assertEqual(t.status["last"], PRIVATE)         # the status keeps its text; the log has none of it
        self.clean()

    def test_a_notice_is_logged_by_its_kind_and_task_and_never_its_text(self):
        t = self.task()
        row = t.notify("review", f"task t-log: {PRIVATE}", round=1)
        self.assertEqual(row["text"], f"task t-log: {PRIVATE}")
        self.assertEqual(self.normal("store"), ["notice task=t-log kind=review"])
        self.assertIsNone(self.task("t-bench", bench=True).notify("review", PRIVATE))  # a replay wakes no one
        self.assertEqual(len(self.normal("store")), 1)
        self.clean()

    def test_a_config_write_says_which_file_and_what_and_never_its_content(self):
        path = Path(self.tmp.name) / "conf" / "commands.json"
        path.parent.mkdir()
        path.write_text(json.dumps({"start": f"server --api-key {KEY}"}))
        read = lambda: json.loads(path.read_text())  # noqa: E731
        with store.edit_config(path, read, change=f"set apiKey to {KEY}: {tc.NOTE}", what="ollama/coder: stop set") as data:
            data["stop"] = f"stop --token {tc.AGENT_TOKEN}"
        self.assertEqual(json.loads(path.read_text())["stop"], f"stop --token {tc.AGENT_TOKEN}")
        self.assertEqual(self.normal("store"), [f'config written file={console.where(path)} what="ollama/coder: stop set"'])
        with self.assertRaises(KeyError):                   # the body's own failure is its caller's to say
            with store.edit_config(path, read):
                raise KeyError(PRIVATE)
        self.assertEqual(len(self.normal("store")), 1)
        with self.assertRaisesRegex(RuntimeError, "changed while wb was editing it"):
            with store.edit_config(path, read, what="x: y set"):
                path.write_text(json.dumps({"by": "another writer, and longer"}))
        self.assertEqual(self.normal("store")[1], f'config not written file={console.where(path)} what="x: y set" '
                                                  'why="it changed while wb was editing it"')
        self.clean()

    def test_an_approval_taken_is_logged_by_its_file_name_and_never_what_it_approves(self):
        ok = store.home() / "route-ok.json"
        self.assertIsNone(store.take_approval("route-ok.json", 120))   # none given: the caller's refusal says so
        self.assertEqual(self.normal("store"), [])
        store.write_json(ok, {"at": time.time(), "argv": ["route", PRIVATE], "change": tc.NOTE})
        self.assertEqual(store.take_approval("route-ok.json", 120)["change"], tc.NOTE)
        store.write_json(ok, {"at": time.time() - 500, "argv": [PRIVATE]})
        self.assertIsNone(store.take_approval("route-ok.json", 120))
        self.assertEqual(self.normal("store"), ["approval taken name=route-ok.json within=120s",
                                                'approval taken, and too old or malformed name=route-ok.json within=120s'])
        self.verbose()
        self.assertIsNone(store.take_approval("route-ok.json", 120))
        self.assertTrue(self.detail("store")[-1].startswith("no approval to take name=route-ok.json"))
        self.clean()

    def test_a_damaged_task_json_is_said_once_however_many_readers_meet_it(self):
        spec = self.task().spec
        for _ in range(3):
            with self.assertRaises(store.Damaged):
                spec["model"]
        self.assertEqual(self.normal("store"), ["task.json is damaged: a key is missing task=t-log key=model"])

    def test_archived_tasks_are_named_and_one_that_cannot_move_is_said(self):
        old = self.task("t-old")
        old.set_status(phase="accepted")
        st = old.status
        store.write_json(old.dir / "status.json", {**st, "updated_at": time.time() - 40 * 86400})
        self.assertEqual(store.archive(), ["t-old"])
        self.assertIn("tasks archived tasks=1 names=t-old older_than=30d", self.normal("store"))
        stuck = self.task("t-stuck")
        store.write_json(stuck.dir / "status.json", {"phase": "discarded", "updated_at": 1.0})
        with mock.patch.object(store.os, "rename", side_effect=PermissionError(13, "Permission denied")):
            self.assertEqual(store.archive(), [])
        self.assertEqual(self.normal("store")[-1],
                         'task not archived task=t-stuck err="PermissionError: [Errno 13] Permission denied"')

    def test_news_tells_a_change_and_counts_what_it_left_unsaid(self):
        # a loop that polls says a line when what it sees changes, never every pass (the design)
        self.assertEqual(store.news("probe", 200), 0)
        self.assertIsNone(store.news("probe", 200))
        self.assertIsNone(store.news("probe", 200))
        self.assertEqual(store.news("probe", 500), 0)        # a change is news at once
        self.assertIsNone(store.news("probe", 500))
        with mock.patch.object(store, "_tick", lambda: time.monotonic() + store.TOLD_SECS + 1):
            self.assertEqual(store.news("probe", 500), 1)    # the same, said again after a while: one left unsaid
        self.assertEqual(store.news(["unhashable"], 1), 0)   # never raises: news each time
        os.environ["WB_HOME"] = str(Path(self.tmp.name) / "another-state")
        self.assertEqual(store.news("probe", 500), 0)        # another state directory's log starts untold

    def test_a_notice_whose_owed_message_note_fails_is_said_with_the_error_and_never_the_notices_text(self):
        # swallowed until the log (2026-12-06): the notice went out without the line that says a
        # web chat message waits on this work
        from workbench import chat
        t = self.task(chat=["m-1"])
        with mock.patch.object(chat, "owed_note", side_effect=ValueError(f"bad row {tc.LONG_RUN}")):
            row = t.notify("review", f"task t-log: {PRIVATE}")
        self.assertEqual(row["text"], f"task t-log: {PRIVATE}")   # the notice itself, as before
        self.assertEqual(self.normal("store"), [
            'notice without its owed-message note task=t-log kind=review err="ValueError: bad row [redacted]"',
            "notice task=t-log kind=review"])
        self.clean()

    def test_an_approval_that_is_malformed_or_cannot_be_read_is_said_so_by_its_name(self):
        ok = store.home() / "route-ok.json"
        store.write_json(ok, {"at": "soon", "change": tc.NOTE})
        self.assertIsNone(store.take_approval("route-ok.json", 120))
        store.write_json(ok, {"at": time.time(), "change": tc.NOTE})
        read = store.read_json

        def unreadable(path, *a, **k):
            if Path(path).name.startswith(".route-ok.json."):   # the claim, renamed out of the way
                raise PermissionError(13, "Permission denied", str(path))
            return read(path, *a, **k)
        with mock.patch.object(store, "read_json", unreadable):
            self.assertIsNone(store.take_approval("route-ok.json", 120))
        self.assertFalse(ok.exists())                        # spent all the same
        got = self.normal("store")
        self.assertEqual(got[0], "approval taken, and malformed name=route-ok.json")
        self.assertRegex(got[1], r'^approval taken, and unreadable name=route-ok\.json '
                                 r'err="PermissionError: \[Errno 13\] Permission denied: \S+\.route-ok\.json\.\d+"$')
        self.assertEqual(len(got), 2)
        self.clean()

    def test_a_config_write_that_fails_is_said_with_why_and_never_the_change(self):
        path = Path(self.tmp.name) / "conf" / "commands.json"
        path.parent.mkdir()
        path.write_text("{}")
        read = lambda: json.loads(path.read_text())  # noqa: E731
        change = f"set apiKey to {KEY}: {tc.NOTE}"

        def edit(**kw):
            with store.edit_config(path, read, change=change, **kw) as data:
                data["y"] = 1
        # the disk's own words pass as foreign text: a path or a quota's message can quote anything
        with mock.patch.object(store, "write_through", side_effect=OSError(f"quota exceeded for {tc.LONG_RUN}")), \
                self.assertRaises(OSError):
            edit(what="x: y set")
        with mock.patch.object(store, "write_through", side_effect=OSError(28, "No space left on device")), \
                self.assertRaises(OSError):
            edit()
        # a link into a read-only store (Nix's): writable_target's refusal quotes the change
        with mock.patch.object(store.os, "access", return_value=False), \
                self.assertRaisesRegex(RuntimeError, "isn't writable.*make this change in its source by hand"):
            edit(what="x: y set")
        self.assertEqual(path.read_text(), "{}")
        where = console.where(path)
        self.assertEqual(self.normal("store"), [
            f'config not written file={where} what="x: y set" why="OSError: quota exceeded for [redacted]"',
            f'config not written file={where} why="OSError: [Errno 28] No space left on device"',
            f'config not written file={where} what="x: y set" why="its target isn\'t writable"'])
        self.clean()

    def test_the_archive_slimmed_is_one_line_of_what_was_freed_and_a_file_that_stays_a_verbose_one(self):
        old = store.archive_dir() / "t-old"
        (old / "rounds" / "1").mkdir(parents=True)
        store.write_json(old / "status.json", {"phase": "accepted", "updated_at": time.time() - 200 * 86400})
        (old / "runner.log").write_text("x" * 1000)
        (old / "rounds" / "1" / "tests.txt").write_text(PRIVATE)
        self.verbose()
        with mock.patch.object(Path, "unlink", side_effect=PermissionError(13, "Permission denied")):
            self.assertEqual(store.slim_archive(), 0)        # nothing went: nothing counted, no line of bytes freed
        self.assertEqual([d for d in self.detail("store") if d.startswith("archived file")],
                         ['archived file not removed task=t-old err="PermissionError: [Errno 13] Permission denied"'] * 2)
        self.assertEqual(self.normal("store"), [])
        self.assertEqual(store.slim_archive(), 1000 + len(PRIVATE))
        self.assertEqual(self.normal("store"), [f"archive slimmed bytes={1000 + len(PRIVATE)} older_than={store.SLIM_DAYS}d"])
        self.assertEqual(store.slim_archive(), 0)            # nothing left: nothing said
        self.assertEqual(len(self.normal("store")), 1)
        self.clean()

    def test_results_parsed_again_is_a_verbose_line_with_the_count_and_never_a_row(self):
        store.append_jsonl(store.home() / "results.jsonl", {"task": "t-1", "summary": PRIVATE})
        store.append_jsonl(store.home() / "results.jsonl", {"task": "t-2", "trial": True})
        store._results_seen.clear()
        self.verbose()
        self.assertEqual(len(store.results()), 1)
        self.assertEqual(len(store.results(trials=True)), 2)   # the same file: not parsed again
        got = [d for d in self.detail("store") if d.startswith("results.jsonl")]
        self.assertEqual(len(got), 1, got)
        self.assertRegex(got[0], r"^results\.jsonl read rows=2 ms=\d+$")
        self.clean()

    def test_a_dead_servers_heartbeat_removed_is_a_verbose_line(self):
        beat = store.beat_path(424242)
        beat.parent.mkdir(parents=True, exist_ok=True)
        store.write_json(beat, {"tool": "opencode", "pid": 424242, "ts": time.time(), "sessions": {"ses_x": {"dir": PRIVATE}}})
        self.verbose()
        with mock.patch.object(models, "_alive", return_value=False):
            self.assertEqual(store.heartbeats(), [])
        self.assertFalse(beat.exists())
        self.assertIn("driver beat removed: its server exited pid=424242", self.detail("store"))
        self.clean()

    def test_a_headless_lookup_that_fails_is_a_verbose_line_and_still_fails_closed(self):
        from workbench import headless
        index = store.home() / "chat" / "headless" / "index.json"
        index.parent.mkdir(parents=True)
        store.write_json(index, {"ses_x": {"thread": "th-1"}})
        for k in ("WB_HEADLESS", "WB_SCHEDULE"):
            os.environ.pop(k, None)
        os.environ["CLAUDE_CODE_SESSION_ID"] = "ses_x"
        self.verbose()
        with mock.patch.object(headless, "caller_thread", side_effect=RuntimeError(f"index {tc.LONG_RUN}")):
            self.assertEqual(store.unattended(), "a headless conversation (th-1)")
        self.assertIn('headless lookup failed: read from its index err="RuntimeError: index [redacted]"', self.detail("store"))
        self.clean()

    def test_stores_own_children_are_verbose_lines_by_their_exit_and_never_their_output(self):
        # where /proc says nothing (macOS): sysctl for the boot, ps for a parent
        real = Path.read_text

        def no_proc(path, *a, **k):
            if str(path) == "/proc/sys/kernel/random/boot_id" or str(path) == "/proc/4242/stat":
                raise FileNotFoundError(2, "No such file or directory")
            return real(path, *a, **k)
        ran = subprocess.CompletedProcess([], 0, stdout=f"{{ sec = 1732000000, usec = 1 }} {PRIVATE}\n", stderr="")
        late = subprocess.TimeoutExpired(["ps", "-o", "ppid=", "-p", PRIVATE], 5)
        was = list(store._BOOT)
        store._BOOT.clear()
        self.addCleanup(lambda: (store._BOOT.clear(), store._BOOT.extend(was)))
        self.verbose()
        with mock.patch.object(Path, "read_text", no_proc), mock.patch.object(subprocess, "run", return_value=ran):
            self.assertEqual(store.boot_id(), "1732000000")
        with mock.patch.object(Path, "read_text", no_proc), mock.patch.object(subprocess, "run", side_effect=late), \
                mock.patch.object(store.os, "getpid", return_value=4242):
            self.assertEqual(store._lineage(), [4242])
        got = self.detail("store")
        self.assertRegex(got[-2], r"^\S*sysctl -n kern\.boottime exit=0 ms=\d+$")
        self.assertRegex(got[-1], r'^ps -o ppid= -p 4242 ms=\d+ err="timed out after 5 s \(ps\)"$')
        self.clean()


class Models(Lines):
    def test_a_providers_health_is_logged_when_its_state_changes_and_never_its_answer(self):
        # the keyhole calls note_api at every answer: a 2xx's ok, each 429 of a rate limit
        models.note_api("deepinfra", "ok")
        self.assertEqual(self.normal("models"), [])
        models.note_api("deepinfra", "no_credit", f"402 {UPSTREAM} {KEY}")
        models.note_api("deepinfra", "no_credit", f"402 {UPSTREAM}")           # the same state: unsaid
        models.note_api("deepinfra", "rate_limited", UPSTREAM, until=time.time() + 30)
        models.note_api("deepinfra", "ok")
        models.note_api("deepinfra", "ok")
        got = self.normal("models")
        self.assertEqual(got[0], f"provider health provider=deepinfra state=no_credit was=ok http=402 held={models.CREDIT_RECHECK_SECS}s")
        self.assertRegex(got[1], r"^provider health provider=deepinfra state=rate_limited was=no_credit held=(29|30)s$")
        self.assertEqual(got[2:], ["provider health provider=deepinfra state=ok was=rate_limited"])
        self.clean()

    def test_the_turn_to_ask_an_out_of_credit_provider_again_is_logged(self):
        models.note_api("zen", "no_credit", "402", until=time.time() - 1)
        self.assertEqual(models.credit_recheck("zen", "t-ask"), (None, True))
        self.assertTrue(models.credit_ask("zen", "t-resume"))
        self.assertEqual(self.normal("models")[1:], [
            f"out-of-credit provider asked again provider=zen task=t-ask others_wait={models.CREDIT_RECHECK_SECS}s",
            f"out-of-credit provider asked again: the user's resume provider=zen task=t-resume others_wait={models.CREDIT_RECHECK_SECS}s"])

    def loading(self, m, post=None):
        """make_resident's way to its load, with nothing that reaches a server."""
        self.real_models()
        stack = [mock.patch.object(models, "status", lambda *a, **k: {"available": True, "resident": False, "why": "pulled"}),
                 mock.patch.object(models, "free_gpu"), mock.patch.object(models, "_room_beside", return_value=False),
                 mock.patch.object(models, "_placement"), mock.patch.object(models, "_lmstudio_rows", return_value=None),
                 mock.patch.object(models, "_post", post or mock.Mock())]
        for p in stack:
            p.start()
            self.addCleanup(p.stop)

    def test_a_load_is_logged_as_it_is_said_and_when_it_ends_and_the_callback_keeps_its_words(self):
        m, said = self.model(), []
        self.loading(m)
        with mock.patch.object(models.time, "time", mock.Mock(side_effect=[100.0, 112.5])):
            self.assertEqual(models.make_resident(m, say=said.append, keep={"ollama/other"}), 12.5)
        self.assertEqual(said, ["loading coder into ollama"])   # the callback's bytes, as before
        self.assertEqual(self.normal("models"), ["loading coder into ollama",
                                                 "loaded model=ollama/coder engine=ollama s=12.5 beside=1"])
        models.free_gpu.assert_called_once()
        self.assertIs(models.free_gpu.call_args.kwargs["say"], models.free_gpu.call_args.kwargs["warn"])  # warn defaults to say
        self.assertEqual(models._raw(models.free_gpu.call_args.kwargs["say"]), said.append)

    def test_a_load_that_fails_is_logged_with_why_less_any_secret(self):
        m = self.model()
        self.loading(m, post=mock.Mock(side_effect=RuntimeError(f"http://127.0.0.1:9 answered HTTP 500: bad key {KEY}")))
        with self.assertRaisesRegex(RuntimeError, "answered HTTP 500"):
            models.make_resident(m, say=lambda msg: None)
        self.assertEqual(self.normal("models")[-1], "load failed model=ollama/coder engine=ollama "
                         'err="RuntimeError: http://127.0.0.1:9 answered HTTP 500: bad key [redacted]"')
        self.clean()

    def test_a_start_command_that_fails_is_never_quoted_whole(self):
        # the leak the map named (models.py's start failure, 2026-12-06): the user's command went
        # whole into the error, so into status `last`, the failed notice and runner.log
        m = self.model("srv/coder", engine="server", start=f"HF_TOKEN={tc.GITHUB_TOKEN} llama-server --api-key {KEY} -m /models/coder.gguf")
        self.loading(m)
        self.verbose()

        class Exited:
            pid, returncode = 4242, 3

            def poll(self):
                return 3
        with mock.patch.object(models.subprocess, "Popen", lambda *a, **k: Exited()), \
                mock.patch.object(models, "START_GRACE", 0), self.assertRaises(RuntimeError) as failed:
            models.make_resident(m, say=lambda msg: None)
        said = str(failed.exception)
        self.assertEqual(said, "srv/coder's start command exited 3 and nothing answers; run it by hand to see why: "
                               "HF_TOKEN=<35 chars> llama-server --api-key <34 chars> -m /models/coder.gguf")
        self.assertEqual(self.normal("models")[0], "starting srv/coder")
        self.assertTrue(self.normal("models")[-1].startswith("load failed model=srv/coder engine=server err="))
        self.assertIn("start command model=srv/coder cmd=\"HF_TOKEN=<35 chars> llama-server --api-key <34 chars> "
                      "-m /models/coder.gguf\" pid=4242", self.detail("models"))
        self.clean()

    def freeing(self, other):
        self.real_models()
        stack = [mock.patch.object(models, "discover", lambda: {other.id: other}),
                 mock.patch.object(models, "status", lambda *a, **k: {"available": True, "resident": True, "why": "running"}),
                 mock.patch.object(models, "_server_idle", return_value=True),
                 mock.patch.object(models, "_vram_used", return_value=None),
                 mock.patch.object(models, "_lmstudio_rows", return_value=None)]
        for p in stack:
            p.start()
            self.addCleanup(p.stop)

    def test_a_stop_command_that_fails_is_logged_by_its_exit_and_its_output_is_scrubbed_for_the_callback(self):
        # the other leak the map named (free_gpu's stop failure): the command's last 200 characters
        # went unredacted into status `last` and, through a lease's warn, events.jsonl
        other = self.model("srv/other", engine="server",
                           stop=f"echo 'cannot stop: Bearer {tc.BEARER} key {KEY}' >&2; exit 3")
        self.freeing(other)
        self.verbose()
        said, warned = [], []
        models.free_gpu(say=said.append, warn=warned.append)
        self.assertEqual(said, ["stopping srv/other"])
        self.assertEqual(warned, ["srv/other's stop command failed (exit 3): cannot stop: [redacted] key [redacted]"])
        self.assertEqual(self.normal("models"), ["stopping srv/other", "srv/other's stop command failed exit=3"])
        self.assertTrue(any(d.startswith('stop command model=srv/other cmd="echo <') and " exit=3 " in d
                            for d in self.detail("models")), self.detail("models"))
        self.clean()

    def test_a_stop_command_that_runs_past_its_time_is_warned_in_the_log_and_never_quoted(self):
        other = self.model("srv/other", engine="server", stop=f"docker stop llama --token {tc.AGENT_TOKEN}")
        self.freeing(other)
        self.verbose()
        warned = []
        with mock.patch.object(models.subprocess, "run", side_effect=subprocess.TimeoutExpired(other.stop, 300)):
            models.free_gpu(say=lambda msg: None, warn=warned.append)
        self.assertEqual(warned, ["srv/other's stop command ran past 5 min; it may still hold GPU memory"])
        self.assertEqual(self.normal("models"), ["stopping srv/other", warned[0]])
        got = [d for d in self.detail("models") if d.startswith("stop command")]
        self.assertEqual(len(got), 1, got)
        self.assertRegex(got[0], r'^stop command model=srv/other cmd="docker stop llama --token <\d+ chars>" '
                                 r'err="timed out after 300 s \(docker\)" ms=\d+$')
        self.clean()

    def test_an_ordinary_stop_failure_reaches_the_callback_byte_for_byte(self):
        other = self.model("srv/other", engine="server", stop="echo 'no such container: llama' >&2; exit 1")
        self.freeing(other)
        warned = []
        models.free_gpu(say=lambda msg: None, warn=warned.append)
        self.assertEqual(warned, ["srv/other's stop command failed (exit 1): no such container: llama"])

    def test_an_unload_that_fails_is_logged(self):
        # silent until the log (2026-12-06): the model may still hold VRAM and nothing said so
        self.real_models()
        with mock.patch.object(models, "_post", side_effect=RuntimeError("http://127.0.0.1:9 answered HTTP 500: busy")):
            models._unload(self.model())
        self.assertEqual(self.normal("models"), ["unload failed: it may still hold GPU memory model=coder "
                                                 'server=http://127.0.0.1:9 err="RuntimeError: http://127.0.0.1:9 answered HTTP 500: busy"'])

    def test_a_servers_error_keeps_its_words_less_any_secret(self):
        def refused(body: bytes):
            return urllib.error.HTTPError("http://127.0.0.1:9/api/generate", 500, "Internal Server Error", {}, io.BytesIO(body))
        with mock.patch.object(models, "_open", side_effect=lambda *a, **k: (_ for _ in ()).throw(
                refused(json.dumps({"error": "model requires more system memory (9.1 GiB) than is available"}).encode()))), \
                self.assertRaises(RuntimeError) as plain:
            models._post("http://127.0.0.1:9/api/generate", {"model": "coder"})
        self.assertEqual(str(plain.exception), "http://127.0.0.1:9 answered HTTP 500: model requires more system memory "
                                               "(9.1 GiB) than is available")   # byte for byte, as before
        with mock.patch.object(models, "_open", side_effect=lambda *a, **k: (_ for _ in ()).throw(
                refused(f"invalid key {KEY} in Authorization: Bearer {tc.BEARER}".encode()))), \
                self.assertRaises(RuntimeError) as keyed:
            models._post("http://127.0.0.1:9/api/generate", {"model": "coder"})
        self.assertNotIn(KEY, str(keyed.exception))
        self.assertNotIn(tc.BEARER, str(keyed.exception))
        self.assertTrue(str(keyed.exception).startswith("http://127.0.0.1:9 answered HTTP 500: invalid key [redacted]"))

    def opener(self, answers: list):
        """models._DIRECT, answering from ``answers``: a status, (status, body), or an exception
        to raise."""
        asked = []

        class Answer(io.BytesIO):
            status = 200

        def open_(target, timeout=None):
            asked.append(target)
            got = answers.pop(0)
            if isinstance(got, Exception):
                raise got
            status, body = got if isinstance(got, tuple) else (got, b"{}")
            r = Answer(body)
            r.status = status
            return r
        p = mock.patch.object(models, "_DIRECT", mock.Mock(open=open_))
        p.start()
        self.addCleanup(p.stop)
        return asked

    def test_a_request_to_a_model_server_is_a_verbose_line_without_its_query_or_its_key(self):
        url = f"http://127.0.0.1:9/props?model=coder&key={tc.QUERY_KEY}"
        models._KEYS["http://127.0.0.1:9"] = KEY
        self.addCleanup(models._KEYS.clear)
        asked = self.opener([200, 200, 200, urllib.error.URLError("connection refused"), 200])
        models._open(url, timeout=1).close()
        self.assertEqual(self.lines(), [])                                    # at normal: nothing
        self.assertEqual(asked[0].get_header("Authorization"), f"Bearer {KEY}")  # the request still carries it
        self.verbose()
        models._open(url, timeout=1).close()
        models._open(url, timeout=1).close()                                  # the same outcome: counted, unsaid
        with self.assertRaises(urllib.error.URLError):
            models._open(url, timeout=1)
        models._open(url, timeout=1).close()
        got = [d for d in self.detail("models") if d.startswith("GET ")]
        self.assertEqual(len(got), 3, got)
        self.assertRegex(got[0], r"^GET http://127\.0\.0\.1:9/props status=200 ms=\d+ proxy=none$")
        self.assertRegex(got[1], r'^GET http://127\.0\.0\.1:9/props err="URLError: .*connection refused.*" ms=\d+ proxy=none$')
        self.assertRegex(got[2], r"^GET http://127\.0\.0\.1:9/props status=200 ms=\d+ proxy=none$")
        self.clean()

    def test_a_request_to_a_url_with_a_login_says_no_word_of_it_however_the_library_refuses_it(self):
        # the 2026-12-07 merge: with no port, http.client refuses a URL by quoting `password@host`
        # (InvalidURL: nonnumeric port), and with no scheme urllib quotes all of it (ValueError:
        # unknown url type): this line said the exception's words, a server's password at verbose.
        # No network: each is refused before anything connects
        self.verbose()
        direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # whatever proxy this machine names
        with mock.patch.object(urllib.request, "_opener", direct):
            for url, kind in ((f"http://deploy:{tc.URL_PASSWORD}@127.0.0.1/v1/models", http.client.InvalidURL),
                              (f"{tc.URL_PASSWORD}@127.0.0.1/v1/models", ValueError)):
                with self.assertRaises(kind) as e:
                    models._open(url, timeout=1)
                self.assertIn(tc.URL_PASSWORD, str(e.exception))  # the library's words do hold it
        got = [d for d in self.detail("models") if d.startswith("GET ")]
        self.assertEqual(len(got), 2, self.bodies())
        self.assertRegex(got[0], r"^GET http://127\.0\.0\.1/v1/models err=InvalidURL ms=\d+")
        self.assertRegex(got[1], r"^GET a URL err=ValueError ms=\d+")
        self.assertEqual(models._shown(f"{tc.URL_PASSWORD}@127.0.0.1/v1"), "a URL")
        self.clean()

    def test_a_request_refused_and_sent_again_with_the_stored_key_is_two_verbose_lines_and_the_same_answer(self):
        root, stored = "http://127.0.0.1:9", "stored-" + KEY
        refused = lambda: urllib.error.HTTPError(f"{root}/v1/models", 401, "Unauthorized", {}, io.BytesIO(b""))  # noqa: E731
        for level in ("normal", "verbose"):
            models._KEYS.clear()
            models._STORED[root] = "prov"
            self.addCleanup(models._STORED.clear)
            asked = self.opener([refused(), (200, b'{"data": []}')])
            with mock.patch.object(models, "auth_key", lambda pid: stored):
                with models._open(f"{root}/v1/models", timeout=1) as r:
                    self.assertEqual(r.read(), b'{"data": []}', level)      # the same answer at either level
            self.assertEqual(asked[1].get_header("Authorization"), f"Bearer {stored}")
            self.assertEqual(models._KEYS[root], stored)
            self.verbose()
        got = [d for d in self.detail("models") if d.startswith("GET ")]
        self.assertEqual(len(got), 2, got)
        self.assertRegex(got[0], r"^GET http://127\.0\.0\.1:9/v1/models status=401 ms=\d+ proxy=none$")
        self.assertRegex(got[1], r'^GET http://127\.0\.0\.1:9/v1/models status=200 ms=\d+ proxy=none '
                                 r'again="with what OpenCode stores for it"$')
        self.clean()

    def test_an_engine_probe_and_a_models_status_are_verbose_lines_when_they_change(self):
        self.real_models()
        models._ENGINES.clear(), models._EMULATORS.clear(), models._DOWN.clear()
        self.addCleanup(lambda: (models._ENGINES.clear(), models._EMULATORS.clear(), models._DOWN.clear()))
        self.verbose()
        self.opener([(200, b'{"version": "0.40"}'), (200, b"{}"), (200, b'{"models": []}')])   # version, then the emulator's two
        self.assertEqual(models._engine("http://127.0.0.1:9/v1", {}, "local"), "ollama")
        self.assertIn("engine probed server=http://127.0.0.1:9 provider=local engine=ollama", self.detail("models"))
        m = self.model()
        self.opener([(200, b'{"models": []}')] * 2)
        for _ in range(2):                                   # every routing and poll asks: said when it changes
            self.assertEqual(models.status(m)["why"], "coder is not pulled")
        said = [d for d in self.detail("models") if d.startswith("status ")]
        self.assertEqual(said, ['status model=ollama/coder available=False resident=False why="coder is not pulled"'])

    def test_discovery_and_the_gpus_budget_are_verbose_lines_when_they_change(self):
        os.environ["WB_FAKE_GPU_GB"] = "24"
        self.verbose()
        for _ in range(3):
            found = models.discover()
            self.assertEqual(models.gpu_budget(), 24_000_000_000)
        self.assertEqual([d for d in self.detail("models") if d.startswith("discovered ")],
                         [f"discovered models={len(found)} providers=2 ids={','.join(found)}"])
        self.assertEqual([d for d in self.detail("models") if d.startswith("provider skipped")],
                         ["provider skipped provider=cloud why=\"api.example.com isn't this machine\""])
        self.assertEqual(self.detail("gpu"), ["budget devices=0 gb=24.0 source=WB_FAKE_GPU_GB"])
        self.assertNotIn("Model(", self.text())

    def test_the_catalog_read_through_opencode_is_logged_by_its_children_and_never_their_words(self):
        self.verbose()
        doc = models.hosted_doc(fresh=True)
        self.assertEqual(doc["error"], "")
        got = self.detail("models")
        self.assertTrue(any(" serve --stdio --port 0 --hostname 127.0.0.1 exit=" in d and " listed=" in d for d in got), got)
        self.assertTrue(any(d.endswith(" auth list --format json --standalone exit=0 ms=" + d.rsplit("ms=", 1)[-1]) for d in got), got)
        self.assertTrue(any(d.startswith("GET http://127.0.0.1:") and "/api/model status=200 plugin_polls=" in d for d in got), got)
        self.assertTrue(any(d.startswith(f"catalog read again models={len(doc['models'])} providers={len(doc['providers'])} ")
                            and d.endswith('because="asked fresh"') for d in got), got)
        self.assertEqual(self.normal("models"), [])          # nothing failed
        self.assertNotIn("OPENCODE_PASSWORD", self.text())   # never an environment
        self.clean()

    def test_a_pull_is_logged_at_its_start_and_its_end_and_never_its_progress(self):
        self.real_models()

        class Stream(list):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False
        said = []
        events = [b'{"status": "pulling manifest"}', b'{"status": "pulling abc", "total": 100, "completed": 50}',
                  b'{"status": "success"}']
        with mock.patch.object(models, "_open", lambda *a, **k: Stream(events)):
            models.ollama_pull("http://127.0.0.1:9", "coder", say=said.append)
        self.assertEqual(said, ["pulling manifest", "pulling abc: 50% of 0.0 GB", "success"])   # the caller's, as before
        with mock.patch.object(models, "_open", lambda *a, **k: Stream([b'{"error": "pull model manifest: file does not exist"}'])), \
                self.assertRaisesRegex(RuntimeError, "file does not exist"):
            models.ollama_pull("http://127.0.0.1:9", "nope", say=said.append)
        got = self.normal("models")
        self.assertEqual(got[0], "pull started model=coder server=http://127.0.0.1:9")
        self.assertRegex(got[1], r"^pulled model=coder server=http://127\.0\.0\.1:9 s=\d+$")
        self.assertRegex(got[3], r'^pull failed model=nope server=http://127\.0\.0\.1:9 '
                                 r'err="RuntimeError: pull model manifest: file does not exist" s=\d+$')
        self.assertEqual(len(got), 4)

    def test_the_wait_for_vram_to_settle_is_one_verbose_line(self):
        self.verbose()
        with mock.patch.object(models, "_vram_used", mock.Mock(side_effect=[10_000_000_000, 5_000_000_000, 5_000_000_000])), \
                mock.patch.object(models, "time", mock.Mock(wraps=time, sleep=lambda s: None)):
            self.assertTrue(models.released(30))
        self.assertEqual(len(self.detail("gpu")), 1)
        self.assertRegex(self.detail("gpu")[0], r"^VRAM settled ms=\d+ gb_before=10\.0 gb_after=5\.0$")

    def test_a_lease_that_steps_aside_and_rejoins_says_so(self):
        m = models.discover()["ollama/qwen3.8-27b"]
        with models.GpuLease(m, "t-tests", say=lambda *a: None) as lease:
            lease.step_aside()
            self.assertEqual(models.holders(), {})
            lease.rejoin()
            self.assertEqual([h["task"] for h in models.holders().values()], ["t-tests"])
        self.assertEqual(self.normal("gpu"), [
            "lease taken task=t-tests model=ollama/qwen3.8-27b pool=gpu how=free",
            "lease stepped aside task=t-tests model=ollama/qwen3.8-27b pool=gpu unload=False held_for_tests=False",
            "lease taken task=t-tests model=ollama/qwen3.8-27b pool=gpu how=free",
            "lease released task=t-tests model=ollama/qwen3.8-27b pool=gpu held=free"])

    def test_an_api_task_waiting_on_its_provider_says_so_and_never_the_providers_answer(self):
        m = self.model("zen/coder", engine="api", kind="api")
        models.note_api("zen", "no_credit", f"402 {UPSTREAM}", until=time.time() + 600)
        said = []

        class TopUp:                                         # the wait's watcher: the provider answers a 2xx meanwhile
            def __init__(self, *paths):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def wait(self, timeout=None):
                models.note_api("zen", "ok")
        with models.NoLease(m, "t-wait", say=said.append) as lease, mock.patch.object(models, "Watcher", TopUp):
            self.assertEqual(lease.load(), 0.0)
        self.assertEqual(len(said), 1)
        self.assertIn(UPSTREAM, said[0])                     # the status line keeps the provider's words, as before
        got = self.normal("models")
        self.assertEqual([g.split(" task=")[0] for g in got], [
            "provider health provider=zen state=no_credit was=ok http=402 held=600s".split(" task=")[0],
            "API slot taken", "API slot released", "waiting on the provider", "provider health provider=zen state=ok was=no_credit",
            "the provider wait is over", "API slot taken", "API slot released"])
        self.assertRegex(got[3], r"^waiting on the provider task=t-wait model=zen/coder provider=zen state=no_credit "
                                 r"asks_again_at=\d\d:\d\d$")
        self.clean()

    def child(self, script: str):
        p = mock.patch.object(runner, "opencode_bin", lambda: [sys.executable, "-c", script])
        p.start()
        self.addCleanup(p.stop)

    def test_an_opencode_child_that_fails_is_a_normal_line_by_its_exit_and_never_what_it_printed(self):
        self.child(f"import sys; print({PRIVATE!r}); sys.stderr.write({KEY!r}); sys.exit(7)")
        self.assertEqual(models._opencode_json("auth", "list", "--format", "json"), (None, "[redacted]"))
        self.assertEqual(models._opencode_json("auth", "list", "--format", "json")[0], None)   # again: said once
        got = self.normal("models")
        self.assertEqual(len(got), 1, got)
        self.assertRegex(got[0], r'^child failed cmd="\S*python\S* -c <\d+ chars> auth list --format json --standalone" exit=7 ms=\d+$')
        self.clean()

    def test_the_key_opencode_exports_is_never_logged_and_its_child_is_a_verbose_line(self):
        self.child(f"import json; print(json.dumps([{{'integrationID': 'prov', 'active': True, "
                   f"'value': {{'type': 'key', 'key': {KEY!r}}}}}]))")
        self.verbose()
        self.addCleanup(console._SECRETS.discard, KEY)
        self.assertEqual(models._exported_key("prov"), KEY)
        self.assertIn(KEY, console._SECRETS)                 # held now: scrubbed by value, whatever its shape
        got = [d for d in self.detail("models") if "auth export prov --standalone" in d]
        self.assertEqual(len(got), 1, self.detail("models"))
        self.assertRegex(got[0], r"exit=0 ms=\d+$")
        self.clean()

    def test_an_auth_export_failure_keeps_its_stderr_line_and_gains_a_log_line(self):
        models._AUTH_SAID.clear()
        self.addCleanup(models._AUTH_SAID.clear)
        err = io.StringIO()
        with redirect_stderr(err):
            models._auth_failed("database is locked\nmore")
            models._auth_failed("database is locked")          # once per process, as before
        self.assertEqual(err.getvalue(), "wb: opencode auth export failed: database is locked\n")
        self.assertEqual(self.normal("models"), ['opencode auth export failed why="database is locked"'])

    def test_a_gpu_lease_is_logged_taken_refused_and_released(self):
        hush = lambda *a: None  # noqa: E731
        m = models.discover()["ollama/qwen3.8-27b"]
        with models.GpuLease(m, "t-model", say=hush):
            pass
        with models.GpuLease(None, "t-image", say=hush):     # no model: nobody to join, so it waits its turn
            pass
        # another process holds the GPU (a holder is its pid: gpu.json's entry of a live one), and
        # a lease that may not wait is refused
        other = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
        self.addCleanup(other.wait)
        self.addCleanup(other.stdin.close)
        store.write_json(models.lease_dir() / "gpu.json", {str(other.pid): {"model": None, "task": "t-other"}})
        with self.assertRaisesRegex(RuntimeError, "the GPU is in use"), models.GpuLease(None, "t-second", say=hush, wait=False):
            pass
        got = self.normal("gpu")
        self.assertRegex(got.pop(3), r"^lease taken task=t-image pool=gpu how=alone waited=\d+s$")
        self.assertEqual(got, [
            "lease taken task=t-model model=ollama/qwen3.8-27b pool=gpu how=free",
            "lease released task=t-model model=ollama/qwen3.8-27b pool=gpu held=free",
            "lease waits for the GPU alone task=t-image pool=gpu",
            "lease released task=t-image pool=gpu held=alone",
            "lease refused: the GPU is in use task=t-second pool=gpu holders=1"])
        self.assertEqual(self.detail("gpu"), [])             # the decision's own line is verbose's
        store.write_json(models.lease_dir() / "gpu.json", {})
        self.verbose()
        with models.GpuLease(m, "t-third", say=hush):
            pass
        self.assertIn("admission task=t-third model=ollama/qwen3.8-27b pool=gpu holders=0 drivers=0 fits_beside=True "
                      "admitted=True", self.detail("gpu"))

    def test_an_api_tasks_slot_is_logged_taken_and_released(self):
        m = self.model("deepinfra/coder", engine="api", kind="api")
        with models.NoLease(m, "t-api", say=lambda *a: None):
            pass
        self.assertEqual(self.normal("models"), [
            "API slot taken task=t-api model=deepinfra/coder provider=deepinfra slot=deepinfra.0.lock",
            "API slot released task=t-api model=deepinfra/coder provider=deepinfra slot=deepinfra.0.lock"])

    def test_a_model_setting_is_logged_by_its_key_and_never_its_value(self):
        # models.json's start and stop commands can carry a token (store.write_through's note)
        models.set_override("srv/coder", "start", f"llama-server --api-key {KEY}")
        models.set_override("srv/coder", "start", None)
        where = console.where(models.overrides_path())
        self.assertEqual(self.normal("store"), [f'config written file={where} what="srv/coder: start set"',
                                                f'config written file={where} what="srv/coder: start dropped"'])
        self.clean()

    def test_a_model_written_to_opencodes_config_is_logged_by_its_id_and_key_names(self):
        models.write_entry("ollama", "coder", {"name": tc.TITLE, "limit": {"context": 32768},
                                               "options": {"apiKey": KEY}})
        self.assertEqual(self.normal("store"), [f"config written file={console.where(models.opencode_config_path())} "
                                                'what="model ollama/coder written (limit, name, options)"'])
        self.clean()

    # ---- the review of 2026-12-06 ---------------------------------------------------------------
    def test_a_key_with_no_shape_that_a_server_quotes_back_reaches_neither_the_log_nor_the_error(self):
        # a proxy's 401 quoted the key it was sent; the key had no shape and nothing had told the
        # scrubber of it, so `unload failed` held it at normal and _post's error carried it on
        # into status `last`, the failed notice and runner.log
        key = "hunter2-local-key"
        placeholders = {"ollama", "none", "lm-studio", "localhost", "llamacpp-box", "127.0.0.1", "tiny-q4"}
        for k in (key, *placeholders):
            self.addCleanup(console._SECRETS.discard, k)
        models._KEYS.clear(), models._STORED.clear()
        self.addCleanup(lambda: (models._KEYS.clear(), models._STORED.clear()))
        Path(os.environ["WB_OPENCODE_CONFIG"]).write_text(json.dumps({"provider": {
            "local": {"options": {"baseURL": "http://127.0.0.1:9/v1", "apiKey": key}, "models": {"coder": {}}},
            # placeholders, for servers that want no key: a short plain word, one of wb's own
            # words for an engine, and the provider's own id, host and model. By value each
            # would take that word out of every line
            "ollama": {"options": {"baseURL": "http://127.0.0.1:11434/v1", "apiKey": "ollama"}, "models": {"small": {}}},
            "plain": {"options": {"baseURL": "http://127.0.0.1:1231/v1", "apiKey": "none"}, "models": {"a": {}}},
            "studio": {"options": {"baseURL": "http://127.0.0.1:1234/v1", "apiKey": "lm-studio"}, "models": {"b": {}}},
            "here": {"options": {"baseURL": "http://127.0.0.1:1239/v1", "apiKey": "localhost"}, "models": {"e": {}}},
            "llamacpp-box": {"options": {"baseURL": "http://127.0.0.1:1235/v1", "apiKey": "llamacpp-box"}, "models": {"c": {}}},
            "byhost": {"options": {"baseURL": "http://127.0.0.1:1236/v1", "apiKey": "127.0.0.1"}, "models": {"d": {}}},
            "bymodel": {"options": {"baseURL": "http://127.0.0.1:1237/v1", "apiKey": "tiny-q4"}, "models": {"tiny-q4": {}}}}}))
        # a config whose `models` is no object fails no reading of its providers on the way
        odd = {"provider": {"odd": {"options": {"baseURL": "http://127.0.0.1:1238/v1", "apiKey": "odd-key-000"}, "models": 7}}}
        self.addCleanup(console._SECRETS.discard, "odd-key-000")
        self.assertEqual([found[0] for found in models._local_providers(odd, {})], ["odd"])
        self.assertIn("odd-key-000", console._SECRETS)
        m = models.discover()["local/coder"]
        self.assertEqual(models._KEYS["http://127.0.0.1:9"], key)
        self.assertIn(key, console._SECRETS)
        self.assertFalse(placeholders & console._SECRETS)

        def refused():
            body = f"Unauthorized, the key '{key}' is unknown to this proxy; got {key}".encode()
            return urllib.error.HTTPError("http://127.0.0.1:9/api/generate", 401, "Unauthorized", {}, io.BytesIO(body))
        asked = self.opener([refused(), refused()])
        models._unload(m)
        self.assertEqual(asked[0].get_header("Authorization"), f"Bearer {key}")   # the request still carries it
        with self.assertRaises(RuntimeError) as failed:
            models._post("http://127.0.0.1:9/api/generate", {"model": "coder"})
        self.assertEqual(str(failed.exception), "http://127.0.0.1:9 answered HTTP 401: Unauthorized, the key '[redacted]' "
                                                "is unknown to this proxy; got [redacted]")
        models._teed(lambda msg: None)("loading small into ollama")
        got = self.normal("models")
        self.assertTrue(got[0].startswith("unload failed: it may still hold GPU memory model=coder server=http://127.0.0.1:9 "
                                          'err="RuntimeError: http://127.0.0.1:9 answered HTTP 401: Unauthorized, the key'), got)
        self.assertEqual(got[1:], ["loading small into ollama"])               # a placeholder is no secret
        self.assertNotIn(key, self.text())

    def test_the_key_opencode_stores_is_told_to_the_scrubber_as_it_is_read(self):
        # OpenCode 1.x's auth.json, which `opencode auth export` knows nothing of: auth_key's other source
        key = "stored-word-without-a-shape-7"
        self.addCleanup(console._SECRETS.discard, key)
        models._AUTH.clear()
        self.addCleanup(models._AUTH.clear)
        self.child("print('[]')")
        os.environ["XDG_DATA_HOME"] = str(Path(self.tmp.name) / "data")
        (Path(self.tmp.name) / "data" / "opencode").mkdir(parents=True)
        (Path(self.tmp.name) / "data" / "opencode" / "auth.json").write_text(json.dumps({"prov": {"type": "api", "key": key}}))
        self.assertEqual(models.auth_key("prov"), key)
        self.assertIn(key, console._SECRETS)
        console.say("models", f"a proxy said: got {key}")
        self.assertEqual(self.normal("models"), ["a proxy said: got [redacted]"])

    def test_the_catalog_servers_password_is_known_to_the_scrubber_only_while_its_server_lives(self):
        # one is made for every read, and a failed read is tried again each minute: kept, each
        # would be one more value the scrubber tries at every character of every line
        seen = {}

        def ask(url, password, where, deadline, late):
            basic = base64.b64encode(f"opencode:{password}".encode()).decode()
            seen.update(password=password, known={password, basic} <= console._SECRETS)
            return None, f"opencode model.list: HTTP 401 wrong password {password}"
        before = set(console._SECRETS)
        where, env = models._opencode_env()
        with mock.patch.object(models, "_ask_catalog", ask):
            doc, why = models.model_list(env, where)
        self.assertIsNone(doc)
        self.assertTrue(seen["known"])
        self.assertEqual(console._SECRETS, before)
        self.assertEqual(len(self.normal("models")), 1)
        self.assertNotIn(seen["password"], self.text())

    def test_opencode_missing_is_a_normal_line_once_and_so_is_the_catalog_kept(self):
        # #1342's case (the web app's service with no OpenCode on its PATH): the server kept a
        # stale catalog and the log said nothing of it unless it was verbose already
        good = models.hosted_doc(fresh=True)
        self.assertTrue(good["models"])
        self.assertEqual(self.normal("models"), [])
        gone = mock.patch.object(runner, "opencode_bin", lambda: ["wb-no-such-opencode"])
        gone.start()
        self.addCleanup(gone.stop)
        for _ in range(2):                                   # a server asks all day: said once each
            self.assertEqual(models.hosted_doc()["models"], good["models"])
            self.assertEqual(models._opencode_json("auth", "list", "--format", "json"),
                             (None, "wb-no-such-opencode not found (OpenCode isn't installed)"))
            self.assertEqual(models._exported_key("prov"), "")
        got = self.normal("models")
        missing = r'err="FileNotFoundError: \[Errno 2\] No such file or directory: wb-no-such-opencode" ms=\d+$'
        self.assertEqual(len(got), 4, got)
        self.assertRegex(got[0], r'^child failed cmd="wb-no-such-opencode serve --stdio --port 0 --hostname 127\.0\.0\.1" ' + missing)
        self.assertRegex(got[1], rf"^catalog read failed here \(no OpenCode found\): the good copy kept models={len(good['models'])} ms=\d+$")
        self.assertRegex(got[2], r'^child failed cmd="wb-no-such-opencode auth list --format json --standalone" ' + missing)
        self.assertRegex(got[3], r'^child failed cmd="wb-no-such-opencode auth export prov --standalone" ' + missing)

    def test_an_opencode_child_that_prints_no_json_is_a_normal_line_by_the_size_of_what_it_printed(self):
        self.child(f"print({PRIVATE!r})")
        for _ in range(2):
            self.assertEqual(models._opencode_json("auth", "list", "--format", "json"),
                             (None, "opencode auth list --format json printed no JSON"))
        got = self.normal("models")
        self.assertEqual(len(got), 1, got)
        self.assertRegex(got[0], r'^OpenCode printed no JSON cmd="\S*python\S* -c <\d+ chars> auth list --format json --standalone" '
                                 rf'printed="{len(PRIVATE) + 1} chars, 1 line"$')
        self.clean()

    def test_a_catalog_read_that_fails_is_a_normal_line_with_why_as_foreign_text(self):
        # what the server printed or answered is not wb's: a `name: value` pair in it is a secret's
        where, env = models._opencode_env()
        died = [sys.executable, "-c", f"import sys; print({PRIVATE!r}); "
                                      f"sys.stderr.write('listen failed, auth: {tc.PAIR}\\n'); sys.exit(3)"]
        for _ in range(2):                                   # asked again every minute: said once a reason
            doc, why = models.model_list(env, where, cmd=died)
            self.assertIsNone(doc)
            self.assertTrue(why.startswith("listen failed"), why)
        lives = [sys.executable, "-c", "import sys; sys.stdin.read()"]
        body = io.BytesIO(f"upstream said pwd: {tc.PAIR}".encode())
        self.opener([urllib.error.HTTPError("http://127.0.0.1:9/api/plugin", 500, "Internal Server Error", {}, body)])
        with mock.patch.object(models, "_served_url", return_value="http://127.0.0.1:9"):
            doc, why = models.model_list(env, where, cmd=lives)
        self.assertIsNone(doc)
        self.assertTrue(why.startswith("opencode model.list: HTTP 500"), why)
        got = self.normal("models")
        self.assertEqual(len(got), 2, got)
        tail = r' serve --stdio --port 0 --hostname 127\.0\.0\.1" '
        self.assertRegex(got[0], r'^OpenCode\'s model list not read cmd="\S*python\S* -c <\d+ chars>' + tail
                                 + r'why="listen failed, auth: \[redacted\]" ms=\d+$')
        self.assertRegex(got[1], r'^OpenCode\'s model list not read cmd="\S*python\S* -c <\d+ chars>' + tail
                                 + r'why="opencode model\.list: HTTP 500 upstream said pwd: \[redacted\]" ms=\d+$')
        self.clean()

    def test_a_stored_key_that_is_refused_too_fails_the_same_at_both_levels(self):
        # the second request has a line of its own at verbose: it must end as it does at normal
        root, stored = "http://127.0.0.1:9", "stored-" + KEY
        refused = lambda: urllib.error.HTTPError(f"{root}/v1/models", 401, "Unauthorized", {}, io.BytesIO(b""))  # noqa: E731
        for level in ("normal", "verbose"):
            models._KEYS.clear()
            models._STORED[root] = "prov"
            self.addCleanup(lambda: (models._KEYS.clear(), models._STORED.clear()))
            self.opener([refused(), urllib.error.URLError("connection reset")])
            with mock.patch.object(models, "auth_key", lambda pid: stored), \
                    self.assertRaisesRegex(urllib.error.URLError, "connection reset", msg=level):
                models._open(f"{root}/v1/models", timeout=1)
            self.verbose()
        got = [d for d in self.detail("models") if d.startswith("GET ")]
        self.assertEqual(len(got), 2, got)
        self.assertRegex(got[1], r'^GET http://127\.0\.0\.1:9/v1/models err="URLError: .*connection reset.*" ms=\d+ proxy=none '
                                 r'again="with what OpenCode stores for it"$')
        self.clean()

    def test_a_lease_beside_another_task_says_whose_model_it_shares_the_gpu_with(self):
        m, said = models.discover()["ollama/qwen3.8-27b"], []
        other = self.holder(lock=True)
        self.holds(**{f"p{other.pid}": {"model": "ollama/mimo-v2.6:9b-q8_0", "task": "t-other"}})
        with mock.patch.object(models, "admits", return_value=True), mock.patch.object(models, "driver_holders", return_value={}), \
                models.GpuLease(m, "t-two", say=said.append):
            self.assertEqual(sorted(h["task"] for h in models.holders().values()), ["t-other", "t-two"])
        self.assertEqual(said, ["sharing the GPU with ollama/mimo-v2.6:9b-q8_0"])
        self.assertEqual(self.normal("gpu"), [
            "lease taken task=t-two model=ollama/qwen3.8-27b pool=gpu how=shared beside=ollama/mimo-v2.6:9b-q8_0",
            "lease released task=t-two model=ollama/qwen3.8-27b pool=gpu held=shared"])

    def test_a_lease_that_waits_says_who_holds_the_gpu_its_place_in_the_queue_and_when_it_has_it(self):
        other, said = self.holder(lock=True), []
        self.holds(**{f"p{other.pid}": {"model": None, "task": "t-other"}})
        self.verbose()

        def ends():                                          # the holder ends: its lock goes with it
            other.stdin.close()
            other.wait()
        with mock.patch.object(models, "Watcher", Watch(ends, turns=1)), models.GpuLease(None, "t-image", say=said.append):
            self.assertEqual([h["task"] for h in models.holders().values()], ["t-image"])
        self.assertEqual(said, ["waiting for the GPU (held by t-other)"])
        self.assertEqual(self.normal("gpu"), [
            "lease waits for the GPU alone task=t-image pool=gpu held_by=t-other",
            "lease taken task=t-image pool=gpu how=alone waited=0s",
            "lease released task=t-image pool=gpu held=alone"])
        self.assertEqual(self.detail("gpu"), [
            "admission task=t-image pool=gpu holders=1 drivers=0 fits_beside=False admitted=False",
            "queued task=t-image pool=gpu first=True"])      # its place when it changes, never every look

    def test_a_lease_waiting_behind_a_sandboxed_conversation_names_it_by_what_it_is(self):
        # Phase 4, 2026-12-07: the waiting task's line is its status and events (wb watch), so its
        # holder's backing-task name (sb_<hash of the thread>) is said as store.holder_name says it
        other, said = self.holder(lock=True), []
        backing = store.sandbox_name("opencode:ses_sandbox01")
        self.holds(**{f"p{other.pid}": {"model": None, "task": backing}})

        def ends():
            other.stdin.close()
            other.wait()
        with mock.patch.object(models, "Watcher", Watch(ends, turns=1)), models.GpuLease(None, "t-image", say=said.append):
            pass
        self.assertEqual(said, ["waiting for the GPU (held by a sandboxed conversation)"])
        self.assertNotIn(backing, " ".join(said))

    def test_a_lease_stopped_while_it_waits_says_it_left_the_queue(self):
        other = self.holder(lock=True)
        self.holds(**{f"p{other.pid}": {"model": None, "task": "t-other"}})

        def stopped():                                       # wb stop's signal, where the runner waits
            raise runner.Stopped()
        with mock.patch.object(models, "Watcher", Watch(stopped)), self.assertRaises(runner.Stopped):
            with models.GpuLease(None, "t-image", say=lambda *a: None):
                self.fail("it never had the GPU")
        self.assertEqual(self.normal("gpu"), ["lease waits for the GPU alone task=t-image pool=gpu held_by=t-other",
                                              "lease left the queue task=t-image pool=gpu"])
        self.assertEqual([h["task"] for h in models.holders().values()], ["t-other"])   # its waiting entry went with it

    def test_tests_that_take_the_gpu_alone_say_who_they_wait_for_and_when_they_have_it(self):
        m, said = models.discover()["ollama/qwen3.8-27b"], []
        other = self.holder()

        def ends():                                          # the peer's round ends: its entry goes
            path = models.lease_dir() / "gpu.json"
            store.write_json(path, {p: h for p, h in store.read_json(path).items() if p != str(other.pid)})
        with mock.patch.object(models, "Watcher", Watch(ends, turns=1)), models.GpuLease(m, "t-tests", say=said.append) as lease:
            self.holds(**{f"p{other.pid}": {"model": m.id, "task": "t-peer"}})
            lease.step_aside(unload=True)
        self.assertEqual(said, ["waiting for the GPU (held by t-peer): the tests use it alone"])
        self.assertEqual(self.normal("gpu"), [
            "lease taken task=t-tests model=ollama/qwen3.8-27b pool=gpu how=free",
            "lease stepped aside task=t-tests model=ollama/qwen3.8-27b pool=gpu unload=True held_for_tests=True",
            "the tests wait for the GPU alone task=t-tests model=ollama/qwen3.8-27b pool=gpu held_by=t-peer",
            "the tests have the GPU alone task=t-tests model=ollama/qwen3.8-27b pool=gpu waited=0s",
            'lease released task=t-tests model=ollama/qwen3.8-27b pool=gpu held="for its tests"'])

    def test_a_remote_box_that_unloaded_the_tasks_model_for_another_clients_is_said(self):
        m = models.Model(id="box/coder", provider="box", name="coder", base_url="http://box.example:11434/v1",
                         engine="ollama", label="coder", remote=True)
        lease, said = models.GpuLease(m, "t-box", say=lambda msg: said.append(msg)), []
        lease.loaded = True                                  # its model was there last round
        with mock.patch.object(models, "box_others", return_value=["their-model"]), \
                mock.patch.object(models, "status", return_value={"available": True, "resident": False, "why": ""}), \
                mock.patch.object(models, "make_resident", return_value=3.0):
            self.assertEqual(lease.load(), 3.0)
        self.assertEqual(len(said), 1)                       # the warning's own words, as before
        self.assertEqual(self.normal("gpu"), ["the box unloaded the task's model for another client's task=t-box "
                                              f"model=box/coder pool={lease.pool} theirs=their-model"])

    def test_a_model_that_did_not_fit_beside_the_others_goes_back_to_waiting_and_says_so(self):
        m, said = models.discover()["ollama/qwen3.8-27b"], []
        other = self.holder()
        with models.GpuLease(m, "t-fit", say=said.append) as lease:
            self.holds(**{f"p{other.pid}": {"model": "ollama/mimo-v2.6:9b-q8_0", "task": "t-peer"}})
            with mock.patch.object(models, "make_resident", return_value=5.0), \
                    mock.patch.object(models, "_fits_beside", return_value=False), \
                    mock.patch.object(models, "driver_holders", return_value={}), mock.patch.object(models, "_unload"), \
                    mock.patch.object(models, "Watcher", Watch(lambda: None, turns=0)):
                self.assertEqual(lease.load(), 10.0)
        self.assertEqual(self.normal("gpu"), [
            "lease taken task=t-fit model=ollama/qwen3.8-27b pool=gpu how=free",
            "the model did not fit beside the others: back to waiting task=t-fit model=ollama/qwen3.8-27b pool=gpu "
            "beside=ollama/mimo-v2.6:9b-q8_0",
            "lease waits for the GPU alone task=t-fit model=ollama/qwen3.8-27b pool=gpu held_by=t-peer",
            "lease taken task=t-fit model=ollama/qwen3.8-27b pool=gpu how=alone waited=0s",
            "lease released task=t-fit model=ollama/qwen3.8-27b pool=gpu held=alone"])

    def test_an_api_task_past_its_providers_slots_says_it_waits_and_when_it_has_one(self):
        m, said = self.model("zen/coder", engine="api", kind="api"), []
        held = [models.NoLease(m, f"t-{i}", say=lambda *a: None).__enter__() for i in range(models.API_PARALLEL)]
        self.addCleanup(lambda: [h.__exit__(None, None, None) for h in held[1:]])
        with mock.patch.object(models, "Watcher", Watch(lambda: held[0].__exit__(None, None, None), turns=1)), \
                models.NoLease(m, "t-late", say=said.append):
            pass
        self.assertEqual(said, [f"waiting for an API slot: {models.API_PARALLEL} tasks run on zen"])
        self.assertEqual(self.normal("models")[models.API_PARALLEL:], [
            f"waiting for an API slot task=t-late model=zen/coder provider=zen slots={models.API_PARALLEL}",
            "API slot released task=t-0 model=zen/coder provider=zen slot=zen.0.lock",
            "API slot taken task=t-late model=zen/coder provider=zen slot=zen.0.lock waited=0s",
            "API slot released task=t-late model=zen/coder provider=zen slot=zen.0.lock"])

    def test_an_api_slots_bookkeeping_that_fails_is_a_verbose_line_and_the_slot_still_holds(self):
        m = self.model("zen/coder", engine="api", kind="api")
        self.verbose()
        with mock.patch.object(models.os, "pwrite", side_effect=OSError(28, "No space left on device")):
            lease = models.NoLease(m, "t-api", say=lambda *a: None).__enter__()
        with mock.patch.object(models.os, "utime", side_effect=PermissionError(13, "Permission denied")):
            lease.__exit__(None, None, None)
        got = self.detail("models")
        self.assertIn('API slot\'s holder not written slot=zen.0.lock err="OSError: [Errno 28] No space left on device"', got)
        self.assertIn("API slot's file not touched: a waiter looks at its next turn "
                      'err="PermissionError: [Errno 13] Permission denied"', got)
        self.assertEqual([n.split(" task=")[0] for n in self.normal("models")], ["API slot taken", "API slot released"])

    def test_an_api_tasks_turn_before_a_round_is_a_verbose_line_and_so_are_marks_that_do_not_read(self):
        m = self.model("zen/coder", engine="api", kind="api")
        self.verbose()
        with models.NoLease(m, "t-api", say=lambda *a: None) as lease:
            self.assertEqual(lease.load(), 0.0)
            with mock.patch.object(models.NoLease, "_turn", side_effect=ValueError(f"bad mark {tc.LONG_RUN}")):
                self.assertEqual(lease.load(), 0.0)          # the round goes on: its keyhole answers instead
            # and while it waits behind a mark: the wait ends, the round's keyhole answers instead
            mark = {"state": "no_credit", "until": time.time() + 600, "why": UPSTREAM}
            with mock.patch.object(models.NoLease, "_turn", side_effect=[mark, OSError(5, "Input/output error")]), \
                    mock.patch.object(models, "Watcher", Watch(lambda: None, turns=1)):
                self.assertEqual(lease.load(), 0.0)
        got = self.detail("models")
        self.assertIn("provider turn task=t-api provider=zen go=True", got)
        self.assertIn("provider turn task=t-api provider=zen waits_on=no_credit go=False", got)
        self.assertIn("provider's marks not read: the round goes on task=t-api provider=zen "
                      'err="ValueError: bad mark [redacted]"', got)
        self.assertIn("provider's marks not read: the round goes on task=t-api provider=zen "
                      'err="OSError: [Errno 5] Input/output error"', got)
        self.assertEqual([n.split(" task=")[0] for n in self.normal("models")], [
            "API slot taken", "API slot released", "waiting on the provider", "the provider wait is over",
            "API slot taken", "API slot released"])
        self.clean()

    def test_a_told_stop_whose_files_do_not_read_is_a_verbose_line_once(self):
        t = self.task("t-bad", provider="zen", model="zen/coder")
        t.set_status(phase="stuck", infra="provider", guard=models.HELD_STOPS[0])
        (t.dir / "noticed").write_text("not a number")
        self.verbose()
        for _ in range(2):                                   # a lease behind a mark looks every few seconds
            self.assertEqual(models.held_told("zen"), "")
        got = [d for d in self.detail("models") if d.startswith("task skipped")]
        self.assertEqual(len(got), 1, got)
        self.assertRegex(got[0], r'^task skipped: its files don\'t read task=t-bad err="ValueError: could not convert string to float: .*"$')

    def test_a_catalog_that_cannot_be_written_is_a_verbose_line_and_still_answers(self):
        self.verbose()
        write = store.write_json

        def read_only(path, *a, **k):
            if Path(path) == models.hosted_path():
                raise OSError(30, "Read-only file system")
            return write(path, *a, **k)
        with mock.patch.object(store, "write_json", read_only):
            doc = models.hosted_doc(fresh=True)
        self.assertTrue(doc["models"])
        self.assertFalse(models.hosted_path().exists())
        self.assertIn('hosted.json not written err="OSError: [Errno 30] Read-only file system"', self.detail("models"))

    def test_a_providers_key_source_that_changed_is_a_verbose_line_by_its_word(self):
        catalog = Path(self.tmp.name) / "catalog.json"
        catalog.write_text(json.dumps(tc.tw.API_CATALOG))    # the fake OpenCode's: providers that hold a key
        os.environ["WB_FAKE_CATALOG"] = str(catalog)
        doc = models.hosted_doc(fresh=True)
        pid = next(p for p, row in doc["providers"].items() if row.get("key"))
        m = next(m for m in models.hosted().values() if m.provider == pid)
        was = doc["providers"][pid]["key"]
        doc["providers"][pid]["key"] = "oauth" if was != "oauth" else "stored"
        store.write_json(models.hosted_path(), doc)
        models._AUTH_FRESH.clear()
        self.addCleanup(models._AUTH_FRESH.clear)
        self.verbose()
        write = store.write_json

        def read_only(path, *a, **k):
            if Path(path) == models.hosted_path():
                raise OSError(30, "Read-only file system")
            return write(path, *a, **k)
        with mock.patch.object(store, "write_json", read_only):
            self.assertEqual(models._fresh_key(m)[0], was)   # the answer all the same
        self.assertEqual([d for d in self.detail("models") if d.startswith(("provider's key", "hosted.json"))], [
            f"provider's key source changed provider={pid} source={was}",
            'hosted.json not written err="OSError: [Errno 30] Read-only file system"'])
        models._AUTH_FRESH.clear()
        self.assertEqual(models._fresh_key(m)[0], was)
        self.assertEqual(models._read_hosted()["providers"][pid]["key"], was)   # written back
        self.clean()

    def test_a_host_name_looked_up_is_a_verbose_line_once(self):
        models._NAMES.clear()
        self.addCleanup(models._NAMES.clear)
        self.verbose()
        with mock.patch.object(models.socket, "getfqdn", return_value="me.example"), \
                mock.patch.object(models.socket, "getaddrinfo", return_value=[(2, 1, 6, "", ("192.0.2.7", 0))]), \
                mock.patch.object(models, "_own_addresses", return_value=frozenset()):
            for _ in range(2):                               # once a process: every admission asks
                self.assertFalse(models._named_here("box.example"))
        got = [d for d in self.detail("models") if d.startswith("host name")]
        self.assertEqual(len(got), 1, got)
        self.assertRegex(got[0], r'^host name looked up host=box\.example ms=\d+ answer="1 address\(es\)"$')

    def test_a_server_that_does_not_answer_is_a_verbose_line_with_the_engine_guessed(self):
        self.real_models()
        models._ENGINES.clear(), models._EMULATORS.clear(), models._DOWN.clear()
        self.addCleanup(lambda: (models._ENGINES.clear(), models._EMULATORS.clear(), models._DOWN.clear()))
        self.verbose()
        self.opener([urllib.error.URLError("connection refused")])
        self.assertEqual(models._engine("http://127.0.0.1:9/v1", {}, "local"), "server")
        got = [d for d in self.detail("models") if d.startswith("server not answering")]
        self.assertEqual(len(got), 1, got)
        self.assertRegex(got[0], r'^server not answering: its engine guessed server=http://127\.0\.0\.1:9 provider=local '
                                 rf'guess=server asked_again_in={models.DOWN_SECS}s err="URLError: .*connection refused.*"$')

    def test_vram_still_falling_when_the_wait_ends_is_one_verbose_line(self):
        self.verbose()
        clock = iter([100.0, 100.5, 101.5, 102.5])          # the deadline's start, two looks, past it
        with mock.patch.object(models, "_vram_used", mock.Mock(side_effect=[10_000_000_000, 9_000_000_000])), \
                mock.patch.object(models, "time", mock.Mock(wraps=time, sleep=lambda s: None, time=lambda: next(clock))):
            self.assertFalse(models.released(2))
        self.assertEqual(len(self.detail("gpu")), 1)
        self.assertRegex(self.detail("gpu")[0], r"^VRAM still falling at the wait's end ms=\d+ gb_before=10\.0 gb_after=9\.0$")

    def test_a_model_deleted_from_ollama_is_a_normal_line_and_a_refusal_is_none(self):
        self.real_models()
        with mock.patch.object(models, "_open", return_value=io.BytesIO(b"")):
            models.ollama_delete("http://127.0.0.1:9", "coder")
        gone = urllib.error.HTTPError("http://127.0.0.1:9/api/delete", 404, "Not Found", {}, io.BytesIO(b""))
        with mock.patch.object(models, "_open", side_effect=gone), self.assertRaises(urllib.error.HTTPError):
            models.ollama_delete("http://127.0.0.1:9", "nope")
        self.assertEqual(self.normal("models"), ["deleted from ollama model=coder server=http://127.0.0.1:9"])

    def test_windows_address_moved_is_logged_beside_its_stderr_line_and_a_repoint_that_fails_is_said(self):
        # WSL2's NAT gives Windows a new address at each boot (#1159); a provider wb could not
        # rewrite kept pointing at the old one, unsaid until the log (2026-12-06)
        extra = {"winbox": {"wsl_host": True, "remote": "http://172.19.0.1:11434"}}
        refusal = RuntimeError(f"opencode.json has comments; make this change by hand: set provider \"winbox\"'s "
                               f"baseURL to \"http://172.20.0.1:11434/v1\" {tc.LONG_RUN}")
        err = io.StringIO()
        with mock.patch.object(models, "windows_host", return_value="172.20.0.1"), \
                mock.patch.object(models, "_provider", return_value={}), \
                mock.patch.object(models, "_follows_windows", return_value=True), \
                mock.patch.object(models, "_moved_to", return_value=True), redirect_stderr(err):
            with mock.patch.object(models, "_repoint", side_effect=refusal):
                for _ in range(2):                           # every discover() tries again: said once
                    self.assertEqual(models.follow_windows_host(extra), [])
            with mock.patch.object(models, "_repoint") as repoint:
                said = models.follow_windows_host(extra)
        repoint.assert_called_once_with("winbox", "http://172.20.0.1:11434")
        line = "wb: Windows' address moved from 172.19.0.1 to 172.20.0.1 (WSL2's NAT): winbox now points at http://172.20.0.1:11434/v1"
        self.assertEqual(said, [line])
        self.assertEqual(err.getvalue(), line + "\n")       # its stderr line, byte for byte
        got = self.normal("models")
        self.assertEqual(len(got), 2, got)
        self.assertTrue(got[0].startswith("provider not repointed to Windows' new address provider=winbox "
                                          'err="RuntimeError: opencode.json has comments; make this change by hand:'), got[0])
        self.assertEqual(got[1], "Windows' address moved: provider repointed provider=winbox was=172.19.0.1 now=172.20.0.1")
        self.clean()


class Drivers(Lines):
    def test_what_is_known_of_a_drivers_session_is_a_verbose_line_when_it_changes(self):
        self.verbose()
        for _ in range(3):                                   # every task of an OpenCode driver asks at every poll
            self.assertEqual(store.driver_server("ses_abc"), ("unknown", None))
        self.assertEqual(self.detail("store"), ["driver session session=ses_abc state=unknown"])


class Hardware(Lines):
    def test_a_helper_child_is_a_verbose_line_when_its_exit_changes_and_never_its_output(self):
        hardware._run("true")
        self.assertEqual(self.lines(), [])                   # at normal: nothing
        self.verbose()
        self.assertEqual(hardware._run(sys.executable, "-c", f"print({PRIVATE!r})"), PRIVATE)   # its caller still reads it
        for _ in range(3):
            hardware._run("true")                            # a wait asks every second: said once
        hardware._run("false")
        got = self.detail("gpu")
        self.assertEqual(len(got), 3, got)
        self.assertRegex(got[0], r"python\S* -c <\d+ chars> exit=0 ms=\d+$")
        self.assertRegex(got[1], r"^true exit=0 ms=\d+$")
        self.assertRegex(got[2], r"^false exit=1 ms=\d+$")
        self.clean()

    def test_a_helper_that_runs_past_its_time_is_a_normal_line(self):
        # it reads as no GPU, no setting: silent until the log (2026-12-06)
        late = subprocess.TimeoutExpired(["nvidia-smi", "--query-gpu=uuid"], 10)
        with mock.patch.object(hardware.subprocess, "run", side_effect=late):
            self.assertEqual(hardware._run("nvidia-smi", "--query-gpu=uuid"), "")
            self.assertEqual(hardware._run("nvidia-smi", "--query-gpu=uuid"), "")
        self.assertEqual(self.normal("gpu"), ['hardware probe timed out cmd="nvidia-smi --query-gpu=uuid" '
                                              'err="timed out after 10 s (nvidia-smi)"'])

    def reader(self, script: str, mode: int = 0o755) -> str:
        """A stand-in nvidia-smi, in a directory of its own."""
        path = Path(self.tmp.name) / "bin" / "nvidia-smi"
        path.parent.mkdir(exist_ok=True)
        path.write_text("#!/bin/sh\n" + script)
        path.chmod(mode)
        return str(path)

    def test_a_gpu_reader_that_fails_is_a_normal_line_once_with_its_stderr_and_never_its_stdout(self):
        # the review of 2026-12-06: an nvidia-smi that exits 9 after a driver update left the log
        # empty, while admission, the budget and wb top all read "no GPU"
        smi = self.reader(f'echo "Failed to initialize NVML: {PRIVATE}"\n'
                          f'echo "NVML: Driver/library version mismatch {tc.LONG_RUN}" >&2\nexit 9\n')
        for _ in range(3):                                   # every reading asks: said once
            self.assertEqual(hardware._run(smi, "--query-gpu=uuid,name", "--format=csv,noheader,nounits"), "")
        got = self.normal("gpu")
        self.assertEqual(len(got), 1, got)
        self.assertRegex(got[0], r'^hardware probe failed cmd="\S+/bin/nvidia-smi --query-gpu=uuid,name --format=csv,noheader,nounits" '
                                 r'exit=9 err="NVML: Driver/library version mismatch \[redacted\]" ms=\d+$')
        self.clean()

    def test_a_gpu_reader_that_cannot_start_is_a_normal_line_and_one_this_machine_lacks_is_none(self):
        hardware._run(str(Path(self.tmp.name) / "none" / "nvidia-smi"), "--query-gpu=uuid")   # no NVIDIA card: no failure
        hardware._run("false")                               # another helper's exit is its answer
        # and so is the query for a field an older driver lacks, which fails whole there at every reading
        hardware._run(self.reader("exit 2\n"), "--query-gpu=uuid,compute_cap", "--format=csv,noheader")
        self.assertEqual(self.lines(), [])
        smi = self.reader("exit 0\n", mode=0o644)            # there, and it will not run
        if os.access(smi, os.X_OK):
            self.skipTest("this account runs a file with no execute bit (root)")
        self.assertEqual(hardware._run(smi, "--query-gpu=uuid"), "")
        got = self.normal("gpu")
        self.assertEqual(len(got), 1, got)
        self.assertRegex(got[0], r'^hardware probe failed cmd="\S+/bin/nvidia-smi --query-gpu=uuid" '
                                 r'err="PermissionError: \[Errno 13\] Permission denied: \S+/bin/nvidia-smi" ms=\d+$')


class Router(Lines):
    def test_the_routers_choice_is_a_verbose_line_with_what_it_weighed(self):
        top, _ = router.choose("significant", task_name="t-pick")
        self.assertEqual(self.lines(), [])                   # at normal: nothing
        self.verbose()
        top, _ = router.choose("significant", task_name="t-pick", role="significant")
        got = [d for d in self.detail("router") if d.startswith("chose ")]
        self.assertEqual(len(got), 1, self.detail("router"))
        self.assertRegex(got[0], rf'^chose size=significant role=significant task=t-pick model={top.model.id} .*'
                                 r'candidates=\d+ can_run=\d+ records="[^"]*' + top.model.id + r' 0/0 q0\.50 ')
        self.assertNotIn("Model(", self.text())              # never a Model's repr: it holds the start command

    def test_no_gpu_model_to_take_a_task_is_a_verbose_line_and_never_the_refusals_words(self):
        self.verbose()
        with mock.patch.object(router, "rank", return_value=[]):
            top, why = router.choose("significant", task_name="t-none", role="significant")
        self.assertIsNone(top)
        self.assertTrue(why.startswith("no GPU model"), why)   # wb start's to print
        self.assertEqual([d for d in self.detail("router") if d.startswith("no GPU")],
                         ["no GPU model can take it size=significant role=significant task=t-none candidates=0 can_run=0"])

    def test_a_tasks_knobs_are_a_verbose_line(self):
        t = self.task()
        self.verbose()
        tuning.tune(t, "ollama/coder", 32768, {"fresh_at": 0.6}, fixed={"self_review": 0})
        got = [d for d in self.detail("router") if d.startswith("knobs fixed")]
        self.assertEqual(len(got), 1, self.detail("router"))
        self.assertRegex(got[0], r'^knobs fixed task=t-log model=ollama/coder window=32768 knobs="[^"]*self_review:0[^"]*" '
                                 r'(explored=\S+ )?set_by_caller=self_review ceilings=fresh_at:0\.6$')
        tuning.tune(t, "ollama/coder", 32768)                # fixed once: nothing said again
        self.assertEqual(len([d for d in self.detail("router") if d.startswith("knobs fixed")]), 1)


    def test_measured_speeds_and_limits_are_verbose_lines_by_their_counts(self):
        self.verbose()
        router._record_api_speed("zen/coder", [40.0, 42.0], [0.8])
        router.record_read_bound("ollama/coder", 900)
        m = models.discover()["ollama/qwen3.8-27b"]
        for _ in range(2):                                   # the pane asks as it draws: said when they change
            limits = router.budgets(m)
        self.assertEqual(self.detail("router"), [
            "speed recorded model=zen/coder write_samples=2 ttft_samples=1 api=True",
            "read speed's bound recorded model=ollama/coder tok_s=900",
            f"limits model=ollama/qwen3.8-27b think={limits['think']}s silence={limits['silence']}s round={limits['round']}s"])

    def test_the_providers_keys_that_cannot_be_read_are_a_verbose_line_and_no_api_choice_is_named(self):
        self.verbose()
        with mock.patch.object(routes, "read", return_value={"use": "both"}), \
                mock.patch.object(models, "connected", side_effect=RuntimeError(f"opencode auth list: {tc.LONG_RUN}")):
            self.assertEqual(router.api_choice("trivial"), "")
        self.assertEqual(self.detail("router"), ["the providers' keys not read: no API choice named "
                                                 'err="RuntimeError: opencode auth list: [redacted]"'])
        self.clean()

    def test_a_gpu_models_measured_speed_is_a_verbose_line_by_its_counts(self):
        self.verbose()
        with mock.patch.object(router, "speed_samples", return_value={"write": [40.0], "read": [900.0, 800.0], "ttft": []}):
            router.record_speed("ollama/coder", [{"role": "user", "text": PRIVATE}], api=False)
        self.assertEqual(self.detail("router"), ["speed recorded model=ollama/coder write_samples=1 read_samples=2"])
        self.clean()


class Routes(Lines):
    def test_a_role_change_is_logged_by_its_roles_keys_and_ids_and_never_the_users_words(self):
        with routes.editing(lenient=True) as held:
            doc = routes.normalize(held[0])
            doc["roles"]["sprites"] = {**routes.default_role(), "custom": True, "label": tc.TITLE, "about": PRIVATE,
                                       "gpu": "ollama/coder", "gpu_by": "claude", "gpu_ts": 5.0}
            doc["roles"]["trivial"]["thinking"] = "on"
            doc["day_usd"] = 5
            held[0].clear()
            held[0].update(doc)
        self.assertEqual(self.normal("routes"), ['roles changed roles=trivial added=sprites keys=thinking '
                                                 'now="sprites: GPU ollama/coder; trivial: GPU" by=claude cap=$5'])
        # the write itself is no second normal line (the 2026-12-07 merge: a role's change was said
        # by its part and by the store's write): verbose, the file alone
        self.assertEqual(self.normal("store"), [])
        self.verbose()
        routes.write({**routes.read(), "day_usd": 6})
        self.assertEqual((self.normal("routes")[1:], self.detail("store")),
                         (["roles changed cap=$6"], [f"config written file={console.where(routes.path())}"]))
        console.set_level("normal", by="test")
        with self.assertRaises(KeyError):                    # nothing written: nothing said
            with routes.editing():
                raise KeyError("unchanged")
        self.assertEqual(len(self.normal("routes")), 2)
        self.clean()

    def test_a_roles_file_that_cannot_be_read_is_said_once_when_the_defaults_stand_in(self):
        routes.path().write_text(f'{{"roles": {{"trivial": {{"label": "{PRIVATE}"')
        self.assertEqual(routes.label("sprites"), "sprites")
        self.assertEqual(routes.used_for("trivial"), routes.USED_FOR["trivial"])
        self.assertFalse(routes.agents_gpu())
        self.assertEqual(self.normal("routes"), ["routes.json can't be read: the built-in defaults stand in "
                                                 f'file={console.where(routes.path())} why="not JSON"'])
        self.clean()

    def test_an_approval_for_another_change_is_logged_by_which_parts_differ(self):
        store.write_json(store.home() / routes.ROUTE_OK, {"at": time.time(), "argv": ["route", "trivial", "--api", PRIVATE],
                                                           "change": tc.NOTE})
        self.assertIsNone(routes.approved({"argv": ["route", "trivial", "gpu"], "change": tc.NOTE}))
        self.assertEqual(self.normal("routes"), ["approval taken, and not for this change differs=argv"])
        self.clean()

    def test_a_start_resolved_or_refused_is_a_verbose_line_without_the_refusals_words(self):
        m, _, _, routed = routes.resolve("significant", "significant", None, name="t-start")
        self.assertEqual(self.lines(), [])                   # at normal: nothing (wb start's own record says it)
        self.verbose()
        routes.resolve("significant", "significant", None, name="t-start")
        with self.assertRaises(routes.Refused):
            routes.resolve("significant", "significant", "no-such-model-" + tc.ONE_WORD.lower(), name="t-start")
        got = self.detail("routes")
        self.assertIn(f"resolved role=significant size=significant task=t-start model={m.id} via=gpu thinking=off "
                      "available=True resident=True", got)
        self.assertIn("start refused role=significant size=significant task=t-start "
                      f"asked_for=no-such-model-{tc.ONE_WORD.lower()} exit=1", got)

    def test_a_job_no_role_fits_is_a_verbose_line_with_the_size_of_its_words(self):
        self.verbose()
        row = roster.record_seen("sprites", PRIVATE, makes="image")
        self.assertEqual(row["what"], PRIVATE)               # the tally keeps the words; the log their size
        self.assertEqual(self.detail("routes"), [f'a job no role fits, tallied kind=sprites by=terminal makes=image '
                                                 f'what="{console.size(PRIVATE)}"'])
        self.clean()

    def test_a_roles_file_that_is_not_utf8_is_named_so_and_one_started_over_is_said(self):
        routes.path().write_bytes(b"\xff\xfe{")
        self.assertEqual(routes.label("sprites"), "sprites")
        self.assertEqual(self.normal("routes"), ["routes.json can't be read: the built-in defaults stand in "
                                                 f'file={console.where(routes.path())} why="not UTF-8"'])
        with routes.editing(lenient=True) as held:           # a change made over it starts from the defaults
            self.assertEqual(held[1], "not UTF-8")
        self.assertEqual(json.loads(routes.path().read_text())["roles"]["trivial"]["via"], "gpu")
        self.assertEqual(self.normal("routes")[1:], ['roles changed started_over="the file could not be read"'])

    def test_a_fallback_taken_or_not_is_a_verbose_line_and_never_the_line_saying_why(self):
        doc = routes.normalize({})
        doc["roles"]["trivial"].update(via="api", api="zen/coder", fallback=routes.FALLBACK_GPU)
        primary = self.model("zen/coder", engine="api", kind="api")
        taken = (models.discover()["ollama/qwen3.8-27b"], {"available": True}, "", {"via": "gpu"})
        self.verbose()
        for answer in (taken, f"its fallback can't take it either: {UPSTREAM}", ""):
            with mock.patch.object(routes, "_fallback_pick", return_value=answer):
                self.assertEqual(routes.fallback_pick(doc, "trivial", "trivial", (), "t-fb", primary), answer)   # handed on as it is
        self.assertEqual([d for d in self.detail("routes") if d.startswith("fallback")], [
            "fallback role=trivial task=t-fb size=trivial primary=zen/coder fallback=gpu picked=ollama/qwen3.8-27b taken=True",
            "fallback role=trivial task=t-fb size=trivial primary=zen/coder fallback=gpu taken=False"])   # a role with none: no line
        self.clean()

    def test_a_roles_record_arguing_for_another_model_is_a_verbose_line_and_so_is_the_result_that_tipped_it(self):
        doc = routes.normalize({})
        rows = [{"task": "t-1", "role": "trivial"}, {"task": "t-2", "role": "trivial"}]
        prop = {"role": "trivial", "frm": "ollama/a", "to": "ollama/b", "kind": "learn", "line": PRIVATE,
                "command": f"wb route trivial ollama/b --learned '{tc.NOTE}'"}
        self.verbose()
        with mock.patch.object(roster, "_proposals", return_value=[prop]):
            self.assertEqual(roster.learn(doc, rows, lines={}), [prop])
        with mock.patch.object(roster, "_proposals", side_effect=[[prop], []]):
            self.assertEqual(roster.tipped(rows[-1], doc, rows, lines={}),
                             "note: the trivial role's record now argues for ollama/b: wb route learn")
        with mock.patch.object(roster, "_proposals", side_effect=[[prop], [prop]]):   # it argued so before this result too
            self.assertEqual(roster.tipped(rows[-1], doc, rows, lines={}), "")
        self.assertEqual(self.detail("routes"), [
            "a role's record argues for another model role=trivial frm=ollama/a to=ollama/b kind=learn rows=2",
            "a task's result tipped its role's record role=trivial task=t-2 frm=ollama/a to=ollama/b kind=learn"])
        self.clean()


class Completion(Lines):
    def test_a_tab_through_these_modules_never_loads_the_log_even_over_broken_files(self):
        # the design's hard constraint (2026-12-06): completion.live reads the config through
        # models, the roles through routes and the tasks through store at every TAB, and must not
        # import console.py nor gain a line: so each of them imports it only where a line is said
        self.verbose()
        self.task().set_status(phase="queued")
        routes.path().write_text("{not json")
        models.hosted_path().write_text("{not json either")
        before = self.text()
        code = ("import sys\nfrom workbench.completion import live\n"
                "for kind in ('models', 'roles', 'tasks', 'cards', 'skills'):\n    live([kind])\n"
                "print([m for m in ('workbench.console', 'workbench.cli') if m in sys.modules])")
        ran = subprocess.run([sys.executable, "-X", "utf8", "-c", code], cwd=tc.ROOT, capture_output=True, text=True, timeout=120)
        self.assertEqual(ran.stderr, "")
        self.assertEqual(ran.stdout.splitlines()[-1], "[]")
        self.assertIn("ollama/qwen3.8-27b", ran.stdout)      # it did read them
        self.assertIn("t-log", ran.stdout)
        self.assertEqual(self.text(), before)


class Stops(Lines):
    def test_a_stop_that_lands_inside_a_log_line_is_never_swallowed(self):
        # wb optimize's stop is an Exception its SIGTERM handler raises wherever the driver is
        # (optimize.Stopped), and it is sent once. The lines said at every poll of free_gpu,
        # released and fit were wrapped in `except Exception`, which swallowed one that landed
        # there: the driver measured on with the GPU held (the review of 2026-12-06)
        def stop(*a, **k):
            raise optimize.Stopped("stopped (wb optimize stop, or a task wanted the GPU)")

        class Key:
            def __hash__(self):
                stop()
        with mock.patch.object(console, "verbose", stop), self.assertRaises(optimize.Stopped):
            hardware._run("true")                            # hardware._ran: every GPU reading
        with mock.patch.object(console, "err", stop), self.assertRaises(optimize.Stopped):
            models._child(["ps", "-o", "lstart=", "-p", "1"], 0.0, err=OSError("gone"), poll=True)
        with mock.patch.object(store, "news", stop), self.assertRaises(optimize.Stopped):
            models._asked(console, "http://127.0.0.1:9/api/ps", "http://127.0.0.1:9/api/ps", 0.0, True, status=200)
        with mock.patch.object(console, "secret", stop), self.assertRaises(optimize.Stopped):
            models._secret("a-key-of-some-length-1")
        with self.assertRaises(optimize.Stopped):
            store.news(Key(), 1)
        with mock.patch.object(console, "say", stop), self.assertRaises(optimize.Stopped):
            routes.defaulted(routes.RoutesError("not UTF-8"))
        with mock.patch.object(console, "say", stop), self.assertRaises(optimize.Stopped):
            routes._written({}, {"use": "api"})
        with mock.patch.object(console, "verbose", stop), mock.patch.object(routes, "_fallback_pick", return_value="it can't"), \
                self.assertRaises(optimize.Stopped):
            routes.fallback_pick(routes.normalize({}), "trivial", "trivial", (), "t", None)
        with mock.patch.object(console, "verbose", stop), self.assertRaises(optimize.Stopped):
            routes._resolved("trivial", "trivial", None, "t", "roles", got=(None, {}, "", {}))

    def test_what_a_lines_own_arguments_raise_is_a_line_lost_and_never_a_reading(self):
        self.verbose()
        with mock.patch.object(console, "argv", side_effect=TypeError("no list of words")):
            self.assertEqual(hardware._run(sys.executable, "-c", "print('read')"), "read")
            models._child(["ps"], 0.0, exit=0)
        models._child(None, 0.0, exit=1, loud=True)          # no command line to say: nothing raised
        with mock.patch.object(models, "_shown", side_effect=ValueError("no URL")):
            models._asked(console, None, None, 0.0, True, status=200)
        self.assertEqual(store.news(["unhashable"], 1), 0)
        routes._written({"roles": None}, {"roles": 7})
        routes._resolved("trivial", "trivial", None, "t", "roles", got=None)
        self.assertEqual([b for b in self.bodies() if b.startswith(("N gpu", "N models", "N routes"))], [])


class Canary(Lines):
    def test_no_secret_or_private_text_reaches_the_log_through_these_files_at_verbose(self):
        # the design's NEVER (2026-12-06): verbose adds events, never payloads. Each canary goes
        # the way real ones do: a status text, a notice, a config, a provider's answer, a child's
        # output, a command the user wrote, a URL
        self.verbose()
        self.plant()
        t = self.task(model="ollama/coder")
        t.set_status(phase="running", last=PRIVATE, round=1)
        t.set_status(phase="stuck", last=f"opencode said: {tc.MESSAGE} {KEY}", guard="silence")
        t.notify("stuck", f"{PRIVATE} {tc.CHAT_TOKEN} {tc.ENV_SECRET}", cause="agent")
        t.event({"ts": store.now(), "kind": "text", "text": tc.MESSAGE})
        models.note_api("openrouter", "unreachable", f"503 {UPSTREAM} {tc.ROUTER_KEY} {tc.LONG_RUN}")
        models.note_api("openrouter", "ok")
        models.set_override("srv/coder", "stop", f"curl -H 'Authorization: Bearer {tc.BEARER}' http://x/stop?token={tc.QUERY_TOKEN}")
        models.write_entry("ollama", "coder", {"name": tc.TITLE, "options": {"apiKey": KEY, "headers": {"X": tc.HEADER}}})
        with mock.patch.object(runner, "opencode_bin", lambda: [sys.executable, "-c", f"import sys; print({tc.REGISTERED!r}); "
                                                                f"sys.stderr.write({tc.GITLAB_TOKEN!r}); sys.exit(2)"]), \
                redirect_stderr(io.StringIO()):              # models' own line on stderr, as before
            models._opencode_json("auth", "list")
            models._exported_key("prov")
        hardware._run(sys.executable, "-c", f"print({tc.COOKIE!r})")
        with routes.editing(lenient=True) as held:
            held[0]["roles"]["mine"] = {**routes.default_role(), "custom": True, "label": tc.TITLE, "about": tc.NOTE,
                                        "said": f"mine: added, {tc.TITLE}, used for {tc.NOTE}"}
        roster.record_seen("mine", f"{PRIVATE} {tc.NOTE}")
        said = []
        tee = models._teed(said.append)
        tee(f"loading coder from https://deploy:{tc.URL_PASSWORD}@box.example/v1")   # a word a say could carry
        self.assertEqual(len(said), 1)
        self.assertGreater(len(self.lines()), 12)            # the paths did write
        self.clean()
