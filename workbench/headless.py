"""Headless threads (#1710, 2026-12-03): work an outside agent sends, with no session open, runs in
a resumable orchestrator conversation of its own.

Before it, with no driver listening the shipped agent clients refused, and a raw send waited
MESSAGE_EXPIRE (6 h) for a session that might never open; the only headless driver was `wb
schedule`'s. Now a token the user lets dispatch (`wb chat token add <name> --dispatch`, never an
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
- **OpenCode:** `opencode run --standalone --agent workbench --session <ses_ id> -m <model>`, the
  schedule's deny-first rules, never `--auto`: an ask is rejected, never approved. Off when the
  orchestrator model is local (routes.json's driver pin, else the Workbench agent's model, else
  OpenCode's `model`): no second orchestrator on the GPU, so a GPU-only user never starts one.
- An agent's request is never the user's yes: the turn runs under CLAUDECODE or its OpenCode
  session, so every consent gate fails closed, and `WB_HEADLESS` refuses `wb accept --merge`.
- **Spend:** each turn's row in `turns.jsonl` (the driver's own figure: Claude's `total_cost_usd`,
  OpenCode's priced steps) is the thread's spend, shown per thread, outside `day_usd`.
- The turn's final text is the reply to the messages it took that it didn't answer itself
  (`auto`), then a turn end, so an agent waiting (GET /api/wait) gets its answer and `done`.
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from . import chat, schedule, store

DIR = "headless"         # chat/headless/<thread, ':' as '-'>/: turn.json, turn.lock, turns.jsonl, turn.log
DRIVERS = ("claude", "opencode")
TURN_HOURS = schedule.FIRE_HOURS  # one turn's driver is stopped past this
IDLE_HOURS = 24          # a headless thread no turn ran in this long takes no project's send: a new one opens
ENV = "WB_HEADLESS"      # a headless turn's thread: `wb accept --merge` refuses under it
TITLE = "from {name}"    # its roster title (the plan: "labelled from <agent>")
FIRST = """\
A headless workbench conversation in {repo}: {source}, and nobody is at a terminal ({how}). {first} \
In it, follow the section *Headless: a conversation an agent opened*. You may run wb commands and \
read files, nothing else; what isn't allowed is refused, not asked.

"""
SOURCE = "{who} wrote the message(s) below through the web chat's API"
# a conversation the user started from the web app's New chat (#1713): `by` the user
SOURCE_WEB = "the user started it from the web app (New chat) and wrote the message(s) below"
HOW = {"claude": "Claude Code runs headless: claude -p", "opencode": "OpenCode runs headless: opencode run"}
FIRST_CLAUDE = "First read the /workbench skill, {skill}, and its reference/driving.md."
B62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"


def thread_dir(tid: str) -> Path:
    return chat.chat_dir() / DIR / tid.replace(":", "-")


def pick_driver(given: str | None) -> str:
    """`wb chat token add --dispatch`'s driver: --driver, else the one on this PATH (Claude Code
    when both are), as a schedule's (schedule.pick_driver)."""
    return given or next((d for d in DRIVERS if shutil.which(d)), "opencode")


def opencode_model() -> str:
    """The model an OpenCode headless turn runs on: routes.json's driver pin, else the Workbench
    agent's own `model` in the user's OpenCode config, else its `model`; "" for none."""
    from . import models, routes
    try:
        pin = routes.read().get("driver") or ""
    except routes.RoutesError:
        pin = ""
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
    return bool(shutil.which("claude")) if driver == "claude" else \
        bool(schedule._opencode_bin()) if driver == "opencode" else False


def unavailable(driver: str) -> str:
    """Why a headless turn can't run on ``driver`` here, else "": its binary isn't found, or
    OpenCode's orchestrator model is unnamed or local (no second orchestrator on the GPU)."""
    from . import models
    if driver == "claude":
        return "" if shutil.which("claude") else "claude (Claude Code) isn't on this PATH"
    if driver != "opencode":
        return f"no driver {driver!r}"
    if not schedule._opencode_bin():
        return "opencode isn't on this PATH"
    m = opencode_model()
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


def open_thread(repo: str, name: str, rec: dict, title: str | None = None) -> dict | None:
    """A new headless conversation in ``repo`` for token ``name`` (its chat-agents.json entry
    ``rec``: `dispatch`, `driver`), or for the user (``name`` "user", reserved: no token's; the web
    app's New chat, #1713, ``title`` its first words), as chat.threads folds it; None when its
    driver can't run here (unavailable)."""
    driver = rec.get("driver") if rec.get("driver") in DRIVERS else "claude"
    if unavailable(driver):
        return None
    session = str(uuid.uuid4()) if driver == "claude" else _opencode_id()
    tid = f"{driver}:{session}"
    chat._thread_row("open", tid, {"driver": driver, "session": session, "machine": store.machine(), "cwd": repo,
                                   "repo": chat._repo(repo) or repo, "title": title or TITLE.format(name=name),
                                   "headless": True, "by": name})
    return chat.thread_record(tid)


