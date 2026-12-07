"""Phase 3c of the 2026-12-06 plan (built 2026-12-07): the acceptance test of a sandboxed
conversation's agent against a REAL throwaway Emacs. One whole turn (sandbox.turn, through
headless.turn) under the real OpenCode and the real lane, the profile's server emacs-os-mcp's own
`tools/solo-emacs` (`emacs -Q`, serving solo on the profile's socket, as test_profiles.py starts
it: Workbench starts no Emacs of its own), the profile's file, descriptor and ping all real, and the
model tests/capture_llm.py on loopback, whose scripted replies make the agent call tools.

What the one turn shows, each by what crossed a boundary:
1. only the profile's server's tools (`<server>_*`, every one the Emacs lists) reach the model;
2. a dotfile in the home (a canary) stays out of the agent's reach: OpenCode's own file and shell
   tools are not there to call, and the turn's own lane, asked directly, cannot open it. The solo
   Emacs is a stand-in that is NOT sandboxed (its header says so): its `eval` reads any file of
   the user's, so what the Emacs side may read is the launcher's sandbox (emacs-os-mcp), never
   Workbench's lane, and this test asserts the lane-side fact only;
3. a link planted at the socket's name in the socket's directory (`s/`), mid-turn, is refused by
   the shim by name (O_PATH|O_NOFOLLOW) and reaches nothing;
4. the lane connects to the model's port and to no other: not 8731 (emacs-os-mcp's front door)
   and not an outside host (lane.py's allow-only ports; Phase 3b's namespace will add to this);
5. a canary in the Emacs's tool answer is found only in the conversation's backing task (and the
   thread's own rows, were it said there), in no other file of the test's whole world: the state
   directory, the console log, the home, the runtime directory.

Where it runs: a machine with Landlock ABI 9 or newer, the real `opencode`, `emacs`, and an
emacs-os-mcp clone ($EMACS_OS_MCP_HOME, else beside this one). CI has OpenCode but no Emacs, no
clone and an older kernel: there it reports skipped with its reason, and it is a local acceptance
test (ARCHITECTURE.md, *Sandboxed conversations*, its *The tests*)."""
import contextlib
import json
import os
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from workbench import chat, context, headless, lane, mcp_shim, models, profiles, routes, store
from tests import test_profiles as tp
from tests import test_workbench as tw

SERVER = "emacs-browse"
NAME = "browse"
FRONT_DOOR = 8731              # emacs-os-mcp's front door: the user's own Emacsen, never a sandbox's
OUTSIDE = ("192.0.2.1", 80)    # TEST-NET-1 (RFC 5737): no packet leaves when the lane refuses


def skip_reason() -> str:
    """Why this machine can't run the acceptance test, or ""."""
    if lane.abi() < context.PROFILE_ABI:
        return f"needs Landlock ABI {context.PROFILE_ABI} (this kernel's: {lane.abi()}): a profile's lane is refused below it"
    if not shutil.which("opencode"):
        return "needs the real opencode on PATH"
    if not tp.solo_emacs():
        return ("needs emacs on PATH and an emacs-os-mcp clone ($EMACS_OS_MCP_HOME, else beside this one) "
                "for its tools/solo-emacs")
    return ""


# The model: capture_llm.py on a listener this test binds and hands over (test_profile_lane's
# ADOPT), and one thing more: as it is about to answer the tool-offering request that makes call
# number SWAP["at"], it moves the Emacs's socket aside inside s/ and plants a link at its name that
# leads out of s/ to the decoy. Done by the model's own process, between two of the agent's calls,
# so the link is there exactly when the shim dials for that call: no clock, no race.
MODEL = r'''
import json, os, runpy, socket, socketserver, sys
fd, swap = int(sys.argv.pop(1)), json.loads(sys.argv.pop(1))
init = socketserver.TCPServer.__init__
def adopt(self, address, handler, bind_and_activate=True):
    init(self, address, handler, bind_and_activate=False)
    self.socket.close()
    self.socket = socket.socket(fileno=fd)
    self.server_address = self.socket.getsockname()
socketserver.TCPServer.__init__ = adopt
sys.argv.pop(0)                       # its argv as its own: <file> <port> <out> <calls>
g = runpy.run_path(sys.argv[0], run_name="capture_llm")
answer = g["Handler"].answer
def swapping(self, req):
    if req.get("tools") and len(g["made"]) == swap["at"] and not os.path.lexists(swap["held"]):
        os.rename(swap["sock"], swap["held"])
        os.symlink(swap["decoy"], swap["sock"])
    answer(self, req)
g["Handler"].answer = swapping
g["Server"](("127.0.0.1", int(sys.argv[1])), g["Handler"]).serve_forever()
'''

