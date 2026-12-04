"""The optional decision model (#1722, workbench/decide.py): off by default and asking nothing,
never off this machine without the user's hosted, never for a local-only repo, a ledger with no
text, `wb image pick` ranking takes under suggest and the take kept graded against it, and a
flow's `decide` stage setting aside, named, what the model reads as a duplicate (suggest only),
passing everything on under record or when the model is out of reach. Against a fake System One
server here, speaking Ollama's /v1/systemone shape (ARCHITECTURE.md, *The decision model*)."""
import io
import json
import os
import socket
import subprocess
import sys
import threading
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from workbench import cli, decide, models, runner, runs, settings, store
from tests.test_studio import rgba_png
from tests.test_workbench import Base


def wb(*argv) -> tuple[int, str, str]:
    """(exit status, stdout, stderr) of wb ARGV, in-process."""
    out, err, code = io.StringIO(), io.StringIO(), 0
    with redirect_stdout(out), redirect_stderr(err):
        try:
            cli.main(list(argv))
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 1
    return code, out.getvalue(), err.getvalue()


class SystemOne(ThreadingHTTPServer):
    """A fake decision server: each POST to /v1/systemone kept in `requests`, answered by
    `answer(body)` (the answers object), or with `raw`'s bytes written as they are (a broken
    answer); GET / says it runs, as Ollama's root does, and GET /api/ps lists `ps` (None: 404).
    `heads`: each POST's headers."""
    daemon_threads = True

    def __init__(self, answer):
        self.requests: list[dict] = []
        self.heads: list[dict] = []
        self.answer = answer
        self.raw: bytes | None = None
        self.ps: list[str] | None = None

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(h):
                if h.path == "/api/ps":
                    out = json.dumps({"models": [{"name": n} for n in self.ps]}).encode() if self.ps is not None else b""
                    h.send_response(200 if self.ps is not None else 404)
                    h.send_header("Content-Length", str(len(out)))
                    h.end_headers()
                    h.wfile.write(out)
                    return
                h.send_response(200)
                h.end_headers()
                h.wfile.write(b"Ollama is running")

            def do_POST(h):
                body = json.loads(h.rfile.read(int(h.headers["Content-Length"])))
                self.requests.append(body)
                self.heads.append({k.lower(): v for k, v in h.headers.items()})
                if self.raw is not None:
                    h.wfile.write(self.raw)
                    h.close_connection = True
                    return
                if h.path != decide.ENDPOINT:
                    h.send_response(404)
                    h.end_headers()
                    return
                out = json.dumps({"model": body["model"], "answers": self.answer(body),
                                  "usage": {"input_tokens": 10, "output_tokens": 1}}).encode()
                h.send_response(200)
                h.send_header("Content-Type", "application/json")
                h.send_header("Content-Length", str(len(out)))
                h.end_headers()
                h.wfile.write(out)
        super().__init__(("127.0.0.1", 0), Handler)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


# A fake `tureen` (tureen decide's flags and --json events, ARCHITECTURE.md, *The decision model*): its
# argv kept in argv.json beside it; how.json beside it says what to do instead of answering (an
# `error` as RUN_ERROR, `stderr`, `exit`, `sleep`, `answers` over the ones it makes). It answers a
# noul 0.9, a choice its last option at 0.7, a score its middle level.
FAKE_TUREEN = r"""
import json, os, sys, time
here = os.path.dirname(os.path.abspath(__file__))
json.dump(sys.argv[1:], open(os.path.join(here, "argv.json"), "w"))
how = json.load(open(os.path.join(here, "how.json"))) if os.path.exists(os.path.join(here, "how.json")) else {}
time.sleep(how.get("sleep", 0))
if how.get("stderr"):
    print(how["stderr"], file=sys.stderr)
print(json.dumps({"type": "RUN_STARTED", "threadId": "t", "runId": "r"}))
if how.get("error"):
    print(json.dumps({"type": "RUN_ERROR", "message": how["error"], "code": "error"}))
if how.get("error") or how.get("exit"):
    sys.exit(how.get("exit", 1))
answers = {}
for a in sys.argv[1:]:
    if a.startswith("--question="):
        name, _, rest = a[len("--question="):].partition("=")
        kind, _, opts = rest.partition(":")
        opts = opts.split(",") if opts else []
        if kind == "noul":
            answers[name] = {"type": "noul", "answer": 0.9}
        elif kind == "choice":
            probs = {o: (0.7 if o == opts[-1] else round(0.3 / (len(opts) - 1), 4)) for o in opts}
            answers[name] = {"type": "choice", "answer": opts[-1], "probabilities": probs, "confidence": 0.7}
        elif kind == "score":
            answers[name] = {"type": "score", "answer": float(len(opts) // 2), "legend": {}}
answers.update(how.get("answers", {}))
print(json.dumps({"type": "RUN_FINISHED", "threadId": "t", "runId": "r", "outcome": {"type": "success"},
                  "result": {"tool": "decide", "text": f"elephant-1 on Lab Box answered {len(answers)} questions.",
                             "structured": {"answers": answers, "model": "elephant-1"},
                             "host": "3f0c9a2e-host", "model": "elephant-1"}}))
"""

FINDING = {"title": "t", "claim": "the export drops the last row", "where": "src/a.py:3", "evidence": "e"}


