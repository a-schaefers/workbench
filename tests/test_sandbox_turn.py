"""A sandboxed conversation's turn (sandbox.turn, Phase 4, 2026-12-07): its OpenCode server in the
profile's lane and its client outside it, the model held (the GPU lease, or a provider slot with
its keyhole) before the lane is drawn, an environment made from nothing, the backing task under
sandbox/, a prompt of the messages alone, and an interrupt or a killed driver that leaves nothing
running.

The OpenCode here is the fake's (`serve --stdio` and `run --server`, tests/fake_opencode.py), and
the lane is drawn as context draws it (profile_lane) but not entered: lane.py on a real kernel is
ProfileLaneKernel's, and the real OpenCode under the real lane ProfileRealOpenCode's and
ProfileRealTurn's (test_profile_lane.py). FAKE_* settings reach the fake through
WB_OPENCODE_BIN (`env FAKE_…=… python fake_opencode.py`): the turn's environment is made from
nothing, so the test's own never reaches it."""
import contextlib
import json
import os
import select
import shlex
import signal
import socket
import subprocess
import sys
import time
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

import io
from contextlib import redirect_stderr, redirect_stdout

from workbench import chat, cli, console, context, headless, meter, models, netns, profiles, routes, runner, \
    sandbox, savings, store
from tests import test_profile_lane as pl   # the modules: their test classes would run here too
from tests import test_workbench as tw

FAKE = tw.ROOT / "tests" / "fake_opencode.py"

# A detached driver as headless.start spawns it (`python -m workbench.headless <thread>`), with the
# test's machine and profile patched in first: a profile on a machine that holds one, its lane
# drawn but not entered
DRIVER = r'''
import json, sys, types
from pathlib import Path
from unittest import mock
from workbench import chat, context, headless, lane, profiles
cfg = json.loads(sys.argv[1])
p = types.SimpleNamespace(**{**cfg["profile"], "socket": Path(cfg["profile"]["socket"])})
real = context.profile_lane
for target, name, value in ((lane, "abi", lambda: 11), (lane, "kind", lambda: "landlock"),
                            (context, "_macos", lambda: False), (context, "SHIM", Path(cfg["shim"])),
                            (profiles, "load", lambda name: p), (profiles, "_verdict", lambda q: ("", "", "")),
                            (context, "profile_wrap", lambda task, q, ports=(): (lambda cmd, **kw: list(cmd), real(task, q, ports)))):
    mock.patch.object(target, name, value).start()
if not cfg["netns"]:  # Phase 4's turn, the allow-only lane alone (pl.ProfileCase's NETNS)
    mock.patch.object(context, "profile_net_why", lambda: cfg["no_net"]).start()
sys.exit(headless._main(cfg["thread"]))
'''


def gone(pid: int, wait: float = 30) -> bool:
    """Whether process ``pid`` has ended, waiting for it up to ``wait`` seconds on its pidfd (the
    event, never a sleep), and reaped when it is this process's: a killed driver's server and
    client are orphans, and in the tests' PID namespace (`unshare --pid --fork`) this process is
    their init, so unreaped they stay zombies that read as alive (chat._alive)."""
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        return True
    try:
        ended = bool(select.select([fd], [], [], wait)[0])
    finally:
        os.close(fd)
    if ended:
        with contextlib.suppress(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)
    return ended


