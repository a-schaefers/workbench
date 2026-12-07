"""The operator's log (console.py, the design of 2026-12-06) in the media engines, the online
services, wb optimize, wb bench, wb verify, the OpenCode plugin's install, wb top and the
completion files: what each says at normal, what verbose adds, and what never reaches the log at
either level: a prompt, a text, a file name made from one, an engine's output, a listener's
words, a server's reply, a key, a URL's userinfo or query, a test's output."""
import base64
import contextlib
import http.server
import io
import json
import os
import subprocess
import sys
import threading
import urllib.error
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from workbench import (audio, bench, cli, completion, console, hardware, images, media, models, ocplugin, optimize,
                       services, store, top, verify, videos)
from tests import test_console as tc   # the modules: their test classes would run here too
from tests import test_workbench as tw

# Every one made up for this file. None may reach the log.
PROMPT = "CANARY-PROMPT a quiet harbour at dawn, in the user's own words"
TEXT = "CANARY-TEXT the lines the user wants spoken"
ENGINE_SAID = "CANARY-ENGINE what the engine printed"
HEARD = "CANARY-HEARD what the listener heard"
REPLY = "CANARY-REPLY the server's own words"
TEST_SAID = "CANARY-TEST what the task's tests printed"
ENGINE_KEY = "canaryEngineKey-no-shape-41"            # by value only: an engine entry's `key`
LOGIN_KEY = "canaryLoginKey-no-shape-52"              # by value only: from the login shell
ENV_KEY = "canaryEnvKey-no-shape-63"                  # by value only: this environment's
URL_PASSWORD, QUERY_KEY = "canaryUrlPass7", "canaryQueryKey8"
CANARIES = (PROMPT, TEXT, ENGINE_SAID, HEARD, REPLY, TEST_SAID, ENGINE_KEY, LOGIN_KEY, ENV_KEY, URL_PASSWORD,
            QUERY_KEY, "CANARY", "canary-prompt", "canary-text")


class Log(tc.Log):
    """A test's own state directory, its log read back, and the canaries looked for in it."""

    def setUp(self):
        super().setUp()
        tmp = Path(self.tmp.name)
        # the engine files: the test's own, never the user's (Base names videos.json and services.json)
        os.environ.update(WB_IMAGES=str(tmp / "images.json"), WB_AUDIO=str(tmp / "audio.json"))
        # a key a test's engine or service held is this process's by value from then on
        # (media.known): never the next test's, where it would hide a leak
        self.addCleanup(lambda: [console._SECRETS.discard(c) for c in CANARIES])

    def write(self, var: str, doc: dict) -> None:
        Path(os.environ[var]).write_text(json.dumps(doc))

    # The parts this file is about. A test here reads their lines alone: counted among every
    # line of the log, a batch's lines broke as soon as the lease (`gpu`), a config's write
    # (`store`) and a git child (`git`) spoke beside them (the 2026-12-07 merge). The canary
    # checks (clean) still read the WHOLE log, whoever wrote it.
    PARTS = ("media", "services", "optimize", "bench", "verify", "plugin", "top", "completion")

    def _mine(self, level: str) -> list[str]:
        return [b[2:] for b in self.bodies() if b.startswith(tuple(f"{level} {p} " for p in self.PARTS))]

    def normal(self) -> list[str]:
        """The normal lines of the parts under test (PARTS), each from its src on."""
        return self._mine("N")

    def detailed(self) -> list[str]:
        """Their verbose lines."""
        return self._mine("V")

    def line(self, start: str, of: list[str] | None = None) -> str:
        """The one line that starts so."""
        found = [b for b in (self.normal() if of is None else of) if b.startswith(start)]
        self.assertEqual(len(found), 1, f"{start!r} in:\n" + "\n".join(self.bodies()))
        return found[0]

    def clean(self) -> None:
        """No canary in the log, in any case of its letters (a file's name is the prompt's first
        words, lower-cased)."""
        text = self.text()
        for c in CANARIES:
            self.assertNotIn(c.lower(), text.lower())

    def script(self, name: str, body: str) -> str:
        """A program of the test's own, as an engine's command names it."""
        p = Path(self.tmp.name) / name
        p.write_text(body)
        return f"{sys.executable} {p}"

    def painter(self, name: str = "paint.py") -> str:
        """An image engine: a whole PNG at {out}, and its own words (the prompt it was given)."""
        return self.script(name, "import sys\na = sys.argv[1:]\n"
                           f"open(a[a.index('-o') + 1], 'wb').write({tw.image_png(640, 360)!r})\n"
                           f"print({ENGINE_SAID!r}, a[a.index('-p') + 1])\n") + " -p {prompt} -o {out} --seed {seed}"

    def server(self, answer):
        """A url engine on a port of this machine: ``answer(handler)`` returns (status, body) for
        each request. Its address, and each request's (method, path) as it came."""
        seen: list = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def _do(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                seen.append((self.command, self.path))
                status, body = answer(self)
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            do_GET = do_POST = _do

            def log_message(self, *a):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        srv.daemon_threads = True
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close(), thread.join()))
        return f"http://127.0.0.1:{srv.server_address[1]}", seen