class Decide(Base):
    def setUp(self):
        super().setUp()
        os.environ["WB_IMAGES"] = str(Path(self.tmp.name) / "images.json")  # never the user's engines
        self.answers = lambda body: {}
        self.srv = SystemOne(lambda body: self.answers(body))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.takes = Path(self.tmp.name) / "takes"
        self.takes.mkdir()
        for i, colour in enumerate(((255, 0, 0, 255), (0, 255, 0, 255), (0, 0, 255, 255))):
            (self.takes / f"dragon-{i}.png").write_bytes(rgba_png([[colour] * 4] * 4))
            (self.takes / f"dragon-{i}.json").write_text("{}")  # a sidecar: never a take

    def use(self, mode: str, url: str | None = None):
        code, out, err = wb("decide", mode, "--url", url or self.srv.url, "--model", "elephant-1")
        self.assertEqual(code, 0, err)

    def picks(self, probs: dict):
        """The fake's answer to a pick: these probabilities by take (take1, take2, …)."""
        self.answers = lambda body: {"pick": {"type": "choice", "choice": max(probs, key=probs.get),
                                              "probabilities": probs, "confidence": 0.5}}

    # --- off, and where it may ask ---------------------------------------------------------------

    def test_off_is_the_default_and_nothing_is_asked_or_recorded(self):
        self.assertFalse(decide.path().exists())
        self.assertEqual(decide.mode(), "off")
        code, out, _ = wb("decide")
        self.assertEqual((code, out.strip()), (0, "decide: off (the default)"))
        code, out, _ = wb("image", "pick", str(self.takes), "--brief", "a red dragon")
        self.assertEqual(code, 0)
        self.assertIn("decide is off: the takes as they are", out)
        self.assertEqual(out.count("dragon-"), 3, out)
        self.assertNotIn(".json", out)
        self.assertEqual(self.srv.requests, [])
        self.assertFalse(decide.ledger().exists())
        # bare, a usage error: it drew four pictures of "pick" on the user's engine (2026-12-03)
        self.assertEqual(wb("image", "pick", "--brief", "x")[0], 2)
        self.assertFalse((store.home() / "images").exists())

    def test_an_unreadable_config_is_an_error_never_read_as_on_or_off(self):
        decide.path().write_text("{not json")
        code, _, err = wb("decide")
        self.assertEqual(code, 1)
        self.assertIn("isn't JSON", err)
        self.assertEqual(decide.mode_or_off()[0], "off")  # a point of use degrades, and says why
        code, out, _ = wb("image", "pick", str(self.takes), "--brief", "a dragon")
        self.assertEqual(code, 0)
        self.assertIn("decide is off (", out)
        self.assertEqual(self.srv.requests, [])

    def test_a_url_off_this_machine_is_refused_without_hosted(self):
        code, _, err = wb("decide", "suggest", "--url", "http://203.0.113.7:8000", "--model", "m")
        self.assertEqual(code, 3, err)
        self.assertIn("off this machine", err)
        self.assertFalse(decide.path().exists())
        # written by hand: still never asked
        decide.path().write_text(json.dumps({"mode": "suggest", "url": "http://203.0.113.7:8000/v1/systemone",
                                             "model": "m"}))
        with self.assertRaisesRegex(decide.DecideError, "off this machine, and hosted is off"):
            decide.ask("state", {"q": {"type": "noul", "instructions": "yes?"}})

    def test_hosted_is_the_users_alone_and_never_for_a_local_only_repo(self):
        os.environ["CLAUDECODE"] = "1"
        code, _, err = wb("decide", "hosted", "on")
        self.assertEqual(code, 3, err)
        self.assertFalse(decide.path().exists())
        os.environ.pop("CLAUDECODE")
        os.environ["WB_TASK"] = "t1"  # an agent's call too
        self.assertEqual(wb("decide", "hosted", "on")[0], 3)
        os.environ.pop("WB_TASK")
        self.assertEqual(wb("decide", "hosted", "on")[0], 0)
        self.assertIs(decide.config()["hosted"], True)
        os.environ["CLAUDECODE"] = "1"  # nor may a model point it at another host meanwhile
        self.assertEqual(wb("decide", "record", "--url", "http://203.0.113.7:8000", "--model", "m")[0], 3)
        os.environ.pop("CLAUDECODE")
        self.assertEqual(wb("decide", "record", "--url", "http://203.0.113.7:8000", "--model", "m")[0], 0)
        Path(os.environ["WB_COMMANDS"]).write_text(json.dumps({"repos": {str(self.repo): {"local_only": True}}}))
        with self.assertRaisesRegex(decide.DecideError, "is local-only"):
            decide.ask("state", {"q": {"type": "noul", "instructions": "yes?"}}, place=self.repo)

    # --- point A: the takes ------------------------------------------------------------------------

    def test_record_asks_and_writes_the_ledger_without_text_and_shows_nothing(self):
        self.use("record")
        self.picks({"take1": 0.2, "take2": 0.7, "take3": 0.1})
        code, out, err = wb("image", "pick", str(self.takes), "--brief", "SECRET-BRIEF a red dragon")
        self.assertEqual(code, 0, err)
        self.assertNotIn("0.70", out)                     # record shows nothing
        self.assertIn("the takes:", out)
        sent = self.srv.requests[-1]
        self.assertEqual(sent["model"], "elephant-1")
        self.assertIn("SECRET-BRIEF", sent["state"]["text"])
        self.assertEqual(len(sent["images"]), 3)          # Ollama's form, by default
        self.assertEqual(sent["questions"]["pick"]["type"], "choice")
        text = decide.ledger().read_text()
        for leak in ("SECRET", "dragon", str(self.takes)):
            self.assertNotIn(leak, text)
        (row,) = decide.rows()
        self.assertEqual((row["point"], row["mode"], row["pick"], row["p"], row["model"]),
                         ("image", "record", decide.take_id(self.takes / "dragon-1.png"), 0.7, "elephant-1"))
        # and any text a later point might pass hashed, a path too: the ledger is ids and numbers
        decide.record("flow", "k1", {"noul": 0.4}, {"pick": "keep", "why": "SECRET finding", "at": "/src/a.py"})
        self.assertNotIn("SECRET", decide.ledger().read_text())
        self.assertNotIn("/src/a.py", decide.ledger().read_text())

    def test_suggest_ranks_the_takes_by_probability_and_the_kept_take_grades_it(self):
        self.use("suggest")
        self.picks({"take1": 0.1, "take2": 0.7, "take3": 0.2})
        code, out, err = wb("image", "pick", *(str(self.takes / f"dragon-{i}.png") for i in range(3)),
                            "--brief", "a green dragon")
        self.assertEqual(code, 0, err)
        lines = [ln.split() for ln in out.splitlines() if ln.startswith("  ")]
        self.assertEqual([(p, Path(f).name) for p, f in lines],
                         [("0.70", "dragon-1.png"), ("0.20", "dragon-2.png"), ("0.10", "dragon-0.png")])
        code, out, _ = wb("image", "kept", str(self.takes / "dragon-1.png"))
        self.assertEqual((code, out.strip()), (0, f"kept: {self.takes / 'dragon-1.png'}"))
        code, out, _ = wb("decide")
        self.assertIn("image: 1 decision(s), 1 graded, 1 agreed (100%)", out)
        self.assertIn("reachable", out)
        # the web app's Keep grades a decision too, by the take's own path
        self.picks({"take1": 0.9, "take2": 0.05, "take3": 0.05})
        self.assertEqual(wb("image", "pick", str(self.takes), "--brief", "a red dragon")[0], 0)
        from workbench import chat
        chat._kept_take(str(self.takes / "dragon-2.png"))
        g = decide.agreement()["image"]
        self.assertEqual((g["decisions"], g["graded"], g["agreed"]), (2, 2, 1))

    def test_an_unreachable_endpoint_degrades_to_off_with_one_line(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]  # closed once the block ends: nothing listens there
        self.use("suggest", f"http://127.0.0.1:{port}")
        code, out, err = wb("image", "pick", str(self.takes), "--brief", "a dragon")
        self.assertEqual((code, err), (0, ""))
        said = [ln for ln in out.splitlines() if "decide" in ln]
        self.assertEqual(len(said), 1, out)
        self.assertIn("could not rank them", said[0])
        self.assertIn("unreachable", said[0])
        self.assertEqual(out.count("dragon-"), 3)
        self.assertFalse(decide.ledger().exists())
        run = self.audit_run("gone")
        self.assertTrue(runs._decide_pass(run, runs.stage_by(run.flow, "dedup"), runs.state(run)))
        st = runs.state(run)
        self.assertEqual([i.state for i in st["dedup"]], ["done", "done", "done"])
        self.assertEqual(len([r for r in run.journal() if r.get("kind") == "decide_off"]), 1)
        self.assertEqual([i.state for i in st["verify"]], ["pending"] * 3)  # the run goes on

    # --- point B: a flow's decide stage ----------------------------------------------------------

    def audit_run(self, name: str, found: list | None = None) -> runs.Run:
        """A run of the shipped audit flow whose finder's one item is done with three findings (or
        ``found``), the second a repeat of the first: written as the driver would, so state() reads it."""
        run = runs.Run(name)
        flow = runs.settled(runs.load_flow("audit"))
        store.write_json(run.dir / "run.json", {"name": name, "flow": flow, "repo": str(self.repo), "base": "HEAD",
                                                "params": {"areas": ["src"], "focus": "lost data", "drop_at": "0.8"}})
        run.set_status(phase="running")
        found = found or [FINDING, {**FINDING, "title": "DUP"}, {**FINDING, "claim": "the import skips blank lines"}]
        store.write_json(run.output_file("find", 1), {"key": "1", "result": {"findings": found}})
        run.log(kind="item", stage="find", key="1", n=1, task=f"{name}-find-1")
        run.log(kind="output", stage="find", key="1", state="done", why="", task=f"{name}-find-1")
        return run

    def noul_by_title(self):
        # by the finding itself, never the ones passed on before it, which the state carries after it
        self.answers = lambda body: {"drop": {"type": "noul", "noul": 0.95 if '"DUP"' in
                                              body["state"].split("Passed on before it")[0] else 0.1}}

    def test_the_decide_stage_sets_aside_items_over_the_threshold_named_and_keeps_the_rest(self):
        self.use("suggest")
        self.noul_by_title()
        run = self.audit_run("sug")
        dedup = runs.stage_by(run.flow, "dedup")
        self.assertTrue(runs._decide_pass(run, dedup, runs.state(run)))
        st = runs.state(run)
        self.assertEqual([(i.key, i.state, i.why) for i in st["dedup"]],
                         [("1.1", "done", ""), ("1.2", "not_run", "decide: 0.95"), ("1.3", "done", "")])
        self.assertEqual([(i.key, i.input["claim"]) for i in st["verify"]],
                         [("1.1", FINDING["claim"]), ("1.3", "the import skips blank lines")])
        # set aside with what it was: the orchestrator reads it and can overrule it (#1722 review)
        self.assertIn({"key": "dedup:1.2", "why": "decide: 0.95", "set_aside": True,
                       "result": {**FINDING, "title": "DUP"}}, runs.report_of("sug")["not_run"])
        # the state carried the earlier finding passed on, the question its focus; the ledger no text
        last = self.srv.requests[-1]
        self.assertIn("Passed on before it", last["state"])
        self.assertIn("(lost data)", last["questions"]["drop"]["instructions"])
        self.assertNotIn("export", decide.ledger().read_text())
        self.assertFalse(runs._decide_pass(run, dedup, runs.state(run)))  # nothing left to ask

    def test_under_record_the_decide_stage_asks_records_and_drops_nothing(self):
        self.use("record")
        self.noul_by_title()
        run = self.audit_run("rec")
        runs._decide_pass(run, runs.stage_by(run.flow, "dedup"), runs.state(run))
        st = runs.state(run)
        self.assertEqual([i.state for i in st["dedup"]], ["done", "done", "done"])
        self.assertEqual(len(st["verify"]), 3)
        rows = [r for r in decide.rows() if r["kind"] == "decision"]
        self.assertEqual([(r["point"], r["pick"], r["dropped"]) for r in rows],
                         [("flow", "keep", False), ("flow", "drop", False), ("flow", "keep", False)])
        # the verifier's end is what it settles, confirmed or refuted, never "was it a repeat": `wb
        # decide` prints it by the model's pick, no agreement (a repeat it confirms is still one)
        verify = runs.stage_by(run.flow, "verify")
        runs._decide_outcome(run, verify, runs.Item("verify", "1.2", src="1.2"), "done")
        runs._decide_outcome(run, verify, runs.Item("verify", "1.1", src="1.1"), "filtered")
        picks = decide.agreement()["flow"]["picks"]
        self.assertEqual((picks["drop"]["outcomes"], picks["keep"]["outcomes"]), ({"confirmed": 1}, {"refuted": 1}))
        code, out, _ = wb("decide")
        self.assertIn("flow: 3 decision(s); would set aside 1: 1 verified, 1 confirmed, 0 refuted; "
                      "would keep 2: 1 verified, 0 confirmed, 1 refuted", out)
        self.assertNotIn("agreed", out)

    def test_off_the_decide_stage_passes_every_item_on_unasked(self):
        run = self.audit_run("off")
        runs._decide_pass(run, runs.stage_by(run.flow, "dedup"), runs.state(run))
        self.assertEqual([i.state for i in runs.state(run)["dedup"]], ["done"] * 3)
        self.assertEqual(self.srv.requests, [])
        self.assertFalse([r for r in run.journal() if r.get("kind") == "decide_off"])

    def test_a_decide_stage_is_refused_over_a_code_stage_or_with_a_bad_threshold(self):
        base = {"v": 1, "name": "x", "params": {"items": "list"}, "stages": [
            {"id": "make", "kind": "code", "items": "{params.items}"},
            {"id": "dd", "kind": "decide", "from": "make", "question": "Repeat?", "threshold": 2, "card": "find"},
            {"id": "claude", "final": True, "from": "make"}]}
        errs = " | ".join(runs.validate(base))
        for want in ("never a code stage's", "threshold is a number", "unknown key 'card'"):
            self.assertIn(want, errs)

    # --- Settings -----------------------------------------------------------------------------------

    def test_the_settings_row_writes_through_wb_decide_and_reads_the_mode(self):
        self.assertEqual(settings.key_for(["decide", "suggest"]), ("decide", "suggest"))
        self.assertIsNone(settings.key_for(["decide", "hosted", "on"]))  # no row's: the user's alone
        self.assertEqual(settings.current("decide"), "off")
        row = settings._decide_rows()[0]
        self.assertEqual([c["value"] for c in row["choices"]], list(decide.MODES))
        self.assertIn("ranks options (image takes, flow findings)", row["says"])
        self.use("record")
        self.assertEqual(settings.current("decide"), "record")

    def test_the_settings_page_holds_the_decide_rows_under_experimental(self):
        built = settings._build()
        self.assertIn("decide", [r.get("key") for r in built["rows"]])
        self.assertIn("decide-via", [r.get("key") for r in built["rows"]])
        # the owner-approved Studio vs Settings review (2026-12-04): an experiment, never the web app's look
        self.assertEqual({r["group"] for r in built["rows"] if r["key"].startswith("decide")}, {"experimental"})

    # --- setting it up (the owner, 2026-12-03, on #1722: a Recommended label, a turnkey setup) ------

    def test_suggest_reads_recommended_only_while_recommended_holds_a_reason_set_by_hand(self):
        # set from the measurement on #1722 (2026-12-04): image picks only, never role choice
        self.assertEqual(set(decide.RECOMMENDED), {"image-takes"})
        with mock.patch.object(decide, "RECOMMENDED", {}):
            labels = [c["label"] for c in settings._decide_rows()[0]["choices"]]
        self.assertFalse(any("recommended" in x for x in labels), labels)
        with mock.patch.dict(decide.RECOMMENDED, {"image-takes": "picked the kept take 9 of 12 in our tests"}):
            row = settings._decide_rows()[0]
        suggest = next(c for c in row["choices"] if c["value"] == "suggest")
        self.assertEqual(suggest["label"], "Suggest (recommended)")
        self.assertIn("Recommended: image-takes: picked the kept take 9 of 12 in our tests.", suggest["says"])
        self.assertEqual([c["label"] for c in row["choices"] if c["value"] != "suggest"], ["Off (default)", "Record only"])

    def test_this_gpu_is_offered_only_with_a_gpu_found_with_room_and_tureen_only_on_path(self):
        empty = Path(self.tmp.name) / "no-tureen"
        empty.mkdir()
        for gb, offered, why in ((None, False, "no GPU found"), ("2", False, "under the"), ("24", True, "")):
            env = {"PATH": str(empty)} | ({"WB_FAKE_GPU_GB": gb} if gb else {})
            with mock.patch.dict(os.environ, env):
                if not gb:
                    os.environ.pop("WB_FAKE_GPU_GB", None)
                shown, said = decide.offered()
                via = settings._decide_rows()[1]
                self.assertEqual(("gpu" in shown, "tureen" in shown), (offered, False), gb)
                self.assertEqual([c["value"] for c in via["choices"]], shown)
                self.assertIn("jev", shown)
                self.assertIn("url", shown)
                if why:  # unknown, or too small: not offered, and the row says why
                    self.assertIn(why, said)
                    self.assertIn(f"This GPU isn't offered: {said}", via["says"])
                    code, _, err = wb("decide", "via", "gpu")
                    self.assertEqual(code, 3, err)
                    self.assertIn("This GPU isn't offered", err)
                else:
                    self.assertEqual(wb("decide", "via", "gpu")[0], 0)
                    self.assertEqual(decide.config()["via"], "gpu")
                self.assertEqual(wb("decide", "via", "tureen")[0], 3)  # not on PATH: not offered
        self.tureen()
        self.assertIn("tureen", decide.offered()[0])
        code, out, err = wb("decide", "via", "tureen")  # sets itself up: its command, checked on PATH
        self.assertEqual(code, 0, err)
        self.assertEqual((decide.config()["command"], decide.config()["url"]), ("tureen decide", None))
        self.assertIn("decide runs on: Tureen (tureen decide) · on PATH", out)

    def test_turning_it_on_with_nothing_set_offers_the_setup_once_and_nothing_with_an_endpoint(self):
        with mock.patch.dict(os.environ, {"WB_ACTOR": "web", "WB_FAKE_GPU_GB": "24"}):
            code, out, err = wb("decide", "record")  # the web app's click runs the row's own command
            self.assertEqual(code, 0, err)
            self.assertIn("but on, no endpoint", out)
            for _ in range(3):  # a page's reads raise nothing: Runs on carries its note, the offer is the change's
                rows = settings._decide_rows()
                self.assertIn("can't ask yet", rows[1]["help"])
                self.assertNotIn("help", rows[0])  # one Ask button for one note (the #1722 review)
            got = settings.offers(spend=True)
            [offer] = got["offers"]
            self.assertEqual(offer["key"], "decide")
            self.assertIn("The decision model is on (record), but it can't ask yet", offer["text"])
            self.assertIn("This GPU (a local decision model)", offer["text"])  # the GPU found: offered first
            self.assertIn("can't ask yet", settings.help_now("decide"))
            self.assertEqual(settings.offers(spend=True), {"offers": [], "notes": []})  # once
            # chosen where it runs, the note is that one's steps (`wb settings help decide`)
            self.assertEqual(wb("decide", "via", "gpu")[0], 0)
            self.assertIn("research today the current best open decision model", settings.help_now("decide"))
            [offer] = settings.offers(spend=True)["offers"]
            self.assertEqual(offer["key"], "decide-via")
            # an endpoint set: turned on again, a note and never an offer
            self.assertEqual(wb("decide", "off")[0], 0)
            self.use("off")
            self.assertEqual(wb("decide", "suggest")[0], 0)
            got = settings.offers(spend=True)
            self.assertEqual(got["offers"], [])
            self.assertEqual([n["key"] for n in got["notes"]], ["decide", "decide"])
            self.assertIsNone(settings.help_now("decide"))
            self.assertNotIn("help", settings._decide_rows()[0])

    def test_this_gpu_or_another_server_after_jev_puts_back_ollamas_image_form(self):
        # the #1722 review: Jev's `images: assets` stayed through This GPU, so a local Ollama got every
        # take's image under a field it doesn't read and ranked them blind, while missing() said all set
        with mock.patch.dict(os.environ, {"WB_ACTOR": "web", "WB_FAKE_GPU_GB": "24"}):
            for where in ("gpu", "url"):
                self.assertEqual(wb("decide", "via", "jev")[0], 0)
                self.assertEqual(decide.config()["images"], "assets")
                self.assertEqual(wb("decide", "via", where)[0], 0)
                self.assertEqual(decide.config()["images"], "ollama", where)
            decide.write({"images": "media"})  # a qev serve's, set at the terminal: kept
            self.assertEqual(wb("decide", "via", "url")[0], 0)
            self.assertEqual(decide.config()["images"], "media")
        self.assertIn("--images ollama", settings.DECIDE_HELP["gpu"])  # the GPU steps say it too

    def test_decision_model_and_runs_on_changed_together_are_one_offer_and_it_asks_their_yes(self):
        # the #1722 review: both rows carry one note, so changing both before the driver read made two
        # near-identical turns; and the note said "ask no second question" in a turn that ends "install
        # or change nothing without their yes", where the owner asked to "offer to set that up"
        with mock.patch.dict(os.environ, {"WB_ACTOR": "web", "WB_FAKE_GPU_GB": "24"}):
            self.assertEqual(wb("decide", "record")[0], 0)
            self.assertEqual(wb("decide", "via", "gpu")[0], 0)
            [offer] = settings.offers(spend=True)["offers"]
        self.assertEqual(offer["key"], "decide-via")
        self.assertIn("then pull it through the server's own pull", offer["text"])
        self.assertNotIn("second question", offer["text"])
        # the closing line is Asking first's (#1720): set it up and say so at Normal, an offer where installs are asked
        self.assertTrue(offer["text"].endswith(settings.setup_line()), offer["text"][-200:])

    def test_the_jev_path_never_turns_hosted_on_or_names_its_key_from_a_driver_or_an_agent(self):
        for env in ({"CLAUDECODE": "1"}, {"OPENCODE_SESSION_ID": "ses_1"}, {"WB_TASK": "t1"}):
            with mock.patch.dict(os.environ, env):
                code, out, err = wb("decide", "via", "jev")
                self.assertEqual(code, 0, err)
                self.assertIn("hosted off: the user's (wb decide hosted on)", out)
                self.assertEqual((decide.config()["via"], decide.config().get("hosted", False)), ("jev", False))
                code, _, err = wb("decide", "suggest", "--provider", "typesafe")
                self.assertEqual(code, 3, err)
                self.assertNotIn("provider", decide.config())
                self.assertEqual(wb("decide", "suggest", "--url", "https://203.0.113.7", "--model", "m")[0], 3)
        self.assertEqual(decide.config().get("url"), None)
        # the user's own act (their click on the web app, their terminal): hosted on, TypeSafe's image form
        with mock.patch.dict(os.environ, {"WB_ACTOR": "web"}):
            code, out, _ = wb("decide", "via", "jev")
        self.assertIn("hosted on: the text it ranks goes to TypeSafe", out)
        self.assertEqual((decide.config()["hosted"], decide.config()["images"]), (True, "assets"))
        self.assertEqual(wb("decide", "suggest", "--url", "https://203.0.113.7", "--model", "m",
                            "--provider", "typesafe")[0], 0)
        self.assertEqual(decide.config()["provider"], "typesafe")
        self.assertEqual(decide.missing(decide.config()), "")

    def test_wb_decide_says_in_one_line_what_keeps_an_on_model_from_asking(self):
        self.assertEqual(wb("decide")[1].strip(), "decide: off (the default)")  # off: nothing missing
        self.assertEqual(wb("decide", "record")[0], 0)
        out = wb("decide")[1].splitlines()[0]
        self.assertEqual(out, "decide: record only: asks and records, shows nothing · on, no endpoint: "
                              "Settings › Decision model runs on (or wb decide record --url URL --model NAME)")
        decide.write({"url": self.srv.url})
        self.assertIn("on, no model: wb decide record --model NAME", wb("decide")[1])
        self.use("record")
        self.assertNotIn("not set up", wb("decide")[1])
        decide.write({"via": "jev"})  # chosen, while a local server is what is set
        self.assertIn("set to run on Jev (TypeSafe, hosted), not set up for it yet", wb("decide")[1])
        row = settings._decide_rows()[0]
        self.assertEqual(next(c["label"] for c in row["choices"] if c["value"] == "record"), "Record only, not set up")

    # --- the #1722 review: what reaches the model, what breaks, what it costs ----------------------

    def test_a_broken_answer_is_one_line_never_a_traceback_nor_the_runs_crash(self):
        # a server that answers with no HTTP line (the url on another port) raised BadStatusLine, one
        # killed mid-body IncompleteRead: neither an OSError, both went up through the driver as its
        # crash and out of wb image pick and wb decide as a traceback (the #1722 review, 2026-12-03)
        self.use("suggest")
        q = {"q": {"type": "noul", "instructions": "yes?"}}
        for raw, said in ((b"SSH-2.0-OpenSSH_9.6\r\n", "BadStatusLine"),
                          (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 500\r\n\r\n"
                           b'{"answers":', "IncompleteRead")):
            self.srv.raw = raw
            with self.assertRaisesRegex(decide.DecideError, f"sent a broken answer \\({said}\\)"):
                decide.ask("state", q)
        code, out, err = wb("image", "pick", str(self.takes), "--brief", "a dragon")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("decide could not rank them", out)
        run = self.audit_run("brk")
        runs._decide_pass(run, runs.stage_by(run.flow, "dedup"), runs.state(run))
        self.assertEqual([i.state for i in runs.state(run)["dedup"]], ["done"] * 3)
        self.assertIn("broken answer", next(r["why"] for r in run.journal() if r.get("kind") == "decide_off"))
        # a hand-written url that isn't http(s), hosted on: refused in a line, never a ValueError
        decide.write({"url": "ftp://example.org/x", "hosted": True})
        with self.assertRaisesRegex(decide.DecideError, "an http\\(s\\) URL"):
            decide.ask("state", q)

    def test_a_bug_past_the_decide_error_never_crashes_the_run_or_the_pick(self):
        self.use("suggest")
        with mock.patch.object(decide, "ask", side_effect=KeyError("drop")):
            run = self.audit_run("bug")
            runs._decide_pass(run, runs.stage_by(run.flow, "dedup"), runs.state(run))
            self.assertEqual([i.state for i in runs.state(run)["dedup"]], ["done"] * 3)
            mode, ranked, why = decide.pick_takes(sorted(self.takes.glob("*.png")), "a dragon")
            self.assertIn("failed (KeyError)", why)
        self.picks({"take1": 0.2, "take2": 0.7, "take3": 0.1})
        with mock.patch.object(decide, "record", side_effect=OSError("disk full")):  # the ledger: a measurement
            self.assertEqual(decide.pick_takes(sorted(self.takes.glob("*.png")), "a dragon")[2], "")

    def test_a_set_aside_finding_reaches_the_report_with_its_text_and_the_notice_counts_it(self):
        self.use("suggest")
        self.noul_by_title()
        self.drive_audit("dn")
        rep = runs.report_of("dn")
        aside = [x for x in rep["not_run"] if x.get("set_aside")]
        self.assertEqual([(x["key"], x["result"]["title"]) for x in aside], [("dedup:1.2", "DUP")])
        done = [r for r in store.notices(runs=True) if r.get("run") == "dn" and r.get("kind") == "run_done"]
        self.assertEqual(len(done), 1, done)
        self.assertIn("1 not run (1 set aside by the decision model", done[0]["text"])

    def drive_audit(self, name: str) -> runs.Run:
        """The audit run driven through runs.tick, each item's task faked as it ends: the verifier
        refutes 1.3 and confirms the rest. Returns once the run is at review."""
        run = self.audit_run(name)

        def start(run_, stage, it, n, m=None):
            task = run_.task_name(stage["id"], n)
            run_.log(kind="item", stage=stage["id"], key=it.key, n=n, task=task)
            t = store.Task(task)
            t.dir.mkdir(parents=True, exist_ok=True)
            store.write_json(t.dir / "task.json", {"name": task, "report": True, "run": run_.name})
            store.write_json(t.dir / "status.json", {"phase": "review"})
            store.write_json(t.dir / runner.RESULT, {"verdict": "refuted" if it.key == "1.3" else "confirmed"})
            return "running", ""
        done = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.object(runs, "_start", start), mock.patch.object(runs, "_wb", lambda *a, **k: done):
            for _ in range(6):
                if not runs.tick(run):
                    break
        self.assertEqual(run.status.get("phase"), "review", list(run.journal())[-5:])
        return run

    def test_the_driver_asks_the_decide_stage_starts_the_verifier_and_its_end_grades_the_model(self):
        # the helpers alone were tested: the tick's hook, _take's grading, could go unseen (#1722 review)
        self.use("record")
        self.noul_by_title()
        run = self.drive_audit("drv")
        self.assertEqual(len(self.srv.requests), 3)
        self.assertEqual(sorted(i.key for i in runs.state(run)["verify"]), ["1.1", "1.2", "1.3"])
        picks = decide.agreement()["flow"]["picks"]
        self.assertEqual(picks["drop"], {"decisions": 1, "graded": 1, "outcomes": {"confirmed": 1}})
        self.assertEqual(picks["keep"], {"decisions": 2, "graded": 2, "outcomes": {"confirmed": 1, "refuted": 1}})

    def test_a_decide_pass_asks_for_a_few_seconds_then_lets_the_driver_go_on(self):
        # 200 items of a slow model held the driver many minutes: no verifier, no stop seen (#1722 review)
        self.use("suggest")
        self.noul_by_title()
        run = self.audit_run("slow")
        dedup = runs.stage_by(run.flow, "dedup")
        with mock.patch.object(runs, "DECIDE_PASS_S", 0):
            runs._decide_pass(run, dedup, runs.state(run))
        self.assertEqual([i.state for i in runs.state(run)["dedup"]], ["done", "pending", "pending"])
        run.set_status(phase="stopped")
        runs._decide_pass(run, dedup, runs.state(run))  # one at least, then the stop is seen
        self.assertEqual([i.state for i in runs.state(run)["dedup"]], ["done", "not_run", "pending"])
        self.assertEqual(len(self.srv.requests), 2)

    def test_the_finding_passed_on_last_is_the_one_kept_when_the_state_is_cut(self):
        earlier = [{"title": f"finding {i}", "claim": "x" * 400} for i in range(80)]
        text = runs._earlier_text(earlier, runs.CUTS["item"])
        self.assertIn('"finding 79"', text)
        self.assertNotIn('"finding 0"', text)
        self.assertTrue(text.startswith("["), text[:80])
        self.assertLessEqual(len(text), runs.CUTS["item"] + 64)
        # and the stage sends it so: the last finding passed on is in the last item's state
        self.use("record")
        self.answers = lambda body: {"drop": {"type": "noul", "noul": 0.1}}
        run = self.audit_run("cut", earlier[:60])
        runs._decide_pass(run, runs.stage_by(run.flow, "dedup"), runs.state(run))
        self.assertEqual(len(self.srv.requests), 60)
        self.assertIn('"finding 58"', self.srv.requests[-1]["state"].split("Passed on before it")[1])

    def test_a_leased_gpu_is_never_made_to_load_the_decision_model(self):
        # the design's line: loading it must never evict a leased coding model (#1722 review)
        self.use("suggest")
        self.noul_by_title()
        store.write_json(models.lease_dir() / "gpu.json", {str(os.getpid()): {"model": "coder", "task": "t-code"}})
        self.srv.ps = ["other:latest"]
        q = {"q": {"type": "noul", "instructions": "yes?"}}
        with self.assertRaisesRegex(decide.DecideBusy, "t-code holds the GPU"):
            decide.ask("state", q)
        self.assertEqual(self.srv.requests, [])
        run = self.audit_run("busy")
        dedup = runs.stage_by(run.flow, "dedup")
        runs._decide_pass(run, dedup, runs.state(run))
        self.assertEqual([i.state for i in runs.state(run)["dedup"]], ["done"] * 3)  # on unasked, no decide_off
        self.assertEqual([r["kind"] for r in run.journal() if r.get("kind", "").startswith("decide")], ["decide_busy"])
        self.srv.ps = ["elephant-1:latest"]  # loaded already: asked
        self.answers = lambda body: {"q": {"type": "noul", "noul": 0.5}}
        self.assertEqual(decide.ask("state", q)["q"]["noul"], 0.5)

    def test_a_hosted_model_never_sees_a_local_only_file_nor_reads_broken_marks_as_none(self):
        self.assertEqual(wb("decide", "hosted", "on")[0], 0)
        decide.write({"mode": "record", "url": "http://203.0.113.7:8000/v1/systemone", "model": "m"})
        q = {"q": {"type": "noul", "instructions": "yes?"}}
        commands = Path(os.environ["WB_COMMANDS"])
        commands.write_text("{broken")
        with self.assertRaisesRegex(decide.DecideError, "local-only marks can't be read"):
            decide.ask("state", q, place=self.tmp.name, timeout=1)
        commands.write_text(json.dumps({"repos": {str(self.repo): {"local_only": True}}}))
        secret = self.repo / "secret.txt"
        secret.write_text("SECRET")
        away = Path(self.tmp.name) / "elsewhere"  # neither in the repo nor holding it
        away.mkdir()
        self.assertIsNone(__import__("workbench.privacy").privacy.local_only_place(away))
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(away)  # outside the repo: its file still never goes
        code, _, err = wb("decide", "ask", "--state", f"@{secret}", "--question", json.dumps(q))
        self.assertEqual(code, 1)
        self.assertIn("is local-only", err)
        art = self.repo / "art"
        art.mkdir()
        (art / "a.png").write_bytes((self.takes / "dragon-0.png").read_bytes())
        with self.assertRaisesRegex(decide.DecideError, "is local-only"):
            decide.ask("state", q, images=[art / "a.png"], place=away, timeout=1)

    def test_off_grades_nothing_and_a_url_s_key_is_never_printed(self):
        self.use("suggest")
        self.picks({"take1": 0.9, "take2": 0.05, "take3": 0.05})
        self.assertEqual(wb("image", "pick", str(self.takes), "--brief", "a dragon")[0], 0)
        self.assertEqual(wb("decide", "off")[0], 0)
        code, out, _ = wb("image", "kept", str(self.takes / "dragon-0.png"))
        self.assertIn("decide is off: nothing graded", out)
        self.assertFalse([r for r in decide.rows() if r["kind"] == "outcome"])
        decide.write({"url": f"http://user:tok3n@127.0.0.1:{self.srv.server_address[1]}/v1/systemone?key=k3y"})
        out = wb("decide")[1]
        self.assertNotIn("tok3n", out)
        self.assertNotIn("k3y", out)
        self.assertIn(f"http://127.0.0.1:{self.srv.server_address[1]}/v1/systemone", out)

    def engine(self) -> None:
        """An image engine that writes a small PNG per take."""
        fake = Path(self.tmp.name) / "fake_image.py"
        fake.write_text("import sys\nopen(sys.argv[1], 'wb').write(" + repr(rgba_png([[(9, 9, 9, 255)] * 4] * 4)) + ")\n")
        Path(os.environ["WB_IMAGES"]).write_text(json.dumps({"fake": {"command": f"{sys.executable} {fake} {{out}}"}}))

    def test_record_asks_from_wb_image_itself_and_only_suggest_cues_the_orchestrator(self):
        # record showed a cue, and the skill had the orchestrator run pick and kept: two calls a batch
        # only to fill the ledger (#1722 review); the cue now only on suggest with an endpoint
        self.engine()
        self.picks({"take1": 0.6, "take2": 0.4})
        out_dir = Path(self.tmp.name) / "batch"
        self.use("record")
        code, out, err = wb("image", "a red dragon", "--n", "2", "--out", str(out_dir / "r"))
        self.assertEqual(code, 0, err)
        self.assertNotIn("decide", out)
        self.assertEqual(len(self.srv.requests), 1)
        self.assertIn("a red dragon", self.srv.requests[0]["state"]["text"])
        self.assertEqual([r["point"] for r in decide.rows()], ["image"])
        self.use("suggest")
        code, out, err = wb("image", "a red dragon", "--n", "2", "--out", str(out_dir / "s"))
        self.assertEqual(code, 0, err)
        self.assertIn(f"decide is on: first wb image pick {out_dir / 's'}", out)
        self.assertEqual(len(self.srv.requests), 1)  # suggest asks only when the orchestrator picks
        decide.write({"url": None})
        self.assertNotIn("decide", wb("image", "a red dragon", "--n", "2", "--out", str(out_dir / "n"))[1])

    # --- a command backend: tureen decide (#1722) ---------------------------------------------------

    def tureen(self) -> Path:
        """The fake tureen on PATH; its directory (argv.json, how.json)."""
        bindir = Path(self.tmp.name) / "bin"
        bindir.mkdir(exist_ok=True)
        fake = bindir / "tureen"
        fake.write_text(f"#!{sys.executable}\n" + FAKE_TUREEN)
        fake.chmod(0o755)
        os.environ["PATH"] = f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}"
        return bindir

    def test_a_command_is_asked_with_tureens_flags_and_its_json_read(self):
        bindir = self.tureen()
        code, out, err = wb("decide", "suggest", "--command", "tureen decide --role judge")
        self.assertEqual(code, 0, err)
        self.assertEqual((decide.config()["command"], decide.config().get("url")), ("tureen decide --role judge", None))
        takes = [self.takes / f"dragon-{i}.png" for i in range(3)]
        code, out, err = wb("image", "pick", *map(str, takes), "--brief", "a green dragon")
        self.assertEqual(code, 0, err)
        lines = [ln.split() for ln in out.splitlines() if ln.startswith("  ")]
        self.assertEqual([(p, Path(f).name) for p, f in lines],
                         [("0.70", "dragon-2.png"), ("0.15", "dragon-0.png"), ("0.15", "dragon-1.png")])
        argv = json.loads((bindir / "argv.json").read_text())
        self.assertEqual(argv[:3], ["decide", "--role", "judge"])
        self.assertIn("--json", argv)
        state = next(a for a in argv if a.startswith("--state="))
        self.assertIn("a green dragon", state)
        self.assertIn("the attached image 3", state)
        self.assertIn("--question=pick=choice:take1,take2,take3", argv)
        crit = next(a for a in argv if a.startswith("--criteria=pick="))
        self.assertIn("Which image fits the brief best", crit)  # our instructions are its criteria
        # each option's description, which no flag carries, goes in the criteria: never dropped
        self.assertIn("The options: take1: image 1; take2: image 2; take3: image 3.", crit)
        self.assertEqual([a for a in argv if a.startswith("--image=")], [f"--image={t}" for t in takes])
        self.assertEqual(self.srv.requests, [])
        (row,) = decide.rows()
        self.assertEqual((row["model"], row["by"]), ("elephant-1", {"model": "elephant-1", "host": "Lab Box"}))
        code, out, _ = wb("decide")
        self.assertIn("command: tureen decide …", out)
        self.assertIn("on PATH", out)
        self.assertIn("last answered by elephant-1 on Lab Box (as it reports)", out)
        # a command is this machine's: hosted off, a local-only repo, still asked; noul and score map too
        Path(os.environ["WB_COMMANDS"]).write_text(json.dumps({"repos": {str(self.repo): {"local_only": True}}}))
        q = {"q": {"type": "noul", "instructions": "Is it a dragon?", "criteria": {"true": "a dragon"}},
             "s": {"type": "score", "instructions": "How green?", "criteria": ["not", "a little", "very"]}}
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)
        code, out, err = wb("decide", "ask", "--state", "-a state that starts like a flag", "--question", json.dumps(q))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"q": {"type": "noul", "noul": 0.9},
                                           "s": {"type": "score", "score": 1.0, "legend": {}}})
        self.assertIn("answered by elephant-1 on Lab Box", err)
        argv = json.loads((bindir / "argv.json").read_text())
        self.assertIn("--state=-a state that starts like a flag", argv)
        self.assertIn("--criteria=q=Is it a dragon? Yes means: a dragon.", argv)
        self.assertIn("--question=s=score:not,a little,very", argv)

    def test_a_commands_failures_are_one_line_and_what_it_cant_carry_never_runs_it(self):
        bindir = self.tureen()
        self.assertEqual(wb("decide", "suggest", "--command", "tureen decide")[0], 0)
        how = bindir / "how.json"
        q = {"q": {"type": "noul", "instructions": "yes?"}}
        for said, want in (({"error": "The host refused the request with status 401.", "exit": 1},
                            "tureen exited 1: The host refused the request with status 401."),
                           ({"exit": 5, "stderr": "tureen: There is no folder for the socket"},
                            "tureen exited 5: There is no folder for the socket"),
                           ({"answers": {"q": {"type": "refusal", "extra": {"reason": "x"}}}},
                            "tureen: question 'q' was refused"),
                           ({"sleep": 3}, "tureen took over 1 s")):
            how.write_text(json.dumps(said))
            with self.assertRaises(decide.DecideError) as cm:
                decide.ask("state", q, timeout=1)
            self.assertEqual(str(cm.exception), want)
        how.write_text(json.dumps({"error": "The host did not answer in time."}))
        code, out, err = wb("image", "pick", str(self.takes), "--brief", "a dragon")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("decide could not rank them (tureen exited 1: The host did not answer in time.)", out)
        self.assertEqual(out.count("dragon-"), 3)
        how.unlink()
        (bindir / "argv.json").unlink()
        for bad, want in (({"c": {"type": "choice", "criteria": {"red, green": None, "blue": None}}}, "option 'red, green'"),
                          ({"a=b": {"type": "noul"}}, "no '='"),
                          ({"s": {"type": "score", "criteria": ["low", "high, very"]}}, "a level holds a comma")):
            with self.assertRaisesRegex(decide.DecideError, want):
                decide.ask("state", bad)
        self.assertFalse((bindir / "argv.json").exists())  # never run with a part left out
        decide.write({"command": "no-such-tureen-here decide"})
        with self.assertRaisesRegex(decide.DecideError, "no-such-tureen-here isn't on PATH"):
            decide.ask("state", q)
        self.assertIn("no-such-tureen-here isn't on PATH", wb("decide")[1])
        os.environ["WB_TASK"] = "t1"  # an agent never names a program wb runs outside its lane
        self.assertEqual(wb("decide", "record", "--command", "tureen decide")[0], 3)

    def test_what_an_endpoint_cant_take_is_refused_by_name_never_sent_short(self):
        self.use("suggest")
        self.answers = lambda body: {k: {"type": "noul", "noul": 0.5} for k in body["questions"]}
        many = {f"q{i}": {"type": "noul", "instructions": "yes?"} for i in range(65)}
        with self.assertRaisesRegex(decide.DecideError, "^65 questions, and Ollama takes at most 64 a request$"):
            decide.ask("state", many)
        self.assertEqual(self.srv.requests, [])
        many.pop("q64")
        self.assertEqual(len(decide.ask("state", many)), 64)
        box = {"b": {"type": "box", "instructions": "the dragon's head"}}
        with self.assertRaisesRegex(decide.DecideError, "'b' is a box question, which Ollama doesn't take"):
            decide.ask("state", box, images=[self.takes / "dragon-0.png"])
        levels = {"s": {"type": "score", "instructions": "how?", "criteria": [str(i) for i in range(11)]}}
        with self.assertRaisesRegex(decide.DecideError, "11 levels: a score takes at most 10"):
            decide.ask("state", levels)
        # a WebP take: Ollama's is sent; an assets server takes only PNG or JPEG, and wb converts none
        from tests.test_chat_images import webp
        (self.takes / "dragon-3.webp").write_bytes(webp(4, 4))
        self.picks({"take1": 0.1, "take2": 0.2, "take3": 0.3, "take4": 0.4})
        n = len(self.srv.requests)
        self.assertIn("0.40", wb("image", "pick", str(self.takes), "--brief", "a dragon")[1])
        self.assertEqual(len(self.srv.requests[-1]["images"]), 4)
        self.assertEqual(wb("decide", "suggest", "--images", "assets")[0], 0)
        code, out, err = wb("image", "pick", str(self.takes), "--brief", "a dragon")
        self.assertEqual((code, err), (0, ""))
        said = [ln for ln in out.splitlines() if "decide" in ln]
        self.assertEqual(said, ["decide could not rank them (dragon-3.webp is WebP, and an assets server (TypeSafe's) "
                                "takes only PNG or JPEG (wb converts no images)): the takes as they are"], out)
        self.assertEqual(len([ln for ln in out.splitlines() if ln.startswith("  ")]), 4)  # listed, none left out
        self.assertEqual(len(self.srv.requests), n + 1)
        # every asset is named in the state (an assets server refuses one it doesn't), and a box goes there
        self.picks({"take1": 0.5, "take2": 0.5})
        decide.pick_takes([self.takes / "dragon-0.png", self.takes / "dragon-1.png"], "a dragon")
        sent = self.srv.requests[-1]
        self.assertEqual(len(sent["assets"]), 2)
        self.assertTrue(all(k in sent["state"]["images"].values() for k in sent["assets"]), sent["state"])
        self.assertEqual(self.srv.heads[-1].get("typesafe-danger-zone-images"), "true")
        self.answers = lambda body: {"b": {"type": "box", "box": {"top": 0, "left": 0, "bottom": 1, "right": 1}}}
        self.assertIn("b", decide.ask("state", box, images=[self.takes / "dragon-0.png"]))
        # Ollama's cloud (a model tagged cloud) takes four images a request: eight takes are refused, named
        for i in range(3, 8):
            (self.takes / f"dragon-{i}.png").write_bytes((self.takes / "dragon-0.png").read_bytes())
        self.assertEqual(wb("decide", "suggest", "--images", "ollama", "--model", "elephant-1:9b-cloud")[0], 0)
        n = len(self.srv.requests)
        pngs = sorted(self.takes.glob("*.png"))
        self.assertEqual(decide.pick_takes(pngs, "a dragon")[2], "8 images, and Ollama's cloud takes at most 4 a request")
        self.assertEqual(len(self.srv.requests), n)
