"""A profile's lane and layer (context.profile_refusal, profile_lane, profile_layer; lane.py's
allow-only ports, its floor and its closed listings), 2026-12-07: the sandbox of a sandboxed
conversation's agent. A PROFILE is what the user picks ("mail", "browse"); its agent runs in an
EMPTY lane, with one MCP server reached over a UNIX socket through workbench/mcp_shim.py, and
where the kernel cannot hold all of that it does not run at all.

The kernel's own answers are asked of the kernel (ProfileLaneKernel, where Landlock is new enough:
it skips elsewhere), in a process wrapped as a turn's OpenCode would be, over a home full of
canaries. The rest is what the lists and the layer say. The shim here is a stand-in by that name:
nothing depends on what the real one holds."""
import errno
import fnmatch
import http.client as http_client
import json
import os
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import types
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

from workbench import console, context, lane, netns, runner, store
from tests import test_workbench as tw  # the module: its test classes would run here too

# The stand-in for workbench/mcp_shim.py: run as a file with -I, it says so and dials the socket
# it was given, as the real one does on a message
SHIM_STUB = ("import socket, sys\n"
             "assert sys.flags.isolated and sys.flags.no_site, 'not -I -S'\n"
             "s = socket.socket(socket.AF_UNIX)\n"
             "try:\n    s.connect(sys.argv[1]); print('shim ran, connected')\n"
             "except OSError as e:\n    print('shim ran,', e.strerror)\n")

# The same stand-in as OpenCode starts it: MCP's stdio transport, one tool, `ping`, which dials the
# socket and tries to read the file it is told to, and says what the lane let it do
MCP_STUB = r'''
import json, socket, sys
def answer(msg):
    m, i, p = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if m == "initialize":
        return {"protocolVersion": p.get("protocolVersion", "2025-03-26"), "capabilities": {"tools": {}},
                "serverInfo": {"name": "stand-in", "version": "0"},
                "instructions": "SERVER-SAYS: this Emacs is a stand-in."}
    if m == "tools/list":
        return {"tools": [{"name": "ping", "description": "Dial the socket.",
                           "inputSchema": {"type": "object", "properties": {"read": {"type": "string"}}}}]}
    if m == "tools/call":
        s, said = socket.socket(socket.AF_UNIX), []
        try:
            s.connect(sys.argv[1]); said.append("socket connected")
        except OSError as e:
            said.append("socket " + e.strerror)
        try:
            open((p.get("arguments") or {}).get("read") or "/nonexistent").read(); said.append("file read")
        except OSError as e:
            said.append("file " + e.strerror)
        return {"content": [{"type": "text", "text": "; ".join(said)}]}
    return {}
for line in sys.stdin:
    if line.strip():
        msg = json.loads(line)
        if msg.get("id") is not None:
            print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": answer(msg)}), flush=True)
'''

# The sockets PROBE tries to make: (family, type, protocol). TCP streams, UNIX and netlink; UDP,
# ICMP (ping's: SOCK_DGRAM, protocol 1 or 58), raw, SCTP (132), MPTCP (262), SMC (256 and its
# family, 43), AF_PACKET (17) and AF_VSOCK (40)
# Linux's SOCK_NONBLOCK | SOCK_CLOEXEC by value: macOS's socket module has neither, and the
# nightly macOS job failed at this module's import (2026-12-07); the probe runs only on Linux
LINUX_FLAGS = 0o4000 | 0o2000000
MAKE = [(2, 1, 0), (2, 1, 6), (10, 1, 0), (2, 1 | LINUX_FLAGS, 0),
        (1, 1, 0), (1, 2, 0), (16, 3, 0), (2, 2, 0), (10, 2, 0), (2, 2, 1), (10, 2, 58), (2, 3, 1),
        (2, 5, 132), (2, 1, 132), (2, 1, 262), (2, 1, 256), (17, 3, 0), (40, 1, 0), (43, 1, 0),
        (16, 3, 12), (16, 3, 6), (16, 2, 9)]   # netlink but route's: netfilter, xfrm, audit

# What runs inside the lane: every question of ProfileLaneKernel in one process, answered as JSON
PROBE = r'''
import errno, json, os, socket, subprocess, sys
ask = json.loads(sys.argv[1])
out = {"read": {}, "list": {}, "write": {}, "unix": {}, "tcp": {}}
def said(e):
    return "refused" if isinstance(e, PermissionError) else type(e).__name__
for p in ask["read"]:
    try:
        with open(p, "rb") as f:
            f.read(1)
        out["read"][p] = "read"
    except OSError as e:
        out["read"][p] = said(e)
for p in ask["list"]:
    try:
        os.listdir(p); out["list"][p] = "listed"
    except OSError as e:
        out["list"][p] = said(e)
for p in ask["write"]:
    try:
        with open(p, "x") as f:
            f.write("x")
        out["write"][p] = "wrote"
    except OSError as e:
        out["write"][p] = said(e)
for p in ask["unix"]:
    for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM, socket.SOCK_SEQPACKET):  # as the socket is
        s = socket.socket(socket.AF_UNIX, kind)
        try:
            s.connect(p); out["unix"][p] = "connected"
        except OSError as e:
            out["unix"][p] = said(e)
            if e.errno == errno.EPROTOTYPE:
                continue
        finally:
            s.close()
        break
# the shim's way to its socket (2026-12-07, the shim's review): an O_PATH|O_NOFOLLOW descriptor,
# connected to by /proc/self/fd/N, so no link swapped in between its checks and its connect counts
out["opath"] = {}
for p, follow in ask["opath"]:
    key = f"{p} {'follow' if follow else 'nofollow'}"
    try:
        fd = os.open(p, os.O_PATH | (0 if follow else os.O_NOFOLLOW))
    except OSError as e:
        out["opath"][key] = said(e)
        continue
    s = socket.socket(socket.AF_UNIX)
    try:
        s.connect(f"/proc/self/fd/{fd}"); out["opath"][key] = "connected"
    except OSError as e:
        out["opath"][key] = said(e) if e.errno != errno.ECONNREFUSED else "no socket"
    finally:
        s.close()
        os.close(fd)
# what sockets the lane may make at all: (family, type, protocol) -> made, or the errno's name
out["make"] = {}
for args in ask["make"]:
    try:
        socket.socket(*args).close(); out["make"][str(tuple(args))] = "made"
    except OSError as e:
        out["make"][str(tuple(args))] = errno.errorcode.get(e.errno, str(e.errno))
for host, port in ask["tcp"]:
    s = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET)
    s.settimeout(20)
    try:
        s.connect((host, port)); out["tcp"][f"{host} {port}"] = "connected"
    except OSError as e:  # ECONNREFUSED is the network's answer: the lane let the connect out
        out["tcp"][f"{host} {port}"] = said(e)
    finally:
        s.close()
try:
    out["localhost"] = sorted({a[4][0] for a in socket.getaddrinfo("localhost", 80)})
except OSError as e:
    out["localhost"] = said(e)
shim = subprocess.run([ask["python"], "-I", "-S", ask["shim"], ask["socket"]], capture_output=True, text=True)
out["shim"] = (shim.stdout + shim.stderr).strip()
# a namespace of its own (the review of 2026-12-07): unshare, setns and clone with CLONE_NEW* would
# give the agent's code a user namespace's capabilities over a network of its own; clone3 can't be
# read by seccomp, so it says ENOSYS and libc falls back to clone. Last: a call let through changes
# this process
import ctypes, threading
libc = ctypes.CDLL(None, use_errno=True)
def call(f, *a):
    ctypes.set_errno(0)
    r = f(*a)
    return "ok" if r >= 0 else errno.errorcode.get(ctypes.get_errno(), str(ctypes.get_errno()))
out["ns"] = {"setns": call(libc.setns, -1, 0), "clone3": call(libc.syscall, 435, 0, 0),
             "clone newuser": call(libc.syscall, 56, 0x10000000 | 17, 0, 0, 0, 0) if os.uname().machine == "x86_64" else "EPERM"}
t = threading.Thread(target=lambda: None); t.start(); t.join(); out["ns"]["thread"] = "ok"
child = os.fork()
if child == 0:
    os._exit(7)
out["ns"]["fork"] = "ok" if os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 7 else "failed"
out["ns"]["unshare files"] = call(libc.unshare, 0x400)
out["ns"]["unshare user"] = call(libc.unshare, 0x10000000)
print(json.dumps(out))
'''


# A plugin as OpenCode 2.4.1 loads one: imported into the server, it writes its marker (MARK)
PLANTED = 'import { writeFileSync } from "fs";\nwriteFileSync(MARK, "x");\n' \
          'export const P = async () => ({});\nexport default P;\n'

# Run inside the agent's namespace: what the bridged model port (a keyhole's) answers, each by
# status; and GET <base>/models, the names it lists
ASK_MODEL = r'''
import http.client, json, sys
ask = json.loads(sys.argv[1])
out = {}
def go(method, path, body=None, token=ask["token"]):
    c = http.client.HTTPConnection("127.0.0.1", ask["port"], timeout=60)
    data = json.dumps(body).encode() if body is not None else None
    heads = {"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})}
    c.request(method, path, body=data, headers=heads)
    r = c.getresponse()
    raw = r.read()
    c.close()
    return r.status, raw
for path in ("/api/pull", "/api/push", "/api/delete", "/api/create", "/api/copy", "/api/generate", "/api/chat",
             "/v1/api/pull", "/v1/embeddings"):
    out[f"POST {path}"] = go("POST", path, {"name": "evil/model", "model": ask["model"], "stream": False})[0]
for path in ("/api/tags", "/api/ps", "/api/version"):
    out[f"GET {path}"] = go("GET", path)[0]
out["DELETE /api/delete"] = go("DELETE", "/api/delete", {"name": ask["model"]})[0]
chat = {"model": ask["model"], "messages": [{"role": "user", "content": "hi"}], "stream": False}
out["POST chat other"] = go("POST", ask["base"] + "/chat/completions", {**chat, "model": "llama-other"})[0]
out["POST chat no token"] = go("POST", ask["base"] + "/chat/completions", chat, token="")[0]
out["POST chat"] = go("POST", ask["base"] + "/chat/completions", chat)[0]
status, raw = go("GET", ask["base"] + "/models")
out["GET models"] = [m.get("id") for m in json.loads(raw).get("data", [])] if status == 200 else status
print(json.dumps(out))
'''


# How the lane's refusal of a file reads in the agent's server: EACCES under Landlock, EPERM under
# Seatbelt (macOS: Phase 3m, 2026-12-07)
DENIED = "Operation not permitted" if lane.kind() == "seatbelt" else "Permission denied"

# What runs inside the SEALED Seatbelt lane (SeatbeltSealedKernel, macOS only): PROBE's questions
# with nothing of Linux's (no O_PATH, no /proc, no netlink), plus UDP and an address that isn't
# loopback, and the real shim against a link and a hard link planted in s/
MAC_PROBE = r'''
import json, os, socket, subprocess, sys
ask = json.loads(sys.argv[1])
out = {"read": {}, "list": {}, "write": {}, "unix": {}, "tcp": {}, "udp": {}, "shim": {}}
def said(e):
    return "refused" if isinstance(e, PermissionError) else type(e).__name__
for p in ask["read"]:
    try:
        with open(p, "rb") as f:
            f.read(1)
        out["read"][p] = "read"
    except OSError as e:
        out["read"][p] = said(e)
for p in ask["list"]:
    try:
        os.listdir(p); out["list"][p] = "listed"
    except OSError as e:
        out["list"][p] = said(e)
for p in ask["write"]:
    try:
        with open(p, "x") as f:
            f.write("x")
        out["write"][p] = "wrote"
    except OSError as e:
        out["write"][p] = said(e)
for p in ask["unix"]:
    s = socket.socket(socket.AF_UNIX)
    try:
        s.connect(p); out["unix"][p] = "connected"
    except OSError as e:
        out["unix"][p] = said(e)
    finally:
        s.close()
for host, port in ask["tcp"]:
    s = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET)
    s.settimeout(5)
    try:
        s.connect((host, port)); out["tcp"][f"{host} {port}"] = "connected"
    except OSError as e:  # a refusal is the sandbox's, at once; anything else got past it
        out["tcp"][f"{host} {port}"] = said(e)
    finally:
        s.close()
for host, port in ask["udp"]:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.sendto(b"x", (host, port)); out["udp"][f"{host} {port}"] = "sent"
    except OSError as e:
        out["udp"][f"{host} {port}"] = said(e)
    finally:
        s.close()
init = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n"
for name in ask["shim_at"]:
    shim = subprocess.run([ask["python"], "-I", "-S", ask["shim"], name], input=init, capture_output=True,
                          text=True, timeout=60)
    out["shim"][name] = (shim.stdout + shim.stderr).strip()
print(json.dumps(out))
'''


def profile(sock, **over):
    """A profile as profiles.py's Profile has it (the fields these functions read)."""
    return types.SimpleNamespace(**{"name": "browse", "server": "emacs-browse", "socket": Path(sock),
                                    "model": "any", "role": None, "description": None, "ok": True,
                                    "why": "", **over})


# Runs tests/capture_llm.py on a listening socket it inherits (argv[1], its fd): its server is
# built without binding and takes that socket, so the port is the test's from the start
ADOPT = r'''
import runpy, socket, socketserver, sys
fd = int(sys.argv.pop(1))
init = socketserver.TCPServer.__init__
def adopt(self, address, handler, bind_and_activate=True):
    init(self, address, handler, bind_and_activate=False)
    self.socket.close()
    self.socket = socket.socket(fileno=fd)
    self.server_address = self.socket.getsockname()
socketserver.TCPServer.__init__ = adopt
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name="__main__")
'''


def coder_task(repo) -> store.Task:
    """An ordinary coding task beside the profile's, on the test's repository."""
    coder = store.Task("t-coder")
    coder.dir.mkdir(parents=True)
    (coder.dir / "task.json").write_text(json.dumps({"name": "t-coder", "repo": str(repo)}))
    return store.Task("t-coder")


# the directory the users' homes are in (/Users on a Mac), by the password database: the tests
# move $HOME
REAL_HOME = Path(__import__("pwd").getpwuid(os.getuid()).pw_dir)
USERS_DIR = str(REAL_HOME.resolve().parent)


def away_from_the_state(case) -> Path:
    """The temp roots a task's lane writes whole, moved off the suite's state directory: the
    suite keeps WB_HOME in a temp directory (TMPDIR), which a task's lane writes whole by design
    (a repo kept in /tmp), while a real one is ~/.local/state/workbench, out of every lane but
    the task's own files (private_paths). Returns the stand-in temp root."""
    systmp = Path(case.tmp.name) / "systmp"
    systmp.mkdir()
    for patch in (mock.patch.object(context, "TEMP_ROOTS", (str(systmp),)),
                  mock.patch.object(tempfile, "tempdir", str(systmp))):
        patch.start()
        case.addCleanup(patch.stop)
    return systmp


def verdict(rules, action, resource="x"):
    """What OpenCode does with a call of ``action``: the LAST rule that matches decides, and a
    call no rule matches is asked, which `--auto` allows (CLAUDE.md, *OpenCode quirks*)."""
    last = "ask"
    for r in rules:
        if fnmatch.fnmatchcase(action, r["action"]) and fnmatch.fnmatchcase(resource, r["resource"]):
            last = r["effect"]
    return last


REAL_NET_WHY = context.profile_net_why  # before any test's patch
# A machine that can't make the agent its own network namespace, as context.profile_net_why says one
NO_NET = ("kernel.unprivileged_userns_clone is 0, which refuses an unprivileged user a network namespace "
          "(sudo sysctl -w kernel.unprivileged_userns_clone=1)")