class Engines(Log):
    def test_an_image_batch_says_its_start_each_image_and_its_end_and_never_the_prompt(self):
        # the design's NORMAL (2026-12-06): a generation's life was a line on the caller's stdout
        # and a sidecar, and the log had none of it
        self.write("WB_IMAGES", {"fake": {"command": self.painter()}})
        out = Path(self.tmp.name) / "made"
        made = images.generate(PROMPT, out, n=2, seed=5, say=lambda m: None)
        self.assertEqual([p.name for p in made], ["canary-prompt-a-quiet-harbour-at-5.png",
                                                  "canary-prompt-a-quiet-harbour-at-6.png"])
        self.assertIn(PROMPT, (out / "engine.log").read_text())     # the engine's own log keeps its words
        self.assertEqual(self.normal(), [
            "media image batch started engine=fake n=2 runs=gpu",
            f"media image made engine=fake n=1/2 s={self.secs(made[0])} seed=5 format=png size=640x360 "
            f"dir={console.where(out)}",
            f"media image made engine=fake n=2/2 s={self.secs(made[1])} seed=6 format=png size=640x360 "
            f"dir={console.where(out)}",
            self.line("media image batch done engine=fake made=2/2 s=")])
        self.assertEqual(self.detailed(), [])                       # verbose adds events, and only when asked
        self.clean()

    def secs(self, image: Path):
        return json.loads(image.with_suffix(".json").read_text())["secs"]

    def test_an_engines_child_is_one_verbose_line_with_its_template_never_its_filled_argv(self):
        # media.run_group is the choke point of every engine's child, and its argv is the filled
        # one: the prompt is a word of it (the design's NEVER, 2026-12-06)
        self.write("WB_IMAGES", {"fake": {"command": self.painter()}})
        self.verbose()
        images.generate(PROMPT, Path(self.tmp.name) / "made", n=1, seed=5, say=lambda m: None)
        child = self.line("media child: engine fake: ", self.detailed())
        self.assertIn(" -p {prompt} -o {out} --seed {seed} exit=0 ms=", child)   # as images.json writes it
        self.clean()

    def test_a_failed_engine_ends_its_batch_failed_without_a_word_of_its_output(self):
        said = self.script("bad.py", f"import sys\nprint({ENGINE_SAID!r})\nsys.exit(3)\n")
        self.write("WB_IMAGES", {"bad": {"command": f"{said} {{prompt}} {{out}}"}})
        with self.assertRaises(RuntimeError) as got:
            images.generate(PROMPT, Path(self.tmp.name) / "made", n=1, say=lambda m: None)
        self.assertIn(ENGINE_SAID, str(got.exception))              # the caller's error is as it was
        self.assertEqual(self.normal()[0], "media image batch started engine=bad n=1 runs=gpu")
        failed = self.line("media image batch failed engine=bad made=0/1 s=")
        self.assertIn('why="RuntimeError: the engine exited 3 without an image:"', failed)
        self.assertEqual(len(self.normal()), 2)                     # its failure once: the batch's end says it
        self.clean()

    def test_a_refusal_before_any_engine_runs_is_a_batch_refused(self):
        self.write("WB_IMAGES", {"fake": {"command": self.painter()}})
        with self.assertRaises(KeyError):
            images.generate(PROMPT, Path(self.tmp.name) / "made", name="nosuch", say=lambda m: None)
        self.assertIn("no image engine 'nosuch'", self.line("media image batch refused made=0/4 s="))
        self.clean()

    def test_a_child_that_times_out_or_cannot_start_is_a_normal_line_naming_its_program_alone(self):
        # what a non-zero exit means is its caller's to say; a child cut at its limit, or one that
        # never started, is a failure whoever ran it. Nobody described this one: its name alone
        with self.assertRaises(subprocess.TimeoutExpired):
            media.run_group([sys.executable, "-c", "import time; time.sleep(600)", PROMPT], 0.3)
        name = os.path.basename(sys.executable)
        self.assertIn(f"media child timed out, its group killed: {name} limit_s=0.3 ms=", self.normal()[0])
        with self.assertRaises(OSError):
            media.run_group([str(Path(self.tmp.name) / "no-such-engine"), PROMPT], 5, src="bench")
        self.assertIn("bench child could not start: no-such-engine why=", self.normal()[1])
        self.assertIn("[Errno 2]", self.normal()[1])
        # quiet: the caller says that outcome in a line of its own, and this one is verbose
        with self.assertRaises(OSError):
            media.run_group([str(Path(self.tmp.name) / "no-such-engine"), PROMPT], 5, quiet=True)
        self.assertEqual(len(self.normal()), 2)
        self.verbose()
        with self.assertRaises(OSError):
            media.run_group([str(Path(self.tmp.name) / "no-such-engine"), PROMPT], 5, quiet=True)
        self.assertEqual(len(self.line("media child could not start: no-such-engine", self.detailed())) > 0, True)
        media.run_group([sys.executable, "-c", "raise SystemExit(4)", PROMPT], 30)
        self.assertIn(f"media child: {name} exit=4 ms=", self.detailed()[-1])   # an exit is verbose
        self.clean()

    def test_a_child_whose_caller_says_its_own_line_gets_none_from_here(self):
        # the 2026-12-07 merge: models' and the keyhole's OpenCode calls, a schedule's driver and
        # the decision model's command pass here for the group kill and each says its child at its
        # own choke point, so every one was said twice, the second time as `media child: opencode`
        self.verbose()
        before, medias = len(self.lines()), len(self.lines("media"))
        media.run_group([sys.executable, "-c", "raise SystemExit(4)", PROMPT], 30, src=None)
        with self.assertRaises(subprocess.TimeoutExpired):
            media.run_group([sys.executable, "-c", "import time; time.sleep(600)", PROMPT], 0.3, src=None)
        with self.assertRaises(OSError):
            media.run_group([str(Path(self.tmp.name) / "no-such-engine"), PROMPT], 5, src=None)
        self.assertEqual(self.lines()[before:], [])
        # OpenCode's catalog read, as models asks it: models' line alone, no word of media's
        os.environ["WB_OPENCODE_BIN"] = f"{sys.executable} -c pass"  # it prints nothing: no JSON
        store._TOLD.clear()
        self.addCleanup(store._TOLD.clear)
        self.assertEqual(models._opencode_json("models", "--json")[0], None)
        said = [b for b in self.bodies()[before:] if " -c <4 chars> models --json --standalone" in b or "child" in b]
        self.assertEqual(len(said), 1, self.bodies()[before:])
        self.assertRegex(said[0], r"^V models \S*python\S* -c <4 chars> models --json --standalone exit=0 ms=\d+$")
        self.assertEqual(self.lines("media")[medias:], [])

    def test_a_url_engines_call_says_its_host_and_path_never_its_key_its_query_or_the_reply(self):
        # media.post is the choke point of every engine's POST. The design's NEVER (2026-12-06): a
        # key, a query string, a request or a response body
        png = base64.b64encode(tw.image_png(640, 360)).decode()

        def answer(h):
            if h.command == "GET":                                  # the probe: something answers
                return 404, b"{}"
            if "broken" in h.path:                                  # a 401 quotes the key it refused
                return 500, json.dumps({"error": f"{REPLY}: bad key {h.headers.get('Authorization')}"}).encode()
            return 200, json.dumps({"data": [{"b64_json": png}]}).encode()

        root, seen = self.server(answer)
        self.write("WB_IMAGES", {
            "srv": {"url": f"{root}/v1/images/generations?key={QUERY_KEY}", "key": ENGINE_KEY, "gpu": False},
            "broken": {"url": f"{root}/v1/broken?key={QUERY_KEY}", "key": ENGINE_KEY, "gpu": False}})
        self.verbose()
        images.generate(PROMPT, Path(self.tmp.name) / "made", n=1, name="srv", say=lambda m: None)
        self.assertIn(("POST", f"/v1/images/generations?key={QUERY_KEY}"), seen)   # the query went, as written
        self.assertIn(f"media POST host={root} path=/v1/images/generations status=200 bytes=",
                      self.line("media POST host=", self.detailed()))
        self.assertIn(f"media probe host={root} status=404 ms=", self.line("media probe host=", self.detailed()))
        with self.assertRaises(RuntimeError) as got:
            images.generate(PROMPT, Path(self.tmp.name) / "made", n=1, name="broken", say=lambda m: None)
        # the caller's error keeps the server's words, without the URL's query and without the key
        self.assertIn(f"{root}/v1/broken answered HTTP 500: ", str(got.exception))
        self.assertIn(REPLY, str(got.exception))
        self.assertIn("Bearer [key]", str(got.exception))
        for secret in (QUERY_KEY, ENGINE_KEY):
            self.assertNotIn(secret, str(got.exception))
        self.assertIn(f"media POST failed host={root} path=/v1/broken status=500 ms=", self.line("media POST failed"))
        self.assertIn(f'why="HTTP 500 from {root}"', self.line("media image batch failed engine=broken"))
        # the entry's key has no shape: it is this process's by value once it was sent (media.auth),
        # so a line that carried it would not. A local server's plain word is no secret
        media.known("ollama")
        console.say("media", f"a careless line with {ENGINE_KEY} for the ollama server")
        self.assertIn("media a careless line with [redacted] for the ollama server", self.normal())
        self.clean()

    def test_a_url_with_a_password_or_a_query_is_shown_without_them(self):
        # the readers of the design (2026-12-06): an engine's url was printed whole in each
        # failure's line, on stderr and in a generator task's status and notice
        url = f"https://deploy:{URL_PASSWORD}@images.example:8443/v1/images/generations?key={QUERY_KEY}#frag"
        self.assertEqual(media.shown(url), "https://images.example:8443/v1/images/generations")
        self.assertEqual(media.host(url), "https://images.example:8443")
        for plain in ("http://127.0.0.1:8188/prompt", "http://[::1]:7860/sdapi/v1/txt2img", "http://h/a@b"):
            self.assertEqual(media.shown(plain), plain)             # every other byte as the entry has it
        self.assertEqual(media.host("not a url"), "")
        said: list = []
        with mock.patch.object(media, "post", side_effect=RuntimeError("boom")):
            media.unload([{"unload": url}], said.append, "image")
        self.assertEqual(said, ["couldn't unload the image server (https://images.example:8443/v1/images/generations"
                                ": boom); it may still hold GPU memory"])
        self.assertEqual(self.normal(), ["media image server not unloaded: it may still hold GPU memory "
                                         'host=https://images.example:8443 why="RuntimeError: boom"'])
        said.clear()
        media.unload([{"unload": f"images.example/free?key={QUERY_KEY}"}], said.append, "image")   # no scheme
        self.assertTrue(self.normal()[1].endswith(" why=ValueError"), self.normal()[1])   # urllib's words are the URL
        e = {"url": url}
        with mock.patch.object(models, "_open", side_effect=urllib.error.URLError("down")):
            self.assertEqual(media.ready(e), "nothing answers at https://images.example:8443")
        # with no port, http.client refuses the URL by quoting `password@host`: in the error, which
        # said the reply was cut off, and it would be in the call's line
        bare = f"http://deploy:{URL_PASSWORD}@images.invalid/v1/images/generations"
        self.verbose()
        with self.assertRaises(RuntimeError) as got:
            media.post({}, bare, b"{}", "application/json", 5)
        self.assertEqual(str(got.exception), "http://images.invalid/v1/images/generations: the reply was cut off "
                                             "(InvalidURL(\"nonnumeric port: '[key]@images.invalid'\"))")
        self.assertIn("media POST failed host=http://images.invalid path=/v1/images/generations ms=",
                      self.line("media POST failed"))
        self.assertIn("why=InvalidURL", self.line("media POST failed"))
        self.assertEqual(media.ready({"url": bare}), "nothing answers at http://images.invalid")
        self.clean()

    def test_what_a_batch_says_of_an_error_never_names_a_candidates_file(self):
        # a candidate's file is named after the prompt's first words (media.slug): an OSError's
        # file, and the refusal that quotes the name, would have put them in the batch's end line
        name = f"{media.slug(PROMPT, 'image')}-5"
        full = OSError(28, "No space left on device", f"/made/{name}.png")
        self.assertEqual(media.why(full), "OSError: [Errno 28] No space left on device")
        out = Path(self.tmp.name) / "made"
        out.mkdir()
        with mock.patch.object(media, "range", lambda *a: (), create=True), self.assertRaises(RuntimeError) as got:
            media.free(out, name, ".png")
        self.assertIn(f"holds 9,999 files named {name}", str(got.exception))     # the caller's error, as it was
        self.assertEqual(media.why(got.exception), "the output directory holds 9,999 files of the candidate's name")
        with self.assertRaises(OSError), media.batch("image", 1) as log:
            log.engine("fake", {"command": "x {out}"})
            raise full
        self.assertIn('media image batch failed engine=fake made=0/1', self.normal()[-1])
        self.assertIn('why="OSError: [Errno 28] No space left on device"', self.normal()[-1])
        self.clean()

    def test_an_unload_and_a_new_default_are_each_one_normal_line(self):
        root, seen = self.server(lambda h: (200, b"{}"))
        media.unload([{"unload": f"{root}/free", "unload_body": {"unload_models": True}}], lambda m: None, "image")
        self.assertEqual(seen, [("POST", "/free")])
        self.write("WB_IMAGES", {"fake": {"command": self.painter()}, "other": {"command": self.painter("o.py")}})
        self.assertEqual(images.set_default("other"), "default image engine: other")
        self.assertEqual(self.normal(), [
            f"media image server unloaded host={root}",
            f"media default engine set key=default name=other file={console.where(os.environ['WB_IMAGES'])}"])

    def listener(self, body: str) -> None:
        """A speech engine and a listener, each a program of the test's own."""
        tone = Path(self.tmp.name) / "tone.py"
        tone.write_text(tw.TONE)
        self.write("WB_AUDIO", {
            "voice": {"command": f"{sys.executable} {tone} --text {{text}} --out {{out}}", "kind": "speech",
                      "gpu": False},
            "ear": {"command": self.script("ear.py", body) + " {in}", "kind": "listen", "gpu": False}})

    def test_a_listener_that_fails_is_said_by_its_exit_never_by_its_words(self):
        # its stderr is quoted in the take's sidecar and in the caller's error: the recognised
        # words, or the request it echoed with a key in it (map-secrets, 2026-12-06)
        os.environ["MY_SERVICE_API_KEY"] = ENV_KEY
        self.listener(f"import os, sys\nprint({HEARD!r}, os.environ['MY_SERVICE_API_KEY'], file=sys.stderr)\n"
                      "sys.exit(2)\n")
        out = Path(self.tmp.name) / "made"
        made = audio.generate(TEXT, out, n=1, seed=5, say=lambda m: None)
        side = json.loads(made[0].with_suffix(".json").read_text())
        self.assertIn(f"listener ear exited 2: {HEARD} [key]", side["listen_error"])   # the key gone by value
        self.assertNotIn(ENV_KEY, (out / "engine.log").read_text())
        self.assertIn("[key]", (out / "engine.log").read_text())
        self.assertEqual(self.line("media listener failed"), "media listener failed engine=ear exit=2")
        self.assertIn("listened=failed", self.line("media audio made engine=voice n=1/1"))
        self.assertIn("media audio batch done engine=voice made=1/1", self.line("media audio batch done"))
        self.clean()

    def test_a_take_the_listener_heard_says_its_numbers_never_the_words(self):
        self.listener(f"print({TEXT!r})\n")
        self.verbose()
        made = audio.generate(TEXT, Path(self.tmp.name) / "made", n=1, seed=5, say=lambda m: None)
        self.assertEqual(json.loads(made[0].with_suffix(".json").read_text())["transcript"], TEXT)
        self.assertIn("kind=speech duration=1.5 wer=0.0", self.line("media audio made engine=voice n=1/1"))
        self.assertIn("{in} exit=0 ms=", self.line("media child: listener ear: ", self.detailed()))
        self.clean()

    def test_dictation_says_how_much_was_heard_and_a_missing_listener_never_the_words(self):
        clip = Path(self.tmp.name) / "clip.wav"
        clip.write_bytes(b"RIFF")
        self.write("WB_AUDIO", {})
        with self.assertRaises(LookupError):
            audio.hear(clip, say=lambda m: None)
        self.assertEqual(self.normal(), ["media dictation refused: no listener "
                                         f"file={console.where(os.environ['WB_AUDIO'])}"])
        self.listener(f"print({HEARD!r})\n")
        self.verbose()
        with mock.patch.object(audio, "_ffmpeg", return_value=None):   # with or without an ffmpeg here
            self.assertEqual(audio.hear(clip, say=lambda m: None), HEARD)
        heard = self.line("media dictation heard engine=ear ms=", self.detailed())
        self.assertIn(f'heard="{len(HEARD)} chars, 1 line" converted=no', heard)
        self.clean()

    def test_an_ffmpeg_that_cannot_run_is_said_as_it_is_read_as_missing(self):
        # audio._ffmpeg's and videos._run's None read as "no ffmpeg": a timeout said so too
        from workbench import videos
        clip = Path(self.tmp.name) / f"{media.slug(PROMPT, 'audio')}-5.wav"
        gone = subprocess.TimeoutExpired(["/usr/bin/ffmpeg", "-i", str(clip)], 300)
        with mock.patch.object(audio.shutil, "which", return_value="/usr/bin/ffmpeg"), \
                mock.patch.object(audio.subprocess, "run", side_effect=gone):
            self.assertIsNone(audio._ffmpeg("-i", str(clip)))
            self.assertIsNone(videos._run("ffprobe", str(clip)))
        self.assertEqual([b.split(" ms=")[0] for b in self.normal()], [
            'media ffmpeg did not run: read as no ffmpeg why="timed out after 300 s (ffmpeg)"',
            'media ffprobe did not run: read as no ffprobe why="timed out after 300 s (ffmpeg)"'])
        self.clean()                                                # a clip's name is the text's first words

    def test_a_video_batch_says_its_start_each_clip_and_its_end_and_never_the_prompt(self):
        # the review of the 2026-12-06 design: no test reached videos.generate's lines, and the
        # prompt and the clip's name (the prompt's first words) put in `video made` passed them all
        film = self.script("film.py", "import sys\na = sys.argv[1:]\n"
                           "open(a[a.index('-o') + 1], 'wb').write(b'\\x00\\x00\\x00\\x18ftypmp42' + bytes(64))\n"
                           f"print({ENGINE_SAID!r}, a[a.index('-p') + 1])\n") + " -p {prompt} -o {out} -t {seconds}"
        self.write("WB_VIDEOS", {"film": {"command": film, "gpu": False}})
        out = Path(self.tmp.name) / "made"
        measured = {"duration": 2.0, "width": 640, "height": 360}
        with mock.patch.object(videos, "probe", return_value=measured), \
                mock.patch.object(videos, "_exe", return_value=None):       # with or without an ffmpeg here
            made = videos.generate(PROMPT, out, n=2, seconds=2, seed=5, say=lambda m: None)
        self.assertEqual([p.name for p in made], ["canary-prompt-a-quiet-harbour-at-5.mp4",
                                                  "canary-prompt-a-quiet-harbour-at-6.mp4"])
        self.assertIn(PROMPT, (out / "engine.log").read_text())     # the engine's own log keeps its words
        self.assertEqual(json.loads(made[0].with_suffix(".json").read_text())["prompt"], PROMPT)   # and the sidecar
        self.assertEqual(self.normal(), [
            "media video batch started engine=film n=2 runs=off-gpu",
            f"media video made engine=film n=1/2 s={self.secs(made[0])} seed=5 format=mp4 duration=2.0 size=640x360 "
            f"frames_drawn=no dir={console.where(out)}",
            f"media video made engine=film n=2/2 s={self.secs(made[1])} seed=6 format=mp4 duration=2.0 size=640x360 "
            f"frames_drawn=no dir={console.where(out)}",
            self.line("media video batch done engine=film made=2/2 s=")])
        self.verbose()
        with mock.patch.object(videos, "probe", return_value=measured), \
                mock.patch.object(videos, "_exe", return_value=None):
            videos.generate(PROMPT, out, n=1, seconds=2, seed=9, say=lambda m: None)
        self.assertIn(" -p {prompt} -o {out} -t {seconds} exit=0 ms=",        # as videos.json writes it
                      self.line("media child: engine film: ", self.detailed()))
        self.clean()

    def box(self, **patched):
        """media.turns for a url engine on a made-up `wb remote` box with one Ollama model loaded."""
        m = mock.Mock(root=f"http://deploy:{URL_PASSWORD}@box.example:11434", engine="ollama")
        said: list = []
        with contextlib.ExitStack() as stack:
            for target, name, value in ((media, "boxes", [m]), (models, "pool", "box"), (models, "_fake", False),
                                        (models, "GpuLease", mock.MagicMock()), (models, "keep_loaded", set()),
                                        (models, "_ollama_loaded", ["tiny:7b"]), (models, "_kept_name", False),
                                        (models, "box_mine", []), (models, "_stamps", patched.get("stamps", {}))):
                stack.enter_context(mock.patch.object(target, name, value if isinstance(value, mock.MagicMock)
                                                      else mock.Mock(return_value=value)))
            stack.enter_context(mock.patch.object(models, "_post", side_effect=patched.get("post")))
            with media.turns("wb image", said.append, False, {"url": "http://box.example:8188/prompt"}):
                pass
        return said

    def test_a_boxs_model_unloaded_or_not_is_a_normal_line_by_its_kind_never_the_servers_words(self):
        # models._post's RuntimeError quotes the server's reply: `why=str(err)` here passed every
        # test (the review of the 2026-12-06 design)
        self.assertEqual(self.box(), ["unloading tiny:7b on http://box.example:11434"])   # the URL's password gone
        self.assertEqual(self.box(post=RuntimeError(f"HTTP 500 from the box: {REPLY}")),
                         ["unloading tiny:7b on http://box.example:11434"])
        self.assertEqual(self.normal(), [
            "media a box's model unloaded who=\"wb image\" model=tiny:7b host=http://box.example:11434",
            "media a box's model not unloaded: it may still be loaded there who=\"wb image\" model=tiny:7b "
            "host=http://box.example:11434 why=RuntimeError"])
        with self.assertRaises(RuntimeError) as got:                # without --wait another client's is never unloaded
            self.box(stamps={"x": 1})
        self.assertIn("tiny:7b on box.example is another client's", str(got.exception))
        self.assertEqual(self.normal()[2], "media refused: another client's model is loaded on the box "
                                           "who=\"wb image\" host=http://box.example:11434 models=1")
        self.verbose()
        self.box()
        self.assertEqual(self.line("media turns ", self.detailed()),
                         "media turns who=\"wb image\" engines=1 on_this_gpu=0 boxes=http://box.example:11434 wait=False")
        self.clean()

    def test_memory_still_being_released_and_a_group_that_cannot_be_killed_are_each_a_normal_line(self):
        said: list = []
        with mock.patch.object(models, "_fake", return_value=False), \
                mock.patch.object(models, "resident", return_value=[]), \
                mock.patch.object(models, "released", side_effect=[False, True]):
            media.settle(said.append, timeout=0)
            self.verbose()
            media.settle(said.append, timeout=0)
        self.assertEqual(said, ["the GPU's memory was still being released after 0 s; generating anyway"])
        self.assertEqual(self.normal(), ["media the GPU's memory was still being released; generating anyway limit_s=0"])
        self.assertIn("media the GPU's memory was released ms=", self.detailed()[-1])
        # a worker of an engine's wrapper may live on, holding the GPU: nothing else says so
        with mock.patch.object(store, "killpg", side_effect=PermissionError(1, "Operation not permitted")):
            media._kill_group(mock.Mock(pid=4242))
        with mock.patch.object(store, "killpg", side_effect=ProcessLookupError()):   # gone already: the usual end
            media._kill_group(mock.Mock(pid=4243))
        self.assertEqual(self.normal()[1:], ["media a child's group could not be killed: a worker of it may still run "
                                             "pid=4242 why=PermissionError"])

    def test_a_comfyui_workflow_stopped_before_it_finished_says_so_after_its_two_cancels(self):
        # it went on drawing on the GPU until /queue and /interrupt landed: the line follows them
        def answer(h):
            if h.command == "GET":                                  # a poll that fails ends the wait
                return 500, json.dumps({"error": REPLY}).encode()
            return 200, json.dumps({"prompt_id": "p1"}).encode()

        root, seen = self.server(answer)
        flow = Path(self.tmp.name) / "flow.json"
        flow.write_text(json.dumps({"1": {"class_type": "CLIPTextEncode", "inputs": {"text": "{prompt}"}}}))
        e = {"url": f"{root}/prompt", "api": "comfyui", "workflow": str(flow), "gpu": False}
        with self.assertRaises(RuntimeError) as got:
            images._comfyui(e, {"prompt": PROMPT, "seed": 5, "width": 64, "height": 64, "out": flow.with_suffix(".png")})
        self.assertEqual(str(got.exception), f"{root}/history/p1 answered HTTP 500")
        self.assertEqual(seen, [("POST", "/prompt"), ("GET", "/history/p1"), ("POST", "/queue"), ("POST", "/interrupt")])
        stopped = self.line("media comfyui: stopped before it finished; asked to drop it from its queue and interrupt it")
        self.assertIn(f" host={root} polls=1 ms=", stopped)
        self.assertTrue(stopped.endswith(" by=RuntimeError"), stopped)
        self.assertEqual(len(self.normal()), 2)                     # the poll that failed, then this
        self.assertIn(f"media GET failed host={root} path=/history/p1 status=500 ms=", self.normal()[0])
        self.clean()

    def test_the_image_servers_found_on_their_ports_are_one_verbose_line(self):
        found = [{"root": "http://127.0.0.1:8188", "api": "comfyui"}, None, {"root": "http://127.0.0.1:7860", "api": ""}]
        self.verbose()
        with mock.patch.object(models, "_fake", return_value=False), \
                mock.patch.object(models, "windows_host", return_value=None), \
                mock.patch.object(images, "_probe", side_effect=found):
            self.assertEqual(len(images.servers_here()), 2)
        self.assertEqual([b for b in self.detailed() if b.startswith("media ")],
                         ['media image servers on their default ports found=2 '
                          'at="http://127.0.0.1:8188(comfyui),http://127.0.0.1:7860(another api)"'])
        self.assertEqual(self.normal(), [])                         # a probe of every skill's look: never normal


