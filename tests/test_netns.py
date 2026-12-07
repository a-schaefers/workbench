"""The sandboxed agent's own network namespace (workbench/netns.py, Phase 3b of the 2026-12-06 plan,
built 2026-12-07): an unprivileged user and network namespace with nothing but its loopback, the
model's port bridged in over a UNIX socket and the server's port bridged out the same way.

NamespaceKernel asks the kernel itself, where this machine makes the namespace (netns.probe: it
skips elsewhere, saying why, as GitHub's Ubuntu runners refuse one unless their workflow lifts
AppArmor's rule): a command run as a turn's server is, with host listeners of the test's own
beside it, and its client in a namespace of its own (client_wrap: the review of 2026-12-07). Each
is a PID namespace too: nothing started inside outlives its command. BridgeEnds is the host's side
alone (netns.Bridges), on any Linux."""
import contextlib
import errno
import json
import os
import select
import signal
import socket
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from workbench import lane, netns
from tests import test_workbench as tw  # the module: its test classes would run here too

# What runs inside the namespace in place of `opencode serve`: it listens on the server's port,
# reports what it can reach (as JSON, one line), then echoes one connection on that port and ends
INSIDE = r'''
import errno, json, os, socket, sys
ask = json.loads(sys.argv[1])
srv = socket.socket()
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", ask["serve"]))
srv.listen()
out = {"model": {}, "tcp": {}}
def name(e):
    return errno.errorcode.get(e.errno, str(e.errno)) if e.errno else type(e).__name__
for host in ("127.0.0.1", "::1"):
    try:
        s = socket.create_connection((host, ask["model"]), timeout=20)
        s.sendall(b"ping from " + host.encode())
        out["model"][host] = s.recv(200).decode()
        s.close()
    except OSError as e:
        out["model"][host] = name(e)
for host, port in ask["tcp"]:
    s = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET)
    s.settimeout(20)
    try:
        s.connect((host, port)); out["tcp"][f"{host} {port}"] = "connected"
    except OSError as e:
        out["tcp"][f"{host} {port}"] = name(e)
    finally:
        s.close()
u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
try:
    u.sendto(b"x", ("192.0.2.1", 53)); out["udp"] = "sent"
except OSError as e:
    out["udp"] = name(e)
with open("/proc/self/net/dev") as f:
    out["links"] = [ln.split(":", 1)[0].strip() for ln in f.read().splitlines()[2:] if ":" in ln]
with open("/proc/self/status") as f:
    out["caps"] = [ln.split()[1] for ln in f if ln.startswith("CapEff:")][0]
out["netns"] = os.readlink("/proc/self/ns/net")
print(json.dumps(out), flush=True)
c, _ = srv.accept()
c.sendall(b"echo " + c.recv(100))
c.close()
'''

# A driver stand-in: starts COMMAND (argv[1], JSON) with its stdin a pipe of its own, says the
# command's pid, then waits to be killed
HOLDER = r'''
import json, subprocess, sys, time
p = subprocess.Popen(json.loads(sys.argv[1]), stdin=subprocess.PIPE, stdout=subprocess.PIPE)
print(p.pid, flush=True)
line = p.stdout.readline()
print(line.decode().strip(), flush=True)
while True:
    time.sleep(3600)
'''

# What the command in that case runs: its pid said (as the host sees it: /proc is the host's mount,
# and in its PID namespace its own pid is 2), then it waits forever, its stdin unread
WAITER = "import os, signal\nprint(os.readlink('/proc/self'), flush=True)\nwhile True:\n    signal.pause()\n"

# The client's stand-in, run in a namespace of its own (netns.client_wrap): it dials its one
# address (the server's, through serve.sock) and says what else it can reach, as JSON
CLIENT = r'''
import errno, json, socket, sys
ask = json.loads(sys.argv[1])
out = {"tcp": {}}
c = socket.create_connection(("127.0.0.1", ask["port"]), timeout=30)
c.sendall(b"hello")
out["echo"] = c.recv(100).decode()
c.close()
for host, port in ask["tcp"]:
    s = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET)
    s.settimeout(20)
    try:
        s.connect((host, port)); out["tcp"][f"{host} {port}"] = "connected"
    except OSError as e:
        out["tcp"][f"{host} {port}"] = errno.errorcode.get(e.errno, str(e.errno))
    finally:
        s.close()
with open("/proc/self/net/dev") as f:
    out["links"] = [ln.split(":", 1)[0].strip() for ln in f.read().splitlines()[2:] if ":" in ln]
print(json.dumps(out), flush=True)
'''

