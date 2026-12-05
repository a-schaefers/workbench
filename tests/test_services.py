"""Online media services as engines (`wb services`, workbench/services.py; the owner, 2026-12-04:
"if I add APIs like … any number, i expect them to auto appear … that adds as a thing in the what
Claude can use"). Each test has its own WB_HOME and services.json, and a made-up service,
pixelforge, whose adapter is a Python script here: its `models` subcommand prints its list, `gen`
writes a 1x1 PNG (or a WAV, an MP4 header) to {out}."""
import io
import json
import os
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from workbench import audio, cli, images, media, models, services, studio, videos
from tests import test_workbench as tw  # the module: its test classes would run here too

PNG = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
ADAPTER = f'''import base64, json, os, sys
if sys.argv[1] == "models":
    if os.environ.get("PF_FAIL"):
        sys.stderr.write("denied for key " + os.environ.get("PIXELFORGE_API_KEY", "") + "\\n")
        sys.exit(1)
    print(json.dumps(json.loads(os.environ.get("PF_MODELS") or "[]")))
    sys.exit(0)
model, out = sys.argv[2], sys.argv[3]
if os.environ.get("PF_GEN_FAIL"):  # an adapter that echoes its request on an error
    sys.stderr.write("Authorization: Bearer " + os.environ.get("PIXELFORGE_API_KEY", "") + "\\n")
    sys.exit(2)
open(out, "wb").write(base64.b64decode("{PNG}"))
open(out + ".argv", "w").write(json.dumps(sys.argv[1:]))
'''
MODELS = [{"id": "flux-x", "kind": "image", "label": "Flux X", "price": "$0.04"},
          {"id": "clip-1", "kind": "video", "price": "$0.10/s"},
          {"id": "tune", "kind": "music"},
          {"id": "bad id", "kind": "image"},       # a space: skipped
          {"id": "mesh", "kind": "3d"},            # a kind wb doesn't make: skipped
          "not an object"]


