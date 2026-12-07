"""A headless turn's asks (#1710's last part, 2026-12-04; probes E4, E5, E6).

Before it, a headless turn refused every ask at once (Claude's `--permission-mode dontAsk`,
OpenCode's deny-first rules): what it wasn't allowed to do it couldn't ask for, even with the user
at the page. Now, while the web app answers prompts (Settings' Web app row, chat.json `answers`,
#1708, #1712), an ask waits for the user on the page:

- **Claude Code** (`claude -p`): `--permission-mode default --permission-prompt-tool
  mcp__wbpermit__ask --mcp-config <dir>/permit-mcp.json`. Its one tool is this module's stdio MCP
  server (stdlib, newline-delimited JSON-RPC, as ask_mcp's): each ask Claude would have shown in a
  dialog, AskUserQuestion's questions too (E4), becomes a card on the page (chat.ask_open, the
  #1712 cards, `headless: true`, `closes` its deadline), a row in its thread that pushes it to the
  phone, and a wait of up to ASK_WAIT for the user's signed answer (chat.answer_sig: only the
  user's page or a user-tier token answers, never an agent). Long waits send MCP progress
  notifications (E4: a 30-minute stdio idle timeout).
- **OpenCode on its background service**: the session's rules ask where they denied (ask_rules,
  E5: an API-made session asks only by a rule), and the headless driver posts each pending ask as
  a card, relays the user's answer over `opencode api`, and keeps the same deadline
  (headless._service_asks). A pending ask a service restart dropped (E6) is gone.
- **Every ask has an end.** Unanswered by ASK_WAIT it closes as a refusal, never an approval: the
  card settles `unanswered`, the thread says `Nobody answered … by HH:MM, so it was declined.`, and a
  late answer is refused with TOO_LATE. What follows is the run's `unattended` mode: `refuse` (the
  default: the driver is told no, carries on and says what it skipped) or `fail` (the turn ends at
  once, its reply says why). A schedule, a flow run and a dispatching token each set it; a repo's
  flow may only tighten it (runs.tighten).
- Never `--auto`, bypass or accept-all. With the web's answers off nothing changes: dontAsk and
  the deny-first rules refuse at once, as before (a service session still under the ask rules a
  turn began with has each ask rejected at once, DENY `off`). A late answer, past the card's
  `closes`, is refused even before the card settles (chat.ask_answer); at the close the card
  settles only if no answer came first (chat.ask_expire).
- **Claude Code live in tmux** (#1748's `wb server live on`): an interactive Claude Code has no prompt
  tool (`--permission-prompt-tool` is -p's), so its asks are the mod's PermissionRequest hook's
  (WB_HEADLESS in its environment, headless.tmux_argv): the same card, rows and deadline through
  `wb chat ask --headless` (hook_open, then hook_step until it decides), a deny with no card while
  the web's answers are off, and `interrupt` under `fail`. wb never presses a key in its dialogs.
"""
from __future__ import annotations

import json
import os
import re
import signal
import sys
import threading
import time
from pathlib import Path

from . import __version__, chat, console, store

ASK_WAIT = 600            # seconds an ask waits for the user on the page; then it is refused
MODES = ("refuse", "fail")
DEFAULT = "refuse"
PROGRESS_S = 60           # a waiting ask's MCP progress notification this often (E4's idle timeout is 30 min)
FAIL_GRACE = 5            # seconds Claude has to end the turn itself under `fail` before its process is stopped
SERVER = "wbpermit"       # the MCP server's name in the turn's config
TOOL_NAME = "ask"
PROMPT_TOOL = f"mcp__{SERVER}__{TOOL_NAME}"  # claude -p --permission-prompt-tool
CONFIG = "permit-mcp.json"  # in the thread's (or schedule's) directory: claude -p --mcp-config
ASKED = "asked.jsonl"     # there too: {ts, tool, what, how: web|unanswered|unsigned|off, reply?, card?, mode}
FAILED = "failed.json"    # there too, under `fail`: {ts, at, tool, what, why}
QUESTION_TOOL = "AskUserQuestion"
PROTOCOL = "2025-06-18"

