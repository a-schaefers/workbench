"""The agents' clients show and set the orchestrator's model and effort (2026-12-05; the owner:
integrations other than his own must find how to set them): ask_workbench.py's `--driver`,
`--model` and `--effort`, and the MCP server's `set_driver`, against a stub of GET and POST
/api/driver that answers in the shapes docs/chat-api.md gives and records what each client sent.
The routes themselves, on the real server, are chat.py's tests'."""
import ast
import importlib.util
import json
import os
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # run as a script too

from tests.test_workbench import Base  # noqa: E402

ASK = Path(__file__).resolve().parent.parent / "skill/agents/ask-workbench/scripts"
EFFORTS = ["low", "medium", "high", "xhigh", "max"]


class Stub:
    """GET and POST /api/driver (and /api/v1/driver) on a free port. ``mode`` "old" answers as a
    Workbench without the route does, word for word: an agent's token (wba-) 403 agent_forbidden
    naming the path as /api/ (chat.Handler._versioned rewrites /api/v1/ first, then _gate refuses:
    a stub that named /api/v1/driver hid the MCP server saying "the token was refused", the review,
    2026-12-05), any other token 404 not_found; the thread "gone" is 404 no_thread, "fresh" 409
    not_registered (listening, not on the roster yet), "notmine" 403 not_yours (not lent to the
    token), "far" 403 out_of_scope (outside its repositories), an effort not in EFFORTS 400
    bad_effort; the token "wba-revoked" 401 token_revoked, as chat.REVOKED. ``seen``: each request
    as (method, path, query, body)."""

    def __init__(self, test: unittest.TestCase, mode: str = ""):
        self.mode, self.seen = mode, []
        self.driver = {"tool": "claude", "model": "MODEL-A", "effort": "high"}
        stub = self

        class H(BaseHTTPRequestHandler):
            def _answer(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _route(self, method):
                url = urlsplit(self.path)
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else None
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                stub.seen.append((method, url.path, query, body))
                if url.path not in ("/api/driver", "/api/v1/driver"):
                    return self._answer(404, {"error": "not found", "code": "not_found"})
                if stub.mode == "old" and (self.headers.get("Authorization") or "").startswith("Bearer wba-"):
                    path = "/api/" + url.path[len("/api/v1/"):] if url.path.startswith("/api/v1/") else url.path
                    return self._answer(403, {"error": f"agent tokens can't use {path}", "code": "agent_forbidden"})
                if stub.mode == "old":
                    return self._answer(404, {"error": "not found", "code": "not_found"})
                if self.headers.get("Authorization") == "Bearer wba-revoked":
                    return self._answer(401, {"error": "this token was revoked: ask the user for a new one "
                                                       "(wb server token add)", "code": "token_revoked"})
                where = (body or query).get("thread")
                if where == "notmine":
                    return self._answer(403, {"error": "conversation notmine isn't this token's: the user lends one "
                                                       "with wb server token lend x --thread <id>", "code": "not_yours"})
                if where == "far":
                    return self._answer(403, {"error": "conversation far is outside this token's repositories",
                                              "code": "out_of_scope"})
                if where == "gone":
                    return self._answer(404, {"error": "no conversation gone of this token's", "code": "no_thread"})
                if where == "fresh":
                    return self._answer(409, {"error": "that conversation isn't on the roster yet (it registers "
                                                       "at its first prompt or a few seconds after it starts): set "
                                                       "it again once it has", "code": "not_registered"})
                if method == "GET":
                    return self._answer(200, {"thread": "t1", "driver": stub.driver,
                                              "models": [{"id": "MODEL-A", "source": "current"},
                                                         {"id": "MODEL-B", "source": "history"}],
                                              "efforts": EFFORTS, "free_text": True})
                if "effort" in body and body["effort"] not in EFFORTS:
                    return self._answer(400, {"error": f"{body['effort']} is no effort level here: low, medium, "
                                                       "high, xhigh or max", "code": "bad_effort"})
                if "model" in body:
                    stub.driver = {**stub.driver, "model": body["model"], "effort": None}
                if "effort" in body:
                    stub.driver = {**stub.driver, "effort": body["effort"]}
                return self._answer(200, {"thread": "t1", "driver": stub.driver, "applies": "next_turn"})

            def do_GET(self):
                self._route("GET")

            def do_POST(self):
                self._route("POST")

            def log_message(self, *a):
                pass
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        t.start()
        test.addCleanup(lambda: (self.srv.shutdown(), self.srv.server_close(), t.join(10)))
        self.url = f"http://localhost:{self.srv.server_address[1]}"

    def env(self, token: str = "wba-x") -> dict:
        return {"PATH": os.environ.get("PATH", ""), "WORKBENCH_URL": self.url, "WORKBENCH_TOKEN": token}


class AskDriver(Base):
    """ask_workbench.py --driver, --model, --effort."""

    def ask(self, stub: Stub, *argv, token="wba-x") -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-I", str(ASK / "ask_workbench.py"), *argv], env=stub.env(token),
                              capture_output=True, text=True, timeout=60)

    def test_ask_workbench_driver_shows_the_model_the_effort_and_the_choices_of_the_project_named(self):
        stub = Stub(self)
        app = os.path.join(self.tmp.name, "app")
        p = self.ask(stub, "--driver", "--repo", app)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(stub.seen, [("GET", "/api/driver", {"repo": app}, None)])
        self.assertEqual(p.stdout.splitlines(), [
            "Claude Code in t1: model MODEL-A, effort high",
            "models: MODEL-A (now), MODEL-B (set before); any other id it takes works too",
            "efforts: low, medium, high, xhigh, max"])
        p = self.ask(stub, "--driver")                                   # neither: the conversation listening
        self.assertEqual((p.returncode, stub.seen[-1]), (0, ("GET", "/api/driver", {}, None)), p.stderr)

    def test_ask_workbench_model_and_effort_post_one_or_both_and_say_it_applies_from_the_next_turn(self):
        stub = Stub(self)
        p = self.ask(stub, "--model", "MODEL-B", "--thread", "t1")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(stub.seen[-1], ("POST", "/api/driver", {}, {"thread": "t1", "model": "MODEL-B"}))
        # a new model drops the effort set before: the line says so, not the old level, and names
        # the session's own effort, never "its default effort", which read as the model's default
        # where Claude Code runs it at the session's /effort (the driver's seventh review, 2026-12-05)
        self.assertEqual(p.stdout.strip(), "Claude Code in t1: model MODEL-B, the session's own effort, from the next turn")
        p = self.ask(stub, "--effort", "max")
        self.assertEqual(stub.seen[-1][3], {"effort": "max"})
        self.assertEqual(p.stdout.strip(), "Claude Code in t1: model MODEL-B, effort max, from the next turn")
        p = self.ask(stub, "--model", "MODEL-A", "--effort", "low", "--repo", "/srv/app")
        self.assertEqual(stub.seen[-1][3], {"repo": "/srv/app", "model": "MODEL-A", "effort": "low"})
        self.assertEqual(p.returncode, 0, p.stderr)
        # on OpenCode a null effort is the model's default variant, which its host switches to (the
        # driver's tenth review, 2026-12-05: "the session's own effort" read as keeping its variant)
        stub.driver = {"tool": "opencode", "model": "p/a", "effort": "high"}
        p = self.ask(stub, "--model", "p/b", "--thread", "t1")
        self.assertEqual(p.stdout.strip(), "OpenCode in t1: model p/b, its default variant, from the next turn")

    def test_ask_workbench_driver_says_a_refused_level_a_conversation_gone_and_an_older_workbench(self):
        stub = Stub(self)
        p = self.ask(stub, "--effort", "huge")
        self.assertEqual(p.returncode, 1)
        self.assertIn("huge is no effort level here: low, medium, high, xhigh or max", p.stderr)
        p = self.ask(stub, "--driver", "--thread", "gone")
        self.assertEqual(p.returncode, 2)
        self.assertIn("no conversation gone", p.stderr)
        # one listening but not on the roster yet: said as no_thread is, to try again (the driver's
        # fourteenth review, 2026-12-05)
        p = self.ask(stub, "--model", "MODEL-B", "--thread", "fresh")
        self.assertEqual(p.returncode, 2)
        self.assertIn("isn't on the roster yet", p.stderr)
        for token in ("wba-x", "wbu-x"):  # an older allow-list's 403, or a 404: an update, never a refused token
            p = self.ask(Stub(self, "old"), "--model", "MODEL-B", token=token)
            self.assertEqual(p.returncode, 1, (token, p.stderr))
            self.assertIn("can't set the orchestrator's model and effort", p.stderr, token)
            self.assertIn("wb update", p.stderr, token)
        for argv in (("--driver", "--model", "M"), ("fix it", "--effort", "low"), ("--model", "M", "--after", "m1"),
                     ("--driver", "--repo", "/a", "--thread", "t1")):
            p = self.ask(stub, *argv)
            self.assertEqual(p.returncode, 2, argv)  # argparse's: nothing sent
        self.assertEqual(len(stub.seen), 3)

    def test_ask_workbench_driver_says_a_conversation_out_of_the_tokens_reach_as_no_conversation_there_never_a_refused_token(self):
        # the driver's twenty-third review, 2026-12-06: every 401 and 403 was "the token was refused"
        # (exit 3), and an agent following the skill asked the user for a new token over a
        # conversation simply not lent to it or outside its repositories
        stub = Stub(self)
        for thread, words in (("notmine", "isn't this token's"), ("far", "outside this token's repositories")):
            for argv in (("--driver",), ("--model", "MODEL-B")):
                p = self.ask(stub, *argv, "--thread", thread)
                self.assertEqual(p.returncode, 2, (thread, argv, p.stderr))
                self.assertIn(words, p.stderr, (thread, argv))
                self.assertNotIn("token was refused", p.stderr, (thread, argv))
        p = self.ask(stub, "--driver", "--thread", "t1", token="wba-revoked")  # the token itself: still 3
        self.assertEqual(p.returncode, 3, p.stderr)
        self.assertIn("the token was refused: this token was revoked", p.stderr)


