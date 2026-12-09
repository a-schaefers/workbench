"""Headless threads (#1710, 2026-12-03): work an outside agent sends, with no session open, runs in
a resumable orchestrator conversation of its own.

Before it, with no driver listening the shipped agent clients refused, and a raw send waited
MESSAGE_EXPIRE (6 h) for a session that might never open; the only headless driver was `wb
schedule`'s. Now a token the user lets dispatch (`wb server token add <name> --dispatch`, never an
agent, never from a model's shell) that names a project with no live conversation opens one here
(chat.headless_thread, from chat.route): a roster thread `headless`, `by` the token, with no `pid`
(a host's registration always names its process: chat.dispatched), whose session id wb picks, so
the thread exists before its first turn and `resume` opens it at once. The web app's New chat
(#1713, chat.new_chat) opens one the same way for the user, `by: "user"`, its first prompt saying so.

- **One writer.** A thread's turns run one at a time, in one detached `python -m workbench.headless
  <thread>` (wb's own child, `turn.json` its pid and start), under the thread's `turn.lock`:
  `start` spawns it unless one runs; it takes every message waiting for the thread, runs one turn
  with them, and takes the next batch, so a message sent mid-turn is drained when the turn ends;
  with none left it removes `turn.json` under the lock and exits. A message held for a headless
  thread never enters open.json (chat.send `held`), so no host delivers it too.
- **Claude Code:** `claude -p --session-id <uuid>` for the first turn, `--resume <uuid>` after, with
  the schedule's tool set and `--permission-mode dontAsk`: what isn't allowed is refused, never
  asked; never bypass or accept-all.
- **OpenCode:** on OpenCode's background service (#1748's PR 4: a session wb names, the user's
  `opencode -s` sees its turns live), else `opencode run --standalone --agent workbench --session
  <ses_ id> -m <model>`; the schedule's deny-first rules either way, never `--auto`. Off when the
  orchestrator model is local (routes.json's driver pin, else the Workbench agent's model, else
  OpenCode's `model`): no second orchestrator on the GPU, so a GPU-only user never starts one.
- An agent's request is never the user's yes: under `WB_HEADLESS`, or on the service by the turn's
  session in index.json (store.unattended, #1810), what only the user decides fails closed at any
  Asking first level (#1762: a role, the cap, an API `--model`, a setting, an Asking line; #1817: a
  schedule added or removed), and nothing merges: `wb accept --merge` is refused, and a plain accept
  never merges on the user's standing word (#1761).
- **Spend:** each turn's row in `turns.jsonl` (the driver's own figure: Claude's `total_cost_usd`,
  OpenCode's priced steps) is the thread's spend, shown per thread, outside `day_usd`.
- The turn's final text is the reply to the messages it took that it didn't answer itself
  (`auto`), then a turn end, so an agent waiting (GET /api/wait) gets its answer and `done`.
"""
from __future__ import annotations

import contextlib
import json
import re
import os
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from . import chat, console, permit, schedule, store

DIR = "headless"         # chat/headless/<thread, ':' as '-'>/: turn.json, turn.lock, turns.jsonl, turn.log
DRIVERS = ("claude", "opencode", "agy")
TURN_HOURS = schedule.FIRE_HOURS  # one turn's driver is stopped past this
IDLE_HOURS = 24          # a headless thread no turn ran in this long takes no project's send: a new one opens
ENV = "WB_HEADLESS"      # a headless turn's thread: no merge under it (store.unattended)
TITLE = "from {name}"    # its roster title (the plan: "labelled from <agent>")
FIRST = """\
A headless workbench conversation in {repo}: {source}, and nobody is at a terminal ({how}). {first} \
In it, follow the section *Headless: a conversation an agent opened*. You may run wb commands and \
read files, nothing else; what isn't allowed is refused (or asked on the web app, and refused when \
nobody answers): carry on without it and say what you skipped.

"""
SOURCE = "{who} wrote the message(s) below through the web chat's API"
# a conversation the user started from the web app's New chat (#1713): `by` the user
SOURCE_WEB = "the user started it from the web app (New chat) and wrote the message(s) below"
HOW = {"claude": "Claude Code runs headless: claude -p", "opencode": "OpenCode runs headless: opencode run",
       "agy": "Antigravity CLI runs headless: agy -p",
       # on OpenCode's background service (#1748): no `opencode run`, the private run of 2026-12-03 found
       # the line above in such a session; a TUI may show it live and take it over
       "service": "OpenCode's background service runs it, and a terminal may show it live"}
# a project wb made for this conversation (#1748, chat.route): its instructions come first
NEW_PROJECT = """\
This project is new: wb made it, empty, for this conversation. First write its CLAUDE.md (what it \
is, how to build and test it, its conventions) with `wb init . --claude-md - <<'EOF'`, the text, then \
`EOF`; then hand the work to tasks.

"""
# the turn before this one was cut off (#1748: a restart, or its process died; recover)
CUT = """\
Your last turn in this conversation was cut off ({why}){doing} and never finished; nothing re-ran. \
What it had been asked:

{said}

"""
# what an interrupt stopped (kill, `wb chat interrupt`): {told, acked, ts}, the next turn's line
# (chat.stopped_note), first in its prompt, once (the stop note's first review, 2026-12-05); written
# only while wb runs the conversation, and never said once a terminal took it since (_held_since)
STOPPED_FILE = "stopped.json"
FIRST_CLAUDE = "First read the /workbench skill, {skill}, and its reference/driving.md."
B62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"

# The operator's log (console.py, the design of 2026-12-06), src `headless`. Normal: a conversation
# opened or handed over, its driver's start and exit, each turn's start and end (thread, driver,
# host, outcome, exit, seconds), each refusal, each child that failed, timed out or could not
# start. Verbose: each child at its choke point (_child), each decision with its inputs as ids,
# names and counts, and what a poll sees when that changes (_news; a failure a loop meets again
# every pass is one line while it lasts, too). Never a message, a title, a prompt or anything a
# driver or a service printed: a turn's `why` may quote them, so a line's `why` is only ever wb's
# own sentence (unavailable's, opencode_host's, a stop's word), and an ask's exception its type.
# This process's own stdout and stderr are turn.log and its turn's stdout is EVENTS, a parsed
# protocol: the log is a file, and nothing here prints.
SRC = "headless"
_tick = time.monotonic  # the log's own clock, bound at import: a test that patches time.monotonic
#                         with a list of answers must not find a line taking one (console._clock's rule)
_SEEN: dict = {}        # a probe's last outcome, by what it asked (_news)
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/#@+\-\[\]]{0,119}")  # a thread, a session, a model, a tool, a card


def _name(v) -> str | None:
    """``v`` fit for a line as a name: as it is when it is one word of a name's characters, else
    its size alone (`<N chars>`: a caller's free text never reaches the log as a name); None for
    none, which a line leaves out."""
    if v is None or v == "":
        return None
    s = v if isinstance(v, str) else str(v)
    return s if NAME.fullmatch(s) else console.elide(s)


def _ms(began: float) -> int:
    return round((_tick() - began) * 1000)


def _news(key, how) -> bool:
    """Whether outcome ``how`` of ``key`` is news: its first, or another than its last. What a loop
    asks every pass (a service turn's every POLL_S, recover's every RECOVER_S, the page's `tmux
    has-session` for each state it builds) says a line when what it sees changes, never per pass."""
    if _SEEN.get(key) == how:
        return False
    if len(_SEEN) > 512:
        _SEEN.clear()
    _SEEN[key] = how
    return True


def _shown(argv) -> list:
    """``argv`` for console.argv with the word after `-d`, `--data` or `--title` elided already: a
    request's body (`opencode api session.prompt -d` is the turn's prompt), and `-d` is none of
    the flags console.argv reads as text for opencode; a title that is one word shaped like a flag
    (a New chat whose first message is `--help`), which console.argv reads as the next flag and
    wrote as it was (its review, 2026-12-06). Only up to a bare `--`: what follows is the prompt,
    console.argv's to cut whole."""
    out, hide, rest = [], False, False
    for w in argv:
        if hide:  # a flag's value, whatever it looks like (`--`, another flag)
            out.append(console.elide(w))
            hide = False
            continue
        rest = rest or w == "--"
        out.append(w)
        hide = not rest and w in ("-d", "--data", "--title")
    return out


def _child(argv, began: float, exit=None, e: BaseException | None = None, probe=None, answer: bool = False) -> None:
    """One child at its choke point, for the log. Verbose: its command line (console.argv: no
    prompt after `--`, no title, no body, no environment), its exit and ms. Normal: one that could
    not start or timed out, and one that exited non-zero unless that is its answer (``answer``: a
    read the caller takes a refusal from). ``probe``: the key of a call some loop repeats, said
    only when its outcome changes (_news). Never what it printed. Nothing here may fail the call
    it reports."""
    try:
        how = type(e).__name__ if e is not None else exit
        if probe is not None and not _news(probe, how):
            return
        failed = e is not None or (not answer and exit not in (0, None))
        if not failed and not console.verbose():
            return
        line = console.argv(argv)
        if failed:
            console.say(SRC, f"child failed: {line}", exit=exit, ms=_ms(began),
                        err=console.err(e) if e is not None else None)
        else:
            console.detail(SRC, line, exit=exit, ms=_ms(began))
    except Exception:  # noqa: BLE001
        pass


def _said(e: BaseException) -> str:
    """An exception as a turn's `why` or host.json's may quote it: a timed-out or failed child's
    without its command line, any other's own words with the credentials out. `str()` of a
    TimeoutExpired is the whole argv: `opencode api session.prompt -d <the prompt>` went into
    turns.jsonl and the reply to the sender, `tmux new-session … --append-system-prompt <text>`
    into host.json (found for the operator's log, 2026-12-06)."""
    if isinstance(e, subprocess.TimeoutExpired):
        return f"timed out after {e.timeout:g} s"
    if isinstance(e, subprocess.CalledProcessError):
        return f"exit {e.returncode}"
    return console.scrub(str(e))


def thread_dir(tid: str) -> Path:
    return chat.chat_dir() / DIR / tid.replace(":", "-")


CUT_FILE = "interrupted.json"  # a turn a restart cut, quoted by the next (recover writes it)
END_FILE = "end.json"          # a sandboxed turn's journaled end (_close), its backing task's


def words_dir(t: dict) -> Path:
    """Where conversation ``t``'s per-turn files that hold its words go: a cut turn's quoted
    messages (CUT_FILE), a turn's journaled end and answer (END_FILE), a failed turn's `why`
    (OpenCode's own error text). thread_dir; for a sandboxed conversation (Phase 4) its backing
    task's directory, never chat/headless/<thread>/, where those words sat outside the two places
    the conversation's text may be (the reach review, 2026-12-07)."""
    if chat.sandboxed(t):
        d = store.sandbox_dir() / store.sandbox_name(t["thread"])
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        return d
    return thread_dir(t["thread"])


def _own(t) -> dict:
    """What wb's own reply into thread ``t`` passes chat.reply: `own=True` into a sandboxed
    conversation (Phase 4, 2026-12-07), whose rows chat.send takes from wb's turn alone
    (chat.SANDBOX_OWN: any other writer is refused, and an unmarked reply raised and was lost);
    nothing into any other, so a row never carries it as a field."""
    return {"own": True} if t and chat.sandboxed(t) else {}


def pick_driver(given: str | None) -> str:
    """`wb server token add --dispatch`'s driver: --driver, else the one on this PATH (Claude Code
    when both are), as a schedule's (schedule.pick_driver)."""
    return given or next((d for d in DRIVERS if shutil.which(d)), "opencode")


def opencode_model() -> str:
    """The model an OpenCode headless turn runs on: routes.json's driver pin, else the Workbench
    agent's own `model` in the user's OpenCode config, else its `model`; "" for none."""
    from . import models, routes
    try:
        pin = routes.read().get("driver") or ""
        _SEEN.pop(("routes",), None)
    except routes.RoutesError as e:  # no pin, as before
        pin = ""
        if console.verbose() and _news(("routes",), said := console.err(e)):  # asked for every list of the page
            console.detail(SRC, "routes.json couldn't be read: no driver pin", err=said)
    if isinstance(pin, str) and pin and pin != routes.DRIVER_SESSION:
        return pin
    cfg = models.read_config()
    for key in ("agents", "agent"):
        entry = (cfg.get(key) if isinstance(cfg.get(key), dict) else {}).get(schedule.FIRE_AGENT)
        if isinstance(entry, dict) and isinstance(entry.get("model"), str) and entry["model"]:
            return entry["model"]
    return cfg["model"] if isinstance(cfg.get("model"), str) else ""


def installed(driver: str) -> bool:
    """Whether ``driver``'s binary is found here (the web app's New chat lists only those, #1713)."""
    return (bool(shutil.which("claude")) if driver == "claude"
            else bool(schedule._opencode_bin()) if driver == "opencode"
            else bool(shutil.which("agy")) if driver == "agy"
            else False)


def unavailable(driver: str, model: str | None = None) -> str:
    """Why a headless turn can't run on ``driver`` here, else "": its binary isn't found, or
    OpenCode's orchestrator model is unnamed or local (no second orchestrator on the GPU).
    ``model``: the one the turn runs (the conversation's setting, driver_args), judged in place of
    opencode_model(): a GPU model set through POST /api/driver ran outside any lease, and an API
    one set over a local pin was refused (the driver's second review, 2026-12-05)."""
    from . import models
    if driver == "claude":
        return "" if shutil.which("claude") else "claude (Claude Code) isn't on this PATH"
    if driver == "agy":
        return "" if shutil.which("agy") else "agy (Antigravity CLI) isn't on this PATH"
    if driver != "opencode":
        return f"no driver {driver!r}"
    if not schedule._opencode_bin():
        return "opencode isn't on this PATH"
    m = model if model is not None else opencode_model()
    if not m:
        return "OpenCode names no model for the Workbench agent (its `model`, or wb route driver)"
    if models.gpu_side(m.split("#", 1)[0]):
        return f"the orchestrator model {m} is local: a headless conversation would be a second orchestrator on the GPU"
    return ""


def _opencode_id() -> str:
    """A new OpenCode session id, as OpenCode makes one (an ascending `ses_` id: 6 bytes of the
    time, then 14 base62): `opencode run --session` creates it when it doesn't exist."""
    now = int(time.time() * 1000) * 0x1000
    return "ses_" + bytes((now >> (40 - 8 * i)) & 0xFF for i in range(6)).hex() \
        + "".join(secrets.choice(B62) for _ in range(14))


def _profile_on_opencode(name: str) -> bool:
    """Whether sandbox profile ``name``'s turns run on OpenCode (sandbox.needs_opencode): not on
    the Claude Code subscription (#1895), whose turns need only `claude`. A profile that can't be
    read: True, and the turn's own refusal names why."""
    from . import profiles, sandbox
    try:
        return sandbox.needs_opencode(profiles.load(name))
    except Exception:  # noqa: BLE001 profiles.load's errors: the turn's refusal names them
        return True


def open_thread(repo: str, name: str, rec: dict, title: str | None = None, created: bool = False) -> dict | None:
    """A new headless conversation in ``repo`` for token ``name`` (its chat-agents.json entry
    ``rec``: `dispatch`, `driver`), or for the user (``name`` "user", reserved: no token's; the web
    app's New chat, #1713, ``title`` its first words), as chat.threads folds it; None when its
    driver can't run here (unavailable). ``created``: wb made the project for it (#1748: chat.route, its first turn
    writes its CLAUDE.md). ``rec`` `profile` (Phase 4, 2026-12-07: POST thread/new's, the API
    checked it with profiles.ready): a sandboxed conversation on OpenCode, its title the fixed
    "sandbox: <profile>" (never anyone's words), `opened_via` the delegate that opened it (``rec``
    `via`, its token's fingerprint `opened_key` from ``rec`` `via_key`), its backing task made
    (sandbox.backing), and never in index.json: no shell of its
    agent ever calls wb. unavailable() judges the orchestrator's model, which a sandbox never
    runs on (its turns run on its profile's role: sandbox.turn), so only the binary is asked."""
    profile = rec.get("profile") if isinstance(rec.get("profile"), str) and rec.get("profile") else ""
    driver = "opencode" if profile else rec.get("driver") if rec.get("driver") in DRIVERS else "claude"
    if profile and not schedule._opencode_bin() and _profile_on_opencode(profile):
        console.say(SRC, "conversation not opened: its driver can't run here", driver=driver, by=_name(name),
                    why="opencode isn't on this PATH", profile=_name(profile))
        return None
    if not profile and (why := unavailable(driver)):
        # wb's own sentence (a binary not found, a model's id): no caller's text in it
        console.say(SRC, "conversation not opened: its driver can't run here", driver=driver, by=_name(name), why=why)
        return None
    session = str(uuid.uuid4()) if driver in ("claude", "agy") else _opencode_id()
    tid = f"{driver}:{session}"
    if profile:
        from . import sandbox
        title = sandbox.TITLE.format(profile=profile)
        sandbox.backing({"thread": tid}, profile)  # before its row: a listed sandbox always has one
    via = rec.get("via") if profile and isinstance(rec.get("via"), str) else None
    # the delegate TOKEN that opened it (chat.delegate_key), not its name alone: a name revoked and
    # added again reached the old one's conversations (the reach review, 2026-12-07)
    key = rec.get("via_key") if via and isinstance(rec.get("via_key"), str) else None
    chat._thread_row("open", tid, {"driver": driver, "session": session, "machine": store.machine(), "cwd": repo,
                                   "repo": chat._repo(repo) or repo, "title": title or TITLE.format(name=name),
                                   "headless": True, "by": name, "dispatch": name, "created": created,
                                   **({"profile": profile, "opened_via": via, "opened_key": key} if profile else {})})
    t = chat.thread_record(tid)
    index_put(t)
    console.say(SRC, "conversation opened", thread=tid, driver=driver, by=_name(name), repo=console.where(repo),
                created=created or None, profile=_name(profile), via=_name(via))
    return t


# Lineage (#1748, 2026-12-03). A conversation wb opened for a token stays that token's whoever hosts
# it: `dispatch: <token>` (THREAD_FIELDS, never the process's), so a terminal that took it over and
# exited hands it back (chat.dispatched), and the token's next message, a day later too, carries the
# same conversation on (chat.route). wb writes the hand-back as a `dispatch` row (redispatch), so the
# roster says who hosts it. Its identity outside wb's own turn: OpenCode's background service runs a
# session's shell in the service's environment, where WB_HEADLESS never arrives (E10), but every
# shell names its session (OPENCODE_SESSION_ID, as Claude Code's CLAUDE_CODE_SESSION_ID), so
# chat/headless/index.json maps each such session to its thread (caller_thread).
INDEX = "index.json"     # chat/headless/index.json: {session: {thread, repo, by, title, created?}}


def index_put(t: dict | None) -> None:
    """Thread ``t``'s sessions into index.json (atomically, under its lock). Never a sandboxed
    conversation's (Phase 4): index.json names a driver session's thread for a shell that calls
    wb (caller_thread), and its agent has no shell."""
    if not t or chat.sandboxed(t):
        return
    at = chat.chat_dir() / DIR / INDEX
    at.parent.mkdir(parents=True, exist_ok=True)
    row = {"thread": t["thread"], "repo": chat._where(t), "by": t.get("dispatch") or t.get("by") or "",
           "title": t.get("title") or "", **({"created": True} if t.get("created") else {})}
    with store.locked(at.with_name(INDEX + ".lock")):
        cur = store.read_json(at, {})
        cur = cur if isinstance(cur, dict) else {}
        new = {**cur, **{s: row for s in t.get("sessions") or [t["session"]] if isinstance(s, str)}}
        if new != cur:
            store.write_json(at, new)


def caller_thread(environ=None) -> dict | None:
    """The headless conversation wb runs that the caller is a turn of, else None: WB_HEADLESS (wb's
    own turn), else the caller's driver session (CLAUDE_CODE_SESSION_ID, else OPENCODE_SESSION_ID,
    else agy_session; never an agent's, under WB_TASK) found in index.json for a thread wb hosts
    (chat.dispatched), so a turn on OpenCode's service, where WB_HEADLESS can't reach, is known too."""
    env = os.environ if environ is None else environ
    if env.get("WB_TASK"):
        return None
    if tid := env.get(ENV):
        return chat.thread_record(tid) or {"thread": tid}
    sid = env.get("CLAUDE_CODE_SESSION_ID") or env.get("OPENCODE_SESSION_ID") or store.agy_session(env)
    if not sid:
        return None
    row = store.read_json(chat.chat_dir() / DIR / INDEX, {})
    hit = row.get(sid) if isinstance(row, dict) else None
    if (not isinstance(hit, dict) and isinstance(row, dict) and row
            and not env.get("CLAUDE_CODE_SESSION_ID") and env.get("OPENCODE_SESSION_ID")):
        # a subagent's shell (OpenCode's task tool) names its own session, never the turn's: its
        # root by the beats is (store.opencode_root, #1477), so the turn's subagent is the turn (#1810)
        hit = row.get(store.opencode_root(sid))
    t = chat.thread_record(hit.get("thread")) if isinstance(hit, dict) else None
    return t if chat.dispatched(t) else None


def redispatch(tid: str, now: bool = False) -> dict | None:
    """wb runs thread ``tid`` again (#1748): a `dispatch` row when its fold still names a host that
    has gone (a terminal that exited, a stand-by past STANDBY_GRACE; ``now``: an attach that opened
    no driver, #2042), written under its turn.lock; the thread as it folds after, None when it
    isn't one wb runs (chat.dispatched)."""
    d = thread_dir(tid)
    d.mkdir(parents=True, exist_ok=True)
    with store.locked(d / "turn.lock"):
        t = chat.thread_record(tid)
        own = (isinstance(t, dict) and t.get("state", "on") != "closed"
               and bool(t.get("dispatch") or t.get("headless"))) if now else chat.dispatched(t)
        if not own:
            return None
        back = bool(t.get("pid") or t.get("state") != "on" or not t.get("headless"))
        if back:
            chat._thread_row("dispatch", tid, {k: t.get(k) for k in chat.THREAD_FIELDS
                                               if k not in ("follows", *chat.HOST_FIELDS)}
                             | {"driver": t["driver"], "headless": True})
            t = chat.thread_record(tid)
        index_put(t)
    if back:  # said outside the lock
        console.say(SRC, "conversation is wb's to run again: its host has gone", thread=_name(tid))
    return t


def running(tid: str) -> bool:
    """Whether a turn of thread ``tid``'s runs now (turn.json's pid and start, or its turn's own
    process: _live)."""
    cur = store.read_json(thread_dir(tid) / "turn.json", None)
    return isinstance(cur, dict) and _live(cur)


