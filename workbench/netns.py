"""A sandboxed conversation's agent in a network namespace of its own (Phase 3b of the 2026-12-06
plan, built 2026-12-07): nothing but its own loopback, the model's endpoint bridged in over a UNIX
socket and its OpenCode server's port bridged out the same way.

    python3 -I -S netns.py --net DIR --port P [--port P ...] --serve-port S [--report FD] -- COMMAND...
    python3 -I -S netns.py --net DIR --client-port C [--report FD] -- COMMAND...
    python3 -I -S netns.py --probe

The allow-only lane (lane.py's `--only-ports`) refuses a TCP connect to every port but the model's,
yet its rule sees the port alone, never the address, and UDP is outside it: an agent that holds
the user's mail may have neither. Here the turn's OpenCode server runs where there is no network
at all: an unprivileged user and network namespace (unshare(2) through ctypes, as os.unshare is
3.12+), its uid and gid mapped to themselves, `lo` brought up, and no other interface. So every
address but 127.0.0.1 and ::1 is unreachable (ENETUNREACH), and on loopback only what this file
listens on answers: the host's daemons (the chat's port, emacs-os-mcp's, an Ollama) are in another
namespace. UDP, ICMP and raw sockets reach nothing either; lane.py's seccomp rules stay all the
same (defence in depth).

The order is the run of 2026-12-07 (~/.cache/wb-passdown/sandbox/3b/probe.md): the namespace
first, in a process with one thread (unshare refuses a second), then this file's listeners bound,
then every capability the namespace gave dropped, then a fork whose child execs COMMAND, which is
lane.py's: no-new-privileges, Landlock and seccomp, then `opencode serve`. Its uid is the user's,
not 0, so its exec drops the namespace's capabilities too: it can't change `lo` or add a link.
This process stays in the namespace as the relay, outside the lane (it runs this file alone and
connects only to its two fixed places), and ends when COMMAND does, or with its parent:

- each `--port P` (the loopback model server's port, or the keyhole's: runner.profile_ports):
  a listener on 127.0.0.1:P and [::1]:P (OpenCode may resolve `localhost` either way) whose every
  connection is carried to the UNIX socket `DIR/m<P>.sock`, which the turn's other end (Bridges,
  in Workbench's own process) carries on to the model's one address;
- the UNIX socket `DIR/serve.sock`, whose every connection is carried to 127.0.0.1:S, the port
  the server listens on inside (fixed: the namespace is the turn's alone);
- with `--client-port C` instead (the client's own namespace, the review of 2026-12-07): a listener
  on 127.0.0.1:C whose every connection is carried to `DIR/serve.sock`, so `opencode run --server
  http://127.0.0.1:C` reaches the server and nothing else. Outside, real OpenCode 2.4.1's client
  followed a 302 or 307 to any address a poisoned server named; here no address but that one
  answers. Nothing of a turn listens on the host's network at all.

Each namespace is a PID namespace too (the review of 2026-12-07: a setsid'd double fork outlived the
turn, with the profile's socket in reach): COMMAND's parent is a small reaper, PID 1 there, which
passes SIGTERM, SIGINT and SIGHUP on, reaps what is left to it and ends when COMMAND does, and the
kernel then kills every process left in the namespace, whatever it did to leave its group.

UNIX sockets named in the file system cross network namespaces; abstract ones don't. DIR is the
backing task's `net/`, 0700, which no lane reads or writes: the relay reaches it before the lane
is drawn. Each end carries one target and no other, PARALLEL connections at most (more wait in the
listen queue), BYTES each way on one connection, and none idle past IDLE_SECS. A kernel that
refuses any step stops COMMAND before it runs: REFUSED on stderr and exit 126, as lane.py does,
never COMMAND on the host's network; and with `--report FD`, REFUSED on that descriptor too, which
only this process holds (closed before COMMAND runs): a server's stderr and exit code are its own
to fake, so the turn trusts that line alone (the review of 2026-12-07). `--probe` makes the
namespaces and asks the loopback (context.profile_net_closed, once a boot). Only the standard
library, and nothing of the package: it runs as a file, as lane.py does.
"""
from __future__ import annotations

