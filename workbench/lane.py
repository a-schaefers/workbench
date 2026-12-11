"""The agent writes only inside its lane, enforced by the kernel where it can be: Linux Landlock, or
macOS Seatbelt (sandbox-exec).

The runner starts OpenCode through this file (`python -I lane.py --write DIR... -- opencode ...`),
which restricts itself and then execs the command, so OpenCode, its shell and everything that runs
in it (make, an interpreter, a test suite, the MCP server) inherit the limit. Writes are handled,
and reading files when `--read` names what may be read (context.py: everything but the places
credentials live; running a program reads it, so it must be readable too). Where the kernel can
(ABI 9, ABI 6), it also refuses connecting to a UNIX socket made outside the lane (the session
bus, the SSH and GPG agents: `--unix` names the places that may), an abstract socket, or a signal
to a process outside it (the runner, other tasks, Claude Code). From ABI 4 it refuses a TCP connect
to each `--deny-port` (context.deny_ports: local daemons that take commands, a debugger's port),
on any address: Landlock only allows ports, so every other port gets a rule; its rule sees TCP
sockets only, so a seccomp filter refuses making an MPTCP or SMC one then, and io_uring (which
makes sockets past the filter), as a kernel without them does. A lane may instead name the
only ports it connects to (`--only-ports`, each `--only-port`; context.profile_lane, a sandboxed
conversation's, 2026-12-07): those get the rules and every other port is refused, and so may it
name the least Landlock version it can be drawn with (`--need-abi`), and have listing a
directory outside its read lane refused as reading a file there is (`--no-list`). None of the
three is ever dropped: a kernel that cannot hold one (no Landlock, an older ABI) stops the
command, exit 126, as a refused lane does; on Seatbelt they draw the SEALED profile (`sealed`,
below) or nothing. Such a
lane's seccomp filter is strict too: an IPv4 or IPv6 socket is TCP or nothing (no UDP, ICMP,
SCTP or raw socket: the port rule sees none of them), and no family but UNIX, IPv4, IPv6 and
netlink. Else listing directories, binding and the rest of the network (UDP) stay as they
were. Landlock doesn't cover metadata: chmod,
chown, utimes and xattrs on a file outside the lane still succeed. A write or a denied connect
fails with "Permission denied", and the agent asks Claude for the directory (`wb allow --path`)
or the port (`wb allow --port`). context.py decides the lane; OpenCode's own
`external_directory` rule keeps its file tools to it as well.

On macOS (#1194) the same entry point execs `/usr/bin/sandbox-exec` with a profile drawn fresh
from the same lists (`profile`): writes only beneath `--write`, a UNIX socket only beneath
`--unix`, signals and process information only within the sandbox, and no sudo, su or login.
Reads there are the read lane's complement, `--hide` and `--show` in context.read_rules' order
(ancestors first), the last match winning as Seatbelt's own rules do: Seatbelt can't allow reads
by a list the way Landlock does without naming the whole of dyld and /System. A sandboxed
conversation's lane (`--only-ports`, `--need-abi`, `--no-list`: Phase 3m, 2026-12-07) is drawn
the other way, `sealed`: `(deny default)`, its read lane and writes named, TCP to its ports on
localhost alone, a UNIX socket only beneath `--unix`; it needs `--reads` and `--only-ports`
said, or the command doesn't run.

No-new-privileges (no sudo, su or other setuid program) is set on every Linux machine, Landlock
or not. Without either (an old or locked-down kernel, a Mac without sandbox-exec) it otherwise
execs the command unrestricted and `wb doctor` says so. A kernel that has Landlock but refuses
the lane, or a sandbox-exec that refuses the profile, stops the command instead: the agent never
runs believed to be in a lane it isn't in. Only the standard library here: it runs before every
round.
"""
from __future__ import annotations

import ctypes
import errno
import os
import platform
import shutil
import signal
import struct
import subprocess
import sys

# syscall numbers, the same on the architectures with the unified table (added after it was);
# alpha's and MIPS's are offset, and there the lane is off rather than a wrong call made
CREATE_RULESET, ADD_RULE, RESTRICT_SELF = 444, 445, 446
UNIFIED = ("x86_64", "amd64", "i386", "i686", "aarch64", "arm64", "armv7l", "armv6l", "riscv64",
           "ppc64le", "ppc64", "s390x", "loongarch64")
RULE_PATH_BENEATH, RULE_NET_PORT = 1, 2
PR_SET_NO_NEW_PRIVS = 38
PR_SET_PDEATHSIG = 1
WRITE_FILE, READ_FILE, REMOVE_DIR, REMOVE_FILE = 1 << 1, 1 << 2, 1 << 4, 1 << 5
READ_DIR = 1 << 3                                # listing a directory: handled only with --no-list
MAKE = sum(1 << b for b in range(6, 13))        # char, dir, reg, sock, fifo, block, sym
REFER, TRUNCATE = 1 << 13, 1 << 14               # ABI 2 and 3
RESOLVE_UNIX = 1 << 16                           # ABI 9: connect to a socket made outside
SCOPE_ABSTRACT_UNIX, SCOPE_SIGNAL = 1, 2         # ABI 6: ruleset_attr.scoped
# macOS (#1194): ships with every release (deprecated by Apple, still what Codex relies on)
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
# What every process opens there, read and written inside the sandbox as on any Mac: the fd
# directory (bash's process substitution, /dev/stdout), dyld's DTrace helper, the terminal
SEATBELT_DEVICES = ("/dev/fd", "/dev/stdin", "/dev/stdout", "/dev/stderr", "/dev/dtracehelper",
                    "/dev/null", "/dev/zero", "/dev/random", "/dev/urandom", "/dev/tty")
# and the system's sockets every process may use: name lookups (getaddrinfo asks mDNSResponder
# there, so without it no model server resolves) and the log
SEATBELT_SOCKETS = ("/private/var/run/mDNSResponder", "/private/var/run/syslog")
# Seatbelt's stand-in for no-new-privileges, by path: a setuid-bit rule would refuse /bin/ps,
# setuid root on macOS, and the tools that run it; and what starts a program outside the
# sandbox by name (LaunchServices' `open`, launchd's `launchctl`, AppleScript's `osascript`)
SEATBELT_REFUSED = ("/usr/bin/sudo", "/usr/bin/su", "/usr/bin/login",
                    "/usr/libexec/security_authtrampoline", "/usr/bin/open", "/bin/launchctl",
                    "/usr/bin/osascript")