# the thread's rows: the open one is a reply the phone is pushed (chat.news), the close one says how.
# Plain sentences (the owner's unslop request, 2026-12-04): they read "Asked at 09:20: a question:
# Which colour?. Nobody answered, refused." The ask's own words end the open one's first sentence
# (`Ask.asks`, its punctuation kept), the close one names it mid-sentence (`Ask.line`); neither
# names the driver, as the row's own line under it already does
OPEN_ROW = "{asks} Answer on its card here by {by}, or it is declined{fail}."
OPEN_FAIL = " and the turn ends"
CLOSED_ROW = "Nobody answered {what} by {by}, so it was declined{fail}."
FAIL_TAIL = " and the turn ended"
TOO_LATE = "Too late: nobody answered this by {at}, so it was declined."
# The operator's log (console.py, the design of 2026-12-06), src `permit`. This module is also a
# stdio MCP server: its stdout is JSON-RPC and its stderr Claude Code's, so the log is a file and
# nothing here prints. Normal: an ask raised and how it ended, as its kind, the tool's name, its
# card's id, its thread and the mode; the server's start and exit; a request that failed. Verbose:
# each request's method. Never an ask's text: the command, the path, the questions, the answers.
SRC = "permit"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/#@+\-\[\]]{0,119}")  # a tool, a card, a thread, a method
_HEARD: list = [None]  # the last method said: a host's pings in a row are one line


def _name(v) -> str | None:
    """``v`` fit for a line as a name: one word of a name's characters as it is, anything else its
    size alone (`<N chars>`: a tool's name is the driver's to choose); None for none."""
    if v is None or v == "":
        return None
    s = v if isinstance(v, str) else str(v)
    return s if NAME.fullmatch(s) else console.elide(s)


def _err(e) -> str:
    """An exception on an ask's path, fit for a line: an OSError as console.err says it (its errno
    and its file), any other by its type alone, as the refusal itself names it: its words may
    quote the ask (a command, a question, an answer)."""
    return console.err(e) if isinstance(e, OSError) else type(e).__name__


DENY = {
    "unanswered": ("Nobody answered this on the web app within {mins} min (asked at {at}): refused. Carry on "
                   "without it, and say in your reply what you skipped."),
    "fail": ("Nobody answered this on the web app within {mins} min (asked at {at}): refused, and this turn "
             "ends now (unattended: fail)."),
    "reject": "The user rejected this on the web app. Carry on without it, and say in your reply what you skipped.",
    "unsigned": "An answer the web app didn't sign came instead of the user's: refused.",
    "off": ("The web app doesn't answer prompts (Settings, Web app): refused. Carry on without it, and say in "
            "your reply what you skipped."),
}


def hhmm(ts: float) -> str:
    return time.strftime("%H:%M", time.localtime(ts))


def stricter(*modes) -> str:
    """The strictest of ``modes``: `fail` when any is, else `refuse` (a repo's flow, a token, a run)."""
    return "fail" if "fail" in modes else DEFAULT


def valid(mode) -> bool:
    return mode in MODES


def thread_mode(t: dict | None) -> str:
    """What an unanswered ask does in headless thread ``t``: its token's `unattended` (`wb server token
    add|set --unattended`), else `refuse`; the stricter of that and every open run it started
    (run.json `unattended`, `headless_thread`)."""
    from . import runs
    rec = chat.agent_tokens().get((t or {}).get("dispatch") or "") if t else None
    mine = rec.get("unattended") if isinstance(rec, dict) and valid(rec.get("unattended")) else DEFAULT
    tid = (t or {}).get("thread")
    theirs = []
    if tid:
        for name in runs.all_runs():
            r = runs.Run(name)
            spec = r.spec
            if spec.get("headless_thread") == tid and valid(spec.get("unattended")) and r.open():
                theirs.append(spec["unattended"])
    return stricter(mine, *theirs)