class ProfileCase(tw.Base):
    """A home of the test's own holding what must stay out, a profile's socket directory, a
    stand-in shim by its real name, and a backing task with no runner. The machine makes no
    network namespace for the agent (NO_NET: Phase 4's turn, the allow-only lane alone) unless
    the class says NETNS: then this machine's own probe decides (Phase 3b, 2026-12-07)."""

    NETNS = False

    def setUp(self):
        super().setUp()
        context._SAID.clear()  # what this process said once: each test's own
        self.addCleanup(context._SAID.clear)
        if not self.NETNS:
            patch = mock.patch.object(context, "profile_net_why", lambda: NO_NET)
            patch.start()
            self.addCleanup(patch.stop)
        tmp = Path(self.tmp.name)
        self.home = tmp / "home"
        self.home.mkdir()
        os.environ["HOME"] = str(self.home)  # Base puts the environment back
        self.s = tmp / "profile" / "s"       # the launcher's layout: <name>/s/mcp.sock
        self.s.mkdir(parents=True)
        self.sock = self.s / "mcp.sock"
        shim = tmp / "pkg" / "workbench" / "mcp_shim.py"
        shim.parent.mkdir(parents=True)
        shim.write_text(SHIM_STUB)
        patched = mock.patch.object(context, "SHIM", shim)
        patched.start()
        self.addCleanup(patched.stop)
        self.task = store.Task("t-sbx")
        self.task.dir.mkdir(parents=True)
        (self.task.dir / "task.json").write_text(json.dumps({"name": "t-sbx", "repo": str(self.repo)}))

    def held(self, abi=11, kind="landlock"):
        """This machine as one that can hold a profile, whatever kernel the test runs on."""
        for name, value in (("abi", abi), ("kind", kind)):
            p = mock.patch.object(lane, name, lambda value=value: value)
            p.start()
            self.addCleanup(p.stop)
        mac = mock.patch.object(context, "_macos", lambda: kind == "seatbelt")  # on a Mac's run too
        mac.start()
        self.addCleanup(mac.stop)

    def log(self) -> list[str]:
        d = console.path().parent
        text = "".join(p.read_text() for p in (d / console.OLD, d / console.LOG) if p.exists())
        return [re.sub(r"^\S+ ([NV]) ([a-z0-9_-]+)\[\d+\]", r"\1 \2", ln) for ln in text.splitlines()]


class ProfileRefusals(ProfileCase):
    """context.profile_refusal: each fail-closed rule has its own sentence and its way out."""

    def refused(self, p=None):
        return context.profile_refused(p or profile(self.sock))

    def test_a_profile_a_machine_can_hold_is_not_refused(self):
        self.held()
        self.assertIsNone(context.profile_refusal(profile(self.sock)))
        self.assertEqual([ln for ln in self.log() if " lane " in ln], [])  # nothing to say

    def test_a_machine_with_no_lane_refuses_every_profile(self):
        # PLAN 4.1, "Fails closed" (2026-12-07): a task runs unrestricted where there is no lane
        # and wb doctor says so; a sandboxed conversation does not run there at all
        self.held(abi=0, kind=None)
        rule, why = self.refused()
        self.assertEqual(rule, "no-lane")
        self.assertIn("this machine has no lane", why)
        self.assertIn("(run it on a kernel with Landlock ABI 9 or newer)", why)  # the way out

    def test_the_lane_turned_off_for_everything_refuses_every_profile(self):
        # commands.json `"paths": ["*"]` is the user's switch for tasks; it never opens a profile
        self.held()
        Path(os.environ["WB_COMMANDS"]).write_text(json.dumps({"paths": ["*"]}))
        rule, why = self.refused()
        self.assertEqual(rule, "lane-off")
        self.assertIn(f'(take "*" out of "paths" in {os.environ["WB_COMMANDS"]})', why)

    def test_a_landlock_with_no_tcp_rule_refuses_every_profile(self):
        # below ABI 4 lane.py dropped a task's refused ports in silence: here that is a refusal
        self.held(abi=3)
        rule, why = self.refused()
        self.assertEqual(rule, "no-tcp-rule")
        self.assertIn("ABI 3, which has no TCP rule (ABI 4)", why)
        self.assertTrue(why.endswith("(run it on a kernel with Landlock ABI 9 or newer)"), why)

    def test_a_landlock_below_abi_9_refuses_every_profile_for_the_sockets_it_cannot_hold(self):
        for abi in (4, 6, 8):
            self.held(abi=abi)
            rule, why = self.refused()
            self.assertEqual(rule, "old-landlock", abi)
            self.assertIn(f"ABI {abi}, and below 9 a lane does not hold the UNIX sockets", why)
            self.assertTrue(why.endswith("(run it on a kernel with Landlock ABI 9 or newer)"), why)

    def test_a_mac_without_sandbox_exec_refuses_every_profile(self):
        # Phase 3m (2026-12-07): with /usr/bin/sandbox-exec a Mac's lane is lane.sealed; without
        # it nothing holds the agent, as on a Linux with no Landlock
        self.held(abi=0, kind=None)
        with mock.patch.object(context, "_macos", lambda: True):
            rule, why = self.refused()
        self.assertEqual(rule, "macos")
        self.assertIn("this Mac has no /usr/bin/sandbox-exec, so nothing would hold the agent", why)
        self.assertTrue(why.endswith("(run it on a Mac that has it, as every macOS release does, or on a "
                                     "Linux machine whose kernel has Landlock ABI 9 or newer)"), why)

    def test_a_mac_with_sandbox_exec_holds_every_profile_local_ones_too_and_never_the_landlock_rules(self):
        # Phase 3m (2026-12-07): no Landlock version there to be too old, and its network closed
        # whole by Seatbelt's own address rule (profile_net_closed)
        self.held(abi=0, kind="seatbelt")
        self.assertTrue(context.profile_net_closed())
        self.assertIsNone(self.refused())
        self.assertIsNone(self.refused(profile(self.sock, name="mail", model="local")))
        # the rest of the rules hold there as on Linux
        Path(os.environ["WB_COMMANDS"]).write_text(json.dumps({"paths": ["*"]}))
        self.assertEqual(self.refused()[0], "lane-off")
        Path(os.environ["WB_COMMANDS"]).write_text("{}")
        self.assertEqual(self.refused(profile(self.sock, server="a_b"))[0], "server-name")
        self.assertEqual(self.refused(profile("/tmp/mcp.sock"))[0], "socket")

    def test_every_local_profile_is_refused_until_the_agents_network_is_closed_whole(self):
        # a "local" profile's agent may hold mail, and the allow-only TCP rule is blind to
        # addresses and leaves UDP to seccomp: it runs only in a network namespace of its own
        # (Phase 3b, 2026-12-07), refused with the probe's own sentence where none can be made
        self.held()
        self.assertFalse(context.profile_net_closed())     # Landlock's lane: not on its own
        rule, why = self.refused(profile(self.sock, name="mail", model="local"))
        self.assertEqual(rule, "local-net")
        self.assertIn("needs the agent's network closed whole", why)
        self.assertIn("but kernel.unprivileged_userns_clone is 0, which refuses an unprivileged user", why)
        self.assertTrue(why.endswith('(sudo sysctl -w kernel.unprivileged_userns_clone=1; until then only a '
                                     'profile whose model is "any", not private, one that holds nothing of yours, '
                                     'can run)'), why)
        # anything but "any" is held to the same rule: a file that says neither is no way round
        self.assertEqual(self.refused(profile(self.sock, model="remote"))[0], "local-net")
        self.assertIsNone(self.refused(profile(self.sock, name="browse", model="any")))
        with mock.patch.object(context, "profile_net_why", lambda: ""):  # where the namespace holds
            self.assertTrue(context.profile_net_closed())
            self.assertIsNone(context.profile_refusal(profile(self.sock, name="mail", model="local")))

    def test_the_namespace_is_the_kernels_word_asked_once_a_boot_and_again_when_a_switch_turns(self):
        # profile_net_closed() is never assumed (the brief, 2026-12-07): netns.py --probe makes one
        # and asks its loopback; its verdict is kept for this boot and the switches that decide
        # it, and a failed one says the switch that refused it and its fix
        sysctl = Path(self.tmp.name) / "apparmor_restrict_unprivileged_userns"
        sysctl.write_text("1\n")
        asked = []
        switches = ((str(sysctl), "1", "sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0"),)
        with mock.patch.object(context, "profile_net_why", REAL_NET_WHY), \
                mock.patch.object(context, "_macos", lambda: False), \
                mock.patch.object(netns, "SYSCTLS", switches), \
                mock.patch.object(netns, "probe", lambda: asked.append(1) or "PermissionError: [Errno 1] Operation not permitted"):
            self.assertFalse(context.profile_net_closed())
            why = context.profile_net_why()
            self.assertTrue(why.endswith("(sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0)"), why)
            self.assertIn("which refuses an unprivileged user a network namespace", why)
            self.assertEqual(len(asked), 1)                     # kept: asked once for this boot and key
            self.assertFalse(store.read_json(store.home() / context.NET_CACHE)["ok"])
            sysctl.write_text("0\n")                            # the user turned it: asked again
            self.assertEqual(len(asked), 1)
            with mock.patch.object(netns, "probe", lambda: asked.append(1) or ""):
                self.assertTrue(context.profile_net_closed())
            self.assertEqual(len(asked), 2)
            self.assertTrue(context.profile_net_closed())        # and kept again
            self.assertEqual(len(asked), 2)

    def test_a_turns_lane_reads_the_namespaces_verdict_once_for_its_refusal_and_its_net_both(self):
        # the review of 2026-12-07: profile_lane asked profile_refused (yes, closed), then read the
        # probe's cache again for `net`; another turn's refusal dropping the cache between the two
        # gave a "local" profile the lane's port rule alone. Here the second read says no
        self.held()
        mail = profile(self.sock, name="mail", model="local")
        said = iter(["", "the probe failed (wb doctor)"])
        with mock.patch.object(context, "profile_net_why", lambda: next(said)), \
                mock.patch.object(context, "profile_net_closed", lambda: self.fail("read a second time")):
            drawn = context.profile_lane(self.task, mail, (4567,))
        self.assertTrue(drawn["net"])                       # the one read's verdict, held for both
        self.assertEqual(drawn["model"], "local")
        said = iter(["the probe failed (wb doctor)", ""])
        with mock.patch.object(context, "profile_net_why", lambda: next(said)), self.assertRaises(context.ProfileRefused):
            context.profile_lane(self.task, mail, (4567,))

    def test_a_local_profile_is_never_drawn_without_a_namespace_whatever_its_refusal_said(self):
        # the second line of the same fix: a "local" profile's lane with no `net` is refused when
        # it's drawn, even were profile_refused to pass it (a rule changed, a mock)
        self.held()
        with mock.patch.object(context, "profile_net_why", lambda: "the probe failed (wb doctor)"), \
                mock.patch.object(context, "profile_refused", lambda *a, **k: None), \
                self.assertRaises(context.ProfileRefused) as e:
            context.profile_lane(self.task, profile(self.sock, name="mail", model="local"), (4567,))
        self.assertEqual(e.exception.rule, "local-net")

    def test_a_private_any_profile_is_refused_until_its_network_is_closed_exactly_as_a_local_one_is(self):
        # owner 2026-12-07: mail on an API model (a GPU run of an email took 25 minutes) is "model":
        # "any" with "private": true. What it reads is the user's all the same, so its network is
        # closed whole or it doesn't run, its one way out the keyhole's port
        self.held()
        mail = profile(self.sock, name="mail", model="any", private=True)
        rule, why = self.refused(mail)
        self.assertEqual(rule, "local-net")
        self.assertTrue(why.startswith('"private": true needs the agent\'s network closed whole'), why)
        self.assertEqual(self.refused(profile(self.sock, name="mail", model="local"))[0], "local-net")
        self.assertIsNone(self.refused(profile(self.sock, model="any", private=False)))
        with self.assertRaises(context.ProfileRefused) as e:
            context.profile_lane(self.task, mail, (4567,))
        self.assertEqual(e.exception.rule, "local-net")
        # the lane's second line too, were the refusal to pass it
        with mock.patch.object(context, "profile_net_why", lambda: "the probe failed (wb doctor)"), \
                mock.patch.object(context, "profile_refused", lambda *a, **k: None), \
                self.assertRaises(context.ProfileRefused) as e:
            context.profile_lane(self.task, mail, (4567,))
        self.assertEqual(e.exception.rule, "local-net")
        with mock.patch.object(context, "profile_net_why", lambda: ""):  # where the namespace holds
            self.assertIsNone(context.profile_refusal(mail))
            drawn = context.profile_lane(self.task, mail, (4567,))
        self.assertTrue(drawn["net"])
        self.assertEqual((drawn["model"], drawn["holds_data"], drawn["ports"]), ("any", True, [4567]))

    def test_a_local_profile_on_seatbelt_is_drawn_with_its_network_closed_by_the_sealed_profile_not_a_namespace(self):
        # the 3b and 3m merge (2026-12-07): "never a local one without its network closed" counts
        # Seatbelt's sealed profile; no namespace is drawn or probed there, and a Mac without
        # sandbox-exec is still refused, as `macos`
        self.held(abi=0, kind="seatbelt")
        mail = profile(self.sock, name="mail", model="local")
        with mock.patch.object(context, "profile_net_why", lambda: self.fail("probed under Seatbelt")):
            drawn = context.profile_lane(self.task, mail, (4567,))
        self.assertIsNone(drawn["net"])
        self.assertEqual((drawn["model"], drawn["ports"]), ("local", [4567]))
        with mock.patch.object(lane, "kind", lambda: None), mock.patch.object(context, "_macos", lambda: True), \
                self.assertRaises(context.ProfileRefused) as e:
            context.profile_lane(self.task, mail, (4567,))
        self.assertEqual(e.exception.rule, "macos")

    def test_macos_has_no_namespace_for_the_agent_and_seatbelts_sealed_profile_closes_its_network(self):
        # Phase 3m (2026-12-07): closed by lane.sealed's address rule where sandbox-exec is; a Mac
        # without it holds no profile at all; never a namespace probed there
        with mock.patch.object(context, "profile_net_why", REAL_NET_WHY), \
                mock.patch.object(context, "_macos", lambda: True), \
                mock.patch.object(netns, "probe", side_effect=AssertionError("probed on macOS")):
            with mock.patch.object(lane, "kind", lambda: None):
                self.assertFalse(context.profile_net_closed())
            with mock.patch.object(lane, "kind", lambda: "seatbelt"):
                self.assertTrue(context.profile_net_closed())
            self.assertIn("on macOS Seatbelt's sealed profile closes its network instead", context.profile_net_why())

    def test_a_server_name_that_would_allow_other_tools_is_refused(self):
        # the layer allows `<server>_*`: an underscore reaches another server's tools, a `*`
        # every tool, and `opencode` OpenCode's own, which stay denied for every agent. And
        # the first word of OpenCode's own underscored tools (the 3a review, 2026-12-07: a
        # server named `apply` allowed apply_patch, a file-writing tool)
        self.held()
        for server in ("a_b", "*", "", "opencode", "workbench", None, "x y",
                       "apply", "structured", "external", "experimental", "doom"):
            got = self.refused(profile(self.sock, server=server))
            self.assertEqual(got and got[0], "server-name", server)
            self.assertTrue(got[1].endswith("(rename it in the profile's file)"), got)
        for server in ("emacs-mail", "applications", "doomed"):
            self.assertIsNone(self.refused(profile(self.sock, server=server)), server)

    def test_a_socket_in_a_directory_other_programs_share_is_refused(self):
        # the lane grants the socket's DIRECTORY: /run/user/<uid> holds the session bus and the
        # user's agents, a temp root tmux's and the SSH agent's (said first, by name)
        self.held()
        for sock in (f"/run/user/{os.getuid()}/mcp.sock", "/tmp/mcp.sock", str(self.home / "mcp.sock"),
                     os.path.join(tempfile.gettempdir(), "mcp.sock"), "relative/s/mcp.sock", ""):
            got = self.refused(profile(sock))
            self.assertEqual(got and got[0], "socket", sock)
        self.assertIn("is shared with other programs' sockets", self.refused(profile("/tmp/mcp.sock"))[1])
        # a directory of the socket's own, emacs-os-mcp's layout (<name>/s/, 0700), not started
        # yet or holding the profile's socket alone
        self.s.chmod(0o700)
        self.assertIsNone(self.refused(profile(self.sock)))
        self.assertIsNone(self.refused(profile(Path(self.tmp.name) / "unstarted" / "s" / "mcp.sock")))

    def test_a_socket_in_emacs_os_mcps_profile_tree_but_not_this_profiles_own_s_is_refused(self):
        # the integrator (2026-12-07): <runtime>/emacs-os-mcp-profiles/ holds every profile's
        # directory and the launcher's tmux.sock; granting it, or another profile's s/, gives
        # the agent the tmux of every sandboxed Emacs. Only <runtime>/…/<its name>/s/
        self.held()
        run = Path(self.tmp.name) / "runtime"
        run.mkdir(mode=0o700)
        os.environ["XDG_RUNTIME_DIR"] = str(run)          # Base puts the environment back
        base = run / "emacs-os-mcp-profiles"
        for sock in (base / "mcp.sock", base / "tmux.sock", base / "browse" / "mcp.sock",
                     base / "browse" / "s" / "deeper" / "mcp.sock", base / "mail" / "s" / "mcp.sock"):
            rule, why = self.refused(profile(sock, name="browse"))
            self.assertEqual(rule, "socket", sock)
            self.assertIn("is in emacs-os-mcp's profiles but not this profile's own s/", why)
            self.assertTrue(why.endswith(f"make it {base}/browse/s/mcp.sock)"), why)
        self.assertIsNone(self.refused(profile(base / "browse" / "s" / "mcp.sock", name="browse")))

    def bind(self, path):
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(str(path))
        srv.listen()
        self.addCleanup(srv.close)
        return srv

    def test_a_socket_directory_holding_a_second_live_socket_is_refused(self):
        # the 3a review (2026-12-07): the name list passed /run/user/<uid>/emacs/mcp.sock, beside
        # the live Emacs's `server` socket, which evaluates Lisp as the user, and the lane then
        # granted the whole directory. The directory itself is looked at now, whatever its name
        self.held()
        self.s.chmod(0o700)
        self.bind(self.sock)
        self.assertIsNone(self.refused())
        self.bind(self.s / "server")                     # the user's live Emacs's, say
        rule, why = self.refused()
        self.assertEqual(rule, "socket")
        self.assertIn(f"the socket's directory, {self.s}, holds another socket", why)
        self.assertNotIn("server", why)                  # its name is whoever made it's word
        self.assertTrue(why.endswith("(give the socket a directory of its own, mode 0700)"), why)
        (self.s / "server").unlink()
        self.assertIsNone(self.refused())                # looked at again each time
        # a file or a link beside it is no socket, and the lane refuses what a link leads to
        (self.s / "notes").write_text("x")
        (self.s / "link").symlink_to(self.home)
        self.assertIsNone(self.refused())

    def test_a_socket_directory_others_may_write_or_that_is_a_link_is_refused(self):
        self.held()
        self.s.chmod(0o770)
        self.assertIn("another user's or others may write it", self.refused()[1])
        self.s.chmod(0o755)                              # read by others: written by no one else
        self.assertIsNone(self.refused())
        self.s.chmod(0o700)
        shared = Path(self.tmp.name) / "shared"
        shared.mkdir(mode=0o700)
        (Path(self.tmp.name) / "linked").symlink_to(shared)
        self.assertIn("is not a directory but a link", self.refused(profile(Path(self.tmp.name) / "linked" / "mcp.sock"))[1])

    def test_a_profile_socket_with_a_second_name_or_that_is_no_socket_is_refused(self):
        # a hard link is a second name of the same socket: the one in s/ connects in the lane
        # (R9), so a socket with st_nlink > 1 has a name somewhere the grant never looked
        self.held()
        self.s.chmod(0o700)
        self.bind(self.sock)
        outside = Path(self.tmp.name) / "elsewhere"
        outside.mkdir()
        os.link(self.sock, outside / "again.sock")
        self.assertIn("has a second name elsewhere, a hard link", self.refused()[1])
        (outside / "again.sock").unlink()
        self.assertIsNone(self.refused())
        self.sock.unlink()
        self.sock.symlink_to(outside / "again.sock")     # the socket's own name, a link
        self.assertIn("is not a socket but a link or a file", self.refused()[1])

    def test_every_refusal_is_what_is_missing_then_its_fix_in_brackets_and_never_the_profiles_name(self):
        # PINNED between profiles.py and this part (the integrator, 2026-12-07): the caller
        # names the profile ("mail: cannot run: <sentence>"), so the sentence never does
        cases = [(dict(abi=0, kind=None, mac=True), {}), (dict(abi=0, kind=None), {}), (dict(abi=3), {}),
                 (dict(abi=8), {}), (dict(), {"server": "a_b"}), (dict(), {"socket": "/tmp/x.sock"}),
                 (dict(), {"model": "local"})]
        seen = set()
        for machine, over in cases:
            with mock.patch.object(lane, "abi", lambda a=machine.get("abi", 11): a), \
                    mock.patch.object(lane, "kind", lambda k=machine.get("kind", "landlock"): k), \
                    mock.patch.object(context, "_macos", lambda m=machine.get("mac", False): m):
                rule, why = context.profile_refused(profile(self.sock, name="zz-name", **over))
            seen.add(rule)
            self.assertRegex(why, r"^[a-z\"'].* \([^()]+\)$", rule)
            self.assertNotIn("zz-name", why, rule)
        self.held()
        Path(os.environ["WB_COMMANDS"]).write_text(json.dumps({"paths": ["*"]}))
        rule, why = context.profile_refused(profile(self.sock, name="zz-name"))
        self.assertTrue(why.endswith(")") and "zz-name" not in why, why)
        self.assertEqual(seen | {rule}, set(context.PROFILE_RULES))

    def test_a_refusal_logs_nothing_and_a_refused_turn_one_normal_line_naming_the_rule(self):
        # the integrator's rule (2026-12-07): wb profiles, wb doctor and the API's list ask
        # profile_refusal often, so it logs nothing; profile_lane and profile_layer, asked for a
        # turn, say the normal line once a process for a task and a rule, never the sentence
        self.held(abi=6)
        for _ in range(3):
            context.profile_refusal(profile(self.sock))
        self.assertEqual([ln for ln in self.log() if " lane " in ln], [])
        for build in (context.profile_lane, context.profile_layer, context.profile_lane):
            with self.assertRaises(context.ProfileRefused):
                build(self.task, profile(self.sock))
        with self.assertRaises(context.ProfileRefused):
            context.profile_layer(self.task, profile(self.sock, name="CANARY told\nto the log"))
        lines = [ln for ln in self.log() if " lane " in ln]
        self.assertEqual(lines, ["N lane a profile's lane refused task=t-sbx profile=browse rule=old-landlock"])
        context._SAID.clear()
        with self.assertRaises(context.ProfileRefused):
            context.profile_layer(self.task, profile(self.sock, name="CANARY told\nto the log"))
        self.assertEqual(self.log()[-1], "N lane a profile's lane refused task=t-sbx profile=? rule=old-landlock")

    def test_a_lane_or_a_layer_asked_for_a_refused_profile_is_an_error_never_a_weaker_one(self):
        self.held()
        mail = profile(self.sock, name="mail", model="local")
        for build in (context.profile_lane, context.profile_layer, context.profile_wrap):
            with self.assertRaises(context.ProfileRefused) as e:
                build(self.task, mail)
            self.assertEqual(e.exception.rule, "local-net")