# turn.json's driver fields, written once by start; every other field is one turn's, written anew
# for each batch (drive: `ids`, `turn_ts`, `child`, `host`, `since_ms`, `asking`, `end`). A second
# batch kept the first's: a driver killed before its next prompt left recover the first batch's ids
# and `since_ms`, and it read the first turn's answer as the second's (#1802, 2026-12-04)
DRIVER_FIELDS = ("pid", "start", "ts", "boot", "pgid")


def _fresh(cur: dict, **turn) -> dict:
    return {**{k: cur[k] for k in DRIVER_FIELDS if k in cur}, **turn}


def _live(cur: dict) -> bool:
    """Whether turn.json ``cur``'s turn runs: its driver, or the driver's turn (`claude -p` or
    `opencode run`, `child`, a session of its own) outliving it. Only the driver's was read: a
    driver killed alone left its turn running and paying while recover said "nothing re-ran" and the
    next message started a second turn beside it (#1801, 2026-12-04)."""
    if chat._alive(cur.get("pid"), cur.get("start")):
        return True
    # a sandboxed turn's OpenCode server (`serve`, Phase 4) as its client: a server the driver's
    # death left running would run the model on (the 2026-12-07 probe: killing the client alone
    # never stops the server's turn)
    return cur.get("boot") in (None, store.boot_id()) and any(
        isinstance(cur.get(k), int) and chat._alive(cur[k], cur.get(f"{k}_start")) for k in ("child", "serve"))


def last_active(tid: str) -> float:
    """When thread ``tid`` last ran a turn (its ledger's last write), 0 for never."""
    try:
        return (thread_dir(tid) / "turns.jsonl").stat().st_mtime
    except OSError:
        return 0.0


def turns(tid: str) -> list[dict]:
    """Thread ``tid``'s turns, oldest first (turns.jsonl)."""
    return [r for r in store.read_jsonl(thread_dir(tid) / "turns.jsonl")[0] if isinstance(r, dict)]


def spend(tid: str) -> float:
    """What thread ``tid``'s turns cost, in USD, as each driver priced them: spend, outside the
    day cap. A sandboxed conversation's API turns (`metered`, Phase 4) are its backing task's
    meter's, booked in spend-api.jsonl under the day cap: those rows' `usd` (OpenCode's estimate)
    is left out, and the ledger's figure for the backing task is counted instead, once."""
    rows = turns(tid)
    own = sum(r["usd"] for r in rows if isinstance(r.get("usd"), (int, float))
              and not isinstance(r.get("usd"), bool) and not r.get("metered"))
    if any(r.get("metered") for r in rows):
        from . import meter
        own += meter.task_total(store.sandbox_name(tid))
    return round(own, 4)


def extra(t: dict) -> dict:
    """What `wb chat thread list` and the page's list add for a headless thread: `headless` while
    wb runs it, and `spend_usd`, what wb's turns in it cost, for one it ran (a terminal's since,
    #1711, too); {} for any other. Every thread's `resume` is the lists' own (#1711)."""
    on = chat.dispatched(t)
    if not on and not (thread_dir(t["thread"]) / "turns.jsonl").exists():
        return {}
    return {**({"headless": True} if on else {}), "spend_usd": spend(t["thread"])}


def env(repo: str, tid: str) -> dict:
    """A headless turn's environment, as a fire's (schedule._fire_env): no session or driver it
    was started from, no web actor, `PWD` the repo (OpenCode's project), Bash's long timeouts,
    and ENV."""
    from .runner import DRIVER_ENV
    out = {k: v for k, v in os.environ.items()
           if k not in schedule.CLAUDE_MARKS and k not in DRIVER_ENV and k not in ("WB_ACTOR", "WB_SCHEDULE")}
    out.update(PWD=repo, **{ENV: tid})
    for k, v in schedule.BASH_TIMEOUT_MS.items():
        out.setdefault(k, v)
    return out


def start(tid: str) -> str:
    """Start thread ``tid``'s turns unless they run (`chat.start_headless`): "started", or
    "running" when a turn runs, which takes what waits when it ends (one writer)."""
    from . import cli
    from .runner import PKG_ROOT
    began, argv = _tick(), [sys.executable, "-X", "utf8", "-m", "workbench.headless", tid]
    # The whole of it under the one `except`: only the lock block was, so an OSError out of
    # recover, the thread's directory or the hand-off's lock reached the caller unsaid, and the
    # caller's own line is this one's second (the review of 2026-12-06)
    try:
        recover(tid, _start=False)  # a turn a restart cut is said and ended first, never left `running`
        t = chat.thread_record(tid)
        d = thread_dir(tid)
        if not chat.dispatched(t):
            if t and t.get("headless") and not t.get("pid") and d.is_dir():
                # taken over (#1711) between a send's hold and this start: what waits is the hosts'
                with store.locked(d / "turn.lock"):
                    if not running(tid):
                        with store.locked(chat.chat_dir() / "claims.lock"):
                            _hand_off(waiting(tid))
            console.say(SRC, "start refused: no headless conversation wb runs", thread=_name(tid))
            raise ValueError(f"{tid} is no headless conversation wb runs")
        d.mkdir(parents=True, exist_ok=True)
        with store.locked(d / "turn.lock"):
            # a turn.json recover left (just above) is a turn still running somewhere: its turn's own
            # process, or OpenCode's service, outliving its driver; a second driver would overwrite it
            # and run beside it (#1801)
            if running(tid) or (d / "turn.json").exists():
                # once while it lasts: the page asks for each state it builds while a message is
                # held (chat.thread_state), and a turn outliving its dead driver keeps its turn.json
                # for up to TURN_HOURS (its review, 2026-12-06: a line a state built)
                if console.verbose() and _news(("running", tid), True):
                    console.detail(SRC, "start: a turn runs, which takes what waits", thread=_name(tid))
                return "running"
            with open(d / "turn.log", "a") as log:
                # the machine kept awake while it runs, as a runner (#1748: a dispatch from the road)
                proc = cli.detach(argv, cwd=PKG_ROOT,
                                  awake=f"wb: conversation {tid}", env=env(chat._where(t), tid), stdout=log, stderr=log)
            store.write_json(d / "turn.json", {"pid": proc.pid, "start": chat._started(proc.pid), "ts": store.now(),
                                               "boot": store.boot_id(), "pgid": proc.pid})
    except OSError as e:  # said, then the caller's as before (the chat server prints it, recover passes it)
        # once while it lasts: the page's state and recover each try again (chat.thread_state, every
        # RECOVER_S), and a machine that can't fork would write a line a look
        if _news(("start", tid), said := console.err(e)):
            console.say(SRC, "driver didn't start", thread=_name(tid), err=said)
        raise
    _SEEN.pop(("start", tid), None)
    _SEEN.pop(("running", tid), None)
    console.say(SRC, "driver started", thread=_name(tid), pid=proc.pid)
    if console.verbose():
        console.detail(SRC, console.argv(argv), pid=proc.pid, ms=_ms(began))
    # reaped as it exits: a zombie keeps its pid and start, and read as a turn running for good
    threading.Thread(target=_reap, args=(tid, proc, store.home()), daemon=True).start()
    return "started"


# The exits a driver says itself (_main: "driver exited", "driver stopped" for the two signals it
# takes as SystemExit): the reaper says any other at normal, once
SAID_EXITS = (0, 128 + signal.SIGTERM, 128 + signal.SIGHUP)


def _reap(tid: str, proc, home) -> None:
    """start's thread: the driver reaped as it exits, and its exit said, which was thrown away. A
    driver says its own end (_main), but one killed outright (SIGKILL, the OOM killer) says
    nothing, and one that died before _main (an import that failed mid-update) left its traceback
    in turn.log alone. Not once the state directory is another (a test's next WB_HOME): that log
    is not this driver's. Nothing here may raise: a thread's traceback would be new bytes on the
    chat server's stderr."""
    code = proc.wait()
    try:
        if store.home() != home:
            return
        if code in SAID_EXITS:
            console.detail(SRC, "driver reaped", thread=_name(tid), pid=proc.pid, exit=code)
        else:
            console.say(SRC, "driver ended badly", thread=_name(tid), pid=proc.pid, exit=code)
    except Exception:  # noqa: BLE001
        pass


def waiting(tid: str) -> list[dict]:
    """The messages to thread ``tid`` still waiting for a turn (no receipt), oldest first; one
    past MESSAGE_EXPIRE gets an `expired` receipt instead."""
    got = {r.get("id") for r in store.read_jsonl_tail(chat.chat_dir() / "receipts.jsonl", chat.THREAD_BYTES)
           if isinstance(r, dict)}
    now, out = store.now(), []
    for r in chat.thread_rows(tid, 1000):
        if not chat._inbound(r) or r.get("id") in got:
            continue
        if chat._expired(r, now):
            chat.ack(r["id"], "wb", "expired", tid)
            # once a message (it has its receipt now): held for a conversation whose driver never
            # took it, a start that kept failing or a machine asleep, it was dropped without a word
            # and its sender never got a turn (the review of 2026-12-06). Its id and age, never it
            console.say(SRC, "a message expired before any turn took it", thread=_name(tid), id=_name(r.get("id")),
                        hours=round((now - float(r.get("ts") or now)) / 3600, 1))
        else:
            out.append(r)
    return sorted(out, key=lambda r: r.get("ts", 0))


def _size(n) -> str:
    n = n if isinstance(n, (int, float)) and not isinstance(n, bool) else 0
    return f"{n} B" if n < 1024 else f"{round(n / 1024)} KB" if n < 1 << 20 else f"{n / (1 << 20):.1f} MB"


def prompt_of(m: dict) -> str:
    """A message as the hosts submit it (the mod's and the plugin's chatPrompt: prompt openings are
    an API): the user's `[web chat] …` (a delegate's `(via <name>)`), an agent's `[agent <name>] …`
    with its later lines indented and its id to answer."""
    agent = m.get("role") == "agent"
    name = str(m.get("from") or "")
    via = str(m.get("via") or "")
    head = (f"[agent {name if chat.AGENT_NAME.fullmatch(name) else 'unknown'}]" if agent
            else f"[web chat] (via {via})" if m.get("from") == "user" and chat.AGENT_NAME.fullmatch(via) else "[web chat]")
    text = str(m.get("text") or "")
    said = "\n  ".join(text.splitlines()) if agent else text
    files = "".join(f"\n[attached: {f['path']} ({_size(f.get('size'))}, {f.get('type') or 'unknown type'})]"
                    for f in m.get("files") or [] if isinstance(f, dict) and isinstance(f.get("path"), str))
    tail = f"\n[message {m['id']}: answer with wb chat reply --to {m['id']}]" if agent else ""
    return f"{head} {said}{files}{tail}"


def prompt(t: dict, msgs: list[dict], first: bool, cut: dict | None = None, host: str = "",
           stopped: dict | None = None) -> str:
    """A turn's prompt: its messages; on the first turn what this conversation is (and, in a
    project wb made for it, its CLAUDE.md first); after a cut turn (``cut``, interrupted.json),
    what that turn had been asked, first; after a turn an interrupt stopped (``stopped``,
    STOPPED_FILE), the hosts' line saying that request is cancelled, before all of it, the first
    turn's opening too (a stopped first turn writes no session, so the next is a first turn again:
    the stop note's third review, 2026-12-05). ``host`` "service": an OpenCode turn on the service."""
    from .runner import PKG_ROOT
    body = "\n\n".join(prompt_of(m) for m in msgs)
    note = chat.stopped_note(*(stopped.get(k) or [] for k in ("told", "acked"))) if stopped is not None else ""
    if cut:
        doing = f" while {cut['doing']}" if cut.get("doing") else ""
        tasks = f"; its tasks stopped with it: wb resume {' '.join(cut['tasks'])}" if cut.get("tasks") else ""
        said = "\n\n".join(prompt_of(m) for m in cut.get("messages") or []) or "(nothing left to quote)"
        body = CUT.format(why=cut.get("why") or "restart", doing=doing + tasks, said=said) + body
    lead = (lambda text: f"{note}\n\n{text}") if note else (lambda text: text)
    if not first:
        return lead(body)
    who = ", ".join(dict.fromkeys(f"agent {m['from']}" if m.get("role") == "agent" else "the user"
                                  for m in msgs or (cut or {}).get("messages") or [])) or "the user"
    opening = (schedule._opencode_first() if t["driver"] == "opencode"
               else schedule._agy_first() if t["driver"] == "agy"
               else FIRST_CLAUDE.format(skill=PKG_ROOT / "skill" / "workbench" / "SKILL.md"))
    source = SOURCE_WEB if t.get("by") == "user" else SOURCE.format(who=who)
    return lead(FIRST.format(repo=chat._where(t), source=source, how=HOW[host or t["driver"]], first=opening)
                + (NEW_PROJECT if t.get("created") else "") + body)


def claude_permissions(d: Path, mode: str, thread: str = "") -> list[str]:
    """claude -p's permission flags and tool list (a headless turn's, a schedule's fire's): with the
    web's answers on (#1710's asks, permit.py), the default mode with wb's prompt tool, so an ask
    waits for the user on the page, and AskUserQuestion among the tools; off, dontAsk, every ask
    refused at once, as before. Never auto, bypass or accept-all."""
    if chat.answers_on():
        return [*permit.claude_flags(d, mode, thread), "--tools", f"{schedule.TOOLS},{permit.QUESTION_TOOL}"]
    return ["--permission-mode", "dontAsk", "--tools", schedule.TOOLS]