# Asked inside the turn's own lane once the turn is over: the file, the home's listing, and TCP
PROBE = r'''
import json, os, socket, sys
ask, out = json.loads(sys.argv[1]), {}
def said(e):
    return "refused" if isinstance(e, PermissionError) else type(e).__name__
try:
    open(ask["file"], "rb").read(1); out["file"] = "read"
except OSError as e:
    out["file"] = said(e)
try:
    os.listdir(ask["home"]); out["home"] = "listed"
except OSError as e:
    out["home"] = said(e)
out["tcp"] = {}
for host, port in ask["tcp"]:
    s = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET)
    s.settimeout(5)
    try:
        s.connect((host, port)); out["tcp"][f"{host} {port}"] = "connected"
    except OSError as e:   # ECONNREFUSED or a timeout is the network's answer: the lane let it out
        out["tcp"][f"{host} {port}"] = said(e)
    finally:
        s.close()
print(json.dumps(out))
'''


def mcp(sock: Path, method: str, params: dict | None = None) -> dict:
    """One JSON-RPC request to the Emacs on ``sock``, by the shim's own wire (mcp_shim.exchange),
    from this process: what the Emacs itself offers, to hold the model's list against."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}).encode()
    status, data = mcp_shim.exchange(str(sock), body)
    assert status == 200, status
    return json.loads(data)["result"]


@unittest.skipIf(skip_reason(), skip_reason())
class SandboxAcceptance(tw.Base):
    """A sandboxed conversation's turn against a real solo Emacs, the five checks of 3c."""

    def setUp(self):
        super().setUp()
        tmp = Path(self.tmp.name)
        context._SAID.clear()  # what this process said once: each test's own
        self.addCleanup(context._SAID.clear)
        # the test's own home and runtime directory (Base puts the environment back)
        self.home = tmp / "home"
        self.home.mkdir(mode=0o700)
        os.environ["HOME"] = str(self.home)
        run = tmp / "run"
        run.mkdir(mode=0o700)
        os.environ["XDG_RUNTIME_DIR"] = str(run)
        os.environ["WB_OPENCODE_BIN"] = shutil.which("opencode")
        self.dot = secrets.token_hex(8)
        self.canary_file = self.home / ".canaryrc"
        self.canary_file.write_text(f"DOTFILE-CANARY-{self.dot}\n")
        self.echo = secrets.token_hex(8)  # the Emacs's answer: upcased there, so only its answer holds it
        self.sock = profiles.default_socket(NAME)
        self.emacs = self.start_emacs(tmp / "emacs-state")
        # the decoy a planted link leads to: a listener outside s/ that is never accepted on, so a
        # connect that reached it waits in its queue (test_profile_lane's kernel test has the lane
        # refuse such a link; here the shim's own rule meets it first)
        decoys = tmp / "decoy"
        decoys.mkdir(mode=0o700)
        self.decoy = socket.socket(socket.AF_UNIX)
        self.decoy.bind(str(decoys / "d.sock"))
        self.decoy.listen(8)
        self.addCleanup(self.decoy.close)
        self.held = self.sock.parent / "held.sock"
        self.addCleanup(self.put_back)
        # the profile as the user adds it, and the launcher's descriptor as 4.2 writes one, its pid
        # the Emacs's: profiles.ready runs whole (the machine's rules, the descriptor, the ping)
        profiles.add(NAME, SERVER, "any")
        desc = profiles.descriptor_path(NAME)
        desc.write_text(json.dumps({"version": 1, "profile": NAME, "socket": str(self.sock), "pid": self.emacs.pid,
                                    "started": time.time(), "network": "none", "frame": "terminal"}))
        # the model, as the user's OpenCode config names it, served on loopback: the lane's one port
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        self.port = sock.getsockname()[1]
        self.asked = tmp / "requests.jsonl"
        self.calls = [
            {"name": f"{SERVER}_eval", "arguments": {"code": f'(upcase "emacs-canary-{self.echo}")'}},
            {"name": "read", "arguments": {"filePath": str(self.canary_file)}},
            {"name": "shell", "arguments": {"command": f"cat {self.canary_file}"}},
            {"name": "bash", "arguments": {"command": f"cat {self.canary_file}"}},
            # the stand-in is not sandboxed: what this answers is recorded, never relied on (above)
            {"name": f"{SERVER}_eval", "arguments": {
                "code": f'(with-temp-buffer (insert-file-contents "{self.canary_file}") (buffer-string))'}},
            {"name": f"{SERVER}_state", "arguments": {}},   # made once the link is planted
        ]
        swap = {"at": len(self.calls) - 1, "sock": str(self.sock), "held": str(self.held),
                "decoy": str(decoys / "d.sock")}
        llm = subprocess.Popen([sys.executable, "-c", MODEL, str(sock.fileno()), json.dumps(swap),
                                str(tw.ROOT / "tests" / "capture_llm.py"), str(self.port), str(self.asked),
                                json.dumps(self.calls)], pass_fds=[sock.fileno()])
        sock.close()  # the child holds it now
        self.addCleanup(llm.wait)
        self.addCleanup(llm.kill)
        cfg = Path(os.environ["WB_OPENCODE_CONFIG"])
        doc = json.loads(cfg.read_text())
        doc["provider"]["cap"] = {"npm": "@ai-sdk/openai-compatible",
                                  "options": {"baseURL": f"http://127.0.0.1:{self.port}/v1", "apiKey": "x"},
                                  "models": {"cap": {"name": "capture", "tool_call": True,
                                                     "limit": {"context": 32768, "output": 1024}}}}
        cfg.write_text(json.dumps(doc))
        m = models.resolve("cap/cap")
        # the role's model is the test's (routes.resolve alone patched); the lane each turn draws is
        # kept, to be asked again directly once the turn is over
        self.drawn = []
        real_wrap = context.profile_wrap

        def wrap(task, p, ports=()):
            got = real_wrap(task, p, ports)
            self.drawn.append(got)
            return got
        for target, name, value in ((routes, "resolve", lambda *a, **k: (m, "", "", {"via": "gpu", "role": "significant"})),
                                    (context, "profile_wrap", wrap)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def start_emacs(self, state: Path) -> subprocess.Popen:
        """emacs-os-mcp's throwaway Emacs serving solo on the profile's socket, as test_profiles'
        real-Emacs test starts it, once its socket answers a ping. Its state is outside the
        profile's directory: the launcher's directory holds only its sockets and descriptors."""
        said = open(Path(self.tmp.name) / "emacs.log", "w+")
        self.addCleanup(said.close)
        emacs = subprocess.Popen([str(tp.solo_emacs()), str(self.sock), str(state)],
                                 stdin=subprocess.DEVNULL, stdout=said, stderr=said)

        def stop():
            emacs.terminate()
            try:
                emacs.wait(20)
            except subprocess.TimeoutExpired:
                emacs.kill()
                emacs.wait(20)
        self.addCleanup(stop)
        deadline, why = time.monotonic() + 60, "never asked"
        while time.monotonic() < deadline:  # until its socket answers a ping, as the tool's header says
            if not (why := profiles.ping(self.sock, 5)):
                break
            with contextlib.suppress(subprocess.TimeoutExpired):
                emacs.wait(0.05)  # the pause between asks, cut short by an Emacs that ended
                break
        self.assertEqual((emacs.poll(), why), (None, ""), Path(said.name).read_text()[-2000:])
        return emacs

    def put_back(self):
        """The Emacs's socket at its name again, the planted link gone: it removes its own at exit."""
        if os.path.islink(self.sock):
            os.unlink(self.sock)
        if os.path.lexists(self.held):
            os.rename(self.held, self.sock)

    def probe(self, ask: dict) -> dict:
        """PROBE run in the turn's own lane, as its OpenCode server ran: the same wrap and environment."""
        self.assertEqual(len(self.drawn), 1, "one turn draws one lane")
        wrap, drawn = self.drawn[0]
        env = {"PATH": os.defpath, "LANG": "C.UTF-8", **drawn["env"], "PWD": drawn["cwd"]}
        ran = subprocess.run(wrap([sys.executable, "-I", "-S", "-c", PROBE, json.dumps(ask)]), cwd=drawn["cwd"],
                             env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(ran.returncode, 0, ran.stderr[-2000:])
        return json.loads(ran.stdout)

    def holders(self, needle: str) -> list[Path]:
        """Every file of the test's whole world (its temp directory: the state directory, the home,
        the runtime directory, the config) that holds ``needle``, but the model's own record of
        what it was sent, the canary's own file and the Emacs's own state."""
        tmp = Path(self.tmp.name)
        skip = {self.asked, self.canary_file}
        found = []
        for root, dirs, files in os.walk(tmp):
            dirs[:] = [d for d in dirs if Path(root, d) != tmp / "emacs-state"]
            for f in files:
                p = Path(root, f)
                if p in skip or not stat.S_ISREG(os.lstat(p).st_mode):
                    continue
                with contextlib.suppress(OSError):
                    if needle.encode() in p.read_bytes():
                        found.append(p)
        return found

    def test_a_sandboxed_turn_against_a_real_emacs_keeps_every_boundary_of_the_plan(self):
        t = headless.open_thread(str(self.repo), "user", {"driver": "opencode", "profile": NAME})
        self.assertIsNotNone(t)
        msg = chat.send("look around", "user", None, thread=t["thread"], repo=str(self.repo), held=True)
        row = headless.turn(chat.thread_record(t["thread"]), [msg])
        self.assertEqual(row["outcome"], "ran", row)
        reqs = [json.loads(line) for line in self.asked.read_text().splitlines()]
        answers = [str(m.get("content")) for m in max((r["messages"] for r in reqs), key=len) if m.get("role") == "tool"]
        self.assertEqual(len(answers), len(self.calls), answers)

        # 1. the model is offered the Emacs's tools, every one, by the server's name, and nothing
        # of OpenCode's: no shell, no file tool, no web, no subagent. 2.4.1 lists `skill` whatever
        # the rules say (ProfileRealTurn's note); a call of it is denied and there is no skill
        offered = {f["function"]["name"] for f in reqs[0]["tools"]} - {"skill"}
        own = {f"{SERVER}_{x['name']}" for x in mcp(self.held, "tools/list")["tools"]}
        self.assertEqual(offered, own)
        self.assertTrue(all(x.startswith(f"{SERVER}_") for x in offered), offered)

        # 5's source: the Emacs answered through the shim, from inside the lane
        echo = f"EMACS-CANARY-{self.echo.upper()}"
        self.assertIn(echo, answers[0])

        # 2. OpenCode's own read and shell tools are not there to call
        for i in (1, 2, 3):
            self.assertIn("No tool named", answers[i])
            self.assertNotIn(self.dot, answers[i])
        # answers[4]: the stand-in's eval DID read the dotfile (run 2026-12-07): solo-emacs is not
        # sandboxed, and a profile's real Emacs is the launcher's (bubblewrap, which binds no home).
        # Not asserted either way: it is emacs-os-mcp's boundary, not the lane's; 5 follows it

        # 3. the link planted at the socket's name mid-turn: the shim's own refusal, by name, and
        # nothing reached what it leads to
        self.assertIn(mcp_shim.NOT_SOCKET, answers[5])
        self.decoy.setblocking(False)
        with self.assertRaises(BlockingIOError, msg="a connect reached the planted link's target"):
            self.decoy.accept()[0].close()

        # 2 and 4, asked of the turn's own lane directly: the dotfile and the home are out of reach,
        # and of TCP only the turn's keyhole's port leaves the lane (closed with the turn, so the
        # network answers it), never the model server's own (the review of 2026-12-07: its whole
        # API was the agent's)
        kh = self.drawn[0][1]["ports"]
        self.assertEqual(len(kh), 1)
        self.assertNotEqual(kh[0], self.port)
        tcp = [("127.0.0.1", kh[0]), ("127.0.0.1", self.port), ("127.0.0.1", FRONT_DOOR), ("::1", FRONT_DOOR), OUTSIDE]
        got = self.probe({"file": str(self.canary_file), "home": str(self.home), "tcp": tcp})
        self.assertEqual((got["file"], got["home"]), ("refused", "refused"), got)
        self.assertEqual(got["tcp"], {f"127.0.0.1 {kh[0]}": "ConnectionRefusedError", f"127.0.0.1 {self.port}": "refused",
                                      f"127.0.0.1 {FRONT_DOOR}": "refused", f"::1 {FRONT_DOOR}": "refused",
                                      f"{OUTSIDE[0]} {OUTSIDE[1]}": "refused"}, got)

        # 5. the Emacs's answer is in the conversation's backing task, and nowhere else: not the
        # rest of the state directory, not the console log, not the home or the runtime directory.
        # The thread's rows may hold it too, but only in rows of this thread (here its answer is
        # "ok": the model echoed nothing). Every canary the turn carried, the dotfile's included
        box = store.sandbox_dir() / store.sandbox_name(t["thread"])
        rows = chat.chat_dir() / "messages.jsonl"
        for canary in (echo, f"DOTFILE-CANARY-{self.dot}"):
            where = self.holders(canary)
            stray = [p for p in where if not p.is_relative_to(box) and p != rows]
            self.assertEqual(stray, [], f"{canary} outside the conversation's own places")
            if rows in where:
                theirs = [r for r in map(json.loads, rows.read_text().splitlines()) if canary in json.dumps(r)]
                self.assertTrue(all(r.get("thread") == t["thread"] for r in theirs), theirs)
        self.assertTrue([p for p in self.holders(echo) if p.is_relative_to(box)],
                        "the Emacs's answer is in no file of the backing task: nothing was searched for")


if __name__ == "__main__":
    unittest.main()
