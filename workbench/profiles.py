"""Sandbox profiles: the files that say which sandboxed agent a user may pick (`mail`, `browse`),
and whether each can run here, now.

A profile is "a sandboxed agent with exactly one MCP server, reached over a unix socket" (the
plan of 2026-12-06, 4.1). Its file is ``<directory()>/<profile>.json``, the file's name the
profile's name::

    { "version": 1,
      "server": "emacs-mail",          the MCP server's name: its tools are emacs-mail_*
      "model": "local",                "local": a model server on this machine; "any": the role's
      "private": true,                 optional: it holds the user's data on "any" (a closed answer,
                                       a closed network); "local" always does
      "role": "significant",           optional: the role whose model it runs on
      "socket": "/run/user/…/mcp.sock",optional: left out, emacs-os-mcp's layout from the name
      "description": "one sentence" }  optional: shown where the user picks a profile

Nothing else: the Emacs's network, its frame, the mail store and the outbox are the launcher's
setting, never here. What this module answers:

- ``listed()``, ``load(name)``: the files as ``Profile``s. A file wb cannot follow is THAT
  profile's ``ok: False`` with a plain reason: never an exception, never a guess, never another
  profile's problem.
- ``ready(p)``: whether it can run here, now, the first failing step its reason: the fail-closed
  rules of this machine (context.profile_refusal), the launcher's descriptor (a socket at the
  profile's own place in C1's layout only: another server's has no launcher), the socket's
  answer to a ping, the model rule. It starts nothing and reads no file but the profile's own and the
  descriptor.
- ``add(...)``: `wb profiles add`, the one writer; ``report()``, ``lines()``, ``doctor_lines()``:
  what `wb profiles`, GET thread/new's `profiles` and `wb doctor` say.

Two contracts met here and owned by emacs-os-mcp: the descriptor and the fixed layout under
$XDG_RUNTIME_DIR (C1), read only to know a profile is up; and the wire on the socket (C2), of
which this module speaks one ping, outside any lane (the agent's own client is mcp_shim.py).

The operator's log (console.py): a profile added or replaced, by whom, at normal; ready's verdict
(the step that failed, never its sentence) at verbose. Never a description: it is the user's text.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import socket as _socket
import stat
import threading
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from . import console, context, lane, routes, store

VERSION = 1
KEYS = ("version", "server", "model", "private", "role", "socket", "description")
MODELS = ("local", "any")
# A profile's name: emacs-os-mcp's launcher's rule exactly (tools/emacs-os-mcp-profile check_name,
# emacs-os-mcp-registry.el), since C1's directory is named by it: a narrower rule here left a
# profile the launcher starts (Mail, my_mail, mail.v2) without a file (review, 2026-12-07). None of
# its characters is unsafe here: no "/", no leading "." (no hidden file, no "..") nor "-" (never
# read as a flag), no ":" or space (`<name>: ok` stays one field). Not store.NAME_RE (lowercase):
# Phase 4 maps a profile's name to its backing task's
NAME_MAX = 32
NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,31}")  # fullmatch: never a trailing newline
NAME_SAID = f"a profile's name is 1 to {NAME_MAX} of A-Z a-z 0-9 _ . -, not starting with . or -"
SOCKET_MAX = 100        # bytes: C1's limit (a unix socket's path must stay under 108)
DESCRIPTION_MAX = 200   # characters: one sentence
FILE_MAX = 64 * 1024    # bytes read of a profile file or a descriptor: neither is ever near it
PING_SECS = 3.0         # the whole ping: connect, send, the answer; and the whole listing's (verdicts)
LIST_CACHE_SECS = 5.0   # a listing's verdict is used again this long (GET thread/new asked again and again)
PING_MAX = 64 * 1024    # bytes of an answer that are read
BUSY_PAUSE = 0.05       # seconds between connects to a socket whose queue is full
PID_SLACK = 2.0         # seconds a descriptor's pid may read as begun after its `started`
C1_DIR = "emacs-os-mcp-profiles"  # under $XDG_RUNTIME_DIR: <name>/descriptor.json, <name>/s/mcp.sock
CONFIRMED = "profiles.json"       # $WB_HOME/profiles.json: each file's fingerprint as add wrote it
# emacs-os-mcp's own sentences for its two templates (its README, "Two templates"), word for word:
# what `wb profiles add mail|browse` writes when no --description is given
DEFAULT_DESCRIPTIONS = {
    "mail": "Reads the mail fetched for it and writes drafts to an outbox; no network; you review and send.",
    "browse": "Browses the web with nothing of yours inside; cannot reach this machine, your LAN or "
              "your tailnet; what you tell it can leave.",
}
# ready's steps, in order: the word the log says for the one that failed
STEPS = ("file", "machine", "descriptor", "socket", "model")
# Each refusal's own `code` (the plan's 4.1, "Each refusal has its own `code`"; C3: thread/new's
# errors use the same `code` path), 2026-12-07: GET thread/new's `profiles` rows and POST
# thread/new's 409 say it, so a client can tell "start your Emacs" from "this kernel can't" without
# reading the sentence. A machine rule is `profile_` and context.profile_refused's rule with `-` as
# `_`; MODEL_UNREACHABLE is an "any" profile's model the lane can't reach (reach_why).
STEP_CODES = {"file": "profile_file", "descriptor": "profile_not_started", "socket": "profile_no_answer",
              "model": "profile_model"}
MACHINE_RULES = context.PROFILE_RULES  # its own word for each, context.profile_refused's
LANE_UNKNOWN = "profile_lane_unknown"  # commands.json can't be read: whether the lane is on is unknown
MODEL_UNREACHABLE = "profile_model_unreachable"


def rule_code(rule: str) -> str:
    """The code (CODES) of a machine rule (context.profile_refused's, a ProfileRefused's `.rule`):
    the one mapping, for ready(), the API and the turn (sandbox.turn) alike. The lane's `port`
    rule (the model's port is none, or a daemon's: context.profile_lane) is the model the lane
    can't reach; a rule none names, whether the lane is on is unknown."""
    if rule == "port":
        return MODEL_UNREACHABLE
    return f"profile_{rule.replace('-', '_')}" if rule in MACHINE_RULES else LANE_UNKNOWN


CODES = (*STEP_CODES.values(), *map(rule_code, MACHINE_RULES), LANE_UNKNOWN, MODEL_UNREACHABLE)


class Refused(RuntimeError):
    """`wb profiles add` can't write the file as asked: the one line, and the exit status (2 for a
    value that is no name, server or path; 1 for a file already there)."""

    def __init__(self, msg: str, code: int = 2):
        super().__init__(msg)
        self.code = code