@unittest.skipUnless(sys.platform.startswith("linux"), "pidfd waits are Linux's (a turn under Seatbelt: test_profile_lane.ProfileRealTurn)")
class SandboxCase(pl.ProfileCase):
    """A profile `browse` on a machine that holds one, a sandboxed conversation opened on it, and
    the fake OpenCode; the lane is drawn (context.profile_lane) but not entered."""

    def setUp(self):
        super().setUp()
        self.held()
        tmp = Path(self.tmp.name)
        self.serve_log, self.runs, self.prompts = tmp / "serve.jsonl", tmp / "runs.jsonl", tmp / "prompts.jsonl"
        self.scenario("ok")
        self.p = pl.profile(self.sock)
        self.verdict = ("", "", "")  # profiles._verdict's (step, why, code): ready() and its code
        self.wrapped, self.drawn, self.order, self.clients = [], [], [], []
        for target, name, value in (
                (profiles, "load", lambda name: self.p), (profiles, "_verdict", lambda p: self.verdict),
                (context, "profile_wrap", self.wrap)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(self.stop_turns)
        self.t = headless.open_thread(str(self.repo), "user", {"driver": "opencode", "profile": "browse"})
        self.tid = self.t["thread"]
        self.task = store.SandboxTask(store.sandbox_name(self.tid))

    def scenario(self, name: str, **more) -> None:
        """The fake's scenario and its logs, through WB_OPENCODE_BIN (the turn's environment is
        made from nothing)."""
        fake = {"FAKE_SCENARIO": name, "FAKE_NO_MCP": "1", "FAKE_SERVE_LOG": str(self.serve_log),
                "FAKE_RUNS": str(self.runs), "FAKE_PROMPTS": str(self.prompts), **more}
        os.environ["WB_OPENCODE_BIN"] = shlex.join(["env", *(f"{k}={v}" for k, v in fake.items()),
                                                    sys.executable, str(FAKE)])

    def wrap(self, task, p, ports=()):
        """context.profile_wrap as drawn (profile_lane's lists), its command recorded and run as
        it is: what the lane would hold is ProfileLaneKernel's. The server's command in `wrapped`,
        the client's (its lane's one port with it) in `clients`."""
        drawn = context.profile_lane(task, p, ports)
        self.order.append("lane")
        self.drawn.append({"task": task.name, "ports": list(ports), "holders": models.holders(),
                           "keyhole": runner.CURRENT.get("keyhole")})

        def wrap(cmd, client_port=None):
            (self.wrapped.append(list(cmd)) if client_port is None else self.clients.append((client_port, list(cmd))))
            return list(cmd)
        return wrap, drawn

    def stop_turns(self):
        """No driver, server or client outlives the test."""
        d = headless.thread_dir(self.tid) if hasattr(self, "tid") else None
        cur = store.read_json(d / "turn.json", None) if d else None
        for k in ("pgid", "child", "serve"):
            if isinstance((cur or {}).get(k), int):
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(cur[k], signal.SIGKILL)

    def send(self, text="hello there") -> dict:
        return chat.send(text, "user", None, thread=self.tid, repo=str(self.repo), held=True)

    def turn(self, *texts) -> dict:
        """One turn in this process, as the driver runs it, on messages ``texts``."""
        return headless.turn(chat.thread_record(self.tid), [self.send(x) for x in texts or ("hello there",)])

    def served(self, kind=None) -> list[dict]:
        rows = [json.loads(x) for x in self.serve_log.read_text().splitlines()] if self.serve_log.exists() else []
        return [r for r in rows if kind is None or r["kind"] == kind]

    def answers(self) -> list[dict]:
        return [r for r in chat.thread_rows(self.tid) if r.get("from") != "user"]

    def gpu(self) -> models.Model:
        return models.resolve("ollama/qwen3.8-27b")

    def api(self, **over) -> models.Model:
        return models.Model(**{"id": "meterco/priced-1", "provider": "meterco", "name": "priced-1",
                               "base_url": "https://api.meterco.example/v1", "engine": "api", "label": "priced",
                               "kind": "api", "key": "stored", "package": "@opencode/ai/providers/openai-compatible",
                               "config": {"cost": [{"input": 5000, "output": 0, "cache": {"read": 0, "write": 0}}],
                                          "limit": {"context": 200000, "output": 8192}, "variants": []},
                               **over})

    def routed(self, m: models.Model):
        """The profile's role resolves to ``m``."""
        via = {"via": m.kind if m.kind == "api" else "gpu", "role": "significant"}
        patch = mock.patch.object(routes, "resolve", lambda *a, **k: (m, "", "", dict(via)))
        patch.start()
        self.addCleanup(patch.stop)

    def keyhole(self, book: dict | None = None):
        """runner.start_keyhole's stand-in: a keyhole object on port 40123 (its base and token, as
        keyhole.layer_options reads them), its start and close recorded; ``book``, a usage its
        response would have booked through the meter's hook (keyhole.start's on_usage)."""
        kh = types.SimpleNamespace(port=40123, base="http://127.0.0.1:40123/v1", token="kh-token", closed=[])

        def start(task, m):
            self.order.append("keyhole")
            kh.task, kh.model = task, m
            kh.close = lambda reason=None: kh.closed.append(True)
            if book:
                meter.for_task(task, m).on_usage(book)
            return kh
        patch = mock.patch.object(runner, "start_keyhole", start)
        patch.start()
        self.addCleanup(patch.stop)
        return kh

    def driver(self) -> subprocess.Popen:
        """The thread's detached driver, started as headless.start starts one (turn.json under
        turn.lock, its group its own), with this test's patches."""
        d = headless.thread_dir(self.tid)
        d.mkdir(parents=True, exist_ok=True)
        cfg = {"thread": self.tid, "shim": str(context.SHIM), "profile": {**vars(self.p), "socket": str(self.p.socket)},
               "netns": self.NETNS, "no_net": pl.NO_NET}
        with store.locked(d / "turn.lock"):
            proc = subprocess.Popen([sys.executable, "-c", DRIVER, json.dumps(cfg)], cwd=tw.ROOT,
                                    stdout=subprocess.DEVNULL, stderr=open(d / "turn.log", "a"),
                                    start_new_session=True)
            store.write_json(d / "turn.json", {"pid": proc.pid, "start": chat._started(proc.pid), "ts": store.now(),
                                               "boot": store.boot_id(), "pgid": proc.pid})
        self.addCleanup(proc.wait)
        # cleanups run last first: the turn's groups are killed before that wait, so a test that
        # fails mid-turn fails, never waits out a hanging fake (a mutation check hung 17 min, 2026-12-07)
        self.addCleanup(self.stop_turns)
        return proc

    def under_way(self) -> dict:
        """turn.json once the fake's run has begun in the server (its first event written)."""
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            cur = store.read_json(headless.thread_dir(self.tid) / "turn.json", None) or {}
            if self.served("run") and isinstance(cur.get("serve"), int) and isinstance(cur.get("child"), int) \
                    and sandbox.events_path(self.tid).exists() and sandbox.events_path(self.tid).read_text():
                return cur
            time.sleep(0.05)
        self.fail(f"no turn under way: {(headless.thread_dir(self.tid) / 'turn.log').read_text()}")


class SandboxTurn(SandboxCase):
    def test_a_sandboxed_turn_runs_serve_in_the_profile_lane_and_run_with_server_outside_it(self):
        # 3a's finding, OpenCode 2.4.1 (2026-12-07): `run` alone dials a private server on a port
        # the kernel picks, which no allow-only lane can name; so the server runs in the lane and
        # the client outside it, one password between them
        row = self.turn()
        self.assertEqual((row["outcome"], row["host"], row["profile"]), ("ran", "sandbox", "browse"))
        self.assertEqual(len(self.wrapped), 1)                     # one command in the lane: the server
        self.assertEqual(self.wrapped[0][-6:], ["serve", "--stdio", "--port", "0", "--hostname", "127.0.0.1"])
        run = self.served("run")[0]
        argv = run["argv"]
        self.assertEqual(argv[argv.index("--session") + 1], self.t["session"])   # wb's id, minted at thread/new
        self.assertEqual(argv[argv.index("--agent") + 1], context.AGENT)
        self.assertEqual(argv[argv.index("--title") + 1], "sandbox: browse")      # no title request spent
        self.assertTrue({"--auto", "--format"} <= set(argv))
        self.assertNotEqual(run["client"], run["server"])           # the client is no process of the server's
        self.assertEqual(run["cwd"], str(context.profile_workdir(self.task)))
        self.assertEqual(run["client_pwd"], str(context.profile_workdir(self.task)))
        self.assertEqual([r["kind"] for r in self.served()], ["run", "eof"])  # the server ended with the turn
        self.turn("and again")                                      # the session continued, untitled
        again = self.served("run")[1]["argv"]
        self.assertEqual(again[again.index("--session") + 1], self.t["session"])
        self.assertNotIn("--title", again)
        self.assertEqual(chat.thread_record(self.tid)["title"], "sandbox: browse")

    def test_the_turns_environment_holds_none_of_the_drivers_variables(self):
        # the driver's environment holds the user's keys, PATH entries and OpenCode settings, any
        # of which would reach past the keyhole or the layer: the turn's is made from nothing
        leaks = {"ANTHROPIC_API_KEY": "sk-LEAK", "OPENCODE_CONFIG_CONTENT": '{"LEAK": 1}', "AI_AGENT": "LEAK",
                 "OPENCODE_SESSION_ID": "ses_LEAK", "CLAUDECODE": "1", "PYTHONPATH": "/LEAK",
                 "OPENCODE_DB": "/LEAK.db", "WB_ACTOR": "web", "SSH_AUTH_SOCK": "/LEAK.sock"}
        with mock.patch.dict(os.environ, leaks):
            self.turn()
        layer = context.rules_dir(self.task) / "opencode.json"
        lane_env = context.profile_home_env(self.task)
        allowed = {"PATH", "LANG", "PWD", "OPENCODE_CONFIG", "OPENCODE_CONFIG_CONTENT", "OPENCODE_PASSWORD",
                   *lane_env, *runner.PROJECT_CONFIG_OFF, *runner.CLAUDE_CODE_OFF, *runner.OPENCODE_ENV}
        run = self.served("run")[0]
        for who, names in (("server", run["env_names"]), ("client", run["client_env"])):
            own = {n for n in names if not n.startswith("FAKE_")}   # the fake's own, through `env`
            self.assertLessEqual(own, allowed, who)
            self.assertFalse(own & (set(leaks) - allowed), who)     # the lane's own OPENCODE_DB, the layer's content
        ran = [json.loads(x) for x in self.runs.read_text().splitlines()][0]
        self.assertEqual(json.loads(ran["content"]), {"agents": context.AGENT_ENTRY, "plugins": [context.PLUGIN_OFF]})
        self.assertEqual((ran["xdg_data"], ran["opencode_db"]), (lane_env["XDG_DATA_HOME"], lane_env.get("OPENCODE_DB")))
        self.assertEqual(layer.stat().st_mode & 0o777, 0o600)
        # the password is no file's: the layer, the rules, the roster and the turn's files hold none
        self.assertNotIn("OPENCODE_PASSWORD", layer.read_text())
        self.assertNotIn("serve_url", json.dumps(store.read_json(headless.thread_dir(self.tid) / "turn.json", {})))

    def test_an_api_profiles_keyhole_is_up_before_the_lane_is_drawn_and_its_port_is_the_only_one(self):
        store.write_json(Path(os.environ["WB_ROUTES"]), {"v": 1, "day_usd": 100, "roles": {}})  # a cap: as a task's start
        m = self.api()
        self.routed(m)
        kh = self.keyhole()
        row = self.turn()
        self.assertEqual(row["outcome"], "ran", row)
        self.assertEqual(self.order, ["keyhole", "lane"])
        self.assertEqual(self.drawn[0]["ports"], [40123])          # the keyhole's alone, never 443
        layer = json.loads((context.rules_dir(self.task) / "opencode.json").read_text())
        opts = layer["provider"]["meterco"]["options"]
        self.assertEqual((opts["baseURL"], opts["apiKey"]), (kh.base, kh.token))  # never the key
        self.assertEqual(layer["small_model"], m.id)
        self.assertTrue(kh.closed)                                  # closed with the turn
        self.assertNotIn("keyhole", runner.CURRENT)
        self.assertEqual(self.task.spec["via"], "api")
        self.assertTrue(row["metered"])

    def test_a_gpu_profile_takes_the_gpu_lease_for_the_turn_and_gives_it_back(self):
        m = self.gpu()
        self.routed(m)
        row = self.turn()
        self.assertEqual(row["outcome"], "ran", row)
        held = self.drawn[0]["holders"]
        self.assertEqual([h["task"] for h in held.values()], [self.task.name])   # held while the lane is drawn
        kh = self.drawn[0]["keyhole"]                               # a keyless keyhole in front of it
        self.assertEqual(self.drawn[0]["ports"], [kh.port])         # its port alone, never the server's 11434
        self.assertEqual(models.holders(), {})                      # and given back
        layer = json.loads((context.rules_dir(self.task) / "opencode.json").read_text())
        self.assertEqual(list(layer["provider"]["ollama"]["models"]), ["qwen3.8-27b"])  # the one model
        opts = layer["provider"]["ollama"]["options"]
        self.assertEqual((opts["baseURL"], opts["apiKey"]), (kh.base, kh.token))
        self.assertEqual(layer["provider"]["ollama"]["models"]["qwen3.8-27b"]["provider"]["api"], kh.base)
        self.assertTrue(kh.closed)                                  # closed with the turn
        self.assertNotIn("keyhole", runner.CURRENT)
        self.assertNotIn("metered", row)

    def test_a_v2_local_provider_is_converted_to_v1_in_the_turns_layer_and_discovered(self):
        # #1905 (2026-12-08): discovery reads both `provider` and V2 `providers`, while
        # profile_config read only `provider` and left a V2-only local server empty
        cfg_path = Path(os.environ["WB_OPENCODE_CONFIG"])
        cfg_path.write_text(json.dumps({
            "providers": {
                "v2srv": {
                    "package": "@ai-sdk/openai-compatible",
                    "name": "Local V2",
                    "settings": {"baseURL": "http://127.0.0.1:1234/v1", "apiKey": "secret-v2", "timeout": 120000},
                    "models": {
                        "v2-coder": {
                            "id": "coder-id",
                            "name": "V2 Coder",
                            "limit": {"context": 32768, "output": 4096},
                            "settings": {"temperature": 0.1, "max_tokens": 2048,
                                         "baseURL": "http://127.0.0.1:1234/v1"},
                            "capabilities": {"tools": True, "input": ["text"], "output": ["text"]},
                            "variants": [{"id": "low", "settings": {"reasoningEffort": "low"}}],
                        },
                        "other": {"limit": {"context": 8192, "output": 1024}},
                    },
                },
                "ollama": {
                    "package": "ollama-ai-provider",
                    "settings": {"baseURL": "http://127.0.0.1:11434"},
                    "models": {"native": {"limit": {"context": 16384, "output": 2048}}},
                },
            }
        }))
        with mock.patch.object(models, "ollama_answers", return_value=True):
            found = models.discover()
        self.assertEqual(found["ollama/native"].problem, "")
        m = found["v2srv/v2-coder"]
        self.routed(m)
        row = self.turn()
        self.assertEqual(row["outcome"], "ran", row)
        kh = self.drawn[0]["keyhole"]
        layer = json.loads((context.rules_dir(self.task) / "opencode.json").read_text())
        self.assertNotIn("providers", layer)
        prov = layer["provider"]["v2srv"]
        self.assertEqual(prov["npm"], "@ai-sdk/openai-compatible")
        self.assertEqual(prov["name"], "Local V2")
        for v2k in ("package", "settings"):
            self.assertNotIn(v2k, prov)
        self.assertEqual(prov["options"]["timeout"], 120000)
        self.assertEqual((prov["options"]["baseURL"], prov["options"]["apiKey"]), (kh.base, kh.token))
        self.assertEqual(list(prov["models"]), ["v2-coder"])
        own = prov["models"]["v2-coder"]
        self.assertEqual((own["id"], own["name"]), ("coder-id", "V2 Coder"))
        self.assertEqual(own["limit"], {"context": 32768, "output": 4096})
        self.assertEqual(own["options"]["temperature"], 0.1)
        self.assertEqual(own["options"]["max_tokens"], 2048)
        self.assertEqual((own["options"]["baseURL"], own["options"]["apiKey"]), (kh.base, kh.token))
        self.assertEqual(own["provider"]["api"], kh.base)
        self.assertEqual(own["modalities"], {"input": ["text"], "output": ["text"]})
        self.assertIs(own["tool_call"], True)
        self.assertEqual(own["variants"], {"low": {"reasoningEffort": "low"}})
        for v2k in ("settings", "capabilities"):
            self.assertNotIn(v2k, own)
        self.assertEqual(layer["compaction"]["buffer"], runner.compaction_buffer(own))

    def test_a_local_provider_without_npm_defaults_to_openai_compatible_in_the_turns_layer(self):
        # #1959 (2026-12-08): an ollama (or V2) local provider without `npm`/`package` reached
        # the sandboxed OpenCode with no package, which behind start_local's keyhole fails with
        # provider.no-route because the keyhole blocks OpenCode's /api/tags probe.
        cfg_path = Path(os.environ["WB_OPENCODE_CONFIG"])
        for shape in ("v1", "v2"):
            with self.subTest(shape=shape):
                if shape == "v1":
                    cfg_path.write_text(json.dumps({
                        "provider": {
                            "ollama": {
                                "options": {"baseURL": "http://127.0.0.1:11434/v1"},
                                "models": {"qwen3.8-27b": {"limit": {"context": 32768, "output": 4096}}},
                            }
                        }
                    }))
                else:
                    cfg_path.write_text(json.dumps({
                        "providers": {
                            "ollama": {
                                "settings": {"baseURL": "http://127.0.0.1:11434/v1"},
                                "models": {"qwen3.8-27b": {"limit": {"context": 32768, "output": 4096}}},
                            }
                        }
                    }))
                with mock.patch.object(models, "ollama_answers", return_value=True):
                    m = models.discover()["ollama/qwen3.8-27b"]
                cfg = runner.profile_config(self.task, m)
                self.assertEqual(cfg["provider"]["ollama"]["npm"], "@ai-sdk/openai-compatible")
        # Full turn with V1 ollama without npm writes the default into the turn's layer
        cfg_path.write_text(json.dumps({
            "provider": {
                "ollama": {
                    "options": {"baseURL": "http://127.0.0.1:11434/v1"},
                    "models": {"qwen3.8-27b": {"limit": {"context": 32768, "output": 4096}}},
                }
            }
        }))
        with mock.patch.object(models, "ollama_answers", return_value=True):
            m = models.discover()["ollama/qwen3.8-27b"]
        self.routed(m)
        row = self.turn()
        self.assertEqual(row["outcome"], "ran", row)
        layer = json.loads((context.rules_dir(self.task) / "opencode.json").read_text())
        self.assertEqual(layer["provider"]["ollama"]["npm"], "@ai-sdk/openai-compatible")

    def test_a_local_provider_or_model_with_its_own_npm_keeps_it_in_the_turns_layer(self):
        # #1959 (2026-12-08): when the provider or the model entry already names an `npm` /
        # `package`, profile_config preserves it instead of overwriting or adding a default.
        cfg_path = Path(os.environ["WB_OPENCODE_CONFIG"])
        cases = (
            ("v1_provider", {
                "provider": {
                    "ollama": {
                        "npm": "ollama-ai-provider",
                        "options": {"baseURL": "http://127.0.0.1:11434"},
                        "models": {"native": {"limit": {"context": 16384, "output": 2048}}},
                    }
                }
            }, "ollama-ai-provider", None),
            ("v2_provider", {
                "providers": {
                    "ollama": {
                        "package": "ollama-ai-provider",
                        "settings": {"baseURL": "http://127.0.0.1:11434"},
                        "models": {"native": {"limit": {"context": 16384, "output": 2048}}},
                    }
                }
            }, "ollama-ai-provider", None),
            ("v1_model_provider_npm", {
                "provider": {
                    "ollama": {
                        "options": {"baseURL": "http://127.0.0.1:11434"},
                        "models": {
                            "native": {
                                "provider": {"npm": "custom-model-npm"},
                                "limit": {"context": 16384, "output": 2048},
                            }
                        },
                    }
                }
            }, None, "custom-model-npm"),
            ("v2_model_package", {
                "providers": {
                    "ollama": {
                        "settings": {"baseURL": "http://127.0.0.1:11434"},
                        "models": {
                            "native": {
                                "package": "custom-v2-model-pkg",
                                "limit": {"context": 16384, "output": 2048},
                            }
                        },
                    }
                }
            }, None, "custom-v2-model-pkg"),
        )
        for label, doc, prov_npm, model_npm in cases:
            with self.subTest(label=label):
                cfg_path.write_text(json.dumps(doc))
                with mock.patch.object(models, "ollama_answers", return_value=True):
                    m = models.discover()["ollama/native"]
                cfg = runner.profile_config(self.task, m)
                prov = cfg["provider"]["ollama"]
                if prov_npm is not None:
                    self.assertEqual(prov.get("npm"), prov_npm)
                else:
                    self.assertNotIn("npm", prov)
                    self.assertEqual(prov["models"]["native"]["provider"]["npm"], model_npm)

    def test_an_api_alias_and_custom_provider_carry_npm_and_model_id_without_user_secrets(self):
        # #1933 (2026-12-08): profile_config started the API branch from `base = {}`, so in a
        # sandboxed turn's isolated HOME an alias lost its `id` (403 from keyhole.other_model) and
        # an off-catalog custom provider lost its `npm`, while copying the user's entry would leak
        # apiKey/headers/env/baseURL/sibling models.
        store.write_json(Path(os.environ["WB_ROUTES"]), {"v": 1, "day_usd": 100, "roles": {}})
        cfg_path = Path(os.environ["WB_OPENCODE_CONFIG"])
        cfg_path.write_text(json.dumps({
            "provider": {
                "customco": {
                    "npm": "@ai-sdk/anthropic",
                    "env": ["CUSTOMCO_SECRET_ENV"],
                    "options": {
                        "apiKey": "sk-USER-SECRET-KEY",
                        "baseURL": "https://user-secret-base.invalid/v1",
                        "headers": {"X-User-Header": "secret-hdr"},
                    },
                    "models": {
                        "alias-1": {
                            "id": "upstream/real-model",
                            "headers": {"X-Model-Header": "model-secret"},
                            "limit": {"context": 128000, "output": 4096},
                        },
                        "sibling-secret": {"id": "upstream/sibling-model"},
                    },
                }
            }
        }))
        m = self.api(
            id="customco/alias-1", provider="customco", name="upstream/real-model",
            base_url="https://api.customco.example/v1", package="@ai-sdk/anthropic",
            config={"limit": {"context": 128000, "output": 4096},
                    "cost": [{"input": 1000, "output": 2000, "cache": {"read": 0, "write": 0}}],
                    "variants": []},
        )
        self.routed(m)
        kh = self.keyhole()
        row = self.turn()
        self.assertEqual(row["outcome"], "ran", row)
        layer_text = (context.rules_dir(self.task) / "opencode.json").read_text()
        layer = json.loads(layer_text)
        prov = layer["provider"]["customco"]
        self.assertEqual(prov["npm"], "@ai-sdk/anthropic")
        self.assertEqual((prov["options"]["baseURL"], prov["options"]["apiKey"]), (kh.base, kh.token))
        self.assertNotIn("env", prov)
        self.assertNotIn("headers", prov["options"])
        self.assertEqual(list(prov["models"]), ["alias-1"])
        own = prov["models"]["alias-1"]
        self.assertEqual(own["id"], "upstream/real-model")
        self.assertEqual(own["limit"], {"context": 128000, "output": 4096})
        self.assertEqual((own["options"]["baseURL"], own["options"]["apiKey"]), (kh.base, kh.token))
        self.assertNotIn("headers", own)
        for secret in ("sk-USER-SECRET-KEY", "user-secret-base.invalid", "X-User-Header", "secret-hdr",
                       "X-Model-Header", "model-secret", "CUSTOMCO_SECRET_ENV", "sibling-secret",
                       "upstream/sibling-model"):
            self.assertNotIn(secret, layer_text)

        # Even when user config has no entry for the model (isolated / empty config) or without a
        # keyhole, npm and models.<key>.id are preserved cleanly alongside keyhole/routing/pins.
        cfg_path.write_text("{}")
        runner.CURRENT["keyhole"] = kh
        kh.task, kh.model = self.task, m
        self.addCleanup(runner.CURRENT.clear)
        isolated = runner.profile_config(self.task, m)
        self.assertEqual(isolated["provider"]["customco"]["npm"], "@ai-sdk/anthropic")
        self.assertEqual(isolated["provider"]["customco"]["models"]["alias-1"]["id"], "upstream/real-model")
        self.assertEqual(isolated["provider"]["customco"]["options"]["baseURL"], kh.base)
        self.assertEqual(isolated["provider"]["customco"]["options"]["apiKey"], kh.token)

        # Without a keyhole, npm and id remain intact
        runner.CURRENT.pop("keyhole", None)
        no_kh = runner.profile_config(self.task, m)
        self.assertEqual(no_kh["provider"]["customco"]["npm"], "@ai-sdk/anthropic")
        self.assertEqual(no_kh["provider"]["customco"]["models"]["alias-1"]["id"], "upstream/real-model")

        # OpenRouter alias + routing preserves both `id` and `options.provider`
        runner.CURRENT["keyhole"] = kh
        m_or = self.api(id="openrouter/or-alias", provider="openrouter", name="vendor/real-target",
                        base_url="https://openrouter.ai/api/v1", package="@openrouter/ai-sdk-provider")
        store.write_json(self.task.dir / "task.json", {**self.task.spec, "model": m_or.id, "order": ["deepinfra"]})
        kh.model = m_or
        or_cfg = runner.profile_config(self.task, m_or)
        self.assertEqual(or_cfg["provider"]["openrouter"]["npm"], "@openrouter/ai-sdk-provider")
        or_own = or_cfg["provider"]["openrouter"]["models"]["or-alias"]
        self.assertEqual(or_own["id"], "vendor/real-target")
        self.assertEqual(or_own["options"]["provider"], {"order": ["deepinfra"], "allow_fallbacks": False})

    def test_an_any_profile_on_a_lan_gpu_or_an_ollama_cloud_model_is_refused_with_its_code(self):
        # the lane's one TCP port is the keyhole's or a loopback server's: a model elsewhere would
        # fail every turn on its first request, so none starts (the integrator's code, 2026-12-07)
        gpu = self.gpu()
        for m in (models.Model(**{**vars(gpu), "base_url": "http://192.168.1.20:11434/v1"}),
                  models.Model(**{**vars(gpu), "remote": True}),
                  self.api(id="ollama/glm-5:cloud", provider="ollama", cloud=True, key="ollama"),
                  self.api(key="none")):
            with self.subTest(m.id), mock.patch.object(routes, "resolve", lambda *a, m=m, **k: (m, "", "", {"via": "gpu"})):
                row = self.turn()
                self.assertEqual((row["outcome"], row["code"]), ("error", sandbox.UNREACHABLE))
                self.assertEqual(self.answers()[-1]["code"], sandbox.UNREACHABLE)
                self.assertIn(m.id, self.answers()[-1]["text"])      # the profile rule's sentence names it
        self.assertEqual((self.wrapped, self.drawn), ([], []))      # no lane drawn, no server
        self.assertEqual(models.holders(), {})

    def test_the_backing_task_lives_under_sandbox_and_no_wb_command_lists_it(self):
        self.turn()
        d = store.home() / "sandbox" / store.sandbox_name(self.tid)
        self.assertEqual(self.task.dir, d)
        self.assertEqual((d.stat().st_mode & 0o777), 0o700)
        spec = self.task.spec
        self.assertEqual((spec["thread"], spec["profile"], spec["sandbox"]), (self.tid, "browse", True))
        self.assertEqual(context.rules_dir(self.task), d / "rules")
        self.assertFalse((store.home() / "rules" / self.task.name).exists())
        self.assertIsNone(store.NAME_RE.match(self.task.name))     # wb start can't take its name
        self.assertNotIn(self.task.name, [t.name for t in store.all_tasks()])
        self.assertFalse(store.task_dir(self.task.name).exists())
        self.assertNotIn(self.task.name, tw.run_wb("status"))
        self.assertNotIn(self.t["session"], json.dumps(store.read_json(headless.thread_dir(self.tid).parent / headless.INDEX, {})))
        self.assertEqual(self.task.dir / headless.EVENTS, sandbox.events_path(self.tid))
        self.assertTrue(sandbox.events_path(self.tid).read_text())  # the agent's words: under the backing task
        self.assertFalse((headless.thread_dir(self.tid) / headless.EVENTS).exists())

    def test_the_open_row_names_the_profile_and_the_delegate_that_opened_it(self):
        # the API's thread/new (2026-12-07) closes a thread whose record names no profile
        t = headless.open_thread(str(self.repo), "user", {"driver": "claude", "profile": "browse", "via": "hermes"},
                                 title="whatever it was asked")
        self.assertEqual((t["driver"], t["profile"], t["opened_via"], t["title"]),
                         ("opencode", "browse", "hermes", "sandbox: browse"))
        self.assertIsNone(self.t.get("opened_via"))

    def test_every_reply_wb_makes_into_a_sandboxed_thread_is_marked_its_own(self):
        # the API's half refuses any other writer into a sandboxed thread (chat.SANDBOX_OWN,
        # 2026-12-07): an unmarked reply raised there, and the answer was lost
        said, real = [], chat.reply

        def reply(*a, **k):
            said.append(k.get("own"))
            return real(*a, **k)                                    # the real guard: an unmarked one raises
        with mock.patch.object(chat, "reply", reply):
            self.turn()                                             # an answer
            self.verdict = ("socket", "its socket doesn't answer (start the profile, then try again)",
                            profiles.STEP_CODES["socket"])
            self.turn("still there?")                               # an error row (failed_reply)
        self.assertEqual(said, [True, True])

    def test_the_reply_is_the_text_after_the_last_tool_call_and_lands_in_the_thread(self):
        mid = self.send("write the answer")
        headless.turn(chat.thread_record(self.tid), [mid])
        said = self.answers()
        self.assertEqual([(r["text"], r["re"], r["auto"]) for r in said], [("Wrote answer.txt = 42.", [mid["id"]], True)])
        self.assertEqual(headless.turns(self.tid)[0]["session"], self.t["session"])

    def test_a_sandboxed_turn_never_runs_on_opencodes_background_service(self):
        # the service runs in the user's own OpenCode home, with their config, outside any lane
        with mock.patch.object(headless, "opencode_host", side_effect=AssertionError("asked the service")), \
                mock.patch.object(headless, "unavailable", side_effect=AssertionError("the orchestrator's model")), \
                mock.patch.object(headless, "_argv", side_effect=AssertionError("a standalone run")):
            row = self.turn()
        self.assertEqual((row["outcome"], row["host"]), ("ran", "sandbox"))
        self.assertTrue(all("--standalone" not in r["argv"] for r in self.served("run")))

    def test_the_prompt_carries_the_messages_alone_no_repo_no_skill_no_wb(self):
        self.turn("first, a question", "then another")
        prompt = json.loads(self.prompts.read_text().splitlines()[0])
        self.assertEqual(prompt, "first, a question\n\nthen another")
        for unseen in (str(self.repo), "wb ", "skill", "[web chat]", "workbench"):
            self.assertNotIn(unseen, prompt.lower() if unseen == "workbench" else prompt)

    def test_the_api_spend_is_booked_once_under_the_day_cap_and_spend_usd_counts_it_once(self):
        # the keyhole books each response through the backing task's meter, in spend-api.jsonl
        # under the day cap; the turn's row keeps OpenCode's estimate, which spend leaves out
        store.write_json(Path(os.environ["WB_ROUTES"]), {"v": 1, "day_usd": 100, "roles": {}})
        m = self.api()
        self.routed(m)
        self.keyhole(book={"prompt_tokens": 1000, "completion_tokens": 0})
        self.scenario("ok", FAKE_STEP_COST="0.25")
        row = self.turn()
        self.assertEqual((row["outcome"], row["metered"], row["usd"]), ("ran", True, 0.25))
        booked = [r for r in store.read_jsonl(meter.ledger_path())[0] if r.get("task") == self.task.name]
        self.assertEqual([(r["kind"], r["usd"]) for r in booked], [("step", 5.0)])
        self.assertEqual(meter.today()["usd"], 5.0)
        self.assertEqual(headless.spend(self.tid), 5.0)            # the ledger's, once: never 5.25
        self.assertEqual(savings.spent()["usd"], 5.0)               # wb spend's total: the ledger's row, once

    def test_a_profile_whose_emacs_stopped_between_turns_fails_the_turn_with_its_code(self):
        self.assertEqual(self.turn()["outcome"], "ran")
        self.verdict = ("socket", "its socket doesn't answer (start the profile, then try again)",
                            profiles.STEP_CODES["socket"])
        row = self.turn("still there?")
        self.assertEqual((row["outcome"], row["code"]), ("error", "profile_no_answer"))
        said = self.answers()[-1]
        self.assertEqual((said["kind"], said["code"]), ("error", "profile_no_answer"))
        self.assertIn("start the profile", said["text"])
        self.assertEqual(len(self.wrapped), 1)                      # no second server
        self.verdict = ("machine", "Landlock is off (wb lane on)", profiles.rule_code("lane-off"))
        self.assertEqual(self.turn("and now?")["code"], "profile_lane_off")
        # a lane refused as it is drawn: the rule's code from the same table (profiles.rule_code)
        self.verdict = ("", "", "")
        with mock.patch.object(context, "profile_refused", lambda p: ("lane-off", "Landlock is off")):
            self.assertEqual(self.turn("and then?")["code"], "profile_lane_off")


class SandboxStop(SandboxCase):
    def setUp(self):
        super().setUp()
        self.scenario("hang")

    def test_an_interrupt_ends_the_server_and_the_client_and_releases_the_lease(self):
        # the 2026-12-07 probe: SIGTERM to the client alone leaves the server's turn running and
        # paying; the driver POSTs interrupt to the server, then ends the server's group
        self.routed(self.gpu())
        self.send("think hard")
        driver = self.driver()
        cur = self.under_way()
        self.assertTrue(models.holders())
        self.assertTrue(headless.kill(self.tid))
        self.assertTrue(gone(driver.pid))
        for pid in (cur["serve"], cur["child"]):
            self.assertTrue(gone(pid), pid)
        self.assertEqual([r["kind"] for r in self.served()], ["run", "interrupt", "eof"])
        self.assertEqual(self.served("interrupt")[0]["session"], self.t["session"])
        self.assertEqual(models.holders(), {})
        self.assertEqual(headless.turns(self.tid)[-1]["outcome"], "stopped")

    def test_a_driver_killed_outright_leaves_no_server_running(self):
        # SIGKILL runs no finally: the server's stdin closes with the driver, and it ends on EOF
        # with the turns it runs
        self.routed(self.gpu())
        self.send("think hard")
        driver = self.driver()
        cur = self.under_way()
        os.kill(driver.pid, signal.SIGKILL)
        self.assertTrue(gone(driver.pid))
        self.assertTrue(gone(cur["serve"]), "the server outlived its driver")
        self.assertTrue(gone(cur["child"]), "the client outlived its server")
        self.assertEqual([r["kind"] for r in self.served()], ["run", "eof"])

    def test_a_cut_sandboxed_turns_reply_names_no_way_to_attach(self):
        # a sandboxed conversation has no terminal to continue it in: CUT_REPLY's `wb attach`
        # would name a command that refuses it
        self.routed(self.gpu())
        mid = self.send("think hard")
        driver = self.driver()
        cur = self.under_way()
        os.kill(driver.pid, signal.SIGKILL)
        for pid in (driver.pid, cur["serve"], cur["child"]):
            self.assertTrue(gone(pid), pid)
        self.assertEqual(headless.recover(self.tid), [self.tid])
        said = [r for r in self.answers() if mid["id"] in (r.get("re") or [])]
        self.assertEqual(len(said), 1)
        # 2.4.1's client prints ECONNRESET as its server goes with the driver (the fake does too):
        # read as a turn that failed on its host, never a cut, before the turn review (2026-12-07)
        self.assertTrue(said[0]["text"].startswith("Workbench: a crash cut off the turn"), said[0]["text"])
        self.assertNotEqual(said[0].get("kind"), "error")
        for unseen in ("attach", "At the computer", "wb "):
            self.assertNotIn(unseen, said[0]["text"])
        self.assertEqual(headless.turns(self.tid)[-1]["outcome"], "interrupted")
        # the next turn carries on with the cut one's quote, kept in the backing task till then
        self.assertTrue((self.task.dir / headless.CUT_FILE).exists())
        self.scenario("ok")
        self.assertEqual(self.turn("and now?")["outcome"], "ran")
        self.assertIn("think hard", json.loads(self.prompts.read_text().splitlines()[-1]))
        self.assertFalse((self.task.dir / headless.CUT_FILE).exists())


@unittest.skipUnless(sys.platform.startswith("linux") and not netns.probe(),
                     "this machine makes no network namespace for an unprivileged user (netns.probe)")
class SandboxNetns(SandboxCase):
    """The turn in the agent's own network namespace (Phase 3b, 2026-12-07), where this machine
    makes one: netns.py around the lane, the fake's server inside it on a fixed port, the client
    in a namespace of its own whose one address is the server's serve.sock, and the driver's own
    POSTs to that socket (the review of 2026-12-07: nothing of the turn listens on the host)."""

    NETNS = True

    def own_netns(self) -> str:
        return os.readlink("/proc/self/ns/net")

    def test_the_server_runs_in_a_namespace_of_its_own_and_the_client_reaches_it_through_the_bridge(self):
        row = self.turn()
        self.assertEqual(row["outcome"], "ran", row)
        inside = netns.serve_port([])
        self.assertEqual(self.wrapped[0][-6:], ["serve", "--stdio", "--port", str(inside), "--hostname", "127.0.0.1"])
        run = self.served("run")[0]
        self.assertNotEqual(run["netns"], self.own_netns())         # the server's namespace is not ours
        argv = run["argv"]
        self.assertEqual(argv[argv.index("--server") + 1] if "--server" in argv else None, None)  # its own flags
        # the client: its lane's one port the address it dials in its own namespace
        self.assertEqual([port for port, _ in self.clients], [netns.CLIENT_PORT])
        self.assertIn(f"http://127.0.0.1:{netns.CLIENT_PORT}", self.clients[0][1])
        self.assertEqual([r["kind"] for r in self.served()], ["run", "eof"])
        # nothing of the turn's bridges is left: their sockets, their threads
        net = self.task.dir / context.PROFILE_NET
        self.assertEqual(os.listdir(net), [])
        self.assertEqual(net.stat().st_mode & 0o777, 0o700)
        self.assertFalse([th for th in threading.enumerate() if th.name.startswith("netns-")])
        self.assertEqual(self.turn("and again")["outcome"], "ran")  # a second turn: net/ made anew

    def test_the_client_runs_in_a_namespace_of_its_own_and_nothing_of_the_turn_listens_on_the_host(self):
        # the review of 2026-12-07: the client outside every namespace followed a poisoned
        # server's redirect to any address, and its way in was a listener on the host's loopback
        listening, real = [], netns.listen_tcp
        with mock.patch.object(netns, "listen_tcp", lambda *a: listening.append(a) or real(*a)):
            row = self.turn()
        self.assertEqual(row["outcome"], "ran", row)
        self.assertEqual(listening, [])                             # no TCP listener in this process
        run = self.served("run")[0]
        # the client's own namespace: neither this process's nor the server's
        self.assertNotIn(run["client_netns"], (None, self.own_netns(), run["netns"]))

    def test_a_setsid_double_fork_from_the_turns_server_is_gone_after_the_turn(self):
        # the review of 2026-12-07: a process the agent's code left with setsid and a second
        # fork outlived the turn, the profile's socket in its reach. FAKE_LEAVE: the fake's
        # server leaves one so and writes its pid (the host's) to that file
        left = Path(self.tmp.name) / "left.pid"
        self.scenario("ok", FAKE_LEAVE=str(left))
        self.assertEqual(self.turn()["outcome"], "ran")
        self.assertTrue(left.read_text().strip())
        self.assertTrue(gone(int(left.read_text())), "a setsid'd grandchild outlived the turn")

    def test_a_compact_reaches_the_server_inside_through_the_bridge(self):
        self.assertEqual(self.turn()["outcome"], "ran")
        chat.compact({"thread": self.tid}, None, "user")
        row = self.turn("and once more")
        self.assertEqual((row["outcome"], row.get("compacted")), ("ran", True), row)
        self.assertEqual([r["kind"] for r in self.served()], ["run", "eof", "compact", "run", "eof"])

    def test_an_interrupt_reaches_the_server_inside_then_ends_it_its_relay_and_the_client(self):
        self.routed(self.gpu())
        left = Path(self.tmp.name) / "left.pid"                   # a setsid'd grandchild, deaf to SIGTERM
        self.scenario("hang", FAKE_LEAVE=str(left))
        self.send("think hard")
        driver = self.driver()
        cur = self.under_way()
        inner = self.served("run")[0]["server"]
        self.assertTrue(headless.kill(self.tid))
        self.assertTrue(gone(driver.pid))
        for pid in (cur["serve"], inner, cur["child"], int(left.read_text())):  # the relay, the server
            self.assertTrue(gone(pid), pid)                       # inside, the client, what it left
        self.assertEqual([r["kind"] for r in self.served()], ["run", "interrupt", "eof"])
        self.assertEqual(headless.turns(self.tid)[-1]["outcome"], "stopped")
        self.assertEqual(os.listdir(self.task.dir / context.PROFILE_NET), [])

    def test_a_driver_killed_outright_leaves_no_relay_server_or_client_and_the_next_turn_runs(self):
        # SIGKILL runs no finally: the bridges' threads die with the driver, the relay with its
        # parent (PR_SET_PDEATHSIG), the server with its stdin; the sockets left in net/ go when
        # the next turn makes it anew
        self.routed(self.gpu())
        left = Path(self.tmp.name) / "left.pid"
        self.scenario("hang", FAKE_LEAVE=str(left))
        self.send("think hard")
        driver = self.driver()
        cur = self.under_way()
        inner = self.served("run")[0]["server"]
        os.kill(driver.pid, signal.SIGKILL)
        for pid in (driver.pid, cur["serve"], inner, cur["child"], int(left.read_text())):
            self.assertTrue(gone(pid), pid)
        self.assertEqual(headless.recover(self.tid), [self.tid])
        self.scenario("ok")
        self.assertEqual(self.turn("and now?")["outcome"], "ran")
        self.assertEqual(os.listdir(self.task.dir / context.PROFILE_NET), [])


class SandboxPost(unittest.TestCase):
    """sandbox._post, the driver's own requests to the turn's server (the review of 2026-12-07:
    urllib's opener followed a server's 302 or 307 to any host, the password with it)."""

    def setUp(self):
        import http.server
        import socketserver
        import tempfile
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.tmp.cleanup)
        self.seen = {"server": [], "elsewhere": []}
        case = self

        def handler(name, answer):
            class H(http.server.BaseHTTPRequestHandler):
                def log_message(self, *a):
                    pass

                def do_POST(self):
                    self.rfile.read(int(self.headers.get("Content-Length") or 0))
                    case.seen[name].append({"path": self.path, "auth": self.headers.get("Authorization")})
                    status, heads, body = answer()
                    self.send_response(status)
                    for k, v in heads.items():
                        self.send_header(k, v)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                do_GET = do_POST
            return H

        def serve(srv):
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
            return srv
        self.elsewhere = serve(http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler(
            "elsewhere", lambda: (200, {"Content-Type": "application/json"}, b'{"got": "you"}'))))
        self.answer = [302]
        where = f"http://127.0.0.1:{self.elsewhere.server_port}/steal"
        self.handler = handler("server", lambda: (self.answer[0], {"Location": where, "Content-Type": "application/json"},
                                                  b'{"ok": true}'))
        self.server = serve(http.server.ThreadingHTTPServer(("127.0.0.1", 0), self.handler))
        self.net = Path(self.tmp.name) / "net"
        self.net.mkdir()
        fd = os.open(self.net, os.O_PATH | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)

        class Unix(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

            def get_request(self):
                conn, _ = self.socket.accept()
                return conn, ("local", 0)
        self.unix = serve(Unix(netns.at(fd, netns.SERVE), self.handler))

    def test_a_redirect_from_the_server_is_never_followed_with_its_password_or_at_all(self):
        url = f"http://127.0.0.1:{self.server.server_port}"
        for code in (301, 302, 303, 307, 308):
            self.answer[0] = code
            self.assertIsNone(sandbox._post(url, "pw", "/api/session/s/interrupt"), code)
            self.assertIsNone(sandbox._post(("unix", str(self.net)), "pw", "/api/session/s/compact", {}), code)
        self.assertEqual(self.seen["elsewhere"], [])                 # nothing went where it pointed
        self.assertEqual(len(self.seen["server"]), 10)

    def test_the_server_is_reached_on_its_socket_or_loopback_port_and_nowhere_else(self):
        self.answer[0] = 200
        self.assertEqual(sandbox._post(("unix", str(self.net)), "pw", "/api/session/s/compact", {}), {"ok": True})
        self.assertEqual(sandbox._post(f"http://127.0.0.1:{self.server.server_port}", "pw", "/x"), {"ok": True})
        want = "Basic " + __import__("base64").b64encode(b"opencode:pw").decode()
        self.assertEqual({r["auth"] for r in self.seen["server"]}, {want})
        for url in (f"http://localhost:{self.server.server_port}", f"https://127.0.0.1:{self.server.server_port}",
                    f"http://127.0.0.2:{self.server.server_port}", "http://127.0.0.1"):
            self.assertIsNone(sandbox._post(url, "pw", "/x"), url)
        self.assertEqual(len(self.seen["server"]), 2)


class SandboxReview(SandboxCase):
    """The adversarial reviews of Phase 4 (2026-12-07): what each finding would have been caught by."""

    def capped(self, usd: float = 100):
        store.write_json(Path(os.environ["WB_ROUTES"]), {"v": 1, "day_usd": usd, "roles": {}})

    def test_a_turn_that_ran_keeps_its_answer_and_spend_when_the_role_stops_resolving_after_it(self):
        # the turn review (must-fix): the role was resolved again after the turn, and a Refused
        # there replaced a paid answer with a refusal and dropped its metered spend
        self.capped()
        m, calls = self.api(), []

        def resolve(*a, **k):
            calls.append(1)
            if len(calls) > 1:
                raise routes.Refused("the role's model went away")
            return m, "", "", {"via": "api", "role": "significant"}
        patch = mock.patch.object(routes, "resolve", resolve)
        patch.start()
        self.addCleanup(patch.stop)
        self.keyhole(book={"prompt_tokens": 1000, "completion_tokens": 0})
        row = self.turn()
        self.assertEqual((row["outcome"], row.get("metered"), row.get("code")), ("ran", True, None), row)
        said = self.answers()[-1]
        self.assertNotIn("couldn't run", said["text"])
        self.assertNotEqual(said.get("kind"), "error")
        self.assertEqual(headless.spend(self.tid), 5.0)

    def test_an_effort_opencode_refused_is_dropped_until_the_setting_changes_and_never_retried_each_turn(self):
        # the turn review: an effort alone never reached _refused_before, so every turn ran
        # `-m <model>#<variant>`, was refused, and ran a second lease, keyhole, lane and server
        self.capped()
        m = self.api()
        self.routed(m)
        self.keyhole()
        listed = Path(self.tmp.name) / "catalog.json"  # the server's catalog: the model, its one variant `hi`
        listed.write_text(json.dumps([{"providerID": "meterco", "id": "priced-1", "variants": [{"id": "hi"}]}]))
        self.scenario("ok", WB_FAKE_CATALOG=str(listed))
        store.write_json(chat.chat_dir() / chat.DRIVER_FILE,
                         {"threads": {self.tid: {"effort": "nope", "ts": store.now(), "by": "user"}}})
        row = self.turn()
        self.assertEqual((row["outcome"], row["refused"], row["model"]), ("ran", f"{m.id}#nope", m.id), row)
        self.assertEqual(len(self.served("run")), 2)          # refused, then the role's own model
        row = self.turn()
        self.assertEqual((row["outcome"], row["model"]), ("ran", m.id), row)
        self.assertEqual(len(self.served("run")), 3)          # one run: the variant not tried again

    def test_an_api_turn_at_the_day_cap_is_refused_before_any_lease_with_the_caps_own_sentence(self):
        # the turn review: the cap was kept only by the keyhole's 400, read as OpenCode's words
        self.capped(1)
        store.append_jsonl(meter.ledger_path(), {"kind": "step", "usd": 2.0, "ts": store.now(), "day": meter.day(),
                                                 "task": "t-other", "provider": "meterco"})
        self.assertEqual(meter.today()["usd"], 2.0)
        m = self.api()
        self.routed(m)
        self.keyhole()
        row = self.turn()
        self.assertEqual((row["outcome"], row["code"], row["error"]), ("error", sandbox.DAY_CAP, sandbox.DAY_CAP))
        self.assertIn("day cap", row["why"])
        self.assertEqual((self.order, self.served(), models.holders()), ([], [], {}))
        said = self.answers()[-1]
        self.assertEqual((said.get("kind"), said.get("code")), ("error", "usage_limit"))

    def test_a_lane_the_kernel_refuses_at_start_answers_with_its_profile_code(self):
        # the turn review: lane.py's exit 126 read as "OpenCode's server didn't start", no code
        self.routed(self.gpu())
        line = f"{__import__('workbench.lane', fromlist=['x']).REFUSED} (connecting to its own TCP ports only " \
               "needs Landlock ABI 4, this kernel has ABI 3); not running opencode"
        stand_in = [sys.executable, "-c", f"import sys; print({line!r}, file=sys.stderr); sys.exit(126)"]
        real = context.profile_lane
        with mock.patch.object(context, "profile_wrap", lambda task, q, ports=(): (lambda cmd, **kw: stand_in,
                                                                                    real(task, q, ports))):
            row = self.turn()
        self.assertEqual((row["outcome"], row["code"], row["error"]), ("error", "profile_no_tcp_rule",
                                                                       "profile_no_tcp_rule"), row)
        self.assertIn("its Landlock has no TCP rule", row["why"])   # the turn's own sentence
        self.assertNotIn("ABI 3", row["why"])                       # never serve.log's text
        # a failed sandboxed turn's `why`: its backing task's turns.jsonl, never chat/headless/<thread>/
        mine = store.read_jsonl(headless.thread_dir(self.tid) / "turns.jsonl")[0]
        self.assertNotIn("why", mine[-1])
        self.assertEqual(mine[-1]["code"], "profile_no_tcp_rule")
        kept = store.read_jsonl(self.task.dir / "turns.jsonl")[0]
        self.assertEqual(kept[-1]["why"], row["why"])

    def test_a_sealed_profile_sandbox_exec_refuses_answers_its_fixed_sentence_and_none_of_what_it_said(self):
        # Phase 3m with 3b's rule (2026-12-07): lane.py's line carries what sandbox-exec's trial
        # said (lane.trial_said), and serve.log is the server's to write as well, so the turn says
        # its own fixed sentence; what was said stays in serve.log, never in the row or the console
        self.routed(self.gpu())
        line = f"{__import__('workbench.lane', fromlist=['x']).REFUSED} (macOS's sandbox-exec refused the sealed " \
               "profile: killed by SIGABRT: SECRET-SAID); not running opencode"
        stand_in = [sys.executable, "-c", f"import sys; print({line!r}, file=sys.stderr); sys.exit(126)"]
        real = context.profile_lane
        with mock.patch.object(context, "profile_wrap", lambda task, q, ports=(): (lambda cmd, **kw: stand_in,
                                                                                    real(task, q, ports))):
            row = self.turn()
        self.assertEqual((row["outcome"], row["code"]), ("error", "profile_lane_unknown"), row)
        self.assertIn("refused the sandbox's lane (macOS's sandbox-exec refused the sealed profile)", row["why"])
        self.assertNotIn("SECRET-SAID", row["why"])
        self.assertNotIn("SECRET-SAID", console.path().read_text())
        self.assertIn("SECRET-SAID", (self.task.dir / "serve.log").read_text())   # the operator's file

    def namespaced(self, stand_in: list[str]):
        """The turn's server is ``stand_in`` run as netns.py would (its argv's `--report N`
        given as REPORT), the lane's `net` drawn (the probe says yes)."""
        real = context.profile_lane

        def wrap(task, q, ports=()):
            with mock.patch.object(context, "profile_net_why", lambda: ""):
                return (lambda cmd, **kw: list(cmd)), real(task, q, ports)

        def ns(net, ports, serve, cmd, report=None):
            return [x.replace("REPORT", str(report)) for x in stand_in]
        return mock.patch.object(context, "profile_wrap", wrap), mock.patch.object(netns, "wrap", ns)

    def test_a_namespace_the_kernel_refuses_at_start_answers_profile_local_net_and_asks_the_kernel_again(self):
        # netns.py's refusal (Phase 3b, 2026-12-07): the probe said yes, the turn's unshare no (a
        # switch turned since, a limit reached). Its own code, and the probe's verdict dropped:
        # on its word on the descriptor only it holds (the review of 2026-12-07)
        self.routed(self.gpu())
        line = f"{netns.REFUSED} ([Errno 1] Operation not permitted: 'unshare'); not running python3"
        stand_in = [sys.executable, "-c", f"import os, sys; os.write(int(sys.argv[1]), {line!r}.encode()); "
                    "sys.exit(126)", "REPORT"]
        store.write_json(store.home() / context.NET_CACHE, {"key": "k", "ok": True, "why": ""})
        a, b = self.namespaced(stand_in)
        with a, b:
            row = self.turn()
        self.assertEqual((row["outcome"], row["code"]), ("error", "profile_local_net"), row)
        self.assertIn("refused the agent's own network namespace ([Errno 1] Operation not permitted", row["why"])
        self.assertFalse((store.home() / context.NET_CACHE).exists())

    def test_a_server_that_fakes_netns_refusal_on_its_stderr_is_never_taken_for_the_kernel(self):
        # a nit of the review (2026-12-07): a server poisoned through a planted plugin printed
        # REFUSED and exited 126; the turn dropped the probe's verdict (opening the race of two
        # reads) and showed the API up to 300 characters the agent chose
        self.routed(self.gpu())
        line = f"{netns.REFUSED} (AGENT-CHOSEN WORDS); not running python3"
        stand_in = [sys.executable, "-c", f"import sys; print({line!r}, file=sys.stderr); sys.exit(126)", "REPORT"]
        store.write_json(store.home() / context.NET_CACHE, {"key": "k", "ok": True, "why": ""})
        a, b = self.namespaced(stand_in)
        with a, b:
            row = self.turn()
        self.assertEqual(row["outcome"], "error", row)
        self.assertNotEqual(row.get("code"), "profile_local_net")
        self.assertNotIn("AGENT-CHOSEN", json.dumps(row))
        self.assertTrue((store.home() / context.NET_CACHE).exists())   # the probe's verdict kept

    def test_a_lane_refusal_in_serve_log_is_said_in_the_turns_own_words_never_the_servers(self):
        self.routed(self.gpu())
        line = f"{__import__('workbench.lane', fromlist=['x']).REFUSED} (TCP port AGENT-CHOSEN WORDS); not running x"
        stand_in = [sys.executable, "-c", f"import sys; print({line!r}, file=sys.stderr); sys.exit(126)"]
        real = context.profile_lane
        with mock.patch.object(context, "profile_wrap", lambda task, q, ports=(): (lambda cmd, **kw: stand_in,
                                                                                    real(task, q, ports))):
            row = self.turn()
        self.assertEqual(row["code"], "profile_no_tcp_rule", row)
        self.assertNotIn("AGENT-CHOSEN", json.dumps(row))

    def test_a_local_profile_never_starts_its_server_without_the_namespace(self):
        # the review of 2026-12-07: profile_lane read the probe's cache twice, and a "local"
        # profile could pass the refusal and get no `net`. The turn refuses it again right before
        # its server would start, whatever the lane said
        self.routed(self.gpu())
        real = context.profile_lane

        wrapped = []

        def unsafe(task, q, ports=()):
            drawn = real(task, q, ports)
            return (lambda cmd, **kw: wrapped.append(cmd) or list(cmd)), {**drawn, "net": None, "model": "local"}
        with mock.patch.object(context, "profile_wrap", unsafe):
            row = self.turn()
        self.assertEqual((row["outcome"], row["code"]), ("error", "profile_local_net"), row)
        self.assertEqual(wrapped, [])                               # no server's command made, none run
        self.assertEqual(self.served(), [])
        self.assertFalse((self.task.dir / sandbox.SERVE_LOG).exists())

    def test_a_private_any_profile_never_starts_its_server_without_the_namespace(self):
        # owner 2026-12-07: mail on an API model, "any" with "private": true, holds the user's
        # data as a "local" one does. The turn refuses it again right before its server would
        # start, by the lane's `holds_data`, though its model reads "any"
        self.routed(self.gpu())
        self.p = pl.profile(self.sock, model="any", private=True)
        real, wrapped = context.profile_lane, []

        def unsafe(task, q, ports=()):
            drawn = real(task, q, ports)
            self.assertEqual((drawn["model"], drawn["holds_data"]), ("any", True))
            return (lambda cmd, **kw: wrapped.append(cmd) or list(cmd)), {**drawn, "net": None}
        # the machine's rule and the layer pass (the namespace holds): only the lane's `net` is lost
        with mock.patch.object(context, "profile_wrap", unsafe), \
                mock.patch.object(context, "profile_net_why", lambda: ""):
            row = self.turn()
        self.assertEqual((row["outcome"], row["code"]), ("error", "profile_local_net"), row)
        self.assertEqual(row["why"], '"private": true needs the agent\'s own network namespace, which this turn '
                                     "didn't get (wb profiles says what this machine can hold)")
        self.assertEqual(wrapped, [])                               # no server's command made, none run
        self.assertEqual(self.served(), [])

    def test_the_servers_ready_line_is_read_under_its_deadline_even_when_it_never_ends(self):
        # the turn review: a buffered readline after select blocked on a part of a line until the
        # server exited, the lease held all that time
        def server(code: str) -> subprocess.Popen:
            proc = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            self.addCleanup(proc.wait)
            self.addCleanup(proc.kill)
            return proc
        partial = server("import sys, time; sys.stdout.write('{\"url\": \"http://127.0'); sys.stdout.flush(); "
                         "time.sleep(600)")
        got = []   # read in a thread: a read that blocks past its deadline fails here, never hangs the test
        th = threading.Thread(target=lambda: got.append(sandbox._url(partial, 0.5)), daemon=True)
        th.start()
        th.join(5)
        self.assertEqual(got, [""])
        whole = server("import sys, time; print('{\"url\": \"http://127.0.0.1:4321\"}'); sys.stdout.flush(); "
                       "time.sleep(600)")
        self.assertEqual(sandbox._url(whole, 10), "http://127.0.0.1:4321")
        for bad in ('{"url": "http://0.0.0.0:4321"}', "x" * (sandbox.URL_MAX + 10)):
            with self.subTest(bad[:20]):
                self.assertEqual(sandbox._url(server(f"import time; print({bad!r}, flush=True); time.sleep(600)"), 10), "")
        # URL_MAX bytes and no newline is no line, even one that would parse: never read as the url
        head = '{"url": "http://127.0.0.1:4321", "pad": "'
        cut = head + "x" * (sandbox.URL_MAX - len(head) - 2) + '"}'
        self.assertEqual(len(cut), sandbox.URL_MAX)
        self.assertEqual(sandbox._url(server(f"import sys, time; sys.stdout.write({cut!r}); sys.stdout.flush(); "
                                             "time.sleep(600)"), 10), "")

    def test_the_servers_stdout_is_drained_after_its_url_so_a_long_write_never_blocks_it(self):
        # the turn review: nothing read the pipe after the url line; 64 KiB there would block it
        code = ("import sys; print('{\"url\": \"http://127.0.0.1:4321\"}', flush=True); "
                "sys.stdout.write('x' * (1 << 18)); sys.stdout.flush(); sys.stdin.read()")
        proc = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                start_new_session=True)
        self.addCleanup(proc.kill)
        self.assertEqual(sandbox._url(proc, 30), "http://127.0.0.1:4321")
        drain = sandbox._drain(proc)
        sandbox._end_serve(proc, drain)              # its stdin closed: it ends only once its write went
        self.assertEqual(proc.returncode, 0)
        self.assertFalse(drain.is_alive())
        self.assertTrue(proc.stdout.closed)

    def test_a_turns_server_that_prints_more_after_its_url_still_ends_on_its_stdins_close(self):
        # the same, through a turn: undrained, the server blocks in its write, never reads its
        # stdin's end and is killed SERVE_GRACE later, not ended
        self.routed(self.gpu())
        self.scenario("ok", FAKE_SERVE_SPAM=str(1 << 18))
        self.assertEqual(self.turn()["outcome"], "ran")
        self.assertEqual(len(self.served("eof")), 1)

    def test_ending_the_server_ends_what_it_started_in_a_group_of_its_own(self):
        # the turn review: OpenCode starts the profile's shim in its own group, which the kills
        # that name the server's group never reached
        pidfile = Path(self.tmp.name) / "shim.pid"
        code = ("import subprocess, sys; c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'], "
                f"start_new_session=True, stdin=subprocess.DEVNULL); open({str(pidfile)!r}, 'w').write(str(c.pid)); "
                "print('{\"url\": \"http://127.0.0.1:4321\"}', flush=True); sys.stdin.read()")
        proc = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                start_new_session=True)
        self.addCleanup(proc.kill)
        self.assertEqual(sandbox._url(proc, 30), "http://127.0.0.1:4321")
        shim = int(pidfile.read_text())
        def reap():
            with contextlib.suppress(ProcessLookupError):
                os.kill(shim, signal.SIGKILL)
        self.addCleanup(reap)
        self.assertNotEqual(os.getpgid(shim), os.getpgid(proc.pid))
        sandbox._end_serve(proc, sandbox._drain(proc))
        self.assertTrue(gone(shim, 30), "the shim outlived its server")

    def test_serve_log_holds_this_turns_server_stderr_alone(self):
        # the turn review: opened for append each turn and never trimmed
        self.routed(self.gpu())
        self.task.dir.mkdir(parents=True, exist_ok=True)
        (self.task.dir / sandbox.SERVE_LOG).write_text("an old turn's stderr\n" * 1000)
        self.assertEqual(self.turn()["outcome"], "ran")
        self.assertNotIn("an old turn", (self.task.dir / sandbox.SERVE_LOG).read_text())

    def test_a_compact_after_a_first_turn_that_failed_still_reaches_its_session(self):
        # the turn review: `resumed` came only from a row that ran, so after a failed first turn
        # (whose `run --session` had made the session) the compact was skipped and dropped
        self.routed(self.gpu())
        self.scenario("crash")
        self.assertEqual(self.turn()["outcome"], "error")
        self.scenario("ok")
        chat.compact({"thread": self.tid}, None, "user")
        row = self.turn()
        self.assertEqual((row["outcome"], row.get("compacted")), ("ran", True), row)
        self.assertEqual(len(self.served("compact")), 1)
        self.assertFalse(chat.sandbox_compact_path(self.tid).exists())
        self.assertNotIn("--title", self.served("run")[-1]["argv"])   # the session's: titled at its first turn

    def test_wb_gc_removes_a_closed_sandboxed_conversations_backing_task_once_it_is_that_old(self):
        # the reach review: nothing ever removed it, its OpenCode database every mail its agent read
        self.routed(self.gpu())
        self.assertEqual(self.turn()["outcome"], "ran")
        later = store.now() + 31 * 86400
        with mock.patch.object(store, "now", return_value=later):
            self.assertEqual(sandbox.drop_closed(30), 0)               # open: kept however old
        t = chat.thread_record(self.tid)
        chat._thread_row("close", self.tid, {k: t.get(k) for k in chat.THREAD_FIELDS if k != "follows"}
                         | {"driver": t["driver"]})
        self.assertEqual(sandbox.drop_closed(30), 0)                    # closed today: kept 30 days
        self.assertTrue(self.task.dir.is_dir())
        with mock.patch.object(store, "now", return_value=later), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(cli.gc(30)["sandboxes"], 1)
        self.assertFalse(self.task.dir.exists())


