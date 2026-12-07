"""`wb sandbox-run` (2026-12-07, the builders' pathways): run a program that CALLS Workbench (a bot,
a script, another agent) in an EMPTY lane whose network is the web app's port alone.

The owner, 2026-12-07: support the unsandboxed ways, the sandboxed ones, "AND sandboxing the
applications that call in". A sandboxed conversation (sandbox.py) holds the agent Workbench runs;
this holds the program on the other side of the API, so a client given a token cannot do more with
it than the token allows, nor read what the user keeps beside it.

- **The lane** is a sandboxed conversation's, drawn for a program instead of OpenCode: it reads the
  system (context.PROFILE_SYSTEM, split around the user's hidden list and workbench's own files,
  context._hidden), the device nodes a program opens, the program's own file and the interpreter its
  `#!` line names (context._run_roots), the Python wb runs on, and what `--read` names; it writes
  only its own empty home (HOME, TMPDIR and the working directory) and `--dir`; it connects to no
  UNIX socket made outside it and to ONE TCP port, the web app's (chat.port()). lane.py's
  allow-only mode (`--only-ports`, `--need-abi`, `--no-list`): a kernel that can't hold all of it
  stops the program (exit 126), never a weaker lane.
- **Its own network** (Phase 3b's netns.py, reused as a sandboxed turn uses it; the coordinator,
  2026-12-07): where this kernel makes an unprivileged network namespace (context.profile_net_why,
  the probe kept once a boot), the lane's command runs in one with nothing but its loopback, where
  the web app's port is the relay's, carried over a UNIX socket in the run's net/ to this process's
  end (netns.Bridges) and on to the web app's 127.0.0.1 alone. Every other host is ENETUNREACH,
  netlink sees only `lo`, and the lane's port rule, blind to addresses, stops mattering. Where the
  probe fails, the lane alone, as before, said in one stderr line.
- **Fail closed** (refusal): macOS (Seatbelt has no network rule here: Phase 3m's Seatbelt profile
  for context.profile_wrap is not this lane's yet), no Landlock, the lane off
  for everything (`"paths": ["*"]`), Landlock below ABI 9 (a UNIX socket made outside the lane is not
  held: the session bus, the SSH and GPG agents). Exit 3, the program never run.
- **The token** (`--token NAME`): one of `wb server token`'s, an agent's or a delegate's, never the
  user's own key. Workbench keeps only its sha256, so the secret is read from the file the Connect
  page has the user keep it in (chat.tokens_dir()/NAME, or `--token-file`), checked against NAME's
  hash, and given to the program as WORKBENCH_TOKEN beside WORKBENCH_URL (ask_workbench.py's names,
  the skill's and the MCP server's), never printed, never in argv. The file itself stays outside the
  lane (context.private_paths), so the program holds the token and not where it is kept.
- **The environment** is made from nothing: PATH (the interpreters' directories, then the system's),
  LANG, HOME and TMPDIR in its own home, WORKBENCH_URL, WORKBENCH_TOKEN. None of the user's.
- **Who runs it**: the user, in their own terminal. Never a model's shell or an agent's
  (store.under_model) nor a headless conversation or a scheduled run (store.unattended): that would
  hand a token to a program the user never chose (cli.SANDBOX_RUN_REFUSED).

Its console line (src `sandbox`): the program's name and its exit status, nothing of its arguments,
its environment or the token.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

from . import chat, console, context, lane, netns, store

SRC = "sandbox"
RUN_DIR = "sandbox-run"            # under $WB_HOME: each run's own directory, removed when it ends
HOME_DIR = "home"                  # in it: the program's HOME, TMPDIR and default working directory
URL_VAR, TOKEN_VAR = "WORKBENCH_URL", "WORKBENCH_TOKEN"  # ask_workbench.py's URL_VARS[0], TOKEN_VARS[0]
LANG = "C.UTF-8"
REFUSED_EXIT = 3                   # the lane can't hold, or the token can't be given: never run


class Refused(Exception):
    """The program can't be run as asked: the sentence says why and what to do (exit 3)."""