def config(d: Path, mode: str, thread: str = "", wait: float | None = None) -> Path:
    """The turn's MCP config (`--mcp-config`): this server alone, started with wb's paths (each set
    store.PATH_VARS, absolute) and this package on PYTHONPATH, its directory, mode, wait and thread
    on its command line."""
    from .runner import PKG_ROOT
    env = {k: os.path.abspath(os.path.expanduser(os.environ[k])) for k in store.PATH_VARS if os.environ.get(k)}
    env["PYTHONPATH"] = str(PKG_ROOT)
    args = ["-X", "utf8", "-m", "workbench.permit", "--dir", str(d), "--mode", mode if valid(mode) else DEFAULT,
            "--wait", f"{ASK_WAIT if wait is None else wait:g}", *(("--thread", thread) if thread else ())]
    d.mkdir(parents=True, exist_ok=True)
    path = d / CONFIG
    store.write_json(path, {"mcpServers": {SERVER: {"type": "stdio", "command": sys.executable, "args": args,
                                                    "env": env}}})
    console.detail(SRC, "the prompt tool's config written", path=console.where(path), thread=_name(thread),
                   mode=mode if valid(mode) else DEFAULT)
    return path


def claude_flags(d: Path, mode: str, thread: str = "") -> list[str]:
    """claude -p's permission flags with the web's answers on: the default mode (never dontAsk,
    auto or bypass) and this tool as the prompt; [] with them off (dontAsk stays the caller's)."""
    return ["--permission-mode", "default", "--permission-prompt-tool", PROMPT_TOOL,
            "--mcp-config", str(config(d, mode, thread))]


def describe(tool: str, inp: dict) -> str:
    """An ask in a line: the command, path or pattern it names, else its input as JSON."""
    for k in ("command", "file_path", "path", "url", "pattern"):
        if isinstance(inp.get(k), str) and inp[k]:
            return inp[k]
    return json.dumps(inp, ensure_ascii=False)[:chat.ASK_SENT] if inp else ""


def questions_of(inp: dict) -> list[dict]:
    """AskUserQuestion's questions as a card carries them (chat._ask_questions' shape)."""
    out = []
    for q in inp.get("questions") or []:
        if not isinstance(q, dict):
            continue
        out.append({"header": str(q.get("header") or ""), "question": str(q.get("question") or ""),
                    "multiple": q.get("multiSelect") is True, "custom": True,
                    "options": [{"label": str(o.get("label")), **({"description": str(o["description"])}
                                                                   if o.get("description") else {})}
                                for o in q.get("options") or [] if isinstance(o, dict) and isinstance(o.get("label"), str)]})
    return out


def say(thread: str, text: str, ask_id: str, driver: str) -> None:
    """A row in the thread (a schedule's fire, with none yet: the chat's), from its driver, for the
    user (pushed: chat.news); `ask` marks it, so it answers none of the turn's messages (headless._owed)."""
    chat.send(text, "claude", to=["user"], auto=True, thread=thread or None, ask=ask_id or True, driver={"tool": driver})


def record(d: Path, row: dict) -> None:
    store.append_jsonl(d / ASKED, {"ts": store.now(), **row})


def failed_since(d: Path, since: float) -> dict | None:
    """The `fail` marker a turn's ask wrote since ``since``, else None."""
    got = store.read_json(d / FAILED, None)
    return got if isinstance(got, dict) and float(got.get("ts") or 0) >= since else None


def asked_since(d: Path, since: float) -> list[dict]:
    return [r for r in store.read_jsonl(d / ASKED)[0] if isinstance(r, dict) and float(r.get("ts") or 0) >= since]


def close(ask_id: str, how: str, reply: str | None = None) -> None:
    if ask_id:
        chat.ask_settle(ask_id, how, reply)