ADAPTER = """import json, os, sys
if os.environ.get("PF_FAIL"):
    print("denied for key", os.environ.get("PIXELFORGE_API_KEY"), {said!r}, file=sys.stderr)
    sys.exit(1)
print(json.dumps([{{"id": "flux-x", "kind": "image"}}, {{"id": "motion-1", "kind": "video"}},
                  {{"id": "motion-2", "kind": "video"}}]))
"""


class Services(Log):
    def setUp(self):
        super().setUp()
        models_cmd = self.script("pixelforge.py", ADAPTER.format(said=ENGINE_SAID))
        self.write("WB_SERVICES", {"pixelforge": {"key": "PIXELFORGE_API_KEY", "models": f"{models_cmd} models",
                                                  "command": f"{models_cmd} gen {{model}} {{out}} {{prompt}}"}})
        self.new_process()
        self.addCleanup(self.new_process)

    def new_process(self) -> None:
        """What a wb process remembers of the services, forgotten: the next call is as a new
        command's (every wb command is a process of its own)."""
        for memo in (services._said_bad, services._login, services._login_env):
            memo.clear()
        services._said_login[0] = ""

    def said(self) -> list[str]:
        """The services' own normal lines."""
        return [b for b in self.normal() if b.startswith("services ")]

    def test_a_refresh_says_each_service_by_name_with_its_models_counted_or_why_not(self):
        # "a login refreshed or failed (the service's name, never a value)": the design, 2026-12-06
        os.environ["PIXELFORGE_API_KEY"] = ENV_KEY
        services.refresh()
        self.assertIn("services models listed service=pixelforge image=1 video=2 s=", self.normal()[0])
        with mock.patch.dict(os.environ, PF_FAIL="1"):
            row = services.refresh()["pixelforge"]
        self.assertIn(f"exited 1: denied for key [key] {ENGINE_SAID}", row["error"])   # the cache's own line, as before
        self.assertEqual(len(row["models"]), 3)                     # the last good list kept
        self.assertIn('services models not listed: the last list is kept service=pixelforge '
                      'why="the models command exited 1" s=', self.normal()[1])
        self.assertEqual(len(self.normal()), 2)
        self.verbose()
        services.refresh()
        self.assertIn("pixelforge.py models exit=0 ms=", self.line("services child: models of pixelforge: ", self.detailed()))
        self.clean()

    def login_shell(self, exports: str) -> None:
        """A made-up login shell (tests/test_services.py's): it greets, sets ``exports``, then runs
        the code as sh would."""
        shell = Path(self.tmp.name) / "loginsh"
        shell.write_text(f"#!/bin/sh\necho 'welcome back'\n{exports}\nshift\nexec /bin/sh -c \"$1\"\n")
        shell.chmod(0o755)
        for p in (mock.patch.dict(os.environ, SHELL=str(shell)),
                  mock.patch.object(services, "_login_off", return_value=False)):
            p.start()
            self.addCleanup(p.stop)

    def test_a_key_from_the_login_shell_is_said_by_its_variables_name_and_scrubbed_by_value(self):
        # services.py's contract: memory only, never written, logged or said. It has no shape, so
        # only its registration (console.secret) keeps it out of a line that would carry it
        self.login_shell(f"PIXELFORGE_API_KEY={LOGIN_KEY}; export PIXELFORGE_API_KEY")
        self.verbose()
        self.assertEqual(services.key_value("PIXELFORGE_API_KEY"), LOGIN_KEY)
        self.assertEqual(self.line("services a key read from the login shell", self.detailed()),
                         "services a key read from the login shell var=PIXELFORGE_API_KEY")
        self.assertIn("vars=", self.line("services the login shell's environment read", self.detailed()))
        self.assertIn("services child: login shell loginsh exit=0", self.line("services child: ", self.detailed()))
        console.say("media", f"a careless line with {LOGIN_KEY} in it", engine=LOGIN_KEY)
        self.assertIn("media a careless line with [redacted] in it engine=[redacted]", self.normal())
        # one set nowhere: every picker and listing asks, so that is verbose; an adapter about to
        # run without it is the normal line, by the variable's name
        self.assertIsNone(services.key_value("OTHER_SERVICE_API_KEY"))
        self.assertEqual([b for b in self.normal() if b.startswith("services ")], [])
        self.assertIn("services a key is set nowhere: neither this environment nor the login shell has it "
                      "var=OTHER_SERVICE_API_KEY", self.detailed())
        self.assertIsNone(services.env_for({"key": "OTHER_SERVICE_API_KEY", "models": "x", "command": "x {out}"}))
        self.assertEqual([b for b in self.normal() if b.startswith("services ")],
                         ["services an adapter runs without its key: neither this environment nor the login "
                          "shell has it var=OTHER_SERVICE_API_KEY"])
        self.clean()

    def test_a_login_shell_that_cannot_be_asked_is_verbose_at_each_ask_and_normal_where_an_adapter_runs_without_its_key(self):
        # the review of the 2026-12-06 design: "said when it changes" was one process's memory.
        # Every listing whose key is not in the environment asks (key_set), each wb command is a
        # process of its own, and three of them wrote three normal lines
        self.login_shell("exit 0")                                  # a startup file that ends the shell: no frame
        e = services.load()[0]["pixelforge"]
        for _ in range(3):                                          # three commands that list the engines
            self.new_process()
            self.assertIs(services.key_set(e), False)
        self.assertEqual(self.said(), [])
        self.verbose()
        self.new_process()
        self.assertIs(services.key_set(e), False)
        self.assertIn("services the login shell can't be asked for a key: it printed no environment; one exported "
                      "there reads as not set shell=", self.line("services the login shell can't", self.detailed()))
        self.assertEqual(self.said(), [])
        # where it costs, an adapter about to run without its key, the normal line names why
        self.new_process()
        self.assertIsNone(services.env_for(e))
        self.assertEqual(self.said(), ["services an adapter runs without its key: neither this environment nor the "
                                       'login shell has it var=PIXELFORGE_API_KEY login_shell="it printed no environment"'])

    def bad_entries(self) -> Path:
        cfg = Path(os.environ["WB_SERVICES"])
        cfg.write_text(json.dumps({"bad/name": {"models": "x", "command": "x {out}"},
                                   "noout": {"models": "x", "command": "x"}}))
        return cfg

    def test_a_services_file_that_cannot_be_used_is_never_a_normal_line_of_a_read(self):
        # services.load runs on every picker, listing and Settings read, and in `wb models --json`,
        # which Settings and the hosts' panes run as a child at each poll: one entry without {out}
        # was a normal line a poll (the review of the 2026-12-06 design)
        cfg = Path(os.environ["WB_SERVICES"])
        cfg.write_text("{ not json")
        for _ in range(3):                                          # three commands, each a new process
            self.new_process()
            self.assertEqual(services.load()[0], {})
            self.assertEqual(services.engines("image"), {})
            self.assertEqual(services.lines("image"), [])
        self.bad_entries()
        self.new_process()
        services.load()
        self.assertEqual(self.said(), [])
        self.verbose()                                              # verbose: once a change, in one process
        for _ in range(3):
            services.load()
        self.assertEqual([b for b in self.detailed() if b.startswith("services ")], [])   # said above, were it asked
        self.new_process()
        for _ in range(3):
            services.load()
            services.engines("image")
        skipped = [b for b in self.detailed() if b.startswith("services a service's entry is skipped")]
        self.assertEqual(len(skipped), 2)
        self.assertEqual(sum("name=noout" in b for b in skipped), 1)
        self.assertFalse(any("bad/name" in b for b in skipped))    # no service's name: counted, not said
        cfg.write_text("{ not json")
        services.load()
        self.assertIn("doesn't parse", self.line("services the services file can't be used file=", self.detailed()))
        self.assertEqual(self.said(), [])

    def test_two_real_commands_that_list_the_engines_write_no_normal_line_of_a_skipped_entry(self):
        # the same in two processes that are processes: nothing of this test's memory in them
        self.bad_entries()
        code = ("from workbench import services\nservices.load()\n"
                "print(services.engines('image'), services.lines('image'))")
        for _ in range(2):
            ran = subprocess.run([sys.executable, "-X", "utf8", "-c", code], cwd=tc.ROOT, capture_output=True,
                                 text=True, timeout=120)
            self.assertEqual((ran.returncode, ran.stdout, ran.stderr), (0, "{} []\n", ""))
        self.assertEqual(self.normal(), [])

    def test_wb_services_and_a_refresh_say_each_skipped_entry_at_normal_once_a_call(self):
        # where someone acts on the services, what is skipped is a normal line: `wb services`
        # printed it and nothing kept it; a refresh (the background one's streams are /dev/null)
        cfg = self.bad_entries()
        self.assertIn("  skipped noout: command needs {out}: where the generation is written", services.report())
        skipped = [b for b in self.said() if b.startswith("services a service's entry is skipped")]
        self.assertEqual(len(skipped), 2)
        self.assertEqual(sum("name=noout" in b for b in skipped), 1)
        self.assertIn(f"file={console.where(cfg)}", skipped[0])
        self.assertFalse(any("bad/name" in b for b in skipped))
        self.assertEqual(services.refresh(), {})
        self.assertEqual(len(self.said()), 4)                       # again: a call, never a read
        self.verbose()
        self.new_process()
        services.report()                                           # and never twice a call, at verbose either
        self.assertEqual(len(self.said()), 6)
        self.assertEqual([b for b in self.detailed() if "skipped" in b], [])
        cfg.write_text("[]")
        services.report()
        self.assertEqual(self.said()[-1], f"services the services file can't be used file={console.where(cfg)} "
                                          "why=\"isn't a JSON object\"")

    def test_the_background_refresh_says_its_start_and_a_crash_nobody_would_see(self):
        # its stdout and stderr are /dev/null (services.refresh_later): a crash there vanished
        with mock.patch.object(models, "_fake", return_value=False), \
                mock.patch.object(services, "_login_off", return_value=True), \
                mock.patch.object(services, "_spawned", False), \
                mock.patch.dict(os.environ, PIXELFORGE_API_KEY=ENV_KEY), \
                mock.patch.object(services.subprocess, "Popen") as popen:
            popen.return_value.pid = 4242
            self.assertTrue(services.refresh_later())
        self.assertEqual(self.normal(), ["services background refresh started services=pixelforge pid=4242"])
        with mock.patch.object(services, "refresh", side_effect=ValueError("a bug")), \
                mock.patch.dict(os.environ, PIXELFORGE_API_KEY=ENV_KEY), self.assertRaises(ValueError):
            services.refresh_stale()
        self.assertEqual(self.normal()[-1], 'services background refresh crashed why="ValueError: a bug"')
        self.clean()

    def test_a_key_an_own_engine_echoes_is_taken_out_of_its_engine_log(self):
        # only a service's model's log was scrubbed: a user's own adapter runs with the same keys
        os.environ["MY_SERVICE_API_KEY"] = ENV_KEY
        os.environ["SOME_FEATURE_TOKEN"] = "true"                   # a plain word there is no key: it stays
        log = Path(self.tmp.name) / "engine.log"
        log.write_text(f"it is true\nPOST /v1 Authorization: Bearer {ENV_KEY}\n")
        self.assertEqual(services.scrub({"command": "mine {out}"}, log),
                         "it is true\nPOST /v1 Authorization: Bearer [key]\n")
        self.assertEqual(log.read_text(), "it is true\nPOST /v1 Authorization: Bearer [key]\n")
        self.assertIn("services a key's value was taken out of an engine's log file=", self.normal()[0])
        self.clean()


