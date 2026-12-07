"""A sandboxed conversation's agent in a network namespace of its own (Phase 3b of the 2026-12-06
plan, built 2026-12-07): nothing but its own loopback, the model's endpoint bridged in over a UNIX
socket and its OpenCode server's port bridged out the same way.

    python3 -I -S netns.py --net DIR --port P [--port P ...] --serve-port S -- COMMAND...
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
  the server listens on inside (fixed: the namespace is the turn's alone), which Bridges'
  listener on the host's loopback carries the client (`opencode run --server`) to.

UNIX sockets named in the file system cross network namespaces; abstract ones don't. DIR is the
backing task's `net/`, 0700, which no lane reads or writes: the relay reaches it before the lane
is drawn. Each end carries one target and no other, PARALLEL connections at most (more wait in the
listen queue) and BYTES each way on one connection. A kernel that refuses any step stops COMMAND
before it runs: REFUSED on stderr and exit 126, as lane.py does, never COMMAND on the host's
network. `--probe` makes the namespace and asks its loopback (context.profile_net_closed, once a
boot). Only the standard library, and nothing of the package: it runs as a file, as lane.py does.
"""
from __future__ import annotations

import contextlib
import ctypes
import errno
import fcntl
import os
import signal
import socket
import struct
import subprocess
import sys
import threading
import time

CLONE_NEWUSER, CLONE_NEWNET = 0x10000000, 0x40000000
SIOCGIFFLAGS, SIOCSIFFLAGS, IFF_UP = 0x8913, 0x8914, 0x1
PR_SET_PDEATHSIG = 1
CAP_V3 = 0x20080522                 # _LINUX_CAPABILITY_VERSION_3: two 32-bit words each
SERVE = "serve.sock"                # DIR's socket the client's connections come in by
SERVE_PORT = 4096                   # the server's port inside, or the next no model port takes
PARALLEL = 32                       # connections one end carries at once; more wait to be accepted
BYTES = 1 << 30                     # bytes one connection carries each way: a runaway is cut there
CHUNK = 65536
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


def wrap(net: str, ports, serve: int, cmd: list[str]) -> list[str]:
    """The command that runs ``cmd`` (lane.py's, already wrapped) in a namespace of its own, with
    model ports ``ports`` bridged in through ``net`` and the server's port ``serve`` out."""
    return [sys.executable, "-I", "-S", os.path.abspath(__file__), "--net", net,
            *(a for p in sorted(set(ports)) for a in ("--port", str(int(p)))),
            "--serve-port", str(int(serve)), "--", *cmd]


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


def drop_caps() -> None:
    """Every capability the namespace gave this process, dropped: what it needed (`lo`, a low
    port's bind) is done, and the relay keeps none while the lane's server runs beside it."""
    hdr = struct.pack("=Ii", CAP_V3, 0)
    data = ctypes.create_string_buffer(24)  # effective, permitted, inheritable: twice, all zero
    if _libc().capset(hdr, data) != 0:
        raise OSError(ctypes.get_errno(), "capset")


def die_with_parent() -> None:
    """The kernel kills this process when the one that started it dies, even by SIGKILL: set
    after the namespace and capset, which change credentials and may clear it."""
    parent = os.getppid()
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
            back = threading.Thread(target=_pump, args=(peer, conn), name="netns-pump", daemon=True)
            back.start()
            _pump(conn, peer)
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


def _pump(src: socket.socket, dst: socket.socket) -> None:
    """``src``'s bytes to ``dst`` until its end (passed on as a half-close) or BYTES; an error
    or the cap ends both ways."""
    carried = 0
    try:
        while True:
            data = src.recv(CHUNK)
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
    UNIX socket the relay inside dials, carried on to the model's one address; and a listener on
    the host's 127.0.0.1 for the client, carried to the relay's serve.sock. close() ends them and
    takes their socket files with them."""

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

    def client(self) -> int:
        """A listener on the host's 127.0.0.1 (its port returned) carried to DIR/serve.sock."""
        lst = listen_tcp(socket.AF_INET, "127.0.0.1", 0)
        self.ends.append(End(lst, dial_unix(at(self.dirfd, SERVE))).start())
        return lst.getsockname()[1]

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
def _inside(net: str, ports: list[int], serve: int) -> list[End]:
    """The namespace entered and the relay's ends bound (not yet started)."""
    enter()
    dirfd = os.open(net, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
    ends = []
    for port in ports:
        dial = dial_unix(at(dirfd, model_sock(port)))
        for family, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
            try:
                ends.append(End(listen_tcp(family, host, port), dial))
            except OSError as e:
                # a kernel with IPv6 off has no ::1: OpenCode then dials 127.0.0.1 alone
                if family == socket.AF_INET6 and e.errno in (errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT):
                    continue
                raise
    ends.append(End(listen_unix(at(dirfd, SERVE)), dial_tcp("127.0.0.1", serve)))
    drop_caps()
    return ends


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
        drop_caps()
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
    net, ports, serve = pick("--net")[0], sorted({int(p) for p in pick("--port")}), int(pick("--serve-port")[0])
    try:
        ends = _inside(net, ports, serve)
        die_with_parent()
    except (OSError, AttributeError) as e:  # never COMMAND on the host's network instead
        print(f"{REFUSED} ({e}); not running {cmd[0]}", file=sys.stderr, flush=True)
        return 126
    child = os.fork()
    if child == 0:  # the listeners and DIR's descriptor are close-on-exec
        try:
            os.execvp(cmd[0], cmd)
        except OSError as e:
            os.write(2, f"workbench netns: can't run {cmd[0]} ({e.strerror})\n".encode())
            os._exit(127)
    # A terminal's ^C or ^\ reaches the whole foreground group (wb sandbox-run's program runs in
    # the user's terminal, 2026-12-07): COMMAND decides what it means, and the relay carries on
    # until COMMAND ends, never dying first with a traceback and cutting its connections. Set after
    # the fork, so COMMAND keeps the default handlers (an ignored signal would survive its exec).
    for sig in (signal.SIGINT, signal.SIGQUIT):
        signal.signal(sig, signal.SIG_IGN)
    # the server alone holds the turn's pipes: its stdin's end ends it, its stdout's its reader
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
    code = os.waitstatus_to_exitcode(status)
    return 128 - code if code < 0 else code


if __name__ == "__main__":
    # not sys.exit: a thread still carrying a connection is not waited for
    _code = main(sys.argv[1:])
    for _f in (sys.stdout, sys.stderr):
        with contextlib.suppress(OSError, ValueError):
            _f.flush()
    os._exit(_code)