class Ask:
    """One ask: its card and how it ended. ``kind`` permission|question; ``session`` the card's;
    ``pid`` whose end makes it gone (this server, or OpenCode's service)."""

    def __init__(self, d: Path, mode: str, wait: float, thread: str, tool: str, what: str, kind: str = "permission",
                 questions: list | None = None, session: str = "", pid: int | None = None, driver: str = "claude"):
        self.d, self.mode, self.wait, self.thread = d, mode, wait, thread
        self.tool, self.what, self.kind, self.questions = tool, what, kind, questions
        self.session = session or os.environ.get("CLAUDE_CODE_SESSION_ID") or thread or "headless"
        self.pid, self.driver = pid or os.getpid(), driver
        self.at = store.now()
        self.card = ""

    @classmethod
    def of_card(cls, c: dict, d: Path, mode: str) -> "Ask":
        """The ask card ``c`` (an asks.jsonl `open` row, `headless`) stands for, as posted: its
        deadline (`closes`) and line kept, for the mod's hook, which asks again each step (hook_step)."""
        closes = float(c.get("closes") or 0)
        wait = float(round(closes - float(c.get("ts") or closes))) or ASK_WAIT
        a = cls(d, mode, wait, str(c.get("thread") or ""), str(c.get("tool") or "tool"), str(c.get("text") or ""),
                "question" if c.get("ask") == "question" else "permission", c.get("questions"),
                session=str(c.get("session") or ""), pid=c.get("pid"), driver=str(c.get("driver") or "claude"))
        a.at, a.card = closes - wait, str(c["id"])
        return a

    def _said(self) -> list[str]:
        return [q["question"].strip() for q in self.questions or [] if q.get("question", "").strip()]

    @property
    def line(self) -> str:
        """The ask named mid-sentence: `the request to use Bash (rm -rf build)`, `the question
        “Which colour?”`."""
        if self.kind == "permission":
            what = self.what.strip()[:300]
            return f"the request to use {self.tool}" + (f" ({what})" if what else "")
        said = self._said()
        if not said:
            return "the question"
        return f"the question{'s' if len(said) > 1 else ''} " + " ".join(f"“{q[:300]}”" for q in said)

    @property
    def asks(self) -> str:
        """The ask as a sentence of its own: `Permission to use Bash (rm -rf build)?`, `Question:
        “Which colour?”`."""
        if self.kind == "permission":
            what = self.what.strip()[:300]
            return f"Permission to use {self.tool}" + (f" ({what})?" if what else "?")
        said = self._said()
        if not said:
            return "A question for you."
        quoted = " ".join(f"“{q[:300]}”" for q in said)
        return f"Question{'s' if len(said) > 1 else ''}: {quoted}" + ("" if quoted[-2:-1] in ("?", ".", "!") else ".")

    def post(self) -> bool:
        """The card and the thread's row; False with the web's answers off (nothing written)."""
        got = chat.ask_open(self.kind, self.tool, self.what, self.session, self.pid, self.questions, self.thread,
                            self.driver, headless=True, closes=self.at + self.wait)
        if got is None:
            return False
        self.card = got["id"]
        self._log("ask raised: it waits for the user on the web app", wait=self.wait)
        say(self.thread, OPEN_ROW.format(asks=self.asks, by=hhmm(self.at + self.wait),
                                         fail=OPEN_FAIL if self.mode == "fail" else ""),
            self.card, self.driver)
        return True

    def _log(self, text: str, **fields) -> None:
        """A line of this ask in the operator's log: what it is by kind, the tool's name, its
        card's id, its thread (a schedule's fire has none: its directory) and the mode. Never
        `what`, the questions or an answer."""
        console.say(SRC, text, kind=self.kind, tool=_name(self.tool), card=_name(self.card),
                    thread=_name(self.thread), dir=None if self.thread else console.where(self.d),
                    driver=_name(self.driver), mode=_name(self.mode), **fields)

    def left(self) -> float:
        return self.at + self.wait - store.now()

    def expire(self) -> bool:
        """At the deadline: True when nothing answered in time (its card settled `unanswered`), False
        when an answer came before the close (chat.ask_answer refuses one after it): take that."""
        return not self.card or chat.ask_expire(self.card)

    def unanswered(self) -> str:
        """Closed unanswered: the card settled so, the thread told, the ask recorded; the deny text."""
        close(self.card, "unanswered")
        self._log("ask ended: nobody answered, declined" + (" and the turn ends" if self.mode == "fail" else ""),
                  how="unanswered")
        tail = FAIL_TAIL if self.mode == "fail" else ""
        say(self.thread, CLOSED_ROW.format(by=hhmm(self.at + self.wait), what=self.line, fail=tail), self.card,
            self.driver)
        record(self.d, {"tool": self.tool, "what": self.what[:300], "how": "unanswered", "card": self.card,
                        "mode": self.mode})
        mins = f"{self.wait / 60:g}"
        if self.mode == "fail":
            store.write_json(self.d / FAILED, {"ts": store.now(), "at": self.at, "tool": self.tool,
                                               "what": self.what[:300],
                                               "why": f"nobody answered {self.line} by "
                                                      f"{hhmm(self.at + self.wait)}"})
            return DENY["fail"].format(mins=mins, at=hhmm(self.at))
        return DENY["unanswered"].format(mins=mins, at=hhmm(self.at))

    def ended(self, how: str, reply: str | None = None) -> None:
        record(self.d, {"tool": self.tool, "what": self.what[:300], "how": how, **({"reply": reply} if reply else {}),
                        **({"card": self.card} if self.card else {}), "mode": self.mode})
        # how it ended (web, terminal, off, unsigned, gone, cancelled, refused, settled) and the
        # reply's word (once, answer, reject): wb's own, never the answer
        self._log("ask ended", how=_name(how), reply=_name(reply))