class Optimize(Log):
    def run_main(self, fit, *argv):
        """optimize.main over one made-up model, its probes ``fit``'s."""
        m = mock.Mock(id="ollama/tiny:7b", root="http://127.0.0.1:11434", remote=False, engine="ollama")
        m.name = "tiny:7b"
        lease = mock.MagicMock()
        patches = (mock.patch.object(optimize, "candidates", return_value=[m]),
                   mock.patch.object(optimize, "fit", side_effect=fit),
                   mock.patch.object(optimize, "digest", return_value="d1"),
                   mock.patch.object(optimize, "remembered", return_value=[]),
                   mock.patch.object(optimize, "changed", return_value=""),
                   mock.patch.object(optimize.models, "GpuLease", return_value=lease),
                   mock.patch.object(optimize.models, "pool", return_value="gpu"),
                   mock.patch.object(optimize.models, "free_gpu"),
                   mock.patch.object(optimize.models, "ollama_show", return_value={"context_length": 32768}),
                   mock.patch.object(optimize.signal, "signal"),
                   mock.patch.object(sys, "argv", ["optimize", *argv]))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        with redirect_stdout(io.StringIO()) as out:
            try:
                optimize.main()
            finally:
                self.printed = out.getvalue()

    def test_a_run_says_its_start_each_model_and_its_end(self):
        # optimize.log had no start or end line and no time (the readers' map, 2026-12-06)
        row = {"window": 16384, "fits": 32768, "spill": None, "clamped": None, "tried": [{}, {}], "ts": 1}
        self.run_main(lambda m, trained: row, "--all")
        self.assertEqual(self.printed, "ollama/tiny:7b: measuring\n")           # optimize.log's line, as it was
        self.assertEqual(self.normal()[:3], [
            "optimize run began all=yes",
            "optimize measuring model=ollama/tiny:7b trained=32768",
            "optimize measured model=ollama/tiny:7b window=16384 fits=32768 loads=2"])
        self.assertIn("optimize run done models=1 loads=2 s=", self.normal()[3])
        self.assertEqual(optimize.state()["stopped"], None)

    def test_a_stop_and_a_model_that_could_not_be_measured_are_said(self):
        def refused(m, trained):
            raise RuntimeError(f"HTTP 500 at its load: {REPLY}")
        self.run_main(refused, "--all")
        self.assertIn(f"ollama/tiny:7b: not measured, its load failed: HTTP 500 at its load: {REPLY}", self.printed)
        self.assertEqual(self.line("optimize not measured"),            # the server's words stay in optimize.log
                         'optimize not measured model=ollama/tiny:7b outcome=failed '
                         'why="its load failed (RuntimeError)" retry_h=168')
        self.assertEqual(optimize.state()["skipped"]["ollama/tiny:7b"]["why"],
                         f"its load failed: HTTP 500 at its load: {REPLY}")       # the record, as it was
        self.clean()

        def stopped(m, trained):
            raise optimize.Stopped("stopped (wb optimize stop, or a task wanted the GPU)")
        self.run_main(stopped, "--all")
        self.assertIn('optimize run stopped why="stopped (wb optimize stop, or a task wanted the GPU)" models=0',
                      self.normal()[-1])
        self.assertEqual(optimize.state()["stopped"], "stopped (wb optimize stop, or a task wanted the GPU)")

    def test_a_crash_is_said_in_the_log_while_optimize_json_still_says_neither(self):
        # an exception that is neither Stopped nor RuntimeError: optimize.json's `stopped` stays
        # null (wb optimize report shows no failure), and until this line only optimize.log's
        # traceback told (the readers' map, 2026-12-06)
        def bug(m, trained):
            raise KeyError("size")
        with self.assertRaises(KeyError):
            self.run_main(bug, "--all")
        self.assertIn("optimize run crashed why=\"KeyError: 'size'\" models=0 loads=0 s=", self.normal()[-1])
        self.assertIsNone(optimize.state()["stopped"])

    def test_an_unasked_run_that_does_not_start_says_why_at_verbose(self):
        # --if-due answered [] alike for "not due", a task on the GPU and a driver on it
        self.verbose()
        with mock.patch.object(optimize, "candidates", return_value=[mock.Mock(id="a/b")]), \
                mock.patch.object(optimize, "due", return_value="new model: a/b"), \
                mock.patch.object(optimize.models, "holders", return_value={"1": {"task": "t"}}):
            self.assertEqual(optimize.start(if_due=True), [])
        self.assertEqual(self.line("optimize not started", self.detailed()),
                         'optimize not started why="a task holds the GPU" due="new model: a/b" models=1')
        self.assertEqual(self.normal(), [])                         # asked at every session: never a normal line

    def test_a_start_a_stop_and_an_applied_window_are_each_a_normal_line(self):
        # each changes what runs on the GPU or which model the router picks, from a command that
        # returns at once: the detached run's own lines follow (the design, 2026-12-06)
        m = mock.Mock(id="ollama/tiny:7b", root="http://127.0.0.1:11434", config={"name": "Tiny"})
        m.name = "tiny:7b"
        with mock.patch.object(optimize, "candidates", return_value=[m]), \
                mock.patch.object(optimize, "estimate", return_value=120.0), \
                mock.patch.object(optimize.models, "holders", return_value={}), \
                mock.patch.object(optimize.models, "_started", return_value=1.0), \
                mock.patch.object(cli, "detach", return_value=mock.Mock(pid=4242)) as detach:
            self.assertIn("wb optimize: measuring 1 model(s), about 2 min", optimize.start()[0])
        self.assertEqual(detach.call_args.args[0][-3:], ["-m", "workbench.optimize", "--all"])
        log = console.where(optimize.path().with_suffix(".log"))
        self.assertEqual(self.normal(), [f"optimize started pid=4242 models=1 why=asked log={log}"])
        with mock.patch.object(optimize, "running", return_value=True), mock.patch.object(optimize.os, "kill") as kill:
            self.assertEqual(optimize.stop(), 4242)
        kill.assert_called_once_with(4242, optimize.signal.SIGTERM)
        self.assertEqual(self.normal()[1], "optimize stop sent pid=4242 by=terminal")
        with mock.patch.object(optimize, "running", return_value=False):   # nothing runs: nothing sent, nothing said
            self.assertIsNone(optimize.stop())
        self.assertEqual(len(self.normal()), 2)
        optimize._record(m.id, {"fits": 32768, "window": 16384})
        with contextlib.ExitStack() as stack:
            for name, value in (("config_target", None), ("_get", {"models": []}), ("discover", {}),
                                ("_matches", False), ("_post", None), ("write_entry", None), ("_overrides", {}),
                                ("set_override", None)):
                stack.enter_context(mock.patch.object(optimize.models, name, return_value=value))
            self.assertIn("registered ollama/tiny:7b-32k", optimize.apply(m))
        self.assertEqual(self.normal()[2], "optimize applied: a variant at the measured window, registered "
                                           "model=ollama/tiny:7b variant=ollama/tiny:7b-32k window=32768")