import contextlib
import ctypes
import errno
import fcntl
import os
import select
import signal
import socket
import struct
import subprocess
import sys
import threading
import time

CLONE_NEWUSER, CLONE_NEWNET, CLONE_NEWPID = 0x10000000, 0x40000000, 0x20000000
SIOCGIFFLAGS, SIOCSIFFLAGS, IFF_UP = 0x8913, 0x8914, 0x1
PR_SET_PDEATHSIG = 1
CAP_V3 = 0x20080522                 # _LINUX_CAPABILITY_VERSION_3: two 32-bit words each
SERVE = "serve.sock"                # DIR's socket the client's connections come in by
SERVE_PORT = 4096                   # the server's port inside, or the next no model port takes
# What the client dials in its own namespace (`--client-port`): a privileged port (the relay binds
# it there before it drops its capabilities) and not one fetch refuses, so a client run by mistake
# outside the namespace finds nothing of an unprivileged user's on this machine at that address
# (4096, OpenCode's own `serve` default, would have been the user's server: 2026-12-07)
CLIENT_PORT = 1023
PARALLEL = 32                       # connections one end carries at once; more wait to be accepted
BYTES = 1 << 30                     # bytes one connection carries each way: a runaway is cut there
CHUNK = 65536
# a bridged connection with no byte either way this long is cut: 64 idle ones held every slot of
# the model's end for the whole turn (a nit of the review, 2026-12-07). Long: a slow GPU's prefill
# of a long prompt sends nothing back for minutes, and its keyhole holds a provider's limit 300 s
IDLE_SECS = 1800
IDLE_POLL = 30                      # how often a quiet connection looks at its clock
_now = time.monotonic               # that clock (a test's to move)
TERMINAL_SIGNALS = (signal.SIGINT, signal.SIGQUIT)  # a terminal's ^C and ^\: COMMAND's alone
DIAL_SECS = 10                      # an end's connect to its target
CLOSE_SECS = 5                      # close() waits this long, at most, for its threads to end
PROBE_SECS = 20                     # `--probe` as context runs it
REFUSED = "workbench netns: the kernel refused the agent's network namespace"
# What says a machine refuses an unprivileged user a namespace, and the way out, in the order
# asked: Debian's switch (before 6.x), Ubuntu 24.04's AppArmor rule (the namespace is made, but
# with no capability in it, so `lo` stays down), and a limit of zero
SYSCTLS = (
    ("/proc/sys/kernel/unprivileged_userns_clone", "0",
     "sudo sysctl -w kernel.unprivileged_userns_clone=1"),
    ("/proc/sys/kernel/apparmor_restrict_unprivileged_userns", "1",
     "sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0, or an AppArmor profile that "
     "lets this Python make one"),
    ("/proc/sys/user/max_user_namespaces", "0", "sudo sysctl -w user.max_user_namespaces=1000"),
    ("/proc/sys/user/max_net_namespaces", "0", "sudo sysctl -w user.max_net_namespaces=1000"))
BOOT_ID = "/proc/sys/kernel/random/boot_id"


def model_sock(port: int) -> str:
    """DIR's socket for model port ``port``."""
    return f"m{int(port)}.sock"


def serve_port(ports) -> int:
    """The server's port inside: SERVE_PORT, or the next one no bridged model port takes."""
    return next(p for p in range(SERVE_PORT, SERVE_PORT + 64) if p not in set(ports))


def at(dirfd: int, name: str) -> str:
    """``name`` in the directory held by ``dirfd``, as a path short enough for a socket's
    (108 bytes: a state directory deep in a home, or a test's temp one, is longer)."""
    return f"/proc/self/fd/{dirfd}/{name}"