# The Landlock version whose guarantees a SEALED Seatbelt profile (`sealed`, a sandboxed
# conversation's on macOS: Phase 3m, 2026-12-07) stands for, so a lane's `--need-abi` up to it is
# held there: TCP connect to the named ports only (ABI 4; Seatbelt's rule names the address too,
# localhost, and UDP has no rule at all), signals within the sandbox (6), a UNIX socket only
# beneath `--unix` (9), and with `(deny default)` no listing and no read outside the read lane.
# A floor above it asks for something this profile wasn't written to hold: refused, not drawn.
SEATBELT_HOLDS = 9
# the root directory opened, which every program does as it starts (sealed); literal: not beneath it
SEATBELT_ROOT = '(allow file-read-data (literal "/"))'
# the Mach services a sealed profile lets any program look up as it starts (sealed), by name
SEATBELT_MACH = ("com.apple.system.notification_center", "com.apple.system.logger", "com.apple.logd")
CONNECT_TCP = 1 << 1                             # ABI 4: ruleset_attr.handled_access_net
NET_ABI = 4                                      # the first Landlock with a TCP rule (Linux 6.7)

# seccomp, for the stream sockets Landlock's TCP rule doesn't see (#1197's review, 2026-11-24):
# an MPTCP socket (protocol 262) connected to a denied port on Linux 7.2, ABI 10, and SMC's
# hands its connect to a kernel TCP socket; io_uring makes sockets with no socket(2) to filter
PR_SET_SECCOMP, SECCOMP_MODE_FILTER = 22, 2
RET_ALLOW, RET_ERRNO = 0x7FFF0000, 0x00050000
LD_ABS, JEQ, RET = 0x20, 0x15, 0x06              # BPF_LD|W|ABS, BPF_JMP|JEQ|K, BPF_RET|K
AND = 0x54                                       # BPF_ALU|BPF_AND|BPF_K
AF_UNIX, AF_INET, AF_INET6, AF_NETLINK, AF_SMC = 1, 2, 10, 16, 43
IPPROTO_TCP, IPPROTO_SMC, IPPROTO_MPTCP = 6, 256, 262
SOCK_STREAM, SOCK_TYPE_MASK = 1, 0xF             # socket(2)'s type, less SOCK_NONBLOCK|SOCK_CLOEXEC
# An allow-only lane's (`only_ports`, a sandboxed conversation's) filter is stricter (the 3a
# review, 2026-12-07: from such a lane with no port allowed an SCTP socket's INIT and an ICMP
# echo, which ping_group_range lets any user send, both left the machine, beside UDP): only these
# families, and on IPv4 and IPv6 only a TCP stream (protocol 0 or IPPROTO_TCP)
STRICT_FAMILIES = (AF_UNIX, AF_INET, AF_INET6, AF_NETLINK)
# socketcall(2), where an arch has it: its arguments are in memory, out of a filter's sight, so
# the strict filter refuses it (glibc uses socket(2) itself on these since Linux 4.3)
SOCKETCALL_NR = {0x40000003: 102, 0x00000014: 102, 0x80000015: 102, 0xC0000015: 102,
                 0x00000016: 102, 0x80000016: 102}
X86_64, X32 = 0xC000003E, 0x40000000           # x32's bit on x86_64's syscall numbers
IO_URING_SETUP = 425                              # the same on every arch the unified table has
# The strict filter's namespaces (the review of 2026-12-07): from inside a profile's lane a forked
# child's unshare(CLONE_NEWUSER|CLONE_NEWNET) gave it a full capability set in a new namespace,
# netfilter's netlink with it (where most unprivileged-namespace kernel exploits live), and held
# open they use up the user's namespace quota, which every other sandbox of theirs and netns.py's
# probe need. So: unshare and setns EPERM, clone with any CLONE_NEW* flag EPERM, clone3 ENOSYS (its
# flags are in memory, out of a filter's sight; glibc falls back to clone, whose flags it reads).
# Per arch (AUDIT_ARCH_*): (clone, unshare, setns, clone's flags argument); clone3 is 435 on all
CLONE3 = 435
NS_NR = {X86_64: (56, 272, 308, 0), 0x40000003: (120, 310, 346, 0), 0xC00000B7: (220, 97, 268, 0),
         0x40000028: (120, 337, 375, 0), 0xC00000F3: (220, 97, 268, 0), 0xC0000102: (220, 97, 268, 0),
         0xC0000015: (120, 282, 350, 0), 0x80000015: (120, 282, 350, 0), 0x00000014: (120, 282, 350, 0),
         0x80000016: (120, 303, 339, 1), 0x00000016: (120, 303, 339, 1)}  # s390's clone: (newsp, flags)
# CLONE_NEWNS, NEWCGROUP, NEWUTS, NEWIPC, NEWUSER, NEWPID, NEWNET (NEWTIME, 0x80, is clone's exit
# signal byte there: clone3 and unshare alone take it, and both are refused whole)
CLONE_NEW = 0x00020000 | 0x02000000 | 0x04000000 | 0x08000000 | 0x10000000 | 0x20000000 | 0x40000000
# and netlink to the routing family alone (getifaddrs' own: Bun's os.networkInterfaces): netfilter's,
# xfrm's and the rest administer a namespace's network
NETLINK_ROUTE = 0
# AUDIT_ARCH_* and socket(2)'s number on it, the compat ones too (a 32-bit program on a 64-bit
# kernel). socketcall(2) (i386, ppc, s390) passes its arguments in memory, which seccomp can't
# read: a 32-bit x86 program calling it still makes an MPTCP socket
SOCKET_NR = {X86_64: (41, X32 | 41), 0x40000003: (359,), 0xC00000B7: (198,),
             0x40000028: (281,), 0xC00000F3: (198,), 0xC0000102: (198,), 0xC0000015: (326,),
             0x80000015: (326,), 0x00000014: (326,), 0x80000016: (359,), 0x00000016: (359,)}