class McpSetDriver(Base):
    """The MCP server's set_driver."""

    def server(self, stub: Stub, token="wba-x"):
        proc = subprocess.Popen([sys.executable, "-I", str(ASK / "mcp_server.py")], env=stub.env(token), text=True,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (proc.kill(), proc.wait(), proc.stdout.close(), proc.stdin.close()))
        ids = iter(range(1, 1000))

        def rpc(method, params):
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": next(ids), "method": method, "params": params}) + "\n")
            proc.stdin.flush()
            return json.loads(proc.stdout.readline())["result"]
        rpc("initialize", {"protocolVersion": "2025-06-18"})
        return rpc

    def test_the_mcp_servers_set_driver_is_any_tokens_and_shows_or_sets_the_model_and_effort(self):
        stub = Stub(self)
        rpc = self.server(stub)
        tool = next(t for t in rpc("tools/list", {})["tools"] if t["name"] == "set_driver")  # an agent's token sees it
        self.assertEqual(set(tool["inputSchema"]["properties"]), {"repo", "thread", "model", "effort"})
        r = rpc("tools/call", {"name": "set_driver", "arguments": {"repo": "/srv/app"}})
        self.assertFalse(r["isError"], r)
        self.assertEqual(stub.seen[-1], ("GET", "/api/v1/driver", {"repo": "/srv/app"}, None))
        self.assertEqual(r["content"][0]["text"].splitlines()[0], "Claude Code in t1: model MODEL-A, effort high")
        self.assertIn("efforts: low, medium, high, xhigh, max", r["content"][0]["text"])
        self.assertEqual(r["structuredContent"]["models"][1], {"id": "MODEL-B", "source": "history"})
        r = rpc("tools/call", {"name": "set_driver", "arguments": {"model": "MODEL-B", "effort": "low"}})
        self.assertEqual(stub.seen[-1], ("POST", "/api/v1/driver", {}, {"model": "MODEL-B", "effort": "low"}))
        self.assertEqual(r["content"][0]["text"], "Claude Code in t1: model MODEL-B, effort low, from its next turn.")
        self.assertEqual(r["structuredContent"]["applies"], "next_turn")

    def test_the_mcp_servers_set_driver_reads_an_empty_model_or_effort_as_absent(self):
        # the driver's fifth review, 2026-12-05: a client filling every property sent "" for the
        # unused ones, and a show became a POST the chat refused bad_model, a model one bad_effort
        stub = Stub(self)
        rpc = self.server(stub)
        r = rpc("tools/call", {"name": "set_driver", "arguments": {"repo": "/srv/app", "thread": "", "model": "",
                                                                  "effort": ""}})
        self.assertFalse(r["isError"], r)
        self.assertEqual(stub.seen[-1], ("GET", "/api/v1/driver", {"repo": "/srv/app"}, None))
        self.assertIn("efforts: low, medium, high, xhigh, max", r["content"][0]["text"])
        r = rpc("tools/call", {"name": "set_driver", "arguments": {"model": "MODEL-B", "effort": ""}})
        self.assertFalse(r["isError"], r)
        self.assertEqual(stub.seen[-1], ("POST", "/api/v1/driver", {}, {"model": "MODEL-B"}))

    def test_the_mcp_servers_set_driver_says_a_refused_level_a_bad_repo_and_an_older_workbench(self):
        stub = Stub(self)
        rpc = self.server(stub)
        r = rpc("tools/call", {"name": "set_driver", "arguments": {"effort": "huge"}})
        self.assertTrue(r["isError"])
        self.assertIn("not changed: huge is no effort level here", r["content"][0]["text"])
        r = rpc("tools/call", {"name": "set_driver", "arguments": {"repo": "src/app", "model": "M"}})
        self.assertIn("absolute path", r["content"][0]["text"])
        r = rpc("tools/call", {"name": "set_driver", "arguments": {"model": 5}})
        self.assertIn("model is a string", r["content"][0]["text"])
        self.assertEqual(len(stub.seen), 1)                        # neither of those two sent anything
        for token in ("wba-x", "wbu-x"):  # its /api/v1/ call refused as /api/driver, or a 404: never "the token was refused"
            r = self.server(Stub(self, "old"), token)("tools/call", {"name": "set_driver", "arguments": {"effort": "low"}})
            self.assertTrue(r["isError"], token)
            self.assertIn("can't set the orchestrator's model and effort", r["content"][0]["text"], token)
            self.assertIn("wb update", r["content"][0]["text"], token)
            self.assertNotIn("refused", r["content"][0]["text"], token)

    def test_the_mcp_servers_set_driver_says_a_conversation_out_of_the_tokens_reach_as_not_changed_never_a_refused_token(self):
        # the driver's twenty-third review, 2026-12-06: a 403 not_yours or out_of_scope was "the
        # token was refused", which sends an agent to ask the user for a new token
        rpc = self.server(Stub(self))
        for thread, words in (("notmine", "isn't this token's"), ("far", "outside this token's repositories")):
            r = rpc("tools/call", {"name": "set_driver", "arguments": {"thread": thread, "model": "MODEL-B"}})
            self.assertTrue(r["isError"], thread)
            self.assertTrue(r["content"][0]["text"].startswith("set_driver: not changed: conversation"), r)
            self.assertIn(words, r["content"][0]["text"], thread)
            self.assertNotIn("token was refused", r["content"][0]["text"], thread)
        r = self.server(Stub(self), "wba-revoked")("tools/call", {"name": "set_driver", "arguments": {"model": "M"}})
        self.assertTrue(r["isError"])
        self.assertIn("the token was refused: this token was revoked", r["content"][0]["text"])