def wrap(net: str, ports, serve: int, cmd: list[str], report: int | None = None) -> list[str]:
    """The command that runs ``cmd`` (lane.py's, already wrapped) in a namespace of its own, with
    model ports ``ports`` bridged in through ``net`` and the server's port ``serve`` out;
    ``report``, a descriptor the caller passes on, gets REFUSED alone."""
    return [sys.executable, "-I", "-S", os.path.abspath(__file__), "--net", net,
            *(a for p in sorted(set(ports)) for a in ("--port", str(int(p)))),
            "--serve-port", str(int(serve)), *(("--report", str(int(report))) if report is not None else ()),
            "--", *cmd]


def client_wrap(net: str, port: int, cmd: list[str], report: int | None = None) -> list[str]:
    """The command that runs ``cmd`` (the client, `opencode run --server http://127.0.0.1:<port>`,
    in its lane) in a namespace of its own whose one address is ``port`` on its loopback, carried
    to the turn's server through ``net``'s serve.sock: a redirect the server answers with leads
    nowhere else (the review of 2026-12-07)."""
    return [sys.executable, "-I", "-S", os.path.abspath(__file__), "--net", net,
            "--client-port", str(int(port)), *(("--report", str(int(report))) if report is not None else ()),
            "--", *cmd]


# ---- what a machine allows ---------------------------------------------------------------------
def key() -> str:
    """What a probe's verdict holds for: this boot, and the switches that decide it (a user who
    turns one changes the key, and is asked again)."""
    parts = []
    for path in (BOOT_ID, *(s[0] for s in SYSCTLS)):
        try:
            with open(path) as f:
                parts.append(f.read().strip())
        except OSError:
            parts.append("-")
    return "|".join(parts)


def refusal(said: str = "") -> tuple[str, str]:
    """(what is missing, its fix) for a machine whose probe failed: the switch that refuses it,
    else what the kernel said (``said``, the probe's own line)."""
    for path, bad, fix in SYSCTLS:
        try:
            with open(path) as f:
                value = f.read().strip()
        except OSError:
            continue
        if value == bad:
            name = path[len("/proc/sys/"):].replace("/", ".")
            return f"{name} is {bad}, which refuses an unprivileged user a network namespace", fix
    return (f"this kernel refused an unprivileged user a network namespace: {said[:200] or 'no reason given'}",
            "a kernel that allows user namespaces")


def probe(timeout: float = PROBE_SECS) -> str:
    """Whether this machine makes the namespace: "" when a fresh `--probe` made it and its
    loopback answered, else the probe's last line."""
    try:
        r = subprocess.run([sys.executable, "-I", "-S", os.path.abspath(__file__), "--probe"],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
                           timeout=timeout)
    except (OSError, subprocess.SubprocessError) as e:
        return f"the probe didn't run: {type(e).__name__}"
    if r.returncode == 0 and r.stdout.strip() == "ok":
        return ""
    return (r.stderr.strip().splitlines() or [f"exit {r.returncode}"])[-1]


# ---- the namespace -----------------------------------------------------------------------------
def _libc():
    return ctypes.CDLL(None, use_errno=True)


def _write(path: str, text: str) -> None:
    with open(path, "w") as f:
        f.write(text)


def enter() -> None:
    """This process into a user and network namespace of its own, its ids its own, `lo` up."""
    libc = _libc()
    uid, gid = os.geteuid(), os.getegid()
    if libc.unshare(ctypes.c_int(CLONE_NEWUSER | CLONE_NEWNET)) != 0:
        raise OSError(ctypes.get_errno(), "unshare")
    with contextlib.suppress(FileNotFoundError):  # before 3.19: gid_map needs no setgroups rule
        _write("/proc/self/setgroups", "deny")
    _write("/proc/self/uid_map", f"{uid} {uid} 1\n")
    _write("/proc/self/gid_map", f"{gid} {gid} 1\n")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        flags = struct.unpack("16sH22x", fcntl.ioctl(s, SIOCGIFFLAGS, struct.pack("16sH22x", b"lo", 0)))[1]
        fcntl.ioctl(s, SIOCSIFFLAGS, struct.pack("16sH22x", b"lo", flags | IFF_UP))