class Bench(Log):
    def test_the_driver_says_its_start_each_replay_and_its_end_never_a_rows_why(self):
        # a row's `why` quotes the task's last status line, a setup's output or git's words: what
        # the agent or a test wrote is never interpolated into a line (the design, 2026-12-06)
        d = bench.home() / "runs" / "r1"
        d.mkdir(parents=True)
        store.write_json(d / "plan.json", {"run": "r1", "label": "", "repeat": 1,
                                           "pairs": [["c1", "ollama/tiny:7b"], ["gone", "ollama/tiny:7b"]]})
        row = {"run": "r1", "label": "", "rep": 1, "case": "c1", "model": "ollama/tiny:7b", "task": "bench-c1-1",
               "outcome": "failed", "why": TEST_SAID, "phase": "stuck", "rounds": 2, "minutes": 1.5,
               "tok_in": 100, "tok_out": 20}
        with mock.patch.object(bench, "cases", return_value={"c1": {"name": "c1"}}), \
                mock.patch.object(bench, "replay", return_value=row), \
                mock.patch.object(bench.runner, "_beat"), mock.patch.object(bench.signal, "signal"), \
                mock.patch.object(sys, "argv", ["bench", "r1"]):
            bench.main()
        self.assertEqual(self.normal()[:4], [
            "bench driver started run=r1",
            "bench replay started run=r1 case=c1 model=ollama/tiny:7b rep=1",
            "bench replay failed run=r1 case=c1 model=ollama/tiny:7b rep=1 task=bench-c1-1 phase=stuck rounds=2 "
            "min=1.5 tok_in=100 tok_out=20",
            "bench a planned case is gone: its pair is skipped run=r1 case=gone model=ollama/tiny:7b rep=1"])
        self.assertIn("bench driver finished run=r1 s=", self.normal()[4])
        self.assertEqual(store.read_jsonl(bench.runs_file())[0][0]["why"], TEST_SAID)   # the row is as it was
        self.clean()

    def test_a_driver_that_is_stopped_or_crashes_says_which(self):
        bench.home().mkdir(parents=True)
        for raised, said in ((SystemExit(1), "bench driver stopped (a signal: wb bench stop, a logout) run=r1 s="),
                             (KeyError("pairs"), "bench driver crashed run=r1 why=\"KeyError: 'pairs'\" s=")):
            with mock.patch.object(bench, "drive", side_effect=raised), \
                    mock.patch.object(bench.runner, "_beat"), mock.patch.object(bench.signal, "signal"), \
                    mock.patch.object(sys, "argv", ["bench", "r1"]), self.assertRaises(type(raised)):
                bench.main()
            self.assertIn(said, self.normal()[-1])

    def replay(self, **patched):
        """bench.replay of a made-up case, its checkout and its wb start the test's own."""
        case = {"name": "c1", "repo": str(Path(self.tmp.name) / "repo"), "subdir": "", "test_cmd": "true"}
        with mock.patch.object(bench, "wb_commit", return_value="abc1234"), \
                mock.patch.object(bench, "checkout", patched.get("checkout")), \
                mock.patch.object(bench, "_inputs"), \
                mock.patch.object(bench, "_start_task", patched.get("start")):
            return bench.replay(case, "ollama/tiny:7b", 1, "r1", "", [])

    def test_a_replay_wb_start_refuses_says_why_where_its_row_said_only_refused(self):
        def refuses(*a, **k):
            cli.die("no model that can run (wb models)")
        with mock.patch.object(sys, "stderr", io.StringIO()):
            row = self.replay(checkout=lambda case, work: None, start=refuses)
        self.assertEqual((row["outcome"], row["why"]), ("error", "wb start refused"))
        self.assertIn('why="no model that can run (wb models)"', self.line("bench wb start refused a replay case=c1"))

    def test_a_replay_whose_checkout_fails_is_said(self):
        def no_lfs(case, work):
            raise RuntimeError("the case's base has Git LFS files, which come from /r, and it is gone")
        row = self.replay(checkout=no_lfs, start=None)
        self.assertEqual(row["outcome"], "error")
        self.assertIn("bench a replay's checkout failed case=c1 task=bench-c1-", self.normal()[0])
        self.assertIn("Git LFS files", self.normal()[0])

    def test_a_run_that_starts_and_one_that_is_stopped_are_each_a_normal_line(self):
        d = bench.home()
        d.mkdir(parents=True)
        store.write_json(d / "driver.json", {"pid": 4242, "run": "r1", "machine": store.machine()})
        with mock.patch.object(bench, "driver", return_value={"pid": 4242, "run": "r1", "machine": store.machine()}), \
                mock.patch.object(bench.os, "kill") as kill, mock.patch("workbench.watch.wait_exit", return_value=False):
            self.assertEqual(bench.stop_driver(), 4242)
        kill.assert_called_once()
        self.assertEqual(self.normal(), ["bench run sent a stop, its driver still running after 30 s run=r1 pid=4242 "
                                         "by=terminal"])
        # and a start: its plan by counts, never its --label, the user's own words
        (d / "driver.json").unlink()
        m = mock.Mock(id="ollama/tiny:7b", kind="gpu")
        label = f"{PROMPT} as a label"

        def start():
            with mock.patch.object(bench, "cases", return_value={"c1": {"name": "c1"}}), \
                    mock.patch.object(bench.models, "discover", return_value={m.id: m}), \
                    mock.patch.object(bench.models, "resolve", return_value=m), \
                    mock.patch.object(bench.models, "_started", return_value=1.0), \
                    mock.patch.object(cli, "detach", return_value=mock.Mock(pid=4343)):
                return bench.start([m.id], [], [], label, 2)
        run, lines = start()
        self.assertIn(f"bench run {run}: 1 replay(s) × 2, label {label}", lines[0])   # the caller's line, as it was
        (d / "driver.json").unlink()                                # no driver of that pid runs
        log = console.where(d / "runs" / run / "driver.log")
        self.assertEqual(self.normal()[1:], [f"bench run started run={run} pairs=1 repeat=2 cases=1 models=1 "
                                             f"labelled=yes pid=4343 log={log}"])
        for rep in (1, 2):
            store.append_jsonl(bench.runs_file(), {"case": "c1", "model": m.id, "label": label, "rep": rep,
                                                   "outcome": "passed"})
        self.verbose()
        self.assertIsNone(start()[0])                               # all done already: no run, no normal line
        self.assertEqual(len(self.normal()), 2)
        self.assertIn("bench nothing to replay: all done already pairs=1 repeat=2 labelled=yes", self.detailed())
        self.clean()

    def self_run(self, claude=None, setup=(0, "")):
        """bench.self_run of a made-up case: its checkout, its setup and its `claude -p` the test's own."""
        task = store.Task("t0")
        task.dir.mkdir(parents=True)
        store.write_json(task.dir / "task.json", {"repo": str(self.repo)})
        case = bench.case_dir("c1")
        case.mkdir(parents=True)
        (case / "spec.md").write_text(PROMPT)
        with mock.patch.object(bench, "cases", return_value={"c1": {"name": "c1", "task": "t0", "test_cmd": "true"}}), \
                mock.patch.object(bench.shutil, "which", return_value="/usr/bin/claude"), \
                mock.patch.object(bench, "wb_commit", return_value="abc1234"), \
                mock.patch.object(bench, "_checkout_at", side_effect=lambda d, case: d / "repo"), \
                mock.patch.object(bench, "checkout", side_effect=lambda case, work: work.mkdir()), \
                mock.patch.object(bench.runner, "prepare", return_value=setup), \
                mock.patch.object(bench.media, "run_group", return_value=claude) as ran:
            return bench.self_run("c1"), ran

    def test_a_self_run_that_ends_in_an_error_says_where_never_claudes_words_or_a_setups(self):
        # the review of the 2026-12-06 design: the row's `why` (claude's stderr, a setup's output)
        # put in the end line passed every test. The row keeps it; the line says where it broke
        claude = subprocess.CompletedProcess(["claude"], 3, f"no JSON here: {ENGINE_SAID}", f"{REPLY}\n")
        row, ran = self.self_run(claude)
        self.assertEqual(row["why"], f"claude -p exited 3 without a JSON result: {REPLY}")   # the row, as it was
        self.assertIn(PROMPT, ran.call_args.args[0][-1])            # the spec went to claude, after the two dashes
        self.assertRegex(ran.call_args.kwargs["said"], r"^claude -p --max-turns 40 --allowedTools <1 rules> -- <\d+ chars>$")
        run, task = row["run"], row["task"]
        self.assertEqual(self.normal()[0], f"bench self run started run={run} case=c1 task={task} turns=40")
        self.assertRegex(self.normal()[1], rf"^bench self run error run={run} case=c1 task={task} at=claude exit=3 s=\d+$")
        self.assertEqual(len(self.normal()), 2)                     # its clone removed: nothing more to say
        for d in (store.Task("t0").dir, bench.case_dir("c1")):
            __import__("shutil").rmtree(d)
        row, ran = self.self_run(setup=(2, f"npm ERR! {TEST_SAID}"))
        ran.assert_not_called()
        self.assertIn(TEST_SAID, row["why"])
        self.assertRegex(self.normal()[-1], r"^bench self run error run=\S+ case=c1 task=\S+ at=setup exit=2 s=\d+$")
        self.clean()

    def test_cases_removed_old_runs_pruned_and_a_dead_drivers_replays_swept_are_each_a_normal_line(self):
        for name in ("c1", "c2"):
            bench.case_dir(name).mkdir(parents=True)
            store.write_json(bench.case_dir(name) / "case.json", {"name": name})
        self.assertEqual(bench.remove(["c1", "c2"]), ["c1", "c2"])
        self.assertEqual(self.normal(), ["bench cases removed n=2 cases=c1,c2"])
        replay = bench.home() / "runs" / "old" / "bench-c1-1"
        replay.mkdir(parents=True)
        (replay / "grade.txt").write_text(TEST_SAID)
        (replay.parent / "plan.json").write_text("{}")
        self.assertEqual(bench.prune_runs(keep=0), 1)
        self.assertEqual(bench.prune_runs(keep=0), 0)               # nothing left to remove: nothing said
        self.assertEqual(self.normal()[1:], ["bench old runs' replay directories removed n=1 kept_runs=0"])
        # a driver killed without warning left its replay's clone (bench.sweep, #511)
        task = store.Task("bench-c1-9")
        task.dir.mkdir(parents=True)
        store.write_json(task.dir / "task.json", {"bench": {"run": "dead"}, "repo": str(self.repo)})
        store.write_json(task.dir / "status.json", {"phase": "discarded"})
        (bench.home() / "runs" / "dead" / task.name / "repo").mkdir(parents=True)
        self.assertEqual(bench.sweep(), [task.name])
        self.assertEqual(bench.sweep(), [])
        self.assertEqual(self.normal()[2:], ["bench a dead driver's replays discarded and their clones removed n=1 "
                                             f"tasks={task.name}"])
        self.clean()

    def test_a_replays_refused_question_is_a_normal_line_and_its_phases_verbose_ones_when_they_change(self):
        # bench._wait wakes on every write in the task's directory: a line a change, never one a wake
        task = store.Task("bench-c1-9")
        task.dir.mkdir(parents=True)
        store.write_json(task.dir / "status.json", {"phase": "asking", "asking": "abcdef12", "round": 1})
        wakes = iter([{"phase": "asking", "asking": "abcdef12", "round": 1},     # a write that changed nothing
                      {"phase": "review", "round": 1}])

        class Woken:
            def __init__(self, *a):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def wait(self, secs):
                store.write_json(task.dir / "status.json", next(wakes))
        self.verbose()
        with mock.patch.object(bench, "Watcher", Woken), mock.patch.object(cli, "reap"), \
                mock.patch.object(cli, "runner_alive", return_value=False), \
                mock.patch.object(bench.ask_mcp, "is_open", return_value=True), \
                mock.patch.object(bench.ask_mcp, "answer_once", side_effect=[True, False]):
            st, refused = bench._wait(task)
        self.assertEqual((st["phase"], refused), ("review", 1))
        self.assertEqual(self.normal(), ["bench a replay's question refused: no one is there to grant it "
                                         "task=bench-c1-9 qid=abcdef12"])
        self.assertEqual([b for b in self.detailed() if b.startswith("bench ")],
                         ["bench a replay's phase task=bench-c1-9 phase=asking round=1",
                          "bench a replay's phase task=bench-c1-9 phase=review round=1"])

    def test_a_grade_that_waits_for_the_gpu_says_so_once_however_often_it_tries(self):
        task = store.Task("bench-c1-9")
        task.dir.mkdir(parents=True)
        store.write_json(task.dir / "task.json", {"unload_for_tests": True})
        held = RuntimeError("a task holds the GPU")
        self.verbose()
        with mock.patch.object(bench.media, "gpu", side_effect=[held, held, held, contextlib.nullcontext()]), \
                mock.patch.object(bench.time, "sleep") as slept, contextlib.ExitStack() as stack:
            bench._grade_alone(task, stack, lambda m: None)
        self.assertEqual(slept.call_count, 3)
        self.assertEqual(self.normal(), ["bench a replay's grade waits for the GPU: real work first task=bench-c1-9"])
        self.assertIn("bench the grade has the GPU task=bench-c1-9 s=", self.detailed()[-1])