def decide(args: dict, d: Path, mode: str, wait: float, thread: str, progress=None) -> dict:
    """Claude's permission prompt (its tool's arguments: `tool_name`, `input`) answered: the
    decision Claude takes, `{behavior: allow, updatedInput}` or `{behavior: deny, message,
    interrupt?}`. Never an allow but the user's signed answer."""
    tool = str(args.get("tool_name") or "tool")[:200]
    inp = args.get("input") if isinstance(args.get("input"), dict) else {}
    question = tool == QUESTION_TOOL
    qs = questions_of(inp) if question else None
    t = chat.thread_record(thread) if thread else None
    ask = Ask(d, mode, wait, thread, tool, "" if question else describe(tool, inp),
              "question" if qs else "permission", qs, session=(t or {}).get("session") or "",
              driver=(t or {}).get("driver") or "claude")
    try:
        posted = ask.post()
    except (OSError, ValueError) as e:  # refused as with the web's answers off, as before: now said
        console.say(SRC, "an ask couldn't be posted: refused", thread=_name(thread), kind=ask.kind, err=_err(e))
        posted = False
    if not posted:
        ask.ended("off")
        return {"behavior": "deny", "message": DENY["off"]}
    while True:
        try:
            got = chat.ask_wait(ask.card, max(0.0, min(ask.left(), PROGRESS_S)))
        except KeyError:
            got = "settled"
        v = verdict(ask, got)
        if v is None:
            if progress and ask.left() > 0:
                progress(wait - ask.left(), wait)
            continue
        if v["behavior"] == "allow":  # the input as asked; a question's with the user's answers
            answers = {"answers": v["answers"]} if "answers" in v else {}
            return {"behavior": "allow", "updatedInput": {**inp, **answers}}
        return v


def verdict(ask: Ask, got: str) -> dict | None:
    """What ``got`` (chat.ask_wait's word for ``ask``'s card) decides: None while it still waits
    before its deadline; `{behavior: allow}` for the user's Allow once, with `answers` for a
    question's ({question: labels}); else a deny (at the deadline unanswered, `interrupt` under
    `fail`). Never an allow but the user's signed answer, and never None past the deadline: decide()
    asks again at once while it is None, so past the deadline None spun it at full CPU (#1806)."""
    if got == "waiting":
        if ask.left() > 0:
            return None
        if ask.expire():
            text = ask.unanswered()
            return {"behavior": "deny", "message": text, **({"interrupt": True} if ask.mode == "fail" else {})}
        # an answer came before the close (ask_expire saw it on the card): taken now, as it stands,
        # never waited for again; the user's answer reaches the turn, a late one was told TOO_LATE
        got = (chat.ask_signed(ask.card) or {}).get("reply") or "settled"
        console.detail(SRC, "an answer came just before the ask's close: taken", card=_name(ask.card))
    if got == "once":
        close(ask.card, "web", "once")
        ask.ended("web", "once")
        return {"behavior": "allow"}
    if got == "answer" and ask.kind == "question" and (a := chat.ask_signed(ask.card)) \
            and isinstance(a.get("answers"), list):
        close(ask.card, "web", "answer")
        ask.ended("web", "answer")
        return {"behavior": "allow", "answers": {
            q["question"]: ", ".join(x for x in (a["answers"][i] if i < len(a["answers"]) else []))
            for i, q in enumerate(ask.questions or [])}}
    if got == "reject":
        close(ask.card, "web", "reject")
        ask.ended("web", "reject")
        return {"behavior": "deny", "message": DENY["reject"]}
    how = "unsigned" if got in ("unsigned", "answer") else "off" if got == "off" else "settled"
    close(ask.card, "refused")
    ask.ended(how)
    return {"behavior": "deny", "message": DENY["unsigned" if how == "unsigned" else "off"]}


