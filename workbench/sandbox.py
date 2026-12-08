"""A sandboxed conversation's turns (Phase 4 of the 2026-12-06 plan, 2026-12-07).

A sandboxed conversation is a headless OpenCode thread (headless.py) whose roster row names a
PROFILE (`profile`, profiles.py): POST /api/v1/thread/new opens it, its agent runs in the profile's
EMPTY lane (context.profile_lane) with one MCP server, and every turn is this module's, never the
orchestrator's (headless.turn hands it here whole).

- **Its backing task.** A `store.SandboxTask` in `$WB_HOME/sandbox/sb_<16 hex>/` (store.sandbox_name
  of the thread), one per conversation: the lease, the keyhole and the meter need a task, and
  context's lane and layer are drawn for one. Outside tasks/ and with a name `wb start` refuses, so
  no `wb` command lists it. Everything of the conversation but its rows is under it: task.json,
  rules/ (the layer, an API model's catalog), opencode/ (the agent's home, the session's database,
  its empty work/), serve.log, the turn's events (EVENTS: the agent's tool output).
- **One turn.** The profile checked again (profiles' steps: an Emacs stops between turns), the model
  its role resolves to (or the conversation's setting, inside the profile's rule: model_refusal),
  the GPU lease or a provider slot with the keyhole and the meter, then the layer, then the lane is
  drawn (its one TCP port is the keyhole's or the loopback model server's: runner.profile_ports),
  then `opencode serve --stdio` INSIDE the lane and `opencode run --server` OUTSIDE it, both with
  one password made for the turn (3a's finding, run on OpenCode 2.4.1: `run` alone dials a private
  server on a port the kernel picks, which no allow-only lane can name). The session id is wb's
  (minted at thread/new: `run --session` creates it), `--title` the fixed one on the first turn (no
  title request spent), a compaction the API asked for is POSTed to the server before the prompt.
  Where this machine makes one (context.profile_net_closed, Phase 3b, 2026-12-07) the server runs
  in a network namespace of its own (netns.py around lane.py): nothing but its loopback, the
  model's port a relay's there, carried out over a UNIX socket in the backing task's net/ to the
  turn's keyhole (an API model's, or a local model's keyless one: never the model's server
  itself), and its own port carried out the same way to net/serve.sock. The client runs in a
  namespace and a lane of its own whose one address is that socket, and this process's own POSTs
  go to the socket with no redirect followed (the review of 2026-12-07: both followed a poisoned
  server's 302 to any host). Each namespace is a PID namespace: nothing the agent starts outlives
  the turn.
  The prompt goes on the client's stdin, never its argv: /proc/<pid>/cmdline is readable by any
  process of any user, an ordinary task's lane included, for the whole turn (the reach review,
  2026-12-07; `opencode run` 2.4.1 reads a piped stdin as its message).
- **Its environment** is made from nothing: none of the driver's (the user's keys, PATH entries,
  OPENCODE_CONFIG_CONTENT, any of which would reach past the keyhole or the layer). The password
  lives in the two processes' environments and this process's memory, never in a file.
- **An interrupt** (headless.kill: SIGTERM to the driver) asks the server to interrupt the session,
  then ends it: killing the client alone leaves the server's turn running and paying (the probe of
  2026-12-07). A driver killed outright closes the server's stdin, which ends it.

Nothing of it in the console log but ids, names, counts, times and sizes: never a prompt, a reply,
an argv after `--`, the password, or a URL with it.
"""
from __future__ import annotations

import base64
import contextlib
import glob
import http.client
import json
import os
import secrets
import select
import signal
import subprocess
import threading
import time
import urllib.parse
from pathlib import Path

from . import chat, claude_code, console, context, headless, lane, meter, models, netns, profiles, routes, runner, store

SRC = "sandbox"
TITLE = "sandbox: {profile}"   # its roster title and its session's: never cut from anyone's words
EVENTS = headless.EVENTS       # the turn's `run --format json` output, under the backing task
SERVE_LOG = "serve.log"        # the server's stderr, under the backing task (its size alone is logged)
# compact.json in the backing task (chat.sandbox_compact_path): POST compact's ask, for the next turn
COMPACT = chat.SANDBOX_COMPACT
STARTED = "session.started"    # in the backing task: a turn's client was started, so its session exists
SERVE_WAIT = 60                # seconds for `serve --stdio`'s one {"url"} line (0.3 s measured; a first start builds the db)
URL_MAX = 4096                 # bytes of that line read at most: a server saying more is no server of ours
SERVE_GRACE = 5                # seconds the server has to end once its stdin closes (0.1 s measured)
HTTP_S = 10                    # one request to the server (compact)
INTERRUPT_S = 3                # the interrupt's, on the way out: kill waits headless.STOP_GRACE (10 s) in all
USER = "opencode"              # the server's Basic user; the password is OPENCODE_PASSWORD
UNREACHABLE = profiles.MODEL_UNREACHABLE  # every code is profiles' (CODES): the API's and the turn's one table
DAY_CAP = "usage_limit"        # the day cap reached on an API model: the error rows' own word (chat-api.md)
_tick = time.monotonic


class Refused(Exception):
    """A sandboxed turn that can't run: ``why`` (a sentence with its fix, for the reply) and
    ``code`` (the API's word for it: profiles.CODES)."""

    def __init__(self, why: str, code: str):
        super().__init__(why)
        self.why, self.code = why, code


sandboxed = chat.sandboxed  # the profile of sandboxed conversation ``t``, else ""


def backing(t: dict, profile: str | None = None) -> store.SandboxTask:
    """Conversation ``t``'s backing task, made (0700, its task.json) the first time."""
    task = store.SandboxTask(store.sandbox_name(t["thread"]))
    if not task.exists:
        task.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(task.dir, 0o700)
        store.write_json(task.dir / "task.json", {"name": task.name, "thread": t["thread"],
                                                  "profile": profile or sandboxed(t), "created_at": store.now(),
                                                  "sandbox": True})
    return task


