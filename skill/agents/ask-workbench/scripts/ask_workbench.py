#!/usr/bin/env python3
"""Hand a request to Workbench's driver (the lead: Claude Code or OpenCode, whichever listens
on the web chat) through the chat's API, and print the driver's replies.

    ask_workbench.py "<request>" [--repo PATH | --thread ID] [--file F]... [--timeout S] [--key K]
    ask_workbench.py --after <message or reply id> [--timeout S]     # wait for a later report
    ask_workbench.py --driver [--repo PATH | --thread ID]            # the model and effort, the choices
    ask_workbench.py --model M --effort E [--repo PATH | --thread ID]  # set either, from the next turn

--repo names the project (an absolute path): the request goes to the driver's conversation in it
(the most recently active of several), else to whichever session listens; --thread names one
conversation, one this token opened or the user lent it (`wb server token lend`). On stderr,
"[to <conversation>]" or "[to whichever driver listens]" says where it went, and with a
conversation the command that opens it in a terminal.

--driver prints the model and reasoning effort the conversation's next turn runs on (Claude Code
or OpenCode), then the models offered and the effort levels; --model and --effort (one or both)
set them from its next turn, a turn running now going on as it began. Any model id the driver
takes is accepted, listed or not; a new model drops an effort set before it unless --effort names
one: under Claude Code it then runs at the session's own level (/effort) where there is one, else at
the model's default; on OpenCode, at the model's default variant. With --repo or --thread, that
conversation's; else, for a token scoped to one project, that project's (one scoped to several
names one), else the one listening.

Environment: WORKBENCH_URL (the chat's address, e.g. http://localhost:8090) and WORKBENCH_TOKEN
(this agent's token, from `wb server token add <name>`), or WORKBENCH_TOKEN_FILE, a file holding it
(mode 0600: the token stays out of configs, argv and shell history); CLAUDE_WB_URL and
CLAUDE_WB_TOKEN, their names before 2.2, still work. A token made `--as-user` (`wbu-`) speaks as
the user: its requests are the user's own words. Standard library only.

Prints each of the driver's replies to stdout as it comes, and on stderr the ids to follow up
with and which driver answered ("[answered by OpenCode (<its model>)]", when the chat says).
Exit status: 0 when the driver's turn is done (with no driver listening: a reply, then 10 s with
none), 1 on an error or the timeout (still at work: wait again with --after), 2 when no driver is
listening to a new request, the message expired unread, or the chat stays unreachable, 3 when the
token is refused, 4 when its turn failed on the host (an error row: a usage or rate limit, an
outage), which won't run it again: send it again, after the reset stderr names. One the host runs
again by itself (`retry: auto`) is waited on to its real answer. Only a new request needs a listener: --after, and a wait whose driver goes away,
wait on. A send or a wait the server cuts (it restarts on an update) is asked again for up to two
minutes; a send carries an Idempotency-Key, so it never lands twice. A send still unreachable then exits 2 naming its key: it may have landed, and the
same request again with --key K is answered with that message if it did, never sent twice.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import quote, urlencode

WAIT_EACH = 300  # seconds one GET /api/wait may hold (the server's default)
# A wait cut by the server going away for a moment (it re-execs itself on a code change, `wb
# update` or a restart of its unit; a proxy in front answers 502 to 504 meanwhile) is
# asked again after a pause growing from RETRY_FIRST to RETRY_MOST seconds: it ended the client at
# once with a bare error and no `--after` id (#1107, 2026-11-23). A chat cut longer than any
# restart takes (OUTAGE_MOST seconds in a row: `wb server off`, the machine asleep, a tunnel down)
# ends it with exit 2 and the `--after` id, never a wait to the deadline (an hour by default:
# the #1107 review, 2026-11-23)
TRANSIENT = (502, 503, 504)
# The variables, the new names first: the old ones (CLAUDE_WB_*) named one driver where either
# answers (#1366, 2026-11-25), and an install made before 2.2 still sets them
URL_VARS, TOKEN_VARS = ("WORKBENCH_URL", "CLAUDE_WB_URL"), ("WORKBENCH_TOKEN", "CLAUDE_WB_TOKEN")
# the token read from a file instead (#1724): a config can name the file, never hold the secret
TOKEN_FILE_VAR = "WORKBENCH_TOKEN_FILE"
# the chat's driver names (a reply's `driver.tool`, the listener's `driver`), as a person reads them
DRIVERS = {"claude": "Claude Code", "opencode": "OpenCode", "agy": "Antigravity"}
RETRY_FIRST, RETRY_MOST = 1.0, 15.0
OUTAGE_MOST = 120.0
# With no driver listening the chat answers a wait at once, so the client looks again every
# QUIET_PAUSE seconds: a driver that delegated the work and closed, or a later session that adopted
# its tasks, can still reply (`wb chat reply --to <id>`). It gave up after 60 s, and `--after`
# refused at once, though the reply could still come (#1697, 2026-12-03)
QUIET_PAUSE = 5.0
# with nobody listening no turn's end is recorded, so a reply is the answer once nobody has
# listened for ALONE_GRACE after it: a listener that blinks out (`wb server off`/on, the mod's
# `wb events` child replaced) while its driver still works ended a follow at "On it" (#1697's
# review, 2026-12-03); the MCP server's get_reply keeps the same grace
ALONE_GRACE = 2 * QUIET_PAUSE
class _Stay(urllib.request.HTTPRedirectHandler):
    """No redirect is followed: urllib sends the Authorization header on to wherever a 3xx points,
    so a redirect could carry the token off this machine (the chat never sends one: a 3xx comes
    back as its status; #1138, the MCP server's this-machine-only check is moot otherwise)."""
    def redirect_request(self, *args, **kwargs):
        return None


# straight to the chat, never through an http_proxy from the environment: the token would pass it
_open = urllib.request.build_opener(urllib.request.ProxyHandler({}), _Stay).open


class Refused(Exception):
    """The token was refused (401, 403); ``code``, the chat's (`bad_token`, `not_yours`, …)."""
    def __init__(self, text: str, code: str = ""):
        super().__init__(text)
        self.code = code


class Unreachable(RuntimeError):
    """A send cut for OUTAGE_MOST in a row; ``key`` is its Idempotency-Key (and cid)."""
    def __init__(self, text: str, key: str):
        super().__init__(text)
        self.key = key


# what both the server's Idempotency-Key (1 to 255) and a cid (at most 64) take, as --key is both
KEY = re.compile(r"[!-~]{1,64}")


def env(names: tuple[str, ...]) -> str:
    """The first of ``names`` set in the environment, else ""."""
    return next((v for n in names if (v := os.environ.get(n, ""))), "")


def token() -> str:
    """The token: WORKBENCH_TOKEN (or its old name), else the first line of WORKBENCH_TOKEN_FILE
    (``~`` expanded); "" for neither. A file that can't be read is said, never taken for none."""
    if got := env(TOKEN_VARS):
        return got
    path = os.environ.get(TOKEN_FILE_VAR, "")
    if not path:
        return ""
    try:
        return Path(path).expanduser().read_text(encoding="utf-8").strip().split("\n")[0].strip()
    except (OSError, UnicodeDecodeError) as e:
        raise SystemExit(_say(f"{TOKEN_FILE_VAR}: can't read {path} ({e.__class__.__name__})", 3)) from None


def tier(secret: str) -> str:
    """The token's authority by its prefix (#1724): "agent" for `wba-`, else "user" (a delegate's
    `wbu-`, or the user's own token)."""
    return "agent" if secret.startswith("wba-") else "user"


# The self-loop (#1724's Decision, 2026-12-03): a token that speaks as the user, used from inside
# the very driver that listens to the chat (this client run by its shell, or this MCP server
# registered in its own session), would make the orchestrator's words the user's and let it
# answer its own asks. /api/health names the listening driver's processes to a user-tier caller on
# this machine (`caller.driver_pids`); a client that finds one among its own ancestors refuses.
SELF_LOOP = ("this client runs inside the driver that listens to Workbench's chat: a token that speaks "
             "as the user would make the driver's own words the user's. Use an agent's token (wba-) here; "
             "a token that speaks as the user is for a client outside the driver")
LOOP_EVERY = 30.0  # seconds a self-loop check holds (the listening driver may change)
_loop: dict = {"at": None, "inside": False}
_loop_lock = threading.Lock()


def _parent(pid: int) -> int:
    """``pid``'s parent (0: unknown): /proc on Linux and WSL, else `ps` (macOS)."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return int(stat.rsplit(")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        pass
    try:
        out = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
        return int(out.stdout.strip() or 0)
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


def ancestors() -> set[int]:
    """This process's ancestors' pids (its own included), up to init."""
    seen, pid = set(), os.getpid()
    while pid > 1 and pid not in seen and len(seen) < 128:
        seen.add(pid)
        pid = _parent(pid)
    return seen


def _self_loop() -> bool:
    """Whether this client runs inside the listening driver (SELF_LOOP), asked of /api/health at
    most every LOOP_EVERY seconds; False when the chat won't say."""
    with _loop_lock:  # the MCP server's calls overlap (a held get_reply)
        now = time.monotonic()
        if _loop["at"] is not None and now - _loop["at"] < LOOP_EVERY:
            return _loop["inside"]
        try:
            code, got = _request("GET", "/api/health")
            pids = (got.get("caller") or {}).get("driver_pids") if code == 200 else None
        except (OSError, ValueError, Refused):
            pids = None
        _loop.update(at=now, inside=bool(isinstance(pids, list)
                                         and ancestors() & {p for p in pids if isinstance(p, int)}))
        return _loop["inside"]


def who(driver) -> str:
    """A driver as the chat reports it (`{tool, model?}`) in words: "Claude Code", "OpenCode
    (<provider>/<model>)"; "" when the chat doesn't say (a chat before 2.2)."""
    if not isinstance(driver, dict) or driver.get("tool") not in DRIVERS:
        return ""
    model = driver.get("model")
    return DRIVERS[driver["tool"]] + (f" ({model})" if isinstance(model, str) and model else "")


def call(method: str, path: str, body=None, headers=None, timeout: float = 30, answered=None):
    """(status, JSON) for one request to the chat; Refused for 401 and 403. ``answered``, a dict,
    gets the response's headers (the MCP server reads Idempotent-Replayed from them). A token
    that speaks as the user is refused inside the listening driver (SELF_LOOP, #1724)."""
    if tier(_config()[1]) == "user" and _self_loop():
        raise Refused(SELF_LOOP)
    return _request(method, path, body, headers, timeout, answered)


def _config() -> tuple[str, str]:
    """(the chat's address, the token); exit 3 when either is missing."""
    base, secret = env(URL_VARS).rstrip("/"), token()
    if not base or not secret:
        raise SystemExit(_say("set WORKBENCH_URL and WORKBENCH_TOKEN (or WORKBENCH_TOKEN_FILE)", 3))
    return base, secret


def _request(method: str, path: str, body=None, headers=None, timeout: float = 30, answered=None):
    """call() without the self-loop check."""
    base, secret = _config()
    h = {"Authorization": f"Bearer {secret}", **(headers or {})}
    if isinstance(body, dict):
        body, h["Content-Type"] = json.dumps(body).encode(), "application/json"
    req = urllib.request.Request(base + path, data=body, method=method, headers=h)
    try:
        with _open(req, timeout=timeout) as r:
            if answered is not None:
                answered.update({k.lower(): v for k, v in r.headers.items()})
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            got = json.loads(e.read() or b"{}")
        except ValueError:
            got = {}
        if e.code in (401, 403):
            raise Refused(got.get("error") or f"HTTP {e.code}", str(got.get("code") or "")) from None
        return e.code, got


def _say(text: str, code: int) -> int:
    print(f"ask_workbench: {text}", file=sys.stderr)
    return code


def upload(path: Path, key: str) -> str:
    """Upload one file; its upload id. The id comes from the send's key and the file's bytes, so a
    rerun with --key names the same files and its body matches the first send's: a random id made
    the body differ, and the retry was refused 422 (#1138). The server stores an id once."""
    data = path.read_bytes()
    uid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{key}\n{hashlib.sha256(data).hexdigest()}"))
    kind = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    code, got = call("PUT", f"/api/upload/{uid}", data,
                     {"X-File-Name": quote(path.name), "Content-Type": kind}, timeout=120)
    if code != 200:
        raise RuntimeError(f"{path}: {got.get('error') or f'HTTP {code}'}")
    return uid


def send(text: str, files: list[str], key: str, place: dict | None = None) -> dict:
    """POST /api/send, waiting out a rate limit, and sent again when the chat cut it (a reset, 502
    to 504) for up to OUTAGE_MOST: one Idempotency-Key (and cid) ``key`` for every try, so a send
    that landed before the cut is answered with its message, never sent twice (#1138). Still cut
    then: Unreachable, with the key, for main to name (exit 2). ``place``: `{repo}` or `{thread}`,
    where it goes (#1709)."""
    body = {"text": text, "cid": key, **({"files": files} if files else {}), **(place or {})}
    limited, pause, cut_since = 0, RETRY_FIRST, None
    while True:
        try:
            code, got = call("POST", "/api/send", body, {"Idempotency-Key": key})
        except OSError as e:  # the connection reset or refused: the server restarting
            code, got = None, {"error": str(e)}
        if code is None or code in TRANSIENT:
            cut_since = cut_since or time.monotonic()
            if time.monotonic() - cut_since > OUTAGE_MOST:
                raise Unreachable(f"the chat is unreachable ({got.get('error') or f'HTTP {code}'})", key)
            time.sleep(pause)
            pause = min(pause * 2, RETRY_MOST)
            continue
        if code == 429:
            limited += 1
            if limited >= 5:
                raise RuntimeError("still rate-limited after five tries")
            time.sleep(min(60, int(got.get("retry_after") or 5)))
            continue
        if code != 200:
            raise RuntimeError(got.get("error") or f"HTTP {code}")
        return got


def went(sent: dict) -> str:
    """Where a send went, as the chat answered (#1709: `thread`, `routed`, `resume`), in words."""
    if not sent.get("thread"):
        return "[to whichever driver listens]"
    how = " (headless)" if sent.get("routed") == "headless" else ""
    where = f"[to {sent['thread']}{how}" + (f"; open it with: {sent['resume']}]" if sent.get("resume") else "]")
    # a conversation wb runs for this token (#1748): one sentence to relay to the user as written
    return where + (f"\n[say: {sent['say']}]" if sent.get("say") else "")


# The orchestrator's model and effort (2026-12-05; the owner: integrations other than his own
# must be able to set them): GET /api/driver says what a conversation's next turn runs on and the
# choices, POST sets either from that next turn. A model's `source` in the choices, in words
DRIVER_SOURCES = {"current": "now", "history": "set before", "list": "your list", "catalog": "OpenCode's"}
# what an older Workbench answers a route it doesn't serve: 404 not_found, or to an agent's token
# 403 "agent tokens can't use /api/driver" (its allow-list is older than the route). It names the
# path after rewriting /api/v1/ to /api/ (chat.Handler._versioned), so the MCP server's /api/v1/
# call is refused as /api/driver; a 2.0 chat, with no /api/v1/ at all, says /api/v1/driver. Both
# mean "update": the MCP server said "the token was refused" (the review, 2026-12-05)
OLD_REFUSALS = ("agent tokens can't use /api/driver", "agent tokens can't use /api/v1/driver")
# a 403 that refuses the conversation, not the token: one not lent to it (`not_yours`) or outside
# its repositories (`out_of_scope`). Said as "the token was refused" (exit 3), it sent an agent to
# ask the user for a new token over a conversation simply out of its reach (the driver's
# twenty-third review, 2026-12-06)
REACH = ("not_yours", "out_of_scope")
NO_DRIVER = ("this Workbench can't set the orchestrator's model and effort (it is older than this "
             "client): the user updates it with `wb update`. Nothing was changed")


def driver_line(got: dict) -> str:
    """A driver answer ({thread, driver: {tool, model, effort}}) in words: "Claude Code in
    <thread>: model M, effort E"; a null model is the driver's own default, a null effort its own
    level: under Claude Code the session's (/effort) where it has one, else the model's default; on
    OpenCode the model's default variant (the driver's seventh review,
    2026-12-05: "its default effort" read as the model's default, which a session's level overrides)."""
    d = got.get("driver") if isinstance(got.get("driver"), dict) else {}
    name = DRIVERS.get(d.get("tool"), "The orchestrator")
    where = f" in {got['thread']}" if got.get("thread") else ""
    model = f"model {d['model']}" if d.get("model") else "its default model"
    # OpenCode's null is the model's default variant: its host switches with none (the driver's tenth
    # review, 2026-12-05: "the session's own effort" read as keeping the variant it had)
    effort = f"effort {d['effort']}" if d.get("effort") else \
        "its default variant" if d.get("tool") == "opencode" else "the session's own effort"
    return f"{name}{where}: {model}, {effort}"


def driver_choices(got: dict) -> list[str]:
    """GET /api/driver's choices in words: the models offered (each with where it came from) and
    the effort levels."""
    ids = [f"{m['id']} ({DRIVER_SOURCES.get(m.get('source'), m.get('source') or 'listed')})"
           for m in got.get("models") or [] if isinstance(m, dict) and m.get("id")]
    any_id = "; any other id it takes works too" if got.get("free_text") else ""
    efforts = got.get("efforts")
    return [f"models: {', '.join(ids) or 'none listed'}{any_id}",
            "efforts: " + (", ".join(map(str, efforts)) if efforts else "none for this model")]


def driver_call(place: dict, model=None, effort=None, api: str = "/api") -> tuple[int, dict]:
    """GET (neither ``model`` nor ``effort``) or POST ``api``/driver for the conversation ``place``
    names ({repo} or {thread}, else a scoped token's one project, else the one listening); (status, JSON), NO_DRIVER's 404 for an
    older Workbench's refusal of the route, the 403 itself for a conversation out of the token's
    reach (REACH); Refused for the token's own refusal."""
    path = f"{api}/driver"
    try:
        if model is None and effort is None:
            return call("GET", path + ("?" + urlencode(place) if place else ""))
        body = {**place, **({"model": model} if model is not None else {}),
                **({"effort": effort} if effort is not None else {})}
        return call("POST", path, body)
    except Refused as e:
        if str(e).startswith(OLD_REFUSALS):
            return 404, {"error": NO_DRIVER, "code": "not_found"}
        if e.code in REACH:
            return 403, {"error": str(e), "code": e.code}
        raise


def driver(place: dict, model=None, effort=None) -> int:
    """`--driver` (show) or `--model`/`--effort` (set from the next turn): the line on stdout,
    the choices after it when shown. Exit 2 for no conversation there (404 `no_thread`), one not
    on the roster yet (409 `not_registered`: set it again once it is) or one out of the token's
    reach (403 `not_yours`: not lent to it; `out_of_scope`: outside its repositories), 1 for a
    choice refused (400: `bad_effort`, `no_effort`, …) or an older Workbench; the token itself
    refused raises Refused (main's exit 3)."""
    code, got = driver_call(place, model, effort)
    if code == 404 and got.get("code") == "not_found":
        return _say(NO_DRIVER, 1)
    if code in (403, 404) or got.get("code") == "not_registered":
        return _say(str(got.get("error") or "no conversation there"), 2)
    if code != 200:
        return _say(str(got.get("error") or f"HTTP {code}"), 1)
    print(driver_line(got) + (", from the next turn" if got.get("applies") == "next_turn" else ""))
    if model is None and effort is None:
        print("\n".join(driver_choices(got)))
    return 0


def state(tid: str) -> int:
    """`--state <thread>` (#1748): where a conversation wb runs for this token stands, as the chat
    says it (GET /api/thread/state): its state, then the sentence to relay as written."""
    code, got = call("GET", "/api/thread/state?" + urlencode({"thread": tid}))
    if code == 404:
        return _say(f"no conversation {tid} of this token's", 2)
    if code != 200:
        return _say(f"the chat answered {code}: {got.get('error') or got}", 1)
    tasks = ", ".join(f"{k['name']} {k['phase']}" for k in got.get("tasks") or [])
    print(f"[{got['thread']}: {got['state']}, {'in a terminal' if got.get('host') == 'terminal' else 'run by wb'}"
          + (f"; tasks: {tasks}" if tasks else "") + "]", file=sys.stderr)
    print(got.get("say") or "")
    return 0


# An error row (`kind: "error"`, 2026-12-05): the turn that held the message failed on its host,
# and the chat's wait answers it `done`. It was printed as the reply and the client exited 0, so a
# script took a failed turn for an answer and never sent it again (the batch's sixth review,
# 2026-12-05): `retry: manual` exits FAILED, `auto` waits on for the host's own run's answer
FAILED = 4


def failed(r: dict) -> str:
    """An error row in words: its code, the host's line, and what to do (send it again, after
    `resets_at` when given; for `retry: auto`, wait: the host runs it again by itself)."""
    when = r.get("resets_at")
    after = (" after " + time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(when))
             if isinstance(when, (int, float)) and not isinstance(when, bool) else "")
    line = " ".join(str(r.get("text") or "").split())
    head = f"its turn failed on the host ({r.get('code') or 'unknown'})" + (f": {line}" if line else "")
    if r.get("retry") == "auto":
        return f"{head}; the host runs it again by itself{after}: its real answer is still to come"
    return f"{head}; nothing more comes of it: send it again{after}"