class Verify(Log):
    def test_a_check_says_its_verdict_and_each_sides_exit_never_the_tests_words(self):
        # base.txt, candidate.txt and an assertion's line are the task's tests' output, the
        # agent's: log injection by a newline or a made-up line (the design's hazards, 2026-12-06)
        task = store.Task("t1")
        task.dir.mkdir(parents=True)
        store.write_json(task.dir / "task.json", {"repo": str(Path(self.tmp.name))})
        runs = [(1, f"AssertionError: {TEST_SAID}\n2026-12-06T00:00:00.000+00:00 N server[1] forged"),
                (0, f"1 passed {TEST_SAID}")]
        with mock.patch.object(verify, "candidate_tree", return_value=("tree1", [])), \
                mock.patch.object(verify.gitops, "step_base", return_value="base1"), \
                mock.patch.object(verify, "_changes", return_value=[]), \
                mock.patch.object(verify, "removed_tests", return_value=[]), \
                mock.patch.object(verify, "_checkouts", return_value=(None, None)), \
                mock.patch.object(verify, "_run", side_effect=runs):
            r = verify.run(task, f"pytest -k {TEST_SAID!r}", ["tests/test_x.py"], expect=TEST_SAID)
        self.assertEqual(r["verdict"], "proven")
        self.assertIn(TEST_SAID, (task.dir / "verify" / "1" / "base.txt").read_text())   # the record, as it was
        self.assertEqual(self.normal(), ["verify regression check task=t1 n=1 verdict=proven base=1 candidate=0 files=1"])
        self.assertNotIn("forged", self.text())
        self.clean()

    def test_screenshots_say_each_sides_outcome_never_the_capture_command_or_its_output(self):
        # the review of the 2026-12-06 design: `cmd=` in this line passed every test. The capture
        # command is the project's own words, and shots.json keeps it
        task = store.Task("t1")
        task.dir.mkdir(parents=True)
        store.write_json(task.dir / "task.json", {"repo": str(Path(self.tmp.name))})
        shots = task.dir / "shots" / "1"

        def capture(task, checkout, line, limit, keep, setup):
            if not (shots / "base.png").exists():                   # the base's capture gave its picture
                (shots / "base.png").write_bytes(tw.image_png(64, 64))
                return 0, TEST_SAID
            return 7, f"Error: {TEST_SAID}"                         # the candidate's failed
        cmd = f"node shoot.js --title {TEST_SAID!r}"
        with mock.patch.object(verify, "candidate_tree", return_value=("tree1", [])), \
                mock.patch.object(verify.gitops, "step_base", return_value="base1"), \
                mock.patch.object(verify, "removed_tests", return_value=[]), \
                mock.patch.object(verify, "_checkouts", return_value=(None, None)), \
                mock.patch.object(verify, "_run", side_effect=capture):
            meta = verify.shot(task, cmd, viewport="390x844")
        self.assertEqual((meta["cmd"], meta["base"]["ok"], meta["candidate"]["exit"]), (cmd, True, 7))
        self.assertIn(TEST_SAID, (shots / "candidate.txt").read_text())   # the record, as it was
        self.assertEqual(self.normal(), ["verify screenshots task=t1 n=1 viewport=390x844 base=ok "
                                         "candidate=failed(exit=7)"])
        self.clean()