class DocsSayIt(Base):
    """The docs count the MCP server's tools right (the driver's second review, 2026-12-05:
    ARCHITECTURE.md's MCP section still gave an agent three tools and a user five, with no
    set_driver)."""
    ROOT = Path(__file__).resolve().parent.parent
    server = McpSetDriver.server
    WORDS = {3: "three", 4: "four", 5: "five", 6: "six", 7: "seven"}

    def test_architectures_mcp_section_counts_each_tiers_tools_and_has_an_entry_for_each(self):
        arch = (self.ROOT / "ARCHITECTURE.md").read_text()
        start = arch.index("- **The MCP server** (#1138")
        part = arch[start:arch.index("Local only, by design:", start)]
        flat = " ".join(part.split())
        seen = {}
        for token in ("wba-x", "wbu-x"):
            seen[token] = [t["name"] for t in self.server(Stub(self), token)("tools/list", {})["tools"]]
        self.assertIn(f"An agent's token gets {self.WORDS[len(seen['wba-x'])]} tools, a user-tier token's "
                      f"{self.WORDS[len(seen['wbu-x'])]}", flat)
        for name in seen["wbu-x"]:
            self.assertIn(f"- `{name} {{", part, name)


class WaitStub:
    """GET /api/wait (and /api/v1/wait) answering from ``script``: the `after` id to its answer
    (a list: one each wait, the last kept); /api/state and /api/health answer empty, listening
    unless ``listening`` is false. ``seen``: each wait's query."""

    def __init__(self, test: unittest.TestCase, script: dict, listening: bool = True):
        self.seen, self.listening = [], listening
        stub = self

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                url = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                if url.path.endswith("/wait"):
                    stub.seen.append(query)
                    body = script.get(query.get("after"), {"replies": [], "done": False, "listener": {}})
                    body = (body.pop(0) if len(body) > 1 else body[0]) if isinstance(body, list) else body
                else:
                    body = {"messages": [], "listening": stub.listening}
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        t.start()
        test.addCleanup(lambda: (self.srv.shutdown(), self.srv.server_close(), t.join(10)))
        self.url = f"http://localhost:{self.srv.server_address[1]}"

    def env(self, token: str = "wba-x") -> dict:
        return {"PATH": os.environ.get("PATH", ""), "WORKBENCH_URL": self.url, "WORKBENCH_TOKEN": token, "TZ": "UTC"}