# A command that leaves a process behind it the way an agent's code would (the review of
# 2026-12-07): fork, setsid, fork again; the grandchild says its pid (the host's: /proc/self) on
# stdout and holds on; the command exits at once
LEAVER = r'''
import os, signal, sys, time
r, w = os.pipe()
if os.fork() == 0:
    os.setsid()
    if os.fork() == 0:
        os.write(w, os.readlink("/proc/self").encode())
        os.close(w)
        while True:
            signal.pause()
    os._exit(0)
os.close(w)
print(os.read(r, 32).decode(), flush=True)
'''


def gone(pid: int, wait: float = 30) -> bool:
    """Whether process ``pid`` has ended within ``wait`` seconds, on its pidfd (the event, never
    a sleep), reaped when it is this process's (in the tests' PID namespace orphans are ours)."""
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


class Echo:
    """A TCP listener of the test's own on the host's loopback: each connection, on a thread of
    its own, is answered "pong <what it sent>" and counted."""

    def __init__(self, family=socket.AF_INET, host="127.0.0.1"):
        self.sock = socket.socket(family)
        self.sock.bind((host, 0))
        self.sock.listen()
        self.port = self.sock.getsockname()[1]
        self.accepted = 0
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            self.accepted += 1
            threading.Thread(target=self.answer, args=(c,), daemon=True).start()

    @staticmethod
    def answer(c):
        with c:
            with contextlib.suppress(OSError):
                c.sendall(b"pong " + c.recv(200))

    def close(self):
        with contextlib.suppress(OSError):
            self.sock.shutdown(socket.SHUT_RDWR)
        self.sock.close()
        self.thread.join(10)