def refusal() -> str | None:
    """Why this machine can't hold a program's lane, or None: context.profile_refused's machine
    rules (macos, no-lane, lane-off, no-tcp-rule, old-landlock), each sentence with its way out.
    Never a weaker lane instead."""
    if context._macos():
        return ("macOS's lane (Seatbelt) has no network rule here, so the program would have the "
                f"whole network (run it on a Linux machine whose kernel has Landlock ABI {context.PROFILE_ABI} "
                "or newer)")
    version = lane.abi()
    if lane.kind() is None or not version:
        return ("this machine has no lane (its kernel has no Landlock), so nothing would hold the "
                f"program (run it on a kernel with Landlock ABI {context.PROFILE_ABI} or newer)")
    try:
        on = context.lane_on()
    except RuntimeError as e:  # commands.json doesn't parse: whether the lane is on is unknown, so no
        return f"wb can't tell whether the lane is on: {e}"
    if not on:
        return ('the lane is off for everything, and wb sandbox-run never runs a program without it '
                f'(take "*" out of "paths" in {context.commands_path()})')
    if version < context.PROFILE_ABI:
        return (f"this kernel's Landlock is ABI {version}; below {context.PROFILE_ABI} a lane can't close "
                "the program's network to one port and keep it from your session bus and SSH and GPG "
                f"agents (run it on a kernel with Landlock ABI {context.PROFILE_ABI} or newer)")
    return None


def secret(name: str, token_file: str | None = None) -> str:
    """NAME's token, read from ``token_file`` (default chat.tokens_dir()/NAME, where the Connect
    page has the user save it) and checked against the sha256 Workbench keeps: Refused for a name
    with no token, a file missing or unreadable, or one holding another token (revoked and made
    again, say). The sentence never holds the token."""
    if not (isinstance(name, str) and chat.AGENT_NAME.fullmatch(name)):
        raise Refused("a token's name is 1 to 32 of a-z, 0-9 and - (wb server token list names them)")
    rec = chat.agent_tokens().get(name)
    if rec is None:
        raise Refused(f"no token named {name} (wb server token add {name}, or the web app's Connect "
                      "page, makes one; save it where --token-file says)")
    path = Path(token_file).expanduser() if token_file else chat.tokens_dir() / name
    try:
        got = path.read_text(encoding="utf-8").strip().split("\n")[0].strip()
    except (OSError, UnicodeDecodeError) as e:
        raise Refused(f"{name}'s token can't be read from {path} ({getattr(e, 'strerror', None) or 'not text'}): "
                      "save it there when it is made (mode 600), or name its file with --token-file") from None
    if not hmac.compare_digest(hashlib.sha256(got.encode()).hexdigest(), rec["sha256"]):
        raise Refused(f"{path} doesn't hold {name}'s token (made again since it was saved?): save the "
                      f"one wb server token add {name} printed, or name its file with --token-file")
    return got


def place_refusal(raw: str, what: str) -> str | None:
    """Why ``raw`` can't be granted (--dir, --read), or None: an existing place, never the whole of
    / or the home, nor in a place that holds credentials or workbench's own (context.lane_refusal,
    a task's grants' rule: the tokens' directory is one)."""
    if not os.path.exists(os.path.expanduser(raw)):
        return f"{what} {raw}: there is no such file or directory"
    return context.lane_refusal(raw)


def program_path(name: str) -> str:
    """The program to run, by its path: `name` itself when it has a slash, else the first on the
    user's PATH. Refused when there is none."""
    found = os.path.abspath(os.path.expanduser(name)) if os.sep in name else shutil.which(name)
    if not found or not os.path.isfile(found) or not os.access(found, os.X_OK):
        raise Refused(f"no program {name} to run (give its path, or put it on your PATH)")
    return found


def draw(home: Path, program: str, port: int, workdir: str | None = None, reads=()) -> dict:
    """The program's lane, as lane.wrap takes it: `writes` (its home, the sink, --dir), `reads`,
    `unix` (none), `ports` ([port]), `need_abi`, and its PATH. Split around the hidden places as a
    sandboxed conversation's lane is (context.profile_lane, whose comments say why each part)."""
    hidden = context._hidden()
    unread = hidden | {os.path.realpath(p) for p in context.PROFILE_UNREAD}
    out: list[str] = []
    for p in (*context.PROFILE_SYSTEM, *context.PROFILE_DEVICES):
        if os.path.exists(p):
            out += [q for q in context._split(p, unread) if q == p or not os.path.islink(q)]
    roots = context._run_roots(program)
    whole = {"/", os.path.realpath(Path.home())}
    installs = roots | {os.path.realpath(p) for p in (sys.prefix, sys.base_prefix, sys.exec_prefix) if p}
    for p in sorted(installs | {os.path.realpath(os.path.expanduser(r)) for r in reads}):
        if p not in whole and not any(p == q or context._under(p, q) for q in map(os.path.realpath, out)):
            out += context._split(p, hidden)
    writes = [str(home), context.PROFILE_SINK, *([os.path.realpath(os.path.expanduser(workdir))] if workdir else [])]
    # the interpreters' directories first, so `#!/usr/bin/env python3` finds the one the lane reads
    dirs = [os.path.dirname(x) for x in sorted(roots) if os.path.isfile(x) and os.access(x, os.X_OK)]
    return {"writes": [p for p in writes if os.path.exists(p)], "reads": list(dict.fromkeys(out)),
            "unix": [], "ports": [port], "need_abi": context.PROFILE_ABI,
            "path": os.pathsep.join(dict.fromkeys([*dirs, *os.defpath.split(os.pathsep)]))}