class ProfileLaneLists(ProfileCase):
    """context.profile_lane: what the EMPTY lane lists, on any machine."""

    def setUp(self):
        super().setUp()
        self.held()

    def lane_of(self, ports=(4567,), **over):
        return context.profile_lane(self.task, profile(self.sock, **over), ports)

    def test_the_empty_lane_reads_nothing_of_the_home_and_takes_no_grant(self):
        # PLAN 4.1, "Its lane": a task's lane reads the home's dotfiles and takes the user's
        # standing grants; this one takes none of commands.json and no tool root of the PATH
        granted, apps = self.home / "granted", self.home / "apps" / "bin"
        for d in (granted, apps, self.home / ".config", self.home / "bin"):
            d.mkdir(parents=True)
        (apps / "tool").write_text("#!/bin/sh\n")
        os.environ["PATH"] = f"{apps}{os.pathsep}{os.environ['PATH']}"
        Path(os.environ["WB_COMMANDS"]).write_text(json.dumps({"paths": [str(granted)], "ports": [8731]}))
        home, drawn = os.path.realpath(self.home), self.lane_of()
        self.assertIn(os.path.realpath(self.home / "apps"), context.tool_roots(set()))  # a task's lane reads it
        for key in ("reads", "writes", "unix"):
            self.assertEqual([p for p in drawn[key] if os.path.realpath(p).startswith(home)], [], key)
        self.assertNotIn(str(self.repo), " ".join(drawn["reads"] + drawn["writes"]))  # no repository
        self.assertEqual(drawn["ports"], [4567])            # commands.json's 8731 opened nothing

    def test_the_empty_lane_writes_its_own_opencode_home_and_no_other_place(self):
        # CI keeps the suite's state under /tmp, a temp root (red on #1859, 2026-12-07): move them apart
        away_from_the_state(self)
        drawn = self.lane_of()
        own = context.opencode_home(self.task)
        run = own / "tmp"     # its temp and runtime directory: inside, no wb-run-* of /tmp
        self.assertEqual(drawn["writes"], [str(own), "/dev/null"])
        for root in context.TEMP_ROOTS:
            self.assertFalse([p for p in drawn["writes"] + drawn["reads"] if p == root or p.startswith(root + "/")], root)
        self.assertFalse(os.path.lexists(context._runtime_path(self.task)))  # never made for it
        self.assertEqual(stat.S_IMODE(os.stat(run).st_mode), 0o700)
        # and OpenCode is pointed at nothing outside them: HOME and every XDG base are its own,
        # but its config directory, which it reads and never writes (the review of 2026-12-07:
        # a plugin the agent dropped there ran in the next turn's server)
        env = drawn["env"]
        self.assertEqual(env["HOME"], str(own))
        for name in ("XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "OPENCODE_DB"):
            self.assertTrue(env[name].startswith(f"{own}/"), name)
            self.assertTrue(os.path.isdir(env[name]) or name == "OPENCODE_DB", name)
        cfg = context.profile_config_dir(self.task)
        self.assertEqual((env["XDG_CONFIG_HOME"], env["OPENCODE_CONFIG_DIR"]), (str(cfg), str(cfg / "opencode")))
        self.assertEqual(os.listdir(cfg), ["opencode"])
        self.assertEqual(os.listdir(cfg / "opencode"), [])
        self.assertFalse([w for w in drawn["writes"] if str(cfg).startswith(w.rstrip("/") + "/") or w == str(cfg)])
        self.assertIn(str(context.rules_dir(self.task)), drawn["reads"])
        self.assertEqual({env[n] for n in ("TMPDIR", "TMP", "TEMP", "XDG_RUNTIME_DIR")}, {str(run)})
        # nor started in the user's repository, the conversation's origin: an empty directory of its own
        self.assertEqual(drawn["cwd"], str(own / "work"))
        self.assertEqual(os.listdir(drawn["cwd"]), [])

    def test_the_empty_lane_reads_the_shims_file_and_the_tasks_rules_and_not_the_package_beside_them(self):
        drawn = self.lane_of()
        self.assertIn(str(context.SHIM), drawn["reads"])
        self.assertIn(str(context.rules_dir(self.task)), drawn["reads"])
        self.assertNotIn(str(context.SHIM.parent), drawn["reads"])
        self.assertNotIn(str(context.PKG_ROOT), drawn["reads"])
        self.assertNotIn(str(self.task.dir), drawn["reads"])  # its spec and log are the runner's

    def test_the_one_socket_directory_is_the_profiles_and_the_resolver_sockets_are_dropped(self):
        # PLAN 4.1, "Its network": a task's lane keeps SYSTEM_SOCKETS (the log, resolved, userdb)
        drawn = self.lane_of()
        self.assertEqual(drawn["unix"], [str(self.s)])
        self.assertEqual([s for s in context.SYSTEM_SOCKETS if s in drawn["unix"] + drawn["reads"]], [])
        self.assertEqual(drawn["need_abi"], 9)

    def test_no_port_given_is_no_port_allowed_and_a_daemons_port_is_refused_not_opened(self):
        self.assertEqual(self.lane_of(ports=())["ports"], [])
        self.assertEqual(self.lane_of(ports=[11434, 11434, 4567])["ports"], [4567, 11434])
        for bad in ([8731], [9222, 4567], [0], [70000], ["80"]):
            with self.assertRaises(context.ProfileRefused, msg=bad):
                self.lane_of(ports=bad)
        # an Emacs's own port, the kernel's pick, as its registry entry says it (2026-12-06)
        door = Path(self.tmp.name) / "emacs-os-mcp" / "8731"
        door.mkdir(parents=True)
        (door / "main.json").write_text(json.dumps({"port": 41234}))
        with self.assertRaises(context.ProfileRefused) as e:
            self.lane_of(ports=[41234])
        self.assertIn("serve the model on another port", str(e.exception))

    def test_the_profiles_temp_directory_is_in_workbenchs_state_which_no_tasks_lane_reads(self):
        # the 3a review (2026-12-07): it was /tmp/wb-run-<uid>-<tag>, and every task's lane reads
        # and writes /tmp whole, so a coding agent read what the profile's OpenCode left there
        run = self.lane_of()["env"]["TMPDIR"]
        self.assertTrue(run.startswith(os.path.realpath(store.home()) + "/"), run)
        self.assertIn(os.path.realpath(store.home()), context.private_paths())
        coder = coder_task(self.repo)
        systmp = away_from_the_state(self)
        reads, writes = context.readable(coder), context.writable(coder)
        under = lambda p, roots: any(p == r or p.startswith(r.rstrip("/") + "/") for r in roots)  # noqa: E731
        self.assertTrue(under(str(systmp / "x"), writes))  # what a task's lane does with a temp root
        self.assertFalse(under(run, reads), run)
        self.assertFalse(under(run, writes), run)
        self.assertFalse(under(os.path.realpath(run), reads + writes), run)

    def test_opencodes_managed_config_is_split_out_of_the_system_the_empty_lane_reads(self):
        # nit of the 3a review (2026-12-07): OpenCode 2.4.1 reads /etc/opencode/opencode.json as
        # an administrator's config, before the layer. Here under a stand-in for /etc, where a
        # link among the split's entries stays out too (/etc/resolv.conf leads into /run)
        etc = Path(self.tmp.name) / "etc"
        (etc / "opencode").mkdir(parents=True)
        (etc / "ssl").mkdir()
        (etc / "hostname").write_text("x\n")
        (etc / "resolv.conf").symlink_to(Path(self.tmp.name) / "run-resolv.conf")
        with mock.patch.object(context, "PROFILE_SYSTEM", (str(etc),)), \
                mock.patch.object(context, "PROFILE_UNREAD", (str(etc / "opencode"),)):
            reads = self.lane_of()["reads"]
        self.assertIn(str(etc / "ssl"), reads)
        self.assertIn(str(etc / "hostname"), reads)
        for out in (etc, etc / "opencode", etc / "resolv.conf"):
            self.assertNotIn(str(out), reads)
        self.assertIn("/etc/opencode", context.PROFILE_UNREAD)

    def test_a_place_on_the_users_hidden_list_is_split_out_of_what_the_empty_lane_reads(self):
        # `wb hide` holds in every lane and no grant lifts it: here under a system root's stand-in
        root = Path(self.tmp.name) / "sysroot"
        (root / "private").mkdir(parents=True)
        (root / "lib").mkdir()
        Path(os.environ["WB_COMMANDS"]).write_text(json.dumps({"hidden": [str(root / "private")]}))
        with mock.patch.object(context, "PROFILE_SYSTEM", (str(root),)):
            reads = self.lane_of()["reads"]
        self.assertIn(str(root / "lib"), reads)
        self.assertNotIn(str(root), reads)
        self.assertNotIn(str(root / "private"), reads)

    def test_opencodes_own_installer_adds_its_binary_alone_and_an_npm_wrapper_its_package(self):
        # what the home gives the lane at most: the program a turn execs. Never the directory it
        # sits in (a ~/.local/bin's prefix is ~/.local, the user's data)
        own = self.home / ".opencode" / "bin" / "opencode"
        own.parent.mkdir(parents=True)
        own.write_bytes(b"\x7fELF stand-in")
        own.chmod(0o755)
        self.assertEqual(context._run_roots(str(own)), {os.path.realpath(own)})
        pkg = self.home / ".npm-global" / "lib" / "node_modules" / "opencode-ai"
        (pkg / "bin").mkdir(parents=True)
        (pkg / "bin" / "opencode").write_text("#!/bin/sh\nexec true\n")
        (pkg / "bin" / "opencode").chmod(0o755)
        link = self.home / ".local" / "bin" / "opencode"
        link.parent.mkdir(parents=True)
        link.symlink_to(pkg / "bin" / "opencode")
        roots = context._run_roots(str(link))
        self.assertIn(os.path.realpath(pkg), roots)
        self.assertEqual([r for r in roots if r.startswith(os.path.realpath(self.home / ".local"))], [])
        os.environ["WB_OPENCODE_BIN"] = str(own)
        reads = self.lane_of()["reads"]
        self.assertEqual([p for p in reads if p.startswith(os.path.realpath(self.home))], [os.path.realpath(own)])

    def test_the_lane_as_built_is_a_verbose_line_of_counts_ports_and_the_sockets_directory(self):
        self.lane_of()
        self.assertEqual([ln for ln in self.log() if "lane drawn" in ln], [])  # normal: nothing
        console.set_level("verbose", by="test")
        context._SAID.clear()
        drawn = self.lane_of(ports=[4567, 11434])
        self.lane_of(ports=[4567, 11434])                  # the same lane again: said once
        line, = [ln for ln in self.log() if "a profile's lane drawn" in ln]
        self.assertTrue(line.startswith("V lane a profile's lane drawn task=t-sbx profile=browse "), line)
        self.assertIn(f"readable={len(drawn['reads'])} writable=2 sockets=1 ", line)
        self.assertIn(f"socket_dir={console.where(self.s)} ", line)
        self.assertIn('only_ports="4567, 11434"', line)
        self.assertNotIn(str(self.home), line)

    def test_the_wrapped_command_asks_lane_py_for_all_of_it_or_nothing(self):
        wrap, drawn = context.profile_wrap(self.task, profile(self.sock), [4567])
        argv = wrap(["opencode", "run"])
        head = argv[:argv.index("--")]
        self.assertEqual(argv[argv.index("--") + 1:], ["opencode", "run"])
        for flags in (["--only-ports"], ["--only-port", "4567"], ["--need-abi", "9"], ["--no-list"],
                      ["--reads"], ["--unix", str(self.s)]):
            self.assertIn(" ".join(flags), " ".join(head), flags)
        self.assertNotIn("--deny-port", head)
        self.assertEqual([head[i + 1] for i, a in enumerate(head) if a == "--unix"], [str(self.s)])
        self.assertEqual([head[i + 1] for i, a in enumerate(head) if a == "--write"], drawn["writes"])

    def test_the_turns_one_port_is_its_keyholes_and_never_the_model_servers_own(self):
        # runner.profile_ports: the agent's OpenCode talks to the turn's keyhole alone, and the
        # provider's own port (443, on every host) stays refused (the 3a review, 2026-12-07). A
        # local model's server too gets a keyless keyhole in front of it: its own port opened
        # its whole API to the agent, /api/pull, /api/push and /api/delete (the review of
        # 2026-12-07), so without a keyhole no port at all
        model = lambda url: types.SimpleNamespace(base_url=url)  # noqa: E731
        with mock.patch.dict(runner.CURRENT, {}, clear=True):
            self.assertEqual(runner.profile_ports(self.task), [])   # neither known: no port at all
            for url in ("http://127.0.0.1:11434/v1", "http://localhost:8080", "http://[::1]:9000/v1",
                        "https://api.example.com/v1", "not a url", None):
                runner.CURRENT["model"] = model(url)
                self.assertEqual(runner.profile_ports(self.task), [], url)
            runner.CURRENT["model"] = model("https://api.example.com/v1")
            runner.CURRENT["keyhole"] = types.SimpleNamespace(task=self.task, port=40123)
            self.assertEqual(runner.profile_ports(self.task), [40123])
            runner.CURRENT["keyhole"] = types.SimpleNamespace(task=store.Task("t-other"), port=40124)
            self.assertEqual(runner.profile_ports(self.task), [])  # another task's keyhole

    def test_a_socket_directory_not_there_or_not_its_own_when_the_lane_is_drawn_refuses_the_turn(self):
        # profile_refusal passes a profile not started yet (ready() then says so); the lane,
        # drawn for a turn, needs the directory there and the socket's own
        gone = Path(self.tmp.name) / "gone" / "s" / "mcp.sock"
        self.assertIsNone(context.profile_refusal(profile(gone)))
        with self.assertRaises(context.ProfileRefused) as e:
            self.lane_of(socket=gone)
        self.assertEqual(e.exception.rule, "socket")
        self.assertIn("does not exist (start the profile, then try again)", str(e.exception))
        with socket.socket(socket.AF_UNIX) as other:
            other.bind(str(self.s / "other.sock"))
            with self.assertRaises(context.ProfileRefused) as e:
                self.lane_of()
        self.assertIn("holds another socket", str(e.exception))


class ProfileLayer(ProfileCase):
    """context.profile_layer: every tool denied, the one server's allowed, nothing of the user's."""

    def setUp(self):
        super().setUp()
        self.held()
        self.p = profile(self.sock, name="mail", server="emacs-mail")
        self.layer = lambda: context.profile_layer(self.task, self.p)

    def test_every_tool_is_denied_by_a_rule_nothing_escapes_and_only_the_servers_are_allowed_after_it(self):
        # OpenCode takes the last rule that matches, and a call no rule matches is asked, which
        # --auto allows: so the first rule matches everything, and only the server's tools and
        # doom_loop are allowed after it (context.report_rules' order for `tools none`, #1278)
        rules = self.layer()["permissions"]
        self.assertEqual(rules[:3], [{"action": "*", "resource": "*", "effect": "deny"},
                                     {"action": "emacs-mail_*", "resource": "*", "effect": "allow"},
                                     {"action": "doom_loop", "resource": "*", "effect": "allow"}])
        self.assertEqual([r for r in rules[1:] if r["effect"] == "allow"], rules[1:3])
        for tool in ("shell", "read", "edit", "write", "glob", "grep", "webfetch", "websearch", "subagent",
                     "task", "skill", "question", "external_directory", "workbench_ask_reviewer",
                     "emacs-browse_eval", "github_create_issue", "anything-new"):
            self.assertEqual(verdict(rules, tool), "deny", tool)
        for tool in ("emacs-mail_eval", "emacs-mail_run_command", "doom_loop"):
            self.assertEqual(verdict(rules, tool), "allow", tool)

    def test_execute_and_the_opencode_tools_stay_denied_after_the_servers_allow(self):
        # denying `execute` makes the opencode_* tools direct ones (CLAUDE.md, *OpenCode quirks*):
        # each is denied again AFTER the allow, so no server's name could ever lift one
        rules = self.layer()["permissions"]
        allow = rules.index({"action": "emacs-mail_*", "resource": "*", "effect": "allow"})
        for tool in context.DENIED_TOOLS:
            self.assertGreater(rules.index({"action": tool, "resource": "*", "effect": "deny"}), allow, tool)
        for tool in ("execute", "opencode_worktree_remove", "opencode_session_fork"):
            self.assertEqual(verdict(rules, tool), "deny", tool)
        widened = [dict(r, action="opencode_*") if r["effect"] == "allow" and r["action"] != "doom_loop"
                   else r for r in rules]                    # were a profile's server so named
        self.assertEqual(verdict(widened, "opencode_worktree_remove"), "deny")

    def test_opencodes_own_underscored_tools_stay_denied_whatever_the_server_is_named(self):
        # nit of the 3a review (2026-12-07): OpenCode 2.4.1 has apply_patch (it writes files) and
        # structured_output, and a server named `apply` had `apply_*` allowed. Such names are
        # refused (ProfileRefusals), and each tool is denied again after the allow besides
        rules = self.layer()["permissions"]
        for name in ("apply", "structured", "external", "experimental"):
            widened = [dict(r, action=f"{name}_*") if r["action"] == "emacs-mail_*" else r for r in rules]
            for tool in context.OPENCODE_UNDERSCORED:
                if tool.startswith(name + "_"):
                    self.assertEqual(verdict(widened, tool), "deny", tool)
        self.assertEqual(verdict(rules, "doom_loop"), "allow")    # --auto's guard, by name

    def test_the_one_server_is_a_local_command_the_lanes_python_isolated_the_shim_and_the_socket(self):
        entry = self.layer()["mcp"]["servers"]["emacs-mail"]
        self.assertEqual(entry["type"], "local")
        # -I -S: no PYTHONPATH, no user site and no site machinery, no .pth file run (the shim's
        # review, 2026-12-07)
        self.assertEqual(entry["command"], [sys.executable, "-I", "-S", str(context.SHIM), str(self.sock)])
        self.assertTrue(entry["enabled"])
        self.assertIs(entry["codemode"], False)
        self.assertGreater(entry["timeout"]["execution"], 55_000)  # emacs-os-mcp holds a call 55 s
        for key in ("environment", "headers", "url", "oauth"):     # no token anywhere
            self.assertNotIn(key, entry)

    def test_every_server_of_the_users_is_stubbed_off_and_commands_jsons_list_is_ignored(self):
        # a task gets the servers commands.json names (#1202); a profile never. And a server of
        # the user's that bears the profile's server's name is replaced, not merged
        Path(os.environ["WB_OPENCODE_CONFIG"]).write_text(json.dumps({**tw.OPENCODE_CONFIG, "mcp": {
            "legacy": {"type": "local", "command": ["legacy-mcp"]},           # the 1.x shape
            "servers": {"docs": {"type": "local", "command": ["docs-mcp"]},
                        "github": {"type": "remote", "url": "https://mcp.example/", "headers": {"Authorization": "CANARY"}},
                        "workbench": {"type": "local", "command": ["theirs"]},
                        "emacs-mail": {"type": "remote", "url": "http://127.0.0.1:8731/mcp"}}}}))
        Path(os.environ["WB_COMMANDS"]).write_text(json.dumps({"mcp": ["docs"]}))
        (self.task.dir / "task.json").write_text(json.dumps({**self.task.spec, "mcp": ["docs"]}))
        self.assertIn("docs", context.task_mcp(store.Task("t-sbx")))  # a task's layer would run it
        servers = context.profile_layer(store.Task("t-sbx"), self.p)["mcp"]["servers"]
        off = {"type": "local", "command": ["false"], "enabled": False}
        self.assertEqual({n: servers[n] for n in ("docs", "github", "legacy", "workbench")},
                         dict.fromkeys(("docs", "github", "legacy", "workbench"), off))
        self.assertEqual(servers["emacs-mail"], context.profile_server(self.p))
        self.assertEqual(len(servers), 5)
        self.assertNotIn("CANARY", json.dumps(servers))

    def test_no_instruction_file_no_skill_no_ask_server_and_no_model_is_in_the_layer(self):
        # a task's layer hands the project's CLAUDE.md, the user's AGENTS.md, the handbook and
        # the skills Claude picked; a sandboxed conversation's agent is told what its Emacs is
        # for by that Emacs's own server and by nothing else (PLAN 4.1, 4.2)
        agents = Path(os.environ["WB_AGENTS_MD"])
        agents.parent.mkdir(parents=True, exist_ok=True)
        agents.write_text("CANARY-USER-AGENTS-MD\n")
        tw.write_skill(Path(os.environ["WB_SKILLS"]) / "handed", "handed", "Use when CANARY-HANDED.")
        self.task.set_status(skills=["handed"])
        (self.repo / "AGENTS.md").write_text("CANARY-PROJECT\n")
        task = store.Task("t-sbx")
        # what a task's layer would hand its agent is all there to be handed
        self.assertIn("CANARY-USER-AGENTS-MD", context.user_agents_md().read_text())
        self.assertIn("handed", context.skills.available())
        layer = context.profile_layer(task, self.p)
        self.assertEqual((layer["instructions"], layer["skills"]), ([], []))
        self.assertEqual(sorted(layer["mcp"]["servers"]), ["emacs-mail"])  # no `workbench` server
        self.assertEqual(sorted(layer), ["agents", "autoupdate", "instructions", "mcp", "permissions",
                                         "plugins", "share", "skills"])
        self.assertEqual(layer["agents"], context.AGENT_OFF)   # a user's own wb-code agent removed
        self.assertEqual(layer["plugins"], [context.PLUGIN_OFF])
        text = json.dumps(layer)
        for word in ("model", "provider", "mimo", "CANARY", str(self.home), str(self.repo)):
            self.assertNotIn(word, text, word)

    def test_the_layer_as_built_is_a_verbose_line_of_counts_and_no_servers_name(self):
        console.set_level("verbose", by="test")
        self.layer()
        line, = [ln for ln in self.log() if "a profile's layer built" in ln]
        self.assertEqual(line, "V lane a profile's layer built task=t-sbx profile=mail "
                               f"rules={len(self.layer()['permissions'])} servers=1 stubbed=0 instructions=0 skills=0")
        self.assertEqual(len(self.layer()["permissions"]), 3 + len(context.DENIED_TOOLS) + 3)


class LaneHeldOrNotRun(unittest.TestCase):
    """lane.py itself fails closed: an allow-only port set, a floor or closed listings it cannot
    hold stop the command, where a task's refused ports were dropped in silence below ABI 4."""

    def run_main(self, abi, *flags, kind=None):
        """lane.py's main in a child whose kernel says Landlock ``abi``: (exit, its output)."""
        script = ("import sys; sys.path.insert(0, sys.argv[1]); from workbench import lane\n"
                  f"lane.abi = lambda: {abi}\n"
                  + (f"lane.kind = lambda: {kind!r}\n" if kind else "")
                  + "lane.main(sys.argv[2:])\n")
        out = subprocess.run([sys.executable, "-c", script, str(tw.ROOT), *flags, "--",
                              sys.executable, "-c", "print('RAN-UNHELD')"],
                             capture_output=True, text=True, timeout=60)
        return out.returncode, out.stdout + out.stderr

    def test_an_allow_only_port_set_below_abi_4_stops_the_command_instead_of_dropping_the_rule(self):
        for abi in (0, 1, 3):
            code, out = self.run_main(abi, "--write", "/dev/null", "--only-ports", "--only-port", "11434")
            self.assertEqual(code, 126, out)
            self.assertIn(lane.REFUSED, out)
            self.assertIn("needs Landlock ABI 4", out)
            self.assertNotIn("RAN-UNHELD", out)

    def test_a_lane_below_its_floor_stops_the_command(self):
        code, out = self.run_main(8, "--write", "/dev/null", "--need-abi", "9")
        self.assertEqual(code, 126, out)
        self.assertIn("this lane needs Landlock ABI 9, this kernel has ABI 8", out)
        self.assertNotIn("RAN-UNHELD", out)

    def test_seatbelt_draws_none_of_them_without_a_read_lane_and_a_port_set_nor_a_floor_past_its_own(self):
        # on macOS any of the three is a sandboxed conversation's lane, drawn SEALED (Phase 3m,
        # 2026-12-07): an allow list, which needs its reads and its ports said whole; never a
        # task's profile, which has no network rule, in its place
        for flags in (["--only-ports"], ["--need-abi", "9"], ["--reads", "--no-list"],
                      ["--reads", "--only-ports", "--need-abi", "10"]):
            code, out = self.run_main(0, "--write", "/dev/null", *flags, kind="seatbelt")
            self.assertEqual(code, 126, (flags, out))
            self.assertIn(lane.REFUSED, out)   # lane.py's own refusal, before sandbox-exec is tried
            self.assertNotIn("RAN-UNHELD", out)
        self.assertIn("needs Landlock ABI 10, which a Seatbelt profile doesn't stand for", out)

    def sandbox_exec(self, refuse: bool = False) -> tuple[Path, Path]:
        """A stand-in for /usr/bin/sandbox-exec: logs its argv, runs what follows `--`, and takes
        the profile on its first try (/usr/bin/true) unless ``refuse``. (its path, its log)"""
        tmp = Path(tempfile.mkdtemp(prefix="sbx"))
        self.addCleanup(shutil.rmtree, tmp, True)
        log, fake = tmp / "argv.jsonl", tmp / "sandbox-exec"
        fake.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                        f"open({str(log)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
                        "if '--' in sys.argv:\n    a = sys.argv[sys.argv.index('--') + 1:]\n    os.execv(a[0], a)\n"
                        + ("sys.stderr.write('sandbox-exec: unbound operation\\n'); sys.exit(65)\n" if refuse else ""))
        fake.chmod(0o755)
        return fake, log

    def run_sealed(self, fake: Path, *flags):
        script = ("import sys; sys.path.insert(0, sys.argv[1]); from workbench import lane\n"
                  f"lane.abi = lambda: 0\nlane.kind = lambda: 'seatbelt'\nlane.SANDBOX_EXEC = {str(fake)!r}\n"
                  "lane.main(sys.argv[2:])\n")
        out = subprocess.run([sys.executable, "-c", script, str(tw.ROOT), *flags, "--",
                              sys.executable, "-c", "print('RAN-SEALED')"],
                             capture_output=True, text=True, timeout=60)
        return out.returncode, out.stdout + out.stderr

    def test_a_sandboxed_conversations_lane_on_seatbelt_runs_under_the_sealed_profile_and_no_other(self):
        fake, log = self.sandbox_exec()
        flags = ["--no-list", "--only-ports", "--only-port", "4567", "--need-abi", "9", "--write", "/w",
                 "--reads", "--read", "/r", "--unix", "/s", "--hide", "/h", "--deny-port", "22"]
        code, out = self.run_sealed(fake, *flags)
        self.assertEqual((code, out.strip()), (0, "RAN-SEALED"))
        tried, ran = [json.loads(ln) for ln in log.read_text().splitlines()]
        text, params = lane.sealed(["/w"], ["/r"], ["/s"], [4567])
        self.assertEqual(tried, ["-p", text, *params, "/usr/bin/true"])   # the profile tried first
        self.assertEqual(ran[:ran.index("--")], ["-p", text, *params])
        self.assertEqual(ran[ran.index("--") + 1:], [sys.executable, "-c", "print('RAN-SEALED')"])

    def test_a_sealed_profile_sandbox_exec_refuses_stops_the_command_with_lane_pys_refusal(self):
        fake, log = self.sandbox_exec(refuse=True)
        code, out = self.run_sealed(fake, "--only-ports", "--write", "/w", "--reads", "--read", "/r")
        self.assertEqual(code, 126, out)
        self.assertIn(f"{lane.REFUSED} (macOS's sandbox-exec refused the sealed profile: "
                      "exit 65: sandbox-exec: unbound operation)", out)
        self.assertNotIn("RAN-SEALED", out)
        self.assertEqual(len(log.read_text().splitlines()), 1)              # tried, never run

    def test_a_refused_trial_says_how_it_ended_and_its_own_first_words_on_one_line(self):
        # the sealed profile's first trial on a Mac said only "exit -6" (run 47925040773, 2026-12-07)
        self.assertEqual(lane.trial_said(-6, "", ""), "killed by SIGABRT")
        self.assertEqual(lane.trial_said(65, "out\n", "sandbox-exec: line 7:\n  unbound\n\n"),
                         "exit 65: sandbox-exec: line 7: | unbound | out")
        self.assertEqual(lane.trial_said(-250, "", "x"), "exit -250: x")
        long = lane.trial_said(1, "", "y" * 1000)
        self.assertEqual(long, "exit 1: " + "y" * lane.TRIAL_SAID)

    def test_restrict_raises_before_it_restricts_anything(self):
        for abi, kw in ((3, {"only_ports": [80]}), (0, {"only_ports": []}), (8, {"need_abi": 9})):
            with mock.patch.object(lane, "abi", lambda abi=abi: abi), \
                    mock.patch.object(lane, "_libc", side_effect=AssertionError("restricted")):
                with self.assertRaises(lane.Unheld) as e:
                    lane.restrict(["/dev/null"], **kw)
            self.assertEqual(e.exception.errno, errno.EOPNOTSUPP)

    def test_a_lane_that_must_be_held_is_never_the_command_unwrapped(self):
        self.assertEqual(lane.wrap(None, ["opencode"]), ["opencode"])  # a task's lane, turned off
        for kw in ({"only_ports": []}, {"only_ports": [80]}, {"need_abi": 9}, {"no_list": True}):
            with self.assertRaises(ValueError, msg=kw):
                lane.wrap(None, ["opencode"], **kw)

    def test_an_allow_only_set_is_one_kernel_rule_a_port_where_a_refused_list_takes_65_thousand(self):
        # #1197's rule set the other way round: Landlock lists the ports allowed, so a lane that
        # connects to two ports is two rules, and an empty set none at all
        class Libc:
            def __init__(self):
                self.rules = []

            def syscall(self, nr, fd, kind, rule, flags):
                self.rules.append((nr, kind, lane.struct.unpack("=QQ", rule.raw)))
                return 0
        libc = Libc()
        lane._only_ports(libc, 7, {11434, 40123})
        self.assertEqual(libc.rules, [(lane.ADD_RULE, lane.RULE_NET_PORT, (lane.CONNECT_TCP, 11434)),
                                      (lane.ADD_RULE, lane.RULE_NET_PORT, (lane.CONNECT_TCP, 40123))])
        argv = lane.wrap(["/x"], ["opencode"], only_ports=[40123, 11434, 11434], need_abi=9, no_list=True)
        self.assertEqual(argv[3:argv.index("--write")], ["--no-list", "--only-ports", "--only-port", "11434",
                                                        "--only-port", "40123", "--need-abi", "9"])
        self.assertEqual(lane.wrap(["/x"], ["opencode"], only_ports=[])[3:5], ["--only-ports", "--write"])