def _argv(t: dict, text: str, resumed: bool, model: str) -> tuple[list[str], dict]:
    """The turn's command and what its environment adds."""
    session = t["session"]
    if t["driver"] == "claude":
        # stream-json (#1748, E14): one event a line into turn.events.jsonl, so `wb attach` shows the
        # turn's steps while it waits for it; the result is the last line, as `json`'s was the whole
        return [shutil.which("claude") or "claude", "-p", "--output-format", "stream-json", "--verbose",
                "--max-turns", str(schedule.TURNS),
                *claude_permissions(thread_dir(t["thread"]), permit.thread_mode(t), t["thread"]),
                "--allowedTools", *schedule.ALLOWED, "--disallowedTools", *schedule.DENIED,
                *(("--resume", session) if resumed else ("--session-id", session)), "--", text], {}
    if t["driver"] == "agy":
        wb = schedule._fire_wb(os.environ)
        p_flag = [f"-p={text}"] if text.startswith("-") else ["-p", text]
        return [shutil.which("agy") or "agy", "--settings", schedule.agy_fire_settings(chat._where(t), wb),
                "--output-format", "json", *(("-r", session) if resumed else ()), *p_flag], \
            {"AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
    wb = schedule._fire_wb(os.environ)
    return [*(schedule._opencode_bin() or ["opencode"]), "run", "--standalone", "--agent", schedule.FIRE_AGENT,
            "--session", session, "-m", model, "--format", "json",
            *(() if resumed else ("--title", t.get("title") or "")), "--", text], \
        schedule.opencode_fire_env(chat._where(t), schedule.TURNS, wb)


# The conversation's model and effort set through wb (chat.driver_set, 2026-12-05): a headless turn
# wb runs has no host to apply them, so its argv carries them. Claude Code: `--model` as given, the
# effort as `--effort` where the installed claude's --help lists it, and always as
# CLAUDE_CODE_EFFORT_LEVEL in the child's environment (an older claude reads only that, and an
# inherited one would outrank the flag); OpenCode: `-m provider/id#variant`, the
# effort its variant, on the model the turn would run on when only the effort is set (on the
# service, the session's own: _service_turn).
EFFORT_ENV = "CLAUDE_CODE_EFFORT_LEVEL"
_HELP: dict = {}  # claude's path -> (its mtime, whether its --help lists --effort)


def _claude_has_effort(binary: str) -> bool:
    """Whether the claude at ``binary`` takes `--effort` (its --help, read once per its mtime)."""
    path = shutil.which(binary) or binary
    try:
        at = os.stat(path).st_mtime_ns
    except OSError:
        return False
    if (got := _HELP.get(path)) and got[0] == at:
        return got[1]
    began = _tick()
    try:
        p = subprocess.run([path, "--help"], capture_output=True, text=True, timeout=30)
        out = p.stdout
        _child([path, "--help"], began, getattr(p, "returncode", None), answer=True)
    except (OSError, subprocess.SubprocessError) as e:
        _child([path, "--help"], began, e=e)  # the turn then passes the effort by environment alone
        out = ""
    _HELP[path] = (at, "--effort" in out)
    return _HELP[path][1]


def driver_args(t: dict, model: str, setting: dict | None = None) -> tuple[list[str], dict, str]:
    """What thread ``t``'s setting adds to its turn: Claude's flags and environment, and OpenCode's
    `-m` (``model``, the turn's own, when nothing is set). ``setting``: the turn's one read of it
    (chat.driver_setting), read here when not given; a turn passes its own, so its argv, row and
    `set_ts` describe one setting (the driver's twenty-second review, 2026-12-06: a POST between two
    reads ran A while the row said B's ts, and GET reported B)."""
    s = chat.driver_setting({"thread": t["thread"]}) if setting is None else setting
    m, e = s.get("model"), s.get("effort")
    if t["driver"] == "opencode":
        if e:
            return [], {}, f"{(m or model).split('#', 1)[0]}#{e}" if (m or model) else model
        return [], {}, m or model
    if t["driver"] == "agy":
        flags = [*(("--model", m) if m else ()), *(("--effort", e) if e else ())]
        return flags, {}, ""
    flags, add = [*(("--model", m) if m else ())], {}
    if e:
        # Both, always (the driver's tenth review, 2026-12-05): a CLAUDE_CODE_EFFORT_LEVEL the chat
        # server inherited reached the child and outranks --effort in claude, so the turn ran at the
        # inherited level while its row, GET and health said the setting's.
        add[EFFORT_ENV] = e
        if _claude_has_effort(shutil.which("claude") or "claude"):
            flags += ["--effort", e]
    return flags, add, ""


# A set model the engine can't find (the driver's eighth review, 2026-12-05): a typo'd model (Claude's
# are free text) failed every headless turn, "Workbench couldn't run the turn: success.", while GET and
# health said it ran next. The turn runs once more without it, on the session's own (Claude Code's
# default, OpenCode's opencode_model()), its row says `refused` with the setting's `set_ts` (as the
# hosts' reports do: chat.driver_ran), and later turns on that model skip it (_refused_before) until
# the model is set again, as the mod's does. Claude Code 2.1.332's result for one: `is_error`,
# `api_error_status` 404, "There's an issue with the selected model (…)"; OpenCode's `run`: an error
# event, "Model unavailable: <id>" (or "Variant unavailable …"), before any step.
OPENCODE_NO_MODEL = re.compile(r"(?i)\b(model|variant) unavailable\b|ModelNotFound")


def _claude_no_model(out: str) -> bool:
    """Whether claude -p's output ``out`` ends in the API's not-found for its model (a 404 result)."""
    from . import bench
    try:
        result, _ = bench._self_result(_events(out))
    except ValueError:
        return False
    return bool(result.get("is_error")) and result.get("api_error_status") == 404


def _claude_ran_on(out: str) -> str:
    """The model claude -p's output ``out`` says it ran on (its stream-json `system` `init` event), or ""."""
    try:
        evs = _events(out)
    except ValueError:
        return ""
    return next((e["model"] for e in evs if isinstance(e, dict) and e.get("type") == "system"
                 and e.get("subtype") == "init" and isinstance(e.get("model"), str) and e["model"]), "") \
        if isinstance(evs, list) else ""


def _opencode_no_model(row: dict) -> bool:
    """Whether OpenCode's turn row ``row`` failed on its model before any step (OPENCODE_NO_MODEL)."""
    return row.get("outcome") != "ran" and not (row.get("opencode") or {}).get("steps") \
        and bool(OPENCODE_NO_MODEL.search(str(row.get("why") or "")))


def _refused_before(tid: str, s: dict) -> str:
    """The set model of setting ``s`` an earlier turn of thread ``tid`` found refused (its row's
    `refused`, on this setting's `ts`), "" for none: not tried again until the next change of the
    setting (a model, an effort or a clear), which tries it again, as the mod and the plugin do (the
    driver's ninth review, 2026-12-05: one refusal rule for every host)."""
    r = next((r for r in reversed(turns(tid)) if r.get("set_ts") is not None), None)
    return r["refused"] if s and r and isinstance(r.get("refused"), str) and r["refused"] \
        and r.get("set_ts") == s.get("ts") else ""


def _without_model(driver: str, flags: list[str], model: str, own: str) -> tuple[list[str], str]:
    """A turn's flags and `-m` without the setting's model: Claude's `--model` dropped (its effort
    kept), OpenCode's the session's own (``own``, no variant: the set one may be none of its)."""
    if driver == "claude":
        return ([*flags[:(i := flags.index("--model"))], *flags[i + 2:]] if "--model" in flags else flags), model
    return flags, own


def _claude_outcome(code: int, out: str, err: str) -> dict:
    """A Claude Code turn's row fields and its final text (`text`), from claude -p's result: the
    last `type: result` line of its stream-json (#1748), or `json`'s one object."""
    from . import bench
    try:
        result, calls = bench._self_result(_events(out))
    except ValueError:
        result = {}
    if not isinstance(result, dict) or result.get("type") not in (None, "result"):
        # A stream-json run killed right after its `system` `init` line leaves a single JSON
        # object that _events() parses as a dict, not a list (#1918, 2026-12-08).
        result = {}
    if not result:
        # Claude Code's own last words: its stderr, else what it printed plain on stdout (_plain),
        # with the credentials out. Never the tail of the stream: with nothing on stderr, 200
        # characters of the turn's last event (the model's text, a tool's input) went into
        # turns.jsonl and the reply to the sender (the operator's log, 2026-12-06)
        tail = console.scrub(((err or "").strip() or _plain(out))[-2000:])[-200:]
        return {"why": f"claude -p exited {code} without a JSON result" + (f": {tail}" if tail else "")}
    row: dict = {"claude": bench._self_usage(result, calls)}
    if isinstance(c := result.get("total_cost_usd"), (int, float)) and not isinstance(c, bool):
        row["usd"] = round(c, 4)
    if denied := [d.get("tool_name") for d in result.get("permission_denials") or []
                  if isinstance(d, dict) and isinstance(d.get("tool_name"), str)]:
        row["denied"] = denied  # what it was refused: an ask, rejected
    if schedule.session_of(result.get("session_id")):
        row["session"] = result["session_id"]
    if code == 0 and not result.get("is_error"):
        row["outcome"] = "ran"
    else:
        # an API error's own line (the 5-hour limit's) over the result's `subtype`, which says
        # `success` for it (2026-12-05: "couldn't run the turn: success")
        said = result.get("result") if result.get("is_error") and isinstance(result.get("result"), str) else ""
        # the API's line, with the credentials out (a provider's error may quote the key it refused)
        row["why"] = console.scrub(" ".join(said.split())[:2000])[:200] or str(result.get("subtype") or f"exit {code}")
        row.update(_claude_error(_events(out)))
    if isinstance(result.get("result"), str):
        row["text"] = result["result"]
    return row


def _plain(out: str) -> str:
    """What claude -p printed on its stdout that is no event of its stream: Claude Code's own plain
    words (`error: unknown option '--effort'`, an error after its init event), never the model's.
    A line that parses as JSON is an event; one that opens as JSON and doesn't parse is an event
    cut short (a turn killed mid-line: the model's text), and nothing after it is read. "" for a
    stdout that is one JSON document. The first fix kept stdout only when no line of it parsed, so
    one init event before Claude Code's error lost the turn's reason and its reply ended
    "without a JSON result: ." (its review, 2026-12-06)."""
    try:
        json.loads(out or "")
        return ""
    except ValueError:
        pass
    said = []
    for line in (out or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            json.loads(line)
        except ValueError:
            if line[0] in "{[\"":
                break
            said.append(line)
    return "\n".join(said)


def _claude_error(evs) -> dict:
    """A failed claude -p turn's error, as its error row says it (chat.failed_reply, 2026-12-05):
    `error`, the word Claude Code classified it with (an assistant event's `error`, StopFailure's
    words), `usage_limit` with `resets_at` when a rate-limit event says the window refused it."""
    evs = evs if isinstance(evs, list) else [evs]
    out: dict = {}
    for e in evs:
        if not isinstance(e, dict):
            continue
        if e.get("type") == "assistant" and isinstance(e.get("error"), str) and chat.ERROR_CODE_RE.fullmatch(e["error"]):
            out.setdefault("error", e["error"])
        info = e.get("rate_limit_info") if e.get("type") == "rate_limit_event" else None
        if isinstance(info, dict) and info.get("status") == "rejected":
            out["error"] = "usage_limit"
            if isinstance(info.get("resetsAt"), (int, float)) and not isinstance(info.get("resetsAt"), bool):
                out["resets_at"] = float(info["resetsAt"])
    if out.get("error") == "rate_limit" and "resets_at" in out:
        out["error"] = "usage_limit"
    return out


def _events(out: str):
    """A turn's output as events: `json`'s one object as it is, stream-json's lines as a list (a
    line that doesn't parse, a cut last one, left out). ValueError for neither."""
    try:
        return json.loads(out)
    except ValueError:
        pass
    got = []
    for line in out.splitlines():
        try:
            got.append(json.loads(line))
        except ValueError:
            continue
    if not got:
        raise ValueError("no events")
    return got


EVENTS = "turn.events.jsonl"  # a turn's driver output, one event a line, made anew each turn


def _run(tid: str, argv: list[str], env: dict, cwd: str, events: Path | None = None,
         stdin: str | None = None, pass_fds=()) -> subprocess.CompletedProcess:
    """A turn's driver, as media.run_group runs it (a session of its own, its group killed after,
    on TURN_HOURS, or when the driver is ended), its stdout written to EVENTS as it comes (`wb
    attach` follows it) and its group named in turn.json (`child`), so `wb attach --stop` ends it.
    ``events``: another file for its stdout, a sandboxed turn's under its backing task (Phase 4:
    the agent's tool output is the conversation's text, kept nowhere but there and its rows).
    ``stdin``: what its stdin reads, then its end: a sandboxed turn's prompt, which `opencode run`
    takes from a pipe as from its argv (2.4.1, run 2026-12-07), and which in argv any process of
    any user reads in /proc/<pid>/cmdline for the whole turn (the reach review, 2026-12-07).
    ``pass_fds``: what it inherits besides, netns.py's report descriptor for a claude-code turn
    (sandbox._claude, #1895)."""
    d = thread_dir(tid)
    events = events or d / EVENTS
    began = _tick()
    with open(events, "w") as out:
        p = subprocess.Popen(argv, start_new_session=True, cwd=cwd, env=env, stdout=out,
                             stderr=subprocess.PIPE, text=True,
                             stdin=subprocess.PIPE if stdin is not None else None, pass_fds=tuple(pass_fds))
        with store.locked(d / "turn.lock"):
            cur = store.read_json(d / "turn.json", None)
            if isinstance(cur, dict) and cur.get("pid") == os.getpid():
                store.write_json(d / "turn.json", {**cur, "child": p.pid, "child_start": chat._started(p.pid)})
        if console.verbose():  # the prompt (after `--`) is cut by console.argv, the title by _shown
            console.detail(SRC, f"turn's driver: {console.argv(_shown(argv))}", thread=_name(tid), pid=p.pid,
                           cwd=console.where(cwd))
        try:
            _, err = p.communicate(input=stdin, timeout=TURN_HOURS * 3600)
        except BaseException as e:
            _killpg(p.pid, signal.SIGKILL)
            p.wait()
            # after the kill, never before it: nothing may stand between a stop and the turn's end
            console.detail(SRC, "turn's driver killed", thread=_name(tid), pid=p.pid, how=type(e).__name__, ms=_ms(began))
            raise
        _killpg(p.pid, signal.SIGKILL)  # what it left running behind it
    # its exit and how long it ran: its stdout is EVENTS and its stderr the row's, never a line's
    # (its size alone: with a JSON result nothing else ever says it wrote any)
    if console.verbose():
        console.detail(SRC, "turn's driver exited", thread=_name(tid), pid=p.pid, exit=p.returncode, ms=_ms(began),
                       stderr=console.size(err) if err else None)
    return subprocess.CompletedProcess(argv, p.returncode, events.read_text(errors="replace"), err)


def _killpg(pgid, sig) -> bool:
    """Signal ``sig`` to group ``pgid``; whether it was sent (False: no group, gone already, or one
    wb may not signal, which is said once while it lasts: recover tries again every RECOVER_S)."""
    if not (isinstance(pgid, int) and pgid > 1):
        return False
    name = getattr(sig, "name", sig)
    try:
        store.killpg(pgid, sig)
    except ProcessLookupError:
        return False  # gone already: the usual answer (_run ends every turn with one), no news
    except PermissionError as e:  # a group wb may not signal runs on: said, as it was passed
        if _news(("signal", pgid, name), said := console.err(e)):
            console.say(SRC, "couldn't signal a turn's processes", pgid=pgid, sig=name, err=said)
        return False
    _SEEN.pop(("signal", pgid, name), None)
    # after the signal, never before it (kill and _run's way out call this first of all)
    console.detail(SRC, "signalled a turn's processes", pgid=pgid, sig=name)
    return True


def now_step(tid: str) -> str:
    """What the turn running in thread ``tid`` does now, from its EVENTS: its newest tool call as
    `<tool> <what>` (a command, a path, a pattern), "" for none (OpenCode's, or none yet)."""
    for ev in reversed(store.read_jsonl_tail(thread_dir(tid) / EVENTS, 256 * 1024)):
        if not isinstance(ev, dict) or ev.get("type") != "assistant":
            continue
        for c in reversed((ev.get("message") or {}).get("content") or []):
            if isinstance(c, dict) and c.get("type") == "tool_use":
                i = c.get("input") if isinstance(c.get("input"), dict) else {}
                what = next((str(i[k]) for k in ("command", "file_path", "path", "pattern", "description")
                             if isinstance(i.get(k), str) and i[k]), "")
                return " ".join(f"{c.get('name') or 'tool'} {what}".split())[:100]
    return ""


def _opencode_outcome(code: int, out: str, err: str) -> dict:
    """An OpenCode turn's row fields (schedule.opencode_outcome's) and its final text: the text
    after its last tool call."""
    from . import events
    row = schedule.opencode_outcome(code, out, err)
    if isinstance(row.get("why"), str):
        # OpenCode's error event, or its stderr: a provider's words, which may quote the key it
        # refused, on their way to turns.jsonl and the reply to the sender (2026-12-06)
        row["why"] = console.scrub(row["why"])
    if isinstance(usd := (row.get("opencode") or {}).get("usd"), (int, float)):
        row["usd"] = usd
    said: list[str] = []
    for line in out.splitlines():
        try:
            ev = events.normalize(json.loads(line), 1)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("kind") == "tool":
            said = []
        elif isinstance(ev, dict) and ev.get("kind") == "text" and ev.get("text"):
            said.append(ev["text"])
    if said:
        row["text"] = "\n".join(said)
    if row.get("outcome") != "ran":
        for line in out.splitlines():
            try:
                raw = json.loads(line)
            except ValueError:
                continue
            if isinstance(raw, dict) and raw.get("type") == "error":
                row.update(opencode_failure(raw.get("error")))
    return row


def _agy_outcome(code: int, out: str, err: str) -> dict:
    """An Antigravity CLI turn's row fields (schedule.agy_outcome's) and its final text (`text`)."""
    row = schedule.agy_outcome(code, out, err)
    doc = schedule._parse_agy_json(out)
    if isinstance(doc, dict) and isinstance(doc.get("response"), str) and doc["response"]:
        row["text"] = doc["response"]
    return row


def _agy_capture_session(t: dict, cid: str | None) -> dict:
    """Record agy's actual conversation_id onto thread ``t``'s roster and index.json (#1982)."""
    if not cid or cid == t.get("session"):
        return t
    tid = t["thread"]
    with store.locked(thread_dir(tid) / "turn.lock"):
        cur = chat.thread_record(tid)
        if cur is None:
            return {**t, "session": cid}
        if cid not in (cur.get("sessions") or ()) or cur.get("session") != cid:
            chat._thread_row("alias", tid, {k: cur.get(k) for k in chat.THREAD_FIELDS if k != "follows"}
                             | {"driver": "agy", "session": cid})
            cur = chat.thread_record(tid) or {**cur, "session": cid}
        index_put(cur)
        return cur


QUOTA_WORDS = ("quota", "insufficient", "exceeded your", "usage limit", "credits")
# OpenCode 2.4's plans' limits (a SessionError's `type`: session.execution.failed, a service message's
# `error`, `opencode run`'s error line, all `{type, message, status?, retryAfterMs?}`, no `name` nor
# `data`); the batch's first review, 2026-12-05: keyed on 1.x's `name` and `data.statusCode` alone,
# nearly every 2.4 failure read `unknown`. The plugin's LIMIT_TYPES the same
LIMIT_TYPES = ("provider.quota", "provider.free-limit", "provider.go-limit", "provider.budget-limit",
               "provider.model-budget-limit", "provider.chatgpt-limit", "provider.chatgpt-workspace-limit")


def opencode_error(err) -> str:
    """OpenCode's error (2.4's `{type, message, status?}`, 1.x's `{name, data: {message,
    statusCode?}}`, or the message alone) in the words of Claude Code's StopFailure, as its error
    row says it (2026-12-05; the OpenCode plugin's `errorCode` the same, rule for rule): by 2.4's
    `type`, provider.rate-limit `rate_limit` (`usage_limit` saying a quota ran out); LIMIT_TYPES
    `usage_limit` (`billing_error` at 402 or saying credit or billing); provider.auth (or
    ProviderAuthError, 401, 403) `authentication_failed`; output-limit (or MessageOutputLengthError)
    `max_output_tokens`; provider.internal `server_error` (`overloaded` at 529 or saying so);
    provider.invalid-request `invalid_request`; provider.no-route `model_not_found`; any other by
    its status: 402 `billing_error`, 429 `rate_limit` or `usage_limit`, 529 or overloaded
    `overloaded`, 5xx `server_error`; else `usage_limit` saying a quota ran out, or `unknown`."""
    e = err if isinstance(err, dict) else {"message": str(err or "")}
    data = e.get("data") if isinstance(e.get("data"), dict) else {}
    name, kind = str(e.get("name") or ""), e.get("type") if isinstance(e.get("type"), str) else ""
    status = next((v for v in (e.get("status"), data.get("statusCode"), e.get("statusCode"))
                   if isinstance(v, int) and not isinstance(v, bool)), 0)
    text = f"{data.get('message') or ''} {e.get('message') or ''}".lower()
    quota = any(w in text for w in QUOTA_WORDS)
    overloaded = status == 529 or "overloaded" in text
    if kind == "provider.rate-limit":
        return "usage_limit" if quota else "rate_limit"
    if kind in LIMIT_TYPES:
        return "billing_error" if status == 402 or "credit" in text or "billing" in text else "usage_limit"
    if kind == "provider.auth" or name == "ProviderAuthError" or status in (401, 403):
        return "authentication_failed"
    if kind == "output-limit" or name == "MessageOutputLengthError":
        return "max_output_tokens"
    if kind == "provider.internal":
        return "overloaded" if overloaded else "server_error"
    if kind == "provider.invalid-request":
        return "invalid_request"
    if kind == "provider.no-route":
        return "model_not_found"
    if status == 402:
        return "billing_error"
    if status == 429:
        return "usage_limit" if quota else "rate_limit"
    if overloaded:
        return "overloaded"
    if 500 <= status < 600:
        return "server_error"
    return "usage_limit" if quota else "unknown"


def opencode_failure(err) -> dict:
    """A failed OpenCode turn's row fields from its error (opencode_error's): `error`, and for a
    rate or usage limit `resets_at` (epoch seconds) when it says when to try again (2.4's
    `retryAfterMs`, as the plugin's errorCode reads it)."""
    out: dict = {"error": opencode_error(err)}
    ms = err.get("retryAfterMs") if isinstance(err, dict) else None
    if out["error"] in ("rate_limit", "usage_limit") and isinstance(ms, (int, float)) \
            and not isinstance(ms, bool) and 0 < ms < 1e10:
        out["resets_at"] = float(round(store.now() + ms / 1000))
    return out


# OpenCode's background service (#1748's PR 4, 2026-12-03). `opencode run --standalone` ran each
# turn in a private server, so a TUI showed a turn only after it, and the user joined a conversation
# between turns. On the service (`opencode service`, E10) every client sees one session live: wb
# makes the session (wb's id, the Workbench agent, its rules: E11, E12), prompts it, watches
# session.active and reads the outcome from its messages; the user's `opencode -s <id>` shows the
# turn as it runs and takes the conversation over by typing (the plugin's `wb chat thread`,
# took_over). Never the service when the repo has its own OpenCode config (the service loads a
# project's config, which --standalone turns off), the Workbench plugin isn't loaded (its
# `workbench` agent is the plugin's there), chat.json says `opencode_host: standalone`, or the
# service doesn't come up: --standalone, as before.
SERVICE_TIMEOUT = 60  # seconds one `opencode api` call, or `opencode service start`, may take
POLL_S = 2            # a service turn's session.active is read this often
PLUGIN_GRACE = 8      # an ask wb cards only once the OpenCode plugin (its CARD_AFTER_MS, 2 s, and a poll) made none
QUIET_S = 30          # an idle session with no answer this long after the prompt: the turn ended without one
RESTART_S = 30        # the service unreachable this long mid-turn: the turn ends (a restart's seconds pass, #1710)
OWN_CONFIG = ("opencode.json", "opencode.jsonc", ".opencode")
# A takeover's rules (E12): `[]` puts the Workbench agent's own back (OpenCode's defaults and its
# question tool, the user's own config), as in any session the user starts. Never null (E5: the
# API's null and `[]` both store `[]` today, but a session with no ask rule may allow everything)
TAKEOVER_RULES: list[dict] = []
# what never reaches the service's environment: every session's shell on it inherits it for good
# (E10: the user's own service had CLAUDECODE, CLAUDE_CODE_SESSION_ID, CLAUDE_PID and AI_AGENT)
SERVICE_SCRUB = (ENV, "WB_ACTOR", "WB_SCHEDULE", "WB_TASK", "WB_RUN", "OPENCODE_CONFIG_CONTENT",
                 "OPENCODE_DISABLE_PROJECT_CONFIG", "OPENCODE_PROJECT_CONFIG_OFF")
QUESTION_LOST = "The question it was asking at the computer was lost too."
# a service turn the user took over by typing before wb's prompt had an answer (#1773)
# wb's own replies say "Workbench" where they said "(wb)" (the owner's unslop request, 2026-12-04)
TAKEN_REPLY = "Workbench: the user took this conversation over in OpenCode before it answered."


class ServiceError(RuntimeError):
    op = ""  # the request that had no answer (_svc's), for the log: its message may quote the service


def service_env() -> dict:
    """The environment OpenCode's background service starts with, and every `opencode api` call
    (one that finds no service starts it): this one without wb's marks (ENV, WB_ACTOR,
    WB_SCHEDULE, an agent's WB_TASK and WB_RUN), a driver's (runner.DRIVER_ENV) or Claude Code's
    (schedule.CLAUDE_MARKS, and every CLAUDE_CODE_* and CLAUDE_EFFORT: the private run of #1748,
    2026-12-03, found a session's CLAUDE_CODE_MESSAGING_TOKEN in a service a Claude Code session's
    wb had started), or a run's config: the service hosts the user's own sessions too."""
    from .runner import DRIVER_ENV
    drop = {*SERVICE_SCRUB, *schedule.CLAUDE_MARKS, *DRIVER_ENV, "CLAUDE_EFFORT"}
    return {k: v for k, v in os.environ.items() if k not in drop and not k.startswith("CLAUDE_CODE_")}


# What `opencode` is only asked, by a loop or for every state the page builds: said when the answer's
# exit changes (_news), and a non-zero exit is an answer (no such session yet, the service down);
# any other request (session.create, .prompt, .interrupt, a reply to an ask) is said each time
OC_READS = frozenset({"session.active", "session.get", "session.message.list", "session.permission.list",
                      "session.form.list", "model.list"})


def _oc(args: list[str], cwd: str | None = None) -> subprocess.CompletedProcess:
    """`opencode <args>` with the service's environment: the choke point of every call to OpenCode
    but a turn's own `opencode run` (_run) and the service's start (service_up)."""
    argv = [*(schedule._opencode_bin() or ["opencode"]), *args]
    read = args[:2] == ["service", "status"] or (args[:1] == ["api"] and len(args) > 1 and args[1] in OC_READS)
    # a read's key: what it asked without its body (a read has none)
    probe = ("opencode", *(a for a in args if isinstance(a, str))) if read else None
    began = _tick()
    try:
        p = subprocess.run(argv, env=service_env(), cwd=cwd,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=SERVICE_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as e:
        _child(_shown(argv), began, e=e, probe=probe)
        raise
    _child(_shown(argv), began, getattr(p, "returncode", None), probe=probe, answer=read)
    return p


def service_url() -> str:
    """The background service's URL as `opencode service status` prints it (E10: its URL, or
    `stopped`, exit 0 either way: what it prints is read), "" while it isn't up."""
    try:
        out = _oc(["service", "status"]).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""
    last = out.splitlines()[-1].strip() if out else ""
    return last if last.startswith(("http://", "https://")) else ""


def service_up() -> str:
    """The service's URL, started once when it isn't up: `opencode service start` through
    cli.detach (its own scope, so a restart of wb-chat never takes it along) with service_env;
    "" when it still isn't."""
    if url := service_url():
        return url
    from . import cli
    lock = chat.chat_dir() / DIR / "service.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with store.locked(lock):  # two threads' first turns at once: one start
        if url := service_url():
            return url
        began, argv = _tick(), [*(schedule._opencode_bin() or ["opencode"]), "service", "start"]
        code = failed = None
        try:
            p = cli.detach(argv, env=service_env(),
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            code = p.wait(timeout=SERVICE_TIMEOUT)
        except (OSError, subprocess.SubprocessError) as e:
            url, failed = "", e
        else:
            url = service_url()
    # The start's outcome went to /dev/null and "" (the operator's log, 2026-12-06): the turn then
    # ran --standalone and nothing said why. Said outside the lock; never the URL (whether it
    # carries the service's password was not checked)
    # A failure once while it lasts: recover asks again every RECOVER_S while a service turn waits
    # for a service that is down (_service_settle), for up to TURN_HOURS
    if failed is not None:
        if _news(("service",), said := console.err(failed)):
            console.say(SRC, "OpenCode's background service didn't start", err=said, ms=_ms(began))
    elif url:
        _SEEN.pop(("service",), None)
        console.say(SRC, "OpenCode's background service started", exit=code, ms=_ms(began))
    elif _news(("service",), code):
        console.say(SRC, "OpenCode's background service isn't up after its start", exit=code, ms=_ms(began))
    if failed is None and console.verbose():
        console.detail(SRC, console.argv(argv), exit=code, ms=_ms(began))
    return url


def service_pid() -> int | None:
    """The background service's pid (its `$XDG_STATE_HOME/opencode/service.json`, E10), None when
    none is recorded: a thread its plugin registered is the user's only while a TUI shows it."""
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    got = store.read_json(Path(base) / "opencode" / "service.json", None)
    pid = got.get("pid") if isinstance(got, dict) else None
    return pid if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 else None


def service_gone(pid: int | None) -> bool:
    """Whether the service that held an ask (its pid when carded) has gone: another one recorded,
    or none running under that pid (a zombie too). A restart's turn ended on the dead service
    before the new one recorded itself, so service.json still named the old pid and the ask read
    as cancelled (E6; #1824's CI, 2026-12-04)."""
    if service_pid() != pid:
        return True
    try:
        os.kill(pid, 0)  # type: ignore[arg-type]
    except ProcessLookupError:
        return True
    except (OSError, TypeError, ValueError):
        return False
    with contextlib.suppress(OSError, IndexError):
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z"
    return False


def opencode_host(repo: str) -> tuple[str, str]:
    """Where an OpenCode turn in ``repo`` runs: ("service", "") on the background service, else
    ("standalone", why): chat.json `opencode_host: standalone`, the project's own OpenCode config,
    no Workbench plugin, or no service after one start (service_up)."""
    got = _opencode_host(repo)
    if len(_WHY) > 256:
        _WHY.clear()
    _WHY[repo] = got[1]  # for the turn's own line (_turn_began): each is wb's own sentence
    if console.verbose() and _news(("host", repo), got):
        console.detail(SRC, "an OpenCode turn here runs " + ("on the service" if got[0] == "service" else "--standalone"),
                       repo=console.where(repo), why=got[1] or None)
    return got


_WHY: dict = {}  # a project's last answer of opencode_host: why its turns run --standalone, "" on the service


def _opencode_host(repo: str) -> tuple[str, str]:
    conf = store.read_json(chat.config_path(), {})
    if isinstance(conf, dict) and conf.get("opencode_host") == "standalone":
        return "standalone", "chat.json says opencode_host: standalone"
    if own := next((n for n in OWN_CONFIG if (Path(repo) / n).exists()), None):
        return "standalone", f"the project has its own {own}"
    if not schedule.plugin_loaded():
        return "standalone", "OpenCode doesn't load the Workbench plugin"
    if not service_up():
        return "standalone", "OpenCode's background service didn't start"
    return "service", ""


def on_service(t: dict) -> bool:
    """Whether OpenCode thread ``t`` runs on the service now: never while a turn of its runs
    --standalone (two servers would write one session), else opencode_host's answer."""
    if t.get("driver") != "opencode":
        return False
    cur = store.read_json(thread_dir(t["thread"]) / "turn.json", None)
    if isinstance(cur, dict) and cur.get("pid") != os.getpid() and running(t["thread"]) \
            and cur.get("host") != "service":
        _WHY[chat._where(t)] = "a turn of its runs --standalone"
        return False
    return opencode_host(chat._where(t))[0] == "service"


def _svc(op: str, data: dict | None = None, **params) -> dict:
    """One request to the background service (`opencode api <op>`, which finds it and its password
    itself, E10), its JSON answer; ServiceError when there is none (the service down, a refusal)."""
    if data is not None and "permissions" in data and not isinstance(data["permissions"], list):
        raise ValueError("a session's rules are a list, never null (E5)")
    argv = ["api", op, *(f"--param={k}={v}" for k, v in params.items())]
    if data is not None:
        argv += ["-d", json.dumps(data)]
    try:
        p = _oc(argv)
    except (OSError, subprocess.SubprocessError) as e:
        # _said: never str() of a timeout, which is the argv, and `-d` the turn's prompt
        raise _refusal(op, f"opencode api {op}: {_said(e)}") from None
    try:
        # an empty answer is a 204's: session.update says nothing (the private run of 2026-12-03,
        # OpenCode 2.4.1; every second turn was refused as "exit 0" until this)
        doc = json.loads(p.stdout) if p.stdout.strip() or p.returncode else {}
    except ValueError:
        doc = None
    if p.returncode or not isinstance(doc, dict):
        said = " ".join((p.stderr or p.stdout or f"exit {p.returncode}").split())
        # what the service said, with the credentials out: it is a turn's `why` and its reply
        raise _refusal(op, f"OpenCode's service refused {op}: {console.scrub(said[-2000:])[-200:]}")
    return doc


def _refusal(op: str, message: str) -> ServiceError:
    e = ServiceError(message)
    e.op = op
    return e


# What a service turn's asks never reach (#1710): Claude's turn denies them by name (schedule.DENIED)
ASK_DENY = ("git push", "git push *", "gh", "gh *")


def dispatch_rules() -> list[dict]:
    """DISPATCH_RULES, a wb turn's rules on the service: the schedule's (schedule.fire_rules:
    everything denied, then reading, wb alone in the shell, the plugin's tools), as its --standalone
    turns run under. A redirect after wb (`wb status > f`) still writes there, as on --standalone
    (E16): no deny narrow enough to keep it out without refusing a spec that holds `>`. With the
    web's answers on (#1710's asks): everything else asks instead (E5: an API-made session asks
    only by a rule), the user answering on the page (_ServiceAsks), and what Claude's turn denies
    by name denied."""
    rules = schedule.fire_rules(schedule._fire_wb(service_env()))
    if not chat.answers_on():
        return rules
    return [{"action": "*", "resource": "*", "effect": "ask"}, *rules[1:],
            *({"action": "shell", "resource": r, "effect": "deny"} for r in ASK_DENY)]


def _model_ref(model: str) -> dict:
    """`provider/id#variant` as session.create's model: {providerID, id, variant?}."""
    ref, _, variant = model.partition("#")
    provider, _, mid = ref.partition("/")
    return {"providerID": provider, "id": mid, **({"variant": variant} if variant else {})}


def _mark(tid: str, **fields) -> None:
    """Fields into this driver's turn.json (under turn.lock, while it is this process's)."""
    d = thread_dir(tid)
    with store.locked(d / "turn.lock"):
        cur = store.read_json(d / "turn.json", None)
        if isinstance(cur, dict) and cur.get("pid") == os.getpid() and any(cur.get(k) != v for k, v in fields.items()):
            store.write_json(d / "turn.json", {**cur, **fields})


def asking(tid: str) -> bool:
    """Whether thread ``tid``'s running service turn waits on a permission ask or a form (turn.json
    `asking`): an answer from the computer or the web (#1708) lets it go on."""
    cur = store.read_json(thread_dir(tid) / "turn.json", None)
    return running(tid) and isinstance(cur, dict) and bool(cur.get("asking"))


def _session_model(sid: str, variant: bool = False) -> str:
    """The `provider/id` session ``sid`` runs on now (session.get's `model`, its variant left out
    unless ``variant``), "" when the service doesn't say."""
    try:
        m = (_svc("session.get", sessionID=sid).get("data") or {}).get("model")
    except ServiceError:
        return ""
    ok = isinstance(m, dict) and all(isinstance(m.get(k), str) and m[k] for k in ("providerID", "id"))
    v = m.get("variant") if ok and variant and isinstance(m.get("variant"), str) and m["variant"] else ""
    return f"{m['providerID']}/{m['id']}" + (f"#{v}" if v else "") if ok else ""


def _unlisted(model: str, repo: str) -> str:
    """Why OpenCode doesn't offer ``model`` (`provider/id#variant`) in ``repo`` (its model.list: the
    model, and the variant among the model's), "" when it does or there is no list to tell (a failed
    read, an empty list): the plugin's `unlisted`. OpenCode takes a switch to any id and then refuses
    every prompt (the driver's third review); a headless service turn switched unchecked, and stayed
    on the model (its eighth, 2026-12-05)."""
    try:
        p = _oc(["api", "model.list"], cwd=repo)
        doc = json.loads(p.stdout) if p.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""
    listed = doc.get("data") if isinstance(doc, dict) else None
    if not isinstance(listed, list) or not listed:
        return ""
    ref, _, variant = model.partition("#")
    provider, _, mid = ref.partition("/")
    m = next((x for x in listed if isinstance(x, dict) and x.get("providerID") == provider and x.get("id") == mid), None)
    if m is None:
        return f"{ref} isn't a model OpenCode offers here"
    if variant and isinstance(m.get("variants"), list) \
            and not any(isinstance(v, dict) and v.get("id") == variant for v in m["variants"]):
        return f"{ref} has no variant {variant}"
    return ""


def _session_exists(sid: str) -> bool:
    try:
        return (_svc("session.get", sessionID=sid).get("data") or {}).get("id") == sid
    except ServiceError:
        return False


def _service_turn(t: dict, text: str, resumed: bool, model: str) -> dict:
    """One turn on the service: held while the session runs a turn of the user's (_service_hold),
    the session made with DISPATCH_RULES (or its rules set to them: a takeover left
    TAKEOVER_RULES; session.update applies from the next turn on), the prompt marked wb's
    (`metadata.wb`, so the plugin never reads it as typed), and its end waited for. ServiceError
    when the service refuses; on the way out (`wb attach --stop`) the turn is interrupted there
    too, once wb's prompt is in (never the user's while held)."""
    tid, sid, repo = t["thread"], t["session"], chat._where(t)
    rules = dispatch_rules()
    _mark(tid, host="service")  # wb attach joins it live while held too (on_service)
    exists = resumed or _session_exists(sid)
    since = _service_hold(sid) if exists else int(time.time() * 1000)
    if since is None:
        _service_said(tid, "not begun: the user's own turn in OpenCode still ran past its hours", hours=TURN_HOURS)
        return {"why": f"the user's own turn in OpenCode still ran after {TURN_HOURS} h"}
    # the setting read once after the hold, the model worked out again from that read: a setting
    # made while the user's turn ran sent the turn to the routes pin turn() had worked out before it,
    # stamped with the new setting's ts, so every read said the set model ran (the driver's
    # twenty-second review, 2026-12-06)
    setting = chat.driver_setting({"thread": tid})
    if (fresh := driver_args(t, opencode_model(), setting)[2]) != model:
        if why := unavailable("opencode", fresh):  # judged as turn() judges a turn's model
            _service_said(tid, "refused: its model can't run here", model=_name(fresh), why=why)
            return {"why": why}
        model = fresh
    wants = bool(setting.get("model") or setting.get("effort"))
    # the model the session runs on now: the last turn's on the service, as a session keeps its own;
    # `back`, what it ran before wb switched it to a setting, kept while it stays switched
    last = next((r for r in reversed(turns(tid)) if r.get("host") == "service" and r.get("model")), {})
    ran, back = last.get("model") or "", last.get("back") or ""
    if exists and setting.get("effort") and not setting.get("model"):
        # an effort alone goes on the model the session runs now (the plugin's driverApply puts it on
        # `prev`), never on the routes pin driver_args based it on: a session the user began on another
        # model moved to the pin (the driver's fourth review, 2026-12-05); none known: no switch. A
        # model cleared after a switch: on the one before it (`back`)
        base = back.partition("#")[0] or _session_model(sid) or ran.partition("#")[0]
        model = f"{base}#{setting['effort']}" if base else ""
    elif exists and not wants:
        # the setting cleared after a switch: back to the session's model before it ("" for none). A
        # clear left the session on the set model for good, an unusable one too (the driver's eighth
        # review, 2026-12-05)
        model = back
    refused = ""
    if wants and model and model != ran and _unlisted(model, repo):
        # one OpenCode doesn't offer here (the plugin's check): the session keeps its own, the row says
        # `refused` (chat.driver_ran), as the plugin's beat does (the driver's eighth review, 2026-12-05)
        refused = setting.get("model") or model
        model = "" if exists else opencode_model()
        if not exists and (why := unavailable("opencode", model)):
            # a local own: never a second orchestrator on the GPU behind a typo (the driver's ninth review)
            _service_said(tid, "refused: its model can't run here", model=_name(model), refused=_name(refused), why=why)
            return {"why": why, "refused": refused, **({"set_ts": setting["ts"]} if setting else {})}
        if exists and not ran:
            # a session wb ran no model on (its turns before ran standalone): its own, so the row keeps
            # the refusal, dropped there while every read said the refused model ran next (the
            # driver's ninth review, 2026-12-05)
            ran = _session_model(sid, variant=True)
    applied: dict = {}
    if exists:
        _svc("session.update", {"permissions": rules}, sessionID=sid)
        if model and model != ran and (wants or model == back):
            # the conversation's setting (chat.driver_set, 2026-12-05) on a session made before it:
            # session.create's model went to its first turn alone, and every later one ran on that
            # while its row said the setting (its review); switched as the plugin switches one
            with contextlib.suppress(ServiceError):
                was = back or _session_model(sid, variant=True) or ran
                _svc("session.switchModel", {"model": _model_ref(model)}, sessionID=sid)
                back = "" if model == back else was
                ran = model
        if ran:
            applied = {"model": ran, **({"set_ts": setting["ts"]} if (ran == model or refused) and setting else {})}
    else:
        _svc("session.create", {"id": sid, "agent": schedule.FIRE_AGENT,
                                **({"model": _model_ref(model)} if model else {}),
                                "location": {"directory": repo}, "title": t.get("title") or "",
                                "metadata": {"wb_thread": tid}, "permissions": rules})
        if model:
            applied = {"model": model, **({"set_ts": setting["ts"]} if setting else {})}
            if wants and not refused and model != (own := opencode_model()):
                back = own  # made on the setting: a clear goes to the session's own model, as off the service
    if applied and refused:
        applied["refused"] = refused
    if applied and back and applied["model"] != back:
        applied["back"] = back
    _mark(tid, since_ms=since)
    # the decision and its inputs, as names and counts: never the prompt, the title or the rules
    if console.verbose():
        console.detail(SRC, "service turn: " + ("its session's next" if exists else "a new session"), thread=_name(tid),
                       model=_name(applied.get("model")), set_model=_name(setting.get("model")),
                       effort=_name(setting.get("effort")), refused=_name(refused), back=_name(back), rules=len(rules),
                       prompt=console.size(text))
    _svc("session.prompt", {"text": text, "metadata": {"wb": True}}, sessionID=sid)
    asks = _ServiceAsks(t, sid)
    try:
        return {**_service_wait(tid, sid, since, asks), **applied}
    except BaseException:
        with contextlib.suppress(ServiceError, ValueError, OSError):
            _svc("session.interrupt", sessionID=sid)
        raise
    finally:
        asks.finish()


def _service_said(tid: str, what: str, **fields) -> None:
    """A service turn wb itself ends or refuses, in the log: the -p path says its own (`turn's
    driver stopped: past its hours`, `turn refused: its driver can't run here`), and here the
    operator read `turn started host=service`, then `turn ended outcome=error`, with nothing
    between (the review of 2026-12-06: `turn ended` never carries a row's `why`, which may quote
    the driver). ``what`` and a ``why`` are wb's own sentences (unavailable's: a model's id)."""
    console.say(SRC, f"service turn {what}", thread=_name(tid), **fields)


def _service_hold(sid: str) -> int | None:
    """When wb may prompt session ``sid`` (ms, read before it was seen idle): once it runs no turn.
    A turn running there now is the user's (typed in `opencode -s` after wb's last turn ended at its
    own answer, #1773, with the plugin's chat off or the TUI since closed, so the thread is still
    wb's): a prompt into it joins it (OpenCode 2.4.1 delivers one into a running turn as `steer`),
    and its steps and answer would read as wb's. So wb waits it out, never interrupting it; None
    past TURN_HOURS. The time is taken before the read, so a prompt typed after it is in the turn's
    messages (service_outcome's cut)."""
    deadline, held = time.monotonic() + TURN_HOURS * 3600, False
    while True:
        since = int(time.time() * 1000)
        if sid not in (_svc("session.active").get("data") or {}):
            if held:
                console.detail(SRC, "the user's turn in OpenCode ended: wb's goes on", session=_name(sid))
            return since
        if not held:  # once, never each pass
            held = True
            console.detail(SRC, "held: the session runs a turn of the user's", session=_name(sid))
        if time.monotonic() > deadline:
            return None
        time.sleep(POLL_S)


def _service_wait(tid: str, sid: str, since: int, asks: "_ServiceAsks | None" = None) -> dict:
    """The service turn's end: session.active every POLL_S (its pending asks and forms into
    turn.json `asking` meanwhile, each a card the user answers on the page: ``asks``), then its
    outcome from its messages."""
    deadline, quiet, asked, down = time.monotonic() + TURN_HOURS * 3600, None, -1, None
    seen = None
    while True:
        time.sleep(POLL_S)
        why = ""
        # one look, its messages' read too: a restart (E6) is seconds, so the turn ends only once the
        # service stays down. A restart between session.active and session.message.list once ended
        # the turn on that read's refusal, while the restart's own start was still under way: the
        # service it then started outlived the test that restarted it (#1824's CI, run 47383170017)
        try:
            active = sid in (_svc("session.active").get("data") or {})
            pending = _pending_asks(sid) if active else []
            waits = len(pending)
            if waits != asked:
                _mark(tid, asking=waits)
                asked = waits
            if (active, waits) != seen:  # what the poll sees, when it changes: never each pass
                seen = (active, waits)
                console.detail(SRC, "service turn", thread=_name(tid), session="active" if active else "idle", asks=waits)
            if active and asks is not None:
                why = asks.poll(pending)
            # typed in a TUI (#1773): wb's turn ends with its own prompt's answer, never waits on
            # (or, past TURN_HOURS, interrupts) the user's
            got = None if why else service_outcome(sid, since)
        except ServiceError as e:
            if down is None:  # once an outage: a restart is seconds, and the turn ends only past RESTART_S
                console.say(SRC, "OpenCode's service doesn't answer mid-turn", thread=_name(tid), op=_name(e.op))
            down = down or time.monotonic()
            if time.monotonic() - down > RESTART_S:
                raise
            continue
        if down is not None:
            console.say(SRC, "OpenCode's service answers again", thread=_name(tid))
        down = None
        if why:
            _svc("session.interrupt", sessionID=sid)  # unattended: fail
            return {"why": why}
        if not active:
            if got is not None:
                return got
            quiet = quiet or time.monotonic()
            if time.monotonic() - quiet > QUIET_S:
                _service_said(tid, "ended: the service ran no turn for the prompt", quiet_s=QUIET_S)
                return {"why": "OpenCode's service ran no turn for the prompt"}
        else:
            quiet = None
            if got is not None and got.get("taken_over"):
                return got
        if time.monotonic() > deadline:
            _svc("session.interrupt", sessionID=sid)
            _service_said(tid, "interrupted: past its hours", hours=TURN_HOURS)
            return {"why": f"stopped after {TURN_HOURS} h"}


def _pending_asks(sid: str) -> list[dict]:
    """The permission asks and forms of session ``sid`` waiting for an answer, each with `kind`
    permission|question."""
    out = []
    for op, kind in (("session.permission.list", "permission"), ("session.form.list", "question")):
        with contextlib.suppress(ServiceError):
            out += [{**r, "kind": kind} for r in _svc(op, sessionID=sid).get("data") or []
                    if isinstance(r, dict) and isinstance(r.get("id"), str)]
    return out


def _pending(sid: str) -> int:
    """How many permission asks and forms of session ``sid`` wait for an answer."""
    return len(_pending_asks(sid))


def _svc_call(method: str, path: str, data: dict | None = None) -> bool:
    """`opencode api <METHOD> <path> [--data]`, the OpenCode plugin's way to answer an ask (answers.ts
    relay): whether the service took it."""
    try:
        p = _oc(["api", method, path, *(("--data", json.dumps(data)) if data is not None else ())])
    except (OSError, subprocess.SubprocessError):
        return False
    return p.returncode == 0


def _form_questions(form: dict) -> tuple[list[dict], list[dict]]:
    """A question form's questions as a card carries them, and its fields (`q<n>`: OpenCode's question
    tool, the plugin's questionsOf)."""
    import re
    fields = [f for f in form.get("fields") or [] if isinstance(f, dict) and re.fullmatch(r"q\d+", str(f.get("key")))]
    opts = lambda f: [o for o in f.get("options") or [] if isinstance(o, dict) and isinstance(o.get("label"), str)]  # noqa: E731
    qs = [{"header": str(f.get("title") or ""), "question": str(f.get("description") or ""),
           "multiple": f.get("type") == "multiselect", "custom": f.get("custom") is not False,
           "options": [{"label": o["label"], **({"description": str(o["description"])} if o.get("description") else {})}
                       for o in opts(f)]} for f in fields]
    return qs, [{"key": str(f["key"]), "multiple": f.get("type") == "multiselect",
                 "values": {o["label"]: str(o.get("value", o["label"])) for o in opts(f)}} for f in fields]


def _form_answer(fields: list[dict], answers: list) -> dict:
    """The form's answer from the page's (a label each, or typed text: the plugin's formAnswer)."""
    out: dict = {}
    for i, f in enumerate(fields):
        picked = [f["values"].get(str(a), str(a)) for a in (answers[i] if i < len(answers) and isinstance(answers[i], list) else [])]
        if picked:
            out[f["key"]] = picked if f["multiple"] else picked[0]
    return out


class _ServiceAsks:
    """A service turn's asks waiting for the user on the page (#1710, permit.py): each pending
    permission ask or form a card (unless the OpenCode plugin made one for it: #1708's, it hands
    that answer on itself), the user's signed answer relayed over `opencode api`, and each closed
    unanswered at permit.ASK_WAIT: rejected, and under `fail` the turn interrupted. With the web's
    answers off, each is rejected at once (permit.DENY `off`): the session may still ask under the
    rules a turn began with (session.update applies from the next turn on), and nothing else would
    end it. One gone without wb's reply was answered at a TUI, or lost with a service restart (E6:
    gone)."""

    def __init__(self, t: dict, sid: str):
        self.t, self.sid, self.tid = t, sid, t["thread"]
        self.mode = permit.thread_mode(t)
        self.open: dict[str, permit.Ask] = {}
        self.seen: dict[str, float] = {}     # an ask not carded yet: when it was first seen (store.now)
        self.done: set[str] = set()          # asks this turn ended: never carded or refused twice
        self.claimed: set[str] = set()       # the plugin's cards each one of this turn's asks holds

    def _base(self, kind: str, rid: str) -> str:
        sid = self.sid.replace("/", "")
        return f"/api/session/{sid}/{'permission' if kind == 'permission' else 'form'}/{rid.replace('/', '')}"

    def _reply(self, a: permit.Ask, rid: str, how: str, answers=None, message: str = "") -> bool:
        base = self._base(a.kind, rid)
        if a.kind == "permission":
            return _svc_call("POST", base + "/reply", {"decision": how, **({"message": message} if message else {})})
        if how == "answer":
            return _svc_call("POST", base + "/reply", {"answer": _form_answer(getattr(a, "fields", []), answers or [])})
        return _svc_call("DELETE", base)

    def _ask(self, r: dict, at: float | None = None) -> permit.Ask:
        """OpenCode's pending ask ``r`` as a permit.Ask (not posted), its deadline from ``at``."""
        if r["kind"] == "question":
            qs, fields = _form_questions(r)
            a = permit.Ask(thread_dir(self.tid), self.mode, permit.ASK_WAIT, self.tid, "question", "",
                           "question", qs, session=self.sid, pid=service_pid(), driver="opencode")
            a.fields = fields  # type: ignore[attr-defined]
        else:
            what = " ".join(str(x) for x in r.get("resources") or r.get("patterns") or [] if isinstance(x, str))
            a = permit.Ask(thread_dir(self.tid), self.mode, permit.ASK_WAIT, self.tid,
                           str(r.get("action") or r.get("permission") or "permission")[:200], what[:chat.ASK_SENT],
                           session=self.sid, pid=service_pid(), driver="opencode")
        if at is not None:
            a.at = at
        a.plugin = ""  # type: ignore[attr-defined]  # the plugin's card it holds, when wb made none
        return a

    def _plugin_card(self, kind: str, what: str, since: float) -> str:
        """The OpenCode plugin's open card (#1708) for an ask of this session first seen at ``since``,
        not another of this turn's asks': of its kind, one naming ``what`` first, then the oldest;
        else "". The plugin cards an ask CARD_AFTER_MS after it comes up, so one made since it was
        seen (less a poll) is its."""
        mine = [c for c in chat.asks_open() if c.get("session") == self.sid and not c.get("headless")
                and c.get("ask", "permission") == kind and c.get("id") not in self.claimed
                and float(c.get("ts") or 0) >= since - POLL_S - 1]
        def named(c: dict) -> int:  # a card cut at ASK_TEXT ends "…" (#1813): it names ``what`` by its start
            text = str(c.get("text") or "")
            return 0 if what and (what in text or c.get("cut") and what.startswith(text[:-1])) else 1
        return min(mine, key=lambda c: (named(c), float(c.get("ts") or 0)))["id"] if mine else ""

    def _off(self, now: dict) -> None:
        """The web's answers are off: every pending ask refused at once, its card (if any) settled."""
        for rid, r in now.items():
            if rid in self.done:
                continue
            a = self.open.pop(rid, None) or self._ask(r)
            self.seen.pop(rid, None)
            permit.close(a.card or getattr(a, "plugin", ""), "refused")
            a.ended("off")
            self._reply(a, rid, "reject", message=permit.DENY["off"])
            self.done.add(rid)

    def poll(self, pending: list[dict]) -> str:
        """One look: new asks carded, answers relayed, the overdue closed; under `fail` the reason
        the turn ends, else ""."""
        now = {r["id"]: r for r in pending}
        for rid in [x for x in self.seen if x not in now]:
            del self.seen[rid]
        if not chat.answers_on():
            self._off(now)
        clock = store.now()
        for rid, r in now.items():
            if rid in self.open or rid in self.done:
                continue
            first = self.seen.setdefault(rid, clock)
            what = " ".join(str(x) for x in r.get("resources") or r.get("patterns") or [] if isinstance(x, str))
            claim = self._plugin_card(r["kind"], what, first)
            if not claim and clock - first < min(PLUGIN_GRACE, permit.ASK_WAIT / 2):
                continue  # the plugin may card it yet: one card an ask, never two
            del self.seen[rid]
            a = self._ask(r, first)
            if claim:
                a.plugin = claim  # type: ignore[attr-defined]
                self.claimed.add(claim)
            else:
                try:
                    a.post()
                except (OSError, ValueError) as e:  # no card: it closes unanswered at its deadline, as before
                    # an OSError's errno and file; any other by its type: its words may quote the ask
                    console.say(SRC, "an ask couldn't be posted", thread=_name(self.tid), kind=a.kind,
                                err=console.err(e) if isinstance(e, OSError) else type(e).__name__)
            self.open[rid] = a
        for rid, a in list(self.open.items()):
            plugin = getattr(a, "plugin", "")
            if rid not in now:  # answered at a TUI or the plugin's card, or a restart dropped it (E6)
                how = "gone" if service_gone(a.pid) else "web" if plugin and chat.ask_signed(plugin) else "terminal"
                permit.close(a.card, how)
                a.ended(how)
                del self.open[rid]
                self.done.add(rid)
                continue
            got = chat.ask_signed(a.card) if a.card else None
            if got:  # written before its close: chat.ask_answer refuses one after it
                reply = got.get("reply")
                if reply == "once" and a.kind == "permission" or reply == "answer" and a.kind == "question":
                    ok = self._reply(a, rid, reply, got.get("answers"))
                else:
                    reply = "reject"
                    ok = self._reply(a, rid, "reject", message=permit.DENY["reject"])
                permit.close(a.card, "web" if ok else "refused", reply)
                a.ended("web" if ok else "refused", reply)
                del self.open[rid]
                self.done.add(rid)
                continue
            if a.card and any(c.get("id") == a.card and "answer" in c for c in chat.asks_open()):
                permit.close(a.card, "refused")  # an answer the server didn't sign: never the user's
                a.ended("unsigned")
                self._reply(a, rid, "reject", message=permit.DENY["unsigned"])
                del self.open[rid]
                self.done.add(rid)
                continue
            if a.left() <= 0:
                # an answer that came just before the close is taken: wb's card's on the next look,
                # the plugin's by the plugin (its card for this ask alone settles: never another's)
                if not a.expire() or plugin and not chat.ask_expire(plugin):
                    continue
                text = a.unanswered()
                self._reply(a, rid, "reject", message=text)
                del self.open[rid]
                self.done.add(rid)
                if self.mode == "fail":
                    return (permit.failed_since(thread_dir(self.tid), a.at) or {}).get("why") or text
        return ""

    def finish(self) -> None:
        """The turn ended with asks still carded: they went with it, or with the service when it
        restarted under them (E6: a turn that ended before the next look closed a dropped ask as
        cancelled, #1819's CI, 2026-12-04)."""
        for a in self.open.values():
            how = "gone" if service_gone(a.pid) else "cancelled"
            permit.close(a.card, how)
            a.ended(how)
        self.open.clear()


def _typed(m: dict) -> bool:
    """A user message typed in a TUI: unmarked, as the plugin's typedByUser reads a prompt (wb's
    carries `metadata.wb`, the plugin's own deliveries their `source`)."""
    return m.get("type") == "user" and not m.get("metadata")


def service_outcome(sid: str, since: int, final: bool = False) -> dict | None:
    """A service turn's row fields and final text (`text`) from session ``sid``'s assistant
    messages since ``since`` (ms) that answer wb's prompt, newest first: `opencode` {steps, input,
    output, cache_read, cache_write, usd} and `outcome` ran; an `aborted` error (an interrupt, a
    restart) `interrupted`, another error its message as `why`. A prompt typed in a TUI since
    (#1773: the user took it over; one typed just before wb's, its turn joined by wb's prompt) ends
    them: what answers it is the user's, never wb's reply nor its thread's spend; the row says
    `taken_over`, and with no text of wb's, TAKEN_REPLY. None while it has none, or its newest
    isn't finished; ``final`` (the session runs no more: recover's), an unfinished newest is a cut
    turn, `interrupted` with what its steps cost: a restart's, settled as {}, lost them (#1801)."""
    got = _svc("session.message.list", sessionID=sid, order="desc", limit="200").get("data") or []
    at = lambda m: float((m.get("time") or {}).get("created") or 0)  # noqa: E731
    # the list is newest first (created, then id, descending): reversed before the stable sort, so
    # a typed prompt and the step OpenCode starts for it in the same ms stay prompt-then-step
    # (#1773's second review: the step sorted first was billed to wb's thread as its reply)
    msgs = sorted((m for m in reversed(got) if isinstance(m, dict) and at(m) >= since), key=at)
    cut = next((i for i, m in enumerate(msgs) if _typed(m)), None)  # never wb's own (metadata.wb)
    mine = [m for m in msgs[:cut] if m.get("type", "assistant") == "assistant"][::-1]
    if not mine:
        return None if cut is None else {"opencode": {"steps": 0}, "session": sid, "outcome": "ran",
                                         "taken_over": True, "text": TAKEN_REPLY}
    last = mine[0]
    err = last.get("error") if isinstance(last.get("error"), dict) else None
    unfinished = not err and not (last.get("time") or {}).get("completed")
    if unfinished and not final:
        return None
    use = {"steps": len(mine), "input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
    usd = 0.0
    for m in mine:
        tok = m.get("tokens") if isinstance(m.get("tokens"), dict) else {}
        cache = tok.get("cache") if isinstance(tok.get("cache"), dict) else {}
        use["input"] += int(tok.get("input") or 0)
        use["output"] += int(tok.get("output") or 0) + int(tok.get("reasoning") or 0)
        use["cache_read"] += int(cache.get("read") or 0)
        use["cache_write"] += int(cache.get("write") or 0)
        if isinstance(c := m.get("cost"), (int, float)) and not isinstance(c, bool):
            usd += c
    row: dict = {"opencode": {**use, **({"usd": round(usd, 4)} if usd else {})}, "session": sid}
    if usd:
        row["usd"] = round(usd, 4)
    if unfinished:
        row.update(outcome="interrupted", why="cut before it finished")
    elif err and err.get("type") == "aborted":
        row.update(outcome="interrupted", why="interrupted in OpenCode")
    elif err:
        # a provider's words, with the credentials out: this is the turn's row and its reply
        row["why"] = console.scrub(str(err.get("message") or err.get("type") or "an error")[:2000])[:200]
        # its error row's code (the batch's first review, 2026-12-05: on the service, the default
        # host, a 429 or a spent quota told the sender `unknown`, with no reset)
        row.update(opencode_failure(err))
    else:
        row["outcome"] = "ran"
    said = next(([c["text"] for c in m.get("content") or [] if isinstance(c, dict) and c.get("type") == "text"
                  and isinstance(c.get("text"), str) and c["text"].strip()] for m in mine
                 if any(isinstance(c, dict) and c.get("type") == "text" for c in m.get("content") or [])), [])
    if cut is not None:
        row["taken_over"] = True
    if said or cut is not None:
        row["text"] = "\n".join(said) or TAKEN_REPLY
    return row


def _service_row(t: dict, text: str, resumed: bool, model: str) -> dict:
    """turn()'s fields for a turn on the service: `host`, the model, and _service_turn's, or the
    service's refusal as `why`."""
    row: dict = {"host": "service"}  # its model only once on the session (_service_turn's)
    try:
        row.update(_service_turn(t, text, resumed, model))
    except ServiceError as e:
        row["why"] = str(e)
        # which request, never what the service said of it (`why` quotes that, for the reply)
        console.say(SRC, "OpenCode's service refused the turn", thread=_name(t["thread"]), op=_name(e.op))
    return row


def took_over(tid: str, pid: int) -> bool:
    """A TUI took thread ``tid`` over on the service (the plugin's `wb chat thread`, the service's
    ``pid``): its session's rules TAKEOVER_RULES from its next turn, the user's own. False when
    the registration isn't the service's, or the service didn't take it."""
    t = chat.thread_record(tid)
    if not (t and t.get("dispatch") and t.get("driver") == "opencode") or pid != service_pid():
        return False
    try:
        _svc("session.update", {"permissions": TAKEOVER_RULES}, sessionID=t["session"])
    except ServiceError:
        console.say(SRC, "takeover in OpenCode: the service didn't take the user's rules", thread=_name(tid))
        return False
    console.say(SRC, "taken over in OpenCode: the session's rules are the user's from its next turn", thread=_name(tid))
    return True


def _service_settle(t: dict, cur: dict) -> dict | None:
    """recover's for a service turn whose driver is gone: None while the session still runs (the
    service outlived wb), or while the service is down and won't start (service_up): its messages
    say how the turn ended once it answers; else its outcome (service_outcome; {} when it has none,
    or the service, up, refuses to say). The service has no unit (E10): after a reboot it is down
    when the chat server first recovers, and settling then as {} lost what the turn's steps cost and
    a finished turn's answer, which carry-on then paid for again (#1801's review, 2026-12-04)."""
    sid = t["session"]
    if not cur.get("since_ms"):
        return {}  # held (_service_hold) or cut before wb's prompt: nothing on the service is wb's
    since = int(cur["since_ms"])
    for again in (False, True):
        try:
            if sid in (_svc("session.active").get("data") or {}):  # the user's turn after a takeover: not wb's (#1773)
                return got if (got := service_outcome(sid, since)) and got.get("taken_over") else None
            return service_outcome(sid, since, final=True) or {}
        except ServiceError:
            if service_url():
                return {}  # up, and it refused: nothing more to learn by waiting
            if again or not service_up():
                return None  # down: turn.json stays until it answers, or TURN_HOURS
    return None


def _owed(tid: str, msgs: list[dict], since: float) -> list[str]:
    """Which of ``msgs`` no row of the driver's in thread ``tid`` since ``since`` answered: by
    `re`, or (the user's) one to the user that answers none in particular."""
    # a turn's mirrored answer (#1706), an ask's row (#1710), a host's note (a driver change's, posted
    # mid-turn, 2026-12-05: it read as the turn's answer, and the turn's own was dropped): nothing
    rows = [r for r in chat.thread_rows(tid, 1000) if r.get("from") == "claude" and not r.get("mirror")
            and not r.get("ask") and not r.get("note") and not chat.retried(r) and r.get("ts", 0) >= since]
    out = []
    for m in msgs:
        user = m.get("from") == "user"
        if not any(m["id"] in (r.get("re") or []) or (user and not r.get("re") and "user" in (r.get("to") or ["user"]))
                   for r in rows):
            out.append(m["id"])
    return out


def turn(t: dict, msgs: list[dict]) -> dict:
    """One turn of thread ``t`` with messages ``msgs`` (already acknowledged): run, its row in the
    ledger, its answer to what it left unanswered, and its end. A turn a restart cut before it
    (interrupted.json, recover) is quoted first, once. A sandboxed conversation's (Phase 4) is
    sandbox.turn's, whole: never the orchestrator's model, OpenCode's background service, nor a
    standalone run outside its profile's lane."""
    if chat.sandboxed(t):
        from . import sandbox
        return sandbox.turn(t, msgs)
    tid, driver, session = t["thread"], t["driver"], t["session"]
    ids = [m["id"] for m in msgs]
    began = store.now()
    row: dict = {"ts": began, "ids": ids, "driver": driver, "outcome": "error"}
    if driver == "agy":
        prev_cid = next((r["session"] for r in reversed(turns(tid)) if schedule.session_of(r.get("session"))), "")
        if prev_cid:
            session = prev_cid
            if t.get("session") != prev_cid:
                t = {**t, "session": prev_cid}
        resumed = bool(prev_cid)
    else:
        resumed = any(r.get("session") == session for r in turns(tid))
    own = opencode_model() if driver == "opencode" else ""
    setting = chat.driver_setting({"thread": tid})  # read once: the argv, set_ts and refusals all from it
    flags, set_env, model = driver_args(t, own, setting)
    if (st := setting.get("ts")) and not (driver == "opencode" and on_service(t)):
        row["set_ts"] = st  # the setting this turn runs with (chat._ran_since); a service turn's once applied
        if refused := _refused_before(tid, setting):  # its engine refused it already: the session's own
            row["refused"] = refused
            flags, model = _without_model(driver, flags, model, own)
            console.detail(SRC, "the set model was refused before: the session's own", thread=_name(tid),
                           refused=_name(refused), model=_name(model))
    if driver in ("claude", "agy"):
        if "--model" in flags:
            row["model"] = flags[flags.index("--model") + 1]
        if "--effort" in flags:
            row["effort"] = flags[flags.index("--effort") + 1]
        elif driver == "claude" and (eff := set_env.get(EFFORT_ENV)):
            row["effort"] = eff  # what this turn ran on: GET /api/driver's report for it (chat.driver_ran)
    cut_at = thread_dir(tid) / "interrupted.json"
    cut = store.read_json(cut_at, None)
    cut_at.unlink(missing_ok=True)  # quoted once, run or not
    stop_at = thread_dir(tid) / STOPPED_FILE
    stopped = store.read_json(stop_at, None)
    stopped = stopped if isinstance(stopped, dict) and not _held_since(tid, float(stopped.get("ts") or 0)) else None
    (thread_dir(tid) / permit.FAILED).unlink(missing_ok=True)
    why = unavailable(driver, model if driver == "opencode" else None)
    if not why or stopped is None:
        # said once, by a turn that sends its prompt; a stale one goes unsaid. A turn that can't run
        # keeps it for the next (the stop note's third review, 2026-12-05: unlinked first, the line
        # was lost for good)
        stop_at.unlink(missing_ok=True)
    if why:
        row["why"] = why
        # unavailable's own sentence (a binary not found, a model's id): nothing of the turn's in it
        console.say(SRC, "turn refused: its driver can't run here", thread=_name(tid), driver=driver, msgs=len(msgs),
                    why=why)
    elif driver == "opencode" and on_service(t):  # live on OpenCode's background service (#1748)
        _turn_began(tid, driver, "service", msgs, resumed, cut, row, model)
        row.update(_service_row(t, prompt(t, msgs, not resumed, cut if isinstance(cut, dict) else None, "service", stopped),
                                resumed, model))
    else:
        argv, add = _argv(t, prompt(t, msgs, not resumed, cut if isinstance(cut, dict) else None, stopped=stopped), resumed, model)
        if flags:  # before `--` (or `-p`) and the prompt
            idx = argv.index("--") if "--" in argv else next(i for i, x in enumerate(argv)
                                                             if x == "-p" or x.startswith("-p="))
            argv[idx:idx] = flags
        add = {**add, **set_env}
        if model:
            row["model"] = model
        _turn_began(tid, driver, "standalone" if driver == "opencode" else "print", msgs, resumed, cut, row, model,
                    _WHY.get(chat._where(t)) if driver == "opencode" else None)
        try:
            run = lambda a: _run(tid, a, {**env(chat._where(t), tid), **add}, chat._where(t))  # noqa: E731
            def attempt(a: list[str]) -> subprocess.CompletedProcess:
                p = run(a)
                if driver == "claude" and "--session-id" in a and p.returncode and "already in use" in (p.stderr or ""):
                    # the session exists (a first turn cut after Claude Code made it, or a terminal's
                    # /clear id): resumed instead, once (E15: a reused --session-id always fails so)
                    console.detail(SRC, "retry: the session exists, resumed instead", thread=_name(tid),
                                   exit=p.returncode)
                    p = run([*a[:(i := a.index("--session-id"))], "--resume", *a[i + 1:]])
                return p
            p, blocked = attempt(argv), ""
            if p.returncode and "refused" not in row and (setting.get("model") or setting.get("effort")) and (
                    "--model" in argv and _claude_no_model(p.stdout or "") if driver == "claude"
                    else driver == "opencode" and model != own
                    and _opencode_no_model(_opencode_outcome(p.returncode, p.stdout or "", ""))):
                # the set model is none the engine has: once more on the session's own (OPENCODE_NO_MODEL)
                row["refused"] = setting.get("model") or model
                flags, retry = _without_model(driver, flags, model, own)
                # OpenCode's own may be local: judged as any turn's model, never a second orchestrator on
                # the GPU behind a typo (the driver's ninth review, 2026-12-05)
                blocked = unavailable(driver, retry) if driver == "opencode" else ""
                console.detail(SRC, "the engine has no such model: " + ("and the session's own can't run here" if blocked
                                                                         else "once more on the session's own"),
                               thread=_name(tid), refused=_name(row["refused"]), model=_name(retry), exit=p.returncode)
                if blocked:
                    row.pop("model", None)
                else:
                    argv = ([*argv[:(i := argv.index("--model"))], *argv[i + 2:]] if driver == "claude"
                            else [*argv[:(i := argv.index("-m") + 1)], retry, *argv[i + 1:]])
                    model = retry
                    if model:
                        row["model"] = model
                    else:
                        row.pop("model", None)
                    p = attempt(argv)
            row["exit"] = p.returncode
            row.update((_opencode_outcome if driver == "opencode" else _agy_outcome if driver == "agy"
                        else _claude_outcome)(p.returncode, p.stdout or "", p.stderr or ""))
            if blocked:
                row["why"] = blocked
            if driver == "claude" and row.get("refused") and (on := _claude_ran_on(p.stdout or "")):
                row["model"] = on  # what ran in its place: GET /api/driver's report (chat.driver_ran)
        except subprocess.TimeoutExpired:
            row["why"] = f"stopped after {TURN_HOURS} h"
            console.say(SRC, "turn's driver stopped: past its hours", thread=_name(tid), driver=driver, hours=TURN_HOURS)
        except OSError as e:
            row["why"] = f"{argv[0]}: {e.strerror or e}"
            console.say(SRC, "turn's driver didn't start", thread=_name(tid), driver=driver, err=console.err(e))
    if driver == "opencode" and row.get("outcome") == "ran":
        row["session"] = session  # its id is wb's (--session): it exists now
    if driver == "agy":
        t = _agy_capture_session(t, row.get("session"))
    # a carried-on turn (nothing new: resume_after_restart) answers what the cut one had taken
    answers = msgs or ([m for m in cut.get("messages") or [] if isinstance(m, dict) and m.get("id")]
                       if isinstance(cut, dict) else [])
    return _close(t, row, answers, began, journal=True)


def _turn_began(tid: str, driver: str, host: str, msgs: list, resumed: bool, cut, row: dict, model: str,
                why: str | None = None, profile: str | None = None) -> None:
    """A turn's start, for the log: which conversation, on what, how many messages it took (never
    one of them), and the model and effort it runs with, as the names its row keeps. ``why``: an
    OpenCode turn's reason to run --standalone and not on the service (opencode_host's sentence).
    ``profile``: a sandboxed conversation's (its file's name: an id, Phase 4)."""
    # Record the turn's actual driver in turn.json (#1918, 2026-12-08): a sandboxed thread's
    # roster row names "opencode", while a claude-code role runs `claude -p`, so _from_events /
    # _recover_turn must read turn.json's `driver` rather than t["driver"].
    _mark(tid, driver=driver)
    console.say(SRC, "turn started", thread=_name(tid), driver=driver, host=host, msgs=len(msgs),
                session="resumed" if resumed else "new", carries="a cut turn" if isinstance(cut, dict) else None,
                model=_name(row.get("model") or model), effort=_name(row.get("effort")),
                refused=_name(row.get("refused")), why=why or None, profile=_name(profile))


def _turn_ended(tid: str, row: dict, what: str = "turn ended") -> None:
    """A turn's end, for the log, from its turns.jsonl row: outcome, the driver's exit, seconds,
    what it cost, its error's code, how many asks it raised. Never `why` (it may quote the driver:
    its stderr, the service's answer, an ask's command), never its text."""
    try:
        s = round(float(row["end"]) - float(row["ts"]), 1)
    except (KeyError, TypeError, ValueError):
        s = None
    asks, ids = row.get("asks"), row.get("ids")
    console.say(SRC, what, thread=_name(tid), driver=_name(row.get("driver")), host=_name(row.get("host")),
                outcome=_name(row.get("outcome")), exit=row.get("exit"), s=s, usd=row.get("usd"),
                error=_name(row.get("error")), unattended=_name(row.get("unattended")),
                asks=len(asks) if isinstance(asks, list) else None, msgs=len(ids) if isinstance(ids, list) else None,
                taken_over=row.get("taken_over") or None, refused=_name(row.get("refused")),
                profile=_name(row.get("profile")))


def _close(t: dict, row: dict, answers: list[dict], began: float, journal: bool = False) -> dict:
    """A turn's end, from its ``row`` (its final text in `text`): its asks (#1710's, permit.py: how
    each ended; under `fail`, one nobody answered ended it), what it says, then _end's. ``journal``
    (the driver's): that end is written into turn.json first, so a driver killed after its answer
    leaves recover the answer to send, never the turn to run (and pay for) again (#1802)."""
    tid = t["thread"]
    text = row.pop("text", "")
    if asked := permit.asked_since(thread_dir(tid), began):
        row["asks"] = [{k: a[k] for k in ("tool", "how", "reply") if a.get(k)} for a in asked]
    if failed := permit.failed_since(thread_dir(tid), began):
        row.update(outcome="error", why=failed.get("why") or "an ask nobody answered", unattended="fail")
        text = ""
    said = text.strip() if row["outcome"] == "ran" else FAIL_REPLY.format(why=row["why"]) if failed else \
        f"Workbench couldn't run the turn: {row.get('why') or 'no answer'}."
    end = {"row": {**row, "end": store.now()}, "said": said, "answers": [m["id"] for m in answers],
           "ended": row["ids"] or [m["id"] for m in answers]}
    kept = None
    if journal and chat.sandboxed(t):
        # a sandboxed conversation's answer is its words: journaled in its backing task, turn.json
        # naming only the file and the turn (the reach review, 2026-12-07: `said` sat in
        # chat/headless/<thread>/turn.json, and for good when the driver died after it)
        kept = words_dir(t) / END_FILE
        store.write_json(kept, end)
        _mark(tid, end={"row": {"ts": row["ts"]}, "kept": END_FILE})
    elif journal:
        _mark(tid, end=end)
    _turn_ended(tid, end["row"])  # after its journal, before its row and reply: said even if those fail
    _end(t, end)
    if kept:
        kept.unlink(missing_ok=True)  # done: a driver killed past here leaves recover its row to find
    return row


def _journaled(t: dict, end) -> dict | None:
    """turn.json's `end` (_close's journal) whole: a sandboxed conversation's from its backing
    task (END_FILE), only when it is that turn's; None when there is none to replay."""
    if not (isinstance(end, dict) and isinstance((end.get("row") or {}).get("ts"), (int, float))):
        return None
    if end.get("kept") != END_FILE:
        return end
    full = store.read_json(words_dir(t) / END_FILE, None)
    return full if isinstance(full, dict) and isinstance(full.get("row"), dict) \
        and full["row"].get("ts") == end["row"]["ts"] else None


def _end(t: dict, end: dict) -> None:
    """A turn's end as _close journaled it (turn.json `end`): its turns.jsonl row, its answer to
    what it left unanswered, their turn end, each once, so recover replays one a driver left
    half-done (#1802: a crash between the row and the reply lost the answer, and the next turn paid
    for it again; one after the reply ran the answered message twice)."""
    tid, row, d = t["thread"], end["row"], thread_dir(t["thread"])
    if not _row_since(d, row["ts"], row["ids"]):
        if chat.sandboxed(t) and "why" in row:
            # a failed sandboxed turn's `why` may be OpenCode's error text, or its server's (the
            # reach review, 2026-12-07): the row whole in its backing task, turns.jsonl its code alone
            store.append_jsonl(words_dir(t) / "turns.jsonl", row)
        store.append_jsonl(d / "turns.jsonl", {k: v for k, v in row.items() if k != "why" or not chat.sandboxed(t)})
    msgs = [m for m in (chat.inbound_at(i) for i in end.get("answers") or []) if isinstance(m, dict)]
    if end.get("said") and (owed := _owed(tid, msgs, row["ts"])):
        if row.get("outcome") != "error" or row.get("unattended"):
            # a turn that ran, and one that didn't fail on its host (the batch's first review,
            # 2026-12-05): stopped in OpenCode (`interrupted`), or ended by wb's own `unattended:
            # fail` (an ask nobody answered), read as a host's error `unknown`: their plain answer
            chat.reply(chat.turn_answer(end["said"]), to=owed, auto=True, thread=tid, turn_by=t["session"],
                       driver={"tool": t["driver"]}, **_own(t))
        else:  # a turn that failed on its host is an error row (2026-12-05): its sender's client stops waiting
            chat.failed_reply(end["said"], owed, row.get("error") or "unknown", "manual", row.get("resets_at"),
                              thread=tid, turn_by=t["session"], driver={"tool": t["driver"]}, **_own(t))
    ids = end.get("ended") or []
    if ids and not any(r.get("by") == t["session"] and set(ids) <= set(r.get("ids") or [])
                       and float(r.get("ended") or 0) >= row["end"] for r in chat._turns()):
        chat.turn_ended(ids, by=t["session"], thread=tid)


def _row_since(d: Path, since: float, ids: list) -> dict | None:
    """The turns.jsonl row of thread directory ``d``'s turn that took ``ids`` and began at
    ``since`` or after, if one was written (the turn's own, or kill's)."""
    return next((r for r in reversed(store.read_jsonl(d / "turns.jsonl")[0]) if isinstance(r, dict)
                 and float(r.get("ts") or 0) >= since and r.get("ids") == ids), None)


FAIL_REPLY = "Workbench ended the turn: {why}."  # unattended: fail (#1710)


def _hand_off(msgs: list[dict]) -> None:
    """Messages held for a headless thread a terminal takes over (#1711): into open.json, for the
    hosts, as any message to a conversation that listens."""
    if msgs:
        chat._open_update(lambda w: [w["messages"].setdefault(m["id"], m) for m in msgs])
        console.detail(SRC, "messages handed to the hosts: a terminal has the conversation", msgs=len(msgs))


# Taking a headless thread over in a terminal (#1711, 2026-12-03). Two processes resuming one Claude
# session lose messages (Claude Code's docs), so the way back is one writer: `wb chat thread attach`
# stands the thread by under its turn.lock (chat.dispatched: no turn starts after it, and a send to
# it goes to the hosts, the terminal that resumes it), hands what waits to open.json, and waits for
# a running turn to end before it prints the command. The resumed session's registration (`wb chat
# thread`) is the roster's `attach`, as any `claude --resume` in a new process.
ATTACH_WAIT = 90  # seconds `wb chat thread attach` waits for a running turn: Claude's Bash stops at 2 min


def turn_began(tid: str) -> float | None:
    """When the turn running in thread ``tid`` began (its driver's start, or the last turn's end
    after it), None when none runs."""
    cur = store.read_json(thread_dir(tid) / "turn.json", None)
    if not (isinstance(cur, dict) and _live(cur)):
        return None
    ends = [r["end"] for r in turns(tid) if isinstance(r.get("end"), (int, float))]
    return max([float(cur.get("ts") or 0), *ends])


def _standby(t: dict, holder: int | None = None) -> None:
    chat._thread_row("standby", t["thread"], {k: t.get(k) for k in chat.THREAD_FIELDS if k != "follows"}
                     | {"driver": t["driver"]}
                     | ({"attaching": {"pid": holder, "start": chat._started(holder)}} if holder else {}))


def _stood_by(t: dict | None) -> bool:
    """Whether thread ``t`` is one wb runs, stood by for a terminal none has registered from yet."""
    return isinstance(t, dict) and t.get("state") == "standby" and not t.get("pid") \
        and bool(t.get("dispatch") or t.get("headless"))


def stop(tid: str, wait: float = ATTACH_WAIT, holder: int | None = None) -> float | None:
    """Stop wb's turns in thread ``tid`` for a terminal to take it over (#1711): no turn starts
    after this, what waits goes to the hosts, and a running turn is waited for up to ``wait``
    seconds. ``holder``: the process that waits (`wb attach`'s own), which holds the stand-by for
    as long as it runs, past STANDBY_GRACE (#1770; release ends it). None once no turn runs, else
    when the one still running began."""
    d = thread_dir(tid)
    d.mkdir(parents=True, exist_ok=True)
    with store.locked(d / "turn.lock"):  # the driver reads the thread under it before each turn
        t = chat.thread_record(tid)
        stood = bool(chat.dispatched(t) or (holder and _stood_by(t) and not chat.attaching(t)))
        if stood:
            _standby(t, holder)
        if not running(tid):  # one held and never taken (its start failed): the driver hands off the rest
            with store.locked(chat.chat_dir() / "claims.lock"):
                _hand_off(waiting(tid))
    if stood:  # outside the lock
        console.say(SRC, "conversation stood by for a terminal: wb starts no turn in it", thread=_name(tid),
                    holder=holder)
    deadline = time.monotonic() + max(0.0, wait)
    while running(tid) and time.monotonic() < deadline:
        time.sleep(0.1)
    return turn_began(tid)


def release(tid: str, holder: int) -> None:
    """The wait of ``holder`` (stop's) is over (#1770): a fresh stand-by row without it, so the
    terminal still gets STANDBY_GRACE from now to register; nothing once another row came since."""
    d = thread_dir(tid)
    with store.locked(d / "turn.lock"):
        t = chat.thread_record(tid)
        if _stood_by(t) and (t.get("attaching") or {}).get("pid") == holder:
            _standby(t)
            console.detail(SRC, "stand-by renewed: its terminal's wait is over", thread=_name(tid), holder=holder)


STOP_REPLY = "Workbench stopped the turn: the conversation was taken over in a terminal."
# ... and what came while that turn ran (#1771): held for wb's next turn, which the stand-by never
# starts, it went nowhere, and the reply above was all its sender's wait got
STOP_HANDED = " Messages sent since then wait for that terminal, which answers them."
# ... or, on OpenCode's background service, where wb runs it still: the stopped turn's driver was the
# one that would have taken it, so kill starts the next turn (#1771's second review)
STOP_NEXT = " Messages sent since then start Workbench's next turn now."
STOP_GRACE = 10  # seconds a stopped turn's processes get between SIGTERM and SIGKILL


def kill(tid: str, why: str = "taken over in a terminal", hand_off: bool = False,
         holder: int | None = None, said: str = STOP_REPLY, before: float | None = None) -> bool | str:
    """`wb attach --stop` (#1748): end the turn running in thread ``tid`` now. Its driver and the
    driver's turn (turn.json `pgid`, `child`) get SIGTERM, then SIGKILL past STOP_GRACE; then, as
    recover ends a cut turn, its turns.jsonl row (`stopped`), STOP_REPLY to what it took and left
    unanswered, and their turn end; stood by (``hand_off``: `wb attach`'s, which stood it by), what
    came meanwhile goes to the hosts, the terminal's (#1771: the driver that would have handed it off
    is gone), STOP_HANDED saying so; still wb's (OpenCode's background service), its next turn
    starts (start), STOP_NEXT saying so; either way the reply names them (`handed`: a wait on one
    goes on to the answer that turn gives). A tmux host it was starting is ended too (#1772), what
    its mod took answered as stopped (_end_owed), and one that registered meanwhile leaves the
    thread stood by again (for ``holder``, stop's). ``said``: the reply's first sentence (`wb chat
    interrupt`'s own, chat.INTERRUPTED). ``before`` (an interrupt's time): a turn that took nothing
    yet (a tmux host booting, a driver before its batch) stops what waited for it until then, as
    taken, never run after (the interrupt's ninth review: stopped, then run anyway). Its tasks run
    on. False when no turn ran; "answered" when it had answered as it was stopped, nothing cut."""
    d = thread_dir(tid)
    with store.locked(d / "turn.lock"):
        cur = store.read_json(d / "turn.json", None)
        if not (isinstance(cur, dict) and _live(cur)):  # its turn outliving its driver too (#1801)
            console.detail(SRC, "stop asked: no turn runs", thread=_name(tid))
            return False
        groups = [g for g in (cur.get("pgid"), cur.get("child")) if isinstance(g, int)]
        # a sandboxed turn's OpenCode server (Phase 4), a group of its own: its driver, on the
        # SIGTERM, asks it to interrupt the session first and then ends it (sandbox._end_serve),
        # since a turn the server runs goes on, and pays, without its client (the 2026-12-07
        # probe). Signalled here only once that driver is gone, or past STOP_GRACE
        serve = cur.get("serve") if isinstance(cur.get("serve"), int) else None
        driven = chat._alive(cur.get("pid"), cur.get("start"))
        for g in groups + ([serve] if serve and not driven else []):
            _killpg(g, signal.SIGTERM)
        deadline = time.monotonic() + STOP_GRACE
        while time.monotonic() < deadline and (chat._alive(cur.get("pid"), cur.get("start"))
                                               or any(_group_alive(g) for g in [*groups[1:], *([serve] if serve else [])])):
            time.sleep(0.1)
        groups += [serve] if serve else []
        for g in groups:
            _killpg(g, signal.SIGKILL)
        t = chat.thread_record(tid) or {}
        starting = cur.get("host") == "tmux" and bool(t)
        if starting:
            # its driver was starting the tmux host (tmux_start), outside its own process group:
            # that session goes too, or a Claude Code nothing ends (recover keys on host.json, which
            # only a registration writes) would write the conversation beside the terminal's (#1772)
            if _end_starting(t, float(cur.get("ts") or 0)) and hand_off:
                # its Claude Code registered (after the stand-by, or just before it, so none was
                # written) and is gone: the thread read as wb's again, release left it so (the row
                # has a pid), and the next send ran a -p turn beside the terminal (the #1772 review)
                chat._thread_row("dispatch", tid, {k: t.get(k) for k in chat.THREAD_FIELDS
                                                   if k not in ("follows", *chat.HOST_FIELDS)}
                                 | {"driver": t["driver"], "headless": True})
                _standby(chat.thread_record(tid), holder)
                t = chat.thread_record(tid) or t
        began = float(cur.get("turn_ts") or cur.get("ts") or store.now())
        ids = [i for i in cur.get("ids") or [] if isinstance(i, str)]
        if isinstance(end := cur.get("end"), dict) and t:
            _end(t, end)  # it had answered as it was stopped (#1802): that answer, never a stopped row
        # what came while it ran, held for wb's next turn: stood by for a terminal (the caller's
        # word, as a tmux host that registered meanwhile, and was just ended, is the roster's
        # newest), the hosts'; else OpenCode's service, where wb runs it still: its next turn
        # starts below, as the driver this ended would have (#1771's second review: it sat held,
        # in no host's open.json and no turn's, until some later send started a driver)
        with store.locked(chat.chat_dir() / "claims.lock"):  # (#1919, 2026-12-08): never race chat.withdraw
            later = waiting(tid) if t else []
            # only a turn that took no batch yet (no `turn_ts`: a tmux host booting, a driver before
            # _take, as _recover_turn reads it); a carry-on turn took an empty one, and what came
            # during it is the next turn's (the interrupt's eleventh review)
            batch = [m for m in later if float(m.get("ts") or 0) <= before] \
                if before is not None and not ids and "turn_ts" not in cur else []
            later = [m for m in later if m not in batch]
            handed = later if t and (hand_off or not chat.dispatched(t)) else []
            said = said + (STOP_HANDED if handed else STOP_NEXT if later else "")
            later_ids = [m["id"] for m in later]
            ids = [i for i in ids if i not in later_ids]  # journaled, never taken (#1802): still the next turn's
            # its own end raced this one, judged before _end_owed's own row: that row made the stopped
            # batch read as answered, and it never was (the interrupt's tenth review)
            # only a row naming the batch: a tmux boot's turn.json keeps the driver's spawn `ts`, and a
            # carry-on turn that driver ran before read as this one's own end, the batch acked and never
            # answered (the interrupt's fourteenth review, 2026-12-05)
            took = {m["id"] for m in batch}
            raced = any(took & set(r.get("ids") or []) for r in turns(tid))
            if starting:
                # what the starting pane's mod took (a `now` receipt) before kill ended it: no turn row
                # lists it (the live branch's turn.json has no ids) and no host.json lets recover cut
                # it, so it is ended here, as tmux_stop's (the #1772 second review)
                _end_owed(t, float(cur.get("ts") or 0), "stopped", why, lambda _: said, handed=later_ids)
            for m in batch:  # after _end_owed, which ends what a `now` receipt since the start took
                chat.ack(m["id"], t.get("session") or "wb", "now", tid)
            ids += [m["id"] for m in batch]
            row = not (raced if batch else any(float(r.get("ts") or 0) >= began for r in turns(tid)))
            cut = bool(starting) or row
            if row:
                store.append_jsonl(d / "turns.jsonl", {"ts": began, "ids": ids, "driver": t.get("driver"),
                                                       "outcome": "stopped", "why": why, "end": store.now()})
                msgs = [m for m in (chat.inbound_at(i) for i in ids) if isinstance(m, dict)]
                owed = _owed(tid, msgs, began) if t else []
                if owed:
                    # `handed`: the stop reply answers none of those, so it and this turn's end never
                    # make a wait on one done (chat.wait_state): that is the next turn's answer
                    chat.reply(said, to=owed, auto=True, thread=tid, turn_by=t.get("session"),
                               driver={"tool": t.get("driver")}, handed=later_ids, **_own(t))
                if t and why == "interrupted" and chat.dispatched(t):
                    # an interrupt's: the next turn resumes this session, whose transcript holds the
                    # request unfinished (a SIGTERMed -p run records no "[Request interrupted by
                    # user]"), and it carried it out (the stop note's first review, 2026-12-05): the
                    # hosts' line goes first in that turn's prompt. What the model read only: a batch
                    # this stop took before it ran is no request it knows of. Only while wb runs the
                    # conversation, whose next turn is its own (turn() alone reads the file): stood by
                    # for a terminal, the line waited for a -p turn days later (the stop note's second
                    # review, 2026-12-05)
                    # with no id (a carry-on turn's empty batch) still told: it resumed just the same
                    # (the stop note's third review, 2026-12-05); never for a turn that ran nothing (all
                    # it had was a batch this stop took before it ran, a tmux host booting)
                    told = [i for i in owed if i not in took]
                    acked = [i for i in ids if i not in owed and i not in took]
                    if told or acked or not (took or starting):
                        _note_stopped(tid, told, acked)
                if ids:
                    chat.turn_ended(ids, by=t.get("session"), thread=tid)
            _hand_off(handed)
        (d / "turn.json").unlink(missing_ok=True)
    # Said outside the lock. `why` is the caller's own word for it (an interrupt, a takeover in a
    # terminal), never the user's; what the turn was doing is not said
    console.say(SRC, "turn stopped" if cut else "turn had answered as it was stopped: nothing cut", thread=_name(tid),
                why=why, signalled=len(groups), host="tmux" if starting else None, msgs=len(ids),
                handed=len(handed) or None, next=len(later) if later and not handed else None)
    if later and not handed:
        with contextlib.suppress(OSError, ValueError):
            start(tid)  # outside the lock, which start takes (and which says a start that failed)
    # a turn that had answered as it was stopped (its journaled `end`, or its own row first) was
    # never cut: "answered", still true for `wb attach --stop`, which asks only whether one ran;
    # POST /api/interrupt read it as stopped (the interrupt's thirteenth review, 2026-12-05)
    return True if cut else "answered"


def _held_since(tid: str, ts: float) -> bool:
    """Whether a terminal or a tmux host took thread ``tid`` after ``ts``: a registration (`open`,
    `attach`) or a stand-by row of it since. Its turns ran there, so a stop's line recorded before
    is stale by wb's next turn (the stop note's second review, 2026-12-05)."""
    return any(isinstance(r, dict) and r.get("thread") == tid and r.get("kind") in ("open", "attach", "standby")
               and float(r.get("ts") or 0) > ts for r in store.read_jsonl_tail(chat.chat_dir() / chat.THREADS, THREADS_TAIL))


THREADS_TAIL = 1 << 20  # threads.jsonl's tail _held_since reads: a stop's line waits for the next turn, not for weeks


def _note_stopped(tid: str, told: list[str], acked: list[str]) -> None:
    """Thread ``tid``'s next turn is told its last one was stopped (STOPPED_FILE): ``told``, the
    messages answered INTERRUPTED, ``acked``, those it had replied to (neither: STOPPED_BARE's line);
    added to a line still unsaid."""
    path = thread_dir(tid) / STOPPED_FILE
    had = store.read_json(path, None)
    had = had if isinstance(had, dict) else {}
    told = list(dict.fromkeys([*(had.get("told") or []), *told]))
    store.write_json(path, {"told": told, "ts": store.now(),
                            "acked": [i for i in dict.fromkeys([*(had.get("acked") or []), *acked]) if i not in told]})


def tmux_starting(tid: str) -> bool:
    """Whether thread ``tid``'s driver is starting its tmux host now (turn.json `host: tmux`, the
    driver alive): its Claude Code may register any moment, and then hosts it (#1772)."""
    cur = store.read_json(thread_dir(tid) / "turn.json", None)
    return isinstance(cur, dict) and cur.get("host") == "tmux" and chat._alive(cur.get("pid"), cur.get("start"))


def _end_starting(t: dict, since: float, wait: float = STOP_GRACE) -> bool:
    """End the tmux host thread ``t``'s driver was starting (since ``since``; kill's): its session
    by name, its Claude Code past ``wait`` (host.json's, or the pane's that registered before the
    driver could write it), and host.json. True when its Claude Code had registered (the roster's
    newest row since ``since``) and is gone now."""
    tid, name, h = t["thread"], tmux_name(t), host_record(t["thread"])
    procs = [(h.get("pid"), h.get("start"))] if h.get("host") == "tmux" and h.get("name") == name else []
    if tmux_alive(name):
        p = _tmux("display-message", "-p", "-t", f"={name}:", "#{pane_pid}")
        pane = (p.stdout.strip() if p and p.returncode == 0 else "")
        _tmux("kill-session", "-t", f"={name}")
    else:
        pane = ""
    rec = chat.thread_record(tid) or {}
    reg = (rec["pid"], rec.get("start")) if rec.get("pid") and rec.get("state") == "on" \
        and float(rec.get("ts") or 0) >= since else None
    if reg and (str(reg[0]) == pane or reg in procs):
        procs.append(reg)
    deadline = time.monotonic() + max(0.0, wait)
    while any(chat._alive(*x) for x in procs) and time.monotonic() < deadline:
        time.sleep(0.1)
    for x in procs:
        if chat._alive(*x):
            with contextlib.suppress(OSError):
                os.kill(x[0], signal.SIGKILL)
                # a signal sent, as _killpg says its own: after it, and only one that was
                console.detail(SRC, "a tmux host's Claude Code outlived its session: killed", thread=_name(tid),
                               pid=x[0], sig="SIGKILL")
    if procs:
        (thread_dir(tid) / HOST).unlink(missing_ok=True)
    return bool(reg) and not chat._alive(*reg)


def _group_alive(pgid: int) -> bool:
    try:
        store.killpg(pgid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def pick_here(cwd: str) -> tuple[dict | None, list[dict]]:
    """`wb attach` with no thread (#1748): the conversation of ``cwd``'s project, and the ones it
    chose among. The one wb runs now, else the one wb opened for an agent, else the one there is;
    of two or more at the first step that finds any, none (the caller lists them). Never a
    sandboxed conversation (its roster's `profile`, Phase 4, 2026-12-07): the web chat's alone, and
    its status line would print its title here."""
    repo = chat._repo(cwd) or os.path.realpath(cwd)
    sb = {r["thread"] for r in store.thread_rows() if isinstance(r.get("profile"), str) and r["profile"]}
    here = sorted((t for t in chat.threads(live=False) if t.get("state") != "closed" and t["thread"] not in sb
                   and chat._where(t) == repo and chat.resume_command(t)),
                  key=lambda t: -float(t.get("ts") or t.get("opened") or 0))
    for pick in (lambda t: chat.dispatched(t) or running(t["thread"]) or bool(tmux_hosted(t)),
                 lambda t: bool(t.get("dispatch")),
                 lambda t: True):
        if got := [t for t in here if pick(t)]:
            return (got[0] if len(got) == 1 else None), got
    return None, []


PHASE_WORDS = {"running": "coding", "testing": "testing", "queued": "queued", "review": "for review"}


def tasks_of(tid: str) -> list[dict]:
    """Thread ``tid``'s open tasks, as thread_state lists them: [{name, phase}]."""
    return [{"name": x.name, "phase": x.status.get("phase") or "?"} for x in store.all_tasks()
            if x.spec.get("headless_thread") == tid and x.status.get("phase") not in store.CLOSED]


def status_line(t: dict) -> str:
    """`wb attach`'s first line: `<project> · from <token> · working 14 min (now: Bash wb wait t-ab12)
    · 2 tasks: t-ab12 coding, t-cd34 testing`."""
    from .cli import _ago
    tid = t["thread"]
    name = Path(chat._where(t)).name or tid
    st = chat.thread_state(t)
    how = {"running": "working", "waiting": "waiting for an answer", "interrupted": "cut off by a restart",
           "terminal": "in a terminal", "done": "idle"}[st["state"]]
    if began := turn_began(tid):
        how += f" {_ago(time.time() - began)}" + (f" (now: {step})" if (step := now_step(tid)) else "")
    parts = [name, *([f"from {t['dispatch']}"] if t.get("dispatch") else []), how]
    if ts := st["tasks"]:
        parts.append(f"{len(ts)} task{'s' if len(ts) != 1 else ''}: "
                     + ", ".join(f"{k['name']} {PHASE_WORDS.get(k['phase'], k['phase'])}" for k in ts[:6]))
    return " · ".join(parts)


def resume_argv(t: dict) -> tuple[str, list[str]] | None:
    """Where and how `wb attach` opens thread ``t`` in this terminal: Claude Code's `claude
    --permission-mode default --resume <id>` (never the user's own default mode, which may approve:
    the owner's is `auto`, E2), OpenCode's `opencode -s <id>`; None without a session id."""
    cmd = chat.resume_command(t)
    if not cmd:
        return None
    sid = cmd.rsplit(" ", 1)[1]
    if t["driver"] == "opencode":
        return chat._where(t) or os.getcwd(), [*(schedule._opencode_bin() or ["opencode"]), "-s", sid]
    if t["driver"] == "agy":
        return chat._where(t) or os.getcwd(), [
            shutil.which("agy") or "agy", "--settings", '{"toolPermission":"request-review"}', "-r", sid,
        ]
    return chat._where(t) or os.getcwd(), ["claude", "--permission-mode", "default", "--resume", sid]


def follow(tid: str, seconds: float | None, say=print) -> bool:
    """Show the running turn's steps as they come (now_step) until it ends or ``seconds`` pass
    (None: no limit): True once no turn runs."""
    deadline = None if seconds is None else time.monotonic() + max(0.0, seconds)
    last = ""
    while running(tid):
        if deadline is not None and time.monotonic() >= deadline:
            return False
        if (step := now_step(tid)) and step != last:
            say(f"   {step}")
            last = step
        time.sleep(0.5)
    return True


# Claude Code live in tmux (#1748's PR 5, 2026-12-03). A `claude -p` turn can't be joined while it
# runs: `wb attach` waits for it or stops it. Where tmux is found and the user turned it on (`wb
# server live on`, chat.json `claude_host: "tmux"`; off by default, E19), a Claude conversation wb
# runs is an interactive `claude` in a detached tmux session of wb's own (`tmux -L wb`, never the
# user's server; session `wb-<its first session id>`), so `wb attach` is `tmux attach` to the very
# session, mid-turn. Never required: without tmux, or off, everything runs as before.
# - Safety: `--permission-mode default` always (the owner's own default is `auto`), the -p turn's
#   tool set, never dontAsk, auto or bypass; wb never types into it (no send-keys): what isn't
#   allowed is a dialog in the pane, and the mod's hook makes it the web's card with permit.ASK_WAIT's
#   end (#1710: permit.hook_open, hook_step), refused unanswered, at once with the web's answers off. A folder
#   Claude Code doesn't trust yet (`~/.claude.json`, read only, E17) runs as -p, and so does one
#   whose pane shows the trust dialog anyway (the session killed, host.json `trust: needed`).
# - Delivery is the mod's, never a prompt argument or keys: the session id is in index.json, so the
#   mod starts it in workbench mode and registers it (`wb chat thread`: the roster's `attach`, its
#   pid the host); the driver waits for that (REGISTER_WAIT), then hands what waits to open.json,
#   addressed to the thread (#1704), and exits. No registration (no mod, the web chat off): the
#   session is killed and the batch runs as -p, and the thread stays -p for TMUX_RETRY.
# - One writer: while it runs, the tmux Claude Code is the thread's host (chat.live_host); `wb
#   attach` joins it, never a second `claude --resume` (E15's fork).
TMUX_SOCKET = "wb"        # `tmux -L wb`: wb's own server
TMUX_PREFIX = "wb-"       # a thread's session: wb-<the thread's first session id>
HOST = "host.json"        # chat/headless/<thread>/host.json: {host: tmux, name, pid, start, boot, ts} or {host: print, why, trust?, ts}
REGISTER_WAIT = 45        # seconds a tmux host has to register before the batch runs as -p
TMUX_RETRY = 24 * 3600    # a thread whose tmux host never registered runs as -p this long
TMUX_IDLE = 30 * 60       # an idle tmux host nobody is attached to is ended (recover) after this
LIVE_DEFAULT = False      # chat.json `claude_host` unset: -p (measured, ARCHITECTURE.md E19)
# what the pane shows (Claude Code 2.1.332, E19): its trust dialog, a dialog waiting for the user,
# a turn running; anything else is idle
TRUST_SCREEN = ("Is this a project you created or one you trust", "Yes, I trust this folder",
                "Do you trust the files in this folder")
DIALOG_SCREEN = ("Do you want to proceed?", "Do you want to make this edit", "Do you want to create",
                 "Do you want to allow")
WORKING_SCREEN = ("esc to interrupt",)
LIVE_FIRST = """\
A workbench conversation in {repo} that {who} opened through the web chat's API. It runs \
interactively in a tmux session wb started, and nobody may be at it: anything you aren't allowed \
asks the user on the web app, and is refused if nobody answers within minutes, so keep to wb commands \
and reading files. \
{first} In it, follow the section *Headless: a conversation an agent opened*.
"""


def live_on() -> bool:
    """chat.json `claude_host` (`wb server live on|off`, Settings' *Live Claude conversations*):
    "tmux" runs Claude's headless conversations in tmux where it is found, "print" never; unset,
    LIVE_DEFAULT."""
    conf = store.read_json(chat.config_path(), {})
    host = conf.get("claude_host") if isinstance(conf, dict) else None
    return host == "tmux" if host in ("tmux", "print") else LIVE_DEFAULT


def tmux_bin() -> str:
    return shutil.which("tmux") or ""


def trusted(repo: str) -> bool:
    """Whether Claude Code trusts project ``repo`` (a git root): `~/.claude.json`'s (CLAUDE_CONFIG_DIR's)
    `projects[<repo>].hasTrustDialogAccepted`. Its own entry alone: a git repository under a trusted
    directory still asks (E19; E17's inheritance holds only for a directory inside a trusted repo).
    Read only: only the user answers Claude Code's trust dialog."""
    from .studio import claude_config
    try:
        doc = json.loads(claude_config().read_text())
    except (OSError, ValueError):
        return False
    projects = doc.get("projects") if isinstance(doc, dict) else None
    if not isinstance(projects, dict) or not repo:
        return False
    return any(isinstance(e := projects.get(a), dict) and e.get("hasTrustDialogAccepted") is True
               for a in dict.fromkeys((repo, os.path.realpath(repo))))


def tmux_name(t: dict) -> str:
    """Thread ``t``'s tmux session: wb-<its first session id> (never changes with a /clear)."""
    return TMUX_PREFIX + t["thread"].partition(":")[2]


def _tmux(*args: str, timeout: float = 10) -> subprocess.CompletedProcess | None:
    """`tmux -L wb <args>` (None when it can't run): wb's own server, whatever $TMUX says."""
    exe = tmux_bin()
    if not exe:
        return None
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
    argv = [exe, "-L", TMUX_SOCKET, *args]
    # what tmux is only asked (by recover each RECOVER_S, by the page for each state, by tmux_start
    # four times a second): said when its exit changes, and `no such session` is an answer
    read = args[:1] in (("has-session",), ("capture-pane",), ("display-message",))
    probe = ("tmux", *args) if read else None
    began = _tick()
    try:
        p = subprocess.run(argv, capture_output=True, text=True,
                           timeout=timeout, env=env, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        _child(argv, began, e=e, probe=probe)  # None to the caller, as before: now said
        return None
    _child(argv, began, getattr(p, "returncode", None), probe=probe, answer=read)
    return p


def tmux_alive(name: str) -> bool:
    p = _tmux("has-session", "-t", f"={name}")
    return bool(p) and p.returncode == 0


def pane_text(name: str) -> str:
    """What session ``name``'s pane shows now ("" for none)."""
    p = _tmux("capture-pane", "-p", "-t", f"={name}:")
    return p.stdout if p and p.returncode == 0 else ""


def screen(text: str) -> str:
    """What a Claude Code pane shows: `trust` (its trust dialog), `waiting` (a dialog for the
    user), `running` (a turn), `idle`; "" for nothing."""
    if not text.strip():
        return ""
    for kind, marks in (("trust", TRUST_SCREEN), ("waiting", DIALOG_SCREEN), ("running", WORKING_SCREEN)):
        if any(m in text for m in marks):
            return kind
    return "idle"


def attached(name: str) -> int:
    """How many terminals are attached to session ``name``."""
    p = _tmux("display-message", "-p", "-t", f"={name}:", "#{session_attached}")
    try:
        return int((p.stdout if p and p.returncode == 0 else "0").strip() or 0)
    except ValueError:
        return 0


def host_record(tid: str) -> dict:
    got = store.read_json(thread_dir(tid) / HOST, {})
    return got if isinstance(got, dict) else {}


def tmux_hosted(t: dict | None) -> str:
    """The tmux session hosting Claude thread ``t`` now (host.json's, this boot's, alive), else ""."""
    if not isinstance(t, dict) or t.get("driver") != "claude":
        return ""
    h = host_record(t["thread"])
    if h.get("host") != "tmux" or not isinstance(h.get("name"), str) or h.get("boot") not in (None, store.boot_id()):
        return ""
    return h["name"] if tmux_alive(h["name"]) else ""


def claude_host(t: dict) -> str:
    """Where a Claude turn of thread ``t`` runs: "tmux" when live_on, tmux is found, Claude Code
    trusts its project, and its tmux host didn't fail to register within TMUX_RETRY; else "print".
    Never tmux under `unattended: fail` (#1710's review): an interactive Claude Code has no prompt
    tool (`--permission-prompt-tool` is -p's); the mod's hook ends its asks (permit.hook_step, with
    `interrupt` should a run tighten it to fail mid-conversation), but a turn's failed.json, FAIL_REPLY
    and `unattended: fail` row are the -p driver's (turn)."""
    got, why = _claude_host(t)
    if why is not None and console.verbose():
        # the decision and which of its inputs made it (drive asks once a batch): `turn started
        # host=print` gave no reason, and OpenCode's had its line (its review, 2026-12-06)
        console.detail(SRC, "a Claude turn here runs " + ("live in tmux" if got == "tmux" else "as claude -p"),
                       thread=_name(t.get("thread")), why=why or None)
    return got


def _claude_host(t: dict) -> tuple[str, str | None]:
    """claude_host's answer and the input that made it, in wb's own words ("" for tmux; None for a
    thread that is not Claude's, which is no decision)."""
    if t.get("driver") != "claude":
        return "print", None
    if not live_on():
        return "print", "live is off"
    if not tmux_bin():
        return "print", "no tmux here"
    if not trusted(chat._where(t)):
        return "print", "Claude Code doesn't trust its project yet"
    if permit.thread_mode(t) == "fail":
        return "print", "unattended: fail has its prompt tool only as -p"
    h = host_record(t["thread"])
    failed = h.get("host") == "print" and not h.get("trust") and store.now() - float(h.get("ts") or 0) < TMUX_RETRY
    return ("print", "its tmux host didn't start a moment ago") if failed else ("tmux", "")


def tmux_argv(t: dict, msgs: list[dict], resumed: bool) -> list[str]:
    """`tmux new-session` for thread ``t``: detached, in its project, `WB_HEADLESS` and `PWD` set
    on the session (a running server keeps the first starter's environment), and Claude Code
    interactive with `--permission-mode default` and the -p turn's tools, never a prompt; a new
    conversation gets what this is as an appended system prompt (Claude Code records it once,
    with the conversation's first request)."""
    from .runner import PKG_ROOT
    repo = chat._where(t)
    claude = shutil.which("claude") or "claude"
    first = []
    if not resumed:
        who = ", ".join(dict.fromkeys(f"agent {m['from']}" if m.get("role") == "agent" else "the user"
                                      for m in msgs)) or "the user"
        lead = FIRST_CLAUDE.format(skill=PKG_ROOT / "skill" / "workbench" / "SKILL.md")
        first = ["--append-system-prompt", LIVE_FIRST.format(repo=repo, who=who, first=lead)
                 + ("\n" + NEW_PROJECT if t.get("created") else "")]
    return [tmux_bin() or "tmux", "-L", TMUX_SOCKET, "new-session", "-d", "-s", tmux_name(t), "-x", "200", "-y", "50",
            "-c", repo, "-e", f"{ENV}={t['thread']}", "-e", f"PWD={repo}",
            *(x for k in store.PATH_VARS if os.environ.get(k) for x in ("-e", f"{k}={os.environ[k]}")), "--",
            claude, *(("--resume", t["session"]) if resumed else ("--session-id", t["session"])),
            "--permission-mode", "default", *first, "--tools", schedule.TOOLS, "--allowedTools", *schedule.ALLOWED,
            "--disallowedTools", *schedule.DENIED]


def _ever_taken(tid: str) -> bool:
    """Whether a message of thread ``tid``'s was ever taken by a turn (a `now` receipt naming it):
    its Claude session exists, so a new host resumes it."""
    return any(isinstance(r, dict) and r.get("thread") == tid and r.get("how") == "now"
               for r in store.read_jsonl_tail(chat.chat_dir() / "receipts.jsonl", chat.THREAD_BYTES))


def _tmux_failed(tid: str, why: str, how: str = "", **extra) -> str:
    """Thread ``tid``'s tmux host didn't start: host.json says ``why`` (the batch runs as -p), and
    the log says ``how``, one word of wb's own: `why` may quote tmux."""
    store.write_json(thread_dir(tid) / HOST, {"host": "print", "why": why, **extra, "ts": store.now()})
    console.say(SRC, "tmux host didn't start: the batch runs as claude -p", thread=_name(tid), how=how or None,
                trust=_name(extra.get("trust")))
    return why


def tmux_start(t: dict, msgs: list[dict]) -> str:
    """Start thread ``t``'s Claude Code in tmux and wait for its mod to register it: "" once it
    has (host.json written, the machine kept awake while it runs), else why not (host.json says
    so, and the caller runs the batch as -p). A pane showing the trust dialog, a Claude Code that
    exited, or no registration within REGISTER_WAIT: the session is killed, never answered."""
    from . import cli
    tid, name = t["thread"], tmux_name(t)
    resumed = any(r.get("session") for r in turns(tid)) or _ever_taken(tid)
    began = store.now()
    argv, at = tmux_argv(t, msgs, resumed), _tick()
    try:
        p = cli.detach(argv, env=env(chat._where(t), tid), cwd=chat._where(t),
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        _, err = p.communicate(timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        _child(argv, at, e=e)
        # _said: never str() of a timeout, which is the argv (the appended system prompt, wb's paths)
        return _tmux_failed(tid, f"tmux didn't start: {_said(e)}", "spawn")
    _child(argv, at, getattr(p, "returncode", None))
    if p.returncode:
        # what tmux said, with the credentials out
        return _tmux_failed(tid, f"tmux new-session exited {p.returncode}: "
                                 f"{console.scrub((err or '').strip()[-2000:])[-200:]}", "exit")
    deadline = time.monotonic() + REGISTER_WAIT
    while time.monotonic() < deadline:
        if not tmux_alive(name):
            return _tmux_failed(tid, "its Claude Code exited as it started", "exited")
        if screen(pane_text(name)) == "trust":
            _tmux("kill-session", "-t", f"={name}")
            return _tmux_failed(tid, "Claude Code asks whether this folder is trusted: the user answers that",
                                "trust", trust="needed")
        cur = chat.thread_record(tid) or {}
        if cur.get("pid") and float(cur.get("ts") or 0) >= began and chat._alive(cur["pid"], cur.get("start")):
            store.write_json(thread_dir(tid) / HOST, {"host": "tmux", "name": name, "pid": cur["pid"],
                                                      "start": cur.get("start"), "boot": store.boot_id(),
                                                      "ts": store.now()})
            cli.keep_awake(cur["pid"], f"wb: conversation {tid}")
            console.say(SRC, "tmux host started: Claude Code runs the conversation live", thread=_name(tid),
                        name=_name(name), pid=cur["pid"], session="resumed" if resumed else "new", ms=_ms(at))
            return ""
        time.sleep(0.25)
    _tmux("kill-session", "-t", f"={name}")
    return _tmux_failed(tid, f"its Claude Code didn't register within {REGISTER_WAIT} s (the workbench mod, "
                             "workbench mode, the web chat)", "unregistered")


def tmux_attach_argv(name: str) -> list[str]:
    """What `wb attach` runs to join session ``name``."""
    return [tmux_bin() or "tmux", "-L", TMUX_SOCKET, "attach-session", "-t", f"={name}"]


def _taken_open(tid: str, since: float = 0.0) -> dict[str, float]:
    """The messages of thread ``tid``'s a turn took (a `now` receipt naming it, at ``since`` or
    after) that no ended turn lists, each with when it was taken: what a host that died owed."""
    ended = {i for r in chat._turns() for i in r.get("ids") or [] if isinstance(i, str)}
    last: dict = {}
    for r in store.read_jsonl_tail(chat.chat_dir() / "receipts.jsonl", chat.THREAD_BYTES):
        if isinstance(r, dict) and isinstance(r.get("id"), str):
            last[r["id"]] = r
    return {i: float(r.get("ts") or 0) for i, r in last.items() if r.get("how") == "now"
            and r.get("thread") == tid and float(r.get("ts") or 0) >= since and i not in ended}


def host_owes(tid: str, since: float) -> list[str]:
    """What thread ``tid``'s tmux host (registered at ``since``) has yet to answer: what waits for
    its mod in open.json (handed to it, never taken yet: the driver hands its batch over the moment
    the pane registers, and the mod takes it at its next poll), then what it took (a `now` receipt
    since ``since``) that no ended turn lists. Read in that order, a message taken in between is
    in the second."""
    handed = [i for i, r in chat.open_work()["messages"].items() if isinstance(r, dict) and r.get("thread") == tid]
    return list(dict.fromkeys([*handed, *_taken_open(tid, since)]))


def tmux_stop(t: dict, why: str = "", wait: float = STOP_GRACE, said: str = "") -> bool:
    """End thread ``t``'s tmux host (ours alone: its session, by name, on wb's socket) and wait up
    to ``wait`` s for its Claude Code to exit. ``why`` (`wb attach --stop`): what it took and hadn't
    ended gets a `stopped` row, STOP_REPLY and its turn end, as a -p turn's. ``said``: the reason
    for the operator's log when there is no ``why`` (one word of wb's own). False for none."""
    h = host_record(t["thread"])
    name = h.get("name") if h.get("host") == "tmux" else ""
    if not name or not tmux_alive(name):
        return False
    _tmux("kill-session", "-t", f"={name}")
    deadline = time.monotonic() + max(0.0, wait)
    while chat._alive(h.get("pid"), h.get("start")) and time.monotonic() < deadline:
        time.sleep(0.1)
    if chat._alive(h.get("pid"), h.get("start")):  # its pane's Claude Code (pid and start), past the grace
        with contextlib.suppress(OSError):
            os.kill(h["pid"], signal.SIGKILL)
            console.detail(SRC, "a tmux host's Claude Code outlived its session: killed", thread=_name(t["thread"]),
                           pid=h["pid"], sig="SIGKILL")
    if why:
        _end_owed(t, float(h.get("ts") or 0), "stopped", why, lambda _: STOP_REPLY)
    (thread_dir(t["thread"]) / HOST).unlink(missing_ok=True)
    # `why` is the caller's own word (a takeover in a terminal); ``said`` the log's alone, for an
    # end that owes nothing (recover's idle host: `why` would end what it took as stopped)
    console.say(SRC, "tmux host ended", thread=_name(t["thread"]), name=_name(name), why=why or said or None)
    return True


def _end_owed(t: dict, since: float, outcome: str, why: str, said, handed: list[str] = ()) -> list[str]:
    """A gone tmux host's turn, ended as wb ends a -p one: what it took since ``since`` and never
    ended gets a turns.jsonl row (``outcome``), ``said(began)`` as the reply to what it left
    unanswered (naming ``handed``, what it doesn't answer: kill's), and its end."""
    tid = t["thread"]
    taken = _taken_open(tid, since)
    if not taken:
        return []
    ids, began = list(taken), min(taken.values())
    store.append_jsonl(thread_dir(tid) / "turns.jsonl", {"ts": began, "ids": ids, "driver": "claude", "host": "tmux",
                                                         "outcome": outcome, "why": why, "end": store.now()})
    # `why` is wb's own word here: restart, died, or the stop's (kill's, tmux_stop's)
    console.say(SRC, "a tmux host's turn ended with it", thread=_name(tid), driver="claude", host="tmux",
                outcome=outcome, why=why, msgs=len(ids))
    msgs = [m for m in (chat.inbound_at(i) for i in ids) if isinstance(m, dict)]
    if owed := _owed(tid, msgs, began):
        chat.reply(said(began), to=owed, auto=True, thread=tid, turn_by=t.get("session"), driver={"tool": "claude"},
                   **({"handed": list(handed)} if handed else {}), **_own(t))
    chat.turn_ended(ids, by=t.get("session"), thread=tid)
    return ids


def _recover_tmux(d: Path) -> str:
    """recover()'s for a tmux host (host.json): gone (another boot, its session or Claude Code
    ended) with turns it took and never ended, those are cut as a -p turn's are (`interrupted`, one
    reply, their end); alive, idle, nobody attached and nothing said in TMUX_IDLE, it is ended. The
    thread's id when a host went."""
    h = store.read_json(d / HOST, {})
    tid = _thread_of_dir(d)
    t = chat.thread_record(tid) if tid else None
    if not isinstance(h, dict) or h.get("host") != "tmux" or t is None:
        return ""
    name = h.get("name") or ""
    alive = h.get("boot") in (None, store.boot_id()) and chat._alive(h.get("pid"), h.get("start")) \
        and tmux_alive(name)
    if alive:
        rows = chat.thread_rows(tid, 1)
        last = max(float(h.get("ts") or 0), float(rows[-1].get("ts") or 0) if rows else 0.0)
        if store.now() - last > TMUX_IDLE and not attached(name) and screen(pane_text(name)) == "idle" \
                and not _taken_open(tid, float(h.get("ts") or 0)):
            console.detail(SRC, "tmux host idle, nobody attached: ended", thread=_name(tid), idle_s=TMUX_IDLE)
            tmux_stop(t, said="idle")
        return ""
    other = bool(h.get("boot") and h["boot"] != store.boot_id())
    since = float(h.get("ts") or 0)
    cut = _end_owed(t, since, "interrupted", "restart" if other else "died",
                    lambda began: CUT_REPLY.format(what="restart" if other else "crash", doing="",
                                                   at=time.strftime("%H:%M", time.localtime(began)),
                                                   attach=chat.attach_command(t), next=CARRY_LATER))
    if cut:  # for carry-on's -p turn (resume_after_restart), as a cut -p turn's
        store.write_json(d / "interrupted.json", {"why": "restart" if other else "died", "ts": store.now(), "ids": cut,
                                                  "doing": "", "tasks": [], "messages": [
                                                      m for m in map(chat.inbound_at, cut) if isinstance(m, dict)]})
    (d / HOST).unlink(missing_ok=True)
    console.say(SRC, "tmux host gone", thread=_name(tid), why="restart" if other else "died", cut=len(cut))
    return tid if cut else ""


def drive(tid: str) -> int:
    """The detached driver (`python -m workbench.headless <thread>`): turns until nothing waits;
    a Claude batch where tmux hosts it (claude_host) starts that host and hands the batch to it."""
    d = thread_dir(tid)
    me = os.getpid()
    carried = False
    while True:
        with store.locked(d / "turn.lock"):
            cur = store.read_json(d / "turn.json", None) or {}
            if cur.get("pid") != me:  # another's to run (the spawner writes it before this lock is free)
                console.detail(SRC, "driver done: turn.json names another, or none", thread=_name(tid))
                return 0
            t = chat.thread_record(tid)
            with store.locked(chat.chat_dir() / "claims.lock"):  # (#1919, 2026-12-08): serialize with chat.withdraw
                msgs = waiting(tid)
                if msgs and not chat.dispatched(t):
                    # taken over in a terminal since (#1711: `wb chat thread attach`, `claude --resume`):
                    # what waits goes to the hosts, as any message to a conversation that listens
                    _hand_off(msgs)
                    msgs = []
                # a turn a restart cut, carried on with nothing new to say (resume_after_restart), once
                carry = not msgs and not carried and carry_on() and chat.dispatched(t) \
                    and (words_dir(t) / CUT_FILE).exists()
                if not msgs and not carry:
                    (d / "turn.json").unlink(missing_ok=True)
                    console.detail(SRC, "driver done: nothing waits", thread=_name(tid))
                    return 0
                carried = carried or carry
                live = bool(msgs) and claude_host(t) == "tmux"
                if live:  # no ack: the host's mod takes them; no fork line at its registration (cli._fork_line)
                    store.write_json(d / "turn.json", _fresh(cur, host="tmux"))
                else:
                    _take(d, cur, t, msgs)
        if console.verbose():  # the batch, as a count and wb's own ids (outside the lock): never a message
            console.detail(SRC, "batch for a tmux host" if live else "batch taken" if msgs else
                           "carry-on: the cut turn again", thread=_name(tid), msgs=len(msgs),
                           ids=",".join(_name(m.get("id")) or "?" for m in msgs[:20]) or None)
        if live:
            why = tmux_start(t, msgs)  # outside the lock: turn.json names this driver, so no other starts
            with store.locked(d / "turn.lock"):
                with store.locked(chat.chat_dir() / "claims.lock"):  # (#1919, 2026-12-08): serialize with chat.withdraw
                    if not why:
                        # its conversation shows the cut turn itself; what waits is its mod's to deliver
                        (d / "interrupted.json").unlink(missing_ok=True)
                        _hand_off(waiting(tid))
                        (d / "turn.json").unlink(missing_ok=True)
                        return 0
                    t, msgs = chat.thread_record(tid), waiting(tid)  # this batch runs as -p after all
                    if msgs and not chat.dispatched(t):  # stood by meanwhile (#1772: wb attach): the terminal's
                        _hand_off(msgs)
                        msgs = []
                    _take(d, cur, t, msgs)
            if not msgs:
                continue
        turn(t, msgs)


def _take(d: Path, cur: dict, t: dict, msgs: list[dict]) -> None:
    """The driver takes batch ``msgs`` (under turn.lock): what this turn takes into turn.json
    first, for recover to answer should a restart cut it (#1748), then each message's ack (a `now`
    receipt, out of what waits). The ack came first: a driver killed between the two left a
    message no queue held and no turn ran (#1802, 2026-12-04); one journaled and never acked still
    waits, and recover leaves it for the next turn."""
    store.write_json(d / "turn.json", _fresh(cur, ids=[m["id"] for m in msgs], turn_ts=store.now()))
    for m in msgs:
        chat.ack(m["id"], t["session"], "now", t["thread"])


# Reboot and power loss (#1748, 2026-12-03). A restart kills a turn mid-way without a word: its
# turn.json stayed, naming a pid of another boot (or a dead one), so the thread read as running for
# good (no turn started again) and the agent waiting on /api/wait never got its `done`. recover()
# ends such a turn as wb ends any: a turns.jsonl row `interrupted`, a reply to what it had taken,
# the turn's end; nothing re-runs by itself, unless chat.json `resume_after_restart` (Settings'
# "Carry on after a restart") starts the next turn, which quotes the cut one (interrupted.json).
RECOVER_S = 60  # the chat server looks this often (chat.serve's thread)
CUT_REPLY = ("Workbench: a {what} cut off the turn that began at {at}{doing}. {next} "
             "At the computer, {attach} continues it.")
CUT_REPLY_SANDBOX = "Workbench: a {what} cut off the turn that began at {at}{doing}. {next}"
CARRY_ON = "A new turn carries on now with what it was asked."
CARRY_LATER = "Send anything to carry on."


def _doing(tid: str) -> tuple[str, list[str]]:
    """What a cut turn of thread ``tid`` was doing: its open tasks (task.json `headless_thread`),
    as a phrase and their names."""
    names = [x.name for x in store.all_tasks() if x.spec.get("headless_thread") == tid
             and x.status.get("phase") not in store.CLOSED and not store.parked(x.status)]
    return (f" while {len(names)} task(s) ran: {', '.join(names[:6])}" if names else ""), names


def recover(only: str | None = None, _start: bool = True) -> list[str]:
    """End every headless turn a restart or a crash cut (turn.json naming a process of another boot,
    or one gone), or only thread ``only``'s: its row `interrupted` (`why` restart or died), a reply
    to the messages it had taken and didn't answer, their turn end, interrupted.json for the next
    turn's prompt; then, with chat.json `resume_after_restart` on, that next turn. A turn that
    ended is never cut (_recover_turn: it is settled from what it left, never run again), and what
    waits with no driver gets one (including a dispatched thread without turn.json whose message
    arrived while temporarily non-dispatched). A tmux host (host.json) gone with turns it took and
    never ended the same (_recover_tmux), one idle past TMUX_IDLE ended. The cut threads' ids."""
    root = chat.chat_dir() / DIR
    dirs = [thread_dir(only)] if only else (sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else [])
    ended, again, settled = [], [], []
    for d in dirs:
        if (d / HOST).exists():  # a tmux host (#1748's PR 5): gone with turns it owed, or idle
            with store.locked(d / "turn.lock"):
                if got := _recover_tmux(d):
                    ended.append(got)
        if not (d / "turn.json").exists():
            continue
        with store.locked(d / "turn.lock"):
            cur = store.read_json(d / "turn.json", None)
            if not isinstance(cur, dict):
                continue
            how = _recover_turn(d, cur)
            if how:
                settled.append((d.name, how, cur.get("host")))
            if how == "cut":
                ended.append(_thread_of_dir(d))
            if how and cur.get("host") != "tmux" and (tid := _thread_of_dir(d)) \
                    and chat.dispatched(chat.thread_record(tid)) and waiting(tid):
                # what came for its next batch, or what it never took (#1802): no driver is left to
                # run it, and it read `running` with none until some later send started one
                again.append(tid)
    if _start:
        candidates = [r for r in (chat.thread_record(only),) if r] if only else chat.threads(live=False)
        for t in candidates:
            tid = t["thread"]
            if tid not in again and chat.dispatched(t) \
                    and not (thread_dir(tid) / "turn.json").exists() and not running(tid) and waiting(tid):
                # arrived while temporarily non-dispatched (attach stand-by or a terminal that
                # exited before claiming it, #1947): dispatched again, no driver and no turn.json
                again.append(tid)
    if console.verbose():  # outside the locks; a pass that found nothing (every RECOVER_S) is no line
        for name, how, host in settled:  # each dead driver's turn.json and its verdict: cut, or ended
            console.detail(SRC, "recover: a dead driver's turn.json settled", dir=_name(name), verdict=how,
                           host=_name(host))
        if ended or again:
            console.detail(SRC, "recover pass", looked=len(dirs), cut=len(ended), waiting=len(again))
    if _start:
        for tid in dict.fromkeys([*(ended if carry_on() else []), *again]):
            try:
                redispatch(tid)
                start(tid)
            except (OSError, ValueError):
                pass  # start said it (a driver that didn't start, a thread wb no longer runs)
    return ended


def _recover_turn(d: Path, cur: dict) -> str:
    """recover's for one turn.json ``cur`` (under its turn.lock): "" while its turn runs (its
    driver, its turn's own process, or OpenCode's service: turn.json stays), else "cut" for a turn
    cut (its row `interrupted`, CUT_REPLY), "ended" for one settled or never begun; turn.json is
    removed either way. A turn that ran is never cut (#1802): its journaled end (`end`, _close's)
    is replayed; a turn with its row already written is ended once; one whose `claude -p` or
    `opencode run` finished (EVENTS) or whose service turn did is closed from that answer, never run
    or paid again; messages it journaled and never took (no `now` receipt) are left waiting."""
    boot = store.boot_id()
    other = bool(boot and cur.get("boot") and cur["boot"] != boot)
    began = float(cur.get("turn_ts") or cur.get("ts") or store.now())
    if not other and _live(cur):
        if not chat._alive(cur.get("pid"), cur.get("start")) and store.now() - began > TURN_HOURS * 3600:
            # its driver would have, at TURN_HOURS: settled next pass. `killed` only for a signal
            # that was sent, and once: a group wb may not signal stays live, and this pass comes
            # again every RECOVER_S (its review, 2026-12-06: `killed` each minute, of a kill that failed)
            # a sandboxed turn's server too (`serve`, Phase 4): the turn runs in it; a turn with
            # none asks no group (CI, 2026-12-07: `_killpg(None)` beside every other turn's own)
            sent = [_killpg(g, signal.SIGKILL) for g in (cur.get("serve"), cur.get("child")) if isinstance(g, int)]
            if any(sent) and _news(("outlived", d.name), cur.get("child")):
                console.say(SRC, "a turn outlived its driver past its hours: killed", thread=_name(_thread_of_dir(d)),
                            hours=TURN_HOURS)
        return ""
    tid = _thread_of_dir(d)
    t = chat.thread_record(tid) if tid else None
    gone = lambda how: ((d / "turn.json").unlink(missing_ok=True), how)[1]  # noqa: E731
    if t is None:
        return gone("ended")
    if (end := _journaled(t, cur.get("end"))) is not None:
        _end(t, end)  # it answered (or said why not): what's left of its end, once
        if end is not cur.get("end"):
            (words_dir(t) / END_FILE).unlink(missing_ok=True)
        console.say(SRC, "a dead driver's turn had ended: its answer sent, nothing run again", thread=_name(tid))
        return gone("ended")
    if "turn_ts" not in cur and cur.get("host") != "tmux":
        return gone("ended")  # no batch taken: no turn began (one starting a tmux host is cut, as before)
    ids = [i for i in cur.get("ids") or [] if isinstance(i, str)]
    if ids:
        held = {m["id"] for m in waiting(tid)}
        if not (ids := [i for i in ids if i not in held and chat._receipt_how(i) not in ("withdrawn", "expired")]):
            return gone("ended")  # journaled, then killed before its ack: they wait for the next turn
    if row := _row_since(d, began, ids):  # its row was written (kill's): ended once, never cut again
        if (ids := [i for i in ids if not any(i in (r.get("ids") or []) for r in chat._turns())]):
            chat.turn_ended(ids, by=t["session"], thread=tid)
        return gone("ended" if row.get("outcome") != "interrupted" else "cut")
    msgs = [m for m in (chat.inbound_at(i) for i in ids) if isinstance(m, dict)]
    drv = cur.get("driver") or t["driver"]
    # a turn on OpenCode's service (#1748) is the service's: its messages say how it ended
    if cur.get("host") == "service":
        settled = _service_settle(t, cur)
        if settled is None:
            if store.now() - began <= TURN_HOURS * 3600:
                return ""  # the service still runs it (only wb's driver went), or is down: asked again next pass
            with contextlib.suppress(ServiceError, ValueError, OSError):
                _svc("session.interrupt", sessionID=t["session"])  # its driver would have, at TURN_HOURS
            console.say(SRC, "a service turn outlived its driver past its hours: interrupted", thread=_name(tid),
                        hours=TURN_HOURS)
            settled = {"why": f"stopped after {TURN_HOURS} h"}
        if settled.get("outcome") == "ran":
            _close(t, {"ts": began, "ids": ids, "driver": t["driver"], "host": "service", **settled}, msgs, began)
            return gone("ended")
    else:
        settled = _from_events(d, t, cur)
        if settled.get("finished"):
            settled.pop("finished")
            if drv == "agy":
                t = _agy_capture_session(t, settled.get("session"))
            _close(t, {"ts": began, "ids": ids, "driver": drv, "outcome": "error", **settled}, msgs, began)
            return gone("ended")
    phrase, names = _doing(tid)
    why = "restart" if other else "died"
    # what its steps cost the provider, as far as wb can tell (#1801: a cut service turn's row had none)
    spent = {k: settled[k] for k in ("usd", "opencode", "session") if k in settled}
    store.append_jsonl(d / "turns.jsonl", {"ts": began, "ids": ids, "driver": drv, **spent,
                                           "outcome": "interrupted", "why": why,
                                           **({"doing": names} if names else {}), "end": store.now()})
    # `why` is wb's own word (restart, died); the tasks as a count, the messages never
    console.say(SRC, "turn cut", thread=_name(tid), driver=_name(drv), host=_name(cur.get("host")),
                outcome="interrupted", why=why, msgs=len(ids), tasks=len(names), usd=spent.get("usd"))
    # the quoted messages are the conversation's words: a sandboxed one's in its backing task
    store.write_json(words_dir(t) / CUT_FILE, {"why": why, "ts": store.now(), "ids": ids,
                                               "doing": phrase.removeprefix(" while "), "tasks": names,
                                               "messages": msgs})
    if owed := _owed(tid, msgs, began):
        at = time.strftime("%H:%M", time.localtime(began))
        lost = f"{QUESTION_LOST} " if cur.get("asking") else ""  # E6: a restart drops the service's asks
        # a sandboxed conversation has no way in at the computer (Phase 4): never `attach` there
        cut_reply = CUT_REPLY_SANDBOX if chat.sandboxed(t) else CUT_REPLY
        chat.reply(cut_reply.format(what="restart" if other else "crash", at=at, doing=phrase,
                                    attach=chat.attach_command(t),
                                    next=lost + (CARRY_ON if carry_on() else CARRY_LATER)),
                   to=owed, auto=True, thread=tid, turn_by=t["session"], driver={"tool": t["driver"]}, **_own(t))
    if ids:
        chat.turn_ended(ids, by=t["session"], thread=tid)
    return gone("cut")


def _from_events(d: Path, t: dict, cur: dict) -> dict:
    """What a dead driver's `claude -p` or `opencode run` (turn.json `child`: EVENTS is this
    turn's) left in EVENTS: its row fields and text with `finished` once it ran to its end (Claude
    Code's `result`; OpenCode's last step finished `stop`, or an error), else what its steps cost.
    {} for a turn that never started one."""
    if not isinstance(cur.get("child"), int):
        return {}
    # a sandboxed turn's events are its backing task's (Phase 4: sandbox.events_path)
    events = (store.sandbox_dir() / store.sandbox_name(t["thread"]) / EVENTS) if chat.sandboxed(t) else d / EVENTS
    try:
        out = events.read_text(errors="replace")
    except OSError:
        return {}
    # A sandboxed thread's roster row always names "opencode", while a claude-code role runs
    # `claude -p` and records "claude" in turn.json (#1918, 2026-12-08).
    drv = cur.get("driver") or t["driver"]
    if drv == "opencode":
        got = _opencode_outcome(0, out, "")
        done, last = False, None
        for line in out.splitlines():
            with contextlib.suppress(ValueError):
                ev = json.loads(line)
                if isinstance(ev, dict) and ev.get("type") in ("step_finish", "error"):
                    last = ev
        if last:
            done = last.get("type") == "error" or (last.get("part") or {}).get("reason") == "stop"
        if done and chat.sandboxed(t) and got.get("outcome") != "ran":
            # a sandboxed turn's client is outside the lane and its server in it: the driver's death
            # closed the server's stdin, so the client printed its own error (2.4.1: ECONNRESET)
            # before it exited, and that turn was read as one that failed on its host, not a cut
            # (the turn review, 2026-12-07): only a turn that ran to its end is finished here
            done = False
        if done and got.get("outcome") == "ran":
            got["session"] = t["session"]
    elif drv == "agy":
        got = _agy_outcome(0, out, "")
        done = "agy" in got
    else:
        if chat.sandboxed(t):
            from . import claude_code
            got = claude_code.outcome(0, out, "")
            if got.get("outcome") == "ran":
                got["session"] = t["session"]
        else:
            got = _claude_outcome(0, out, "")
        done = "claude" in got  # its `result` came
    return {**got, "finished": True} if done else {k: v for k, v in got.items() if k in ("usd", "opencode")}


def _thread_of_dir(d: Path) -> str:
    """The thread whose directory ``d`` is (its name with the first '-' a ':')."""
    driver, _, rest = d.name.partition("-")
    return f"{driver}:{rest}" if driver in DRIVERS and rest else ""


def carry_on() -> bool:
    """chat.json `resume_after_restart` (#1748, Settings' "Carry on after a restart", off by
    default): a turn a restart cut is carried on at once, else at the next message."""
    conf = store.read_json(chat.config_path(), {})
    return isinstance(conf, dict) and conf.get("resume_after_restart") is True


def recover_loop() -> None:
    """The chat server's: recover() at its start, then every RECOVER_S."""
    while True:
        try:
            recover()
            _news(("recover",), "")
        except Exception as e:  # noqa: BLE001 a bad file never stops the server
            print(f"headless recover: {e}", file=sys.stderr)
            said = console.err(e)
            if _news(("recover",), said):  # every RECOVER_S while it lasts: one line a failure, not one a pass
                console.say(SRC, "recover failed", err=said)
        time.sleep(RECOVER_S)


def doctor_lines() -> list[tuple[bool, str]]:
    """wb doctor's, only while a token may dispatch: each such token's driver runs here, and
    Claude Code's `claude --help` names the flags a turn passes."""
    out = []
    for name, rec in sorted(chat.agent_tokens().items()):
        if rec.get("dispatch") is not True:
            continue
        driver = rec.get("driver") if rec.get("driver") in DRIVERS else "claude"
        why = unavailable(driver)
        if not why and driver == "claude":
            at = _tick()
            try:
                p = subprocess.run(["claude", "--help"], capture_output=True, text=True, timeout=30)
                said = p.stdout
                _child(["claude", "--help"], at, getattr(p, "returncode", None), answer=True)
            except (OSError, subprocess.SubprocessError) as e:
                _child(["claude", "--help"], at, e=e)
                said = ""
            # with the web's answers on, an ask waits on the page through wb's prompt tool (#1710)
            need = ("--session-id", "--resume", "--permission-mode", "dontAsk",
                    *(("--permission-prompt-tool", "--mcp-config") if chat.answers_on() else ()))
            if gone := [f for f in need if f not in said]:
                why = f"claude --help doesn't name {', '.join(gone)}"
        where = ""
        if not why and driver == "opencode":  # the service answers (#1748), never started from here
            where = (", live on OpenCode's background service" if schedule.plugin_loaded() and service_url()
                     else ", --standalone until OpenCode's background service runs (opencode service start)")
        out.append((not why, f"headless conversations for {name} ({driver}{where})" + (f": {why}" if why else "")))
    return out


def tmux_line() -> tuple[bool | None, str] | None:
    """wb doctor's on tmux (#1748's PR 5), only while a token dispatches to Claude Code or `wb server
    live` is on; never BAD, as tmux is never required: `ok` found and on, else a `--` note."""
    claude = any(r.get("dispatch") is True and (r.get("driver") or "claude") == "claude"
                 for r in chat.agent_tokens().values())
    if not (claude or live_on()):
        return None
    exe = tmux_bin()
    ver = ""
    if exe:
        at = _tick()
        try:
            p = subprocess.run([exe, "-V"], capture_output=True, text=True, timeout=10)
            ver = p.stdout.strip()
            _child([exe, "-V"], at, getattr(p, "returncode", None), answer=True)
        except (OSError, subprocess.SubprocessError) as e:
            _child([exe, "-V"], at, e=e)
            ver = "tmux"
    if live_on():
        return (True, f"{ver or 'tmux'}: Claude's headless conversations run live (wb attach joins them)") if exe \
            else (None, "tmux isn't on this PATH: Claude's headless conversations run as claude -p (wb attach "
                        "joins them between turns)")
    return (None, f"{ver} found: wb server live on runs Claude's headless conversations where wb attach joins them "
                  "mid-turn") if exe else None


def _main(tid: str) -> int:
    def end(signum, _frame):  # `wb attach --stop`: _run's except kills the turn's group on the way out
        raise SystemExit(128 + signum)  # and nothing else here: the log's line is _main's, never a handler's
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, end)
    # The driver's own end, in the operator's log (start said its beginning; its stdout and stderr
    # are turn.log, where only a traceback goes). One killed outright says nothing: start's reaper
    # and recover do
    began = _tick()
    try:
        code = drive(tid)
    except SystemExit as e:
        console.say(SRC, "driver stopped", thread=_name(tid), exit=e.code if isinstance(e.code, int) else 1,
                    s=round(_tick() - began, 1))
        raise
    except BaseException as e:
        console.say(SRC, "driver crashed", thread=_name(tid), err=console.err(e), s=round(_tick() - began, 1))
        raise
    console.say(SRC, "driver exited", thread=_name(tid), exit=code, s=round(_tick() - began, 1))
    return code


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1]))