class Services(tw.Base):
    def setUp(self):
        super().setUp()
        tmp = Path(self.tmp.name)
        # the engine files too: the test's own, never the user's (Base names only videos.json)
        os.environ.update(WB_IMAGES=str(tmp / "images.json"), WB_AUDIO=str(tmp / "audio.json"))
        self.adapter = tmp / "pixelforge.py"
        self.adapter.write_text(ADAPTER)
        self.cfg = Path(os.environ["WB_SERVICES"])
        self.write({"pixelforge": self.entry()})
        os.environ["PF_MODELS"] = json.dumps(MODELS)

    def entry(self, **more) -> dict:
        py = sys.executable
        return {"label": "PixelForge", "key": "PIXELFORGE_API_KEY", "models": f"{py} {self.adapter} models",
                "command": f"{py} {self.adapter} gen {{model}} {{out}} {{prompt}} {{width}} {{voice}}", **more}

    def write(self, doc: dict) -> None:
        self.cfg.write_text(json.dumps(doc))

    def wb(self, *argv) -> tuple[int, str, str]:
        out, err, code = io.StringIO(), io.StringIO(), 0
        with redirect_stdout(out), redirect_stderr(err):
            try:
                cli.main(list(argv))
            except SystemExit as e:
                code = e.code or 0
        return code, out.getvalue(), err.getvalue()

    # --- services.json ------------------------------------------------------------------------

    def test_a_bad_entry_is_skipped_with_its_reason_and_the_good_ones_kept(self):
        self.write({"//": "a comment", "pixelforge": self.entry(), "bad/name": self.entry(),
                    "nomodels": {"command": "x {out}"}, "noout": self.entry(command="x {model}"),
                    "keyvalue": self.entry(key="sk-live-123"), "slow": self.entry(timeout="10m")})
        good, bad = services.load()
        self.assertEqual(list(good), ["pixelforge"])
        self.assertEqual(sorted(bad), ["bad/name", "keyvalue", "nomodels", "noout", "slow"])
        self.assertIn("no '/'", bad["bad/name"])
        self.assertIn("models is needed", bad["nomodels"])
        self.assertIn("{out}", bad["noout"])
        self.assertIn("never the key", bad["keyvalue"])
        self.assertIn("seconds", bad["slow"])
        self.cfg.write_text("{not json")
        good, bad = services.load()
        self.assertEqual(good, {})
        self.assertIn("doesn't parse", bad["services.json"])

    def test_a_models_list_keeps_only_what_wb_can_use(self):
        got = services.parse_models(json.dumps(MODELS))
        self.assertEqual([m["id"] for m in got], ["flux-x", "clip-1", "tune"])
        self.assertEqual(got[0], {"id": "flux-x", "kind": "image", "label": "Flux X", "price": "$0.04"})
        self.assertEqual(services.kind_of(got[2]), "audio")
        for raw in ("{}", "nope"):
            with self.assertRaises(ValueError):
                services.parse_models(raw)

    # --- the cache ----------------------------------------------------------------------------

    def test_refresh_caches_the_list_and_a_day_later_it_is_due_again(self):
        row = services.refresh()["pixelforge"]
        self.assertEqual([m["id"] for m in row["models"]], ["flux-x", "clip-1", "tune"])
        self.assertNotIn("error", row)
        doc = json.loads(services.cache_path().read_text())
        self.assertEqual(doc["v"], 1)
        self.assertEqual(set(doc["services"]["pixelforge"]), {"ts", "ok_ts", "stamp", "models"})
        e = services.load()[0]["pixelforge"]
        self.assertFalse(services.due(e, row))
        self.assertTrue(services.due(e, row, now=row["ts"] + services.TTL))
        # a changed models command is a new list
        self.assertTrue(services.due({**e, "models": e["models"] + " --all"}, row))

    def test_a_failing_models_command_keeps_the_last_list_and_records_its_line_without_the_key(self):
        services.refresh()
        sentinel = "sk-sentinel-4f9a1c"
        with mock.patch.dict(os.environ, PF_FAIL="1", PIXELFORGE_API_KEY=sentinel):
            row = services.refresh(["pixelforge"])["pixelforge"]
            code, out, _ = self.wb("services")
        self.assertEqual([m["id"] for m in row["models"]], ["flux-x", "clip-1", "tune"])
        self.assertIn("exited 1: denied for key [key]", row["error"])
        self.assertNotIn(sentinel, services.cache_path().read_text())
        self.assertNotIn(sentinel, out)
        self.assertIn("last refresh failed", out)
        e = services.load()[0]["pixelforge"]
        self.assertFalse(services.due(e, row))   # tried again after RETRY, not on every read
        self.assertTrue(services.due(e, row, now=row["ts"] + services.RETRY))

    def test_a_stale_list_is_refreshed_once_in_the_background_never_waited_on(self):
        # services.subprocess is the global module: its Popen patched is every Popen's, the login
        # shell's run_group too, whose cleanup then killpg'd a MagicMock pid (1: kill(-1)) and
        # logged the owner out of KDE twice (2026-12-04). The login shell stays off here.
        with mock.patch.object(models, "_fake", return_value=False), \
                mock.patch.object(services, "_login_off", return_value=True), \
                mock.patch.object(services.subprocess, "Popen") as popen:
            # a process without the key (the web app's server) leaves the list to the driver's shell
            with mock.patch.object(services, "_spawned", False):
                self.assertEqual(services.engines("image"), {})
                self.assertEqual(popen.call_count, 0)
            with mock.patch.object(services, "_spawned", False), \
                    mock.patch.dict(os.environ, PIXELFORGE_API_KEY="set"):
                self.assertEqual(services.engines("image"), {})  # nothing listed yet: answered at once
                services.engines("video")
                self.assertEqual(popen.call_count, 1)        # once a process
                self.assertTrue(popen.call_args.kwargs["start_new_session"])
        with mock.patch.dict(os.environ, PIXELFORGE_API_KEY="set"):
            services.refresh_stale()  # the child's work: the stale lists refreshed
        self.assertIn("pixelforge/flux-x", services.engines("image"))

    # 2026-12-04: a mocked Popen's pid indexes as 1 and glibc's killpg(1) is kill(-1), every process
    # of the user: run_group's cleanup took the whole desktop session down, twice
    def test_a_process_group_that_isnt_a_real_one_is_never_signalled(self):
        from workbench import store
        with mock.patch.object(os, "killpg") as killpg:
            for pgid in (1, 0, -1, True, mock.MagicMock(), "7", None):
                with self.assertRaises(ProcessLookupError):
                    store.killpg(pgid, 9)
            with mock.patch.object(media.subprocess, "Popen") as popen:
                popen.return_value.communicate.return_value = ()
                with self.assertRaises(ValueError):
                    media.run_group(["true"], 5)
            killpg.assert_not_called()
            store.killpg(4242, 0)
            killpg.assert_called_once_with(4242, 0)

    # --- the engines ----------------------------------------------------------------------------

    def test_each_model_is_an_engine_of_its_kind_online_paid_and_off_the_gpu(self):
        services.refresh()
        img, aud, vid = services.engines("image"), services.engines("audio"), services.engines("video")
        self.assertEqual((list(img), list(aud), list(vid)), (["pixelforge/flux-x"], ["pixelforge/tune"],
                                                             ["pixelforge/clip-1"]))
        e = img["pixelforge/flux-x"]
        self.assertEqual((e["label"], e["online"], e["paid"], media.on_gpu(e), media.online(e), e["price"]),
                         ("Flux X · PixelForge", True, True, False, "pixelforge", "$0.04"))
        self.assertEqual(audio.kind_of(aud["pixelforge/tune"]), "music")
        # one command for every kind: {prompt} is audio's {text}, a placeholder the kind lacks is ""
        argv = media.fill(aud["pixelforge/tune"]["command"], {"text": "a jig", "out": "o.wav", "seed": 1,
                                                              "seconds": 5, "voice": "v1", "lyrics": ""})
        self.assertEqual(argv[-5:], ["tune", "o.wav", "a jig", "", "v1"])
        self.assertEqual(images.choices()["engines"],
                         [{"name": "pixelforge/flux-x", "gpu": False, "service": "pixelforge", "service_label": "PixelForge",
                           "label": "Flux X · PixelForge", "online": True, "paid": True, "price": "$0.04"}])

    def test_a_models_label_says_its_service_once(self):
        # the UX review (2026-12-04): a model whose own label names its service read "Grok (PixelForge) ·
        # PixelForge" wherever it was listed
        e = {"command": "pf {model} {out}", "label": "PixelForge"}
        self.assertEqual(services.entry("pixelforge", e, {"id": "g", "kind": "image", "label": "Grok (PixelForge)"})["label"],
                         "Grok (PixelForge)")
        self.assertEqual(services.entry("pixelforge", e, {"id": "g", "kind": "image", "label": "Grok"})["label"],
                         "Grok · PixelForge")
        self.assertEqual(services.entry("pf", {"command": "pf {model} {out}"}, {"id": "g", "kind": "image"})["label"],
                         "g · pf")

    def test_wb_image_list_shows_them_and_engine_and_a_generator_role_take_one(self):
        services.refresh()
        code, out, _ = self.wb("image", "--list")
        self.assertEqual(code, 0)
        # never "ready" beside a missing key (the review, 2026-12-04)
        self.assertIn("pixelforge/flux-x (online, paid): Flux X · PixelForge · $0.04 · needs PIXELFORGE_API_KEY: "
                      "export it in your shell's startup file\n", out)
        self.assertNotIn("ready", out)
        with mock.patch.dict(os.environ, PIXELFORGE_API_KEY="set"):
            self.assertIn("Flux X · PixelForge · $0.04 · ready\n", self.wb("image", "--list")[1])
        self.assertEqual(cli._generator_why("image:pixelforge/flux-x"), "")
        self.assertTrue(cli._online_gen("image:pixelforge/flux-x"))
        self.assertIn("wb services", cli._generator_why("image:pixelforge/gone"))
        outdir = Path(self.tmp.name) / "made"
        code, out, err = self.wb("image", "a red fox", "--engine", "pixelforge/flux-x", "--out", str(outdir))
        self.assertEqual(code, 0, err)
        made = sorted(outdir.glob("*.png"))
        self.assertEqual(len(made), 1)   # online: one candidate unless asked
        self.assertEqual(json.loads(made[0].with_suffix(".json").read_text())["engine"], "pixelforge/flux-x")
        self.assertIn("online: pixelforge made these", out)

    # The review, 2026-12-04: only the models list's error was redacted; a generation runs the same
    # adapter with the key in its environment, and its log's last lines went into wb's error
    def test_a_failing_generation_says_no_key_in_its_error_or_its_log(self):
        services.refresh()
        sentinel = "sk-sentinel-7d2e0b"
        outdir = Path(self.tmp.name) / "made"
        with mock.patch.dict(os.environ, PF_GEN_FAIL="1", PIXELFORGE_API_KEY=sentinel):
            code, out, err = self.wb("image", "a red fox", "--engine", "pixelforge/flux-x", "--out", str(outdir))
        self.assertNotEqual(code, 0)
        self.assertIn("Authorization: Bearer [key]", err)   # the adapter's line, said
        logs = list(outdir.rglob("engine.log")) + list(Path(os.environ["WB_HOME"]).rglob("engine.log"))
        self.assertTrue(logs)
        for text in (out, err, *(f.read_text() for f in logs)):
            self.assertNotIn(sentinel, text)

    def test_a_local_engine_of_the_same_name_wins_and_a_service_model_is_never_the_default_unnamed(self):
        services.refresh()
        with self.assertRaisesRegex(KeyError, "no default image engine"):
            images.engine(None)
        local = Path(os.environ["WB_IMAGES"])
        local.write_text(json.dumps({"pixelforge/flux-x": {"command": "true {out}"}, "mine": {"command": "true {out}"}}))
        self.assertNotIn("service", images.pickable()["pixelforge/flux-x"])
        self.assertEqual(images.engine(None)[0], "pixelforge/flux-x")  # the first of the user's own
        local.write_text(json.dumps({"mine": {"command": "true {out}"}}))
        self.assertEqual(images.engine(None)[0], "mine")
        images.set_default("pixelforge/flux-x")  # named, it is the default
        self.assertEqual(images.engine(None)[0], "pixelforge/flux-x")

    # Every-engine loops read the user's own files only: wb scout's listing and licence check, the
    # image servers' ports, studio's generator items, wb route seen's proposals (2026-12-04)
    def test_no_every_engine_loop_runs_or_lists_a_services_models(self):
        services.refresh()
        self.assertEqual((images.engines(), audio.engines(), videos.engines()), ({}, {}, {}))
        self.assertEqual(cli.image_lines(services=False), [])
        self.assertEqual((audio.lines(services=False), videos.lines(services=False)), ([], []))
        self.assertEqual(cli._ready_engines("image"), [])
        self.assertEqual([e["name"] for e in studio.engines()], [])
        self.assertIn("online services: 1 (pixelforge), 1 image, 1 audio, 1 video models", cli.services_scout_line())

    # --- wb services -----------------------------------------------------------------------------

    def test_wb_services_says_each_service_its_key_its_models_and_refresh_says_what_it_found(self):
        code, out, _ = self.wb("services")
        self.assertEqual(code, 0)
        self.assertIn("pixelforge (PixelForge): needs PIXELFORGE_API_KEY: export it in your shell's startup file · no models listed · "
                      "never listed", out)
        self.assertIn("stale lists: wb services refresh", out)
        code, out, _ = self.wb("services", "refresh")
        self.assertEqual((code, out.strip()), (0, "pixelforge: 3 models (1 image, 1 audio, 1 video): "
                                                  "wb image|audio|video --list shows them"))
        with mock.patch.dict(os.environ, PIXELFORGE_API_KEY="set"):
            code, out, _ = self.wb("services")
        self.assertIn("key PIXELFORGE_API_KEY set · 1 image, 1 audio, 1 video models · listed just now", out)
        self.assertEqual(self.wb("services", "refresh", "nope")[0], 2)
        with mock.patch.dict(os.environ, PF_FAIL="1"):
            code, out, _ = self.wb("services", "refresh", "pixelforge")
        self.assertEqual(code, 1)
        self.assertIn("pixelforge: refresh failed: the models command exited 1", out)
        self.assertIn("kept the last list (1 image, 1 audio, 1 video)", out)

    # A timeout or a kill skipped the scrub, so a key the adapter echoed before it hung stayed in
    # engine.log (the review, 2026-12-04)
    def test_a_generation_that_times_out_leaves_no_key_in_its_engine_log(self):
        sentinel = "sk-sentinel-hung-5e21"
        e = {"command": "true {out}", "service": "pixelforge", "service_model": "flux-x",
             "service_key": "PIXELFORGE_API_KEY", "timeout": 1}

        def hangs(argv, timeout, stdout=None, **kw):
            stdout.write(f"Authorization: Bearer {sentinel}\n")
            stdout.flush()
            raise subprocess.TimeoutExpired(argv, timeout)

        for mod in (images, audio, videos):
            with self.subTest(mod=mod.__name__), mock.patch.dict(os.environ, PIXELFORGE_API_KEY=sentinel), \
                    mock.patch.object(media, "run_group", side_effect=hangs):
                log = Path(self.tmp.name) / f"{mod.__name__}-engine.log"
                values = {**dict.fromkeys(mod.PLACEHOLDERS, "x"), "out": str(Path(self.tmp.name) / "out")}
                with self.assertRaises(subprocess.TimeoutExpired):
                    mod._command(e, values, log) if mod is videos else mod._command(e, values, [], log)
                self.assertNotIn(sentinel, log.read_text())
                self.assertIn("Authorization: Bearer [key]", log.read_text())

    # --- keys from the login shell (2026-12-04, the owner: the web app runs under systemd or launchd,
    # which never read ~/.bashrc, so Studio said the key wasn't set and a generation from there failed)

    def login_shell(self, exports: str = "") -> Path:
        """A made-up login shell for the lookup: it greets on stdout as a startup file might, sets
        ``exports``, logs each run, then runs the code as sh would. services._login_off lifted for it."""
        tmp = Path(self.tmp.name)
        shell, runs = tmp / "loginsh", tmp / "loginsh.runs"
        shell.write_text(f"#!/bin/sh\necho run >> {runs}\necho 'welcome back from a startup file'\n{exports}\n"
                         'shift\nexec /bin/sh -c "$1"\n')
        shell.chmod(0o755)
        for p in (mock.patch.dict(os.environ, SHELL=str(shell)), mock.patch.object(services, "_login_off", return_value=False)):
            p.start()
            self.addCleanup(p.stop)
        for cache in (services._login, services._login_env):
            cache.clear()
            self.addCleanup(cache.clear)
        os.environ.pop("PIXELFORGE_API_KEY", None)
        return runs

    def test_a_key_only_the_login_shell_exports_reads_as_set_and_reaches_a_generation(self):
        runs = self.login_shell("PIXELFORGE_API_KEY=pf-made-up-31c9e; export PIXELFORGE_API_KEY")
        services.refresh()
        e = services.load()[0]["pixelforge"]
        self.assertTrue(services.key_set(e))
        self.assertEqual(services.key_value("PIXELFORGE_API_KEY"), "pf-made-up-31c9e")  # the greeting never taken for it
        self.assertIn("pixelforge (PixelForge): key PIXELFORGE_API_KEY set · ", self.wb("services")[1])
        self.assertIn("· ready", self.wb("image", "--list")[1])
        self.assertEqual(len(runs.read_text().splitlines()), 1)                 # asked once a process
        self.assertEqual(services.env_for(images.pickable()["pixelforge/flux-x"])["PIXELFORGE_API_KEY"], "pf-made-up-31c9e")
        self.assertIsNone(services.env_for({"command": "mine {out}", "key": "PIXELFORGE_API_KEY"}))  # a user's own engine: never
        outdir = Path(self.tmp.name) / "made"
        with mock.patch.dict(os.environ, PF_GEN_FAIL="1"):                      # the adapter echoes the key it got
            code, _, err = self.wb("image", "a red fox", "--engine", "pixelforge/flux-x", "--out", str(outdir))
        self.assertNotEqual(code, 0)
        self.assertIn("Authorization: Bearer [key]", err)                        # it had the key, redacted
        code, _, err = self.wb("image", "a red fox", "--engine", "pixelforge/flux-x", "--out", str(outdir))
        self.assertEqual(code, 0, err)

    def test_a_login_shells_key_never_shows_in_output_logs_the_cache_or_studio(self):
        secret = "pf-made-up-a8d04f"
        self.login_shell(f"PIXELFORGE_API_KEY={secret}; export PIXELFORGE_API_KEY")
        services.refresh()
        said = [self.wb("services")[1], self.wb("image", "--list")[1]]
        outdir = Path(self.tmp.name) / "made"
        with mock.patch.dict(os.environ, PF_GEN_FAIL="1"):
            said += self.wb("image", "a red fox", "--engine", "pixelforge/flux-x", "--out", str(outdir))[1:]
        with mock.patch.dict(os.environ, PF_FAIL="1"):                          # the models command echoes it
            said.append(services.refresh(["pixelforge"])["pixelforge"]["error"])
        said.append(json.dumps(studio.look()))
        files = [p for p in (*Path(os.environ["WB_HOME"]).rglob("*"), *outdir.rglob("*")) if p.is_file()]
        self.assertTrue(any(p.name == "engine.log" for p in files))
        for text in (*said, *(p.read_text(errors="replace") for p in files)):
            self.assertNotIn(secret, text)
        self.assertIn("denied for key [key]", said[-2])

    def test_a_key_the_login_shell_lacks_says_what_to_export_and_is_asked_again_later_not_every_read(self):
        runs = self.login_shell()
        e = services.load()[0]["pixelforge"]
        self.assertFalse(services.key_set(e))
        self.assertFalse(services.key_set(e))
        self.assertEqual(len(runs.read_text().splitlines()), 1)
        self.assertIn("pixelforge (PixelForge): needs PIXELFORGE_API_KEY: export it in your shell's startup file · ",
                      self.wb("services")[1])
        self.assertNotIn("in this shell", self.wb("services")[1])
        with mock.patch.object(services.store, "now", return_value=services.store.now() + services.LOGIN_MISS_S + 1):
            services.key_set(e)
        self.assertEqual(len(runs.read_text().splitlines()), 2)

    # One shell a name, one after another inside a web request: a startup file that stalled cost
    # LOGIN_TIMEOUT a name, and lost a value printed before the stall (the review, 2026-12-04)
    def test_the_login_shell_runs_once_for_every_name_and_a_stall_after_its_answer_keeps_the_answer(self):
        runs = self.login_shell("PF_ONE_API_KEY=one-made-up; PF_TWO_API_KEY=two-made-up; "
                                "export PF_ONE_API_KEY PF_TWO_API_KEY; sleep 30 &")  # holds stdout open
        with mock.patch.object(services, "LOGIN_TIMEOUT", 1):
            self.assertEqual(services.key_value("PF_ONE_API_KEY"), "one-made-up")
            self.assertEqual(services.key_value("PF_TWO_API_KEY"), "two-made-up")
            self.assertIsNone(services.key_value("PF_NONE_API_KEY"))
        self.assertEqual(len(runs.read_text().splitlines()), 1)

    def test_a_login_shell_that_stalls_before_answering_gives_nothing_for_every_name_in_one_run(self):
        runs = self.login_shell("sleep 30")
        with mock.patch.object(services, "LOGIN_TIMEOUT", 1):
            self.assertIsNone(services.key_value("PF_ONE_API_KEY"))
            self.assertIsNone(services.key_value("PF_TWO_API_KEY"))
        self.assertEqual(len(runs.read_text().splitlines()), 1)

    def test_a_variable_the_startup_file_sets_without_export_is_no_key(self):
        shell = self.login_shell()
        shell = shell.with_name("loginsh")                                    # the code run in the startup file's own shell
        shell.write_text('#!/bin/sh\nPIXELFORGE_API_KEY=pf-made-up-unexported\nPF_SEEN_API_KEY=pf-made-up-seen\n'
                         'export PF_SEEN_API_KEY\nshift\neval "$1"\n')
        self.assertIsNone(services.key_value("PIXELFORGE_API_KEY"))
        self.assertEqual(services.key_value("PF_SEEN_API_KEY"), "pf-made-up-seen")  # an exported one, read

    # The runner keeps every key out of an agent's environment (SECRET_ENV): the login shell
    # handed it back, and a GPU agent's `wb image --engine <service>/<model>` spent on the
    # user's paid service (the review, 2026-12-04)
    def test_an_agents_shell_never_gets_a_key_from_the_login_shell(self):
        runs = self.login_shell("PIXELFORGE_API_KEY=pf-made-up-agent; export PIXELFORGE_API_KEY")
        with mock.patch.dict(os.environ, WB_TASK="t1"):
            self.assertIsNone(services.key_value("PIXELFORGE_API_KEY"))
            self.assertIsNone(services.env_for({"service": "pixelforge", "service_model": "flux-x",
                                                "service_key": "PIXELFORGE_API_KEY"}))
            self.assertFalse(services.key_set(services.load()[0]["pixelforge"]))
        self.assertFalse(runs.exists())                                          # no shell ran at all
        with mock.patch.dict(os.environ, WB_TASK="t1", PIXELFORGE_API_KEY="its-own"):
            self.assertEqual(services.key_value("PIXELFORGE_API_KEY"), "its-own")  # its environment's still counts

    def test_a_name_that_isnt_a_plain_variable_name_never_reaches_the_shell(self):
        runs = self.login_shell("PIXELFORGE_API_KEY=x; export PIXELFORGE_API_KEY")
        pwned = Path(self.tmp.name) / "pwned"
        for name in (f"X; touch {pwned}", f"$(touch {pwned})", f"`touch {pwned}`", "A B", "A-B", "1ABC", "", "A\nB", "ABC\n"):
            with self.subTest(name=name):
                self.assertIsNone(services.key_value(name))
                self.assertIsNone(services._from_login(name))
        self.assertFalse(pwned.exists())
        self.assertFalse(runs.exists())                                          # no shell ran at all