def running(tid: str) -> bool:
    """Whether a turn of thread ``tid``'s runs now (turn.json's pid and start)."""
    cur = store.read_json(thread_dir(tid) / "turn.json", None)
    return isinstance(cur, dict) and chat._alive(cur.get("pid"), cur.get("start"))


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
    day cap."""
    return round(sum(r["usd"] for r in turns(tid) if isinstance(r.get("usd"), (int, float))
                     and not isinstance(r.get("usd"), bool)), 4)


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
    t = chat.thread_record(tid)
    d = thread_dir(tid)
    if not chat.dispatched(t):
        if t and t.get("headless") and not t.get("pid") and d.is_dir():
            # taken over (#1711) between a send's hold and this start: what waits is the hosts'
            with store.locked(d / "turn.lock"):
                if not running(tid):
                    _hand_off(waiting(tid))
        raise ValueError(f"{tid} is no headless conversation wb runs")
    d.mkdir(parents=True, exist_ok=True)
    with store.locked(d / "turn.lock"):
        if running(tid):
            return "running"
        with open(d / "turn.log", "a") as log:
            proc = cli.detach([sys.executable, "-X", "utf8", "-m", "workbench.headless", tid], cwd=PKG_ROOT,
                              env=env(chat._where(t), tid), stdout=log, stderr=log)
        store.write_json(d / "turn.json", {"pid": proc.pid, "start": chat._started(proc.pid), "ts": store.now()})
    # reaped as it exits: a zombie keeps its pid and start, and read as a turn running for good
    threading.Thread(target=proc.wait, daemon=True).start()
    return "started"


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


def prompt(t: dict, msgs: list[dict], first: bool) -> str:
    """A turn's prompt: its messages, and on the first turn what this conversation is."""
    from .runner import PKG_ROOT
    body = "\n\n".join(prompt_of(m) for m in msgs)
    if not first:
        return body
    who = ", ".join(dict.fromkeys(f"agent {m['from']}" if m.get("role") == "agent" else "the user" for m in msgs))
    lead = (schedule._opencode_first() if t["driver"] == "opencode"
            else FIRST_CLAUDE.format(skill=PKG_ROOT / "skill" / "workbench" / "SKILL.md"))
    source = SOURCE_WEB if t.get("by") == "user" else SOURCE.format(who=who)
    return FIRST.format(repo=chat._where(t), source=source, how=HOW[t["driver"]], first=lead) + body


def _argv(t: dict, text: str, resumed: bool, model: str) -> tuple[list[str], dict]:
    """The turn's command and what its environment adds."""
    session = t["session"]
    if t["driver"] == "claude":
        return [shutil.which("claude") or "claude", "-p", "--output-format", "json", "--max-turns", str(schedule.TURNS),
                "--permission-mode", "dontAsk", "--tools", schedule.TOOLS, "--allowedTools", *schedule.ALLOWED,
                "--disallowedTools", *schedule.DENIED,
                *(("--resume", session) if resumed else ("--session-id", session)), "--", text], {}
    wb = schedule._fire_wb(os.environ)
    return [*(schedule._opencode_bin() or ["opencode"]), "run", "--standalone", "--agent", schedule.FIRE_AGENT,
            "--session", session, "-m", model, "--format", "json",
            *(() if resumed else ("--title", t.get("title") or "")), "--", text], \
        schedule.opencode_fire_env(chat._where(t), schedule.TURNS, wb)


def _claude_outcome(code: int, out: str, err: str) -> dict:
    """A Claude Code turn's row fields and its final text (`text`), from claude -p's JSON result."""
    from . import bench
    try:
        result, calls = bench._self_result(json.loads(out))
    except ValueError:
        return {"why": f"claude -p exited {code} without a JSON result: {(err or out).strip()[:200]}"}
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
        row["why"] = str(result.get("subtype") or f"exit {code}")
    if isinstance(result.get("result"), str):
        row["text"] = result["result"]
    return row


def _opencode_outcome(code: int, out: str, err: str) -> dict:
    """An OpenCode turn's row fields (schedule.opencode_outcome's) and its final text: the text
    after its last tool call."""
    from . import events
    row = schedule.opencode_outcome(code, out, err)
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
    return row


def _owed(tid: str, msgs: list[dict], since: float) -> list[str]:
    """Which of ``msgs`` no row of the driver's in thread ``tid`` since ``since`` answered: by
    `re`, or (the user's) one to the user that answers none in particular."""
    rows = [r for r in chat.thread_rows(tid, 1000) if r.get("from") == "claude" and not r.get("mirror")
            and r.get("ts", 0) >= since]  # a turn's mirrored answer (#1706) answers nothing
    out = []
    for m in msgs:
        user = m.get("from") == "user"
        if not any(m["id"] in (r.get("re") or []) or (user and not r.get("re") and "user" in (r.get("to") or ["user"]))
                   for r in rows):
            out.append(m["id"])
    return out