def new_pids() -> None:
    """This process's next child the first process (pid 1) of a PID namespace of its own. Never
    the relay's: a process that unshared one can't start a thread any more (the kernel refuses
    CLONE_THREAD while its children's PID namespace isn't its own), and the relay's ends are
    threads. So a helper the relay forks makes it (_helper)."""
    if _libc().unshare(ctypes.c_int(CLONE_NEWPID)) != 0:
        raise OSError(ctypes.get_errno(), "unshare(CLONE_NEWPID)")


def drop_caps() -> None:
    """Every capability the namespace gave this process, dropped: what it needed (`lo`, a low
    port's bind) is done, and the relay keeps none while the lane's server runs beside it."""
    hdr = struct.pack("=Ii", CAP_V3, 0)
    data = ctypes.create_string_buffer(24)  # effective, permitted, inheritable: twice, all zero
    if _libc().capset(hdr, data) != 0:
        raise OSError(ctypes.get_errno(), "capset")


def die_with_parent(parent: int | None = None) -> None:
    """The kernel kills this process when the one that started it dies, even by SIGKILL: set
    after the namespace and capset, which change credentials and may clear it. ``parent``: the
    parent's pid as this process sees it (a PID namespace's first process sees 0)."""
    parent = os.getppid() if parent is None else parent
    if _libc().prctl(PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl")
    if os.getppid() != parent:
        os._exit(1)


def listen_tcp(family: int, host: str, port: int) -> socket.socket:
    s = socket.socket(family, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if family == socket.AF_INET6:
            s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        s.bind((host, port))
        s.listen(PARALLEL)
        return s
    except BaseException:
        s.close()
        raise


def listen_unix(path: str) -> socket.socket:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.bind(path)
        s.listen(PARALLEL)
        return s
    except BaseException:
        s.close()
        raise


def dial_unix(path: str):
    def dial() -> socket.socket:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.settimeout(DIAL_SECS)
            s.connect(path)
            s.settimeout(None)
            return s
        except BaseException:
            s.close()
            raise
    return dial


def dial_tcp(host: str, port: int):
    def dial() -> socket.socket:
        s = socket.create_connection((host, port), timeout=DIAL_SECS)
        s.settimeout(None)
        return s
    return dial


# ---- one end of a bridge -----------------------------------------------------------------------
class End:
    """A listener whose every connection is carried to its one target (``dial``) and back, each
    on a thread of its own: PARALLEL at once (the rest wait in the listen queue), BYTES each way
    on one. close() ends the listener and every connection it carries."""

    def __init__(self, listener: socket.socket, dial):
        self.listener, self.dial = listener, dial
        self.slots = threading.BoundedSemaphore(PARALLEL)
        self.live: set[socket.socket] = set()
        self.lock = threading.Lock()
        self.closed = False
        self.thread = threading.Thread(target=self._accept, name="netns-end", daemon=True)
        self.threads: set[threading.Thread] = {self.thread}  # what close() waits for

    def start(self) -> "End":
        self.thread.start()
        return self

    def _accept(self) -> None:
        while True:
            self.slots.acquire()
            try:
                conn, _ = self.listener.accept()
            except OSError:  # closed
                self.slots.release()
                return
            th = threading.Thread(target=self._carry, args=(conn,), name="netns-conn", daemon=True)
            with self.lock:
                self.threads.add(th)
            try:
                th.start()
            except RuntimeError:  # no thread to be had: refused, as a full queue would be
                with self.lock:
                    self.threads.discard(th)
                conn.close()
                self.slots.release()

    def _keep(self, *socks) -> bool:
        with self.lock:
            if self.closed:
                return False
            self.live.update(socks)
            return True

    def _carry(self, conn: socket.socket) -> None:
        peer = None
        try:
            try:
                peer = self.dial()
            except OSError:
                return  # its target is not there: the connection ends, as a refused one does
            if not self._keep(conn, peer):
                return
            last = [_now()]  # the connection's last byte, either way: its idle clock
            back = threading.Thread(target=_pump, args=(peer, conn, last), name="netns-pump", daemon=True)
            back.start()
            _pump(conn, peer, last)
            back.join()
        finally:
            with self.lock:
                self.live.discard(conn)
                self.live.discard(peer)
                self.threads.discard(threading.current_thread())
            for s in (conn, peer):
                if s is not None:
                    s.close()
            self.slots.release()

    def close(self) -> None:
        with self.lock:
            self.closed = True
            live = list(self.live)
        with contextlib.suppress(OSError):
            self.listener.shutdown(socket.SHUT_RDWR)  # wakes accept() on Linux
        self.listener.close()
        for s in live:
            with contextlib.suppress(OSError):
                s.shutdown(socket.SHUT_RDWR)

    def join(self, deadline: float) -> bool:
        """Wait, until ``deadline`` (time.monotonic's), for every thread of this end to end:
        whether none is left. One still dialing its target ends at DIAL_SECS."""
        while True:
            with self.lock:
                left = [th for th in self.threads if th.is_alive()]
            if not left:
                return True
            if (wait := deadline - time.monotonic()) <= 0:
                return False
            left[0].join(wait)


def _pump(src: socket.socket, dst: socket.socket, last: list | None = None) -> None:
    """``src``'s bytes to ``dst`` until its end (passed on as a half-close) or BYTES; an error,
    the cap, or IDLE_SECS with no byte either way (``last``, the connection's clock, both pumps')
    ends both ways."""
    carried = 0
    last = last if last is not None else [_now()]
    poll = select.poll()  # never select(): a driver's descriptors may pass FD_SETSIZE
    poll.register(src, select.POLLIN | select.POLLHUP | select.POLLERR)
    try:
        while True:
            if not poll.poll(int(IDLE_POLL * 1000)):
                if _now() - last[0] > IDLE_SECS:
                    break
                continue
            data = src.recv(CHUNK)
            last[0] = _now()
            if not data:
                dst.shutdown(socket.SHUT_WR)
                return
            carried += len(data)
            if carried > BYTES:
                break
            dst.sendall(data)
    except OSError:
        pass
    for s in (src, dst):
        with contextlib.suppress(OSError):
            s.shutdown(socket.SHUT_RDWR)


class Bridges:
    """A turn's ends on the host (Workbench's own process, no lane): for each model port, the
    UNIX socket the relay inside dials, carried on to the model's one address (the turn's
    keyhole). Nothing listens on the host's network: the client dials the server from a
    namespace of its own (client_wrap), and Workbench's own requests go to serve.sock itself.
    close() ends them and takes their socket files, serve.sock too, with them."""

    def __init__(self, net: str):
        self.net = net
        self.dirfd = os.open(net, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
        self.ends: list[End] = []
        self.names: list[str] = []

    def model(self, port: int, host: str) -> None:
        """Connections on DIR/m<port>.sock carried to ``host``:``port`` and nowhere else."""
        name = model_sock(port)
        self.ends.append(End(listen_unix(at(self.dirfd, name)), dial_tcp(host, int(port))).start())
        self.names.append(name)

    def close(self) -> bool:
        """Every end closed and its threads waited for (CLOSE_SECS at most), their socket files
        removed: whether nothing of them is left running."""
        for end in self.ends:
            end.close()
        deadline = time.monotonic() + CLOSE_SECS
        ended = all([end.join(deadline) for end in self.ends])
        for name in (*self.names, SERVE):
            with contextlib.suppress(OSError):
                os.unlink(at(self.dirfd, name))
        with contextlib.suppress(OSError):
            os.close(self.dirfd)
        return ended


# ---- the relay inside --------------------------------------------------------------------------
def _inside(net: str, ports: list[int], serve: int | None, client: int | None = None) -> list[End]:
    """The namespace entered and the relay's ends bound (not yet started): a server's (``ports``
    in, ``serve`` out), or a client's (``client``: its one address, carried to serve.sock)."""
    enter()
    dirfd = os.open(net, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
    ends = []
    inward = [(port, dial_unix(at(dirfd, model_sock(port)))) for port in ports]
    if client is not None:
        inward.append((client, dial_unix(at(dirfd, SERVE))))
    for port, dial in inward:
        for family, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
            try:
                ends.append(End(listen_tcp(family, host, port), dial))
            except OSError as e:
                # a kernel with IPv6 off has no ::1: OpenCode then dials 127.0.0.1 alone
                if family == socket.AF_INET6 and e.errno in (errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT):
                    continue
                raise
    if serve is not None:
        ends.append(End(listen_unix(at(dirfd, SERVE)), dial_tcp("127.0.0.1", serve)))
    return ends


def _code(status: int) -> int:
    code = os.waitstatus_to_exitcode(status)
    return 128 - code if code < 0 else code


def _refuse(report: int | None, cmd: list[str], e: BaseException) -> int:
    """REFUSED said (stderr, and ``report`` when given), 126: COMMAND never runs."""
    line = f"{REFUSED} ({e}); not running {cmd[0]}"
    print(line, file=sys.stderr, flush=True)
    if report is not None:  # the one word the turn trusts: nothing of COMMAND's holds this descriptor
        with contextlib.suppress(OSError):
            os.write(report, (line + "\n").encode())
    return 126


def _helper(cmd: list[str], shut: list[int], report: int | None) -> None:
    """The relay's child (never returns): the PID namespace made (new_pids), every capability
    dropped, the relay's listeners closed, then its own child, the reaper, PID 1 there (_reap);
    it waits for that one and ends with its code. ``report`` closed once all of it held."""
    try:
        for fd in shut:
            with contextlib.suppress(OSError):
                os.close(fd)
        new_pids()
        drop_caps()
        die_with_parent()
    except (OSError, AttributeError) as e:
        os._exit(_refuse(report, cmd, e))
    if report is not None:
        with contextlib.suppress(OSError):
            os.close(report)
    for sig in TERMINAL_SIGNALS:  # as the relay (main): the command's to take; it resets them (_reap)
        signal.signal(sig, signal.SIG_IGN)
    child = os.fork()
    if child == 0:
        _reap(cmd)
    null = os.open(os.devnull, os.O_RDWR)  # the command alone holds the turn's pipes
    for fd in (0, 1):
        os.dup2(null, fd)
    os.close(null)
    while True:
        try:
            _, status = os.waitpid(child, 0)
            break
        except InterruptedError:
            continue
    os._exit(_code(status))


def _reap(cmd: list[str]) -> None:
    """PID 1 of the namespace (never returns): COMMAND forked and exec'd, the signals a stop
    sends passed on to it (PID 1 gets only those it handles), every orphan reaped, and its end
    COMMAND's: once it exits, the kernel kills whatever is left in the namespace (a setsid'd
    double fork included). A terminal's ^C and ^\\ are never passed on: the terminal sends them
    to its whole foreground group, COMMAND with it, and passed on too it got each twice."""
    try:
        die_with_parent(parent=0)  # the helper is in the namespace's parent: seen as pid 0 here
    except OSError:
        os._exit(1)
    child = os.fork()
    if child == 0:
        for sig in (signal.SIGTERM, signal.SIGHUP, *TERMINAL_SIGNALS):  # an ignored one survives exec
            signal.signal(sig, signal.SIG_DFL)
        try:
            os.execvp(cmd[0], cmd)
        except OSError as e:
            os.write(2, f"workbench netns: can't run {cmd[0]} ({e.strerror})\n".encode())
            os._exit(127)

    def passed(sig, _frame):
        with contextlib.suppress(OSError):
            os.kill(child, sig)
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, passed)
    # the command alone holds the turn's pipes: their ends are its own
    null = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1):
        os.dup2(null, fd)
    os.close(null)
    while True:
        try:
            pid, status = os.waitpid(-1, 0)
        except ChildProcessError:
            os._exit(1)
        if pid == child:
            os._exit(_code(status))


def _probe() -> int:
    try:
        enter()
        with listen_tcp(socket.AF_INET, "127.0.0.1", 0) as lst, \
                socket.create_connection(lst.getsockname(), timeout=5) as c:
            a, _ = lst.accept()
            with a:
                c.sendall(b"x")
                if a.recv(1) != b"x":
                    raise OSError(errno.EIO, "its loopback carried nothing")
        with open("/proc/self/net/dev") as f:
            links = [ln.split(":", 1)[0].strip() for ln in f.read().splitlines()[2:] if ":" in ln]
        if links != ["lo"]:
            raise OSError(errno.EEXIST, f"links besides lo: {len(links) - 1}")
        new_pids()
        drop_caps()
        first = os.fork()  # the PID namespace's first process: pid 1 there
        if first == 0:
            os._exit(0 if os.getpid() == 1 else 3)
        if _code(os.waitpid(first, 0)[1]) != 0:
            raise OSError(errno.ESRCH, "no PID namespace of its own")
    except (OSError, AttributeError) as e:
        print(f"{type(e).__name__}: {e}", file=sys.stderr)
        return 1
    print("ok")
    return 0


def main(argv: list[str]) -> int:
    if argv == ["--probe"]:
        return _probe()
    sep = argv.index("--")
    pick = lambda flag: [argv[i + 1] for i in range(sep) if argv[i] == flag]  # noqa: E731
    cmd = argv[sep + 1:]
    net, ports = pick("--net")[0], sorted({int(p) for p in pick("--port")})
    serve = int(pick("--serve-port")[0]) if pick("--serve-port") else None
    client = int(pick("--client-port")[0]) if pick("--client-port") else None
    report = int(pick("--report")[0]) if pick("--report") else None
    try:
        if (serve is None) == (client is None):
            raise OSError(errno.EINVAL, "one of --serve-port and --client-port")
        ends = _inside(net, ports, serve, client)
        die_with_parent()
    except (OSError, AttributeError) as e:  # never COMMAND on the host's network instead
        return _refuse(report, cmd, e)
    child = os.fork()
    if child == 0:  # the listeners and DIR's descriptor are close-on-exec, and the helper closes them
        _helper(cmd, [e.listener.fileno() for e in ends], report)
    try:
        drop_caps()  # the relay's own: it keeps none while the lane's server runs beside it
    except (OSError, AttributeError) as e:
        with contextlib.suppress(OSError):
            os.kill(child, signal.SIGKILL)
        os.waitpid(child, 0)
        return _refuse(report, cmd, e)
    if report is not None:  # nothing to say: closed before anything of COMMAND's can run
        with contextlib.suppress(OSError):
            os.close(report)
    # A terminal's ^C or ^\ reaches the whole foreground group (wb sandbox-run's program runs in
    # the user's terminal, 2026-12-07): COMMAND decides what it means, and the relay carries on
    # until COMMAND ends, never dying first with a traceback and cutting its connections. Set after
    # the fork; the helper ignores them too, and the reaper resets them for COMMAND (_reap)
    for sig in TERMINAL_SIGNALS:
        signal.signal(sig, signal.SIG_IGN)
    # the helper, the reaper and the command alone hold the turn's pipes: their ends end it
    null = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1):
        os.dup2(null, fd)
    os.close(null)
    for end in ends:
        end.start()
    while True:
        try:
            _, status = os.waitpid(child, 0)
            break
        except InterruptedError:
            continue
    return _code(status)


if __name__ == "__main__":
    # not sys.exit: a thread still carrying a connection is not waited for
    _exit = main(sys.argv[1:])
    for _f in (sys.stdout, sys.stderr):
        with contextlib.suppress(OSError, ValueError):
            _f.flush()
    os._exit(_exit)