# Where a rule's inode lasts only while something holds it (#1306, 2026-11-24): uncached 9p, WSL2's
# drvfs (/mnt/c), drops a dentry at its last close and gives the next lookup a new inode, which no
# rule is on. Landlock ties a rule to the inode, so once the fd it was added through closed, the
# repo's .git on /mnt/c was refused in an API task and every git call the agent made said "gitfile
# does not point to a valid repository", with no "Permission denied" to name it. A rule's fd there
# stays open across the exec (PINNED), holding the dentry, so every lookup beneath finds that inode.
UNSTABLE_INODES = {"9p"}
MOUNTINFO = "/proc/self/mountinfo"
PINNED: list[int] = []


def _libc():
    return ctypes.CDLL(None, use_errno=True)


def abi() -> int:
    """The kernel's Landlock version, 0 without it."""
    if not sys.platform.startswith("linux") or platform.machine().lower() not in UNIFIED:
        return 0
    try:
        v = _libc().syscall(CREATE_RULESET, None, ctypes.c_size_t(0), ctypes.c_uint32(1))
    except (OSError, AttributeError):
        return 0
    return max(v, 0)


def kind() -> str | None:
    """The lane this machine draws: "landlock" (Linux), "seatbelt" (macOS with sandbox-exec),
    else None."""
    if abi():
        return "landlock"
    if sys.platform == "darwin" and os.access(SANDBOX_EXEC, os.X_OK):
        return "seatbelt"
    return None


def held() -> bool:
    """Whether a lane holds the agent here: the question "is there a lane" (doctor, setup,
    lane_refused, the API note), on either kernel."""
    return kind() is not None


def unstable_devices() -> set[int]:
    """The devices (st_dev) of the mounts whose inodes don't outlast their dentry (UNSTABLE_INODES);
    none when the mount table can't be read."""
    out = set()
    try:
        with open(MOUNTINFO) as f:
            for line in f:
                # id parent major:minor root point options [optional...] - fstype source super
                head, _, tail = line.partition(" - ")
                fields, kind = head.split(), tail.split()[:1]
                if len(fields) > 2 and kind and kind[0] in UNSTABLE_INODES:
                    major, _, minor = fields[2].partition(":")
                    if major.isdigit() and minor.isdigit():
                        out.add(os.makedev(int(major), int(minor)))
    except OSError:
        pass
    return out


class Unheld(OSError):
    """A lane asked for what this kernel cannot hold (`only_ports`, `need_abi`; main says the
    same of `--no-list` without Landlock): never drawn weaker, never run without (main: exit
    126, REFUSED)."""


def unheld(only_ports, need_abi: int, version: int) -> str:
    """Why a lane asking for `only_ports` (None: not asked) or at least Landlock `need_abi`
    cannot be drawn on Landlock `version` (0: none), or ""."""
    need = max(int(need_abi or 0), NET_ABI if only_ports is not None else 0)
    if version >= need:
        return ""
    what = "connecting to its own TCP ports only" if need == NET_ABI and only_ports is not None \
        else "this lane"
    have = f"this kernel has ABI {version}" if version else "this machine has no Landlock"
    return f"{what} needs Landlock ABI {need}, {have}"


def restrict(writable: list[str], readable: list[str] | None = None,
             unix: list[str] | None = None, deny_ports: list[int] | None = None,
             only_ports: list[int] | None = None, need_abi: int = 0,
             no_list: bool = False) -> int:
    """Forbid this process and its children every write outside `writable` (directories, and
    files such as /dev/null) and, given `readable`, reading a file outside it and `writable`;
    connecting to a UNIX socket made outside the lane except beneath `unix`, signalling a
    process outside it, and connecting over TCP to a port of `deny_ports`, or, given
    `only_ports` (a list, empty for no port at all), to any port but those. With `no_list` (and
    `readable`), listing a directory outside both lists is refused too: a task's lane leaves
    every listing open (its tools walk the machine), a sandboxed conversation's sees no file's
    name it may not read. A rule on a mount of
    UNSTABLE_INODES keeps its fd open into the exec (PINNED). Returns the ABI used, 0 when
    Landlock isn't there. Raises Unheld, before anything is restricted, when `only_ports` or
    `need_abi` (the least Landlock version the lane may be drawn with) asks for more than this
    kernel holds: below ABI 4 the port rules were dropped in silence, right for a list of
    refused daemons and wrong for a lane whose whole network is its list (2026-12-07)."""
    version = abi()
    if why := unheld(only_ports, need_abi, version):
        raise Unheld(errno.EOPNOTSUPP, why)
    libc = _libc()
    # Before Landlock: no-new-privileges holds on any Linux, so sudo is refused even where the
    # lane can't be drawn (the 2026-11-16 audit: it was set only with Landlock, and the docs
    # promised it everywhere). Without Landlock a failure here is let be: that path execs
    # unrestricted; with it, restrict_self needs it, so it fails closed below.
    if sys.platform.startswith("linux"):
        try:
            nnp = libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)
        except AttributeError:
            nnp = 0
        if nnp < 0 and version:
            raise OSError(ctypes.get_errno(), "prctl")
    if not version:
        return 0
    write = WRITE_FILE | REMOVE_DIR | REMOVE_FILE | MAKE
    if version >= 2:
        write |= REFER   # always denied unless handled: handled, a move inside the lane works
    if version >= 3:
        write |= TRUNCATE
    handled = write | (READ_FILE if readable is not None else 0)
    if no_list and readable is not None:
        handled |= READ_DIR
    # Handled and granted nowhere but `unix`: the agent can't reach the user's session bus (and
    # through systemd-run, a command outside the lane), keyring or SSH agent by their paths (the
    # 2026-11-16 audit). Sockets the lane's own processes make are theirs whatever the rules.
    if version >= 9:
        handled |= RESOLVE_UNIX
    # TCP connect handled only with ports to refuse, each other port allowed by a rule of its
    # own: Landlock lists the ports allowed, never those refused, so the agent's tests still
    # reach the servers they start on any port (#1197, 2026-11-24: 65,530 rules and
    # restrict_self took 0.05 s on ABI 10). Binding stays unhandled.
    deny = {p for p in deny_ports or () if 0 <= p <= 65535} if version >= 4 else set()
    # An allow-only set (a sandboxed conversation's lane, 2026-12-07) is the same rule the other
    # way round: TCP connect handled, a rule for each port named and for no other, so one or two
    # rules where a list of refused ports takes 65,530. Handled with an empty set too: no rule,
    # no TCP connect at all. `deny_ports` beside it says nothing more (a port is in or out).
    only = None if only_ports is None else {p for p in only_ports if 0 < p <= 65535}
    net = CONNECT_TCP if deny or only is not None else 0
    if version >= 6:
        attr = ctypes.create_string_buffer(
            struct.pack("=QQQ", handled, net, SCOPE_ABSTRACT_UNIX | SCOPE_SIGNAL), 24)
        size = 24
    elif version >= 4:  # handled_access_net, and no `scoped` before ABI 6
        attr, size = ctypes.create_string_buffer(struct.pack("=QQ", handled, net), 16), 16
    else:
        attr, size = ctypes.c_uint64(handled), 8
    fd = libc.syscall(CREATE_RULESET, ctypes.byref(attr), ctypes.c_size_t(size), ctypes.c_uint32(0))
    if fd < 0:
        raise OSError(ctypes.get_errno(), "landlock_create_ruleset")
    unstable = unstable_devices()
    try:
        read = handled & (READ_FILE | READ_DIR)  # a file's rule keeps READ_FILE alone, below
        sock = handled & RESOLVE_UNIX
        # `unix` gets the socket right alone: its reads and writes come from the split lists
        # (the 0.90 review: `read` there made a granted ~/.config's gh token readable again)
        for path, base in [*((p, write | read) for p in writable),
                           *((p, read) for p in readable or []),
                           *((p, sock) for p in unix or [])]:
            try:
                pfd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            except OSError:
                continue  # gone since the lane was drawn
            pin = False
            try:
                rights = base if os.path.isdir(path) else \
                    base & (WRITE_FILE | READ_FILE | TRUNCATE | RESOLVE_UNIX)
                if not rights:
                    continue
                rule = ctypes.create_string_buffer(struct.pack("=Qi", rights, pfd))  # packed
                if libc.syscall(ADD_RULE, fd, RULE_PATH_BENEATH, rule,
                                ctypes.c_uint32(0)) < 0:
                    err = ctypes.get_errno()
                    # a file that is no file here (a pipe or socket a /dev/std* link reached):
                    # no rule grants it, so leaving it out takes nothing; refusing the whole lane
                    # failed every check run with its output piped (#1308, 2026-11-24)
                    if err == errno.EBADFD and not os.path.isdir(path):
                        continue  # pin is still False: the finally closes its fd
                    raise OSError(err, f"landlock_add_rule {path}")
                pin = os.fstat(pfd).st_dev in unstable
            finally:
                if pin:  # O_PATH: it reads and writes nothing, and the rules still hold through it
                    os.set_inheritable(pfd, True)
                    PINNED.append(pfd)
                else:
                    os.close(pfd)
        if only is not None:
            _only_ports(libc, fd, only)
        elif net:
            _allow_ports(libc, fd, deny)
        if libc.syscall(RESTRICT_SELF, fd, ctypes.c_uint32(0)) < 0:
            raise OSError(ctypes.get_errno(), "landlock_restrict_self")
    finally:
        os.close(fd)
    if only is not None:  # an allow-only lane's network is its list: only TCP leaves it
        refuse_unseen_streams(libc, strict=True)
    elif net:  # else a denied port is a socket(…, 262) away (a task's call, as it always was)
        refuse_unseen_streams(libc)
    return version