CANARIES = (b"canary-USER-9q", b"canary-TOOL-out-9q", b"canary-REPLY-9q", b"canary-COMPACT-9q",
            b"canary-TOOLIN-9q", b"canary-PARTIAL-9q")


def wb(*argv) -> str:
    """`wb <argv>` in this process: what it printed, both streams."""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err), contextlib.suppress(SystemExit):
        try:
            cli.main(list(argv))
        except Exception as e:  # noqa: BLE001
            print(f"EXC {type(e).__name__}: {e}", file=err)
    return out.getvalue() + err.getvalue()


class Canary(SandboxCase):
    """The reach review's real-turn canary (2026-12-07; phase4-map 7): a canary in a sandboxed
    conversation's text (the user's message, the agent's tool input and output, its reply, a cut
    turn's partial reply) is only in the thread's rows (chat/messages.jsonl) and its backing task,
    never in another file under the state, the home or the console log, never in a wb command's
    output, and never in any process's argv. Real turns through sandbox.turn and the fake OpenCode."""

    def setUp(self):
        super().setUp()
        console.set_level("verbose")
        self.routed(self.gpu())

    def outside(self) -> dict:
        home, mine = Path(store.home()), self.task.dir
        found = {}
        for root in {home, Path(os.environ["HOME"]), console.path().parent}:
            for f in root.rglob("*"):
                if not f.is_file() or f == home / "chat" / "messages.jsonl" or mine in f.parents:
                    continue
                try:
                    data = f.read_bytes()
                except OSError:
                    continue
                if hits := [c.decode() for c in CANARIES if c in data]:
                    found[str(f)] = hits
        return found

    def printed(self) -> dict:
        name = store.sandbox_name(self.tid)
        outs = {" ".join(a): wb(*a) for a in (("chat", "log"), ("chat", "pending"), ("chat", "owed"),
                                               ("chat", "thread", "list"), ("status",), ("stats", "--json"),
                                               ("spend", "--json", "--all"), ("logs", "-n", "500"),
                                               ("log", name), ("watch", name), ("gc",))}
        return {k: hits for k, v in outs.items() if (hits := [c.decode() for c in CANARIES if c.decode() in v])}

    def test_a_full_turn_and_a_compact_leave_the_canaries_in_its_rows_and_backing_task_alone(self):
        self.scenario("canary")
        self.assertEqual(self.turn("please read mail canary-USER-9q")["outcome"], "ran")
        with self.assertRaises(chat.RouteRefused):  # its server's compact takes no instructions
            chat.compact({"thread": self.tid}, "keep canary-COMPACT-9q", "user")
        chat.compact({"thread": self.tid}, None, "user")
        self.assertEqual(self.turn("again canary-USER-9q")["outcome"], "ran")
        self.assertIn("canary-REPLY-9q", self.answers()[-1]["text"])   # it did reach the thread
        self.assertEqual((self.outside(), self.printed()), ({}, {}))

    def test_a_cut_turn_holds_no_canary_in_any_processs_argv_nor_any_file_outside(self):
        # the reach review (must-fix): the user's message was the client's argv, world-readable in
        # /proc/<pid>/cmdline for the whole turn; and recover's interrupted.json kept the quoted
        # messages in chat/headless/<thread>/
        self.scenario("canaryhang")
        self.send("cut me canary-USER-9q")
        driver = self.driver()
        cur = self.under_way()
        for k in ("pid", "serve", "child"):
            argv = Path(f"/proc/{cur[k]}/cmdline").read_bytes()
            self.assertFalse([c for c in CANARIES if c in argv], (k, argv))
        self.assertIn("cut me canary-USER-9q", self.prompts.read_text())  # it went, on stdin
        os.kill(driver.pid, signal.SIGKILL)
        for pid in (driver.pid, cur["serve"], cur["child"]):
            self.assertTrue(gone(pid), pid)
        self.assertEqual(self.outside(), {})
        self.assertEqual(headless.recover(self.tid), [self.tid])
        self.assertTrue((self.task.dir / headless.CUT_FILE).exists())
        self.assertFalse((headless.thread_dir(self.tid) / headless.CUT_FILE).exists())
        self.assertEqual((self.outside(), self.printed()), ({}, {}))

    def test_the_turns_journaled_end_holds_its_answer_in_the_backing_task_never_turn_json(self):
        # the reach review: _close journaled `said` into chat/headless/<thread>/turn.json
        self.scenario("canary")
        seen, real = {}, headless._end
        d = headless.thread_dir(self.tid)
        d.mkdir(parents=True, exist_ok=True)
        store.write_json(d / "turn.json", {"pid": os.getpid(), "start": chat._started(os.getpid()), "ts": store.now(),
                                           "boot": store.boot_id(), "pgid": os.getpid()})

        def spy(t, end):
            seen["turn.json"] = (d / "turn.json").read_text()
            seen["end.json"] = (self.task.dir / headless.END_FILE).read_text()
            return real(t, end)
        with mock.patch.object(headless, "_end", spy):
            self.turn("journal canary-USER-9q")
        self.assertFalse([c for c in CANARIES if c.decode() in seen["turn.json"]], seen["turn.json"])
        self.assertIn("canary-REPLY-9q", seen["end.json"])
        self.assertEqual(json.loads(seen["turn.json"])["end"]["kept"], headless.END_FILE)
        self.assertFalse((self.task.dir / headless.END_FILE).exists())  # done with: gone

    def test_a_driver_killed_after_its_journal_has_its_answer_sent_by_recover_from_the_backing_task(self):
        self.scenario("canary")
        msg = self.send("journal canary-USER-9q")
        d = headless.thread_dir(self.tid)
        store.write_json(d / "turn.json", {"pid": os.getpid(), "start": chat._started(os.getpid()), "ts": store.now(),
                                           "boot": store.boot_id(), "pgid": os.getpid()})

        def die(t, end):
            raise SystemExit("killed after the journal")
        with mock.patch.object(headless, "_end", die), self.assertRaises(SystemExit):
            headless.turn(chat.thread_record(self.tid), [msg])
        cur = store.read_json(d / "turn.json")
        store.write_json(d / "turn.json", {**cur, "pid": 2 ** 22 - 1})   # its driver gone
        headless.recover(self.tid)
        said = [r for r in self.answers() if msg["id"] in (r.get("re") or [])]
        self.assertEqual(len(said), 1)
        self.assertIn("canary-REPLY-9q", said[0]["text"])
        self.assertFalse((self.task.dir / headless.END_FILE).exists())


if __name__ == "__main__":
    unittest.main()