@dataclass
class Profile:
    name: str
    server: str               # "" while ok is False
    socket: Path              # the path wb dials: the file's, else C1's from the name
    model: str                # "local" | "any"
    role: str | None
    description: str | None
    ok: bool                  # the file can be followed (ready() says whether it can run)
    why: str                  # why not, with the fix in brackets
    file: Path | None = None  # the profile's file, None when it has none
    sha256: str | None = None # of the bytes its file was read as: the mark compares these, never a second read
    misnamed: str = ""        # the file's name as shown, when it is no profile name: no mark, no API row
    code: str = ""            # ready()'s refusal code (CODES), "" when it can run or before ready()
    private: bool = False     # the file's "private": true (context.profile_holds_data; "local" is without it)


def directory() -> Path:
    """Where the profile files are: `profiles/` beside routes.json ($WB_ROUTES moves both, so a
    test's own roles file gives it its own profiles)."""
    return routes.path().parent / "profiles"


def valid_name(name) -> bool:
    return isinstance(name, str) and NAME_RE.fullmatch(name) is not None


def _plain(c: str) -> bool:
    """Control and format characters (an escape sequence, a direction mark) are not plain, nor
    the line and paragraph separators (Zl, Zp): a web page or an Emacs buffer showing an API row
    breaks a line on them, and the second line could read `mail: ok` (review, 2026-12-07)."""
    cat = unicodedata.category(c)
    return not (cat.startswith("C") or cat in ("Zl", "Zp"))


def shown(text, n: int = 160) -> str:
    """``text`` fit for a line a terminal prints: what is not plain (_plain) as `?`, cut to
    ``n``. Every word of a file wb did not write goes through here before it is said."""
    return "".join(c if _plain(c) else "?" for c in str(text))[:n]


def runtime_dir() -> Path | None:
    """$XDG_RUNTIME_DIR by its real path, as emacs-os-mcp's launcher reads it (`readlink -f`: the
    descriptor's socket is written from that), or None when this login has none; on macOS, which
    has none, the user's own temp directory (context.profiles_runtime, the one place: Phase 3m,
    2026-12-07)."""
    raw = context.profiles_runtime()
    return Path(raw) if raw else None


def default_socket(name: str) -> Path | None:
    """C1's socket for profile ``name``, None with no runtime directory."""
    base = runtime_dir()
    return base / C1_DIR / name / "s" / "mcp.sock" if base else None


def descriptor_path(name: str) -> Path | None:
    """C1's descriptor for profile ``name``: its place is the name's alone, whatever the socket."""
    base = runtime_dir()
    return base / C1_DIR / name / "descriptor.json" if base else None


def layout(p: Profile) -> str:
    """Where profile ``p``'s socket is against C1's layout: "own" (this profile's place,
    `<runtime>/emacs-os-mcp-profiles/<name>/s/mcp.sock`: the launcher stands behind it and its
    descriptor says whether it is up), "launcher's" (elsewhere inside that directory, which is
    the launcher's alone: other profiles' places and its own tmux socket), or "" (outside it: a
    profile for another server, which no launcher's descriptor speaks for, review 2026-12-07).
    The socket's directory is taken by its real path, its last name never followed: a link
    planted in s/ must not move a profile out of its layout."""
    base = runtime_dir()
    if base is None or p.socket == Path(""):
        return ""
    root = os.path.join(str(base), C1_DIR)
    raw = os.path.normpath(str(p.socket))
    real = os.path.join(os.path.realpath(os.path.dirname(raw)), os.path.basename(raw))
    own = os.path.join(root, p.name, "s", "mcp.sock")
    if own in (raw, real):
        return "own"
    if any(x == root or x.startswith(root + os.sep) for x in (raw, real)):
        return "launcher's"
    return ""


def _again(name: str) -> str:
    return f"wb profiles add {name} --server <name> --model local|any --force writes it anew"


def _bad(name: str, why: str, file: Path | None = None) -> Profile:
    return Profile(name, "", Path(""), "", None, None, False, why, file)


def server_why(server) -> str:
    """Why ``server`` can't be a profile's server name, or "": an MCP server's name as wb takes
    one for a task (context.MCP_NAME: letters, digits and hyphens, since OpenCode names its tools
    <server>_<tool> and an underscore would let one server's rule allow another's), and never a
    name wb keeps or denies."""
    if not isinstance(server, str) or not context.MCP_NAME.match(server) or len(server) > 64:
        return "a server's name is 1 to 64 letters, digits and hyphens"
    if context.mcp_list_refusal([server]):
        return f"{server} is a name workbench keeps for itself or denies"
    return ""


def socket_why(sock) -> str:
    """Why ``sock`` can't be a profile's socket path, or ""."""
    if not isinstance(sock, str) or not sock or shown(sock, len(sock)) != sock or "\0" in sock:
        return "a socket is a path, in plain characters"
    if not os.path.isabs(sock):
        return "a socket's path is absolute (it starts with /)"
    if len(os.fsencode(sock)) > SOCKET_MAX:
        return f"a socket's path is at most {SOCKET_MAX} bytes"
    return ""


def description_why(text) -> str:
    """Why ``text`` can't be a profile's description, or "": one line a terminal can print."""
    if not isinstance(text, str) or not text.strip() or len(text) > DESCRIPTION_MAX \
            or shown(text, len(text)) != text:
        return f"a description is one sentence of at most {DESCRIPTION_MAX} plain characters"
    return ""


def _followed(name: str, doc, file: Path | None, strict: bool = True) -> Profile:
    """The profile ``doc`` (a file's parsed contents) describes, ok False with the reason when wb
    cannot follow it. ``strict`` False (add's check before it writes): a default socket this
    login cannot place (no runtime directory) is left empty, not a reason."""
    fix = _again(name)
    if not isinstance(doc, dict):
        return _bad(name, f"its file is not a JSON object ({fix})", file)
    if unknown := [k for k in doc if k not in KEYS]:
        return _bad(name, f"its file has a key this Workbench does not know, \"{shown(unknown[0], 40)}\" "
                    f"(take it out; the keys are {', '.join(KEYS)})", file)
    v = doc.get("version")
    if type(v) is not int or v != VERSION:  # never bool: true == 1
        said = f"says version {v}" if type(v) is int else 'has no "version" that is a whole number'
        return _bad(name, f"its file {said}, and this Workbench follows version {VERSION} "
                    f"(wb update, or {fix})", file)
    for key in ("server", "model"):
        if key not in doc:
            return _bad(name, f'its file has no "{key}" ({fix})', file)
    for key in ("server", "model", "role", "socket", "description"):
        if key in doc and not isinstance(doc[key], str):
            return _bad(name, f'its file\'s "{key}" is not a string ({fix})', file)
    if why := server_why(doc["server"]):
        return _bad(name, f'its file\'s "server" is no server name: {why} ({fix})', file)
    if doc["model"] not in MODELS:
        return _bad(name, f'its file\'s "model" is neither "local" nor "any" ({fix})', file)
    if "private" in doc and type(doc["private"]) is not bool:  # never 1 or "yes": a guess either way
        return _bad(name, f'its file\'s "private" is neither true nor false ({fix})', file)
    role = doc.get("role")
    if role is not None and not routes.CUSTOM_RE.match(role):
        return _bad(name, f'its file\'s "role" is no role\'s name (wb route lists them; {fix})', file)
    if "description" in doc and (why := description_why(doc["description"])):
        return _bad(name, f"its file's \"description\" is not one: {why} ({fix})", file)
    if "socket" in doc:
        if why := socket_why(doc["socket"]):
            return _bad(name, f"its file's \"socket\" is not one: {why} ({fix})", file)
        sock = Path(doc["socket"])
    elif (sock := default_socket(name)) is None:
        if strict:
            return _bad(name, 'its file names no "socket", and this login has no runtime directory '
                        "to place the default one in ($XDG_RUNTIME_DIR is not set: run this from a "
                        "login session, or name the socket: --socket PATH)", file)
        sock = Path("")
    elif len(os.fsencode(str(sock))) > SOCKET_MAX:
        return _bad(name, f"its default socket's path is over {SOCKET_MAX} bytes ({console.where(sock)}: "
                    "name a shorter one, --socket PATH)", file)
    return Profile(name, doc["server"], sock, doc["model"], role, doc.get("description"), True, "", file,
                   private=doc.get("private") is True)