LIMIT = "You've hit your 5-hour limit · resets 3:10pm"
RESETS = 1800003000  # 2027-01-15 08:50 UTC


def error_row(retry: str) -> dict:
    return {"id": "e1", "from": "claude", "re": ["m1"], "to": "agent:x", "auto": True, "kind": "error",
            "code": "usage_limit", "text": LIMIT, "resets_at": RESETS, "retry": retry}


# the error row's wait (chat.wait_state answers it done), then the host's own run's answer
FAILED_MANUAL = {"m1": {"replies": [error_row("manual")], "done": True, "listener": {}}}
FAILED_AUTO = {"m1": {"replies": [error_row("auto")], "done": True, "listener": {}},
               "e1": {"replies": [{"id": "r2", "from": "claude", "re": ["m1"], "text": "Fixed it."}],
                      "done": False, "listener": {}},
               "r2": {"replies": [], "done": True, "listener": {}}}


class AskWorkbenchAgyDriver(Base):
    """Antigravity's CLI is a driver too (#2043, 2026-12-09): the two clients and the API named
    only Claude Code and OpenCode, so a user-tier ask with driver `agy` was refused by the schema,
    a reply from it read as no driver at all (`ask_workbench.who`'s ""), and a client built from
    docs/chat-api.yaml refused its `Driver`."""
    ROOT = Path(__file__).resolve().parent.parent
    ask = AskDriver.ask
    server = McpSetDriver.server

    def setUp(self):
        super().setUp()
        from workbench import headless
        self.headless = headless
        # both scripts loaded by path, as the MCP server loads ask_workbench.py: a module of that
        # name elsewhere on sys.path would not be the one shipped
        for name in ("ask_workbench", "mcp_server"):
            spec = importlib.util.spec_from_file_location(f"issue2043_{name}", ASK / f"{name}.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            setattr(self, name, mod)

    def test_both_clients_name_antigravity_beside_the_chat_s_own_drivers(self):
        self.assertEqual(self.headless.DRIVERS, ("claude", "opencode", "agy"))
        self.assertEqual(tuple(self.mcp_server.USER_SCHEMA["ask_workbench"][0]["driver"]["enum"]),
                         self.headless.DRIVERS)
        self.assertEqual(set(self.ask_workbench.DRIVERS), set(self.headless.DRIVERS))
        self.assertEqual(self.ask_workbench.DRIVERS["agy"], "Antigravity")
        self.assertIn("a Claude Code, OpenCode or Antigravity session", self.mcp_server.TOOLS[0]["description"])

    def test_ask_workbench_names_an_antigravity_reply_and_says_which_three_sessions_it_wants(self):
        self.assertEqual(self.ask_workbench.who({"tool": "agy", "model": "gemini-4"}), "Antigravity (gemini-4)")
        self.assertEqual(self.ask_workbench.who({"tool": "agy"}), "Antigravity")
        self.assertEqual(self.ask_workbench.who({"tool": "opencode", "model": "p/m"}), "OpenCode (p/m)")
        self.assertEqual(self.ask_workbench.who({"tool": "nobody"}), "")
        # with nobody listening a new request is refused, exit 2, naming every driver; its opening
        # stays as tests/test_chat_route.py's Clients matches it
        p = self.ask(WaitStub(self, {}, listening=False), "fix it", "--timeout", "1")
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("no driver is listening (no Claude Code, OpenCode or Antigravity session in workbench mode "
                      "with the web chat on)", p.stderr)

    def test_the_user_tiers_ask_workbench_lists_antigravity_and_the_agent_tiers_does_not(self):
        stub = Stub(self)
        tool = next(t for t in self.server(stub, "wbu-x")("tools/list", {})["tools"] if t["name"] == "ask_workbench")
        self.assertEqual(tool["inputSchema"]["properties"]["driver"]["enum"], ["claude", "opencode", "agy"])
        tool = next(t for t in self.server(stub, "wba-x")("tools/list", {})["tools"] if t["name"] == "ask_workbench")
        self.assertNotIn("driver", tool["inputSchema"]["properties"])  # `new` is a user-tier token's alone

    def test_every_driver_enum_the_api_docs_give_is_the_one_the_chat_serves(self):
        from tests.test_docs import read_yaml  # the stdlib reader test_docs holds docs/chat-api.yaml to
        spec = read_yaml((self.ROOT / "docs/chat-api.yaml").read_text())
        served = list(self.headless.DRIVERS)
        answer = spec["paths"]["/api/v1/thread/new"]["get"]["responses"]["200"]["content"][
            "application/json"]["schema"]["properties"]
        self.assertEqual(answer["drivers"]["items"]["properties"]["driver"]["enum"], served)
        asked = spec["paths"]["/api/v1/thread/new"]["post"]["requestBody"]["content"]["application/json"]["schema"]
        self.assertEqual(asked["properties"]["driver"]["enum"], served)
        schemas = spec["components"]["schemas"]
        for schema in ("Driver", "DriverNow"):
            self.assertEqual(schemas[schema]["properties"]["tool"]["enum"], served, schema)
        self.assertIn("agy is Antigravity", schemas["Driver"]["properties"]["tool"]["description"])
        self.assertEqual(schemas["Thread"]["properties"]["driver"]["enum"], served)


class FailedTurn(Base):
    """A turn that failed on the host (an error row, `kind: "error"`) is no answer to either client
    (the batch's sixth review, 2026-12-05: ask_workbench.py printed the host's line as the reply and
    exited 0, and get_reply said done with the row's code, retry and reset dropped)."""
    ask = AskDriver.ask

    def test_ask_workbench_exits_4_on_a_turn_failed_for_good_naming_its_code_and_when_to_send_again(self):
        stub = WaitStub(self, FAILED_MANUAL)
        p = self.ask(stub, "--after", "m1", "--timeout", "20")
        self.assertEqual(p.returncode, 4, p.stderr)
        self.assertNotIn(LIMIT, p.stdout)                             # the host's line is no report
        self.assertIn(f"its turn failed on the host (usage_limit): {LIMIT}; nothing more comes of it: send it "
                      "again after 2027-01-15 08:50 UTC", p.stderr)
        self.assertIn("send the request again", p.stderr)
        self.assertNotIn("[done", p.stderr)

    def test_ask_workbench_waits_past_a_turn_the_host_runs_again_for_its_real_answer(self):
        stub = WaitStub(self, FAILED_AUTO)
        p = self.ask(stub, "--after", "m1", "--timeout", "20")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.strip(), "Fixed it.")
        self.assertIn("the host runs it again by itself after 2027-01-15 08:50 UTC", p.stderr)
        self.assertEqual([(q["after"], q["until"]) for q in stub.seen], [("m1", "reply"), ("e1", "reply"), ("r2", "done")])

    def test_get_reply_says_failed_or_retrying_with_the_error_rows_fields(self):
        rpc = McpSetDriver.server(self, WaitStub(self, FAILED_MANUAL))
        r = rpc("tools/call", {"name": "get_reply", "arguments": {"id": "m1", "wait": 0}})
        got, text = r["structuredContent"], r["content"][0]["text"]
        self.assertEqual(got["status"], "failed")
        self.assertEqual(got["replies"], [{"id": "e1", "text": LIMIT, "driver": "", "kind": "error",
                                           "code": "usage_limit", "retry": "manual", "resets_at": RESETS}])
        self.assertEqual(got["error"], {"code": "usage_limit", "retry": "manual", "resets_at": RESETS, "text": LIMIT})
        self.assertTrue(text.startswith("request m1: failed"), text)
        self.assertIn("send it again after 2027-01-15 08:50 UTC", text)
        self.assertNotIn("is done", text)
        stub = WaitStub(self, {**FAILED_AUTO, "e1": {"replies": [], "done": False, "listener": {}}})
        r = McpSetDriver.server(self, stub)("tools/call", {"name": "get_reply", "arguments": {"id": "m1", "wait": 2}})
        self.assertEqual(r["structuredContent"]["status"], "retrying")
        self.assertIn("Don't send it again", r["content"][0]["text"])
        self.assertEqual(stub.seen[-1]["until"], "reply")           # held for the host's own run's reply
        stub = WaitStub(self, FAILED_AUTO)                           # which comes: done, the error gone
        r = McpSetDriver.server(self, stub)("tools/call", {"name": "get_reply", "arguments": {"id": "m1", "wait": 5}})
        self.assertEqual(r["structuredContent"]["status"], "done")
        self.assertEqual([x["id"] for x in r["structuredContent"]["replies"]], ["e1", "r2"])
        self.assertNotIn("error", r["structuredContent"])
        # with nobody listening the chat answers at once: retrying looks again, as still working does
        late = {**FAILED_AUTO, "e1": [{"replies": [], "done": False, "listener": None}, FAILED_AUTO["e1"]]}
        stub = WaitStub(self, late)
        r = McpSetDriver.server(self, stub)("tools/call", {"name": "get_reply", "arguments": {"id": "m1", "wait": 8}})
        self.assertEqual(r["structuredContent"]["status"], "done")