@unittest.skipUnless(sys.platform.startswith("linux"), "network namespaces are Linux's")
class BridgeEnds(tw.Base):
    """netns.Bridges, the host's side: each end carries its one target and no other, within its
    caps, and close() leaves nothing."""

    def setUp(self):
        super().setUp()
        self.net = Path(self.tmp.name) / "net"
        self.net.mkdir(mode=0o700)

    def echo(self) -> Echo:
        e = Echo()
        self.addCleanup(e.close)
        return e

    def dial(self, name: str) -> socket.socket:
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(30)
        s.connect(str(self.net / name))
        self.addCleanup(s.close)
        return s

    def test_a_model_ends_connections_reach_its_one_target_and_never_another_listener(self):
        # "each end serves only its one target" (the brief, 2026-12-07): the target is fixed when
        # the end is made, never read from the connection
        target, other = self.echo(), self.echo()
        b = netns.Bridges(str(self.net))
        self.addCleanup(b.close)
        b.model(target.port, "127.0.0.1")
        for i in range(3):
            s = self.dial(netns.model_sock(target.port))
            s.sendall(b"hi %d" % i)
            self.assertEqual(s.recv(100), b"pong hi %d" % i)
        self.assertEqual((target.accepted, other.accepted), (3, 0))
        self.assertEqual(sorted(os.listdir(self.net)), [netns.model_sock(target.port)])

    def test_nothing_of_a_turns_bridges_listens_on_the_hosts_network(self):
        # the review of 2026-12-07: the client's listener on the host's loopback was the way a
        # poisoned server's redirect reached the client; the client now dials from a namespace of
        # its own (client_wrap) and Workbench's own POSTs go to serve.sock: Bridges binds no TCP
        b = netns.Bridges(str(self.net))
        self.addCleanup(b.close)
        b.model(self.echo().port, "127.0.0.1")
        self.assertFalse(hasattr(b, "client"))
        self.assertEqual([e.listener.family for e in b.ends], [socket.AF_UNIX])

    def test_a_connection_with_no_byte_either_way_past_idle_secs_is_cut(self):
        # a nit of the review (2026-12-07): idle connections held every slot of an end for the
        # whole turn. The clock moves IDLE_SECS at each look, so the first quiet poll cuts it
        target = socket.socket()
        target.bind(("127.0.0.1", 0))
        target.listen()
        self.addCleanup(target.close)
        port = target.getsockname()[1]
        clock = [0.0]

        def now():
            clock[0] += netns.IDLE_SECS + 1
            return clock[0]
        with mock.patch.object(netns, "_now", now), mock.patch.object(netns, "IDLE_POLL", 0.01):
            b = netns.Bridges(str(self.net))
            self.addCleanup(b.close)
            b.model(port, "127.0.0.1")
            s = self.dial(netns.model_sock(port))
            far, _ = target.accept()
            self.addCleanup(far.close)
            far.settimeout(30)
            self.assertEqual(far.recv(10), b"")          # cut, never a byte sent: the event waited on
            s.settimeout(30)
            self.assertEqual(s.recv(10), b"")

    def test_one_connection_carries_bytes_each_way_until_its_cap_and_is_cut_there(self):
        target = socket.socket()
        target.bind(("127.0.0.1", 0))
        target.listen()
        self.addCleanup(target.close)
        port = target.getsockname()[1]
        with mock.patch.object(netns, "BYTES", 1000):
            b = netns.Bridges(str(self.net))
            self.addCleanup(b.close)
            b.model(port, "127.0.0.1")
            s = self.dial(netns.model_sock(port))
            far, _ = target.accept()
            self.addCleanup(far.close)
            s.sendall(b"x" * 600)
            got = b""
            while len(got) < 600:
                got += far.recv(1000)
            with contextlib.suppress(OSError):
                s.sendall(b"y" * 600)                  # past 1,000 bytes: the connection is cut
            rest = b""
            far.settimeout(30)
            with contextlib.suppress(OSError):
                while chunk := far.recv(1000):
                    rest += chunk
        self.assertEqual(rest, b"")                    # none of the bytes past the cap

    def test_past_parallel_connections_the_next_waits_to_be_accepted_until_one_ends(self):
        target = self.echo()
        with mock.patch.object(netns, "PARALLEL", 2):
            b = netns.Bridges(str(self.net))
            self.addCleanup(b.close)
            b.model(target.port, "127.0.0.1")
        end = b.ends[0]
        held = [socket.socket(socket.AF_UNIX) for _ in range(2)]
        for s in held:
            self.addCleanup(s.close)
            s.connect(str(self.net / netns.model_sock(target.port)))
        third = self.dial(netns.model_sock(target.port))   # in the listen queue: connected, not accepted
        def carried():
            with end.lock:
                return len([th for th in end.threads if th is not end.thread])
        deadline = time.monotonic() + 30
        while carried() < 2 and time.monotonic() < deadline:     # both carried: the event waited on
            time.sleep(0.01)
        self.assertEqual((carried(), end.slots._value), (2, 0))  # and no slot left for the third
        held[0].sendall(b"one")
        self.assertEqual(held[0].recv(100), b"pong one")
        held[0].close()                                     # its connection ends: a slot is free
        third.sendall(b"three")
        self.assertEqual(third.recv(100), b"pong three")   # accepted once a slot was free

    def test_close_ends_every_connection_and_thread_and_takes_its_socket_files(self):
        hold = socket.socket()
        hold.bind(("127.0.0.1", 0))
        hold.listen()
        self.addCleanup(hold.close)
        inside = socket.socket(socket.AF_UNIX)
        inside.bind(str(self.net / netns.SERVE))
        inside.listen()
        self.addCleanup(inside.close)
        b = netns.Bridges(str(self.net))
        b.model(hold.getsockname()[1], "127.0.0.1")
        s = self.dial(netns.model_sock(hold.getsockname()[1]))
        far, _ = hold.accept()                          # carried, and held open from both sides
        self.addCleanup(far.close)
        self.assertTrue(b.close())                      # nothing of it left running
        s.settimeout(30)
        self.assertEqual(s.recv(10), b"")               # its connection ended
        self.assertEqual(os.listdir(self.net), [])      # serve.sock (the relay's) taken too
        self.assertFalse([th for th in threading.enumerate() if th.name.startswith("netns-")])