# The mod's PermissionRequest hook in a Claude Code live in tmux (#1710, #1748's `wb server live on`):
# --permission-prompt-tool is -p's alone, so the pane's dialog had no end under `unattended:
# refuse`. The hook (WB_HEADLESS in its environment) cards each ask as the prompt tool does and
# waits on it in steps (`wb chat ask --headless`): the same card, rows, ASK_WAIT and refusal, the
# dialog live meanwhile for anyone who attaches; the hook only ever returns what these decide.
def hook_open(t: dict, tool: str, text: str, questions: str | None, pid: int, session: str = "") -> str:
    """An ask of thread ``t``'s live Claude Code (`wb chat ask --headless`): its card's id, or with
    the web's answers off the deny (JSON) the hook returns at once, as -p's dontAsk refuses.
    ``questions``: AskUserQuestion's, JSON as Claude Code gives them."""
    from .headless import thread_dir
    tid = t["thread"]
    qs = None
    if tool == QUESTION_TOOL and questions:
        try:
            raw = json.loads(questions)
        except ValueError:
            raw = None
        qs = questions_of({"questions": raw}) if isinstance(raw, list) else None
    ask = Ask(thread_dir(tid), thread_mode(t), ASK_WAIT, tid, tool[:200], "" if qs else text[:chat.ASK_SENT],
              "question" if qs else "permission", qs, session=session or t.get("session") or "", pid=pid,
              driver="claude")
    try:
        posted = ask.post()
    except (OSError, ValueError) as e:
        console.say(SRC, "an ask couldn't be posted: refused", thread=_name(tid), kind=ask.kind, err=_err(e))
        posted = False
    if not posted:
        ask.ended("off")
        return json.dumps({"behavior": "deny", "message": DENY["off"]})
    return ask.card


def hook_step(card_id: str, t: dict, wait: float | None = None) -> dict | None:
    """One step of the hook's wait on card ``card_id`` of thread ``t``: up to ``wait`` seconds
    (chat.ASK_WAIT_S), never past its deadline; None while it still waits, else the decision
    (verdict's). KeyError: no such headless card of this thread."""
    from .headless import thread_dir
    c = chat.ask_card(card_id)
    if c is None or not c.get("headless") or c.get("thread") != t["thread"]:
        raise KeyError(card_id)
    ask = Ask.of_card(c, thread_dir(t["thread"]), thread_mode(t))
    try:
        got = chat.ask_wait(card_id, max(0.0, min(ask.left(), chat.ASK_WAIT_S if wait is None else wait)))
    except KeyError:
        got = "settled"
    return verdict(ask, got)


def _stop_turn(grace: float) -> None:
    """`fail`: the turn ends at once. Claude Code (this server's parent) gets ``grace`` seconds to
    end it itself on the denial's `interrupt`, then SIGTERM, as `wb attach --stop` ends a turn."""
    parent = os.getppid()
    if parent <= 1:
        return
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        try:
            os.kill(parent, 0)
        except OSError:
            console.detail(SRC, "fail: Claude Code ended the turn itself", parent=parent)
            return
        time.sleep(0.1)
    try:
        os.kill(parent, signal.SIGTERM)
    except OSError as e:
        console.say(SRC, "fail: the turn's Claude Code couldn't be stopped", parent=parent, err=console.err(e))
        return
    console.say(SRC, "fail: an ask nobody answered, the turn's Claude Code stopped", parent=parent, sig="SIGTERM")