def events_path(tid: str) -> Path:
    """Where conversation ``tid``'s turn writes its events: its backing task's directory."""
    return store.SandboxTask(store.sandbox_name(tid)).dir / EVENTS


def drop_closed(days: float) -> int:
    """`wb gc`'s (store.ARCHIVE_DAYS, its --days): the backing task of every sandboxed conversation
    closed and quiet for ``days`` (its roster `closed`, its last row and last turn both older), and
    of one no roster row names any more, its directory as old: everything of it but its rows, the
    OpenCode home and session database holding every tool output (every mail its agent read)
    among them, stayed in the state directory for good (the reach review, 2026-12-07). One still
    open keeps its own, however old; its spend stays in spend-api.jsonl. How many went."""
    import shutil
    root = store.sandbox_dir()
    if not root.is_dir():
        return 0
    cutoff, gone = store.now() - days * 86400, 0
    boxes = {store.sandbox_name(t["thread"]): t for t in chat.threads(live=False) if sandboxed(t)}
    for d in sorted(root.iterdir()):
        try:
            if not d.name.startswith(store.SANDBOX_PREFIX) or d.is_symlink() or not d.is_dir():
                continue
            t = boxes.get(d.name)
            if t is not None and (t.get("state") != "closed" or headless.running(t["thread"])):
                continue
            last = max(float(t.get("ts") or 0), headless.last_active(t["thread"])) if t is not None \
                else d.stat().st_mtime
            if last >= cutoff:
                continue
            shutil.rmtree(d)  # never follows a link inside
            gone += 1
            console.detail(SRC, "gc: a closed sandboxed conversation's backing task removed", task=d.name,
                           days=int((store.now() - last) // 86400), on_roster=t is not None)
        except OSError as e:
            console.detail(SRC, "gc: a backing task not removed", task=d.name, err=console.err(e))
    return gone


# ---- the model ---------------------------------------------------------------------------------------
# The profile's model rule has one copy, profiles' (model_rule, reach_why): the API refuses a
# thread/new and a POST /api/driver with it, and the turn asks it again of the model it is about
# to run (a model set before the profile changed, a role routed elsewhere since)
model_of = profiles.known_model        # the model behind a setting's id (a `#variant` left off), else None


def reach_refusal(p, m: models.Model) -> str:
    """Why profile ``p``'s lane can't reach model ``m`` (its role's, or the one set), or ""."""
    return profiles.model_rule(p, m)


def model_refusal(p, model_id: str) -> str:
    """Why conversation setting ``model_id`` (POST /api/driver's, a `#variant` allowed) is outside
    profile ``p``'s rule, or "" (profiles.model_refusal: POST /api/driver refuses with it, 409
    `profile_model`). Asked again at each turn: a model set before the profile changed. A turn
    runs on the profile's role's model instead of one refused."""
    return profiles.model_refusal(p, model_id)


def role_model(p) -> tuple[models.Model, dict]:
    """The model profile ``p``'s role resolves to, as a task's would (routes.resolve, as
    profiles.model_why asks it), and the routed keys; Refused `profile_model` when it can't."""
    role = p.role or routes.ROLES[0]
    try:
        m, _, _, routed = routes.resolve(role, routes.role_and_size(role, None)[1], None)
    except routes.RoutesError as e:
        raise Refused(f"its role {role} has no model that can start: {profiles.shown(e, 400)} (wb route {role})",
                      profiles.STEP_CODES["model"]) from None
    return m, {**routed, "role": role}


def needs_opencode(p) -> bool:
    """Whether profile ``p``'s turns run on OpenCode: every role but one on the Claude Code
    subscription (#1895), whose turns are `claude -p` alone, so a machine with Claude Code and no
    OpenCode runs them too (the owner, 2026-12-07: both products at parity). A role that can't
    resolve says so later, in its own refusal: True here."""
    from . import claude_code
    try:
        m, _ = role_model(p)
    except Refused:
        return True
    return not claude_code.is_model(m)


def _choose(p, tid: str, setting: dict, row: dict) -> tuple[models.Model, str, dict, tuple]:
    """The turn's model, its `-m` (with the effort's variant), the routed keys, and the profile's
    role's own model with its keys (the turn's way back when OpenCode refuses the set one): the
    role's model, or the conversation's set model where the profile's rule takes it; a set model
    it doesn't is the row's `refused`. A setting OpenCode refused before (headless._refused_before,
    on this setting's `ts`) runs the role's own model with no variant until the setting changes,
    an effort alone too: its variant was retried, a second lease and server each turn (the turn
    review, 2026-12-07). Refused UNREACHABLE for a model the lane can't reach, DAY_CAP for an API
    model at the day cap (meter.refusal's sentence: the keyhole would refuse its first request,
    in OpenCode's words)."""
    own, routed = role_model(p)
    m = own
    want = setting.get("model") if isinstance(setting.get("model"), str) else ""
    effort = setting.get("effort") if isinstance(setting.get("effort"), str) else ""
    if (want or effort) and (before := headless._refused_before(tid, setting)):
        row["refused"] = before
        effort = ""
    elif want:
        cand = model_of(want)
        why = model_refusal(p, want)
        if not why and cand is not None and cand.kind == "api" and meter.refusal(cand, routed["role"]):
            why = "spend"  # its price unknown, or the day's cap reached: the role's own model instead
        if why or cand is None:
            row["refused"] = want
            console.detail(SRC, "the set model is outside the profile's rule: the role's own", thread=headless._name(tid),
                           refused=headless._name(want), model=headless._name(m.id))
        else:
            m = cand
    if why := reach_refusal(p, m):
        raise Refused(why, UNREACHABLE)
    if m.kind == "api" and (why := meter.refusal(m, routed["role"], advice=False)):
        raise Refused(why, DAY_CAP)
    return m, f"{m.id}#{effort}" if effort else m.id, routed, (own, routed)


# ---- the profile, again at the turn -------------------------------------------------------------------
def refusal(p) -> tuple[str, str]:
    """(code, why) for why profile ``p`` can't run now, or ("", ""): profiles.ready, its steps in
    its order (its file, this machine, its launcher, its socket's ping, its model rule) and the
    code it leaves on ``p.code``, the one table the API answers with too. Asked at every turn: an
    Emacs stops between turns."""
    ok, why = profiles.ready(p)
    if ok:
        return "", ""
    return getattr(p, "code", "") or profiles.STEP_CODES["file"], why


# ---- the prompt ---------------------------------------------------------------------------------------
def prompt(msgs: list[dict], cut: dict | None = None, stopped: dict | None = None) -> str:
    """A sandboxed turn's prompt: an interrupt's line first (chat.stopped_note, as any turn's),
    then a cut turn's quote (headless.CUT), then each message's text alone. Never the origin
    repository's path, the orchestrator's opening, the skill, a `[web chat]` head or a message id to
    answer with `wb chat reply`: its agent runs no shell and holds none of those. What it is told of
    its server is the server's own instructions (4.2, R10)."""
    text = lambda ms: "\n\n".join(str(m.get("text") or "") for m in ms if isinstance(m, dict))  # noqa: E731
    body = text(msgs)
    if cut:
        body = headless.CUT.format(why=cut.get("why") or "restart", doing="",
                                   said=text(cut.get("messages") or []) or "(nothing left to quote)") + body
    if stopped is not None:
        note = chat.stopped_note(*(stopped.get(k) or [] for k in ("told", "acked")))
        body = f"{note}\n\n{body}"
    return body


# ---- the layer, the environment ------------------------------------------------------------------------
def write_layer(task: store.SandboxTask, p, m: models.Model, tools: list | None = None) -> Path:
    """The turn's config layer: context.profile_layer (the rules, the one server, the user's
    servers stubbed off, no instruction or skill) and runner.profile_config (the model's provider,
    small_model, the hidden agents, compaction) merged, 0600 in the backing task's rules/ (a local
    server's key, the keyhole's token). ProfileRefused from the former. ``tools``: a door card's
    `server_tools` (door.drive's ``t``), the server's tools alone its agent may call; a
    conversation's turn has none: all of them."""
    doc = models._merge(context.profile_layer(task, p, tools), runner.profile_config(task, m))
    path = context.rules_dir(task) / "opencode.json"
    store.write_json(path, doc)
    os.chmod(path, 0o600)
    return path


def _path() -> str:
    """The turn's PATH: the system's own (os.defpath), after the directories of what running
    OpenCode execs (context._run_roots: its binary, or npm's wrapper and the interpreter it names),
    so `#!/usr/bin/env node` finds the node the lane reads. None of the user's PATH."""
    prog = context.opencode_program()
    dirs = [os.path.dirname(x) for x in sorted(context._run_roots(prog)) if prog
            and os.path.isfile(x) and os.access(x, os.X_OK)]
    return os.pathsep.join(dict.fromkeys([*dirs, *os.defpath.split(os.pathsep)]))


def environment(task: store.SandboxTask, drawn: dict, layer: Path) -> dict:
    """Both processes' environment, made from nothing (as 3a's real test ran it): the lane's own
    directories (context.profile_home_env), $PWD its empty work/, the layer and wb's agent with
    the OpenCode plugin removed, the project's and Claude Code's files off, OPENCODE_ENV, the
    turn's password, and an API model's own catalog. None of the driver's environment."""
    content = {"agents": json.loads(json.dumps(context.AGENT_ENTRY)), "plugins": [context.PLUGIN_OFF]}
    env = {"PATH": _path(), "LANG": "C.UTF-8", **drawn["env"], "PWD": drawn["cwd"],
           "OPENCODE_CONFIG": str(layer), "OPENCODE_CONFIG_CONTENT": json.dumps(content),
           **dict.fromkeys(runner.PROJECT_CONFIG_OFF, "1"), **dict.fromkeys(runner.CLAUDE_CODE_OFF, "1"),
           **runner.OPENCODE_ENV, "OPENCODE_PASSWORD": secrets.token_urlsafe(24)}
    if (catalog := runner.catalog_path(task)).is_file():
        env["OPENCODE_MODELS_PATH"] = str(catalog)
    return env


# ---- the server -----------------------------------------------------------------------------------------
def _url(proc: subprocess.Popen, wait: float) -> str:
    """The server's `{"url": …}` line, its first, within ``wait`` seconds: an http URL on
    127.0.0.1 with a port, else "" (it died, said something else, or took too long). Read from
    the pipe's descriptor as it comes, under the one deadline: a buffered readline after select
    blocked past it on a part of a line with no newline, until the server exited, the GPU lease
    or the provider slot held all that time (the turn review, 2026-12-07). URL_MAX bytes at most."""
    fd, buf = proc.stdout.fileno(), b""
    deadline = _tick() + wait
    while b"\n" not in buf and len(buf) < URL_MAX:
        if (left := deadline - _tick()) <= 0:
            return ""
        if not select.select([fd], [], [], left)[0]:
            continue
        try:
            chunk = os.read(fd, URL_MAX - len(buf))
        except OSError:
            return ""
        if not chunk:  # it ended
            return ""
        buf += chunk
    line, nl, _ = buf.partition(b"\n")
    if not nl:
        return ""
    try:
        url = json.loads(line)["url"]
        u = urllib.parse.urlsplit(url)
        return url.rstrip("/") if u.scheme == "http" and u.hostname == "127.0.0.1" and u.port else ""
    except (ValueError, TypeError, KeyError, AttributeError):
        return ""


def _drain(serve: subprocess.Popen) -> threading.Thread:
    """The server's stdout read to its end after the url line, the bytes dropped: a pipe nobody
    reads blocks the server mid-turn once 64 KiB wait in it (the turn review, 2026-12-07; 2.4.1
    prints nothing more, but nothing promises it). Ends at the server's end (_end_serve)."""
    fd = serve.stdout.fileno()

    def run():
        with contextlib.suppress(OSError):
            while os.read(fd, 65536):
                pass
    th = threading.Thread(target=run, name="sandbox-serve-drain", daemon=True)
    th.start()
    return th


class _UnixHTTP(http.client.HTTPConnection):
    """An HTTP connection to the server's UNIX socket (net/serve.sock), by the short path of a
    descriptor of its directory (a socket's path is 108 bytes at most)."""

    def __init__(self, net: str, timeout: float):
        super().__init__("127.0.0.1", timeout=timeout)
        self.net = net

    def connect(self):
        fd = os.open(self.net, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            import socket
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                s.settimeout(self.timeout)
                s.connect(netns.at(fd, netns.SERVE))
            except BaseException:
                s.close()
                raise
            self.sock = s
        finally:
            os.close(fd)


def _post(where, password: str, path: str, body: dict | None = None, timeout: float = HTTP_S) -> dict | None:
    """One POST to the turn's server (Basic `opencode:<password>`, never through a proxy): its
    JSON answer, None when it failed. ``where``: the server's URL (`http://127.0.0.1:<port>`), or
    ("unix", net) for one in its own namespace, reached at net/serve.sock itself. http.client,
    one connection to that one place: a redirect is an answer like any other (a 3xx: None),
    never followed with the password to wherever it points (urllib's opener did, to any host:
    the review of 2026-12-07)."""
    auth = base64.b64encode(f"{USER}:{password}".encode()).decode()
    data = b"" if body is None else json.dumps(body).encode()
    try:
        if isinstance(where, tuple):
            conn = _UnixHTTP(where[1], timeout)
        else:
            u = urllib.parse.urlsplit(where)
            if u.scheme != "http" or u.hostname != "127.0.0.1" or not u.port:
                return None
            conn = http.client.HTTPConnection("127.0.0.1", u.port, timeout=timeout)
        try:
            conn.request("POST", path, body=data, headers={
                "Authorization": f"Basic {auth}", "Content-Length": str(len(data)),
                **({"Content-Type": "application/json"} if body is not None else {})})
            r = conn.getresponse()
            raw = r.read(1 << 20)
            if not 200 <= r.status < 300:
                return None
            got = json.loads(raw or b"{}")
            return got if isinstance(got, dict) else {}
        finally:
            conn.close()
    except (OSError, ValueError, http.client.HTTPException):
        return None


def _descendants(pid: int) -> list[tuple[int, float | None]]:
    """Process ``pid``'s descendants now, each with its start (chat._started), from
    /proc/<pid>/task/*/children: OpenCode starts its MCP servers (the profile's shim) in groups of
    their own, so the signals to the server's group never reach them (the turn review, 2026-12-07)."""
    out, todo, seen = [], [pid], {pid}
    while todo:
        for f in glob.glob(f"/proc/{todo.pop()}/task/*/children"):
            try:
                kids = [int(k) for k in Path(f).read_text().split()]
            except (OSError, ValueError):
                continue
            for k in kids:
                if k not in seen:
                    seen.add(k)
                    out.append((k, chat._started(k)))
                    todo.append(k)
    return out


def _end_serve(serve: subprocess.Popen, drain: threading.Thread | None = None) -> None:
    """The server ended: its stdin closed (it ends on EOF), then its group signalled past
    SERVE_GRACE, and what it started in groups of their own (the profile's shim) killed with it;
    its stdout closed once the drain read its end."""
    kids = _descendants(serve.pid)
    with contextlib.suppress(OSError):
        serve.stdin.close()
    try:
        serve.wait(timeout=SERVE_GRACE)
    except subprocess.TimeoutExpired:
        headless._killpg(serve.pid, signal.SIGTERM)
        try:
            serve.wait(timeout=SERVE_GRACE)
        except subprocess.TimeoutExpired:
            headless._killpg(serve.pid, signal.SIGKILL)
            serve.wait()
    headless._killpg(serve.pid, signal.SIGKILL)  # what it left running in its group
    for pid, began in kids:  # and outside it: the same process alone, never a pid used again since
        if chat._alive(pid, began):
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
    if drain is not None:
        drain.join(SERVE_GRACE)
        if drain.is_alive():
            return  # something still holds the pipe's end: its descriptor kept, never closed under a read
    with contextlib.suppress(OSError):
        serve.stdout.close()


# What a refused lane says, by lane.py's own words, each as the turn says it: a fixed sentence, never
# the text serve.log holds after the mark (the server's own stderr: a poisoned one writes whatever
# it likes there, and its words were the API's `why`, the review of 2026-12-07)
LANE_SAID = (  # macOS's first (Phase 3m): its sentences name Landlock too ("a Seatbelt profile doesn't
             # stand for" ABI N). What sandbox-exec said of a refused trial (lane.trial_said) stays
             # in serve.log alone, the backing task's file: the server writes there too, so no word
             # of it reaches the user or the console (the 3b review's rule, 2026-12-07)
             ("sandbox-exec refused the sealed profile", "", "macOS's sandbox-exec refused the sealed profile"),
             ("Seatbelt", "", "its Seatbelt profile can't hold what the lane asks"),
             ("TCP port", "no-tcp-rule", "its Landlock has no TCP rule"),
             ("Landlock ABI", "old-landlock", "its Landlock is older than the profile needs"),
             ("needs Landlock", "no-lane", "it has no Landlock"))


def _report(fd: int | None, wait: float = 1.0) -> str:
    """netns.py's word on the descriptor only it held (``--report``): its REFUSED line, or ""
    (it set up and closed it, or said nothing within ``wait``). Closes ``fd``."""
    if fd is None:
        return ""
    buf = b""
    try:
        deadline = _tick() + wait
        while len(buf) < 4096 and (left := deadline - _tick()) > 0:
            if not select.select([fd], [], [], left)[0]:
                break
            chunk = os.read(fd, 4096 - len(buf))
            if not chunk:
                break
            buf += chunk
    except OSError:
        pass
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)
    text = buf.decode(errors="replace")
    return text.splitlines()[0] if text.startswith(netns.REFUSED) else ""


def _lane_refused(log: Path, exit: int | None, said_netns: str = "") -> tuple[str, str] | None:
    """(why, code) when the server never started because netns.py refused the agent's network
    namespace (``said_netns``, its line on the descriptor only it held: _report), or lane.py the
    lane (exit 126 and its REFUSED line in serve.log: the kernel holds less than was drawn,
    lane.Unheld), else None. It read as "OpenCode's server didn't start", with no profile_* code
    (the turn review, 2026-12-07). A namespace refused after the probe said yes (a switch turned
    since, a limit reached) drops the probe's verdict, so `wb profiles` asks the kernel again: on
    netns.py's own word alone, never on a line in serve.log, which the server writes (a poisoned
    one faked it, dropping the verdict and opening the probe's race: the review of 2026-12-07)."""
    if said_netns:
        (store.home() / context.NET_CACHE).unlink(missing_ok=True)
        # netns.py's own text (the kernel's errno), never the server's
        reason = said_netns[len(netns.REFUSED):].split("; not running", 1)[0].strip(" ()")[:200]
        return (f"this machine's kernel refused the agent's own network namespace ({reason or 'no reason given'}) "
                "(wb profiles asks the kernel again and says what this machine can hold)"), profiles.rule_code("local-net")
    if exit != 126:
        return None
    try:
        text = log.read_bytes()[-4096:].decode(errors="replace")
    except OSError:
        return None
    if lane.REFUSED not in text:
        return None
    said = text[text.index(lane.REFUSED) + len(lane.REFUSED):].split("\n", 1)[0]
    rule, reason = next(((r, w) for mark, r, w in LANE_SAID if mark in said), ("", "no reason given"))
    return (f"this machine's kernel refused the sandbox's lane ({reason}) "
            "(wb profiles says what this machine can hold)"), profiles.rule_code(rule)


def _fresh(net: str) -> None:
    """The turn's net/ made anew, 0700: a killed turn's sockets gone, nothing in its place."""
    d = Path(net)
    if d.is_symlink() or (d.exists() and not d.is_dir()):
        d.unlink()
    elif d.is_dir():
        import shutil
        shutil.rmtree(d)
    d.mkdir(mode=0o700)
    os.chmod(d, 0o700)


def _bridged(task: store.SandboxTask, net: str, ports: list[int]) -> netns.Bridges:
    """The turn's ends of the namespace's bridges, on this side (netns.Bridges, in this process:
    they end with it): each model port's UNIX socket carried to the model's one address, the
    turn's keyhole (runner.profile_endpoint), and nowhere else. A port with no endpoint gets no
    end: the relay inside then reaches nothing."""
    _fresh(net)
    bridges = netns.Bridges(net)
    try:
        at = runner.profile_endpoint(task)
        for port in ports:
            if at and at[1] == port:
                bridges.model(port, at[0])
        return bridges
    except BaseException:
        bridges.close()
        raise


def _net_refused(drawn: dict, who: dict) -> dict | None:
    """The row's refusal of a turn whose profile holds the user's data and whose network isn't
    closed, else None: right before its server (or its claude -p, #1895) would start."""
    # its network closed: its namespace, or on a Mac Seatbelt's sealed profile, which names the
    # address with the port and has no rule for UDP (Phase 3m: context.profile_net_closed)
    # either word refuses: its model not "any", or `holds_data` not False (a lane that doesn't say
    # counts as one that holds the user's data); never let through on one of them alone
    if drawn.get("net") or lane.kind() == "seatbelt" or (drawn.get("model") == "any" and drawn.get("holds_data") is False):
        return None
    console.say(SRC, "turn refused", **who, code=profiles.rule_code("local-net"))
    said = 'model "local"' if drawn.get("model") != "any" else '"private": true'
    why = (f"{said} needs the agent's own network namespace, which this turn didn't get "
           "(wb profiles says what this machine can hold)")
    return {"why": why, "code": profiles.rule_code("local-net"), "error": profiles.rule_code("local-net")}


def _serve_and_run(t: dict, task: store.SandboxTask, wrap, drawn: dict, env: dict, model: str, text: str,
                   resumed: bool, compact: dict | None, turn=None) -> dict:
    """The server in the lane, the client outside it, one turn: the row's fields. The prompt
    ``text`` goes on the client's stdin, never its argv (the module's note). Where the lane has a
    network namespace (`net`, context.profile_lane: Phase 3b, 2026-12-07) the server runs in it
    (netns.py outside lane.py), on a port fixed inside; the client runs in a namespace of its
    own whose one address (netns.CLIENT_PORT) is carried to the server's serve.sock, and in the
    profile's lane with that one port (``wrap(cmd, client_port=…)``); this process's own POSTs go
    to serve.sock itself. Without `net` the client gets the lane alone, its one port the server's.
    A profile that holds the user's data (its lane's `holds_data`: "local", or "private": true,
    context.profile_holds_data) never runs without its network closed, `net` or on a Mac
    Seatbelt's sealed profile (Phase 3m): refused here again, right before its server would start
    (the review of 2026-12-07). On a Mac both the server and the client run under lane.sealed,
    the client's one TCP port the server's, with no namespace.

    ``turn(url, env, drawn) -> dict``: the client side in place of a conversation's one run, its
    fields merged into the row (the orchestrator's door, door.py, 2026-12-07: its runs and its
    repair round, on this one server, its namespace and its bridges, never a copy of them). Its
    clients run through drawn["client"] (client_argv), whose ``url`` answers nowhere else. With
    it, ``t`` has no `thread`: `who` names the caller in the console lines, and no thread is
    marked."""
    tid, session = t.get("thread"), t["session"]
    who = t.get("who") or {"thread": headless._name(tid)}
    net, ports = drawn.get("net"), list(drawn.get("ports") or ())
    if refused := _net_refused(drawn, who):
        return refused
    inside = netns.serve_port(ports) if net else 0
    serve_argv = [*runner.opencode_bin(), "serve", "--stdio", "--port", str(inside), "--hostname", "127.0.0.1"]
    began = _tick()
    bridges, serve, where, report = None, None, None, None
    url, done, out, drain = "", False, {}, None
    try:
        if net:
            bridges = _bridged(task, net, ports)
            report, told = os.pipe()  # netns.py's word, on a descriptor the server never holds
            argv = netns.wrap(net, ports, inside, wrap(serve_argv), report=told)
        else:
            argv, told = wrap(serve_argv), None
        try:
            # this turn's server's stderr alone: appended to, it grew turn by turn with nothing to trim it
            with open(task.dir / SERVE_LOG, "wb") as log:
                # its own group, never the driver's: an interrupt's SIGTERM to the driver must reach the
                # server only after the driver asked it to interrupt the session (_end_serve's caller)
                serve = subprocess.Popen(argv, cwd=drawn["cwd"], env=env, stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, stderr=log, start_new_session=True,
                                         pass_fds=() if told is None else (told,))
        finally:
            if told is not None:
                os.close(told)
        if tid:  # a conversation's: recover finds its server by it
            headless._mark(tid, serve=serve.pid, serve_start=chat._started(serve.pid))
        url = _url(serve, SERVE_WAIT)
        if url and net:
            # the server's own word is its port inside, which only the relay reaches: anything else
            # is no server of this turn's. The client dials its own namespace's one address
            url = f"http://127.0.0.1:{netns.CLIENT_PORT}" if urllib.parse.urlsplit(url).port == inside else ""
        where = ("unix", net) if net else url
        if not url:
            size = (task.dir / SERVE_LOG).stat().st_size if (task.dir / SERVE_LOG).exists() else 0
            with contextlib.suppress(subprocess.TimeoutExpired):
                serve.wait(timeout=1 if serve.poll() is None else 0)
            said, report = _report(report), None
            console.say(SRC, "server didn't start", **who, ms=headless._ms(began),
                        exit=serve.poll(), stderr=console.size(size) if size else None, netns=bool(net),
                        refused=bool(said) or None)
            if refused := _lane_refused(task.dir / SERVE_LOG, serve.poll(), said):
                return {"why": refused[0], "code": refused[1], "error": refused[1]}
            return {"why": "OpenCode's server didn't start in the sandbox (its stderr is serve.log in the "
                           f"{t.get('backing_said') or 'conversation'}'s backing task)"}
        _report(report, 0)  # it set up: nothing to read
        report = None
        # any other client of this server (the orchestrator's door) runs as this turn's does: its
        # argv through drawn["client"], never as it is (its URL answers only inside that namespace)
        drawn["client"] = lambda cmd: client_argv(wrap, drawn, url, cmd)
        drain = _drain(serve)
        console.detail(SRC, "server up", **who, pid=serve.pid, ms=headless._ms(began),
                       netns=bool(net))
        if turn is not None:
            out.update(turn(url, env, drawn))
            done = True
            return out
        password = env["OPENCODE_PASSWORD"]
        if compact is not None:
            # the API's ask (chat.compact writes it): on the server, before the prompt; the run then
            # goes on at once on the summary (the 2026-12-07 probe: POST …/compact `{}`, no wait
            # needed). Removed once the server took it, or when no session is there to compact;
            # a failed POST leaves it for the next turn (the turn review, 2026-12-07)
            got = _post(where, password, f"/api/session/{session}/compact", {}) if resumed else None
            out["compacted"] = got is not None
            if got is not None or not resumed:
                chat.sandbox_compact_path(tid).unlink(missing_ok=True)
            console.say(SRC, "session compacted" if got is not None else "compact skipped: no session yet"
                        if not resumed else "compact failed: asked again next turn", thread=headless._name(tid))
        argv = client_argv(wrap, drawn, url, [*runner.opencode_bin(), "run", "--server", url, "--session", session,
                                               "--agent", context.AGENT, "-m", model, "--auto", "--format", "json",
                                               *(() if resumed else ("--title", TITLE.format(profile=sandboxed(t))))])
        (task.dir / STARTED).touch()  # its session exists from here (`run --session` creates it), whatever the turn does
        p = headless._run(tid, argv, env, drawn["cwd"], events=task.dir / EVENTS, stdin=text)
        done = True
        out.update(exit=p.returncode, **headless._opencode_outcome(p.returncode, p.stdout or "", p.stderr or ""))
        return out
    finally:
        if report is not None:
            _report(report, 0)
        if url and not done:  # stopped mid-turn: the server's turn is interrupted, then it ends
            said = _post(where, env["OPENCODE_PASSWORD"], f"/api/session/{session}/interrupt", timeout=INTERRUPT_S)
            console.detail(SRC, "session interrupted" if said is not None else "interrupt unanswered", **who)
        if serve is not None:
            _end_serve(serve, drain)
        if bridges is not None and not bridges.close():  # after the server: the interrupt went through them
            console.say(SRC, "a bridge to the agent's namespace still running", **who)


def client_argv(wrap, drawn: dict, url: str, argv: list[str]) -> list[str]:
    """How the turn's client (``argv``, `opencode run --server <url>`) runs: in the profile's lane
    with TCP to the server's port alone (``wrap``'s client lane), and where the turn has a
    network namespace (`net`), in one of its own too, whose one address is that port, carried to
    the server's serve.sock (netns.client_wrap). Real OpenCode 2.4.1's client, outside both,
    followed a server's 302 or 307 to any address, and the server's home was the agent's to
    plant a plugin in (the review of 2026-12-07). Any other client of the turn's server (the
    orchestrator's door) runs through this too."""
    port = urllib.parse.urlsplit(url).port
    cmd = wrap(argv, client_port=port)
    return netns.client_wrap(drawn["net"], port, cmd) if drawn.get("net") else cmd


def _claude(t: dict, task: store.SandboxTask, p, m: models.Model, routed: dict, wrap, drawn: dict, text: str,
            compact: dict | None, turn=None) -> dict:
    """A claude-code turn (#1895, claude_code.py): `claude -p` in OpenCode's place, in the same
    lane (``wrap``: the profile's socket directory and the keyhole's port, its reads Claude
    Code's binary), the same network namespace and bridges (netns.py, its one way out the
    keyhole), the same refusal of a profile that holds data with no closed network. No server:
    each run is one process, its prompt on stdin, its stream-json on the events file, its stderr
    in claude.log (lane.py's and netns.py's refusals read as _serve_and_run reads them). The
    conversation's Claude Code session (claude_code.session_id of wb's) is started once and
    resumed after (its transcript in the turn's own CLAUDE_CONFIG_DIR, kept across turns).

    ``turn(run) -> dict``: the door's runs (door._claude_turn), ``run(prompt, resumed, schema,
    events)`` each; without it, the conversation's one run. A compact ask is dropped with a line:
    Claude Code compacts its own session."""
    tid = t.get("thread")
    who = t.get("who") or {"thread": headless._name(tid)}
    if refused := _net_refused(drawn, who):
        return refused
    net, ports = drawn.get("net"), list(drawn.get("ports") or ())
    kh = runner.CURRENT.get("keyhole")
    if kh is None or not kh.port:  # _leased starts it first: never, but no turn goes without it
        return {"why": "the turn's keyhole isn't up, and a claude-code turn reaches its model only through it"}
    session = claude_code.session_id(t["session"])
    mcp = claude_code.write_mcp(task, p, context.profile_server(p)["command"])
    tools = t.get("server_tools")
    listed = claude_code.server_tools(p.socket) if tools is not None else None
    env = claude_code.environment(drawn, kh.port, kh.token, m.name, routed.get("thinking") == "on")
    if compact is not None:
        chat.sandbox_compact_path(tid).unlink(missing_ok=True)
        console.say(SRC, "compact skipped: Claude Code compacts its own session", **who)
    began = _tick()

    def run(prompt_: str, resumed: bool, doc: dict | None, events: Path) -> dict:
        cmd = wrap(claude_code.argv(m.name, mcp, p.server, tools, listed, session, resumed, doc))
        report = told = None
        if net:
            (Path(net) / netns.SERVE).unlink(missing_ok=True)  # the last run's relay bound it
            report, told = os.pipe()  # netns.py's word, on a descriptor claude never holds
            cmd = netns.wrap(net, ports, netns.serve_port(ports), cmd, report=told)
        fds = () if told is None else (told,)
        try:
            if t.get("door") is not None:
                from . import door
                res = door._client(cmd, env, drawn["cwd"], events, prompt_, t["secs"], t, pass_fds=fds,
                                   tally=claude_code.tally)
            else:
                res = headless._run(tid, cmd, env, drawn["cwd"], events=events, stdin=prompt_, pass_fds=fds)
        except BaseException:  # a stop, the door's timeout: netns.py's end of the pipe goes too
            if report is not None:
                with contextlib.suppress(OSError):
                    os.close(report)
            raise
        finally:
            if told is not None:
                os.close(told)
        log = task.dir / claude_code.LOG
        log.write_text(res.stderr or "", encoding="utf-8", errors="replace")
        said = _report(report, 1.0)
        if refused := _lane_refused(log, res.returncode, said):
            console.say(SRC, "claude -p didn't start", **who, exit=res.returncode, refused=True, netns=bool(net))
            return {"why": refused[0], "code": refused[1], "error": refused[1]}
        out = {"exit": res.returncode, **claude_code.outcome(res.returncode, res.stdout or "", res.stderr or "")}
        console.detail(SRC, "claude -p ran", **who, exit=res.returncode, outcome=out.get("outcome") or "error",
                       ms=headless._ms(began), session="resumed" if resumed else "new", netns=bool(net))
        return out

    bridges = _bridged(task, net, ports) if net else None
    try:
        if turn is not None:
            return turn(run)
        return run(text, claude_code.session_exists(drawn, session), None, task.dir / EVENTS)
    finally:
        if bridges is not None and not bridges.close():
            console.say(SRC, "a bridge to the agent's namespace still running", **who)


# ---- one turn ------------------------------------------------------------------------------------------
def _leased(t: dict, task: store.SandboxTask, p, m: models.Model, routed: dict, model: str, text: str,
            resumed: bool, compact: dict | None, turn=None) -> dict:
    """The model held (the GPU lease, or a provider slot, its keyhole and its meter), the layer
    written, the lane drawn, then the turn: the row's fields. ``turn``: _serve_and_run's client
    side in place of a conversation's (the orchestrator's door, door.py, 2026-12-07: one copy of
    the lease, the keyhole, the layer, the lane, the server and its namespace for both)."""
    api = m.kind == "api"
    spec = {**{k: v for k, v in task.spec.items() if k not in ("via", "model", "order")},
            "via": "api" if api else "gpu", "model": m.id, "role": routed.get("role"),
            **({"order": routed["order"]} if routed.get("order") else {})}
    store.write_json(task.dir / "task.json", spec)
    say = lambda _msg: None  # noqa: E731 the lease's own lines are its log's (models: gpu, API slot)
    runner.CURRENT.update(model=m, api=api)
    try:
        if api:
            meter.book_left(task)                  # a killed turn's requests in flight, first (#1801)
            meter._METERS.pop(str(task.dir), None)  # this turn's model's meter: a setting may have changed it
            runner.pin_api(task, m)
            meter.for_task(task, m)
        else:  # an API turn's pins and catalog, gone: a setting moved the conversation to the GPU
            if runner.api_entry(task):
                task.set_status(api_entry={})
            runner.catalog_path(task).unlink(missing_ok=True)
        with models.lease_for(m, task.name, say) as lease:
            if not api:
                try:
                    lease.load()
                except (KeyError, RuntimeError, OSError) as e:
                    return {"why": f"the model {m.id} could not be loaded: {console.scrub(str(e))[:200]}"}
            if api and runner.needs_keyhole(m):
                # up before the lane is drawn: its port is the lane's one (runner.profile_ports)
                try:
                    runner.CURRENT["keyhole"] = runner.start_keyhole(task, m)
                except Exception as e:  # noqa: BLE001 keyhole.KeyholeError: its own sentence, no key in it
                    return {"why": runner.keyhole_failure(e, m.provider)}
                if claude_code.is_model(m):
                    # Claude Code in OpenCode's place (#1895): no layer, no catalog; its lane reads
                    # its binary, and nothing of OpenCode's
                    prog = claude_code.program()
                    wrap, drawn = context.profile_wrap(task, p, runner.profile_ports(task),
                                                       programs=[prog] if prog else [])
                    out = _claude(t, task, p, m, routed, wrap, drawn, text, compact, turn=turn)
                    out["metered"] = True  # a plan's ledger rows (no dollars), never `usd` (headless.spend)
                    return out
                runner.write_catalog(task)
            elif not api:
                # a local model's keyless one, the same way: the model server's inference alone,
                # never its whole API (the review of 2026-12-07: /api/pull, /api/push, /api/delete)
                try:
                    runner.CURRENT["keyhole"] = runner.start_local_keyhole(task, m)
                except Exception as e:  # noqa: BLE001 keyhole.KeyholeError: its own sentence
                    return {"why": f"the model {m.id} can't be reached through the sandbox's keyhole: "
                                   f"{console.scrub(str(e))[:200]}"}
            layer = write_layer(task, p, m, t.get("server_tools"))
            wrap, drawn = context.profile_wrap(task, p, runner.profile_ports(task))
            out = _serve_and_run(t, task, wrap, drawn, environment(task, drawn, layer), model, text, resumed, compact,
                                 turn=turn)
            if api:
                out["metered"] = True  # its money is the ledger's (headless.spend)
            return out
    finally:
        if kh := runner.CURRENT.pop("keyhole", None):
            kh.close()  # books what is still in flight
        runner.CURRENT.pop("model", None)
        runner.CURRENT.pop("api", None)


def turn(t: dict, msgs: list[dict]) -> dict:
    """One turn of sandboxed conversation ``t`` with messages ``msgs`` (acknowledged already, as
    headless.turn's): its row in turns.jsonl, its answer, its end (headless._close). A refusal
    is the row's `why`, `code` and `error` (the reply's code), and no lane is drawn. A turn that
    ran is never replaced: the role is resolved once, at its start, and OpenCode's refusal of the
    set model (or its effort's variant) alone runs it again, on that role's own model (the turn
    review, 2026-12-07: resolved again after every turn, a role that failed then replaced a paid
    answer with a refusal, its metered spend dropped too)."""
    tid, session = t["thread"], t["session"]
    name = sandboxed(t)
    d = headless.thread_dir(tid)
    began = store.now()
    row: dict = {"ts": began, "ids": [m["id"] for m in msgs], "driver": "opencode", "host": "sandbox",
                 "profile": name, "outcome": "error"}
    setting = chat.driver_setting({"thread": tid})
    if st := setting.get("ts"):
        row["set_ts"] = st
    stop_at = d / headless.STOPPED_FILE
    stopped = store.read_json(stop_at, None)
    stopped = stopped if isinstance(stopped, dict) and not headless._held_since(tid, float(stopped.get("ts") or 0)) else None
    cut = None
    try:
        task = backing(t, name)
        # its session exists once a turn's client started (STARTED), whatever that turn did; a row
        # that ran says so too (one from before the mark)
        resumed = (task.dir / STARTED).exists() or any(r.get("session") == session for r in headless.turns(tid))
        cut_at = headless.words_dir(t) / headless.CUT_FILE  # a cut turn's quoted messages: its backing task's
        cut = store.read_json(cut_at, None)
        cut = cut if isinstance(cut, dict) else None
        cut_at.unlink(missing_ok=True)  # quoted once, run or not
        compact = store.read_json(chat.sandbox_compact_path(tid), None)
        compact = compact if isinstance(compact, dict) else None
        p = profiles.load(name)
        code, why = refusal(p)
        if why:
            raise Refused(why, code)
        m, model, routed, (own, own_routed) = _choose(p, tid, setting, row)
        row["model"] = model
        if claude_code.is_model(m):  # Claude Code runs the turn (#1895): its own session's state
            row["driver"] = "claude"
            resumed = claude_code.session_exists({"env": context.profile_home_env(task)},
                                                 claude_code.session_id(session))
        stop_at.unlink(missing_ok=True)  # said once, by a turn that sends its prompt
        headless._turn_began(tid, row["driver"], "sandbox", msgs, resumed, cut, row, model, profile=name)
        text = prompt(msgs, cut, stopped)
        out = _leased(t, task, p, m, routed, model, text, resumed, compact)
        row.update(out)
        if model != own.id and headless._opencode_no_model(out):
            # OpenCode refused the set model (or its effort's variant) before any step: once more on
            # the role's own, no variant, the setting kept as refused until it changes (headless.turn's
            # rule); nothing of the first try's failure stays on the row
            console.say(SRC, "the set model was refused: the role's own", thread=headless._name(tid),
                        refused=headless._name(model), model=headless._name(own.id))
            for k in out:
                if k not in ("compacted", "metered"):
                    row.pop(k, None)
            row.update(refused=setting.get("model") or model, model=own.id)
            if why := reach_refusal(p, own):
                raise Refused(why, UNREACHABLE)
            row.update(_leased(t, task, p, own, own_routed, own.id, text, resumed, None))
    except (Refused, context.ProfileRefused) as e:
        code = e.code if isinstance(e, Refused) else profiles.rule_code(getattr(e, "rule", ""))
        row.update(why=str(e), code=code, error=code)
        console.say(SRC, "turn refused", thread=headless._name(tid), profile=headless._name(name), code=code)
    except OSError as e:
        row["why"] = f"the sandbox couldn't be set up: {e.strerror or e}"
        console.say(SRC, "turn couldn't start", thread=headless._name(tid), err=console.err(e))
    if row.get("outcome") == "ran":
        row["session"] = session  # its id is wb's (--session): it exists now
    answers = msgs or [m for m in (cut or {}).get("messages") or [] if isinstance(m, dict) and m.get("id")]
    return headless._close(t, row, answers, began, journal=True)
