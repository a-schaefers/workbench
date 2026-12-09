"""The web chat: a side door to the driver for the user when they are away from the terminal.

`wb server serve` serves a small page and a JSON API. Messages the user sends are appended to
chat/messages.jsonl; the host of a session in /workbench mode (Claude Code's mod, the OpenCode
plugin) picks them up, records a receipt (chat/receipts.jsonl) and submits each to the driver as
a prompt. The driver answers with `wb chat reply`, which the page shows. chat/listener.json is the session currently listening
(the mod rewrites it every poll), so the page can say whether anyone will read a message now.

What a message can do is what typing in the terminal can do, so the API wants a secret token
(~/.config/workbench/chat-token, made on first use; `wb server url` prints a link carrying it in
the fragment, which never leaves the browser; the page then holds a session cookie made from it,
#1707) and answers only to the host names it serves,
which stops other web pages and DNS rebinding. It listens on 127.0.0.1 only (#1616): another
device reaches it through a tunnel or proxy of the user's own pointed at localhost, whose name
~/.config/workbench/chat.json's `hosts` adds (`*` for any). The link it prints is always localhost.
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import secrets
import select
import shlex
import shutil
import signal
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

from . import console, live, savings, store, story, webpush
from .watch import Watcher

PORT = 8090  # the default (#1616, 2026-11-27: 1337 looked unprofessional, and 8080 is llama.cpp's,
             # llama-swap's, LocalAI's and MLX's own); `wb server on <port>` keeps another (chosen_port)
BIND = "127.0.0.1"      # the one address it listens on (#1616, 2026-11-27)
LOCAL_NAMES = ("localhost", "127.0.0.1", "::1")  # Host names always answered
# Headers a proxy adds to what it forwards: behind one (a tunnel, Caddy, nginx) every peer is
# 127.0.0.1, so these tell another device's request from this machine's (#1616, 2026-11-27)
FORWARDED = ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "Forwarded", "X-Real-IP", "Via",
             "True-Client-IP", "Cf-Connecting-Ip", "Tailscale-User-Login")
DEFAULT_PORT = {"http": 80, "https": 443}  # an Origin's or Host's port when it names none
LISTENING_FOR = 15      # seconds: a listener.json older than this means nobody is listening
MAX_TEXT = 8000
MAX_BODY = 32 * 1024
SHOT_MAX = 16 << 20  # a screenshot served whole up to this
AUDIO_MAX = 64 << 20    # a take copied for the page up to this (5 minutes of 48 kHz stereo WAV)
# an image copied for the page up to this: a shortlist of 8 is fetched over a phone's data whole,
# so a bigger render goes as a preview (Studio, images on the phone, 2026-12-02)
IMAGE_MAX = 8 << 20
LISTEN_MAX = 8          # takes or images in one shortlist
LISTEN_KEPT = 20        # shortlists kept (chat/audio/<batch>/): an older one's player says it's gone
CHECK_MAX = 120         # characters of one item's check line (`--check`, or the sidecar's `check`)
# what a browser's <audio> plays, by the clip's suffix
AUDIO_TYPES = {".wav": "audio/wav", ".mp3": "audio/mpeg", ".ogg": "audio/ogg", ".opus": "audio/ogg",
               ".flac": "audio/flac", ".m4a": "audio/mp4"}
# what every phone's <img> shows, by the suffix; the bytes decide the type (images.sniff): a JPEG
# named .png is copied and served as the JPEG it is, and an HTML page named .png is refused
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp")
IMAGE_TYPES = {"png": ("image/png", ".png"), "jpeg": ("image/jpeg", ".jpg"), "gif": ("image/gif", ".gif"),
               "webp": ("image/webp", ".webp")}
BATCH_RE = re.compile(r"^[0-9]{13}-[0-9a-f]{6}$")
MAX_STREAMS = 16        # open /api/stream connections (each holds a thread)
PING_EVERY = 15         # seconds between keep-alive comments on a stream
NUDGE_AFTER = 0.05      # seconds after each event to its blank line, which hands WebKit its tail
TIMEOUT = 30            # seconds a connection may stall (more than PING_EVERY: streams write by then)
UNACKED_MS = 45_000     # a stream whose writes go unacknowledged this long is dead (Linux)
RELOAD_EVERY = 10       # seconds between looks at the server's own code
PUSH_DELAY = 10         # seconds news waits for an open page to show it before a push goes
PUSH_WINDOW = 900       # only news this recent is pushed, never a backlog
PUSH_RETRY = 30         # seconds before a device whose push failed for now is tried again
API_VERSION = 1         # GET /api/state's and /api/health's `api`: bumped by a breaking change (docs/chat-api.md)
AGENT_SENDS_PER_MIN = 30  # an agent token's POST /api/send per minute, then 429 with retry_after
WAIT_DEFAULT = 300      # GET /api/wait's timeout when none is given, in seconds
WAIT_MAX = 600          # and the most it may ask for
MAX_WAITS = 16          # /api/wait calls held at once (each holds a thread, as a stream does)
WAIT_LOOK = 1           # seconds between a held wait's looks at its client: one gone frees the slot
STATIC = Path(__file__).parent / "chat_static"  # served by name; its src/ (the TypeScript, #1323) never
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml",
         ".webmanifest": "application/manifest+json", ".png": "image/png"}
_send_lock = threading.Lock()

# ---- the operator's log (console.py; the design of 2026-12-06) ----
# The owner asked for a Console in Settings, "like almost any serious dashboard app for a backend
# server". Until then the server's whole record was four lines on stdout and eight on stderr, in
# three places by how it was started (chat/serve.log for wb's own, the journal under systemd,
# nowhere under launchd), and no request, refusal, restart or stop reached any of them. Now it
# says its life in the one log itself, in every way it runs. The prints stay, byte for byte
# (serve.log's last line is ensure's `why`, a test reads the dictation line): each has a line
# beside it. A line names a route, a status, a caller's kind, a token's NAME, an id, a count:
# never a query string, a header, a body, a message or a token's value.
SRC = "server"           # the log's word for this part, in the server and in the wb that starts or stops it
CONSOLE_STREAMS = 4      # GET /api/console/stream streams open at once (each holds a thread)
CONSOLE_N = 200          # GET /api/console's lines when it names no n, and a stream's event's at most
CONSOLE_MAX = 500        # the most one GET /api/console may ask for
CONSOLE_STATUS_S = 5     # a followed log's status is built again this often with no line written
CONSOLE_STATUS_MIN_S = 1  # and at most this often while lines come
UNIT_CACHE_S = 10        # the status asks systemd or launchd whether the unit is enabled at most this often
REFUSED_EVERY = 60       # seconds: one refusal (its code, caller and route) is a line at most this often
FAILING_EVERY = 600      # seconds: a loop of the server's that fails at each pass is a line at most this often
QUIET_KEYS = 512         # the keys a Quiet remembers: past it the ones longest unseen go, never all at once
TRACEBACK_LINES = 60     # an uncaught handler error's traceback, at verbose: its last lines, at most
CONSOLE_CURSOR = re.compile(r"(?:[0-9a-f]{1,8}\.)?[0-9]{1,18}")  # console.tail's `next`, or a plain offset
ENSURE_LAST = "ensure.json"  # beside the log: ensure's last outcome, so one that stands is said once
# The Console's actions that only the owner presses (the design's section 4): a delegate's token
# speaks as the user, and one that leaked could stop the web app, start it or update wb.
OWNER_KEYS = ("console-stop", "console-start", "console-update")
OWNER_KEY_SAID = ("{key} is the owner's alone: a token that speaks as the user ({via}) can't stop, start or update "
                  "the web app (the user presses it in Settings, or runs wb server off, wb server on or wb update "
                  "in their own terminal)")
_BORN: dict = {}  # this server's start (born): {since, stamp, port}; empty in a wb that serves nothing
# Whether this process is `wb server serve` (serve sets it). What a server's own threads find by
# themselves, at no request's bidding (the Hub without inotify, a mic that can't be offered), is
# a line only then: a hub a test left running would say it into the next test's log.
_serving = False
_said_once: set[str] = set()  # reasons said once a process (dictate_ready's)
_UNIT: dict = {}  # starts_at_boot's answer and when it was asked: {at, boot}
_HANDLING = threading.local()  # .handler: the request this thread answers, for _Server.handle_error
# The log's own stopwatch (a line's ms and seconds, Quiet's minute), bound here as console.py binds
# its clocks: a test that patches time.monotonic with a list of answers must not find a log line
# taking one of them.
_clock = time.monotonic
# What a log line may repeat of a caller's own words (the review of 2026-12-06: a refusal's line
# carried the path, the Host and the Origin as the client wrote them, to a log the orchestrator
# reads). A word is said only when it has the shape of what wb itself would have put there: a
# name or an id (WORD_SAID: a thread, a token's name, a mode, `agent:<name>`), a host name's
# characters (HOST_SAID). Anything else is `?`.
WORD_SAID = re.compile(r"[A-Za-z0-9][A-Za-z0-9:_.-]{0,159}")
HOST_SAID = re.compile(r"[a-z0-9.:-]{1,100}")
LEVEL_SAID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")  # an effort level or a mode, as its host lists it
SITES_SAID = ("cross-site", "same-site", "same-origin", "none")  # Sec-Fetch-Site's own words


def _said(value, shape=WORD_SAID) -> str | None:
    """``value`` as a log line's field when it is a caller's own word: itself in ``shape``, else
    `?`; None stays None (the field is left out)."""
    if value is None:
        return None
    return value if isinstance(value, str) and shape.fullmatch(value) else "?"


def _origin_said(origin: str) -> str:
    """An Origin header as a line may say it: `scheme://host[:port]` in a host name's characters
    (`null`, a sandboxed page's, as it is), else `?`: never a path, a space or a word of the
    client's choosing."""
    origin = origin.strip().lower()
    if origin == "null":
        return origin
    try:
        u = urlsplit(origin)
    except ValueError:
        return "?"
    # a v6 address's brackets aside, a host name's characters and nothing else
    if re.fullmatch(r"[a-z][a-z0-9+.-]{0,15}", u.scheme) \
            and HOST_SAID.fullmatch(u.netloc.replace("[", "", 1).replace("]", "", 1)):
        return f"{u.scheme}://{u.netloc}"
    return "?"


def ran_by() -> str:
    """Who runs this wb, as the log says it (cli._ran_by's words): store.caller_kind(), or `web`
    (`web:<name>` for a delegate's token) for the web app's own child."""
    kind = store.caller_kind()
    if kind == "terminal" and store.web_child():
        return f"web:{via}" if (via := store.web_via()) else "web"
    return kind


class Quiet:
    """A line at most once in ``every`` seconds per key, the next one saying how many were left
    out: a page whose token was replaced asks again every few seconds, and a client in a loop
    would fill the log with one refusal (a hot loop is never a line at normal)."""

    def __init__(self, every: float):
        self.every, self.seen, self.lock = every, {}, threading.Lock()

    def due(self, key) -> int | None:
        """None while ``key`` was said within ``every``; else how many were left out since."""
        now = _clock()
        with self.lock:
            at, left = self.seen.pop(key, (None, 0))  # set again below: the table is in order of last use
            if at is not None and now - at < self.every:
                self.seen[key] = (at, left + 1)
                return None
            self.seen[key] = (now, 0)
            # past QUIET_KEYS the keys longest unseen go, one for one. Never the table whole: that
            # forgot every key's minute at once, so a caller with enough keys had no limit at all
            # (the review of 2026-12-06: 600 paths were 600 lines in 0.3 s)
            while len(self.seen) > QUIET_KEYS:
                del self.seen[next(iter(self.seen))]
            return left


_FAILING = Quiet(FAILING_EVERY)


def _failing(text: str, e: BaseException) -> None:
    """A loop of the server's own failed this pass (the file watcher, the push tick): ``text`` in
    the operator's log with why, at most once in FAILING_EVERY for each loop and kind of error,
    the next line saying how many passes failed unsaid. One that fails at every pass wrote a line
    a second, and in seven hours the log held nothing else (the review of 2026-12-06); the print
    beside it (serve.log, the journal) repeats as it always did."""
    if (more := _FAILING.due((text, type(e).__name__))) is not None:
        console.say(SRC, text, why=console.err(e), more=more or None)


def chat_dir() -> Path:
    d = store.home() / "chat"
    d.mkdir(parents=True, exist_ok=True)
    return d


def token_path() -> Path:
    return Path(os.environ.get("WB_CHAT_TOKEN") or Path.home() / ".config" / "workbench" / "chat-token")


def authority(value: str, scheme: str) -> tuple[str, int] | None:
    """(name, port) of a Host header's "name[:port]" (a v6 address in brackets), lowercased, the
    port ``scheme``'s default when it names none; None for one that isn't (#1724)."""
    try:
        u = urlsplit("//" + value.strip())
        return ((u.hostname or "").lower(), u.port or DEFAULT_PORT[scheme]) if u.hostname else None
    except ValueError:
        return None


def is_loopback(name: str) -> bool:
    """`localhost`, or a loopback address (127.0.0.0/8, ::1): never a name that only starts with
    `127.`, which anyone can register (`127.evil.com`: the review of 2026-12-03, #1724)."""
    try:
        return name == "localhost" or ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def config_path() -> Path:
    return Path(os.environ.get("WB_CHAT_CONFIG") or Path.home() / ".config" / "workbench" / "chat.json")


class ConfigError(RuntimeError):
    """chat.json says something the server can't follow: no retry fixes it (`wb server serve` exits 78)."""


def settings() -> dict:
    """The user's choices for the server: {"hosts": [...]}; {} for the defaults. A string is a
    one-item list: iterated as a list, "box.example.org" became the names 'b', 'o', ... (#534). An
    old `bind` is ignored: the server listens on 127.0.0.1 only (#1616, 2026-11-27)."""
    conf = store.read_json(config_path(), {}) or {}
    if not isinstance(conf, dict):
        raise ConfigError(f"{config_path()} isn't a JSON object: {{\"hosts\": [...]}}")
    val = conf.get("hosts")
    if isinstance(val, str):
        conf["hosts"] = [val]
    elif val is not None and not (isinstance(val, list) and all(isinstance(v, str) for v in val)):
        raise ConfigError(f"{config_path()}: hosts is a list of strings, not {json.dumps(val)[:60]}")
    return conf


def token() -> str:
    path = token_path()
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_urlsafe(32) + "\n")
    if path.stat().st_mode & 0o077:
        path.chmod(0o600)  # the token is the whole of the chat's auth
    got = path.read_text().strip()
    if len(got) < 16:  # an empty token would let in any request
        raise RuntimeError(f"{path} holds no usable token: delete it and wb chat makes a new one")
    return got


# ---- agent tokens (#1042) ----
# Other agents (another harness driving Claude through workbench) get tokens of their own: `wb server
# token add <name>` prints one once and keeps only its sha256 in chat-agents.json, beside the
# user's token file (0600). An agent token reaches what a teammate needs (send, upload, read the
# state and the stream, wait for replies) and nothing else: AGENT_MAY is an allow-list, so an
# endpoint added later is the user's alone until it is named there (#1280: the deny-lists it
# replaced, AGENT_DENIED and AGENT_UNREAD, left every new endpoint open to agents by default).
# Its messages are stored `from: <name>, role: "agent"` and reach Claude as `[agent <name>] …`,
# never with the user's authority. Revoked, it is 401 at once (the file is read per request).
AGENT_NAME = re.compile(r"[a-z0-9-]{1,32}")
# `from` values the thread already uses, and `by`'s for a scheduled fire's conversation (#1709: a
# token's request opens a conversation `by` its name, which may then address it)
AGENT_RESERVED = ("user", "claude", "notice", "agent", "wb", "schedule")
AGENT_PREFIX = "wba-"  # how an agent token looks, so a leaked one is recognised
# A delegate's token (#1724, 2026-12-03): one the user made to speak as them (`wb server token add
# <name> --as-user`, or the web app's Connect page), for a client of their own (a script, Hermes,
# another Claude Code or OpenCode used as a client). It reaches what the user's own token does,
# but makes no token and lists or revokes none (OWNER_ONLY); its messages are the user's, stamped
# `via: <name>`, and reach the driver as `[web chat] (via <name>) …`. Its own prefix, so a leaked
# one is recognised and the hosts' fence (#1707) can refuse it in an orchestrator's commands.
USER_PREFIX = "wbu-"
TIERS = ("agent", "user")  # a token's `authority` in chat-agents.json: missing is "agent"
USED_EVERY = 60  # seconds: a token's `used` is written at most this often (a stream polls)
# (method, path) an agent token may call; a path ending in "/" covers what starts with it
AGENT_MAY = {("GET", "/api/health"), ("GET", "/api/wait"), ("GET", "/api/state"), ("GET", "/api/stream"),
             ("GET", "/api/thread/state"),
             ("GET", "/api/upload/"), ("PUT", "/api/upload/"), ("GET", "/api/file/"), ("POST", "/api/send"),
             ("POST", "/api/a2a"),  # A2A (#1724): each method checked again as the route it maps to
             ("POST", "/api/interrupt"),  # a client's cancel (2026-12-05): only what it may send to
             # the model and effort a conversation runs on (2026-12-05): the same reach as the cancel's
             ("GET", "/api/driver"), ("POST", "/api/driver"),
             # a conversation's controls (2026-12-05), its own only, as the cancel's: its context made
             # room in, its usage, what it is doing, its permission mode (a switch: mode_set's rule)
             ("POST", "/api/compact"), ("GET", "/api/usage"), ("GET", "/api/activity"),
             ("GET", "/api/mode"), ("POST", "/api/mode")}
# Only the wording of a refusal, kept from the deny-lists for the paths they named ("agent tokens
# can't <this>"); any other path is "agent tokens can't use <path>". AGENT_MAY alone decides.
AGENT_CANT = {"/api/push": "change notifications", "/api/active": "mark the user away",
              "/api/seen": "mark what the user has seen", "/api/latest": "read the user's notifications",
              "/api/shot": "read screenshots", "/api/audio": "read audio takes",
              "/api/image": "read shortlist images",
              "/api/transcribe/": "transcribe the user's voice clips",  # #1203
              "/api/task": "read tasks",  # a task's diff and report are the user's work (#1201)
              "/api/thread": "mute a conversation",  # #1703
              "/api/thread/new": "start a conversation",  # #1713
              # the operator's log and the server's status (2026-12-06): the user's, never a teammate's
              "/api/console": "read the web app's console",
              "/api/console/stream": "follow the web app's console"}


# What only the user answers (#1707, 2026-12-03): a prompt, a form, a consent, a Settings change.
# Checked for an agent token before AGENT_MAY and apart from it, so an entry added there by mistake
# never lets an agent approve for the user. USER_ONLY names the routes; a path with one of
# ANSWER_WORDS as its first segment is the user's too, so an answer route added later is closed to agents
# from its first day (a test holds every route that answers to this).
USER_ONLY = {("POST", "/api/settings"), ("POST", "/api/thread/new")}  # the new: a turn at the user's spend (#1713)
# What only the user's own token or the page's session reaches (#1724): the tokens themselves. A
# delegate speaks as the user but makes, lists and revokes none, so a leaked one can't mint a
# successor that outlives its own revoke; nor does any agent.
# The install key (#1707) too: it opens a page session, the user's own.
OWNER_ONLY = {("GET", "/api/connect"), ("POST", "/api/tokens"), ("GET", "/api/install")}
ANSWER_WORDS = re.compile(r"^/api/(?:answers?|asks?|forms?|consents?|permissions?|questions?|approvals?|replies)(?:/|$)")


def user_only(method: str, path: str) -> bool:
    """Whether ``method`` ``path`` answers for the user (USER_ONLY, ANSWER_WORDS): never an agent's."""
    return any(m == method and _covers(p, path) for m, p in USER_ONLY) or bool(ANSWER_WORDS.search(path))


def owner_only(method: str, path: str) -> bool:
    """Whether ``method`` ``path`` is the user's own token's or session's alone (OWNER_ONLY)."""
    return any(m == method and _covers(p, path) for m, p in OWNER_ONLY)


def delegate_may(method: str, path: str) -> bool:
    """Whether a delegate's token (#1724) may call ``method`` ``path``: every route but the tokens'
    own (OWNER_ONLY). A prompt's answer (ANSWER_WORDS, #1708) too: #1724's Decision makes a
    delegate the user's tier, so it answers a card as the user would, its answer recorded `via` its
    name; #1708 had kept it out while that tier was only planned."""
    return not owner_only(method, path)


def _covers(rule: str, path: str) -> bool:
    return path == rule or rule.endswith("/") and path.startswith(rule)


def agent_may(method: str, path: str) -> bool:
    """Whether an agent token may call ``method`` ``path`` (AGENT_MAY; never a user_only one)."""
    return not user_only(method, path) and any(m == method and _covers(p, path) for m, p in AGENT_MAY)


def agent_refusal(path: str) -> str:
    """The 403's error for an agent token on a path outside AGENT_MAY."""
    what = next((v for k, v in AGENT_CANT.items() if _covers(k, path)), None)
    return f"agent tokens can't {what or 'use ' + path[:100]}"


def agents_path() -> Path:
    """chat-agents.json, beside the user's token file (so $WB_CHAT_TOKEN moves both)."""
    return token_path().with_name("chat-agents.json")


def agent_tokens() -> dict:
    """{name: {sha256, ts, authority?, used?}}: the tokens there are now, an agent's and a
    delegate's (`authority: "user"`, #1724); {} for none or an unreadable file."""
    got = store.read_json(agents_path(), {}) or {}
    agents = got.get("agents") if isinstance(got, dict) else None
    return {k: v for k, v in (agents or {}).items() if isinstance(v, dict) and isinstance(v.get("sha256"), str)
            and AGENT_NAME.fullmatch(k)} if isinstance(agents, dict) else {}


# A revoked token's sha256 is kept (the newest REVOKED_KEPT), so its next request is told it was
# revoked (`token_revoked`) rather than that it is wrong (`bad_token`): an agent can then say
# "ask the user for a new token", not "check your setup" (#1138). Only hashes, as for live ones.
REVOKED_KEPT = 200


def _revoked_hashes() -> dict:
    """{sha256: when revoked} of the agent tokens revoked; {} for none or an unreadable file."""
    got = store.read_json(agents_path(), {}) or {}
    r = got.get("revoked") if isinstance(got, dict) else None
    return {k: v for k, v in r.items() if isinstance(k, str) and isinstance(v, (int, float))} \
        if isinstance(r, dict) else {}


def _agents_write(agents: dict, revoked: dict | None = None) -> None:
    revoked = _revoked_hashes() if revoked is None else revoked
    keep = dict(sorted(revoked.items(), key=lambda kv: kv[1])[-REVOKED_KEPT:])
    store.write_json(agents_path(), {"agents": agents, **({"revoked": keep} if keep else {})}, mode=0o600)


def agent_add(name: str, as_user: bool = False, repos: list | None = None, dispatch: str | None = None,
              new_under: list | None = None, unattended: str | None = None) -> str:
    """A new token for ``name``, returned once: only its sha256 is kept. ``as_user``: a
    delegate's (`wbu-`, `authority: "user"`, #1724), else an agent's (`wba-`). ``repos``: the
    projects its sends may reach (#1709: `repos`, each a repository or a directory over some, kept
    as named; none, every one). ``dispatch``: the driver (claude, opencode) of the headless
    conversations its sends may open where none can take them (#1710: `dispatch: true`, `driver`).
    ``new_under``: the directories it may make a new project directly under (#1748, `new_under`,
    with ``dispatch`` only). ``unattended``: what an ask nobody answers on the page does in its
    conversations, refuse or fail (#1710, `unattended`, with ``dispatch`` only). ValueError for a bad
    or reserved name, one that has a token already (revoke it first: there is no promote), or a
    repository path not absolute."""
    if dispatch is not None and dispatch not in DRIVER_TOOLS:
        raise ValueError(f"the driver is {' or '.join(DRIVER_TOOLS)}")
    if not (isinstance(name, str) and AGENT_NAME.fullmatch(name)):
        raise ValueError("a token's name is 1 to 32 of a-z, 0-9 and -")
    if name in AGENT_RESERVED:
        raise ValueError(f"{name} is a name the thread uses already: pick another")
    scopes = []
    for r in repos or []:
        try:
            named_repo(r)  # the same check as a send's
        except RouteRefused as e:
            raise ValueError(f"repo {str(r)[:80]}: {e}") from None
        # the directory itself, never the repository above it: a home kept in git (dotfiles) made
        # a scope of ~/src all of ~
        if (p := os.path.realpath(Path(r).expanduser())) not in scopes:
            scopes.append(p)
    if len(scopes) > REPOS_MAX:
        raise ValueError(f"at most {REPOS_MAX} repositories a token")
    if new_under and not dispatch:
        raise ValueError("--new-under goes with --dispatch: only a conversation wb runs makes a project")
    if unattended is not None and (not dispatch or unattended not in UNATTENDED):
        raise ValueError("--unattended refuse|fail goes with --dispatch: only a conversation wb runs asks unattended")
    roots = _new_under_roots(new_under or [])
    with store.locked(agents_path().with_name("chat-agents.lock")):
        agents = agent_tokens()
        if name in agents:
            raise ValueError(f"{name} has a token already: wb server token revoke {name} first")
        secret = (USER_PREFIX if as_user else AGENT_PREFIX) + secrets.token_urlsafe(32)
        agents[name] = {"sha256": hashlib.sha256(secret.encode()).hexdigest(), "ts": store.now(),
                        **({"authority": "user"} if as_user else {}), **({"repos": scopes} if scopes else {}),
                        **({"dispatch": True, "driver": dispatch} if dispatch else {}),
                        **({"new_under": roots} if roots else {}),
                        **({"unattended": unattended} if unattended else {})}
        _agents_write(agents)
    return secret


UNATTENDED = ("refuse", "fail")  # permit.MODES, a token's `unattended` (#1710)


def token_unattended(name: str, mode: str) -> bool:
    """Set what an ask nobody answers does in token ``name``'s conversations (`wb server token set
    <name> --unattended refuse|fail`, #1710). False: no such token. ValueError for a token that
    doesn't dispatch, or another mode."""
    if mode not in UNATTENDED:
        raise ValueError("--unattended is refuse or fail")
    with store.locked(agents_path().with_name("chat-agents.lock")):
        agents = agent_tokens()
        if name not in agents:
            return False
        if agents[name].get("dispatch") is not True:
            raise ValueError(f"{name} doesn't dispatch: only a conversation wb runs asks unattended")
        agents[name]["unattended"] = mode
        _agents_write(agents)
    return True


# A new project from a dispatch (#1748, 2026-12-03): a token the user lets dispatch may name a
# project that doesn't exist yet, directly under a directory the user named for it (`wb server token
# add|set <name> --new-under DIR`, chat-agents.json `new_under`, real paths); the chat server makes
# it (cli.init_repo, unsigned) and the conversation's first turn writes its CLAUDE.md.
CREATE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")  # a new project's directory name
NEW_UNDER_MAX = 20


def _new_under_roots(dirs) -> list[str]:
    """``dirs`` as `new_under` keeps them: each an existing directory, by its real path, never the
    home directory or above it (a project directly in ~ is no project of its own: cli.init_repo)."""
    out: list[str] = []
    for d in dirs:
        p = os.path.realpath(Path(str(d)).expanduser())
        if not (os.path.isabs(str(Path(str(d)).expanduser())) and os.path.isdir(p)):
            raise ValueError(f"--new-under {str(d)[:80]}: an existing directory, by its absolute path")
        if Path.home().resolve().is_relative_to(p):
            raise ValueError(f"--new-under {p}: a directory under your home, where projects live (e.g. ~/repos)")
        if r := _own_repo(p):  # cli.init_repo makes no project inside another (#1775)
            raise ValueError(f"--new-under {p}: in the git repository {r}; name a directory outside "
                             "any repository, where each new project is a repository of its own")
        if p not in out:
            out.append(p)
    if len(out) > NEW_UNDER_MAX:
        raise ValueError(f"at most {NEW_UNDER_MAX} directories a token")
    return out


def token_new_under(name: str, dirs: list | None) -> bool:
    """Set where token ``name`` may make projects (`wb server token set <name> --new-under DIR...`;
    None or [] clears it, --no-new-under). False: no such token. ValueError for a token that
    doesn't dispatch, or a directory new_under refuses."""
    roots = _new_under_roots(dirs or [])
    with store.locked(agents_path().with_name("chat-agents.lock")):
        agents = agent_tokens()
        if name not in agents:
            return False
        if roots and agents[name].get("dispatch") is not True:
            raise ValueError(f"{name} doesn't dispatch: only a conversation wb runs makes a project "
                             f"(revoke it, then wb server token add {name} --dispatch --new-under DIR)")
        if roots:
            agents[name]["new_under"] = roots
        else:
            agents[name].pop("new_under", None)
        _agents_write(agents)
    return True


def token_roots(rec: dict | None) -> list[str]:
    """Where a token may make a new project (`new_under`), [] for nowhere."""
    got = rec.get("new_under") if isinstance(rec, dict) and rec.get("dispatch") is True else None
    return [s for s in got if isinstance(s, str) and s.startswith("/")] if isinstance(got, list) else []


def creatable(want: str, rec: dict | None) -> str:
    """Whether a send's project ``want`` is one token ``rec`` may have wb make (#1748): "" when it
    may (missing, or an empty directory that is no repository, directly under one of its
    `new_under`, its name CREATE_NAME's), else the refusal's code: `exists` (a directory with
    files: not a new project), `not_allowed_here`, `bad_name`."""
    p = Path(want)
    if p.exists() and not (p.is_dir() and not _own_repo(want) and not any(p.iterdir())):
        return "exists"
    if not CREATE_NAME.fullmatch(p.name) or p.name in (".", ".."):
        return "bad_name"
    return "" if os.path.realpath(p.parent) in token_roots(rec) else "not_allowed_here"


def token_lend(name: str, tid: str, on: bool = True) -> bool:
    """Lend conversation ``tid`` to token ``name`` (#1709: `threads` in its entry), so its sends may
    name it (`thread`), or with ``on`` False take it back. False: no such token. ValueError for a
    conversation the roster doesn't know, or one more than LENT_MAX."""
    if on and not (isinstance(tid, str) and store.THREAD_RE.fullmatch(tid)
                   and tid in {r["thread"] for r in store.thread_rows()}):
        raise ValueError(f"no conversation {str(tid)[:80]}: wb chat thread list names them")
    if on and sandboxed(thread_record(tid)):  # 4.1: no token is ever lent one (2026-12-07)
        raise ValueError("a sandboxed conversation is never lent: only you and the client that started it reach it")
    with store.locked(agents_path().with_name("chat-agents.lock")):
        agents = agent_tokens()
        if name not in agents:
            return False
        lent = [t for t in agents[name].get("threads") or [] if isinstance(t, str) and t != tid]
        lent += [tid] if on else []
        if len(lent) > LENT_MAX:
            raise ValueError(f"at most {LENT_MAX} conversations lent to one token")
        if lent:
            agents[name]["threads"] = lent
        else:
            agents[name].pop("threads", None)
        _agents_write(agents)
    return True


def token_tier(rec: dict) -> str:
    """A token entry's tier (TIERS): "user" for a delegate's, else "agent"."""
    return "user" if isinstance(rec, dict) and rec.get("authority") == "user" else "agent"


_used_at: dict = {}  # name → time.monotonic() of the last `used` written (note_used)


def note_used(name: str) -> None:
    """Stamp token ``name``'s `used` (the Connect page's and `wb server token list`'s last use), at
    most once in USED_EVERY: a stream's reconnects and a wait's polls would rewrite the file each."""
    now = time.monotonic()
    if now - _used_at.get(name, -USED_EVERY) < USED_EVERY:
        return
    _used_at[name] = now
    try:
        with store.locked(agents_path().with_name("chat-agents.lock")):
            agents = agent_tokens()
            if name in agents:
                agents[name]["used"] = store.now()
                _agents_write(agents)
    except OSError as e:  # a last-use stamp is never worth a refusal
        console.detail(SRC, "a token's last use wasn't stamped", name=name, why=console.err(e))


def agent_revoke(name: str) -> bool:
    """Revoke ``name``'s token (False: it had none). Its next request is 401 `token_revoked`."""
    with store.locked(agents_path().with_name("chat-agents.lock")):
        agents = agent_tokens()
        if (rec := agents.pop(name, None)) is None:
            return False
        _agents_write(agents, {**_revoked_hashes(), rec["sha256"]: store.now()})
    return True


def token_revoked(secret: str) -> bool:
    """Whether ``secret`` is an agent's or a delegate's token that was revoked (by its sha256, in
    constant time)."""
    if not secret.startswith((AGENT_PREFIX, USER_PREFIX)):
        return False
    digest = hashlib.sha256(secret.encode()).hexdigest()
    found = False
    for h in _revoked_hashes():
        found |= hmac.compare_digest(h, digest)
    return found


def _holder(secret: str, tier: str) -> str | None:
    """The name whose token of ``tier`` ``secret`` is, or None (by its sha256, in constant time):
    its prefix and its entry's authority must both say the tier, so an entry edited to "user"
    lifts no `wba-` token, and a `wbu-` one whose entry lost it is no token at all."""
    if not secret.startswith(USER_PREFIX if tier == "user" else AGENT_PREFIX):
        return None
    digest = hashlib.sha256(secret.encode()).hexdigest()
    found = None
    for name, rec in agent_tokens().items():
        if hmac.compare_digest(rec["sha256"], digest) and token_tier(rec) == tier:
            found = name
    return found


def agent_for(secret: str) -> str | None:
    """The agent whose token ``secret`` is, or None (compared in constant time, by its sha256)."""
    return _holder(secret, "agent")


def delegate_for(secret: str) -> str | None:
    """The delegate whose token ``secret`` is (a `wbu-` one, `authority: "user"`, #1724), or None."""
    return _holder(secret, "user")


# ---- the page's session (#1707, 2026-12-03) ----
# The page's first request with the user's token (the link's) is answered with an HttpOnly,
# SameSite=Strict cookie that the page's own requests carry from then on, in place of the bearer.
# It holds a session secret, never the token: `<issued>.<nonce>.<HMAC of both keyed by the token>`,
# so it needs no store, and a new token (chat-token deleted, the server restarted: it reads the
# token once, at start) ends every session at once. No page script can read it (HttpOnly), no
# other site's request carries it (Strict), and _foreign still refuses a request from a page that
# isn't the chat's own on every route. A script, curl and the agents send the bearer and get none.
# Never the cookie alone (#1764, #1737's scan, 2026-12-04): a browser sends it to every localhost
# port (cookies have no port, and SameSite counts another port as the same site), so a dev server
# there got it and replayed it as a plain client, no Origin, no Sec-Fetch-Site, as the user (a
# `wbu-` token minted). The answer that sets it also says SESSION_HEADER, the session's proof
# (session_proof), which no browser sends by itself: the page's request names it beside the cookie.
# The page keeps only that proof (#1707's cookie-only page, 2026-12-04): the token is dropped after
# its first answer, so a session in use is renewed (SESSION_RENEW) with its nonce, and so its
# proof, unchanged; the cookie's name carries the token's identity, so two chats on one host (a
# forwarded one beside this one: a cookie has no port) never overwrite each other's session.
SESSION_COOKIE = "wb_session"  # its name's prefix: session_cookie
SESSION_HEADER = "X-WB-Session"
# A page or installed app left unused over a holiday must not ask for the link (#1707's second
# review, 2026-12-04: 30 days asked again after a month away, where the stored token never had):
# Chrome caps a cookie's Max-Age at 400 days, so that is the idle cap; a new token ends it anyway
SESSION_DAYS = 400  # a session unused this long is refused: the link again makes a new one
SESSION_RENEW = 86400  # a session in use older than this is set again, from now
SESSION_ASK = "new"  # what the page's SESSION_HEADER says beside a token while it has no proof (_browser)


def session_cookie(secret: str) -> str:
    """The session cookie's name for the server keyed by ``secret``: SESSION_COOKIE and identity's start."""
    return f"{SESSION_COOKIE}_{identity(secret)[:12]}"


def _session_parts(value: str) -> tuple[str, str, str]:
    issued, _, rest = (value or "").partition(".")
    nonce, _, mac = rest.partition(".")
    return issued, nonce, mac


def session_value(secret: str, now: float | None = None, nonce: str = "") -> str:
    """A session's cookie value for the server keyed by ``secret`` (the user's token): a new one,
    or with ``nonce`` an old one renewed (its proof the same)."""
    issued = str(int(time.time() if now is None else now))
    nonce = nonce or secrets.token_urlsafe(18)
    mac = hmac.new(secret.encode(), f"session {issued} {nonce}".encode(), "sha256").hexdigest()
    return f"{issued}.{nonce}.{mac}"


def session_age(value: str, now: float | None = None) -> float:
    """Seconds since session ``value`` was set (or renewed); a malformed one is infinitely old."""
    issued = _session_parts(value)[0]
    return (time.time() if now is None else now) - int(issued) if issued.isdigit() else float("inf")


def session_valid(secret: str, value: str, now: float | None = None) -> bool:
    """Whether ``value`` is a session this token made, under SESSION_DAYS old."""
    issued, nonce, mac = _session_parts(value)
    if not (secret and issued.isdigit() and nonce and mac):
        return False
    want = hmac.new(secret.encode(), f"session {issued} {nonce}".encode(), "sha256").hexdigest()
    return hmac.compare_digest(mac.encode(), want.encode()) and -300 <= session_age(value, now) <= SESSION_DAYS * 86400


def session_proof(secret: str, value: str) -> str:
    """The proof that goes with session cookie ``value`` in SESSION_HEADER (#1764): an HMAC of its
    nonce keyed by the token, so only an answer that sets the cookie gives it, never the cookie
    itself, and a renewal keeps it (#1707)."""
    return hmac.new(secret.encode(), f"proof {_session_parts(value)[1]}".encode(), "sha256").hexdigest()


def session_pair(secret: str, cookie: str, proof: str, now: float | None = None) -> bool:
    """Whether a session cookie and its SESSION_HEADER proof together are the user's page (#1764)."""
    return (session_valid(secret, cookie, now) and bool(proof)
            and hmac.compare_digest(proof.encode(), session_proof(secret, cookie).encode()))


# The installed app's key (#1707's review, 2026-12-04). An iPhone app has its own cookies and
# storage, not Safari's, so it opens keyed only by its manifest's start_url (the user, 2026-11-18:
# no key to paste in the app). The page keeps no token past its first answer, so a page keyed by
# its session alone (any later visit) asks GET /api/install for this key and names it in the
# manifest's link: the manifest gives `start_url: "/?install=<it>"`, and the app's first request
# sends it as its bearer, from a browser only, which opens the app's own session, as the link's
# token does. Never the token: `wbi-<issued>-<HMAC of "install <issued>" keyed by the token>`, no
# store, of any age (an app installed and first opened a month later asked for the link: #1707's
# second review, 2026-12-04) and ended only by a new token, as the ?token= start_url it replaces;
# it opens a session and is nothing to a script or curl. The app sends it again whenever its own
# session ends, so an app unused past SESSION_DAYS opens keyed too.
INSTALL_PREFIX = "wbi-"


def install_key(secret: str, now: float | None = None) -> str:
    """A key the installed app's start_url carries (#1707), for the server keyed by ``secret``."""
    issued = str(int(time.time() if now is None else now))
    return f"{INSTALL_PREFIX}{issued}-" + hmac.new(secret.encode(), f"install {issued}".encode(), "sha256").hexdigest()


def install_valid(secret: str, key: str, now: float | None = None) -> bool:
    """Whether ``key`` is an install key this token made, of any age, none from the future (constant time)."""
    issued, _, mac = (key or "").removeprefix(INSTALL_PREFIX).partition("-")
    if not (secret and (key or "").startswith(INSTALL_PREFIX) and issued.isascii() and issued.isdigit() and mac):
        return False
    want = hmac.new(secret.encode(), f"install {issued}".encode(), "sha256").hexdigest()
    age = (time.time() if now is None else now) - int(issued)
    return hmac.compare_digest(mac.encode(), want.encode()) and -300 <= age


def cookie_of(header: str, name: str) -> str:
    """The value of cookie ``name`` in a Cookie header, '' for none (the first, if sent twice)."""
    for part in (header or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == name:
            return v.strip()
    return ""


class RateLimit:
    """At most ``per_min`` events per key in any 60 seconds: hit(key) is 0 when allowed (and
    counted), else the seconds until one is."""

    def __init__(self, per_min: int):
        self.per_min, self.seen, self.lock = per_min, {}, threading.Lock()

    def hit(self, key: str, now: float | None = None) -> int:
        now = time.monotonic() if now is None else now
        with self.lock:
            q = [t for t in self.seen.get(key, []) if now - t < 60]
            if len(q) >= self.per_min:
                self.seen[key] = q
                return max(1, int(60 - (now - q[0]) + 0.999))
            self.seen[key] = q + [now]
            return 0


def _for_user(r: dict) -> bool:
    """Whether a row of Claude's is news for the user: a reply only to agents is pushed to no phone,
    nor a turn's mirrored answer (#1706: the terminal's own words, drawn quietly), nor a note (a
    driver change's: news() skipped it as seen, but latest() filled a push due meanwhile with it, the
    driver's twenty-first review, 2026-12-06)."""
    return "user" in (r.get("to") or ["user"]) and not r.get("mirror") and not r.get("note")


def _inbound(r: dict) -> bool:
    """A message to Claude: the user's, or an agent's (#1042)."""
    return r.get("from") == "user" or r.get("role") == "agent"


# ---- the thread ----

def shots(task: str, n) -> dict | None:
    """What a pair of wb shot's screenshots is of (tasks/<task>/shots/<n>/shots.json, #99): the
    task, step, round, viewport and each side's revision and image; None when there is none."""
    if not (isinstance(task, str) and store.NAME_RE.match(task) and isinstance(n, int) and n > 0):
        return None
    m = store.read_json(store.Task(task).dir / "shots" / str(n) / "shots.json", None)
    if not isinstance(m, dict):
        return None
    return {"task": task, "n": n, "step": m.get("step"), "round": m.get("round"),
            "viewport": m.get("viewport"),
            # a capture that failed shows no image, even when it wrote one (#268; verify.shot_ok);
            # one dropped with its archived task (store.slim_archive) is `pruned` (#821)
            **{s: {"rev": (x := m.get(s) or {}).get("rev"),
                   "image": bool(x.get("ok", x.get("image"))) and not x.get("pruned"),
                   **({"pruned": True} if x.get("pruned") else {}),
                   **({"exit": x["exit"]} if x.get("exit") not in (None, 0) else {})}
               for s in ("base", "candidate")}}


def query_n(s: str) -> int:
    """A query's `n` as a number, 0 for none: `str.isdigit` passes "²", which `int` refuses, and the
    ValueError dropped the connection unanswered where a 404 belonged (the PR D review, 2026-12-02)."""
    return int(s) if s.isascii() and s.isdigit() else 0


def shot_png(task: str, n: int, side: str) -> bytes | None:
    """One side's screenshot, never through a link: it is wb shot's own copy."""
    if side not in ("base", "candidate") or not (s := shots(task, n)) or not s[side]["image"]:
        return None
    p = store.Task(task).dir / "shots" / str(n) / f"{side}.png"
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as f:
        return f.read(SHOT_MAX + 1)[:SHOT_MAX]


def _plain(path: Path, most: int) -> bytes:
    """A file's bytes, never through a link (O_NOFOLLOW) and only a regular file, up to ``most``:
    OSError otherwise, ValueError past ``most``."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "not a regular file")
        data = f.read(most + 1)
    if len(data) > most:
        raise ValueError(f"over {most >> 20} MiB")
    return data


def _batch_dir(batch) -> Path | None:
    if not (isinstance(batch, str) and BATCH_RE.match(batch)):
        return None
    d = chat_dir() / "audio" / batch
    return d if d.is_dir() and not d.is_symlink() else None


def _manifest(batch) -> dict | None:
    """chat/audio/<batch>/audio.json: {batch, ts, kind?, clips: [{n, name, path, file, type, line,
    w?, h?, engine?, seed?, voice?}]}; None when there is no such shortlist. `kind` is "images"
    for a shortlist of images; without it (every batch before images came) the takes are audio."""
    d = _batch_dir(batch)
    m = store.read_json(d / "audio.json", None) if d else None
    return m if isinstance(m, dict) and isinstance(m.get("clips"), list) else None


def _kind(m: dict) -> str:
    """A shortlist's kind, "audio" or "images", as `about` and the message name it."""
    return "images" if m.get("kind") == "images" else "audio"


def audio_batch(batch) -> dict | None:
    """What the page shows of a shortlist of takes: {batch, clips: [{n, name, line}]}."""
    m = _manifest(batch)
    return {"batch": m["batch"], "clips": [{k: c.get(k) for k in ("n", "name", "line")} for c in m["clips"]]} \
        if m and _kind(m) == "audio" else None


def image_batch(batch) -> dict | None:
    """What the page shows of a shortlist of images: {batch, clips: [{n, name, line, w, h}]}, the
    size measured from the bytes so the page lays out each tile, and scales a small one by a
    whole number, before the image arrives."""
    m = _manifest(batch)
    return {"batch": m["batch"], "clips": [{k: c.get(k) for k in ("n", "name", "line", "w", "h")} for c in m["clips"]]} \
        if m and _kind(m) == "images" else None


def _take(batch, n, kind: str, types, most: int) -> tuple[bytes, str] | None:
    """One item of a shortlist of ``kind`` and its media type, never through a link: wb's own copy."""
    m = _manifest(batch)
    c = next((c for c in m["clips"] if c.get("n") == n), None) if m and _kind(m) == kind and isinstance(n, int) else None
    if not c or c.get("type") not in types:
        return None
    try:
        return _plain(chat_dir() / "audio" / m["batch"] / c["file"], most), c["type"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def audio_take(batch, n) -> tuple[bytes, str] | None:
    """One take of a shortlist and its media type, never through a link: it is wb's own copy."""
    return _take(batch, n, "audio", AUDIO_TYPES.values(), AUDIO_MAX)


def image_take(batch, n) -> tuple[bytes, str] | None:
    """One image of a shortlist and its media type (GET /api/image), as audio_take."""
    return _take(batch, n, "images", [t for t, _ in IMAGE_TYPES.values()], IMAGE_MAX)


def _check_line(text) -> str:
    """One line of at most CHECK_MAX characters: a check is a glance under a tile, not a report."""
    return " ".join(text.split())[:CHECK_MAX] if isinstance(text, str) else ""


def listen(clips: list, text: str = "", checks: list | None = None) -> dict:
    """Claude's shortlist for the user's ears or eyes: takes of `wb audio` (#397: Claude can't
    hear, so a voice's character and a song's feel are the user's to pick) or images (PNG, JPEG,
    GIF, WebP: a look is the user's to pick, and a text-only driver can't see at all). Each file
    is copied into chat/audio/<batch>/ (so the page shows wb's own copy, whatever happens to the
    original) with its check line, and sent as a message the page shows with a player or a tile
    and a Keep button. The n-th of ``checks`` (`--check`) is the n-th file's line, else its `.json`
    sidecar's `check`, else for a take `audio.summary` of the sidecar and for an image its size. A
    link, a missing file, one the page can't play or show, one too big, or takes and images
    mixed, is refused, and nothing is sent. Returns the message."""
    from . import audio, images
    checks = [_check_line(c) for c in checks or []]
    if not 1 <= len(clips) <= LISTEN_MAX:
        raise ValueError(f"a shortlist is 1 to at most {LISTEN_MAX} takes or images (more images: "
                         "send a labelled montage, at most 4 across, and shortlist from it)")
    if len(checks) > len(clips):
        raise ValueError(f"{len(checks)} --check lines for {len(clips)} file(s): one per file, in order")
    taken, kinds = [], set()
    for i, c in enumerate(map(Path, clips)):
        c = c if c.is_absolute() else Path.cwd() / c
        is_image = c.suffix.lower() in IMAGE_SUFFIXES
        audio_type = AUDIO_TYPES.get(c.suffix.lower())
        if not (audio_type or is_image):
            raise ValueError(f"{c}: not a clip or image the page can play or show "
                             f"({', '.join([*AUDIO_TYPES, *IMAGE_SUFFIXES])})")
        kinds.add("images" if is_image else "audio")
        if len(kinds) > 1:
            raise ValueError("a shortlist is all takes or all images: send them as two")
        if c.is_symlink():
            raise ValueError(f"{c} is a link: name the {'image' if is_image else 'clip'} itself")
        try:
            data = _plain(c, IMAGE_MAX if is_image else AUDIO_MAX)
        except FileNotFoundError:
            raise ValueError(f"no such {'image' if is_image else 'clip'} {c}") from None
        except OSError as e:
            raise ValueError(f"{c}: {e.strerror}") from None
        except ValueError as e:
            hint = ": send a smaller preview of it (the phone fetches each whole)" if is_image else ""
            raise ValueError(f"{c}: {e}{hint}") from None
        try:
            side = json.loads(_plain(c.with_suffix(".json"), 1 << 20))
        except (OSError, ValueError):
            side = {}
        side = side if isinstance(side, dict) else {}
        line = checks[i] if i < len(checks) and checks[i] else _check_line(side.get("check"))
        made = {k: side[k] for k in ("engine", "seed", "voice") if side.get(k) not in (None, "")}
        if is_image:
            try:
                got = images.sniff(data)
            except ValueError as e:
                raise ValueError(f"{c}: {e}") from None
            if not got and data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
                got = ("gif", int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little"))
            if not got or not (got[1] and got[2]):
                raise ValueError(f"{c}: not a PNG, JPEG, GIF or WebP image (its first bytes say otherwise)")
            fmt, w, h = got
            mime, suffix = IMAGE_TYPES[fmt]
            made |= {"w": w, "h": h}
            line = line or f"{w}×{h}"
        else:
            mime, suffix = audio_type, c.suffix.lower()
            try:
                line = line or (audio.summary(side, side.get("seconds")) if {"duration", "unreadable"} & set(side) else "")
            except (KeyError, TypeError, ValueError):
                line = ""
        taken.append((c, mime, suffix, data, line, made))
    root = chat_dir() / "audio"
    root.mkdir(exist_ok=True)
    batch = f"{int(time.time() * 1000)}-{secrets.token_hex(3)}"
    d = root / batch
    d.mkdir()
    rows = []
    kind = kinds.pop()
    try:
        for n, (c, mime, suffix, data, line, made) in enumerate(taken, 1):
            (d / f"{n}{suffix}").write_bytes(data)
            rows.append({"n": n, "name": c.name, "path": str(c), "file": f"{n}{suffix}",
                         "type": mime, "line": line, **made})
        store.write_json(d / "audio.json", {"batch": batch, "ts": store.now(),
                                            **({"kind": kind} if kind == "images" else {}), "clips": rows})
    except OSError:
        shutil.rmtree(d, ignore_errors=True)
        raise
    for old in sorted(p.name for p in root.iterdir() if BATCH_RE.match(p.name))[:-LISTEN_KEPT]:
        shutil.rmtree(root / old, ignore_errors=True)
    n = len(rows)
    if kind == "images":
        return send(text or f"{n} image(s) to look at: tap Keep on the one you want.",
                    "claude", images=image_batch(batch))
    return send(text or f"{n} take(s) to listen to. I can't hear them: tap Keep on the one you want.",
                "claude", audio=audio_batch(batch))


def send(text: str, frm: str, cid: str | None = None, **extra) -> dict:
    """Append a message. A client id (cid) already in the thread returns that message instead,
    so a retried send never lands twice. ``extra``: a pair of screenshots (``shots``), or what a
    reply is about (``about``); an agent's message's ``role: "agent"`` (``frm`` its name), a reply's
    ``re`` and ``to`` (#1042). ``held``: a message to a headless conversation wb runs (#1710),
    kept out of open.json, so no host delivers it: its turn takes it (headless.waiting)."""
    held = bool(extra.pop("held", False))
    own = bool(extra.pop("own", False))
    with _send_lock:
        if cid and (r := _by_cid(cid)) and r.get("from") != frm:
            # an agent can read the user's cids in the state: one sent again as its own got the
            # user's message back as its send, and a cut-off one re-indexed (#1042 review)
            raise ValueError("that cid is another sender's")
        if cid and r:
            if _inbound(r) and r.get("id") not in open_work()["messages"] and not _held(r):
                # a send cut off between the append and the index (a restart mid-request): the
                # retry found the id and said sent, and the listener never had it (#446)
                _open_update(lambda w: _reopen(w, r))
            return r
        if frm == "claude" and (pid := os.environ.get("CLAUDE_PID", "")).isdigit():
            # whose Claude Code wrote it, on every row of Claude's (a reply, `wb shot --chat`, a
            # listen batch): the mod's owed reply (#767) counts only its own session's rows and
            # those answering the message, as another session's report settled it (#1129); a
            # screenshot another session posted still did, stamped in reply() alone (the #1129
            # review, 2026-11-23)
            extra.setdefault("claude_pid", int(pid))
        if frm == "claude" and (by := writer_driver()):
            extra.setdefault("driver", by)  # which driver wrote it, for the agent it answers (#1366)
        if frm in NEWS:  # the conversation it is news from (#1702): a host's --thread, else the writer's
            extra.update(stamp(extra.pop("thread", None)))
            if not own and sandboxed(thread_record(extra.get("thread"))):
                # a sandboxed conversation's replies are its agent's alone, posted by wb's own turn
                # (``own``): a driver's `wb chat reply --thread`, a mirror or a notice there read
                # as the sandboxed agent's, and the user trusts what it says (2026-12-07)
                raise ValueError(SANDBOX_OWN)
        row = {"id": f"{int(time.time() * 1000)}-{secrets.token_hex(3)}", "ts": store.now(),
               "from": frm, "text": text, **({"cid": cid} if cid else {}),
               **{k: v for k, v in extra.items() if v}}
        store.append_jsonl(chat_dir() / "messages.jsonl", row)
        if _inbound(row) and not held:
            _open_update(lambda w: w["messages"].__setitem__(row["id"], row))
        return row


def _held(row: dict) -> bool:
    """Whether message ``row`` went to a headless conversation wb runs (#1710): its turn's, never
    open.json's."""
    return isinstance(row.get("thread"), str) and dispatched(thread_record(row["thread"]))


CIDS_KEPT = 5000  # client ids remembered: an outbox item older than that many messages is no retry
_cids: dict = {"key": None, "at": 0, "rows": {}}  # what _by_cid has read of messages.jsonl


def _by_cid(cid: str) -> dict | None:
    """The message a client sent with id ``cid``, or None. Read on from where the last call
    stopped (the file is only appended to; another file or a shorter one is read afresh), and the
    newest CIDS_KEPT kept: the last 500 rows were checked, and an outbox item from a tab offline
    longer than that landed twice (#199, the 2026-11-19 audit)."""
    p = chat_dir() / "messages.jsonl"
    try:
        st = p.stat()
    except FileNotFoundError:
        return None
    key = (str(p), st.st_dev, st.st_ino)
    if _cids["key"] != key or st.st_size < _cids["at"]:
        _cids.update(key=key, at=0, rows={})
    with open(p, "rb") as f:
        f.seek(_cids["at"])
        data = f.read()
    end = data.rfind(b"\n") + 1  # a row still being written waits for its newline
    rows = _cids["rows"]
    for line in data[:end].splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict) and isinstance(r.get("cid"), str):
            rows.pop(r["cid"], None)
            rows[r["cid"]] = r
    while len(rows) > CIDS_KEPT:
        del rows[next(iter(rows))]
    _cids["at"] += end
    return rows.get(cid)


CLAIM_STALE = 120  # seconds: a claim its session never followed with a receipt gives way


class ClaimRefused(ValueError):
    """`claim`'s refusal that no retry by the same caller changes: a message addressed to another
    conversation, or one the user withdrew (#1704). Its text is `wb chat claim`'s line."""


# Addressed delivery (#1704, 2026-12-03; the plan's M3, #1694). A message may carry `thread`, the
# conversation it was sent to (the page sends one only while two or more can take a message;
# which one a send may name is `route`'s, #1709). Each host delivers one only into its own
# conversation, and wb fences the rest: `wb chat claim` refuses a message addressed to another
# thread unless the caller names that same thread (`--thread`), so a host from before it (the mod
# tracks main; an OpenCode service keeps its old plugin code after `wb update`) never takes one,
# missing counting as another. Every addressed message reaches an end state the page shows: a
# receipt (delivered), `withdrawn` (the page's Withdraw, `withdraw`), or `expired`
# (MESSAGE_EXPIRE, `_retire`). An unaddressed message runs the one listener's path as before.
def claim(msg_id: str, by: str, thread: str | None = None) -> bool:
    """Whether session `by` may submit message `msg_id` as a prompt: the first session to ask, under
    a lock (chat/claims.json), or the same one again (a retry). Two sessions starting together
    both read an empty listener.json, both claimed the chat, and both submitted the same message
    (the 2026-11-18 audit, #84); each mod's own guard knew only its own sends. ClaimRefused for
    a message addressed to a thread other than ``thread`` (none passed counts as another), or
    one withdrawn (#1704)."""
    path = chat_dir() / "claims.json"
    with store.locked(chat_dir() / "claims.lock"):
        row = open_work()["messages"].get(msg_id)
        if row is None and _receipt_how(msg_id) == "withdrawn":
            raise ClaimRefused(f"{msg_id} was withdrawn: the user took it back")
        row = row or inbound_at(msg_id) or {}
        to = row.get("thread") if isinstance(row.get("thread"), str) else ""
        if to and to != thread:
            raise ClaimRefused(f"{msg_id} was sent to conversation {to}: only that conversation takes it")
        if to and sandboxed(thread_record(to)):  # its sandbox's turn takes it, never a host (2026-12-07)
            raise ClaimRefused(f"{msg_id} was sent to a sandboxed conversation: only its sandbox takes it")
        now = store.now()
        claims = {k: v for k, v in (store.read_json(path, {}) or {}).items()
                  if isinstance(v, dict) and now - v.get("ts", 0) < 86400}  # a day's
        cur = claims.get(msg_id)
        if cur and cur.get("by") != by and now - cur.get("ts", 0) < CLAIM_STALE:
            return False
        claims[msg_id] = {"by": by, "ts": now}
        store.write_json(path, claims)
    return True


def withdraw(msg_id: str, by: str = "user") -> str:
    """The page's Withdraw (POST /api/withdraw, #1704): the user takes back a message of theirs no
    conversation has yet (including a held message on a headless or sandboxed conversation, #1919).
    Under claims.lock, so it, a host's claim and headless._take never both win: `withdrawn` (a
    receipt `{id, ts, by, how: "withdrawn", thread?}`, the message out of open work, and every claim
    and headless.waiting after it skipping or refusing it), `on its way` (a host claimed it under
    CLAIM_STALE ago: its delivery or its receipt comes), or `not waiting` (read, expired, withdrawn,
    or no message of the user's)."""
    delegate = by[4:] if isinstance(by, str) and by.startswith("via:") else None
    with store.locked(chat_dir() / "claims.lock"):
        row = open_work()["messages"].get(msg_id)
        if row and _received(msg_id):
            row = None
        elif not row:
            # Held messages on headless or sandboxed threads never enter open.json (#1919, 2026-12-08):
            # look up an un-receipted addressed inbound user message directly under claims.lock.
            cand = inbound_at(msg_id)
            if cand and isinstance(cand.get("thread"), str) and cand["thread"] \
                    and not _expired(cand, store.now()) and not _received(msg_id):
                row = cand
        if not row or row.get("from") != "user" or row.get("role") == "agent":
            return "not waiting"
        to = row.get("thread") if isinstance(row.get("thread"), str) else ""
        if to and not sandbox_may(thread_record(to), None, delegate, True):
            return "not waiting"
        cur = (store.read_json(chat_dir() / "claims.json", {}) or {}).get(msg_id)
        if isinstance(cur, dict) and store.now() - cur.get("ts", 0) < CLAIM_STALE:
            return "on its way"
        store.append_jsonl(chat_dir() / "receipts.jsonl", {"id": msg_id, "ts": store.now(), "by": by,
                                                           "how": "withdrawn", **({"thread": to} if to else {})})
        _open_update(lambda w: w["messages"].pop(msg_id, None))
    # in the operator's log once the lock is free: which message and who, never what it said
    console.say(SRC, "message withdrawn", id=_said(msg_id), thread=_said(to or None), by=_said(str(by)))
    return "withdrawn"


def _receipt_how(msg_id: str) -> str:
    """The newest receipt's `how` for ``msg_id`` ("" for none): read whole, but only when a claim
    names a message the index no longer holds."""
    try:
        data = (chat_dir() / "receipts.jsonl").read_bytes()
    except FileNotFoundError:
        return ""
    key, how = msg_id.encode(), ""
    for line in data.splitlines():
        if key in line:
            for r in store._rows(line):
                if isinstance(r, dict) and r.get("id") == msg_id:
                    how = str(r.get("how") or "")
    return how


def ack(msg_id: str, by: str, how: str = "now", thread: str | None = None) -> None:
    """Claude has the message: read at once ("now", opening its turn or the user's into a running
    one), an agent's read into a turn it may not have opened ("into": delivered into a running
    one, #1175, or queued or submitted behind another prompt, #1212), or queued until its current
    step ends. ``thread``: the receiving conversation's (#1702; else the writer's, `stamp`)."""
    store.append_jsonl(chat_dir() / "receipts.jsonl",
                       {"id": msg_id, "ts": store.now(), "by": by, "how": how, **stamp(thread)})
    _open_update(lambda w: w["messages"].pop(msg_id, None))


# Work still waiting, kept apart from the files the page reads by their tails: an unread message
# behind 540 long replies fell out of the 4 MiB tails, so `wb chat pending` lost it (#329, the
# audit of 1.4). chat/open.json, {messages: {id: row}}: the user's messages without a receipt,
# kept under open.lock by send and ack, and built from the whole file once where it is missing
# (an older wb's state). An older wb's `asks` and `answered` there are dropped: the chat no longer
# answers Claude Code's dialogs (#1350).
def _open_path() -> Path:
    return chat_dir() / "open.json"


def _open_rebuild() -> dict:
    got = {r.get("id") for r in store.read_jsonl(chat_dir() / "receipts.jsonl")[0]}
    held = {t["thread"] for t in threads(live=False) if dispatched(t)}  # their turns' (#1710)
    msgs = {r["id"]: r for r in store.read_jsonl(chat_dir() / "messages.jsonl")[0]
            if _inbound(r) and r.get("id") and r["id"] not in got and r.get("thread") not in held}
    return {"messages": msgs}


def _received(msg_id: str) -> bool:
    """Whether the message has a receipt: read whole, but only when a retried send finds its
    message missing from the index (rare), so the rows are parsed only where the id appears."""
    try:
        data = (chat_dir() / "receipts.jsonl").read_bytes()
    except FileNotFoundError:
        return False
    key = msg_id.encode()
    return any(r.get("id") == msg_id for line in data.splitlines() if key in line
               for r in store._rows(line) if isinstance(r, dict))


def _reopen(work: dict, row: dict) -> None:
    """Under open.lock: index a message the index lacks, unless Claude already has it (an ack
    writes its receipt before it takes the lock, so a receipt not seen here is popped after)."""
    if row["id"] not in work["messages"] and not _received(row["id"]):
        work["messages"][row["id"]] = row


def _open_update(change) -> dict:
    with store.locked(chat_dir() / "open.lock"):
        cur = store.read_json(_open_path(), None)
        if not (isinstance(cur, dict) and isinstance(cur.get("messages"), dict)):
            cur = _open_rebuild()
        for gone in ("asks", "answered"):  # an older wb's (#1350)
            cur.pop(gone, None)
        change(cur)
        store.write_json(_open_path(), cur)
        return cur


def open_work() -> dict:
    """What still waits: {messages: {id: row}}. A message past MESSAGE_EXPIRE leaves it here
    (`_retire`)."""
    cur = store.read_json(_open_path(), None)
    if not (isinstance(cur, dict) and isinstance(cur.get("messages"), dict)):
        cur = _open_update(lambda w: None)
    now = store.now()
    if any(isinstance(r, dict) and _expired(r, now) for r in cur["messages"].values()):
        cur = _open_update(lambda w: _retire(w, store.now()))
    return cur


def _retire(work: dict, now: float) -> None:
    """Under open.lock: take each message past MESSAGE_EXPIRE out of the index, with a receipt
    `{id, ts, by: "wb", how: "expired"}` (thread shows it expired, not read). Only an ack popped
    one, and an expired message is never acked: every new session claimed it again and toasted,
    `wb chat pending` listed it, and gc kept its uploads, for good (#741)."""
    for mid in [k for k, r in work["messages"].items() if isinstance(r, dict) and _expired(r, now)]:
        store.append_jsonl(chat_dir() / "receipts.jsonl",
                           {"id": mid, "ts": now, "by": "wb", "how": "expired"})
        work["messages"].pop(mid, None)


def _expired_receipt(msg_id: str) -> bool:
    """Whether the message was retired as expired (`_retire`): read only when a claim names a
    message the index no longer holds, so a mod that read the index before the retiring still
    gets the refusal, not the message (#741)."""
    try:
        data = (chat_dir() / "receipts.jsonl").read_bytes()
    except FileNotFoundError:
        return False
    key = msg_id.encode()
    return any(r.get("id") == msg_id and r.get("how") == "expired" for line in data.splitlines()
               if key in line for r in store._rows(line) if isinstance(r, dict))


THREAD_BYTES = 4 << 20  # the last 200 messages fit with room to spare (a reply is a few KB)


def thread(limit: int = 200, keep=None, stamps: bool | None = None) -> list[dict]:
    """The latest messages, each of the user's with its receipt (or None: not read yet), and
    `expired` once unread past MESSAGE_EXPIRE: no session will be given it (#536). A notice whose
    dialog settled in the terminal is left out: the page's waiting line clears (#1350). ``keep``:
    only the rows it passes (an agent's view, #1042). ``stamps``: rows and receipts keep their
    `thread` (default: while two or more threads can take a message, `threads_shown`; else they
    read as before threads, #1702)."""
    stamps = threads_shown() if stamps is None else stamps
    # bounded reads: the whole history was parsed on every poll (the 2026-11-19 audit: 56 ms at
    # 20,000 rows); a receipt comes after its message, so the newest ones cover the thread
    rows = [r for r in store.read_jsonl_tail(chat_dir() / "messages.jsonl", THREAD_BYTES)
            if keep is None or keep(r)][-limit:]
    receipts = {r["id"]: r for r in store.read_jsonl_tail(chat_dir() / "receipts.jsonl", THREAD_BYTES)}
    now = store.now()
    out = []
    for r in rows:
        if _inbound(r):
            got = receipts.get(r["id"])
            if got and got.get("how") == "withdrawn":  # the user took it back (#1704): its end state
                r = {**r, "received": None, "withdrawn": got.get("ts")}
            else:
                gone = got.get("how") == "expired" if got else _expired(r, now)  # retired (#741)
                r = {**r, "received": None if gone else got, **({"expired": True} if gone else {})}
        elif r["from"] == "notice" and r["id"] in receipts:  # its dialog settled in the terminal
            continue
        out.append(r if stamps else unstamped(r))
    return out


# A per-thread byte-offset index (#1702, 2026-12-03): chat/offsets.json, beside open.json,
# `{key: [dev, inode, OFFSETS_SHAPE], at: bytes read, threads: {<thread>: [offsets of its rows]},
# ids: {<id>: offset of that message to the driver}, active: {<thread>: offset of its newest row
# that isn't a host's note}}`. With several threads the 4 MiB tail is the busiest
# threads' history: a quiet one's rows and an old `--to` id fell out of it. A cache of
# messages.jsonl, which is only appended to: caught up when asked (`_offsets`), written whole
# (store.write_json), rebuilt for another file or a shorter one, and never locked: two readers
# write the same facts, and one that wrote less is caught up by the next. `active` is what
# _active_at reads: a run of driver notes past any look-back hid a busy conversation's last
# message, and a send or setting by repo went to another one (the driver's twenty-fourth review,
# 2026-12-06). The key carries the shape, so an index from a wb before `active` is rebuilt, and a
# wb from before still running (a wait begun before `wb update`) rebuilds its own: caught up by
# that one, this file's `active` would have missed the rows it read and still read as current.
OFFSETS = "offsets.json"
OFFSETS_SHAPE = 2  # 2: `active`


def _offsets() -> dict:
    """The index, caught up with messages.jsonl's whole lines."""
    p = chat_dir() / "messages.jsonl"
    try:
        st = p.stat()
    except FileNotFoundError:
        return {"threads": {}, "ids": {}, "active": {}}
    key = [st.st_dev, st.st_ino, OFFSETS_SHAPE]
    idx = store.read_json(chat_dir() / OFFSETS, None)
    if not (isinstance(idx, dict) and idx.get("key") == key and isinstance(idx.get("at"), int)
            and 0 <= idx["at"] <= st.st_size and isinstance(idx.get("threads"), dict)
            and isinstance(idx.get("ids"), dict) and isinstance(idx.get("active"), dict)):
        idx = {"key": key, "at": 0, "threads": {}, "ids": {}, "active": {}}
    if idx["at"] == st.st_size:
        return idx
    with open(p, "rb") as f:
        f.seek(idx["at"])
        data = f.read(st.st_size - idx["at"])
    end = data.rfind(b"\n") + 1  # a row still being written waits for its newline
    at = idx["at"]
    for line in data[:end].splitlines(keepends=True):
        rows = store._rows(line)
        r = rows[0] if rows else None
        if isinstance(r, dict):
            if isinstance(t := r.get("thread"), str) and store.THREAD_RE.fullmatch(t):
                idx["threads"].setdefault(t, []).append(at)
                if not r.get("note"):
                    idx["active"][t] = at
            if _inbound(r) and isinstance(r.get("id"), str):
                idx["ids"][r["id"]] = at
        at += len(line)
    if end:
        idx["at"] += end
        store.write_json(chat_dir() / OFFSETS, idx)
    return idx


def _row_at(offset) -> dict | None:
    """messages.jsonl's row starting at byte ``offset``."""
    try:
        with open(chat_dir() / "messages.jsonl", "rb") as f:
            f.seek(int(offset))
            rows = store._rows(f.readline())
    except (OSError, ValueError, TypeError):
        return None
    return rows[0] if rows and isinstance(rows[0], dict) else None


def thread_rows(tid: str, limit: int = 200) -> list[dict]:
    """Thread ``tid``'s newest ``limit`` rows (those stamped with it), however far back."""
    offs = _offsets()["threads"].get(tid) or []
    return [r for o in offs[-limit:] if (r := _row_at(o)) and r.get("thread") == tid]


def inbound_at(msg_id: str) -> dict | None:
    """The message to the driver ``msg_id`` (the user's or an agent's), however far back."""
    o = _offsets()["ids"].get(msg_id)
    r = _row_at(o) if o is not None else None
    return r if r and r.get("id") == msg_id else None


# Work still waiting is kept apart from what the page shows: `wb chat pending` lost an unread
# message behind 200 newer replies (#265, the audit of 1.2). A notice open past ASK_STALE no
# longer counts as Claude waiting on the user (a session that died with its dialog up never
# settled it). A message of the user's unread past MESSAGE_EXPIRE is `expired`:
# `wb chat claim` refuses it, so no session springs it on Claude, and the page says so and offers
# to send it again. The mod skipped it on its own clock, and the page said "Delivered" for good (#536).
ASK_STALE = 3600
MESSAGE_EXPIRE = 6 * 3600


def _expired(row: dict, now: float) -> bool:
    return now - row.get("ts", 0) > MESSAGE_EXPIRE


def expired(msg_id: str) -> bool:
    """Whether the user's unread message ``msg_id`` is too old to pass to Claude."""
    row = open_work()["messages"].get(msg_id)  # retires what expired (#741)
    return _expired(row, store.now()) if row else _expired_receipt(msg_id)


def pending() -> list[dict]:
    """Every message of the user's without a receipt, however far back (open_work, #329), and
    still deliverable: an expired one is retired (#741)."""
    # by time, ties in the order written (a stable sort over the file's order): two sends in one
    # millisecond came back by their ids' random suffix, and CI's retry test failed by chance
    # (seen 2026-11-21, merging the audit's fixes)
    rows = sorted(open_work()["messages"].values(), key=lambda r: r.get("ts", 0))
    return [{**r, "received": None} for r in rows]


# ---- replies and turns: send, then wait (#1042) ----
# An agent sends a message and waits for Claude's answer to it (GET /api/wait). A reply row says
# what it answers: `re`, the messages' ids (`wb chat reply --to`, else those Claude was given in
# the turn still running: `taken`), and `to`, whose they are ("user", or an agent's name; a row
# without `to` is the user's). The mod records each main-loop turn's end that took a message or
# wrote a reply in turns.jsonl `{ids, ended, by}`, `ids` the messages it took. So a wait is done
# for a message once a turn listing it has ended, and for a reply once a turn has ended after it
# (the turn that wrote it, or a later one; the listener's own, `turn_by`, #1303).

def _turns() -> list[dict]:
    return [r for r in store.read_jsonl_tail(chat_dir() / "turns.jsonl", THREAD_BYTES) if isinstance(r, dict)]


def turn_ended(ids, by: str | None = None, thread: str | None = None) -> dict:
    """The mod: a turn of Claude's main loop ended, having taken the messages ``ids`` (maybe none).
    ``thread``: that conversation's (#1702; else the writer's, `stamp`)."""
    ids = [i for i in dict.fromkeys(ids) if isinstance(i, str) and 0 < len(i) <= 64]
    return store.append_jsonl(chat_dir() / "turns.jsonl",
                              {"ids": ids, "ended": store.now(), **({"by": by} if by else {}), **stamp(thread)})


def taken(session: str | None = None) -> list[str]:
    """The messages the listening session has (their receipt, newest per id, says `now`, by it)
    that no ended turn lists yet, under MESSAGE_EXPIRE old: what the turn running now answers.
    Only the listener's: a session that died mid-turn never recorded its end, and every reply of
    the next session's for six hours went `to` that agent alone, pushed to no phone (the #1042
    review). Only those that opened their turn (`now`): an agent's message delivered into a wake
    turn (`into`; queued or behind a wake too, #1212) took that turn's plain report to the away
    user, sent to the agent alone and pushed to no phone (#1175, 2026-11-24); the skill tells
    Claude to answer an agent with `--to`. ``session``: that key's instead of the listener's (a
    headless turn's, #1710)."""
    lst = {"session": session} if session else listener()
    if not lst or not lst.get("session"):
        return []
    ended = {i for t in _turns() for i in t.get("ids") or [] if isinstance(i, str)}
    last: dict = {}
    for r in store.read_jsonl_tail(chat_dir() / "receipts.jsonl", THREAD_BYTES):
        if isinstance(r, dict) and isinstance(r.get("id"), str):
            last.pop(r["id"], None)
            last[r["id"]] = r
    now = store.now()
    return [i for i, r in last.items()
            if r.get("how") == "now" and r.get("by") == lst["session"] and i not in ended
            and now - r.get("ts", 0) <= MESSAGE_EXPIRE]


def taken_in(tid: str, how: tuple[str, ...] = ("now",)) -> list[tuple[str, str]]:
    """The messages for conversation ``tid`` (their own `thread`, #1704; or unthreaded and routed
    to ``tid`` via `answersTo`, #1934) that it has (the newest receipt per id says ``how`` and
    names ``tid``) and no ended turn lists, under MESSAGE_EXPIRE old, each with its receipt's
    `by` (the host's key, as its turn ends name it): what that conversation's running turn answers,
    whether or not it listens. caller_listens's listener-only rule left an addressed reply from any
    other conversation with no `re`. ``how`` widens it (an interrupt's, to `into` too: a message
    handed into a turn already running)."""
    if not tid:
        return []
    ended = {i for t in _turns() for i in t.get("ids") or [] if isinstance(i, str)}
    last: dict = {}
    for r in store.read_jsonl_tail(chat_dir() / "receipts.jsonl", THREAD_BYTES):
        if isinstance(r, dict) and isinstance(r.get("id"), str):
            last.pop(r["id"], None)
            last[r["id"]] = r
    now = store.now()
    out = []
    unthreaded: bool | None = None
    for i, r in last.items():
        if r.get("how") not in how or r.get("thread") != tid or i in ended or now - r.get("ts", 0) > MESSAGE_EXPIRE:
            continue
        if not (m := inbound_at(i)):
            continue
        if m.get("thread") == tid:
            out.append((i, str(r.get("by") or "")))
        elif not m.get("thread"):
            # preserve the single-thread GPU-only byte-for-byte guarantee (#1694) when at most one
            # conversation exists; with two or more (`threads_shown`), `answersTo` can route an
            # unthreaded message to standby conversation `tid` (#1934)
            if unthreaded is None:
                unthreaded = threads_shown()
            if unthreaded:
                out.append((i, str(r.get("by") or "")))
    return out


def caller_listens() -> bool:
    """Whether this process runs under the listening session's Claude Code: its CLAUDE_PID is the
    listener's `parent` (the mod's claim, from `wb events`'s hello). Another delegating session,
    told to report through `wb chat reply` while the user is away, threaded its report onto the
    listener's in-flight message: sent to that agent alone, pushed to no phone (#1129,
    2026-11-23). A claim that names no `parent` (an older mod's): yes, as before. A caller with no
    CLAUDE_PID against a claim that names one is no listener: a terminal's, or another driver's,
    report threaded onto the listener's message as #1129's did (2026-12-02: "a workbench
    orchestrator may technically be anything"). A claim of another machine's is never this
    process's."""
    lst = listener() or {}
    sid = store.opencode_session() or store.agy_session()
    if lst and (sid or listener_driver(lst)["tool"] in ("opencode", "agy")):
        return _listens_across(lst, sid)
    parent, me = lst.get("parent"), os.environ.get("CLAUDE_PID", "")
    if not isinstance(parent, int) or isinstance(parent, bool) or not parent:
        return True
    if (isinstance(lst.get("machine"), str) and lst["machine"] and lst["machine"] != store.machine()) \
            or store.other_pidns(lst):  # another machine's, or PID namespace's (#922, #2017)
        return False
    return me.isdigit() and int(me) == parent


def _listens_across(lst: dict, sid: str) -> bool:
    """caller_listens when an OpenCode session calls or listens: with both drivers open on one
    machine, the one that isn't listening threaded its report onto the listener's in-flight
    message, sent to the agent alone (#1363's matrix, #1366, 2026-11-25), as #1129 was between two
    Claude Code sessions: an OpenCode caller has no CLAUDE_PID to compare, and an OpenCode claim
    no `parent`. An OpenCode session (``sid``) listens when the claim is OpenCode's and its
    `session`, if it names one, is ``sid``; Claude Code (CLAUDE_PID) never does while OpenCode
    listens; a caller of neither does only when the claim names no `session` (one that names it
    is a session wb can't match this caller to: 2026-12-02, as caller_listens). A caller whose session is the claim's
    `session` listens before any driver check: an OpenCode claim without `driver`, which no fresh
    heartbeat lists (none written, one past 120 s, a session newer than its last beat), read as
    Claude Code's, and the listener's own report missed the agent waiting on it (the #1366
    review, 2026-11-25)."""
    if (isinstance(lst.get("machine"), str) and lst["machine"] and lst["machine"] != store.machine()) \
            or store.other_pidns(lst):  # #2017: a caller here isn't a session of another namespace
        return False
    if sid and lst.get("session") == sid:
        return True
    if listener_driver(lst)["tool"] not in ("opencode", "agy"):
        return False  # an OpenCode/Antigravity session's call while Claude Code listens
    mine = lst.get("session")
    if sid:
        return not (isinstance(mine, str) and mine) or mine == sid
    return not (isinstance(mine, str) and mine) and not os.environ.get("CLAUDE_PID", "").isdigit()


def _hosts_own(lst: dict, extra: dict) -> bool:
    """Whether a reply caller_listens can't place is still the listener's turn's, for its
    `turn_by` stamp alone (threading keeps caller_listens): Claude Code's mod posts a turn's own
    answer (`auto`, --turn-answer) and the consent-waiting line (`--to=user`) from its own
    process, which carries no CLAUDE_PID, so the stricter caller_listens (2026-12-02: "a workbench
    orchestrator may technically be anything") left both unstamped and any session's turn end
    told the agent Claude was done (#1303's kind, the review, 2026-12-02). An OpenCode/Antigravity session is
    never this: its plugin runs each call as its own session, which caller_listens matches, and a
    session that isn't the listener stamping the listener's key had its agent wait on another
    session's turn. Another driver's (AGENT_MARKS) isn't either, and a claim of another machine
    never is."""
    if store.opencode_session() or store.agy_session() or store.agent_marked():
        return False
    if (isinstance(lst.get("machine"), str) and lst["machine"] and lst["machine"] != store.machine()) \
            or store.other_pidns(lst):  # #2017: nor is another namespace's
        return False
    return bool(extra.get("auto")) or not os.environ.get("CLAUDE_PID", "").isdigit()


# A turn's own answer, which the mod posts when a turn that had a web message ended with no reply
# to it (`wb chat reply --turn-answer`, an `auto` row; #1352, from #1340 F). The nudge turn it
# replaced cost Claude a turn, and a driver that doesn't follow the skill (OpenCode's, #1296)
# would have left the phone with nothing. Cut to about a phone's screenful: the whole answer stays
# in the terminal.
TURN_ANSWER_MAX = 4000
TURN_ANSWER_CUT = "… [cut: the whole answer is in the terminal]"


def turn_answer(text: str) -> str:
    """``text``, at most TURN_ANSWER_MAX characters: cut, it ends with TURN_ANSWER_CUT."""
    text = text.strip()
    if len(text) <= TURN_ANSWER_MAX:
        return text
    return text[:TURN_ANSWER_MAX - len(TURN_ANSWER_CUT)].rstrip() + TURN_ANSWER_CUT


# The mirror (#1706, 2026-12-03; the threads plan's "the chat stops being a side venue"). The chat
# showed only what the orchestrator remembered to send with `wb chat reply`, and in a large context
# it often forgot: the chat sat silent, a side venue. With the user's switch on (chat.json `mirror`,
# `wb server mirror on`, Settings' Web app row; off by default, so the GPU-only chat stays as it was,
# byte for byte), the hosts post each main-loop turn's final text into its conversation at the turn's
# end: Claude Code's mod from `turn.complete`'s `answer`, the OpenCode plugin from the execution's
# last assistant message. Only that text, never a tool's output or thinking, cut as a turn's answer
# is, with anything key-shaped replaced (`mirror_text`). Never twice: a turn that wrote any row of
# Claude's into its conversation (a `wb chat reply`, the hosts' own `--turn-answer`) isn't mirrored.
MIRROR_SECRETS = (
    r"(?i:bearer)\s+\S+",
    r"\b(?:gh[oprsu]_\w+|github_pat_\w+)",            # patches.TOKEN's
    r"(?<![A-Za-z0-9])wb[au]-[A-Za-z0-9_\-]{20,}",     # a chat token of an agent's or a delegate's
    r"\bAKIA[0-9A-Z]{16}\b", r"\bAIza[0-9A-Za-z_\-]{35}", r"\bxox[abprs]-[A-Za-z0-9\-]{10,}",
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)")


def mirror_on() -> bool:
    """Whether the hosts mirror each turn's answer into the chat (chat.json `mirror`, off by default)."""
    conf = store.read_json(config_path(), {})
    return isinstance(conf, dict) and conf.get("mirror") is True


def set_mirror(on: bool) -> None:
    """chat.json `mirror` (#1706), the file's other keys as they were (ConfigError as set_theme's)."""
    _set_conf("mirror", bool(on), "the mirror")


def mirror_text(text: str) -> str:
    """A turn's answer as the chat shows it: anything key-shaped (keyhole.KEYLIKE's provider keys, a
    bearer credential, a GitHub or chat token, a private key; the user's own chat token) replaced
    with keyhole.REDACTED, then cut as a turn's answer (turn_answer). The terminal showed it to the
    user; a phone, a push or a shared screen is another place. Not keyhole's any-long-run rule:
    every commit hash and session id would go."""
    from .keyhole import KEYLIKE, REDACTED  # only here: the server imports chat
    parts = [KEYLIKE[0], *MIRROR_SECRETS]
    try:
        mine = token_path().read_text().strip()
    except OSError:
        mine = ""
    if len(mine) >= 16:
        parts.insert(0, re.escape(mine))
    return turn_answer(re.sub("|".join(parts), REDACTED, text))


def mirror(text: str, after: int, turn: str = "", thread: str | None = None, **writer) -> dict | str:
    """Post turn ``turn``'s final ``text`` into its conversation (``thread``, else the writer's,
    `stamp`) as a quiet row of Claude's (`mirror`, `auto`, `to: ["user"]`, `turn`), unless the
    switch is off or that turn already wrote into it: a row of Claude's at or past byte ``after``
    of messages.jsonl (its size when the turn began, as the hosts read it) whose `thread` is this
    one or none (any row, for a writer with no thread). The row, or why not: `off`, `empty`,
    `replied`."""
    if not mirror_on():
        return "off"
    if not (said := mirror_text(text)):
        return "empty"
    tid = stamp(thread).get("thread", "")
    path = chat_dir() / "messages.jsonl"
    try:
        with open(path, "rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(min(max(after, 0, size - THREAD_BYTES), size))
            data = f.read()
    except FileNotFoundError:
        data = b""
    for line in data.splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue  # the first line, when the turn's start fell inside one
        # a host's note (a driver change's) is no answer of the turn's: one set mid-turn kept the
        # turn's answer off the page (the driver's fifth review, 2026-12-05)
        if isinstance(r, dict) and r.get("from") == "claude" and not r.get("note") \
                and (not tid or r.get("thread") in (None, "", tid)):
            return "replied"
    return send(said, "claude", mirror=True, auto=True, to=["user"], turn=turn[:200],
                **({"thread": tid} if tid else {}), **writer)


SANDBOX_OWN = "a sandboxed conversation's replies are its agent's alone: nothing else writes into it"
# a host's report of a sandboxed conversation (chat.driver_report, host_report): wb's turn runs it,
# never a host, so none reports its model, effort, usage, mode or activity (2026-12-07)
SANDBOX_NO_HOST = "a sandboxed conversation runs only in its sandbox: no host reports for it"


def reply(text: str, to: list[str] | None = None, **extra) -> dict:
    """Claude's reply (`wb chat reply`), with `re` (``to``, else `taken`, for the listening
    session's own calls: `caller_listens`; another's goes to the user) and `to` (whose those
    messages are). ValueError for a ``to`` that is no message to Claude in the thread."""
    rows = {r.get("id"): r for r in store.read_jsonl_tail(chat_dir() / "messages.jsonl", THREAD_BYTES)
            if isinstance(r, dict) and _inbound(r)}
    # a headless turn's own (#1710): what it took, and its turn's key, whoever listens
    tid = stamp(extra.get("thread")).get("thread")
    t = thread_record(tid) if tid else None
    head = t if dispatched(t) else None
    if to:
        # "user": the user's thread, whatever this turn took: a consent question asked during an
        # agent's request went `to` that agent alone, pushed to no phone (#1042 review)
        ids = [i for i in dict.fromkeys(to) if i != "user"]
        # one past the 4 MiB tail (a quiet thread's, while others were busy) is found by the
        # index (#1702, 2026-12-03)
        rows.update({i: r for i in ids if i not in rows and (r := inbound_at(i))})
        if missing := [i for i in ids if i not in rows]:
            raise ValueError(f"no message {missing[0][:64]} in the thread")
        # nor an answer to a sandboxed conversation's message from elsewhere (2026-12-07): it
        # settled that message, as a reply of its own conversation's would
        if not extra.get("own") and (boxes := sandbox_ids()) and any(row_thread(rows[i]) in boxes for i in ids):
            raise ValueError(SANDBOX_OWN)
        # a non-listening conversation answering its addressed message with --to (#1914,
        # 2026-12-08): stamp `turn_by` from its own open receipt (`now` or `into`) so another
        # session's turn end does not finish a wait on its interim reply while this turn still runs
        if not head and tid and store.thread_rows():
            mine = [by for i, by in taken_in(tid, ("now", "into")) if i in ids and by]
            if mine:
                extra.setdefault("turn_by", mine[-1])
    elif head:
        ids = [i for i in taken(head["session"]) if i in rows]
    else:
        # the messages sent to this conversation (#1704): its own receipts say what its turn took,
        # listening or not; with none, the listener's turn's, as before
        mine = taken_in(tid or "") if store.thread_rows() else []
        rows.update({i: r for i, _ in mine if i not in rows and (r := inbound_at(i))})
        ids = [i for i, _ in mine if i in rows]
        ids += [i for i in taken() if i in rows and i not in ids and not rows[i].get("thread")] \
            if caller_listens() else []
        # a turn that took the user's message answers the user alone: an agent's message delivered
        # into the user's running turn read every plain `wb chat reply` to them (the #1042 review)
        if any(rows[i].get("from") == "user" for i in ids):
            ids = [i for i in ids if rows[i].get("from") == "user"]
        if mine and mine[-1][1]:
            extra.setdefault("turn_by", mine[-1][1])  # its own turn's end makes a wait on it done
    # whose turn wrote it (`turn_by`, the listener's key, as its turns.jsonl rows have it): any
    # session's turn end counted, and another session's ending after the listener's "On it" told
    # the agent Claude was done while the listener still worked (#1303, 2026-11-24). When the
    # reply names a thread (`tid`) that `lst` does not host (e.g. a standby session's `--turn-answer`
    # with `auto=True`, #1934), never stamp the unrelated listener's key via `_hosts_own` or
    # `caller_listens`
    if head:
        extra.setdefault("turn_by", head["session"])
    elif (lst := listener()) and isinstance(lst.get("session"), str) and lst["session"] and (
            (caller_listens() and (t is None or _listens_in(t, lst)))
            or (_hosts_own(lst, extra) and (not tid or (t is not None and _listens_in(t, lst))))):
        extra.setdefault("turn_by", lst["session"])
    whose = list(dict.fromkeys(["user"] * bool(to and "user" in to) + [
        "user" if rows[i].get("from") == "user" else str(rows[i].get("from")) for i in ids]))
    return send(text, "claude", re=ids, to=whose, **extra)


# A turn that failed tells its senders (2026-12-05). Claude Code hit its 5-hour limit with four of an
# agent's messages in hand: the terminal said "You've hit your 5-hour limit", no reply was posted,
# and every client (the web app, the Emacs commander, ask-workbench, an agent's wait) waited for
# good, the mod leaving a debt owed while the turn's answer was empty. Now the host posts an error
# row to each sender, as a turn's answer is addressed (`re`, `to`, the thread): `kind: "error"`,
# `code` the host's own word for it (Claude Code's StopFailure `error`, `usage_limit` for a
# `rate_limit` with a window full; OpenCode's error mapped to the same words), `text` its own line,
# `resets_at` when known, `retry`: `manual` settles the message (answered: send it again), `auto`
# (the host runs it again by itself) ends the sender's wait and keeps it owed, its real answer a
# second reply. An `auto` post of the host's, it answers by `re` alone, never as a turn's answer.
ERROR_CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,39}")
ERROR_TEXT_MAX = 500           # characters of the host's line
ERROR_RETRIES = ("manual", "auto")


def failed_reply(text: str, to: list[str], code: str, retry: str = "manual", resets_at=None, **extra) -> dict:
    """A host's error row (`wb chat reply --error CODE --text LINE --to ID…`) for the messages
    ``to`` its failed turn held: one line of ``text`` (ERROR_TEXT_MAX, never a stack's lines),
    ``code`` as the host gave it, ``retry`` (ERROR_RETRIES), ``resets_at`` epoch seconds. ValueError
    for no message named or a field of another shape."""
    ids = [i for i in to or [] if i != "user"]
    if not ids:
        raise ValueError("an error row answers the messages it names: --to <id>…")
    if not (isinstance(code, str) and ERROR_CODE_RE.fullmatch(code)):
        raise ValueError("an error's code is a word of lowercase letters, digits and _ (the host's own)")
    if retry not in ERROR_RETRIES:
        raise ValueError(f"--retry is {' or '.join(ERROR_RETRIES)}")
    if resets_at is not None and not (isinstance(resets_at, (int, float)) and not isinstance(resets_at, bool)
                                      and 0 < resets_at < 1e11):
        raise ValueError("--resets-at is epoch seconds")
    line = " ".join(str(text or "").split())[:ERROR_TEXT_MAX] or f"the turn failed: {code}"
    return reply(line, ids, auto=True, kind="error", code=code, retry=retry,
                 **({"resets_at": float(resets_at)} if resets_at is not None else {}), **extra)


def retried(r: dict) -> bool:
    """Whether Claude's row ``r`` is an error row whose host runs the message again by itself
    (`retry: auto`): it ends a wait but settles nothing."""
    return r.get("kind") == "error" and r.get("retry") == "auto"


def waiting_on_user() -> bool:
    """Whether Claude is paused on the user: a dialog the terminal shows that the phone was told
    of (a notice not yet settled), under ASK_STALE old."""
    now = store.now()
    rows = store.read_jsonl_tail(chat_dir() / "messages.jsonl", LATEST_BYTES)
    done = {r.get("id") for r in store.read_jsonl_tail(chat_dir() / "receipts.jsonl", LATEST_BYTES)
            if isinstance(r, dict) and r.get("how") == "answered"}
    return any(isinstance(r, dict) and r.get("from") == "notice" and r.get("id") not in done
               and now - r.get("ts", 0) <= ASK_STALE for r in rows)


def addressed(row: dict, caller: str) -> bool:
    """Whether Claude's ``row`` is for ``caller`` ("user", or an agent's name). A turn's mirrored
    answer (`mirror`, #1706) is for no one: a record of the terminal, never a reply a wait gets,
    nor in an agent's view."""
    # a host's note (`note`: a driver change's, 2026-12-05) answers nobody either: a wait that got it
    # read it as the turn's reply
    return row.get("from") == "claude" and not row.get("mirror") and not row.get("note") \
        and caller in (row.get("to") or ["user"])


def wait_state(after: str, caller: str, delegate: str | None = None, flag: bool = False) -> dict | None:
    """What GET /api/wait answers for message ``after``: {replies (Claude's rows after it for the
    caller), done (for a message to Claude, a turn has ended that took it or of the session that
    wrote the newest reply naming it in `re`; for a reply, a turn has ended since the newest of its
    replies, else since ``after``), and expired: True for a message to Claude unread past
    MESSAGE_EXPIRE with no reply}; None when ``after`` is in no recent part of the thread.
    ``caller`` "user" (``delegate`` naming a delegate's token) or an agent's name; ``flag`` the
    request's `profiles=1`.

    Replies never cross into or out of a sandboxed conversation (2026-12-07): a wait on a message
    of one is None unless sandbox_may lets the caller see it, and then answers only that
    conversation's rows; a wait on any other message never answers a sandboxed one's, with the
    flag or without. A row's conversation is resolved by `_thread_of`: its own `thread`, an
    inbound row's active receipt `thread` in `receipts.jsonl` (#1956), or (for an unstamped `--to`
    reply) from its `re` targets (#1951). A non-sandboxed wait keeps only non-sandboxed rows in
    that same conversation (including unthreaded when no thread has taken ``after``) or rows
    naming ``after`` in `re` (#1937, #1956)."""
    rows = store.read_jsonl_tail(chat_dir() / "messages.jsonl", THREAD_BYTES)
    at = next((n for n, r in enumerate(rows) if isinstance(r, dict) and r.get("id") == after), None)
    if at is None or (caller != "user" and not in_view(rows[at], caller)):  # another's is no message to it
        return None
    boxes = sandbox_ids()
    by_id = {r["id"]: r for r in rows if isinstance(r, dict) and isinstance(r.get("id"), str)}
    receipts = newest_receipts()

    def _thread_of(r: dict, _depth: int = 0) -> str:
        # #1951 / #1956 (2026-12-08): resolve a row's conversation across all branches from its own
        # `thread`, an inbound row's receipt (`receipts.jsonl`), or (for an unstamped `--to` reply)
        # the conversation of the message(s) named in `re`
        if t := row_thread(r):
            return t
        if _inbound(r):
            got = receipts.get(r.get("id") or "")
            if isinstance(got, dict) and got.get("how") not in ("withdrawn", "expired") \
                    and isinstance(got.get("thread"), str):
                return got["thread"]
            return ""
        if _depth:
            return ""
        return next((t for i in (r.get("re") or ())
                     if (t := _thread_of(by_id.get(i) or inbound_at(i) or {}, 1))), "")

    ta = _thread_of(rows[at])
    if ta in boxes and not sandbox_may(boxes[ta], None if caller == "user" else caller, delegate, flag):
        return None
    if ta in boxes:
        ours = lambda r: row_thread(r) == ta and _thread_of(r) == ta
    else:
        # #1937 / #1951 / #1956: keep only rows in the same non-sandboxed conversation as `after`
        # (including `""` when `after` is unthreaded and unclaimed, keeping plain `#chat` identical)
        # or explicitly answering `after` via `re`, excluding other conversations' replies
        ours = lambda r: row_thread(r) not in boxes and _thread_of(r) not in boxes \
            and (_thread_of(r) == ta or after in (r.get("re") or ()))
    replies = [r for r in rows[at + 1:] if isinstance(r, dict) and addressed(r, caller) and ours(r)]
    replies = replies if not replies or threads_shown() else [unstamped(r) for r in replies]  # #1702
    if not replies and _inbound(rows[at]) and _expired(rows[at], store.now()) and expired(after):
        # never passed on: a wait on it held to its timeout, again and again, and the agent's
        # client waited out its whole deadline for an answer that could not come (#1138)
        return {"replies": [], "done": False, "expired": True}
    # done since the last row the caller now has: its newest reply's turn, else the message's. A
    # reply that says this message waits for a terminal (`handed`: wb attach --stop's, #1771)
    # answers it nothing: its wait goes on to that terminal's turn, never done by the stop's end
    mine = [r for r in replies if after not in (r.get("handed") or ())]
    if any(r.get("kind") == "error" and after in (r.get("re") or ()) for r in mine):
        # its turn failed on the host (2026-12-05): nothing more comes of that turn, so the wait ends
        # on the error row, retried by the host itself or not
        return {"replies": replies, "done": True}
    turns = _turns()
    if _inbound(rows[at]):
        # #1950 / #1951 (2026-12-08, subsuming #1802 across live and headless threads): judge
        # `done` for an awaited request only by a turn that took it or wrote the newest reply
        # naming it in `re`, never by an earlier or another conversation's reply or turn end
        named = [r for r in mine if after in (r.get("re") or ())]
        done = turn_done(named[-1], turns) if named else turn_done(rows[at], turns)
    else:
        done = turn_done((mine or rows[at:at + 1])[-1], turns)
    return {"replies": replies, "done": done}


def turn_done(me: dict, turns: list[dict]) -> bool:
    """Whether a turn has ended since row ``me``: for a message to the driver, a turn that took
    it; for a reply, a turn of the session that wrote it (`turn_by`; an older or another session's
    row has none: any), never another session's turn ending meanwhile (#1303)."""
    by = me.get("turn_by")
    return (any(me["id"] in (t.get("ids") or []) for t in turns) if _inbound(me)
            else any(t.get("ended", 0) >= me.get("ts", 0) and (not by or t.get("by") == by) for t in turns))


def _wait_thread_state(after: str) -> dict:
    """GET /api/wait's `thread_state` (#1748): for a message to a conversation wb opened for an
    agent, its state as GET /api/thread/state says it; {} for any other (before #1748's answer)."""
    m = inbound_at(after)
    t = thread_record(m.get("thread")) if isinstance(m, dict) else None
    return {"thread_state": thread_state(t)} if t and t.get("dispatch") else {}


# ---- an agent's view (#1042): its own conversation, nothing of the user's ----
# Round one let an agent token read the whole state and stream: the user's own messages, Claude's
# replies to the user, the settings. An agent reads only its own messages and Claude's rows whose
# `to` names it (`in_view`), the listener, the upload limits and the clock; files only of its own
# uploads (`by`) or attached to rows in its view; never a screenshot, a shortlist's take or image, a task's sheet
# or a push's summary (outside AGENT_MAY, 403).


def in_view(row: dict, agent: str) -> bool:
    """Whether ``row`` is in ``agent``'s view: its own message, or Claude's to it."""
    return isinstance(row, dict) and ((row.get("role") == "agent" and row.get("from") == agent)
                                      or addressed(row, agent))


def agent_snapshot(agent: str, drv: dict | None = None) -> dict:
    """What GET /api/state (and the stream) carries for an agent's token; ``drv`` as listener_view's.
    Never a row of a sandboxed conversation (2026-12-07): none is ever addressed to an agent, and
    the filter says so anyway."""
    boxes = sandbox_ids()
    return {"api": API_VERSION, "messages": thread(keep=lambda r: in_view(r, agent) and row_thread(r) not in boxes),
            "listener": listener_view(listener(), drv),
            "uploads": upload_limits(), "expire": MESSAGE_EXPIRE, "now": store.now()}


def agent_may_read(uid: str, agent: str) -> bool:
    """Whether ``agent`` may read upload ``uid``: one it uploaded, or one attached to a row in its view."""
    m = upload_meta(uid)
    if not m:
        return False
    if m.get("by") == agent:
        return True
    boxes = sandbox_ids()  # never one on a sandboxed conversation's row (2026-12-07): none is in its view anyway
    return any(in_view(r, agent) and row_thread(r) not in boxes
               and any(isinstance(f, dict) and f.get("id") == uid for f in r.get("files") or [])
               for r in store.read_jsonl_tail(chat_dir() / "messages.jsonl", THREAD_BYTES))


def _push_key_or_none() -> str | None:
    """push_key, or None when the key can't be had (a full disk, a broken file): a broken push key
    took every snapshot with it, so the whole chat said "Can't reach the computer" (#924)."""
    try:
        return push_key()
    except (OSError, ValueError, RuntimeError) as err:
        if str(err) not in _no_key:  # said once in serve.log, not at every request
            _no_key.add(str(err))
            print(f"wb chat: no push key ({err}): notifications are off", file=sys.stderr, flush=True)
            console.say(SRC, "no push key: notifications are off", why=console.err(err))
        return None


_no_key: set[str] = set()


def snapshot(drv: dict | None = None, delegate: str | None = None, flag: bool = False) -> dict:
    """The state for the user's page and a delegate; ``drv`` as listener_view's. A sandboxed
    conversation (sandboxed) and its rows only for a caller sandbox_may lets see it, ``delegate``
    None for the user's own token or page, ``flag`` the request's `profiles=1` (2026-12-07): a
    client from before profiles is shown none, and the threads read as if it were not there."""
    roster = threads()
    hidden = sandbox_hidden(roster, None, delegate, flag)
    roster = [t for t in roster if t["thread"] not in hidden]  # before the stamps: an unstamped row can't be told
    # the threads' stamps and list, only with two that can take a message (#1702, #1703), or a
    # headless one (#1713); and always while a sandboxed conversation's rows are in it (2026-12-07,
    # lane D's finding): the page tells one only by the `thread` stamp and the `threads` list, so a
    # sandboxed conversation no longer live, alone on the roster, went out unstamped and unlisted,
    # and its rows were drawn as an ordinary conversation's, with live links
    rows, lst = thread(stamps=True, keep=(lambda r: row_thread(r) not in hidden) if hidden else None), listener()
    boxes = sandbox_ids(roster)  # the ones this caller sees
    shown = _shown([t for t in roster if t["live"]]) or (bool(boxes) and any(row_thread(r) in boxes for r in rows))
    if not shown:
        rows = [unstamped(r) for r in rows]  # thread(stamps=False)'s rows, as before threads
    tasks = open_tasks(shown)
    return {"api": API_VERSION, "messages": rows, "listener": listener_view(lst, drv), "driver": driver_state(lst, rows),
            "push": {"key": _push_key_or_none(), "test": (store.read_json(chat_dir() / "push-test.json", None)
                                                 or {}).get("ts")},
            "spend": week_spend(), "uploads": upload_limits(), "build": build(), "expire": MESSAGE_EXPIRE,
            "tasks": tasks, "runs": open_runs(), "commands": flow_commands(), "dictate": dictate_ready(),
            "settings": settings_rev(), "theme": theme(),  # #1719: an open page follows a change
            **({"new_chat": True} if new_chat_on() else {}),  # #1713: the page draws New chat
            # the language setting, absent at auto (the default): an open page loads again in a new
            # one; a state with no translation chosen reads as before them (the threads' golden)
            **({"lang": now_lang} if (now_lang := lang()) != LANG_DEFAULT else {}),
            **({"threads": thread_list(roster, lst, rows, tasks)} if shown else {}),
            **({"asks": asks} if (asks := asks_view()) is not None else {}),  # #1708: only while on
            "now": store.now()}


def open_tasks(stamps: bool | None = None) -> list[dict]:
    """The open tasks for the page's strip over the thread (#1016): while away, the chat is all
    the user sees, and it named no model (robustness minor 8). From task.json and status.json:
    `{name, phase, model, label, via, provider_name, updated_at, repo?, thread?}` (`updated_at`, its status's last
    write: the page's mark to fetch an open task's Log again, #1559); a bench replay is no one's task, and a parked one
    (`wb stop --all`) is left out as `wb status` leaves it: the quit's tasks filled the strip for
    good (#1097, 2026-11-23). ``stamps`` (default `threads_shown`): with `repo` (task.json's) and
    `thread` (its session's, store.thread_of; "" for none), #1702."""
    stamps = threads_shown() if stamps is None else stamps
    rows = store.thread_rows() if stamps else []
    out = []
    for t in store.all_tasks():
        sp, phase = t.spec, t.status.get("phase")
        if not sp.get("name") or sp.get("bench") or phase in store.CLOSED or store.parked(t.status):
            continue
        out.append({"name": t.name, "phase": phase or "queued", "model": sp.get("model") or "",
                    "label": model_label(sp), "via": sp.get("via") or "gpu",
                    "provider_name": sp.get("provider_name") or "", "updated_at": t.status.get("updated_at"),
                    **({"repo": str(sp.get("repo") or ""), "thread": store.thread_of(sp.get("session"), rows)}
                       if stamps else {})})
    return out


def model_label(sp: dict) -> str:
    """The web app's one name for a task's model (#1339, 2026-11-26): a GPU model's label, the
    one Stats and wb top give it (task.json `model_label`), an API model's catalog name
    (models.catalog_title, hosted.json as it is); "" when there is none, and the page shows the
    id. The raw ids were most of what pushed the phone's strip to three lines. wb's own lines
    keep `model_label`'s id-first form: Claude reads those."""
    if (sp.get("via") or "gpu") == "api":
        from . import models
        return models.catalog_title(str(sp.get("model") or ""))
    return str(sp.get("model_label") or "")


RUN_FIELDS = ("run", "flow", "phase", "why", "stages", "spent_usd", "budget_usd", "budget_min", "gpu_min")


_COMMANDS: dict = {"at": -1e9, "rows": []}
COMMANDS_S = 30  # the flows' commands, read again after this: each read validates every flow


def flow_commands() -> list[dict]:
    """The flows with a slash command, for the composer's `/word` (#1463 P5): `[{command, flow,
    description, hint}]`, as both hosts register them (runs.flow_rows: the user's and the shipped,
    each valid). The page sends `/<command> <args>` as typed; the driver takes it as that command
    (SKILL.md). Read at most every COMMANDS_S."""
    from . import runs
    now = time.monotonic()
    if now - _COMMANDS["at"] >= COMMANDS_S:
        try:
            rows = runs.flow_rows()
        except (OSError, ValueError, RuntimeError):
            rows = []
        out, seen = [], set()
        for r in rows:
            c = r.get("command")
            if c and c not in seen:
                seen.add(c)
                names = list(r.get("params") or {})
                out.append({"command": c, "flow": r["name"], "description": r.get("description") or "",
                            "hint": f"<{names[0]}>" if len(names) == 1 else " ".join(f"{n}=…" for n in names)})
        _COMMANDS.update(at=now, rows=out)
    return list(_COMMANDS["rows"])


def open_runs() -> list[dict]:
    """The runs not closed, for the page's runs strip (#1278's S12): runs.snapshot's rows, by their
    start, without where each ran (`session`, `cwd`) or whether its driver lives (a `ps` each on
    macOS, on every change the state is built for): `{run, flow, phase, why, stages: {id: {done,
    running, null, filtered, not_run}}, spent_usd, budget_usd, budget_min, gpu_min}`. From the run
    files alone, as wb top's tick reads them."""
    from . import runs
    try:
        return [{k: r.get(k) for k in RUN_FIELDS} for r in runs.snapshot(live=False)]
    except (OSError, ValueError):
        return []


# ---- the task sheet (#1201): what `wb status`, `wb report`, `wb diff` and `wb log` show of an
# open task, read in-process for GET /api/task as the user taps the strip. Away, the strip's one
# line was all the user saw of the work, and "is it on track?" cost a message to Claude. Never
# `wb watch --json`, which can start OpenCode; read only, the lookups shared with cli.py
# (gitops.diff_base, store.Task.report, verify.report_lines, transcript.log_body) so the two
# can't drift. Everything here is agent-written text, which the page draws as text alone: it
# holds the user's token, which changes their Settings.
TASK_PARTS = ("summary", "diff", "log")
TASK_REPORT_CHARS = 64 * 1024   # the newest round's summary.md, cut past this
TASK_DIFF_CHARS = 256 * 1024    # a whole diff past this is `cut` (the page offers its files one by one)
TASK_LOG_ROWS = 50              # the log's rows by default (`n`), at most TASK_LOG_MAX
TASK_LOG_MAX = 200
TASK_LOG_BYTES = 1 << 20        # the events.jsonl tail read for them


def open_task(name) -> store.Task | None:
    """The open task ``name``, as the strip lists it (open_tasks: no bench replay, none parked), else None."""
    if not isinstance(name, str) or not store.NAME_RE.match(name):
        return None
    return store.Task(name) if any(t["name"] == name for t in open_tasks()) else None


def _cut_lines(text: str, most: int) -> tuple[str, int]:
    """``text`` with each line past ``most`` characters cut to it (ending `…`), and how many were."""
    n, out = 0, []
    for line in text.split("\n"):
        if len(line) > most:
            n, line = n + 1, line[:most - 1] + "…"
        out.append(line)
    return "\n".join(out), n


def in_tree(t: store.Task, text: str) -> str:
    """``text`` with the task's worktree written away: `read src/f0.py`, not the 70 characters of
    `~/.local/state/workbench/tasks/<t>/worktree/` before it, which wrapped each Log row to two
    lines on a phone and named a path the phone can't open (#1339, 2026-11-26); the worktree
    itself is `.`. Both spellings, as given and resolved: an agent's tools see either."""
    roots = {str(t.worktree)}
    try:
        roots.add(os.path.realpath(t.worktree))
    except (OSError, ValueError):
        pass
    for root in sorted(roots, key=len, reverse=True):
        text = re.sub(re.escape(root) + r"(?:/|(?![\w.-]))", lambda m: "" if m.group(0).endswith("/") else ".", text)
    return text


LEAD_CAUSE_CHARS = 160  # the cause in the task sheet's "what happened" line, cut past this


def report_lead(t: store.Task, report: str, has_report: bool) -> dict:
    """What the task sheet leads with (#1339, 2026-11-26), read from the report runner.summary_text
    writes: the agent's summary (`agent_summary`), the files it changed (`changed`, the status
    lines' paths, then the ignored files --include commits, runner.ignored_to_commit, as task_diff
    lists them, never the run caches' note; None with no report) and the tests' line (`tests`, `tests: PASS (…)`), and for a
    failed or stuck task one plain line of what happened (`happened`: `The agent stopped before
    writing anything (OpenCode exited).`; with no report, `The task stopped before the agent ran (…).`
    only for a stop before the agent with a clean worktree). The sheet showed only `opencode exited 1 (see
    <path>/runner.log)`, a path the phone can't open, with Reply below the fold. Never
    runner.log's tail: OpenCode's raw stderr, which Claude reads when asked."""
    from . import gitops, runner
    lines = report.split("\n")
    out: dict = {"happened": "", "agent_summary": None, "changed": None, "tests": ""}
    if has_report:
        if "agent's summary:" in lines:
            at = len(lines) - 1 - lines[::-1].index("agent's summary:")
            end = lines.index("files changed:", at) if "files changed:" in lines[at:] else len(lines)
            out["agent_summary"] = "\n".join(lines[at + 1:end]).strip()
            files = []
            for line in lines[end + 1:]:
                if (not line or line.startswith(("NOTE:", "not in the spec:", gitops.RUN_CACHES_NOTE))
                        or re.match(r"\d+ files? changed", line.strip())):
                    break
                if line != "(none)":
                    files.append(line[3:] if re.match(r"^[ MADRCU?!]{2} ", line) else line)
            # the ignored files the commit takes count: git status leaves them out, and the
            # sheet of a failed task whose agent wrote only lib/ said "before writing anything"
            # and "No files changed." beside the Diff tab listing them, then offered "Discard
            # it" (#1591, 2026-11-27; the Diff tab's own fix was #1548)
            out["changed"] = files + [p for p in runner.ignored_to_commit(t) if p not in files]
        out["tests"] = next((x for x in lines if re.match(r"tests: (PASS|FAIL)\b", x)), "")
    phase = t.status.get("phase")
    if phase in ("failed", "stuck"):
        stopped = next((x.removeprefix("STOPPED: ") for x in lines if x.startswith("STOPPED: ")), "")
        cause = stopped or ("OpenCode exited" if any(x.startswith("opencode exited ") for x in lines)
                            else str(t.status.get("last") or ""))
        cause = cause.strip().rstrip(".")
        cause = cause if len(cause) <= LEAD_CAUSE_CHARS else cause[:LEAD_CAUSE_CHARS - 1] + "…"
        why = f" ({cause})" if cause else ""
        if not has_report:
            # No report for this round is not "the agent never ran": a runner reaped mid-round
            # (cli.reap's restart or dead runner) or a round failing after an earlier one's work
            # leaves none either, and the sheet's 'Discard it' then threw away the agent's
            # edits on the word of the phone (#1339's review, 2026-11-26). Only the machine's
            # own stops before the agent (status infra setup, repo, model, which each runner
            # start clears) with a clean worktree say it never ran.
            try:  # an ignored file the commit takes is an edit too (#1591); a run's caches aren't (#1599)
                edits = bool(gitops.changed(t.worktree, runner.run_caches(t)) or runner.ignored_to_commit(t))
            except (OSError, gitops.GitError):
                edits = False
            if edits:
                out["happened"] = f"The task stopped partway{why}: what the agent changed so far is in the worktree."
            elif t.status.get("infra") in ("setup", "repo", "model"):
                out["happened"] = f"The task stopped before the agent ran{why}."
            else:
                out["happened"] = f"The task stopped{why}."
        else:
            did = "partway: what it changed so far is in the worktree" if out["changed"] else "before writing anything"
            out["happened"] = f"The agent {'was stopped' if phase == 'stuck' else 'stopped'} {did}{why}."
    return out


def task_summary(t: store.Task) -> dict:
    """`wb status <t>`'s row and `wb report <t>`'s text: phase, round, step, last, when it began
    and last changed (the page counts age and idle from `now`), its model, the newest round's
    report (cut at TASK_REPORT_CHARS) and the regression check's lines, the worktree's paths
    relative to it (in_tree), and what the sheet leads with (report_lead)."""
    from . import gitops, transcript, verify
    st, sp = t.status, t.spec
    n = st.get("round", 1)
    report = in_tree(t, transcript.plain(t.report(n)))
    lead = report_lead(t, report, (t.round_dir(n) / "summary.md").is_file())
    try:
        checks = [in_tree(t, transcript.plain(x)) for x in verify.report_lines(t)]
    except (OSError, ValueError, KeyError, gitops.GitError):
        checks = []
    return {"phase": st.get("phase") or "queued", "round": n, "step": st.get("steps", 1),
            "last": in_tree(t, transcript.plain(str(st.get("last") or ""))), "created_at": sp.get("created_at"),
            "updated_at": st.get("updated_at"), "model": sp.get("model") or "", "label": model_label(sp),
            "via": sp.get("via") or "gpu",
            "provider_name": sp.get("provider_name") or "", "report": report[:TASK_REPORT_CHARS],
            "report_cut": len(report) > TASK_REPORT_CHARS, "verify": checks, **lead,
            # whose conversation and repository, only while the chat has two (#1702)
            **({"repo": str(sp.get("repo") or ""), "thread": store.thread_of(sp.get("session"))}
               if threads_shown() else {})}


def task_diff(t: store.Task, full: bool = False, path: str | None = None) -> dict | None:
    """`wb diff <t> --stat`, against the same base (gitops.diff_base: HEAD after `wb next`), and
    its files (`numstat`); ``full``, the diff instead of the stat (of ``path`` alone, one of the files), each
    line cut at transcript.JSON_LINE_CHARS (`lines_cut`), or null with `cut` past
    TASK_DIFF_CHARS. None for a ``path`` that isn't in it. The ignored files --include commits
    are in it too (runner.ignored_to_commit), as in wb diff: without them the phone showed a
    change importing a lib/util.py it never listed, under an ignored lib/ (#1548, 2026-11-26). The run caches
    accept leaves out (runner.run_caches) aren't, as in wb diff (#1599)."""
    from . import gitops, runner, transcript
    base = gitops.diff_base(t)
    out = {"base": base if base == "HEAD" else base[:12], "stat": "", "files": []}
    if not t.worktree.is_dir():
        return {**out, "note": "no worktree yet" if t.status.get("phase") in store.ACTIVE else "its worktree is gone"}
    # the run caches accept leaves out, out of it too, as wb diff leaves them out: the sheet listed
    # a test run's .pyc as the agent's change (#1599, 2026-11-27)
    force, skip = runner.ignored_to_commit(t), runner.run_caches(t)
    try:
        for line in (gitops.diff(t.worktree, base, numstat=True, force=force, skip=skip) or "").splitlines():
            added, deleted, name = (line.split("\t", 2) + ["", ""])[:3]
            out["files"].append({"path": name, "added": int(added) if added.isdigit() else None,
                                 "deleted": int(deleted) if deleted.isdigit() else None})
        if path is not None and not any(f["path"] == path and " => " not in path for f in out["files"]):
            return None
        paths = [":(literal)" + path] if path is not None else ()
        if not full:  # the stat first; the diff when asked for
            out["stat"] = gitops.diff(t.worktree, base, stat=True, paths=paths, force=force, skip=skip) or ""
        else:
            text = gitops.diff(t.worktree, base, paths=paths, limit=TASK_DIFF_CHARS, force=force, skip=skip)
            if text is None:
                out.update(diff=None, cut=True)
            else:
                text, n = _cut_lines(transcript.plain(text),
                                     transcript.JSON_LINE_CHARS)
                out.update(diff=text, cut=False, lines_cut=n)
    except (gitops.GitError, OSError) as e:
        return {**out, "note": str(e)[:500]}
    return out


def task_log(t: store.Task, n: int = TASK_LOG_ROWS) -> dict:
    """`wb log <t> -v -n <n>`: its last ``n`` rows (from the last TASK_LOG_BYTES of events.jsonl),
    each `{ts, round, kind, text}` with wb log's words (transcript.log_body), the worktree's paths
    relative to it (in_tree), cut at transcript.JSON_LINE_CHARS, `ok` for a tool call; `more` when
    older ones were left out."""
    from . import transcript
    rows = [r for r in store.read_jsonl_tail(t.dir / "events.jsonl", TASK_LOG_BYTES)
            if isinstance(r, dict) and r.get("kind") in transcript.LOG_KINDS]
    out = []
    for r in rows[-n:]:
        text = in_tree(t, transcript.plain(transcript.log_body(r, verbose=True) or ""))
        cut = text if len(text) <= transcript.JSON_LINE_CHARS else text[:transcript.JSON_LINE_CHARS - 1] + "…"
        out.append({"ts": r.get("ts"), "round": r.get("round"), "kind": r.get("kind"), "text": cut,
                    **({"ok": bool(r.get("ok"))} if r.get("kind") == "tool" else {})})
    return {"rows": out, "more": len(rows) > n}


LATEST_BYTES = 1 << 20  # the messages' tail `latest` reads for Claude's last word
# the messages that are news for the user: Claude's, and a notice that a dialog waits in the
# terminal (`notice`, #959)
NEWS = ("claude", "notice")
SANDBOX_PUSH = "a reply from sandbox: {profile}"  # the emacs-os-commander's fixed line, word for word (4.3)
SANDBOX_LATEST = ("id", "ts", "from", "to", "thread", "driver", "auto")  # what latest() keeps of such a row


def latest(agent: str | None = None, delegate: str | None = None) -> dict:
    """What a push shows, for the service worker (GET /api/latest): Claude's last message, or a
    notice still open, in the snapshot's shape. It fetched the whole /api/state, up to a
    megabyte, within the time iOS gives a push handler (#755). With the `listener` (its
    `driver`), which names a push whose row says no driver (#1319). A sandboxed conversation's
    row (its fixed line) only to a caller that reaches it, ``agent`` and ``delegate`` the
    request's tokens (sandbox_may, with or without `profiles=1`: the line holds no text, and the
    service worker asks without it); for any other caller such a row is no news (the reach review,
    2026-12-07: any delegate learned the id, profile and time of another's sandboxed reply)."""
    rows = store.read_jsonl_tail(chat_dir() / "messages.jsonl", LATEST_BYTES)
    # a notice whose dialog settled in the terminal is no news (#959)
    answered = {r.get("id") for r in store.read_jsonl_tail(chat_dir() / "receipts.jsonl", LATEST_BYTES)
                if r.get("how") == "answered"}
    shown = threads_shown()
    # a muted conversation's news is no push's (#1703), only while the page lists conversations
    quiet = muted_threads() if shown else set()
    boxes = sandbox_ids()
    hidden = {tid for tid, t in boxes.items() if not sandbox_may(t, agent, delegate)}
    news_rows = (r for r in reversed(rows) if r.get("from") in NEWS and _for_user(r) and r.get("id") not in answered
                 and r.get("thread") not in quiet and row_thread(r) not in hidden)
    if shown:
        # the newest row no page showed: a page open on one conversation reports only that one's
        # rows seen, so the newest row may be another's already read while the push is for one not
        # (the review, #1703, 2026-12-03); with one conversation the page shows every row, as before
        news_rows = list(news_rows)
        done = _seen()
        last = next((r for r in news_rows if r.get("id") not in done), news_rows[0] if news_rows else None)
    else:
        last = next(news_rows, None)
    if last and (profile := sandboxed(boxes.get(row_thread(last)))):
        # a push of a sandboxed reply is a fixed line, never the reply (the plan's 4.1, the
        # commander's own words, 2026-12-07): the service worker shows this route's text, and a
        # delegate may read it too; nothing else of the row that could carry the agent's words
        last = {**{k: last[k] for k in SANDBOX_LATEST if k in last}, "text": SANDBOX_PUSH.format(profile=profile)}
    last = last if not last or shown else unstamped(last)  # #1702
    return {"now": store.now(), "messages": [last] if last else [], "listener": listener_view(listener()),
            "push": {"test": (store.read_json(chat_dir() / "push-test.json", None) or {}).get("ts")}}


LISTS = ("messages",)  # what a patch sends row by row; the rest, small, it sends whole


def patch(sent: dict, snap: dict) -> dict | None:
    """What a stream sends after its first state (#755): the rows of `messages` new or changed
    since the state ``sent`` records (updated in place) as `{put, drop}` (the ids gone), and
    every other field whole (a kilobyte: the listener's busy, the push key...), or
    None when nothing but `now` changed. The whole state went out on every receipt and every busy
    flip, five times an exchange: 4.6 MB per open device with a long thread and plan mode. The
    small fields go whole so a page that took an older state from a POST's reply can't keep it:
    a busy flipped back would never be sent again."""
    out = {}
    for key in LISTS:
        rows = {r.get("id"): json.dumps(r, sort_keys=True) for r in snap.get(key) or []}
        old = sent.get(key) or {}
        put = [r for r in snap.get(key) or [] if old.get(r.get("id")) != rows[r.get("id")]]
        drop = [i for i in old if i not in rows]
        if put or drop:
            out[key] = {"put": put, "drop": drop}
        sent[key] = rows
    small = {k: v for k, v in snap.items() if k not in LISTS and k != "now"}
    # a field the state no longer has (`asks` once the web's answers go off, `threads` down to one
    # conversation) goes as null: left out of a patch it read as unchanged (the Emacs commander's
    # question, 2026-12-05)
    gone = {k: None for k in json.loads(sent.get("small") or "{}") if k not in small}
    body = json.dumps(small, sort_keys=True)
    if not out and body == sent.get("small"):
        return None
    sent["small"] = body
    return {**small, **gone, **out, "now": snap.get("now")}


def week_spend() -> dict:
    """Stats' Spend card: `wb spend` for the last 7 days (#1618: what was spent, never what was
    saved against an estimate). `claude`, Claude's tokens on every task, GPU and API; `opencode`,
    the tasks an OpenCode session drove, whose driver's tokens aren't measured (the card says so,
    never "no Claude tokens": 2026-12-02); `wh` and `cost` the GPU's; `api`, the API tasks, whose
    dollars History's This week says (#1339)."""
    since = store.now() - savings.PERIODS["week"]
    t, a = savings.totals(store.results(), since=since), _week_api(since)
    return {**t, "claude": t["claude"] + a["claude"], "tasks": t["tasks"] + a["tasks"],
            "opencode": t["opencode"] + a["opencode"], "api": a}


def _week_api(since: float) -> dict:
    """The week's API tasks (#1022): savings.api_totals, each provider's name as OpenCode gives
    it in `names`."""
    a = savings.api_totals(store.results(trials=True), since)
    return {**a, "names": savings.provider_labels(a["by_provider"])}


# ---- notifications: web push with no payload (webpush.py) ----
# The page reports what it showed while visible (/api/seen); news no page showed within
# PUSH_DELAY gets one push to every subscribed device, whose service worker then fetches `/api/latest`
# and shows Claude's latest message (or a notice that it waits in the terminal). seen.jsonl: {id, ts, by: page|push,
# endpoint (push: the device that took it)}.

_keys: dict[str, str] = {}


def push_key() -> str:
    """This machine's VAPID public key (the applicationServerKey)."""
    path = str(token_path())
    if path not in _keys:
        _keys[path] = webpush.public_key(webpush.private_key(token_path()))
    return _keys[path]


_seen_read: dict = {"key": None, "at": 0, "all": set(), "per": {}}  # what's been read of seen.jsonl
_seen_lock = threading.Lock()  # the pusher and the page's requests read it from their own threads


def _seen_update(p: Path, c: dict) -> dict:
    """seen.jsonl read on from where the last call stopped (it is only appended to; another file
    or a shorter one is read afresh), under _seen_lock: every push tick reread the whole file,
    94 ms at 60,000 rows with nobody subscribed (#456)."""
    try:
        st = p.stat()
    except FileNotFoundError:
        c.update(key=None, at=0, all=set(), per={})
        return c
    key = (str(p), st.st_dev, st.st_ino)
    if c["key"] != key or st.st_size < c["at"]:
        c.update(key=key, at=0, all=set(), per={})
    if st.st_size > c["at"]:
        with open(p, "rb") as f:
            f.seek(c["at"])
            data = f.read()
        end = data.rfind(b"\n") + 1  # a row still being written waits for its newline
        for r in store._rows(data[:end]):
            if not isinstance(r, dict):
                continue
            if r.get("endpoint"):
                c["per"].setdefault(r.get("id"), set()).add(r["endpoint"])
            else:
                c["all"].add(r.get("id"))
        c["at"] += end
    return c


# _seen and _pushed hand out the cache itself, not a copy (copying 60,000 ids a tick is what #456
# removed): callers only look things up in it, which is safe while another thread adds.
def _seen() -> set:
    """Ids no push is owed for: shown on a page (or pushed before pushes were counted per device)."""
    with _seen_lock:
        return _seen_update(chat_dir() / "seen.jsonl", _seen_read)["all"]


def _pushed() -> dict[str, set]:
    """Each id's devices (endpoints) that took its push, or whose page showed it (#537)."""
    with _seen_lock:
        return _seen_update(chat_dir() / "seen.jsonl", _seen_read)["per"]


def _transient(status: int) -> bool:
    """A push that may go through if tried again: not reached, rate-limited, the service's fault.
    A certificate this machine can't check (webpush.CERT) is for good: retried every 30 s for 15
    minutes, it was then dropped without a word (#539)."""
    return status == 0 or status == 429 or status >= 500


def _result(got) -> tuple[int, str]:
    """A send's (status, reason) from push_all, or a bare status (a test's sender)."""
    return (got, "") if isinstance(got, int) else (int(got[0]), str(got[1] or ""))


def push_hint(results: dict) -> str:
    """What the page tells the user when a test push failed: `cert` (this machine can't check the
    service's certificate), `clock` (a 403: VAPID's expiry, read against a skewed clock),
    `unreached`, `refused`, or "" when one went through."""
    got = [_result(v)[0] for v in results.values()]
    if not got or any(200 <= c < 300 for c in got):
        return ""
    return ("cert" if webpush.CERT in got else "clock" if 403 in got
            else "unreached" if all(_transient(c) for c in got) else "refused")


def mark_seen(ids, by: str, endpoint: str | None = None) -> None:
    """No push owed for these ids: to any device, or, with ``endpoint``, to that one only (a page
    on screen but not in use speaks for its own device: a desktop tab left open silenced the
    phone, #537)."""
    done, mine = _seen(), _pushed()
    for i in dict.fromkeys(ids):
        if i not in done and not (endpoint and endpoint in mine.get(i, ())):
            store.append_jsonl(chat_dir() / "seen.jsonl", {"id": i, "ts": store.now(), "by": by,
                                                          **({"endpoint": endpoint} if endpoint else {})})


def news(now: float | None = None) -> list[str]:
    """Ids of Claude's messages and open notices old enough to push and recent enough to matter,
    not yet shown or pushed. A notice only while the user is away (away.json's `at` set: they last
    used the chat and haven't typed or answered in the terminal since): at the terminal its page
    line is enough, and the phone buzzed for every dialog left half a minute (#1720, 2026-12-03)."""
    now = now or store.now()
    done = _seen()
    # a row carries `thread` only while the page lists conversations (thread's stamps), and only
    # then can one be muted (#1703): with one, every push goes as before
    rows = thread()
    quiet = muted_threads() if any("thread" in m for m in rows) else set()
    gone = bool(away_at()) and is_on()
    items = [(m["id"], m["ts"]) for m in rows
             if m.get("from") in NEWS and _for_user(m) and m.get("thread") not in quiet
             and (gone or m.get("from") != "notice")]
    return [i for i, ts in items if now - PUSH_WINDOW < ts <= now - PUSH_DELAY and i not in done]


class Pusher:
    """Sends the pushes: woken by the hub, and every PUSH_DELAY/2 so news ripens on time. Each
    device is counted on its own: every due push was marked sent whatever the services said, so a
    phone whose service was down for seconds missed a permission prompt's card (the 2026-11-18 audit,
    #86). One that failed for now is tried again after PUSH_RETRY, within PUSH_WINDOW."""

    def __init__(self, hub: "Hub", send=None):
        self.hub = hub
        self.send = send or (lambda eps: webpush.push_all(webpush.private_key(token_path()), eps))
        self.retry_at: dict[str, float] = {}  # endpoint: when a failed one may be tried again
        self.said: set[str] = set()  # failure reasons already in serve.log

    def tick(self, now: float | None = None) -> list[str]:
        """The ids pushed now, to at least one device."""
        now = now or store.now()
        subs = [x["endpoint"] for x in webpush.subscriptions()]
        if not subs:  # before the news: nobody to tell, nothing to read (#456)
            return []
        due = news(now)
        if not due:
            return []
        pushed = _pushed()
        due = [i for i in due if any(e not in pushed.get(i, ()) for e in subs)]  # owed to a device
        owed = [e for e in subs if self.retry_at.get(e, 0) <= now
                and any(e not in pushed.get(i, ()) for i in due)]
        if not owed:
            return []
        got = self.send(owed) or {}
        took = False
        for e in owed:
            status, why = _result(got.get(e, 0))
            if not 200 <= status < 300:
                self._say(e, status, why)
            if _transient(status):
                self.retry_at[e] = now + PUSH_RETRY
                continue
            self.retry_at.pop(e, None)  # delivered, or refused for good (gone: unsubscribed)
            ok = 200 <= status < 300
            took |= ok
            for i in due:  # a refusal isn't tried again, and isn't written down as delivered (#539)
                if e not in pushed.get(i, ()):
                    store.append_jsonl(chat_dir() / "seen.jsonl", {"id": i, "ts": store.now(), "endpoint": e,
                                       **({"by": "push"} if ok else {"by": "refused", "status": status})})
        return due if took else []

    def _say(self, endpoint: str, status: int, why: str) -> None:
        """Each distinct failure once in serve.log: they were dropped, and the log stayed empty (#539)."""
        why = why or f"status {status}"
        if why not in self.said:
            self.said.add(why)
            print(f"web chat: a push to {urlsplit(endpoint).hostname} failed: {why}",
                  file=sys.stderr, flush=True)
            # the host alone: the rest of an endpoint is the device's own address. `why` is the
            # push service's word, or an exception's: text from outside
            console.say(SRC, "a push failed", host=urlsplit(endpoint).hostname, status=status or None,
                        why=console.foreign(why))

    def run(self) -> None:
        seen = -1
        while True:
            with self.hub.cond:
                self.hub.cond.wait_for(lambda: self.hub.version != seen, timeout=PUSH_DELAY / 2)
                seen = self.hub.version
            try:
                self.tick()
            except Exception as e:  # a push service down must not end the pushing
                # console.err, never repr: an exception from urllib quotes the URL it asked, here a
                # device's push endpoint (the secrets map, 2026-12-06)
                print(f"web chat: a push failed ({console.err(e)})", file=sys.stderr, flush=True)
                _failing("the push tick failed", e)  # the loop passes every PUSH_DELAY / 2: never a line each


def build() -> str:
    """The page's files as served now: a page that loaded other ones reloads itself, so an update
    never leaves a phone running the old page against the new server. Only the files served:
    src/ and its tsconfigs are the scripts' TypeScript, built into them (#1323), so an edit there
    alone changes no page."""
    files = [(f.name, f.stat().st_mtime_ns, f.stat().st_size) for f in sorted(STATIC.iterdir())
             if f.is_file() and f.suffix in TYPES]
    # and the catalogs the page is served with: a translation fixed reaches an open page too
    # (a language's own file only: anything else there is never served, and changes no page)
    files += [(str(f), f.stat().st_mtime_ns, f.stat().st_size) for d in i18n_dirs()
              for f in (d / f"{c}.json" for c in LANGS if c != "en") if f.is_file()]
    return format(zlib.crc32(repr(files).encode()), "x")  # not hash(): it differs per process


def built(page: bytes) -> bytes:
    """index.html as served with its build (build()) in `<meta name="wb-build">`: the page compares
    each state's with it, so page files that changed between its load and its first state reload it
    too; before, it took the first state's as its own (2026-12-04)."""
    return page.replace(b"</head>", f'<meta name="wb-build" content="{build()}">\n</head>'.encode(), 1)


# The kinds of dialog a notice may name (`wb chat notice --kind`), and the most of its `what` kept
KINDS = ("permission", "plan", "question", "elicitation")
ASK_TEXT = 2000


# ---- which device the user last used (#959) ----
# Away was where the user last typed: a web message made them away, typing in the terminal
# brought them back. The owner typed in the terminal, then picked up the phone with the chat open;
# a permission prompt came up in the terminal and never reached the phone (2026-11-21, #959).
# So using the page counts as using the phone: a page
# on screen and in use, on its Chat view, posts /api/active, and from another device than this
# one (a Host that isn't localhost, #1374) that marks the user away as a web message does
# (chat/away.json's `at`, which the mod reads), until they type in the terminal again or answer a
# dialog there (the mod's `back`). chat/page.json `{at}`: when a page was last in use, so a dialog
# at the terminal is announced only to a user who uses the chat: a page in use within
# PAGE_RECENT, or push on.
PAGE_RECENT = 86400
# The waiting line (#1350, from #1340's decision): no dialog is answered on the phone, only said
# to wait, on either driver (OpenCode's on their cards while Settings' Web app row is on: #1708, below). The words are the story's (`note.waiting`, #1355), the driver's name
# filled in: a notice row from OpenCode's session says `driver: {tool: "opencode"}` (#1319,
# store.caller_kind). A permission's row named the way out too, the driver run with permissions
# granted, on every prompt and every push (#1720, 2026-12-03: said once per device now, by the
# page's hint and the state's `grant`, which the page shows once)
WAITING = story.text("note.waiting", "claude-code")
DRIVER_NAMES = {"opencode": "OpenCode", "agy": "Antigravity"}


def active(desk: bool = False) -> float:
    """A chat page is in use now: recorded in page.json, and, with the chat on, in away.json, as
    a web message would be. Off, no session sends a dialog here, and turning it off cleared away:
    a page used meanwhile doesn't make the user away once it is turned on again. `desk`: the page
    is this machine's own (its Host is localhost, the modeline's link), so page.json alone."""
    now = store.now()
    store.write_json(chat_dir() / "page.json", {"at": now})
    if is_on() and not desk:
        store.write_json(chat_dir() / "away.json", {"at": now, "by": "page"})
    return now


def page_used() -> float:
    """When a chat page was last in use (seconds), 0 for never."""
    try:
        return float((store.read_json(chat_dir() / "page.json", None) or {}).get("at") or 0)
    except (TypeError, ValueError, AttributeError):
        return 0.0


def notice(tool: str, what: str, kind: str = "permission", driver: str = "", thread: str | None = None) -> dict | None:
    """Tell the phone that a dialog waits in the terminal (#959, #1350): a `notice` row in the
    thread, one line with no buttons (only the terminal can answer it), pushed as Claude's
    messages are, until notice_done clears it. Every kind, away or not. None, and nothing
    written, for a user who doesn't use the chat: no page in use within PAGE_RECENT and no device
    with push on. ``driver``: whose dialog (`opencode`, the row's `driver` {tool}, the shape a
    reply's has, #1366; none: Claude Code's, as ever)."""
    if kind not in KINDS:
        raise ValueError(kind)
    if not webpush.subscriptions() and store.now() - page_used() > PAGE_RECENT:
        return None
    line = story.text("note.waiting", story.driver_of(driver)) if driver in DRIVER_NAMES else WAITING
    return send(line, "notice",
                tool=tool[:200], kind=kind, what=what[:ASK_TEXT - 1] + "…" if len(what) > ASK_TEXT else what, thread=thread,
                **({"driver": {"tool": driver}} if driver in DRIVER_NAMES else {}))


def notice_done(msg_id: str, thread: str | None = None) -> bool:
    """The notice's dialog settled in the terminal (#959): no push is owed for it (one not yet due
    is never sent), and the thread leaves it out (a receipt `{id, ts, by: "terminal", how:
    "answered"}`): the waiting line clears (#1350). Unsettled, every prompt approved at the
    terminal in two seconds still buzzed the phone ten seconds later, saying it waited (the #959
    review). False for an id that is no notice in the thread."""
    if not any(r.get("id") == msg_id and r.get("from") == "notice"
               for r in store.read_jsonl_tail(chat_dir() / "messages.jsonl", LATEST_BYTES)):
        return False
    mark_seen([msg_id], "terminal")
    store.append_jsonl(chat_dir() / "receipts.jsonl",
                       {"id": msg_id, "ts": store.now(), "by": "terminal", "how": "answered", **stamp(thread)})
    return True


# ---- OpenCode's prompts answered from the web (#1708, 2026-12-03; the threads plan's Authority) ----
# On OpenCode 2.4 any client of its service may answer a permission ask or a form: the first answer
# wins and every TUI sees it settle (`permission.replied`; probe E5, #1701). So with Settings' Web app
# row on (chat.json `answers`, off by default: `wb server answers on`), the OpenCode plugin posts each
# permission ask and question form of a conversation it registered as a card here (`wb chat ask`),
# the page answers it (POST /api/ask: Allow once or Reject, a question's options), and the plugin
# hands that answer to OpenCode through its own reply path (`ctx.permission.reply`, a form's through
# `opencode api`), then settles the card with how it ended. wb never answers OpenCode itself and
# never holds its service password. `always` is withheld: it saves a rule for the project, which
# is the terminal's to make. An agent's token never sees or answers a card: an answer is the
# user's yes. A delegate's (#1724's Decision: the user's tier) sees and answers them as the user,
# its answer row stamped `via` its name.
# chat/asks.jsonl, appended through store.append_jsonl: `open` (the plugin's card), `answer` (the
# web's, first one wins under the file's lock), `settled` (how it ended: web, terminal, cancelled,
# refused, gone).
# Claude Code's permission prompts too (#1712, on probe E1: its terminal dialog races a waiting
# PermissionRequest hook, the first answer wins): the mod's hook posts the card as its session
# (`driver: "claude"` on the open row, so the page names Claude Code), waits for the web's answer
# (`wb chat ask --wait`, ask_wait) and hands it to Claude Code as its decision, then settles the
# card as web or terminal by how the call went. The web's answer row carries `sig`, an HMAC of its
# id and reply under the user's web app key (answer_sig), which no orchestrator reads (#1707): the
# hook takes an answer only with it, so a row a model's shell appended by hand answers nothing.
# Every reader folds only signed rows (_asks, #1776, 2026-12-04): the OpenCode plugin took an
# unsigned row from the file as the user's Allow once, and the page then 409'd the user's own
# answer; now such a row is no answer anywhere, the card stays open, and the plugin asks wb
# (`wb chat ask --answer-of`, ask_answered) rather than reading the row itself.
ASKS = "asks.jsonl"
ASK_KINDS = ("permission", "question")
ASK_REPLIES = ("once", "reject")  # never "always": it saves a project rule, the terminal's to make
# `unanswered`: a headless turn's ask nobody answered within permit.ASK_WAIT, refused (#1710)
ASK_HOW = ("web", "terminal", "cancelled", "refused", "gone", "unanswered")
ASK_SHOWN_FOR = 300       # a settled card stays on the page this long, saying how it ended (s)
ASK_OPEN_MAX = 86400      # an open card older than this is gone: its ask can't be waiting still
ASK_QUESTIONS_MAX = 8     # a question form's questions, and each one's options, as the page draws them
ASK_OPTIONS_MAX = 16
ASK_LABEL_MAX = 300
ASK_ANSWER_MAX = 2000     # one answer's text (a typed-in one too)
ASK_WAIT_S = 10           # one `wb chat ask --wait`: the mod's hook asks again, seeing its dialog settled between
ASK_DRIVERS = {"opencode": "OpenCode", "claude": "Claude Code", "agy": "Antigravity"}  # whose card, by the open row's `driver`
ALWAYS_WITHHELD = ("Always isn't offered from the web: it saves a rule for the project. "
                   "Allow once here, or answer it in the terminal")
# A permission whose text runs past ASK_TEXT (#1813, 2026-12-04): its card was cut there unmarked,
# so Allow once approved a command's tail the card never showed (a long benign prefix, then `; curl
# … | sh`). Now the card ends "…" and says `cut`, and the web may only Reject it: Allow once is the
# terminal's (a headless turn's has none, so Reject, or it is refused at `closes`). Callers hand
# ask_open the whole text, or at least ASK_SENT of it, so the cut is seen here.
ASK_SENT = 2 * ASK_TEXT
ASK_CUT = ("Too long to show here in full, so it can't be allowed from the web: "
           "answer it in the terminal, or Reject it")
ASK_CUT_HEADLESS = ("Too long to show here in full, so it can't be allowed from the web: "
                    "Reject it, or nobody answering refuses it")


def answers_on() -> bool:
    """Whether the web answers OpenCode's prompts and Claude Code's permissions (chat.json `answers`,
    off by default, #1708, #1712)."""
    conf = store.read_json(config_path(), {})
    return isinstance(conf, dict) and conf.get("answers") is True


def set_answers(on: bool) -> None:
    """chat.json `answers` (#1708), the file's other keys as they were (ConfigError as set_theme's)."""
    _set_conf("answers", bool(on), "set web answers")


def asks_path() -> Path:
    return chat_dir() / ASKS


def _ask_questions(raw) -> list[dict]:
    """A question form's questions as a card carries them: `[{header, question, multiple, custom,
    options: [{label, description?}]}]`, clipped (ASK_QUESTIONS_MAX, ASK_OPTIONS_MAX, ASK_LABEL_MAX).
    ValueError for none, or one that isn't an object."""
    if not isinstance(raw, list) or not raw or not all(isinstance(q, dict) for q in raw):
        raise ValueError("questions: a list of {header, question, multiple, options}")
    out = []
    for q in raw[:ASK_QUESTIONS_MAX]:
        opts = [o for o in q.get("options") or [] if isinstance(o, dict) and isinstance(o.get("label"), str)]
        out.append({"header": str(q.get("header") or "")[:ASK_LABEL_MAX],
                    "question": str(q.get("question") or "")[:ASK_TEXT],
                    "multiple": q.get("multiple") is True, "custom": q.get("custom") is not False,
                    "options": [{"label": o["label"][:ASK_LABEL_MAX],
                                 **({"description": str(o["description"])[:ASK_LABEL_MAX]}
                                    if o.get("description") else {})} for o in opts[:ASK_OPTIONS_MAX]]})
    return out


def ask_open(kind: str, tool: str, text: str, session: str, pid: int, questions=None,
             thread: str | None = None, driver: str = "opencode", headless: bool = False,
             closes: float | None = None) -> dict | None:
    """The OpenCode plugin's card for a prompt waiting in ``session``'s terminal (`wb chat ask`):
    the `open` row as written, or None with the web's answers off (nothing written). ``pid``: its
    server, whose end makes the card gone (a restarted service drops its asks with no event, E6).
    ``driver`` "claude": the mod's, a Claude Code permission (#1712), ``pid`` its Claude Code.
    ``headless``: a headless turn's ask (#1710, permit.py), no terminal behind it, refused unanswered
    at ``closes``; a Claude Code one may be a question (AskUserQuestion, E4). A ``text`` past
    ASK_TEXT is cut there, ending "…", and the row says `cut: true`: no Allow once from the web (#1813)."""
    if kind not in ASK_KINDS:
        raise ValueError(f"kind: one of {', '.join(ASK_KINDS)}")
    if driver not in ASK_DRIVERS or driver == "claude" and kind != "permission" and not headless:
        raise ValueError("a Claude Code card is a permission")
    if not answers_on():
        return None
    qs = _ask_questions(questions) if kind == "question" else None
    cut = len(text) > ASK_TEXT  # marked, and never Allow once from the web (#1813)
    row = {"kind": "open", "id": f"{int(time.time() * 1000)}-{secrets.token_hex(3)}", "ask": kind,
           "tool": tool[:200], "text": text[:ASK_TEXT - 1] + "…" if cut else text, **({"cut": True} if cut else {}),
           **({"questions": qs} if qs else {}),
           "session": session, "pid": pid, "start": _started(pid), "machine": store.machine(),
           **({"driver": driver} if driver != "opencode" else {}), **stamp(thread),
           **({"headless": True, "closes": closes} if headless else {}), "ts": store.now()}
    return store.append_jsonl(asks_path(), row)


def answer_sig(ask_id: str, reply: str, key: str | None = None) -> str:
    """The web's answer's mark (#1712): HMAC-SHA256 of the card's id and the reply under the user's
    web app key (``key``, else read), which only the server and the user hold."""
    return hmac.new((key or token()).encode(), f"{ask_id}\n{reply}".encode(), hashlib.sha256).hexdigest()


def _signed(r: dict, key: str) -> bool:
    """An `answer` row the server wrote (#1712, #1776): its `sig` is answer_sig of its id and reply
    under ``key`` (the user's web app key). A row a model's shell appended by hand is not."""
    reply, sig = r.get("reply"), r.get("sig")
    text = _signed_text(reply, r.get("answers") if reply == "answer" else None)  # #1710's answers too
    return reply in (*ASK_REPLIES, "answer") and isinstance(sig, str) \
        and hmac.compare_digest(sig, answer_sig(r["id"], text, key))


def _signed_text(reply: str, answers=None) -> str:
    """What an answer's `sig` covers: the reply, and a question's answers too (#1710: a headless
    turn hands them to Claude Code, so they are the user's as much as the reply)."""
    return reply if answers is None else f"{reply}\n{json.dumps(answers, separators=(',', ':'))}"


def ask_card(ask_id: str) -> dict | None:
    """Card ``ask_id`` as its rows fold (_asks: the `open` row, with `answer` and `settled` once
    there), else None."""
    return _asks(store.read_jsonl_tail(asks_path(), ASK_TAIL)).get(ask_id)


def ask_signed(ask_id: str) -> dict | None:
    """The web's answer to card ``ask_id`` when the server signed it: `{reply, answers?}`; None for
    none, or one without its mark. The card's as its rows fold (_asks: the first signed answer), so
    a row a model's shell appended first is no answer and never hides the user's (#1806), and every
    reader takes the same one as ask_wait."""
    a = (ask_card(ask_id) or {}).get("answer")
    return {k: a[k] for k in ("reply", "answers") if k in a} if a else None


def ask_wait(ask_id: str, timeout: float = ASK_WAIT_S) -> str:
    """The mod's hook, waiting on its card (`wb chat ask --wait=<id>`, #1712): the web's answer,
    `once` or `reject`, or `answer` for a headless turn's question (#1710: permit.verdict reads its
    answers, ask_signed), while the card isn't settled; `settled` once it is (or gone: its Claude
    Code ended); `off` with web answers off; `waiting` after ``timeout`` seconds with none of these.
    An answer row without the server's mark (answer_sig: not the user's) is no answer (_asks,
    #1776): the wait goes on. Woken by the chat directory's changes. KeyError: no such card."""
    deadline = time.monotonic() + timeout
    w = Watcher(chat_dir())  # before the first look, so an answer between the two isn't missed
    try:
        while True:
            rows = store.read_jsonl_tail(asks_path(), ASK_TAIL)
            c = _asks(rows).get(ask_id)
            if c is None:
                raise KeyError(ask_id)
            if "settled" in c or _ask_gone(c, store.now()):
                return "settled"
            # `answer` too (#1806, 2026-12-04): #1776 took only ASK_REPLIES here, so a question the
            # user answered on the page was `waiting` to its headless turn until the 12 h turn cap
            if "answer" in c and c["answer"].get("reply") in (*ASK_REPLIES, "answer"):
                return c["answer"]["reply"]
            if not answers_on():
                return "off"
            left = deadline - time.monotonic()
            if left <= 0:
                return "waiting"
            w.wait(min(left, 5))
    finally:
        w.close()


def _asks(rows: list[dict]) -> dict[str, dict]:
    """The cards as their rows fold, by id: the `open` row, with `answer` (the web's, the first
    the server signed: _signed, #1776) and `settled` ({how, reply?, ts}) once there."""
    cards: dict[str, dict] = {}
    key = None
    for r in rows:
        if not isinstance(r, dict) or not isinstance(r.get("id"), str):
            continue
        if r.get("kind") == "open":
            cards.setdefault(r["id"], dict(r))
        elif (c := cards.get(r["id"])) is not None and r.get("kind") == "answer":
            if "answer" not in c and _signed(r, key := key or token()):
                c["answer"] = {k: r[k] for k in ("reply", "answers", "via", "ts") if k in r}
        elif c is not None and r.get("kind") == "settled":
            c.setdefault("settled", {k: r[k] for k in ("how", "reply", "ts") if k in r})
    return cards


ASK_TAIL = 1 << 20  # the cards are read from the file's last MiB: a day's asks, many times over


def _ask_gone(c: dict, now: float) -> bool:
    """An open card whose ask can't be waiting any more: its server ended (on this machine, by pid
    and start), or it is older than ASK_OPEN_MAX."""
    if now - float(c.get("ts") or 0) > ASK_OPEN_MAX:
        return True
    return c.get("machine") == store.machine() and not _alive(c.get("pid"), c.get("start"))


def ask_answered(ask_id: str) -> dict | str:
    """The OpenCode plugin's look at its card (`wb chat ask --answer-of=<id>`, #1776): the web's
    answer the server signed, `{reply, answers?}`, while the card isn't settled; `settled` once it
    is (or gone); `none` while there is none (a row appended by hand is none). The plugin never
    reads the key the mark needs (#1707). KeyError: no such card."""
    c = _asks(store.read_jsonl_tail(asks_path(), ASK_TAIL)).get(ask_id)
    if c is None:
        raise KeyError(ask_id)
    if "settled" in c or _ask_gone(c, store.now()):
        return "settled"
    if "answer" not in c:
        return "none"
    return {k: c["answer"][k] for k in ("reply", "answers") if k in c["answer"]}


def _ask_late(c: dict, now: float) -> bool:
    """A headless turn's card (#1710) whose `closes` has passed: no answer is taken for it now."""
    closes = c.get("closes")
    return bool(c.get("headless")) and isinstance(closes, (int, float)) and not isinstance(closes, bool) \
        and now >= float(closes)


def ask_expire(ask_id: str) -> bool:
    """A headless ask's deadline (#1710): its card settled `unanswered` unless an answer came first,
    in one look under asks.jsonl's lock, so an answer ask_answer took before `closes` is never
    overruled by a settling a moment later. False when an answer is on it (the caller takes that);
    True otherwise (settled now, already, or no such card)."""
    path = asks_path()
    with store.locked(store._lock_of(path)):
        c = _asks(store.read_jsonl_tail(path, ASK_TAIL)).get(ask_id)
        if c is None or "settled" in c:
            return True
        if "answer" in c:
            return False
        store.append_locked(path, {"kind": "settled", "id": ask_id, "how": "unanswered", "ts": store.now()})
    return True


def ask_settle(ask_id: str, how: str, reply: str | None = None) -> bool:
    """The card's ask ended (`wb chat ask --done`): ``how`` one of ASK_HOW, ``reply`` what OpenCode
    took (once, reject, answer). The first settling stands; False for no such card."""
    if how not in ASK_HOW:
        raise ValueError(f"how: one of {', '.join(ASK_HOW)}")
    path = asks_path()
    with store.locked(store._lock_of(path)):
        c = _asks(store.read_jsonl_tail(path, ASK_TAIL)).get(ask_id)
        if c is None:
            return False
        if "settled" not in c:
            store.append_locked(path, {"kind": "settled", "id": ask_id, "how": how,
                                       **({"reply": reply} if reply else {}), "ts": store.now()})
    return True


def ask_answer(body: dict, via: str | None = None) -> tuple[int, dict]:
    """POST /api/ask (#1708): the web's answer to a card, `{id, reply: once|reject}` for a
    permission, `{id, answers: [[label or typed text], …]}` (one list a question) or `{id, reply:
    reject}` for a question form. The first answer wins, the terminal's included: a card answered
    or settled is 409, saying how; Allow once on a `cut` card is 409 `too_long` (#1813). ``via``: the delegate that answered as the user (#1724), on the
    row and the card ("answered by <name> (as you)"). (status, body)."""
    if not answers_on():
        return 409, {"error": "Answering prompts here is off: turn it on in Settings, under Web app."}
    ask_id, reply, answers = body.get("id"), body.get("reply"), body.get("answers")
    if reply == "always":
        return 400, {"error": ALWAYS_WITHHELD}
    if not isinstance(ask_id, str) or set(body) - {"id", "reply", "answers"} \
            or (reply is None) == (answers is None) or (reply is not None and reply not in ASK_REPLIES):
        return 400, {"error": "ask is {id, reply: once|reject} or, for a question, {id, answers: [[…], …]}"}
    path = asks_path()
    with store.locked(store._lock_of(path)):
        c = _asks(store.read_jsonl_tail(path, ASK_TAIL)).get(ask_id)
        if c is None:
            return 404, {"error": f"no ask {ask_id[:64]}"}
        now = store.now()
        # a headless turn's past its close is late even before its driver settles it (its poll
        # comes every few seconds): only an answer written before `closes` is the user's in time
        late = "settled" not in c and "answer" not in c and _ask_late(c, now)
        if late or "settled" in c or _ask_gone(c, now):
            how = "unanswered" if late else (c.get("settled") or {}).get("how") or "gone"
            if how == "unanswered":  # a headless turn's, closed at its deadline (#1710): said so
                from .permit import TOO_LATE
                at = time.strftime("%H:%M", time.localtime(float(c.get("closes") or (c.get("settled") or {}).get("ts") or 0)))
                return 409, {"error": TOO_LATE.format(at=at), "how": how, "code": "too_late"}
            return 409, {"error": "That ask has already ended.", "how": how}  # `how` says how, for a caller
        if "answer" in c:
            return 409, {"error": "That ask was already answered.", "how": "web"}
        if answers is not None:
            qs = c.get("questions") or []
            if c.get("ask") != "question" or not isinstance(answers, list) or len(answers) != len(qs) or not all(
                    isinstance(a, list) and all(isinstance(x, str) and 0 < len(x) <= ASK_ANSWER_MAX for x in a)
                    and len(a) <= (ASK_OPTIONS_MAX + 1 if q.get("multiple") else 1) for a, q in zip(answers, qs)):
                return 400, {"error": "answers: one list of labels a question, one label where it takes one"}
        elif c.get("ask") == "question" and reply == "once":
            return 400, {"error": "a question is answered with answers, or reject to dismiss it"}
        elif c.get("cut") and reply == "once":  # the card never showed all it allows (#1813)
            return 409, {"error": ASK_CUT_HEADLESS if c.get("headless") else ASK_CUT, "code": "too_long"}
        row = {"kind": "answer", "id": ask_id, "reply": reply or "answer",
               **({"answers": answers} if answers is not None else {}), "by": "web", **({"via": via} if via else {}),
               # taken only signed (#1712, #1776); a question's answers signed with it (#1710)
               "sig": answer_sig(ask_id, _signed_text(reply or "answer", answers)), "ts": store.now()}
        store.append_locked(path, row)
    return 200, {"id": ask_id, "state": "answering"}


def asks_view() -> list[dict] | None:
    """The state's `asks` (#1708): None while the web's answers are off (no key: the GPU-only
    guarantee), else each card still open and each settled within ASK_SHOWN_FOR, oldest first:
    `{id, ask, tool, text, cut?, questions?, thread?, driver?, title, where, state: open|answering|settled,
    answer?, how?, reply?, ts}` (`driver: "claude"` on a Claude Code permission's, #1712). A card whose ask can't be waiting any more is settled `gone` here,
    once, so it says so a while and then leaves."""
    if not answers_on():
        return None
    path, now = asks_path(), store.now()
    cards = _asks(store.read_jsonl_tail(path, ASK_TAIL))
    gone = [i for i, c in cards.items() if "settled" not in c and _ask_gone(c, now)]
    for i in gone:
        ask_settle(i, "gone")
    if gone:
        cards = _asks(store.read_jsonl_tail(path, ASK_TAIL))
    roster = {t["thread"]: t for t in threads(live=False)} if cards else {}
    out = []
    for c in sorted(cards.values(), key=lambda c: float(c.get("ts") or 0)):
        done = c.get("settled")
        if done and now - float(done.get("ts") or 0) > ASK_SHOWN_FOR:
            continue
        t = roster.get(c.get("thread") or "")
        out.append({k: c[k] for k in ("id", "ask", "tool", "text", "cut", "questions", "thread", "driver", "headless",
                                      "closes", "ts") if k in c}
                   | {"title": thread_title(t) if t else ASK_DRIVERS.get(c.get("driver") or "opencode", "OpenCode"),
                      "where": Path((t or {}).get("repo") or (t or {}).get("cwd") or "").name,
                      "state": "settled" if done else "answering" if "answer" in c else "open"}
                   | ({"answer": c["answer"]} if "answer" in c else {})
                   | ({"how": done.get("how"), **({"reply": done["reply"]} if done.get("reply") else {})}
                      if done else {}))
    return out


def asks_open() -> list[dict]:
    """Every card not settled, as its rows fold (`wb chat ask list`): the plugin reads asks.jsonl
    itself, so this is a person's or a test's look."""
    return [c for c in _asks(store.read_jsonl_tail(asks_path(), ASK_TAIL)).values() if "settled" not in c]


# The web chat's switch: on by default (the owner, 2026-11-24: "just turn on by default", #1281),
# reversing 2026-11-19's off until `wb server on`. Only `wb server off` writes {"on": false}, and that
# stays as the user left it. Off, the pane shows no link and no session listens or sends it their
# prompts; a server already running (systemd's) is left alone, its messages waiting.
# 2.0 marks what it writes ("v": 2). A bare {"on": false} is older: 1.91.x and 2.0 before #1281
# wrote it on a failed `wb server on` too (a port taken), so with no chat/port.json (no server of
# this account ever ran) it is read as never set, and removed once, or the server that then runs
# would write port.json and make it the user's off again (#1405, 2026-11-25). A 1.x `wb server off`
# before any server ran is turned on with it, as the on-by-default owner wants.
SWITCH_V = 2


def is_on() -> bool:
    path = chat_dir() / "switch.json"
    doc = store.read_json(path, None)
    if not isinstance(doc, dict) or bool(doc.get("on", True)):
        return True
    if doc.get("v") is None and not (chat_dir() / "port.json").exists():
        path.unlink(missing_ok=True)
        return True
    return False


def set_on(on: bool) -> None:
    doc = store.read_json(chat_dir() / "switch.json", None)
    kept = {"port": doc["port"]} if isinstance(doc, dict) and _valid_port(doc.get("port")) else {}
    store.write_json(chat_dir() / "switch.json", {"on": bool(on), "v": SWITCH_V, **kept})
    if not on:  # nobody listens now: the page would say a live session does
        (chat_dir() / "listener.json").unlink(missing_ok=True)
    if (not isinstance(doc, dict) or bool(doc.get("on", True))) != bool(on):  # a change, never a repeat
        console.say(SRC, f"switch {'on' if on else 'off'}", by=ran_by())


MARK = "X-Workbench-Chat"  # on every response: how wb server on knows its own server


def identity(secret: str) -> str:
    """MARK's value: an HMAC of a fixed string keyed by the server's token, so it names whose chat
    this is and gives away nothing of the token. A bare "1" said only "a wb chat": on a shared
    machine another account's `wb server on` took the first's server for its own and showed a link
    its token got 401 on (#554)."""
    return hmac.new(secret.encode(), b"workbench web chat", "sha256").hexdigest()[:32]


def who_answers(port: int) -> str | None:
    """Who answers on the port at 127.0.0.1, where the chat listens: "workbench" (this account's
    chat: its responses carry MARK keyed by this token), "other" (another program, another
    account's chat, or one holding a token since replaced), or None. A bare connect counted any
    program there as the chat, and `wb server on` showed a link to it (#200, the 2026-11-19 audit)."""
    conn = http.client.HTTPConnection(BIND, port, timeout=2)
    try:
        conn.request("GET", "/manifest.webmanifest", headers={"Host": "localhost"})
        mark = conn.getresponse().getheader(MARK) or ""
        return "workbench" if hmac.compare_digest(mark, identity(token())) else "other"
    except (OSError, http.client.HTTPException):
        return "other" if _connects(port) else None
    finally:
        conn.close()


def _connects(port: int) -> bool:
    try:
        with socket.create_connection((BIND, port), timeout=1):
            return True
    except OSError:
        return False


def running(port: int) -> bool:
    """Whether the web chat's own server answers on the port."""
    return who_answers(port) == "workbench"


START_WAIT = 10  # seconds wb server on waits for the server it started to answer


def wait_up(port: int, pid: int | None, limit: float = START_WAIT) -> bool:
    """Whether the server started as ``pid`` answers within ``limit`` seconds: it may exit at once
    (the port taken, an address not here), and a fixed half second said started either way. With
    no pid (systemd or launchd started it), only the wait."""
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if running(port):
            return True
        if pid is None:
            time.sleep(0.1)
            continue
        try:
            if os.waitpid(pid, os.WNOHANG)[0]:
                return False  # it exited: serve.log says why
        except ChildProcessError:  # not this process's child
            if not _alive(pid):
                return False
        time.sleep(0.1)
    return False


# Claude Code's variables, which make a wb command Claude's (the mod's dialogs gate it). The server
# runs commands for the user's clicks, so one started from a Claude session (`wb server url`, the
# mod's ensure) must never carry them: it would run wb as Claude (#1281). An OpenCode driver's
# session id the same: from its tool or shell, the user's clicks were the driver's, gated (#1309).
# And the generic agent marks and Antigravity's env (store.AGENT_MARKS, store.ANTIGRAVITY_ENV,
# #1974): a server started from any model's shell would run the user's clicks as that driver's, refused.
CLAUDE_VARS = tuple(dict.fromkeys(("CLAUDECODE", "CLAUDE_PID", "CLAUDE_CODE_SESSION_ID",
                                   "OPENCODE_SESSION_ID", *store.AGENT_MARKS, *store.ANTIGRAVITY_ENV)))


def start(port: int) -> int:
    """`wb chat serve` detached, its output in chat/serve.log, its pid in chat/serve.pid: for a
    machine without the systemd unit, so turning the chat on is enough to reach it. Its
    environment has none of CLAUDE_VARS, nor WB_ACTOR. Still `chat serve` after the rename to `wb server`
    (2026-12-04): stop_started and ensure know wb's own server by those words (models.runs), and a
    server an older wb started is stopped and restarted as before."""
    from . import cli  # only here: the server never starts one
    root = Path(__file__).resolve().parent.parent
    # nor WB_ACTOR: Settings' Restart runs this from the web's own child, and a server keeping `web`
    # made every child it starts unlabelled read as Settings' (the review, 2026-12-04)
    env = {k: v for k, v in os.environ.items() if k not in CLAUDE_VARS and k != "WB_ACTOR"}
    with open(chat_dir() / "serve.log", "a") as log:  # outlives wb, and a logout (#531)
        proc = cli.detach([sys.executable, "-X", "utf8", str(root / "bin" / "wb"), "chat", "serve",
                           "--port", str(port)], cwd=root, stdout=log, stderr=log, env=env)
    store.write_json(chat_dir() / "serve.pid", {"pid": proc.pid, "port": port, "start": _started(proc.pid)})
    console.say(SRC, "wb started its own server", pid=proc.pid, port=port, by=ran_by())
    return proc.pid


# What keeps the chat up: systemd's wb-chat.service on Linux, launchd's workbench.chat agent on
# macOS (launchd/workbench.chat.plist). Only systemd was known: on a Mac `wb server off` and the
# port-taken error gave systemctl advice, and the restart ignored the agent (#756).
LAUNCHD_LABEL = "workbench.chat"


def _macos() -> bool:
    return sys.platform == "darwin"


def service_hint(what: str) -> str:
    """The command that does ``what`` ("stop", "status") to the chat's service on this OS."""
    if _macos():
        return {"stop": f"launchctl bootout gui/$(id -u)/{LAUNCHD_LABEL}",
                "status": f"launchctl print gui/$(id -u)/{LAUNCHD_LABEL}"}[what]
    return {"stop": "systemctl --user disable --now wb-chat", "status": "systemctl --user status wb-chat"}[what]


def service_name() -> str:
    return f"launchd's {LAUNCHD_LABEL}" if _macos() else "systemd's wb-chat"


def _unit_said(argv: list[str], began: float, r=None, e=None, fails: bool = False) -> None:
    """A systemctl or launchctl command in the log, at verbose: its words, its exit status and
    milliseconds. One that could not run or timed out, or (``fails``: a start or a restart, whose
    non-zero exit is a failure and no answer) failed, is a normal line: each was dropped, and a
    unit that would not start said so nowhere (the 2026-12-06 map)."""
    ms = int((_clock() - began) * 1000)
    if e is not None:
        console.say(SRC, f"{console.argv(argv)}: didn't run", why=console.err(e), ms=ms)
    elif fails and getattr(r, "returncode", 0) != 0:
        console.say(SRC, f"{console.argv(argv)}: failed", exit=getattr(r, "returncode", None), ms=ms,
                    why=console.foreign(getattr(r, "stderr", None)))
    else:
        console.detail(SRC, console.argv(argv), exit=getattr(r, "returncode", None), ms=ms)


def _unit_keeps_it(quiet: bool = False) -> bool:
    """Whether wb-chat.service is enabled (Linux) or the workbench.chat agent is loaded (macOS),
    so systemd or launchd brings the chat back itself. ``quiet``: the status's look, every
    UNIT_CACHE_S while a Console is open, which is no line (starts_at_boot says a change)."""
    argv = (["launchctl", "print", f"gui/{os.getuid()}/{LAUNCHD_LABEL}"] if _macos()
            else ["systemctl", "--user", "is-enabled", "--quiet", "wb-chat"])
    if not shutil.which(argv[0]):
        return False
    began = _clock()
    try:
        r = subprocess.run(argv, capture_output=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired) as e:
        if not quiet:
            _unit_said(argv, began, e=e)
        return False
    if not quiet:
        _unit_said(argv, began, r)
    return r.returncode == 0


def port_holder(port: int) -> tuple[int, str] | None:
    """The process of this account's listening on 127.0.0.1 (or every address) at ``port``, as
    (pid, its command line), when this system can say: /proc's sockets on Linux, lsof on macOS.
    None for another account's, or when nothing can say."""
    if Path("/proc/net/tcp").exists():
        inodes = set()
        for table in ("/proc/net/tcp", "/proc/net/tcp6"):
            try:
                rows = Path(table).read_text().splitlines()[1:]
            except OSError:
                continue
            for row in rows:
                f = row.split()
                if len(f) > 9 and f[3] == "0A" and int(f[1].rpartition(":")[2], 16) == port:
                    inodes.add(f"socket:[{f[9]}]")
        for d in Path("/proc").iterdir() if inodes else ():
            if not d.name.isdigit():
                continue
            if any(link in inodes for link in _fd_links(d)):
                try:
                    argv = (d / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()
                except OSError:  # gone since
                    continue
                return int(d.name), argv
        return None
    if not shutil.which("lsof"):
        return None
    try:
        r = subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"], capture_output=True,
                           text=True, timeout=5)
        pid = int(r.stdout.split()[0])
        argv = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True,
                              timeout=5).stdout.strip()
    except (OSError, subprocess.TimeoutExpired, ValueError, IndexError):
        return None
    return pid, argv


def _fd_links(proc: Path):
    """Where each of a /proc/<pid>'s descriptors points, skipping one closed since it was listed:
    one closed (a thread's socket, a file read) between the listing and its readlink skipped the
    whole process, so a holder of this account's read as another account's (CI, 2026-11-28)."""
    try:
        fds = list((proc / "fd").iterdir())
    except OSError:  # gone, or another account's
        return
    for fd in fds:
        try:
            yield os.readlink(fd)
        except OSError:
            continue


def blocked_why(port: int) -> str:
    """Why the chat can't come up on ``port``: something not this account's chat answers there,
    named when it is this account's. "another account's chat (or another program, ...)" sent the
    owner looking elsewhere for a test's `wb server serve` of their own, with another state directory
    (2026-11-28)."""
    return _blocked(port)[0]


def _blocked(port: int) -> tuple[str, str]:
    """(blocked_why's sentence, the same for the log): the log's has the holder's pid and what it
    is, never its command line, which is another program's and may hold a key in a flag."""
    end = "stop it, or wb server on <free port> moves the web app there"
    held = port_holder(port)
    if held is None:
        return (f"another account's program (or a chat on a replaced token) answers on port {port}: {end}",
                "another account's program, or a chat on a replaced token")
    pid, argv = held[0], " ".join(held[1].split())
    # `wb server serve` the units wb writes from 2026-12-04, `wb chat serve` older ones and wb's own
    what = ("a workbench web app with another state directory or token"
            if "chat serve" in argv or "server serve" in argv else "another program")
    return f"{what} holds port {port} (pid {pid}: {argv[:120]}): {end}", f"{what} (pid {pid})"


def _start_unit(restart: bool = False) -> None:
    """Have systemd or launchd start the chat it keeps (_unit_keeps_it): a stopped unit stays
    stopped until something starts it, and a second server beside it would take its port.
    ``restart``: stop it first, so it serves a port the user just chose (move)."""
    argv = (["launchctl", "kickstart", *(["-k"] if restart else []), f"gui/{os.getuid()}/{LAUNCHD_LABEL}"]
            if _macos() else ["systemctl", "--user", "restart" if restart else "start", "wb-chat"])
    began = _clock()
    try:
        r = subprocess.run(argv, capture_output=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as e:
        _unit_said(argv, began, e=e)  # wait_up says whether it came up; the log, why it did not
        return
    _unit_said(argv, began, r, fails=True)


def _log_tail() -> str:
    try:
        lines = (chat_dir() / "serve.log").read_text(errors="replace").strip().splitlines()
    except OSError:
        lines = []
    return (lines or ["(nothing)"])[-1]


def ensure(port: int) -> dict:
    """The chat up on ``port`` unless the user turned it off (#1281, replacing revive, #449):
    {"url", "state", "why"?}. "off": the switch is off. "up": this account's chat answers.
    "blocked": something else answers there (why: blocked_why). Otherwise it starts the unit that
    keeps it (_unit_keeps_it), else a detached server (start), unless the one serve.pid names is
    still starting, and waits START_WAIT: "started", or "failed" (why: serve.log's last line). The
    unit only for chosen_port, the one it serves; a unit that doesn't answer then is followed by a
    detached server once (#1343): "started" with why naming the unit, or "failed".
    `wb server url` runs it, which the mod does at session start and every minute: a reboot, a
    crash, WSL without systemd, an install where setup never ran. One at a time (chat/ensure.lock):
    two sessions' at once started two servers, the second failing on the port.
    Its outcome goes in the operator's log (_ensure_said): it ran in a wb whose caller read a link
    and nothing else, so a server that would not start said why to nobody."""
    seen: dict = {}
    out = _ensure(port, seen)
    _ensure_said(port, out, seen)
    return out


def _ensure(port: int, seen: dict) -> dict:
    """ensure's work. ``seen`` takes what it decided on, for the log: `on`, `answers` (who_answers),
    `pid` (the server serve.pid names, while it is still starting), `how` (what it started: the
    unit, or wb's own server), `log` (the why as a line may say it, where the answer's own quotes
    another program's command line)."""
    from . import models  # as in stop_started
    out = {"url": ""}
    try:
        settings()  # chat.json it can't follow: said here, as the server would exit 78 on it
        out["url"] = url(port)
        seen["on"] = is_on()
        if not seen["on"]:
            return {**out, "state": "off"}
        with store.locked(chat_dir() / "ensure.lock"):
            who = seen["answers"] = who_answers(port)
            if who == "workbench":
                return {**out, "state": "up"}
            if who == "other":
                why, seen["log"] = _blocked(port)
                return {**out, "state": "blocked", "why": why}
            rec = store.read_json(chat_dir() / "serve.pid", None) or {}
            pid = rec.get("pid") if isinstance(rec, dict) else None
            unit = False
            if not (pid and rec.get("port") == port and _alive(pid, rec.get("start"))
                    and models.runs(int(pid), "chat", "serve")):  # else still starting: wait for it
                if unit := port == chosen_port() and _unit_keeps_it():  # the unit serves the user's alone
                    seen["how"] = "unit"
                    _start_unit()
                    pid = None
                else:
                    seen["how"] = "own"
                    pid = start(port)
            else:
                seen["how"] = "waited"
            seen["pid"] = pid
            if wait_up(port, int(pid) if pid else None):
                return {**out, "state": "started"}
            if not unit:
                return {**out, "state": "failed", "why": _log_tail()}
            # a unit that never answers (exit 78 on a Python older than 3.11 on its PATH, which
            # stops it for good) left the app down for good: only the unit was ever started
            # again, every minute (#1343). wb's own server once; the unit's next try finds the
            # port taken, and the app is up either way
            unit_why = f"{service_name()} didn't answer within {START_WAIT} s ({service_hint('status')})"
            seen["how"] = "unit, then own"
            if wait_up(port, start(port)):
                return {**out, "state": "started", "why": f"{unit_why}: wb started its own server"}
            return {**out, "state": "failed", "why": f"{unit_why}, nor did wb's own server: {_log_tail()}"}
    except (RuntimeError, OSError) as e:  # chat.json it can't follow, a state dir it can't write
        return {**out, "state": "failed", "why": str(e)}


def _ensure_said(port: int, out: dict, seen: dict) -> None:
    """ensure's outcome in the operator's log. At verbose every call, with what it decided on. At
    normal what an operator must see, once: it started a server, or failed to (each a try of its
    own); something else holds the port (`blocked`), said when that begins or changes and never
    again each minute the hosts ask (a poll is a line only when what it sees changes); and up or
    off again after either. The last outcome is kept beside the log (ENSURE_LAST) for that. Never
    the link (the token is in it) nor the port holder's command line. Never raises."""
    try:
        state = str(out.get("state"))
        # serve.log's last line, an exception's message: text from outside
        why = seen.get("log") or (console.foreign(out.get("why"), 300) if out.get("why") else None)
        console.detail(SRC, f"ensure: {state}", port=port, on=seen.get("on"), answers=seen.get("answers"),
                       how=seen.get("how"), pid=seen.get("pid"), why=why, by=ran_by())
        d = console.path().parent
        last = store.read_json(d / ENSURE_LAST, None) if d.is_dir() else None
        last = last if isinstance(last, dict) else {}
        now = {"state": state, "port": port, "why": why}
        moved = {k: last.get(k) for k in now} != now
        if state in ("started", "failed") or moved and (state == "blocked" or last.get("state") in ("blocked", "failed")):
            console.say(SRC, f"ensure: {state}", port=port, how=seen.get("how"), why=why,
                        was=last.get("state") if moved else None, by=ran_by())
        if moved and console.path().parent.is_dir():
            store.write_json(console.path().parent / ENSURE_LAST, now)
    except Exception:  # noqa: BLE001 - a log line never changes what ensure answers
        pass


def move(port: int) -> None:
    """`wb server on <port>`: keep ``port`` as the user's and take the running chat there. The
    server wb started stops (ensure starts one on the new port); the unit that keeps the chat
    restarts, as it serves chosen_port (#1616, 2026-11-27)."""
    set_port(port)
    stop_started()
    if _unit_keeps_it():
        _start_unit(restart=True)


def unit_active() -> bool:
    """Whether the unit that keeps the chat runs now: wb-chat.service active (Linux), the
    workbench.chat agent loaded (macOS). Enabled is _unit_keeps_it; one started by hand counts too."""
    argv = (["launchctl", "print", f"gui/{os.getuid()}/{LAUNCHD_LABEL}"] if _macos()
            else ["systemctl", "--user", "is-active", "--quiet", "wb-chat"])
    if not shutil.which(argv[0]):
        return False
    began = _clock()
    try:
        r = subprocess.run(argv, capture_output=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired) as e:
        _unit_said(argv, began, e=e)
        return False
    _unit_said(argv, began, r)
    return r.returncode == 0


RESTARTED = "restarted the web app on {bind}:{port}"
RESTART_STARTED = "the web app wasn't running: started it on {bind}:{port}"
RESTART_OFF = "the web app is off: wb server on turns it on"
HAND_RUN = "the web app on port {port} was started by hand (wb server serve): restart it where it runs"


# `wb server restart` (2026-12-04, the owner, after `wb update`: "how do i reload or restart the
# server so that the web app is up to date too?", then "make a wb chat restart command"). Every
# server restarts itself onto new code once it has settled (watch_code, RELOAD_EVERY), but nothing
# said so, the page stayed on the old files (its once-a-minute reload limit dropped the new build's
# reload), and the way to restart now was a systemctl or launchctl line nobody remembers. wb update
# runs the updated copy's while the unit runs. The page needs no refresh: it reloads itself on new
# page files (build(), the page's reloadOnce). A headless conversation's turn runs in its own scope
# and session (cli.detach), so a restart cuts none.
def restart() -> tuple[bool, str]:
    """Restart the web app and wait START_WAIT for it to answer: the server wb started (serve.pid)
    stopped and started again as ensure starts one, else the unit that runs it, else, the switch
    on but nothing serving (a crash, a stopped unit, a fresh state), started (ensure). (ok, the
    line to say). Off with nothing serving: nothing is started.
    Its outcome goes in the operator's log: Settings' Restart runs it detached, its output to
    /dev/null, so one that failed was said nowhere (the 2026-12-06 map)."""
    console.detail(SRC, "restart asked", by=ran_by())
    ok, said = _restart()
    # `said` may quote ensure's why (serve.log's last line, another program's command line)
    console.say(SRC, "restarted" if ok else "restart failed", by=ran_by(), said=console.foreign(said, 300))
    return ok, said


def _restart() -> tuple[bool, str]:
    """restart's work: (ok, the line to say)."""
    # wb's own server first, even beside an enabled unit: the one ensure falls back to when the
    # unit never answers (#1343) holds the port, and restarting the unit, failing again, read that
    # untouched server's answer as the restart's (the review of 2026-12-04)
    rec = store.read_json(chat_dir() / "serve.pid", None) or {}
    pid, p = (rec.get("pid"), rec.get("port")) if isinstance(rec, dict) else (None, None)
    if pid and _valid_port(p) and stop_started():
        deadline = time.monotonic() + START_WAIT
        while (_alive(pid, rec.get("start")) or running(p)) and time.monotonic() < deadline:
            time.sleep(0.1)  # its port free before the next one takes it
        got = ensure(p)
        if got["state"] in ("up", "started"):
            return True, RESTARTED.format(bind=BIND, port=p)
        return False, f"stopped the web app's server, but it didn't start again: {got.get('why') or got['state']}"
    # the unit only while it runs: an enabled one stopped after `wb server off` was started by its
    # restart, and the off switch said nothing was (the review of 2026-12-04); a stopped one with
    # the switch on is ensure's, below
    if unit_active():
        p = chosen_port()  # the port the unit serves
        _start_unit(restart=True)
        if wait_up(p, None):
            return True, RESTARTED.format(bind=BIND, port=p)
        return False, (f"restarted {service_name()}, but the web app didn't answer on port {p} within "
                       f"{START_WAIT} s ({service_hint('status')})")
    if running(p := port()):  # a `wb server serve` run by hand: only where it runs can it restart
        return False, HAND_RUN.format(port=p)
    if is_on():  # on but down: "off" was untrue, and nothing came up (the review of 2026-12-04)
        got = ensure(p)
        if got["state"] in ("up", "started"):
            return True, RESTART_STARTED.format(bind=BIND, port=p)
        return False, f"the web app wasn't running and didn't start: {got.get('why') or got['state']}"
    return False, RESTART_OFF


def restart_refused() -> str | None:
    """What restart() would refuse with, read without touching anything: None when it restarts or
    starts the web app. Settings' Restart the web app detaches its restart (cli.cmd_chat) and hears
    nothing back, so a server run by hand, or the switch off, is said at the click (2026-12-04)."""
    from . import models
    rec = store.read_json(chat_dir() / "serve.pid", None) or {}
    pid = rec.get("pid") if isinstance(rec, dict) else None
    if pid and _valid_port(rec.get("port")) and _alive(pid, rec.get("start")) and models.runs(int(pid), "chat", "serve"):
        return None
    if unit_active():
        return None
    if running(p := port()):
        return HAND_RUN.format(port=p)
    return None if is_on() else RESTART_OFF


def stop_started() -> bool:
    """Stop the server `start` made, if it still runs; never one wb didn't start (systemd's)."""
    from . import models  # only here: chat is imported by the server, which needs none of it
    pid = (st := store.read_json(chat_dir() / "serve.pid", None) or {}).get("pid")
    # the port stays, the pid goes: with serve.pid gone, port() fell back to PORT once the server
    # had exited, so `wb server url` and the next `wb server on` named the default, not the user's port
    # (macOS nightly, 2026-11-25; Linux passed only while the killed server was a zombie)
    if isinstance(st, dict) and isinstance(st.get("port"), int):
        store.write_json(chat_dir() / "serve.pid", {"port": st["port"]})
    else:
        (chat_dir() / "serve.pid").unlink(missing_ok=True)
    if not pid or not _alive(pid, st.get("start")) or not models.runs(int(pid), "chat", "serve"):
        console.detail(SRC, "no server of wb's own to stop", pid=pid, by=ran_by())
        return False
    try:
        os.kill(int(pid), 15)
    except OSError as e:  # read as "nothing to stop" by every caller: the log says it was not
        console.say(SRC, "couldn't stop the server wb started", pid=pid, why=console.err(e), by=ran_by())
        return False
    console.say(SRC, "stopped the server wb started", pid=pid, by=ran_by())
    return True


def _started(pid: int) -> str | None:
    from . import models
    return models._started(pid)


def _alive(pid, start=None) -> bool:
    """models._alive: a pid of another user's (EPERM) is gone, and one that started at another
    time than recorded was recycled. This said both were alive: a root daemon under listener.json's
    old pid read as a session listening (#532)."""
    from . import models  # only here: chat is imported by the server, which needs little of it
    try:
        return models._alive(int(pid), start if isinstance(start, str) else None)
    except (ValueError, TypeError):
        return False


def listener() -> dict | None:
    """The session listening now. Its `wb events` process (pid) lives exactly as long as the
    session; a listener.json without a pid falls back to its age. A claim another machine wrote
    (`machine`, on a shared state directory) listens, as the mod has it: its pid means nothing in
    this process table, and the page said "Waiting for a Claude session" while that machine's
    session got every message (the review of #922). The mod writes the file only on a change, so
    its age can't say either. None while the chat is switched off, whichever host wrote the claim:
    the Claude Code mod's poll wrote its claim back after `wb server off` (its link cached up), and
    /api/health said Claude listened while /api/wait's messages waited their hour (#1537,
    2026-11-26; #1480 had guarded only OpenCode's `hold`)."""
    st = store.read_json(chat_dir() / "listener.json", None)
    if not st or not is_on():
        return None
    if isinstance(st.get("machine"), str) and st["machine"] and st["machine"] != store.machine():
        return st
    if st.get("tool") in ("opencode", "agy"):
        try:
            at = (chat_dir() / "listener.json").stat().st_mtime
        except OSError:
            at = 0.0
        return st if _server_listens(st, at) else None
    if st.get("pid"):
        return st if (store.other_pidns(st) or _alive(st["pid"], st.get("start"))) else None
    return st if store.now() - st.get("ts", 0) <= LISTENING_FOR else None


# ---- OpenCode's listener (#1319, #1340): the plugin's server part, in-process ----
# On OpenCode the listener is no `wb events` child but the OpenCode server whose plugin delivers
# the messages into a session (`session.prompt`), so its identity is that server and its
# heartbeat (the host-shape decision, #1296, 2026-11-25): listener.json `{session, tool:
# "opencode", pid, start, machine, cwd, busy}`, `pid` the server's, `start` as wb reads it. It
# listens while that process runs (pid and start: a recycled pid is gone, #532) and, once the
# server beats (store.beat_of), while the beat lists its session when it lists the whole store: a
# session deleted in that server never listens. A beat whose listing began (`ts`) before the claim
# was written (``at``, listener.json's mtime) can't say: the user's first prompt in a new session
# claims it up to 30 s before a beat lists it, and the page said "no session listening" while the
# session took the message (#1319's live check, 2026-11-26). First live claim wins, either
# driver's, as two Claude Code sessions' do: `hold` refuses while another's claim stands, and the
# Claude Code mod stands by while this one's does (its `claimStands` reads the same pid and start).
def _server_listens(st: dict, at: float = 0.0) -> bool:
    pid = st.get("pid")
    if store.other_pidns(st):
        # the claim of a server in another PID namespace of this machine (#2017): its `pid` is no
        # process here, so its beat says it, or a claim this new which no beat could list yet
        beat = store.beat_of(pid) if isinstance(pid, int) and not isinstance(pid, bool) else None
        if beat and not (beat.get("store") and st.get("session") not in beat["sessions"]):
            return True
        return store.now() - at <= store.HEARTBEAT_FRESH
    if not isinstance(pid, int) or isinstance(pid, bool) or not _alive(pid, st.get("start")):
        return False
    beat = store.beat_of(pid)
    if not (beat and beat.get("store") and st.get("session") not in beat["sessions"]):
        return True
    try:
        return float(beat.get("ts") or 0) < at
    except (TypeError, ValueError):
        return False


def hold(session: str, pid: int, busy: bool = False, cwd: str | None = None,
         waiting: dict | None = None, tool: str = "opencode") -> tuple[bool, dict | None]:
    """The OpenCode server or Antigravity host ``pid`` listens for its session ``session`` (`wb chat listener`): (True,
    the claim) when written, or kept as it was; (False, the claim that stands) when another
    listener's live claim does: another server's, or a Claude Code session's. The same server may
    move it to another of its sessions (the user typed there). Written only on a change: every
    write wakes the page's streams. ``waiting``: the dialog up in its terminal, the plugin's
    waitingFact `{kind, tool, since, what?}` (#1355, the page's state line); ValueError for one of
    another shape. (False, None) while the chat is switched off: nothing written (#1480)."""
    if tool not in ("opencode", "agy"):
        raise ValueError("tool must be opencode or agy")
    if not store.SESSION_RE.fullmatch(session or "") or not isinstance(pid, int) or pid <= 0:
        raise ValueError("a session id and a server pid")
    if waiting is not None and not (isinstance(waiting, dict) and waiting.get("kind") in WAIT_KINDS
                                    and isinstance(waiting.get("tool"), str)
                                    and isinstance(waiting.get("since"), (int, float))
                                    and not isinstance(waiting.get("since"), bool)
                                    and isinstance(waiting.get("what", ""), str)):
        raise ValueError("waiting is {kind, tool, since, what?}")
    with store.locked(chat_dir() / "listener.lock"):
        # Off, nothing delivers: the plugin's on is cached a minute, and its poll took the claim
        # `wb server off` had emptied again, so /api/health said OpenCode listened and ask_workbench
        # waited its whole hour for nothing (#1480, 2026-11-26). Turned on, its check takes it.
        if not is_on():
            return False, None
        cur = listener()
        if cur and not (cur.get("tool") == tool and cur.get("pid") == pid
                        and cur.get("machine") in (None, store.machine())
                        and not store.other_pidns(cur)):  # the same server, in this namespace (#2017)
            return False, cur
        # since when it has been busy or idle (2026-12-05: GET /api/activity's `since`): kept from
        # the claim while the same server's session stays as it was, else now
        was = store.read_json(chat_dir() / "listener.json", None) or {}
        same = isinstance(was, dict) and was.get("tool") == tool and was.get("pid") == pid \
            and was.get("session") == session and bool(was.get("busy")) == bool(busy) \
            and isinstance(was.get("since"), (int, float))
        body = {"session": session, "tool": tool, "driver": tool, "cwd": cwd or os.getcwd(), "pid": pid,
                "start": _started(pid), "machine": store.machine(), "busy": bool(busy),
                **({"pidns": ns} if (ns := store.pidns()) else {}),  # #2017: whose pid it is
                "since": was["since"] if same else round(store.now(), 3),
                **({"waiting": {k: waiting[k] for k in ("kind", "tool", "since", "what") if k in waiting}}
                   if waiting else {})}
        if was != body:
            store.write_json(chat_dir() / "listener.json", body)
            if not (isinstance(was, dict) and was.get("tool") == tool and was.get("pid") == pid
                    and was.get("session") == session):
                # the claim taken or moved, never each turn's busy and idle (the plugin's every poll)
                console.say(SRC, "listener claimed", tool=tool, session=session, pid=pid)
        return True, body


def drop(pid: int, tool: str | None = None) -> bool:
    """The OpenCode server or Antigravity host ``pid`` stops listening (its plugin unloads): listener.json emptied
    when the claim is that server's, as the mod's quit does. Whether it was."""
    tools = ("opencode", "agy") if tool is None else (tool,)
    with store.locked(chat_dir() / "listener.lock"):
        cur = store.read_json(chat_dir() / "listener.json", None) or {}
        if not (isinstance(cur, dict) and cur.get("tool") in tools and cur.get("pid") == pid):
            return False
        store.write_json(chat_dir() / "listener.json", {})
        console.say(SRC, "listener dropped", tool=cur.get("tool"), session=cur.get("session"), pid=pid)
        return True


# Away, as the Claude Code mod reads it (`awayNow`, #110, #959, #1402), for the OpenCode plugin:
# the user last used the chat (chat/away.json's `at`, a web message delivered or a page in use)
# under AWAY_FOR ago, or longer while one of the session's tasks is open (active, or waiting on
# its driver and not parked). With the chat off, never. `back`: the user typed in the terminal,
# or answered a dialog there.
AWAY_FOR = 6 * 3600


def away_at() -> float:
    try:
        return float((store.read_json(chat_dir() / "away.json", None) or {}).get("at") or 0)
    except (TypeError, ValueError, AttributeError):
        return 0.0


def away(session: str = "") -> bool:
    """Whether the user is away from the terminal (above), for the driver session ``session``."""
    at = away_at()
    if not at or not is_on():
        return False
    if store.now() - at < AWAY_FOR:
        return True
    return bool(session) and any(
        t.spec.get("session") == session and (
            t.status.get("phase") in store.ACTIVE
            or (t.status.get("phase") in store.NEEDS_CLAUDE and not store.parked(t.status)))
        for t in store.all_tasks())


def went_away(by: str) -> None:
    """A user's web message reached the driver: away from now (the mod writes the same)."""
    store.write_json(chat_dir() / "away.json", {"at": store.now(), "by": by})


def back() -> None:
    """The user is back at the terminal: away.json `{at: 0}`, as the mod's `back` writes it."""
    if away_at():
        store.write_json(chat_dir() / "away.json", {"at": 0})


def owed(ids, session: str, thread: str | None = None) -> list[str]:
    """Which of the messages ``ids`` the OpenCode or Antigravity session ``session`` (or ``thread``)
    still owes a reply (#1340 F, the mod's `owedAtTurnEnd`): none of Claude's rows since the
    message was given (its newest receipt) answers it, by `re`, or was this session's own
    (`opencode_session`, `agy_session`, or `thread`, not the plugin's `auto` post) to the
    message's sender (`to`, none: the user's). An agent's is settled only by a row to it (#1273)."""
    rows = [r for r in store.read_jsonl_tail(chat_dir() / "messages.jsonl", THREAD_BYTES) if isinstance(r, dict)]
    msgs = {r.get("id"): r for r in rows if _inbound(r)}
    given = {r["id"]: r.get("ts", 0) for r in store.read_jsonl_tail(chat_dir() / "receipts.jsonl", THREAD_BYTES)
             if isinstance(r, dict) and isinstance(r.get("id"), str)}
    out = []
    for i in dict.fromkeys(ids):
        m = msgs.get(i)
        if not m:
            continue
        sender = "user" if m.get("from") == "user" else str(m.get("from"))
        since = given.get(i, m.get("ts", 0))
        if not any(r.get("from") == "claude" and r.get("ts", 0) >= since and not retried(r) and (
                i in (r.get("re") or [])
                or (not r.get("auto")
                    and ((bool(session) and (r.get("opencode_session") == session or r.get("agy_session") == session))
                         or (bool(thread) and r.get("thread") == thread))
                    and sender in (r.get("to") or ["user"])))
                for r in rows):
            out.append(i)
    return out


# ---- owed answers, on disk (#1705, 2026-12-03; the threads plan's durable obligations, #1694) ----
# Which messages a conversation still owed an answer lived in its host's memory alone (the mod's
# `chatOwed`, the plugin's `owed`), and the receipt, written at delivery, took the message out of
# open.json: after a compaction, a /clear, a crash or another session's adoption of its tasks,
# nothing said that the user or an agent (Hermes) was waiting, and an agent's `--after` waited for
# good. Now it is read from the files. A message is owed by the conversation its receipt names
# (`now`, `into` or `queued`, the newest per id, under MESSAGE_EXPIRE) until a row of Claude's
# answers it (`answers`). A task `wb start` began while its conversation had a message (in the
# turn that took it, or owed) records it, task.json `chat` (ids) and `asked_by` (the agent, if
# any): owed while that task is open, whoever owns it by then (an adoption hands it on), and once
# it closes until an answer after its last notice (the work's end; the turn's "On it" settles
# only the receipt's). The user's own message is owed only while they are away (away.json): back at
# the terminal they are answered there, as the mod's `userOwedClear` says; an agent's, or a
# delegate's (`via`), always. Read by `wb chat owed`, `wb status`'s `owed:` line (only when
# something is owed: the post-compaction block and an adopting session's first block carry it)
# and a task's notice (`owed_note`).
OWED_HOW = ("now", "into", "queued")
OWED_TEXT = 80  # characters of a message's text `wb chat owed` shows


def newest_receipts() -> dict[str, dict]:
    """Each message's newest receipt, by id, from receipts.jsonl's tail."""
    last: dict[str, dict] = {}
    for r in store.read_jsonl_tail(chat_dir() / "receipts.jsonl", THREAD_BYTES):
        if isinstance(r, dict) and isinstance(r.get("id"), str):
            last.pop(r["id"], None)
            last[r["id"]] = r
    return last


def sender(m: dict) -> str:
    """Who a message to the driver is from, as a reply's `to` names them: "user", else the agent."""
    return "user" if m.get("from") == "user" else str(m.get("from"))


def answers(r: dict, m: dict, since: float, threads=()) -> bool:
    """Whether Claude's row ``r`` answers message ``m``, given to the driver at ``since``: written
    at or after it, naming it (`re`), or, not a host's own post (`auto`), written in one of
    ``threads`` (the conversations that had it) to its sender (`to`; none: the user's). As
    `owed` and the mod's `owedAtTurnEnd` judge it, by conversation instead of process."""
    if r.get("from") != "claude" or r.get("ts", 0) < since or retried(r):
        return False
    if m.get("id") in (r.get("re") or []):
        return True
    return not r.get("auto") and r.get("thread") in threads and sender(m) in (r.get("to") or ["user"])


def _waits(m: dict) -> bool:
    """Whether the sender of ``m`` waits on the chat for its answer: an agent or a delegate always;
    the user only while away from the terminal."""
    return m.get("from") != "user" or bool(m.get("via")) or away_at() > 0


def _claude_rows(threads) -> list[dict]:
    """Claude's rows: the messages' tail, and each of ``threads``'s own past it (a quiet one's)."""
    rows = {r.get("id"): r for r in store.read_jsonl_tail(chat_dir() / "messages.jsonl", THREAD_BYTES)
            if isinstance(r, dict) and r.get("from") == "claude"}
    for tid in threads:
        rows.update({r.get("id"): r for r in thread_rows(tid) if r.get("from") == "claude" and r.get("id") not in rows})
    return list(rows.values())


def asked_in(tid: str) -> list[dict]:
    """What `wb start` records for a task conversation ``tid`` starts: the messages it was given
    (`now`, `into`, `queued`) under MESSAGE_EXPIRE old that its turn hasn't ended (the request the
    task is for, answered "On it" or not), and those it still owes; oldest first, each `{id,
    from}`."""
    if not tid:
        return []
    now = store.now()
    given = {i: r for i, r in newest_receipts().items()
             if r.get("how") in OWED_HOW and r.get("thread") == tid and now - r.get("ts", 0) <= MESSAGE_EXPIRE}
    if not given:
        return []
    ended = {i for t in _turns() for i in t.get("ids") or [] if isinstance(i, str)}
    owes = {o["id"] for o in owed_list(tid)} if any(i in ended for i in given) else set()
    out = []
    for i, r in sorted(given.items(), key=lambda x: x[1].get("ts", 0)):
        m = inbound_at(i)
        if m and _inbound(m) and (i not in ended or i in owes):
            out.append({"id": i, "from": sender(m)})
    return out


def owed_list(tid: str, tasks=()) -> list[dict]:
    """What conversation ``tid`` owes (above), with what ``tasks`` (the caller's, as `wb status`
    scopes them) recorded: `{id, from, ts, text, tasks (open ones it waits for), done (closed
    ones)}`, oldest first; [] for nothing."""
    now = store.now()
    given = {i: r for i, r in newest_receipts().items()
             if r.get("how") in OWED_HOW and r.get("thread") == tid and now - r.get("ts", 0) <= MESSAGE_EXPIRE} \
        if tid else {}
    held: dict[str, list[tuple[str, bool, float, str]]] = {}  # id: (task, open, since, its thread)
    for t in tasks:
        ids = t.spec.get("chat")
        if not isinstance(ids, list) or not ids:
            continue
        st = t.status
        closed = st.get("phase") in store.CLOSED
        if closed and now - float(st.get("updated_at") or 0) > MESSAGE_EXPIRE:
            continue
        try:  # its newest notice (Task.notify's mark): the work's end, which a review wakes for
            since = float((t.dir / "noticed").read_text() or 0)
        except (OSError, ValueError):
            since = 0.0
        since = since or float(st.get("updated_at") or 0)
        for i in ids:
            if isinstance(i, str):
                held.setdefault(i, []).append((t.name, not closed, since, store.thread_of(t.spec.get("session"))))
    if not given and not held:
        return []
    rows: list[dict] | None = None
    out = []
    for i in dict.fromkeys([*given, *held]):
        m = inbound_at(i)
        if not m or not _inbound(m) or not _waits(m):
            continue
        opened = [n for n, o, _, _ in held.get(i, []) if o]
        if not opened:
            if rows is None:
                rows = _claude_rows([x for x in {tid, *(h[3] for hs in held.values() for h in hs)} if x])
            r = given.get(i)
            due = r is not None and not any(answers(c, m, r.get("ts", 0), {tid, r.get("thread")} - {""}) for c in rows)
            due = due or any(not any(answers(c, m, since, {tid, th, (r or {}).get("thread")} - {"", None}) for c in rows)
                             for _, _, since, th in held.get(i, []))
            if not due:
                continue
        out.append({"id": i, "from": sender(m), "ts": m.get("ts", 0), "text": str(m.get("text") or "")[:OWED_TEXT],
                    "tasks": opened, "done": [n for n, o, _, _ in held.get(i, []) if not o]})
    return sorted(out, key=lambda x: x["ts"])


def owed_who(o: dict) -> str:
    """Who an owed message is from, in a line: "the user", else "agent <name>"."""
    return "the user" if o["from"] == "user" else f"agent {o['from']}"


def owed_line(items: list[dict]) -> str:
    """`wb status`'s line for what the conversation owes; "" for nothing (no line at all)."""
    if not items:
        return ""
    each = ", ".join(f"{o['id']} ({owed_who(o)}" + (f"; when {', '.join(o['tasks'])} ends" if o["tasks"] else "") + ")"
                     for o in items)
    return f"owed: {each}: answer each with `wb chat reply --to <id>` (wb chat owed lists them)"


def owed_note(task) -> str:
    """The line a task's notice ends with while a message it records is owed (`owed_list`), so
    whoever owns the task when it wakes (after a compaction, a /clear, a crash, an adoption)
    answers it; "" for none."""
    if not task.spec.get("chat"):
        return ""
    items = [o for o in owed_list("", [task]) if task.name in o["tasks"]]
    if not items:
        return ""
    ids = " ".join(f"--to {o['id']}" for o in items)
    whom = ", ".join(f"{o['id']} ({owed_who(o)})" for o in items)
    return (f"\n\nAsked from the web chat: {whom} waits for this work's outcome; once it ends, "
            f"answer with `wb chat reply {ids} --text \"…\"`.")


# ---- threads (#1702, 2026-12-03): the roster of orchestrator conversations ----
# The chat was one conversation per machine with one listener; with several sessions, two drivers
# and outside callers, nothing named the conversation a row belongs to (#1694, the threads plan).
# A thread is one orchestrator conversation: chat/threads.jsonl, append-only through
# store.append_jsonl (no lock of its own), rows `{kind: open|alias|attach|standby|close, thread,
# driver, session, pid, start, machine, cwd, repo, events?, events_start?, follows?, title?,
# headless?, by?, ts}`; a thread's record is their fold (`threads`).
# - Claude Code: the process lineage. Thread `claude:<first session id>` (the first the process's
#   ledger, claude-sessions/<CLAUDE_PID>, holds); /clear's new id in that process is an `alias`
#   (the same thread), `claude --resume <id>` in a new process an `attach`; a fresh `claude` or a
#   `--fork-session` (a new id in a new process) opens one. The mod registers (`wb chat thread`)
#   when workbench mode is on and its process has a new session id, or its `wb events` child a new
#   pid, and writes `standby` when the mode goes off. The mod's random listener key is no thread id.
# - OpenCode: one root `ses_` id (a subagent's session is its root's, store.opencode_root), thread
#   `opencode:<root>`; /new is a new thread whose `follows` names the old one. Only a Workbench-agent
#   session registers (the plugin's `typed`), and `standby` when it leaves the agent.
# A row written without a thread (before 2.6.3, or by no registered session) is the default
# conversation's.
THREADS = "threads.jsonl"
# `profile`, `opened_via` and `opened_key`: a sandboxed conversation's (the plan's 4.1, 2026-12-07), the
# conversation's own and never a process's, so a fold over any later row keeps them (sandboxed, sandbox_may)
THREAD_FIELDS = ("session", "pid", "start", "pidns", "events", "events_start", "machine", "cwd", "repo", "follows",
                 "title", "headless", "by", "dispatch", "created", "profile", "opened_via", "opened_key")
PROCESS_FIELDS = ("events", "events_start", "headless", "by")  # the process's, not the conversation's
# A host gone from a thread wb runs again (#1748): a `dispatch` row drops the last process's pid
# (and its `pidns`: an unknown namespace would say nothing of the next host's either, #2040)
HOST_FIELDS = ("pid", "start", "pidns", "events", "events_start")
# A thread `wb chat thread attach` stood by (no pid: no terminal has registered yet) is held for
# the terminal this long; after it, with no host, wb runs it again (#1748: the resume still launching)
STANDBY_GRACE = 120
# ... and for as long as the `wb attach` that stood it by still waits for wb's turn to end, its row's
# `attaching` {pid, start}: a turn followed past STANDBY_GRACE let the stand-by lapse under it, and the
# messages sent meanwhile ran in wb's next turn instead of the terminal's (#1770, 2026-12-04)


def _repo(cwd: str) -> str:
    """The repository holding ``cwd`` (the nearest directory up with a `.git`), else ""."""
    try:
        d = Path(cwd).resolve()
    except (OSError, RuntimeError, ValueError):
        return ""
    for p in (d, *d.parents):
        if (p / ".git").exists():
            return str(p)
    return ""


def _own_repo(path: str) -> str:
    """_repo, but a home kept in git (dotfiles, `git init` in ~) is no repository of a path
    below it, as cli.init_repo's #684 rule has it: "" there (#1775, 2026-12-04)."""
    r = _repo(path)
    return "" if r and r != os.path.realpath(path) and Path.home().resolve().is_relative_to(r) else r


def threads(live: bool = True) -> list[dict]:
    """Every thread, oldest first, as its rows fold: `{thread, driver, session (the newest),
    sessions, pid, start, machine, cwd, repo, events?, events_start?, follows?, title?, headless?,
    by?, state: on|standby|closed, opened, ts}`, and with ``live`` whether it can take a message
    now (`live`, _thread_live)."""
    recs: dict[str, dict] = {}
    for r in store.thread_rows():
        t = recs.get(r["thread"])
        if t is None:
            t = recs[r["thread"]] = {"thread": r["thread"], "driver": r["thread"].partition(":")[0],
                                     "sessions": [r["thread"].partition(":")[2]], "opened": r.get("ts")}
        if r["session"] not in t["sessions"]:
            t["sessions"].append(r["session"])
        if r["kind"] in ("open", "attach", "dispatch"):
            # a process's own: an attach's process never inherits the last one's (a scheduled
            # run's `by`, its `headless`, its `wb events` child: the review of #1702, 2026-12-03);
            # wb taking a thread back from a gone host (`dispatch`, #1748) drops that host too
            for k in (*PROCESS_FIELDS, *(HOST_FIELDS if r["kind"] == "dispatch" else ())):
                t.pop(k, None)
        t.update({k: r[k] for k in THREAD_FIELDS if k in r})
        if r["kind"] == "standby" and isinstance(r.get("attaching"), dict):  # its own row's alone (#1770)
            t["attaching"] = r["attaching"]
        else:
            t.pop("attaching", None)
        t["state"] = {"standby": "standby", "close": "closed"}.get(r["kind"], "on")
        t["ts"] = r.get("ts")
    out = list(recs.values())
    if live and out:
        # the listener only for an OpenCode or Antigravity thread's sake: with no thread at all (every user
        # before 2.6.3, a session not in workbench mode) nothing more is read
        lst = listener() if any(t["driver"] in ("opencode", "agy") and t["state"] == "on" for t in out) else None
        for t in out:
            t["live"] = _thread_live(t, lst)
        # one Claude Code process runs one conversation: of two threads that name it (rows from
        # before thread_register stood the other by), only the newest can take a message. Only
        # those a process runs: a headless one wb runs names none, and every one shared the key
        # (None, None), so a second New chat made the first read-only (#1794, 2026-12-04)
        newest: dict[tuple, dict] = {}
        for t in out:
            if t["live"] and t["driver"] == "claude" and t.get("pid") and not dispatched(t):
                k = (t.get("pid"), t.get("start"))
                if k in newest:
                    older, t = sorted((newest[k], t), key=lambda x: x.get("ts") or 0)
                    older["live"] = False
                newest[k] = t
    return out


def _thread_live(t: dict, lst: dict | None) -> bool:
    """Whether thread ``t`` can take a message now (#1702). Claude Code: its process runs (pid and
    start), in workbench mode (no `standby` since), with its `wb events` child running. OpenCode:
    its server runs and either holds the listener's claim for the thread's session, or its fresh
    beat says a TUI shows the session now (`shown`, the shown-now window of #1696: a session a TUI
    showed once, and no longer, never counts). A thread of another machine's can't be judged from
    here: not live, so a shared state directory never turns two machines' one thread each into two."""
    if t.get("state") != "on" or t.get("machine") not in (None, store.machine()):
        return False
    if dispatched(t):  # wb starts its turn (#1710): while a turn runs, or one ran in IDLE_HOURS
        from . import headless
        return headless.running(t["thread"]) or \
            time.time() - max(headless.last_active(t["thread"]), float(t.get("opened") or 0)) < headless.IDLE_HOURS * 3600
    if not _alive(t.get("pid"), t.get("start")):
        return False
    if t["driver"] == "claude":
        return bool(t.get("events")) and _alive(t["events"], t.get("events_start"))
    if t["driver"] == "agy":
        return True
    return _opencode_shown(t, lst)


def _stoppable(t: dict) -> bool:
    """Whether thread ``t``'s turn can be stopped by its host now: live (_thread_live), or its host
    running here though no TUI shows it, an OpenCode session whose turn runs on in the server after
    its TUI moved to another or closed: the plugin stops any root it hosts, and a Stop of it was
    404, or a project's Stop went to another conversation (the interrupt's fifteenth review,
    2026-12-05). A dispatched one is wb's (headless.kill), judged by live."""
    if t.get("live"):
        return True
    if t.get("state") != "on" or t.get("machine") not in (None, store.machine()) or dispatched(t) \
            or not _alive(t.get("pid"), t.get("start")):
        return False
    return t["driver"] != "claude" or (bool(t.get("events")) and _alive(t["events"], t.get("events_start")))


def _opencode_shown(t: dict, lst: dict | None) -> bool:
    """Whether OpenCode thread ``t``'s server holds the listener's claim for its session, or its
    fresh beat says a TUI shows the session now (`shown`, #1696)."""
    if lst and lst.get("tool") == "opencode" and lst.get("pid") == t.get("pid") \
            and lst.get("session") in (t.get("sessions") or [t.get("session")]):
        return True
    row = (store.beat_of(t.get("pid")) or {}).get("sessions", {}).get(t.get("session"))
    return isinstance(row, dict) and row.get("shown") is True


def live_threads() -> list[dict]:
    """The threads that can take a message now."""
    return [t for t in threads() if t["live"]]


def threads_shown() -> bool:
    """Whether the API serves the threads' stamps: while two or more threads can take a message,
    or one that wb runs headless (_shown). With at most one (one session, the GPU-only user's case)
    every reply reads byte for byte as it did before threads, `thread` and the tasks' `repo` left
    out (the GPU-only guarantee, #1694)."""
    return _shown(live_threads())


def _shown(live: list[dict]) -> bool:
    """Whether the threads' stamps and list are served, with ``live`` the threads that can take a
    message: two or more, or one wb runs headless (#1713: a conversation the user started from the
    page, or an agent's, #1710, runs in no terminal, so the page's list is the one place it shows,
    with its resume and spend). A GPU-only user has none of those: the guarantee holds."""
    return len(live) >= 2 or any(dispatched(t) for t in live)


def unstamped(row: dict) -> dict:
    """``row`` as before threads: no `thread`, nor on its receipt (`received`). A message to the
    driver keeps its own: that is its address, never a stamp (#1704), written only by a send that
    named a conversation or a project (#1709) or a page that sent it to one of two or more."""
    if not isinstance(row, dict):
        return row
    out = {k: v for k, v in row.items() if k != "thread" or _inbound(row)}
    if isinstance(out.get("received"), dict) and "thread" in out["received"]:
        out["received"] = unstamped(out["received"])
    return out


def _thread_row(kind: str, tid: str, fields: dict, recs: dict | None = None, after: float | None = None) -> dict:
    """Append a row of thread ``tid``'s. Given ``recs`` (the roster before it), a Claude Code
    process's registration stands by every other thread still on in that process: one process runs
    one conversation, and an in-process /resume to an older thread left the one it came from on,
    two live threads for one session (the review of #1702, 2026-12-03). An OpenCode server hosts
    many: never. ``after``: a time its `ts` is made later than (store.append_jsonl's)."""
    row = store.append_jsonl(chat_dir() / THREADS, {"kind": kind, "thread": tid,
                                                   **{k: v for k, v in fields.items() if v not in (None, "", False)},
                                                   "ts": store.now()}, after=after)
    if recs and fields.get("driver") == "claude":
        for o in recs.values():
            if o["thread"] != tid and o["driver"] == "claude" and o.get("state") == "on" \
                    and (o.get("pid"), o.get("start"), o.get("machine")) == (fields["pid"], fields["start"], fields["machine"]):
                _thread_row("standby", o["thread"], {k: o.get(k) for k in THREAD_FIELDS if k != "follows"} | {"driver": "claude"})
    return row


def thread_register(driver: str, session: str, pid: int, events: int | None = None, cwd: str | None = None,
                    follows: str | None = None, title: str | None = None, headless: bool = False,
                    by: str | None = None) -> tuple[str, str]:
    """Register the conversation a host runs (`wb chat thread`): (its thread, what was written:
    `open`, `alias`, `attach`, or `same` for nothing new). ``pid``: the Claude Code process, or
    the OpenCode server; ``events``: Claude Code's `wb events` child; ``follows``: the session an
    OpenCode /new left (the thread it was). ValueError for a malformed session or pid. The thread
    takes the host report kept under the listener key it holds (hosts_adopt)."""
    tid, kind = _thread_register(driver, session, pid, events, cwd, follows, title, headless, by)
    with contextlib.suppress(OSError):  # a hosts.json unreadable or unwritable never fails the registration
        hosts_adopt(tid)
    return tid, kind


def _thread_register(driver: str, session: str, pid: int, events: int | None, cwd: str | None,
                     follows: str | None, title: str | None, headless: bool, by: str | None) -> tuple[str, str]:
    if driver not in ("claude", "opencode", "agy"):
        raise ValueError("the driver is claude, opencode or agy")
    if driver == "opencode":
        session = store.opencode_root(session) if store.SESSION_RE.fullmatch(session or "") else session
    if not store.SESSION_RE.fullmatch(session or "") or not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        raise ValueError("a session id and a pid")
    start = _started(pid)
    cwd = cwd or os.getcwd()
    fields = {"driver": driver, "session": session, "pid": pid, "start": start,
              **({"pidns": ns} if (ns := store.pidns()) else {}),
              "machine": store.machine(),
              "cwd": cwd, "repo": _repo(cwd), "title": (title or "")[:200], "headless": headless, "by": by}
    if driver == "claude" and events:
        fields.update(events=events, events_start=_started(events))
    rows = store.thread_rows()
    recs = {t["thread"]: t for t in threads(live=False)}
    if driver == "claude":
        store.note_claude_session(session, str(pid))
        mine = store.claude_sessions(pid, start=start)
    else:
        mine = [session]
    tid = store.thread_of(session, rows)
    t = recs.get(tid)
    # a sandboxed conversation is never a terminal's (4.1, 2026-12-07): one that registered its
    # session (`opencode -s`) was its live host, so its messages went to that host's open.json and
    # ran unsandboxed; one following it (`/new` there) would read as its successor
    if sandboxed(t) or (follows and sandboxed(recs.get(store.thread_of(follows, rows)))):
        raise ValueError("a sandboxed conversation runs only in its sandbox: no terminal registers or follows it")
    same = t is not None and t.get("pid") == pid and t.get("start") == start and t.get("machine") == store.machine() \
        and not store.other_pidns(t)
    if t is None:
        # an earlier session of this process's (its ledger) is a thread this process runs: /clear.
        # The newest first: after a /resume inside the process its current thread is the resumed
        # one, never the ledger's first (the review of #1702, 2026-12-03)
        own = None
        for s in reversed(mine):
            o = recs.get(store.thread_of(s, rows))
            if s != session and o and o["driver"] == driver and o.get("pid") == pid and o.get("start") == start \
                    and not store.other_pidns(o):
                if o.get("dispatch"):
                    # a conversation wb opened for a token, taken over here (wb attach): the
                    # user's /clear or in-process /resume after it is the user's own, never the
                    # token's, or its next send resumed the user's conversation headless (#1774,
                    # 2026-12-04). wb can't tell the two apart: either is a thread of its own, and
                    # the token's is wb's again at once (_handed_back), so its next send runs its own
                    own = o
                    break
                return o["thread"], _thread_row("alias", o["thread"], fields, recs)["kind"]
        tid = f"{driver}:{(mine or [session])[0]}"
        if own or (recs.get(tid) or {}).get("dispatch"):
            tid = f"{driver}:{session}"  # the ledger's first is the token's thread itself (#1774)
        if f := store.thread_of(follows, rows) if follows else "":
            fields["follows"] = f
        if tid in recs and _owned_elsewhere(recs[tid], pid, start):
            # the ledger's first thread taken by a `claude --resume` in another process that still
            # runs: this process's new conversation is a thread of its own, never taken back, or
            # the thread's pid flapped between the two at each /clear (the review, 2026-12-03)
            tid = f"{driver}:{session}"
        # the ledger's first id already a thread (resumed here before the mode was on): it goes on
        row = _thread_row("attach" if tid in recs else "open", tid, fields, recs)
        if own:
            _handed_back(own, row["ts"])
        return tid, row["kind"]
    if not same or t.get("state") != "on" or (driver == "claude" and t.get("events") != fields.get("events")):
        # another process (`claude --resume`: it takes the thread, its newest process), back in
        # the mode, a new child
        return tid, _thread_row("attach", tid, fields, recs)["kind"]
    if t.get("session") != session:
        return tid, _thread_row("alias", tid, fields, recs)["kind"]
    return tid, "same"


def _handed_back(o: dict, after: float) -> None:
    """Token thread ``o``, which the terminal that registered a conversation of the user's has
    left (#1774), as wb's again: a `dispatch` row with no host (as headless.redispatch writes),
    later than that registration's. Only stood by, its host's process still ran, so while that
    terminal stayed open a send naming it waited there for a conversation it no longer shows, and
    one naming its project went to the user's new one (the second review, 2026-12-04). A thread
    wb's own tmux host runs keeps that host, whose pane the user is in now: its next turn waits
    for that Claude Code to exit, as one in a terminal did. A closed one stays closed."""
    from . import headless
    if o.get("state") == "closed" or headless.tmux_hosted(o):
        return
    _thread_row("dispatch", o["thread"], {k: o.get(k) for k in THREAD_FIELDS if k not in ("follows", *HOST_FIELDS)}
                | {"driver": o["driver"], "headless": True}, after=after)


def _owned_elsewhere(t: dict, pid: int, start) -> bool:
    """Whether thread ``t`` is on in another process of this machine's that still runs."""
    return (t.get("state") == "on" and (t.get("pid"), t.get("start")) != (pid, start)
            and t.get("machine") in (None, store.machine()) and not store.other_pidns(t)
            and _alive(t.get("pid"), t.get("start")))


def thread_mark(kind: str, driver: str, session: str, pid: int | None = None) -> str:
    """A `standby` (workbench mode off) or `close` row for the thread session ``session`` is in,
    when that thread is on and, given ``pid``, run by it: its id, else ""."""
    if kind not in ("standby", "close"):
        raise ValueError(kind)
    if driver == "opencode" and store.SESSION_RE.fullmatch(session or ""):
        session = store.opencode_root(session)
    tid = store.thread_of(session)
    t = next((x for x in threads(live=False) if x["thread"] == tid), None)
    if not t or t.get("state") == "closed" or (kind == "standby" and t.get("state") != "on") \
            or (pid is not None and t.get("pid") != pid):
        return ""
    _thread_row(kind, tid, {k: t.get(k) for k in THREAD_FIELDS if k != "follows"} | {"driver": t["driver"]})
    return tid


# The page's list of conversations (#1703, 2026-12-03): with two or more that can take a message,
# the state's `threads`, each `{thread, title, repo, driver, status, live, listens?, muted?,
# resume?, headless?, spend_usd?}` (`resume`, the command that continues it in a terminal, every
# one's, #1711; `headless` one wb runs, `spend_usd` what wb's turns in it cost, #1710), the
# live ones first, then by when each opened; a thread that can't take a message now is listed
# only while a row of its is in the state's messages, so its history can still be opened. Its
# `status`, the one thing it waits on, first that holds: `terminal` (a dialog waits there: a notice
# of its own still open, or the listener's claim waiting), `working` (the listener mid-turn, a
# headless turn running, or a task of its own running), `gpu` or `api` (a task of its own queued for the GPU or an API slot),
# `you` (nothing running: its next move is the user's); `gone` for one that can't take a message.
THREAD_STATUS = ("terminal", "working", "gpu", "api", "you", "gone")
TITLE_MAX = 200
MUTES = "mutes.jsonl"  # chat/: `{thread, muted, ts}`, the page's Mute; a thread's newest row stands


def row_thread(r: dict) -> str:
    """The conversation a row belongs to: its own `thread`, else (the user's or an agent's
    message) the receiving conversation's, its receipt's; "" for none."""
    t = r.get("thread") or ((r.get("received") or {}).get("thread") if isinstance(r.get("received"), dict) else "")
    return t if isinstance(t, str) else ""


def _listens_in(t: dict, lst: dict | None) -> bool:
    """Whether listener claim ``lst`` is thread ``t``'s: the Claude Code mod's names its process
    (`parent`) and its `wb events` child (`pid`), never the conversation (its session is the mod's
    own key); OpenCode's and Antigravity's name the host pid and the session."""
    if not lst or t.get("machine") not in (None, store.machine()):
        return False
    if t["driver"] in ("opencode", "agy"):
        return lst.get("tool") == t["driver"] and lst.get("pid") == t.get("pid") and lst.get("session") in t["sessions"]
    return lst.get("tool") not in ("opencode", "agy") and (
        (isinstance(lst.get("parent"), int) and lst["parent"] == t.get("pid"))
        or (bool(t.get("events")) and lst.get("pid") == t.get("events")))


def thread_title(t: dict) -> str:
    """A thread's name on the page: the title it registered, else OpenCode's own session title
    (its server's beat), else the repository's name (or the directory's) and a short id. A
    sandboxed conversation's is the fixed "sandbox: <profile>", never cut from anyone's words nor
    OpenCode's own title (4.1, 2026-12-07)."""
    if name := sandboxed(t):
        return f"sandbox: {name}"
    title = t.get("title") or ""
    if not title and t["driver"] == "opencode":
        row = ((store.beat_of(t.get("pid")) or {}).get("sessions") or {}).get(t.get("session"))
        title = row.get("title") if isinstance(row, dict) and isinstance(row.get("title"), str) else ""
    if title:
        return title[:TITLE_MAX]
    name = Path(t.get("repo") or t.get("cwd") or "").name or story.DRIVERS[story.driver_of(t["driver"])]["who"]
    return f"{name} · {t['thread'].partition(':')[2].removeprefix('ses_')[:6]}"


def thread_list(roster: list[dict], lst: dict | None, rows: list[dict], tasks: list[dict]) -> list[dict]:
    """The state's `threads` (above): ``roster`` as `threads()` folds it, ``lst`` the listener,
    ``rows`` the state's messages, ``tasks`` its open tasks (with their `thread`)."""
    from . import headless
    now, quiet = store.now(), muted_threads()
    had = {row_thread(r) for r in rows} - {""}
    # a dialog still up in that conversation's terminal: a notice the terminal hasn't settled (the
    # thread leaves a settled one out) and not stale (one whose session died with it up, ASK_STALE)
    asking = {r["thread"] for r in rows if r.get("from") == "notice" and isinstance(r.get("thread"), str)
              and now - (r.get("ts") or 0) < ASK_STALE}
    out = []
    for t in roster:
        if not t.get("live") and t["thread"] not in had:
            continue
        # only a thread that can take a message listens: the claim names a process, and a thread
        # that process stood by (an in-process /resume) or a dead one whose pid came back matches it
        # too, which kept the composer in a conversation nothing reads (the review, #1703, 2026-12-03)
        listens = bool(t.get("live")) and _listens_in(t, lst)
        mine = [k for k in tasks if k.get("thread") == t["thread"]]
        queued = next((k for k in mine if k.get("phase") == "queued"), None)
        head = headless.extra(t)  # a headless conversation wb runs (#1710): its spend
        status = ("gone" if not t.get("live")
                  else "terminal" if t["thread"] in asking or (listens and _waiting_fact(lst))
                  else "working" if (listens and lst.get("busy")) or any(k.get("phase") in ("running", "testing") for k in mine)
                  or (head and headless.running(t["thread"]))
                  else ("api" if queued.get("via") == "api" else "gpu") if queued
                  else "you")
        # every conversation's way back into it in a terminal (#1711), not a headless one's alone
        back = attach_command(t)
        out.append({"thread": t["thread"], "title": thread_title(t), "repo": str(t.get("repo") or ""),
                    "driver": t["driver"], "status": status, "live": bool(t.get("live")),
                    **({"listens": True} if listens else {}), **({"muted": True} if t["thread"] in quiet else {}),
                    **({"resume": back} if back else {}), **head,
                    **({"profile": p} if (p := sandboxed(t)) else {})})  # only to a caller that may see it (snapshot)
    order = {t["thread"]: (not t.get("live"), t.get("opened") or 0) for t in roster}
    return sorted(out, key=lambda x: order[x["thread"]])


def muted_threads() -> set[str]:
    """The conversations the page muted (chat/mutes.jsonl: a thread's newest row stands)."""
    on: dict[str, bool] = {}
    for r in store.read_jsonl(chat_dir() / MUTES)[0]:
        if isinstance(r, dict) and isinstance(r.get("thread"), str) and isinstance(r.get("muted"), bool):
            on[r["thread"]] = r["muted"]
    return {t for t, m in on.items() if m}


def mute(tid: str, muted: bool, by: str | None = None) -> bool:
    """The page's Mute (POST /api/thread): no push for thread ``tid``'s news while ``muted``, nor
    its unread in the page's title. Through store.append_jsonl, no lock of its own. False for a
    thread the roster doesn't know. ``by``: who asked, for the operator's log (a change is a line,
    a repeat is not)."""
    if not (isinstance(tid, str) and store.THREAD_RE.fullmatch(tid)) or not isinstance(muted, bool) \
            or tid not in {r["thread"] for r in store.thread_rows()}:
        return False
    if (tid in muted_threads()) != muted:
        store.append_jsonl(chat_dir() / MUTES, {"thread": tid, "muted": muted, "ts": store.now()})
        console.say(SRC, f"conversation {'muted' if muted else 'unmuted'}", thread=_said(tid),
                    by=_said(by) if by else None)
    return True


def writer_thread() -> str:
    """The thread of the conversation writing a row from this process (#1702): Claude Code's Bash
    by its CLAUDE_CODE_SESSION_ID (else any id its process's ledger holds), an OpenCode session's
    by its root, an Antigravity session's by its conversation id; "" for anyone else, or a
    conversation never registered."""
    kind = store.caller_kind()
    if kind == "opencode":
        return store.thread_of(store.opencode_session())
    if kind == "agy":
        return store.thread_of(store.agy_session())
    if kind != "claude":
        return ""
    rows = store.thread_rows()
    if tid := store.thread_of(os.environ.get("CLAUDE_CODE_SESSION_ID", ""), rows):
        return tid
    pid = os.environ.get("CLAUDE_PID", "")
    if not pid.isdigit() or not rows:
        return ""
    for s in reversed(store.claude_sessions(int(pid), start=_started(int(pid)))):
        if tid := store.thread_of(s, rows):
            return tid
    return ""


def stamp(explicit: str | None = None) -> dict:
    """`{thread}` for a row this process writes: ``explicit`` (a host's `--thread`), else the
    writer's (writer_thread); {} for none."""
    tid = explicit if explicit and store.THREAD_RE.fullmatch(explicit) else writer_thread()
    return {"thread": tid} if tid else {}


# ---- where a send that names a project or a conversation goes (#1709, 2026-12-03) ----
# An outside agent (Hermes, a script, another driver used as a client) named its project only in
# its words ("In ~/src/app: …"), and its request went to whichever session listened, in whatever
# project. A send may now carry `repo` (an absolute path) or `thread` (a conversation's id), and
# `route` decides, at send time, where it goes; the send's answer says so (`route_view`): `{thread,
# routed: thread|listener|headless, resume}`, additive (the API stays 1). Delivering a row stamped
# with a thread into that conversation alone is the hosts' (#1704); here only the choice.
ROUTED = ("thread", "listener", "headless")
REPO_MAX = 4096  # characters of a send's `repo`, and of a token's scope's
REPOS_MAX = 20   # repositories one token's scope names
LENT_MAX = 50    # conversations one token is lent


class RouteRefused(ValueError):
    """A send's `repo` or `thread` it may not have: the answer's status, its line and its code
    (None: the status's own, ERROR_CODES)."""

    def __init__(self, status: int, why: str, code: str | None = None):
        super().__init__(why)
        self.status, self.code = status, code


def named_repo(path) -> str:
    """The repository a send's or a scope's ``path`` names: the nearest one up from it (a
    subdirectory names its repository), else the path itself, resolved. RouteRefused (400) for one
    not absolute (`~` allowed)."""
    if not (isinstance(path, str) and 0 < len(path) <= REPO_MAX and "\0" not in path):
        raise RouteRefused(400, f"repo is an absolute path, at most {REPO_MAX} characters")
    p = Path(path).expanduser()
    if not p.is_absolute():
        raise RouteRefused(400, "repo is an absolute path (the project's directory)")
    return _repo(str(p)) or os.path.realpath(p)


def _where(t: dict) -> str:
    """The project a thread runs in: its repository, else its directory."""
    return str(t.get("repo") or (os.path.realpath(t["cwd"]) if isinstance(t.get("cwd"), str) and t["cwd"] else ""))


def _within(path: str, scopes) -> bool:
    """Whether ``path`` is one of the directories ``scopes`` names, or under one."""
    return bool(path) and any(path == s or path.startswith(s.rstrip("/") + "/") for s in scopes)


def token_scopes(rec: dict | None) -> list[str]:
    """The repositories a token reaches (`repos` in its chat-agents.json entry, `wb server token add
    --repo`); [] for every one."""
    got = rec.get("repos") if isinstance(rec, dict) else None
    return [s for s in got if isinstance(s, str) and s.startswith("/")] if isinstance(got, list) else []


def _created(t: dict, name: str | None) -> bool:
    """Whether token ``name``'s request opened thread ``t`` (`by`, the headless thread #1710 starts
    for it; `dispatch`, which a terminal's attach keeps, #1748). A reserved name (`schedule` among
    them) never matches: `by: "schedule"` is a fire's."""
    return bool(name) and name not in AGENT_RESERVED and name in (t.get("by"), t.get("dispatch"))


def _active_at(t: dict, idx: dict) -> tuple:
    """How recently thread ``t`` was active, to pick the newest of several: its newest row's time,
    else its roster's newest; then when it opened, then its id (one answer every time). A host's note
    (`note`: a driver change's) is no activity: setting an idle conversation's model made it the
    newest, and the next send or Stop by repo went there (the driver's fifth review, 2026-12-05).
    The index keeps each thread's newest row that isn't one (`active`), however many notes came
    after: twenty in a row hid a look-back's worth (the driver's twenty-fourth review)."""
    o = (idx.get("active") or {}).get(t["thread"])
    r = _row_at(o) if o is not None else None
    num = lambda v: float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0  # noqa: E731
    return max(num((r or {}).get("ts")), num(t.get("ts"))), num(t.get("opened")), t["thread"]


def resume_command(t: dict | None) -> str | None:
    """The command that opens thread ``t`` in a terminal: `cd <its project> && claude --resume
    <its newest session>`, `opencode -s <its root session>`, or `agy -r <its conversation>`;
    None for none."""
    if not t or sandboxed(t):  # a terminal would run a sandboxed conversation unsandboxed (4.1, 2026-12-07)
        return None
    sid = t.get("session") if t["driver"] in ("claude", "agy") else t["thread"].partition(":")[2]
    if not (isinstance(sid, str) and store.SESSION_RE.fullmatch(sid)):
        return None
    cmd = (f"opencode -s {sid}" if t["driver"] == "opencode"
           else f"agy -r {sid}" if t["driver"] == "agy"
           else f"claude --resume {sid}")
    where = _where(t)
    return f"cd {shlex.quote(where)} && {cmd}" if where else cmd


def attach_command(t: dict | None) -> str | None:
    """How thread ``t`` is opened in a terminal, as a send's answer, the lists and the page say it
    (#1748): `cd <its project> && wb attach` for one wb opened for an agent (`dispatch`), which
    stands wb's turns by and waits for the running one first (two `claude --resume` writers fork a
    conversation without a word, E15); else resume_command's."""
    if sandboxed(t):  # never opened in a terminal: no `attach` text anywhere (4.1, 2026-12-07)
        return None
    if isinstance(t, dict) and t.get("dispatch") and (where := _where(t)):
        return f"cd {shlex.quote(where)} && wb attach"
    return resume_command(t)


# What an agent learns of a conversation wb opened for it (#1748, the scenario's "Hermes relays
# `say` as written"): thread_state. `state`, the first that holds: `running` (a turn runs or is held
# to run, or a task of its runs or queues), `waiting` (a dialog is up in its terminal), `interrupted`
# (its last turn a restart or a crash cut), `terminal` (taken over at the computer), `done`.
THREAD_STATES = ("running", "waiting", "interrupted", "terminal", "done")
SAY = {"running": "Working on it in {where}{tasks}. At your computer: {attach}",
       "waiting": "Waiting for an answer at the computer in {where}. At your computer: {attach}",
       "interrupted": "Cut off by a restart in {where}: send anything to carry on. At your computer: {attach}",
       "terminal": "Taken over at the computer in {where}: your messages go to that terminal.",
       "done": "Done for now in {where}{tasks}. Send more to carry on, or at your computer: {attach}"}
SAY_NEW = "New project {where}. "
# A sandboxed conversation's (4.1, 2026-12-07): no way in at the computer (attaching would run it
# unsandboxed), and no project path: its agent runs in an empty scratch directory, never the origin
SAY_SANDBOX = {"running": "Working on it in sandbox: {profile}.",
               "waiting": "Working on it in sandbox: {profile}.",
               "interrupted": "Cut off by a restart in sandbox: {profile}: send anything to carry on.",
               "terminal": "Working on it in sandbox: {profile}.",
               "done": "Done for now in sandbox: {profile}. Send more to carry on."}


def thread_state(t: dict) -> dict:
    """Thread ``t``'s state for the agent that sent to it (#1748): `{thread, state, host: wb|terminal,
    live, tmux?, created?, attach, say, since, tasks: [{name, phase}], spend_usd}`. `say`: one
    sentence for the agent to relay as written, the way in at the computer in it. A Claude
    conversation wb runs in tmux (`tmux`: its session) is wb's, `waiting` while its pane shows a
    dialog, `running` while it shows a turn or its mod has a message of it unended."""
    from . import headless
    tid = t["thread"]
    # Claude live in tmux (#1748's PR 5): its Claude Code is the registered host, but wb's, with
    # nobody necessarily at it; what its pane shows says whether a dialog waits or a turn runs
    pane = headless.screen(headless.pane_text(name)) if (name := headless.tmux_hosted(t)) else ""
    hosted = live_host(t) and not name
    tasks = headless.tasks_of(tid)
    began = headless.turn_began(tid)
    # a message waiting for wb's turn, or for the tmux host's mod; one that host took and hasn't ended
    held = ((not hosted and dispatched(t)) or bool(name)) and bool(headless.waiting(tid))
    if held and not name and began is None:
        # held with no driver to take it (one killed before its ack, a start that failed): it read
        # `running` with nothing running (#1802, 2026-12-04); a turn starts now (headless.start,
        # recover first), else it is no turn's
        with contextlib.suppress(OSError, ValueError):
            headless.start(tid)
        held = headless.running(tid) or (headless.thread_dir(tid) / "turn.json").exists()
    taken = bool(name) and bool(headless._taken_open(tid, float(headless.host_record(tid).get("ts") or 0)))
    now = store.now()
    asking = (hosted or bool(name)) and any(r.get("from") == "notice" and r.get("thread") == tid
                                            and now - (r.get("ts") or 0) < ASK_STALE
                                            for r in thread(100, keep=lambda r: r.get("from") == "notice", stamps=True))
    ran = headless.turns(tid)
    # a dialog in its tmux pane, a notice of its host's, or its service turn's ask or form (#1748)
    if pane == "waiting" or (name and asking) or (began is not None and headless.asking(tid)):
        state = "waiting"
    elif began is not None or held or taken or pane == "running" \
            or any(k["phase"] in ("running", "testing", "queued") for k in tasks):
        state = "running"
    elif hosted and asking:
        state = "waiting"
    elif ran and ran[-1].get("outcome") == "interrupted":
        state = "interrupted"
    elif hosted:
        state = "terminal"
    else:
        state = "done"
    attach = attach_command(t) or ""
    where = _where(t)
    shown = _tilde(where)
    quick = f"cd {shown} && wb attach" if t.get("dispatch") and shlex.quote(shown.removeprefix("~/")) == \
        shown.removeprefix("~/") else attach
    busy = [k for k in tasks if k["phase"] in ("running", "testing")]
    count = (f" ({len(busy)} task{'s' if len(busy) != 1 else ''} running)" if state == "running" and busy
             else f" ({len(tasks)} task{'s' if len(tasks) != 1 else ''} open)" if state == "done" and tasks else "")
    say = (SAY_NEW.format(where=shown) if t.get("created") else "") + SAY[state].format(where=shown, tasks=count,
                                                                                       attach=quick)
    ends = [float(r["end"]) for r in ran if isinstance(r.get("end"), (int, float))]
    since = began if began is not None else max(ends) if ends else float(t.get("ts") or t.get("opened") or now)
    if profile := sandboxed(t):
        # C3's words (2026-12-06): `profile` at the top level and no `attach`; a terminal never
        # hosts one (registration is refused), so `terminal` and `tmux` can't be
        return {"thread": tid, "state": state, "profile": profile, "host": "wb", "live": _thread_live(t, listener()),
                "say": SAY_SANDBOX[state].format(profile=profile), "since": round(since, 3), "tasks": tasks,
                "spend_usd": headless.spend(tid)}
    return {"thread": tid, "state": state, "host": "terminal" if hosted else "wb",
            "live": _thread_live(t, listener()), **({"tmux": name} if name else {}),
            **({"created": True} if t.get("created") else {}),
            "attach": attach, "say": say, "since": round(since, 3), "tasks": tasks,
            "spend_usd": headless.spend(tid)}


def thread_state_for(tid: str, agent: str | None, delegate: str | None = None, flag: bool = False) -> dict | None:
    """GET /api/thread/state's answer: thread ``tid``'s state, for the user any thread the roster
    knows, for an agent only one wb opened for it or the user lent it; None otherwise, as for none
    (an id another's conversation has never leaks). A sandboxed one only as sandbox_may lets
    ``agent``, ``delegate`` and a request with ``flag`` (`profiles=1`) see it."""
    t = thread_record(tid) if isinstance(tid, str) and store.THREAD_RE.fullmatch(tid) else None
    if t is None or not sandbox_may(t, agent, delegate, flag):
        return None
    if agent is not None and not (_created(t, agent) or tid in ((agent_tokens().get(agent) or {}).get("threads") or [])):
        return None
    return thread_state(t)


def thread_record(tid) -> dict | None:
    """Thread ``tid`` as threads() folds it, without whether it is live; None for none."""
    return next((x for x in threads(live=False) if x["thread"] == tid), None) if isinstance(tid, str) and tid else None


def attaching(t: dict | None) -> bool:
    """Whether the `wb attach` (or `wb chat thread attach`) that stood thread ``t`` by still runs,
    waiting for wb's turn to end (its stand-by row's `attaching`, #1770)."""
    a = t.get("attaching") if isinstance(t, dict) and t.get("state") == "standby" else None
    return isinstance(a, dict) and _alive(a.get("pid"), a.get("start"))


def live_host(t: dict | None) -> bool:
    """Whether a process other than wb's turns hosts thread ``t`` (#1748): its registered process
    runs (a Claude Code, an OpenCode server; another machine's can't be judged, so it does), or `wb
    chat thread attach` stood it by within STANDBY_GRACE, or while the `wb attach` that did still
    waits (attaching, #1770), and no terminal has registered yet."""
    if not isinstance(t, dict):
        return False
    if t.get("pid"):
        if t.get("machine") not in (None, store.machine()) or store.other_pidns(t):
            # its pid can't be judged here, as another machine's can't (#2040, #2017)
            return True
        if not _alive(t["pid"], t.get("start")):
            return False
        if t.get("driver") == "opencode" and t.get("dispatch"):
            from . import headless
            if t["pid"] == headless.service_pid():
                # OpenCode's background service hosts every session and never exits (#1748's PR 4):
                # the user holds this one while a TUI shows it, as the shown-now window says
                return _opencode_shown(t, listener())
        return True
    return t.get("state") == "standby" and (time.time() - float(t.get("ts") or 0) < STANDBY_GRACE or attaching(t))


def dispatched(t: dict | None) -> bool:
    """Whether thread ``t`` is a headless conversation wb runs (#1710, headless.py): one wb opened
    for a token (`dispatch`, #1748; before it, `headless` with no host's `pid`), not closed, and no
    live host (live_host): while a terminal that took it over runs, or for STANDBY_GRACE after
    `wb chat thread attach` stood it by (#1711), wb starts no turn in it; once that terminal has
    exited, wb runs it again, so the agent's next message carries the same conversation on."""
    return isinstance(t, dict) and t.get("state", "on") != "closed" \
        and (bool(t.get("dispatch")) or (bool(t.get("headless")) and not t.get("pid"))) and not live_host(t)


# ---- sandboxed conversations (the plan's 4.1 and C3, Phase 4, 2026-12-07) ----
# A headless OpenCode conversation whose roster rows carry `profile` (a sandbox profile's name: its
# agent runs in an empty lane with one MCP server) and `opened_via` (the delegate token that started
# it; none for the user's own token or page). Nothing reads "sandboxed" from its id: `profile` alone.
# Who reaches it: the user's own token or page, and the ONE delegate that started it; never an agent
# token, never another delegate (another program speaking as the user is an unsandboxed model with
# a shell, reading the sandboxed agent's words: the plan's 1.1). A GET that shows its rows or text
# does so only when the request says it knows profiles (`profiles=1`): a client from before them
# would print a sandboxed reply with none of the commander's care. Every refusal is the answer for
# an id that is no conversation at all, so an agent can't tell a sandboxed thread from none.
def sandboxed(t: dict | None) -> str:
    """Thread ``t``'s profile when it is a sandboxed conversation (its roster `profile`, a profile's
    name), else ""."""
    from . import profiles
    p = t.get("profile") if isinstance(t, dict) else None
    return p if isinstance(p, str) and profiles.NAME_RE.fullmatch(p) else ""


def delegate_key(name: str | None) -> str | None:
    """A fingerprint of delegate ``name``'s token as chat-agents.json holds it now: 16 hex of the
    sha256 of its entry's `sha256` (the token's own hash, never kept in the roster), else None.
    A sandboxed conversation's `opened_key`: the token that opened it, not its name, so a delegate
    revoked and added again under the same name (another program, after a lost laptop) reaches
    none of the old one's (the reach review, 2026-12-07)."""
    rec = agent_tokens().get(name) if isinstance(name, str) and name else None
    h = rec.get("sha256") if isinstance(rec, dict) else None
    return hashlib.sha256(h.encode()).hexdigest()[:16] if isinstance(h, str) and h else None


def sandbox_may(t: dict | None, agent: str | None, delegate: str | None, flag: bool = True) -> bool:
    """Whether a caller reaches thread ``t``: always for one not sandboxed; a sandboxed one only
    with no ``agent`` token, ``delegate`` None (the user's own token or page) or the delegate token
    that opened it (`opened_via` its name, `opened_key` its fingerprint: delegate_key), and
    ``flag`` (`profiles=1`, for a GET that shows rows or text; a POST that names the thread by id
    passes True)."""
    if not sandboxed(t):
        return True
    if agent is not None or not flag:
        return False
    return delegate is None or (delegate == t.get("opened_via") and isinstance(t.get("opened_key"), str)
                                and hmac.compare_digest(t["opened_key"], delegate_key(delegate) or ""))


def sandbox_ids(roster: list[dict] | None = None) -> dict[str, dict]:
    """The sandboxed conversations of ``roster`` (threads()'s fold; read here when None), by id."""
    return {t["thread"]: t for t in (threads(live=False) if roster is None else roster) if sandboxed(t)}


def sandbox_hidden(roster: list[dict] | None, agent: str | None, delegate: str | None, flag: bool) -> set[str]:
    """The sandboxed conversations of ``roster`` this caller may not see: their rows and their
    entries are left out of what it reads."""
    return {tid for tid, t in sandbox_ids(roster).items() if not sandbox_may(t, agent, delegate, flag)}


def _wbs(t: dict | None) -> bool:
    """Whether wb runs thread ``t``'s turns: dispatched, or live in its own tmux (`wb server live`),
    where the Claude Code it started is the host but nobody sits at it. Another token's is never an
    agent's to join or stop (the interrupt's eighth review: one in tmux counted as a terminal's)."""
    from . import headless
    return dispatched(t) or (isinstance(t, dict) and bool(headless.tmux_hosted(t)))


def _said_headless(t: dict | None) -> bool:
    """Whether a send to thread ``t`` is said `headless` (#1709): nobody at a terminal there, a
    host's headless session or one wb runs (#1710); one wb ran that a terminal hosts now (#1711)
    is that terminal's, its hosts deliver it, never a turn."""
    return dispatched(t) or (isinstance(t, dict) and bool(t.get("headless")) and bool(t.get("pid")))


def headless_thread(repo: str, name: str, rec: dict, created: bool = False) -> dict | None:
    """A new headless conversation in ``repo`` for token ``name`` (one the user lets dispatch,
    `dispatch` in its entry), as threads() folds it (headless.open_thread, #1710); None when its
    driver can't run here (not found, or OpenCode's orchestrator model local), and the send goes to
    the queue as before."""
    from . import headless
    return headless.open_thread(repo, name, rec, created=created)


def _make_project(want: str, rec: dict) -> bool:
    """Make project ``want`` for a dispatching token's send (#1748): True once made (cli.init_repo,
    unsigned: a locked key could hang the server, #1226); RouteRefused when it may not be
    (creatable) or git won't (409 `cannot_create`). A dispatch's project that is missing and its
    token names nowhere to make one is refused too: no turn can run in a directory that isn't."""
    from . import cli, headless
    why = creatable(want, rec)
    if why == "bad_name":
        raise RouteRefused(400, f"{Path(want).name[:80]!r} isn't a project name wb makes: letters, digits, "
                                ". _ and -, at most 64, not starting with . or -", "bad_name")
    if why == "not_allowed_here":
        roots = token_roots(rec)
        raise RouteRefused(403, f"{want} doesn't exist, and this token may create projects only under "
                                f"{', '.join(roots)}" if roots else
                                f"{want} doesn't exist, and this token may create no project: the user "
                                "allows it with wb server token set <name> --new-under DIR", "not_allowed_here")
    if why:
        return False
    if (driver := rec.get("driver") if rec.get("driver") in headless.DRIVERS else "claude") and headless.unavailable(driver):
        return False  # its conversation couldn't start: make nothing
    try:
        cli.init_repo(Path(want), sign=False)
    except cli.InitRefused as e:
        raise RouteRefused(409, f"wb couldn't make {want}: {e}", "cannot_create") from None
    return True


def start_headless(tid: str) -> str:
    """Start a turn of headless thread ``tid`` with what waits for it (headless.start, #1710):
    "started", or "running" when one runs, which takes it when it ends (one writer per thread).
    The plain call #1711 and #1713 build on; ValueError for a thread wb doesn't run headless."""
    from . import headless
    return headless.start(tid)


def _rehost(t: dict) -> dict:
    """Thread ``t``, a `dispatch` row first when wb runs it again after a host that has gone
    (headless.redispatch, #1748); as it was for any other."""
    if not dispatched(t):
        return t
    from . import headless
    return headless.redispatch(t["thread"]) or t


# ---- New chat (#1713, 2026-12-03): a conversation the user starts from the web app ----
# Before it a conversation opened only in a terminal, or for an agent token the user lets dispatch
# (#1710). The page's New chat picks a project Workbench knows and a driver installed here, and
# opens a headless conversation there (headless.open_thread: #1710's machinery, `by: "user"`) with
# the first message, which the user can later open in a terminal (its `resume`). Opt-in, chat.json
# `new_chat` (Settings' New chat row, `wb server newchat on|off`), off by default: the plan's GPU-only
# guarantee says no web action starts a turn in a session no TUI shows without an explicit click,
# and each conversation is then the user's own click (POST /api/thread/new: USER_ONLY, never an
# agent's). Never a path typed in: only one known_projects names. Never a second orchestrator on
# the GPU: a driver headless.unavailable refuses (OpenCode's orchestrator model local) is listed
# with its reason and refused.
NEW_CHAT = "new_chat"        # chat.json's key: true, the page draws New chat
NEW_CHAT_KEYS = {"repo", "driver", "text", "cid", "profile"}  # `profile`: a sandboxed conversation (4.1)
SANDBOX_DRIVER = "opencode"  # the one driver a sandboxed conversation runs on (C3)
PROJECTS_MAX = 50            # the projects New chat offers, the most recently used first
NEW_TITLE_MAX = 60           # a web-started conversation's title: its first message's words, cut here


def new_chat_on() -> bool:
    """chat.json `new_chat`: whether the page offers New chat (off when missing, or the file broken)."""
    conf = store.read_json(config_path(), {})
    return isinstance(conf, dict) and conf.get(NEW_CHAT) is True


def set_new_chat(on: bool) -> None:
    """Turn New chat on or off for every device (chat.json `new_chat`, taken out when off), the
    file's other keys kept; ConfigError for a chat.json that doesn't parse or isn't an object."""
    _set_conf(NEW_CHAT, True if on else None, f"turn New chat {'on' if on else 'off'}")


def known_projects() -> list[str]:
    """The projects New chat may open a conversation in, as named_repo names each: the live
    conversations' (the newest first), the tasks' (open, and closed within store.ARCHIVE_DAYS, the
    newest first), then commands.json's `repos`; each a directory that exists, at most PROJECTS_MAX."""
    from . import context
    live = sorted((t for t in threads() if t["live"]), key=lambda t: -(t.get("opened") or 0))
    found = [_where(t) for t in live] + [t.spec.get("repo") for t in reversed(store.all_tasks())]
    try:
        repos = context.commands_conf().get("repos")
    except RuntimeError:  # a commands.json that doesn't parse: its repos are none of these
        repos = None
    found += list(repos) if isinstance(repos, dict) else []
    out: dict = {}
    for path in found:
        if len(out) >= PROJECTS_MAX:
            break
        repo = named_repo_or_none(path) if isinstance(path, str) and path else None
        if repo and repo not in out and os.path.isdir(repo):
            out[repo] = True
    return list(out)


def new_chat_options() -> dict:
    """GET /api/thread/new: what the page's New chat offers. `{on, projects: [{repo, name}],
    drivers: [{driver, ok, why?}], driver}`: each driver installed here, `ok` when a headless turn
    can run on it (else `why`, headless.unavailable's: OpenCode's orchestrator model local), and
    `driver` the one picked first (Claude Code when both can). `profiles`: every sandbox profile,
    `{profile, ok, why?, code?, description?}` (profiles.report: whether it can run here now),
    ALWAYS, an empty list when there are none (the plan's 4.1; the integrator's call, 2026-12-07:
    with or without `profiles=1`, which hides nothing here: the list carries no thread and no
    text, and a client tells an old Workbench by the key's absence). Each profile's socket is
    pinged in this request (profiles.PING_SECS at most)."""
    from . import headless, profiles
    drivers = [{"driver": d, "ok": not why, **({"why": why} if why else {})}
               for d in headless.DRIVERS if headless.installed(d) for why in [headless.unavailable(d)]]
    return {"on": new_chat_on(), "projects": [{"repo": r, "name": os.path.basename(r) or r} for r in known_projects()],
            "drivers": drivers, "driver": next((d["driver"] for d in drivers if d["ok"]), None),
            "profiles": profiles.report()}


def new_chat(body, via: str | None = None) -> tuple[int, dict]:
    """POST /api/thread/new `{repo, driver, text, cid?, profile?}`: a headless conversation in
    ``repo`` (one known_projects names) on ``driver``, opened with ``text`` as the user's first
    message (a delegate's: ``via``), and its first turn started. (status, body): 200 `{message,
    thread, routed: "headless", resume}`; a cid sent before with the same repo, driver, profile and
    text answers its first conversation, opening none, and with another one is 409 `cid_reused`
    (#1796). 403 `new_chat_off` while chat.json says off; 400 for a bad body or a project it
    doesn't know (`unknown_project`); 409 `driver_unavailable` for a driver that can't run here,
    with why. With `profile` (the plan's 4.1, 2026-12-07): a sandboxed conversation, on opencode
    only, its origin ``repo`` (the agent never sees it), opened only when the profile can run now
    (profiles.ready), else 409 with that refusal's own code (profiles.CODES) and nothing opened; its
    `opened_via` the delegate ``via``, the one token besides the user's own that reaches it."""
    from . import headless, profiles
    if not new_chat_on():
        return 403, {"error": "New chat is off: turn it on in Settings, under Web app", "code": "new_chat_off"}
    if not isinstance(body, dict) or set(body) - NEW_CHAT_KEYS:
        return 400, {"error": "new is {repo, driver, text, cid?, profile?}", "code": "bad_request"}
    text, cid = str(body.get("text") or "").strip(), body.get("cid")
    if not text or len(text) > MAX_TEXT:
        return 400, {"error": f"a message is 1 to {MAX_TEXT} characters", "code": "bad_request"}
    if cid is not None and not (isinstance(cid, str) and 0 < len(cid) <= 64):
        return 400, {"error": "bad cid", "code": "bad_request"}
    name = body.get("profile")
    if name is not None and not profiles.valid_name(name):
        return 400, {"error": f"profile is a profile's name: {profiles.NAME_SAID}", "code": "bad_request"}
    if cid and (had := _by_cid(cid)):  # a retry: the conversation its first try opened, never a second
        if had.get("from") != "user":
            return 409, {"error": "that cid is another sender's", "code": "conflict"}
        if not sandbox_may(thread_record(row_thread(had)) if row_thread(had) else None, None, via):
            # a sandboxed conversation's message, to a caller that may not reach it: nothing of the
            # row (the reach review, 2026-12-07: another delegate's retry got it back whole)
            return 409, {"error": "that cid was another request's: a new one takes a new cid", "code": "cid_reused"}
        # only the same request again: an edited one (another project, driver, profile or message)
        # under the first one's cid was answered with the first conversation, never opening its own
        # (#1796, 2026-12-04; the profile, 2026-12-07)
        if (had.get("text"), had.get("repo"), str(had.get("thread") or "").partition(":")[0],
                sandboxed(thread_record(had.get("thread"))) or None) != \
                (text, named_repo_or_none(body.get("repo")), body.get("driver"), name):
            return 409, {"error": "that cid was another request's: a new one takes a new cid", "code": "cid_reused"}
        return 200, {"message": had, **route_view(had)}
    repo = named_repo_or_none(body.get("repo"))
    if not repo or repo not in known_projects():
        return 400, {"error": f"{str(body.get('repo'))[:200]}: not a project Workbench knows (a conversation's, "
                              "a task's or commands.json's)", "code": "unknown_project"}
    driver = body.get("driver")
    if driver not in headless.DRIVERS:
        return 400, {"error": f"the driver is {' or '.join(headless.DRIVERS)}", "code": "bad_request"}
    if name is not None:
        if driver != SANDBOX_DRIVER:
            return 400, {"error": f"a sandboxed conversation runs on {SANDBOX_DRIVER}", "code": "bad_request"}
        p = profiles.load(name)
        # a profile that holds the user's data ("local", or "private": true) runs where the agent's
        # own network namespace holds (Phase 3b, 2026-12-07): ready() refuses it elsewhere with
        # `profile_local_net` (context.profile_refused)
        ok, why = profiles.ready(p)
        if not ok:
            return 409, {"error": f"{name}: cannot run: {why}", "code": p.code or profiles.STEP_CODES["file"]}
        t = headless.open_thread(repo, "user", {"driver": SANDBOX_DRIVER, "profile": name, "via": via,
                                                "via_key": delegate_key(via) if via else None},
                                 title=f"sandbox: {name}")
        if t and sandboxed(t) != name:
            # a headless.open_thread that wrote no `profile` (one from before the turn runner) opened
            # an ordinary conversation: closed before any word reaches it, never run unsandboxed
            _thread_row("close", t["thread"], {k: t.get(k) for k in THREAD_FIELDS if k != "follows"} | {"driver": t["driver"]})
            return 409, {"error": f"{name}: this Workbench can't run a sandboxed conversation", "code": "driver_unavailable"}
    else:
        title = " ".join(text.split())
        t = headless.open_thread(repo, "user", {"driver": driver},
                                 title=title if len(title) <= NEW_TITLE_MAX else title[:NEW_TITLE_MAX - 1].rstrip() + "…")
    if not t:  # its driver can't run here (OpenCode's orchestrator model local: no second one on the GPU)
        return 409, {"error": headless.unavailable(driver) or f"{driver} can't run here", "code": "driver_unavailable"}
    msg = send(text, "user", cid, via=via, thread=t["thread"], repo=repo, held=True)
    try:
        start_headless(t["thread"])
    except (OSError, ValueError) as e:  # the message is sent and held: its next one starts the turn
        print(f"headless {t['thread']}: {e}", file=sys.stderr, flush=True)
        console.say(SRC, "a headless turn didn't start", thread=t["thread"], why=console.err(e))
    # a turn at the user's spend, started from the page or by a delegate: which conversation, on
    # which driver, in which project and for whom; never its first message nor its title (a
    # profile's name is the user's file's name: an id, as the plan's 4.1 allows)
    console.say(SRC, "conversation started", thread=_said(t["thread"]), driver=driver, repo=console.where(repo),
                by=_said(f"via:{via}") if via else "user", profile=name)
    return 200, {"message": msg, **route_view(msg)}


def route(repo=None, thread=None, name: str | None = None, rec: dict | None = None, flag: bool = True) -> dict:
    """Where a send that names ``repo`` or ``thread`` goes (#1709): `{thread, routed, resume,
    repo}`, `thread` and `repo` what its row carries (None: nothing). ``name`` and ``rec``: the
    token's name and its chat-agents.json entry; None for the user's own token (the page's).

    - ``thread``: that conversation, any the roster knows for the user or a delegate; an agent's
      only one its request opened (`by`) or the user lent it (`threads`, `wb server token lend`).
    - ``repo``: the one live conversation in that project; of several, the most recently active;
      none, the token's own there however old (`dispatch`, #1748: wb runs it again once its
      terminal has gone), else a headless one when the token may dispatch (#1710), else the queue as before
      (`routed: "listener"`, whichever session listens). A token scoped to repositories (`repos`)
      names one of them (its only one by default), and with nothing there to take it is refused
      (409 `no_thread`) rather than queued for a session in another project.
    - Neither, from a token with no scope: the queue as before.
    RouteRefused for a malformed field, an unknown conversation (404), one not the agent's (403
    `not_yours`) or a project outside its scope (403 `out_of_scope`). A sandboxed conversation
    (sandboxed) is reached only by name and only as sandbox_may lets the caller (``flag`` False:
    a door with no `profiles=1`, A2A's), else answered as an unknown one; a send by project never
    lands in one (2026-12-07)."""
    scopes = token_scopes(rec)
    agent = rec is not None and token_tier(rec) == "agent"
    who = (name if agent else None), (name if rec is not None and not agent else None)  # (agent, delegate)
    queue = {"thread": None, "routed": "listener", "resume": None, "repo": None}
    if repo is not None and thread is not None:
        raise RouteRefused(400, "a send names repo or thread, not both")
    if thread is not None:
        if not (isinstance(thread, str) and store.THREAD_RE.fullmatch(thread)):
            raise RouteRefused(400, "thread is a conversation's id (claude:…, opencode:… or agy:…)")
        t = next((x for x in threads() if x["thread"] == thread), None)
        if t is None or not sandbox_may(t, *who, flag):  # a sandboxed one it may not reach: as none
            raise RouteRefused(404, f"no conversation {thread[:80]}")
        if agent and not (_created(t, name) or thread in (rec.get("threads") or [])):
            raise RouteRefused(403, f"conversation {thread[:80]} isn't this token's: the user lends one with "
                                    f"wb server token lend {name} --thread <id>", "not_yours")
        if scopes and not _within(_where(t), scopes):
            raise RouteRefused(403, f"conversation {thread[:80]} is outside this token's repositories", "out_of_scope")
        t = _rehost(t)
        return {"thread": thread, "routed": "headless" if _said_headless(t) else "thread",
                "resume": attach_command(t), "repo": _where(t) or None}
    if repo is None:
        if not scopes:
            return queue
        if len(scopes) > 1:
            raise RouteRefused(400, "this token reaches several repositories: name one with repo")
        if token_roots(rec) and not _own_repo(scopes[0]):  # a directory of projects (#1748): which one?
            raise RouteRefused(400, f"this token reaches {scopes[0]}, a directory of projects: name one with repo "
                                    "(a new one is made there)", "name_the_project")
        repo = scopes[0]
    want = _dispatch_repo(repo, rec) or named_repo(repo)
    if scopes and not _within(want, scopes):
        raise RouteRefused(403, f"{want} is outside this token's repositories", "out_of_scope")
    # a headless conversation another token's request opened is never an agent's to join: each
    # turn is the user's spend, and that conversation holds the other agent's words (#1710)
    # nor a sandboxed one, whoever sends (2026-12-07): the most recently active conversation in its
    # origin project, it took a send meant for the orchestrator there
    live = [t for t in threads() if t.get("live") and _where(t) == want and not sandboxed(t)
            and not (agent and _wbs(t) and not (_created(t, name) or t["thread"] in (rec.get("threads") or [])))]
    if live:
        idx = _offsets()
        t = _rehost(max(live, key=lambda x: _active_at(x, idx)))
        return {"thread": t["thread"], "routed": "headless" if _said_headless(t) else "thread",
                "resume": attach_command(t), "repo": want}
    # the token's own conversation there, however long ago it last ran (#1748): IDLE_HOURS ends
    # only what other senders join; one a terminal still hosts waits for that terminal
    own = [t for t in threads(live=False) if agent and name and t.get("dispatch") == name
           and _where(t) == want and t.get("state") != "closed" and not sandboxed(t)]
    if own and rec.get("dispatch") is True:
        t = _rehost(max(own, key=lambda x: (float(x.get("ts") or 0), x["thread"])))
        return {"thread": t["thread"], "routed": "headless" if _said_headless(t) else "thread",
                "resume": attach_command(t), "repo": want}
    created = False
    if rec and rec.get("dispatch") is True and (not os.path.exists(want) or (
            os.path.isdir(want) and token_roots(rec) and not creatable(want, rec))):
        created = _make_project(want, rec)  # a new project (#1748): missing, or an empty directory under new_under
    if rec and rec.get("dispatch") is True and (t := headless_thread(want, name or "", rec, created)):
        return {"thread": t["thread"], "routed": "headless", "resume": attach_command(t), "repo": want,
                **({"created": True} if created else {})}
    if scopes and named_repo_or_none((listener() or {}).get("cwd")) != want:  # a listener in another project
        raise RouteRefused(409, f"no conversation in {want} can take a message now: try later, or ask the "
                                "user to open one there", "no_thread")
    return {**queue, "repo": want}


def _dispatch_repo(repo, rec: dict | None) -> str:
    """The project a send names from a token that may dispatch (`dispatch`, #1748), when
    named_repo's walk up ends at a home kept in git: the path itself when it is one to make
    (missing, which _make_project makes, or refuses for a token with no `new_under`, or an empty
    directory directly under a `new_under`, creatable), else RouteRefused (403 `not_allowed_here`),
    never ~; "" for any other token or walk (named_repo's answer stands). The walk named ~ from a
    new project's missing path, so nothing was made and the token's work opened in the home (#1775,
    2026-12-04); from ~/repos/new/sub or a directory of notes under a root it still did while only
    a path directly under one was read first (its review); and from a typo or a missing project of
    a token with no `new_under` it still did while only a token with one was read (the second
    review): a conversation wb opened there would read ~ as its project in every later step (the
    roster, wb attach), so none is."""
    if not (isinstance(rec, dict) and rec.get("dispatch") is True):
        return ""
    named = named_repo(repo)  # its refusals first: a path not absolute, too long
    p = os.path.realpath(Path(repo).expanduser())
    if named == p or _own_repo(p):
        return ""  # no walk up, or one that ended at a repository of the path's own
    if not os.path.exists(p) or creatable(p, rec) == "":
        return p
    roots = token_roots(rec)
    raise RouteRefused(403, f"{p} is in no git repository but your home's: this token works in a project of "
                            "its own" + (f", one there is or a new one directly under {', '.join(roots)}" if roots
                                         else ", one there is"), "not_allowed_here")


def named_repo_or_none(path) -> str | None:
    """named_repo, or None for a path it refuses."""
    try:
        return named_repo(path)
    except RouteRefused:
        return None


# ---- wb chat interrupt (2026-12-05): stop the turn a conversation is running ----
# The chat could send to a conversation and never stop one: a client's cancel (the Emacs commander's
# C-c C-c) only stopped its own wait while the orchestrator went on. Typing Escape into a tmux pane
# would break the hosts' rule (wb never presses a key there) and answer a pending permission prompt
# "no"; so wb, the system of record, keeps the requests and the host that runs the conversation
# stops its own turn natively (the mod `$.turn.abort`, the OpenCode plugin `session.interrupt`); a
# headless conversation's turn wb runs itself is ended by headless.kill. The host answers at the
# stopped turn's end with `wb chat interrupt <id> stopped --to <each debt it dropped>` (before its
# turn end), so those messages get INTERRUPTED and none stays owed; `idle` when nothing stopped.
# Its review (2026-12-05): one request file lost a request a second one overwrote, and an id set wb
# fixed at request time answered messages the hosts kept for the next turn and missed ones they dropped.
INTERRUPT_FILE = "interrupt.json"     # {requests: [{id, ts, thread, session, pid, by}], asked: [{id, ts, thread, session, pid}]}
INTERRUPTS = "interrupts.jsonl"       # the hosts' answers: {id, verdict, ts, thread?, to?}
INTERRUPT_FOR = 30                    # seconds: a request older than this, no host acts on
# seconds a host's answer to a request still lands: past the OpenCode plugin's stop window (60 s), as
# the hosts drop their debts before answering and a slow aborted end lost them (its fifth review)
INTERRUPT_ANSWER_FOR = 120
INTERRUPT_WAIT = 5.0                  # seconds the asker waits for the host's answer
INTERRUPT_KEEP = 20                   # requests kept at once
INTERRUPT_VERDICTS = ("stopped", "idle")
INTERRUPTED = "Interrupted: the turn was stopped before it answered."
# The line a stopped conversation's next turn carries (the owner's report, 2026-12-05: an
# interrupted request resumed on the next message): mod/hooks/deliver.ts's STOPPED_TOLD,
# STOPPED_ACKED and STOPPED_BARE word for word (tests/test_chat_interrupt.py reads them there), for
# headless.py's own turns; the hosts say deliver.ts's. `<ids>`: the messages. TOLD for those this
# reply answered, ACKED for those the turn had replied to before the stop (the stop note's first
# review, 2026-12-05); BARE for a turn with neither (a carry-on turn's empty batch: its third review).
STOPPED_TOLD = ('[workbench] Your last turn was stopped by an interrupt (message <ids>). That request is cancelled '
                'and its sender was told "Interrupted": don\'t continue or redo it unless asked again.')
STOPPED_ACKED = ("[workbench] Your last turn was stopped by an interrupt (message <ids>). That request is cancelled: "
                 "don't continue or redo it unless asked again.")
STOPPED_BARE = "[workbench] Your last turn was stopped by an interrupt. That request is cancelled: don't continue or redo it unless asked again."


def stopped_note(told=(), acked=()) -> str:
    """deliver.ts's stoppedNote: the line(s) for ``told`` and ``acked`` ids, STOPPED_BARE for
    neither (a stopped turn is always told)."""
    return "\n".join(t.replace("<ids>", ", ".join(ids)) for t, ids in ((STOPPED_TOLD, list(told)),
                                                                       (STOPPED_ACKED, list(acked))) if ids) or STOPPED_BARE


# `wb chat reply`'s refusal of a message an interrupt settled (`interrupted`), one line per id
REPLY_STOPPED = "message {id} was stopped by an interrupt; it is cancelled, not owed (answer only if it was asked again)"


def _theirs(t: dict, name: str | None, rec: dict) -> bool:
    """Whether thread ``t`` is another token's conversation wb runs, for agent token ``name``
    (``rec``, its record): never one it may reach (interrupt_target's, driver_setting's)."""
    return _wbs(t) and not (_created(t, name) or t["thread"] in (rec.get("threads") or []))


def interrupt_target(repo=None, thread=None, name: str | None = None, rec: dict | None = None) -> dict:
    """Which conversation an interrupt that names ``repo`` or ``thread`` stops: `{thread, session}`
    (`thread` None for a listener with no live conversation on the roster; `session` its claim's
    key, only when nothing names a thread). As route() picks a send's, without anything a send may
    do (open a headless conversation, make a project): only a live conversation, or a headless one
    wb runs. Neither, from an unscoped token or the user: the listener's. RouteRefused as route()'s,
    and 404 `no_thread` when nothing there runs (never the bare `not_found`, which a client reads as
    a Workbench with no interrupt)."""
    scopes = token_scopes(rec)
    agent = rec is not None and token_tier(rec) == "agent"
    lst = listener()
    def others(t: dict) -> bool:  # another token's conversation wb runs: never an agent's to stop
        return agent and _theirs(t, name, rec)
    def theirs_listens() -> bool:
        # the listener is the Claude Code wb runs in tmux for another token: its key reaches that
        # conversation as surely as its thread (its ninth review: the listener paths skipped _wbs).
        # Live or not: one whose `wb events` child restarted, its registration not yet run again,
        # still applies what reaches its key, and an agent's setting by key landed in it (the
        # driver's thirteenth review, 2026-12-05)
        return bool(lst) and any(others(x) for x in threads() if _listens_in(x, lst) and (
            x.get("live") or x.get("state") == "on" and not dispatched(x) and _alive(x.get("pid"), x.get("start"))))
    if repo is not None and thread is not None:
        raise RouteRefused(400, "an interrupt names repo or thread, not both")
    if thread is not None:
        if not (isinstance(thread, str) and store.THREAD_RE.fullmatch(thread)):
            raise RouteRefused(400, "thread is a conversation's id (claude:…, opencode:… or agy:…)")
        t = next((x for x in threads() if x["thread"] == thread), None)
        # a closed one, or one whose host is gone: no host would answer (its review: a 5 s wait,
        # then "no answer")
        from . import headless
        # a sandboxed one the caller may not reach reads as none (2026-12-07): an interrupt, a
        # driver, compact, mode, usage and activity all choose through here
        if t is None or not (_stoppable(t) or dispatched(t) or headless.running(thread)) \
                or not sandbox_may(t, name if agent else None, name if rec is not None and not agent else None):
            raise RouteRefused(404, f"no live conversation {thread[:80]}", "no_thread")
        if agent and not (_created(t, name) or thread in (rec.get("threads") or [])):
            raise RouteRefused(403, f"conversation {thread[:80]} isn't this token's: the user lends one with "
                                    f"wb server token lend {name} --thread <id>", "not_yours")
        if scopes and not _within(_where(t), scopes):
            raise RouteRefused(403, f"conversation {thread[:80]} is outside this token's repositories", "out_of_scope")
        return {"thread": thread, "session": None}
    if repo is None and scopes:
        if len(scopes) > 1:
            raise RouteRefused(400, "this token reaches several repositories: name one with repo")
        repo = scopes[0]
    if repo is None:
        if not (lst and lst.get("session")):
            raise RouteRefused(404, "no conversation listens now", "no_thread")
        # its live conversation, the newest: one it ran before a /resume is stood by, never stopped
        # in its place (its review)
        mine = [x for x in threads() if x.get("live") and _listens_in(x, lst) and not others(x) and not sandboxed(x)]
        if not mine:
            if theirs_listens():
                raise RouteRefused(404, "no conversation of this token's listens now", "no_thread")
            return {"thread": None, "session": lst["session"]}
        idx = _offsets()
        return {"thread": max(mine, key=lambda x: _active_at(x, idx))["thread"], "session": None}
    # the project as route() resolves a send's: a dispatching token's missing project never climbs
    # to a home kept in git, whose conversation was stopped instead (its twelfth review)
    try:
        want = _dispatch_repo(repo, rec) or named_repo(repo)
    except RouteRefused as e:
        if e.code != "not_allowed_here":
            raise
        raise RouteRefused(404, f"nothing of this token's runs in {str(repo)[:200]}", "no_thread") from None
    if scopes and not _within(want, scopes):
        raise RouteRefused(403, f"{want} is outside this token's repositories", "out_of_scope")
    # an agent's token gets only what its sends reach (route(): live ones); the user's also an
    # OpenCode session no TUI shows (`_stoppable`, the fifteenth review), after every live one
    # (the sixteenth review: an idle background session's newer row won the Stop, and an agent
    # stopped a conversation none of its sends could reach)
    # never a sandboxed one by project (2026-12-07): a Stop or a model set there by repo reached it
    live = [t for t in threads() if (t.get("live") or not agent and _stoppable(t))
            and _where(t) == want and not others(t) and not sandboxed(t)]
    if live:
        # the one whose turn has the caller's message, before the most recently active: a later row
        # in the user's own conversation there made that one the newest, and the commander's Stop
        # aborted the user's turn while its own ran on (its second review)
        who = name if agent else "user"
        # handed into a turn already running counts too (`into`: its third review)
        # and one still waiting for its turn (no receipt yet: a headless driver's batch, a tmux host
        # booting, a host's next poll): the user's newer row picked theirs (its ninth review)
        # A background session (no TUI shows it) holds one only when its running turn took it: a
        # message waiting for it waits for a TUI, and it won over the live conversation running a
        # turn (the seventeenth review)
        holds = [t for t in live if any((inbound_at(i) or {}).get("from") == who
                                        for i, _ in taken_in(t["thread"], ("now", "into")))
                 or t.get("live") and _waits_from(t["thread"], who)]
        idx = _offsets()
        pool = holds or [t for t in live if t.get("live")] or live
        return {"thread": max(pool, key=lambda x: _active_at(x, idx))["thread"], "session": None}
    if lst and lst.get("session") and named_repo_or_none(lst.get("cwd")) == want and not theirs_listens():
        return {"thread": None, "session": lst["session"]}
    raise RouteRefused(404, f"no conversation in {want} runs now", "no_thread")


def _waits_from(tid: str, who: str) -> bool:
    """Whether a message from ``who`` (the user, or an agent token's name) to thread ``tid`` waits
    for its turn: no receipt yet, or `queued`, under MESSAGE_EXPIRE."""
    got = newest_receipts()
    now = store.now()
    return any(_inbound(r) and r.get("from") == who and not _expired(r, now)
               and (got.get(r.get("id")) or {}).get("how") in (None, "queued")
               for r in thread_rows(tid, 200))


def _requests(edit=None) -> list[dict]:
    """The live interrupt requests (INTERRUPT_FILE `requests`), under INTERRUPT_FOR old; ``edit`` (a
    function of that list returning the new one) rewrites them under its lock. A request taken out
    stays in `asked` until INTERRUPT_ANSWER_FOR: no host acts on it, but its host's late answer still lands
    (its second review: a turn that ended past the asker's wait had its debts dropped, and wb
    refused the answer that would have replied to them)."""
    path = chat_dir() / INTERRUPT_FILE
    with store.locked(chat_dir() / "interrupt.lock"):
        got = store.read_json(path, None)
        now = store.now()
        fresh = lambda key, age: [r for r in (got.get(key) if isinstance(got, dict) else None) or []  # noqa: E731
                                  if isinstance(r, dict) and isinstance(r.get("id"), str)
                                  and now - float(r.get("ts") or 0) <= age]
        reqs, asked = fresh("requests", INTERRUPT_FOR), fresh("asked", INTERRUPT_ANSWER_FOR)
        # one whose asker died in its wait (a server restart, a killed CLI) never moved to asked:
        # its host's late answer was refused (its ninth review)
        seen = {r["id"] for r in reqs} | {r["id"] for r in asked}
        asked += [{k: r.get(k) for k in ("id", "ts", "thread", "session", "pid")}
                  for r in fresh("requests", INTERRUPT_ANSWER_FOR) if r["id"] not in seen]
        if edit is not None:
            new = edit(reqs)[-INTERRUPT_KEEP:]
            kept = {r["id"] for r in new}
            asked = [*asked, *({k: r.get(k) for k in ("id", "ts", "thread", "session", "pid")}
                               for r in reqs if r["id"] not in kept)][-4 * INTERRUPT_KEEP:]
            store.write_json(path, {"requests": new, "asked": asked})
            reqs = new
        return reqs + [{**r, "asked": True} for r in asked]


def interrupt(target: dict, by: str = "user", wait: float | None = None) -> dict:
    """Stop the turn ``target`` (interrupt_target's) runs: `{stopped, answered, thread}`. A
    conversation wb runs headless (dispatched) is ended here (headless.kill, INTERRUPTED its
    reply); any other is asked of its host through INTERRUPT_FILE, waiting up to ``wait`` seconds
    (INTERRUPT_WAIT) for its answer (`answered` False: none came, a host from before interrupts or
    one busy); the request leaves the file either way.
    Its outcome is a line in the operator's log, whoever asked and through whichever door: an
    agent's token may stop the orchestrator's turn (AGENT_MAY), and over the API that said nothing
    anywhere (the review of 2026-12-06)."""
    got = _stop_turn(target, by, wait)
    tid = target.get("thread")
    console.say(SRC, "turn interrupted" if got["stopped"] else "interrupt asked: no turn was stopped",
                thread=_said(tid), session=None if tid else _said(target.get("session")),
                answered=got["answered"], by=_said(str(by)))
    return got


def _stop_turn(target: dict, by: str = "user", wait: float | None = None) -> dict:
    """interrupt's work."""
    tid, session = target.get("thread"), target.get("session")
    t = thread_record(tid) if tid else None
    from . import headless
    # wb's own turn, even while a terminal shows the conversation (a TUI watching, an attach's
    # window): no host runs it, so none would act (its third review)
    if t is not None and (dispatched(t) or headless.running(tid)):
        # "answered": it had answered as the Stop came, nothing cut (the thirteenth review)
        got = headless.kill(tid, why="interrupted", said=INTERRUPTED, before=store.now())
        fresh = next((x for x in threads() if x.get("thread") == tid), None) if got is False else None
        # nothing of wb's ran: its tmux host may have just registered, the pane's turn its host's
        # now, asked below (the fourteenth review: "nothing was stopped" while that turn ran on)
        if not (fresh and fresh.get("live") and not dispatched(fresh) and not headless.running(tid)):
            return {"stopped": got is True, "answered": True, "thread": tid}
        t = fresh
    rid = secrets.token_hex(8)
    # the process that hosts it: an older one that once registered the thread, or stood it by,
    # never acts (its second review: a resumed conversation's first process stopped its own turn)
    lst = listener() or {}
    pid = (t or {}).get("pid") if tid else (lst.get("pid") if lst.get("tool") in ("opencode", "agy") else lst.get("parent"))
    req = {"id": rid, "ts": store.now(), "thread": tid, "session": None if tid else session,
           "pid": pid if isinstance(pid, int) else None, "by": str(by)[:80]}
    _requests(lambda reqs: [*[r for r in reqs if not r.get("asked")], req])
    deadline = time.monotonic() + max(0.0, INTERRUPT_WAIT if wait is None else wait)
    try:
        while True:
            got = interrupt_answer(rid)
            if got or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
    finally:
        _requests(lambda reqs: [r for r in reqs if r["id"] != rid and not r.get("asked")])
    return {"stopped": bool(got) and got.get("verdict") == "stopped", "answered": bool(got), "thread": tid}


def interrupted(ids) -> list[str]:
    """Which of messages ``ids`` an interrupt settled: an `auto` row of Claude's naming it (`re`)
    that opens with INTERRUPTED (interrupt_answered's for a host's stopped turn, headless.kill's for
    one wb ran). `wb chat reply` refuses them: the stopped request is cancelled, not owed (the
    owner's report, 2026-12-05: the next message's turn carried it out and replied to it). Never
    one a task records (`chat`) that owed_list still counts (open, or closed under MESSAGE_EXPIRE):
    the stopped turn had started that task, which runs on and is owed its outcome, and its notice
    says to reply (the stop note's first review, 2026-12-05)."""
    want = [i for i in dict.fromkeys(ids or ()) if isinstance(i, str) and i != "user"]
    now = store.now()
    held = {i for t in store.all_tasks() if isinstance(t.spec.get("chat"), list)
            and (t.status.get("phase") not in store.CLOSED
                 or now - float(t.status.get("updated_at") or 0) <= MESSAGE_EXPIRE)
            for i in t.spec["chat"]}
    want = [i for i in want if i not in held]
    if not want:
        return []
    rows = store.read_jsonl_tail(chat_dir() / "messages.jsonl", THREAD_BYTES)
    # a quiet thread's past the tail: its own rows (thread_rows, by the index)
    tids = {m.get("thread") for i in want if (m := inbound_at(i)) and isinstance(m.get("thread"), str)}
    rows = [*rows, *(r for tid in tids for r in thread_rows(tid, 1000))]
    hit = {i for r in rows if isinstance(r, dict) and r.get("from") == "claude" and r.get("auto")
           and str(r.get("text") or "").startswith(INTERRUPTED) for i in (r.get("re") or [])}
    return [i for i in want if i in hit]


def interrupt_answer(rid: str) -> dict | None:
    """The host's answer to interrupt request ``rid`` (its first), else None."""
    return next((r for r in store.read_jsonl_tail(chat_dir() / INTERRUPTS, 1 << 16)
                 if isinstance(r, dict) and r.get("id") == rid), None)


def interrupt_answered(rid: str, verdict: str, thread: str | None = None, to=()) -> dict:
    """A host's `wb chat interrupt <id> stopped|idle [--to <id>…]`, at the stopped turn's end and
    before its turn end: its answer recorded once; stopped, the debts it dropped (``to``) that no
    row of Claude's answered since their delivery get INTERRUPTED, an `auto` reply naming them
    (`re`) as the turn that had them (`turn_by`, their receipt's `by`), and that turn's end for
    them, so none stays owed and a wait on one ends with that reply. ValueError for a malformed id
    or verdict, or an id no request had in the last INTERRUPT_ANSWER_FOR. A second answer to one id records
    nothing more, but its ``to`` ids no reply names yet still get one (each host's answer carries
    them, so a refused first one lost none)."""
    if not (isinstance(rid, str) and re.fullmatch(r"[0-9a-f]{16}", rid)) or verdict not in INTERRUPT_VERDICTS:
        raise ValueError(f"an answer is <id> {'|'.join(INTERRUPT_VERDICTS)}")
    req = next((r for r in _requests() if r["id"] == rid), None)
    if req is None:
        raise ValueError(f"{rid} is no interrupt asked now")
    to = [i for i in dict.fromkeys(to or ()) if isinstance(i, str) and 0 < len(i) <= 64][:200]
    tid = thread or req.get("thread")
    had = interrupt_answer(rid)
    # the answer row last: its asker returns at it, and returned `stopped` before the reply and its
    # turn end were on disk (its sixth review)
    def answered() -> dict:
        return had or store.append_jsonl(
            chat_dir() / INTERRUPTS, {"id": rid, "verdict": verdict, "ts": store.now(),
                                      **({"thread": tid} if tid else {}), **({"to": to} if to else {})})
    if verdict != "stopped" or not to:
        return answered()
    got = newest_receipts()
    rows = [r for r in store.read_jsonl_tail(chat_dir() / "messages.jsonl", THREAD_BYTES)
            if isinstance(r, dict) and r.get("from") == "claude"]
    # answered since it was given, not since the request: a turn's "on it" minutes before the Stop
    # went unseen, and the message was answered twice (its review)
    since = {i: float((got.get(i) or {}).get("ts") or 0) for i in to}
    # by `re`, or as owed() and the mod's owedAtTurnEnd count it: the stopped host's own reply to
    # the message's sender (`wb chat reply --to user` names no id, and the message was answered
    # twice: its fourth review)
    # with no thread named, the request's session key: an OpenCode listener's is its session id
    # (its fifth review: a session-key stop matched none of the host's rows)
    pid = req.get("pid")
    oc = tid[len("opencode:"):] if (tid or "").startswith("opencode:") else (None if tid else req.get("session"))
    ag = tid[len("agy:"):] if (tid or "").startswith("agy:") else (None if tid else req.get("session"))
    def mine(r: dict) -> bool:
        return not r.get("auto") and ((bool(tid) and r.get("thread") == tid)
                                      or (isinstance(pid, int) and r.get("claude_pid") == pid)
                                      or (bool(oc) and r.get("opencode_session") == oc)
                                      or (bool(ag) and r.get("agy_session") == ag))
    def sender(i: str) -> str:
        m = inbound_at(i) or {}
        return "user" if m.get("from") == "user" else str(m.get("from"))
    open_ids = [i for i in to if not any(r.get("ts", 0) >= since[i] and (
        i in (r.get("re") or []) or (mine(r) and sender(i) in (r.get("to") or ["user"]))) for r in rows)]
    by = next((got[i].get("by") for i in open_ids if isinstance((got.get(i) or {}).get("by"), str)), None)
    if open_ids:
        with contextlib.suppress(ValueError):
            reply(INTERRUPTED, to=open_ids, auto=True, **({"thread": tid} if tid else {}),
                  **({"turn_by": by} if by else {}))
            turn_ended(open_ids, by=by, thread=tid)  # the host's own turn end follows: one more, harmless
    return answered()


# ---- the driver's model and effort (2026-12-05): set from any client, applied by its host ----
# The orchestrator's model and reasoning effort could only be picked at its own terminal (Claude
# Code's /model, OpenCode's /models), so a client that drives it from elsewhere (the Emacs
# commander's /model and /effort, a script, another agent) had no way to. wb keeps the setting per
# conversation, as it keeps interrupt requests: chat/driver.json, `threads` by thread id, only a
# registered conversation's (interrupt_target's choice, the same reach and refusals; one listening
# but not on the roster yet is 409 `not_registered`), and the conversation's host applies it
# natively from its next turn (the mod rewrites the main loop's steps, the OpenCode plugin switches
# the session's model with the effort as its variant); a headless conversation wb runs takes it in
# its next turn's argv (headless._driver_args). Workbench
# names no model: the choices are what the user set before, their own list and OpenCode's catalog,
# and any other id is passed as given (the engine refuses one it doesn't know, which its host says).
DRIVER_FILE = "driver.json"            # {threads: {<tid>: {model, effort, ts, by}}}: an older file's `sessions` unread
# {<repo>: {<driver>: [model, …]}}, newest first. Per driver: one list per project offered a
# Claude Code conversation the OpenCode one's provider/id, and the other way round, picks POST
# refused or the engine couldn't run (the driver's twenty-fourth review, 2026-12-06). A project's
# flat list from before says no driver: it is read as none and replaced on the next write.
DRIVER_HISTORY = "driver-history.json"
DRIVER_HISTORY_KEEP = 20               # models kept per project and driver
DRIVER_MODELS = "driver-models.json"   # beside chat.json: {"claude": [...], "opencode": ["provider/id", ...]}
DRIVER_MODEL_MAX = 200                 # characters of a model id a request may name
# Claude Code's levels, as `claude --help` lists them for --effort: the engine lowers one silently
# where a model takes less, so wb never refuses a level for a model
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
DRIVER_SAID = "Model: {model}{effort}, from the next turn (by {by})"
# 409 `not_registered`: the conversation a request resolved to listens but has no thread on the
# roster yet, so there is no row a host reads for it (the driver's fourteenth review, 2026-12-05)
# It says when a conversation registers: one outside workbench mode or with the chat off never does,
# and "set it again once it has" sent it to retry forever (the driver's fifteenth review, 2026-12-05)
DRIVER_NOT_REGISTERED = ("that conversation isn't on Workbench's roster: one registers when it runs in workbench "
                         "mode with the web chat on (at its first prompt, or a few seconds after it starts): set it then")


def driver_doc() -> dict:
    """driver.json as `{threads: {…}}`, every row a dict; empty for none. An older file's
    `sessions` (settings by listener key, before the driver's fourteenth review) is never read,
    and goes at the next write."""
    got = store.read_json(chat_dir() / DRIVER_FILE, None)
    got = got if isinstance(got, dict) else {}
    rows = got.get("threads") if isinstance(got.get("threads"), dict) else {}
    return {"threads": {i: r for i, r in rows.items() if isinstance(i, str) and isinstance(r, dict)}}


def _text(v) -> str | None:
    return v if isinstance(v, str) and v else None


def _set_row(doc: dict, tid) -> dict | None:
    """Thread ``tid``'s row in driver.json ``doc`` when it sets something; None for none (a row
    with model and effort both null, an older file's clear, is none: the host's own)."""
    row = doc["threads"].get(tid) if isinstance(tid, str) and tid else None
    return row if isinstance(row, dict) and (_text(row.get("model")) or _text(row.get("effort"))) else None


def driver_thread(target: dict) -> str | None:
    """The conversation the answers name for ``target``: its thread, else None (one listening that
    isn't on the roster yet: no setting is read or written for it)."""
    return target.get("thread") or None


def driver_setting(target: dict, doc: dict | None = None, lst: dict | None = None) -> dict:
    """The setting for interrupt_target's ``target``: `{model, effort, ts, by}` (`model`/`effort`
    None: the host's own), {} for none. Only a registered conversation has one, `threads[tid]`, the
    row every host reads (the mod's readDriver, the plugin's drivePass); a target by listener key
    (no thread on the roster yet) has none. The driver's fourteenth review, 2026-12-05: a row kept
    by listener key reached the next conversation of the same process, came back from under a
    clear's tombstone a day later, and was read by a mod no longer listening, three redesigns on."""
    row = _set_row(driver_doc() if doc is None else doc, target.get("thread"))
    if not row:
        return {}
    was = row.get("was")
    return {"model": _text(row.get("model")), "effort": _text(row.get("effort")),
            "ts": row.get("ts") if isinstance(row.get("ts"), (int, float)) else 0, "by": str(row.get("by") or ""),
            **({"was": _ran(was)} if isinstance(was, dict) else {}),
            **({"cleared": row["cleared"]} if isinstance(row.get("cleared"), (int, float)) else {})}


def _ran(d: dict, set_ts=None, refused=None) -> dict:
    """``d``'s `{model?, effort?}`, and `set_ts` (the setting's `ts` the host ran it with) when one is a time,
    and `refused` (the set model the host's engine refused, so it ran ``d``'s instead) when one is named."""
    return {**{k: d[k] for k in ("model", "effort") if _text(d.get(k))},
            **({"set_ts": set_ts} if isinstance(set_ts, (int, float)) and not isinstance(set_ts, bool) else {}),
            **({"refused": refused} if _text(refused) else {})}


DRIVER_RAN = "driver-ran.json"  # {<thread>: {model, effort, set_ts?, refused?, ts}}: `wb chat thread --model/--effort`


def driver_report(tid: str, model: str | None, effort: str | None, set_ts=None, refused: str | None = None) -> dict:
    """A host's report of what conversation ``tid`` ran on (`wb chat thread --model M --effort E
    [--set-ts TS] [--refused SET]`, 2026-12-05): kept in DRIVER_RAN under driver.lock, for a conversation that isn't
    the listener (whose claim says it) on a host with no heartbeat. "" or None: none. ValueError
    for a sandboxed conversation (SANDBOX_NO_HOST): no host runs one, and a shell that knew its
    session made the page show a false model (the reach review, 2026-12-07)."""
    if sandboxed(thread_record(tid)):
        raise ValueError(SANDBOX_NO_HOST)
    row = {**_ran({"model": model, "effort": effort}, set_ts, refused), "ts": store.now()}
    with store.locked(chat_dir() / "driver.lock"):
        doc = store.read_json(chat_dir() / DRIVER_RAN, None)
        doc = doc if isinstance(doc, dict) else {}
        old = doc.get(tid) if isinstance(doc.get(tid), dict) else {}
        # written only on a change: every write wakes the streams; and again over a row older than wb's
        # newest turn there, which driver_ran reads ahead of it (the driver's eighteenth review, 2026-12-06)
        if {k: v for k, v in old.items() if k != "ts"} != {k: v for k, v in row.items() if k != "ts"} \
                or not _report_newer(old, _headless_last(tid)):
            doc[tid] = row
            store.write_json(chat_dir() / DRIVER_RAN, doc)
    return row


def driver_ran(target: dict, lst: dict | None = None) -> dict:
    """What ``target``'s host last reported running, `{model?, effort?}`: the listener claim's
    `driver` for the listening conversation (the mod writes the step's resolved model and effort
    there; OpenCode's comes from its server's beat), an OpenCode conversation's beat row (its
    `variant` is the effort), then the host's own report (`wb chat thread --model`, DRIVER_RAN:
    a conversation that doesn't listen, or a claim without `driver`), then a headless one's last
    turn wb ran; {} when nothing says."""
    lst = listener() if lst is None else lst
    tid = target.get("thread")
    def claim() -> dict:  # its `driver.set_ts`: the setting the mod's step ran with
        d = lst.get("driver") if isinstance(lst.get("driver"), dict) else {}
        return _ran(listener_driver(lst), d.get("set_ts"), d.get("refused"))
    def beat(pid, sid) -> dict:
        row = ((store.beat_of(pid) or {}).get("sessions") or {}).get(sid)
        return _ran(_driver_row({"tool": "opencode", **row}), row.get("set_ts"), row.get("refused")) \
            if isinstance(row, dict) and _text(row.get("model")) else {}
    if not tid:
        if not lst:
            return {}
        return (beat(lst.get("pid"), lst.get("session")) or claim()) if lst.get("tool") == "opencode" else claim()
    t = thread_record(tid)
    if t is None:
        return {}
    if lst and _listens_in(t, lst) and (got := (beat(t.get("pid"), t.get("session")) or claim())
                                        if t["driver"] == "opencode" else claim()):
        return got
    if t["driver"] == "opencode" and (got := beat(t.get("pid"), t.get("session"))):
        return got
    last = _headless_last(tid)
    rep_ = (store.read_json(chat_dir() / DRIVER_RAN, None) or {}).get(tid)  # a host's own report (driver_report)
    # only one newer than wb's own newest turn there: a host's report from before wb took the thread
    # back (an OpenCode plugin's, of wb's own service switch read as a /models pick) said a model the
    # next service turn switched away from (the driver's eighteenth review, 2026-12-06)
    if isinstance(rep_, dict) and _report_newer(rep_, last) and (got := _ran(rep_, rep_.get("set_ts"), rep_.get("refused"))):
        return got
    if last:
        model, _, variant = (last.get("model") or "").partition("#")
        # `reverts`: a turn off the service runs `-m opencode_model()` again once the setting is cleared
        # (driver_view), as a Claude turn runs the session's own; a service session goes back to `back`,
        # the model it ran before wb switched it (headless._service_turn): read as keeping the set model
        # while the next turn switched back (the driver's ninth review, 2026-12-05); one never switched keeps its own
        service = last.get("host") == "service"
        return {**_ran({"model": model, "effort": last.get("effort") or variant}, last.get("set_ts"), last.get("refused")),
                **({"reverts": True} if t["driver"] == "opencode" and not service else {}),
                **({"back": last["back"]} if service and _text(last.get("back")) else {})}
    return {}


def _headless_last(tid: str) -> dict | None:
    """The newest turn wb ran in thread ``tid``, with whatever it carried: a model cleared since ran
    on the engine's own, and an older turn's read as still running (its review). One whose engine
    refused the set model (`refused`: run again on the session's own, headless.turn) counts, run or
    not, as the hosts' reports do: a typo'd model read as what every next turn ran on (the driver's
    eighth review, 2026-12-05). None when wb ran none."""
    from . import headless
    return next((r for r in reversed(headless.turns(tid))
                 if r.get("outcome") in ("ran", "stopped", "interrupted") or _text(r.get("refused"))), None)


def _report_newer(rep_: dict, last: dict | None) -> bool:
    """Whether a host's DRIVER_RAN row ``rep_`` was written after wb's turn ``last`` ended (its
    `end`, else its start): with no turn, any row is."""
    if not last:
        return True
    at = rep_.get("ts")
    return isinstance(at, (int, float)) and not isinstance(at, bool) \
        and at > float(last.get("end") or last.get("ts") or 0)


def _ran_since(s: dict, ran: dict) -> bool:
    """Whether the host's report ``ran`` is of a turn run on setting ``s``: it names the setting's
    `ts` (`set_ts`), or it changed since the setting was made (`was`, the report then), or it names
    the set model. Names alone can't say: the mod reports the API's resolved id for an alias, and the
    effort stayed null for good after a model set as `opus` (its review)."""
    if isinstance(ran.get("set_ts"), (int, float)):
        return ran["set_ts"] >= s.get("ts", 0)
    if "was" in s and {k: ran.get(k) for k in ("model", "effort")} != {k: s["was"].get(k) for k in ("model", "effort")}:
        return True
    return s.get("model") == ran.get("model")


def driver_tool(target: dict, lst: dict | None = None) -> str:
    """Which driver runs ``target``: its thread's, else the listener's."""
    tool = (target.get("thread") or "").partition(":")[0]
    if tool in DRIVER_TOOLS:
        return tool
    lst = listener() if lst is None else lst
    return listener_driver(lst)["tool"] if lst else "claude"


def driver_view(target: dict, lst: dict | None = None, doc: dict | None = None) -> dict:
    """What ``target``'s next turn runs on, `{tool, model, effort}`: the setting where one is set,
    else what its host last reported running, else None. A model set but not yet run keeps no
    effort of the model before it: its own default (None) unless one is set. A set model the host
    refused (its report's `refused` is it, on this setting's `ts`) reads as what the host runs
    instead, its effort too: a typo'd model stayed in the header and health while every turn ran on
    the session's own (the driver's second review, 2026-12-05). A report of a setting cleared since
    reads as the session's own where its host goes back to it (_driver_next)."""
    lst = listener() if lst is None else lst
    tool = driver_tool(target, lst)
    read = _driver_read(target, tool, lst)
    s, ran = driver_setting(read, doc, lst), driver_ran(target, lst)
    model, effort = _driver_next(s, ran, _reverts(read, tool, ran, doc, lst))
    return {"tool": tool, "model": model, "effort": effort}


def _driver_read(target: dict, tool: str, lst: dict | None = None) -> dict:
    """The target whose row is read as ``target``'s setting: itself, or for a Claude one by listener
    key (a mod whose `wb events` restarted: its thread not live yet) the listener's own registered
    thread (state on, its process alive), the row the mod's readDriver goes on reading. Read, never
    written: a POST there still answers 409 not_registered. GET said the host's report of the step
    before a row replaced since, a model the next turn doesn't run (the driver's sixteenth review,
    2026-12-05)."""
    if target.get("thread") or tool != "claude":
        return target
    lst = listener() if lst is None else lst
    own = next((x for x in threads() if _listens_in(x, lst) and x.get("state") == "on"
                and _alive(x.get("pid"), x.get("start"))), None)
    return {**target, "thread": own["thread"]} if own is not None else target


def _reverts(target: dict, tool: str, ran: dict, doc: dict | None = None, lst: dict | None = None) -> bool:
    """_driver_next's ``reverts`` for ``target``: a Claude conversation's, or OpenCode's off the
    service (its report's `reverts`); a Claude one by listener key whose listener has its own thread
    (_driver_read) the thread's rule, that thread's row read as its setting. For one not on the
    roster at all (no setting read for it) only once no row holds the report's `set_ts`: a mod whose
    `wb events` restarted runs its thread's setting on, and GET said its own default (the driver's
    fourteenth review, 2026-12-05)."""
    target = _driver_read(target, tool, lst)
    if target.get("thread"):
        return tool == "claude" or bool(ran.get("reverts"))
    if tool != "claude":
        return False
    doc = driver_doc() if doc is None else doc
    return not any(r.get("ts") == ran.get("set_ts") for r in doc["threads"].values())


def driver_effort_model(target: dict, lst: dict, model: str | None = None) -> str | None:
    """The model an effort sent with ``model`` (None: not named; "": cleared) goes with: the one
    the next turn runs once the setting is written (_driver_next on it, its `ts` new, so a refusal
    of the setting before it no longer stands: that setting tries the set model again), a headless
    OpenCode conversation off its service's opencode_model() where that's its own. An effort alone
    after a refusal was checked on the model the host ran instead, while the next turn tried the set
    model again at it, and one after a clear off the service was refused `no_effort` (the driver's
    eleventh review, 2026-12-05; a clear's, its tenth). GET's `efforts` are this model's. A
    sandboxed conversation's: the setting's model where its profile's rule takes it, else its
    profile's role's model (sandbox._choose's), never the orchestrator's (the turn review,
    2026-12-07: an effort was checked against the orchestrator's model before its first turn)."""
    if box := sandboxed(thread_record(target.get("thread")) if target.get("thread") else None):
        return _sandbox_next_model(target["thread"], box, model)
    tool = driver_tool(target, lst)
    read = _driver_read(target, tool, lst)  # a mod's `wb events` restarting: its own thread's row (driver_view)
    s, ran = driver_setting(read, None, lst), driver_ran(target, lst)
    inf = float("inf")
    if model is not None:
        new = {"model": model or None, **({} if model else {"cleared": inf})}
    elif s:
        new = {"model": s.get("model"), **({"cleared": s["cleared"]} if "cleared" in s else {})}
    else:
        new = {"model": None, "cleared": inf}  # an effort alone on no row: driver_set stamps the clear's time
    on = _driver_next({**new, "effort": "-", "ts": inf}, ran, _reverts(read, tool, ran, None, lst))[0]
    if on is None and ran.get("reverts"):
        from . import headless
        on = headless.opencode_model() or None
    return on


def _sandbox_next_model(tid: str, box: str, model: str | None) -> str | None:
    """The model sandboxed conversation ``tid`` (profile ``box``) runs next with setting model
    ``model`` (None: as set now; "": cleared), as sandbox._choose picks it; None when its role
    resolves to none."""
    from . import profiles, sandbox
    p = profiles.load(box)
    want = model if model is not None else (driver_setting({"thread": tid}).get("model") or "")
    if isinstance(want, str) and want and not profiles.model_refusal(p, want):
        return want.split("#", 1)[0]
    try:
        return sandbox.role_model(p)[0].id
    except sandbox.Refused:
        return None


def _driver_next(s: dict, ran: dict, reverts: bool) -> tuple[str | None, str | None]:
    """The (model, effort) the next turn runs on, from setting ``s`` and the host's report ``ran``.
    - The host refused the setting (its report's `refused`, on this setting's `ts`): what it runs
      instead, its effort too. The effort stayed the setting's after OpenCode had reverted the session
      to its previous model and variant (the driver's third review, 2026-12-05). A refusal stands only
      until the next change (model, effort or a clear): that setting tries the set model again, as the
      mod and the plugin do; an effort set after one read as applied while no host ran it, and one
      cleared after it read as the old effort (the driver's ninth review, 2026-12-05).
    - ``reverts`` (Claude's turns, OpenCode's off the service: a cleared setting runs the session's
      own again) and the report is of a setting no longer in force (its `set_ts`, and no setting, or
      one with no model and a model cleared after it, `cleared`): its own default (None; a refusal's
      report names the session's own), the effort only a setting's. A clear reported the cleared model
      as what the next turn runs (the driver's third review, 2026-12-05); so did an effort set after a
      clear, the row gone (its fourth, 2026-12-05). A service session wb switched goes back to its
      report's `back`, at the setting's effort or else back's variant (the driver's ninth review); one
      never switched keeps its model, so its report stands.
    - Else the setting over the report; a model set but not yet run keeps no effort of the one before."""
    st = ran.get("set_ts")
    if s and _text(ran.get("refused")) and st == s.get("ts"):
        return ran.get("model"), ran.get("effort")
    if (reverts or ran.get("back")) and isinstance(st, (int, float)) and not s.get("model") \
            and (not s or st < s.get("cleared", float("-inf"))):
        if ran.get("back"):  # a service session switched back to the model it ran before wb's switch
            back, _, variant = ran["back"].partition("#")
            return back, s.get("effort") or variant or None
        return ran.get("model") if ran.get("refused") else None, s.get("effort")
    if s.get("model") and st == s.get("ts"):
        # the host ran this very setting: the effort it says it ran, none included (the mod claims null
        # for an effort equal to its step's own, which it can't tell applied): read as the setting's
        # while the host ran the model's own default (the driver's ninth review, 2026-12-05)
        return s["model"], ran.get("effort")
    moved = bool(s.get("model")) and not _ran_since(s, ran)
    return s.get("model") or ran.get("model"), s.get("effort") or (None if moved else ran.get("effort"))


def driver_repo(target: dict, lst: dict | None = None) -> str:
    """The project ``target`` runs in (its history's key): its thread's, else the listener's
    directory's repository; "" for none."""
    if tid := target.get("thread"):
        return _where(thread_record(tid) or {})
    lst = listener() if lst is None else lst
    return (named_repo_or_none(lst.get("cwd")) or "") if lst and isinstance(lst.get("cwd"), str) else ""


def driver_models_path() -> Path:
    """The user's own list of driver models, beside chat.json (never models.json: the GPU models')."""
    return config_path().with_name(DRIVER_MODELS)


def _catalog(tool: str) -> list[tuple[str, str]]:
    """OpenCode's configured models, (id, label): the GPU models in its config and the API models
    its catalog lists, as hosted.json has them now (never read again here: a request answers at
    once); [] for Claude Code, whose models wb never names."""
    if tool != "opencode":
        return []
    from . import models
    out: list[tuple[str, str]] = []
    with contextlib.suppress(Exception):  # a broken config or cache lists nothing, never fails the read
        out += [(m.id, m.label) for m in models.discover().values()]
    with contextlib.suppress(Exception):
        out += [(m.id, m.label) for m in models._models_of(models._read_hosted()).values()]
    return out


def driver_variants(model: str | None) -> list[str] | None:
    """An OpenCode model's variants, its effort levels: its catalog entry's (model.list's `[{id,
    settings}]`) or its config entry's (`{<id>: settings}`); None for none, or a model not listed."""
    if not model:
        return None
    from . import models
    bare = model.split("#", 1)[0]
    try:
        m = models.discover().get(bare) or models._models_of(models._read_hosted(), only=bare).get(bare)
    except Exception:
        return None
    v = (m.config or {}).get("variants") if m is not None else None
    ids = [x["id"] for x in v if isinstance(x, dict) and isinstance(x.get("id"), str) and x["id"]] \
        if isinstance(v, list) else [k for k in v if isinstance(k, str) and k] if isinstance(v, dict) else []
    return list(dict.fromkeys(ids)) or None


def driver_efforts(tool: str, model: str | None) -> list[str] | None:
    """The effort levels ``model`` takes: Claude's every level, OpenCode's its variants (or None)."""
    return list(CLAUDE_EFFORTS) if tool == "claude" else driver_variants(model)


def _driver_history(repo: str | None, doc=None) -> dict:
    """driver-history.json's lists for project ``repo``, by driver; {} for a flat list from before."""
    doc = store.read_json(chat_dir() / DRIVER_HISTORY, None) if doc is None else doc
    got = doc.get(repo) if isinstance(doc, dict) and repo else None
    return {k: v for k, v in got.items() if k in DRIVER_TOOLS and isinstance(v, list)} \
        if isinstance(got, dict) else {}


def driver_choices(target: dict) -> dict:
    """GET /api/driver's answer for ``target``: `{thread, driver, models, efforts, free_text}`.
    `models`: the current one, those set before in its project for its driver (newest first), the user's list
    (driver-models.json, by tool), and for OpenCode the configured ones from its catalog, each
    once, `{id, label?, source}`."""
    lst = listener()
    view = driver_view(target, lst)
    tool, repo = view["tool"], driver_repo(target, lst)
    seen: dict[str, dict] = {}
    def add(mid, source, label=None):
        if isinstance(mid, str) and mid and len(mid) <= DRIVER_MODEL_MAX and mid not in seen:
            seen[mid] = {"id": mid, **({"label": label} if label and label != mid else {}), "source": source}
    add(view["model"], "current")
    for mid in _driver_history(repo).get(tool, [])[:DRIVER_HISTORY_KEEP]:
        add(mid, "history")
    mine = store.read_json(driver_models_path(), None)
    for mid in (mine.get(tool) if isinstance(mine, dict) and isinstance(mine.get(tool), list) else []):
        add(mid, "list")
    for mid, label in _catalog(tool):
        add(mid, "catalog", label)
    return {"thread": driver_thread(target), "driver": view, "models": list(seen.values()),
            "efforts": driver_efforts(tool, driver_effort_model(target, lst)), "free_text": True}


def driver_said_by(by: str) -> str:
    """Who a change's row names: an agent's (`agent:<name>`) or a delegate's (`via:<name>`) token
    by its name, the user "you", an orchestrator's own `wb driver` "the orchestrator"."""
    if by.startswith(("via:", "agent:")):
        return by.partition(":")[2]
    return "you" if by in ("user", "terminal") else "the orchestrator" if by in DRIVER_TOOLS + ("other",) else by


def driver_set(target: dict, model: str | None = None, effort: str | None = None, by: str = "user") -> dict:
    """Set ``target``'s model and/or effort from its next turn (None: not named; "": cleared, the
    host's own): checked (RouteRefused 400 `bad_model`, `bad_effort`, `no_effort`), kept in
    driver.json under driver.lock, the model in its project's history, and an `auto` row in the
    conversation saying so (seen at once: no phone buzzes for it). A model change resets the effort
    to that model's own unless the same call names one. Accepted while a turn runs: it applies from
    the next. The view after it, as driver_view."""
    if model is None and effort is None:
        raise RouteRefused(400, "name a model or an effort")
    lst = listener()
    tool = driver_tool(target, lst)
    if model is not None:
        if not isinstance(model, str) or len(model) > DRIVER_MODEL_MAX or (model and not model.isprintable()) \
                or model != model.strip():
            raise RouteRefused(400, f"a model is a name of up to {DRIVER_MODEL_MAX} characters, no spaces "
                                    "around it and no control characters", "bad_model")
        if "<" in model or ">" in model:
            # a placeholder left in (the Connect page's `<model>`): no model's name has either. Claude
            # Code's free text took the card's literal MODEL, set it, said it and kept it in the
            # project's history (the driver's ninth review, 2026-12-05)
            raise RouteRefused(400, f"{model[:80]} is a placeholder: name a model in its place", "bad_model")
        if model and tool == "opencode":
            from . import routes
            parsed = routes.driver_ref(model)
            if parsed is None:
                raise RouteRefused(400, f"{model} isn't an OpenCode model: name it provider/id", "bad_model")
            if parsed[2]:  # provider/id#variant: the variant is the effort, unless the call names one
                model = f"{parsed[0]}/{parsed[1]}"
                effort = parsed[2] if effort is None else effort
        if model and (box := sandboxed(thread_record(target.get("thread")) if target.get("thread") else None)):
            # 4.1: a sandboxed conversation's model only within its profile's rule, the sentence to
            # show (2026-12-07); "" clears the setting back to the role's model, always allowed
            from . import profiles
            if why := profiles.model_refusal(profiles.load(box), model):
                raise RouteRefused(409, f"sandbox: {box}: {why}", "profile_model")
    if effort is not None and not isinstance(effort, str):
        raise RouteRefused(400, "an effort is a level's name", "bad_effort")
    tid = target.get("thread")
    if not tid:
        # a conversation that listens with no thread on the roster yet: nothing is written, as no
        # host reads a row by listener key any more (the driver's fourteenth review, 2026-12-05)
        if target.get("session"):
            raise RouteRefused(409, DRIVER_NOT_REGISTERED, "not_registered")
        raise RouteRefused(404, "no conversation listens now", "no_thread")
    if effort:
        # the model it goes with: the one the next turn runs once this setting is written, never the
        # cleared one nor the one a host ran in place of a refused one (the driver's tenth and eleventh
        # reviews, 2026-12-05: driver_effort_model)
        on = driver_effort_model(target, lst, model)
        levels = driver_efforts(tool, on)
        if not levels:
            raise RouteRefused(400, f"{on} has no effort levels" if on else
                               "this conversation's model isn't known yet, so it has no effort levels: set a model first",
                               "no_effort")
        if effort not in levels:
            said = levels[0] if len(levels) == 1 else ", ".join(levels[:-1]) + " or " + levels[-1]
            raise RouteRefused(400, f"{effort[:80]} is no effort level here: {said}", "bad_effort")
    repo = driver_repo(target, lst)
    path, hpath = chat_dir() / DRIVER_FILE, chat_dir() / DRIVER_HISTORY
    with store.locked(chat_dir() / "driver.lock"):
        doc = driver_doc()
        had, now = _set_row(doc, tid) or {}, store.now()
        cur = {**{f: _text(had.get(f)) for f in ("model", "effort")},
               **({"was": had["was"]} if isinstance(had.get("was"), dict) else {}),
               **({"cleared": had["cleared"]} if isinstance(had.get("cleared"), (int, float)) else {})}
        if model is not None:
            # what the host reported as the model changed (`was`): a report that differs is of a turn
            # run on this setting, whatever name the host gives the model (_ran_since); a clear's time
            # (`cleared`): a report of a step before it is of a model no longer set (_driver_next)
            cur = {"model": model or None, "effort": None,
                   "was": {f: v for f, v in driver_ran(target, lst).items() if f in ("model", "effort")},
                   **({} if model else {"cleared": now})}
        elif not had:
            # an effort alone on no row: a model cleared before it had popped the row (both null), and
            # the report of a step on the cleared model read again as what runs next (the driver's
            # fourth review, 2026-12-05). With no row a report of a setting is of one gone, so the
            # row says so from now, as the clear's did; later efforts keep that time, not their own
            cur["cleared"] = now
        if effort is not None:
            cur["effort"] = effort or None
        if cur["model"] is None and cur["effort"] is None:
            doc["threads"].pop(tid, None)  # both the host's own again: no row
        else:
            doc["threads"][tid] = {**cur, "ts": now, "by": str(by)[:80]}
        store.write_json(path, doc)
        if model and repo:
            hist = store.read_json(hpath, None)
            hist = hist if isinstance(hist, dict) else {}
            mine = _driver_history(repo, hist)
            was = [m for m in mine.get(tool) or [] if isinstance(m, str) and m != model]
            hist[repo] = {**mine, tool: [model, *was][:DRIVER_HISTORY_KEEP]}
            store.write_json(hpath, hist)
    view = driver_view(target, lst)
    text = DRIVER_SAID.format(model=view["model"] or "its own default",
                              effort=f" · effort: {view['effort']}" if view["effort"] else "", by=driver_said_by(str(by)))
    with contextlib.suppress(ValueError, OSError):
        # a note of the host's kind (`auto`: never an answer to anyone's message), from no process
        # of Claude's (a `wb driver` in its Bash stamped its pid, and the mod's owed count read it)
        row = send(text, "claude", auto=True, note="driver", to=["user"], claude_pid=None, driver=None, thread=tid,
                   own=True)  # wb's own words, a sandboxed conversation's too (send's guard, 2026-12-07)
        mark_seen([row["id"]], "driver")
    # that it changed and who changed it. Never the model's name: on Claude Code it is free text,
    # and an agent's token may set it (AGENT_MAY). An effort is one of the levels its host lists
    console.say(SRC, "driver set", thread=_said(tid), model=None if model is None else "set" if model else "cleared",
                effort=None if effort is None else _said(effort, LEVEL_SAID) if effort else "cleared",
                by=_said(str(by)))
    return view


def listening_driver(lst: dict) -> dict:
    """listener_driver with the listening conversation's setting over it (driver_view): what its
    next turn runs on, as the page's header, /api/health and the commander show it. The lookup runs
    only while driver.json holds a row, and rows stay until cleared (a closed conversation's too), so
    after a first setting every call pays for it: a stream's snapshot takes it once a wake from
    Handler._listening, shared by every stream (the driver's twenty-first review, 2026-12-06)."""
    d = listener_driver(lst)
    doc = driver_doc()
    def own() -> dict:  # no setting: a Claude claim of a step on one cleared since is the session's own again
        c = lst.get("driver") if isinstance(lst.get("driver"), dict) else {}
        if d["tool"] != "claude" or not isinstance(c.get("set_ts"), (int, float)):
            return d
        m, e = _driver_next({}, _ran(d, c.get("set_ts"), c.get("refused")), True)
        return {"tool": d["tool"], **({"model": m} if m else {}), **({"effort": e} if e else {})}
    if not doc["threads"]:
        return own()
    try:
        target = interrupt_target()
    except RouteRefused:
        return own()
    s = driver_setting(target, doc, lst)
    if not s and target.get("thread"):
        return own()
    v = driver_view(target, lst, doc)
    return {"tool": d["tool"], **{k: v[k] for k in ("model", "effort") if v[k]}}


# ---- a conversation's controls (2026-12-05): compact, usage, activity, permission mode ----
# A client that drives a conversation from elsewhere (the Emacs commander, a script, another agent)
# could stop it (interrupt) and set its model (driver), but not make room in its context, read how
# full that context and the account's rate limits are, follow what it is doing, or read and switch
# its permission mode: each only at its terminal (/compact, the status line, Shift+Tab, Tab). Routed
# as the interrupt's (interrupt_target: the same reach, 403s and 404 `no_thread`), and answered from
# what the hosts report, never a key pressed:
# - usage and mode: the host's report. The listening Claude Code mod writes them in its claim
#   (`usage`, `mode`: session.measure's figures, the permission mode its hooks see); any other
#   conversation's host, and OpenCode's, through `wb chat thread --usage J --mode M --modes L`
#   (HOSTS_FILE, written only on a change). A GET never waits on a host.
# - activity: what the page's state line says (driver_state) for the listening conversation, with
#   `since` from its claim; for another, its dialog's open notice (waiting) or wb's turn in it
#   (working), else idle with an empty line.
# - compact and mode changes: a request in CONTROL_FILE, as an interrupt's, which the host acts on
#   natively (the mod's `$.session.compact` between turns; OpenCode's `session.compact` queued
#   behind a running turn, `session.switchAgent`) and answers with `wb chat control <id> <verdict>`;
#   the asker waits up to CONTROL_WAIT. No answer is 409 `no_answer`, the request withdrawn: a host
#   from before them, or none. A conversation wb runs headless has no host to ask: 409 `not_here`.
HOSTS_FILE = "hosts.json"      # {threads: {<tid>: {usage?, mode?, modes?, busy?, since?, chat_mode?, ts}}, sessions: {<key>: …}}
CONTROL_FILE = "control.json"  # {requests: [{id, kind, ts, thread, session, pid, by, instructions?, mode?}]}
CONTROLS = "controls.jsonl"    # the hosts' answers: {id, verdict, ts, why?}
CONTROL_FOR = 30               # seconds a request is live for a host to take
CONTROL_WAIT = 5.0             # seconds the asker waits for the host's answer
CONTROL_KEEP = 20              # requests kept at once
CONTROL_VERDICTS = {"compact": ("now", "next_turn", "nothing", "refused"), "mode": ("switched", "refused")}
INSTRUCTIONS_MAX = 2000        # characters of what a compaction's summary must keep
MODE_MAX = 64                  # characters of a mode's name
# Claude Code's permission modes as its hooks name them (`permission_mode`); one it reports beyond
# these (auto, dontAsk) is listed too
CLAUDE_MODES = ("default", "acceptEdits", "plan", "bypassPermissions")
# The agents an agent token may switch a conversation to: OpenCode's default and read-only ones, and
# the Workbench agent (the plugin's AGENT: Build's permissions and the question tool, no wider; the
# batch's third review, 2026-12-05: a token that switched to plan could never switch back); any other
# (a user's own may allow everything) needs a user token (the owner, 2026-12-05)
AGENT_MODES = ("build", "plan", "workbench")
NOT_SETTABLE = "Claude Code's permission mode can't be changed from here: press Shift+Tab in its terminal"
NOT_HERE = "wb runs this conversation headless: no terminal hosts it to {what}"
NO_MODES = ("this conversation's host can't switch its mode from here (its plugin listed no modes: update it with "
            "wb setup --opencode)")
MODE_SAID = "Mode: {mode}, from the next prompt (by {by})"
LIMITS_MAX = 10                # rate-limit windows a report may carry


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v else None


def usage_of(u) -> dict | None:
    """A host's usage report as the API serves it, `{context: {used, limit, percent}|null,
    limits: [{kind, percent, resets_at|null}]|null}`, each part checked; None for no report."""
    if not isinstance(u, dict):
        return None
    c, ctx = u.get("context"), None
    if isinstance(c, dict) and (limit := _num(c.get("limit"))) and limit > 0:
        used = max(0, int(_num(c.get("used")) or 0))
        pct = _num(c.get("percent"))
        pct = round(100 * used / limit) if pct is None else pct
        ctx = {"used": used, "limit": int(limit), "percent": max(0, min(100, round(pct)))}
    lim = u.get("limits")
    limits = [{"kind": x["kind"][:40], "percent": round(_num(x.get("percent")) or 0.0, 1),
               "resets_at": x["resets_at"][:40] if isinstance(x.get("resets_at"), str) and x["resets_at"] else None}
              for x in lim if isinstance(x, dict) and isinstance(x.get("kind"), str) and x["kind"]
              and _num(x.get("percent")) is not None][:LIMITS_MAX] if isinstance(lim, list) else None
    return {"context": ctx, "limits": limits}


def host_report(tid: str | None, key: str | None, **fields) -> dict:
    """A host's report of its conversation (`wb chat thread --usage J --mode M --modes L --working
    0|1 --chat-mode M`): ``fields`` (`usage`, `mode`, `modes`, `busy`, `chat_mode`; None: not said)
    merged into HOSTS_FILE's row for thread ``tid``, else listener key ``key``, under hosts.lock,
    written only on a change (every write wakes the streams); `since`, when `busy` last changed.
    `chat_mode`: the agent the chat itself switched an OpenCode conversation to, "" removing it: the
    plugin's chatAgent, read back after a restart, which forgot it and cut the conversation off
    (the batch's eighth review, 2026-12-05). The row after it. ValueError for a field of another shape,
    and for a sandboxed conversation, by its thread or its session (SANDBOX_NO_HOST)."""
    if not (tid or key):
        raise ValueError("a thread or a session")
    if sandboxed(thread_record(tid or store.thread_of(key))):
        raise ValueError(SANDBOX_NO_HOST)
    row: dict = {}
    if fields.get("usage") is not None:
        if (u := usage_of(fields["usage"])) is None:
            raise ValueError("usage is {context: {used, limit, percent?}|null, limits: [{kind, percent, resets_at?}]|null}")
        row["usage"] = u
    if fields.get("mode") is not None:
        if not (isinstance(fields["mode"], str) and 0 < len(fields["mode"]) <= MODE_MAX and fields["mode"].isprintable()):
            raise ValueError(f"a mode is a name of up to {MODE_MAX} printable characters")
        row["mode"] = fields["mode"]
    drop = fields.get("chat_mode") == ""
    if fields.get("chat_mode"):
        if not (isinstance(fields["chat_mode"], str) and len(fields["chat_mode"]) <= MODE_MAX
                and fields["chat_mode"].isprintable()):
            raise ValueError(f"a mode is a name of up to {MODE_MAX} printable characters")
        row["chat_mode"] = fields["chat_mode"]
    if fields.get("modes") is not None:
        modes = fields["modes"]
        if not (isinstance(modes, list) and all(isinstance(m, str) and 0 < len(m) <= MODE_MAX for m in modes)):
            raise ValueError("modes is a list of names")
        row["modes"] = list(dict.fromkeys(modes))[:50]
    if fields.get("busy") is not None:
        if not isinstance(fields["busy"], bool):
            raise ValueError("busy is true or false")
        row["busy"] = fields["busy"]
    bucket, k = ("threads", tid) if tid else ("sessions", key)
    with store.locked(chat_dir() / "hosts.lock"):
        doc = hosts_doc()
        was = doc[bucket].get(k) or {}
        if "busy" in row and (bool(was.get("busy")) != row["busy"] or _num(was.get("since")) is None):
            row["since"] = round(store.now(), 3)  # GET /api/activity's `since`, as the listener claim's
        new = {**{f: v for f, v in was.items() if f != "ts" and not (drop and f == "chat_mode")}, **row}
        if new != {f: v for f, v in was.items() if f != "ts"}:
            doc[bucket][k] = {**new, "ts": store.now()}
            store.write_json(chat_dir() / HOSTS_FILE, doc)
        return doc[bucket].get(k) or {}


def hosts_adopt(tid: str) -> None:
    """Thread ``tid``, just registered, takes the host report kept under the listener key it holds
    (each field its own row lacks), under hosts.lock, and the key's row goes. OpenCode's plugin
    reported the chat's mode switch (`chat_mode`) as the listening session while no thread was on
    the roster, the thread's first report made a row without it, and after a restart the plugin read
    only the thread's: the conversation was cut off the web chat again (the batch's ninth review,
    2026-12-05)."""
    if not hosts_doc()["sessions"]:
        return
    lst = listener()
    key = lst.get("session") if lst else None
    t = thread_record(tid) if isinstance(key, str) else None
    if not (t and _listens_in(t, lst)):
        return
    with store.locked(chat_dir() / "hosts.lock"):
        doc = hosts_doc()
        if (row := doc["sessions"].get(key)) is None:
            return
        doc["threads"][tid] = {**row, **(doc["threads"].get(tid) or {})}
        doc["sessions"].pop(key)
        store.write_json(chat_dir() / HOSTS_FILE, doc)


def hosts_doc() -> dict:
    """HOSTS_FILE as `{threads: {…}, sessions: {…}}`, every row a dict; empty ones for none."""
    got = store.read_json(chat_dir() / HOSTS_FILE, None)
    got = got if isinstance(got, dict) else {}
    return {k: {i: r for i, r in got[k].items() if isinstance(i, str) and isinstance(r, dict)}
            if isinstance(got.get(k), dict) else {} for k in ("threads", "sessions")}


def _is_listener(target: dict, lst: dict | None) -> bool:
    """Whether interrupt_target's ``target`` is the listening conversation."""
    if not lst:
        return False
    if not target.get("thread"):
        return bool(target.get("session"))
    t = thread_record(target["thread"])
    return t is not None and _listens_in(t, lst)


def host_row(target: dict, lst: dict | None = None) -> dict:
    """What ``target``'s host last reported, `{usage?, mode?, modes?}`: HOSTS_FILE's row, with the
    listener claim's fields over it for the listening conversation (the mod writes them there)."""
    lst = listener() if lst is None else lst
    doc = hosts_doc()
    tid, key = target.get("thread"), target.get("session")
    row = dict(doc["threads"].get(tid) or {}) if tid else dict(doc["sessions"].get(key) or {}) if key else {}
    if not row and tid and lst and _is_listener(target, lst):
        row = dict(doc["sessions"].get(lst.get("session")) or {})  # reported before its thread was known
    if _is_listener(target, lst):
        row.update({f: lst[f] for f in ("usage", "mode", "modes") if f in lst})
    return row


def _headless_here(target: dict, lst: dict | None = None) -> bool:
    """Whether wb runs ``target`` headless now, with no host of its own to ask."""
    tid = target.get("thread")
    t = thread_record(tid) if tid else None
    if t is None or _is_listener(target, lst):
        return False
    from . import headless
    return dispatched(t) or headless.running(tid)


def usage_view(target: dict, lst: dict | None = None) -> dict:
    """GET /api/usage's answer for ``target``: `{thread, context, limits}` (usage_of; nulls with
    no report)."""
    u = usage_of(host_row(target, lst).get("usage")) or {"context": None, "limits": None}
    return {"thread": target.get("thread"), **u}


ACTIVITY_ROWS = 100            # a conversation's newest rows activity_view looks through for an open dialog


def activity_view(target: dict, lst: dict | None = None) -> dict:
    """GET /api/activity's answer for ``target``: `{thread, state: idle|working|waiting, line,
    tool, what, since}`, in the page's state line's words (driver_state; `line` "" while idle). The
    listening conversation's from its claim (`busy`, `waiting`, `since`); another's from its dialog's
    open notice (waiting), a turn wb runs in it, or its live host's report (HOSTS_FILE `busy`,
    `since`: working)."""
    lst = listener() if lst is None else lst
    tid = target.get("thread")
    out = {"thread": tid, "state": "idle", "line": "", "tool": None, "what": None, "since": None}
    if _is_listener(target, lst):
        st = driver_state(lst, rows=[])
        w = st.get("waiting") or {}
        since = w.get("since") if st["state"] == "waiting" else _num(lst.get("since"))
        if st["state"] not in ("working", "waiting"):
            return {**out, "since": since}
        return {**out, "state": st["state"], "line": st["line"], "tool": w.get("tool") or None,
                "what": w.get("what") or None, "since": since}
    t = thread_record(tid) if tid else None
    if t is None:
        return out
    from . import headless
    driver = story.driver_of(t["driver"])
    now = store.now()
    # its own newest rows through the offsets index, and the receipts' tail only when a dialog may be
    # open: every stream wake runs this for a conversation that isn't the listener, and thread()
    # parsed both 4 MiB tails again, turns.jsonl whole below (the batch's third review, 2026-12-05)
    open_ = [r for r in thread_rows(tid, ACTIVITY_ROWS) if r.get("from") == "notice"
             and now - (r.get("ts") or 0) < ASK_STALE and r.get("kind") in WAIT_KINDS]
    settled = newest_receipts() if open_ else {}
    notice = next((r for r in reversed(open_) if r["id"] not in settled), None)
    if notice:
        tool = str(notice.get("tool") or "").removeprefix("mcp:") or "a tool"
        what = story.text(f"wait.{notice['kind']}", driver, tool=tool)
        return {**out, "state": "waiting", "line": story.text("state.waiting", driver, what=what),
                "tool": notice.get("tool") or None, "what": notice.get("what") or None, "since": _num(notice.get("ts"))}
    where = _tilde(_where(t)) or "its directory"
    if (began := headless.turn_began(tid)) is not None or headless.running(tid):
        if profile := sandboxed(t):
            # its agent runs in an empty directory, never the origin project, whose path the line
            # named (the turn review, 2026-12-07): SAY_SANDBOX's words, as thread_state's
            return {**out, "state": "working", "line": SAY_SANDBOX["running"].format(profile=profile), "since": began}
        return {**out, "state": "working", "line": story.text("state.working", driver, where=where), "since": began}
    # a terminal that hosts it and isn't the listener (#1702's second session; the batch's first
    # review, 2026-12-05: it read idle for its whole turn): its host's report, while that host lives
    rep = hosts_doc()["threads"].get(tid) or {}
    if "busy" in rep and live_host(t):
        if rep["busy"]:
            return {**out, "state": "working", "line": story.text("state.working", driver, where=where),
                    "since": _num(rep.get("since"))}
        return {**out, "since": _num(rep.get("since"))}
    ends = [float(r["end"]) for r in store.read_jsonl_tail(headless.thread_dir(tid) / "turns.jsonl", 1 << 16)
            if isinstance(r, dict) and _num(r.get("end")) is not None]
    return {**out, "since": max(ends) if ends else None}


def mode_view(target: dict, lst: dict | None = None) -> dict:
    """GET /api/mode's answer for ``target``: `{thread, mode, modes, settable}`. Claude Code's mode
    as its hooks name it, never settable from here; OpenCode's, the session's primary agent, among
    the primary agents its plugin listed (never wb's own task agents), settable once it reported
    them. A headless conversation wb runs: none."""
    lst = listener() if lst is None else lst
    out = {"thread": target.get("thread"), "mode": None, "modes": [], "settable": False}
    # `how` while not settable: what POST would answer, for a client to show without asking (the
    # Emacs commander's question, 2026-12-05)
    if sandboxed(thread_record(out["thread"]) if out["thread"] else None):
        return {**out, "how": SANDBOX_NO_MODE}
    if _headless_here(target, lst):
        return {**out, "how": NOT_HERE.format(what="switch its mode")}
    row = host_row(target, lst)
    mode = row.get("mode") if isinstance(row.get("mode"), str) and row["mode"] else None
    if driver_tool(target, lst) == "claude":
        return {**out, "mode": mode, "modes": [*CLAUDE_MODES, *([mode] if mode and mode not in CLAUDE_MODES else [])],
                "how": NOT_SETTABLE}
    modes = [m for m in row.get("modes") or [] if isinstance(m, str) and m and not m.startswith("wb-")]
    return {**out, "mode": mode, "modes": modes or ([mode] if mode else []), "settable": bool(modes),
            **({} if modes else {"how": NO_MODES})}


def _live_controls() -> list[dict]:
    """CONTROL_FILE's requests under CONTROL_FOR old; the caller holds control.lock."""
    got = store.read_json(chat_dir() / CONTROL_FILE, None)
    now = store.now()
    return [r for r in (got.get("requests") if isinstance(got, dict) else None) or []
            if isinstance(r, dict) and isinstance(r.get("id"), str) and now - float(r.get("ts") or 0) <= CONTROL_FOR]


def _controls(edit=None) -> list[dict]:
    """The live control requests (CONTROL_FILE), under CONTROL_FOR old; ``edit`` (a function of
    that list returning the new one) rewrites them under control.lock."""
    with store.locked(chat_dir() / "control.lock"):
        reqs = _live_controls()
        if edit is not None:
            reqs = edit(reqs)[-CONTROL_KEEP:]
            store.write_json(chat_dir() / CONTROL_FILE, {"requests": reqs})
        return reqs


def control_answer(rid: str) -> dict | None:
    """The host's answer to control request ``rid`` (its first), else None."""
    return next((r for r in store.read_jsonl_tail(chat_dir() / CONTROLS, 1 << 16)
                 if isinstance(r, dict) and r.get("id") == rid), None)


def control_ask(target: dict, kind: str, by: str = "user", wait: float | None = None, **extra) -> dict | None:
    """Ask ``target``'s host for ``kind`` (`compact`, `mode`) through CONTROL_FILE, as an interrupt
    is asked (the same `pid`: its hosting process alone acts), waiting up to ``wait`` seconds
    (CONTROL_WAIT) for its answer, `{id, verdict, why?}`; None when none came. The request leaves
    the file either way, under control.lock with a last look for its answer, as control_answered
    looks for the request and records the answer under it: an answer is either this one's or
    refused to its host, never recorded once the asker gave up (the batch's third review,
    2026-12-05: a host's answer landing as the wait ended was carried out after 409 no_answer)."""
    tid, session = target.get("thread"), target.get("session")
    t = thread_record(tid) if tid else None
    lst = listener() or {}
    pid = (t or {}).get("pid") if tid else (lst.get("pid") if lst.get("tool") in ("opencode", "agy") else lst.get("parent"))
    rid = secrets.token_hex(8)
    req = {"id": rid, "kind": kind, "ts": store.now(), "thread": tid, "session": None if tid else session,
           "pid": pid if isinstance(pid, int) else None, "by": str(by)[:80], **extra}
    _controls(lambda reqs: [*reqs, req])
    deadline = time.monotonic() + max(0.0, CONTROL_WAIT if wait is None else wait)
    try:
        while time.monotonic() < deadline:
            if got := control_answer(rid):
                return got
            time.sleep(0.05)
    finally:
        with store.locked(chat_dir() / "control.lock"):
            reqs = _live_controls()
            if any(r["id"] == rid for r in reqs):
                store.write_json(chat_dir() / CONTROL_FILE, {"requests": [r for r in reqs if r["id"] != rid]})
            late = control_answer(rid)
    return late


def control_answered(rid: str, verdict: str, why: str | None = None) -> dict:
    """A host's `wb chat control <id> <verdict> [--why TEXT]`: its answer recorded once.
    ValueError for a malformed id, an id no live request has, or a verdict its kind doesn't take."""
    if not (isinstance(rid, str) and re.fullmatch(r"[0-9a-f]{16}", rid)):
        raise ValueError("an answer is <id> <verdict>")
    # one step under control.lock, as control_ask withdraws the request (the batch's third review)
    with store.locked(chat_dir() / "control.lock"):
        req = next((r for r in _live_controls() if r["id"] == rid), None)
        if req is None:
            raise ValueError(f"{rid} is no request asked now")
        takes = CONTROL_VERDICTS.get(str(req.get("kind")), ())
        if verdict not in takes:
            raise ValueError(f"a {req.get('kind')} answer is {'|'.join(takes)}")
        return control_answer(rid) or store.append_jsonl(chat_dir() / CONTROLS, {
            "id": rid, "verdict": verdict, "ts": store.now(), **({"why": why[:300]} if why else {})})


def _no_answer(what: str) -> RouteRefused:
    return RouteRefused(409, f"no host answered in {CONTROL_WAIT:g} seconds: the conversation's host may predate "
                             f"{what} from here, or be gone", "no_answer")


# compact.json in a sandboxed conversation's backing task (sandbox_compact_path): `{ts, by}`, its
# compact asked for its next turn (2026-12-07); the turn runner (sandbox.py) reads it and removes it
# once its server took it. Never instructions: OpenCode 2.4.1's POST /api/session/<id>/compact takes
# `{id?, delivery?}` alone (its /openapi.json, `additionalProperties: false`), so they were kept in
# chat/headless/<thread>/ and never sent (the reach review, 2026-12-07); they are refused instead
SANDBOX_COMPACT = "compact.json"
SANDBOX_NO_INSTRUCTIONS = ("a sandboxed conversation compacts without instructions: its OpenCode server's compact "
                           "takes none (send it again without them)")


def sandbox_compact_path(tid: str) -> Path:
    """Where sandboxed conversation ``tid``'s compact ask waits for its next turn: its backing task."""
    return store.sandbox_dir() / store.sandbox_name(tid) / SANDBOX_COMPACT
# a sandboxed conversation's mode (4.1: "Mode: refused whole"), POST's refusal and GET's `how`
SANDBOX_NO_MODE = "a sandboxed conversation has no permission prompts to set a mode for"


def compact(target: dict, instructions: str | None = None, by: str = "user") -> dict:
    """POST /api/compact for ``target``: `{thread, compacted, applies}` from its host's answer:
    `now` (compacting), `next_turn` (mid-turn: at its end), `nothing` (nothing to compact,
    `compacted: false`). RouteRefused 409 `not_here` (headless), `refused` (the host's why),
    `no_answer`. A sandboxed conversation's: asked of its next turn (SANDBOX_COMPACT, which the
    turn runner carries out through its OpenCode server before the prompt: the plan's 4.1,
    "compact works", 2026-12-07), `applies: "next_turn"`; with instructions 400
    `bad_instructions` (its server takes none)."""
    t = thread_record(target.get("thread")) if target.get("thread") else None
    if sandboxed(t):
        if instructions:
            raise RouteRefused(400, SANDBOX_NO_INSTRUCTIONS, "bad_instructions")
        at = sandbox_compact_path(t["thread"])
        at.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        store.write_json(at, {"ts": store.now(), "by": str(by)[:80]})
        console.say(SRC, "compact asked", thread=_said(t["thread"]), compacted=True, applies="next_turn",
                    by=_said(str(by)))
        return {"thread": t["thread"], "compacted": True, "applies": "next_turn"}
    if _headless_here(target):
        raise RouteRefused(409, NOT_HERE.format(what="compact it from here: it compacts by itself when its context "
                                                     "fills"), "not_here")
    got = control_ask(target, "compact", by, **({"instructions": instructions} if instructions else {}))
    if not got:
        raise _no_answer("compacting")
    if got["verdict"] == "refused":
        raise RouteRefused(409, f"its host refused: {got.get('why') or 'no reason given'}", "refused")
    out = {"thread": target.get("thread"), "compacted": got["verdict"] != "nothing",
           "applies": "next_turn" if got["verdict"] == "next_turn" else "now"}
    # its instructions by their size alone: they are the caller's text
    console.say(SRC, "compact asked", thread=_said(out["thread"]), compacted=out["compacted"], applies=out["applies"],
                instructions=console.size(instructions) if instructions else None, by=_said(str(by)))
    return out


def mode_set(target: dict, mode, agent: bool = False, by: str = "user") -> dict:
    """POST /api/mode for ``target``: switched by its host from the next prompt, `{thread, mode,
    applies: "next_turn"}`, an `auto` row in the conversation saying so. RouteRefused 409
    `not_settable` (Claude Code, or a host that listed no modes), `not_here` (headless), 400
    `bad_mode` (not one of its modes), 403 `user_only` (an agent token, beyond AGENT_MODES), 409
    `refused` or `no_answer`."""
    lst = listener()
    if sandboxed(thread_record(target.get("thread")) if target.get("thread") else None):
        raise RouteRefused(409, SANDBOX_NO_MODE, "not_here")  # 4.1: refused whole (2026-12-07)
    if _headless_here(target, lst):
        raise RouteRefused(409, NOT_HERE.format(what="switch its mode"), "not_here")
    if driver_tool(target, lst) == "claude":
        raise RouteRefused(409, NOT_SETTABLE, "not_settable")
    view = mode_view(target, lst)
    if not view["settable"]:
        raise RouteRefused(409, NO_MODES, "not_settable")
    if not (isinstance(mode, str) and mode in view["modes"]):
        modes = view["modes"]
        said = ", ".join(modes[:-1]) + " or " + modes[-1] if len(modes) > 1 else modes[0]
        raise RouteRefused(400, f"{str(mode)[:MODE_MAX]} is no mode here: {said}", "bad_mode")
    if agent and mode not in AGENT_MODES:
        raise RouteRefused(403, f"an agent token switches only to {', '.join(AGENT_MODES[:-1])} or {AGENT_MODES[-1]}: "
                                f"{mode} needs a user token", "user_only")
    got = control_ask(target, "mode", by, mode=mode)
    if not got:
        raise _no_answer("switching modes")
    if got["verdict"] == "refused":
        raise RouteRefused(409, f"its host refused: {got.get('why') or 'no reason given'}", "refused")
    # a note, as a driver change's: `note` keeps it from answering a message a turn owes (that one's review)
    with contextlib.suppress(ValueError, OSError):
        tid = target.get("thread")
        row = send(MODE_SAID.format(mode=mode, by=driver_said_by(str(by))), "claude", auto=True, note="mode",
                   to=["user"], claude_pid=None, driver=None, **({"thread": tid} if tid else {}))
        mark_seen([row["id"]], "mode")
    # one of the modes its host lists (checked above), and who switched it: an agent's token may
    console.say(SRC, "mode set", thread=_said(target.get("thread")), mode=_said(mode, LEVEL_SAID), by=_said(str(by)))
    return {"thread": target.get("thread"), "mode": mode, "applies": "next_turn"}


def route_view(msg: dict) -> dict:
    """What a send's answer says of where message ``msg`` went (#1709): `{thread, routed,
    resume, created?}`, from its row (a retry's answer is its first send's): the conversation it carries,
    `headless` for one #1710 started, else `listener` (the queue, whichever session listens);
    `created: true` for a conversation wb made its project for (#1748)."""
    tid = msg.get("thread") if isinstance(msg, dict) else None
    if not (isinstance(tid, str) and store.THREAD_RE.fullmatch(tid)):
        return {"thread": None, "routed": "listener", "resume": None}
    t = next((x for x in threads(live=False) if x["thread"] == tid), None)
    out = {"thread": tid, "routed": "headless" if _said_headless(t) else "thread", "resume": attach_command(t),
           **({"created": True} if (t or {}).get("created") else {})}
    if t and t.get("dispatch"):  # what the agent relays (#1748): the way in at the computer, the sentence, the state
        st = thread_state(t)
        # nested: the send's answer has its own `state`, the chat's snapshot; a sandboxed one has
        # no `attach` (2026-12-07)
        out.update(**({"attach": st["attach"]} if "attach" in st else {}), say=st["say"],
                   thread_state={k: v for k, v in st.items() if k != "tasks"})
    return out


# The drivers a listener or a reply names (`driver.tool`, as task.json's `driver` and
# store.caller_kind name them). Another agent hands work to whichever listens, and the API said
# only Claude: the agents' skill told it "Claude" when OpenCode answered (#1366, 2026-11-25).
DRIVER_TOOLS = ("claude", "opencode", "agy")


def _driver_row(d: dict) -> dict:
    """``d`` as the API names a driver: {tool, model?, effort?} (the model OpenCode's
    `<provider>/<id>`; the effort its `effort`, else an OpenCode beat's `variant`: 2026-12-05)."""
    effort = d.get("effort") if isinstance(d.get("effort"), str) and d["effort"] else d.get("variant")
    return {"tool": d["tool"], **({"model": d["model"]} if isinstance(d.get("model"), str) and d["model"] else {}),
            **({"effort": effort} if isinstance(effort, str) and effort else {})}


def listener_driver(lst: dict) -> dict:
    """The driver of listener claim ``lst``, {tool, model?}: the claim's own `driver` (the tool's
    name, or {tool, model?}); else `opencode` when a live OpenCode server's heartbeat lists its
    `session` (with that session's model); else `claude`: before 2.2 only the Claude Code mod
    claimed, and its claim carries `parent`, its Claude Code's pid."""
    d, sid = lst.get("driver"), lst.get("session")
    if lst.get("tool") in ("opencode", "agy"):  # the plugin's own claim (`hold`, #1319, #1978): its server's beat names the model
        beat = store.beat_of(lst.get("pid")) or {}
        row = beat.get("sessions", {}).get(sid) if isinstance(beat.get("sessions"), dict) else None
        return _driver_row({"tool": lst["tool"], **(row if isinstance(row, dict) else {})})
    if isinstance(d, str) and d in DRIVER_TOOLS:
        return {"tool": d}
    if isinstance(d, dict) and d.get("tool") in DRIVER_TOOLS:
        return _driver_row(d)
    if isinstance(lst.get("parent"), int) or not isinstance(sid, str) or not sid:
        return {"tool": "claude"}
    beat = next((hb for hb in store.heartbeats() if store._beating(hb) and sid in hb["sessions"]), None)
    if beat is None:
        return {"tool": "claude"}
    row = beat["sessions"].get(sid)
    return _driver_row({"tool": "opencode", **(row if isinstance(row, dict) else {})})


def listener_view(lst: dict | None, drv: dict | None = None) -> dict | None:
    """The listener as the API serves it: the claim, with its `driver` ({tool, model?, effort?}:
    what its next turn runs on, a setting over the host's report, listening_driver; ``drv`` that,
    already worked out this wake: Handler._listening)."""
    return {**lst, "driver": drv if drv is not None else listening_driver(lst)} if lst else None


# The driver's state (#1355): the one line the page keeps at the top of the chat, from the facts
# the hosts already write: the listener's claim (`busy`; `waiting`, the oldest dialog up in its
# terminal for WAITING_AFTER or more, the host's own filter of an auto-accept's flicker). Never a
# notice row: the mod posts one from every delegating session, and another session's dialog (or a
# dead one's, for ASK_STALE) read as the listener waiting, with its driver's grant (#1481,
# 2026-11-26); both hosts write their own wait in the claim. Waiting beats working beats idle;
# no live listener is `none`, or `off` while the chat is switched off: only `wb server on` makes a
# driver listen then, and the page told the user to start one and run /workbench (#1526). The words are the story's (`state.*`, `next.*`, `wait.*`), and only
# a permission names the grant (`next.grant`, the driver's own way to run with permissions
# granted): a question or a plan waits however the driver runs.
WAITING_AFTER = 2.0   # seconds: the hosts' WAITING_AFTER_MS, a dialog answered sooner never shown
WAIT_KINDS = ("permission", "question", "plan", "elicitation", "consent")


def _waiting_fact(lst: dict | None) -> dict | None:
    """The dialog the listening driver waits on, {kind, tool, since, what?}: its claim's
    `waiting`; None for none (#1481: never another session's notice row)."""
    w = (lst or {}).get("waiting")
    if isinstance(w, dict) and w.get("kind") in WAIT_KINDS and isinstance(w.get("since"), (int, float)) \
            and not isinstance(w.get("since"), bool):
        tool = w.get("tool") if isinstance(w.get("tool"), str) else ""
        return {"kind": w["kind"], "tool": tool[:200], "since": float(w["since"]),
                **({"what": w["what"][:ASK_TEXT]} if isinstance(w.get("what"), str) and w["what"] else {})}
    return None


def _tilde(path: str) -> str:
    home = os.path.expanduser("~")
    if home not in ("", "/") and (path == home or path.startswith(home + "/")):
        return "~" + path[len(home):]
    return re.sub(r"^/home/[^/]+", "~", path)


_LIVE: dict = {}  # driver_state's default: the live listener, read afresh


def driver_state(lst: dict | None = _LIVE, rows: list[dict] | None = None) -> dict:
    """The driver's state for the page (snapshot's `driver`): {state: off|none|idle|working|waiting,
    driver (story's: claude-code|opencode|any), who, where?, waiting?: {kind, tool, since, what?},
    line, next, grant?: {line, command}}. ``lst``: the live listener (default: listener(); None: none);
    ``rows``: the thread (default: thread()), whose newest driver names a driver with none
    listening."""
    lst = listener() if lst is _LIVE else lst
    rows = thread() if rows is None else rows
    if lst:
        driver = story.driver_of(listener_driver(lst)["tool"])
    else:
        driver = next((story.driver_of(r["driver"]["tool"]) for r in reversed(rows)
                       if isinstance(r, dict) and r.get("from") in NEWS and isinstance(r.get("driver"), dict)
                       and r["driver"].get("tool") in DRIVER_TOOLS), "any")
    who = story.DRIVERS[driver]["who"]
    if not lst:
        state = "none" if is_on() else "off"  # #1526: off, no driver can listen until `wb server on`
        return {"state": state, "driver": driver, "who": who,
                "line": story.text(f"state.{state}", driver), "next": story.text(f"next.{state}", driver)}
    where = _tilde(str(lst.get("cwd") or "")) or "its directory"
    out = {"driver": driver, "who": who, "where": where}
    wait = _waiting_fact(lst)
    if wait:
        # an MCP server's name (Claude Code's `mcp:<server>`), else what the host knows: OpenCode
        # names a form by no server
        tool = wait["tool"].removeprefix("mcp:")
        tool = tool if tool and tool != "form" else ("an MCP server" if wait["kind"] == "elicitation" else "a tool")
        what = story.text(f"wait.{wait['kind']}", driver, tool=tool)
        out.update(state="waiting", waiting=wait, line=story.text("state.waiting", driver, what=what),
                   next=story.text("next.waiting", driver))
        if wait["kind"] == "permission" and driver in story.ONLY["next.grant"]:
            out["grant"] = {"line": story.text("next.grant", driver), "command": story.DRIVERS[driver]["grant"]}
        return out
    state = "working" if lst.get("busy") else "idle"
    return {**out, "state": state, "line": story.text(f"state.{state}", driver, where=where),
            "next": story.text(f"next.{state}", driver)}


def writer_driver() -> dict | None:
    """The driver writing one of Claude's rows from this process, {tool, model?}, stamped on the
    row as `driver` (#1366): Claude Code's Bash (`claude`), an OpenCode session (`opencode`,
    with its model when its server's heartbeat lists it), or an Antigravity session (`agy`, #1978);
    None for anyone else (a terminal, an agent's shell). A reply's `from` stays "claude" whichever
    driver writes it: the API's name."""
    kind = store.caller_kind()
    if kind == "claude":
        return {"tool": "claude"}
    if kind not in ("opencode", "agy"):
        return None
    sid = store.opencode_session() if kind == "opencode" else store.agy_session()
    _, beat = store.driver_server(sid) if sid else ("unknown", None)
    row = (beat or {}).get("sessions", {}).get(sid) if beat else None
    return _driver_row({"tool": kind, **(row if isinstance(row, dict) else {})})


IDLE_BUMP_S = 60  # without inotify, nothing changed: the streams wake this often all the same (#841)
# A task's own news (#1559, 2026-11-26): the hub watches tasks/ and each task's directory (never
# below it: its worktree, tree, rounds, its agent's OpenCode home), and wakes the streams only for
# these two files, its status (written on each phase and each tool call's `last`) and its spec;
# events.jsonl, written on every step, would rebuild every open stream's snapshot. Without it the
# strip and the open sheet heard of a task's phase up to IDLE_BUMP_S late
TASK_NEWS = ("status.json", "task.json")
TASK_SKIP = ("*/*",)  # Watcher skips, below tasks/: every directory inside a task's


def _answers(pid) -> bool:
    """Whether a process answers `kill 0` (one of another user's does too); unsure: yes."""
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except (OSError, ValueError, TypeError, OverflowError):
        pass
    return True


def _claim(st) -> tuple | None:
    """listener.json's claim as the log names it: (tool, session, pid), None for none. The tool
    as the claim says it (OpenCode's `tool`, a `driver`), else `claude` for the mod's (it carries
    `parent`); a session id or a pid of another shape is left out, never repeated."""
    if not isinstance(st, dict) or not (st.get("session") or st.get("pid")):
        return None
    d = st.get("driver")
    tool = st.get("tool") or (d.get("tool") if isinstance(d, dict) else d)
    tool = tool if tool in DRIVER_TOOLS else "claude" if isinstance(st.get("parent"), int) else None
    session, pid = st.get("session"), st.get("pid")
    return (tool, session if isinstance(session, str) and store.SESSION_RE.fullmatch(session) else None,
            pid if isinstance(pid, int) and not isinstance(pid, bool) else None)


def _claim_news(was: tuple | None, now: tuple | None) -> tuple[str, dict] | None:
    """The log's line for the listener's claim going from ``was`` to ``now`` (_claim's), as (text,
    fields); None when it is the same claim, or OpenCode's: `hold` and `drop` say those in the wb
    that ran them, and `wb server off`, which empties any claim, says the switch. So what is left
    is Claude Code's, whose mod writes listener.json itself: taken, moved, given up."""
    if now == was:
        return None
    tool, session, pid = now or was
    if tool in ("opencode", "agy"):
        return None
    return "listener claimed" if now else "listener dropped", {"tool": tool, "session": session, "pid": pid}


class Hub:
    """One watcher for every open stream: it wakes them the moment a chat file changes, a task's
    status or spec does (TASK_NEWS), a file a view shows does (live.sources: `revs` counts each
    view's changes, which the streams say as `event: changed`), or the listening session's process
    ends (a pidfd), so nothing polls."""

    def __init__(self):
        self.cond = threading.Condition()
        self.version = 0
        self.revs = {v: 0 for v in live.VIEWS}  # each view's changes seen, under cond (live.py, 2026-12-04)
        # `event: driver`'s value per caller at the newest version, under cond: worked out once a wake,
        # never once a stream (sixteen streams each ran two roster folds a wake for it: the driver's
        # sixth review, 2026-12-05)
        self.drivers: dict = {}
        # the snapshots' listening_driver by version, the same way: every stream's snapshot ran it
        # again (the driver's twenty-first review, 2026-12-06)
        self.listening: dict = {}
        self.open: list = []  # the open streams' handlers, oldest first
        # the directory it started with: resolved again on each restart, a hub outliving its
        # server (a test's) made the next WB_HOME's chat/ before that test's setUp did (#134)
        self.dir = chat_dir()
        # tasks/ made here, beside chat/ and for the same reason, never by the watching thread
        self.tasks = store.home() / "tasks"
        self.tasks.mkdir(parents=True, exist_ok=True)
        self.closed = threading.Event()
        # what the log last said of the listener (a real server's alone: _serving), kept here so a
        # watcher started again says nothing twice: its claim (_claim), the pid whose process ended
        self.claim: tuple | None | bool = False  # False: not looked at yet (a server's first look)
        self.elsewhere = False  # the claim is another machine's (a shared state directory): its pid is no process here
        self.ended = None
        threading.Thread(target=self._run, daemon=True).start()

    def close(self) -> None:
        """Stop watching: the next look ends the loop (within the watch's 60 s, or at once on a
        change), and nothing is made again."""
        self.closed.set()
        self.bump()

    def bump(self) -> None:
        with self.cond:
            self.version += 1
            self.cond.notify_all()

    def _run(self) -> None:
        while not self.closed.is_set():  # a hub that died would leave every page without news
            try:
                self._watch()
            except Exception as e:
                if self.closed.is_set():
                    break
                # console.err, never repr (an OSError's names a file, another's quotes what it read)
                print(f"web chat: the file watcher failed ({console.err(e)}); starting it again",
                      file=sys.stderr, flush=True)
                _failing("the file watcher failed: starting it again", e)  # a pass a second: never a line each
                self.closed.wait(1)  # and a hub closed meanwhile ends at once
            self.bump()

    def _claim_said(self, st) -> None:
        """Who listens, in the operator's log, when that changed since the last look: on Claude
        Code the mod writes listener.json itself, so no wb said who listened, that the claim
        moved, or that it was given up (the review of 2026-12-06). Once a change, never once a
        wake; the claim a server finds at its start is said as that. A real server's alone
        (_serving: a hub a test left running would say it into the next test's log)."""
        if not _serving or (claim := _claim(st)) == self.claim:
            return
        first, was = self.claim is False, self.claim or None
        self.claim = claim
        self.elsewhere = isinstance(st, dict) and (
            (isinstance(st.get("machine"), str) and bool(st["machine"]) and st["machine"] != store.machine())
            or store.other_pidns(st))  # a shared state directory's, or another PID namespace's (#922, #2017)
        if said := _claim_news(was, claim):
            console.say(SRC, "the listener at start" if first else said[0], **said[1])

    def _ended(self, pid) -> None:
        """The listening session's process ended (its claim stays in listener.json until the next
        one's): what the page's "nobody listens" comes from, once for each process. Never of a
        claim another machine wrote: its pid is no process of this one's."""
        if _serving and not self.elsewhere and pid != self.ended:
            self.ended = pid
            console.say(SRC, "the listener's process ended", pid=pid if isinstance(pid, int) else None)

    def _news(self, changed: list) -> bool:
        """Whether a task's changes are news for the page: its status or spec (TASK_NEWS), or a
        task's directory made or gone."""
        return any(p.name in TASK_NEWS or p.parent == self.tasks for p in changed)

    def _seen(self, changed: list, table: dict) -> bool:
        """Count the views ``changed`` is news for (live.topics) in `revs`; whether any of it is
        news, a view's or the chat's state's (live.STATE: the theme, the runs strip, the spend)."""
        hit = live.topics(changed, table)
        if any(Path(p).parent == self.flows for p in changed):
            _COMMANDS["at"] = -1e9  # a flow added or changed: the composer's commands read again now
        moved = [v for v in live.VIEWS if v in hit]
        if moved:
            with self.cond:
                for v in moved:
                    self.revs[v] += 1
        return bool(hit)

    def _watch(self) -> None:
        w = Watcher(self.dir)
        # a closed task's directory is left out, as wb events leaves it: a thousand of them were
        # a thousand watches for nothing (the 2026-11-16 audit)
        closed = tuple(t.name for t in store.all_tasks() if t.status.get("phase") in store.CLOSED)
        tw = Watcher(self.tasks, recursive=True, skip=TASK_SKIP + closed)
        # what the views show (live.sources), chat/ aside (w's); a directory not made yet is
        # watched once it is (looked for at each wake: its parent's change, or the idle bump),
        # and the runs as the tasks are, each run's directory and not below it
        from . import runs
        table, self.flows = live.sources(), runs.flows_dir()
        want = [d for d in table if d != self.dir]
        cw = Watcher(*want)
        rw = Watcher(live.runs_dir(), recursive=True, skip=TASK_SKIP)
        if _serving and (looked := sum(1 for x in (w, tw, cw, rw) if not x.native or x.polled)):
            # said once a start, where it is news: on Linux inotify is expected, and without it (its
            # instances or watches ran out) the page hears of a change up to a second late
            (console.say if sys.platform.startswith("linux") else console.detail)(
                SRC, "the file watcher looks for changes itself (no inotify, or out of watches)", watchers=looked)
        missing = [d for d in want if not d.is_dir()]
        pid, pidfd = None, None
        last, said_gone = time.monotonic(), None
        try:
            while not self.closed.is_set():
                # made since: watched now, and news at once (what was written before the watch)
                fresh = [d for d in missing if d.is_dir()]
                for d in fresh:
                    cw.add(d)
                    missing.remove(d)
                if not rw.dirs and not rw.polled and live.runs_dir().is_dir():
                    rw.add(live.runs_dir())
                    fresh.append(live.runs_dir())
                if fresh and self._seen(fresh, table):
                    self.bump()
                st = store.read_json(self.dir / "listener.json", None) or {}
                self._claim_said(st)
                if st.get("pid") != pid:
                    if pidfd is not None:
                        os.close(pidfd)
                    pid, pidfd = st.get("pid"), None
                    try:
                        pidfd = os.pidfd_open(int(pid)) if pid else None
                    except ProcessLookupError:  # gone before this look: a claim a dead session left
                        self._ended(pid)
                    except (OSError, ValueError, AttributeError):
                        pidfd = None
                if not all(x.native and not x.polled for x in (w, tw, cw, rw)):
                    # no inotify (or not for one of them: the instances ran out), or a directory
                    # fell back to looking: a wake only for a change,
                    # the listener's process ending (`kill 0`, no `ps`) or IDLE_BUMP_S, as the
                    # native select's timeout: every open stream rebuilt its whole snapshot each
                    # second, a `ps` fork each on macOS, with nothing new (#841)
                    changed, news, gone = w.wait(1), self._news(tw.wait(0)), False
                    shown = self._seen(changed + cw.wait(0) + rw.wait(0), table)
                    if pid and pid != said_gone and not _answers(pid):
                        gone, said_gone = True, pid
                        self._ended(pid)
                    if not changed and not news and not shown and not gone and time.monotonic() - last < IDLE_BUMP_S:
                        continue
                else:
                    # the idle bump counted from the last wake: a task's steps (no news) wake the
                    # select often, and a timeout restarted at each would never come
                    wait = max(0.0, IDLE_BUMP_S - (time.monotonic() - last))
                    ready, _, _ = select.select([w.fd, tw.fd, cw.fd, rw.fd] + ([pidfd] if pidfd is not None else []),
                                                [], [], wait)
                    chat_changed = w.read()
                    tasks = tw.read()
                    other = cw.read() + rw.read()
                    gone = pidfd is not None and pidfd in ready
                    if gone:  # the listener is gone
                        os.close(pidfd)
                        pidfd = None
                        self._ended(pid)
                    time.sleep(0.02)  # gather a burst of writes into one wake
                    chat_changed += w.read()
                    tasks += tw.read()
                    other += cw.read() + rw.read()
                    shown = self._seen(chat_changed + other, table)
                    if ready and w.fd not in ready and not gone and not shown and not self._news(tasks):
                        continue  # a task's step, its events or its worktree, a file no view shows
                last = time.monotonic()
                self.bump()
        finally:
            for x in (w, tw, cw, rw):
                x.close()
            if pidfd is not None:
                os.close(pidfd)


# ---- attachments: images and files the user sends with a message (#623) ----
# The owner, from the phone (2026-11-20): attach a photo or a file, simple, and never uploaded twice
# by a refresh. Each file gets its id on the page when it is picked, and `PUT /api/upload/<id>`
# stores it under chat/uploads/<id>/ once: the same id again stores nothing and answers with the
# first upload. The body is read to its Content-Length into a part file and becomes the file only
# whole, so an upload cut short leaves nothing. A message names its files by id (`send`'s
# `files`); Claude gets each saved path and Reads it. Standard library only: a raw body, the name
# and type in headers, no multipart parser (`cgi` is gone in 3.13).
MB = 1 << 20
UPLOAD_MB = 25            # chat.json `upload_mb`: one file at most this
UPLOAD_MESSAGE_MB = 50    # chat.json `upload_message_mb`: a message's files together at most this
UPLOAD_FILES = 10         # files one message may carry
# UTF-8 bytes of a saved file's name: under eCryptfs's 143 (ext4 and APFS take 255). Cut by
# characters, 120 CJK ones were 360 bytes, the rename failed ENAMETOOLONG, and the page retried
# that 500 for good (#742)
UPLOAD_NAME = 140
FILE_CACHE = "private, max-age=31536000, immutable"  # GET /api/file/<id> (#754)
UPLOAD_ID = re.compile(r"[A-Za-z0-9-]{8,64}")  # crypto.randomUUID(), or the page's fallback
UPLOAD_TYPE = re.compile(r"[a-z0-9][a-z0-9.+-]*/[a-z0-9][a-z0-9.+-]*")
SHOWN = {"image/png", "image/jpeg", "image/gif", "image/webp", "image/avif"}  # served as images
_upload_lock = threading.Lock()  # one finishing step at a time in this process (the lock file: any)


class UploadError(Exception):
    """An upload or an attachment refused: the HTTP status and the words the page shows on the chip."""

    def __init__(self, code: int, why: str):
        super().__init__(why)
        self.code, self.why = code, why


def _mb(n: float) -> str:
    """A size as the page says it: 300 B, 12 KB, 2.1 MB, 25 MB."""
    return (f"{n:.0f} B" if n < 1024 else f"{n / 1024:.0f} KB" if n < MB
            else f"{n / MB:.1f} MB" if n < 10 * MB else f"{n / MB:.0f} MB")


def upload_limits() -> dict:
    """{file, message, files}: bytes per file and per message (chat.json `upload_mb`,
    `upload_message_mb`, read on each call so a change needs no restart), files per message. Read
    raw, not through settings(): a bad `hosts` there raises ConfigError, and this is on every
    snapshot, so chat.json broken while the server runs would fail each request (#534 keeps serving)."""
    conf = store.read_json(config_path(), {})
    conf = conf if isinstance(conf, dict) else {}

    def mb(key: str, default: float) -> int:
        v = conf.get(key)
        ok = isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0
        return int((v if ok else default) * MB)
    return {"file": mb("upload_mb", UPLOAD_MB), "message": mb("upload_message_mb", UPLOAD_MESSAGE_MB),
            "files": UPLOAD_FILES}


# The web app's theme (#1719, the owner, 2026-12-03): OpenCode dark by default, Claude light and
# Claude dark in Settings (settings.py's `theme` row, `wb server theme`), one choice for every device in
# chat.json `theme`. Each theme's page background and color-scheme, as app.css's
# `:root[data-theme=…]` blocks have them (Couplings): the served page's theme-color meta and the
# manifest's colours are these, so the first paint is the theme's and no flash of another
THEMES = {"opencode-dark": {"bg": "#080808", "scheme": "dark", "label": "OpenCode dark"},
          "claude-light": {"bg": "#f5f3ec", "scheme": "light", "label": "Claude light"},
          "claude-dark": {"bg": "#1c1b19", "scheme": "dark", "label": "Claude dark"}}
THEME_DEFAULT = "opencode-dark"


def theme() -> str:
    """chat.json `theme`, THEME_DEFAULT when missing or not one of THEMES. Read raw, as
    upload_limits is: it is in every snapshot and every page load, and a broken chat.json must not
    fail them."""
    conf = store.read_json(config_path(), {})
    got = conf.get("theme") if isinstance(conf, dict) else None
    return got if isinstance(got, str) and got in THEMES else THEME_DEFAULT


def set_theme(name: str) -> None:
    """Keep ``name`` (one of THEMES) as chat.json `theme`, the file's other keys as they were.
    ConfigError for a chat.json that doesn't parse or isn't a JSON object: written over, its `hosts`
    would be lost. Read raw, not through store.read_json, whose {} for a file that doesn't parse
    wrote a hand-edit's trailing comma over with the theme alone, its hosts gone and the tunnel 403
    (#1719 review, 2026-12-03): the first time wb writes this file the user edits."""
    if name not in THEMES:
        raise ValueError(f"{name}: one of {', '.join(THEMES)}")
    _set_conf("theme", name, "set the theme")


def _set_conf(key: str, value, what: str) -> None:
    """chat.json ``key`` set to ``value`` (None: taken out), its other keys as they were, read raw
    (set_theme's why); ConfigError, naming ``what`` was being done ("set the theme"), for a file
    that doesn't parse or isn't an object."""
    path = config_path()
    try:
        conf = json.loads(path.read_text()) if path.exists() else {}
    except (ValueError, OSError) as err:
        raise ConfigError(f"{path} can't be read ({err}): fix it, then {what}") from None
    if not isinstance(conf, dict):
        raise ConfigError(f"{path} isn't a JSON object: fix it, then {what}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if value is None:
        conf.pop(key, None)
    else:
        conf[key] = value
    store.write_json(path, conf)


_HTML_THEME = re.compile(rb'(<html\b[^>]*?\sdata-theme=")[^"]*(")')
_META_THEME_COLOR = re.compile(rb'(<meta name="theme-color" content=")[^"]*(">)')
_META_SCHEME = re.compile(rb'(<meta name="color-scheme" content=")[^"]*(">)')


def themed(page: bytes, name: str | None = None) -> bytes:
    """index.html as served: ``name``'s theme (default: theme()) in `<html data-theme>`, its
    background in the theme-color meta and its scheme in the color-scheme meta, so the browser's
    first paint and its bars are the theme's (#1719)."""
    name = name if name in THEMES else theme()
    t = THEMES[name]
    page = _HTML_THEME.sub(rb"\g<1>" + name.encode() + rb"\g<2>", page, count=1)
    page = _META_THEME_COLOR.sub(rb"\g<1>" + t["bg"].encode() + rb"\g<2>", page, count=1)
    return _META_SCHEME.sub(rb"\g<1>" + t["scheme"].encode() + rb"\g<2>", page, count=1)


# The web app's language (the owner, 2026-12-03, an idea from a friend's GNOME app, our own code):
# English, the source, and each language a catalog is written for (chat_static/i18n/<code>.json,
# docs/translations.md), each named in itself on Settings' Language row. chat.json `lang`: `auto`
# (the default: the browser's languages, its first with a catalog, else English) or a code; one
# choice for every device, set as the theme is (`wb server lang`). The page is served in it (`<html
# lang dir>`, the catalog inline as JSON), so its first paint is in that language; `auto` reads
# the request's Accept-Language, which the browser sends from the list navigator.languages gives.
# A catalog of the user's own beside chat.json (i18n/<code>.json) adds to or fixes the shipped one
# key by key: a translation tried on the page before its pull request. Only the page's own words
# are translated: never a message, a reply, a spec, a file or a model name (i18n.ts).
LANGS = {"en": "English", "ar": "العربية", "de": "Deutsch", "el": "Ελληνικά", "es": "Español",
         "fr": "Français", "hi": "हिन्दी", "it": "Italiano", "ja": "日本語", "ko": "한국어",
         "pt": "Português", "sw": "Kiswahili", "tr": "Türkçe", "uk": "Українська", "zh-CN": "简体中文"}
LANG_DEFAULT = "auto"
LANG_HOWTO = "docs/translations.md says how to add one"  # `wb server lang`'s, with no catalog or not this one
LANG_RTL = ("ar",)  # laid out right to left (app.css's logical properties)
I18N = STATIC / "i18n"


def i18n_dirs() -> list[Path]:
    """Where catalogs are read from: the shipped ones, then the user's beside chat.json (theirs win)."""
    return [I18N, config_path().parent / "i18n"]


def catalog(code: str) -> dict | None:
    """``code``'s catalog, {English source: its translation (a string, or a plural's forms)},
    the user's keys over the shipped ones; None for English or a language with neither file. An
    entry of another shape is left out (the page shows its English), and a file that doesn't parse
    counts as none: the page must load whatever a hand-edit left (as theme() reads chat.json)."""
    if code not in LANGS or code == "en":
        return None
    out, found = {}, False
    for d in i18n_dirs():
        f = d / f"{code}.json"
        try:
            got = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(got, dict):
            continue
        found = True
        for k, v in got.items():
            if isinstance(k, str) and (isinstance(v, str) or isinstance(v, dict) and v
                                       and all(isinstance(x, str) for x in v.values())):
                out[k] = v
    return out if found else None


def langs() -> list[str]:
    """English and each language with a catalog, in LANGS' order: the Language row's choices."""
    return [c for c in LANGS if c == "en" or any((d / f"{c}.json").is_file() for d in i18n_dirs())]


def lang() -> str:
    """chat.json `lang`: `auto` (LANG_DEFAULT) when missing or not `auto` or one of LANGS. Read raw,
    as theme() is: it is in every snapshot and every page load."""
    conf = store.read_json(config_path(), {})
    got = conf.get("lang") if isinstance(conf, dict) else None
    return got if isinstance(got, str) and (got == LANG_DEFAULT or got in LANGS) else LANG_DEFAULT


def set_lang(code: str) -> None:
    """Keep ``code`` (`auto`, or a language with a catalog) as chat.json `lang`, the file's other
    keys as they were; ValueError for another, ConfigError for a chat.json it can't keep (as
    set_theme)."""
    if code != LANG_DEFAULT and code not in langs():
        known = f"{code} has no catalog yet ({LANG_HOWTO})" if code in LANGS else code
        raise ValueError(f"{known}: one of {', '.join([LANG_DEFAULT, *langs()])}")
    path = config_path()
    try:
        conf = json.loads(path.read_text()) if path.exists() else {}
    except (ValueError, OSError) as err:
        raise ConfigError(f"{path} can't be read ({err}): fix it, then set the language") from None
    if not isinstance(conf, dict):
        raise ConfigError(f"{path} isn't a JSON object: fix it, then set the language")
    path.parent.mkdir(parents=True, exist_ok=True)
    store.write_json(path, {**conf, "lang": code})


def pick_lang(accept: str | None, setting: str | None = None) -> str:
    """The language a page is served in: ``setting`` (default: lang()) when it has a catalog, else
    under `auto` the first of the Accept-Language header's languages (by its q, then its order)
    that is English or has one, a region falling back to its language (de-AT: de; zh, zh-SG or
    zh-Hans: zh-CN, never Traditional Chinese's zh-TW, zh-HK or zh-Hant), else English."""
    setting = lang() if setting is None else setting
    have = langs()
    if setting != LANG_DEFAULT:
        return setting if setting in have else "en"
    tags = []
    for i, part in enumerate((accept or "").split(",")[:32]):
        tag, _, rest = part.strip().partition(";")
        q = 1.0
        m = re.search(r"q=([0-9.]+)", rest)
        if m:
            try:
                q = float(m[1])
            except ValueError:
                q = 0.0
        if tag and tag != "*" and q > 0:
            tags.append((-q, i, tag.lower()))
    for _, _, tag in sorted(tags):
        head = tag.split("-")[0]
        if head == "zh":
            if any(x in tag.split("-")[1:] for x in ("tw", "hk", "mo", "hant")):
                continue
            tag = "zh-cn"
        for code in have:
            if code.lower() == tag or code.split("-")[0].lower() == head and head != "zh":
                return code
    return "en"


_HTML_LANG = re.compile(rb'(<html\b[^>]*?\s)lang="[^"]*"')
_PLACEHOLDER = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\}")
_SCRIPTS: tuple[str, str] = ("", "")  # (build(), the page's scripts as one text)


def server_keys(cat: dict) -> list[str]:
    """``cat``'s keys with a `{name}` that no page script says: the server's own sentences (a
    Settings row's, a refusal, a story line), sent filled, which i18n.ts matches as patterns. The
    page's own templates never: '{n} running' took a refusal ending in "running" (the 2026-12-04
    review). Read from the built scripts as served, so no list is kept beside them."""
    global _SCRIPTS
    at = build()
    if _SCRIPTS[0] != at:
        _SCRIPTS = (at, "".join(f.read_text(encoding="utf-8", errors="replace")
                                for f in sorted(STATIC.glob("*.js"))))
    js = _SCRIPTS[1]
    return [k for k in cat if isinstance(cat[k], str) and _PLACEHOLDER.search(k)
            and not any(f in js for f in (k, k.replace("'", "\\'"), json.dumps(k, ensure_ascii=False)[1:-1]))]


def localized(page: bytes, code: str) -> bytes:
    """index.html as served in ``code``: `<html lang>` (and `dir="rtl"` for LANG_RTL's) and, for a
    language other than English, its catalog inline before `</head>` as `<script type=
    "application/json" id="wb-i18n">` {lang, catalog, server} (server_keys), data the page reads
    before it draws (the CSP runs no inline script; this one is never run). English is the page as
    it was."""
    cat = catalog(code) if code != "en" else None
    if cat is None:
        return page
    attrs = f'lang="{code}"' + (' dir="rtl"' if code in LANG_RTL else "")
    page = _HTML_LANG.sub(lambda m: m[1] + attrs.encode(), page, count=1)
    # every `<` as JSON's \u003c: nothing in a catalog can close the block or open a comment in it
    data = json.dumps({"lang": code, "catalog": cat, "server": server_keys(cat)}, ensure_ascii=False).replace("<", "\\u003c")
    block = f'<script type="application/json" id="wb-i18n">{data}</script>\n'.encode()
    return page.replace(b"</head>", block + b"</head>", 1)


def upload_name(name: str) -> str:
    """The name a file is saved under. One that is a path (a `/` or `\\`), or `.`/`..`, is refused:
    no browser sends one. Otherwise unprintable characters become `_`, leading dots go (the
    directory's own files start with one), and a long name keeps its extension, cut to
    UPLOAD_NAME bytes of UTF-8, never inside a character (#742)."""
    if not name or any(c in name for c in "/\\\0") or name.strip() in (".", ".."):
        raise UploadError(400, "that file name can't be saved")
    clean = "".join(c if c.isprintable() else "_" for c in name).strip().lstrip(". ")
    if len(clean.encode()) > UPLOAD_NAME:
        stem, ext = os.path.splitext(clean)
        ext = _cut(ext, 16)
        clean = _cut(stem, UPLOAD_NAME - len(ext.encode())) + ext
    return clean or "file"


def _cut(text: str, size: int) -> str:
    """``text`` cut to at most ``size`` bytes of UTF-8, whole characters only."""
    return text.encode()[:size].decode("utf-8", "ignore")


# A disk that refuses for good: another try with the same bytes fails the same way, so the page
# is told it is final (`final: true`) and shows why; it re-sent a 25 MB body forever (#742)
FINAL_ERRNOS = {errno.ENOSPC, errno.EDQUOT, errno.EACCES, errno.EPERM, errno.EROFS, errno.ENAMETOOLONG}


def _dir_fd(parent: int | None, name: str, make: bool) -> int:
    """A directory's fd, opened without following a link (O_NOFOLLOW on each step), made 0700 if
    asked; UploadError 409 when something else is in its place."""
    if make:
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
    try:
        return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    except FileNotFoundError:
        raise
    except OSError:  # ELOOP (a link), ENOTDIR (a file)
        raise UploadError(409, "something else is where the upload goes") from None


def _upload_dir(uid: str, make: bool = False) -> int:
    chat = os.open(chat_dir(), os.O_RDONLY | os.O_DIRECTORY)  # the state directory: the user's own
    try:
        up = _dir_fd(chat, "uploads", make)
    finally:
        os.close(chat)
    try:
        return _dir_fd(up, uid, make)
    finally:
        os.close(up)


def _read_meta(d: int) -> dict | None:
    try:
        fd = os.open(".meta.json", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=d)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as f:
            m = json.loads(f.read(64 * 1024))
    except ValueError:
        return None
    return m if isinstance(m, dict) and isinstance(m.get("path"), str) else None


def upload_meta(uid: str) -> dict | None:
    """A stored upload: {id, name, size, type, sha256, ts, path}; None when there is none."""
    if not (isinstance(uid, str) and UPLOAD_ID.fullmatch(uid)):
        return None
    try:
        d = _upload_dir(uid)
    except (OSError, UploadError):
        return None
    try:
        return _read_meta(d)
    finally:
        os.close(d)


def _drain(body, n: int) -> None:
    while n > 0 and (chunk := body.read(min(1 << 16, n))):
        n -= len(chunk)


def save_upload(uid: str, name: str, ctype: str, length: int, body, by: str | None = None) -> tuple[dict, bool]:
    """Store ``length`` bytes from ``body`` as upload ``uid``: (its meta, whether this call stored
    it). An id already stored stores nothing and returns the first upload's meta, whatever this
    one's name or bytes. Refused (UploadError) before a byte is read: a bad id or name, a body over
    the file limit, a link or a file where its directory is. A body cut short is discarded.
    ``by``: the agent uploading (#1042), kept in the meta; an id stored by anyone else is 409 to it."""
    if not (isinstance(uid, str) and UPLOAD_ID.fullmatch(uid)):
        raise UploadError(400, "bad upload id")
    name = upload_name(name)
    limit = upload_limits()["file"]
    if length > limit:
        raise UploadError(413, f"too big: {_mb(length)}, the limit is {_mb(limit)}")
    ctype = (ctype or "").split(";")[0].strip().lower()
    ctype = ctype if len(ctype) <= 100 and UPLOAD_TYPE.fullmatch(ctype) else "application/octet-stream"
    if done := upload_meta(uid):  # a retry, or another tab: nothing to store
        _not_theirs(done, by)
        _drain(body, length)
        return done, False
    d = _upload_dir(uid, make=True)
    part = f".part-{secrets.token_hex(6)}"
    try:
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=d)
        try:
            h, got = hashlib.sha256(), 0
            with os.fdopen(fd, "wb") as f:
                while got < length and (chunk := body.read(min(1 << 16, length - got))):
                    f.write(chunk)
                    h.update(chunk)
                    got += len(chunk)
                if got < length:
                    raise UploadError(400, "the upload was cut short: it is tried again")
                f.flush()
                os.fsync(f.fileno())
            with _upload_lock, store.locked(chat_dir() / "uploads.lock"):
                if done := _read_meta(d):  # a twin upload of this id finished first
                    _not_theirs(done, by)
                    return done, False
                try:
                    st = os.lstat(name, dir_fd=d)
                except FileNotFoundError:
                    st = None
                if st and not stat.S_ISREG(st.st_mode):  # a link (or more) in the way
                    raise UploadError(409, "something else is where the file goes")
                # a regular file there is this id's own, from an upload stopped before its meta;
                # rename replaces whatever is at the name and never follows a link
                os.rename(part, name, src_dir_fd=d, dst_dir_fd=d)
                meta = {"id": uid, "name": name, "size": got, "type": ctype, "sha256": h.hexdigest(),
                        "ts": store.now(), "path": str(chat_dir() / "uploads" / uid / name), **({"by": by} if by else {})}
                tmp = f".meta-{secrets.token_hex(6)}"
                mfd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=d)
                with os.fdopen(mfd, "w", encoding="utf-8") as f:
                    f.write(json.dumps(meta, ensure_ascii=False))
                os.rename(tmp, ".meta.json", src_dir_fd=d, dst_dir_fd=d)
                return meta, True
        finally:
            try:
                os.unlink(part, dir_fd=d)
            except FileNotFoundError:
                pass
    finally:
        os.close(d)


ATTACHED = ("id", "name", "size", "type", "path")  # what a message keeps of each of its files


def _not_theirs(meta: dict, by: str | None) -> None:
    """An agent's upload under an id stored by anyone else is refused: answered with the first
    upload, it read the user's file's name and path (#1042)."""
    if by and meta.get("by") != by:
        raise UploadError(409, "that upload id is another sender's")


def attachments(ids) -> list[dict]:
    """A message's `files`: each id's stored upload, in order, one per content (sha256: the same
    photo picked twice is one file). UploadError for an id with no upload or too much in all."""
    lim = upload_limits()
    if not (isinstance(ids, list) and len(ids) <= lim["files"] and all(isinstance(i, str) for i in ids)):
        raise UploadError(400, f"files is a list of up to {lim['files']} upload ids")
    out, sums = [], set()
    for i in dict.fromkeys(ids):
        m = upload_meta(i)
        if not m:
            raise UploadError(400, f"no upload {i[:64]}: it must be uploaded before the message")
        if m.get("sha256") in sums:
            continue
        sums.add(m.get("sha256"))
        out.append({k: m.get(k) for k in ATTACHED})
    if (total := sum(int(f["size"] or 0) for f in out)) > lim["message"]:
        raise UploadError(413, f"too much for one message: {_mb(total)}, the limit is {_mb(lim['message'])}")
    return out


def upload_file(uid: str):
    """(an open binary file, its meta) for serving an upload, never through a link; None if none."""
    m = upload_meta(uid)
    if not m:
        return None
    try:
        d = _upload_dir(uid)
    except (OSError, UploadError):
        return None
    try:
        fd = os.open(m["name"], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=d)
    except OSError:
        return None
    finally:
        os.close(d)
    return os.fdopen(fd, "rb"), m



# ---- dictation (#1203): a voice clip in, its words in the box ----
# The page's mic (shown only while `dictate` is true: audio.json names a listener that can run)
# records a clip, uploads it as any attachment (PUT /api/upload/<id>, once), and asks
# POST /api/transcribe/<id> for its words, which land in the box for the user to edit and send:
# Claude only ever gets text. A voice memo attached as a file reached Claude as audio it can't
# hear. The words are kept beside the clip (TRANSCRIPT), so a retry or a reload never runs the
# listener twice; a GPU listener gives way to a task at once (409), never waits behind it: the
# page keeps the clip and asks again.
TRANSCRIPT = ".transcript.txt"  # a leading dot: no saved upload's name has one (upload_name)
TRANSCRIPT_MAX = 64 * 1024      # read back at most this; a listener's words are far fewer
DICTATE_TYPES = ("audio/", "video/")  # a phone's voice memo may be video/mp4 or video/webm
_dictate_lock = threading.Lock()  # one clip at a time: a retry of the same id then finds its words


def dictate_ready() -> bool:
    """The state's `dictate`: whether the page shows its mic (audio.dictation)."""
    from . import audio  # only here: the server needs none of it otherwise
    try:
        return audio.dictation() is not None
    except Exception as e:  # noqa: BLE001 - a snapshot never fails for it
        # the mic went from the page with no reason anywhere: once a reason, never once a snapshot
        if _serving and (why := console.err(e)) not in _said_once:
            _said_once.add(why)
            console.say(SRC, "dictation can't be offered: the page shows no mic", why=why)
        return False


def _transcript(uid: str) -> str | None:
    """The words kept for upload ``uid``, or None when it has none yet."""
    try:
        d = _upload_dir(uid)
    except (OSError, UploadError):
        return None
    try:
        fd = os.open(TRANSCRIPT, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=d)
    except OSError:
        return None
    finally:
        os.close(d)
    with os.fdopen(fd, "rb") as f:
        return f.read(TRANSCRIPT_MAX).decode("utf-8", "replace")


def _keep_transcript(uid: str, text: str) -> None:
    d = _upload_dir(uid)
    try:
        tmp = f".transcript-{secrets.token_hex(6)}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=d)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.rename(tmp, TRANSCRIPT, src_dir_fd=d, dst_dir_fd=d)
    finally:
        os.close(d)


def _say(text: str) -> None:
    print(f"wb chat: dictation: {text}", file=sys.stderr, flush=True)  # serve.log


def _listener_said(e: BaseException) -> str:
    """A listener's failure as serve.log and the page may say it: its own words, less what was the
    leak (the secrets map, 2026-12-06). A url listener's error names the URL it is configured
    with (a key in its query, or user:password@) and quotes the server's answer; a command's that
    timed out is, as str(), its whole command line. So a credential's shape goes (console.scrub,
    the hard rule: this is text from outside), and a timeout says only how long. The operator's
    log gets none of it, only the error's type: a listener's stderr can echo what it heard."""
    if isinstance(e, subprocess.TimeoutExpired):
        return console.err(e)
    return console.scrub(str(e), hard=True)


def transcribe_upload(uid: str) -> str:
    """POST /api/transcribe/<id>: the words the listener hears in upload ``uid`` (audio.hear),
    kept beside it. UploadError 404 (no such upload), 415 (not audio); audio.Busy (the GPU is a
    task's), audio.Down (a url listener nothing answers at), LookupError (no listener),
    RuntimeError and the like (the listener failed) as raised."""
    from . import audio
    m = upload_meta(uid)
    if not m:
        raise UploadError(404, "no such upload")
    ctype = m.get("type") or ""
    if not (ctype.startswith(DICTATE_TYPES) or ctype == "application/octet-stream"):
        raise UploadError(415, f"not a voice clip ({ctype})")
    with _dictate_lock:
        if (said := _transcript(uid)) is not None:
            return said
        got = upload_file(uid)
        if got is None:
            raise UploadError(404, "no such upload")
        f, m = got
        ext = os.path.splitext(m["name"])[1].lower()
        # a copy under a plain name: the user's file name (quotes, a leading dash) never reaches
        # the listener's command line or the form's filename
        with f, tempfile.TemporaryDirectory(prefix=".wb-clip-") as tmp:
            clip = Path(tmp) / ("clip" + (ext if re.fullmatch(r"\.[a-z0-9]{1,8}", ext) else ""))
            with open(clip, "wb") as out:
                shutil.copyfileobj(f, out, 1 << 16)
            text = audio.hear(clip, ctype, say=_say)
        _keep_transcript(uid, text)
        return text

def drop_old_uploads(days: float) -> int:
    """`wb gc`: remove the uploads older than ``days`` whose message has its receipt (an expired
    one's too: open_work retires it, #741), or that no message waiting for one names (a draft
    never sent). The count removed."""
    root = chat_dir() / "uploads"
    if not root.is_dir() or root.is_symlink():
        return 0
    waiting = {f.get("id") for m in open_work()["messages"].values()
               for f in (m.get("files") or []) if isinstance(f, dict)}
    cutoff, n = store.now() - days * 86400, 0
    for d in sorted(root.iterdir()):
        if d.name in waiting or not UPLOAD_ID.fullmatch(d.name):
            continue
        try:
            st = d.lstat()
        except OSError:
            continue
        ts = (_read_meta_path(d) or {}).get("ts") or st.st_mtime
        if not isinstance(ts, (int, float)) or ts > cutoff:
            continue
        if stat.S_ISDIR(st.st_mode):
            shutil.rmtree(d, ignore_errors=True)  # never follows a link inside
        else:
            d.unlink(missing_ok=True)
        n += 1
    return n


def _read_meta_path(d: Path) -> dict | None:
    try:
        fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except (OSError, UploadError):
        return None
    try:
        return _read_meta(fd)
    finally:
        os.close(fd)


# ---- retry safety: Idempotency-Key (#1138) ----
# An agent whose POST /api/send was cut (a reset, a proxy's 502, its own timeout) can't tell
# whether the message landed; sent again, Claude was asked twice and did the work twice. A send
# with an `Idempotency-Key` header records {caller and key's sha256: {ts, req, id}} in
# chat/idempotency.json; the same key from the same caller within IDEM_FOR returns the message it
# sent the first time and sends nothing. The same key on another body is 422, never a silent drop
# of a new request. Only a sent message is recorded: a refusal sent nothing, so its retry is
# checked afresh. Kept small: ids, not messages, the newest IDEM_KEPT, none past IDEM_FOR. An
# upload needs none: PUT /api/upload/<id> already stores an id once.
IDEM_FOR = 86400
IDEM_KEPT = 1000
IDEM_KEY = re.compile(r"[\x21-\x7e]{1,255}")  # printable ASCII, no spaces (as the header is sent)


def idem_path() -> Path:
    return chat_dir() / "idempotency.json"


def _idem_read() -> dict:
    got = store.read_json(idem_path(), {}) or {}
    now = store.now()
    return {k: v for k, v in got.items() if isinstance(v, dict) and isinstance(v.get("id"), str)
            and isinstance(v.get("ts"), (int, float)) and now - v["ts"] < IDEM_FOR} if isinstance(got, dict) else {}


def idem_key(caller: str, key: str) -> str:
    return hashlib.sha256(f"{caller}\n{key}".encode()).hexdigest()


def idem_request(body) -> str:
    """The request's fingerprint: its JSON, keys sorted (a client that serialises again still matches)."""
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def idem_lookup(k: str) -> dict | None:
    return _idem_read().get(k)


def idem_record(k: str, req: str, msg_id: str) -> None:
    got = _idem_read()
    got.pop(k, None)
    got[k] = {"ts": store.now(), "req": req, "id": msg_id}
    store.write_json(idem_path(), dict(sorted(got.items(), key=lambda kv: kv[1]["ts"])[-IDEM_KEPT:]))


def message(msg_id: str) -> dict | None:
    """The thread's row ``msg_id``, from anywhere in messages.jsonl (only the lines naming it are
    parsed): a replayed send's message may be older than the thread's tail."""
    try:
        data = (chat_dir() / "messages.jsonl").read_bytes()
    except FileNotFoundError:
        return None
    key = msg_id.encode()
    return next((r for line in data.splitlines() if key in line for r in store._rows(line)
                 if isinstance(r, dict) and r.get("id") == msg_id), None)


# ---- the Connect page (#1724, 2026-12-03) ----
# Where a builder sees at once which way in fits their job (the HTTP API, the MCP server, the
# skill, the wb CLI, each driver's own path) and how to set it up on this machine. Its data is
# generated from what the server and the MCP server run by (ROUTES, agent_may, owner_only, the MCP
# server's own TOOLS, TIER and TOOL_ROUTES), so the page can't drift from them; ROUTE_SAYS is the
# one line per route it shows (a test holds it to ROUTES). The user's own token or session alone
# reads it (OWNER_ONLY): it lists the tokens.
REPO_DIR = Path(__file__).resolve().parent.parent  # the clone (or OpenCode's Git install) wb runs from
ASK_DIR = REPO_DIR / "skill" / "agents" / "ask-workbench"
ROUTE_SAYS = {  # the Connect page's words for each route: plain, no issue numbers (the unslop pass, 2026-12-04)
    "GET /api/health": "whether the orchestrator agent is listening, which one, and who is calling",
    "GET /api/state": "the conversation, the listener and the clock (a program token: its own conversations)",
    "GET /api/stream": "the state, then each change, as server-sent events",
    "GET /api/wait": "the orchestrator agent's replies to a message, held until its turn ends",
    "GET /api/thread/state": "where a conversation a program started stands: its state, tasks and spend, and how to join it at this computer",
    "GET /api/upload/": "a file uploaded for a message",
    "GET /api/file/": "a file a message carries",
    "GET /api/latest": "the newest notification's text",
    "GET /api/shot": "one side of a task's before-and-after screenshots",
    "GET /api/audio": "one take from a shortlist",
    "GET /api/image": "one image from a shortlist",
    "GET /api/task": "an open task's summary, diff or log",
    "GET /api/settings": "the Settings rows",
    "GET /api/stats": "the numbers behind Stats",
    "GET /api/top": "the live view of GPUs, tasks and models",
    "GET /api/console": "the web app's status and the newest lines of Workbench's log",
    "GET /api/console/stream": "the log's lines as they are written, and the status when it changes",
    "GET /api/connect": "this page's data: the ways in and the tokens",
    "GET /api/install": "a key for the installed app, which opens its own session",
    "PUT /api/upload/": "upload a file before sending the message that carries it",
    "POST /api/send": "send the orchestrator agent a message",
    "POST /api/seen": "mark messages seen on this device",
    "POST /api/push": "turn this device's notifications on or off",
    "POST /api/active": "mark you as present on this device",
    "POST /api/settings": "change one setting, as a click in Settings would",
    "POST /api/transcribe/": "the text of a voice clip",
    "POST /api/thread": "mute or unmute a conversation",
    "POST /api/withdraw": "take back a message no conversation has picked up yet",
    "POST /api/interrupt": "stop the turn a conversation is running",
    "GET /api/driver": "the model and effort a conversation's next turn runs on, and the choices",
    "POST /api/driver": "set the model or effort its next turn runs on",
    "POST /api/compact": "make room in a conversation's context: its host compacts it",
    "GET /api/usage": "how full a conversation's context is, and the account's rate limits",
    "GET /api/activity": "what a conversation is doing now: idle, working, or waiting for an answer",
    "GET /api/mode": "a conversation's permission mode, and the ones it can switch to",
    "POST /api/mode": "switch a conversation's permission mode, from its next prompt",
    "POST /api/ask": "answer an OpenCode prompt: allow once, reject, or answer a question",
    "GET /api/thread/new": "what New chat offers: the projects and the orchestrator agents",
    "POST /api/thread/new": "start a conversation with no terminal in a project, with its first message",
    "POST /api/tokens": "make a token, or revoke one",
    "POST /api/a2a": "A2A's JSON-RPC: SendMessage, SendStreamingMessage, GetTask and CancelTask, each as the route it maps to",
}
# the Connect page's line for each MCP tool: the tool's own description is written for a model
# (its first sentence once read "Hand ONE request to the user's lead…" on the page); a tool missing
# here shows that first sentence (chat.mcp_tools)
TOOL_SAYS = {
    "ask_workbench": "Send the orchestrator agent a request and get its id back at once.",
    "get_reply": "Get a request's replies, and whether it is done, still in progress or waiting on you.",
    "list_requests": "List this program's recent requests, with how far each got and their replies.",
    "workbench_settings": "Read Workbench's settings, or change one as a click in Settings would.",
    "answer": "List the prompts waiting on you in the orchestrator agent's terminal, or answer one.",
    "set_driver": "Show the model and effort the orchestrator agent's next turn runs on, or set either.",
}
TOKEN_ACTIVITY_CLIP = 80  # characters of a token's newest message the page shows


def route_table() -> list[dict]:
    """Every route, as the Connect page lists it: {method, path (its /api/v1/ name, an id-taking
    one with {id}), says, agent (an agent token may call it), delegate (a delegate's may)}."""
    return [{"method": m, "path": API_V1 + p[len("/api/"):] + ("{id}" if p.endswith("/") else ""),
             "says": ROUTE_SAYS.get(f"{m} {p}", ""), "agent": agent_may(m, p), "delegate": delegate_may(m, p)}
            for m, paths in ROUTES.items() for p in paths]


def mcp_server():
    """skill/agents/ask-workbench/scripts/mcp_server.py, loaded by its path (its tool table is the
    one source the page reads); None when it is missing or broken. Nothing runs at its import."""
    import importlib.util
    try:
        spec = importlib.util.spec_from_file_location("wb_ask_workbench_mcp", ASK_DIR / "scripts" / "mcp_server.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except (OSError, ImportError, SyntaxError, AttributeError) as e:
        console.say(SRC, "the MCP server's script can't be read: the Connect page lists no tools", why=console.err(e))
        return None


def mcp_tools() -> list[dict]:
    """The MCP server's tools, from its own table: [{name, says, tier ("agent": any token's, "user":
    only a user-tier one's), routes: ["GET /api/v1/…"]}]; [] when the script can't be read."""
    mod = mcp_server()
    if mod is None:
        return []
    return [{"name": t["name"], "says": TOOL_SAYS.get(t["name"]) or t["description"].split(". ")[0].rstrip(".") + ".",
             "tier": mod.TIER.get(t["name"], "agent"),
             # a route marked "user" is called only for a user-tier token (ask_workbench's `new`)
             "routes": [f"{r[0]} {API_V1}{r[1][len('/api/'):]}" + (" (speaks as you)" if r[2:] == ("user",) else "")
                        for r in mod.TOOL_ROUTES.get(t["name"], ())]}
            for t in mod.TOOLS]


def tokens_view() -> list[dict]:
    """The tokens there are, never a secret: [{name, tier, made, used?, repos?, threads?, sent, last?: {ts, text}}],
    `sent` and `last` their messages in the thread's recent part (a delegate's by its `via`)."""
    rows = [r for r in store.read_jsonl_tail(chat_dir() / "messages.jsonl", THREAD_BYTES) if isinstance(r, dict)]
    out = []
    for name, rec in sorted(agent_tokens().items()):
        tier = token_tier(rec)
        mine = [r for r in rows if ((r.get("via") == name and r.get("from") == "user") if tier == "user"
                                    else (r.get("role") == "agent" and r.get("from") == name))]
        text = " ".join(str(mine[-1].get("text", "")).split()) if mine else ""
        out.append({"name": name, "tier": tier, "made": rec.get("ts"), **({"used": rec["used"]} if rec.get("used") else {}),
                    **({"repos": token_scopes(rec)} if token_scopes(rec) else {}),  # #1709
                    **({"threads": rec["threads"]} if rec.get("threads") else {}),
                    "sent": len(mine), **({"last": {"ts": mine[-1].get("ts"), "text": text[:TOKEN_ACTIVITY_CLIP]
                                                    + ("…" if len(text) > TOKEN_ACTIVITY_CLIP else "")}} if mine else {})})
    return out


TOKEN_FILE_HINT = "~/.workbench-tokens/{name}"  # where the page suggests a token be kept (0600)


def tokens_dir() -> Path:
    """TOKEN_FILE_HINT's directory, where the Connect page has the user keep clients' tokens: out
    of every agent's lane (context.private_paths, #1765)."""
    return Path(os.path.expanduser(TOKEN_FILE_HINT)).parent


# The Connect page's smallest MCP server a profile can serve (2026-12-07, the builders' pathways): the
# wire mcp_shim.py and profiles' ping speak (ARCHITECTURE.md, *Sandbox profiles*), standard library
# only, one tool. tests/test_sandbox_run.py's ConnectBlocks runs it under the real shim and ping.
PROFILE_SERVER_PY = '''\
# my_server.py: an MCP server on a unix socket, as a Workbench profile reaches one: one connection
# a message, POST /mcp with a Content-Length, no token (the socket's mode and the lane are the check).
# One tool, hello. Run: python3 my_server.py SOCKET, the socket in a directory of its own (mode 700).
import json, os, socketserver, sys
from http.server import BaseHTTPRequestHandler

TOOLS = [{"name": "hello", "description": "Say hello to someone by name.",
          "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}}]


def result(method, params):
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion", "2025-06-18"), "capabilities": {"tools": {}},
                "serverInfo": {"name": "my-server", "version": "1"}}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call" and params.get("name") == "hello":
        who = str((params.get("arguments") or {}).get("name", "you"))
        return {"content": [{"type": "text", "text": "Hello, " + who + "!"}]}
    return None


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/mcp" or self.headers.get("Origin"):  # a browser's request is never one
            return self.reply(403, b"")
        msg = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        if "id" not in msg:  # a notification: 202, nothing more
            return self.reply(202, b"")
        got = result(msg.get("method"), msg.get("params") or {})
        out = {"result": got} if got is not None else {"error": {"code": -32601, "message": "no such method"}}
        self.reply(200, json.dumps({"jsonrpc": "2.0", "id": msg["id"], **out}).encode())

    def reply(self, status, body):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:  # a 202's client hangs up once it has the head: writing nothing more is no broken pipe
            self.wfile.write(body)

    def log_message(self, *args):  # a unix socket's client has no address to log
        pass


path = sys.argv[1]
if os.path.exists(path):
    os.unlink(path)
os.umask(0o077)
server = socketserver.ThreadingUnixStreamServer(path, Handler)
print("serving on", path, flush=True)
server.serve_forever()
'''


def connect_blocks(url: str, mcp: str, skill: str) -> dict:
    """The Connect page's copy-paste setup for this machine (#1724): {key: text}, `{name}` standing
    for the token's name the page fills in. Each client reads the token from WORKBENCH_TOKEN_FILE,
    never from its own config; every JSON block parses and the curl and Python ones run (a test
    holds both)."""
    tf = TOKEN_FILE_HINT
    env = {"WORKBENCH_URL": url, "WORKBENCH_TOKEN_FILE": tf}
    q = lambda s: "'" + s.replace("'", "'\\''") + "'"  # noqa: E731
    return {
        "curl": (f'curl -sS -H "Authorization: Bearer $(cat "$WORKBENCH_TOKEN_FILE")" {url}/api/v1/health\n'
                 f'curl -sS -X POST -H "Authorization: Bearer $(cat "$WORKBENCH_TOKEN_FILE")" '
                 f'-H "Content-Type: application/json" -H "Idempotency-Key: $(python3 -c \'import uuid; print(uuid.uuid4())\')" '
                 f'-d \'{{"text": "status?"}}\' {url}/api/v1/send'),
        "python": ("import json, os, pathlib, urllib.request\n"
                   "token = pathlib.Path(os.path.expanduser(os.environ['WORKBENCH_TOKEN_FILE'])).read_text().strip()\n"
                   f"req = urllib.request.Request('{url}/api/v1/health', headers={{'Authorization': 'Bearer ' + token}})\n"
                   "print(json.load(urllib.request.urlopen(req)))"),
        "env": f"export WORKBENCH_URL={url}\nexport WORKBENCH_TOKEN_FILE={tf}",
        "claude_mcp": (f"claude mcp add ask-workbench -e WORKBENCH_URL={url} -e WORKBENCH_TOKEN_FILE={tf} "
                       f"-- python3 {q(mcp)}"),
        "opencode_json": json.dumps({"mcp": {"servers": {"ask-workbench": {
            "type": "local", "command": ["python3", mcp], "environment": env, "codemode": False}}}}, indent=2),
        "generic_json": json.dumps({"mcpServers": {"ask-workbench": {"command": "python3", "args": [mcp], "env": env}}},
                                   indent=2),
        "skill_claude": f"mkdir -p ~/.claude/skills && ln -s {q(skill)} ~/.claude/skills/ask-workbench",
        "skill_client": (f"export WORKBENCH_URL={url} WORKBENCH_TOKEN_FILE={tf}\n"
                         f"python3 {q(str(Path(skill) / 'scripts' / 'ask_workbench.py'))} \"status?\""),
        "wb": "wb status\nwb server token list\nwb server token add {name} --as-user   # in your own terminal",
        "mod": "claude plugin marketplace add a-schaefers/workbench\nclaude plugin install workbench@workbench",
        "opencode_plugin": "wb setup --opencode",
        # the model and effort a conversation in this directory's project runs on (2026-12-05): the
        # choices, then a model, then an effort, each from the next turn. `<model>` and `<effort>` are the
        # user's to fill, and pasted as they are both are refused (400, nothing set): the literal MODEL
        # set a Claude Code conversation's model and went into its project's history (the driver's
        # ninth review, 2026-12-05)
        "driver_curl": (f'curl -sS -G -H "Authorization: Bearer $(cat "$WORKBENCH_TOKEN_FILE")" '
                        f'--data-urlencode "repo=$PWD" {url}/api/v1/driver\n'
                        f'curl -sS -X POST -H "Authorization: Bearer $(cat "$WORKBENCH_TOKEN_FILE")" '
                        f'-H "Content-Type: application/json" -d "{{\\"repo\\": \\"$PWD\\", \\"model\\": \\"<model>\\"}}" '
                        f'{url}/api/v1/driver\n'
                        f'curl -sS -X POST -H "Authorization: Bearer $(cat "$WORKBENCH_TOKEN_FILE")" '
                        f'-H "Content-Type: application/json" -d "{{\\"repo\\": \\"$PWD\\", \\"effort\\": \\"<effort>\\"}}" '
                        f'{url}/api/v1/driver'),
        # a conversation's controls (2026-12-05): its usage, what it is doing and its mode, then a
        # compaction, each for the conversation in this directory's project
        "controls_curl": "\n".join(
            [f'curl -sS -G -H "Authorization: Bearer $(cat "$WORKBENCH_TOKEN_FILE")" --data-urlencode "repo=$PWD" '
             f'{url}/api/v1/{what}' for what in ("usage", "activity", "mode")]
            + [f'curl -sS -X POST -H "Authorization: Bearer $(cat "$WORKBENCH_TOKEN_FILE")" '
               f'-H "Content-Type: application/json" -d "{{\\"repo\\": \\"$PWD\\"}}" {url}/api/v1/compact']),
        # the builders' pathways (2026-12-07; the owner: "you just provide the architecture and
        # pathways for builders"): a sandboxed conversation from any client, any MCP server as a
        # profile, and the calling program itself in a lane. A conversation's three requests: the
        # profiles, one opened in this directory's project (a delegate's token or the user's: an
        # agent's is 403), then its replies; pasted as they are, `<profile>` and `<message id>` are
        # refused (400, 404), nothing opened
        "sandbox_curl": (f'curl -sS -H "Authorization: Bearer $(cat "$WORKBENCH_TOKEN_FILE")" '
                         f"'{url}/api/v1/thread/new?profiles=1'\n"
                         f'curl -sS -X POST -H "Authorization: Bearer $(cat "$WORKBENCH_TOKEN_FILE")" '
                         f'-H "Content-Type: application/json" -d "{{\\"repo\\": \\"$PWD\\", \\"driver\\": \\"opencode\\", '
                         f'\\"profile\\": \\"<profile>\\", \\"text\\": \\"What can you do?\\", '
                         f'\\"cid\\": \\"$(python3 -c \'import uuid; print(uuid.uuid4())\')\\"}}" {url}/api/v1/thread/new\n'
                         f'curl -sS -G -H "Authorization: Bearer $(cat "$WORKBENCH_TOKEN_FILE")" '
                         f'--data-urlencode "after=<message id>" --data "until=done&timeout=60&profiles=1" {url}/api/v1/wait'),
        "profile_server": PROFILE_SERVER_PY,
        "profile_add": ('mkdir -m 700 -p "$XDG_RUNTIME_DIR/my-server"\n'
                        'python3 my_server.py "$XDG_RUNTIME_DIR/my-server/mcp.sock" &\n'
                        'wb profiles add my-server --server my-server --model any '
                        '--socket "$XDG_RUNTIME_DIR/my-server/mcp.sock" '
                        '--description "Says hello: one tool, and nothing of yours."\n'
                        'wb profiles'),
        "sandbox_run": (f"wb sandbox-run --token {{name}} -- {q(str(Path(skill) / 'scripts' / 'ask_workbench.py'))} --driver\n"
                        "wb sandbox-run --token {name} --dir ~/my-bot -- python3 bot.py"),
        # A2A (#1724): the card needs no token; a call is JSON-RPC with the bearer, as the API's
        "a2a_card":f"curl -sS {url}{A2A_CARD}",
        "a2a_send": (f'curl -sS -X POST -H "Authorization: Bearer $(cat "$WORKBENCH_TOKEN_FILE")" '
                     f'-H "Content-Type: application/json" -H "A2A-Version: 1.0" '
                     f'-d \'{{"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {{"message": '
                     f'{{"messageId": "\'"$(python3 -c \'import uuid; print(uuid.uuid4())\')"\'", "role": "ROLE_USER", '
                     f'"parts": [{{"text": "status?"}}]}}}}}}\' {url}/api/v1/a2a'),
    }


def _sandbox_refusal() -> str | None:
    """Why this machine can't hold a sandbox's lane (sandbox_run.refusal: the machine's rules of
    context.profile_refused), or None. Imported here: sandbox_run imports chat."""
    from . import sandbox_run
    return sandbox_run.refusal()


def connect_data(port: int) -> dict:
    """GET /api/connect: {url, port, api, routes, tools, tokens, paths, links, found}. `paths`: this
    machine's files a setup names (a missing one is left out); `links`: the docs online; `found`:
    the live facts beside each way in (wb on PATH, the driver listening)."""
    from .ocplugin import REPO
    lst = listener()
    files = {"skill": ASK_DIR, "skill_md": ASK_DIR / "SKILL.md", "mcp": ASK_DIR / "scripts" / "mcp_server.py",
             "client": ASK_DIR / "scripts" / "ask_workbench.py", "api_md": REPO_DIR / "docs" / "chat-api.md",
             "openapi": REPO_DIR / "docs" / "chat-api.yaml", "wb": REPO_DIR / "bin" / "wb",
             "tokens": agents_path().parent}
    blob, raw = f"https://github.com/{REPO}/blob/main/", f"https://raw.githubusercontent.com/{REPO}/main/"
    base = f"http://localhost:{port}"
    return {"url": base, "port": port, "api": API_VERSION, "routes": route_table(),
            "a2a": {"card": base + A2A_CARD, "endpoint": base + API_V1 + "a2a",  # #1724's A2A door
                    "versions": list(A2A_VERSIONS.values())},
            "tools": mcp_tools(), "tokens": tokens_view(), "token_file": TOKEN_FILE_HINT,
            "blocks": connect_blocks(base, str(files["mcp"]), str(files["skill"])),
            "paths": {k: str(v) for k, v in files.items() if v.exists()},
            "links": {"api": blob + "docs/chat-api.md", "openapi": raw + "docs/chat-api.yaml",
                      "skill": blob + "skill/agents/ask-workbench/SKILL.md",
                      "architecture": blob + "ARCHITECTURE.md#the-web-chat", "a2a": blob + "docs/chat-api.md#a2a",
                      # the builders' pathways (2026-12-07): the API's part, and the walk-through end to end
                      "sandbox": blob + "docs/chat-api.md#sandboxed-conversations",
                      "builders": blob + "ARCHITECTURE.md#building-on-workbenchs-sandbox"},
            "found": {"wb": shutil.which("wb") is not None,
                      # whether this machine holds a sandbox's lane, as sandboxed conversations
                      # and wb sandbox-run need it (2026-12-07): null when it does, else why not
                      "sandbox": _sandbox_refusal(),
                      # what the next turn runs on, as health and the stream say it: the host's
                      # last report alone named a model set over it (the driver's twenty-first review)
                      "listening": listening_driver(lst) if lst else None}}


def driver_pids(lst: dict | None) -> list[int]:
    """The listening driver's processes on this machine (#1724's self-loop): its claim's `pid`
    (OpenCode's server; the mod's `wb events`) and `parent` (the mod's Claude Code), whose
    descendants are the driver's shell and its MCP servers; [] for none, or a claim another machine
    wrote."""
    if not lst or (isinstance(lst.get("machine"), str) and lst["machine"] and lst["machine"] != store.machine()) \
            or store.other_pidns(lst):  # #922, #2017: another machine's or namespace's pids
        return []
    return sorted({p for k in ("pid", "parent") if isinstance(p := lst.get(k), int)
                   and not isinstance(p, bool) and p > 1})


def tokens_post(body) -> tuple[int, dict]:
    """POST /api/tokens (#1724): {name, authority: "agent"|"user", repos?: [paths]} makes a token,
    shown this once ({ok, name, authority, token, tokens}; `repos`, the projects it reaches, #1709);
    {revoke: name} revokes one ({ok, revoked, tokens}). 400 for a bad name or one taken (revoke it
    first) or a repository path not absolute, 404 for no such token to revoke."""
    if not isinstance(body, dict):
        return 400, {"error": "tokens is {name, authority} or {revoke: name}"}
    if "revoke" in body:
        name = body.get("revoke")
        if not (isinstance(name, str) and agent_revoke(name)):
            return 404, {"error": "no such token"}
        console.say(SRC, "a token was revoked on the Connect page", name=name)  # its name, as ever
        return 200, {"ok": True, "revoked": name, "tokens": tokens_view()}
    tier, repos = body.get("authority", "agent"), body.get("repos")
    if tier not in TIERS:
        return 400, {"error": "authority is agent or user"}
    if repos is not None and not (isinstance(repos, list) and all(isinstance(r, str) for r in repos)):
        return 400, {"error": "repos is a list of absolute paths"}
    try:
        secret = agent_add(body.get("name"), as_user=tier == "user", repos=repos)
    except ValueError as e:
        return 400, {"error": str(e)}
    # the name and the tier, never the token: it is shown this once, in the answer alone
    console.say(SRC, "a token was made on the Connect page", name=body["name"], tier=tier,
                projects=len(repos) if repos else None)
    return 200, {"ok": True, "name": body["name"], "authority": tier, "token": secret, "tokens": tokens_view()}


# ---- A2A: a second door onto the same API (#1724's addition of 2026-12-04) ----
# An Agent Card at /.well-known/agent-card.json and a thin JSON-RPC endpoint, POST /api/a2a (and
# /api/v1/a2a), so any A2A client finds Workbench and hands it work with no custom code. One
# contract still: each method is the chat route it maps to, with that route's checks (the token,
# the Origin check, AGENT_MAY, delegate_may), and an A2A caller is an agent unless its token is a
# delegate's. The spec checked at the source on 2026-12-04 (a2a-protocol.org/latest, 1.0.0; the
# a2a-sdk 1.4.0 client): 1.0's PascalCase methods answered in 1.0's shapes, and 0.3's slash names,
# which the issue named, in 0.3's (`kind`, lowercase states), the card listing both versions.
# - SendMessage (message/send) is POST /api/send: its text parts the text, messageId the cid and
#   the Idempotency-Key (a retry lands once), contextId the conversation (`thread`) when this token
#   may name it, else metadata's `repo` or `thread`, else that conversation's project (`repo`).
#   Workbench's work takes minutes to hours, so it answers at once with the task as it stands,
#   whatever returnImmediately says.
# - SendStreamingMessage (message/stream) is that send, then GET /api/wait held: the task, a status
#   update for each reply to it, and the last one at its end (closed by A2A_STREAM_MAX: the client
#   subscribes again). SubscribeToTask (tasks/resubscribe) is the same hold on a task sent before.
# - GetTask (tasks/get) is the request's state and replies (a2a_task); CancelTask (tasks/cancel) is
#   POST /api/withdraw, the user's and a delegate's, never an agent's (TaskNotCancelable).
# A task is one request: its id the message's, its history the request and the driver's replies
# to it, its contextId the conversation it went to (A2A_CONTEXT: none).
A2A_CARD = "/.well-known/agent-card.json"
A2A_VERSIONS = {(1, 0): "1.0", (0, 3): "0.3"}  # what A2A-Version may say (missing: by the method's name)
A2A_CONTEXT = "workbench"     # a task's contextId when it went to no conversation (the queue)
A2A_STREAM_MAX = 3600         # seconds a stream holds before it closes: the client subscribes again
A2A_ALONE = 10.0              # a reply with nobody listening is "replied" once this old (mcp_server's ALONE_GRACE)
A2A_LOOK = 5.0                # a held stream looks again this often without news (a revoked token, the clock)
A2A_METHODS = {"SendMessage": "send", "message/send": "send", "SendStreamingMessage": "stream",
               "message/stream": "stream", "GetTask": "get", "tasks/get": "get", "CancelTask": "cancel",
               "tasks/cancel": "cancel", "SubscribeToTask": "subscribe", "tasks/resubscribe": "subscribe"}
# A2A's other methods: no push notifications, no task listing, no extended card (UnsupportedOperation)
A2A_UNSUPPORTED = {"ListTasks", "tasks/list", "GetExtendedAgentCard", "agent/getAuthenticatedExtendedCard",
                   "CreateTaskPushNotificationConfig", "GetTaskPushNotificationConfig",
                   "ListTaskPushNotificationConfigs", "DeleteTaskPushNotificationConfig",
                   "tasks/pushNotificationConfig/set", "tasks/pushNotificationConfig/get",
                   "tasks/pushNotificationConfig/list", "tasks/pushNotificationConfig/delete"}
# each method's route, whose checks it takes for the caller's tier
A2A_ROUTE = {"send": ("POST", "/api/send"), "stream": ("POST", "/api/send"), "get": ("GET", "/api/wait"),
             "subscribe": ("GET", "/api/wait"), "cancel": ("POST", "/api/withdraw")}
A2A_CODES = {"parse": -32700, "request": -32600, "method": -32601, "params": -32602, "internal": -32603,
             "not_found": -32001, "not_cancelable": -32002, "unsupported": -32004, "content_type": -32005,
             "version": -32009}
A2A_TERMINAL = ("TASK_STATE_COMPLETED", "TASK_STATE_FAILED", "TASK_STATE_CANCELED", "TASK_STATE_REJECTED")
A2A_WAITING = ("Waiting on the user's yes in the terminal (a permission, a plan or a question): only the user "
               "can answer it. Not stuck.")


class A2AError(Exception):
    """A JSON-RPC error answer: ``kind`` one of A2A_CODES, ``data`` beside the message."""

    def __init__(self, kind: str, message: str, data: dict | None = None):
        super().__init__(message)
        self.kind, self.data = kind, data


def a2a_card(base: str) -> dict:
    """The Agent Card (GET /.well-known/agent-card.json) for the chat at ``base``: A2A 1.0's fields
    (supportedInterfaces, securitySchemes as httpAuthSecurityScheme, securityRequirements) with 0.3's
    beside them (url, protocolVersion, preferredTransport, the scheme's type, security), as the
    a2a-sdk serves its own, so a client of either version reads it. Nothing of the user's."""
    from . import __version__
    from .ocplugin import REPO
    endpoint = base + API_V1 + "a2a"
    return {
        "name": "Workbench",
        "description": ("The user's coding harness on this machine: its driver (a Claude Code or OpenCode session "
                        "in workbench mode) plans, delegates to coding agents, reviews and reports. Hand it one "
                        "request with the repository's path and what done means; the reply can take minutes or "
                        "hours. An agent token's request is a teammate's: work on the user's own models runs, "
                        "the driver asks the user itself before what their settings say to ask first, and you "
                        "can't give their yes."),
        "version": __version__,
        "documentationUrl": f"https://github.com/{REPO}/blob/main/docs/chat-api.md#a2a",
        "supportedInterfaces": [{"url": endpoint, "protocolBinding": "JSONRPC", "protocolVersion": v}
                                for v in A2A_VERSIONS.values()],
        "url": endpoint, "preferredTransport": "JSONRPC", "protocolVersion": "0.3.0",  # 0.3's
        "capabilities": {"streaming": True, "pushNotifications": False},
        "defaultInputModes": ["text/plain"], "defaultOutputModes": ["text/plain"],
        "securitySchemes": {"bearer": {"httpAuthSecurityScheme": {"scheme": "Bearer"},
                                       "type": "http", "scheme": "bearer",  # 0.3's
                                       "description": "a token from `wb server token add <name>` or the web app's Connect page"}},
        "securityRequirements": [{"schemes": {"bearer": {"list": []}}}],
        "security": [{"bearer": []}],  # 0.3's
        "skills": [{"id": "ask-workbench", "name": "Ask Workbench",
                    "description": ("Large or cross-cutting changes, design and review, or work that needs several "
                                    "agents, in one of the user's repositories: name its absolute path (in the text, "
                                    "or as the message's metadata.repo), the goal and what done means."),
                    "tags": ["coding", "delegation", "review"],
                    "examples": ["In /home/me/app: add a --json flag to the export command, with tests. Done when "
                                 "they pass."]}],
    }


def _a2a_time(ts) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(float(ts or 0))) + f".{int(float(ts or 0) * 1000) % 1000:03d}Z"


def _a2a_msg(row: dict, ctx: str, task: str, role: str) -> dict:
    """One of the thread's rows as an A2A 1.0 Message (the request's messageId the sender's own:
    an A2A send's `mid`, else the cid /api/send was given, where it sent one)."""
    own = next((row[k] for k in ("mid", "cid") if isinstance(row.get(k), str) and row[k]), None)
    mid = own if role == "ROLE_USER" and own else row.get("id")
    return {"messageId": str(mid), "contextId": ctx, "taskId": task, "role": role,
            "parts": [{"text": str(row.get("text") or "")}],
            **({"metadata": {"driver": row["driver"]}} if isinstance(row.get("driver"), dict) else {})}


def may_name(tid, name: str | None, rec: dict | None) -> bool:
    """Whether a send from token ``name`` (its entry ``rec``; None for the user's own) may name
    conversation ``tid``, as route() checks it, without its refusal: the roster knows it, an
    agent's only one its request opened or the user lent it, and within the token's repositories."""
    if not (isinstance(tid, str) and store.THREAD_RE.fullmatch(tid)):
        return False
    t = next((x for x in threads() if x["thread"] == tid), None)
    if t is None or sandboxed(t):  # A2A's: no `profiles=1` there, so a sandboxed one is none (2026-12-07)
        return False
    if rec is not None and token_tier(rec) == "agent" and not (_created(t, name) or tid in (rec.get("threads") or [])):
        return False
    scopes = token_scopes(rec)
    return not scopes or _within(_where(t), scopes)


def a2a_task(rid, caller: str, history: int | None = None, delegate: str | None = None) -> dict | None:
    """Request ``rid`` as an A2A 1.0 Task for ``caller`` ("user", a delegate too, or an agent's
    name), or None when it is no request in the caller's view: its state (SUBMITTED unread, WORKING,
    COMPLETED once the turn that took it ended, FAILED expired unread or its turn failed (an error
    row, WORKING "retrying" while its host runs it again), CANCELED withdrawn; a reply
    that has stood A2A_ALONE with nobody listening stays WORKING, its word "replied"), the newest
    reply (or what it waits on) as the status's message, the request and its replies as the
    history (the newest ``history`` of them), the replies as the `reply` artifact once complete,
    and metadata.workbench `{status (the MCP server's word), listening, thread, routed, resume,
    error? (the error row's code, retry, resets_at)}`. A2A takes no `profiles=1`, so a sandboxed
    conversation's request is none here, for any caller (2026-12-07: wait_state's flag False)."""
    if not (isinstance(rid, str) and 0 < len(rid) <= 64):
        return None
    got = wait_state(rid, caller, delegate, flag=False)
    req = next(iter(thread(keep=lambda r: isinstance(r, dict) and r.get("id") == rid, stamps=True)), None)
    if got is None or req is None or not _inbound(req):
        return None
    replies, turns = got["replies"], _turns()
    mine = [r for r in replies if rid in (r.get("re") or [])]
    n = max((k for k, r in enumerate(replies) if rid in (r.get("re") or [])), default=-1)
    at, line = float(req.get("ts") or 0), (req.get("thread") or "", *(req.get(k) for k in ("from", "role", "via")))

    def later(m) -> bool:
        # a request of the same sender's to the same conversation, sent after this one: its reply
        # came from a later turn of that conversation (one runs at a time). Only those: a user-tier
        # caller sees every reply to the user, and one to what the user typed on the page, or to
        # a request in another conversation, said nothing of this one (the #1724 review)
        return isinstance(m, dict) and float(m.get("ts") or 0) > at and \
            (m.get("thread") or "", *(m.get(k) for k in ("from", "role", "via"))) == line
    # done: a turn that took it ended, or one of the session that wrote its newest reply ended
    # after it (never the newest reply of the caller's whole view: another conversation's), or
    # its sender's later request in the same conversation was answered
    done = turn_done(req, turns) or bool(mine and turn_done(mine[-1], turns)) or any(
        later(inbound_at(i)) for r in replies[n + 1:] for i in r.get("re") or [] if i != rid)
    lst = listener()
    ctx = req.get("thread") if isinstance(req.get("thread"), str) and req.get("thread") else A2A_CONTEXT
    note = None
    err = mine[-1] if mine and mine[-1].get("kind") == "error" else None  # its newest reply: a failed turn's
    if req.get("withdrawn"):
        state, word, note = "TASK_STATE_CANCELED", "withdrawn", "Withdrawn before any conversation took it."
    elif got.get("expired") or req.get("expired"):
        state, word = "TASK_STATE_FAILED", "expired"
        note = "It waited unread past 6 hours and was never passed on: send it again if it still matters."
    elif err and not retried(err):
        # its turn failed on the host (an error row, `retry: manual`): it read COMPLETED, the error
        # as its reply, once the turn's end was recorded, else WORKING until that session's next
        # turn, hours behind a usage limit (the batch's first review, 2026-12-05)
        state, word = "TASK_STATE_FAILED", "failed"
    elif err:  # the host runs it again by itself: its real answer is still to come
        state, word = "TASK_STATE_WORKING", "retrying"
    elif done:
        state, word = "TASK_STATE_COMPLETED", "done"
    elif mine and lst is None and store.now() - float(mine[-1].get("ts") or 0) >= A2A_ALONE:
        # nobody listens, so no turn's end may come: its reply is the answer so far, as the MCP
        # server's non-final "replied". Never a terminal state: the real answer can still come (an
        # interim "On it" was the artifact, its stream closed and SubscribeToTask refused, the
        # #1724 review); a headless turn records its end and completes it
        state, word = "TASK_STATE_WORKING", "replied"
    elif not mine and not req.get("received"):
        state, word = "TASK_STATE_SUBMITTED", "queued"
    else:
        state, word = "TASK_STATE_WORKING", "still working"
        if lst is not None and waiting_on_user():
            word, note = "waiting on the user", A2A_WAITING
    said = _a2a_msg(mine[-1], ctx, rid, "ROLE_AGENT") if mine and not note else (
        {"messageId": f"{rid}-{word.replace(' ', '-')}", "contextId": ctx, "taskId": rid, "role": "ROLE_AGENT",
         "parts": [{"text": note}]} if note else None)
    status = {"state": state, "timestamp": _a2a_time(store.now()), **({"message": said} if said else {})}
    hist = [_a2a_msg(req, ctx, rid, "ROLE_USER")] + [_a2a_msg(r, ctx, rid, "ROLE_AGENT") for r in mine]
    if history is not None:
        hist = hist[-history:] if history > 0 else []
    return {"id": rid, "contextId": ctx, "status": status, **({"history": hist} if hist else {}),
            **({"artifacts": [{"artifactId": f"{rid}-reply", "name": "reply",
                               "parts": [{"text": "\n\n".join(str(r.get("text") or "") for r in mine
                                                                if r.get("kind") != "error")}]}]}  # a retried failure's no reply
               if state == "TASK_STATE_COMPLETED" and mine else {}),
            "metadata": {"workbench": {"status": word, "listening": lst is not None, **route_view(req),
                                       **({"error": {k: err.get(k) for k in ("code", "retry", "resets_at")}}
                                          if err else {})}}}


def a2a_inbound(msg) -> tuple[str, str, str | None, dict]:
    """A SendMessage's message, either version's: (its text parts joined, its messageId, its
    contextId or None, its metadata). A2AError for no text, or a part that isn't text (files go
    through PUT /api/v1/upload/<id> and /api/send's `files`)."""
    if not isinstance(msg, dict) or not isinstance(msg.get("parts"), list):
        raise A2AError("params", "params.message is {messageId, role, parts: [{text}]}")
    texts = []
    for p in msg["parts"]:
        if not isinstance(p, dict) or not isinstance(p.get("text"), str) or p.get("kind", "text") != "text" \
                or any(k in p for k in ("raw", "url", "data", "file")):
            raise A2AError("content_type", "only text parts: a file goes through PUT /api/v1/upload/<id> and "
                                           "POST /api/v1/send's files")
        texts.append(p["text"])
    text = "\n".join(texts).strip()
    if not text or len(text) > MAX_TEXT:
        raise A2AError("params", f"a message is 1 to {MAX_TEXT} characters of text")
    mid = msg.get("messageId")
    ctx = msg.get("contextId")
    meta = msg.get("metadata") if isinstance(msg.get("metadata"), dict) else {}
    return text, mid if isinstance(mid, str) else "", ctx if isinstance(ctx, str) and ctx else None, meta


_A2A_STATES_03 = {"TASK_STATE_SUBMITTED": "submitted", "TASK_STATE_WORKING": "working",
                  "TASK_STATE_COMPLETED": "completed", "TASK_STATE_FAILED": "failed",
                  "TASK_STATE_CANCELED": "canceled", "TASK_STATE_INPUT_REQUIRED": "input-required",
                  "TASK_STATE_REJECTED": "rejected", "TASK_STATE_AUTH_REQUIRED": "auth-required"}


def a2a_v03(obj: dict, what: str) -> dict:
    """An A2A 1.0 Task, Message or status as 0.3 has it (``what``: task, message, status):
    `kind` on each, lowercase states, roles `user`/`agent`, text parts `{kind: "text", text}`."""
    parts = lambda ps: [{"kind": "text", "text": p.get("text", "")} for p in ps]  # noqa: E731
    if what == "message":
        return {**obj, "kind": "message", "role": "user" if obj.get("role") == "ROLE_USER" else "agent",
                "parts": parts(obj.get("parts") or [])}
    if what == "status":
        return {**obj, "state": _A2A_STATES_03.get(obj.get("state"), "unknown"),
                **({"message": a2a_v03(obj["message"], "message")} if obj.get("message") else {})}
    return {**obj, "kind": "task", "status": a2a_v03(obj["status"], "status"),
            **({"history": [a2a_v03(m, "message") for m in obj["history"]]} if obj.get("history") else {}),
            **({"artifacts": [{**a, "parts": parts(a.get("parts") or [])} for a in obj["artifacts"]]}
               if obj.get("artifacts") else {})}


# ---- the server ----

# One shape for every error answer (#1138): {"error": the plain line, "code": a stable code}.
# "error" stays the text, as before: the page (chat_static/src/app.ts) and ask_workbench.py show it as is,
# so moving it would have broken both; a client branches on "code". A code by status unless the
# answer names its own (ERRORS_SAID: a revoked token, an agent token from another machine, an
# unknown host, what an agent may not do (outside AGENT_MAY), a malformed Idempotency-Key, an
# upload to transcribe that isn't a voice clip, a web page that isn't the chat's own).
ERROR_CODES = {400: "bad_request", 401: "bad_token", 403: "forbidden", 404: "not_found",
               409: "conflict", 410: "expired", 411: "length_required", 413: "too_large",
               414: "too_large", 415: "json_only", 422: "idempotency_key_reused",
               429: "rate_limited", 431: "too_large", 500: "server_error", 501: "not_implemented",
               502: "bad_gateway", 503: "busy", 507: "disk_full"}
ERRORS_SAID = ("token_revoked", "not_local", "unknown_host", "agent_forbidden", "bad_idempotency_key",
               "not_audio", "foreign_origin", "not_yours", "out_of_scope", "no_thread",
               "not_allowed_here", "bad_name", "name_the_project", "cannot_create",  # a new project (#1748)
               "new_chat_off", "unknown_project", "driver_unavailable",  # New chat's (#1713)
               "cid_reused",  # New chat's cid sent again with another request (#1796)
               "too_late",  # an answer to a headless turn's ask after it closed unanswered (#1710)
               "too_long",  # Allow once from the web on a card too long to show in full (#1813)
               "bad_model", "bad_effort", "no_effort",  # POST /api/driver's (2026-12-05)
               # a conversation's controls (2026-12-05): headless, no host's answer, its refusal, a
               # mode it can't take or an agent token can't pick, compact's instructions too long
               "not_here", "no_answer", "refused", "not_settable", "bad_mode", "user_only", "bad_instructions",
               "not_registered",  # its conversation not on the roster yet (the driver's fourteenth review)
               # a sandbox profile that can't run (profiles.CODES, 2026-12-07): POST thread/new's 409s,
               # GET thread/new's rows, and POST /api/driver's model outside a profile's rule
               "profile_file", "profile_not_started", "profile_no_answer", "profile_model", "profile_macos",
               "profile_no_lane", "profile_lane_off", "profile_no_tcp_rule", "profile_old_landlock",
               "profile_server_name", "profile_socket", "profile_local_net", "profile_lane_unknown",
               "profile_model_unreachable")
API_V1 = "/api/v1/"  # every /api/<x> is also /api/v1/<x>, the same handler (#1138)
# Every API route, by method (#1138): docs/chat-api.yaml describes exactly these, under /api/v1/,
# and a test checks it both ways and that each is a branch of its do_<method>; a route ending in
# "/" takes an id after it. A path off this list is 404, once the token and AGENT_MAY have passed
# it (an agent's token on any path outside AGENT_MAY is 403, as it was)
ROUTES = {"GET": ("/api/health", "/api/state", "/api/stream", "/api/wait", "/api/upload/", "/api/file/",
                  "/api/latest", "/api/shot", "/api/audio", "/api/image", "/api/task", "/api/settings", "/api/stats",
                  "/api/top", "/api/connect", "/api/thread/state", "/api/thread/new", "/api/install",
                  "/api/driver", "/api/usage", "/api/activity", "/api/mode",
                  "/api/console", "/api/console/stream"),
          "PUT": ("/api/upload/",),
          "POST": ("/api/send", "/api/seen", "/api/push", "/api/active", "/api/settings", "/api/transcribe/",
                   "/api/thread", "/api/withdraw", "/api/thread/new", "/api/tokens", "/api/ask", "/api/a2a",
                   "/api/interrupt", "/api/driver", "/api/compact", "/api/mode")}


def routed(method: str, path: str) -> bool:
    """Whether ``method`` ``path`` is one of ROUTES (else 404)."""
    return any(_covers(r, path) for r in ROUTES.get(method, ()))


REVOKED = {"error": "this token was revoked: ask the user for a new one (wb server token add)",
           "code": "token_revoked"}

# ---- the web app's admin (#1280): Settings, Stats, the live view; the user's token alone ----
# A Settings change runs its wb command as a child that isn't Claude (settings.child_env): the
# user's click is the yes, as a command typed at their terminal is. Each change that went
# through is recorded in settings-changes.jsonl, for the mod to tell Claude in the terminal
# (#1283): the terminal stays primary (the owner, 2026-11-24), and a setting that needs Claude's
# help to work (`help`, settings.HELP: probe not set up) still gets Claude's offer.
CHANGES = "settings-changes.jsonl"  # under $WB_HOME
TOP_LINGER_S = 15        # the live view's child outlives its last viewer this long (a tab switched back)
TOP_STREAMS = 4          # GET /api/top streams open at once (each holds a thread)
TOP_RETRY_S = 30         # a child that ended by itself is tried again this long after, doubling (the pane's)
TOP_RETRY_MAX_S = 600    # to this
TOP_LINE_MAX = 4 << 20   # a child's line longer than this is dropped, not kept growing


SETTINGS_REV = "settings-rev.json"  # under chat/: the newest change, settings.record's stamp (#1355)


def changes_path() -> Path:
    return store.home() / CHANGES


def settings_rev() -> dict | None:
    """The newest Settings change, {ts, key, label, to, by} (chat/settings-rev.json), or None: the
    state's `settings`, so an open page reads its rows again and says who changed what (#1355)."""
    st = store.read_json(chat_dir() / SETTINGS_REV, None)
    return st if isinstance(st, dict) and isinstance(st.get("ts"), (int, float)) else None


def admin_set(key, value, via: str | None = None) -> tuple[int, dict]:
    """POST /api/settings: (status, body). 200 {ok, said, rows, changes, help?, detail?, page?}; 400 for no such row
    or a value it doesn't take (its reason, nothing runs); 409 {ok: false, error, page?, clash?, rows} when wb
    refused (`clash`: How you work moved on since the Save's base); a studio-group key's `rows` its group's alone (settings.studio_only). A
    change that went through is {ts, key, label, from, to, said, help?, by: "web"} in CHANGES, which
    the row's wb child logs (cli.main, settings.logged: one writer for every caller, #1355). ``via``:
    a delegate's name (#1724), stamped `via` on that row (its child's WB_ACTOR is `web:<name>`);
    403 for a delegate on one of OWNER_KEYS, the Console's stop, start and update (2026-12-06)."""
    from . import settings as admin
    if not isinstance(key, str):
        return 400, {"error": "no such setting"}
    if via and key in OWNER_KEYS:  # before anything runs: stop, start and update are the owner's own
        return 403, {"error": OWNER_KEY_SAID.format(key=key, via=via)}
    if isinstance(value, bool) or not isinstance(value, (str, int, float, type(None))):
        return 400, {"error": "not one of its choices"}
    try:
        done = admin.apply(key, value, via=via)
    except KeyError:
        return 400, {"error": "no such setting"}
    except ValueError as e:  # its reason: a number box was told "not one of its choices" (the web app's review, 2026-11-26)
        return 400, {"error": str(e) or "not one of its choices"}
    # a studio row's answer is its group's rows alone (the Studio view's), read in-process: the
    # whole table runs two wb children, and a Save waited on them
    rows = admin.annotate(admin.studio_rows()) if admin.studio_only(key) else admin.rows()
    if not done["ok"]:  # `page`: the refusal in the page's words (settings.page_line, #1558)
        # `clash`: How you work changed since the Save's base, {text, version, edited} as it is now
        return 409, {"ok": False, "error": done["said"], "rows": rows, **({"page": done["page"]} if done.get("page") else {}),
                     **({"clash": done["clash"]} if done.get("clash") else {})}
    helps = {"help": done["help"]} if done.get("help") else {}
    detail = {"detail": done["detail"]} if done.get("detail") else {}  # a run's Summary (#1278's S12)
    page = {"page": done["page"]} if done.get("page") else {}  # a note the page adds to its own words
    return 200, {"ok": True, "said": done["said"], "rows": rows, "changes": admin.changes(), **helps, **detail, **page}


# ---- the Console (2026-12-06): the server's status and the operator's log, for Settings ----
# GET /api/console and GET /api/console/stream, the user's tier alone (never in AGENT_MAY). The
# status is built in this process from what it already knows and a few small files, never through
# a wb child (GET /api/settings pays two on every read) nor a request to its own port; what only
# systemd or launchd can say (whether the unit is enabled) is asked at most every UNIT_CACHE_S.
def born(port: int) -> None:
    """This server's start, kept for the status: when (`since`, this code's: a reload onto new
    code is a new start, though the pid and its /proc start time stay), the code it loaded (its
    stamp, so `newer_on_disk` is true from an update until the reload) and the port it bound."""
    _BORN.clear()
    try:
        stamp = code_stamp()
    except OSError:  # a file mid-replace: nothing to compare with until the next start
        stamp = None
    _BORN.update(since=round(store.now(), 3), stamp=stamp, port=port)


def kept_by() -> str:
    """What keeps this server up: `wb` (wb's own detached one: serve.pid names this process),
    `systemd` (it runs in wb-chat.service's cgroup), `launchd` (macOS: launchd started it as the
    workbench.chat agent, which names the job in XPC_SERVICE_NAME), else `hand` (`wb server
    serve` typed, or another supervisor's). wb's own first: started from a wb the unit's server
    ran, it carries that server's environment. Read from this process alone, never asked of a
    service manager: `wb doctor` called a server run by hand "started by wb" for want of it."""
    try:
        rec = store.read_json(chat_dir() / "serve.pid", None)
        if isinstance(rec, dict) and rec.get("pid") == os.getpid():
            return "wb"
        if _macos():
            return "launchd" if os.environ.get("XPC_SERVICE_NAME") == LAUNCHD_LABEL else "hand"
        from . import cli  # here: cli imports chat
        return "systemd" if cli.in_service("wb-chat.service") else "hand"
    except Exception:  # noqa: BLE001 - a status never fails for it
        return "hand"


def starts_at_boot() -> bool | None:
    """Whether the web app starts with the machine: its unit enabled (Linux; macOS: the agent
    loaded, and `wb server boot off` not said since, as launchd keeps a disabled agent loaded
    until the logout). None where no service manager is. Asked of systemd or launchd at most
    every UNIT_CACHE_S: the status is read on every look at the Console."""
    now = time.monotonic()
    if _UNIT and 0 <= now - _UNIT["at"] < UNIT_CACHE_S:
        return _UNIT["boot"]
    if not shutil.which("launchctl" if _macos() else "systemctl"):
        boot = None
    else:
        boot = _unit_keeps_it(quiet=True)
        if boot and _macos():
            conf = store.read_json(config_path(), {})
            boot = not (isinstance(conf, dict) and conf.get("boot") is False)
    if _UNIT and _UNIT["boot"] != boot:  # a look every few seconds is a line only when it changed
        console.detail(SRC, "starts at boot", now=boot, was=_UNIT["boot"])
    _UNIT.update(at=now, boot=boot)
    return boot


def console_status(port: int | None = None) -> dict:
    """The Console's status line: `{state, version, newer_on_disk, pid, port, since, kept_by,
    boot, behind, tasks, level, log: {path, bytes}}`. `state` is the switch (`running`,
    `stopped`): Stop turns it off and the page stays up, so Start can be pressed. `version` is
    the code this process loaded and `newer_on_disk` whether the package's files have changed
    since (an update, until watch_code reloads); `since` this code's start, epoch seconds (born);
    `kept_by` kept_by(); `boot` starts_at_boot(); `behind` the commits `wb update --check` last
    counted ($WB_HOME/update.json), None before any check; `tasks` the tasks running now (queued,
    running, testing or asking, never a parked one), what an update waits for; `level` the log's;
    `log` its file (the home as ~) and size; `subagents` the Agents switch's pause (Orchestrator
    only, 2026-12-07), `{paused: false}` or `{paused: true, until, since, by, said}` (`until` epoch
    seconds, None until turned back): the page's "Subagents: Running / Paused until …". ``port``: the
    server's own, when it was not started through serve (a test's)."""
    from . import __version__, routes
    try:
        newer = _BORN.get("stamp") is not None and code_stamp() != _BORN["stamp"]
    except OSError:  # a file mid-replace: it has changed
        newer = True
    upd = store.read_json(store.home() / "update.json", None)
    behind = upd.get("behind") if isinstance(upd, dict) else None
    tasks = 0
    try:
        for t in store.all_tasks():
            # ACTIVE alone: a parked task waits on its driver (store.PARKS), so it is in none of these
            tasks += t.status.get("phase") in store.ACTIVE
    except Exception:  # noqa: BLE001 - a task's files mid-write or gone: the count as far as it got
        pass
    log = console.path()
    try:
        size = os.stat(log).st_size
    except OSError:
        size = 0
    return {"state": "running" if is_on() else "stopped", "version": __version__, "newer_on_disk": newer,
            "pid": os.getpid(), "port": port if port is not None else _BORN.get("port"),
            "since": _BORN.get("since"), "kept_by": kept_by(), "boot": starts_at_boot(),
            "behind": behind if isinstance(behind, int) and not isinstance(behind, bool) and behind >= 0 else None,
            "tasks": tasks, "level": console.level(), "log": {"path": console.where(log), "bytes": size},
            "subagents": {"paused": True, **paused} if (paused := routes.solo()) is not None else {"paused": False}}


class ConsoleFeed:
    """GET /api/console/stream's one follower of the operator's log per server, shared by its
    viewers: a Watcher on the log's directory while anyone listens (inotify; where there is none,
    watch.py's own looking), never a sleep loop of its own. A change there counts in `seq`, and
    each viewer then reads on from its own cursor (console.tail): the feed keeps no line. The
    status is built again when lines came (a line often says what changed it), at most every
    CONSOLE_STATUS_MIN_S, and every CONSOLE_STATUS_S without one; `status_seq` counts its changes.
    Through `cond`, never the Hub: the log is no part of the chat's state, and a line written
    must wake no chat stream (the Hub watches chat/, which is why the log is not there)."""

    def __init__(self):
        self.cond = threading.Condition()
        self.slots = threading.BoundedSemaphore(CONSOLE_STREAMS)
        self.viewers = 0
        self.driving = False   # a follower thread runs (at most one)
        self.closed = False
        self.seq = 0           # changes seen in the log's directory
        self.status: dict | None = None  # the newest, once the follower has built one
        self.status_seq = 0
        self.port: int | None = None     # the server's, for the status

    def join(self, port: int | None = None) -> None:
        with self.cond:
            self.viewers += 1
            self.port = port
            if not self.driving:
                self.driving = True
                self.status = None  # the last follower's, as old as its last viewer
                threading.Thread(target=self._drive, daemon=True, name="wb-console").start()

    def leave(self) -> None:
        with self.cond:
            self.viewers -= 1
            self.cond.notify_all()

    def close(self) -> None:
        """Ends the follower and every stream (a test's server going away)."""
        with self.cond:
            self.closed = True
            self.cond.notify_all()

    def _wanted(self) -> bool:
        """Under the lock: whether anyone listens; False ends the follower, at once (`driving`
        off), so the viewer who comes next starts the next one."""
        if not self.closed and self.viewers:
            return True
        self.driving = False
        self.cond.notify_all()  # whoever waits for it to have ended (a server going away)
        return False

    def _drive(self) -> None:
        said = False
        while True:
            try:
                return self._follow()
            except Exception as e:  # noqa: BLE001 - a follower that died would leave its viewers with pings alone
                with self.cond:
                    if not self._wanted():
                        return
                if not said:  # once a follower: one that fails every second is one line, not a log of them
                    said = True
                    console.say(SRC, "the console's follower failed: starting it again", why=console.err(e))
                time.sleep(1)

    def _follow(self) -> None:
        d = console.path().parent
        last, due, again = 0.0, 0.0, 0.0  # monotonic: the last status, the next, one more after a level change
        with Watcher(d) as w:
            while True:
                with self.cond:
                    if not self._wanted():
                        return
                    port = self.port
                if time.monotonic() >= due:
                    st = console_status(port)
                    last = time.monotonic()
                    due, again = min(x for x in (last + CONSOLE_STATUS_S, again) if x > last), 0.0
                    with self.cond:
                        if st != self.status:
                            self.status, self.status_seq = st, self.status_seq + 1
                            self.cond.notify_all()
                changed = []
                if not w.dirs and not w.polled and d.is_dir():  # no line before now: watched once it is made
                    w.add(d)
                    changed = [d]
                # a second at most: that is how soon a follower nobody listens to any more ends
                changed += w.wait(min(1.0, max(0.0, due - time.monotonic())))
                if changed:
                    with self.cond:
                        self.seq += 1
                        self.cond.notify_all()
                    due = min(due, max(last + CONSOLE_STATUS_MIN_S, time.monotonic()))
                    if any(Path(c).name == console.LEVEL for c in changed):
                        # the level is read again at most every console.LEVEL_SECS: once more after it
                        again = time.monotonic() + console.LEVEL_SECS + 0.2


class TopFeed:
    """GET /api/top's one `wb top --json` child per server, shared by every viewer: started with
    the first, killed TOP_LINGER_S after the last leaves; one that ends by itself is said
    (`down`) and tried again after TOP_RETRY_S, doubling to TOP_RETRY_MAX_S, as the pane's was.
    Its viewers wake on the child's lines, through `cond`, never through the Hub. `event` is the
    newest: ("top", the line verbatim) or ("down", why); `seq` counts them."""

    def __init__(self):
        self.cond = threading.Condition()
        self.slots = threading.BoundedSemaphore(TOP_STREAMS)
        self.viewers = 0
        self.left_at = 0.0     # monotonic: when the last viewer left
        self.driving = False   # a driver thread runs (at most one)
        self.closed = False
        self.seq = 0
        self.event: tuple[str, str] | None = None
        self.backoff = 0.0
        self.retry_at = 0.0    # monotonic: no child before then
        self.pid: int | None = None  # the child's, while one runs

    def join(self) -> None:
        with self.cond:
            self.viewers += 1
            if not self.driving:
                self.driving = True
                threading.Thread(target=self._drive, daemon=True, name="wb-top").start()

    def leave(self) -> None:
        with self.cond:
            self.viewers -= 1
            if not self.viewers:
                self.left_at = time.monotonic()
            self.cond.notify_all()

    def close(self) -> None:
        """Ends the driver and its child (a test's server going away)."""
        with self.cond:
            self.closed = True
            self.cond.notify_all()

    def down(self) -> dict:
        """The `down` event's data: why the child ended, and the seconds until it is tried again."""
        with self.cond:
            why = self.event[1] if self.event and self.event[0] == "down" else ""
            return {"why": why, "retry": max(0, round(self.retry_at - time.monotonic()))}

    def _wanted(self) -> bool:
        """Under the lock: whether a child should run; False ends the driver, at once (`driving`
        off), so a viewer who comes next starts the next one."""
        if not self.closed and (self.viewers or time.monotonic() - self.left_at < TOP_LINGER_S):
            return True
        self.driving = False
        return False

    def _drive(self) -> None:
        while True:
            with self.cond:
                if not self._wanted():
                    return
                if (wait := self.retry_at - time.monotonic()) > 0:
                    self.cond.wait(min(wait, 1.0))
                    continue
            if not self._child():
                return

    def _publish(self, kind: str, data: str) -> None:
        with self.cond:
            self.event = (kind, data)
            self.seq += 1
            if kind == "top":
                self.backoff = 0.0
            else:
                self.backoff = min(self.backoff * 2 if self.backoff else TOP_RETRY_S, TOP_RETRY_MAX_S)
                self.retry_at = time.monotonic() + self.backoff
            self.cond.notify_all()

    def _child(self) -> bool:
        """One child, until it ends (True: tried again later) or nobody wants it (False: the
        driver is over, the child killed)."""
        from . import settings as admin
        began = _clock()
        try:
            proc = subprocess.Popen([sys.executable, "-X", "utf8", str(admin.WB), "top", "--json"],
                                    env=admin.child_env(), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as e:
            console.say(SRC, "wb top --json: didn't start", why=console.err(e))
            self._publish("down", f"wb couldn't run: {e}")
            return True
        self.pid = proc.pid
        out, err = proc.stdout.fileno(), proc.stderr.fileno()
        open_fds, buf, tail, unwanted = [out, err], b"", b"", False
        try:
            while out in open_fds:
                with self.cond:
                    if not self._wanted():
                        unwanted = True
                        return False
                ready, _, _ = select.select(open_fds, [], [], 1.0)
                for fd in ready:
                    chunk = os.read(fd, 1 << 16)
                    if not chunk:
                        open_fds.remove(fd)
                    elif fd == err:
                        tail = (tail + chunk)[-2000:]  # why it ended, should it
                    else:
                        *lines, buf = (buf + chunk).split(b"\n")
                        buf = buf if len(buf) <= TOP_LINE_MAX else b""
                        for line in lines:
                            text = line.decode("utf-8", "replace").strip()
                            try:
                                ok = isinstance(json.loads(text), dict)
                            except ValueError:
                                ok = False
                            if ok:
                                self._publish("top", text)
        finally:
            self.pid = None
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(5)
                except subprocess.TimeoutExpired:
                    proc.kill()
            proc.wait()
            proc.stdout.close()
            proc.stderr.close()
            if unwanted:  # stopped here, its last viewer gone: the child at its choke point
                console.detail(SRC, "wb top --json", exit=proc.returncode, ms=int((_clock() - began) * 1000),
                               ended="its last viewer left")
        said = next((ln.strip() for ln in reversed(tail.decode("utf-8", "replace").splitlines()) if ln.strip()), "")
        # one that ended by itself is tried again (the backoff): said, as its viewers alone were told
        console.say(SRC, "wb top --json: ended by itself", exit=proc.returncode,
                    ms=int((_clock() - began) * 1000), why=console.foreign(said))
        self._publish("down", said[:300] or f"wb top ended (exit {proc.returncode})")
        return True


class Handler(BaseHTTPRequestHandler):
    server_version = "wb-chat"
    timeout = TIMEOUT  # an idle or half-open connection holds a thread no longer than this
    hosts: set[str] | None = set()  # None: any Host (the user's `hosts: ["*"]`)
    hosts_seen: tuple | None = None  # chat.json's stat when `hosts` was read (config_stamp)
    secret = ""
    hub: "Hub"
    streams: threading.BoundedSemaphore
    waits: threading.BoundedSemaphore
    sends: RateLimit  # an agent token's sends (#1042)
    top: TopFeed  # GET /api/top's one child (#1280)
    agent: str | None = None  # the agent calling, by its token; None for the user's own
    delegate: str | None = None  # the delegate calling (a `wbu-` token, #1724): the user, via <name>
    agent_token = ""  # that token, so a held wait or stream ends once it is revoked (_revoked)
    new_session = ""  # a session cookie this answer sets (_authed: the page's first request with the token)
    capture: list | None = None  # an A2A call's inner route: its answers kept here, not written (_a2a)
    # this request's `profiles=1` (2026-12-07): set by do_GET for each request (one handler serves a
    # kept-alive connection's every request), False for every POST, which takes no flag (C3)
    knows_profiles: bool = False
    a2a_mid: str | None = None  # an A2A send's messageId, kept on its row (a2a_task's ROLE_USER message)
    logfeed: ConsoleFeed  # GET /api/console/stream's follower of the log (2026-12-06)
    quiet: Quiet | None = None  # the refusals said lately (_refusal): one line each REFUSED_EVERY
    who: str | None = None  # who calls, as _authed said it: "user", "agent <name>", "user via <name>"
    began = 0.0  # _clock: when this request's line was read (parse_request)
    logged = True  # whether this request has its line in the log (_log_request): one each

    def log_message(self, *args):  # the journal needn't hold every poll
        # and stays silent (the design of 2026-12-06): http.server's own line is the request line
        # whole, its query with it (the installed app's key, an older one's token). The operator's
        # log gets each request from _log_request, at verbose, by its route
        pass

    def parse_request(self):
        """http.server's, with this request's clock started and its caller forgotten: a
        keep-alive connection's next request is another's line (_log_request)."""
        self.began, self.who, self.logged = _clock(), None, False
        _HANDLING.handler = self
        return super().parse_request()

    def _route(self) -> str:
        """This request's route, as a log line may name it: the ROUTES entry it matched (never
        the id after one that takes an id; any method's, so a method the route has none of still
        names it), a page file the server has, else the one word `other`. Never the path as the
        client wrote it: any process on this machine, and any page open in the user's browser,
        can ask for a path of its choosing with no token, and that text went into a log the
        orchestrator reads (the review of 2026-12-06). Never its query: the installed app's key
        rides in one, and an older app's token."""
        path = (getattr(self, "path", None) or "").split("?")[0].split("#")[0]
        if path.startswith(API_V1):
            path = "/api/" + path[len(API_V1):]
        hit = next((r for m in (getattr(self, "command", None), *ROUTES) for r in ROUTES.get(m or "", ())
                    if _covers(r, path)), None)
        if hit:
            return hit
        if path in ("/", A2A_CARD):
            return path
        name = path[1:]
        try:  # a file do_GET serves by this name: one of the server's own, never a name made up
            if re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name) and Path(name).suffix in TYPES and (STATIC / name).is_file():
                return path
        except OSError:
            pass
        return "other"

    def _method(self) -> str:
        """The request's method for a log line: one of http's own, else `?` (it is the client's text)."""
        m = getattr(self, "command", None)
        return m if m in ("GET", "POST", "PUT", "HEAD", "OPTIONS", "DELETE", "PATCH") else "?"

    def _log_request(self, code: int) -> None:
        """This request in the operator's log, at verbose only: `<method> <route> status=<code>
        ms=<since its line was read> who=<user | agent <name> | user via <name>>`. The one place
        every answered request passes (_send, and the three that write their own headers:
        send_error, a file's download, a stream's open). At normal it costs a lookup."""
        if self.logged or not console.verbose():
            return
        self.logged = True
        console.detail(SRC, f"{self._method()} {self._route()}", status=code,
                       ms=int((_clock() - self.began) * 1000), who=self.who)

    def _refusal(self, status: int, code: str) -> None:
        """A refusal an operator must see, at normal: a token refused (401), a caller kept out
        (403), one over its rate (429), no room left or a failure of the server's own (5xx). By
        its code, the route and who asked, a token by its NAME; never the error's text, which
        quotes the request, nor a word of the client's own but a host name's (_said, _origin_said).
        Each at most once in REFUSED_EVERY (Quiet), then with how many were left out: for a named
        caller once for each route, for one with no name once for the code, whatever it asked for.
        A token being guessed was invisible, and a client in a loop must not be the log."""
        if status not in (401, 403, 429) and status < 500:
            return
        code = code if re.fullmatch(r"[a-z0-9_]{1,40}", code) else "error"  # wb's own word, or none of it
        route, more = self._route(), 0
        # a caller with a name (a token's, the user) is limited for each route it is refused on; one
        # with none (no token, a bad one, a web page elsewhere) by the code alone: whatever it
        # asks for, it is one line a minute, and what that line names is what it asked first
        key = (code, self.who, route) if self.who else (code,)
        if self.quiet is not None and (more := self.quiet.due(key)) is None:
            return
        extra = {}
        if code == "unknown_host":
            # the name to add to chat.json, when it is a name: the header is the client's own text
            extra["host"] = _said(self._host(), HOST_SAID)
        elif code == "foreign_origin":
            if origin := (self.headers.get("Origin") or "").strip():
                extra["origin"] = _origin_said(origin)
            else:  # the browser's own word for where the page is, one of four
                site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
                extra["site"] = site if site in SITES_SAID else "?"
        console.say(SRC, f"{'refused' if status < 500 or status == 503 else 'failed'}: {code}", status=status,
                    method=self._method(), route=route, who=self.who, more=more or None, **extra)

    def _security_headers(self, cache: str = "no-store") -> None:
        self.send_header(MARK, identity(self.secret))
        if self.new_session:  # once: a keep-alive connection's next answer sets none
            self.send_header("Set-Cookie", f"{session_cookie(self.secret)}={self.new_session}; Path=/; HttpOnly; "
                                           f"SameSite=Strict; Max-Age={SESSION_DAYS * 86400}")
            self.send_header(SESSION_HEADER, session_proof(self.secret, self.new_session))  # #1764
            self.new_session = ""
            console.detail(SRC, "a page's session was set")  # that one was, never its value
        self.send_header("Cache-Control", cache)
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' blob:; "
                         "media-src blob:; "
                         "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")

    def _send(self, code: int, body: bytes, ctype: str, headers: dict | None = None) -> None:
        if self.capture is not None:  # the route an A2A method maps to answered: _a2a reads it
            self.capture.append((code, body))
            return
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self._security_headers()
        self.end_headers()
        try:
            self.wfile.write(body)
        finally:  # a client that hung up mid-answer was answered all the same
            self._log_request(code)

    def _json(self, code: int, obj) -> None:
        if code >= 400 and isinstance(obj, dict) and "error" in obj:  # every error: {error, code} (#1138)
            obj = {"error": obj["error"], "code": obj.get("code") or ERROR_CODES.get(code, "error"),
                   **{k: v for k, v in obj.items() if k not in ("error", "code")}}
            self._refusal(code, str(obj["code"]))
        self._send(code, json.dumps(obj).encode(), "application/json")

    def send_error(self, code, message=None, explain=None):
        """http.server's own refusals (an unsupported method, a malformed request line, headers
        too long) as JSON in the one error shape: they were an HTML page (#1138)."""
        if code < 400:
            return super().send_error(code, message, explain)
        self.close_connection = True
        said = (message or self.responses.get(code, ("error",))[0])[:200]
        body = json.dumps({"error": said, "code": ERROR_CODES.get(code, "error")}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self._security_headers()
        self.end_headers()
        try:
            if self.command != "HEAD":  # a HEAD's answer has no body (as http.server's own)
                self.wfile.write(body)
        finally:  # http.server's own refusal (a method it has none of, a request line too long)
            self._log_request(code)

    def _versioned(self) -> None:
        """/api/v1/<x> is /api/<x>: rewritten before anything reads the path, so every check
        (the token's, AGENT_MAY's, ROUTES') sees the one name (#1138)."""
        if self.path.startswith(API_V1):
            self.path = "/api/" + self.path[len(API_V1):]

    def _host(self) -> str:
        """The Host header's name, lowercased, without its port or a v6 address's brackets."""
        host = (self.headers.get("Host") or "").strip().lower()
        if host.startswith("["):  # [v6] or [v6]:port
            host = host[1:host.find("]")] if "]" in host else host
        elif host.count(":") == 1:
            host = host.rsplit(":", 1)[0]
        return host

    def _desk(self) -> bool:
        """Whether the page was opened as this machine's own, by a loopback Host (the modeline's
        localhost link) on a request no proxy forwarded. Never by the peer: a tunnel proxies a
        phone from 127.0.0.1, and passes its own name as the Host (#1374)."""
        host = self._host()
        return (host in ("localhost", "::1") or host.startswith("127.")) and not self._forwarded()

    def _hosts_now(self) -> set[str] | None:
        """chat.json's `hosts` as it stands, read again whenever the file changed: a tunnel's name
        added while the server ran was 403 until a restart nothing named, and from #1616 (no
        product's name looked up) chat.json is every tunnel's way in (2026-11-27). A broken file
        keeps the last good list, as upload_limits keeps serving (#534)."""
        cls, stamp = type(self), config_stamp()
        if stamp != cls.hosts_seen:
            cls.hosts_seen = stamp
            try:
                if stamp is not None:
                    json.loads(config_path().read_text(encoding="utf-8"))  # half-written: keep
                was, cls.hosts = cls.hosts, plan()["hosts"]
                if was != cls.hosts:  # once a change of the file, never once a request
                    console.say(SRC, "chat.json changed: the host names it answers to were read again",
                                hosts="any" if cls.hosts is None else len(cls.hosts))
            except (OSError, ValueError, ConfigError) as e:
                # kept without a word, a name just added was 403 with nothing saying why (2026-12-06)
                console.say(SRC, "chat.json can't be read: the last host names it could read are kept",
                            file=console.where(config_path()), why=console.err(e))
        return cls.hosts

    def _allowed(self) -> bool:
        host = self._host()
        hosts = self._hosts_now()
        if hosts is not None and host not in hosts:
            self._json(403, {"error": f"unknown host {host[:100]}: add it to chat.json's hosts",
                             "code": "unknown_host"})
            return False
        return True

    def _proxied_host(self) -> tuple[str | None, str | None]:
        """(the Host a proxy says it received, its scheme): X-Forwarded-Host and -Proto, else the
        first `Forwarded` element's host= and proto=; (None, None) when no proxy said. A page can't
        send either header (not CORS-safelisted: a preflight, which nothing answers), so only the
        proxy in front of the chat names them."""
        def first(name: str) -> str | None:
            v = (self.headers.get(name) or "").split(",")[0].strip().lower()
            return v or None
        host, proto = first("X-Forwarded-Host"), first("X-Forwarded-Proto")
        if host is None:
            for part in (self.headers.get("Forwarded") or "").split(",")[0].split(";"):
                key, _, val = part.partition("=")
                key, val = key.strip().lower(), val.strip().strip('"').lower()
                if key == "host" and val:
                    host = val
                elif key == "proto" and val and proto is None:
                    proto = val
        return host, proto

    def _own_origin(self, origin: str) -> bool:
        """Whether ``origin`` (an Origin header's scheme://host[:port]) is the page's own, by name
        and port: the request's own Host (so a port forward, a tunnel's name and `hosts: ["*"]`
        keep working); the Host a proxy says it received (X-Forwarded-Host or `Forwarded`, at
        X-Forwarded-Proto's scheme when it says one); a loopback address or `localhost` at this
        server's port; or a name in chat.json's `hosts` at its scheme's default port, when a proxy
        rewrote the Host and named none (#1724, 2026-12-03). Never another port of a name: SameSite
        ignores ports, so a dev server on another localhost port, or another app on a `hosts` name's
        port 3000, is "same-site" (the review of 2026-12-03 reached /api/send from the second);
        and loopback is an address, never a name starting `127.` (`127.evil.com` passed it)."""
        try:
            u = urlsplit(origin)
            port = u.port or DEFAULT_PORT.get(u.scheme, 0)
        except ValueError:  # a port that isn't one
            return False
        if u.scheme not in DEFAULT_PORT or not u.hostname or u.path or u.query or u.fragment \
                or u.username is not None:
            return False
        me = (u.hostname.lower(), port)
        host = authority(self.headers.get("Host") or "", u.scheme)
        if me == host:
            return True
        fwd, proto = self._proxied_host()
        if fwd is not None and proto in (None, u.scheme) and me == authority(fwd, u.scheme):
            return True
        if is_loopback(me[0]):
            return port == self.server.server_address[1]
        hosts = self._hosts_now()
        if hosts is None or me[0] not in hosts or fwd is not None or (host and host[0] == me[0]):
            return False  # a proxy named another Host, or the Host is this name at another port
        return port == DEFAULT_PORT[u.scheme]

    def _foreign(self) -> bool:
        """Refuse (403 `foreign_origin`) a request a web page elsewhere made: more than one Origin,
        Sec-Fetch-Site `cross-site`, an Origin not the page's own (_own_origin), or `same-site`
        without the page's own Origin (another localhost port). Sec-Fetch-Site `same-origin` is
        the browser's word that the page is the chat's own, whatever a proxy did to the Host, and
        no page can send a Sec- header: a tunnel that rewrites the Host under `hosts: ["*"]`, or a
        local https proxy on another port, was refused every write (the review of 2026-12-03).
        The owner's requirement (#1724, 2026-12-03): a page in the user's browser can never act
        on Workbench. A header bearer token already kept it out; this holds for the page's
        session cookie too (#1707). A script, curl, the MCP server and ask_workbench.py send
        neither header and pass, by their token."""
        origins = self.headers.get_all("Origin") or []
        origin = origins[0].strip() if origins else ""
        site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if len(origins) > 1 or site == "cross-site":
            own = False
        elif site == "same-origin":
            own = True
        else:
            own = not origins or self._own_origin(origin)
            if site == "same-site" and not origins:
                own = False
        if not own:
            self._json(403, {"error": f"refused: a request from a web page that isn't this chat's own"
                                      f" ({(origin or site)[:100]})", "code": "foreign_origin"})
            return True
        return False

    def _peer(self) -> str:
        """The address the request came from, lowercased, without a v4-mapped prefix or a zone."""
        try:
            return str(self.client_address[0]).lower().removeprefix("::ffff:").split("%")[0]
        except (AttributeError, IndexError, TypeError):
            return ""

    def _forwarded(self) -> bool:
        """Whether a proxy says it forwarded this request (any of FORWARDED's headers)."""
        return any(self.headers.get(h) is not None for h in FORWARDED)

    def _from_this_machine(self) -> bool:
        """Whether the request came from this machine: a loopback peer, with no proxy's forwarding
        header. The chat listens on 127.0.0.1 only, so behind a tunnel or proxy every peer is 127.0.0.1, another device's too: the headers those
        add tell it apart (#1616, 2026-11-27). An `ssh -L` adds none, so a forward over ssh still
        looks local: that one is the user's own login."""
        peer = self._peer()
        return (peer == "::1" or peer.startswith("127.")) and not self._forwarded()

    def _browser(self) -> bool:
        """Whether a browser sent the request: it names Sec-Fetch-Site (every current one does, to
        a trustworthy origin) or an Origin, or the page's SESSION_HEADER (its proof, or SESSION_ASK
        beside its token). Over plain http to the user's own proxy name (chat.json `hosts`) a
        browser sends neither on a GET, so only a POST set the session, and a page reloaded before
        one asked for the link (#1707's second review, 2026-12-04). A script, curl and the agents'
        clients send none of them."""
        return bool(self.headers.get("Sec-Fetch-Site") or self.headers.get("Origin")
                    or self.headers.get(SESSION_HEADER))

    def _authed(self) -> str | None:
        """Who calls: "user" for the user's token, or with none for the page's session cookie and
        its proof (#1707, #1764); "agent <name>" for an agent's (and ``agent`` set, #1042); else None, answered 401.
        The user's token from a browser without a live session and its proof is answered with one
        (a live cookie's own, else new); a session in use older than SESSION_RENEW, renewed (#1707:
        the page keeps no token)."""
        auth = self.headers.get("Authorization") or ""
        got = auth[len("Bearer "):].strip() if auth.startswith("Bearer ") else ""
        self.agent, self.delegate, self.new_session = None, None, ""
        cookie = cookie_of(self.headers.get("Cookie"), session_cookie(self.secret)) if self.secret else ""
        proof = (self.headers.get(SESSION_HEADER) or "").strip()
        if self.secret and got and hmac.compare_digest(got.encode(), self.secret.encode()):
            if self._browser() and not session_pair(self.secret, cookie, proof):
                # the page drops its token once it has the proof; a cookie still live is set again
                # with its own nonce, so the proof is the one this browser's other tabs hold (a new
                # one overwrote the cookie under them: a page whose storage throws, 2026-12-04)
                live = session_valid(self.secret, cookie)
                self.new_session = session_value(self.secret, nonce=_session_parts(cookie)[1] if live else "")
            return "user"
        if self.secret and got and self._browser() and install_valid(self.secret, got):
            # the installed app's start_url (#1707's review): it opens the app's session, a browser's
            # only; a live session and its proof sent beside it keep theirs
            if not session_pair(self.secret, cookie, proof):
                live = session_valid(self.secret, cookie)
                self.new_session = session_value(self.secret, nonce=_session_parts(cookie)[1] if live else "")
            return "user"
        if not auth and session_pair(self.secret, cookie, proof):
            if session_age(cookie) > SESSION_RENEW:
                self.new_session = session_value(self.secret, nonce=_session_parts(cookie)[1])
            return "user"  # the page's session, never its cookie alone (#1764): a bearer sent decides alone
        if got and (name := delegate_for(got)):
            # the user's authority, where the user's own token works (a tunnel of theirs too: the
            # Decision on #1724), named on every row it writes; never the tokens' own routes
            self.delegate, self.agent_token = name, got
            note_used(name)
            return f"user via {name}"
        if got and (name := agent_for(got)):
            if not self._from_this_machine():
                # agents are this machine's own (owner, 2026-11-23): an agent token sent from
                # another device, through a tunnel or proxy to localhost (#1616), is refused; the
                # user's own token is unaffected
                self.who = f"agent {name}"  # the refusal's line names whose token came from elsewhere
                self._json(403, {"error": "agent tokens work only from this machine, at the address"
                                          " `wb server url` prints", "code": "not_local"})
                return None
            self.agent, self.agent_token = name, got
            note_used(name)
            return f"agent {name}"
        if got and token_revoked(got):
            self._json(401, REVOKED)
            return None
        self._json(401, {"error": "bad or missing token: open the link from `wb server url`"})
        return None

    def _revoked(self) -> bool:
        """Whether the agent's token was revoked (or replaced) since this request began: a stream
        open and a wait held went on reading Claude's replies to it after `wb server token revoke`,
        which no request wakes (the #1042 review). Checked at every wake, before anything is sent."""
        return (self.agent is not None and agent_for(self.agent_token) != self.agent
                or self.delegate is not None and delegate_for(self.agent_token) != self.delegate)

    def _caller(self, lst: dict | None = None) -> dict:
        """Who calls, as /api/health says it (#1724): {tier: "user"|"agent", name?, driver_pids?}
        (`name`: a delegate's or an agent's token; none: the user's own token or the page).
        `driver_pids`: to a user-tier caller on this machine, the listening driver's processes
        (driver_pids), so its client refuses to run inside that driver (the self-loop)."""
        if self.agent:
            return {"tier": "agent", "name": self.agent}
        pids = driver_pids(lst) if self._from_this_machine() else []
        return {"tier": "user", **({"name": self.delegate} if self.delegate else {}),
                **({"driver_pids": pids} if pids else {})}

    def _snap(self, version: int | None = None) -> dict:
        """The state for whoever calls: the whole of it for the user and a delegate (its cards
        too: it answers them as the user, #1724), an agent's own view (#1042). A stream's, at hub
        ``version``, takes the listener's driver worked out once that wake (_listening)."""
        drv = self._listening(version) if version is not None else None
        if self.agent:
            return agent_snapshot(self.agent, drv)
        return snapshot(drv, self.delegate, self.knows_profiles)

    def _listening(self, version: int) -> dict | None:
        """listening_driver of the listener at hub ``version`` (None with no listener), worked out
        once a wake for every stream, as _stream_driver's: it reads no caller (the driver's
        twenty-first review, 2026-12-06: each stream's snapshot ran interrupt_target and driver_view
        again on every wake once driver.json had held a row)."""
        hub = self.hub
        with hub.cond:
            if version in hub.listening:
                return hub.listening[version]
        lst = listener()
        got = listening_driver(lst) if lst else None
        with hub.cond:
            hub.listening = {v: x for v, x in hub.listening.items() if v >= version}  # an older wake's: never read again
            hub.listening[version] = got
        return got

    def _gate(self, method: str, path: str) -> bool:
        """Every /api/ request and every PUT and POST, before its path's own handler: a web page
        not the chat's own (403 `foreign_origin`, _foreign), the token or the page's session
        (401), then for an agent's what only the user answers (user_only, 403) and the allow-list
        (AGENT_MAY, else 403). True when the request may go on."""
        # every method, not only the writes: a GET here changes state too (a wait retires an
        # expired message, a stream evicts the oldest when full, /api/top starts wb top) and
        # reads the user's thread; the page's own fetches are same-origin (#1724, 2026-12-03)
        if self._foreign():
            return False
        self.who = self._authed()  # for the log: the caller's kind, a token by its name
        if not self.who:
            return False
        if (self.agent or self.delegate) and owner_only(method, path):  # the tokens: the user's own (#1724)
            self._json(403, {"error": "only the user makes, lists or revokes tokens: the web app's Connect page, "
                                      "or `wb server token` in their own terminal", "code": "agent_forbidden"})
            return False
        if self.agent and user_only(method, path):  # apart from AGENT_MAY: never an agent's (#1707)
            self._json(403, {"error": "agent tokens can't answer for the user: " + (
                "a new conversation is the user's own click (#1713)" if path == "/api/thread/new" else
                "a prompt, a form, a consent or a Settings change is the user's own"), "code": "agent_forbidden"})
            return False
        if self.agent and not agent_may(method, path):
            self._json(403, {"error": agent_refusal(path), "code": "agent_forbidden"})
            return False
        return True

    def _wait(self) -> None:
        """GET /api/wait?after=<message id>&timeout=<s>&until=done|reply (#1042): Claude's replies
        to the caller after that message, held until there is one, the turn is done (`until=done`,
        the default), nobody listens, or the timeout. {replies, done, listener}."""
        q = parse_qs(urlsplit(self.path).query)
        after, until = (q.get("after") or [""])[0], (q.get("until") or ["done"])[0]
        try:
            timeout = float((q.get("timeout") or [WAIT_DEFAULT])[0])
        except ValueError:
            timeout = -1.0
        if not 0 < len(after) <= 64 or not 0 <= timeout <= WAIT_MAX or until not in ("done", "reply"):
            return self._json(400, {"error": f"wait is ?after=<message id>&timeout=<0 to {WAIT_MAX}>"
                                             "&until=done|reply"})
        if not self.waits.acquire(blocking=False):
            return self._json(503, {"error": "too many waits open: try again in a moment"})
        hub, caller = self.hub, self.agent or "user"
        deadline = time.monotonic() + timeout
        paused = None  # waiting_on_user at the first look: turning true returns, once
        try:
            while True:
                with hub.cond:
                    seen = hub.version  # before the look: a change after it wakes the wait
                if self._revoked():
                    return self._json(401, REVOKED)
                got = wait_state(after, caller, self.delegate, self.knows_profiles)
                if got is None:
                    return self._json(404, {"error": "no such message"})
                if got.get("expired"):
                    return self._json(410, {"error": "that message expired unread: it was never passed "
                                                     "to the driver, so send it again"})
                lst, left, held = listener(), deadline - time.monotonic(), waiting_on_user()
                paused = held if paused is None else paused
                if got["replies"] or (got["done"] and until == "done") or lst is None or left <= 0 \
                        or (held and not paused):
                    return self._json(200, {**got, "listener": listener_view(lst), "waiting_on_user": held,
                                            **_wait_thread_state(after)})
                looked = time.monotonic()
                while hub.version == seen and time.monotonic() - looked < PING_EVERY \
                        and (left := deadline - time.monotonic()) > 0:
                    if self._gone():  # a client that hung up holds no slot to its timeout (#1042 review)
                        return
                    with hub.cond:
                        hub.cond.wait_for(lambda: hub.version != seen, timeout=min(left, WAIT_LOOK))
        finally:
            self.waits.release()

    def _task(self) -> None:
        """GET /api/task?name=<t>&part=summary|diff|log (#1201): `diff` takes `full=1` (and
        `path=<one of its files>`), `log` takes `n`. Only an open task, as the strip lists it."""
        q = parse_qs(urlsplit(self.path).query)
        one = lambda k: (q.get(k) or [""])[0]  # noqa: E731
        part, n = one("part") or "summary", one("n")
        if part not in TASK_PARTS or (n and not 0 < query_n(n) <= TASK_LOG_MAX):
            return self._json(400, {"error": f"task is ?name=<task>&part=summary|diff|log"
                                             f"&full=1&path=<file>&n=<1 to {TASK_LOG_MAX}>"})
        if (t := open_task(one("name"))) is None:
            return self._json(404, {"error": "no such open task"})
        if part == "summary":
            got = task_summary(t)
        elif part == "diff":
            got = task_diff(t, full=one("full") == "1", path=q["path"][0] if q.get("path") else None)
            if got is None:
                return self._json(404, {"error": "no such file in the diff"})
        else:
            got = task_log(t, int(n) if n else TASK_LOG_ROWS)
        self._json(200, {"task": t.name, "part": part, **got, "now": store.now()})

    def _gone(self) -> bool:
        """Whether the client hung up: its side readable with nothing to read."""
        try:
            ready, _, _ = select.select([self.connection], [], [], 0)
            return bool(ready) and not self.connection.recv(1, socket.MSG_PEEK)
        except (OSError, ValueError):
            return True

    def do_GET(self):
        # `profiles=1` (C3, 2026-12-07): the client knows sandboxed conversations, so thread/new,
        # state, thread/state, wait and the stream may show it one; read once, before any route
        self.knows_profiles = parse_qs(urlsplit(self.path).query).get("profiles") == ["1"]
        if not self._allowed():
            return
        self._versioned()
        path = self.path.split("?")[0]
        if path == A2A_CARD:  # the A2A Agent Card (#1724): no token, nothing of the user's, as the page's files
            fwd, proto = self._proxied_host()
            host = fwd or (self.headers.get("Host") or "").strip() or f"localhost:{self.server.server_address[1]}"
            return self._json(200, a2a_card(f"{proto if proto in DEFAULT_PORT else 'http'}://{host}"))
        if path.startswith("/api/") and not self._gate("GET", path):  # the token; agents' allow-list
            return
        if path.startswith("/api/") and not routed("GET", path):  # off ROUTES: none (#1138)
            return self._json(404, {"error": "not found"})
        if path == "/manifest.webmanifest":  # with an install key, it opens the installed app keyed
            k = (parse_qs(urlsplit(self.path).query).get("k") or [""])[0]
            m = json.loads((STATIC / "manifest.webmanifest").read_text())
            if install_valid(self.secret, k):  # never the token (#1707's review): the page holds none
                m["start_url"] = f"/?install={k}"
            bg = THEMES[theme()]["bg"]  # the installed app's bars and splash in the theme (#1719)
            m["theme_color"] = m["background_color"] = bg
            return self._send(200, json.dumps(m).encode(), TYPES[".webmanifest"])
        if path == "/api/shot":  # one side of wb shot's pair (#99), behind the token like the rest
            q = parse_qs(urlsplit(self.path).query)
            n = (q.get("n") or [""])[0]
            body = shot_png((q.get("task") or [""])[0], query_n(n),
                            (q.get("side") or [""])[0])
            if body is None:  # 410: dropped with its archived task, the message still names it (#821)
                pair = shots((q.get("task") or [""])[0], query_n(n))
                side = (pair or {}).get((q.get("side") or [""])[0])
                gone = isinstance(side, dict) and side.get("pruned")
                return self._json(410 if gone else 404, {"error": "expired" if gone else "no such screenshot"})
            return self._send(200, body, "image/png")
        if path == "/api/audio":  # one take of Claude's shortlist (#397), behind the token too
            q = parse_qs(urlsplit(self.path).query)
            n = (q.get("n") or [""])[0]
            got = audio_take((q.get("batch") or [""])[0], query_n(n))
            return self._json(404, {"error": "no such take"}) if got is None else self._send(200, *got)
        if path == "/api/image":  # one image of Claude's shortlist (images on the phone), the same way
            q = parse_qs(urlsplit(self.path).query)
            n = (q.get("n") or [""])[0]
            got = image_take((q.get("batch") or [""])[0], query_n(n))
            return self._json(404, {"error": "no such image"}) if got is None else self._send(200, *got)
        if path == "/api/task":  # the task sheet: one open task's summary, diff or log (#1201)
            return self._task()
        if path.startswith(("/api/upload/", "/api/file/")):  # an attachment (#623)
            return self._get_upload(path)
        if path == "/api/state":
            return self._json(200, self._snap())
        if path == "/api/health":  # an agent's first call: is anyone listening (#1042)
            # and which driver listens (#1366): only while one does, as before 2.2 it was the whole answer
            lst = listener()
            return self._json(200, {"api": API_VERSION, "listening": lst is not None,
                                    **({"driver": listening_driver(lst)} if lst else {}),
                                    "caller": self._caller(lst)})
        if path == "/api/wait":  # send, then wait for the answer (#1042)
            return self._wait()
        if path == "/api/thread/state":  # a conversation's state, what an agent relays (#1748)
            tid = (parse_qs(urlsplit(self.path).query).get("thread") or [""])[0]
            got = thread_state_for(tid, self.agent, self.delegate, self.knows_profiles)
            # 404 `no_thread`, as the routes that name a conversation say it (the commander's question, 2026-12-05)
            return self._json(200, got) if got else self._json(404, {"error": f"no conversation {tid[:80]}", "code": "no_thread"})
        if path == "/api/latest":  # the service worker's, at a push (#755)
            return self._json(200, latest(self.agent, self.delegate))
        if path == "/api/stream":
            return self._stream()
        if path == "/api/driver":  # the model and effort a conversation's next turn runs on (2026-12-05)
            return self._driver_get()
        if path in ("/api/usage", "/api/activity", "/api/mode"):  # a conversation's controls (2026-12-05)
            return self._control_get(path)
        if path == "/api/settings":  # the web app's Settings view: settings.py's rows (#1280)
            from . import settings as admin
            group = (parse_qs(urlsplit(self.path).query).get("group") or [""])[0]
            if group == "studio":  # the Studio view's rows alone: small files read in-process, no wb child
                return self._json(200, {"rows": admin.annotate(admin.studio_rows()), "changes": admin.changes(),
                                        "ts": store.now()})
            if group:
                return self._json(400, {"error": "group is studio, or none for every row"})
            # read afresh: the cache knows only this server's writes, so a change made at the
            # terminal within ROWS_CACHE_S was drawn as it had been (#1392, 2026-11-25)
            return self._json(200, {"rows": admin.rows(fresh=True), "changes": admin.changes(), "ts": store.now()})
        if path == "/api/stats":  # the Stats view: wb stats --json in-process, and the names' reads
            from . import settings as admin, stats
            return self._json(200, {"feed": stats.feed(), **admin.reads()})
        if path == "/api/top":  # the Stats view's live part: wb top --json's ticks (TopFeed)
            return self._top()
        if path == "/api/console":  # Settings' Console (2026-12-06): the status and the log's newest lines
            return self._console()
        if path == "/api/console/stream":  # and the log as it is written (ConsoleFeed)
            return self._console_stream()
        if path == "/api/thread/new":  # what New chat offers (#1713): the projects, the drivers
            return self._json(200, new_chat_options())
        if path == "/api/connect":  # the Connect page (#1724): the ways in, from ROUTES and the MCP tools
            return self._json(200, connect_data(self.server.server_address[1]))
        if path == "/api/install":  # the installed app's key, for the manifest's link (#1707's review)
            return self._json(200, {"key": install_key(self.secret)})
        name = "index.html" if path in ("/", "/index.html") else path.lstrip("/")
        f = STATIC / name
        if "/" in name or f.suffix not in TYPES or not f.is_file():
            return self._json(404, {"error": "not found"})
        body = f.read_bytes()
        if name == "index.html":  # in the user's theme and language, for the first paint (#1719; i18n)
            body = built(localized(themed(body), pick_lang(self.headers.get("Accept-Language"))))
        self._send(200, body, TYPES[f.suffix])

    def _stream(self):
        """Server-sent events: the whole state on connect (`state`), then only what changed
        (`patch`, chat.patch: #755), a ping between. A reconnect starts with the whole state
        again, so it is a resync."""
        hub = self.hub
        if not self.streams.acquire(blocking=False):
            if self.agent:  # an agent's stream never pushes a page out (#1042 review)
                return self._json(503, {"error": "too many open streams"})
            # Full: the oldest stream gives way, since a stream the phone dropped without a word
            # (asleep, a new network) lingers while a live page can't get in; once the cap filled
            # with those, the page said "Reconnecting" until a hard refresh (2026-11-18)
            with hub.cond:
                if hub.open:
                    hub.open[0].evicted = True
                hub.version += 1
                hub.cond.notify_all()
            if self.quiet is None or (more := self.quiet.due(("evicted",))) is not None:
                console.say(SRC, "streams full: the oldest gave way to a new one", limit=MAX_STREAMS,
                            more=(more or None) if self.quiet is not None else None)
            if not self.streams.acquire(timeout=5):
                return self._json(503, {"error": "too many open streams"})
        self.evicted = False
        with hub.cond:
            hub.open.append(self)
            n_open = len(hub.open)
        opened, why = _clock(), "its client hung up"
        self.logged = True  # a stream's lines are its open and its close
        console.detail(SRC, "stream opened", route="/api/stream", who=self.who, open=n_open)
        if hasattr(socket, "TCP_USER_TIMEOUT"):  # a peer gone silent fails the next write
            try:
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, UNACKED_MS)
            except OSError:
                pass
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self._security_headers()
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            # An event is followed, NUDGE_AFTER later, by a blank line (an empty event, nothing
            # for a reader). WebKit's network layer (Playwright's on Linux) hands a streamed body
            # to the page's reader only up to the first 8 KB of what came in one read, the rest
            # once more bytes come: a state past 8 KB on a reconnect waited for the next ping, 15 s,
            # and the push's wake showed nothing (the #1284 review, 2026-11-24). Sent with the
            # event, the byte comes in its read and is held with it, so it goes on its own
            # `changed` (live.py; the owner, 2026-12-04: "nobody should ever have to manually hit
            # refresh"): the views whose files moved since the last event (Hub.revs), for the page
            # to read the one on screen again; never on the first event, the whole state, after
            # which the page reads them all, nor to an agent, which has no views
            seen, had, sent, nudge, revs = -1, None, time.monotonic(), False, None
            # `event: driver` (2026-12-05): the model and effort of the conversation the caller
            # reaches with nothing named, each time it changes (a setting, its host's report);
            # agents get it too. `event: usage` and `event: activity` the same way, for the same
            # conversation. Each also on connect, beside the first state, so a client needs no GET
            # to start from (the Emacs commander's question, 2026-12-05)
            ctl: dict = {}
            while True:
                with hub.cond:
                    due = sent + (NUDGE_AFTER if nudge else PING_EVERY)
                    woke = hub.cond.wait_for(lambda: hub.version != seen,
                                             timeout=max(0.0, due - time.monotonic()))
                    seen, now_revs = hub.version, dict(hub.revs)
                # revoked: it ends, and its reconnect is 401. A closed hub (Hub.close) ends it before
                # another snapshot: woken by the close, a test's stream made one in the next test's
                # WB_HOME, its push key cached there (nightly run 45577067512, 2026-11-25)
                if self.evicted or self._revoked() or hub.closed.is_set():
                    why = "evicted" if self.evicted else "the server's hub closed" if hub.closed.is_set() else "its token was revoked"
                    return
                if woke:
                    snap = self._snap(seen)
                    if had is None:  # the first: the whole state, recorded for the patches
                        had = {}
                        patch(had, snap)
                        event = f"event: state\ndata: {json.dumps(snap)}\n\n"
                    else:
                        delta = patch(had, snap)
                        event = delta and f"event: patch\ndata: {json.dumps(delta)}\n\n"
                    moved = [v for v in live.VIEWS if revs is not None and now_revs[v] != revs[v]]
                    first, revs = revs is None, now_revs
                    if moved and not self.agent:
                        event = (event or "") + f"event: changed\ndata: {json.dumps({'topics': moved})}\n\n"
                    # driver, usage, activity (2026-12-05): each on connect, then when it changed
                    for kind, now_v in self._stream_controls(seen).items():
                        if now_v is None and ctl.get(kind) is not None:
                            # the conversation it reported is no longer reached (its terminal quit
                            # mid-turn, workbench mode left): said once, or a client kept "working"
                            # and its old usage for good (the batch's first review, 2026-12-05)
                            now_v = self._control_gone(kind, ctl[kind])
                        if now_v is not None and (first or now_v != ctl.get(kind)):
                            event = (event or "") + f"event: {kind}\ndata: {json.dumps(now_v)}\n\n"
                        if now_v is not None:
                            ctl[kind] = now_v
                    if event:
                        self.wfile.write(event.encode())
                        self.wfile.flush()
                        sent, nudge = time.monotonic(), True
                        continue
                    if time.monotonic() < due:
                        # Without inotify the hub wakes every second (how a dead listener is
                        # noticed): a ping only after PING_EVERY of silence, not one a second
                        # (the 2026-11-16 audit)
                        continue
                if nudge:  # the event's tail, out of WebKit's buffer; the ping still PING_EVERY on
                    self.wfile.write(b"\n")
                    self.wfile.flush()
                    nudge = False
                    continue
                self.wfile.write(b": ping\n\n")  # keeps the line (and the page's watchdog) alive
                self.wfile.flush()
                sent = time.monotonic()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            # said before its slot is free: whoever waits on that (a test's end) finds the line written
            console.detail(SRC, "stream closed", route="/api/stream", who=self.who, why=why,
                           s=round(_clock() - opened, 1))
            with hub.cond:
                hub.open.remove(self)
            self.streams.release()

    def _top(self) -> None:
        """GET /api/top: `event: top` with each of wb top --json's lines verbatim (the newest at
        once), `event: down` {why, retry} when its child ended, `: ping` after PING_EVERY of
        silence. A client that hung up is noticed within WAIT_LOOK, so the child's linger starts."""
        feed = self.top
        if not feed.slots.acquire(blocking=False):
            return self._json(503, {"error": "too many live views open"})
        feed.join()
        opened, self.logged = _clock(), True
        console.detail(SRC, "stream opened", route="/api/top", who=self.who)
        try:
            if hasattr(socket, "TCP_USER_TIMEOUT"):  # a peer gone silent fails the next write
                try:
                    self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, UNACKED_MS)
                except OSError:
                    pass
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self._security_headers()
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.wfile.flush()
            seen, sent = -1, time.monotonic()
            while True:
                with feed.cond:
                    feed.cond.wait_for(lambda: feed.seq != seen, timeout=WAIT_LOOK)
                    changed, seen, event = feed.seq != seen, feed.seq, feed.event
                if changed and event:
                    data = event[1] if event[0] == "top" else json.dumps(feed.down())
                    self.wfile.write(f"event: {event[0]}\ndata: {data}\n\n".encode())
                    self.wfile.flush()
                    time.sleep(NUDGE_AFTER)  # the event's tail out of WebKit's buffer, as _stream's
                    self.wfile.write(b"\n")
                    self.wfile.flush()
                    sent = time.monotonic()
                elif self._gone():
                    return
                elif time.monotonic() - sent >= PING_EVERY:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    sent = time.monotonic()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            console.detail(SRC, "stream closed", route="/api/top", who=self.who, s=round(_clock() - opened, 1))
            feed.leave()
            feed.slots.release()

    def _console(self) -> None:
        """GET /api/console?after=<cursor>&n=<1 to CONSOLE_MAX>: `{status, lines, next, reset,
        level, now}`. No `after`: the log's last `n` lines (CONSOLE_N by default). With one (an
        earlier answer's `next`): the lines written since, `n` at most, so a caller that got `n`
        asks again. A cursor the file no longer has answers from the oldest line it does have,
        `reset: true`. `status` is console_status's, `level` the log's level."""
        q = parse_qs(urlsplit(self.path).query)
        after, n = (q.get("after") or [None])[0], (q.get("n") or [""])[0]
        if (n and not 0 < query_n(n) <= CONSOLE_MAX) or (after is not None and not CONSOLE_CURSOR.fullmatch(after)):
            return self._json(400, {"error": f"console is ?after=<cursor>&n=<1 to {CONSOLE_MAX}> (the cursor: an "
                                             "earlier answer's `next`)"})
        got = console.tail(after, int(n) if n else CONSOLE_N)
        self._json(200, {"status": console_status(self.server.server_address[1]), **got,
                         "level": console.level(), "now": store.now()})

    def _console_stream(self) -> None:
        """GET /api/console/stream?after=<cursor>: the log followed, as server-sent events.
        `event: lines` `{lines, next, reset}` (console.tail's): first what follows the cursor
        (without one, the last CONSOLE_N lines), then each burst as it is written, CONSOLE_N lines
        an event at most. `event: status` with console_status's object, at the start and each
        time it changes. A blank line after each event and `: ping` after PING_EVERY of silence,
        as GET /api/top's; a client that hung up is noticed within WAIT_LOOK. Serving it writes
        nothing to the log but its open and its close, at verbose: a line a line sent would be
        a line to send."""
        after = (parse_qs(urlsplit(self.path).query).get("after") or [None])[0]
        if after is not None and not CONSOLE_CURSOR.fullmatch(after):
            return self._json(400, {"error": "console/stream is ?after=<cursor> (the cursor: an earlier answer's "
                                             "`next`)"})
        feed = self.logfeed
        if not feed.slots.acquire(blocking=False):
            return self._json(503, {"error": "too many consoles open"})
        feed.join(self.server.server_address[1])
        opened, self.logged, why = _clock(), True, "its client hung up"
        console.detail(SRC, "stream opened", route="/api/console/stream", who=self.who)
        try:
            if hasattr(socket, "TCP_USER_TIMEOUT"):  # a peer gone silent fails the next write
                try:
                    self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, UNACKED_MS)
                except OSError:
                    pass
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self._security_headers()
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.wfile.flush()
            cursor, first = after, True
            seen, told, more, sent = -1, -1, False, time.monotonic()
            while True:
                with feed.cond:
                    if not more:  # a full event: the rest at once, never after a wait
                        feed.cond.wait_for(lambda: feed.seq != seen or feed.status_seq != told or feed.closed,
                                           timeout=WAIT_LOOK)
                    read, status = more or first or feed.seq != seen, feed.status if feed.status_seq != told else None
                    seen, told, closed = feed.seq, feed.status_seq, feed.closed
                if closed:
                    why = "the server's feed closed"
                    return
                event = ""
                if read:
                    got = console.tail(cursor, CONSOLE_N)
                    more = len(got["lines"]) >= CONSOLE_N
                    if got["lines"] or got["reset"] or first:  # the first always: its `next` is where to go on from
                        event = f"event: lines\ndata: {json.dumps(got)}\n\n"
                    cursor, first = got["next"], False
                if status is not None:
                    event += f"event: status\ndata: {json.dumps(status)}\n\n"
                if event:
                    if self._revoked():  # before anything more is sent: a delegate's token gone since
                        why = "its token was revoked"
                        return
                    self.wfile.write(event.encode())
                    self.wfile.flush()
                    time.sleep(NUDGE_AFTER)  # the event's tail out of WebKit's buffer, as _stream's
                    self.wfile.write(b"\n")
                    self.wfile.flush()
                    sent = time.monotonic()
                elif self._gone():
                    return
                elif time.monotonic() - sent >= PING_EVERY:
                    if self._revoked():
                        why = "its token was revoked"
                        return
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    sent = time.monotonic()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            # said before it leaves: the feed's last viewer gone means nothing more is written
            console.detail(SRC, "stream closed", route="/api/console/stream", who=self.who, why=why,
                           s=round(_clock() - opened, 1))
            feed.slots.release()
            feed.leave()

    def _get_upload(self, path: str) -> None:
        """GET /api/upload/<id>: whether it is stored ({upload}, else 404), so a page asks before it
        sends a byte again; GET /api/file/<id>: the file, an image as itself, anything else as a
        download."""
        kind, _, uid = path[len("/api/"):].partition("/")
        if self.agent and not agent_may_read(uid, self.agent):  # not its own: as if none (#1042)
            return self._json(404, {"error": "no such upload" if kind == "upload" else "no such file"})
        if kind == "upload":
            m = upload_meta(uid)
            return self._json(200, {"upload": {k: m.get(k) for k in ATTACHED}}) if m \
                else self._json(404, {"error": "no such upload"})
        got = upload_file(uid)
        if got is None:
            return self._json(404, {"error": "no such file"})
        f, m = got
        with f:
            size = os.fstat(f.fileno()).st_size
            self.send_response(200)
            shown = m.get("type") in SHOWN
            self.send_header("Content-Type", m["type"] if shown else "application/octet-stream")
            self.send_header("Content-Length", str(size))
            if not shown:
                self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(m['name'])}")
            # an upload's bytes never change under its id: the browser may keep them, so the
            # thread's photos aren't all fetched whole again on every load (#754)
            self.send_header("Vary", f"Authorization, Cookie, {SESSION_HEADER}")  # the page's session too (#1707, #1764)
            self._security_headers(FILE_CACHE)
            self.end_headers()
            try:
                shutil.copyfileobj(f, self.wfile, 1 << 16)
            finally:
                self._log_request(200)

    def do_PUT(self):
        """PUT /api/upload/<id>: the file's bytes as the body, its name (URI-encoded) in
        X-File-Name, its type in Content-Type. 200 {upload, new}; the same id again stores nothing
        and answers with the first. Refusals say why, for the page's chip (#623)."""
        self.knows_profiles = False  # no flag here either (C3)
        if not self._allowed():
            return
        self._versioned()
        if not self._gate("PUT", self.path.split("?")[0]):
            return
        if not routed("PUT", self.path):
            return self._json(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length") or -1)
        except ValueError:
            n = -1
        if n < 0:
            return self._json(411, {"error": "an upload needs its Content-Length"})
        try:
            meta, new = save_upload(self.path[len("/api/upload/"):], unquote(self.headers.get("X-File-Name") or ""),
                                    self.headers.get("Content-Type") or "", n, self.rfile, by=self.agent)
        except UploadError as e:
            return self._refuse(e.code, e.why)
        except (TimeoutError, ConnectionError) as e:  # the line dropped mid-body: nothing was kept
            self.close_connection = True
            console.detail(SRC, "an upload was cut mid-body: nothing kept", who=self.who, why=type(e).__name__)
            return
        except OSError as e:  # the disk refused
            return self._refuse(507 if e.errno in (errno.ENOSPC, errno.EDQUOT) else 500,
                                f"not saved: {e.strerror or e}", final=e.errno in FINAL_ERRNOS)
        self._json(200, {"upload": {k: meta.get(k) for k in ATTACHED}, "new": new})

    def _transcribe(self, uid: str) -> None:
        """POST /api/transcribe/<id>: 200 {text}; 404 no such upload or no listener, 415 not
        audio, 409 the GPU is a task's (`busy: true`), 503 a url listener nothing answers at
        (`retry: true`), 502 the listener failed. The page keeps a clip through a 409 or a 503
        and asks again (#1203); no GPU listener ever waits for the GPU here."""
        from . import audio
        try:
            return self._json(200, {"text": transcribe_upload(uid)})
        except UploadError as e:  # a 415 here is the upload's type, not the request's (json_only)
            return self._json(e.code, {"error": e.why, **({"code": "not_audio"} if e.code == 415 else {})})
        except audio.Busy as e:
            return self._json(409, {"error": "the GPU is busy with a task", "busy": True, "why": str(e)})
        except audio.Down as e:
            why = _listener_said(e)
            _say(f"the listener is down: {why}")
            console.say(SRC, "dictation: the listener is down", upload=uid[:64], error=type(e).__name__)
            return self._json(503, {"error": f"the listener isn't answering: {why}", "retry": True})
        except LookupError as e:
            return self._json(404, {"error": f"dictation is off: {e}"})
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as e:
            why = _listener_said(e)
            _say(f"the listener failed: {why}")
            console.say(SRC, "dictation: the listener failed", upload=uid[:64], error=type(e).__name__)
            return self._json(502, {"error": f"the listener failed: {why}"})

    def _refuse(self, code: int, why: str, final: bool = False) -> None:
        try:
            self._json(code, {"error": why, **({"final": True} if final else {})})
        except OSError:  # the page went away meanwhile
            self.close_connection = True
            return
        self._linger()

    def _linger(self) -> None:
        """After answering a body it didn't read: stop sending, then take what is still coming for a
        moment, so the refusal reaches the page rather than a reset that would lose it."""
        self.close_connection = True
        try:
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_WR)
            self.connection.settimeout(2)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and self.connection.recv(1 << 16):
                pass
        except OSError:
            pass

    def do_POST(self):
        self.knows_profiles = False  # a POST takes no flag (C3): its `state` never carries a sandboxed row
        if not self._allowed():
            return
        self._versioned()
        if not self._gate("POST", self.path.split("?")[0]):
            return
        if not routed("POST", self.path):
            return self._json(404, {"error": "not found"})
        key = (self.headers.get("Idempotency-Key") or "").strip() if self.path == "/api/send" else ""
        if key and not IDEM_KEY.fullmatch(key):
            return self._json(400, {"error": "an Idempotency-Key is 1 to 255 printable characters, no spaces",
                                    "code": "bad_idempotency_key"})
        if (self.headers.get("Content-Type") or "").split(";")[0] != "application/json":
            return self._json(415, {"error": "json only"})
        try:  # -1 would read until the client hangs up (the 2026-11-16 audit)
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n > MAX_BODY:
            return self._json(413, {"error": "too long"})
        if n < 0:
            return self._json(400, {"error": "bad length"})
        if self.path == "/api/a2a":  # A2A's JSON-RPC (#1724): each method as the route it maps to
            return self._a2a(self.rfile.read(n))
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
            text, cid = str(body.get("text", "")).strip(), body.get("cid")
        except (ValueError, AttributeError):
            return self._json(400, {"error": "bad json"})
        if key:  # one key, one send: held while it sends, so a retry racing the first waits for it
            with store.locked(chat_dir() / "idempotency.lock"):
                return self._send_once(body, text, cid, key)
        if self.path == "/api/send":
            return self._send_message(body, text, cid)
        if self.path.startswith("/api/transcribe/"):  # a voice clip's words, for the box (#1203)
            return self._transcribe(self.path[len("/api/transcribe/"):])
        if self.path == "/api/seen":  # what the page showed: no push for it (endpoint: to it alone)
            ids, endpoint = body.get("ids"), body.get("endpoint")
            if not (isinstance(ids, list) and len(ids) <= 200
                    and all(isinstance(x, str) and 0 < len(x) <= 64 for x in ids)) \
                    or not (endpoint is None or webpush.accepted(endpoint)):
                return self._json(400, {"error": "seen is {ids: [up to 200 ids], endpoint?: this device's push URL}"})
            mark_seen(ids, "page", endpoint)
            return self._json(200, {})
        if self.path == "/api/ask":  # an OpenCode prompt's card answered (#1708): the plugin hands it on
            return self._json(*ask_answer(body, self.delegate))  # the hub hears asks.jsonl change: every page sees it
        if self.path == "/api/thread":  # a conversation muted or not (#1703): no push for its news
            tid, muted = body.get("thread"), body.get("muted")
            if set(body) != {"thread", "muted"} or not isinstance(muted, bool) or not isinstance(tid, str):
                return self._json(400, {"error": "thread is {thread: <id>, muted: true|false}"})
            if not mute(tid, muted, f"via:{self.delegate}" if self.delegate else "user"):
                return self._json(404, {"error": f"no conversation {tid[:80]}"})
            return self._json(200, {"thread": tid, "muted": muted})
        if self.path == "/api/interrupt":  # stop the turn a conversation runs (wb chat interrupt, 2026-12-05)
            return self._interrupt(body)
        if self.path == "/api/driver":  # set the model or effort a conversation's next turn runs on (2026-12-05)
            return self._driver_post(body)
        if self.path == "/api/compact":  # make room in a conversation's context (2026-12-05)
            return self._compact_post(body)
        if self.path == "/api/mode":  # switch a conversation's permission mode (2026-12-05)
            return self._mode_post(body)
        if self.path == "/api/withdraw":  # the user takes back a message no conversation has (#1704)
            mid = body.get("id")
            if set(body) != {"id"} or not (isinstance(mid, str) and 0 < len(mid) <= 64):
                return self._json(400, {"error": "withdraw is {id: <a message of yours>}"})
            got = withdraw(mid, f"via:{self.delegate}" if self.delegate else "user")
            if got != "withdrawn":
                return self._json(409, {"error": f"{mid} is {got}: it can't be withdrawn now"})
            return self._json(200, {"id": mid, "withdrawn": True, "state": self._snap()})
        if self.path == "/api/thread/new":  # a conversation the user starts from the page (#1713)
            code, out = new_chat(body, self.delegate)
            return self._json(code, {**out, "state": self._snap()} if code == 200 else out)
        if self.path == "/api/active":  # a page on screen and in use: the user is on this device (#959)
            if set(body) == {"away"} and isinstance(body["away"], bool):
                # a client's own word (2026-12-05): away from the terminal now, or back at it, what a
                # web message delivered and the terminal's typing say (away.json, the mod's awayNow);
                # the bare {} keeps its meaning, a page in use (from localhost never away: #1374)
                # with the chat off nothing is away (away(), the mod's awayNow) and nothing is written:
                # turned on within AWAY_FOR it made the user away at once, and the answer said away
                # when nothing was (the batch's third review, 2026-12-05; active()'s rule)
                was = bool(away_at())
                if not body["away"]:
                    back()
                elif is_on():
                    went_away("api")
                if (now := bool(away_at())) != was:  # a change, never each word of a client that repeats itself
                    console.say(SRC, f"away {'on' if now else 'off'}: a client's own word",
                                by=f"via:{self.delegate}" if self.delegate else "user")
                return self._json(200, {"away": body["away"] and is_on()})
            if body:
                return self._json(400, {"error": "active is {} (a page in use) or {away: true|false}"})
            # the web app is the desk's admin too (Settings and Stats, from the modeline's link):
            # used there, the user at the terminal was made away, their next plan or question
            # refused into the chat (#1374, 2026-11-25)
            active(desk=self._desk())
            return self._json(200, {})
        if self.path == "/api/push":  # this device's notifications: on, off, or a test
            if body.get("test") is True:
                store.write_json(chat_dir() / "push-test.json", {"ts": store.now()})
                sent = webpush.push_all(webpush.private_key(token_path()))
                got = [_result(v) for v in sent.values()]
                return self._json(200, {"sent": len(sent), "ok": sum(1 for c, _ in got if 200 <= c < 300),
                                        "hint": push_hint(sent),
                                        "reasons": sorted({w for c, w in got if w and not 200 <= c < 300})})
            endpoint, on = body.get("endpoint"), body.get("on")
            if not webpush.accepted(endpoint) or not isinstance(on, bool):
                return self._json(400, {"error": "push is {endpoint: a push service's https URL, on: true|false}"})
            (webpush.subscribe(endpoint, self.headers.get("User-Agent") or "") if on
             else webpush.unsubscribe(endpoint))
            # the push service's host alone: the rest of an endpoint is the device's own address
            console.detail(SRC, f"a device's notifications {'on' if on else 'off'}", host=urlsplit(endpoint).hostname)
            return self._json(200, {"on": on})
        if self.path == "/api/settings":  # one of the web app's Settings, through its wb command
            return self._json(*admin_set(body.get("key"), body.get("value"), self.delegate))
        if self.path == "/api/tokens":  # the Connect page's tokens (#1724): make one, or revoke one
            return self._json(*tokens_post(body))
        return None

    def _interrupt(self, body) -> None:
        """POST /api/interrupt `{repo}`, `{thread}` or `{}`: the turn that conversation runs stopped
        (interrupt_target, interrupt), `{stopped, answered, thread}`; an agent's only where its sends
        may go. Answered here once its host answers, up to INTERRUPT_WAIT."""
        if not isinstance(body, dict) or not set(body) <= {"repo", "thread"}:
            return self._json(400, {"error": "interrupt is {repo: <abs path>} or {thread: <id>} or {}"})
        name = self.agent or self.delegate
        try:
            target = interrupt_target(body.get("repo"), body.get("thread"), name,
                                      agent_tokens().get(name) if name else None)
        except RouteRefused as e:
            return self._json(e.status, {"error": str(e), **({"code": e.code} if e.code else {})})
        by = self.agent or (f"via:{self.delegate}" if self.delegate else "user")
        return self._json(200, interrupt(target, by))

    def _driver_target(self, repo, thread) -> dict:
        """interrupt_target for this caller: an agent's only where its sends may go. Both named is
        refused in the driver's words: interrupt_target's said "an interrupt", which the commander
        showed as is to a client that only set a model (the driver's fourth review, 2026-12-05)."""
        if repo is not None and thread is not None:
            raise RouteRefused(400, "name the conversation by repo or by thread, not both")
        name = self.agent or self.delegate
        return interrupt_target(repo, thread, name, agent_tokens().get(name) if name else None)

    def _driver_get(self) -> None:
        """GET /api/driver `?repo=` or `?thread=` or neither: driver_choices of that conversation,
        chosen as an interrupt's (interrupt_target, its 403s and 404 `no_thread`)."""
        q = parse_qs(urlsplit(self.path).query)
        if set(q) - {"repo", "thread"} or any(len(v) > 1 for v in q.values()):
            return self._json(400, {"error": "driver is ?repo=<abs path> or ?thread=<id> or neither"})
        try:
            target = self._driver_target((q.get("repo") or [None])[0], (q.get("thread") or [None])[0])
        except RouteRefused as e:
            return self._json(e.status, {"error": str(e), **({"code": e.code} if e.code else {})})
        return self._json(200, driver_choices(target))

    def _driver_post(self, body) -> None:
        """POST /api/driver `{repo|thread, model?, effort?}` (one at least): driver_set on that
        conversation, `{thread, driver, applies: "next_turn"}`; accepted while a turn runs."""
        if not isinstance(body, dict) or not set(body) <= {"repo", "thread", "model", "effort"} \
                or not ({"model", "effort"} & set(body)):
            return self._json(400, {"error": "driver is {repo: <abs path>} or {thread: <id>} or neither, "
                                             "with model, effort or both"})
        model, effort = body.get("model"), body.get("effort")
        if "model" in body and not (isinstance(model, str) and model):
            return self._json(400, {"error": "model is a model's name or id", "code": "bad_model"})
        if "effort" in body and not (isinstance(effort, str) and effort):
            return self._json(400, {"error": "effort is a level's name", "code": "bad_effort"})
        # an agent's token by its kind and name: a token named `terminal`, `opencode` or `other` read
        # as the CLI's callers, "by you" or "by the orchestrator" (the driver's second review, 2026-12-05)
        by = f"agent:{self.agent}" if self.agent else f"via:{self.delegate}" if self.delegate else "user"
        try:
            target = self._driver_target(body.get("repo"), body.get("thread"))
            view = driver_set(target, model, effort, by)
        except RouteRefused as e:
            return self._json(e.status, {"error": str(e), **({"code": e.code} if e.code else {})})
        return self._json(200, {"thread": driver_thread(target), "driver": view, "applies": "next_turn"})

    def _stream_driver(self, target=None):
        """The driver of the conversation this stream's caller reaches with nothing named (its one
        repository's, else the listener's), `{thread, driver}`; None when there is none."""
        if target is None:
            try:
                target = self._driver_target(None, None)
            except RouteRefused:
                return None
        return {"thread": driver_thread(target), "driver": driver_view(target)}

    def _stream_controls(self, version: int) -> dict:
        """The stream's per-conversation events (2026-12-05), each of the conversation its caller
        reaches with nothing named: `driver`, `usage`, `activity`, None each when there is none.
        Worked out once per hub ``version`` for each caller (Hub.drivers) and shared by its streams:
        sixteen streams each ran two roster folds a wake for the driver alone (the driver's sixth
        review, 2026-12-05)."""
        hub, who = self.hub, self.agent or (f"via:{self.delegate}" if self.delegate else "")
        with hub.cond:
            if (version, who) in hub.drivers:
                return hub.drivers[version, who]
        try:
            target = self._driver_target(None, None)
        except RouteRefused:
            got = {"driver": None, "usage": None, "activity": None}
        else:
            lst = listener()
            got = {"driver": self._stream_driver(target), "usage": usage_view(target, lst),
                   "activity": activity_view(target, lst)}
        with hub.cond:
            if any(v < version for v, _ in hub.drivers):  # an older wake's: never read again
                hub.drivers = {k: x for k, x in hub.drivers.items() if k[0] >= version}
            hub.drivers[version, who] = got
        return got

    @staticmethod
    def _control_gone(kind: str, last: dict) -> dict:
        """The stream's closing ``kind`` event once the conversation of ``last`` (the one it sent)
        is no longer reached: that thread, nothing running on it, no usage, idle."""
        tid = last.get("thread")
        return {"driver": {"thread": tid, "driver": {"tool": None, "model": None, "effort": None}},
                "usage": {"thread": tid, "context": None, "limits": None},
                "activity": {"thread": tid, "state": "idle", "line": "", "tool": None, "what": None,
                             "since": None}}[kind]

    def _control_target(self, q: dict, what: str) -> dict | None:
        """interrupt_target for a GET's `?repo=` or `?thread=` or neither; None when refused (answered)."""
        if set(q) - {"repo", "thread"} or any(len(v) > 1 for v in q.values()):
            self._json(400, {"error": f"{what} is ?repo=<abs path> or ?thread=<id> or neither"})
            return None
        try:
            return self._driver_target((q.get("repo") or [None])[0], (q.get("thread") or [None])[0])
        except RouteRefused as e:
            self._json(e.status, {"error": str(e), **({"code": e.code} if e.code else {})})
            return None

    def _control_get(self, path: str) -> None:
        """GET /api/usage, /api/activity, /api/mode `?repo=` or `?thread=` or neither: that
        conversation's (usage_view, activity_view, mode_view), chosen as an interrupt's."""
        what = path.rsplit("/", 1)[1]
        target = self._control_target(parse_qs(urlsplit(self.path).query), what)
        if target is None:
            return None
        view = {"usage": usage_view, "activity": activity_view, "mode": mode_view}[what]
        return self._json(200, view(target))

    def _control_body(self, body, what: str, fields: set, need: set = frozenset()):
        """A control POST's body checked and its conversation chosen: (target, by), else None (answered)."""
        if not isinstance(body, dict) or not set(body) <= {"repo", "thread"} | fields or not need <= set(body):
            said = ", with " + " and ".join(sorted(need | fields)) if fields else ""
            self._json(400, {"error": f"{what} is {{repo: <abs path>}} or {{thread: <id>}} or neither{said}"})
            return None
        # an agent's token by its kind and name, as the driver's: one named `terminal`, `opencode` or
        # `other` read "by you" or "by the orchestrator" (the batch's fourth review, 2026-12-05)
        by = f"agent:{self.agent}" if self.agent else f"via:{self.delegate}" if self.delegate else "user"
        try:
            return self._driver_target(body.get("repo"), body.get("thread")), by
        except RouteRefused as e:
            self._json(e.status, {"error": str(e), **({"code": e.code} if e.code else {})})
            return None

    def _compact_post(self, body) -> None:
        """POST /api/compact `{repo|thread, instructions?}`: compact() on that conversation."""
        text = body.get("instructions") if isinstance(body, dict) else None
        if text is not None and not (isinstance(text, str) and len(text) <= INSTRUCTIONS_MAX):
            return self._json(400, {"error": f"instructions are what the summary must keep: text of up to "
                                             f"{INSTRUCTIONS_MAX:,} characters", "code": "bad_instructions"})
        got = self._control_body(body, "compact", {"instructions"})
        if got is None:
            return None
        try:
            return self._json(200, compact(got[0], (text or "").strip() or None, got[1]))
        except RouteRefused as e:
            return self._json(e.status, {"error": str(e), **({"code": e.code} if e.code else {})})

    def _mode_post(self, body) -> None:
        """POST /api/mode `{repo|thread, mode}`: mode_set() on that conversation."""
        got = self._control_body(body, "mode", {"mode"}, {"mode"})
        if got is None:
            return None
        try:
            return self._json(200, mode_set(got[0], body["mode"], bool(self.agent), got[1]))
        except RouteRefused as e:
            return self._json(e.status, {"error": str(e), **({"code": e.code} if e.code else {})})

    def _send_once(self, body: dict, text: str, cid, key: str) -> None:
        """POST /api/send with an Idempotency-Key (#1138): the first answer's message again for a
        key this caller sent within IDEM_FOR (header `Idempotent-Replayed: true`), sending nothing;
        422 for the same key on another body; else sent, and the key recorded."""
        k, req = idem_key(self.agent or (f"via:{self.delegate}" if self.delegate else "user"), key), idem_request(body)
        if (had := idem_lookup(k)) and (msg := message(had["id"])):
            if had.get("req") != req:
                return self._json(422, {"error": "that Idempotency-Key went with another request in the "
                                                 "last 24 hours: use a new key for a new request"})
            data = json.dumps({"message": msg, "listener": listener_view(listener()), "state": self._snap(),
                               **self._routed(body, msg)}).encode()
            console.detail(SRC, "a send was a retry: its first answer again, nothing sent", id=had["id"], who=self.who)
            return self._send(200, data, "application/json", {"Idempotent-Replayed": "true"})
        sent = self._send_message(body, text, cid)
        if sent:
            idem_record(k, req, sent["id"])

    def _send_message(self, body: dict, text: str, cid) -> dict | None:
        """POST /api/send: the message sent (and answered), else None (answered with the refusal)."""
        if self.agent and (wait := self.sends.hit(self.agent)):  # a replay above costs none of these
            return self._json(429, {"error": f"over {AGENT_SENDS_PER_MIN} sends a minute", "retry_after": wait})
        if self.agent and body.get("about") is not None:  # what it answers is the user's (#1042)
            return self._json(400, {"error": "agent messages can't carry about"})
        files = body.get("files")
        if self.agent and isinstance(files, list):  # only its own uploads: another's is no upload to it (#1042)
            if bad := next((i for i in files if isinstance(i, str) and (upload_meta(i) or {}).get("by") != self.agent), None):
                return self._json(400, {"error": f"no upload {bad[:64]}: it must be uploaded before the message"})
        if files is not None:  # attachments, by the ids they were uploaded with (#623)
            try:
                files = attachments(files)
            except UploadError as e:
                return self._json(e.code, {"error": e.why})
        if (not text and not files) or len(text) > MAX_TEXT:
            return self._json(400, {"error": f"a message is 1 to {MAX_TEXT} characters"})
        if cid is not None and not (isinstance(cid, str) and 0 < len(cid) <= 64):
            return self._json(400, {"error": "bad cid"})
        about = body.get("about")
        if isinstance(about, dict) and ("audio" in about or "images" in about):
            # the take or image the user keeps, from its batch: name and path the batch's, never the
            # page's; `{images}` without `n` is "Reply about these", the whole shortlist
            key = "audio" if "audio" in about else "images"
            m, n = _manifest(about.get(key)), about.get("n")
            m = m if m and _kind(m) == key else None
            if m and key == "images" and n is None:
                about = {"images": m["batch"], "count": len(m["clips"]),
                         "paths": [c.get("path") for c in m["clips"]]}
            else:
                take = next((c for c in m["clips"] if c.get("n") == n), None) if m and type(n) is int else None
                if not take:
                    return self._json(400, {"error": "no such take" if key == "audio" else "no such image"})
                about = {key: m["batch"], "n": n, "name": take.get("name"), "path": take.get("path")}
                if key == "images" and isinstance(take.get("path"), str):
                    _kept_take(take["path"])
        elif isinstance(about, dict) and set(about) == {"task"}:  # from the task sheet (#1201)
            t = store.Task(about["task"]) if isinstance(about["task"], str) and store.NAME_RE.match(about["task"]) else None
            if not t or not t.exists or t.spec.get("bench"):
                return self._json(400, {"error": "no such task"})
            about = {"task": t.name}
        elif about is not None:  # a reply to a pair of screenshots: its task and step, from the pair
            pair = shots(about.get("task"), about.get("n")) if isinstance(about, dict) else None
            if not pair:
                return self._json(400, {"error": "no such screenshots"})
            about = {k: pair[k] for k in ("task", "n", "step", "round")}
        if cid and (had := _by_cid(cid)) and (ht := row_thread(had)) \
                and not sandbox_may(thread_record(ht), self.agent, self.delegate, self.capture is None):
            # a sandboxed conversation's message sent again under its cid by a caller that may not
            # reach it: send() handed the row back, its text, thread and state (the reach review,
            # 2026-12-07); answered as a cid of another request, nothing of the row
            return self._json(409, {"error": "that cid was another request's: a new one takes a new cid",
                                    "code": "cid_reused"})
        name = self.agent or self.delegate
        try:  # where it goes: the project or conversation it names, a scoped token's own (#1709)
            # an A2A send (`capture`) carries no `profiles=1`, so it never reaches a sandboxed one
            to = route(body.get("repo"), body.get("thread"), name, agent_tokens().get(name) if name else None,
                       flag=self.capture is None)
        except RouteRefused as e:
            return self._json(e.status, {"error": str(e), **({"code": e.code} if e.code else {})})
        if (files or about is not None) and sandboxed(thread_record(to["thread"]) if to["thread"] else None):
            # text only (2026-12-07): its agent has no file tool and its lane can't read uploads/,
            # and `about` names a task or a shortlist of the user's, nothing a sandbox may hold
            return self._json(400, {"error": "a sandboxed conversation takes text only", "code": "bad_request"})
        # a headless conversation wb runs (#1710): its turn takes the message, never a host
        held = to["routed"] == "headless" and dispatched(thread_record(to["thread"]))
        try:
            msg = send(text, self.agent or "user", cid, about=about, files=files, role="agent" if self.agent else None,
                       via=self.delegate,  # a delegate's: the user's row, saying which client (#1724)
                       mid=self.a2a_mid,  # an A2A send's messageId, its own: the cid is scoped by caller
                       thread=to["thread"], repo=to["repo"], held=held)
        except ValueError as e:
            return self._json(409, {"error": str(e)})
        # where it went and how big it is, never what it says
        console.detail(SRC, "message accepted", id=msg.get("id"), who=self.who, routed=to["routed"],
                       thread=to["thread"], chars=len(text), files=len(files or ()))
        if held:
            try:
                start_headless(to["thread"])
            except (OSError, ValueError) as e:  # the message is sent: the next send starts its turn
                print(f"headless {to['thread']}: {e}", file=sys.stderr, flush=True)
                console.say(SRC, "a headless turn didn't start", thread=to["thread"], why=console.err(e))
        self._json(200, {"message": msg, "listener": listener_view(listener()), "state": self._snap(),
                         **self._routed(body, msg)})
        return msg

    def _routed(self, body: dict, msg: dict) -> dict:
        """A send's `{thread, routed, resume}` (#1709): to a token's send, or one that named a
        project or a conversation; the page's plain send reads as before threads (the GPU-only
        guarantee, #1694)."""
        asked = self.agent or self.delegate or body.get("repo") is not None or body.get("thread") is not None
        return route_view(msg) if asked else {}

    # ---- A2A (#1724): JSON-RPC onto the routes above; a2a_task and the rest at module level ----

    def _rpc(self, rid, result=None, error: A2AError | None = None) -> None:
        """One JSON-RPC answer, HTTP 200 either way (JSON-RPC's errors are in the body)."""
        if error is not None:
            out = {"jsonrpc": "2.0", "id": rid, "error": {"code": A2A_CODES[error.kind], "message": str(error),
                                                          **({"data": error.data} if error.data else {})}}
        else:
            out = {"jsonrpc": "2.0", "id": rid, "result": result}
        self._send(200, json.dumps(out).encode(), "application/json")

    def _a2a(self, raw: bytes) -> None:
        """POST /api/a2a: one JSON-RPC request (no batch), answered in its method's version's shapes
        (1.0 for a PascalCase name, 0.3 for a slash one). A method is allowed exactly when the route
        it maps to is (A2A_ROUTE) for this caller's tier: an agent's token cancels nothing."""
        try:
            req = json.loads(raw or b"null")
        except ValueError:
            return self._rpc(None, error=A2AError("parse", "not JSON"))
        rid = req.get("id") if isinstance(req, dict) else None
        if not isinstance(req, dict) or req.get("jsonrpc") != "2.0" or not isinstance(req.get("method"), str) \
                or not isinstance(rid, (str, int, type(None))) or isinstance(rid, bool):
            return self._rpc(rid if isinstance(rid, (str, int)) else None,
                             error=A2AError("request", "one JSON-RPC 2.0 request: {jsonrpc, id, method, params}"))
        method, params = req["method"], req.get("params")
        params = params if isinstance(params, dict) else {}
        said = (self.headers.get("A2A-Version") or "").strip()
        try:
            if said and tuple(int(x) for x in said.split(".")[:2]) not in A2A_VERSIONS:
                raise ValueError
        except ValueError:
            return self._rpc(rid, error=A2AError("version", f"A2A-Version {said[:20]} isn't spoken here",
                                                 {"supportedVersions": list(A2A_VERSIONS.values())}))
        kind, v03 = A2A_METHODS.get(method), "/" in method
        if kind is None:
            if method in A2A_UNSUPPORTED:
                return self._rpc(rid, error=A2AError("unsupported", f"{method} isn't offered here: no push "
                                                     "notifications, task list or extended card"))
            return self._rpc(rid, error=A2AError("method", f"no method {method[:60]}"))
        m, route = A2A_ROUTE[kind]
        if not (delegate_may(m, route) if self.delegate else agent_may(m, route) if self.agent else True):
            return self._rpc(rid, error=A2AError(
                "not_cancelable" if kind == "cancel" else "unsupported",
                "only the user takes a request back (the web app's Withdraw): an agent's token can't"
                if kind == "cancel" else f"this token can't {route}"))
        caller = self.agent or "user"
        try:
            if kind in ("send", "stream"):
                task = self._a2a_send(params)
            else:
                hl = params.get("historyLength")
                task = a2a_task(params.get("id"), caller, hl if type(hl) is int and hl >= 0 else None)
                if task is None:
                    raise A2AError("not_found", f"no task {str(params.get('id'))[:64]} of this token's",
                                   {"reason": "TASK_NOT_FOUND"})
            if kind == "cancel":
                task = self._a2a_cancel(task)
            if kind in ("stream", "subscribe"):
                if kind == "subscribe" and task["status"]["state"] in A2A_TERMINAL:
                    raise A2AError("unsupported", f"task {task['id']} has ended: GetTask reads it")
                return self._a2a_stream(rid, task, v03)
        except A2AError as e:
            return self._rpc(rid, error=e)
        if v03:
            return self._rpc(rid, a2a_v03(task, "task"))
        return self._rpc(rid, {"task": task} if kind == "send" else task)

    def _a2a_send(self, params: dict) -> dict:
        """SendMessage's POST /api/send, as that route answers this caller (its refusals an
        A2AError, `data` the API's status and code): the task it made."""
        text, mid, ctx, meta = a2a_inbound(params.get("message"))
        name = self.agent or self.delegate
        rec = agent_tokens().get(name) if name else None
        body: dict = {"text": text}
        if ctx and ctx != A2A_CONTEXT and may_name(ctx, name, rec):  # its conversation, where this token may name it
            body["thread"] = ctx
        elif isinstance(meta.get("thread"), str):
            body["thread"] = meta["thread"]
        elif isinstance(meta.get("repo"), str):
            body["repo"] = meta["repo"]
        elif ctx and (t := thread_record(ctx)) and not sandboxed(t):  # a sandboxed one: as an unknown id
            # a conversation this token may not name: a stock client continues with the contextId
            # alone, as the task it got back said, and fell to the queue, whichever session listens,
            # maybe in another project (the #1724 review). Its project's live one, as the send that
            # found it by repo; with no project, route()'s own refusal (403 not_yours), as /api/send's
            body["repo" if _where(t) else "thread"] = _where(t) or ctx
        key = mid if IDEM_KEY.fullmatch(mid or "") else ""
        # the cid is the messageId scoped by its caller, as idem_key scopes the Idempotency-Key: a
        # messageId is unique per sender, and every user-tier caller (the user's token, the page,
        # each delegate) sends as "user", so two delegates' messageId "1" read as one retry and the
        # second request was dropped unseen, handed the first one's task (the #1724 review)
        caller = self.agent or (f"via:{self.delegate}" if self.delegate else "user")
        cid = hashlib.sha256(f"{caller}\n{key}".encode()).hexdigest()[:32] if key else None
        if cid:
            body["cid"] = cid
        self.capture, self.a2a_mid = [], key or None
        try:
            if key:
                with store.locked(chat_dir() / "idempotency.lock"):
                    if (had := _by_cid(cid)) and (had.get("text") != text or store.now() - float(had.get("ts") or 0) >= IDEM_FOR):
                        # a messageId this caller used for another message, or past IDEM_FOR (a
                        # counter that restarted at "1"): the old task back was a false result,
                        # often COMPLETED with yesterday's answer (the #1724 review)
                        self._json(422, {"error": "that messageId went with another message, or more than "
                                                  "24 hours ago: use a new messageId for a new message"})
                    else:
                        self._send_once(body, text, cid, key)
            else:
                self._send_message(body, text, cid)
        finally:
            got, self.capture, self.a2a_mid = self.capture, None, None
        code, out = (got[0][0], json.loads(got[0][1])) if got else (500, {"error": "no answer"})
        if code != 200:
            raise A2AError("params" if code < 500 else "internal", str(out.get("error") or f"HTTP {code}"),
                           {"status": code, **{k: out[k] for k in ("code", "retry_after") if k in out}})
        task = a2a_task((out.get("message") or {}).get("id"), self.agent or "user")
        if task is None:
            raise A2AError("internal", "sent, but its task can't be read back: GetTask it by the message's id",
                           {"id": (out.get("message") or {}).get("id")})
        return task

    def _a2a_cancel(self, task: dict) -> dict:
        """CancelTask: POST /api/withdraw's take-back, for a request no conversation has yet."""
        got = withdraw(task["id"], f"via:{self.delegate}" if self.delegate else "user")
        if got != "withdrawn":
            why = "it has ended" if task["status"]["state"] in A2A_TERMINAL else (
                "a conversation has it" if got == "not waiting" else got)
            raise A2AError("not_cancelable", f"task {task['id']} can't be withdrawn now: {why}")
        return a2a_task(task["id"], self.agent or "user") or task

    def _a2a_stream(self, rid, task: dict, v03: bool) -> None:
        """SendStreamingMessage and SubscribeToTask: server-sent events, each a JSON-RPC answer to
        ``rid``: the task, then a status update for each new reply to it and for each change of its
        state, the last at its end (0.3's `final`). Held on the hub, as GET /api/wait is, in one of
        its slots; closed at A2A_STREAM_MAX, or when the token is revoked or the client hangs up."""
        if not self.waits.acquire(blocking=False):
            return self._rpc(rid, error=A2AError("internal", "too many waits open: try again in a moment"))
        hub, caller = self.hub, self.agent or "user"
        opened, self.logged = _clock(), True  # a stream's lines are its open and its close
        console.detail(SRC, "stream opened", route="/api/a2a", who=self.who)

        def emit(result) -> None:
            self.wfile.write(f"data: {json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': result})}\n\n".encode())
            self.wfile.flush()

        def update(t: dict, status: dict) -> None:
            ended = status["state"] in A2A_TERMINAL
            if v03:
                emit({"kind": "status-update", "taskId": t["id"], "contextId": t["contextId"],
                      "status": a2a_v03(status, "status"), "final": ended})
            else:
                emit({"statusUpdate": {"taskId": t["id"], "contextId": t["contextId"], "status": status}})
        try:
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self._security_headers()
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            emit(a2a_v03(task, "task") if v03 else {"task": task})
            told = {m["messageId"] for m in task.get("history") or [] if m["role"] == "ROLE_AGENT"}
            state, ping = task["status"]["state"], time.monotonic()
            deadline = ping + A2A_STREAM_MAX
            while state not in A2A_TERMINAL and time.monotonic() < deadline:
                with hub.cond:
                    seen = hub.version
                looked = time.monotonic()
                while hub.version == seen and time.monotonic() - looked < A2A_LOOK:
                    if self._gone():
                        return
                    with hub.cond:
                        hub.cond.wait_for(lambda: hub.version != seen, timeout=WAIT_LOOK)
                if self._revoked() or hub.closed.is_set():
                    return
                t = a2a_task(task["id"], caller)
                if t is None:
                    return
                new = [m for m in t.get("history") or [] if m["role"] == "ROLE_AGENT" and m["messageId"] not in told]
                told.update(m["messageId"] for m in new)
                moved = t["status"]["state"] != state or t["status"]["state"] in A2A_TERMINAL
                said = (t["status"].get("message") or {}).get("messageId")
                for m in new:  # each new reply, as it came; the one a change of state carries, once
                    if not (moved and m["messageId"] == said):
                        update(t, {"state": "TASK_STATE_WORKING", "timestamp": t["status"]["timestamp"], "message": m})
                        ping = time.monotonic()
                if moved:
                    state = t["status"]["state"]
                    update(t, t["status"])
                    ping = time.monotonic()
                elif time.monotonic() - ping >= PING_EVERY:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    ping = time.monotonic()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            console.detail(SRC, "stream closed", route="/api/a2a", who=self.who, s=round(_clock() - opened, 1))
            self.waits.release()


def _kept_take(path: str) -> None:
    """The user's Keep on an image of a shortlist: the outcome the decision model's pick over its
    batch is graded by (decide.kept_image, #1722); nothing when no decision had it. Never fails
    the message: the ledger is a measurement."""
    try:
        from . import decide
        decide.kept_image(path)
    except Exception as e:  # noqa: BLE001 — a ledger write must never cost the user's message
        console.detail(SRC, "a kept image wasn't recorded for the decision model", why=console.err(e))


def config_stamp() -> tuple | None:
    """chat.json's (mtime_ns, size, inode), None when it is missing: a change rereads `hosts`."""
    try:
        st = config_path().stat()
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size, st.st_ino


def plan() -> dict:
    """Where to listen and which Host names to answer: {"binds": [BIND], "hosts" (None: any)}.
    Localhost only (#1616, 2026-11-27): a tunnel or proxy of the user's own points at it, and
    passes its name as the Host, which chat.json's `hosts` adds (`*` for any)."""
    extra = [h.lower() for h in settings().get("hosts") or []]
    return {"binds": [BIND], "hosts": None if "*" in extra else set(LOCAL_NAMES) | set(extra)}


class _Server(ThreadingHTTPServer):
    def server_bind(self):
        # HTTPServer's own also looks the address's host name up (socket.getfqdn), which nothing
        # here reads: on macOS that lookup stalled the start past wb server on's wait (#236)
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address):
        """A request's handler raised: socketserver's own words on stderr (serve.log, the journal),
        as before but for a credential's shape in the traceback (an exception quotes what it
        choked on: the keyhole's note, 2026-11-23), and in the operator's log the exception's type
        and the route at normal, the traceback at verbose alone, each line as text from outside.
        A client that hung up mid-answer is no error: its line is verbose."""
        import traceback
        kind = sys.exc_info()[0]
        text = traceback.format_exc()
        try:
            print("-" * 40, file=sys.stderr)
            print("Exception occurred during processing of request from", client_address, file=sys.stderr)
            sys.stderr.write(console.scrub(text))
            print("-" * 40, file=sys.stderr, flush=True)
        except (OSError, ValueError):  # stderr closed under a detached server: the log still gets it
            pass
        h = getattr(_HANDLING, "handler", None)
        method, route, who = (h._method(), h._route(), h.who) if h is not None else ("?", "?", None)
        name = kind.__name__ if kind else "?"
        gone = kind is not None and issubclass(kind, (ConnectionError, TimeoutError))
        (console.detail if gone else console.say)(
            SRC, "a client hung up mid-answer" if gone else "a request failed", error=name, method=method,
            route=route, who=who)
        if not gone and console.verbose():
            for line in text.splitlines()[-TRACEBACK_LINES:]:
                if said := console.foreign(line, 300):
                    console.detail(SRC, f"| {said}")


def make_servers(port: int) -> tuple[list[ThreadingHTTPServer], dict]:
    """The server on 127.0.0.1 (plan's), in a list."""
    stamp = config_stamp()  # before the read: a change between them is read again
    p = plan()
    handler = type("ChatHandler", (Handler,), {
        "hosts": p["hosts"], "hosts_seen": stamp, "secret": token(), "hub": Hub(),
        "streams": threading.BoundedSemaphore(MAX_STREAMS), "waits": threading.BoundedSemaphore(MAX_WAITS),
        "sends": RateLimit(AGENT_SENDS_PER_MIN), "top": TopFeed(), "logfeed": ConsoleFeed(),
        "quiet": Quiet(REFUSED_EVERY)})
    servers = []
    for addr in p["binds"]:
        try:
            srv = _Server((addr, port), handler)
        except OSError as e:  # one line, not a traceback (the 2026-11-16 audit)
            for s in servers:
                s.server_close()
            why = (f"the port is taken: another wb server serve ({service_hint('status')}) or another "
                   "program; wb server on <port> picks another" if e.errno == errno.EADDRINUSE else e.strerror or str(e))
            raise RuntimeError(f"can't listen on {addr}:{port}: {why}") from None
        srv.daemon_threads = True
        servers.append(srv)
    return servers, p


def _stopping(signum, frame) -> None:
    """SIGTERM (`wb server off`'s and a unit's stop) or SIGHUP: one line in the operator's log,
    then the signal's own end, as before it had a handler (the same exit status for whoever
    waits: systemd, a test, wb's restart). Until 2026-12-06 a server that was stopped said so
    nowhere, and a stop read like a crash."""
    try:
        name = signal.Signals(signum).name
    except ValueError:
        name = str(signum)
    console.say(SRC, "stopped", reason=name, up=f"{max(0, round(store.now() - _BORN.get('since', store.now())))}s")
    signal.signal(signum, signal.SIG_DFL)
    os.kill(os.getpid(), signum)


def serve(port: int, say=print) -> None:
    global _serving
    from . import __version__
    _serving = True  # before the Hub's thread starts (make_servers): its own lines are a server's alone
    try:
        servers, p = make_servers(port)
    except ConfigError as e:  # exit 78 in cli: the unit stops for good, and its journal alone said why
        console.say(SRC, "not started: chat.json can't be followed", file=console.where(config_path()),
                    why=console.foreign(e, 300))
        raise
    except RuntimeError as e:  # the port taken, an address not here, a token file it can't use
        console.say(SRC, "not started", port=port, why=console.foreign(e, 300))
        raise
    # the port it runs on, for `wb server url` and the pane's link: they asked without one and got
    # the default, wrong for a server on the free port the CLI advises (#349, the audit of 1.4)
    store.write_json(chat_dir() / "port.json", {"port": servers[0].server_address[1] if servers
                                                else port, "pid": os.getpid(),
                                                "start": _started(os.getpid())})
    for srv in servers[1:]:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    if threading.current_thread() is threading.main_thread():  # a signal's handler is the main thread's alone
        for sig in (signal.SIGTERM, signal.SIGHUP):  # before the start is said: a stop at once is a line too
            if signal.getsignal(sig) == signal.SIG_DFL:  # never over another's, nor one ignored (nohup)
                signal.signal(sig, _stopping)
    # in the log first, in every way it runs: under launchd the prints below go nowhere
    born(servers[0].server_address[1] if servers else port)
    console.say(SRC, "started", version=__version__, port=_BORN["port"], kept_by=kept_by(),
                hosts="any" if p["hosts"] is None else len(p["hosts"]))
    say(f"web chat on {', '.join(f'{s.server_address[0]}:{port}' for s in servers)}")
    if p["hosts"] is None:
        say("answering to any host name (hosts: *): the token is the only lock")
        console.say(SRC, "answering to any host name (hosts: *): the token is the only lock")
    def restart(why: str):  # the same command again, in this process: systemd and launchd see
        say(why)            # no exit, and a server wb server on started has no supervisor to rerun it
        # written before: nothing after an exec runs, and the new code's `started` follows it
        console.say(SRC, "reloading onto new code", version=__version__)
        try:
            os.execv(sys.executable, [sys.executable, *sys.orig_argv[1:]])
        except OSError as e:  # an interpreter moved under it: this server goes on, on the old code
            console.say(SRC, "the reload failed: still on the old code", why=console.err(e))
            raise
    def move(new: Path):  # OpenCode installed a newer generation beside this one's (#1525)
        say(f"a newer workbench is installed at {new}: restarting from it")
        console.say(SRC, "reloading from a newer install", version=__version__, root=console.where(new))
        try:
            os.chdir(new)
            os.execv(sys.executable, serve_argv(new))
        except OSError as e:
            console.say(SRC, "the reload failed: still on the old code", why=console.err(e))
            raise
    threading.Thread(target=watch_code, args=(
        lambda: restart("the web chat's code changed: restarting with it"),),
        kwargs={"move": move}, daemon=True).start()
    threading.Thread(target=Pusher(servers[0].RequestHandlerClass.hub).run, daemon=True).start()
    from . import headless  # turns a restart cut are said and ended, at the start and each minute (#1748)
    threading.Thread(target=headless.recover_loop, daemon=True).start()
    try:
        servers[0].serve_forever()
    except KeyboardInterrupt:  # Ctrl-C where it was typed
        console.say(SRC, "stopped", reason="interrupted",
                    up=f"{max(0, round(store.now() - _BORN.get('since', store.now())))}s")
        raise
    except BaseException as e:  # whatever else ends it: the reason, then as before
        console.say(SRC, "stopped", reason=console.err(e))
        raise
    console.say(SRC, "stopped", reason="shut down")  # serve_forever came back: its shutdown() was called


def _stamp(d: Path) -> tuple:
    return tuple(sorted((f.name, f.stat().st_mtime_ns, f.stat().st_size) for f in d.glob("*.py")))


def code_stamp() -> tuple:
    return _stamp(Path(__file__).parent)


def newer_generation(root: Path | None = None) -> Path | None:
    """The newest generation of OpenCode's Git install when ``root`` (this package's, by default)
    is an older one of the same key: `<cache>/<key>/<n>/node_modules/opencode-workbench`, the
    highest `<n>` not `<n>.rejected` that holds this package and its bin/wb. None for the newest,
    and for a root outside OpenCode's cache (a clone, Claude Code's marketplace clone: updated in
    place, which code_stamp sees). A new commit there is a new directory beside the old, and a
    server started from one served its page and Settings until OpenCode removed it, then exited
    restarting into the missing bin/wb (#1525, 2026-11-26)."""
    from . import ocplugin  # only here: the server needs it for this alone
    root = root or Path(__file__).resolve().parent.parent
    mine = root.parent.parent.name
    if root.parent.name != "node_modules" or not mine.isdigit() or not ocplugin.runs_from_cache(root):
        return None
    key = root.parent.parent.parent
    try:
        names = os.listdir(key)
    except OSError:
        return None
    for g in sorted((n for n in names if n.isdigit() and f"{n}.rejected" not in names), key=int, reverse=True):
        d = key / g / "node_modules" / root.name
        if ocplugin.is_copy(d) and (d / "bin" / "wb").is_file():
            return d if int(g) > int(mine) else None
    return None


def serve_argv(root: Path) -> list[str]:
    """This server's command run from ``root``'s bin/wb: another generation's (#1525)."""
    return [sys.executable, "-X", "utf8", str(root / "bin" / "wb"), *sys.argv[1:]]


def watch_code(restart, every: float = RELOAD_EVERY, move=None, root: Path | None = None) -> None:
    """Restart once the package's code has changed and settled (a pull writes files one by one):
    a server left running across an update served the new page from old code for days, and no
    doc's `systemctl --user restart wb-chat` was ever run (2026-11-18). With ``move``, a server
    run from an older generation of OpenCode's install (newer_generation of ``root``) calls
    ``move(<the newest's root>)`` once that one has settled too (#1525)."""
    first = prev = code_stamp()
    seen = None
    while True:
        time.sleep(every)
        if move is not None:
            new = newer_generation(root)
            try:
                mark = (new, _stamp(new / "workbench")) if new else None
            except OSError:  # mid-install, or collected
                mark = None
            if mark is not None and mark == seen:
                return move(new)
            seen = mark
        try:
            now = code_stamp()
        except OSError:  # a file mid-replace
            continue
        if now != first and now == prev:
            return restart()
        prev = now


def _valid_port(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 65535


def chosen_port() -> int:
    """The user's port: the one `wb server on <port>` kept in chat/switch.json `port`, else PORT. The
    server (`wb server serve` with no --port, as the service runs it) and the link take it (#1616)."""
    doc = store.read_json(chat_dir() / "switch.json", None)
    v = doc.get("port") if isinstance(doc, dict) else None
    return v if _valid_port(v) else PORT


def set_port(port: int) -> None:
    """Keep ``port`` as the user's (chosen_port), beside the switch."""
    doc = store.read_json(chat_dir() / "switch.json", None)
    doc = doc if isinstance(doc, dict) else {"on": True, "v": SWITCH_V}
    store.write_json(chat_dir() / "switch.json", {**doc, "port": int(port)})
    if doc.get("port") != int(port):
        console.say(SRC, "the user's port", port=int(port), was=doc.get("port"), by=ran_by())


def port() -> int:
    """The port the running server recorded (chat/port.json), else the user's (chosen_port) once
    they chose one, else the one `wb server on` last started a server on (chat/serve.pid: gone after
    a reboot or a crash, it comes back there, #449), else PORT: so a command or the pane that names
    no port finds a server started on another (#349, the audit of 1.4)."""
    st = store.read_json(chat_dir() / "port.json", None) or {}
    if isinstance(st.get("port"), int) and st.get("pid") and _alive(st["pid"], st.get("start")):
        return st["port"]
    doc = store.read_json(chat_dir() / "switch.json", None)
    if isinstance(doc, dict) and _valid_port(doc.get("port")):
        return doc["port"]
    started = (store.read_json(chat_dir() / "serve.pid", None) or {}).get("port")
    return started if isinstance(started, int) else PORT


def url(port: int) -> str:
    """The one link to open: localhost, the token in the fragment. Reaching it from another
    device is a tunnel or proxy of the user's own to localhost: they change the host in the link."""
    return f"http://localhost:{port}/#token={token()}"