def stream_filter(strict: bool = False) -> bytes:
    """The seccomp program refusing what Landlock's TCP rule doesn't see: an MPTCP or SMC socket
    on IPv4 or IPv6 gets EPROTONOSUPPORT (as on a kernel without them: curl --mptcp and the
    rest fall back to TCP, which the rule covers), an AF_SMC one EAFNOSUPPORT, io_uring_setup
    ENOSYS (as where it's off). Everything else is allowed. ``strict`` (an allow-only lane's):
    a family but STRICT_FAMILIES is EAFNOSUPPORT, an IPv4 or IPv6 socket that is no stream
    (UDP, ICMP, raw, SCTP's seqpacket) EACCES, a stream of any protocol but TCP's
    EPROTONOSUPPORT, netlink of any family but NETLINK_ROUTE EPROTONOSUPPORT, socketcall ENOSYS;
    and no namespace (NS_NR: unshare, setns and a clone with a CLONE_NEW flag EPERM, clone3
    ENOSYS). A task's lane gets the program it always had, byte for byte (its agent's tools use
    UDP: DNS, QUIC, mDNS; a test suite may make namespaces)."""
    big = sys.byteorder == "big"
    arg = lambda i: 16 + 8 * i + (4 if big else 0)  # noqa: E731 an int argument's low word
    prog: list[tuple] = [("ld", 4)]                 # seccomp_data.arch
    arches = sorted(SOCKET_NR)
    prog += [("jeq", a, f"arch{a}") for a in arches] + [("ret", RET_ALLOW)]
    for a in arches:
        prog += [("label", f"arch{a}"), ("ld", 0)]   # seccomp_data.nr
        prog += [("jeq", nr, "socket") for nr in SOCKET_NR[a]]
        prog += [("jeq", nr, "nosys") for nr in (IO_URING_SETUP, X32 | IO_URING_SETUP)[
            :2 if a == X86_64 else 1]]
        if strict and a in SOCKETCALL_NR:
            prog.append(("jeq", SOCKETCALL_NR[a], "nosys"))
        if strict:
            clone, unshare, setns, flags = NS_NR[a]
            prog += [("jeq", unshare, "eperm"), ("jeq", setns, "eperm"), ("jeq", CLONE3, "nosys"),
                     *((("jeq", X32 | n, t) for n, t in ((unshare, "eperm"), (setns, "eperm"),
                                                         (CLONE3, "nosys"), (clone, "clone0")))
                       if a == X86_64 else ()),
                     ("jeq", clone, f"clone{flags}")]
        prog.append(("ret", RET_ALLOW))
    if strict:
        prog += [("label", "clone0"), ("ld", arg(0)), ("and", CLONE_NEW), ("jeq", 0, "allow"),
                 ("ret", RET_ERRNO | errno.EPERM),
                 ("label", "clone1"), ("ld", arg(1)), ("and", CLONE_NEW), ("jeq", 0, "allow"),
                 ("label", "eperm"), ("ret", RET_ERRNO | errno.EPERM),
                 ("label", "socket"), ("ld", arg(0)),
                 ("jeq", AF_INET, "inet"), ("jeq", AF_INET6, "inet"), ("jeq", AF_NETLINK, "netlink"),
                 *(("jeq", f, "allow") for f in STRICT_FAMILIES if f not in (AF_INET, AF_INET6, AF_NETLINK)),
                 ("ret", RET_ERRNO | errno.EAFNOSUPPORT),
                 ("label", "netlink"), ("ld", arg(2)), ("jeq", NETLINK_ROUTE, "allow"),
                 ("ret", RET_ERRNO | errno.EPROTONOSUPPORT),
                 ("label", "inet"), ("ld", arg(1)), ("and", SOCK_TYPE_MASK),
                 ("jeq", SOCK_STREAM, "proto"), ("ret", RET_ERRNO | errno.EACCES),
                 ("label", "proto"), ("ld", arg(2)), ("jeq", 0, "allow"),
                 ("jeq", IPPROTO_TCP, "allow"), ("ret", RET_ERRNO | errno.EPROTONOSUPPORT),
                 ("label", "allow"), ("ret", RET_ALLOW),
                 ("label", "nosys"), ("ret", RET_ERRNO | errno.ENOSYS)]
    else:
        prog += [("label", "socket"), ("ld", arg(0)), ("jeq", AF_SMC, "noaf"),
                 ("jeq", AF_INET, "proto"), ("jeq", AF_INET6, "proto"), ("ret", RET_ALLOW),
                 ("label", "proto"), ("ld", arg(2)), ("jeq", IPPROTO_MPTCP, "noproto"),
                 ("jeq", IPPROTO_SMC, "noproto"), ("ret", RET_ALLOW),
                 ("label", "noproto"), ("ret", RET_ERRNO | errno.EPROTONOSUPPORT),
                 ("label", "noaf"), ("ret", RET_ERRNO | errno.EAFNOSUPPORT),
                 ("label", "nosys"), ("ret", RET_ERRNO | errno.ENOSYS)]
    at, n = {}, 0
    for op in prog:
        if op[0] == "label":
            at[op[1]] = n
        else:
            n += 1
    out, n = [], 0
    for op in prog:
        if op[0] == "label":
            continue
        n += 1
        if op[0] == "ld":
            out.append(struct.pack("=HBBI", LD_ABS, 0, 0, op[1]))
        elif op[0] == "ret":
            out.append(struct.pack("=HBBI", RET, 0, 0, op[1]))
        elif op[0] == "and":
            out.append(struct.pack("=HBBI", AND, 0, 0, op[1]))
        else:  # true: the label, relative to the next instruction; false: the next
            jt = at[op[2]] - n
            if not 0 <= jt < 256:
                raise ValueError(f"seccomp jump {jt}")
            out.append(struct.pack("=HBBI", JEQ, jt, 0, op[1]))
    return b"".join(out)