def environment(home: Path, drawn: dict, port: int, token: str | None) -> dict:
    """The program's whole environment, made from nothing (the module's docstring)."""
    return {"PATH": drawn["path"], "LANG": LANG, "HOME": str(home), "TMPDIR": str(home),
            URL_VAR: f"http://127.0.0.1:{port}", **({TOKEN_VAR: token} if token else {})}


def run(argv: list[str], token: str | None = None, token_file: str | None = None,
        workdir: str | None = None, reads=()) -> int:
    """Run ``argv`` in its lane and return its exit status (128+N for a signal N). Refused (before
    anything runs) for a machine that can't hold the lane, a token that can't be given, a place
    that can't be granted, or no program."""
    if why := refusal():
        raise Refused(why)
    port = chat.port()
    # Its own network namespace where this kernel makes one (Phase 3b's netns.py, the probe cached
    # once a boot: context.profile_net_why): then only its loopback, where the web app's port is a
    # relay's carried over a UNIX socket to the web app and nowhere else, so the lane's port rule,
    # blind to addresses, netlink and every other host stop mattering. Elsewhere the lane alone, as
    # before, said in one line so the user knows which they got (the coordinator, 2026-12-07).
    why_open = context.profile_net_why()
    closed = not why_open
    if not closed and port in context.daemon_ports():
        raise Refused(f"the web app's port, {port}, is one where this machine may also have "
                      f"{context.daemon_ports()[port]}, and the lane's TCP rule sees the port alone "
                      "(move the web app: wb server on <another port>)")
    for raw, what in ([(workdir, "--dir")] if workdir else []) + [(r, "--read") for r in reads]:
        if why := place_refusal(raw, what):
            raise Refused(why)
    if workdir and not os.path.isdir(os.path.expanduser(workdir)):
        raise Refused(f"--dir {workdir}: not a directory")
    program = program_path(argv[0])
    key = secret(token, token_file) if token else None
    if not closed:  # one line, once nothing is left to refuse
        print(f"wb sandbox-run: no network namespace here ({why_open}); the program runs on the lane's "
              "port rule alone, which sees the port and not the address", file=sys.stderr, flush=True)
    # The run's directory holds its home (the lane's one place to write) and, beside it and outside
    # the lane, net/: the namespace's UNIX sockets, which only the relay and this process touch
    base = store.home() / RUN_DIR / secrets.token_hex(8)
    base.mkdir(mode=0o700, parents=True)
    home, net = base / HOME_DIR, base / context.PROFILE_NET
    bridges = None
    try:
        home.mkdir(mode=0o700)
        drawn = draw(home, program, port, workdir, reads)
        cmd = lane.wrap(drawn["writes"], [program, *argv[1:]], drawn["reads"], drawn["unix"],
                        only_ports=drawn["ports"], need_abi=drawn["need_abi"], no_list=True)
        if closed:
            net.mkdir(mode=0o700)
            bridges = netns.Bridges(str(net))
            bridges.model(port, "127.0.0.1")       # the namespace's port P carried to the web app's alone
            cmd = netns.wrap(str(net), [port], netns.serve_port([port]), cmd)
        env = environment(home, drawn, port, key)
        cwd = os.path.realpath(os.path.expanduser(workdir)) if workdir else str(home)
        proc = subprocess.Popen(cmd, env=env, cwd=cwd)
        while True:
            try:
                code = proc.wait()
                break
            except KeyboardInterrupt:  # the terminal's ^C reached the program too: its exit says
                continue
    finally:
        if bridges:
            bridges.close()
        shutil.rmtree(base, ignore_errors=True)
    code = 128 - code if code < 0 else code
    console.say(SRC, "a program ran in its lane", program=os.path.basename(program)[:64], exit=code,
                netns=closed)
    return code