class Plugin(Log):
    def setUp(self):
        super().setUp()
        os.environ["HOME"] = self.tmp.name                          # copies_dir() is under it

    def test_an_install_says_what_the_entry_became_never_the_config(self):
        # OpenCode's config can hold an apiKey, and the entry's options every WB_* path: a line
        # names what the entry loads and the file it is in (the readers' map, 2026-12-06)
        conf = Path(os.environ["WB_OPENCODE_CONFIG"])
        conf.write_text(json.dumps({**json.loads(conf.read_text()),
                                    "provider": {"p": {"options": {"apiKey": ENGINE_KEY}}}}))
        with mock.patch.object(ocplugin, "make_copy", return_value=None):
            lines = ocplugin.install()
        self.assertIn(f"ok  the OpenCode plugin {ocplugin.DIR} added to {conf} (made)", lines)
        self.assertEqual(self.normal(), [f"plugin OpenCode's entry added loads={console.where(ocplugin.DIR)} "
                                         f"file={console.where(conf)}"])
        with mock.patch.object(ocplugin, "make_copy", return_value=None):
            ocplugin.install()
        self.assertIn("plugin OpenCode's entry kept, its options set loads=", self.normal()[1])
        self.clean()

    def test_a_refresh_that_cannot_read_the_config_says_so_and_old_copies_removed_are_counted(self):
        # wb update then left OpenCode on the plugin's old copy, with no word of it
        refusal = RuntimeError(f"OpenCode's config can't be read ({REPLY})")
        with mock.patch.object(ocplugin, "installs", side_effect=refusal):
            self.assertEqual(ocplugin.refresh(), [])
        self.assertEqual(self.normal(), ["plugin refresh failed: OpenCode's config can't be read, its plugin stays "
                                         "as it is why=RuntimeError"])
        old = ocplugin.copies_dir() / "0123456789ab"
        (old / "opencode-plugin").mkdir(parents=True)
        (old / ocplugin.COPY_NOTE).write_text(json.dumps({"commit": "c" * 40, "tree": "0123456789ab", "clone": "/x"}))
        ocplugin._prune_copies(set())
        self.assertFalse(old.exists())
        self.assertEqual(self.normal()[1], f"plugin old copies removed n=1 kept=0 dir={console.where(ocplugin.copies_dir())}")
        self.clean()

    def test_a_copy_made_is_a_normal_line_and_one_there_already_a_verbose_one(self):
        # what OpenCode loads from then on: the commit and the tree it was copied at
        plugin = self.repo / "opencode-plugin"
        (plugin / "test").mkdir(parents=True)
        (plugin / "server.ts").write_text("export const id = 'workbench'\n")
        (plugin / "test" / "left-out.ts").write_text("// its tests are not copied\n")
        git = lambda *a: subprocess.run(["git", "-C", str(self.repo), *a], check=True,  # noqa: E731
                                        capture_output=True, text=True).stdout.strip()
        git("add", ".")
        git("commit", "-qm", "the plugin")
        commit, tree = git("rev-parse", "HEAD"), git("rev-parse", "HEAD:opencode-plugin")
        copy, at = ocplugin.make_copy(self.repo)
        self.assertEqual((at, sorted(p.name for p in copy.iterdir())), (commit, ["server.ts"]))
        # this repo has no root package.json: no mod file to copy, an answer, and no failure of
        # git's at normal (the 2026-12-07 merge: `git failed cmd="git show <commit>:package.json"
        # exit=128` at every copy made and every doctor)
        self.assertEqual([b for b in self.bodies("git") if b.startswith("N ")], [])
        where = console.where(ocplugin.copies_dir() / tree[:12])
        self.assertEqual(self.normal(), [f"plugin a copy of opencode-plugin/ made commit={commit[:12]} tree={tree[:12]} "
                                         f"dir={where}"])
        self.verbose()
        self.assertEqual(ocplugin.make_copy(self.repo), (copy, commit))
        self.assertEqual(len(self.normal()), 1)
        self.assertIn(f"plugin this tree's copy is there already tree={tree[:12]} dir={where}", self.detailed())