def _slurp(path) -> bytes:
    """Up to FILE_MAX + 1 bytes of the plain file ``path`` (a link to one is followed). Raises
    OSError, also for what is no plain file: a FIFO would hold `wb profiles` forever (2026-12-07),
    so it is opened without waiting for a writer and refused by what it is."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(0, "it is not a plain file")
        return fh.read(FILE_MAX + 1)


def _read(path: Path, name: str) -> Profile:
    """The profile in the file ``path``. Never raises."""
    try:
        raw = _slurp(path)
    except OSError as e:
        return _bad(name, f"its file can't be read: {e.strerror or type(e).__name__} "
                    f"({console.where(path)}: {_again(name)})", path)
    p = _parsed(raw, path, name)
    p.sha256 = hashlib.sha256(raw).hexdigest()  # the bytes followed are the bytes marked (review, 2026-12-07)
    return p


def _parsed(raw: bytes, path: Path, name: str) -> Profile:
    if len(raw) > FILE_MAX:
        return _bad(name, f"its file is over {FILE_MAX // 1024} KB, which no profile is ({_again(name)})", path)
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):  # bad JSON, bytes that aren't UTF-8, a file nested to break a parser
        return _bad(name, f"its file does not parse as JSON ({_again(name)})", path)
    return _followed(name, doc, path)


def listed() -> list[Profile]:
    """Every profile file, by name. One file is one profile, whatever is wrong with it; a server
    name two files share takes both (neither is guessed to be the real one), and only files that
    can otherwise be followed count for it, so a broken file takes nothing else down."""
    d = directory()
    try:
        entries = sorted(os.listdir(d))
    except OSError:  # no directory: no profiles
        return []
    out = []
    for entry in entries:
        if entry.startswith(".") or not entry.endswith(".json") or (d / entry).is_dir():
            continue
        stem = entry[:-len(".json")]
        if not valid_name(stem):
            # shown by its file's name, never as a profile (`mail: ok.json` would print a line
            # that starts `mail: ok`), with no mark (add can't confirm it) and no API row
            bad = _bad(shown(stem, 48) or "?", f"its name is no profile name: {NAME_SAID} "
                       f"(rename {console.where(d)}/{shown(entry, 60)})", d / entry)
            bad.misnamed = shown(entry, 60)
            out.append(bad)
            continue
        out.append(_read(d / entry, stem))
    by_server: dict[str, list[Profile]] = {}
    for p in out:
        if p.ok:  # never a misnamed file: it is never followed
            by_server.setdefault(p.server.lower(), []).append(p)
    for same in by_server.values():
        if len(same) > 1:
            for p in same:
                others = ", ".join(o.name for o in same if o is not p)
                p.ok, p.why = False, (f"its server name {p.server} is also {others}'s, and two profiles never "
                                      f"share one (give one another: wb profiles add {p.name} --server <name> "
                                      "… --force)")
    return out


def load(name: str) -> Profile:
    """Profile ``name``. Never raises: no file, or one wb cannot follow, is ok False with why."""
    name = str(name)
    if not valid_name(name):
        return _bad(shown(name, 48) or "?", f"that is no profile name: {NAME_SAID}")
    for p in listed():
        if p.name == name and not p.misnamed:
            return p
    return _bad(name, f"it has no profile file (wb profiles add {name} --server <name> --model local|any)")


# ---- can it run here, now ------------------------------------------------------------------------
def _began(pid: int) -> float | None:
    """When process ``pid`` began, as a Unix time, from /proc (its start in clock ticks after boot,
    and the boot's time); None where that can't be read. Never later than the truth: the boot's
    time is cut to a whole second and the ticks to a whole tick, both downward, so a process that
    reads as begun after a moment did begin after it."""
    try:
        ticks = int(Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[19])
        btime = next(int(ln.split()[1]) for ln in Path("/proc/stat").read_text().splitlines()
                     if ln.startswith("btime "))
        return btime + ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, StopIteration):
        return None


def _launched(pid: int, place: Path) -> bool:
    """Whether process ``pid``'s command line carries ``place`` (the profile's `<base>/<name>/s`)
    as one argument: the launcher's sandbox (bwrap's `--bind <base>/<name>/s …`, or pasta's
    with bwrap's words after it) always does, and a process that took the pid since does not.
    A fact no clock moves (review, 2026-12-07)."""
    try:
        args = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return False
    return os.fsencode(str(place)) in args


def descriptor_why(p: Profile) -> str:
    """Why the launcher's descriptor (C1) does not say profile ``p`` is up, or "". Only for a
    socket at the profile's own place in C1's layout (layout() "own"): a socket elsewhere has no
    launcher behind it, and is up when it answers a ping; one elsewhere inside the launcher's
    directory is refused here. Each case of the plan's 4.2 "Where things are" in its own words:
    missing, does not parse, a version that is not 1, another profile's, another socket than the
    one wb dials, a pid no process has, a pid another process has since (a launcher that was
    killed leaves its file behind)."""
    where_is = layout(p)
    if where_is == "launcher's":
        return (f"its socket {p.socket} is inside emacs-os-mcp's profiles directory but not at this "
                f"profile's own place, {default_socket(p.name)}: that directory is the launcher's, with "
                "other profiles' sockets and its own (drop \"socket\" from its file: wb profiles add "
                f"{p.name} … --force without --socket, or name the launcher's profile {p.name} too)")
    path = descriptor_path(p.name)
    if where_is != "own" or path is None:
        return ""
    start = "start the profile: with emacs-os-mcp, M-x emacs-os-mcp-profile-start"
    restart = "stop and start the profile: with emacs-os-mcp, M-x emacs-os-mcp-profile-restart"
    where = console.where(path)
    try:
        raw = _slurp(path)
    except FileNotFoundError:
        return f"it is not started: no descriptor at {where} ({start})"
    except OSError as e:
        return f"its descriptor {where} can't be read: {e.strerror or type(e).__name__} ({restart})"
    try:
        doc = json.loads(raw.decode("utf-8")) if len(raw) <= FILE_MAX else None
    except (ValueError, RecursionError):
        doc = None
    if not isinstance(doc, dict):
        return f"its descriptor {where} does not parse ({restart})"
    v = doc.get("version")
    if type(v) is not int or v != VERSION:
        return (f"its descriptor is of version {v if type(v) is int else 'unknown'}, and this Workbench "
                f"reads version {VERSION} (update the older of the two: wb update, or the launcher)")
    if doc.get("profile") != p.name:
        return f"its descriptor {where} is another profile's, not {p.name}'s ({restart})"
    theirs = doc.get("socket")
    if not isinstance(theirs, str) or os.path.normpath(theirs) != os.path.normpath(str(p.socket)):
        # the launcher writes its own place, which is this one: a descriptor that says another
        # is no launcher's of this layout (R9: wb dials its own path, never the descriptor's)
        said = shown(theirs, 120) if isinstance(theirs, str) and not socket_why(theirs) else "another place"
        return (f"its descriptor says its socket is at {said}, and this profile dials "
                f"{p.socket}, where the launcher puts it ({restart}; said again, the launcher and "
                "this Workbench read C1's layout differently: update both)")
    pid, started = doc.get("pid"), doc.get("started")
    if type(pid) is not int or pid <= 0 or type(started) not in (int, float):
        return f"its descriptor {where} has no pid and start time ({restart})"
    left = f"its descriptor is left over from a profile that ended: {{}} ({start})"
    try:
        os.kill(pid, 0)
    except PermissionError:  # the pid is another account's process now
        return left.format(f"process {pid} is not yours")
    except (ProcessLookupError, OverflowError, ValueError):
        return left.format(f"no process has its pid {pid}")
    began = _began(pid)
    # PID_SLACK: /proc/stat's boot time moves with the wall clock, so a clock stepped forward
    # after the launch reads the process as begun later than it did; the launcher writes the
    # descriptor seconds after its process began (once the socket answers and it is seen solo).
    # A larger step (NTP after a resume, a dual-boot RTC) is told by a clock-free fact before a
    # live profile is called left over: the launcher's process carries its s/ (_launched)
    if began is not None and began > started + PID_SLACK and not _launched(pid, path.parent / "s"):
        return left.format(f"process {pid} began after it was written, so it is another process")
    return ""


def ping(path, secs: float = PING_SECS, launcher: bool = True) -> str:
    """Why the socket at ``path`` does not answer an MCP ping by C2's wire within ``secs``, or "".
    One connection, POST /mcp with a Content-Length, the one answer read; never a half-close (the
    server takes an end-of-file for a client that hung up). wb's own client, outside any lane:
    the agent's is mcp_shim.py. A link or a plain file at the socket's place is not dialled: only
    s/ is writable inside a sandbox, and a link planted there would lead to another socket.
    ``launcher`` False: a socket outside C1's layout, whose server no launcher starts, so nothing
    there or nobody listening is "it is not started", naming the socket."""
    restart = "stop and start the profile" if launcher else "restart the server that serves it"
    where = console.where(path)
    unstarted = f"it is not started: {{}} its socket {where} (start the server that serves it there)"
    # The socket is dialled by the file it is when looked at, never by its path again: a link
    # swapped into s/ between the look and the connect would lead wb to another socket. On
    # Linux, through an O_PATH descriptor of the file itself (/proc/self/fd/N, which connect
    # takes for that socket); elsewhere by the path, after the same look.
    fd, dial = None, os.fspath(path)
    try:
        if hasattr(os, "O_PATH") and os.path.isdir("/proc/self/fd"):
            fd = os.open(path, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
            st, dial = os.fstat(fd), f"/proc/self/fd/{fd}"
        else:
            st = os.lstat(path)
    except FileNotFoundError:
        return unstarted.format("nothing is at") if not launcher else \
            f"its socket {where} is not there: No such file or directory ({restart})"
    except OSError as e:
        return f"its socket {where} is not there: {e.strerror or type(e).__name__} ({restart})"
    try:
        if not stat.S_ISSOCK(st.st_mode):
            return f"{where} is not a socket: a link or a file stands in its place ({restart})"
        return _ping(dial, where, secs, restart, None if launcher else unstarted.format("nothing listens on"))
    finally:
        if fd is not None:
            os.close(fd)


def _ping(dial: str, where: str, secs: float, restart: str, unheard: str | None = None) -> str:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode()
    head = ("POST /mcp HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n"
            f"Accept: application/json\r\nContent-Length: {len(body)}\r\n\r\n").encode()
    deadline, data = time.monotonic() + secs, b""
    slow = f"its socket {where} did not answer a ping within {secs:g} s (its server may be busy: try again, or {restart})"
    busy = (f"its socket {where} took no connection within {secs:g} s: every place in its queue was "
            f"taken (its server is busy: try again in a moment, or {restart})")
    late = slow

    def left() -> float:
        if (t := deadline - time.monotonic()) <= 0:
            raise TimeoutError
        return t
    s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
    try:
        # A solo Emacs keeps only a few connections waiting to be taken, and a connect under a
        # timeout finds a full queue as EAGAIN at once (2026-12-07, the shim's part): that is a
        # busy server, never one that is not running, so it is asked again until the deadline.
        while True:
            s.settimeout(left())
            try:
                s.connect(dial)
                break
            except BlockingIOError:
                s.close()
                late = busy
                time.sleep(min(BUSY_PAUSE, left()))
                s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        late = slow
        s.sendall(head + body)
        while len(data) < PING_MAX:
            s.settimeout(left())
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
            top, sep, rest = data.partition(b"\r\n\r\n")
            n = [ln.split(b":", 1)[1].strip() for ln in top.split(b"\r\n")[1:]
                 if ln.lower().startswith(b"content-length:")]
            if sep and n and n[0].isdigit() and len(rest) >= int(n[0]):
                break
    except TimeoutError:  # socket.timeout is this, since Python 3.10
        return late
    except (ConnectionRefusedError, FileNotFoundError) as e:  # nobody listens: unheard, when said
        return unheard or f"its socket {where} does not answer: {e.strerror or type(e).__name__} ({restart})"
    except OSError as e:
        return f"its socket {where} does not answer: {e.strerror or type(e).__name__} ({restart})"
    finally:
        s.close()
    top, _, rest = data.partition(b"\r\n\r\n")
    status = top.split(b"\r\n")[0].split()
    code = status[1].decode("ascii", "replace") if len(status) > 1 and status[0].startswith(b"HTTP/") else ""
    if code != "200":
        return (f"its socket {where} answered a ping with " + (f"HTTP {shown(code, 3)}" if code.isdigit() else "no HTTP")
                + f", not as an MCP server does ({restart})")
    try:
        answer = json.loads(rest.decode("utf-8"))
    except ValueError:
        answer = None
    if not isinstance(answer, dict) or answer.get("id") != 1 or not isinstance(answer.get("result"), dict):
        return f"its socket {where} answered a ping, but not as an MCP server does ({restart})"
    return ""


def model_why(p: Profile) -> str:
    """Why profile ``p``'s model rule is not met, or "". Its role (the one for complex work when
    the file names none) must resolve to a model as a task's does (routes.resolve); and for
    "local" that model must be served on THIS machine: a GPU-side model whose server discovery
    found here (models' loopback and own-address test), never an API model nor a server on
    another box, since what the agent reads goes wherever its model is. For "any", the lane must
    reach that model (reach_why)."""
    return _model_verdict(p)[1]


def _model_verdict(p: Profile) -> tuple[str, str]:
    """(code, why) of model_why: `profile_model`, or MODEL_UNREACHABLE for an "any" profile whose
    model its lane can't reach; ("", "") when the rule is met."""
    role = p.role or routes.ROLES[0]
    other = f"or another role: wb profiles add {p.name} … --role <role> --force"
    code = STEP_CODES["model"]
    try:
        doc = routes.read()
    except routes.RoutesError as e:
        return code, f"the roles can't be read ({console.where(routes.path())}: {shown(e)}: fix it, or wb route {role} … sets it again)"
    if role not in routes.roles_of(doc):
        return code, f"its role {role} is not one of your roles (wb route lists them; {other})"
    try:
        # hosted.json as it is (routes.resolve's `cached`): this is a listing's check, and the
        # catalog's rebuild outlasted its deadline
        m, _, _, routed = routes.resolve(role, routes.role_and_size(role, None)[1], None, cached=True)
    except routes.RoutesError as e:  # Refused: the sentence wb start would print
        return code, f"its role {role} has no model that can start: {shown(e, 400)} (wb route {role}; {other})"
    if p.model != "local":
        # "any": the role's model as it is set, but one the lane can reach (2026-12-07): another
        # box's GPU, an Ollama cloud model or a keyless one without the keyhole passed here and
        # failed every turn, the lane opening no port for it (runner.profile_ports)
        why = reach_why(m, routed.get("via") or m.kind)
        return (MODEL_UNREACHABLE, f"its role {role}'s {why} (wb route {role} sets another, {other})") if why else ("", "")
    goes = 'and a "local" profile runs only on a model server on this machine, since what its agent reads goes where its model is'
    if routed.get("via") != "gpu" or m.kind != "gpu" or m.cloud:
        return code, (f"its role {role} runs on an API model ({shown(m.id, 80)}), {goes} "
                      f"(wb route {role} gpu puts the role on this machine's models, {other})")
    if m.remote:
        return code, (f"its role {role}'s model {shown(m.id, 80)} is served from another machine, {goes} "
                      f"(wb route {role} --gpu <a model on this machine>, {other})")
    return "", ""


def reach_why(m, via: str | None = None) -> str:
    """Why a sandboxed agent's lane can't reach model ``m`` (a models.Model; ``via`` its side,
    "gpu" or "api", default its kind), else "": the lane connects to one TCP port only, the
    keyhole's or a model server's on this machine's loopback (runner.profile_ports). So an API
    model must go through the keyhole (runner.needs_keyhole: not an Ollama cloud model, nor a
    keyless one), and a GPU-side model must be served on loopback. The sentence starts with
    "model <id>", for the caller to put "its role's" or "the" in front."""
    from . import runner  # only here: runner imports half of wb
    said = f"model {shown(getattr(m, 'id', ''), 80)}"
    lane = "and a sandboxed agent's lane reaches only Workbench's keyhole or a model server on this machine's loopback"
    if m.kind == "api" or via == "api":
        from . import claude_code
        if claude_code.is_model(m) and (why := claude_code.missing()):
            # the subscription through Claude Code (#1895): `claude` installed and its token stored
            return f"{said} runs on your Claude Code subscription, but {why}"
        if runner.needs_keyhole(m):
            return ""
        how = "an Ollama cloud model, sent on by this machine's Ollama" if m.cloud else "a model with no key"
        return f"{said} is {how}, which Workbench's keyhole doesn't carry, {lane}"
    if m.cloud:
        return f"{said} is an Ollama cloud model, sent on by this machine's Ollama, {lane}"
    if getattr(m, "remote", False) or not runner._loopback(m.base_url):
        # remote: discovery's word for another host (models._scan), whatever its URL says
        return f"{said} is served from another machine, {lane}"
    return ""


def known_model(model_id: str):
    """The model behind ``model_id`` (provider/id, a `#variant` left off), GPU or API
    (models.lookup, OpenCode's catalog as hosted.json has it, never an OpenCode start), else None."""
    from . import models
    try:
        return models.lookup(str(model_id or "").split("#", 1)[0], cached=True)
    except (OSError, RuntimeError, ValueError):
        return None


def model_rule(p: Profile, m) -> str:
    """Why model ``m`` (a models.Model) is outside profile ``p``'s rule, else "": "local", a model
    served on this machine's loopback (never an API model, a cloud one or another box's); "any",
    one its lane can reach (reach_why). The rule's one copy: POST /api/driver's (model_refusal) and
    the turn's for the model it is about to run (sandbox._choose)."""
    mid = shown(getattr(m, "id", ""), 80)
    if p.model == "local":
        if m.kind != "gpu" or m.cloud or m.remote:
            return (f"{mid} is not served on this machine, and a \"local\" profile runs only on a "
                    "model server on this machine, since what its agent reads goes where its model is")
        from . import runner
        return "" if runner._loopback(m.base_url) else f"{mid} is not served on this machine's loopback"
    return reach_why(m)


def model_refusal(p: Profile, model_id: str) -> str:
    """Why conversation model ``model_id`` (provider/id, a variant left off) is outside profile
    ``p``'s rule, the sentence POST /api/driver shows (409 `profile_model`), else "": model_rule.
    A model Workbench knows neither on the GPU nor in OpenCode's catalog is refused too: nothing
    can say where it is served."""
    if (m := known_model(model_id)) is None:
        return (f"{shown(str(model_id or '').split('#', 1)[0], 80)} is no model Workbench knows (wb models lists "
                "this machine's, OpenCode's catalog the API's), so nothing says where it is served")
    return model_rule(p, m)


def _verdict(p: Profile) -> tuple[str, str, str]:
    """(the step that failed, why, its code), or ("", "", "")."""
    if not p.ok:
        return "file", p.why or "its file can't be followed", STEP_CODES["file"]
    try:
        why = context.profile_refusal(p)
        # the machine's rule kept as a code (context.profile_refused, 2026-12-07): the sentence
        # alone lost it; asked only once refused, so a listing that passes reads the rules once
        got = context.profile_refused(p) if why else None
    except RuntimeError as e:  # commands.json that doesn't parse: whether the lane is on is unknown
        return "machine", (f"wb can't tell whether this machine can hold its agent: {shown(e, 400)} "
                           "(wb doctor names the same; once it is fixed, wb profiles asks again)"), LANE_UNKNOWN
    if why:
        return "machine", why, rule_code(got[0]) if got else LANE_UNKNOWN
    if why := descriptor_why(p):
        return "descriptor", why, STEP_CODES["descriptor"]
    if why := ping(p.socket, _ping_secs(), launcher=layout(p) == "own"):
        return "socket", why, STEP_CODES["socket"]
    code, why = _model_verdict(p)
    if why:
        return "model", why, code
    return "", "", ""


def ready(p: Profile) -> tuple[bool, str]:
    """Whether profile ``p`` can run here, now, and why not: in order, the first that fails. Its
    file can be followed; this machine can hold its agent (context.profile_refusal: the
    fail-closed rules, which log nothing when asked: only a turn refused says a line); its
    launcher's descriptor says it is up, for a socket at its own place in C1's layout
    (descriptor_why); its socket answers a ping (ping); its model rule is met (model_why). Each
    reason is "<what is missing> (<the fix>)", never the profile's name in front (the line names
    it). The refusal's code (CODES) is left on ``p.code``. It starts nothing, and logs its verdict
    at verbose only: a listing is a read."""
    step, why, code = _verdict(p)
    why = shown(why, 600)
    p.code = code if why else ""
    console.detail("profiles", "can run" if not why else "cannot run", name=p.name, step=step or None,
                   model=p.model or None)
    return not why, why


# ---- what the user confirmed ---------------------------------------------------------------------
# `wb profiles add` is the user's (an agent's shell, a headless turn and a scheduled run are
# refused it). No agent in a lane can write the directory at all; a headless or scheduled driver
# is an ordinary process of the user's and could write a file by hand. So add records each file's
# fingerprint in the state directory, and `wb profiles` marks a file that is not as add wrote it.
# A mark, and nothing more (the plan's section 5): such a process could write this record too.
def _confirmed_path() -> Path:
    return store.home() / CONFIRMED


def _bytes(doc: dict) -> bytes:
    """A profile file's bytes as store.write_through writes them: the fingerprint is taken of
    what add wrote, never of a file read back (another writer could have been there since)."""
    return (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _confirm(name: str, data: bytes, by: str) -> None:
    path = _confirmed_path()
    with store.locked(store.home() / "locks" / "profiles.lock"):
        doc = store.read_json(path, {})
        doc = doc if isinstance(doc, dict) else {}
        doc[name] = {"sha256": hashlib.sha256(data).hexdigest(), "ts": store.now(), "by": by}
        store.write_json(path, doc, mode=0o600)


def changed(p: Profile) -> str:
    """Whether profile ``p``'s file is as `wb profiles add` wrote it: "" (it is, or there is no
    file), "changed" (not as confirmed), "unconfirmed" (add never wrote one of this name here, or
    the record can't be read: the lines are said all the same, review 2026-12-07). The bytes
    compared are those ``p`` was read from (Profile.sha256), never a second read: a writer that
    put the confirmed bytes back in between left a line followed from other bytes unmarked."""
    if p.file is None:
        return ""
    try:
        doc = store.read_json(_confirmed_path(), {})
    except OSError:  # a directory in its place, no permission
        return "unconfirmed"
    row = doc.get(p.name) if isinstance(doc, dict) else None
    if not isinstance(row, dict) or not isinstance(row.get("sha256"), str):
        return "unconfirmed"
    return "" if p.sha256 == row["sha256"] else "changed"


def _mark(p: Profile) -> str:
    if p.misnamed:  # add can't write a file of that name, so it can't confirm one
        return ""
    how = changed(p)
    if not how:
        return ""
    what = "its file changed since you confirmed it" if how == "changed" else \
        "its file was written by hand and you never confirmed it"
    return f" ({what}: wb profiles add {p.name} … again confirms it)"


# ---- wb profiles add -----------------------------------------------------------------------------
def add(name: str, server: str, model: str, role: str | None = None, socket: str | None = None,
        description: str | None = None, force: bool = False, by: str = "terminal",
        private: bool = False) -> tuple[Profile, bool]:
    """Write profile ``name``'s file (`wb profiles add`): atomically, a new one 0600 in a 0700
    directory, under the config files' lock and through a link (store.edit_config), and record
    its fingerprint as the user's confirmed one. A file or directory already there keeps its
    mode, as every config writer keeps one (store.write_through: a dotfiles link's target is the
    user's, #495): the file holds no secret (a server's name, a path, a sentence), and no lane
    can write it whatever its mode. (the profile, whether a file was replaced).
    Refused, nothing written, for a name or value the file could not be followed with, a server
    name another profile has, a role that is none of the user's, and a file already there without
    ``force``. With no ``description``, `mail` and `browse` take emacs-os-mcp's own sentence.
    ``private`` writes `"private": true` (context.profile_holds_data: mail on an API model, owner
    2026-12-07)."""
    if not valid_name(name):
        raise Refused(f"{shown(name, 48)!r} is no profile name: {NAME_SAID}")
    if why := server_why(server):
        raise Refused(f"--server: {why}")
    if model not in MODELS:
        raise Refused('--model is "local" (a model server on this machine) or "any" (the role\'s model as it is set)')
    if role is not None:
        try:
            have = routes.roles_of(routes.read())
        except routes.RoutesError:
            have = None  # ready says the roles can't be read; the role's shape is still checked
        if not routes.CUSTOM_RE.match(role) or have is not None and role not in have:
            raise Refused(f"--role: {shown(role, 24)!r} is not one of your roles"
                          + (f" ({', '.join(have)})" if have else "") + ": wb route lists them")
    if socket is not None:
        if socket.startswith("~"):
            socket = os.path.expanduser(socket)
        if why := socket_why(socket):
            raise Refused(f"--socket: {why}")
    if description is None:
        description = DEFAULT_DESCRIPTIONS.get(name)
    if description is not None:
        description = description.strip()
        if why := description_why(description):
            raise Refused(f"--description: {why}")
    doc = {"version": VERSION, "server": server, "model": model,
           **({"private": True} if private else {}),
           **({"role": role} if role is not None else {}),
           **({"socket": socket} if socket is not None else {}),
           **({"description": description} if description is not None else {})}
    p = _followed(name, doc, None, strict=False)
    if not p.ok:  # every value was checked above: a default socket whose path is too long
        raise Refused(f"{name}: {p.why}")
    for o in listed():
        if o.name != name and o.server and o.server.lower() == server.lower():
            raise Refused(f"{o.name} already has the server name {server}, and two profiles never share "
                          "one: give this one another --server", 1)
    d = directory()
    if d.exists() and not d.is_dir():
        raise Refused(f"{console.where(d)} is not a directory, so no profile file can be written there", 1)
    try:
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as e:
        raise Refused(f"{console.where(d)} can't be made: {e.strerror or type(e).__name__}", 1) from None
    path, replaced = d / f"{name}.json", [False]

    def read() -> dict:  # under the lock: whether a file is there is asked once, here
        replaced[0] = os.path.lexists(path)
        if replaced[0] and not force:
            raise Refused(f"{name} has a profile file already ({console.where(path)}): --force replaces it "
                          "(wb profiles shows what it says now)", 1)
        return {}
    try:
        with store.edit_config(path, read, change=f"the profile file {path.name}") as data:
            data.update(doc)
    except Refused:
        raise
    except (OSError, RuntimeError) as e:  # a target that isn't writable, a file changed under the edit
        raise Refused(str(e) if isinstance(e, RuntimeError) else
                      f"{console.where(path)} can't be written: {e.strerror or type(e).__name__}", 1) from None
    try:
        _confirm(name, _bytes(doc), by)
    except OSError as e:
        raise Refused(f"wrote {console.where(path)}, but could not record it as confirmed in "
                      f"{console.where(_confirmed_path())} ({e.strerror or type(e).__name__}): wb profiles "
                      "marks it until wb profiles add … --force can", 1) from None
    console.say("profiles", "profile replaced" if replaced[0] else "profile added", name=name, model=model,
                private=True if private else None, role=role, file=console.where(path), by=by)
    p.file = path
    return p, replaced[0]


def remove(name: str, by: str = "terminal") -> Path:
    """Delete profile ``name``'s file (`wb profiles remove`, 2026-12-07: Settings' Remove), under
    the config lock add writes it under, and its confirmed record: nothing else (its server, its
    socket, the cards that name it and every other profile stay). A link there is removed, never
    its target, as a link in the user's dotfiles is the user's. The file removed; Refused, nothing
    removed, for no such name or file."""
    if not valid_name(name):
        raise Refused(f"{shown(name, 48)!r} is no profile name: {NAME_SAID}")
    path = directory() / f"{name}.json"
    try:
        with store.locked(store.config_lock(path)):
            if not os.path.lexists(path):
                raise Refused(f"{name} has no profile file (wb profiles lists them)", 1)
            if os.path.isdir(path) and not os.path.islink(path):
                raise Refused(f"{console.where(path)} is a directory, no profile file: nothing removed", 1)
            os.unlink(path)
    except OSError as e:
        raise Refused(f"{console.where(path)} can't be removed: {e.strerror or type(e).__name__}", 1) from None
    with contextlib.suppress(OSError), store.locked(store.home() / "locks" / "profiles.lock"):
        doc = store.read_json(_confirmed_path(), {})
        if isinstance(doc, dict) and doc.pop(name, None) is not None:
            store.write_json(_confirmed_path(), doc, mode=0o600)
    console.say("profiles", "profile removed", name=name, file=console.where(path), by=by)
    return path


def wrote_line(p: Profile, replaced: bool) -> str:
    """add's one line: what it wrote, and where."""
    if p.socket == Path(""):
        sock = "socket: the default, which this login cannot place (no $XDG_RUNTIME_DIR)"
    else:
        sock = f"socket {p.socket}" + (" (the default, from its name)" if p.socket == default_socket(p.name) else "")
    role = f"role {p.role}" if p.role else f"role {routes.ROLES[0]} (the default)"
    return (f"{'replaced' if replaced else 'wrote'} {console.where(p.file)}: profile {p.name}, server {p.server}, "
            f"model {p.model}{', private' if p.private else ''}, {role}, {sock}"
            + (f'; description: "{p.description}"' if p.description else "; no description")
            + "; wb profiles says whether it can run")


def _ping_secs() -> float:
    """A ping's seconds: PING_SECS as it is now (a test shortens it), or what is left of a
    listing's one deadline (verdicts), never more."""
    at = getattr(_LISTING, "deadline", None)
    if at is None:
        return PING_SECS
    return max(0.1, round(min(PING_SECS, at - time.monotonic()), 1))


# ---- what wb profiles, GET thread/new and wb doctor say -------------------------------------------
_LISTING = threading.local()  # a listing's worker: its one deadline (_ping_secs)
_SEEN: dict = {}              # a profile's verdict as a listing found it: its key -> (when, ok, why, code)
_SEEN_LOCK = threading.Lock()
LATE = ("wb couldn't tell within {secs:g} s whether it can run: its socket may be busy (try again in a "
        "moment, or stop and start the profile)")


def _stamp(path) -> tuple | None:
    """A file's identity now (inode, size, change time), None for none: a launcher's descriptor
    written, a socket made again, reads as another key at once."""
    try:
        st = os.lstat(path)
    except (OSError, TypeError, ValueError):
        return None
    return st.st_ino, st.st_size, st.st_ctime_ns


def _seen_key(p: Profile) -> tuple:
    """What a listing's verdict holds for: the file (its place, its bytes' sha256, what wb made of
    it), its socket and its launcher's descriptor as they are now: a profile started or stopped
    since is judged again, never shown as it was (the descriptor and the socket are the files
    ready() reads; the ping's answer and the model are what the few seconds hold)."""
    return (str(p.file), p.name, p.sha256, p.ok, p.why, p.server, str(p.socket), p.model, p.private, p.role,
            _stamp(p.socket), _stamp(descriptor_path(p.name)) if valid_name(p.name) else None)


def verdicts() -> list[tuple[Profile, bool, str]]:
    """(the profile, whether it can run here now, why not) for every profile file: ready()'s, all
    at once under ONE deadline of PING_SECS for the whole list, each verdict used again for
    LIST_CACHE_SECS. One after another, three busy profiles took 9 s, past the 5 s the Emacs
    commander gives GET thread/new, so even a plain /new said the chat wasn't answering (the turn
    review, 2026-12-07). A profile not judged by the deadline is not ok (LATE). POST thread/new
    and a turn ask ready() again, fresh: this list only shows."""
    found = listed()
    now = time.monotonic()
    out: list = [None] * len(found)
    todo = []
    with _SEEN_LOCK:
        for k in [k for k, v in _SEEN.items() if now - v[0] > LIST_CACHE_SECS]:
            del _SEEN[k]
        for i, p in enumerate(found):
            if (hit := _SEEN.get(_seen_key(p))) is not None:
                p.code = hit[3]
                out[i] = (p, hit[1], hit[2])
            else:
                todo.append(i)
    deadline, got = now + PING_SECS, {}

    def judge(i: int, p: Profile) -> None:  # its own copy of the profile: a late one writes nothing returned
        _LISTING.deadline = deadline
        try:
            got[i] = (p, *ready(p))
        except Exception as e:  # noqa: BLE001 one profile's fault is that profile's row, never the list's
            p.code = STEP_CODES["file"]
            got[i] = (p, False, f"wb couldn't judge it: {shown(type(e).__name__, 60)} (wb profiles again)")
    workers = [threading.Thread(target=judge, args=(i, _copy(found[i])), name=f"profile-{i}", daemon=True)
               for i in todo]
    for w in workers:
        w.start()
    for w in workers:  # each waits only for what is left of the one deadline (and a moment past it)
        w.join(max(0.0, deadline + 0.25 - time.monotonic()))
    with _SEEN_LOCK:
        for i in todo:
            if (v := got.get(i)) is None:  # still judging: its own thread finishes alone, its verdict unused
                found[i].code = STEP_CODES["socket"]
                out[i] = (found[i], False, LATE.format(secs=PING_SECS))
            else:
                out[i] = v
                _SEEN[_seen_key(v[0])] = (time.monotonic(), v[1], v[2], v[0].code)
    return out


def _copy(p: Profile) -> Profile:
    """``p`` again as a new object: a late verdict's row, never written over by its own thread."""
    from dataclasses import replace
    return replace(p)


def row(p: Profile, ok: bool, why: str) -> dict:
    """One profile as `wb profiles --json` and GET thread/new's `profiles` say it: `why`, `code`
    (ready()'s, CODES) and `description` left out when empty, a description only from a file wb
    can follow."""
    return {"profile": p.name, "ok": ok, **({"why": why} if why else {}),
            **({"code": p.code} if not ok and p.code else {}),
            **({"description": p.description} if p.ok and p.description else {})}


def report(found: list | None = None) -> list[dict]:
    """[{"profile", "ok", "why", "code", "description"}] for every profile file (row): `wb profiles
    --json`, and the list GET /api/v1/thread/new answers as `profiles`. ``ok`` is ready()'s. A
    file whose name is no profile name has no row: no client could address it."""
    return [row(*v) for v in (verdicts() if found is None else found) if not v[0].misnamed]


def detail(found: list | None = None) -> list[dict]:
    """`wb profiles --json` (2026-12-07, Settings' Sandboxes): report()'s rows, each with what its
    file says too, for a file wb can follow: `server`, `socket` (the path wb dials), `model`,
    `private`, `role` (null: the default, significant) and `cards`, the door cards that name it
    ([{card, server_tools}], `server_tools` null for every tool of its server: cards.doors). The
    API's `profiles` stays report()'s: a client picks a profile, it needn't know its socket."""
    from . import cards  # only here: cards imports routes and schema, and a listing seldom needs them
    found = verdicts() if found is None else found
    try:  # the cards are read only when a profile has a file to show: none, no card read
        doors = cards.doors() if any(p.ok for p, _, _ in found) else []
    except (OSError, RuntimeError, ValueError):
        doors = []
    out = []
    for p, ok, why in found:
        if p.misnamed:
            continue
        r = row(p, ok, why)
        if p.ok:
            r.update(server=p.server, socket=str(p.socket) if p.socket != Path("") else None, model=p.model,
                     private=p.private, role=p.role,
                     cards=[{"card": d["card"], "server_tools": d["server_tools"]} for d in doors if d["profile"] == p.name])
        out.append(r)
    return out


def none_line() -> str:
    return (f"no profile file in {console.where(directory())}: wb profiles add <profile> --server <name> "
            "--model local|any writes one (a profile is a sandboxed agent with one MCP server; the user "
            "sees the file first)")


def _line(p: Profile, ok: bool, why: str) -> str:
    """One profile's line, naming it once: every reason, this machine's (context.profile_refusal)
    too, is "<what is missing> (<the fix>)" without the profile's name. A file whose name is no
    profile name is said by its file's name."""
    who = f'file "{p.misnamed}"' if p.misnamed else p.name
    # "private" said where the file says it: on "any" it is what keeps the answer and the network
    # closed (context.profile_holds_data); a "local" profile is private by its model, and its line stays as it was
    return f"{who}: " + ("ok" if ok else f"cannot run: {why}") + (" [private]" if p.ok and p.private else "") + _mark(p)


def lines(found: list | None = None) -> list[str]:
    """`wb profiles`: a line per profile, `mail: ok` or `mail: cannot run: <what is missing> (<the
    fix>)`, a file not as the user confirmed it marked, then its description when it has one; with
    no profile file, one line saying so and how to add one."""
    found = verdicts() if found is None else found
    if not found:
        return [none_line()]
    out = []
    for p, ok, why in found:
        out.append(_line(p, ok, why))
        if p.ok and p.description:
            out.append(f"  {p.description}")
    return out


def net_line() -> tuple[bool | None, str]:
    """wb doctor's line on the agents' own network (context.profile_net_why, Phase 3b,
    2026-12-07): (True, …) where a namespace of its own holds each sandboxed agent; else (None,
    …) with why not and its fix, since "any" profiles still run on the lane's port rule alone
    and only those that hold the user's data ("local", or "private": true) wait (their own lines
    say so)."""
    if lane.kind() == "seatbelt":  # Phase 3m: lane.sealed's own rule, no namespace
        return True, "the agents' network: Seatbelt's sealed profile, TCP to its model's localhost port alone"
    why = context.profile_net_why()
    if not why:
        return True, "the agents' network: a namespace of its own, nothing but its loopback and its model"
    return None, (f"the agents' network: no namespace of its own here: {why}; \"any\" profiles that are not "
                  "private run on the lane's port rule")


def doctor_lines() -> list[tuple[bool | None, str]]:
    """wb doctor's lines, only when a profile file exists: a heading, the agents' network
    (net_line), then `wb profiles`'s own.
    (True, …) a profile that can run; (False, …) a file wb cannot follow, which is a mistake to
    fix; (None, …) the heading, a description, and a profile that cannot run now: its Emacs not
    being started is the everyday state (a profile runs only while the user wants it). None in
    an agent's shell: the profiles are the user's."""
    if store.caller_kind() == "agent" or not (found := verdicts()):
        return []
    out: list[tuple[bool | None, str]] = [(None, "sandbox profiles (wb profiles):"), net_line()]
    for p, ok, why in found:
        out.append((True if ok else None if p.ok else False, _line(p, ok, why)))
        if p.ok and p.description:
            out.append((None, f"  {p.description}"))
    return out