def _req_info(after: str) -> tuple[set[str] | None, str | None]:
    """For ``--after <id>``, ``({after}, thread)`` when ``after`` is a request in /api/state,
    ``(None, thread)`` for a reply, or ``(None, None)`` when unreachable or absent."""
    try:
        code, got = call("GET", "/api/state")
    except OSError:
        return None, None
    if code != 200:
        return None, None
    m = next((r for r in (got.get("messages") or []) if isinstance(r, dict) and r.get("id") == after), None)
    if not isinstance(m, dict):
        return None, None
    thread = m.get("thread") if isinstance(m.get("thread"), str) and m.get("thread") else None
    if m.get("from") == "user" or m.get("role") == "agent":
        return {after}, thread
    return None, thread


def follow(after: str, until: str, deadline: float, req_id: str | set[str] | None = None,
           thread: str | None = None) -> int:
    """Print the driver's replies after ``after`` until the turn is done (``until`` "reply": first
    a new reply, for a later report), and which driver answered, once and again when it changes."""
    req = {req_id} if isinstance(req_id, str) else set(req_id) if req_id else None
    last, poll_after, cur_thread = after, after, thread
    alone, paused, pause, cut, cut_since = False, False, RETRY_FIRST, None, None
    said, quiet = "", None  # quiet: when a reply came with nobody listening (final past ALONE_GRACE)
    seen: set[str] = set()

    def answered() -> int:
        print(f"[no driver is listening now: a later report comes with ask_workbench.py --after {last}]",
              file=sys.stderr, flush=True)
        return 0
    while True:
        left = deadline - time.monotonic()
        if left <= 0 and quiet is not None:  # its reply is in, nobody listening: the answer
            return answered()
        if left <= 0:
            why = (f"the chat didn't answer ({cut})" if cut else "no driver is listening" if alone
                   else "the driver is still at work")
            return _say(f"{why}: ask_workbench.py --after {last} waits on", 1)
        each = int(max(0, min(WAIT_EACH, left)))
        skipped = poll_after != last
        q = urlencode({"after": poll_after, "timeout": each, "until": "reply" if skipped else until})
        try:
            code, got = call("GET", f"/api/wait?{q}", timeout=each + 30)
        except OSError as e:  # a reset or refused connection: the server restarting
            code, got = None, {"error": str(e)}
        if code is None or code in TRANSIENT:
            cut = got.get("error") or f"HTTP {code}"
            cut_since = cut_since or time.monotonic()
            if time.monotonic() - cut_since > OUTAGE_MOST:
                return _say(f"the chat is unreachable ({cut}): ask_workbench.py --after {last} waits on later", 2)
            time.sleep(max(0, min(pause, deadline - time.monotonic())))
            pause = min(pause * 2, RETRY_MOST)
            continue
        pause, cut, cut_since = RETRY_FIRST, None, None
        if got.get("code") == "expired":  # never passed on: nobody listened for hours (#1138)
            return _say(f"{got.get('error')}: message {last}", 2)
        if code != 200:
            return _say(got.get("error") or f"HTTP {code}", 1)
        broke = None  # the newest row an error row: its turn failed on the host
        matched = False
        raw = got.get("replies") or []
        all_seen = bool(raw) and all(isinstance(r, dict) and r.get("id") in seen for r in raw)
        for r in raw:
            rid = r.get("id") if isinstance(r, dict) else None
            if rid and rid in seen:
                continue
            if rid:
                seen.add(rid)
            # #1950 / #1956 (2026-12-08): when following a request (`req`), skip replies stamped with a
            # non-empty `re` for another request; advance `poll_after` only when `cur_thread` is
            # already known and matches (never when unthreaded or onto another thread's reply)
            re_list = r.get("re") or []
            if req and re_list and not (req & set(re_list)):
                if cur_thread and r.get("thread") == cur_thread:
                    poll_after = r["id"]
                continue
            matched = True
            if r.get("kind") == "error":  # the host's line, never the driver's report: stderr
                broke, last, poll_after = r, r["id"], r["id"]
                cur_thread = r.get("thread") or cur_thread
                # `auto`: its wait ended, but the host's own run answers later, a new reply
                until = "reply" if r.get("retry") == "auto" else until
                print(f"[{failed(r)}]\n[reply {last}]", file=sys.stderr, flush=True)
                continue
            broke = None
            # the reply's own writer (#1366), else the session listening now (an older reply)
            if (by := who(r.get("driver")) or who((got.get("listener") or {}).get("driver"))) and by != said:
                said = by
                print(f"[answered by {by}]", file=sys.stderr, flush=True)
            print(r.get("text", ""), flush=True)
            print(flush=True)
            last, poll_after, until = r["id"], r["id"], "done"
            cur_thread = r.get("thread") or cur_thread
            print(f"[reply {last}]", file=sys.stderr, flush=True)
        if broke is not None and broke.get("retry") != "auto":
            return _say("send the request again: a new ask_workbench.py \"<request>\"", FAILED)
        if got.get("waiting_on_user") and not paused:  # a dialog or a question for the user
            paused = True
            print("[waiting on the user: the driver is paused on their answer]", file=sys.stderr, flush=True)
        done_now = got.get("done")
        if skipped and until == "done" and (not matched or done_now):
            # `got` came from `poll_after` (a skipped reply), not `last`: check `last`'s own wait
            try:
                dc, dg = call("GET", "/api/wait?" + urlencode({"after": last, "timeout": 0}), timeout=30)
                done_now = bool(dc == 200 and dg.get("done"))
            except OSError:
                done_now = False
        if done_now and until == "done":
            print(f"[done: follow up with ask_workbench.py --after {last}]", file=sys.stderr)
            return 0
        if got.get("listener") is not None:
            alone, quiet = False, None
            if all_seen and not matched:
                time.sleep(max(0, min(1.0, deadline - time.monotonic())))
            continue
        if broke is not None:  # `retry: auto`: an "On it" before it is no answer, the host's run is
            quiet = None
        if matched and broke is None:
            # nobody listens, so no turn's end is recorded (a driver records it only while it
            # listens): a reply is the answer, and a later one comes with --after (#1697), once
            # nobody has listened for ALONE_GRACE (a listener back meanwhile goes on to `done`)
            quiet = time.monotonic()
        elif quiet is not None and time.monotonic() - quiet >= ALONE_GRACE:
            return answered()
        elif quiet is None and not alone:
            # said once: the reply can still come, from the session that took it or a later one
            alone = True
            print("[no driver is listening now: waiting on; the session that took it, or a later "
                  "one, can still reply]", file=sys.stderr, flush=True)
        time.sleep(max(0, min(QUIET_PAUSE, deadline - time.monotonic())))


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Hand a request to Workbench's driver (its web chat API).")
    p.add_argument("request", nargs="?", help="what to ask: one request, with the repo and the goal")
    p.add_argument("--repo", metavar="PATH", help="the project (an absolute path): its conversation takes the "
                   "request, else whichever driver listens")
    p.add_argument("--thread", metavar="ID", help="the conversation: one this token opened, or the user lent it")
    p.add_argument("--file", action="append", default=[], help="a file to attach (again for more)")
    p.add_argument("--timeout", type=float, default=3600, help="seconds to wait in all (default 3600)")
    p.add_argument("--after", metavar="ID", help="send nothing: wait for the driver's next report after "
                   "this message or reply")
    p.add_argument("--key", help="the Idempotency-Key an unreachable send named: the same request "
                   "again with it lands at most once")
    p.add_argument("--state", metavar="ID", help="send nothing: where the conversation wb runs for this token "
                   "stands, and the sentence to relay to the user")
    p.add_argument("--driver", action="store_true", help="send nothing: the model and effort the conversation's "
                   "next turn runs on, and the choices")
    p.add_argument("--model", metavar="M", help="send nothing: set the model the conversation's next turn runs on")
    p.add_argument("--effort", metavar="E", help="send nothing: set its reasoning effort (the levels --driver lists)")
    a = p.parse_args(argv)
    if a.driver or a.model is not None or a.effort is not None:
        if a.request or a.after or a.state or a.file or a.key:
            p.error("--driver, --model and --effort go alone, with --repo or --thread")
        if a.driver and (a.model is not None or a.effort is not None):
            p.error("--driver shows; --model and --effort set: one or the other")
        if a.repo and a.thread:
            p.error("--repo or --thread, one of them")
        place = {"repo": os.path.abspath(os.path.expanduser(a.repo))} if a.repo else {"thread": a.thread} if a.thread else {}
        try:
            return driver(place, a.model, a.effort)
        except Refused as e:
            return _say(f"the token was refused: {e}", 3)
        except (OSError, RuntimeError, ValueError) as e:
            return _say(str(e), 1)
    if a.state:
        if a.request or a.after:
            p.error("--state goes alone")
        try:
            return state(a.state)
        except Refused as e:
            return _say(f"the token was refused: {e}", 3)
        except (OSError, RuntimeError, ValueError) as e:
            return _say(str(e), 1)
    if bool(a.request) == bool(a.after):
        p.error("a request, or --after <id>")
    if a.key is not None and not (a.request and KEY.fullmatch(a.key)):
        p.error("--key goes with a request: 1 to 64 printable characters, no spaces")
    if (a.repo or a.thread) and not a.request or a.repo and a.thread:
        p.error("--repo or --thread goes with a request, one of them")
    place = {"repo": os.path.abspath(os.path.expanduser(a.repo))} if a.repo else {"thread": a.thread} if a.thread else {}
    deadline = time.monotonic() + a.timeout
    try:
        if a.after:  # a message already sent: no listener needed, its reply can still come (#1697)
            return follow(a.after, "reply", deadline, *_req_info(a.after))
        _, health = call("GET", "/api/health")
        if not health.get("listening") and not place:  # only a new request needs a session to read it
            return _say("no driver is listening (no Claude Code, OpenCode or Antigravity session "
                        "in workbench mode with the web chat on): do it yourself, or try later", 2)
        key = a.key or str(uuid.uuid4())
        sent = send(a.request, [upload(Path(f), key) for f in a.file], key, place)
        mid = sent["message"]["id"]
        print(f"[message {mid}]", file=sys.stderr, flush=True)
        if "routed" in sent:
            print(went(sent), file=sys.stderr, flush=True)
        if sent.get("listener") is None and not sent.get("thread"):
            return _say(f"no driver is listening: message {mid} waits in the queue", 2)
        return follow(mid, "done", deadline, mid, sent.get("thread"))
    except Refused as e:
        return _say(f"the token was refused: {e}", 3)
    except Unreachable as e:
        # the send may have landed before the cut, and with no message id the agent had nothing
        # to follow; exit 1 said "an error" where the docs promised 2 (the #1138 review)
        return _say(f"{e}: the message may have landed (Idempotency-Key and cid {e.key}); the same "
                    f"request again with --key {e.key} is answered with it if so, never sent twice", 2)
    except (OSError, RuntimeError, ValueError) as e:
        return _say(str(e), 1)


if __name__ == "__main__":
    sys.exit(main())