@unittest.skipUnless(sys.platform.startswith("linux"), "network namespaces are Linux's")
class NamespaceKernel(tw.Base):
    """The namespace asked of the kernel: INSIDE run as a turn's server is (netns.wrap around
    lane.py's wrap), the model's stand-in an Echo on the host's loopback bridged in."""

    @classmethod
    def setUpClass(cls):
        why = netns.probe()
        if why:
            raise unittest.SkipTest(f"this machine makes no network namespace for an unprivileged user: {why}")

    def setUp(self):
        super().setUp()
        self.net = Path(self.tmp.name) / "net"
        self.net.mkdir(mode=0o700)

    def listener(self, family=socket.AF_INET, host="127.0.0.1") -> Echo:
        e = Echo(family, host)
        self.addCleanup(e.close)
        return e

    def inside(self, extra_tcp=()):
        """INSIDE run in the namespace with the model bridged; its report, and what the client,
        in a namespace of its own (client_wrap), got from the server's port and could reach."""
        model, host_side = self.listener(), self.listener()
        try:
            v6 = self.listener(socket.AF_INET6, "::1")
        except OSError:
            v6 = None
        b = netns.Bridges(str(self.net))
        self.addCleanup(b.close)
        b.model(model.port, "127.0.0.1")
        serve = netns.serve_port([model.port])
        # the host's own daemons by their fixed ports (the chat's, emacs-os-mcp's), a listener of
        # the test's own on the host's loopback (either family), and addresses off this machine
        tcp = [["127.0.0.1", 8090], ["127.0.0.1", 8731], ["127.0.0.1", host_side.port], ["192.0.2.1", 443],
               ["1.1.1.1", 443], *([["::1", v6.port]] if v6 else []), *extra_tcp]
        ask = {"serve": serve, "model": model.port, "tcp": tcp}
        cmd = lane.wrap([self.tmp.name], [sys.executable, "-c", INSIDE, json.dumps(ask)])
        proc = subprocess.Popen(netns.wrap(str(self.net), [model.port], serve, cmd), stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        self.addCleanup(tw.kill_group, proc)
        line = proc.stdout.readline()
        self.assertTrue(line, proc.stderr.read().decode(errors="replace")[-2000:] if proc.poll() is not None else "")
        got = json.loads(line)
        # the client's own namespace: a redirect a server answers with can lead it to the host's
        # daemons, the model's server or an address off the machine; none of them is there
        asked = {"port": netns.CLIENT_PORT, "tcp": [["127.0.0.1", host_side.port], ["127.0.0.1", model.port],
                                                     ["127.0.0.1", 8090], ["1.1.1.1", 443]]}
        client = subprocess.run(netns.client_wrap(str(self.net), netns.CLIENT_PORT,
                                                  [sys.executable, "-c", CLIENT, json.dumps(asked)]),
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(client.returncode, 0, client.stderr[-2000:])
        got["client"] = json.loads(client.stdout)
        got["echo"] = got["client"]["echo"]
        self.assertEqual(proc.wait(timeout=60), 0, proc.stderr.read().decode(errors="replace")[-2000:])
        got.update(model_accepted=model.accepted, host_side=host_side.port, v6=v6.port if v6 else None,
                   host_side_accepted=host_side.accepted + (v6.accepted if v6 else 0), relay=proc.pid)
        return got

    def test_inside_only_the_bridged_model_port_connects_never_the_hosts_daemons_or_another_address(self):
        # the brief (2026-12-07): the host's 127.0.0.1:8090 (the chat) and 8731 (emacs-os-mcp), a
        # listener of the test's own on the host, an address off the machine: none is there to
        # reach, by construction, with no Landlock rule asked
        got = self.inside()
        self.assertEqual(got["model"], {"127.0.0.1": "pong ping from 127.0.0.1", "::1": "pong ping from ::1"})
        self.assertEqual(got["model_accepted"], 2)       # both through the bridge, on the host's side
        for where, said in got["tcp"].items():
            host = where.split()[0]
            want = "ECONNREFUSED" if host in ("127.0.0.1", "::1") else "ENETUNREACH"
            self.assertEqual(said, want, where)
        self.assertEqual(got["host_side_accepted"], 0)
        self.assertNotEqual(got["netns"], os.readlink("/proc/self/ns/net"))

    def test_udp_reaches_nothing_and_lo_is_the_one_link(self):
        got = self.inside()
        self.assertEqual(got["udp"], "ENETUNREACH")
        self.assertEqual(got["links"], ["lo"])

    def test_the_client_reaches_the_server_inside_through_the_outward_bridge(self):
        self.assertEqual(self.inside()["echo"], "echo hello")

    def test_the_clients_own_namespace_reaches_the_server_and_nothing_else(self):
        # the review of 2026-12-07: real `opencode run --server` 2.4.1 followed a server's 302 or
        # 307 to any address. In its own namespace the one address that answers is the server's
        got = self.inside()["client"]
        self.assertEqual(got["links"], ["lo"])
        for where, said in got["tcp"].items():
            self.assertEqual(said, "ENETUNREACH" if where.startswith("1.1.1.1") else "ECONNREFUSED", where)

    def test_the_command_runs_with_no_capability_in_its_namespace(self):
        # its uid is the user's, not 0: the exec drops what the namespace gave, so it can't
        # bring a link up or add one
        self.assertEqual(self.inside()["caps"], "0000000000000000")

    def test_the_relay_and_the_command_end_with_a_driver_killed_outright(self):
        # SIGKILL runs no finally: the relay dies with its parent (PR_SET_PDEATHSIG, set after
        # unshare and capset), and lane.py's own with the relay, though its stdin is never read
        b = netns.Bridges(str(self.net))
        self.addCleanup(b.close)
        cmd = netns.wrap(str(self.net), [], netns.SERVE_PORT, lane.wrap([self.tmp.name], [sys.executable, "-c", WAITER]))
        holder = subprocess.Popen([sys.executable, "-c", HOLDER, json.dumps(cmd)], stdout=subprocess.PIPE,
                                  start_new_session=True)
        self.addCleanup(tw.kill_group, holder)
        relay, inner = int(holder.stdout.readline()), int(holder.stdout.readline())
        with open(f"/proc/{relay}/status") as f:
            self.assertIn("CapEff:\t0000000000000000", f.read())   # the relay keeps none either
        os.kill(holder.pid, signal.SIGKILL)
        self.assertTrue(gone(holder.pid))
        self.assertTrue(gone(relay), "the relay outlived its driver")
        self.assertTrue(gone(inner), "the command outlived its relay")

    def left(self, cmd_in_ns) -> tuple[subprocess.Popen, int]:
        """LEAVER run as a turn's command (wrapped by ``cmd_in_ns``), its relay and the pid of
        the setsid'd grandchild it left."""
        proc = subprocess.Popen(cmd_in_ns(lane.wrap([self.tmp.name], [sys.executable, "-c", LEAVER])),
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True)
        self.addCleanup(tw.kill_group, proc)
        line = proc.stdout.readline()
        self.assertTrue(line.strip(), proc.stderr.read().decode(errors="replace")[-2000:] if proc.poll() is not None else "")
        return proc, int(line)

    def test_a_setsid_double_fork_inside_is_gone_once_the_command_ends(self):
        # the review of 2026-12-07: a grandchild that left the server's group outlived the turn,
        # the profile's socket in its reach. The command is the PID namespace's only way to live:
        # its reaper, PID 1 there, ends with it, and the kernel kills the rest
        b = netns.Bridges(str(self.net))
        self.addCleanup(b.close)
        proc, orphan = self.left(lambda cmd: netns.wrap(str(self.net), [], netns.SERVE_PORT, cmd))
        self.assertEqual(proc.wait(timeout=60), 0)
        self.assertTrue(gone(orphan), "a setsid'd grandchild outlived the turn's server")

    def test_a_setsid_double_fork_in_the_clients_namespace_is_gone_too(self):
        b = netns.Bridges(str(self.net))
        self.addCleanup(b.close)
        proc, orphan = self.left(lambda cmd: netns.client_wrap(str(self.net), netns.CLIENT_PORT, cmd))
        self.assertEqual(proc.wait(timeout=60), 0)
        self.assertTrue(gone(orphan), "a setsid'd grandchild outlived the turn's client")

    def test_a_setsid_double_fork_is_gone_when_the_driver_is_killed_outright(self):
        b = netns.Bridges(str(self.net))
        self.addCleanup(b.close)
        cmd = netns.wrap(str(self.net), [], netns.SERVE_PORT, lane.wrap([self.tmp.name], [
            sys.executable, "-c", LEAVER.replace("print(os.read(r, 32).decode(), flush=True)",
                                                 "print(os.read(r, 32).decode(), flush=True)\nsignal.pause()")]))
        holder = subprocess.Popen([sys.executable, "-c", HOLDER, json.dumps(cmd)], stdout=subprocess.PIPE,
                                  start_new_session=True)
        self.addCleanup(tw.kill_group, holder)
        relay, orphan = int(holder.stdout.readline()), int(holder.stdout.readline())
        os.kill(holder.pid, signal.SIGKILL)
        self.assertTrue(gone(holder.pid))
        self.assertTrue(gone(relay), "the relay outlived its driver")
        self.assertTrue(gone(orphan), "a setsid'd grandchild outlived its driver")

    def test_a_terminals_ctrl_c_reaches_the_command_once_and_the_relay_carries_on(self):
        # wb sandbox-run's program in the user's terminal (2026-12-07): ^C goes to the whole
        # foreground group. The relay and the helper ignore it, the reaper never passes it on (the
        # command got it already: twice, a program counting ^C would quit at the first). The
        # reaper's SIGTERM, passed on after, tells the command to say its count and end
        code = ("import os, signal, sys\nn = [0]\nsignal.signal(signal.SIGINT, lambda *a: n.__setitem__(0, n[0] + 1))\n"
                "def end(*a):\n    print(n[0], flush=True)\n    os._exit(0)\nsignal.signal(signal.SIGTERM, end)\n"
                "with open('/proc/self/stat') as f:\n    print(f.read().rsplit(')', 1)[1].split()[1], flush=True)\n"
                "while True:\n    signal.pause()\n")
        b = netns.Bridges(str(self.net))
        self.addCleanup(b.close)
        proc = subprocess.Popen(netns.wrap(str(self.net), [], netns.SERVE_PORT, [sys.executable, "-c", code]),
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True)
        self.addCleanup(tw.kill_group, proc)
        reaper = int(proc.stdout.readline())                  # the command's parent, as the host sees it
        os.killpg(proc.pid, signal.SIGINT)
        os.kill(reaper, signal.SIGTERM)
        self.assertEqual(proc.stdout.readline().strip(), b"1")
        self.assertEqual(proc.wait(timeout=60), 0, proc.stderr.read().decode(errors="replace")[-2000:])

    def test_a_refusal_is_said_on_the_report_descriptor_and_a_commands_own_words_never_are(self):
        # a nit of the review (2026-12-07): a poisoned server could print REFUSED and exit 126,
        # which the turn took for the kernel's word. The relay's own refusal goes on a descriptor
        # nothing of the command holds; a command's 126 and its stderr say nothing there
        r, w = os.pipe()
        refused = subprocess.run(netns.wrap(str(self.net / "missing"), [9], netns.SERVE_PORT, ["true"], report=w),
                                 capture_output=True, text=True, timeout=60, pass_fds=(w,))
        os.close(w)
        with os.fdopen(r) as f:
            said = f.read()
        self.assertEqual(refused.returncode, 126)
        self.assertTrue(said.startswith(netns.REFUSED), said)
        r, w = os.pipe()
        fake = [sys.executable, "-c", f"import sys; print({netns.REFUSED!r} + ' (faked)', file=sys.stderr); sys.exit(126)"]
        faked = subprocess.run(netns.wrap(str(self.net), [], netns.SERVE_PORT, fake, report=w),
                               capture_output=True, text=True, timeout=60, pass_fds=(w,))
        os.close(w)
        with os.fdopen(r) as f:
            self.assertEqual(f.read(), "")              # closed before the command ran, empty
        self.assertEqual(faked.returncode, 126)          # the command's own code, passed on
        self.assertIn("(faked)", faked.stderr)

    def test_a_step_the_kernel_refuses_stops_the_command_before_it_runs(self):
        # never the command on the host's network instead (as lane.py's REFUSED): here the
        # sockets' directory is not there, so the relay can't bind
        marker = Path(self.tmp.name) / "ran"
        cmd = [sys.executable, "-c", f"open({str(marker)!r}, 'w')"]
        r = subprocess.run(netns.wrap(str(self.net / "missing"), [9], netns.SERVE_PORT, cmd),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 126)
        self.assertIn(netns.REFUSED, r.stderr)
        self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()