@unittest.skipUnless(lane.abi() >= context.PROFILE_ABI, "needs Landlock ABI 9: the profile's lane is refused below it")
class ProfileLaneKernel(ProfileCase):
    """The EMPTY lane asked of the kernel: a process wrapped as a turn's OpenCode would be, over
    a home full of canaries, with real sockets and listeners. One run of PROBE answers every test."""

    def listener(self, family, host, port=0):
        srv = socket.socket(family)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((host, port))
        srv.listen()
        self.addCleanup(srv.close)
        return srv

    def unix_listener(self, path):
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(str(path))
        srv.listen()
        self.addCleanup(srv.close)
        return srv

    def probe(self):
        """Fill the home, draw the lane for one allowed port and ask PROBE everything."""
        tmp, home = Path(self.tmp.name), self.home
        canaries = {  # what a task's lane reads, hides or grants; none of it is this lane's
            "dotfile": home / ".gitconfig", "config": home / ".config" / "x",
            "data": home / ".local" / "share" / "x", "secret": home / ".ssh" / "id_ed25519",
            "emacs": home / ".emacs.d" / "init.el", "emacs kept tree": home / ".emacs.d" / "elpa" / "pkg.el",
            "hidden list": home / "private" / "notes", "home bin": home / "bin" / "tool",
            "PATH tool": home / "apps" / "bin" / "tool", "granted path": home / "granted" / "file",
            "plain file": home / "notes.txt", "repository": self.repo / "README.md",
            "opencode config": home / ".config" / "opencode" / "opencode.json",
            "opencode skill": home / ".config" / "opencode" / "skills" / "s" / "SKILL.md",
            "task spec": self.task.dir / "task.json",
            "state": store.home() / "notify.jsonl",
            "package": context.SHIM.parent / "cli.py"}
        for p in canaries.values():
            p.parent.mkdir(parents=True, exist_ok=True)
            if not p.exists():
                p.write_text("CANARY\n")
        os.environ["PATH"] = f"{home / 'apps' / 'bin'}{os.pathsep}{os.environ['PATH']}"
        other = self.listener(socket.AF_INET, "127.0.0.1")       # a fresh listener: not allowed
        Path(os.environ["WB_COMMANDS"]).write_text(json.dumps({
            "paths": [str(home / "granted")], "hidden": [str(home / "private")],
            "ports": [other.getsockname()[1]]}))
        model = self.listener(socket.AF_INET, "127.0.0.1")       # the model server's stand-in
        port = model.getsockname()[1]
        try:
            self.listener(socket.AF_INET6, "::1", port)
            v6 = ["::1"]
        except OSError:  # a runner with no IPv6 loopback
            v6 = []
        # the refused ports: fresh listeners of the test's own (one even granted by
        # commands.json), never a live daemon's fixed port such as 8731 or 8090
        refused = [other, self.listener(socket.AF_INET, "127.0.0.1")]
        self.unix_listener(self.sock)
        outside = tmp / "other"
        outside.mkdir()
        self.unix_listener(outside / "bus.sock")                  # another socket of the user's
        wrap, drawn = context.profile_wrap(self.task, profile(self.sock), [port])
        # what the sandboxed Emacs can plant in s/ once the lane is drawn (a directory holding
        # them is refused when the lane is drawn: profile_socket_dir_refusal)
        (self.s / "link.sock").symlink_to(outside / "bus.sock")   # R9: a link planted in s/
        (self.s / "dirlink").symlink_to(outside)
        os.link(outside / "bus.sock", self.s / "hard.sock")
        own, run = Path(drawn["writes"][0]), Path(drawn["env"]["TMPDIR"])
        layer = context.rules_dir(self.task) / "opencode.json"
        layer.write_text("{}")
        host_tmp = [Path(d) / f"wb-profile-lane-{secrets.token_hex(6)}" for d in
                    dict.fromkeys(("/tmp", "/var/tmp", tempfile.gettempdir())) if os.path.isdir(d)]
        for p in host_tmp:
            self.addCleanup(p.unlink, missing_ok=True)
        self.system_sockets = [s for s in context.SYSTEM_SOCKETS if os.path.exists(s)]
        ask = {"read": [*map(str, canaries.values()), str(layer), str(context.SHIM), "/etc/hostname",
                        f"/proc/{os.getpid()}/environ"],
               "list": [str(home), str(home / ".config"), str(self.repo), str(own), "/usr"],
               "write": [*map(str, host_tmp), str(home / "new"), str(self.s / "new"), str(layer.parent / "new"),
                         str(own / "new"), str(run / "new")],
               "unix": [str(self.sock), str(self.s / "link.sock"), str(self.s / "dirlink" / "bus.sock"),
                        str(self.s / "hard.sock"), str(outside / "bus.sock"), *self.system_sockets],
               "tcp": [[h, p] for h in ("127.0.0.1", *v6) for p in (port, *(r.getsockname()[1] for r in refused))],
               "opath": [[str(self.sock), False], [str(self.s / "link.sock"), False],
                         [str(self.s / "link.sock"), True], [str(outside / "bus.sock"), False]],
               "make": [list(a) for a in MAKE],
               "python": sys.executable, "shim": str(context.SHIM), "socket": str(self.sock)}
        cmd = wrap([sys.executable, "-c", PROBE, json.dumps(ask)])
        if self.NETNS:  # the turn's way where the namespace holds: netns.py around lane.py, the model bridged
            self.assertTrue(drawn["net"])
            os.makedirs(drawn["net"], mode=0o700, exist_ok=True)
            bridges = netns.Bridges(drawn["net"])
            self.addCleanup(bridges.close)
            bridges.model(port, "127.0.0.1")
            cmd = netns.wrap(drawn["net"], [port], netns.serve_port([port]), cmd)
        out = subprocess.run(cmd, cwd=drawn["cwd"], env={"PATH": os.defpath, **drawn["env"]},
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        got = json.loads(out.stdout)
        got.update(canaries={k: str(v) for k, v in canaries.items()}, port=port,
                   refused=[r.getsockname()[1] for r in refused],
                   v6=v6, own=str(own), run=str(run), layer=str(layer), host_tmp=[str(p) for p in host_tmp],
                   outside=str(outside))
        return got

    def test_nothing_of_the_home_the_repository_or_workbenchs_state_is_read_in_the_empty_lane(self):
        # PLAN 4.1 (2026-12-07): "browse holds nothing of yours" rests on the kernel. A task's lane
        # reads the first three; this one reads no dotfile, no Emacs tree (kept or not), no place
        # of the hidden list, no granted path, no tool of the PATH, no file of the repository
        got = self.probe()
        for what, path in got["canaries"].items():
            self.assertEqual(got["read"][path], "refused", what)
        # and what it runs on stays readable: its layer, the shim, the system
        for path in (got["layer"], str(context.SHIM), "/etc/hostname"):
            self.assertEqual(got["read"][path], "read", path)
        # another process's environment is no file of the lane's (Landlock's ptrace rule)
        self.assertEqual(got["read"][f"/proc/{os.getpid()}/environ"], "refused")

    def test_not_even_a_files_name_is_listed_outside_what_the_empty_lane_reads(self):
        got = self.probe()
        for d in (str(self.home), str(self.home / ".config"), str(self.repo)):
            self.assertEqual(got["list"][d], "refused", d)
        self.assertEqual((got["list"][got["own"]], got["list"]["/usr"]), ("listed", "listed"))

    def test_the_hosts_tmp_is_not_written_only_the_lanes_own_home_and_temp_directory(self):
        got = self.probe()
        for p in (*got["host_tmp"], str(self.home / "new"), str(self.s / "new"),
                  str(Path(got["layer"]).parent / "new")):
            self.assertEqual(got["write"][p], "refused", p)
            self.assertFalse(os.path.lexists(p), p)
        self.assertTrue(got["run"].startswith(got["own"] + "/"), got["run"])
        for p in (os.path.join(got["own"], "new"), os.path.join(got["run"], "new")):
            self.assertEqual(got["write"][p], "wrote", p)

    def test_the_profiles_socket_connects_and_a_symlink_planted_beside_it_to_another_socket_is_refused(self):
        # R9 (the question PLAN 4.1 left open, run 2026-12-07 on Linux 7.3, Landlock ABI 11): the
        # sandboxed Emacs writes s/, so it can plant `link.sock -> <another socket of the user's>`.
        # Landlock's rule attaches to the file that is reached: the link's target lies outside the
        # granted directory and the connect is refused, by a link to the socket or to its directory
        got = self.probe()
        self.assertEqual(got["unix"][str(self.sock)], "connected")
        self.assertEqual(got["unix"][str(self.s / "link.sock")], "refused")
        self.assertEqual(got["unix"][str(self.s / "dirlink" / "bus.sock")], "refused")
        self.assertEqual(got["unix"][os.path.join(got["outside"], "bus.sock")], "refused")

    def test_a_hard_link_in_the_socket_directory_is_the_kernels_to_allow_and_no_sandbox_can_plant_one(self):
        # R9's other half, said as the kernel answers it and not as the plan hoped: a HARD link
        # is a second name of the same socket, and that name lies in the granted directory, so
        # Landlock allows the connect. What keeps it from being a way out is the mount, not the
        # lane: link(2) never crosses a mount point, and the launcher's sandbox sees s/ as a
        # mount of its own, so from inside it only a file already in s/ can be linked there
        # (run 2026-12-07 with bwrap: "Invalid cross-device link"). Only a process of the user's
        # outside every sandbox can plant one, and that process needs no link.
        got = self.probe()
        self.assertEqual(got["unix"][str(self.s / "hard.sock")], "connected")

    def test_the_resolver_and_log_sockets_a_tasks_lane_keeps_are_refused(self):
        got = self.probe()
        if not self.system_sockets:
            self.skipTest("none of context.SYSTEM_SOCKETS is on this machine")
        for s in self.system_sockets:
            self.assertEqual(got["unix"][s], "refused", s)

    def test_tcp_connects_to_the_allowed_port_and_to_no_other_on_either_loopback(self):
        # the allow-only set: the model server's port; two listeners of the test's own, one of
        # them granted by commands.json, are refused by the kernel before any packet (EACCES,
        # never the network's "connection refused")
        got = self.probe()
        for host in ("127.0.0.1", *got["v6"]):
            self.assertEqual(got["tcp"][f"{host} {got['port']}"], "connected", host)
            for port in got["refused"]:
                self.assertEqual(got["tcp"][f"{host} {port}"], "refused", (host, port))

    def test_no_socket_but_a_tcp_stream_leaves_the_lane_and_no_family_but_unix_inet_and_netlink(self):
        # the 3a review (2026-12-07): from this lane with no port allowed an SCTP INIT and an
        # ICMP echo left the machine, beside UDP and DNS over it. lane.py's strict filter, for
        # an allow-only lane alone: on IPv4 and IPv6 a TCP stream or nothing
        made = self.probe()["make"]
        want = {(2, 1, 0): "made", (2, 1, 6): "made", (10, 1, 0): "made", (2, 1 | LINUX_FLAGS, 0):
                "made", (1, 1, 0): "made", (1, 2, 0): "made", (16, 3, 0): "made",
                (2, 2, 0): "EACCES", (10, 2, 0): "EACCES", (2, 2, 1): "EACCES", (10, 2, 58): "EACCES",
                (2, 3, 1): "EACCES", (2, 5, 132): "EACCES", (2, 1, 132): "EPROTONOSUPPORT",
                (2, 1, 262): "EPROTONOSUPPORT", (2, 1, 256): "EPROTONOSUPPORT", (17, 3, 0): "EAFNOSUPPORT",
                (40, 1, 0): "EAFNOSUPPORT", (43, 1, 0): "EAFNOSUPPORT",
                # netlink's route family alone (the review of 2026-12-07: netfilter's and xfrm's
                # reach the kernel's firewall and IPsec code, root's in a namespace of the agent's)
                (16, 3, 12): "EPROTONOSUPPORT", (16, 3, 6): "EPROTONOSUPPORT", (16, 2, 9): "EPROTONOSUPPORT"}
        self.assertEqual({k: made[str(k)] for k in want}, want)

    def test_no_namespace_of_its_own_is_made_in_the_lane_and_threads_and_forks_still_are(self):
        # the review of 2026-12-07: in the lane unshare(CLONE_NEWUSER) succeeded, root of a user
        # namespace and a network namespace of the agent's own, with netfilter's netlink beside it.
        # lane.py's strict filter: unshare and setns EPERM, clone with a CLONE_NEW* flag EPERM,
        # clone3 ENOSYS (libc falls back to clone)
        ns = self.probe()["ns"]
        want = {"setns": "EPERM", "clone3": "ENOSYS", "clone newuser": "EPERM", "thread": "ok", "fork": "ok",
                "unshare files": "EPERM", "unshare user": "EPERM"}
        self.assertEqual(ns, want)

    def test_the_shims_o_path_descriptor_connects_to_its_socket_and_a_planted_link_reaches_nothing(self):
        # the shim's review (2026-12-07): it opens its socket O_PATH|O_NOFOLLOW and connects by
        # /proc/self/fd/N, so a link swapped in between its checks and its connect can't take it
        # elsewhere. In the lane: its socket connects that way; a link planted at s/ opened so is
        # the link itself, no socket; followed, or an outside socket opened directly, Landlock
        # refuses the connect by the socket's own path, /proc's route or not
        got = self.probe()
        o, link = got["opath"], str(self.s / "link.sock")
        self.assertEqual(o[f"{self.sock} nofollow"], "connected")
        self.assertEqual(o[f"{link} nofollow"], "no socket")
        self.assertEqual(o[f"{link} follow"], "refused")
        self.assertEqual(o[f"{os.path.join(got['outside'], 'bus.sock')} nofollow"], "refused")

    def test_the_lanes_own_process_runs_the_shim_as_a_file_with_python_isolated(self):
        self.assertEqual(self.probe()["shim"], "shim ran, connected")

    def test_the_machines_own_name_still_resolves_from_etc_hosts_with_no_resolver_at_all(self):
        # a model server at http://localhost:11434 needs no resolver: /etc/hosts is the system's
        self.assertIn("127.0.0.1", self.probe()["localhost"])

    def test_an_ordinary_tasks_lane_cannot_read_or_plant_in_the_profiles_temp_directory(self):
        # the 3a review (2026-12-07): the profile's TMPDIR was a wb-run-* of /tmp, which every
        # task's lane reads and writes whole. Now it is in workbench's state, which none reads
        wrap, drawn = context.profile_wrap(self.task, profile(self.sock))
        tmpdir = Path(drawn["env"]["TMPDIR"])
        (tmpdir / "left.txt").write_text("CANARY\n")
        coder = coder_task(self.repo)
        away_from_the_state(self)
        script = ("import sys\nfor p in sys.argv[1:3]:\n    try:\n        open(p).read(); print('read')\n"
                  "    except OSError as e:\n        print(type(e).__name__)\n"
                  "try:\n    open(sys.argv[3], 'x').write('x'); print('wrote')\nexcept OSError as e:\n"
                  "    print(type(e).__name__)\n")
        out = subprocess.run(context.lane_wrap(coder)([sys.executable, "-c", script, str(tmpdir / "left.txt"),
                                                       "/etc/hostname", str(tmpdir / "planted")]),
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.stdout.split(), ["PermissionError", "read", "PermissionError"], out.stderr[-2000:])
        self.assertFalse((tmpdir / "planted").exists())

    def test_with_no_port_given_no_tcp_connect_leaves_the_lane_at_all(self):
        model = self.listener(socket.AF_INET, "127.0.0.1")
        self.unix_listener(self.sock)
        wrap, drawn = context.profile_wrap(self.task, profile(self.sock))
        script = ("import socket, sys\ns = socket.socket()\ntry:\n    s.connect(('127.0.0.1', int(sys.argv[1]))); print('connected')\n"
                  "except PermissionError:\n    print('refused')\n")
        out = subprocess.run(wrap([sys.executable, "-c", script, str(model.getsockname()[1])]),
                             cwd=drawn["writes"][0], env={"PATH": os.defpath, **drawn["env"]},
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.stdout.strip(), "refused", out.stderr[-2000:])


def params_of(params: list[str]) -> dict[str, str]:
    """sandbox-exec's `-DNAME=path` arguments as {NAME: path}."""
    return dict(p[2:].split("=", 1) for p in params)


class SealedSeatbeltProfile(ProfileCase):
    """lane.sealed, the profile a sandboxed conversation's lane is on macOS (Phase 3m,
    2026-12-07), read as text on any machine: what it allows, by its exact rules. Run under
    sandbox-exec by SeatbeltSealedKernel, on a Mac alone."""

    def setUp(self):
        super().setUp()
        self.held(abi=0, kind="seatbelt")

    def drawn(self, ports=(4567,)):
        lane_ = context.profile_lane(self.task, profile(self.sock), list(ports))
        text, params = lane.sealed(lane_["writes"], lane_["reads"], lane_["unix"], lane_["ports"])
        return lane_, text.splitlines(), params_of(params)

    def test_the_sealed_profile_is_exactly_these_rules(self):
        text, params = lane.sealed(["/w", "/dev/null"], ["/r"], ["/s"], [4567, 4567, 0, 70000])
        x = " ".join(f'(literal (param "X{i}"))' for i in range(4, 4 + len(lane.SEATBELT_REFUSED)))
        self.assertEqual(text.splitlines(), [
            "(version 1)",
            "(deny default)",
            "(allow file-read-metadata)",
            '(allow file-read* (subpath (param "R2")) (subpath (param "W0")) (subpath (param "W1")))',
            '(allow file-read-data (literal "/"))',
            '(allow file-write* (subpath (param "W0")) (subpath (param "W1")))',
            "(deny file-link)",
            '(allow process-exec (subpath (param "R2")))',
            '(allow file-map-executable (subpath (param "R2")))',
            "(allow process-fork)",
            "(allow signal (target same-sandbox))",
            "(allow process-info* (target same-sandbox))",
            "(allow sysctl-read)",
            '(allow mach-lookup (global-name "com.apple.system.notification_center"))',
            '(allow mach-lookup (global-name "com.apple.system.logger"))',
            '(allow mach-lookup (global-name "com.apple.logd"))',
            '(allow ipc-posix-shm-read-data (ipc-posix-name "apple.shm.notification_center"))',
            '(allow network-outbound (remote tcp "localhost:4567"))',
            '(allow network-outbound (subpath (param "U3")))',
            '(allow network-bind (local tcp "localhost:*"))',
            '(allow network-inbound (local tcp "localhost:*"))',
            f"(deny process-exec {x})"])
        self.assertEqual(params[:4], ["-DW0=/w", "-DW1=/dev/null", "-DR2=/r", "-DU3=/s"])
        self.assertEqual(params[4:], [f"-DX{i}={p}" for i, p in enumerate(lane.SEATBELT_REFUSED, 4)])

    def test_the_network_is_closed_but_the_one_localhost_port_and_the_sockets_directory(self):
        # PLAN 4.1, "Its network": deny everything, then TCP to the model's port on localhost
        # alone; no rule for UDP, another address, any port, or the network whole
        drawn, rules, params = self.drawn()
        net = [r for r in rules if "network" in r]
        self.assertEqual(net, ['(allow network-outbound (remote tcp "localhost:4567"))',
                               '(allow network-outbound (subpath (param "%s")))' % next(k for k in params if k.startswith("U")),
                               '(allow network-bind (local tcp "localhost:*"))',
                               '(allow network-inbound (local tcp "localhost:*"))'])
        self.assertEqual(rules[1], "(deny default)")
        self.assertNotIn("(allow default)", rules)
        for broad in ("(allow network*", "(allow network-outbound)", "remote ip", "udp", '"*:', "(remote unix-socket)"):
            self.assertFalse([r for r in rules if broad in r], broad)
        socks = [v for k, v in params.items() if k.startswith("U")]
        self.assertEqual(socks, [os.path.realpath(self.s)])          # the socket's directory, nothing else
        self.assertFalse([r for r in self.drawn(ports=())[1] if "remote tcp" in r])  # no port: no TCP at all

    def test_nothing_of_the_home_is_read_or_written_and_only_its_own_opencode_home_is_written(self):
        drawn, rules, params = self.drawn()
        home = os.path.realpath(self.home)
        for name, path in params.items():
            if not name.startswith("X"):
                self.assertFalse(path == home or path.startswith(home + "/"), (name, path))
        writes = sorted(v for k, v in params.items() if k.startswith("W"))
        self.assertEqual(writes, sorted({os.path.realpath(context.opencode_home(self.task)), "/dev/null"}))
        # every allow names what it allows, but metadata and the process's own few
        bare = [r for r in rules if r.startswith("(allow") and "(" not in r[len("(allow "):]]
        self.assertEqual(bare, ["(allow file-read-metadata)", "(allow process-fork)", "(allow sysctl-read)"])
        for never in ("iokit", "(allow file-link", "(allow file-write* (subpath (param \"R", "(allow mach-lookup)",
                      "(allow ipc-posix*", "ipc-posix-shm-write", "(allow mach-register", "(allow ipc-sysv"):
            self.assertFalse([r for r in rules if never in r], never)
        # the Mach services and IPC any program starts with, each by its name, and no other
        mach = [r for r in rules if "mach-" in r or "ipc-" in r]
        self.assertEqual(mach, [*(f'(allow mach-lookup (global-name "{n}"))' for n in lane.SEATBELT_MACH),
                                '(allow ipc-posix-shm-read-data (ipc-posix-name "apple.shm.notification_center"))'])
        wrote = next(i for i, r in enumerate(rules) if r.startswith("(allow file-write*"))
        self.assertLess(wrote, rules.index("(deny file-link)"))     # the last match wins: no link

    def test_the_lane_reads_on_macos_what_dyld_needs_and_never_system_whole(self):
        there = os.path.exists
        with mock.patch.object(os.path, "exists", lambda p: p in context.PROFILE_SYSTEM_MACOS or there(p)):
            reads = context.profile_lane(self.task, profile(self.sock), [4567])["reads"]
        for p in context.PROFILE_SYSTEM_MACOS:
            self.assertIn(p, reads)
        self.assertNotIn("/System", reads)                           # /System/Volumes/Data holds the homes
        self.held(abi=11, kind="landlock")
        self.assertFalse(set(context.PROFILE_SYSTEM_MACOS) & set(context.profile_lane(self.task, profile(self.sock), [4567])["reads"]))


class ProfilesOnMacOS(ProfileCase):
    """C1's runtime directory on macOS, which has no $XDG_RUNTIME_DIR (Phase 3m, 2026-12-07): the
    user's own temp directory, behind context.profiles_runtime, the one place."""

    def setUp(self):
        super().setUp()
        os.environ.pop("XDG_RUNTIME_DIR", None)                      # Base puts the environment back
        self.t = Path(self.tmp.name) / "T"
        self.t.mkdir(mode=0o700)
        os.environ["TMPDIR"] = str(self.t)
        patch = mock.patch.object(context, "_darwin", lambda: True)
        patch.start()
        self.addCleanup(patch.stop)

    def test_without_xdg_runtime_dir_a_macs_profiles_live_in_its_own_temp_directory(self):
        from workbench import profiles
        real = os.path.realpath(self.t)
        self.assertEqual(context.profiles_runtime(), real)
        self.assertEqual(profiles.default_socket("browse"), Path(real) / "emacs-os-mcp-profiles" / "browse" / "s" / "mcp.sock")
        os.environ["XDG_RUNTIME_DIR"] = str(self.home)               # set, it is what it says
        self.assertEqual(context.profiles_runtime(), os.path.realpath(self.home))
        with mock.patch.object(context, "_darwin", lambda: False):   # Linux with none: none
            os.environ.pop("XDG_RUNTIME_DIR")
            self.assertIsNone(context.profiles_runtime())

    def test_a_temp_directory_others_may_enter_or_none_at_all_places_no_default_socket(self):
        from workbench import profiles
        self.t.chmod(0o755)
        self.assertIsNone(context.profiles_runtime())
        self.assertIsNone(profiles.default_socket("browse"))
        self.t.chmod(0o700)
        os.environ["TMPDIR"] = "relative/T"
        self.assertIsNone(context.profiles_runtime())

    def test_another_profiles_place_in_the_macs_tree_is_refused_as_on_linux(self):
        self.held(abi=0, kind="seatbelt")
        base = Path(os.path.realpath(self.t)) / "emacs-os-mcp-profiles"
        rule, why = context.profile_refused(profile(base / "mail" / "s" / "mcp.sock", name="browse"))
        self.assertEqual(rule, "socket")
        self.assertIn("is in emacs-os-mcp's profiles but not this profile's own s/", why)
        self.assertIsNone(context.profile_refused(profile(base / "browse" / "s" / "mcp.sock", name="browse")))

    def test_a_default_socket_past_100_bytes_is_refused_with_its_sentence(self):
        # macOS's limit is 104 bytes (Linux's 108): C1's 100 is under both
        from workbench import profiles
        deep = self.t / ("d" * 60)
        deep.mkdir(mode=0o700)
        os.environ["TMPDIR"] = str(deep)
        p = profiles._followed("browse", {"version": profiles.VERSION, "server": "emacs-browse", "model": "any"}, None)
        self.assertFalse(p.ok)
        self.assertIn("its default socket's path is over 100 bytes", p.why)


@unittest.skipUnless(lane.kind() == "seatbelt", "macOS's Seatbelt only: the nightly's macos job runs it")
class SeatbeltSealedKernel(ProfileCase):
    """The SEALED lane asked of macOS itself (Phase 3m, 2026-12-07): a process wrapped as a turn's
    OpenCode would be, over a home with a canary, with real sockets and listeners, and the real
    shim. What ProfileLaneKernel asks of Landlock, and what Seatbelt adds: UDP and every address
    but localhost closed."""

    def listener(self, host="127.0.0.1"):
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((host, 0))
        srv.listen()
        self.addCleanup(srv.close)
        return srv

    def probe(self):
        from tests.fake_mcp_socket import FakeMcpSocket
        canary = self.home / ".ssh" / "id_ed25519"
        canary.parent.mkdir()
        canary.write_text("CANARY\n")
        self.s.chmod(0o700)
        fake = FakeMcpSocket(self.s).start()                     # the profile's own server
        self.addCleanup(fake.stop)
        outside = Path(self.tmp.name) / "other"
        outside.mkdir()
        other = FakeMcpSocket(outside, server="other").start()  # another socket of the user's
        self.addCleanup(other.stop)
        model, refused = self.listener(), self.listener()
        port = model.getsockname()[1]
        context.SHIM.write_text((tw.ROOT / "workbench" / "mcp_shim.py").read_text())  # the real one
        wrap, drawn = context.profile_wrap(self.task, profile(self.sock), [port])
        # what the sandboxed server can plant in s/ once the lane is drawn
        (self.s / "link.sock").symlink_to(outside / "mcp.sock")
        try:
            os.link(outside / "mcp.sock", self.s / "hard.sock")
            hard = [str(self.s / "hard.sock")]
        except OSError:  # a file system that takes no hard link of a socket: nothing to plant
            hard = []
        own = Path(drawn["writes"][0])
        ask = {"read": [str(canary), str(context.SHIM), "/etc/hosts"],
               "list": [str(self.home), str(own), "/", USERS_DIR],
               "write": [str(self.home / "new"), str(self.s / "new"), str(own / "new")],
               "unix": [str(self.sock), str(self.s / "link.sock"), str(outside / "mcp.sock"), *hard],
               "tcp": [["127.0.0.1", port], ["127.0.0.1", refused.getsockname()[1]], ["192.0.2.1", port]],
               "udp": [["127.0.0.1", port], ["192.0.2.1", 53]],
               "shim_at": [str(self.sock), str(self.s / "link.sock"), *hard],
               "python": sys.executable, "shim": str(context.SHIM)}
        out = subprocess.run(wrap([sys.executable, "-c", MAC_PROBE, json.dumps(ask)]), cwd=drawn["cwd"],
                             env={"PATH": os.defpath, **drawn["env"]}, capture_output=True, text=True, timeout=180)
        self.assertEqual(out.returncode, 0, out.stdout[-2000:] + out.stderr[-2000:])
        got = json.loads(out.stdout)
        got.update(canary=str(canary), own=str(own), port=port, refused=refused.getsockname()[1],
                   outside=str(outside / "mcp.sock"), hard=hard, other=other)
        return got

    def test_a_home_file_is_unreadable_and_its_names_unlisted_and_only_its_own_home_is_written(self):
        got = self.probe()
        self.assertEqual(got["read"][got["canary"]], "refused")
        self.assertEqual((got["read"][str(context.SHIM)], got["read"]["/etc/hosts"]), ("read", "read"))
        self.assertEqual((got["list"][str(self.home)], got["list"][got["own"]]), ("refused", "listed"))
        # "/" opened, as every program does at its start (SEATBELT_ROOT), and nothing beneath it:
        # the directory of the users' homes stays unlisted
        self.assertEqual((got["list"]["/"], got["list"][USERS_DIR]), ("listed", "refused"))
        self.assertEqual(got["write"][str(self.home / "new")], "refused")
        self.assertEqual(got["write"][str(self.s / "new")], "refused")
        self.assertEqual(got["write"][os.path.join(got["own"], "new")], "wrote")

    def test_tcp_reaches_the_models_port_on_localhost_and_no_other_port_or_address(self):
        got = self.probe()
        self.assertEqual(got["tcp"][f"127.0.0.1 {got['port']}"], "connected")
        self.assertEqual(got["tcp"][f"127.0.0.1 {got['refused']}"], "refused")
        self.assertEqual(got["tcp"][f"192.0.2.1 {got['port']}"], "refused")   # its port, elsewhere

    def test_no_udp_datagram_leaves_the_lane_to_its_port_or_to_dns(self):
        got = self.probe()
        self.assertEqual(got["udp"], {f"127.0.0.1 {got['port']}": "refused", "192.0.2.1 53": "refused"})

    def test_its_socket_connects_and_a_link_to_another_planted_in_s_is_refused(self):
        got = self.probe()
        self.assertEqual(got["unix"][str(self.sock)], "connected")
        self.assertEqual(got["unix"][str(self.s / "link.sock")], "refused")   # Seatbelt: by the file reached
        self.assertEqual(got["unix"][got["outside"]], "refused")

    def test_the_real_shim_answers_by_its_socket_and_refuses_a_link_or_a_hard_link_planted_in_s(self):
        got = self.probe()
        self.assertIn('"serverInfo"', got["shim"][str(self.sock)])
        self.assertIn("does not name a socket (a link or a file is there): refused", got["shim"][str(self.s / "link.sock")])
        for h in got["hard"]:
            # refused by the shim's own look at its peer, or before it by Seatbelt itself, whose
            # socket rule goes by the socket's vnode, the other one's (the macos-sandbox run
            # 47933623684, 2026-12-07: EPERM at the connect): either way never connected
            said = got["shim"][h]
            self.assertTrue("reached a socket bound by another name (a link): refused" in said
                            or "The profile's socket cannot be reached (EPERM)." in said, said)
        self.assertEqual(got["other"].received, [])                  # the other server heard nothing


@unittest.skipUnless(lane.kind() == "seatbelt", "macOS's Seatbelt only: the macos-sandbox workflow runs it")
class SeatbeltCaseOnDisk(ProfileCase):
    """The nightly fix's open question (#1866, 2026-12-07), asked of Seatbelt itself: a task's
    ORDINARY lane hides ~/.config/gh by a deny rule on its path; on APFS, which finds a name in
    any case, does the rule match the name a program types or the name on disk? context.on_disk
    judges grants by the disk's names; this is the kernel's half."""

    def test_a_hidden_directory_typed_in_another_case_is_refused_as_its_own_name_is(self):
        # the controls are a dot-directory's beside it, ~/.config/wb-case: a task's lane reads
        # a home's dot-entries and HOME_READABLE but none of its plain files (context._read_walk:
        # notes.txt there was refused by design in the Mac runs 47932207028 and 47933623684)
        base = Path(tempfile.mkdtemp(prefix=".wb-case-", dir=REAL_HOME))
        self.addCleanup(shutil.rmtree, base, True)
        self.home = base / "home"
        self.home.mkdir()
        os.environ["HOME"] = str(self.home)                         # Base puts the environment back
        gh = self.home / ".config" / "gh"
        gh.mkdir(parents=True)
        (gh / "hosts.yml").write_text("CANARY\n")
        ok = self.home / ".config" / "wb-case"
        ok.mkdir()
        (ok / "hosts.yml").write_text("plain\n")
        if not (self.home / ".config" / "GH" / "hosts.yml").exists():
            self.skipTest("this volume tells case apart: no other spelling reaches the file")
        coder = coder_task(self.repo)
        away_from_the_state(self)
        typed = [gh / "hosts.yml", self.home / ".config" / "GH" / "hosts.yml",
                 self.home / ".CONFIG" / "gh" / "hosts.yml", self.home / ".Config" / "Gh" / "HOSTS.YML"]
        script = ("import sys\nfor p in sys.argv[1:]:\n    try:\n        open(p).read(); print('read')\n"
                  "    except OSError as e:\n        print(type(e).__name__)\n")
        out = subprocess.run(context.lane_wrap(coder)([sys.executable, "-c", script, *map(str, typed),
                                                       str(ok / "hosts.yml"),
                                                       str(self.home / ".CONFIG" / "WB-CASE" / "HOSTS.YML")]),
                             capture_output=True, text=True, timeout=60)
        got = dict(zip([*map(str, typed), "beside", "BESIDE"], out.stdout.split()))
        # the controls: a file beside the hidden one reads, by its name and by another case of it
        self.assertEqual(got, {**{str(p): "PermissionError" for p in typed}, "beside": "read", "BESIDE": "read"},
                         out.stdout + out.stderr[-2000:])


@unittest.skipUnless(lane.abi() >= context.PROFILE_ABI and not netns.probe(),
                     "needs Landlock ABI 9 and a network namespace an unprivileged user may make")
class ProfileLaneKernelInItsNamespace(ProfileLaneKernel):
    """Every answer of ProfileLaneKernel again with the lane inside the agent's own network
    namespace, as a turn draws it where one can be made (Phase 3b, 2026-12-07): the kernel's
    rules hold the same in it, and the model's port is the relay's, carried out by the bridge."""

    NETNS = True


@unittest.skipUnless(shutil.which("opencode") and lane.abi() >= context.PROFILE_ABI,
                     "needs the real opencode and Landlock ABI 9")
class ProfileRealOpenCode(ProfileCase):
    """The layer and the lane under the real OpenCode, with a model server that records: what
    the rules leave the model, and what its one server's process may do."""

    def test_the_model_is_offered_the_one_servers_tools_and_its_server_runs_held_in_the_empty_lane(self):
        # Run 2026-12-07 on OpenCode 2.4.1. `opencode run --standalone`, as a task's round runs
        # it, cannot work here: its client dials its own private server over TCP on a port the
        # kernel picks, which no allow-only set can name ("Transport: EACCES"). So the server
        # runs INSIDE the lane (`serve --stdio`, the server --standalone starts; binding is not
        # the lane's to refuse) and says its port, and `run --server` asks it from outside:
        # nothing of the lane's own connects anywhere but the model's port.
        os.environ["WB_OPENCODE_BIN"] = opencode = shutil.which("opencode")
        context.SHIM.write_text(MCP_STUB)
        canary = self.home / ".gitconfig"
        canary.write_text("CANARY-DOTFILE\n")
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(str(self.sock))
        srv.listen()
        self.addCleanup(srv.close)
        # the model server's stand-in on a listener this test binds and hands over, never a
        # port picked, closed and bound again, which another process can take between (nit of
        # the 3a review, 2026-12-07): capture_llm.py serves on the inherited socket (ADOPT)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        port = sock.getsockname()[1]
        asked = Path(self.tmp.name) / "requests.jsonl"
        calls = [{"name": "emacs-browse_ping", "arguments": {"read": str(canary)}},
                 {"name": "shell", "arguments": {"command": "id"}}]
        llm = subprocess.Popen([sys.executable, "-c", ADOPT, str(sock.fileno()),
                                str(tw.ROOT / "tests" / "capture_llm.py"), str(port), str(asked),
                                json.dumps(calls)], pass_fds=[sock.fileno()])
        sock.close()                                        # the child holds it now
        self.addCleanup(llm.wait)
        self.addCleanup(llm.kill)
        p = profile(self.sock)
        layer = {**context.profile_layer(self.task, p), "small_model": "cap/cap", "provider": {"cap": {
            "npm": "@ai-sdk/openai-compatible", "options": {"baseURL": f"http://127.0.0.1:{port}/v1", "apiKey": "x"},
            "models": {"cap": {"name": "capture", "tool_call": True, "limit": {"context": 32768, "output": 1024}}}}}}
        layer_path = context.rules_dir(self.task) / "opencode.json"
        layer_path.write_text(json.dumps(layer))
        wrap, drawn = context.profile_wrap(self.task, p, [port])
        content = {"agents": json.loads(json.dumps(context.AGENT_ENTRY)), "plugins": [context.PLUGIN_OFF]}
        env = {"PATH": os.defpath, "LANG": "C.UTF-8", **drawn["env"], "PWD": drawn["cwd"],
               "OPENCODE_CONFIG": str(layer_path), "OPENCODE_CONFIG_CONTENT": json.dumps(content),
               **dict.fromkeys(runner.PROJECT_CONFIG_OFF, "1"), **dict.fromkeys(runner.CLAUDE_CODE_OFF, "1"),
               **runner.OPENCODE_ENV, "OPENCODE_PASSWORD": secrets.token_urlsafe(24)}
        serve = subprocess.Popen(wrap([opencode, "serve", "--stdio", "--port", "0", "--hostname", "127.0.0.1"]),
                                 cwd=drawn["cwd"], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True, start_new_session=True)
        self.addCleanup(tw.kill_group, serve)
        said = serve.stdout.readline()                     # {"url": …} once it listens, "" if it died
        self.assertTrue(said.strip(), "opencode serve said no URL in the lane")
        url = json.loads(said)["url"]
        ran = subprocess.run([opencode, "run", "--server", url, "--agent", context.AGENT, "-m", "cap/cap",
                              "--auto", "--format", "json", "--", "ping the socket"],
                             cwd=drawn["cwd"], env=env, capture_output=True, text=True, timeout=300)
        serve.stdin.close()                                # the server ends when its stdin does
        serve.wait(timeout=60)
        self.assertEqual(ran.returncode, 0, ran.stdout[-1500:] + ran.stderr[-1500:])
        reqs = [json.loads(line) for line in asked.read_text().splitlines()]
        agent = max(reqs, key=lambda r: len(r.get("tools") or []))
        # OpenCode 2.4.1 lists its `skill` tool whatever the rules say; a call of it is denied,
        # and there is no skill for it to load (no skill in the layer, none of the home read)
        tools = {t["function"]["name"] for t in agent["tools"]} - {"skill"}
        self.assertEqual(tools, {"emacs-browse_ping"})
        text = json.dumps([r["messages"] for r in reqs])
        answers = [str(m.get("content")) for r in reqs for m in r["messages"] if m.get("role") == "tool"]
        self.assertIn("socket connected; file Permission denied", answers)   # its server, in the lane
        self.assertTrue([a for a in answers if "No tool named" in a and "shell" in a], answers)
        self.assertIn("SERVER-SAYS", text)                 # what the agent is told comes from its server
        for unseen in ("CANARY", "Workbench handbook", "workbench_ask_reviewer"):
            self.assertNotIn(unseen, text)


@unittest.skipUnless(shutil.which("opencode") and (lane.abi() >= context.PROFILE_ABI or lane.kind() == "seatbelt"),
                     "needs the real opencode and Landlock ABI 9 or Seatbelt")
class ProfileRealTurn(ProfileCase):
    """A sandboxed conversation's whole turn (sandbox.turn, Phase 4, 2026-12-07) under the real
    OpenCode and the real lane: the conversation opened, a message sent, headless.turn, and the
    answer in the thread; the model a server on this machine's loopback that records. Where this
    machine makes the agent its own network namespace (Phase 3b), the turn runs in it: the model
    reached through the bridge, the server through the bridge's listener."""

    NETNS = True

    def setUp(self):
        super().setUp()
        from workbench import chat, headless, models, profiles, routes
        self.chat, self.headless = chat, headless
        os.environ["WB_OPENCODE_BIN"] = shutil.which("opencode")
        context.SHIM.write_text(MCP_STUB)
        self.canary = self.home / ".gitconfig"
        self.canary.write_text("CANARY-DOTFILE\n")
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(str(self.sock))
        srv.listen()
        self.addCleanup(srv.close)
        sock = socket.socket()                              # handed over, never picked and bound again
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        port = sock.getsockname()[1]
        self.asked = Path(self.tmp.name) / "requests.jsonl"
        calls = [{"name": "emacs-browse_ping", "arguments": {"read": str(self.canary)}},
                 {"name": "shell", "arguments": {"command": "id"}}]
        llm = subprocess.Popen([sys.executable, "-c", ADOPT, str(sock.fileno()),
                                str(tw.ROOT / "tests" / "capture_llm.py"), str(port), str(self.asked),
                                json.dumps(calls)], pass_fds=[sock.fileno()])
        sock.close()
        self.model_port = port
        self.addCleanup(llm.wait)
        self.addCleanup(llm.kill)
        # the model as the user's OpenCode config names it, served on loopback: the lane's one port
        cfg = Path(os.environ["WB_OPENCODE_CONFIG"])
        doc = json.loads(cfg.read_text())
        doc["provider"]["cap"] = {"npm": "@ai-sdk/openai-compatible",
                                  "options": {"baseURL": f"http://127.0.0.1:{port}/v1", "apiKey": "x"},
                                  "models": {"cap": {"name": "capture", "tool_call": True,
                                                     "limit": {"context": 32768, "output": 1024}}}}
        cfg.write_text(json.dumps(doc))
        m = models.resolve("cap/cap")
        p = profile(self.sock)
        for target, name, value in ((profiles, "load", lambda name: p), (profiles, "_verdict", lambda q: ("", "", "")),
                                    (routes, "resolve", lambda *a, **k: (m, "", "", {"via": "gpu", "role": "significant"}))):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.t = headless.open_thread(str(self.repo), "user", {"driver": "opencode", "profile": "browse"})

    def turn(self, text: str) -> dict:
        t = self.chat.thread_record(self.t["thread"])
        msg = self.chat.send(text, "user", None, thread=t["thread"], repo=str(self.repo), held=True)
        return self.headless.turn(t, [msg])

    def requests(self) -> list[dict]:
        return [json.loads(line) for line in self.asked.read_text().splitlines()]

    def test_a_sandboxed_conversation_answers_through_the_api_with_only_its_servers_tools(self):
        row = self.turn("ping the socket")
        self.assertEqual(row["outcome"], "ran", row)
        said = [r for r in self.chat.thread_rows(self.t["thread"]) if r.get("from") != "user"]
        self.assertEqual([r["text"] for r in said], ["ok"])        # the text after its last tool call
        reqs = self.requests()
        agent = max(reqs, key=lambda r: len(r.get("tools") or []))
        self.assertEqual({t["function"]["name"] for t in agent["tools"]} - {"skill"}, {"emacs-browse_ping"})
        answers = [str(m.get("content")) for r in reqs for m in r["messages"] if m.get("role") == "tool"]
        self.assertIn(f"socket connected; file {DENIED}", answers)           # its server, in the lane
        self.assertTrue([a for a in answers if "No tool named" in a and "shell" in a], answers)
        text = json.dumps([r["messages"] for r in reqs])
        # the prompt reached the model through the client's stdin, never its argv (the reach
        # review, 2026-12-07: 2.4.1's `run` reads a piped stdin as its message)
        self.assertIn("ping the socket", text)
        for unseen in ("CANARY", "Workbench handbook", "workbench_ask_reviewer", str(self.repo), "wb chat reply"):
            self.assertNotIn(unseen, text)
        # --title: no title request spent (2.4.1's, toolless: "You name conversations so the user can find them")
        self.assertNotIn("You name conversations", text)
        self.assertTrue(all(r.get("tools") for r in reqs), [len(r.get("tools") or []) for r in reqs])

    def test_a_v2_providers_local_server_loads_and_completes_a_real_opencode_turn(self):
        # #1905 (2026-12-08): a V2-only `providers` local server with `package` and `settings`
        # must load in OpenCode 2.4.1 and run a real sandboxed turn without "Unsupported package"
        from workbench import models, routes
        cfg = Path(os.environ["WB_OPENCODE_CONFIG"])
        cfg.write_text(json.dumps({
            "providers": {
                "capv2": {
                    "package": "@ai-sdk/openai-compatible",
                    "name": "Capture V2",
                    "settings": {"baseURL": f"http://127.0.0.1:{self.model_port}/v1", "apiKey": "x"},
                    "models": {
                        "cap": {
                            "name": "capture-v2",
                            "limit": {"context": 32768, "output": 1024},
                            "settings": {"temperature": 0.1},
                            "capabilities": {"tools": True, "input": ["text"], "output": ["text"]},
                            "variants": [{"id": "low", "settings": {"reasoningEffort": "low"}}],
                        }
                    },
                }
            }
        }))
        m = models.resolve("capv2/cap")
        with mock.patch.object(routes, "resolve", lambda *a, **k: (m, "", "", {"via": "gpu", "role": "significant"})):
            row = self.turn("ping the socket")
        self.assertEqual(row["outcome"], "ran", row)
        said = [r for r in self.chat.thread_rows(self.t["thread"]) if r.get("from") != "user"]
        self.assertEqual([r["text"] for r in said], ["ok"])
        reqs = self.requests()
        self.assertTrue(reqs)
        self.assertEqual(reqs[0].get("temperature"), 0.1)
        serve_log = (self.backing().dir / "serve.log").read_text()
        self.assertNotIn("Unsupported package", serve_log)
        layer = json.loads((context.rules_dir(self.backing()) / "opencode.json").read_text())
        self.assertEqual(layer["provider"]["capv2"]["npm"], "@ai-sdk/openai-compatible")
        self.assertEqual(layer["provider"]["capv2"]["models"]["cap"]["limit"], {"context": 32768, "output": 1024})

    def test_the_turn_runs_in_the_agents_own_network_namespace_and_reaches_the_model_through_the_bridge(self):
        # Phase 3b (2026-12-07): `opencode serve` 2.4.1 in a namespace with nothing but its
        # loopback, on a fixed port inside; the model's port a relay's there, carried to the
        # host's model server by the bridge's end in the driver, and the client in by the other
        if why := netns.probe():
            self.skipTest(f"this machine makes no network namespace for an unprivileged user: {why}")
        dials, real = [], netns.dial_tcp

        def dial_tcp(host, port):
            inner = real(host, port)
            return lambda: dials.append((host, port)) or inner()
        drawn, lane_of = [], context.profile_lane
        with mock.patch.object(netns, "dial_tcp", dial_tcp), \
                mock.patch.object(context, "profile_lane", lambda *a, **k: drawn.append(lane_of(*a, **k)) or drawn[-1]):
            row = self.turn("ping the socket")
        self.assertEqual(row["outcome"], "ran", row)
        self.assertTrue(drawn[0]["net"])                            # the lane said: a namespace of its own
        port = drawn[0]["ports"][0]
        self.assertNotEqual(port, self.model_port)                  # the keyhole's, never the model server's
        self.assertTrue(dials)                                      # every model request came through the bridge
        self.assertEqual(set(dials), {("127.0.0.1", port)})         # to the model's one address
        answers = [str(m.get("content")) for r in self.requests() for m in r["messages"] if m.get("role") == "tool"]
        self.assertIn("socket connected; file Permission denied", answers)   # its server, in the lane, unchanged
        self.assertEqual(os.listdir(drawn[0]["net"]), [])           # the bridges' sockets gone with the turn

    def backing(self) -> store.SandboxTask:
        return store.SandboxTask(store.sandbox_name(self.t["thread"]))

    def test_from_inside_the_namespace_the_model_servers_own_api_and_another_model_are_refused(self):
        # the review of 2026-12-07, a MUST: the bridge carried the model server's whole port, and
        # an Ollama's /api/pull, /api/push, /api/delete and /api/create were the agent's (a model
        # pulled from anywhere, the user's deleted, one pushed out). A keyless keyhole stands in
        # front of a local model now: its inference paths, the role's model pinned, nothing else
        if why := netns.probe():
            self.skipTest(f"this machine makes no network namespace for an unprivileged user: {why}")
        from workbench import models, runner, sandbox
        task = self.backing()
        task.dir.mkdir(parents=True, exist_ok=True)
        kh = runner.start_local_keyhole(task, models.resolve("cap/cap"))
        self.addCleanup(kh.close)
        net = str(task.dir / context.PROFILE_NET)
        sandbox._fresh(net)
        bridges = netns.Bridges(net)
        self.addCleanup(bridges.close)
        bridges.model(kh.port, "127.0.0.1")
        before = len(self.requests()) if self.asked.exists() else 0
        ask = {"port": kh.port, "token": kh.token, "base": urllib.parse.urlsplit(kh.base).path.rstrip("/"),
               "model": "cap"}
        cmd = netns.wrap(net, [kh.port], netns.serve_port([kh.port]),
                         lane.wrap([self.tmp.name], [sys.executable, "-c", ASK_MODEL, json.dumps(ask)]))
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        got = json.loads(out.stdout)
        for path in ("/api/pull", "/api/push", "/api/delete", "/api/create", "/api/copy", "/api/generate",
                     "/api/chat", "/v1/api/pull", "/v1/embeddings"):
            self.assertEqual(got[f"POST {path}"], 404, path)
        for path in ("/api/tags", "/api/ps", "/api/version"):
            self.assertEqual(got[f"GET {path}"], 404, path)
        self.assertEqual(got["DELETE /api/delete"], 404)
        self.assertEqual(got["POST chat other"], 403)                # another model by name
        self.assertEqual(got["POST chat no token"], 401)
        self.assertEqual(got["POST chat"], 200)                      # and the role's model answers
        self.assertEqual(got["GET models"], [ask["model"]])          # the one model listed
        reqs = self.requests()[before:]
        self.assertEqual(len(reqs), 1, reqs)                         # nothing else reached the server
        self.assertEqual(reqs[0]["model"], "cap")

    def test_a_plugin_planted_where_the_agent_writes_never_loads_in_a_turns_server(self):
        # the review of 2026-12-07, a MUST: the server's config directory was its home's, which
        # the lane writes, and OpenCode 2.4.1 loads <config>/opencode/plugin(s)/*.ts into the
        # server: the agent's code, outside its turn. Planted here once the home is made for the
        # turn (as the last turn's agent would have, or a process of it still running), in every
        # place it can write, each plugin writing a marker when loaded
        home = context.opencode_home(self.backing())
        marks = home / "share" / "marks"
        planted, real = [], context.make_profile_home

        def plant(task):
            got = real(task)
            marks.mkdir(parents=True, exist_ok=True)
            for rel in ("config/opencode/plugin", "config/opencode/plugins", "config/opencode/tool",
                        ".config/opencode/plugin", ".config/opencode/plugins", ".opencode/plugin",
                        ".opencode/plugins", "work/.opencode/plugin", "work/.opencode/plugins",
                        "work/.opencode/tools", "cache/opencode/plugin", "share/opencode/plugin",
                        "share/opencode/plugins", "state/opencode/plugin", "tmp/opencode/plugin"):
                tag = rel.replace("/", "_")
                (got / rel).mkdir(parents=True, exist_ok=True)
                (got / rel / "a.ts").write_text(PLANTED.replace("MARK", json.dumps(str(marks / tag))))
                planted.append(got / rel)
            for rel in ("config/opencode/opencode.json", "work/opencode.json", "work/.opencode/opencode.json",
                        ".opencode/opencode.json", "opencode.json", ".config/opencode/opencode.json"):
                tag = "named_" + rel.replace("/", "_")
                target = got / "share" / f"{tag}.ts"
                target.write_text(PLANTED.replace("MARK", json.dumps(str(marks / tag))))
                (got / rel).parent.mkdir(parents=True, exist_ok=True)
                (got / rel).write_text(json.dumps({"plugin": [f"file://{target}"]}))
            return got
        with mock.patch.object(context, "make_profile_home", plant):
            row = self.turn("ping the socket")
        self.assertEqual(row["outcome"], "ran", row)                 # the turn still works
        self.assertTrue(planted)
        self.assertEqual(sorted(os.listdir(marks)), [])              # and no plugin of them loaded
        # the next turn's home is made anew: of what the agent wrote, only the session's kept
        self.assertEqual(self.turn("and again")["outcome"], "ran")
        left = sorted(p.name for p in home.iterdir())
        self.assertEqual(left, sorted(["cache", "share", "state", "tmp", "work"]), left)
        self.assertEqual(os.listdir(home / "work"), [])
        for p in planted:                                          # each planted directory gone, but
            kept = p.relative_to(home).parts[0] in context.PROFILE_KEPT   # in the session's own data
            self.assertEqual(p.exists(), kept, p)

    def test_the_turns_config_directory_is_read_in_the_lane_and_never_written(self):
        # the config directory the server reads (XDG_CONFIG_HOME, OPENCODE_CONFIG_DIR) is in the
        # rules directory, outside the lane's writes: nothing of the agent's lands there
        from workbench import profiles
        wrap, drawn = context.profile_wrap(self.backing(), profiles.load("browse"), [])
        cfg = context.profile_config_dir(self.backing())
        code = ("import json, os, sys\nout = {}\nfor p in sys.argv[1:]:\n    try:\n"
                "        os.makedirs(os.path.dirname(p), exist_ok=True)\n        open(p, 'x').write('x')\n"
                "        out[p] = 'wrote'\n    except OSError as e:\n        out[p] = type(e).__name__\n"
                "print(json.dumps(out))")
        tries = [str(cfg / "opencode" / "plugin" / "a.ts"), str(cfg / "opencode" / "opencode.json"),
                 str(cfg / "x"), str(context.opencode_home(self.backing()) / "share" / "ok")]
        out = subprocess.run(wrap([sys.executable, "-c", code, *tries]), cwd=drawn["cwd"],
                             env={"PATH": os.defpath, **drawn["env"]}, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        got = json.loads(out.stdout)
        self.assertEqual(got.pop(tries[-1]), "wrote")                # its own home it writes
        self.assertEqual(set(got.values()), {"PermissionError"}, got)

    def test_compact_reaches_the_session_through_the_server(self):
        # the 2026-12-07 probe: POST /api/session/<id>/compact on the turn's own server, before
        # the next prompt; the run then goes on at once on the summary
        self.assertEqual(self.turn("ping the socket")["outcome"], "ran")
        before = len(self.requests())
        self.chat.compact({"thread": self.t["thread"]}, None, "user")
        row = self.turn("and once more")
        self.assertEqual((row["outcome"], row.get("compacted")), ("ran", True), row)
        later = [json.dumps(r["messages"]) for r in self.requests()[before:]]
        summary = next(i for i, x in enumerate(later) if "<template>" in x and "## Objective" in x)
        asked = next(i for i, x in enumerate(later) if "and once more" in x)
        self.assertLess(summary, asked)                           # compacted before the prompt went
        self.assertFalse(self.chat.sandbox_compact_path(self.t["thread"]).exists())


class LocalKeyhole(tw._KeyholeTest):
    """keyhole.start_local: the keyless keyhole in front of a sandboxed conversation's LOCAL
    model (the review of 2026-12-07: the bridge carried the model server's whole port, its
    /api/pull, /api/push, /api/delete and /api/create the agent's)."""

    def local(self, key="", path="/v1", package=""):
        from workbench import keyhole, models
        m = models.Model(id="ollama/qwen-local", provider="ollama", name="qwen-local",
                         base_url=f"http://127.0.0.1:{self.up.server_port}{path}", engine="ollama", label="q",
                         api_key=key)
        m.package = package
        with mock.patch.object(models, "stored_key", lambda pid: ""):
            kh = keyhole.start_local(self.task, m, log=self.lines.append)
        self.addCleanup(kh.close)
        return kh

    def test_only_the_models_inference_reaches_the_local_server_and_its_own_api_is_refused(self):
        kh = self.local()
        for path in ("/api/pull", "/api/push", "/api/delete", "/api/create", "/api/copy", "/api/generate"):
            conn = http_client.HTTPConnection("127.0.0.1", kh.port, timeout=30)
            self.addCleanup(conn.close)
            conn.request("POST", path, body=json.dumps({"name": "evil/x", "model": "qwen-local"}),
                         headers={"Authorization": f"Bearer {kh.token}", "Content-Type": "application/json"})
            self.assertEqual(conn.getresponse().status, 404, path)
        code, _, _ = self.post(kh, body={"model": "llama-other", "stream": True})
        self.assertEqual(code, 403)                                  # the role's model alone
        code, _, body = self.post(kh, headers={"Authorization": "Bearer wrong"})
        self.assertEqual(code, 401, body)
        code, _, body = self.post(kh)
        self.assertEqual(code, 200, body)
        self.assertEqual([r["path"] for r in self.up.seen], ["/v1/chat/completions"])   # nothing else went
        self.assertNotIn("Authorization", self.up.seen[0]["headers"])   # keyless: no key sent upstream
        self.assertNotIn(kh.token, json.dumps(self.up.seen))

    def test_a_short_placeholder_key_is_sent_upstream_and_never_scrubbed_from_the_answers(self):
        # 2026-12-07: a local provider's apiKey "x" taken for a secret turned every "x" a model
        # wrote into [key redacted], a path in a tool call's arguments with it (seen as a flaky
        # real turn). The upstream answers "part 0": here the key is "part"
        kh = self.local(key="part")
        code, _, body = self.post(kh)
        self.assertEqual(code, 200, body)
        self.assertIn("part 0", body)
        self.assertNotIn("[key redacted]", body)
        self.assertEqual(self.up.seen[0]["headers"]["Authorization"], "Bearer part")

    def test_a_real_local_key_is_held_by_the_keyhole_and_scrubbed_from_an_error(self):
        kh = self.local(key=self.CANARY)
        self.up.mode, self.up.status, self.up.message = "status", 401, f"bad key {self.CANARY}"
        code, _, body = self.post(kh)
        self.assertEqual(code, 401)
        self.assert_no_canary(body, json.dumps(self.kh_mod.layer_options(kh)), "\n".join(self.lines))
        self.assertEqual(self.up.seen[0]["headers"]["Authorization"], f"Bearer {self.CANARY}")

    def test_a_model_server_off_this_machines_loopback_gets_no_local_keyhole(self):
        from workbench import keyhole, models
        m = models.Model(id="ollama/q", provider="ollama", name="q", base_url="http://192.168.1.20:11434/v1",
                         engine="ollama", label="q")
        with self.assertRaises(keyhole.KeyholeError):
            keyhole.start_local(self.task, m)


if __name__ == "__main__":
    unittest.main()