TOOL = {
    "name": TOOL_NAME,
    "description": ("Workbench's permission prompt for a headless turn: Claude Code calls it for each ask; "
                    "the user answers on the web app, or it is refused."),
    "inputSchema": {"type": "object", "properties": {
        "tool_name": {"type": "string"}, "input": {"type": "object"}, "tool_use_id": {"type": "string"}},
        "required": ["tool_name", "input"]},
}


def handle(msg: dict, d: Path, mode: str, wait: float, thread: str, emit=None):
    """One JSON-RPC message's reply (None for a notification). ``emit`` writes a notification."""
    method, mid = msg.get("method"), msg.get("id")
    if console.verbose() and (method != "ping" or _HEARD[0] != "ping"):
        console.detail(SRC, "request" if mid is not None else "notification", method=_name(method))
    _HEARD[0] = method
    if mid is None:
        return None
    if method == "initialize":
        version = (msg.get("params") or {}).get("protocolVersion") or PROTOCOL
        result = {"protocolVersion": version, "capabilities": {"tools": {}},
                  "serverInfo": {"name": "workbench-permit", "version": __version__}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [TOOL]}
    elif method == "tools/call":
        params = msg.get("params") or {}
        if params.get("name") != TOOL_NAME:
            console.say(SRC, "a tool this server doesn't have was called: refused", tool=_name(params.get("name")))
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"unknown tool {params.get('name')}"}}
        token = ((params.get("_meta") or {}) if isinstance(params.get("_meta"), dict) else {}).get("progressToken")

        def progress(done: float, total: float) -> None:
            if token is not None and emit:
                emit({"jsonrpc": "2.0", "method": "notifications/progress",
                      "params": {"progressToken": token, "progress": round(done), "total": round(total),
                                 "message": "waiting for the user on the web app"}})
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            got = decide(args, d, mode, wait, thread, progress)
        except Exception as e:  # never an allow by accident: any failure is a refusal
            got = {"behavior": "deny", "message": f"Workbench couldn't ask the user ({type(e).__name__}): refused."}
            console.say(SRC, "an ask failed: refused", thread=_name(thread), err=_err(e))
        reply = {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": json.dumps(got)}]}}
        return {**reply, "_stop": True} if got.get("interrupt") else reply
    else:
        console.detail(SRC, "a method this server doesn't have: refused", method=_name(method))
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def main(argv: list[str] | None = None) -> int:
    import argparse
    p = argparse.ArgumentParser(prog="python -m workbench.permit")
    p.add_argument("--dir", required=True)
    p.add_argument("--mode", choices=MODES, default=DEFAULT)
    p.add_argument("--wait", type=float, default=ASK_WAIT)
    p.add_argument("--thread", default="")
    a = p.parse_args(argv)
    d = Path(a.dir)
    out = threading.Lock()

    def emit(obj: dict) -> None:
        with out:
            sys.stdout.write(json.dumps(obj) + "\n")
            sys.stdout.flush()

    def serve(line: str) -> None:
        mid = None
        try:
            msg = store.loads(line)
            mid = msg.get("id") if isinstance(msg, dict) else None
            reply = handle(msg, d, a.mode, a.wait, a.thread, emit)
        except Exception as e:
            reply = {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": str(e)}}
            console.say(SRC, "a request failed", thread=_name(a.thread), err=_err(e))
        if reply is not None:
            stop = reply.pop("_stop", False)
            emit(reply)
            if stop:  # unattended: fail, an ask nobody answered: the turn ends at once
                _stop_turn(FAIL_GRACE)

    # this server's life, in the log's file: stdout is the protocol's, stderr the host's
    console.say(SRC, "server started", thread=_name(a.thread), dir=console.where(d), mode=a.mode, wait=a.wait)
    calls = 0
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        if '"tools/call"' in line:  # an ask waits for the user: pings go on meanwhile
            calls += 1
            threading.Thread(target=serve, args=(line,), daemon=True).start()
        else:
            serve(line)
    console.say(SRC, "server exited: its host closed it", thread=_name(a.thread), asks=calls)
    return 0


if __name__ == "__main__":
    sys.exit(main())