SMI = """import os, sys, time
a = sys.argv[1:]
if "--query-gpu=index,name" in a:
    print("0, Canary Card 9000")
    sys.exit(0)
mode = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "mode")).read().strip()
if mode == "dead":
    sys.exit(3)
print("0, 1024, 16384, 50, 120.5", flush=True)
if mode == "live":
    time.sleep(600)
"""


class Top(Log):
    """wb top's one long-lived child, `nvidia-smi -lms`, and its reap of dead runners (the review
    of the 2026-12-06 design: top.py had no line, its stream's stderr is /dev/null)."""

    def view(self, mode: str | None, smi: str | None = None):
        """A wb top over a made-up nvidia-smi: ``mode`` dead (it exits 3 at every start), once
        (one row, then it exits) or live; None: no nvidia-smi here. Its stream is left ended or
        with its first row read (Top's own wait)."""
        bindir = Path(self.tmp.name) / "bin"
        bindir.mkdir(exist_ok=True)
        if mode:
            (bindir / "mode").write_text(mode)
            (bindir / "nvidia-smi").write_text(f"#!{sys.executable}\n{SMI}")
            (bindir / "nvidia-smi").chmod(0o755)
            smi = str(bindir / "nvidia-smi")
        nodrm = Path(self.tmp.name) / "nodrm"
        with mock.patch.object(hardware, "system", lambda: "linux"), \
                mock.patch.object(hardware, "smi_path", lambda: smi):
            t = top.Top(30, drm=nodrm)
        self.addCleanup(t.close)
        return t

    def again(self, t, waited: float = top.SMI_RETRY_MAX + 5) -> None:
        """The next tick past the backoff's wait (``waited`` seconds since the stream's start, as
        the clock would have it), the stream that was running ended first."""
        if t.smi:
            t.smi.proc.wait()
            t.smi.drain()
            t.smi.rows = {i: (at - waited, row) for i, (at, row) in t.smi.rows.items()}
        t.smi_since -= waited
        t.smi_retry = 0.0
        t._start_smi()

    def said(self, level: str = "N") -> list[str]:
        return [b[2:] for b in self.bodies() if b.startswith(f"{level} top ")]

    def test_a_stream_that_dies_at_every_start_is_one_normal_line_then_a_verbose_one_a_restart(self):
        # wb top ticks for as long as someone looks, and `wb top --json` is the web app's feed: a
        # normal line a restart would be one every minute for as long as the driver is broken
        t = self.view("dead")
        self.assertEqual(self.said(), [])                           # a start is verbose
        self.again(t)
        self.assertEqual(self.said(), ["top nvidia-smi's stream ended: its GPU rows are stale until it runs again "
                                       "exit=3 gave_rows_s=0 retry_s=60"])
        # each restart comes SMI_RETRY_MAX after the last start, the backoff's own wait: that is
        # no stream that ran a minute, it gave no row
        self.again(t)
        self.again(t)
        self.assertEqual(len(self.said()), 1)
        self.verbose()
        self.again(t)
        self.assertEqual(self.said("V"), ["top nvidia-smi's stream ended: its GPU rows are stale until it runs again "
                                          "exit=3 gave_rows_s=0 retry_s=60",
                                          "top nvidia-smi stream started every_ms=30000 again=yes retry_s=60"])
        # one that had given rows for SMI_RETRY_MAX or more was well: its end is news again
        t.smi.proc.wait()
        # + 1.5, never + 1: (since + 61) - since is 60.99… for some monotonic clocks' since, and
        # gave_rows_s is its int (CI, PR #1875, 2026-12-07)
        t.smi.rows[0] = (t.smi_since + top.SMI_RETRY_MAX + 1.5, {"index": 0})
        self.again(t, waited=0)
        self.assertEqual(len(self.said()), 2)
        self.assertIn(" exit=3 gave_rows_s=61 retry_s=60", self.said()[1])

    def test_an_nvidia_smi_that_prints_one_row_and_exits_is_never_a_normal_line_a_tick(self):
        # each row resets the backoff (Top.gpus), so it is started again at every tick: the flap
        # that "said when it is back" would have made two normal lines a tick of
        t = self.view("once")
        for _ in range(4):
            t.smi.proc.wait()
            self.assertEqual(t.gpus()[0]["used"], 1024 * top.MIB)   # its row read: the backoff is reset
            self.again(t)
            t.smi.wait(30)
        self.assertEqual(len(self.said()), 1)
        self.assertIn("top nvidia-smi's stream ended", self.said()[0])
        self.assertNotIn("Canary Card", self.text())

    def test_a_stream_that_runs_says_its_start_at_verbose_and_nothing_at_normal(self):
        self.verbose()
        t = self.view("live")
        self.assertEqual(t.gpus()[0]["busy"], 50)
        self.assertEqual(self.said("V"), ["top nvidia-smi stream started every_ms=30000 retry_s=30"])
        self.assertEqual(self.said(), [])

    def test_an_nvidia_smi_that_cannot_start_is_said_once_not_at_every_tick(self):
        # an OSError at its start left no stream: the GPU rows were never there, without a word
        t = self.view(None, smi=str(Path(self.tmp.name) / "gone" / "nvidia-smi"))
        self.assertIsNone(t.smi)
        (line,) = self.said()
        self.assertIn("top nvidia-smi could not start: no GPU rows from it why=\"FileNotFoundError: [Errno 2]", line)
        self.assertTrue(line.endswith(" retry_s=30"), line)
        self.verbose()
        for _ in range(3):                                          # tried again every interval
            self.again(t)
        self.assertEqual((len(self.said()), self.said("V")), (1, []))
        self.assertEqual(self.view(None).smi, None)                 # no nvidia-smi here at all: nothing to say
        self.assertEqual(len(self.said()), 1)

    def test_a_reap_pass_that_cannot_check_a_task_is_a_verbose_line_when_what_fails_changes(self):
        # `except OSError: pass`: a full disk never reaps, and nothing said so
        for name in ("live1", "live2"):
            d = store.tasks_dir() / name
            d.mkdir(parents=True)
            store.write_json(d / "task.json", {"model": "ollama/tiny:7b"})
            store.write_json(d / "status.json", {"phase": "running"})
        t = self.view(None)
        full = OSError(28, "No space left on device")
        self.verbose()
        with mock.patch.object(cli, "reap", side_effect=full) as reap:
            for _ in range(3):
                t.reaped = 0.0
                t.reap()
        self.assertEqual(reap.call_count, 6)
        self.assertEqual(self.said("V"), ["top reap: a live task's runner could not be checked; a later pass tries "
                                          'again tasks=2 why="OSError: [Errno 28] No space left on device"'])
        with mock.patch.object(cli, "reap", side_effect=FileNotFoundError(2, "gone")):   # a task removed mid-tick
            t.reaped = 0.0
            t.reap()
        with mock.patch.object(cli, "reap", side_effect=full):      # and failing again: said again
            t.reaped = 0.0
            t.reap()
        self.assertEqual(len(self.said("V")), 2)
        self.assertEqual(self.said(), [])


class Completion(Log):
    def test_each_completion_file_is_a_verbose_line_and_one_that_cannot_be_written_a_normal_one(self):
        # wb setup and wb update print `--  couldn't write wb's completion` among their lines, and
        # nothing kept it (the review of the 2026-12-06 design)
        tmp = Path(self.tmp.name)
        (tmp / "afile").write_text("not a directory")
        files = [("bash", tmp / "share" / "bash-completion" / "wb"), ("man", tmp / "man" / "wb.1"),
                 ("fish", tmp / "afile" / "wb.fish")]
        self.verbose()
        with mock.patch.object(completion, "wanted", return_value=files), \
                mock.patch.object(completion, "render", side_effect=lambda what: f"{what} {PROMPT}\n"), \
                mock.patch.object(completion, "bash_unloaded", return_value=False):
            first = completion.install()
            files[1][1].unlink()
            again = completion.install(refresh=True)
        self.assertEqual(first[0], "--  wrote wb's bash completion and the man page wb(1)")
        self.assertIn("--  couldn't write wb's completion: ", first[1])
        self.assertEqual(len(again), 1)
        said = [b[2:] for b in self.bodies() if " completion " in b]
        bash, man, fish = (console.where(p) for _, p in files)
        self.assertEqual([b for b in said if "could not be written" not in b], [
            f"completion file written what=bash file={bash} was=missing",
            f"completion file written what=man file={man} was=missing",
            f"completion file unchanged what=bash file={bash}",
            f"completion file not there: a refresh writes only the files already there what=man file={man}"])
        failed = [b for b in self.normal() if b.startswith("completion ")]
        self.assertEqual(len(failed), 2)                            # each time it was tried
        self.assertTrue(failed[0].startswith(f"completion a file could not be written what=fish file={fish} why="), failed[0])
        self.assertRegex(failed[0], r'why="(FileExists|NotADirectory)Error: \[Errno \d+\] ')
        self.clean()                                                # never a file's text