def turn(t: dict, msgs: list[dict]) -> dict:
    """One turn of thread ``t`` with messages ``msgs`` (already acknowledged): run, its row in the
    ledger, its answer to what it left unanswered, and its end."""
    tid, driver, session = t["thread"], t["driver"], t["session"]
    ids = [m["id"] for m in msgs]
    began = store.now()
    row: dict = {"ts": began, "ids": ids, "driver": driver, "outcome": "error"}
    resumed = any(r.get("session") == session for r in turns(tid))
    model = opencode_model() if driver == "opencode" else ""
    if why := unavailable(driver):
        row["why"] = why
    else:
        argv, add = _argv(t, prompt(t, msgs, not resumed), resumed, model)
        if model:
            row["model"] = model
        from . import media
        try:
            p = media.run_group(argv, TURN_HOURS * 3600, cwd=chat._where(t), env={**env(chat._where(t), tid), **add},
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            row["exit"] = p.returncode
            row.update((_opencode_outcome if driver == "opencode" else _claude_outcome)(
                p.returncode, p.stdout or "", p.stderr or ""))
        except subprocess.TimeoutExpired:
            row["why"] = f"stopped after {TURN_HOURS} h"
        except OSError as e:
            row["why"] = f"{argv[0]}: {e.strerror or e}"
    if driver == "opencode" and row.get("outcome") == "ran":
        row["session"] = session  # its id is wb's (--session): it exists now
    text = row.pop("text", "")
    store.append_jsonl(thread_dir(tid) / "turns.jsonl", {**row, "end": store.now()})
    said = text.strip() if row["outcome"] == "ran" else \
        f"(wb) This headless conversation's turn didn't run: {row.get('why') or 'no answer'}."
    if said and (owed := _owed(tid, msgs, began)):
        chat.reply(chat.turn_answer(said), to=owed, auto=True, thread=tid, turn_by=session,
                   driver={"tool": driver})
    chat.turn_ended(ids, by=session, thread=tid)
    return row


def _hand_off(msgs: list[dict]) -> None:
    """Messages held for a headless thread a terminal takes over (#1711): into open.json, for the
    hosts, as any message to a conversation that listens."""
    if msgs:
        chat._open_update(lambda w: [w["messages"].setdefault(m["id"], m) for m in msgs])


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
    if not (isinstance(cur, dict) and chat._alive(cur.get("pid"), cur.get("start"))):
        return None
    ends = [r["end"] for r in turns(tid) if isinstance(r.get("end"), (int, float))]
    return max([float(cur.get("ts") or 0), *ends])


def stop(tid: str, wait: float = ATTACH_WAIT) -> float | None:
    """Stop wb's turns in thread ``tid`` for a terminal to take it over (#1711): no turn starts
    after this, what waits goes to the hosts, and a running turn is waited for up to ``wait``
    seconds. None once no turn runs, else when the one still running began."""
    d = thread_dir(tid)
    d.mkdir(parents=True, exist_ok=True)
    with store.locked(d / "turn.lock"):  # the driver reads the thread under it before each turn
        t = chat.thread_record(tid)
        if chat.dispatched(t):
            chat._thread_row("standby", tid, {k: t.get(k) for k in chat.THREAD_FIELDS if k != "follows"}
                             | {"driver": t["driver"]})
        if not running(tid):  # one held and never taken (its start failed): the driver hands off the rest
            _hand_off(waiting(tid))
    deadline = time.monotonic() + max(0.0, wait)
    while running(tid) and time.monotonic() < deadline:
        time.sleep(0.1)
    return turn_began(tid)


def drive(tid: str) -> int:
    """The detached driver (`python -m workbench.headless <thread>`): turns until nothing waits."""
    d = thread_dir(tid)
    me = os.getpid()
    while True:
        with store.locked(d / "turn.lock"):
            cur = store.read_json(d / "turn.json", None) or {}
            if cur.get("pid") != me:  # another's to run (the spawner writes it before this lock is free)
                return 0
            t = chat.thread_record(tid)
            msgs = waiting(tid)
            if msgs and not chat.dispatched(t):
                # taken over in a terminal since (#1711: `wb chat thread attach`, `claude --resume`):
                # what waits goes to the hosts, as any message to a conversation that listens
                _hand_off(msgs)
                msgs = []
            if not msgs:
                (d / "turn.json").unlink(missing_ok=True)
                return 0
            for m in msgs:
                chat.ack(m["id"], t["session"], "now", tid)
        turn(t, msgs)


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
            try:
                said = subprocess.run(["claude", "--help"], capture_output=True, text=True, timeout=30).stdout
            except (OSError, subprocess.SubprocessError):
                said = ""
            if gone := [f for f in ("--session-id", "--resume", "--permission-mode", "dontAsk") if f not in said]:
                why = f"claude --help doesn't name {', '.join(gone)}"
        out.append((not why, f"headless conversations for {name} ({driver})" + (f": {why}" if why else "")))
    return out


if __name__ == "__main__":
    sys.exit(drive(sys.argv[1]))