def refuse_unseen_streams(libc, strict: bool = False) -> None:
    """Install stream_filter (``strict``: an allow-only lane's) on this process and what it execs
    (no-new-privileges is set)."""
    code = stream_filter(strict)
    buf = ctypes.create_string_buffer(code, len(code))

    class Prog(ctypes.Structure):  # struct sock_fprog
        _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]
    prog = Prog(len(code) // 8, ctypes.addressof(buf))
    mode = ctypes.c_ulong(SECCOMP_MODE_FILTER)
    if libc.prctl(PR_SET_SECCOMP, mode, ctypes.byref(prog), 0, 0) < 0:
        raise OSError(ctypes.get_errno(), "seccomp")


def _allow_ports(libc, fd: int, deny: set[int]) -> None:
    """A connect rule for every TCP port but those of `deny`, one buffer reused (speed)."""
    rule = ctypes.create_string_buffer(16)  # landlock_net_port_attr: allowed_access, port
    add, flags = libc.syscall, ctypes.c_uint32(0)
    for port in range(65536):
        if port in deny:
            continue
        struct.pack_into("=QQ", rule, 0, CONNECT_TCP, port)
        if add(ADD_RULE, fd, RULE_NET_PORT, rule, flags) < 0 and port:  # 0: no connect's
            raise OSError(ctypes.get_errno(), f"landlock_add_rule port {port}")


def _only_ports(libc, fd: int, only: set[int]) -> None:
    """A connect rule for each TCP port of `only` and no other: every port outside it is
    refused, on any address (Landlock's rule sees the port alone)."""
    rule = ctypes.create_string_buffer(16)  # landlock_net_port_attr: allowed_access, port
    for port in sorted(only):
        struct.pack_into("=QQ", rule, 0, CONNECT_TCP, port)
        if libc.syscall(ADD_RULE, fd, RULE_NET_PORT, rule, ctypes.c_uint32(0)) < 0:
            raise OSError(ctypes.get_errno(), f"landlock_add_rule port {port}")


def gaps(version: int | str) -> list[str]:
    """What this Landlock version, or "seatbelt" (SEATBELT_GAPS), breaks for the agent's tools,
    for `wb doctor` (the 2026-11-16 audit: ABI 1 kernels, such as Debian 12's). What an older ABI
    still lets an agent reach outside its lane is `unconfined_gap`."""
    if version == "seatbelt":
        return list(SEATBELT_GAPS)
    if version == 1:
        return ["moving or hard-linking a file between directories fails even inside the lane "
                "(\"Invalid cross-device link\"; most tools fall back to a copy) before ABI 2 "
                "(Linux 5.19)"]
    return []


def unconfined_gap(version: int) -> str:
    """What an older Landlock ABI (1..8) still lets an agent reach outside its lane, for
    `wb doctor` and `wb setup`, or "" (0: no Landlock has its own line; 9+: scoped)."""
    if not 0 < version < 9:
        return ""
    parts = ["UNIX sockets outside the lane (the session bus, SSH agent, X11: ABI 9, Linux 6.19+)"]
    if version < 6:
        parts.append("abstract UNIX sockets and signals to outside processes (ABI 6, Linux 6.12+)")
    if version < 4:
        parts.append("local daemons' TCP ports (ABI 4, Linux 6.7+)")
    return "doesn't block " + "; ".join(parts)


# What Seatbelt breaks for the agent's tools, as gaps() says Landlock's ABI 1 does; what it can't
# confine (reads refused by a list, Mach services, daemons' TCP ports) is a risk the user lives
# with, which doctor doesn't list (#1322)
SEATBELT_GAPS = (
    "a sandbox can't be made inside it: SwiftPM's manifest builds need --disable-sandbox, and "
    "Chromium and Playwright --no-sandbox",
    "a UNIX socket in a temp directory can't be connected to, even one the agent's tests made "
    "(Seatbelt can't tell whose it is: tmux's and the SSH agent's are there): `wb allow --path` "
    "the directory")


def wrap(writable: list[str] | None, cmd: list[str],
         readable: list[str] | None = None, unix: list[str] | None = None,
         reads: list[tuple[str, str]] | None = None,
         deny_write: list[str] | None = None, deny_ports: list[int] | None = None,
         only_ports: list[int] | None = None, need_abi: int = 0,
         no_list: bool = False) -> list[str]:
    """The command that runs `cmd` inside the lane; `cmd` itself when there is no lane.
    `readable` is Landlock's read lane, `reads` Seatbelt's: ("deny" | "allow", path) in order;
    `deny_write` Seatbelt's places refused inside `writable` (Landlock's lane is split instead);
    `deny_ports` the TCP ports Landlock refuses connecting to from ABI 4 (#1197); `only_ports`
    the only TCP ports it connects to (a list, empty for none: every other port refused) and
    `need_abi` the least Landlock version it may be drawn with, both held or the command is
    not run (restrict's Unheld); `no_list` refuses listing a directory outside the read lane
    (Landlock; it needs `readable`). A lane that asks for one of the three is never "no lane":
    a `writable` of None with one is a ValueError, not the command unwrapped."""
    if writable is None:
        if only_ports is not None or need_abi or no_list:
            raise ValueError("a lane that must be held can't be off")
        return cmd
    held_ = [*(["--no-list"] if no_list else []),
             *(["--only-ports"] if only_ports is not None else []),
             *(a for p in sorted(set(only_ports or ())) for a in ("--only-port", str(p))),
             *(["--need-abi", str(int(need_abi))] if need_abi else [])]
    return [sys.executable, "-I", os.path.abspath(__file__), *held_,
            *(a for p in writable for a in ("--write", p)),
            *(a for p in deny_write or [] for a in ("--deny-write", p)),
            *(["--reads"] if readable is not None else []),
            *(a for p in readable or [] for a in ("--read", p)),
            *(a for e, p in reads or [] for a in ("--hide" if e == "deny" else "--show", p)),
            *(a for p in unix or [] for a in ("--unix", p)),
            *(a for p in sorted(deny_ports or ()) for a in ("--deny-port", str(p))), "--", *cmd]


def profile(writable: list[str], reads: list[tuple[str, str]] | None = None,
            unix: list[str] | None = None,
            deny_write: list[str] | None = None) -> tuple[str, list[str]]:
    """The Seatbelt profile for a lane, and its parameters as sandbox-exec's `-D` arguments:
    every path is a parameter (`(param "W0")`), so none is quoted into the text. Real paths:
    Seatbelt matches the resolved path, and /tmp is /private/tmp, /var /private/var.
    Everything is allowed but what is named: Seatbelt applies the last rule that matches."""
    params: list[str] = []

    def ref(prefix: str, path: str, real: bool = True, kind: str = "subpath") -> str:
        name = f"{prefix}{len(params)}"
        params.append(f"-D{name}={os.path.realpath(path) if real else path}")
        return f'({kind} (param "{name}"))'

    def lines(effect: str, ops: str, refs: list[str]) -> list[str]:
        return [f"({effect} {ops} {' '.join(refs)})"] if refs else []

    write = [ref("W", p) for p in dict.fromkeys(writable)]
    # and what is refused inside the lane, after it (the last match wins), made or not: Apple's
    # Python bytecode in the whole Library/Caches (#1194's second review); and by its own path
    # (literal, not what is in it) each lane root holding one and each directory between: a
    # subpath allow takes in the root itself, so `mv ~/.cargo $TMPDIR/old`, then a ~/.cargo
    # made in the temp directory with a planted bin/cargo moved into its place, ran as the
    # user at their next cargo, every rename on an allowed path (#1194's third review)
    # Each by its own name, only its directory resolved: a denied place that is a link (a
    # stowed ~/.cargo/config.toml) is unlinked or replaced on its own path (#1194's fifth review)
    no = list(dict.fromkeys(os.path.join(os.path.realpath(os.path.dirname(p)), os.path.basename(p))
                            for p in deny_write or []))
    denied = [ref("N", p, False) for p in no] + [
        ref("L", d, False, "literal") for d in dict.fromkeys(
            d for p in no for w in dict.fromkeys(map(os.path.realpath, writable))
            for d in _between(w, p))]
    text = ["(version 1)", "(allow default)",
            # writes: the lane alone; file-write* takes in chmod, utimes and xattrs, which
            # Landlock leaves alone
            "(deny file-write*)", *lines("allow", "file-write*", write),
            *lines("deny", "file-write*", denied),
            # a hard link out of the lane would carry a file in, to be read or written there
            # (Landlock's REFER refuses the same)
            "(deny file-link)", *lines("allow", "file-link", write), *lines("deny", "file-link", denied)]
    # reads: as given (read_rules: ancestors first), each over the last; the contents only
    # (file-read-data: a file's or a listing's), never the metadata, so a stat or realpath
    # through a hidden directory (the worktree, under workbench's state) works as on Linux
    text += [f"({effect} file-read-data {ref('R', p)})" for effect, p in reads or []]
    text += lines("allow", "file-read-data", write)  # the lane is read too, as with Landlock
    text += lines("allow", "file-read* file-write*", [ref("D", d, False) for d in SEATBELT_DEVICES])
    # a UNIX socket only beneath `unix` (Landlock ABI 9's rule): the user's agents and tmux
    # outside the lane stay out of reach
    text += ["(deny network-outbound (remote unix-socket))",
             *lines("allow", "network-outbound", [*(ref("U", p) for p in dict.fromkeys(unix or [])),
                                                  *(ref("S", p, False) for p in SEATBELT_SOCKETS)])]
    # no signal to, or reading of, a process outside the sandbox (ABI 6's signal scope)
    text += ["(deny signal)", "(allow signal (target same-sandbox))",
             "(deny process-info*)", "(allow process-info* (target same-sandbox))"]
    text += [f"(deny process-exec {' '.join(ref('X', p, False) for p in SEATBELT_REFUSED)})"]
    return "\n".join(text) + "\n", params


def sealed(writable: list[str], readable: list[str], unix: list[str],
           only_ports: list[int]) -> tuple[str, list[str]]:
    """The SEALED Seatbelt profile, a sandboxed conversation's lane on macOS (Phase 3m,
    2026-12-07), and its `-D` parameters as `profile` makes them: `(deny default)`, so whatever
    is not named here is refused, the way Landlock's empty lane is drawn on Linux. A task's
    profile above is the other way round (everything allowed but what is named), which can't
    keep a home unread without naming it all.

    - reads: `readable` and `writable` only (contents, listings, exec, mapping code), metadata
      (stat, readlink) anywhere, as Landlock leaves it on Linux, and "/" itself opened
      (SEATBELT_ROOT: its entries' names, nothing beneath it);
    - writes: `writable` only, and no hard link anywhere (a link of a file outside would carry
      it in, to be read there; Landlock's REFER refuses the same);
    - the network: TCP connect to `localhost:<port>` for each of `only_ports` and to no other
      port or address, a UNIX socket only beneath `unix`, binding and taking connections on a
      localhost TCP port alone (the turn's `opencode serve` listens there for the client
      outside); UDP, every other address and every other family have no rule, so none is
      allowed (what Landlock's port rule can't do: profile_net_closed);
    - processes: fork, signals and process information within the sandbox only, nothing of
      SEATBELT_REFUSED run; no Mach service but SEATBELT_MACH's (Darwin notifications and the
      system log, which libSystem asks for as any program starts), no IPC but the notification
      center's shared page read, no IOKit (no rule names one).

    Every rule is in the profile language a task's profile already uses (#1194: `param`,
    `subpath`, `literal`, `target same-sandbox`, the bare path filter of a UNIX socket in
    network-outbound) or the network filters Apple's own profiles use (`remote tcp
    "localhost:PORT"`, `local tcp "localhost:*"`): none is proven here from Linux, so each is a
    test on the nightly's macOS job. A macOS whose sandbox-exec doesn't take one refuses the whole
    profile, which `_sandbox_exec` tries first: the command then doesn't run (exit 126)."""
    params: list[str] = []

    def ref(prefix: str, path: str) -> str:
        name = f"{prefix}{len(params)}"
        params.append(f"-D{name}={os.path.realpath(path)}")
        return f'(subpath (param "{name}"))'

    def lines(effect: str, ops: str, refs: list[str]) -> list[str]:
        return [f"({effect} {ops} {' '.join(refs)})"] if refs else []

    write = [ref("W", p) for p in dict.fromkeys(writable)]
    read = [ref("R", p) for p in dict.fromkeys(readable)]
    sock = [ref("U", p) for p in dict.fromkeys(unix)]
    ports = sorted({int(p) for p in only_ports if 0 < int(p) <= 65535})
    text = ["(version 1)", "(deny default)",
            # the file system: metadata anywhere (a realpath, a stat), the rest by the lists
            "(allow file-read-metadata)",
            *lines("allow", "file-read*", read + write),
            # and the root directory itself opened: dyld and libSystem open "/" as any program
            # starts, and die by SIGABRT when refused (the macos-sandbox run 47932207028,
            # 2026-12-07: `deny(1) file-read-data /` the one denial of /usr/bin/true and Python);
            # its names (Applications, System, Users, ...) are every Mac's, never a file's contents
            SEATBELT_ROOT,
            *lines("allow", "file-write*", write),
            "(deny file-link)",
            # running what the lane reads: exec and mapping its code (dyld, Python's extension
            # modules), a fork of its own
            *lines("allow", "process-exec", read),
            *lines("allow", "file-map-executable", read),
            "(allow process-fork)",
            "(allow signal (target same-sandbox))",
            "(allow process-info* (target same-sandbox))",
            "(allow sysctl-read)",
            # what libSystem asks of the system as any program starts: Darwin notifications (read
            # through their shared page) and the system log, by name, as Apple's own system.sb
            # and Chromium's renderer grant them; no other Mach service. The sealed profile's
            # first run on a Mac killed /usr/bin/true at its start (SIGABRT, nothing said: run
            # 47925040773, 2026-12-07), these and the cryptex's other name the likely lack
            *(f'(allow mach-lookup (global-name "{n}"))' for n in SEATBELT_MACH),
            '(allow ipc-posix-shm-read-data (ipc-posix-name "apple.shm.notification_center"))',
            # the network: each allowed port on localhost, TCP; the socket's directory; a
            # listener on localhost for the client outside. Nothing else, UDP included
            *(f'(allow network-outbound (remote tcp "localhost:{p}"))' for p in ports),
            *lines("allow", "network-outbound", sock),
            '(allow network-bind (local tcp "localhost:*"))',
            '(allow network-inbound (local tcp "localhost:*"))']
    xs = []
    for p in SEATBELT_REFUSED:  # after the allows: the last match wins
        name = f"X{len(params)}"
        params.append(f"-D{name}={p}")
        xs.append(f'(literal (param "{name}"))')
    text.append(f"(deny process-exec {' '.join(xs)})")
    return "\n".join(text) + "\n", params


def sealed_unheld(only_ports, need_abi: int, readable) -> str:
    """Why a lane asking for `only_ports`, `need_abi` or `--no-list` (any of them makes it a
    sandboxed conversation's, drawn SEALED on Seatbelt) can't be drawn so, or "": the sealed
    profile is an allow list, so it needs the read lane and the port set (empty for none) said
    whole, and holds no floor above SEATBELT_HOLDS. Never drawn as a task's profile instead."""
    if readable is None or only_ports is None:
        return "a sealed Seatbelt lane needs its read lane and its allow-only port set"
    if int(need_abi or 0) > SEATBELT_HOLDS:
        return f"this lane needs Landlock ABI {int(need_abi)}, which a Seatbelt profile doesn't stand for"
    return ""


def _between(root: str, place: str) -> list[str]:
    """The directories from ``root`` down to ``place`` (real paths), ``root`` included and
    ``place`` not; [] when ``place`` isn't strictly under ``root``."""
    if not place.startswith(root.rstrip("/") + "/"):
        return []
    out, d = [], os.path.dirname(place)
    while len(d) >= len(root):
        out.append(d)
        if d == root:
            break
        d = os.path.dirname(d)
    return out[::-1]


def die_with_parent() -> None:
    """Linux: the kernel kills this process (and so the command it execs) when the runner that
    started it dies, even by SIGKILL, so an agent never works on with no runner to stop it (the
    2026-11-16 audit). Its own children are the runner's to sweep (runner.sweep)."""
    if not sys.platform.startswith("linux"):
        return
    parent = os.getppid()
    try:
        _libc().prctl(PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0)
    except (OSError, AttributeError):
        return
    if os.getppid() != parent:  # the runner died before the line above
        sys.exit(1)


def seatbelt(writable: list[str], reads: list[tuple[str, str]], unix: list[str],
             cmd: list[str], deny_write: list[str] | None = None) -> None:
    """Exec `cmd` under sandbox-exec with the lane's profile; never outside it."""
    _sandbox_exec(*profile(writable, reads, unix, deny_write), cmd,
                  "workbench lane: macOS refused the lane")


TRIAL_SAID = 400  # characters of a refused trial's own output a refusal carries


def trial_said(code: int, out: str, err: str) -> str:
    """What a refused trial of a profile said, on one line: how it ended (an exit, or the signal
    that killed it) and the first TRIAL_SAID characters of its stderr then stdout. The sealed
    profile's first run on a Mac died by SIGABRT, said as "exit -6" alone, with nothing to go on
    (run 47925040773, 2026-12-07): sandbox-exec names a rule it can't compile, and a program
    killed at its start says whatever it managed to."""
    try:
        end = f"killed by {signal.Signals(-code).name}" if code < 0 else f"exit {code}"
    except ValueError:
        end = f"exit {code}"
    said = " | ".join(ln.strip() for ln in f"{err}\n{out}".splitlines() if ln.strip())
    return f"{end}: {said[:TRIAL_SAID]}" if said else end


def _sandbox_exec(text: str, params: list[str], cmd: list[str], refused: str, said: str = "") -> None:
    """Exec `cmd` under sandbox-exec with profile `text`. The profile is tried first on
    /usr/bin/true: a refused one (a macOS that dropped a rule, or doesn't know one a sealed
    profile names) stops the command with `refused`, lane.py's own message, and 126, not
    sandbox-exec's exit that reads as the agent's."""
    base = [SANDBOX_EXEC, "-p", text, *params]
    try:
        tried = subprocess.run([*base, "/usr/bin/true"], stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, errors="replace", timeout=60)
        why = trial_said(tried.returncode, tried.stdout, tried.stderr) if tried.returncode else ""
    except (OSError, subprocess.SubprocessError) as e:
        why = str(e)
    if why:
        print(f"{refused} ({said}{why}); not running {cmd[0]}", file=sys.stderr)
        sys.exit(126)
    if not shutil.which(cmd[0]):  # as Landlock's side says it: sandbox-exec's own exit isn't 127
        print(f"workbench lane: can't run {cmd[0]} (No such file or directory)", file=sys.stderr)
        sys.exit(127)
    os.execv(SANDBOX_EXEC, [*base, "--", *cmd])


# how a refused lane's output starts, which wb verify reads as no evidence (#1308)
REFUSED = "workbench lane: the kernel refused the lane"


def main(argv: list[str]) -> None:
    die_with_parent()
    sep = argv.index("--")
    pick = lambda flag: [argv[i + 1] for i in range(sep) if argv[i] == flag]  # noqa: E731
    readable = pick("--read") if "--reads" in argv[:sep] else None
    # what the lane must hold or not run at all (wrap's own numbers: a bad one is a traceback)
    only = [int(p) for p in pick("--only-port")] if "--only-ports" in argv[:sep] else None
    need = max([int(n) for n in pick("--need-abi")] or [0])
    no_list = "--no-list" in argv[:sep]
    # On Seatbelt any of the three is a sandboxed conversation's lane, drawn SEALED (deny
    # default: Phase 3m, 2026-12-07) or not at all; never as a task's profile, which has no
    # network rule and reads the home
    if kind() == "seatbelt" and (only is not None or need or no_list):
        if why := sealed_unheld(only, need, readable):
            print(f"{REFUSED} ({why}); not running {argv[sep + 1]}", file=sys.stderr)
            sys.exit(126)
        try:
            _sandbox_exec(*sealed(pick("--write"), readable, pick("--unix"), only), argv[sep + 1:],
                          REFUSED, "macOS's sandbox-exec refused the sealed profile: ")
        except OSError as e:
            print(f"workbench lane: can't run {argv[sep + 1]} ({e.strerror})", file=sys.stderr)
            sys.exit(126)
        return  # execv doesn't return, but a test's stand-in does
    # said before either kernel's lane is tried: Seatbelt has no Landlock version, and a machine
    # with neither would exec the command unrestricted below
    why = unheld(only, need, abi())
    if not why and no_list and (kind() != "landlock" or readable is None):
        why = "refusing directory listings needs Landlock and a read lane"
    if why:
        print(f"{REFUSED} ({why}); not running {argv[sep + 1]}", file=sys.stderr)
        sys.exit(126)
    if kind() == "seatbelt":
        reads = [("deny" if argv[i] == "--hide" else "allow", argv[i + 1])
                 for i in range(sep) if argv[i] in ("--hide", "--show")]
        try:
            seatbelt(pick("--write"), reads, pick("--unix"), argv[sep + 1:], pick("--deny-write"))
        except OSError as e:
            print(f"workbench lane: can't run {argv[sep + 1]} ({e.strerror})", file=sys.stderr)
            sys.exit(126)
        return  # never Landlock's below: execv doesn't return, but a test's stand-in does
    deny = [int(p) for p in pick("--deny-port")]  # wrap's own numbers: a bad one is a traceback
    try:
        restrict(pick("--write"), readable, pick("--unix"), deny, only, need,
                 "--no-list" in argv[:sep])
    except OSError as e:  # Landlock is there but refused the lane: don't run outside it
        print(f"{REFUSED} ({e}); not running "
              f"{argv[sep + 1]}", file=sys.stderr)
        sys.exit(126)
    try:
        os.execvp(argv[sep + 1], argv[sep + 1:])
    except OSError as e:  # a traceback in runner.log, and the round only "exited 1" (the 2026-11-16 audit)
        print(f"workbench lane: can't run {argv[sep + 1]} ({e.strerror})", file=sys.stderr)
        sys.exit(127 if isinstance(e, FileNotFoundError) else 126)


if __name__ == "__main__":
    main(sys.argv[1:])
