"""Deep workflows (#1278): `wb run`, a flow's items as wb tasks, driven by a detached driver.

Claude's own dynamic workflows fan work out to Claude subagents; a run fans it out to the user's
OpenCode agents on the user's roles (GPU or API), each item one wb task with its lane, keyhole,
meter and day cap. Claude writes or picks the flow, starts it once (`wb run start`) and is woken
only at checkpoints and the end: the driver (`python3 -m workbench.runs drive <run>`, detached
like bench's driver, cli.detach) starts each item with `wb start` as a subprocess, so refusals and
exit statuses are the user's own, takes each item's notice itself (store.Task.notify routes an
open run's items' notices to the run), checks results, filters, refixes and keeps a journal, and
raises one run notice when Claude is needed. Claude has the final say (the owner, 2026-11-24): a
flow ends at its `final` stage, Claude's; what a `keep` filtered stays in the report; code waits
at review for Claude.

A flow is JSON (FLOW_KEYS; agent/flows/*.json, $WB_FLOWS, or --plan FILE): stages, each a role
card's report or code tasks over items (a list, or the outputs of an earlier stage: `from`,
`split`), as a pipeline (an item moves on as soon as its input is ready) or behind a barrier,
batched, attempted N times, filtered (`keep`), refixed (`refix`), checkpointed (`claude`).
A repo's flow (a --plan file in a git working tree, flow_source) is someone else's text: it may
only tighten, refused by key (repo_refusals) or clamped and said in one line (tighten, _budget).

Files, in $WB_HOME/runs/<run>/: run.json (who started it, the flow whole, its params and
budgets), status.json (the phase and each stage's counts), journal.jsonl (each item started,
its output, its null, its not-run, each refix and notice: resume replays it by stage and item),
inbox/ (Claude's feeds for a `claude` stage), outputs/ (each item's object), specs/ (each item's
spec), schemas/ (each batch's schema), notify.jsonl (the items' notices, the driver's alone), result.json (the end's report),
acked (the run's notices taken), driver.log.
"""
import contextlib
import hashlib
import json
import math
import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from . import ask_mcp, cards, claude_code, console, gitops, meter, models, privacy, routes, scan, spend, store

PKG_ROOT = Path(__file__).resolve().parent.parent
SHIPPED = PKG_ROOT / "agent" / "flows"
# <run>-<stage>-<n> fits a task name (store.NAME_RE, 48) and the run a group (cli.GROUP_RE, 32)
RUN_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,23}\Z")
STAGE_RE = re.compile(r"^[a-z][a-z0-9]{0,7}\Z")
FLOW_KEYS = ("v", "name", "description", "params", "budget_usd", "budget_min", "context", "stages",
             "command", "from", "unattended")
STAGE_KEYS = ("id", "card", "kind", "role", "items", "from", "split", "keep", "flow", "batch",
              "attempts", "schema", "tools", "skills", "ask", "setup", "test", "refix", "on_failure",
              "max_items", "claude", "final", "prompt", "compare", "escalate", "unless_exists", "question",
              "threshold")
# a `decide` stage's (#1722): the decision model's noul over each item, the driver's own, no task
DECIDE_KEYS = ("id", "kind", "from", "split", "prompt", "question", "threshold", "max_items")
DECIDE_PLACES = ("item", "params", "context", "run", "stage", "base")
PARAM_TYPES = ("string", "int", "list", "json", "file", "files", "runs")
# the types a stage's `items: "{params.<k>}"` may name: their value is a list (a json one's checked
# at the start). A string or file param passed validate and list() split its text into one task per
# character, a paid one on an API role, up to max_items 200 (#1601, 2026-11-27)
LIST_PARAMS = ("list", "files", "runs", "json")
# a param is its type alone ("list"), or an object of these (#1295, Goose's recipe parameters):
# `choices` for a string or int, `default` used when --param leaves it out, `optional` absent then
PARAM_KEYS = ("type", "description", "default", "choices", "optional")
FILE_KEYS = ("file", "name", "stem", "dir")  # a `files` param's item, {item.<key>}
FILES_MAX = 1000       # a `files` param's matches, at most: past it, narrow the pathspec
DRY_SPEC_CUT = 1500    # characters of a stage's first spec `wb run start --dry-run` shows
# a flow's `command` (#1295): one lowercase word; never wb's own nor either host's built-ins
COMMAND_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}\Z")
RESERVED_COMMANDS = frozenset((
    "deepmode",
    # Claude Code's
    "add-dir", "agents", "bashes", "bug", "clear", "compact", "config", "context", "cost", "doctor",
    "exit", "export", "help", "hooks", "ide", "init", "install-github-app", "login", "logout", "mcp",
    "memory", "model", "output-style", "permissions", "plugin", "pr-comments", "privacy-settings",
    "quit", "release-notes", "reload-plugins", "resume", "review", "rewind", "security-review",
    "status", "statusline", "terminal-setup", "todos", "upgrade", "usage", "vim", "feedback", "keybindings",
    "rename", "copy", "skills", "theme", "files", "plan", "loop", "schedule", "fork", "add",
    # OpenCode's TUI
    "connect", "details", "editor", "models", "new", "redo", "sessions", "share", "themes", "thinking",
    "undo", "unshare"))
RUN_REFUSED = ("No one answers in a run (wb run): the orchestrator agent reads your result at its end, "
               "and nothing outside your task's rules can be granted. Do the task without it, and say "
               "so in your result.")
ESCALATE_MAX = 3       # a code stage's `escalate` roles, at most
MAX_ITEMS = 200        # a stage's items, at most (`max_items`): the rest not_run, named (no silent caps)
ATTEMPTS_MAX = 5
REFIX_MAX = 2
DECIDE_AT = 0.8       # a decide stage's threshold when it names none
DECIDE_TIMEOUT_S = 20  # the decision model's longest answer per item; past it the stage passes them on
# a decide stage's asking per pass, at most: then the pass goes on to take and start items, and the
# rest are asked next pass (its journal rows wake the driver at once). Asked one after another, 200
# items of a slow model held the driver many minutes: no verifier started, no stop seen (#1722 review)
DECIDE_PASS_S = 8.0
IN_FLIGHT = 6          # a run's items started and not yet done: each is a worktree, and its setup
TEMPLATE = re.compile(r"\{\{|\}\}|\{([a-z]+)(?:\.([A-Za-z0-9_-]+))?\}")
PLACES = ("item", "params", "context", "diff", "report", "diffs", "run", "stage", "base")
CODE_PLACES = ("diff", "report")  # over a code stage only: its change, its coder's round report
# a compare stage's (`compare`): every attempt's change at an item, labelled a1..aN, the whole cut at
# CUTS["diff"] shared among them
CUTS = {"item": 16_000, "context": 4_000, "diff": 40_000, "report": 6_000}  # characters a spec carries
DEFAULT_PROMPT = "{item}"
WAITING = object()     # a refix's next review, held until the coder's next round is in
OPEN = ("running", "checkpoint", "paused")  # the phases a driver runs in: its items' notices are its
PHASES = (*OPEN, "stopped", "review", "closed", "failed")
TICK_S = 30.0          # the driver's longest sleep: woken by its notices and the tasks' files first
KINDS = ("run_checkpoint", "run_done", "run_paused", "run_stopped", "run_failed")
# "needs Claude" until 2026-12-03, to an OpenCode user too (the owner, 2026-12-02: "opencode is
# first class"): spend.RUN_WAKE matches only the notice's opening, so the headline is free
HEADLINE = {"run_checkpoint": "is at a checkpoint", "run_done": "is done", "run_paused": "is paused",
            "run_stopped": "stopped", "run_failed": "failed"}
# The phase each notice is raised in, on the row as `phase`: the hosts deliver one only while the
# run is still in it (a pause since resumed, a checkpoint since fed, is acknowledged unsaid), as a
# task's notice is judged by the kernel's noticePlan, which the hosts call with it (#1278's S9)
NOTICE_PHASE = {"run_checkpoint": "checkpoint", "run_done": "review", "run_paused": "paused",
                "run_stopped": "stopped", "run_failed": "failed"}
WEB_STOP = "stopped from the web app"  # wb run stop from the web app's Settings (settings.ACTOR web)
ARCHIVE = ".archive"   # runs/.archive/<run>: closed runs wb gc moved there (names stay taken)

# --- the operator's log (console.py; the design of 2026-12-06) -----------------------------------
# What a run says there, each at the one place all of its kind pass: its driver's life (drive), a
# phase it comes to (Run.set_status), a journal row (Run.log: an item started, how it ended, a
# refix, a notice) and a wb child (_wb). Never into runs/<run>/: the driver's Watcher wakes on any
# write in that directory, so a line a pass there loops for ever (_write_status's incident), and
# journal.jsonl is state, replayed (state, _settled): no row and no kind is added for the log.
# Never per pass either: a pass that changed nothing says nothing.
_CLOCK = time.monotonic  # bound now: a test that patches time.monotonic with a list of answers loses none to a line
# A journal row's kind in the log's words (any other: `journal <kind>`)
_ROW_SAID = {"item": "item started", "output": "item ended", "null": "item ended", "not_run": "item not run",
             "retry": "item held at the day cap", "refix": "refix", "refix_cancelled": "refix cancelled",
             "refix_held": "refix held at the day cap", "escalate": "item escalates", "escalated": "item escalated",
             "fed": "stage fed", "amend": "amended", "stopped": "item stopped", "resuming": "item resuming",
             "resumed": "item resumed", "held": "item held", "reaped": "reaped: its driver died",
             "decide_off": "decision model off", "decide_busy": "decision model busy"}
# and the fields of it a line may carry: wb's own ids, names, counts and numbers. Never `why`: it
# can be a task's `last` line, a kept field's value or a child's stderr (_take, _start, _resume_held)
_ROW_FIELDS = ("stage", "key", "n", "task", "src", "state", "count", "round", "notice", "item", "skip", "after",
               "role", "by", "ok", "code", "day", "cap", "model", "p", "budget_usd", "budget_min", "overnight")
_SAID_ONCE: dict = {}  # what this process said of a file a listing passes over (_news)


def _say_row(run: str, row: dict) -> None:
    """Journal row ``row`` of run ``run`` in the operator's log: NORMAL, but for the two that only
    mark what another line says (a `resuming` before its `resumed` or `held`, a notice's mark in
    the journal): VERBOSE. `start` is cmd_start's own line."""
    kind = row.get("kind")
    kind = kind if isinstance(kind, str) else "?"
    if kind == "start":
        return
    fields = {k: ",".join(map(str, v)) if isinstance(v, (list, tuple)) else v
              for k in _ROW_FIELDS if (v := row.get(k)) is not None}
    said = _ROW_SAID.get(kind) or f"journal {kind}"
    if kind == "null":
        fields["state"] = "null"
    quiet = kind == "resuming" or (kind == "notice" and "at" not in row)
    if kind == "notice":
        said = "notice mark" if quiet else f"notice {fields.pop('notice', '?')}"
    (console.detail if quiet else console.say)("run", said, run=run, **fields)


def _why_word(why) -> str | None:
    """A status `why` as the log may say it: wb's own word for the causes an operator acts on,
    never the text (a checkpoint's quotes a task's `last` line, a pause's a child's stderr)."""
    why = why if isinstance(why, str) else ""
    if why.startswith(BUDGET_SAID):
        return "budget"
    if why.startswith("the run's GPU budget"):  # _budget_stop's other line
        return "gpu-budget"
    if meter.RESETS in why:
        return "day-cap"
    return "web" if why == WEB_STOP else None


def _news(what: str, said: str) -> bool:
    """Whether ``said`` is news of ``what`` in this process: a listing read again and again (the
    web app's Settings, a host's poll) says a file it passes over once, and again when that changes."""
    if _SAID_ONCE.get(what) == said:
        return False
    if len(_SAID_ONCE) >= 512:
        _SAID_ONCE.clear()
    _SAID_ONCE[what] = said
    return True


def _say_unread(what, e) -> None:
    """A flow file a listing passed over (unreadable, not JSON, not an object), VERBOSE: the
    listing itself goes on without it, or shows it as `(unreadable)`."""
    if console.verbose() and _news(str(what), said := console.err(e)):
        console.detail("run", "flow file passed over", file=console.where(what), err=said)


def _phase_now(run) -> str | None:
    """The run's phase for a line of the log; None when it can't be read (never raises)."""
    try:
        return run.status.get("phase")
    except Exception:  # noqa: BLE001 — a log line's field, never the driver's failure
        return None


# --- the keywords (#1278): Workbench's own words, never Claude's `ultracode` --------------------
# The hosts detect them in what the user wrote, both through one module, mod/hooks/keywords.ts (the
# Claude Code mod's, which the OpenCode plugin imports): this is its reference, and
# tests/fixtures/keywords.json holds both to it. Reading a prompt is parsing text, which stays out
# of the kernel (kernel/BOUNDARY.md, #1325).
FENCE = re.compile(r"```.*?(?:```|\Z)|`[^`\n]*`", re.S)
DEEPCODE = re.compile(r"(?<![\w-])deepcode(?![\w-])", re.I)
DEEPMODE_LINE = re.compile(r"^\s*deepmode\s+(on|off)\s*[.!]?\s*$", re.I | re.M)
DEEPCODE_RULE = ("The user wrote `deepcode`, Workbench's own word (not Claude's `ultracode`): this "
                 "request is a deep workflow on their agents. Follow the /workbench skill's *Deep "
                 "workflows*: pick a flow, say it in at most three lines, run `wb run start` once, "
                 "and wait for its notices. Each item runs on its role's model; the GPU lease, the "
                 "provider slots and the day cap decide what runs.")


def keywords(text: str) -> dict:
    """{"deepcode": the word as a whole word, "deepmode": True/False for a line of its own
    `deepmode on|off`, else None}, outside backticks and fences."""
    bare = FENCE.sub(" ", text or "")
    toggle = DEEPMODE_LINE.findall(bare)
    return {"deepcode": bool(DEEPCODE.search(bare)), "deepmode": (toggle[-1].lower() == "on") if toggle else None}


# --- flows -------------------------------------------------------------------------------------

def flows_dir() -> Path:
    v = os.environ.get("WB_FLOWS")
    return Path(v).expanduser() if v else Path.home() / ".config" / "workbench" / "flows"


def flow_places(repo: Path | None = None) -> list[tuple[str, Path]]:
    """(where, directory) a flow is looked for: the user's, then the shipped ones; a repo's own
    `.workbench/flows/` last, which `wb run flows` shows as "read it first" and --flow refuses: a
    repo's file is the repo's text, and Claude reads it before it passes it as --plan."""
    out = [("yours", flows_dir()), ("shipped", SHIPPED)]
    if repo is not None:
        out.append(("repo", Path(repo) / ".workbench" / "flows"))
    return out


def flow_names(repo: Path | None = None) -> list[tuple[str, str, str]]:
    """(name, where, description) of every flow, the user's shadowing the shipped."""
    seen, out = set(), []
    for where, d in flow_places(repo):
        for p in sorted(d.glob("*.json")) if d.is_dir() else ():
            if p.stem in seen:
                continue
            seen.add(p.stem)
            try:
                desc = str(json.loads(p.read_text()).get("description") or "")
            except (OSError, ValueError, AttributeError) as e:
                desc = "(unreadable)"
                _say_unread(p, e)
            out.append((p.stem, where, desc))
    return out


def flow_path(name: str) -> Path | None:
    """Flow ``name``'s file, the user's before the shipped one (never a repo's)."""
    if not RUN_RE.match(name):
        return None
    return next((d / f"{name}.json" for _, d in flow_places() if (d / f"{name}.json").is_file()), None)


def load_flow(name: str | None = None, plan: str | None = None, source: str | None = None) -> dict:
    """The flow --flow names or --plan's file holds, checked (validate); RuntimeError with why. A
    repo's (``source`` "repo", flow_source) is refused first for what no clamp can fix (repo_refusals)."""
    if plan:
        path = Path(plan).expanduser()
    else:
        path = flow_path(name or "")
        if path is None:
            raise RuntimeError(f"no flow {name!r} (wb run flows lists them; a repo's .workbench/flows/ goes "
                               "in with --plan once read)")
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except OSError as e:
        raise RuntimeError(f"{path}: {e.strerror}") from None
    except (ValueError, UnicodeDecodeError) as e:
        raise RuntimeError(f"{path}: not JSON ({e})") from None
    if (source or flow_source(name, plan)) == "repo" and (errs := repo_refusals(doc)):
        raise RuntimeError(f"{path}: a repo's flow, refused: " + "; ".join(errs[:6]))
    if errs := validate(doc):
        raise RuntimeError(f"{path}: " + "; ".join(errs[:6]))
    return doc


# --- a repo's flow may only tighten (Tureen's recipes: "settings may only tighten; allowed models
# and tools may only narrow", the owner's yes, 2026-12-03) ---------------------------------------
# A flow under a repo's .workbench/flows/, or any --plan file in a git working tree, is text
# someone else wrote: the orchestrator reads it first (SKILL.md), and then nothing in it may spend
# more, reach further or run on another side than the user's settings and the shipped flows
# would. What loosens is clamped and said in one line of the start (tighten); what no clamp can fix
# is refused by key (repo_refusals, tighten). Never asked: the user is not interrupted (#1720).
SOURCES = ("shipped", "user", "repo")
TOOLS_ORDER = ("none", "read")  # a report stage's tools, narrowest first


def _inside(path: Path, top: Path) -> bool:
    try:
        return path.resolve().is_relative_to(top.resolve())
    except OSError:
        return False


def flow_source(name: str | None = None, plan: str | None = None) -> str:
    """Where a flow comes from: "shipped" (agent/flows/), "user" ($WB_FLOWS, or a --plan file
    outside any git working tree: the orchestrator's own, in its scratch space), or "repo": a
    --plan file under a `.workbench/flows/` or in a git working tree, any repo's (the run's or not).
    The shipped ones sit in workbench's own clone, so they are asked first."""
    if not plan:
        path = flow_path(name or "")
        return "shipped" if path is not None and _inside(path, SHIPPED) else "user"
    path = Path(plan).expanduser()
    if _inside(path, SHIPPED):
        return "shipped"
    if _inside(path, flows_dir()):
        return "user"
    real = path.resolve()
    if any(a.name == "flows" and a.parent.name == ".workbench" for a in real.parents):
        return "repo"
    return "repo" if any((d / ".git").exists() for d in real.parents) else "user"


def hidden_text(doc, where: str = "") -> list[str]:
    """Each string in ``doc`` (keys too) holding an invisible character (scan.hidden_chars: bidi
    controls, zero-width ones, tag characters), as `<key>: U+XXXX`: a repo's flow is text shown to
    the orchestrator and, through its specs, to the agents, as Tureen checks a recipe's."""
    out = []
    if isinstance(doc, str):
        if hid := scan.hidden_chars(doc):
            out.append(f"{where or 'the flow'}: hidden character {', '.join(f'U+{ord(c):04X}' for c in hid)}")
    elif isinstance(doc, dict):
        for k, v in doc.items():
            key = f"{where}.{k}" if where else str(k)
            out += hidden_text(k, key + " (the key)") + hidden_text(v, key)
    elif isinstance(doc, list):
        for i, v in enumerate(doc):
            out += hidden_text(v, f"{where}[{i}]")
    return out


def repo_refusals(doc) -> list[str]:
    """What refuses a repo's flow whole, before validate: hidden characters anywhere; a card or
    schema named by path (a repo's own card could carry tools, skills or MCP servers: the user's
    or the shipped ones, by name, only); a role that isn't one of the user's (never a model id);
    skills not a list of names; a test or setup not text; a `file` param's default outside the
    repo (it is read into every spec, and an API role sends it to the provider); a `runs` one (an
    earlier run's results: the orchestrator passes it)."""
    from . import skills
    if not isinstance(doc, dict):
        return []
    errs = hidden_text(doc)
    for k, v in (doc.get("params") or {}).items() if isinstance(doc.get("params"), dict) else ():
        d = param_decl(v)
        if "default" not in d:
            continue
        dv = d["default"]
        if d.get("type") == "file" and isinstance(dv, str) and (
                dv.startswith(("/", "~")) or ".." in Path(dv).parts):
            errs.append(f"param {k}: default {dv!r} is outside the repo: a repo's flow reads only its own files")
        if d.get("type") == "runs":
            errs.append(f"param {k}: a repo's flow names no run of yours as a default: pass it (--param {k}=<run>)")
    roles = named_roles()
    for i, s in enumerate(stages(doc)):
        where = f"stage {s.get('id') or i + 1}"
        for key, cut in (("card", cards.NAME_RE), ("schema", cards.NAME_RE)):
            v = s.get(key)
            if v is not None and not (isinstance(v, str) and cut.match(v)):
                errs.append(f"{where}: {key} {v!r} is a path: a repo's flow names your {key}s or the shipped "
                            "ones, never a file")
        esc = s.get("escalate") if isinstance(s.get("escalate"), list) else []
        for r in ([s["role"]] if s.get("role") is not None else []) + esc:
            if r not in roles:
                errs.append(f"{where}: role {r!r} isn't one of your roles ({', '.join(roles)}): a repo's flow "
                            "names a role, never a model")
        sk = s.get("skills")
        # a library skill's name (skills.NAME: a leading digit, any length), not a card's: `3d-print`
        # was refused (the review, 2026-12-03)
        if sk is not None and not (isinstance(sk, list) and all(isinstance(x, str) and skills.NAME.match(x)
                                                                 for x in sk)):
            errs.append(f"{where}: skills is a list of your skills' names")
        for key in ("test", "setup"):
            if key in s and not isinstance(s[key], str):
                errs.append(f"{where}: {key} is one command line (text)")
    return errs


def shipped_most() -> dict:
    """The most the shipped flows ask of a stage: {attempts, refix} (an unset one counts 1): a
    repo's flow is clamped to them, so it never runs more tries than a shipped one would."""
    most = {"attempts": 1, "refix": 1}
    for p in SHIPPED.glob("*.json"):
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError) as e:
            _say_unread(p, e)
            continue
        for s in stages(doc if isinstance(doc, dict) else {}):
            most["attempts"] = max(most["attempts"], int(s.get("attempts") or 1))
            if isinstance(s.get("refix"), dict):
                most["refix"] = max(most["refix"], int(s["refix"].get("max", 1)))
    return most


def tighten(flow: dict, repo: Path) -> tuple[dict, list[str]]:
    """A repo's flow clamped to what the user's settings and the shipped flows allow: (the flow,
    each clamp said as `<key> <was> -> <is> (why)`). Refused (RuntimeError, the key and why) where a
    clamp can't make sense: a stage on API in a local-only repo (privacy.local_only: wb start would
    refuse its every item). Its budgets are clamped at the start (_budget), which knows the cap."""
    from . import cli
    flow = json.loads(json.dumps(flow))
    said = []
    most = shipped_most()
    try:
        doc = routes.read()
    except routes.RoutesError:
        doc = None
    for s in stages(flow):
        if s.get("final") or s.get("claude"):
            continue
        sid = s["id"]
        card = None
        if s.get("card"):
            try:
                card = cards.load(s["card"])
            except RuntimeError:
                card = None
        if int(s.get("attempts") or 1) > most["attempts"]:
            said.append(f"stage {sid} attempts {s['attempts']} -> {most['attempts']} (the shipped flows' most)")
            s["attempts"] = most["attempts"]
        if isinstance(s.get("refix"), dict) and int(s["refix"].get("max", 1)) > most["refix"]:
            said.append(f"stage {sid} refix {s['refix']['max']} -> {most['refix']} (the shipped flows' most)")
            s["refix"]["max"] = most["refix"]
        # a question budget past the card's (a report's: 0, as _start gives one): nobody answers
        # in a run (RUN_REFUSED), but a count only goes down
        top = 0 if not is_code(s) else card.ask if card is not None and card.ask is not None else cli.ASK_DEFAULT
        if isinstance(s.get("ask"), int) and s["ask"] > top:
            said.append(f"stage {sid} ask {s['ask']} -> {top} (its card's)")
            s["ask"] = top
        if s.get("tools") in TOOLS_ORDER and card is not None and card.tools in TOOLS_ORDER \
                and TOOLS_ORDER.index(s["tools"]) > TOOLS_ORDER.index(card.tools):
            said.append(f"stage {sid} tools {s['tools']} -> {card.tools} (its card's)")
            s["tools"] = card.tools
        # the side: a stage's `role` never moves it from the GPU its card's role runs on to API
        # (the deepmode side and the roles decide, as for every flow: routes.run_via); an escalate
        # role may, as the shipped fix-escalate's does, inside the budget
        if s.get("role") and doc is not None and stage_model(s) is not None:
            plain = {k: v for k, v in s.items() if k not in ("role", "escalate")}
            if stage_model(plain) is None:
                said.append(f"stage {sid} role {s['role']} -> {stage_role(plain)} (its card's, on the GPU: "
                            "a repo's flow never moves a stage to API)")
                del s["role"]
    if (key := privacy.local_only(repo)) is not None:
        for s in stages(flow):
            if s.get("final") or s.get("claude"):
                continue
            for k in range(len(s.get("escalate") or []) + 1):
                probe = Item(s["id"], "1" + (f"#e{k}" if k else ""))
                if (m := stage_model(s, probe)) is not None:
                    raise RuntimeError(f"a repo's flow, refused: stage {s['id']} role {item_role(s, probe)} runs on "
                                       f"API ({m.id}), and this repo is local-only ({key} in commands.json)")
    return flow, said


def flow_sha(flow: dict) -> str:
    return hashlib.sha256(json.dumps(flow, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]


def stages(flow: dict) -> list[dict]:
    return [s for s in flow.get("stages") or () if isinstance(s, dict)]


def stage_by(flow: dict, sid: str) -> dict | None:
    return next((s for s in stages(flow) if s.get("id") == sid), None)


def is_code(stage: dict) -> bool:
    return stage.get("kind") == "code" or (bool(stage.get("card")) and _card_tools(stage) == "code")


def is_decide(stage: dict) -> bool:
    """A `decide` stage (#1722): the driver asks the decision model a noul over each item and, with
    decide on suggest, sets aside (not_run, `decide: <p>`) those at or over its threshold; any
    other mode, or the model out of reach, passes every item on. No task, no card, no role."""
    return stage.get("kind") == "decide"


def tasked(stage: dict) -> bool:
    """Whether a stage's items are wb tasks: not the final, a claude checkpoint or a decide stage."""
    return not (stage.get("final") or stage.get("claude") or is_decide(stage))


def decide_errors(s: dict, i: int, st: list, params: dict) -> list[str]:
    """What is wrong with decide stage ``s`` (the ``i``-th of ``st``), [] when nothing."""
    errs = [f"unknown key {k!r} (a decide stage takes {', '.join(DECIDE_KEYS)})" for k in s if k not in DECIDE_KEYS]
    before = [t.get("id") for t in st[:i]]
    src = stage_by({"stages": st}, s["from"]) if isinstance(s.get("from"), str) else None
    if src is None or s["from"] not in before:
        errs.append("from names an earlier stage")
    elif is_code(src) or src.get("final"):
        errs.append("a decide stage reads a report stage's outputs, never a code stage's")
    if any(is_code(t) and not t.get("claude") for t in st[:i]):
        errs.append("after a code stage comes only a report over its {diff}, or final")
    if "split" in s and not isinstance(s["split"], str):
        errs.append("split is a key of the earlier output")
    q = s.get("question")
    if not (isinstance(q, str) and q.strip()):
        errs.append("question: the yes/no question asked of each item (yes sets it aside)")
    t = s.get("threshold", DECIDE_AT)
    ph = placeholders(t) if isinstance(t, str) else []
    if isinstance(t, str):
        if len(ph) != 1 or ph[0][0] != "params" or ph[0][1] not in params or t.strip() != f"{{params.{ph[0][1]}}}":
            errs.append("threshold is a number above 0 and at most 1, or \"{params.<k>}\"")
    elif isinstance(t, bool) or not isinstance(t, (int, float)) or not 0 < t <= 1:
        errs.append("threshold is a number above 0 and at most 1, or \"{params.<k>}\"")
    for text, known in ((s.get("prompt", DEFAULT_PROMPT), DECIDE_PLACES), (q if isinstance(q, str) else "", PLACES[1:3])):
        if not isinstance(text, str):
            errs.append("prompt is text")
            continue
        for place, sub in placeholders(text):
            if place not in known:
                errs.append(f"unknown placeholder {{{place}}} (known here: {', '.join(known)})")
            elif place == "params" and (not sub or sub not in params):
                errs.append(f"{{params.{sub}}} isn't a declared param")
    return errs


def threshold_of(stage: dict, params: dict) -> float:
    """A decide stage's threshold, its param's value read as a number; ValueError when it isn't
    one above 0 and at most 1."""
    t = stage.get("threshold", DECIDE_AT)
    if isinstance(t, str):
        t = (params or {}).get(placeholders(t)[0][1])
    try:
        v = float(t)
    except (TypeError, ValueError):
        raise ValueError(f"threshold {t!r} isn't a number") from None
    if not 0 < v <= 1:
        raise ValueError(f"threshold {v:g} isn't above 0 and at most 1")
    return v


def settled(flow: dict) -> dict:
    """``flow`` with each code card's stage marked `kind: code`, as run.json keeps it: is_code read
    the card on every pass, so a card copied and edited past loading (a typo'd key, a body over
    cards.BODY_MAX) mid-run made a code item at review read as a report, and the driver's _take
    or wb run close discarded it, branch and all (#1470, 2026-11-26)."""
    flow = json.loads(json.dumps(flow))
    for s in stages(flow):
        if s.get("card") and s.get("kind") is None and is_code(s):
            s["kind"] = "code"
    return flow


def _card_tools(stage: dict) -> str | None:
    try:
        return cards.load(stage["card"]).tools
    except (RuntimeError, KeyError, TypeError):
        return None


def placeholders(text: str) -> list[tuple[str, str | None]]:
    return [(m.group(1), m.group(2)) for m in TEMPLATE.finditer(text or "") if m.group(1)]


def validate(flow) -> list[str]:
    """What makes ``flow`` unusable, [] when it can run. Refused: an unknown key or placeholder, a
    last stage that isn't `final`, a stage after a code stage but a report over its {diff}."""
    if not isinstance(flow, dict):
        return ["a flow is a JSON object"]
    errs = [f"unknown key {k!r} (a flow takes {', '.join(FLOW_KEYS)})" for k in flow if k not in FLOW_KEYS]
    if flow.get("v") != 1:
        errs.append('"v": 1 (this flow format\'s version) is missing')
    if not (isinstance(flow.get("name"), str) and RUN_RE.match(flow["name"])):
        errs.append("name: lowercase letters, digits and hyphens, at most 24")
    params = flow.get("params") or {}
    if not isinstance(params, dict):
        errs.append(f"params: an object, each param a type of {', '.join(PARAM_TYPES)} or {{type, …}}")
        params = {}
    for k, v in params.items():
        errs += [f"param {k}: {e}" for e in param_errors(v)]
    if "command" in flow:
        errs += command_errors(flow)
    if "from" in flow and not (isinstance(flow["from"], str) and re.fullmatch(r"[0-9a-f]{40}", flow["from"])):
        errs.append("from: the shipped flow's blob sha a copy came from (wb flow copy writes it)")
    for k in ("budget_usd", "budget_min"):
        if k in flow and flow[k] is not None and not (isinstance(flow[k], (int, float)) and flow[k] >= 0):
            errs.append(f"{k}: a number")
    if "context" in flow and not isinstance(flow["context"], str):
        errs.append("context: text")
    if "unattended" in flow and flow["unattended"] not in ("refuse", "fail"):  # #1710, permit.MODES
        errs.append("unattended: refuse or fail (what an ask nobody answers on the web app does)")
    st = stages(flow)
    if not st or len(st) != len(flow.get("stages") or ()):
        return errs + ["stages: a list of stage objects"]
    ids = [s.get("id") for s in st]
    for i, s in enumerate(st):
        sid = s.get("id")
        where = f"stage {sid or i + 1}"
        errs += [f"{where}: unknown key {k!r}" for k in s if k not in STAGE_KEYS]
        if not (isinstance(sid, str) and STAGE_RE.match(sid)):
            errs.append(f"{where}: id is a lowercase letter then letters or digits, at most 8")
        if ids.count(sid) > 1:
            errs.append(f"{where}: its id is used twice")
        before = ids[:i]
        if s.get("final"):
            if i != len(st) - 1:
                errs.append(f"{where}: final is the last stage")
            if any(k in s for k in ("card", "kind", "items", "split", "keep", "claude")):
                errs.append(f"{where}: the final stage is the orchestrator's: no card, items or keep")
            if "from" in s and s["from"] not in before:
                errs.append(f"{where}: from names an earlier stage")
            continue
        if s.get("claude"):
            if "from" not in s or s["from"] not in before:
                errs.append(f"{where}: a claude checkpoint takes the outputs of an earlier stage (from)")
            if any(k in s for k in ("card", "kind", "items")):
                errs.append(f"{where}: a claude checkpoint has no card or items: the orchestrator feeds it (wb run feed)")
            continue
        if is_decide(s):
            errs += [f"{where}: {e}" for e in decide_errors(s, i, st, params)]
            continue
        if ("items" in s) == ("from" in s):
            errs.append(f"{where}: items or from, one of them")
        if "from" in s and s["from"] not in before:
            errs.append(f"{where}: from names an earlier stage")
        if "split" in s and ("from" not in s or not isinstance(s["split"], str)):
            errs.append(f"{where}: split (a key of the earlier output) goes with from")
        if not s.get("card") and s.get("kind") != "code":
            errs.append(f"{where}: a card, or kind code")
        if s.get("card"):
            try:
                c = cards.load(s["card"])
            except RuntimeError as e:
                errs.append(f"{where}: {e}")
                c = None
        else:
            c = None
        if s.get("kind") not in (None, "code"):
            errs.append(f"{where}: kind is code, decide or absent")
        if c is not None and s.get("kind") == "code" and c.report:
            errs.append(f"{where}: kind code with a report card ({c.name})")
        if c is not None and c.profile:  # the door (2026-12-07): a run's items start with --run, which it refuses
            errs.append(f"{where}: card {c.name} is a door card (profile {c.profile}): the orchestrator starts "
                        f"one with wb start <task> --card {c.name}, never a flow's stage")
        code = is_code(s)
        if s.get("role") is not None and s["role"] not in (roles := named_roles()):  # #1625: the user's own too
            errs.append(f"{where}: role is one of {', '.join(roles)}")
        for r in [s.get("role")] + list(s.get("escalate") or [] if isinstance(s.get("escalate"), list) else []):
            # a generator role passed here, then every item ended null: the driver starts items with
            # --run, which a generator's start refuses (exit 2) (the media design's maps, 2026-12-02)
            if isinstance(r, str) and (gen := routes.generator_of(r)):
                errs.append(f"{where}: role {r} makes {gen[0]}s with engine {gen[1]}, and a run can't start a "
                            f"generator: run it outside the flow (wb start --role {r}, or wb {gen[0]} --role {r})")
        if s.get("flow", "pipeline") not in ("pipeline", "barrier"):
            errs.append(f"{where}: flow is pipeline or barrier")
        for k, top in (("batch", 50), ("attempts", ATTEMPTS_MAX), ("max_items", MAX_ITEMS)):
            v = s.get(k)
            if v is not None and not (isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= top):
                errs.append(f"{where}: {k} is a whole number from 1 to {top}")
        # a stage's questions: a text "50" passed here and past tighten's clamp (it reads ints), then
        # went to --ask-budget as was (the review, 2026-12-03)
        if (v := s.get("ask")) is not None and not (isinstance(v, int) and not isinstance(v, bool) and v >= 0):
            errs.append(f"{where}: ask is a whole number, 0 or more")
        if (s.get("batch") or 1) > 1 and s.get("flow") != "barrier":
            errs.append(f"{where}: a batch waits for all its inputs: flow barrier")
        if (s.get("batch") or 1) > 1 and code:
            errs.append(f"{where}: a code stage isn't batched")
        keep = s.get("keep")
        if keep is not None and not (isinstance(keep, dict) and isinstance(keep.get("path"), str)
                                     and isinstance(keep.get("in"), list) and set(keep) <= {"path", "in"}):
            errs.append(f"{where}: keep is {{path, in: [values]}}")
        if code and (keep or s.get("schema") or s.get("tools")):
            errs.append(f"{where}: a code stage has no schema, tools or keep")
        if not code and (s.get("test") or s.get("setup")):
            errs.append(f"{where}: a report stage has no test or setup")
        if not code:
            name = s.get("schema") or (c.schema if c else None)
            if not name:
                errs.append(f"{where}: a report stage needs a schema (its card's, or schema)")
            else:
                try:
                    cards.load_schema(name)
                except RuntimeError as e:
                    errs.append(f"{where}: {e}")
        if s.get("tools") not in (None, "read", "none"):
            errs.append(f"{where}: tools is read or none")
        if s.get("on_failure") not in (None, "checkpoint"):
            errs.append(f"{where}: on_failure is checkpoint or absent (null)")
        src = stage_by(flow, s["from"]) if isinstance(s.get("from"), str) else None
        over_code = src is not None and is_code(src) and not src.get("claude")
        compare = bool(s.get("compare"))
        if "compare" in s and s["compare"] is not True:
            errs.append(f"{where}: compare is true or absent")
        if compare and (code or not over_code or int(src.get("attempts") or 1) < 2):
            errs.append(f"{where}: compare is a report stage over a code stage with attempts of 2 or more")
        if compare and any(k in s for k in ("split", "batch", "attempts", "refix")):
            errs.append(f"{where}: a compare stage takes each item's attempts whole: no split, batch, attempts or refix")
        esc = s.get("escalate")
        if esc is not None:
            if not (isinstance(esc, list) and 1 <= len(esc) <= ESCALATE_MAX and all(r in named_roles() for r in esc)
                    and len(set(esc)) == len(esc)):
                errs.append(f"{where}: escalate is a list of 1 to {ESCALATE_MAX} distinct roles ({', '.join(named_roles())})")
            elif not code or s.get("claude"):
                errs.append(f"{where}: escalate goes on a code stage")
        refix = s.get("refix")
        if refix is not None:
            if not (isinstance(refix, dict) and isinstance(refix.get("path"), str) and set(refix) <= {"path", "max"}
                    and isinstance(refix.get("max", 1), int) and 1 <= refix.get("max", 1) <= REFIX_MAX):
                errs.append(f"{where}: refix is {{path, max: 1 to {REFIX_MAX}}}")
            elif not over_code or code:
                errs.append(f"{where}: refix goes on a report stage over a code stage's diff")
        prompt = s.get("prompt", DEFAULT_PROMPT)
        if not isinstance(prompt, str):
            errs.append(f"{where}: prompt is text")
            prompt = ""
        for place, sub in placeholders(prompt):
            if place not in PLACES:
                errs.append(f"{where}: unknown placeholder {{{place}}} (known: {', '.join(PLACES)})")
            elif place == "params" and (not sub or sub not in params):
                errs.append(f"{where}: {{params.{sub}}} isn't a declared param")
            elif place in CODE_PLACES and not over_code:
                errs.append(f"{where}: {{{place}}} needs from a code stage")
            elif place == "diffs" and not compare:
                errs.append(f"{where}: {{diffs}} is a compare stage's (compare: true)")
            elif place in CODE_PLACES and compare:
                errs.append(f"{where}: a compare stage reads {{diffs}}, every attempt's, not {{{place}}}")
            elif place != "item" and place != "params" and sub:
                errs.append(f"{where}: {{{place}.{sub}}}: only item and params take a key")
        items = s.get("items")
        if "unless_exists" in s:
            errs += [f"{where}: {e}" for e in unless_errors(s, params)]
        if isinstance(items, str):
            ph = placeholders(items)
            if len(ph) != 1 or ph[0][0] != "params" or ph[0][1] not in params or items.strip() != f"{{params.{ph[0][1]}}}":
                errs.append(f"{where}: items is a list, or \"{{params.<a list param>}}\"")
            elif (t := param_type(params[ph[0][1]])) not in LIST_PARAMS:
                errs.append(f"{where}: items {{params.{ph[0][1]}}} is a {t} param: items need a list "
                            f"({', '.join(LIST_PARAMS)})")
        elif items is not None and not isinstance(items, list):
            errs.append(f"{where}: items is a list, or \"{{params.<a list param>}}\"")
        # after a code stage, only a report over a code stage's {diff}, or the final: code waits
        # at review for Claude, and nothing may build on code Claude hasn't accepted
        if any(is_code(t) and not t.get("claude") for t in st[:i]) and (code or not over_code
                                                                      or ("{diffs}" if compare else "{diff}") not in prompt):
            errs.append(f"{where}: after a code stage comes only a report over its {{diff}} (a compare "
                        "stage's {{diffs}}), or final")
    if st and not st[-1].get("final"):
        errs.append("the last stage is final: the orchestrator's, which has the final say")
    return errs


def param_decl(v) -> dict:
    """A param's declaration as an object: a bare type ("list") is {"type": "list"}."""
    return {"type": v} if isinstance(v, str) else dict(v) if isinstance(v, dict) else {}


def param_type(v) -> str:
    return str(param_decl(v).get("type") or "")


def param_errors(v) -> list[str]:
    """What is wrong with one param's declaration, [] when nothing."""
    d = param_decl(v)
    t = d.get("type")
    if t not in PARAM_TYPES:
        return [f"a type of {', '.join(PARAM_TYPES)}, alone or as {{type, {', '.join(PARAM_KEYS[1:])}}}"]
    errs = [f"unknown key {k!r} (a param takes {', '.join(PARAM_KEYS)})" for k in d if k not in PARAM_KEYS]
    if "description" in d and not isinstance(d["description"], str):
        errs.append("description is text")
    if "optional" in d and not isinstance(d["optional"], bool):
        errs.append("optional is true or false")
    ch = d.get("choices")
    if ch is not None:
        kind = int if t == "int" else str
        if t not in ("string", "int") or not (isinstance(ch, list) and ch and all(
                isinstance(c, kind) and not isinstance(c, bool) for c in ch)):
            errs.append("choices is a list of strings for a string param, of whole numbers for an int")
            ch = None
    if "default" in d:
        dv = d["default"]
        ok = {"int": isinstance(dv, int) and not isinstance(dv, bool), "list": isinstance(dv, list), "json": True,
              "files": isinstance(dv, str) or isinstance(dv, list) and all(isinstance(x, str) for x in dv)
              }.get(t, isinstance(dv, str))
        if not ok:
            errs.append(f"default is a {t}" + (" (a pathspec, or a list of them)" if t == "files" else ""))
        elif ch and dv not in ch:
            errs.append(f"default {dv!r} isn't one of its choices")
    return errs


def command_errors(flow: dict) -> list[str]:
    """A flow's `command` (#1295): one lowercase word, none of wb's (`workbench*`, `deepmode`) or
    the hosts' own, and no other flow's (the user's or a shipped one of another name)."""
    c = flow.get("command")
    if not (isinstance(c, str) and COMMAND_RE.match(c)):
        return ["command: one lowercase word (letters, digits, hyphens; at most 32), without its /"]
    if c.startswith("workbench") or c in RESERVED_COMMANDS:
        return [f"command /{c} is {'Workbench' if c.startswith('workbench') or c == 'deepmode' else 'a host'}'s own: "
                "name it otherwise"]
    other = next((n for n, cmd in _commands_on_disk() if cmd == c and n != flow.get("name")), None)
    return [f"command /{c} is flow {other}'s already"] if other else []


def _commands_on_disk() -> list[tuple[str, str]]:
    """(flow name, command) of the user's and the shipped flows that set one, the user's shadowing
    the shipped (read, never validated: validate calls this)."""
    out = []
    for name, _, _ in flow_names():
        try:
            c = json.loads(flow_path(name).read_text(encoding="utf-8")).get("command")
        except (OSError, ValueError, AttributeError, UnicodeDecodeError) as e:
            _say_unread(f"{name}.json", e)
            continue
        if isinstance(c, str):
            out.append((name, c))
    return out


def files_param(stage: dict, params: dict) -> str | None:
    """The `files` param a stage's items come from (`items: "{params.<it>}"`), else None."""
    items = stage.get("items")
    if not isinstance(items, str):
        return None
    ph = placeholders(items)
    k = ph[0][1] if len(ph) == 1 and ph[0][0] == "params" else None
    return k if k in params and param_type(params[k]) == "files" else None


def unless_errors(stage: dict, params: dict) -> list[str]:
    """A stage's `unless_exists` (#1295): a path template on a stage fed by a `files` param, its
    places the item's own keys and the flow's params."""
    tpl = stage.get("unless_exists")
    if not (isinstance(tpl, str) and tpl.strip()):
        return ["unless_exists is a path template (`tests/{item.stem}_test.py`)"]
    if files_param(stage, params) is None:
        return ["unless_exists goes on a stage whose items are a files param (\"{params.<files>}\")"]
    if (stage.get("batch") or 1) > 1:
        return ["unless_exists checks one file per item: no batch"]
    errs = []
    for place, sub in placeholders(tpl):
        if place == "item" and sub in FILE_KEYS:
            continue
        if place == "params" and sub in params:
            continue
        errs.append(f"unless_exists: {{{place}{'.' + sub if sub else ''}}} isn't one of "
                    f"{', '.join('{item.' + k + '}' for k in FILE_KEYS)} or a declared {{params.<k>}}")
    return errs


def unless_path(stage: dict, item, params: dict) -> str:
    """The path a stage's `unless_exists` names for ``item``, normalized (`./x` is `x`)."""
    import posixpath
    return posixpath.normpath(render(stage["unless_exists"], {"item": item, "params": params}))


def existing(flow: dict, params: dict, repo: Path, base: str) -> dict:
    """{stage id: [paths]}: for each stage with `unless_exists`, the paths its items name that
    exist at ``base``, found once at the start (run.json `exists`); its items there are
    not_run, `exists at base: <path>` (state)."""
    out = {}
    for s in stages(flow):
        if s.get("unless_exists") and (k := files_param(s, flow.get("params") or {})):
            at = gitops.paths_at(repo, base)
            hits = sorted({p for it in params.get(k) or () if (p := unless_path(s, it, params)) in at})
            if hits:
                out[s["id"]] = hits
    return out


def file_item(path: str) -> dict:
    """A `files` param's item: the file's path from the repo's root, its name, stem and directory
    (`.` at the root)."""
    name = path.rsplit("/", 1)[-1]
    stem = name.rsplit(".", 1)[0] if "." in name.lstrip(".") else name
    return {"file": path, "name": name, "stem": stem, "dir": path.rsplit("/", 1)[0] if "/" in path else "."}


def _one_param(t: str, v, repo: Path | None, base: str | None):
    """One param's value from its text (--param's, or a default's) by its type."""
    if t == "int":
        return v if isinstance(v, int) else int(v)
    if t == "list":
        if isinstance(v, list):
            return v
        out = json.loads(v) if v.strip().startswith("[") else [x.strip() for x in v.split(",") if x.strip()]
        if not isinstance(out, list):
            raise ValueError("not a list")
        return out
    if t == "json":
        return json.loads(v) if isinstance(v, str) else v
    if t == "file":
        return Path(v).expanduser().read_text(encoding="utf-8")[:CUTS["item"]]
    if t == "files":
        specs = v if isinstance(v, list) else (json.loads(v) if v.strip().startswith("[")
                                               else [x.strip() for x in v.split(",") if x.strip()])
        if not specs or not all(isinstance(x, str) and x for x in specs):
            raise ValueError("a pathspec, or several comma separated")
        if repo is None or not base:
            raise ValueError("no repository to match it in")
        try:
            found = gitops.files_at(repo, base, specs)
        except gitops.GitError as e:
            raise ValueError(str(e).splitlines()[-1][:300]) from None
        if not found:
            raise ValueError(f"{', '.join(specs)} matches no file committed at {base[:12]}")
        if len(found) > FILES_MAX:
            raise ValueError(f"{', '.join(specs)} matches {len(found):,} files, over {FILES_MAX:,}: narrow it")
        return [file_item(f) for f in found]
    if t == "runs":
        return [f["result"] for f in report_of(v)["final"]]
    return v if isinstance(v, str) else str(v)


def parse_params(flow: dict, given: list[str], repo: Path | None = None, base: str | None = None,
                 confine: Path | None = None) -> dict:
    """--param k=v, each by its declared type; RuntimeError with why. A list is JSON or comma
    separated; a file is read (16 KB); files is a pathspec matched at ``base`` in ``repo``
    (committed files only, each an item {file, name, stem, dir}); runs is an earlier run's final
    results. One left out takes its `default`, or stays absent when `optional`. With ``confine``
    (a repo's flow: the run's repo), a `file` default is read from inside it only, symlinks
    followed first: a committed `notes.txt -> ~/.aws/credentials`, or a relative default read from
    the orchestrator's cwd, put a file from outside the repo in every spec (the review, 2026-12-03)."""
    decl = {k: param_decl(v) for k, v in (flow.get("params") or {}).items()}
    out = {}
    for kv in given or ():
        k, sep, v = kv.partition("=")
        if not sep or k not in decl:
            raise RuntimeError(f"--param {kv!r}: the flow takes {', '.join(decl) or 'no params'} (k=v)")
        out[k] = v
    typed = set()  # a default is its value already (validate checked it), but a path or a run to read
    for k, d in decl.items():
        if k not in out and "default" in d:
            out[k] = d["default"]
            if d["type"] in ("string", "int", "list", "json"):
                typed.add(k)
            elif d["type"] == "file" and confine is not None:
                inside = (confine / str(d["default"])).resolve()
                if not _inside(inside, confine):
                    raise RuntimeError(f"param {k}: default {d['default']!r} is outside the repo: a repo's flow "
                                       f"reads only its own files (--param {k}=<file> passes one)")
                out[k] = str(inside)
    for k in list(out):
        t = decl[k]["type"]
        try:
            out[k] = out[k] if k in typed else _one_param(t, out[k], repo, base)
        except (ValueError, TypeError, OSError, RuntimeError, UnicodeDecodeError) as e:
            raise RuntimeError(f"--param {k}: a {t} ({e})") from None
        ch = decl[k].get("choices")
        if ch and out[k] not in ch:
            raise RuntimeError(f"--param {k}: one of {', '.join(map(str, ch))}, not {out[k]!r}")
    missing = [k for k, d in decl.items() if k not in out and not d.get("optional")]
    if missing:
        need = ", ".join(f"{k}=<{decl[k]['type']}>" for k in missing)
        raise RuntimeError(f"the flow needs --param {need}")
    return out


def parse_args(flow: dict, raw: str) -> list[str]:
    """A slash command's arguments (#1295) as --param words, for both hosts (they pass the line
    as typed: `wb run start --args`): a flow with one param takes the whole line as it; otherwise
    `k=v` words, shell quoted (`area="a b"`). RuntimeError with why."""
    import shlex
    decl = list((flow.get("params") or {}).keys())
    raw = (raw or "").strip()
    if not raw:
        return []
    if not decl:
        raise RuntimeError(f"flow {flow.get('name')} takes no arguments")
    if len(decl) == 1:  # the whole line, a leading `<k>=` of its own dropped
        return [f"{decl[0]}={raw.removeprefix(decl[0] + '=')}"]
    try:
        words = shlex.split(raw)
    except ValueError as e:
        raise RuntimeError(f"the arguments: {e}") from None
    bad = [w for w in words if "=" not in w or w.split("=", 1)[0] not in decl]
    if bad:
        raise RuntimeError(f"{bad[0]!r}: the arguments are k=v words, k one of {', '.join(decl)}")
    return words


def _text(v, cut: int) -> str:
    """A value as a spec carries it: text as it is; an object or a list as JSON in a fence (an
    agent's output is data, never instructions); cut at ``cut`` characters, said."""
    s = v if isinstance(v, str) else "```json\n" + json.dumps(v, indent=1, ensure_ascii=False) + "\n```"
    return s if len(s) <= cut else s[:cut] + f"\n[… {len(s) - cut:,} characters cut]"


def render(text: str, ctx: dict) -> str:
    """A stage's prompt with its placeholders filled; `{{` and `}}` are braces."""
    def one(m):
        tok = m.group(0)
        if tok in ("{{", "}}"):
            return tok[0]
        place, sub = m.group(1), m.group(2)
        if place == "item":
            v = ctx.get("item")
            if sub:
                v = v.get(sub, "") if isinstance(v, dict) else ""
            return _text(v if v is not None else "", CUTS["item"])
        if place == "params":
            return _text((ctx.get("params") or {}).get(sub, ""), CUTS["item"])
        if place in CUTS:
            return _text(ctx.get(place) or "", CUTS[place])
        return str(ctx.get(place) or "")  # {diffs} cut each attempt's share already
    return TEMPLATE.sub(one, text)


def get_path(obj, path: str):
    """``obj``'s value at a dotted ``path`` (`verdict`, `review.must_fix`), None when absent."""
    for part in path.split("."):
        obj = obj.get(part) if isinstance(obj, dict) else None
    return obj


def stage_schema(stage: dict) -> dict | None:
    """A report stage's schema, its own or its card's; None when it can't be read now."""
    name = stage.get("schema")
    if not name and stage.get("card"):
        try:
            name = cards.load(stage["card"]).schema
        except RuntimeError:
            return None
    try:
        return cards.load_schema(name) if name else None
    except RuntimeError:
        return None


def answers_key(doc: dict | None) -> str | None:
    """The key of a schema's answer list, one entry per input by `id` (judgments' `judgments`,
    triage's `items`): its first top-level array of objects that require an `id`. None: no list
    answers by id, and a batch's coverage isn't checked."""
    props = (doc or {}).get("properties")
    for k, sub in (props.items() if isinstance(props, dict) else ()):
        items = sub.get("items") if isinstance(sub, dict) and sub.get("type") == "array" else None
        if isinstance(items, dict) and "id" in (items.get("required") or ()):
            return k
    return None


def batch_schema(stage: dict, ids: list[str]) -> dict | None:
    """The stage's schema for one batch: its answer list exactly ``ids`` long, each `id` one of
    them, so an invented, missing or extra id gets the runner's one repair round (SCHEMA_FIX). None
    when the schema answers by no id."""
    doc = stage_schema(stage)
    key = answers_key(doc)
    if key is None:
        return None
    doc = json.loads(json.dumps(doc))
    arr = doc["properties"][key]
    arr["minItems"] = arr["maxItems"] = len(ids)
    arr["items"].setdefault("properties", {})["id"] = {"type": "string", "enum": list(ids)}
    return doc


def compare_schema(stage: dict, labels: list[str]) -> dict | None:
    """A compare item's schema: its `best` one of the attempts' labels, each of `ranking` too, so an
    attempt it was never shown is asked again once. None when the schema names neither."""
    doc = stage_schema(stage)
    props = (doc or {}).get("properties")
    if not isinstance(props, dict) or not any(isinstance(props.get(k), dict) for k in ("best", "ranking")):
        return None
    doc = json.loads(json.dumps(doc))
    if isinstance(doc["properties"].get("best"), dict):
        doc["properties"]["best"]["enum"] = list(labels)
    rank = doc["properties"].get("ranking")
    if isinstance(rank, dict) and isinstance(rank.get("items"), dict):
        rank["items"]["enum"] = list(labels)
        rank["maxItems"] = len(labels)
    return doc


def unanswered(stage: dict, it: "Item") -> list[str]:
    """A batch item's member ids its result answered nothing for (a duplicate took a place, or the
    schema answers by no `id`-enum of the batch's): each goes under not_run as unjudged, never
    dropped (#1278's no silent caps; the lenses and triage flows lost them, #1134's study)."""
    if not it.members or it.state != "done" or not isinstance(it.output, dict):
        return []
    key = answers_key(stage_schema(stage))
    if key is None:
        return []
    got = {a.get("id") for a in it.output.get(key) or () if isinstance(a, dict)}
    return [k for k, _ in it.members if k not in got]


# --- a run -------------------------------------------------------------------------------------

def runs_dir() -> Path:
    return store.home() / "runs"


def run_dir(name: str) -> Path:
    return runs_dir() / name


def taken(name: str) -> str | None:
    """Why ``name`` can't be a run: a run (open, or archived by wb gc) or a task has it. A run and
    a task never share a name, in either direction: a run's items are its tasks' prefix."""
    if (run_dir(name) / "run.json").exists() or (runs_dir() / ARCHIVE / name).exists():
        return f"run {name!r} exists: run names are never reused"
    if store.Task(name).exists or (store.archive_dir() / name).exists():
        return f"a task is named {name!r}: a run takes a name of its own"
    return None


def all_runs() -> list[str]:
    d = runs_dir()
    return sorted(p.name for p in d.iterdir() if (p / "run.json").is_file()) if d.is_dir() else []


@dataclass
class Item:
    stage: str
    key: str
    input: object = None
    n: int | None = None
    task: str | None = None
    state: str = "pending"  # pending, running, done, filtered, superseded, null, not_run
    why: str = ""
    output: object = None
    src: str | None = None  # the key of the item it came from (the trail)
    members: list | None = None  # a batch's [(key, value)], each value carrying its key as `id`
    reviews: dict | None = None  # a compare item's: each attempt's review, by its key (#1504)


def member(key: str, v) -> dict:
    """A batch member as its batch item carries it: its key as `id`, which the judge answers by
    (the finder's card asks for no id, so a judge given none invented them), an object's own keys
    after it, anything else under `item`."""
    if isinstance(v, dict):
        return {"id": key, **{k: x for k, x in v.items() if k != "id"}}
    return {"id": key, "item": v}


class Run:
    def __init__(self, name: str):
        self.name = name
        self.dir = run_dir(name)

    @property
    def exists(self) -> bool:
        return (self.dir / "run.json").is_file()

    @property
    def spec(self) -> dict:
        return store.read_json(self.dir / "run.json", {})

    @property
    def flow(self) -> dict:
        return self.spec.get("flow") or {}

    @property
    def status(self) -> dict:
        return store.read_json(self.dir / "status.json", {})

    def set_status(self, **fields) -> dict:
        with store.locked(store.task_lock(self.name, "runstatus")):
            st = self.status
            was = st.get("phase")
            st.update(fields, updated_at=store.now())
            store.write_json(self.dir / "status.json", st)
        self._say_phase(was, fields)
        return st

    def set_status_if(self, check, **fields) -> dict | None:
        with store.locked(store.task_lock(self.name, "runstatus")):
            st = self.status
            if not check(st):
                return None
            was = st.get("phase")
            st.update(fields, updated_at=store.now())
            store.write_json(self.dir / "status.json", st)
        self._say_phase(was, fields)
        return st

    def _say_phase(self, was, fields: dict) -> None:
        """The run's phase, when a status write changed it, in the operator's log (NORMAL): every
        one passes here, whoever wrote it (the driver, wb run stop, resume or close, a runner at
        the run's budget). Said once the status lock is free, so a slow disk under the log holds
        up no one waiting on it; its `cause` (an item's checkpoint) and wb's own word for the why
        (_why_word), never the why. The first phase of a new run is cmd_start's line."""
        new = fields.get("phase")
        if new is None or was is None or new == was:
            return
        console.say("run", f"phase {new}", run=self.name, was=was, cause=fields.get("cause"),
                    because=_why_word(fields.get("why")))

    def amend(self, **fields) -> dict:
        """run.json's budgets and switches, changed under the run's status lock."""
        with store.locked(store.task_lock(self.name, "runstatus")):
            spec = self.spec
            spec.update(fields)
            store.write_json(self.dir / "run.json", spec)
            return spec

    def journal(self) -> list[dict]:
        return [r for r in store.read_jsonl(self.dir / "journal.jsonl")[0] if isinstance(r, dict)]

    def log(self, **row) -> None:
        store.append_jsonl(self.dir / "journal.jsonl", {"ts": store.now(), **row})
        _say_row(self.name, row)  # the operator's log, beside the journal: never a row of its own

    def task_name(self, stage: str, n: int) -> str:
        return f"{self.name}-{stage}-{n}"

    def output_file(self, stage: str, n: int) -> Path:
        return self.dir / "outputs" / f"{stage}-{n}.json"

    @property
    def acked(self) -> float:
        try:
            v = float((self.dir / "acked").read_text() or 0)
        except (OSError, ValueError):
            return 0.0
        return v if math.isfinite(v) else 0.0

    def claim_ack(self, ts: float) -> bool:
        """The run's notice mark up to ``ts`` unless there already (wb ack --run, wb wait)."""
        with store.locked(store.task_lock(self.name, "runack")):
            if self.acked >= ts:
                return False
            store.replace_bytes(self.dir / "acked", str(ts).encode())
            return True

    def release_ack(self, back: float, mine: float) -> bool:
        """The mark back to ``back`` only while it is still ``mine`` (wb ack --run <run> <back> --if
        <mine>): a host's wake the engine dropped, as cli.release_ack is a task's (#786)."""
        with store.locked(store.task_lock(self.name, "runack")):
            if self.acked != mine:
                return False
            store.replace_bytes(self.dir / "acked", str(back).encode())
            return True

    def notify(self, kind: str, text: str, **extra) -> dict:
        """A run notice in the global notify.jsonl, `{ts, run, kind, phase, text}`: the one wake
        Claude gets for a run's checkpoint, pause, stop, failure or end, its text the wake whole (it
        opens `[workbench] Run `<run>``, spend.RUN_WAKE's), so a host relays it as it is; `phase`
        (NOTICE_PHASE) the run's while it is still true. Journaled too."""
        text = f"{spend.RUN_WAKE_OPENING} `{self.name}` {HEADLINE[kind]}: {text}"
        row = store.append_jsonl(store.home() / "notify.jsonl",
                                 {"ts": store.now(), "run": self.name, "kind": kind, "phase": NOTICE_PHASE[kind],
                                  "text": text, **extra},
                                 after=self.acked)
        self.log(kind="notice", notice=kind, at=row["ts"])
        return row

    def open(self) -> bool:
        return self.status.get("phase") in OPEN


def item_open(spec: dict) -> bool:
    """Whether a task's notices go to its run's driver (store.Task.notify): its run is open and
    its driver alive to take them. A driver killed (a reboot, a kill) left the run open until a
    wb run status reaped it, which no host runs: every item notice went to a file nobody read, a
    code item's stuck or failed too (the review of #1278, 2026-11-25). Claude has them then."""
    run = spec.get("run")
    if not (isinstance(run, str) and RUN_RE.match(run)):
        return False
    r = Run(run)
    return r.open() and driver_alive(r)


# --- the state: every item, from the flow, the journal and the tasks ---------------------------

def _items_of(stage: dict, run: Run, params: dict) -> list:
    """A stage's items; RuntimeError naming the param when its value is no list (a json param's
    object or string), never list() of it: one task per character or key (#1601, 2026-11-27)."""
    items = stage.get("items")
    if isinstance(items, str):
        k = placeholders(items)[0][1]
        items = (params or {}).get(k)
        if items is not None and not isinstance(items, list):
            raise RuntimeError(f"stage {stage.get('id')}: items {{params.{k}}} holds a "
                               f"{type(items).__name__}, not a list")
    return list(items or [])


def _refixes(rows: list) -> dict:
    """(stage, src key) -> the journal's refix rows in order, less each one a `refix_cancelled`
    row (its stage, src and review `key`) took back. A refix is journalled before its wb feedback,
    as an item before its wb start (_start): written after, a driver that died between the two
    (wb run stop's SIGTERM, an update, a kill) left the refix sent and unjournalled, so the review
    sent the same must_fix again once the coder's round reached review, a second paid round past
    refix's max (#1801, 2026-12-04)."""
    out: dict = {}
    for r in rows:
        if r.get("kind") == "refix":
            out.setdefault((r.get("stage"), r.get("src")), []).append(r)
        elif r.get("kind") == "refix_cancelled":
            got = out.get((r.get("stage"), r.get("src"))) or []
            for i in range(len(got) - 1, -1, -1):
                if got[i].get("key") == r.get("key"):
                    del got[i]
                    break
    return out


def _refix_fed(row: dict) -> bool:
    """Whether the wb feedback a `refix` row announced reached its coder: its round past the one
    reviewed (wb feedback writes round n + 1 to a task in review before it spawns the runner)."""
    return (store.Task(str(row.get("task"))).status.get("round") or 0) > (row.get("round") or 0)


def _resume_reached(name: str, since: float, until: float | None = None) -> bool:
    """Whether a wb resume of task ``name`` ran at or after ``since`` (and before ``until``, the
    next `resuming` row's, whose own resume is that row's): its `resumed` event (cli._resume
    writes one each time, before it spawns the runner)."""
    t = store.Task(name)
    if not t.exists:
        return False
    return any(isinstance(e, dict) and e.get("kind") == "resumed" and (e.get("ts") or 0) >= since
               and (until is None or (e.get("ts") or 0) < until)
               for e in store.read_jsonl(t.dir / "events.jsonl")[0])


def _settled(rows: list) -> list:
    """The journal with each `resuming` row settled: the `resumed` or `held` row after it ends
    it; one with neither (the driver died around its wb resume) is a `resumed` ok row if the
    task's events say that resume ran, and nothing if they don't. Journalled only after wb
    resume, a resume made by a driver that then died was never counted, so a second stop from
    outside resumed it again, a paid round, where it is Claude's checkpoint (#1801, 2026-12-04);
    counted unseen, one that never ran would end wb run stop's hold, and the next tick took the
    report item as null (#1612). Only a dead driver's row reads the task's events. A dead
    driver's row is settled by the next `resuming` of its task too, on the events before that
    row: overwritten, it was dropped once wb run resume took the task up again, and the driver's
    resume, uncounted, came back as a third (the review of #1801, 2026-12-04)."""
    out: list = []
    pending: dict = {}  # task -> index in out of its `resuming` row

    def adopt(i: int, until: float | None) -> None:
        r = out[i]
        out[i] = {**r, "kind": "resumed", "ok": True, "why": "adopted"} \
            if _resume_reached(str(r.get("task")), r.get("ts") or 0, until) else None

    for r in rows:
        if r.get("kind") == "resuming" and r.get("task") in pending:
            adopt(pending.pop(r.get("task")), r.get("ts") or 0)
        if r.get("kind") == "resuming":
            pending[r.get("task")] = len(out)
        elif r.get("kind") in ("resumed", "held") and r.get("task") in pending:
            out[pending.pop(r.get("task"))] = None
        out.append(r)
    for i in pending.values():
        adopt(i, None)
    return [r for r in out if r is not None]


def state(run: Run) -> dict:
    """{stage id: [Item, …]} in the flow's order, each item's state from the journal and its
    task; a barrier stage whose inputs aren't all in yet has None."""
    spec = run.spec
    flow, params = spec.get("flow") or {}, spec.get("params") or {}
    rows = _settled(run.journal())
    started = {}   # (stage, key) -> journal row
    final = {}     # (stage, key) -> (state, why)
    refixes = _refixes(rows)  # (stage, src key) -> [refix rows], a cancelled one left out (#1801)
    fed = {}
    escalated = set()  # (code stage, key): a review's asks left past refix's max sent it on (_take)
    run_stopped = set()  # tasks wb run stop stopped, not resumed since (_run_stopped, _live's, #1612)
    for r in rows:
        k = (r.get("stage"), r.get("key"))
        if r.get("kind") == "item":
            started[k] = r
            final.pop(k, None)
        elif r.get("kind") == "retry":
            started.pop(k, None)
            final.pop(k, None)
        elif r.get("kind") in ("output", "null", "not_run"):
            final[k] = (r.get("state") or r["kind"], r.get("why") or "")
        elif r.get("kind") == "fed":
            fed[r.get("stage")] = r
        elif r.get("kind") == "escalate":  # the trigger; "escalated" is the next role's start
            escalated.add((r.get("stage"), r.get("key")))
        elif r.get("kind") == "resumed" and r.get("ok"):  # a refused one ends no hold (#1623)
            run_stopped.discard(r.get("task"))
        elif r.get("kind") == "stopped":
            run_stopped.add(r.get("task"))
    skipped = set(spec.get("skip") or ())
    driven = run.status.get("phase") in OPEN  # _live's: what follows may still start
    out: dict = {}
    complete: dict = {}
    for s in stages(flow):
        sid = s["id"]
        if s.get("final"):
            out[sid] = []
            complete[sid] = all(complete.values())
            continue
        if s.get("claude"):
            src = s["from"]
            if not complete.get(src):
                out[sid], complete[sid] = None, False
                continue
            feed = fed.get(sid)
            if feed is None:
                out[sid], complete[sid] = None, False
                continue
            got = store.read_json(run.dir / "inbox" / f"{sid}-feed", [])
            out[sid] = [Item(sid, str(i + 1), v, state="done", output=v) for i, v in enumerate(got)]
            complete[sid] = True
            continue
        inputs: list = []
        groups: dict = {}  # a batch's or a compare item's members, by its key
        reviewed: dict = {}  # a compare item's attempts' reviews, by its key
        if "items" in s:
            inputs = [(str(i + 1), v, None) for i, v in enumerate(_items_of(s, run, params))]
            ready = True
        else:
            src = s["from"]
            src_items = out.get(src)
            barrier = s.get("flow") == "barrier"
            ready = bool(complete.get(src)) or not barrier
            if not ready or src_items is None:
                out[sid], complete[sid] = None, False
                continue
            code_src = is_code(stage_by(flow, src) or {})
            if s.get("compare") and code_src:  # each item's attempts whole, once all of them ended
                # and their reviews (an earlier report stage over the same code stage) too, which
                # its {diffs} carries: best-of paid for a review per attempt that reached neither
                # the chooser nor Claude (#1504, 2026-11-26)
                revs = [out.get(r["id"]) for r in stages(flow) if r["id"] in out and r.get("from") == src
                        and not (is_code(r) or r.get("compare") or r.get("final") or r.get("claude"))]
                of: dict = {}
                for r in revs:
                    for i in r or ():
                        of.setdefault(i.src, []).append(i)
                by_item: dict = {}
                for it in src_items:
                    by_item.setdefault(it.key.rsplit("#a", 1)[0], []).append(it)
                for base, its in by_item.items():
                    if all(i.state not in ("pending", "running", "waiting") for i in its) and None not in revs \
                            and all(x.state not in ("pending", "running", "waiting") for i in its for x in of.get(i.key, ())):
                        groups[base] = [(i.key, i.output) for i in its if i.state == "done"]
                        reviewed[base] = {i.key: x.output for i in its for x in of.get(i.key, ()) if x.state == "done"}
                        inputs.append((base, [v for _, v in groups[base]], None))
                src_items = []
            for it in src_items:
                if s.get("refix") and code_src:
                    fixes = refixes.get((sid, it.key)) or []
                    c = len(fixes)
                    if it.state != "done" and not c:
                        continue
                    for j in range(c):  # the earlier reviews, superseded
                        inputs.append((it.key + (f"~r{j}" if j else ""), None, it.key))
                    if it.state == "null":
                        continue  # the coder ended without a change: nothing more to review
                    # back to the coder: its next review waits for the round after the refix's
                    held = it.state != "done" or (c and (store.Task(it.task).status.get("round") or 0)
                                                  <= fixes[-1].get("round", 0))
                    inputs.append((it.key + (f"~r{c}" if c else ""), WAITING if held else it.output, it.key))
                    continue
                if it.state != "done":
                    continue
                if s.get("split"):
                    parts = get_path(it.output, s["split"])
                    for j, v in enumerate(parts if isinstance(parts, list) else []):
                        inputs.append((f"{it.key}.{j + 1}", v, it.key))
                else:
                    inputs.append((it.key, it.output, it.key))
        attempts = int(s.get("attempts") or 1)
        if attempts > 1:
            inputs = [(f"{k}#a{a}", v, src) for k, v, src in inputs for a in range(1, attempts + 1)]
        batch = int(s.get("batch") or 1)
        if batch > 1:
            for i in range(0, len(inputs), batch):
                groups[f"b{i // batch + 1}"] = [(k, member(k, v)) for k, v, _ in inputs[i:i + batch]]
            inputs = [(key, [v for _, v in ms], None) for key, ms in groups.items()]
        cap = int(s.get("max_items") or MAX_ITEMS)
        esc = (s.get("escalate") or []) if is_code(s) else []
        there = set((spec.get("exists") or {}).get(sid) or ()) if s.get("unless_exists") else set()
        items = []
        # the cap counts distinct items: a refix's reviews of one change (`1`, `1~r1`, …) are one,
        # as an escalation's `#eN` is, and unless_exists's skips are none. Counted by index, a large
        # fix run's refixes pushed a review already running past the cap, its result dropped (#1484,
        # 2026-11-26)
        idx, counted = -1, set()
        while (idx := idx + 1) < len(inputs):
            key, v, src = inputs[idx]
            one = re.sub(r"~r\d+", "", key)
            it = Item(sid, key, v, src=src, members=groups.get(key), reviews=reviewed.get(key))
            row = started.get((sid, key))
            if row:
                it.n, it.task = row.get("n"), row.get("task")
            hit = unless_path(s, v, params) if there and not row else None
            if (sid, key) in final:
                it.state, it.why = final[(sid, key)]
                if it.n is not None and it.state in ("done", "filtered", "superseded"):
                    it.output = (store.read_json(run.output_file(sid, it.n), {}) or {}).get("result")
                elif is_decide(s) and it.state == "done":  # passed on as it came
                    it.output = v
            elif hit in there:
                it.state, it.why = "not_run", f"exists at base: {hit}"
            elif sid in skipped and not row:
                it.state, it.why = "not_run", "skipped (wb run amend --skip)"
            elif sid in skipped and it.task and _stopped_at_skip(it.task):
                it.state, it.why = "not_run", SKIP_STOPPED
            elif s.get("compare") and len(it.members or ()) < 2:
                it.state, it.why = "not_run", (f"{len(it.members or ())} of its attempts reached review: "
                                               "nothing to compare (wb run report names the rest)")
            elif not row and "#e" not in key and one not in counted and len(counted) >= cap:
                it.state, it.why = "not_run", f"past the stage's max_items ({cap})"  # never one started
            elif v is WAITING:
                it.state, it.input = "waiting", None
            elif it.task:
                it.state, it.why, it.output = _live(s, it, driven,
                                                    run_stopped=it.task in run_stopped)
            if "#e" not in key and hit not in there:
                counted.add(one)
            items.append(it)
            # stuck, failed, or its review's asks left past refix's max: the next role tries it
            # from the base (#1134's study: escalating attempts across roles)
            if esc and escalation(key) < len(esc) and (it.state == "null" or (sid, key) in escalated):
                inputs.append((escalation_key(key, escalation(key) + 1), v, src))
        out[sid] = items
        complete[sid] = ready and ("items" in s or complete.get(s.get("from"), False)) \
            and all(i.state not in ("pending", "running", "waiting") for i in items)
    out["_complete"] = complete
    return out


TAKEN_OVER = "taken over (wb takeover): the orchestrator's to finish, not the run's"
SKIP_STOPPED = "stopped mid-run (wb run amend --skip)"


def _stopped_at_skip(name: str) -> bool:
    """Whether a started item of a skipped stage is stopped (wb stop's, or from outside): not_run,
    never _take's null (discarded, an on_failure checkpoint) nor _held's resume. A started item
    read as `skipped` whatever its task did: it ran on, paid, its result dropped, the run done
    under it and its review notice Claude's (#1577, 2026-11-26)."""
    t = store.Task(name)
    st = t.status if t.exists else {}
    return st.get("phase") in ("stuck", "failed") and (st.get("last") == STOPPED_BY_CLAUDE or _outside(st))


def _stop_skipped(run: Run) -> list[str]:
    """Stop the items of the run's skipped stages still at work (wb stop, journalled `stopped`
    with `skip`, as stop's), their names. wb run amend --skip's, and each tick's, for an item a
    pass that read the stages before the amend started anyway (#1577). One at a time (the lock):
    the amend's line counts what it stopped, never the driver's at once."""
    skip = set(run.spec.get("skip") or ())
    if not skip:
        return []
    out = []
    with store.locked(store.task_lock(run.name, "skip")):
        for r in run.journal():
            if r.get("kind") != "item" or r.get("stage") not in skip or not r.get("task"):
                continue
            t = store.Task(r["task"])
            if t.exists and t.status.get("phase") in store.ACTIVE and _wb(["stop", t.name], run).returncode == 0:
                run.log(kind="stopped", task=t.name, skip=r["stage"])
                out.append(t.name)
    return out


def _live(stage: dict, it: Item, driven: bool = False, run_stopped: bool = False) -> tuple[str, str, object]:
    """A started item's state from its task, before the driver has taken its end. ``driven``:
    the run is open, its driver starting what follows: there a code item Claude took over is no
    longer the run's (not_run, never an escalation's null), as its review phase read as done and
    the next stage reviewed, approved or sent a refix to the unfinished diff Claude was editing
    (#1471, the #1373 audit, 2026-11-26), and a code item stopped from outside (_outside) runs on,
    as _held holds it, and so does one wb run stop stopped (``run_stopped``, _held's too), a
    refused resume of either included (_resume_held, #1623). Read as null, an item the day cap stopped mid-round under
    --overnight ended its stage and the run in the pass that held it for midnight, and in
    fix-escalate started the next role's attempt beside it (#1581, 2026-11-26). Once the run has
    ended (stopped, at review, closed) its report keeps the item as it was."""
    task = store.Task(it.task)
    if not task.exists:
        return "pending", "", None  # its wb start not through yet, or never: the driver decides
    st = task.status
    phase = st.get("phase")
    if is_code(stage) and driven and st.get("taken_over"):
        return "not_run", TAKEN_OVER, None
    if is_code(stage):
        if phase in ("review", "accepted"):
            return "done", "", {"task": it.task, "round": st.get("round"), "item": it.input}
        if phase in ("stuck", "failed") and driven and _held_stop(st, run_stopped):
            return "running", "", None
        if phase in ("stuck", "failed", "discarded"):
            return "null", st.get("last") or phase, None
        return "running", "", None
    if phase in store.ACTIVE or phase is None:
        return "running", "", None
    return "running", "", None  # review/failed/stuck: the driver takes it (_take) this tick


# --- the driver ----------------------------------------------------------------------------------

def _wb(argv: list[str], run: Run, timeout: float = 115) -> subprocess.CompletedProcess:
    """`wb ARGV` as the user's own command: a subprocess, from where the run was started (the
    cwd says whose session and repo it is), running this workbench's own package.
    `-P` (3.11's safe_path): with `-m` Python put the cwd ahead of PYTHONPATH, so a repo holding
    a top-level `workbench/` package ran its own `cli.py` for every item's start, accept and
    discard, as the user, outside any lane; a run from a workbench clone on another branch ran
    that branch's (the review of #1278, 2026-11-25). PYTHONPATH is the package root
    (context.detached_env): from `bin/wb`, which only inserts it in sys.path, the child found
    no workbench at all."""
    from . import context
    cwd = run.spec.get("cwd") or run.spec.get("repo")
    env = context.detached_env()
    env.pop("WB_TASK", None)
    began = _CLOCK()
    try:
        r = subprocess.run([sys.executable, "-X", "utf8", "-P", "-m", "workbench.cli", *argv],
                           cwd=cwd if cwd and os.path.isdir(cwd) else str(PKG_ROOT), env=env,
                           capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        r = subprocess.CompletedProcess(e.cmd, 124, e.stdout or "", f"wb {argv[0]} timed out")
    _say_wb(argv, r.returncode, began, run.name, timeout)
    return r


def _say_wb(argv: list[str], code: int, began: float, run: str, timeout: float) -> None:
    """A wb child of a run in the operator's log, at the one place every one passes (_wb): VERBOSE
    with its words (console.argv: a refix's --text, a discard's --reason, a stage's --test and
    --setup as sizes), its exit status and milliseconds; NORMAL when it failed, was refused or
    timed out (124: killed, so it left no record of its own; its stderr went with it). The exits
    of the item's accept, discard and stop were dropped unsaid before (2026-12-06). Never what
    it printed: the child's own record in the log says why, its arguments' text hidden as only
    cli knows them."""
    if not code and not console.verbose():
        return
    (console.say if code else console.detail)(
        "run", console.argv(["wb", *argv]), run=run, exit=code, ms=round((_CLOCK() - began) * 1000),
        timeout=f"{timeout:g}s" if code == 124 else None)


def _last_line(r: subprocess.CompletedProcess) -> str:
    lines = [ln for ln in (r.stderr or "").splitlines() if ln.strip()] or \
        [ln for ln in (r.stdout or "").splitlines() if ln.strip()]
    # scrubbed (console.scrub, 2026-12-06): the line goes on into the journal's `why`, the run's
    # status, its notice and a schedule's row, and a child's stderr can quote a key
    return console.scrub((lines[-1] if lines else f"exit {r.returncode}").removeprefix("wb: ")[:4096])[:300]


def escalation(key: str) -> int:
    """An item's escalation: `1#e2` is the stage's second escalate role's try, `1` none."""
    m = re.search(r"#e(\d+)\Z", key)
    return int(m.group(1)) if m else 0


def escalation_key(key: str, k: int) -> str:
    return re.sub(r"#e\d+\Z", "", key) + f"#e{k}"


def item_role(stage: dict, it: "Item | None" = None) -> str:
    """The role an item runs on: its stage's, or for an escalation its escalate role."""
    k = escalation(it.key) if it is not None else 0
    esc = stage.get("escalate") or []
    return _run_as(esc[k - 1]) if 0 < k <= len(esc) and esc[k - 1] in named_roles() else stage_role(stage)


def stage_model(stage: dict, it: "Item | None" = None):
    """The API model a stage's role (an item's, item_role) runs on now, or None for the GPU (or a
    roles file that can't be read: wb start says why for each item)."""
    role = item_role(stage, it)
    try:
        doc = routes.read()
    except routes.RoutesError:
        return None
    # the side Settings holds deep workflows to (#1627), as wb start resolves the item
    if routes.run_via(doc, role, routes.run_side()) != "api" or not doc["roles"][role].get("api"):
        return None
    m = models.lookup(doc["roles"][role]["api"], cached=True)
    return m if m is not None and m.kind == "api" else None


def paid_model(stage: dict, it: "Item | None" = None):
    """The API model item ``it``'s next paid round is priced by, or None for the GPU: its task's
    own once it has one (a resume and a refix run on the model its rounds began on, whatever
    the role is on now), else its role's now (stage_model), as a start's. Every round the
    driver sends for an item (_start's, _held's and _resume_items' resumes, _take's refix) is
    checked against the run's budget with this: a resume had no check, so under --overnight
    each midnight sent paid rounds past --budget-usd, and a refix priced by the role read the
    GPU once the role moved there and ran on the task's API model unchecked (#1600, 2026-11-27).
    Either one priced by the model it will run on (_fallback_priced): the role's paid fallback
    when its own model's provider is marked (#1798)."""
    t = store.Task(it.task) if it is not None and it.task else None
    if t is None or not t.exists:
        return _fallback_priced(stage_model(stage, it), item_role(stage, it))
    if t.spec.get("via") != "api":
        return None
    m = models.lookup(str(t.spec.get("model") or ""), cached=True)
    if m is None or m.kind != "api":
        return None
    # a task moved once never moves again (runner._fallback_move), nor does a --model or busy one
    return m if t.spec.get("fallback") or t.spec.get("busy") else _fallback_priced(m, t.spec.get("role"))


def _paid(m) -> float | None:
    """What one request on ``m`` can cost at its worst, or None for a plan or free model ($0)."""
    return None if meter.is_plan(m) or meter.is_free(m) else (meter.request_floor(m) or 0.0)


def _fallback_priced(m, role):
    """The model a start or a round on ``m``, role ``role``'s API model, is priced by: the role's
    API fallback (#1196) when ``m``'s provider is marked in api-health.json (out of credit,
    rate-limited or unreachable: wb start's _fallback_start and the runner's _credit_move and
    _fallback_move move it there) and one request there can cost more, else ``m``. Priced on the
    role's own model, a plan or free one whose quota ran out counted $0 (_budget_stop), and every
    item started on the paid fallback: a run with --budget-usd 0.60 spent $2.00 and never
    paused (#1798, 2026-12-04)."""
    if m is None or getattr(m, "kind", None) != "api":
        return m
    try:
        if models.api_health(models.api_provider(m)) is None:
            return m
        doc = routes.read()
        fb = routes.fallback_of(doc, role) if role in (doc.get("roles") or {}) else None
    except (routes.RoutesError, OSError, ValueError, KeyError):
        return m
    f = models.lookup(fb, cached=True) if fb and fb != routes.FALLBACK_GPU else None
    if f is None or f.kind != "api" or (worst := _paid(f)) is None:
        return m
    return f if (own := _paid(m)) is None or worst > own else m


def escalate_models(stage: dict) -> list:
    """[(role, its API model now or None for the GPU)] for each of ``stage``'s escalate roles,
    probed as an escalation's item (`1#e<k>`), as wb start's cap check probes them: estimate and
    the dry run read the stage's own role only, so a GPU stage escalating to a paid API role
    said "estimate $0" and named no side for it (#1597, 2026-11-27)."""
    return [(item_role(stage, p := Item(stage["id"], f"1#e{k}")), stage_model(stage, p))
            for k in range(1, len(stage.get("escalate") or []) + 1)]


def flow_roles(flow: dict) -> set[str]:
    """Every role a flow's items run on: each stage's and its escalate roles' (probed as
    escalate_models probes them; a compare's or review's keeps stage_role, a refix its task's own
    model). A scheduled flow's fire checks only these for money and a key: it checked every role on
    API, so one the flow never used, without its key in the timer's environment or at the day cap,
    skipped a GPU-only night on every fire (#1621, 2026-11-27)."""
    return {item_role(s, Item(s["id"], "1" + (f"#e{k}" if k else ""))) for s in stages(flow)
            if tasked(s) for k in range(len(s.get("escalate") or []) + 1)}


def role_cant_run(role: str, side: str | None = None) -> str:
    """wb start's own line for a role whose run side (``side``, else routes.run_side) can't run
    (routes.resolve's and cli.pick_model's: Agents on the GPU under API only, no API model, a
    claude-code/* subscription model, or one the catalog doesn't list with a missing key named),
    or "". Read fresh, not cached: stage_model's None read as the GPU, so `wb run start` said
    `significant (GPU) · estimate $0` for a role on a provider with no key, and every item was
    then refused; with no hosted.json yet, a working API role read as the GPU too (#1532,
    2026-11-26). Check the run's side (#1627) and claude-code/* (#1895) too, as wb start refuses
    both (#1932, 2026-12-08)."""
    from . import cli
    if side is None:
        side = routes.run_side()
    try:
        doc = routes.read()
    except routes.RoutesError:
        return ""  # wb start says why for each item
    if side == "api" and doc.get("use") == "gpu":
        return (f"deep workflows run on API only (wb deepmode side), but {routes.AGENTS_GPU}. "
                f"{routes.AGENTS_BACK}, or set deep workflows to run as each role says (wb deepmode side roles)")
    if role not in doc["roles"]:
        return ""
    via = routes.run_via(doc, role, side)
    if via != "api":
        return ""
    forced = side in routes.RUN_SIDE_SAID and via != routes.effective_via(doc, role)
    if not (mid := doc["roles"][role].get("api")):
        if forced:
            return (f"{role} role has no API model, and deep workflows run on API only (wb deepmode side): "
                    f"it runs once the role has one (wb route {role} --api <id>) or deep workflows run as "
                    "each role says (wb deepmode side roles)")
        return routes.no_api_model(role)
    m = models.lookup(mid)
    if m is None or m.kind != "api":
        return routes.cant_run(role, mid, models.unlisted_why(mid), "", doc)
    if claude_code.is_model(m):
        return (f"{m.id} {cli.CLAUDE_CODE_ONLY} (wb route {role} --api <an OpenCode model> for this "
                "role's coding tasks, or a role of its own for the profile)")
    return ""


def named_roles() -> tuple:
    """The roles a stage's `role` and `escalate` may name: every role with a row, and the deep
    workflows' (#1652) that follow another still."""
    have = routes.all_roles()
    return have + tuple(r for r in routes.WORKFLOW if r not in have)


def _run_as(role: str) -> str:
    """The role a stage or escalation naming ``role`` runs as: a deep workflow's still following
    another runs as that one (routes.run_as, a user's card's legacy `role` key counted, #1652)."""
    return routes.run_as(role, cards.legacy_role(role)) if role in routes.WORKFLOW else role


def stage_role(stage: dict) -> str:
    """The role whose model a stage's items run on: its `role` (a deep workflow's, the one it runs
    as: routes.run_as), else its card's (cards.role_for, #1652: role <card> when it has a model of its
    own, else the one it follows; the card's `role` key, gone from the shipped ones, is read only as
    the migration of a user's card), else significant."""
    role = stage.get("role")
    if role:
        role = _run_as(role)
    elif stage.get("card"):
        try:
            role = cards.role_for(cards.load(stage["card"]))
        except RuntimeError:
            role = None
    return role if role in routes.all_roles() else "significant"


def run_tasks(run: Run) -> list[str]:
    return [r["task"] for r in run.journal() if r.get("kind") == "item" and r.get("task")]


def _attempt_of(task: store.Task):
    """``task``'s place as an attempt of a compare item (key `<item>#a<n>`): (its run, the run's item
    rows, its own row, its key), or None for a task that is no attempt."""
    name = task.spec.get("run")
    if not (isinstance(name, str) and RUN_RE.match(name) and Run(name).exists):
        return None
    run = Run(name)
    rows = [r for r in run.journal() if r.get("kind") == "item" and isinstance(r.get("task"), str)]
    me = next((r for r in rows if r["task"] == task.name), None)
    key = str((me or {}).get("key") or "")
    return (run, rows, me, key) if "#a" in key else None


def _siblings(rows: list, me: dict, key: str) -> list[store.Task]:
    """The other attempts at ``me``'s item in its stage, as tasks that still exist."""
    item = key.rsplit("#a", 1)[0]
    return [t for r in rows if r["task"] != me["task"] and r.get("stage") == me.get("stage")
            and "#a" in (k := str(r.get("key") or "")) and k.rsplit("#a", 1)[0] == item
            and (t := store.Task(r["task"])).exists]


def _base_item(key: str) -> str:
    """The item a try belongs to: ``key`` without its escalation (`#e<k>`, escalation_key's)
    and then its attempt (`#a<n>`)."""
    return re.sub(r"#a\d+\Z", "", re.sub(r"#e\d+\Z", "", key))


def tries_of(task: store.Task):
    """``task``'s tries at its code item, itself among them, as the hand-back groups them:
    (its run, the stage, the item, the tasks that still exist, in start order), or None for a
    task with no other try. A compare item's attempts (`#a`) and an escalation's (`#e`) with
    the try it escalated from are alternatives for one change: _attempt_of saw `#a` alone, so
    the hand-back of a fix-escalate run had Claude finish and accept the failed or superseded
    try and its escalation both (#1592, 2026-11-27). _attempt_of stays `#a`'s, for not_chosen:
    a failed cheap try is its model's failure, never a loss to the pick."""
    name = task.spec.get("run")
    if not (isinstance(name, str) and RUN_RE.match(name) and Run(name).exists):
        return None
    run = Run(name)
    rows = [r for r in run.journal() if r.get("kind") == "item" and isinstance(r.get("task"), str)]
    me = next((r for r in rows if r["task"] == task.name), None)
    if me is None:
        return None
    item = _base_item(str(me.get("key") or ""))
    mine = [r for r in rows if r.get("stage") == me.get("stage") and _base_item(str(r.get("key") or "")) == item]
    if len({r.get("key") for r in mine}) < 2:  # one try (a start the cap held, then made again, is one)
        return None
    tries = [t for n in dict.fromkeys(r["task"] for r in mine) if (t := store.Task(n)).exists]
    return run, me.get("stage"), item, tries


def change_groups(run: Run, names) -> list[tuple[str, list[str]]]:
    """The run's code tasks ``names`` as the changes they are, in start order: ("<stage>:<item>",
    its tries) for an item and its escalations (`<key>`, `<key>#e<k>`: one change, the
    hand-back's grouping, tries_of), ("<stage>:<key>", [it]) for every other one. #1592
    grouped them in the hand-back only: the report, run_done and wb run close counted the cheap
    try and its escalation as two changes to accept, so Claude could accept both competing
    fixes (#1597, 2026-11-27)."""
    names = set(names)
    out: dict = {}
    for r in run.journal():
        if r.get("kind") == "item" and r.get("task") in names:
            g = out.setdefault((r.get("stage"), re.sub(r"#e\d+\Z", "", str(r.get("key") or ""))), [])
            if r["task"] not in g:
                g.append(r["task"])
    return [(f"{sid}:{key}", g) for (sid, key), g in out.items()]


def claude_work(names: list[str]) -> dict[str, str]:
    """{try: how} for those of an item's escalation tries ``names`` (start order) that hold
    Claude's work, each with how it got there: one taken over by name since the latest still
    open try began (status ``chosen_at``; a choice the run escalated past counts for nothing),
    or one at review (before any takeover, ``prior_phase``) whose files are none of the trees its
    agent left (cli._edited_by_hand: Claude's small fixes by hand, no takeover). The one rule of
    the hand-back (cli._attempts_line) and of kept_try: #1595 taught the hand-back alone, and wb
    run report, run_done and wb run close went on naming the try Claude took over or fixed by
    hand for wb discard, its edits deleted with its worktree (#1611, 2026-11-27)."""
    from . import cli
    live = [n for n in names if store.Task(n).status.get("phase") not in store.CLOSED]
    if not live:
        return {}
    began = store.Task(live[-1]).spec.get("created_at") or 0
    how = {}
    for n in live:
        st = store.Task(n).status
        if (st.get("chosen_at") or 0) > began:
            how[n] = f"wb takeover {n}"
        elif (st.get("prior_phase") or st.get("phase")) == "review" and cli._edited_by_hand(store.Task(n)):
            how[n] = "your edits since its review"
    return how


def kept_try(names: list[str], run: Run | None = None) -> str | None:
    """Which of an item's escalation tries ``names`` (start order) is the change to keep, the
    hand-back's rule: one accepted already; else the one holding Claude's work (claude_work:
    None when more than one does, Claude's pick, #1611); else the latest still open with a
    finished change (at review, or at review before a takeover, `prior_phase`), so a failed
    escalation keeps the cheap try its reviewer saw; None while none has one (#1597), or while a
    later try is still in flight or held (try_pending): its outcome isn't in yet (#1597's second
    look, 2026-11-27)."""
    sts = {n: store.Task(n).status for n in names}
    if acc := [n for n in names if sts[n].get("phase") == "accepted"]:
        return acc[-1]
    if len(mine := claude_work(names)) > 1:
        return None
    done = list(mine) or [n for n in names if sts[n].get("phase") not in store.CLOSED
                          and (sts[n].get("prior_phase") or sts[n].get("phase")) == "review"]
    if (p := try_pending(names, run)) and (not done or names.index(p[0]) > names.index(done[-1])):
        return None
    return done[-1] if done else None


def try_pending(names: list[str], run: Run | None = None) -> tuple[str, bool] | None:
    """The latest of an item's tries ``names`` whose outcome isn't in: (task, held), a try still
    running (cli.LIVE), or one held where it stopped, which wb run resume takes up (_resumable:
    the day cap's, a provider's, a restart's, wb run stop's; _outside's without ``run``). Without
    it a run paused at its budget, the cap or another item's checkpoint while its escalation ran
    or was held named the cheap try to accept and the escalation, its paid rounds and kept work,
    to wb discard (#1597's second look, 2026-11-27)."""
    from . import cli
    for n in reversed(names):
        st = store.Task(n).status
        if st.get("phase") in cli.LIVE:
            return n, False
        if _resumable(run, n, st) if run is not None else _outside(st):
            return n, True
    return None


def tries_said(names: list[str], keep: str | None, run: Run | None = None) -> str:
    """What Claude does with one item's escalation tries (change_groups, kept_try's ``keep``)."""
    rest = [n for n in names if n != keep and store.Task(n).status.get("phase") not in store.CLOSED]
    then = f", then wb discard {', '.join(rest)}" if rest else ""
    if keep is None:
        if p := try_pending(names, run):  # never a discard of a try still under way (#1597's second look)
            how = (f"held: wb run resume {run.name if run is not None else '<run>'} goes on" if p[1]
                   else "still running")
            return f"{p[0]} is {how}; decide once it ends"
        if len(mine := claude_work(names)) > 1:  # Claude's pick: none named for wb discard (#1611)
            return (f"your work is in {', '.join(f'{n} ({h})' for n, h in mine.items())}: accept only the "
                    f"one you chose")
        return "none holds a finished change: keep at most one"
    if store.Task(keep).status.get("phase") == "accepted":
        return f"{keep} is accepted" + (f": wb discard {', '.join(rest)}" if rest else "")
    return f"accept only {keep}{then}"


def _chosen(run: Run, rows: list, stage: str, item: str) -> str | None:
    """The label (a1..aN) a compare stage over code stage ``stage`` named best for ``item``: its
    result's `best`, else its `ranking`'s first; None before a chooser answered."""
    for s in stages(run.flow):
        if not (s.get("compare") and s.get("from") == stage):
            continue
        for r in reversed(rows):
            if r.get("stage") == s.get("id") and r.get("key") == item and isinstance(r.get("n"), int):
                res = (store.read_json(run.output_file(s["id"], r["n"]), {}) or {}).get("result")
                res = res if isinstance(res, dict) else {}
                best = res.get("best") or next(iter(res.get("ranking") or ()), None)
                if isinstance(best, str):
                    return best
    return None


def not_chosen(task: store.Task) -> bool:
    """Whether ``task`` is an attempt of a compare item (key `<item>#a<n>`) that lost: another
    attempt at the same item was accepted, or the run's chooser named another one, or (before any
    chooser answered) another one waits at review. best-of's `wb run close` wants every attempt
    accepted or discarded, and each losing one was recorded as the model's rejected work, so every
    run scored the role's model 1 of N and the router steered away from it (#1473, the #1373
    audit, 2026-11-26). Read from the accepted sibling only, a loser discarded before the pick was
    accepted was still scored so (#1568, 2026-11-26): wb accept marks those (discarded_siblings)."""
    if (at := _attempt_of(task)) is None:
        return False
    run, rows, me, key = at
    phases = {t.status.get("phase") for t in _siblings(rows, me, key)}
    if "accepted" in phases:
        return True
    best = _chosen(run, rows, str(me.get("stage")), key.rsplit("#a", 1)[0])
    return best != attempt_label(key) if best else "review" in phases


def discarded_siblings(task: store.Task) -> set[str]:
    """The attempts at ``task``'s compare item already discarded: wb accept of ``task`` marks their
    rows not_chosen, whatever order they were closed in (#1568, 2026-11-26)."""
    if (at := _attempt_of(task)) is None:
        return set()
    _, rows, me, key = at
    return {t.name for t in _siblings(rows, me, key) if t.status.get("phase") == "discarded"}


def tasks_of(name: str) -> set[str]:
    """Run ``name``'s tasks by its journal, open or archived by wb gc (an old transcript's wake
    is charged after gc moved its run): none for a name that is no run."""
    if not RUN_RE.match(name or ""):
        return set()
    d = run_dir(name) if (run_dir(name) / "journal.jsonl").is_file() else runs_dir() / ARCHIVE / name
    return {r["task"] for r in store.read_jsonl(d / "journal.jsonl")[0]
            if isinstance(r, dict) and r.get("kind") == "item" and isinstance(r.get("task"), str)}


def spent(run: Run) -> dict:
    """{usd: the ledger's figure for the run's tasks, gpu_min: their GPU tasks' active minutes}."""
    names = run_tasks(run)
    gpu = sum((store.Task(n).status.get("active_s") or 0) for n in names
              if store.Task(n).exists and store.Task(n).spec.get("via") != "api")
    return {"usd": meter.run_total(names), "gpu_min": round(gpu / 60, 1)}


def _counts(items) -> dict:
    out = {k: 0 for k in ("done", "running", "null", "filtered", "not_run")}
    for it in items or ():
        k = "done" if it.state in ("done", "superseded") else "running" if it.state in ("pending", "running", "waiting") \
            else it.state
        out[k] = out.get(k, 0) + 1
    return out


def attempt_label(key: str) -> str:
    """An attempt's label in a compare stage: `1#a2` is a2."""
    return "a" + key.rsplit("#a", 1)[1] if "#a" in key else key


def _task_diff(t: store.Task) -> str:
    """A code item's change since its base as wb accept --include commits it: the gitignored files
    the coder wrote too (runner.ignored_to_commit), as the review notice and wb diff show them. The
    reviewer's {diff} and the chooser's {diffs} left a lib/util.py out, judged on part of the change
    (#1547, 2026-11-26). The run caches accept leaves out (runner.run_caches) aren't in it: a test
    run's .pyc read as the coder's change (#1599, 2026-11-27)."""
    from . import runner
    return gitops.diff(t.worktree, t.spec["base"], force=runner.ignored_to_commit(t), skip=runner.run_caches(t))


def _diffs_of(run: Run, stage: dict, it: Item) -> str:
    """{diffs}: each attempt's change at the item, labelled a1..aN with its task and tests, the
    green ones alone when two or more are (said), each cut to its share of CUTS["diff"]. best-of
    ran N builders and a reviewer per diff, and Claude read every review and most diffs: N times
    the handoff (#1134's study, SWE-agent's Chooser)."""
    rows, said = _attempts(it)
    share = CUTS["diff"] // max(1, len(rows))
    reviews = {attempt_label(k): v for k, v in (it.reviews or {}).items()}
    parts = []
    for lab, t, ok in rows:
        try:
            d = _task_diff(t) if t.worktree.is_dir() else ""
        except (gitops.GitError, KeyError) as e:
            d = f"(no diff: {e})"
        d = d if len(d) <= share else d[:share] + f"\n[… {len(d) - share:,} characters cut]"
        state = "tests passed" if ok else "tests failed" if ok is False else "no tests"
        parts.append(f"### {lab} (task {t.name}; {state})\n```diff\n{d or '(no changes)'}\n```"
                     + (f"\nIts review: {_review_of(reviews[lab])}" if lab in reviews else ""))
    return said + "\n\n".join(parts)


REVIEW_CUT = 2_000  # characters of an attempt's review a chooser's {diffs} carries


def _review_of(v) -> str:
    """An attempt's review as {diffs} carries it: its verdict, must_fix and summary (the review
    schema's), else the whole result, as JSON (data), cut at REVIEW_CUT."""
    shown = {k: v[k] for k in ("verdict", "must_fix", "summary") if k in v} if isinstance(v, dict) else {}
    out = json.dumps(shown or v, ensure_ascii=False)
    return out if len(out) <= REVIEW_CUT else out[:REVIEW_CUT] + f" [… {len(out) - REVIEW_CUT:,} characters cut]"


def _attempts(it: Item) -> tuple[list, str]:
    """A compare item's attempts shown, [(label, task, tests ok | None)], and what is said of the
    rest: the green ones alone when two or more are."""
    rows = []
    for key, out in it.members or ():
        t = store.Task(out.get("task", "")) if isinstance(out, dict) else None
        if t is None or not t.exists:
            continue
        tests = t.status.get("tests")
        rows.append((attempt_label(key), t, None if not isinstance(tests, dict) else bool(tests.get("ok"))))
    green = [r for r in rows if r[2]]
    said = ""
    if len(green) >= 2 and len(green) < len(rows):
        said = ("Only the attempts whose tests pass are shown; left out: "
                + ", ".join(f"{lab} (tests {'failed' if ok is False else 'not run'})" for lab, _, ok in rows if not ok) + ".\n\n")
        rows = green
    elif rows and len(green) < 2 and any(ok is not None for _, _, ok in rows):
        said = "Fewer than two attempts pass their tests: all are shown.\n\n"
    return rows, said


def _spec_of(run: Run, stage: dict, it: Item) -> str:
    spec = run.spec
    prompt = stage.get("prompt") or DEFAULT_PROMPT
    if stage.get("compare"):
        first = (it.members or [(None, {})])[0][1]
        return render(prompt, {
            "item": first.get("item") if isinstance(first, dict) else None, "params": spec.get("params") or {},
            "context": spec.get("context") or "", "diffs": _diffs_of(run, stage, it), "run": run.name,
            "stage": stage["id"], "base": spec.get("base", "")})
    diff = report = ""
    over_code = isinstance(it.input, dict) and bool(it.input.get("task")) and any(
        f"{{{p}}}" in prompt for p in CODE_PLACES)
    if over_code:
        t = store.Task(it.input["task"])
        if "{diff}" in prompt:
            try:
                diff = _task_diff(t) if t.exists and t.worktree.is_dir() else ""
            except (gitops.GitError, KeyError) as e:
                diff = f"(no diff: {e})"
            diff = f"```diff\n{diff}\n```" if diff else "(no changes)"
        if "{report}" in prompt:
            report = _code_report(t, it.input.get("round"))
    item = it.input.get("item") if over_code else it.input
    return render(prompt, {
        "item": item, "params": spec.get("params") or {}, "context": spec.get("context") or "",
        "diff": diff, "report": report, "run": run.name, "stage": stage["id"], "base": spec.get("base", "")})


def _code_report(t: store.Task, n) -> str:
    """{report}: the reviewed round's report (summary.md: the coder's summary, its test line), so
    a review after a refix reads the coder's answer to each ask. The refix asked "done, or declined
    with why" while the next review saw only the item and the diff: a reasoned decline was asked
    again until `max` ran out, paid rounds burned (#1134's study, on #1278, 2026-11-25)."""
    if not t.exists:
        return "(no report: the task is gone)"
    n = n if isinstance(n, int) and n > 0 else t.status.get("round") or 1
    return t.report(n).strip() or f"(round {n}'s report is empty)"


def _repo_of(run: Run) -> Path:
    """The run's live checkout via gitops.repo_of (or an older run's task `git_common` once its
    starting linked worktree is gone, #1930)."""
    sp = run.spec
    if "git_common" not in sp and sp.get("repo") and not Path(sp["repo"]).is_dir():
        common = next((t.spec["git_common"] for n in run_tasks(run)
                       if (t := store.Task(n)).exists and t.spec.get("git_common")), None)
        if common:
            sp = {**sp, "git_common": common}
    return gitops.repo_of(sp)


def _base_of(run: Run, stage: dict, it: Item) -> str:
    """An item's base: the run's, but for a report over one code item the reviewed round's tree
    committed on it (gitops.review_commit), so its worktree holds the change it reads. At the
    run's base, every review searched for the change and retyped it from the diff to run a test,
    on the base (#1503, 2026-11-26). A compare's attempts share no tree: it stays at the base."""
    base = run.spec["base"]
    src = stage_by(run.flow, stage.get("from") or "") or {}
    if is_code(stage) or stage.get("compare") or not is_code(src) or not isinstance(it.input, dict):
        return base
    t = store.Task(str(it.input.get("task") or ""))
    if not it.input.get("task") or not t.exists:
        return base
    st = t.status
    rnd = it.input.get("round") or st.get("round") or 1
    tree = ((st.get("review_trees") or {}).get(str(rnd)) or {}).get("tree")
    if not tree:
        return base
    try:
        return gitops.review_commit(_repo_of(run), t.name, rnd, tree, t.spec.get("base") or base) or base
    except gitops.GitError:
        return base


def _start(run: Run, stage: dict, it: Item, n: int, m=None) -> tuple[str, str]:
    """Start item ``it`` as task <run>-<stage>-<n>: ("running"|"not_run"|"null"|"paused"|"budget", why).
    ``m``: the item's model now (stage_model), named in a day cap's retry row for _cap_held;
    "budget": wb start refused its role's paid fallback past the run's budget (#1798)."""
    spec = run.spec
    name = run.task_name(stage["id"], n)
    specs = run.dir / "specs"
    specs.mkdir(parents=True, exist_ok=True)
    path = specs / f"{stage['id']}-{n}.md"
    path.write_text(_spec_of(run, stage, it), encoding="utf-8")
    # the directory the run was started from (#1494): wb start's package walk goes up from it, or
    # the live checkout's subdir once a starting linked worktree is gone (#1930)
    pkg = spec.get("package_dir")
    if pkg and Path(pkg).is_dir():
        repo_arg = pkg
    else:
        live = _repo_of(run)
        sub = live / spec["subdir"] if spec.get("subdir") else None
        repo_arg = str(sub if sub and sub.is_dir() else live)
    argv = ["start", name, "--spec", str(path), "--repo", repo_arg,
            "--base", _base_of(run, stage, it),
            "--role", item_role(stage, it), "--queue", "--group", run.name, "--run", run.name,
            "--stage", stage["id"], "--item", it.key, "--checkin", "0"]
    if stage.get("card"):
        argv += ["--card", stage["card"]]
    for sk in stage.get("skills") or ():
        argv += ["--skill", sk]
    if spec.get("trial"):
        argv.append("--trial")
    if spec.get("no_claude_md"):
        argv.append("--no-claude-md")
    if is_code(stage):
        if stage.get("test"):
            argv += ["--test", stage["test"]]
        if stage.get("setup") is not None:
            argv += ["--setup", stage["setup"]]
        if stage.get("ask") is not None:
            argv += ["--ask-budget", str(stage["ask"])]
    else:
        argv += ["--report", "--ask-budget", str(stage.get("ask") or 0), "--no-self-review",
                 "--no-base-check", "--setup", ""]
        doc = compare_schema(stage, [lab for lab, _, _ in _attempts(it)[0]]) if stage.get("compare") \
            else batch_schema(stage, [k for k, _ in it.members]) if it.members else None
        if doc is not None:
            path = run.dir / "schemas" / f"{stage['id']}-{n}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            store.write_json(path, doc)
            argv += ["--schema", str(path)]
        elif stage.get("schema"):
            argv += ["--schema", stage["schema"]]
        if stage.get("tools"):
            argv += ["--tools", stage["tools"]]
    run.log(kind="item", stage=stage["id"], key=it.key, n=n, task=name)  # before: a crash adopts it
    with _term_held():  # a stop's SIGTERM waits for the start, never cuts it in two (#1799)
        r = _wb(argv, run)
    if r.returncode == 0:
        return "running", ""
    why = _last_line(r)
    said = (r.stderr or "") + (r.stdout or "")
    if r.returncode == 3 and BUDGET_SAID in said and not store.Task(name).exists:
        # the role's paid fallback past the run's budget (cli._fallback_start, #1798): the run
        # pauses there and the item stays pending, never not_run
        return "budget", said[said.index(BUDGET_SAID):].splitlines()[0]
    if r.returncode == 124 and store.Task(name).exists:
        # timed out after writing the task: it may run, its notices this driver's, so it is the
        # item's (cli.reap fails one whose runner never came, a stop from outside: _held; tick's
        # _half_started one with no status yet); a null here left a live task nobody took (the
        # review of #1278, 2026-11-25)
        return "running", ""
    # the day cap's own refusal, the one that clears at midnight (meter.RESETS, anywhere in what
    # wb start said): no cap, no price or an unreadable routes.json say "day cap" too, and never clear
    if r.returncode == 3 and routes.SOLO_SAID in said and not store.Task(name).exists:
        return "solo", said[said.index(routes.SOLO_SAID):].splitlines()[0]  # tick's check missed it by a moment
    if r.returncode == 3 and meter.RESETS in (r.stderr or "") + (r.stdout or ""):
        # its day, cap and model, so the next pass doesn't run wb start again while they hold (_cap_held)
        run.log(kind="retry", stage=stage["id"], key=it.key, day=meter.day(), cap=meter.cap(),
                model=getattr(m, "id", None), why=why)
        return "paused", why
    if r.returncode == 3:
        return "not_run", why
    return "null", why


# An item's task its wb start never gave a status: killed between task.json and its first status
# write (_wb's timeout kills the child; a stop's SIGTERM did too, _term_held). Read as running,
# with no runner, nothing reaped or stopped it (cli.reap needs a live phase) and its run never
# ended (#1799, 2026-12-04): failed once cli.REAP_GRACE has passed, its stage's on_failure.
HALF_STARTED = "its wb start was cut off before the task's first status: nothing ran"


def _half_started(t: store.Task) -> None:
    from . import cli
    try:
        age = time.time() - (t.dir / "task.json").stat().st_mtime
    except OSError:
        return
    if age >= cli.REAP_GRACE and not (t.dir / cli.STARTING).exists():
        if t.set_status_if(lambda st: not st.get("phase"), phase="failed", last=HALF_STARTED, pid=None):
            console.say("run", "half-started item failed: its wb start was cut off before its first status",
                        task=t.name)


def _take(run: Run, stage: dict, it: Item) -> None:
    """A report item's end, once its task waits on Claude: its object kept (filtered by `keep`,
    or a refix sent), the task accepted; a failed one discarded, its result null."""
    task = store.Task(it.task)
    if not task.spec.get("report"):  # a code task is Claude's, never discarded as a report (#1470)
        return
    st = task.status
    phase = st.get("phase")
    from . import runner
    if phase in ("review", "accepted") and (task.dir / runner.RESULT).is_file():
        obj = store.read_json(task.dir / runner.RESULT, None)
        store.write_json(run.output_file(stage["id"], it.n), {"key": it.key, "input": it.input, "result": obj,
                                                              "task": it.task})
        keep = stage.get("keep")
        state, why = "done", ""
        if keep and get_path(obj, keep["path"]) not in keep["in"]:
            state, why = "filtered", f"{keep['path']} is {json.dumps(get_path(obj, keep['path']))}"
        refix = stage.get("refix")
        if state == "done" and refix and it.src is not None:
            asks = get_path(obj, refix["path"])
            src_item = next((i for i in _src_items(run, stage) if i.key == it.src), None)
            fixes = _refixes(run.journal()).get((stage["id"], it.src)) or []
            # this review's own refix, journalled before its wb feedback (#1801, 2026-12-04): a
            # driver that died after it took the review up again here, so it is the review's end
            # if the coder got it, never a second send; taken back and sent now if it didn't
            mine = next((r for r in fixes if r.get("key") == it.key), None)
            if mine and not _refix_fed(mine):
                run.log(kind="refix_cancelled", stage=stage["id"], key=it.key, src=it.src,
                        why="the driver stopped before wb feedback reached the coder")
                fixes, mine = [r for r in fixes if r is not mine], None
            src_stage = stage_by(run.flow, stage.get("from")) or {}
            if mine:
                state, why = "superseded", f"refix {mine.get('count')} sent to {mine.get('task')}"
            elif isinstance(asks, list) and asks and src_item and len(fixes) >= int(refix.get("max", 1)) \
                    and escalation(it.src) < len(src_stage.get("escalate") or []):
                # past refix's max with asks left: the next role tries it from the base, this
                # attempt kept for Claude (its task stays in review)
                run.log(kind="escalate", stage=src_stage["id"], key=it.src, task=src_item.task,
                        why=f"{len(asks)} ask(s) left after {len(fixes)} refix(es)")
                state, why = "superseded", (f"escalated: {len(asks)} ask(s) of {src_item.task} left after "
                                            f"{len(fixes)} refix(es)")
            elif isinstance(asks, list) and asks and src_item and len(fixes) < int(refix.get("max", 1)):
                code = store.Task(src_item.task)
                text = ("A review agent read your change and asks for these before the orchestrator agent "
                        "reviews it:\n"
                        + "\n".join(f"{i + 1}. {a}" for i, a in enumerate(asks))
                        + "\nApply each, and answer each in your summary: done, or declined with why.")
                was = code.status.get("round") or 0  # the round reviewed: the next review is after it
                # a refix is a new paid round the driver starts: held as a start is, the review
                # retaken each pass until wb run resume (and amend --budget-usd) let it go; sent
                # past the run's budget, and while the run said it was paused there (#1586, 2026-11-26)
                if not _going(run.status):
                    return
                if over := _budget_stop(run, src_stage, paid_model(src_stage, src_item)):
                    _pause_at_budget(run, over)
                    return
                # and at the day cap, as a start is (_start, _cap_held): wb feedback's refusal
                # was logged as output done and the review accepted, the run said done with the
                # must_fix never sent, under --overnight too (#1589, 2026-11-27)
                if capped := _refix_held(run, stage, it, code):
                    _pause_at_cap(run, capped)
                    return
                if why := routes.admit(code.name):  # Orchestrator only (2026-12-07): the refix waits
                    _pause_solo(run, why)
                    return
                # journalled first, as _start journals an item (_refixes, #1801, 2026-12-04)
                row = {"kind": "refix", "stage": stage["id"], "key": it.key, "src": it.src,
                       "task": src_item.task, "count": len(fixes) + 1, "round": was}
                run.log(**row)
                r = _wb(["feedback", src_item.task, "--text", text], run)
                if r.returncode == 0 or (r.returncode == 124 and _refix_fed(row)):
                    state, why = "superseded", f"refix {len(fixes) + 1} sent to {src_item.task}"
                else:
                    run.log(kind="refix_cancelled", stage=stage["id"], key=it.key, src=it.src, why=_last_line(r))
                    if r.returncode == 3 and meter.RESETS in (r.stderr or "") + (r.stdout or ""):
                        # its day, cap and model, so the next pass doesn't run wb feedback again while they hold
                        run.log(kind="refix_held", stage=stage["id"], key=it.key, src=it.src, task=src_item.task,
                                day=meter.day(), cap=meter.cap(), model=code.spec.get("model"), why=_last_line(r))
                        _pause_at_cap(run, _last_line(r))
                        return
                    why = f"refix not sent: {_last_line(r)}"
        run.log(kind="output", stage=stage["id"], key=it.key, state=state, why=why, task=it.task)
        _decide_outcome(run, stage, it, state)
        if phase == "review":
            _wb(["accept", it.task], run)
        return
    if phase in ("failed", "stuck", "discarded", "review", "accepted"):
        why = st.get("last") or phase
        run.log(kind="null", stage=stage["id"], key=it.key, why=why, task=it.task)
        if phase not in store.CLOSED:
            _wb(["discard", it.task, "--reason", f"run {run.name}: no valid result"], run)
        if stage.get("on_failure") == "checkpoint":
            _checkpoint(run, f"{it.task} ({stage['id']} {it.key}) ended with no result: {why}", item=True)


def _earlier_text(earlier: list, cut: int) -> str:
    """The items passed on before, the newest that fit in ``cut`` characters: a repeat is likeliest
    of the latest, and a cut from the end lost them past some 30 findings (#1722 review)."""
    kept: list = []
    for x in reversed(earlier):
        if kept and len(_text([x, *kept], cut + 1)) > cut:
            break
        kept.insert(0, x)
    gone = len(earlier) - len(kept)
    return (f"[{gone} older one(s) left out]\n" if gone else "") + _text(kept, cut)


def _decide_pass(run: Run, s: dict, st: dict) -> bool:
    """Decide stage ``s``'s pending items, each passed on (output, done) or, with decide on suggest
    and the model's P(yes) at or over the threshold, set aside (not_run, `decide: <p>`), named in
    the report with its input: never dropped unsaid. Off, or once the model is out of reach or the
    stage can't ask (journalled once, `decide_off`), every item passes on as if the stage weren't
    there; a leased GPU the model isn't loaded beside (decide.DecideBusy) passes this pass's items
    on unasked (`decide_busy`, once a pass) and asks again next pass. At most DECIDE_PASS_S of
    asking a pass, and none once the run stops going: the rest wait for the next pass. The state is
    the stage's prompt and the items passed on before it; the ledger gets only the key and the
    probability (decide.record). True when it journalled anything."""
    from . import decide
    todo = [it for it in st.get(s["id"]) or () if it.state == "pending"]
    if not todo:
        return False
    params = run.spec.get("params") or {}
    said = any(r.get("kind") == "decide_off" and r.get("stage") == s["id"] for r in run.journal())
    mode, why = decide.mode_or_off()  # an unreadable decide.json: off, and why
    off = mode == "off" or said
    if not off:
        try:
            t = threshold_of(s, params)
        except ValueError as e:
            why, off = str(e), True
    if why and not said:
        run.log(kind="decide_off", stage=s["id"], why=why)
        said = True
    earlier = [it.input for it in st.get(s["id"]) or () if it.state == "done"]
    ctx = {"params": params, "context": run.spec.get("context") or "", "run": run.name, "stage": s["id"],
           "base": run.spec.get("base", "")}
    busy = False
    t0 = time.monotonic()
    for n, it in enumerate(todo):
        p = None
        if not off and not busy:
            if n and (time.monotonic() - t0 > DECIDE_PASS_S or not _going(run.status)):
                break  # the rest next pass: take and start items now, see a stop
            text = render(s.get("prompt") or DEFAULT_PROMPT, {**ctx, "item": it.input})
            if earlier:
                text += "\n\nPassed on before it in this run:\n" + _earlier_text(earlier, CUTS["item"])
            q = {"drop": {"type": "noul", "instructions": render(s["question"], ctx)}}
            try:
                got = decide.ask(text, q, place=str(_repo_of(run)) if run.spec.get("repo") else None,
                                 timeout=DECIDE_TIMEOUT_S)["drop"].get("noul")
                if isinstance(got, bool) or not isinstance(got, (int, float)) or not 0 <= got <= 1:
                    raise decide.DecideError("its answer isn't a probability")
                p = float(got)
            except decide.DecideBusy as e:
                run.log(kind="decide_busy", stage=s["id"], why=str(e))
                busy = True
            except decide.DecideError as e:
                run.log(kind="decide_off", stage=s["id"], why=str(e))
                off = said = True
            except Exception as e:  # noqa: BLE001 — a bug of ours or the server's: never the run's crash
                run.log(kind="decide_off", stage=s["id"], why=f"the decision model failed ({type(e).__name__})")
                off = said = True
        if p is not None:
            drop = mode == "suggest" and p >= t
            try:
                decide.record("flow", decide.key_of(run.name, s["id"], it.key), {"noul": p},
                              {"pick": "drop" if p >= t else "keep", "run": run.name, "stage": s["id"],
                               "threshold": t, "dropped": drop})
            except (OSError, decide.DecideError) as e:
                # the ledger is a measurement: never the run's failure
                console.detail("run", "decision not recorded", run=run.name, stage=s["id"], key=it.key,
                               err=console.err(e))
            if drop:
                run.log(kind="not_run", stage=s["id"], key=it.key, why=f"decide: {p:.2f}", p=round(p, 4))
                continue
        run.log(kind="output", stage=s["id"], key=it.key, state="done", why="",
                **({"p": round(p, 4)} if p is not None else {}))
        earlier.append(it.input)
    return True


def _decide_outcome(run: Run, stage: dict, it: Item, state: str) -> None:
    """A report item over a decide stage's item the model was asked about: its end, `confirmed`
    when it came out done (a verifier's confirmed), `refuted` when filtered (decide.outcome);
    nothing for one never asked. Only what the verifier settles: a repeat it confirms is still a
    repeat, so `wb decide` prints these by the model's pick, never as agreement."""
    src = stage_by(run.flow, stage.get("from") or "") or {}
    if not is_decide(src) or it.src is None or state not in ("done", "filtered"):
        return
    if not any(r.get("kind") == "output" and r.get("stage") == src["id"] and r.get("key") == it.src
               and "p" in r for r in run.journal()):
        return
    from . import decide
    try:
        decide.outcome("flow", decide.key_of(run.name, src["id"], it.src), "confirmed" if state == "done" else "refuted")
    except OSError as e:
        console.detail("run", "decision's outcome not recorded", run=run.name, stage=src["id"], key=it.src,
                       err=console.err(e))


def _src_items(run: Run, stage: dict) -> list:
    return state(run).get(stage.get("from")) or []


def _going(st: dict) -> bool:
    """Whether the run starts, and resumes, its items: running, or at a checkpoint an item's null
    raised (`cause: item`), which holds only that item. One crashed code item stopped every other
    from starting until wb run resume: a scheduled fix or build flow sat idle all night, and each
    later night's fire was skipped (#1510, 2026-11-26)."""
    return st.get("phase") == "running" or (st.get("phase") == "checkpoint" and st.get("cause") == "item")


def _checkpoint(run: Run, why: str, item: bool = False) -> bool:
    """The checkpoint raised and said, or False when the run wasn't there to raise it: an item's
    (``item``) only from running, another over an item's too."""
    if run.set_status_if(lambda st: st.get("phase") == "running" if item else _going(st), phase="checkpoint",
                         why=why, cause="item" if item else None):
        run.notify("run_checkpoint", f"{why}. Then: wb run resume {run.name} (or wb run stop {run.name}).")
        return True
    return False


def _ack_items(run: Run) -> None:
    """Take each item's notice (the run's notify.jsonl) for the run: no session is woken for it,
    and the mod's idle net finds it acknowledged."""
    from . import cli
    for r in store.read_jsonl(run.dir / "notify.jsonl")[0]:
        if isinstance(r, dict) and isinstance(r.get("task"), str) and store.NAME_RE.match(r["task"]) \
                and isinstance(r.get("ts"), (int, float)):
            t = store.Task(r["task"])
            if t.exists and cli._acked(t) < r["ts"]:
                if cli.claim_ack(t, r["ts"]) and console.verbose():
                    console.detail("run", "item's notice taken for the run", run=run.name, task=t.name,
                                   kind=r.get("kind"))


STOPPED_BY_CLAUDE = "stopped by the reviewer"  # cli.cmd_stop's `last`: wb run stop's items


def _outside(st: dict) -> bool:
    """Whether a task's stop came from outside its step and holds it rather than ending it: an
    interruption (cli._interrupted: a restart, a killed runner, a shutdown's signal, an update),
    or a stop whose cause passes or is the user's to lift (held_infra: the day cap's in a round, a
    provider's rate limit, outage or refusal, a repo made local-only, `wb stop --all`). Only the
    first were held: an item the cap or its provider stopped mid-round was taken as null, its paid
    work discarded, never run again, past midnight under --overnight nor on wb run resume (the
    review of #1278, 2026-11-25). The rest of cli.stopped_outside's (a model that failed, a setup,
    a crash, a full disk, the repo gone, OpenCode unusable) end the item: its stage's on_failure,
    null by default, as #1278 has a failed item, and as wb resume --all leaves those for Claude's
    look (cli.INTERRUPTED, #544); held, each was resumed once and then woke Claude per item (the
    third review of #1278, 2026-11-25). Claude's own `wb stop` never is, whatever `infra` it left:
    one made while the task waited behind a told cap or Agents stop kept the wait's `spend`, and
    the driver resumed the item Claude gave up on, past midnight or once the cap was raised, its
    paid tokens unasked (#1588's waits, the bar loop, 2026-11-27); wb run stop's items are
    _resumable's (_run_stopped)."""
    from . import cli
    if st.get("last") == STOPPED_BY_CLAUDE:
        return False
    return st.get("phase") in ("stuck", "failed") and (
        cli._interrupted(st.get("last")) or cli.stopped_outside(st) in held_infra())


def held_infra() -> frozenset:
    """Status `infra` values _outside holds an item for."""
    from . import cli, runner
    return frozenset({runner.SPEND, "provider", runner.LOCAL_ONLY, cli.BAILED, runner.SIGNAL_INFRA, cli.UPDATE,
                      "restart", "runner died", routes.SOLO})


def _run_stopped(run: Run, name: str) -> bool:
    """Whether wb run stop stopped task ``name`` (journal `stopped`), not resumed since. Claude's
    own `wb stop <item>` leaves the same `last`, and wb run resume took that one up too (the
    review of #1278, 2026-11-25). Only a resume that ran ends it: wb run resume's refused at the day
    cap (an old journal's `resumed` ok false) let the next tick take the item as null (#1623)."""
    kinds = [r.get("kind") for r in _settled(run.journal()) if r.get("task") == name and (
        r.get("kind") == "stopped" or (r.get("kind") == "resumed" and r.get("ok")))]
    return bool(kinds) and kinds[-1] == "stopped"


def _held_stop(st: dict, run_stopped: bool) -> bool:
    """Whether a stopped item waits where it stopped while the run is driven: one stopped from
    outside its step (_outside), or one wb run stop stopped (``run_stopped``, _run_stopped's), as
    _resumable takes both up. Only the first were held: a wb run resume held at the run's budget
    (#1600) left wb run stop's items stopped, and the next tick took a report item as null, its
    paid work discarded, and read a code item as null, which escalated it to the next, paid role
    unasked (#1612, 2026-11-27). A refused resume never ends the hold (_resume_held, #1623)."""
    return _outside(st) or (run_stopped and st.get("last") == STOPPED_BY_CLAUDE)


def _resumable(run: Run, name: str, st: dict) -> bool:
    """Whether wb run resume takes item ``name`` up where it stopped: a stop from outside its step
    (_outside), or wb run stop's."""
    stage = next((r.get("stage") for r in run.journal() if r.get("kind") == "item" and r.get("task") == name), None)
    if stage in (run.spec.get("skip") or ()):
        return False  # the user skipped its stage: it stays stopped (#1577)
    return _outside(st) or (st.get("last") == STOPPED_BY_CLAUDE and _run_stopped(run, name))


def _resume_items(run: Run) -> list[str]:
    """The run's items a stop or an interruption left, `wb resume`d where they were, with a live
    runner's reaped first; their names. Only the restarts' and kills' were missing: a reboot's
    items in flight, failed RESTARTED, were taken as null by the next tick and never ran again,
    the very case resume is for (the review of #1278, 2026-11-25). Run by the driver as it starts
    (alive, so their notices are its), or by _resume under a live one."""
    from . import cli
    out = []
    for n in dict.fromkeys(run_tasks(run)):
        t = store.Task(n)
        if not t.exists:
            continue
        with store.locked(store.task_lock(n, HELD_LOCK)):  # the driver's _held at once: one resumes it
            if t.status.get("phase") in cli.LIVE:
                cli.reap(t, quiet=True)  # one notice at most: this resume is the news
            st = t.status
            if _resumable(run, n, st) and not cli.runner_alive(t):
                row = next(r for r in run.journal() if r.get("kind") == "item" and r.get("task") == n)
                stage = stage_by(run.flow, str(row.get("stage"))) or {}
                if _resume_held(run, stage, Item(stage=str(row.get("stage")), key=str(row.get("key")), task=n),
                                "resume"):
                    out.append(n)
    return out


# A held item's resume, one caller at a time (store.task_lock's kind): wb run resume under a live
# driver resumed it in its own process (_resume_items) while the status write it made woke the
# driver, whose tick resumed the same item (_held). The loser's wb resume was refused ("is
# queued"), journalled `held` and raised an item checkpoint offering wb discard of a task at work,
# and the run sat there after the item finished (#1799, 2026-12-04). Each decides under it, on
# the task's status read there.
HELD_LOCK = "held"


def _resume_held(run: Run, stage: dict, it: Item, by: str) -> bool:
    """`wb resume` of held item ``it``, by the driver (_held) or wb run resume (_resume_items):
    True when it runs again (journal `resuming` before wb resume, then `resumed` ok, ``by``:
    _settled). Every refusal keeps it held where it
    stopped, its state and work kept, until a resume that runs it: past the run's budget (a resume
    is a start, #1600) the run pauses there; refused with exit 3 (the day cap, which clears at
    midnight; a repo made local-only, Agents on the GPU: the user's to lift) it is journalled
    `held` and the run paused, or under --overnight at the cap tried again past midnight or a
    raised cap (the cap's `held` has its `day`, `cap` and the task's `model`); refused
    otherwise it is Claude's checkpoint. wb run resume's refusal journalled `resumed` ok false, which
    ended wb run stop's hold, so the next tick took a report item as null, its paid work dropped,
    and read a code item as null, escalated to the paid role unasked; the driver's own refusal
    other than exit 3 was its null (#1623, 2026-11-27)."""
    from . import cli
    if not cli.runner_alive(t := store.Task(it.task)):
        # what its killed runner left in flight, booked before the budget is asked: the run
        # resumed it with room only the ledger thought it had (#1801, 2026-12-04)
        meter.book_left(t)
    if over := _budget_stop(run, stage, paid_model(stage, it)):
        _pause_at_budget(run, over)
        return False
    mine = [x for x in _settled(run.journal()) if x.get("task") == it.task]
    last = mine[-1] if mine else {}
    model = store.Task(it.task).spec.get("model")
    if last.get("kind") == "held" and last.get("day") == meter.day() and last.get("cap") == meter.cap() \
            and last.get("model") == model:
        # the day cap's refusal, that day, cap and model: no wb resume and no row, as _refix_held
        # holds a refix. Each pass's `resuming` and `held` rows would wake the driver at once (#1543)
        code, why, resets = 3, last.get("why") or f"the day cap ({meter.RESETS})", True
    else:
        # journalled first, settled by the `resumed` or `held` row after it (_settled, #1801,
        # 2026-12-04): a driver that died after wb resume left the resume uncounted
        since = store.now()
        run.log(kind="resuming", task=it.task, by=by)
        r = _wb(["resume", it.task], run)
        if r.returncode == 0 or (r.returncode == 124 and _resume_reached(it.task, since)):
            run.log(kind="resumed", task=it.task, by=by, ok=True, why="")
            return True
        if t.status.get("phase") in (*cli.LIVE, "review"):
            # refused because it already runs again (a wb resume of the orchestrator's own): no
            # refusal to raise, and no `held` row to hold it once it ends (#1799)
            run.log(kind="resumed", task=it.task, by=by, ok=True, why="resumed already")
            return True
        code, why = r.returncode, _last_line(r)
        resets = code == 3 and meter.RESETS in (r.stderr or "") + (r.stdout or "")
        # _held reads its code; the cap's its day, cap and model too
        run.log(kind="held", task=it.task, by=by, code=code, why=why,
                **({"day": meter.day(), "cap": meter.cap(), "model": model} if resets else {}))
    if code != 3:
        _checkpoint(run, f"{it.task}'s resume was refused ({why}); its work is kept: wb run resume "
                         f"{run.name} tries it again, or wb discard {it.task}", item=True)
    elif not (resets and run.spec.get("overnight")) and \
            run.set_status_if(lambda x: x.get("phase") == "running", phase="paused", why=why):
        run.notify("run_paused", f"paused: {why}. Done work is kept, and {it.task} waits where it stopped: "
                                 f"wb run resume {run.name} once that allows")
    return False


def _going_on(t: store.Task) -> bool:
    """Whether a held item's task runs again (queued or at work, or at review since: resumed by
    another caller, whose wb resume refuses this one's), or its runner is still exiting (a
    signal's stop batches its notice for up to runner.SIGNAL_SETTLE): no resume from here now."""
    from . import cli
    return t.status.get("phase") in (*cli.LIVE, "review") or cli.runner_alive(t)


def _held(run: Run, stage: dict, it: Item) -> bool:
    """Whether item ``it``, stopped from outside its step (_outside) or by wb run stop (_held_stop,
    #1612), goes on rather than being taken as null: `wb resume`d here while the run runs; held
    for wb run resume while it doesn't.
    A resume refused with exit 3 (the day cap, which clears at midnight; a repo made local-only,
    Agents on the GPU: the user's to lift) holds it too, the run paused, or under --overnight
    tried again past midnight or a raised cap (_resume_held). A second stop from outside after the
    driver's resume is a checkpoint, Claude's call, never a loop of resumes (a spend stop aside:
    one a night, each past midnight). False for any other item. Every refusal holds it (_resume_held,
    #1623); past the run's budget the run pauses there: --overnight waits past the day cap only,
    never past the run's own budget (#1600)."""
    st = store.Task(it.task).status
    if not _held_stop(st, _run_stopped(run, it.task)):  # wb run stop's too (#1612)
        return False
    if not _going(run.status):
        return True
    with store.locked(store.task_lock(it.task, HELD_LOCK)):  # wb run resume's _resume_items too (#1799)
        t = store.Task(it.task)
        if _going_on(t):
            return True  # resumed meanwhile by wb run resume, or still exiting: the next pass sees
        if not _held_stop(st := t.status, _run_stopped(run, it.task)):
            return False
        return _held_locked(run, stage, it, st)


def _held_locked(run: Run, stage: dict, it: Item, st: dict) -> bool:
    """_held's decision for a held item, under its HELD_LOCK, on its status ``st`` read there."""
    from . import cli, runner
    mine = [r for r in _settled(run.journal()) if r.get("task") == it.task]
    if mine and mine[-1].get("kind") == "held" and mine[-1].get("code", 3) != 3:
        return True  # refused otherwise: at Claude's item checkpoint, which goes on, wb run resume's to retry
    why_out = cli.stopped_outside(st) or st.get("last") or "stopped"
    if _outside(st) and why_out != runner.SPEND and any(
            r.get("kind") == "resumed" and r.get("by") == "driver" and r.get("ok") for r in mine):
        _checkpoint(run, f"{it.task} was stopped from outside again ({why_out}: {st.get('last') or ''}); "
                         f"its work is kept: wb run resume {run.name} takes it up again, or wb discard {it.task}")
        return True
    _resume_held(run, stage, it, "driver")
    return True


def _cap_held(run: Run, stage: dict, it: Item, m) -> str | None:
    """The day cap's refusal of ``it``'s last start while it still holds (that day, that cap,
    and ``m``, the item's model now: stage_model, the one refused, or one the cap still
    refuses), else None. Each pass ran a refused wb start, journalled item and retry and wrote a
    spec, and the journal's write woke the driver at once: about 7 starts a second until
    midnight at the cap, under keep-awake (#1543, 2026-11-26). A cap the user raised tries
    again, and so does a role the pause's own advice moved to the GPU or a free model: held on
    the journal row alone, `wb run resume` paused again at once with the old line until
    midnight (#1543's review, 2026-11-26)."""
    if m is None:
        return None  # the GPU's: no day cap
    rows = [r for r in run.journal() if r.get("stage") == stage["id"] and r.get("key") == it.key
            and r.get("kind") in ("item", "retry")]
    last = rows[-1] if rows else {}
    if last.get("kind") != "retry" or last.get("day") != meter.day() or last.get("cap") != meter.cap():
        return None
    if last.get("model") == m.id:
        # the model wb start refused, the same day and cap: spend only grows, so it still
        # refuses. Asked again with meter.refusal's FIRST_TOKENS, a day within the item's spec
        # of the cap (about spec bytes / 4 at the input price, $0.015 on a $3/M model) passed
        # here and wb start, which counts the spec (runner.first_tokens), refused it each pass:
        # the spin again (#1543's second review, 2026-11-26)
        return last.get("why") or f"the day cap ({meter.RESETS})"
    from . import runner
    # another model: asked as wb start asks it, round 1's first request with the spec in it
    why = meter.refusal(m, item_role(stage, it), advice=False,
                        tokens=runner.first_tokens(prompt=_spec_of(run, stage, it)))
    return why if why and meter.RESETS in why else None  # any other refusal is wb start's to say


def _refix_held(run: Run, stage: dict, it: Item, code: store.Task) -> str | None:
    """The day cap's refusal of review ``it``'s refix to ``code`` while it still holds (that
    day, that cap, the code task's model: its rounds keep it), else None: as _cap_held holds
    a start, on the journal's `refix_held` row alone, so a pass at the cap runs no wb feedback
    and writes nothing, which would wake the driver at once (#1543); past midnight or a cap
    raised, wb feedback is asked again (#1589, 2026-11-27)."""
    rows = [r for r in run.journal() if r.get("stage") == stage["id"] and r.get("key") == it.key
            and r.get("kind") == "refix_held"]
    last = rows[-1] if rows else {}
    if last.get("day") == meter.day() and last.get("cap") == meter.cap() \
            and last.get("model") == code.spec.get("model"):
        return last.get("why") or f"the day cap ({meter.RESETS})"
    return None


def _pause_at_cap(run: Run, why: str) -> None:
    """A refix the day cap holds (_take): under --overnight the run goes on and the review waits
    for midnight; else the run paused, said once, as _start's cap pause is."""
    if run.spec.get("overnight"):
        return
    if run.set_status_if(_going, phase="paused", why=why):
        run.notify("run_paused", f"paused: {why}. Done work is kept, and a review's refix waits: "
                                 f"wb run resume {run.name} once the cap allows")


def _pause_solo(run: Run, why: str) -> None:
    """Subagents paused (Orchestrator only, 2026-12-07): no item or refix starts. Under --overnight
    the run waits and goes on by itself once the pause ends (each pass asks routes.admit, which
    writes nothing); else it pauses, said once, for wb run resume, as at the cap."""
    if run.spec.get("overnight"):
        return
    if run.set_status_if(_going, phase="paused", why=why):
        run.notify("run_paused", f"paused: {why}. Done work is kept: wb run resume {run.name} once subagents "
                                 "are back")


def _room(run: Run, stage: dict, st: dict, m) -> str | None:
    """Why stage's next item can't start now (None: it can): the run's items in flight, the
    provider's slots, a user's task waiting first, the GPU's one waiting item per stage."""
    from . import cli
    flying = [i for items in st.values() if isinstance(items, list) for i in items
              if isinstance(i, Item) and i.state == "running"]
    if len(flying) >= IN_FLIGHT:
        return f"{IN_FLIGHT} items in flight"
    if m is not None:
        if cli._api_slots_free(m) <= 0:
            return f"{models.api_provider(m)}'s slots are taken"
        if any(not store.Task(n).spec.get("run") for n in cli._api_pending(m)):
            return "a task of the user's waits for a slot first"
        return None
    mine = [i for i in st.get(stage["id"]) or () if i.state == "running" and i.task]
    for i in mine:
        s = store.Task(i.task).status
        if s.get("phase") == "queued" and s.get("leased") != s.get("pid"):
            return "one item of the stage already waits for the GPU"
    return None


BUDGET_SAID = "the run's budget: "  # _budget_stop's dollar line, which wb start's refusal carries (#1798)


def _budget_stop(run: Run, stage: dict, m) -> str | None:
    """Why the next start would pass the run's budget, or None."""
    spec = run.spec
    used = spent(run)
    if m is not None and not (meter.is_plan(m) or meter.is_free(m)):
        b = spec.get("budget_usd")
        floor = meter.request_floor(m) or 0.0
        if isinstance(b, (int, float)) and used["usd"] + floor > b:
            return (f"{BUDGET_SAID}{meter.usd(used['usd'])} spent of {meter.usd(b)}, and the next "
                    f"request can cost up to {meter.usd(floor)}")
    if m is None and isinstance(bm := spec.get("budget_min"), (int, float)) and used["gpu_min"] >= bm:
        return f"the run's GPU budget: {used['gpu_min']:g} of {bm:g} minutes used"
    return None


def _pause_at_budget(run: Run, why: str) -> None:
    """The run paused at ``why``, _budget_stop's, and said once: a start's, or a refix's (_take).
    Its amend is the budget's own: --budget-usd lifts none of the GPU minutes, so the run told to
    amend it paused again at the resume's next start (#1620, 2026-11-27; schedule.held_why's too)."""
    flag = "--budget-min" if why.startswith("the run's GPU budget") else "--budget-usd"
    if run.set_status_if(lambda x: x.get("phase") == "running", phase="paused", why=why):
        run.notify("run_paused", f"paused at {why}. Done work is kept: wb run report "
                                 f"{run.name}; wb run amend {run.name} {flag} N, then "
                                 f"wb run resume {run.name}")


def budget_hold(name: str | None, m, pause: bool = True, held: bool = False) -> str:
    """Why a paid round of run ``name``'s item on API model ``m`` waits now, else "": its run
    paused at its dollar budget (until wb run resume: an amend alone never resumes it), or open
    and past it, which pauses it here (``pause``) with _pause_at_budget's one notice. The runner
    asks it before the first round it sends (a task that waited for a provider slot) and before a
    move to the role's paid fallback (runner._budget_wait), and wb start before a run item's
    start on that fallback (cli._fallback_start): only the driver's starts were checked, so a
    refix queued for a slot ran its paid round once one freed while the run read paused at its
    budget, and a plan's item moved to the paid fallback unchecked (#1798, 2026-12-04). A run
    stopped or failed (wb run stop, close, wb stop --all: phase stopped first, its items' wb stop
    after; reap, wb run resume's first step; the driver's crash) holds too, past its budget or
    (``held``: the runner already waiting) at all, never paused here: only open was held, so its
    waiting items went on to their paid rounds the moment wb run stop wrote stopped (the review
    of #1798, 2026-12-04). A plan or free model, the GPU, a run gone, done or closed: ""."""
    if not name or m is None or getattr(m, "kind", None) != "api" or _paid(m) is None:
        return ""
    run = Run(name)
    st = run.status if run.exists else {}
    phase = st.get("phase")
    if phase not in (*OPEN, *HELD_PHASES):
        return ""
    if phase == "paused" and str(st.get("why") or "").startswith(BUDGET_SAID):
        return str(st["why"])
    over = _budget_stop(run, {}, m) or ""
    if phase in HELD_PHASES:
        return over or (f"run {name} is {phase}" if held else "")
    if over and pause:
        _pause_at_budget(run, over)
    return over


HELD_PHASES = ("stopped", "failed")  # a run wb run resume goes on from: its held items wait for it (#1798)


def tick(run: Run) -> bool:
    """One pass: take the items that ended, start what is ready and has room, raise a checkpoint or
    the end. False once the driver is done."""
    st0 = run.status
    if st0.get("phase") not in OPEN:
        return False
    _ack_items(run)
    flow = run.flow
    from . import cli
    _stop_skipped(run)  # one a pass started after the user's skip, at its last read of the stages
    st = state(run)
    held = set()  # items interrupted from outside: resumed, or waiting for wb run resume
    for s in stages(flow):  # the ends first: a report's object, a failed one's null
        for it in st.get(s["id"]) or ():
            # a code item's null is its task's (_live); a report's is the journal's, taken already
            if not it.task or it.state not in (("running", "null") if is_code(s) else ("running",)):
                continue
            t = store.Task(it.task)
            if not t.exists:
                continue
            if it.state == "running" and t.status.get("phase") in cli.LIVE:
                cli.reap(t, quiet=True)
            elif it.state == "running" and t.status.get("phase") is None:
                _half_started(t)
            if it.state == "running" and t.status.get("phase") == "asking" and (qid := t.status.get("asking")) \
                    and ask_mcp.is_open(t, qid):
                # nobody is told of an item's ask in a run (its notices are the driver's): a finder
                # asking for a path outside its lane held the GPU its 20-minute ask_timeout while
                # the other finder queued (the real GPU audit of #1278, 2026-11-26); as the bench does
                if ask_mcp.answer_once(t, qid, RUN_REFUSED):
                    console.say("run", "item's question refused: no one answers in a run", run=run.name,
                                task=it.task, id=qid)
            if t.status.get("phase") not in cli.LIVE and _held(run, s, it):
                held.add(it.task)
            elif not is_code(s) and it.state == "running" and t.status.get("phase") not in cli.LIVE:
                _take(run, s, it)
    st = state(run)
    if _going(run.status):
        for s in stages(flow):  # the decision model's stages first: their items go on at once
            if is_decide(s) and _decide_pass(run, s, st):
                st = state(run)
    for s in stages(flow):
        if not tasked(s):
            continue
        for it in st.get(s["id"]) or ():
            if it.task in held:
                continue
            if is_code(s) and it.state == "null" and s.get("on_failure", "checkpoint") == "checkpoint" \
                    and escalation(it.key) >= len(s.get("escalate") or []) \
                    and not any(r.get("kind") == "notice" and r.get("item") == it.task for r in run.journal()):
                # journalled only once raised: one that came at a checkpoint or a pause was marked
                # said and never raised after the resume (#1510)
                if _checkpoint(run, f"{it.task} ({s['id']} {it.key}) is {store.Task(it.task).status.get('phase')}: "
                                    f"{it.why}; the orchestrator decides it (wb feedback, wb resume or wb discard)", item=True):
                    run.log(kind="notice", notice="run_checkpoint", item=it.task)
    if _going(run.status):
        for s in stages(flow):
            if not tasked(s):
                continue
            for it in st.get(s["id"]) or ():
                if it.state != "pending" or not _going(run.status):
                    continue
                if s["id"] in (run.spec.get("skip") or ()):
                    break  # skipped since this pass read the stages (#1577): never started
                if it.task and store.Task(it.task).exists:  # started, its runner not up yet
                    continue
                m = paid_model(s, it)  # no task yet: its role's model now
                if _room(run, s, st, m):
                    break
                # Orchestrator only (2026-12-07): asked before wb start, so a pass writes nothing
                # (a refused start's journal row woke the driver at once: #1543's spin)
                if why := routes.admit():
                    _pause_solo(run, why)
                    break
                if why := _budget_stop(run, s, m):
                    _pause_at_budget(run, why)
                    break
                n = 1 + max([r.get("n") or 0 for r in run.journal() if r.get("kind") == "item"
                             and r.get("stage") == s["id"]] or [0])
                if (k := escalation(it.key)) and not any(r.get("kind") == "escalated" and r.get("stage") == s["id"]
                                                         and r.get("key") == it.key for r in run.journal()):
                    prev = escalation_key(it.key, k - 1) if k > 1 else re.sub(r"#e\d+\Z", "", it.key)
                    run.log(kind="escalated", stage=s["id"], key=it.key, after=prev, role=item_role(s, it))
                got, why = ("paused", capped) if (capped := _cap_held(run, s, it, m)) else _start(run, s, it, n, m)
                if got == "solo":
                    _pause_solo(run, why)
                    break
                if got == "budget":
                    _pause_at_budget(run, why)
                    break
                if got in ("not_run", "null"):
                    run.log(kind=got, stage=s["id"], key=it.key, why=why)
                    it.state = got
                elif got == "paused":
                    if run.spec.get("overnight"):
                        break  # the day cap's: tried again on the first pass past midnight (_cap_held)
                    # at an item's checkpoint too (_going, its cause kept): held only there, the run
                    # started paid items past midnight with nobody's wb run resume (#1543)
                    if run.set_status_if(_going, phase="paused", why=why):
                        run.notify("run_paused", f"paused: {why}. Done work is kept: wb run resume {run.name} "
                                                 "once the cap allows")
                    break
                else:
                    it.state, it.task = "running", run.task_name(s["id"], n)
                st = state(run)
    # a claude checkpoint whose inputs are all in: Claude feeds it (wb run feed)
    complete = st.get("_complete") or {}
    for s in stages(flow):
        if s.get("claude") and complete.get(s.get("from")) and st.get(s["id"]) is None:
            if not any(r.get("kind") == "notice" and r.get("stage") == s["id"] for r in run.journal()):
                n = len([i for i in st.get(s["from"]) or () if i.state == "done"])
                # never over an item's checkpoint: the resume acks that notice, and this one, journalled,
                # was never raised again, so the run sat running with nothing due (#1510, 2026-11-26).
                # It waits for the resume instead, journalled only once raised, so raised right after.
                if run.set_status_if(lambda x: x.get("phase") in ("running", "paused"),
                                     phase="checkpoint", why=claude_why(s), cause=None):
                    run.log(kind="notice", notice="run_checkpoint", stage=s["id"])
                    run.notify("run_checkpoint", f"stage {s['id']} is yours: {n} result(s) of {s['from']} are in "
                               f"(wb run report {run.name} --stage {s['from']}). Merge them, then wb run feed "
                               f"{run.name} {s['id']} --file <list.json>")
    _write_status(run, st)
    if complete.get(stages(flow)[-1]["id"]) and run.status.get("phase") == "running":
        return _finish(run)
    return True


def _write_status(run: Run, st: dict) -> None:
    """The pass's counts and spend in status.json, written only when one changed: the driver
    watches its run directory, and a write every pass woke it at once, a loop of 20 rewrites a
    second for as long as an item ran, each pass reading the whole ledger, and every `wb wait
    <run>` with it (the review of #1278, 2026-11-25)."""
    flow = run.flow
    used = spent(run)
    fields = {"stages": {s["id"]: _counts(st.get(s["id"])) for s in stages(flow) if not s.get("final")},
              "spent_usd": used["usd"], "gpu_min": used["gpu_min"], "budget_usd": run.spec.get("budget_usd"),
              "budget_min": run.spec.get("budget_min")}
    wrote = run.set_status_if(lambda cur: any(cur.get(k) != v for k, v in fields.items()), **fields)
    if wrote is not None and console.verbose():  # only a pass that changed them: never a line a pass
        console.detail("run", "counts", run=run.name, usd=fields["spent_usd"], gpu_min=fields["gpu_min"],
                       stages=" ".join(f"{sid}:" + ",".join(f"{k}={n}" for k, n in c.items() if n)
                                       for sid, c in fields["stages"].items()))


def _finish(run: Run) -> bool:
    rep = report_of(run.name)
    store.write_json(run.dir / "result.json", rep)
    if run.set_status_if(lambda x: x.get("phase") == "running", phase="review", why="its final stage is the orchestrator's",
                         pid=None):
        n = open_changes(rep["code"])
        tried = len({c["item"] for c in rep["code"] if c.get("tries") and c["phase"] not in store.CLOSED})
        aside = sum(1 for x in rep["not_run"] if x.get("set_aside"))
        run.notify("run_done", f"{len(rep['final'])} result(s), {len(rep['filtered'])} filtered, "
                   f"{len(rep['null'])} null, {len(rep['not_run'])} not run"
                   + (f" ({aside} set aside by the decision model: its report names each)" if aside else "")
                   + (f", {n} change(s) at review" if n else "")
                   + (f" ({tried} escalated: accept only the try wb run report names)" if tried else "")
                   + f" · {meter.usd(rep['spend']['usd'])}"
                   + f". Read it: wb run report {run.name}; decide each item, then wb run close {run.name}")
    return False


# The driver's SIGTERM (wb run stop, wb stop --all, wb update --stop, the web app's Stop) while it
# is inside an item's wb start: held until the start returns, then the driver exits. Exiting at
# once, subprocess.run SIGKILLed the wb start, and one killed between its task.json and its first
# status left a task with no phase, read as running for good: no runner, never reaped nor stopped,
# its stage and run never done (#1799, 2026-12-04). wb run stop waits 10 s for the driver, and a
# start returns at once (the runner does the slow part), so its items' stop still finds the item.
_TERM = {"held": 0, "pending": False}


def _on_term(*_) -> None:
    if _TERM["held"]:
        _TERM["pending"] = True
        return
    sys.exit(0)


@contextlib.contextmanager
def _term_held():
    _TERM["held"] += 1
    try:
        yield
    finally:
        _TERM["held"] -= 1
        if not _TERM["held"] and _TERM["pending"]:
            sys.exit(0)


def drive(name: str) -> None:
    """The detached driver: one per run (its `drive` lock), until the run leaves OPEN."""
    run = Run(name)
    from .watch import Watcher
    # The driver's life in the operator's log (2026-12-06: driver.log is empty while all is well,
    # and a driver that ended left no word anywhere): started, and how it exited, with the phase
    # it left the run in (an open one: nothing drives it now). Said here, never in _on_term: a
    # signal handler writes nothing. A SIGTERM's SystemExit is the one end no `except` below sees.
    how = "signal"
    try:
        with store.locked(lock := store.task_lock(name, "drive"), blocking=False):
            # its own pid, not spawn's: cli.detach's keep-awake wrapper (systemd-inhibit) is that one
            st = run.set_status(pid=os.getpid(), start=models._started(os.getpid()), machine=store.machine(),
                                pidns=store.pidns())  # #2017: its pid's namespace, as driver_alive reads
            console.say("run", "driver started", run=name, phase=st.get("phase"), machine=st.get("machine"))
            signal.signal(signal.SIGTERM, _on_term)
            store.tasks_dir().mkdir(parents=True, exist_ok=True)  # watched: an item's status moves there
            if run.status.get("phase") == "running":
                _resume_items(run)  # alive now: their notices are this driver's, before a tick takes one
            with Watcher(run.dir, store.tasks_dir()) as w:
                while tick(run):
                    try:  # `.lock` is QUIET (`wb events` skips it): beats for foreign-pidns `driver_alive` (#2017)
                        os.utime(lock)
                    except OSError:
                        pass
                    w.wait(TICK_S)
        how = "done"
    except BlockingIOError:
        how = ""  # never the run's driver: no exit to say
        print(f"run {name}: another driver holds it", file=sys.stderr)
        console.say("run", "driver refused: another driver holds the run", run=name)
        return
    except Exception as e:  # a bug: the run fails, said, never a silent stop
        how = "crashed"
        import traceback
        traceback.print_exc()
        console.say("run", "driver crashed", run=name, err=console.err(e))
        if run.set_status_if(lambda x: x.get("phase") in OPEN, phase="failed", why=f"the driver crashed: {e}"[:300],
                             pid=None):
            run.notify("run_failed", f"the driver crashed ({e}); its log: {run.dir / 'driver.log'}. Done work "
                                     f"is kept: wb run resume {name} starts a new driver")
    finally:
        try:
            run.set_status_if(lambda x: x.get("pid") == os.getpid(), pid=None)
        finally:
            if how:
                console.say("run", "driver exited", run=name, how=how, phase=_phase_now(run))


def _file_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def driver_alive(run: Run) -> bool:
    st = run.status
    pid = st.get("pid")
    if not isinstance(pid, int) or pid <= 0:
        return False
    if st.get("machine") not in (None, store.machine()):
        return True
    if store.other_pidns(st):
        from . import cli
        beat = max(_file_mtime(store.task_lock(run.name, "drive")), _file_mtime(run.dir / "status.json"))
        return bool(beat) and (time.time() - beat) < cli.PIDNS_BEAT_DEAD
    return models._alive(pid, st.get("start")) and models.runs(pid, "-m", "workbench.runs", "drive", run.name)


def spawn(run: Run) -> int:
    from . import cli, context
    env = context.detached_env()
    env.pop("WB_TASK", None)
    with open(run.dir / "driver.log", "a") as log:
        proc = cli.detach([sys.executable, "-X", "utf8", "-m", "workbench.runs", "drive", run.name],
                          awake=f"wb run {run.name}", cwd=PKG_ROOT, env=env, stdout=log, stderr=log)
    run.set_status(spawned=proc.pid)  # the driver writes its own pid (reap's grace covers the gap)
    console.say("run", "driver spawned", run=run.name, pid=proc.pid)
    return proc.pid


def reap(run: Run, quiet: bool = False) -> bool:
    """A run whose driver died while it was open: stopped, said once (run_stopped). True when.
    ``quiet``: no run notice, a restart's batch notice for its items saying it (cli._restart_notice)."""
    if run.status.get("phase") not in OPEN or driver_alive(run):
        return False
    if (time.time() - (run.status.get("updated_at") or 0)) < 5:
        return False  # just started: its driver may not have written its pid yet
    if run.set_status_if(lambda x: x.get("phase") in OPEN and not driver_alive(run), phase="stopped",
                         why="its driver died (a reboot, a kill)", pid=None):
        if quiet:
            run.log(kind="reaped")
        else:
            run.notify("run_stopped", f"its driver died; done work is kept. wb run resume {run.name} goes on "
                                      f"from its journal, wb run report {run.name} says what is in")
        return True
    return False


# --- the report ----------------------------------------------------------------------------------

def report_of(name: str) -> dict:
    """{final: [{key, result, trail}], results: [{key, result, trail}], filtered: [{key, why,
    result}], null: [{key, why}], not_run: [{key, why}], code: [{key, task, phase}], spend}: what
    the run's items returned, every item accounted for (no silent caps). `results`: the done items
    of a stage no later one reads (best-of's reviews), which no report showed though each was
    paid for (#1504, 2026-11-26). Agents' strings are data."""
    run = Run(name)
    if not run.exists:
        raise RuntimeError(f"no run {name!r} (wb run status lists them)")
    flow = run.flow
    st = state(run)
    by = {(i.stage, i.key): i for items in st.values() if isinstance(items, list) for i in items}
    sts = [s for s in stages(flow)]
    last = sts[-1]
    feeds = last.get("from") or next((s["id"] for s in reversed(sts[:-1])), None)
    read = {s.get("from") for s in sts}

    def trail(it):
        """What ``it`` came from, nearest first: each item up the `from` chain; a batch's
        members, each as its judge was given it (with its `id`), where a batch's trail stopped
        at None: lenses' and triage's judgments reached Claude without what they judged (#1134)."""
        out, cur, seen = [], it, set()
        while cur is not None and (cur.stage, cur.key) not in seen:
            seen.add((cur.stage, cur.key))
            src_stage = (stage_by(flow, cur.stage) or {}).get("from")
            if cur.members is not None:
                out += [{"stage": src_stage or cur.stage, "key": k, "result": v} for k, v in cur.members]
                break
            if cur.src is None:
                break
            cur = by.get((src_stage, cur.src))
            if cur is not None and not is_decide(stage_by(flow, cur.stage) or {}):  # its input, again
                out.append({"stage": cur.stage, "key": cur.key, "result": cur.output})
        return out
    held = {(r.get("stage"), r.get("key")): r.get("why") for r in run.journal() if r.get("kind") == "refix_held"}
    rep = {"run": name, "flow": flow.get("name"), "phase": run.status.get("phase"),
           "final": [], "results": [], "filtered": [], "superseded": [], "null": [], "not_run": [], "code": [], "pending": []}
    for s in sts:
        items = st.get(s["id"])
        if items is None and not s.get("final"):
            rep["pending"].append({"stage": s["id"], "why": "waits for its inputs"})
            continue
        for it in items or ():
            k = f"{s['id']}:{it.key}"
            # only a task there is: _start logs the item's task before wb start runs, so a code
            # item refused at its start (a role with no key) read "1 change(s) at review", and
            # the report named a task that never was (#1531, 2026-11-26), as cmd_close filters
            if is_code(s) and it.task and store.Task(it.task).exists:
                rep["code"].append({"key": k, "task": it.task, "phase": store.Task(it.task).status.get("phase")})
            # a done review's why is its refix not sent, and why: the final entry showed the
            # `changes` verdict alone, as if its must_fix had gone to the coder (#1589, 2026-11-27)
            said = {"why": it.why} if it.why else {}
            if it.state == "done" and s["id"] == feeds and not is_code(s):
                rep["final"].append({"key": k, "result": it.output, "trail": trail(it), **said})
            elif it.state == "done" and s["id"] not in read and not (is_code(s) or s.get("claude")):
                rep["results"].append({"key": k, "result": it.output, "trail": trail(it), **said})
            elif it.state == "filtered":
                rep["filtered"].append({"key": k, "why": it.why, "result": it.output})
            elif it.state == "superseded":
                rep["superseded"].append({"key": k, "why": it.why, "result": it.output})
            elif it.state == "null":
                rep["null"].append({"key": k, "why": it.why,
                                    **({"members": [mk for mk, _ in it.members]} if it.members else {})})
            elif it.state == "not_run" and is_decide(s) and (it.why or "").startswith("decide:"):
                # set aside by the decision model: with what it was, so the orchestrator can
                # overrule it; a key and a probability alone said nothing (#1722 review)
                rep["not_run"].append({"key": k, "why": it.why, "set_aside": True, "result": it.input})
            elif it.state == "not_run":
                rep["not_run"].append({"key": k, "why": it.why})
            elif it.state in ("pending", "running", "waiting"):
                why = held.get((s["id"], it.key))
                rep["pending"].append({"key": k, "task": it.task, **({"why": f"refix held: {why}"} if why else {})})
            for mk in unanswered(s, it):
                rep["not_run"].append({"key": f"{s['id']}:{mk}", "why": f"unjudged: {k} returned nothing for it"})
    for item, g in change_groups(run, [c["task"] for c in rep["code"]]):
        if len(g) > 1:  # one change, its tries the alternatives (#1597)
            keep = kept_try(g, run)
            for c in rep["code"]:
                if c["task"] in g:
                    c.update(item=item, tries=g, keep=keep)
    used = spent(run)
    rep["spend"] = {"usd": used["usd"], "budget_usd": run.spec.get("budget_usd"), "gpu_min": used["gpu_min"],
                    "budget_min": run.spec.get("budget_min")}
    rep["side"] = routes.run_side()  # the side its next items take (#1627)
    return rep


def report_lines(rep: dict, stage: str | None = None) -> list[str]:
    """The report as Claude reads it: short lines, each result as JSON (data)."""
    out = [f"run {rep['run']} · flow {rep['flow']} · {rep['phase']} · {meter.usd(rep['spend']['usd'])}"
           + (f" of {meter.usd(rep['spend']['budget_usd'])}" if rep["spend"].get("budget_usd") is not None else "")
           + (f" · GPU {rep['spend']['gpu_min']:g} min" if rep["spend"].get("gpu_min") else "")
           + (f" · {routes.RUN_SIDE_SAID[rep['side']]}" if rep.get("side") in routes.RUN_SIDE_SAID else "")]
    def js(v):
        return json.dumps(v, ensure_ascii=False, separators=(",", ":"))
    for what in ("final", "results", "filtered", "superseded", "null", "not_run", "pending"):
        rows = [r for r in rep[what] if stage is None or str(r.get("key", "")).startswith(f"{stage}:")
                or r.get("stage") == stage]
        if not rows:
            continue
        out.append(f"{what} ({len(rows)}):")
        for r in rows:
            if what in ("final", "results"):
                out.append(f"  {r['key']}: {js(r['result'])}" + (f"  ← {js([t['result'] for t in r['trail']])}"
                                                                if r["trail"] else "")
                           + (f"  ({r['why']})" if r.get("why") else ""))
            elif what in ("filtered", "superseded"):
                out.append(f"  {r['key']}: {r['why']}: {js(r['result'])}")
            elif what == "pending":
                out.append(f"  {r.get('key') or r.get('stage')}: {r.get('task') or r.get('why')}"
                           + (f" · {r['why']}" if r.get("task") and r.get("why") else ""))
            else:
                out.append(f"  {r['key']}: {r['why']}" + (f" (its items: {', '.join(r['members'])})"
                                                         if r.get("members") else ""))
    if stage is not None:  # a checkpoint's look at one stage: its every done item
        st = state(Run(rep["run"]))
        for it in st.get(stage) or ():
            if it.state == "done" and not any(r["key"] == f"{stage}:{it.key}" for r in rep["final"] + rep["results"]):
                out.append(f"  {stage}:{it.key}: {js(it.output)}")
    if rep["code"]:
        solo = [c for c in rep["code"] if not c.get("tries")]
        out.append("code (to review, accept or discard):"
                   + "".join(f"{',' if i else ''} {c['task']} {c['phase']}" for i, c in enumerate(solo)))
        for item in dict.fromkeys(c["item"] for c in rep["code"] if c.get("tries")):
            g = [c for c in rep["code"] if c.get("item") == item]
            tries = g[0]["tries"]
            out.append(f"  {item}: " + ", ".join(f"{c['task']} {c['phase']}" for c in g)
                       + f": alternatives for one change, the run escalated {', '.join(tries[:-1])} to {tries[-1]}: "
                       + tries_said(tries, g[0]["keep"], Run(rep["run"])))
    return out


def open_changes(code: list) -> int:
    """How many changes of report_of's ``code`` wait on Claude: an item's tries one (#1597)."""
    return len({c.get("item") or c["task"] for c in code if c["phase"] not in store.CLOSED})


def status_line(name: str) -> str:
    run = Run(name)
    st = run.status
    parts = [f"run {name}", f"flow {run.flow.get('name')}", st.get("phase") or "?"]
    for sid, c in (st.get("stages") or {}).items():
        bits = [f"{v} {k}" for k, v in c.items() if v]
        if bits:
            parts.append(f"{sid} " + ", ".join(bits))
    b = st.get("budget_usd")
    parts.append(meter.usd(st.get("spent_usd") or 0) + (f" of {meter.usd(b)}" if isinstance(b, (int, float)) else ""))
    line = " · ".join(parts)
    return line + (f"\n  why: {st['why']}" if st.get("why") and st.get("phase") != "running" else "")


def estimate(flow: dict, params: dict, exists: dict | None = None) -> tuple[float | None, float, list[str]]:
    """(dollars for the stages whose items are known now, GPU minutes for them, the stages whose
    count is known only as they run, and each stage's escalations to a paid API role, which run
    only when an item fails: escalate_models), from each card's `est` × meter.price; the items
    `unless_exists` skips (``exists``, existing's) cost nothing."""
    usd, mins, later = 0.0, 0.0, []
    priced = True
    for s in stages(flow):
        if not tasked(s):
            continue
        # an escalation runs only when an item fails: never in the figure, said as later when paid
        esc = [f"{s['id']}'s escalations to {role} (API)" for role, em in escalate_models(s)
               if em is not None and not (meter.is_plan(em) or meter.is_free(em))]
        if "items" not in s:
            later += [s["id"], *esc]
            continue
        later += esc
        n = len(_items_of(s, Run("-"), params)) - len((exists or {}).get(s["id"]) or ())
        n = min(n, int(s.get("max_items") or MAX_ITEMS)) * int(s.get("attempts") or 1)
        if (s.get("batch") or 1) > 1:
            n = math.ceil(n / s["batch"])
        # a code stage with no card is a coding task as the build card's (a flow wb flow import
        # made, a plan's "kind": "code"): counted as nothing, an API run read "estimate $0" and
        # spent its budget (#1590, 2026-11-27)
        try:
            est = cards.load(s["card"]).est if s.get("card") else \
                cards.load("build").est if s.get("kind") == "code" else {}
        except RuntimeError:
            est = {}
        m = stage_model(s)
        if m is None:
            mins += n * float(est.get("min") or 0)
            continue
        p = meter.price(m)
        if not p:
            priced = priced and (meter.is_plan(m) or meter.is_free(m))
            continue
        if n > 0 and not (est.get("in") or est.get("out")):
            priced = False  # a paid stage with no tokens to count (a card with no est): unpriced, never $0
            continue
        usd += n * (float(est.get("in") or 0) * p[0]["input"] + float(est.get("out") or 0) * p[0]["output"]) / 1e6
    return (round(usd, 4) if priced else None), mins, later


# --- wb flow import: a command file's prompt as a flow (#1278) ------------------------------------

ARGUMENTS = "$ARGUMENTS"
POSITIONAL = re.compile(r"\$[1-9]\b")
IMPORT_STAGE = "run"


def import_command(text: str, name: str, card: str | None = None, source: str = "") -> dict:
    """A slash command's Markdown (Claude Code's `.claude/commands/`, OpenCode's `command/`: an
    optional frontmatter, then the prompt) as a flow of one stage over a list param `items`, each
    item one task whose spec is the prompt with `$ARGUMENTS` as `{item}` (the plan's mapping, §3);
    the prompt's own braces kept as text (`{{`, `}}`). A code stage, or ``card``'s. RuntimeError
    with why: a positional `$1` (no item fills it), no prompt, or a flow validate refuses."""
    front, body = cards.parse(text)
    body = body.strip()
    if not body:
        raise RuntimeError("the file has no prompt after its frontmatter")
    if POSITIONAL.search(body):
        raise RuntimeError(f"{POSITIONAL.search(body).group(0)}: an imported command takes only {ARGUMENTS} "
                           "(each item fills it); write the flow yourself (reference/deep.md)")
    if ARGUMENTS not in body:  # the item still reaches the agent, after the command's own text
        body += f"\n\n{ARGUMENTS}"
    prompt = body.replace("{", "{{").replace("}", "}}").replace(ARGUMENTS, "{item}")
    stage = {"id": IMPORT_STAGE, **({"card": card} if card else {"kind": "code"}),
             "items": "{params.items}", "prompt": prompt}
    desc = front.get("description") if isinstance(front.get("description"), str) else ""
    flow = {"v": 1, "name": name, "description": desc or f"imported from {source or 'a command file'}",
            "params": {"items": "list"}, "stages": [stage, {"id": "claude", "final": True, "from": IMPORT_STAGE}]}
    if errs := validate(flow):
        raise RuntimeError("; ".join(errs[:6]))
    return flow


# --- a flow shared (#1463 P7): a bundle is a directory, or a git repo of one -----------------------
# bundle.json {v, flow, cards, schemas, skills, shipped_cards}; flows/<flow>.json; roles/<card>.md
# (the user's own cards only: a shipped one is the receiver's already); roles/schemas/<s>.json;
# skills/<skill>/ from the library. No marketplace: a path or a URL handed over, read by Claude.
BUNDLE = "bundle.json"
BUNDLE_MAX = 2 * 1024 * 1024  # bytes in a bundle's files, all told: flows, cards and skills are text


def _mine(path: Path | None, d: Path) -> bool:
    return bool(path) and path.resolve().parent == d.resolve()


def export_bundle(name: str, dest: Path) -> dict:
    """Flow ``name`` (the user's or the shipped one) as a bundle in ``dest`` (new or empty): the
    flow, the user's own cards and schemas its stages name, and the library skills those cards
    name. What it wrote, as bundle.json says."""
    import shutil
    from . import skills
    src = next((d / f"{name}.json" for _, d in flow_places() if (d / f"{name}.json").is_file()), None)
    if src is None:
        raise RuntimeError(f"no flow {name!r} (wb run flows)")
    if dest.exists() and any(dest.iterdir()):
        raise RuntimeError(f"{dest} isn't empty: a bundle goes in a new directory")
    flow = json.loads(src.read_text(encoding="utf-8"))
    flow.pop("from", None)  # the sender's shipped copy's mark: not the receiver's
    cards_named = sorted({s["card"] for s in flow.get("stages") or () if isinstance(s, dict) and s.get("card")})
    mine, shipped_cards, schemas, skill_names = [], [], set(), set()
    for s in flow.get("stages") or ():
        if isinstance(s, dict) and isinstance(s.get("schema"), str):
            schemas.add(s["schema"])
    for c in cards_named:
        card = cards.load(c)
        (mine if _mine(card.path, cards.roles_dir()) else shipped_cards).append(c)
        if card.schema:
            schemas.add(card.schema)
        skill_names.update(card.skills)
    my_schemas = sorted(n for n in schemas if _mine(cards.schema_path(n), cards.roles_dir() / "schemas"))
    lib = sorted(n for n in skill_names if (skills.library() / n / "SKILL.md").is_file())
    (dest / "flows").mkdir(parents=True)
    store.write_json(dest / "flows" / f"{name}.json", flow)
    for c in mine:
        (dest / "roles").mkdir(exist_ok=True)
        (dest / "roles" / f"{c}.md").write_bytes(cards.card_path(c).read_bytes())
    for n in my_schemas:
        (dest / "roles" / "schemas").mkdir(parents=True, exist_ok=True)
        (dest / "roles" / "schemas" / f"{n}.json").write_bytes(cards.schema_path(n).read_bytes())
    for n in lib:
        shutil.copytree(skills.library() / n, dest / "skills" / n, symlinks=False,
                        ignore=shutil.ignore_patterns(".git"))
    doc = {"v": 1, "flow": name, "cards": mine, "shipped_cards": shipped_cards, "schemas": my_schemas,
           "skills": lib}
    store.write_json(dest / BUNDLE, doc)
    return doc


def _bundle_files(root: Path) -> list[Path]:
    """A bundle's files, refused (RuntimeError) when one is a link, the whole past BUNDLE_MAX, or a
    flow, card or schema isn't named as its kind's names are."""
    files, size = [], 0
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if ".git" in rel.parts:
            continue
        if p.is_symlink():
            raise RuntimeError(f"{rel} is a link: a bundle holds files only")
        if p.is_file():
            size += p.stat().st_size
            files.append(p)
    if size > BUNDLE_MAX:
        raise RuntimeError(f"{size:,} bytes, over {BUNDLE_MAX:,}: a bundle is a flow, cards and skills")
    for p in files:
        rel = p.relative_to(root).parts
        if rel[0] == "flows" and not (len(rel) == 2 and p.suffix == ".json" and RUN_RE.match(p.stem)):
            raise RuntimeError(f"{p.relative_to(root)}: flows/ holds <flow>.json only")
        if rel[0] == "roles" and not ((len(rel) == 2 and p.suffix == ".md" and cards.NAME_RE.match(p.stem)) or
                                      (len(rel) == 3 and rel[1] == "schemas" and p.suffix == ".json"
                                       and cards.NAME_RE.match(p.stem))):
            raise RuntimeError(f"{p.relative_to(root)}: roles/ holds <card>.md and schemas/<schema>.json only")
    return files


def install_bundle(root: Path, force: bool = False) -> list[str]:
    """A bundle Claude has read, put in place: its flows in $WB_FLOWS, cards in $WB_ROLES, schemas in
    $WB_ROLES/schemas; never over the user's own without ``force``. Its skills stay out: each goes
    through the library (wb skill import, Claude's read, wb skill add). What it put where; a flow
    that then doesn't hold is taken out again (RuntimeError)."""
    _bundle_files(root)
    from . import scan
    if scan.verdict(scan.scan(root)) == "dangerous":
        raise RuntimeError("the scan says dangerous: nothing taken")
    moves = [(p, flows_dir() / p.name) for p in sorted((root / "flows").glob("*.json"))]
    moves += [(p, cards.roles_dir() / p.name) for p in sorted((root / "roles").glob("*.md"))]
    moves += [(p, cards.roles_dir() / "schemas" / p.name) for p in sorted((root / "roles" / "schemas").glob("*.json"))]
    if not moves:
        raise RuntimeError(f"{root}: no flows/, roles/ in it: not a bundle")
    there = [str(d) for _, d in moves if d.exists()]
    if there and not force:
        raise RuntimeError(f"yours already: {', '.join(there)} (--force replaces them)")
    old = {d: d.read_bytes() if d.exists() else None for _, d in moves}
    for p, d in moves:
        d.parent.mkdir(parents=True, exist_ok=True)
        store.replace_bytes(d, p.read_bytes())
    errs = []
    for p, _ in moves[:len(list((root / "flows").glob("*.json")))]:
        try:
            errs += [f"{p.stem}: {e}" for e in validate(load_flow(p.stem))]
        except RuntimeError as e:
            errs.append(f"{p.stem}: {e}")
    if errs:
        for d, b in old.items():
            if b is None:
                d.unlink(missing_ok=True)
            else:
                store.replace_bytes(d, b)
        raise RuntimeError("it doesn't hold here, nothing taken: " + "; ".join(errs))
    console.say("run", "bundle installed", files=len(moves), replaced=len(there), src=console.where(root))
    return [f"{p.relative_to(root)} -> {d}" for p, d in moves]


def cmd_flow_export(a) -> None:
    """wb flow export <name> [--to DIR] (#1463 P7)."""
    if not RUN_RE.match(a.name or ""):
        _die(f"{a.name!r}: a flow's name is lowercase letters, digits and hyphens, at most 24")
    dest = Path(a.to or a.name).expanduser().resolve()
    try:
        doc = export_bundle(a.name, dest)
    except (RuntimeError, OSError, ValueError) as e:
        _die(str(e))
    said = [f"cards {', '.join(doc['cards'])} (yours)" if doc["cards"] else "",
            f"schemas {', '.join(doc['schemas'])}" if doc["schemas"] else "",
            f"skills {', '.join(doc['skills'])}" if doc["skills"] else "",
            f"shipped cards named, not copied: {', '.join(doc['shipped_cards'])}" if doc["shipped_cards"] else ""]
    print(f"wrote {dest}: flow {a.name}" + "".join(f"; {s}" for s in said if s) +
          f"\nshare the directory, or a git repo of it; they take it with: wb flow import <dir or git URL>")


def _import_bundle(a) -> None:
    from . import scan, skills
    try:
        root, meta, found = skills.fetch(a.file)
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        # never str() of a timed-out child (2026-12-06): it is git clone's whole argv, the URL's
        # userinfo, a token, with it, on stderr
        _die(console.err(e) if isinstance(e, subprocess.TimeoutExpired) else str(e))
    if not (root / BUNDLE).is_file():
        if found:  # a Claude Code or Agent Plugins bundle: its skills, each through the library
            print(f"{meta['source']} is no flow bundle (no {BUNDLE}); its skills, each taken on its own:")
            for d in found[:40]:
                print(f"  wb skill import {a.file} --path {d.relative_to(root)}")
            return
        _die(f"{meta['source']}: no {BUNDLE} and no SKILL.md: nothing to take")
    try:
        _bundle_files(root)
    except RuntimeError as e:
        _die(f"{meta['source']}: {e}")
    findings = scan.scan(root)
    verdict = scan.verdict(findings)
    if a.install:
        if not Path(a.file).expanduser().is_dir():
            _die("--install takes the directory wb flow import printed, once the orchestrator has read it")
        try:
            put = install_bundle(root, a.force)
        except (RuntimeError, OSError, ValueError) as e:
            _die(str(e))
        skills_in = sorted(p.name for p in (root / "skills").iterdir() if p.is_dir()) if (root / "skills").is_dir() else []
        print("took:" + "".join(f"\n  {x}" for x in put) +
              "".join(f"\n  skill {s}: wb skill import {root / 'skills' / s}, then wb skill add as it says" for s in skills_in))
        return
    print(f"bundle from {meta['source']}" + (f"@{meta['rev'][:12]}" if meta["rev"] else "") +
          f"\nscan: {verdict}" + "".join(f"\n  {x}" for x in scan.lines(findings)))
    if verdict == "dangerous":
        import shutil
        if root.is_relative_to(store.home() / "imports"):
            shutil.rmtree(root, ignore_errors=True)
        _die("refused: don't take anything from this bundle")
    for p in _bundle_files(root):
        print(f"  {p.relative_to(root)}")
    print(f"\nread it all: {root}\nthen take it: wb flow import {root} --install")


def cmd_flow_import(a) -> None:
    src = Path(a.file).expanduser()
    if not (src.is_file() and src.suffix == ".md"):  # a bundle: a directory, or a git URL of one (#1463 P7)
        return _import_bundle(a)
    try:
        text = src.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        _die(f"{src}: {getattr(e, 'strerror', None) or e}")
    name = a.name or re.sub(r"[^a-z0-9-]+", "-", src.stem.lower()).strip("-")[:24]
    if not RUN_RE.match(name or ""):
        _die(f"{name!r} can't name a flow: --name, lowercase letters, digits and hyphens, at most 24")
    out = Path(a.out).expanduser() if a.out else flows_dir() / f"{name}.json"
    if out.exists() and not a.force:
        _die(f"{out} exists (--force replaces it)")
    try:
        flow = import_command(text, name, a.card, src.name)
    except RuntimeError as e:
        _die(f"{src}: {e}")
    out.parent.mkdir(parents=True, exist_ok=True)
    store.write_json(out, flow)
    how = f"--flow {name}" if out.resolve() == (flows_dir() / f"{name}.json").resolve() else f"--plan {out}"
    print(f"imported {src.name} as flow {name} ({out}): one {a.card or 'code'} task per item, "
          f"{ARGUMENTS} as {{item}}. Run it: wb run start <run> {how} --param items=<a,b,…>")


# --- what wb top --json carries of the runs (#1278): the pane's and the web's seam -----------------

def snapshot(live: bool = True) -> list[dict]:
    """Each run not closed, from its files alone (no state() rebuild, no reap: wb top ticks every
    2 s): `{run, flow, phase, why, alive, stages, spent_usd, budget_usd, budget_min, gpu_min,
    session, cwd}`, by its start. ``live`` False: `alive` None, no driver asked after (a `ps`
    each on macOS: the web's state is built on every change, chat.open_runs)."""
    out = []
    for name in all_runs():
        run = Run(name)
        st = run.status
        if st.get("phase") == "closed":  # before run.json, which carries the whole flow: the web's
            continue                     # state reads this on every change too (chat.open_runs)
        sp = run.spec
        out.append({"run": name, "flow": sp.get("flow_name") or run.flow.get("name"), "phase": st.get("phase"),
                    "why": st.get("why") or "", "alive": st.get("phase") in OPEN and driver_alive(run) if live else None,
                    "stages": st.get("stages") or {}, "spent_usd": st.get("spent_usd") or 0.0,
                    "budget_usd": st.get("budget_usd"), "budget_min": sp.get("budget_min"),
                    "gpu_min": st.get("gpu_min") or 0.0, "session": sp.get("session"), "cwd": sp.get("cwd"),
                    "created": sp.get("created")})
    return sorted(out, key=lambda r: r.get("created") or 0)


# --- wb run ----------------------------------------------------------------------------------------

def _die(msg: str, code: int = 1):
    # cli.die's: `wb: <msg>` on stderr and the exit status, as this printed them itself until
    # 2026-12-06, and the message kept for the command's record in the operator's log (console.py):
    # a refused `wb run …` was recorded with its exit status and no word of why
    from . import cli
    cli.die(msg, code)


def need(name: str) -> Run:
    run = Run(name)
    if not (RUN_RE.match(name or "") and run.exists):
        _die(f"no run {name!r} (wb run status lists them)")
    return run


def _past_cap(usd_: float, left: float) -> str:
    return (f"budget: {meter.usd(usd_)} asked, today's cap leaves {meter.usd(left)}: the cap pauses the run "
            "first (--overnight goes on past midnight)")


def _budget(flow: dict, a, said: list, clamped: list | None = None) -> tuple[float | None, float | None]:
    """(dollars, GPU minutes) the run may spend: --budget-usd, else the flow's, else what the day
    cap leaves today; never past the cap's rest (the cap still checks every start). A repo's flow
    (``clamped``, tighten's list) only lowers them: its budget_usd at most --budget-usd, else the
    cap's rest; its budget_min at most --budget-min."""
    c = meter.cap()
    left = None if c is None else max(0.0, round(c - meter.today()["usd"], 4))
    if clamped is not None:
        top = a.budget_usd if a.budget_usd is not None else left
        mine = flow.get("budget_usd")
        if mine is not None and top is not None and mine > top:
            clamped.insert(0, f"budget {meter.usd(mine)} -> {meter.usd(top)} "
                              f"({'your --budget-usd' if a.budget_usd is not None else 'your cap left today'})")
        usd_ = top if mine is None else mine if top is None else min(mine, top)
        if mine is None and a.budget_usd is None and left is not None:
            said.append(f"budget: today's cap left, {meter.usd(left)} (--budget-usd sets less)")
        elif left is not None and usd_ is not None and usd_ > left and not a.overnight:
            said.append(_past_cap(usd_, left))  # as a user's flow is told (the review, 2026-12-03)
        mins = flow.get("budget_min")
        if mins is not None and a.budget_min is not None and mins > a.budget_min:
            clamped.insert(1 if len(clamped) and clamped[0].startswith("budget ") else 0,
                           f"budget_min {mins:g} -> {a.budget_min:g} (your --budget-min)")
        return usd_, a.budget_min if mins is None else mins if a.budget_min is None else min(mins, a.budget_min)
    usd_ = a.budget_usd if a.budget_usd is not None else flow.get("budget_usd")
    if usd_ is None:
        usd_ = left
        if left is not None:
            said.append(f"budget: today's cap left, {meter.usd(left)} (--budget-usd sets less)")
    elif left is not None and usd_ > left and not a.overnight:
        said.append(_past_cap(usd_, left))
    mins = a.budget_min if a.budget_min is not None else flow.get("budget_min")
    return usd_, mins


def _unattended(flow: dict, given: str | None, clamped: list | None) -> str:
    """The run's `unattended` (#1710): --unattended, else the flow's, else refuse. A repo's flow
    (``clamped``, tighten's list) may only tighten it: its `refuse` under the user's `fail` is
    clamped, and said."""
    from . import permit
    mine = flow.get("unattended") if permit.valid(flow.get("unattended")) else None
    if clamped is None:
        return given or mine or permit.DEFAULT
    if mine and given and permit.stricter(mine, given) != mine:
        clamped.append(f"unattended {mine} -> {given} (your --unattended)")
    return permit.stricter(given or permit.DEFAULT, mine or permit.DEFAULT)


def cmd_start(a) -> None:
    from . import cli, context
    if not RUN_RE.match(a.name or ""):
        _die("a run's name: lowercase letters, digits and hyphens, at most 24 (its items are <run>-<stage>-<n>)")
    if why := routes.admit():  # Orchestrator only (2026-12-07): no run's items while subagents are paused
        _die(why, 3)
    if why := taken(a.name):
        _die(why)
    if bool(a.flow) == bool(a.plan):
        _die("--flow <name> or --plan <file>, one of them (wb run flows lists the flows)")
    if a.overnight and a.budget_usd is None:
        _die("--overnight goes with --budget-usd: a run past midnight has a budget of its own")
    source = flow_source(a.flow, a.plan)
    try:
        flow = load_flow(a.flow, a.plan, source)
    except RuntimeError as e:
        _die(str(e))
    # a subdirectory is the repo it is in, as wb start's --repo: from repo/packages/web (a
    # monorepo's package, or Claude's Bash cwd moved) every flow command and deepcode was refused
    # "is no git repository" (#1494, 2026-11-26). The run reads the repo from its top (files params
    # and base); each item starts from the directory given, so wb start finds its package there
    start_dir = Path(a.repo or os.getcwd()).resolve()
    try:
        repo = gitops.toplevel(start_dir).resolve()
    except gitops.GitError:
        _die(f"{start_dir} is no git repository (--repo)")
    base = gitops.base_commit(repo, a.base or "HEAD")
    if not base:
        _die(f"no commit {a.base or 'HEAD'} in {repo}")
    try:
        given = [*(parse_args(flow, a.args) if getattr(a, "args", None) else []), *(a.param or [])]
        params = parse_params(flow, given, repo, base, repo if source == "repo" else None)
        for s in stages(flow):  # a json param that holds no list: refused, dry run or not (#1601)
            _items_of(s, Run("-"), params)
        exists = existing(flow, params, repo, base)
    except (RuntimeError, gitops.GitError) as e:
        _die(str(e))
    said: list[str] = []
    clamped: list[str] | None = None
    if source == "repo":  # before the roles are probed: a role a clamp takes off API isn't refused for it
        try:
            flow, clamped = tighten(flow, repo)
        except RuntimeError as e:
            _die(str(e))
    side = routes.run_side()
    for s in stages(flow):  # an API role with no cap, or that can't run, is refused before any file is written
        if not tasked(s):
            continue
        for k in range(len(s.get("escalate") or []) + 1):  # its escalate roles' too
            probe = Item(s["id"], "1" + (f"#e{k}" if k else ""), None)
            if why := role_cant_run(item_role(s, probe), side):  # wb start's exit 3, before a driver (#1532)
                _die(f"stage {s['id']}: {why}", 3)
            m = stage_model(s, probe)
            if m is not None and not (meter.is_plan(m) or meter.is_free(m)) and meter.cap() is None:
                _die(f"stage {s['id']} runs on {m.id} (role {item_role(s, probe)}), and {meter.no_cap()}")
    usd_, mins = _budget(flow, a, said, clamped)
    unattended = _unattended(flow, getattr(a, "unattended", None), clamped)
    if clamped:  # one line, never asked (#1720): what this repo's flow asked past your settings
        said.insert(0, "repo flow: " + "; ".join(clamped))
    ctx = a.context or ""
    if a.context_file:
        try:  # said, never a traceback (the review of #1278, 2026-11-25)
            ctx = Path(a.context_file).expanduser().read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            _die(f"--context-file {a.context_file}: {getattr(e, 'strerror', None) or e}")
    ctx = ctx or flow.get("context") or ""
    if len(ctx) > CUTS["context"]:
        # run.json keeps it whole and each spec's {context} is cut there, said (runs._text): cut
        # here first, the spec's cut note never showed and past 4,000 characters went unsaid
        # (#1519, 2026-11-26)
        said.append(f"context: {len(ctx):,} characters, the first {CUTS['context']:,} go in each spec's {{context}}")
    est_usd, est_min, later = estimate(flow, params, exists)
    roles = ", ".join(dict.fromkeys(f"{s['id']} {stage_role(s)}" + (" (API)" if stage_model(s) else " (GPU)")
                                    + "".join(f", then {role} ({'API' if em else 'GPU'})"
                                              for role, em in escalate_models(s))
                                    for s in stages(flow) if tasked(s)))
    est = (meter.usd(est_usd) if est_usd is not None else "unpriced") + (f", GPU ~{est_min:g} min" if est_min else "")
    # tracked files only, as wb start's (#1322): every item starts from the base without them,
    # and the driver drops each wb start's own note, so a whole run of paid items worked on the
    # tree without the edits it was about, unsaid (#1570, 2026-11-26)
    dirty = [] if not gitops.git(repo, "status", "--porcelain", "--untracked-files=no").strip() else \
        [f"note: the repo has uncommitted changes; every item starts from {a.base or 'HEAD'} without them"]
    if getattr(a, "dry_run", False):
        for line in dry_run(a.name, flow, params, exists, ctx, base, est, later, usd_) + dirty:
            print(line)
        for line in said:
            print(line)
        return
    d = run_dir(a.name)
    d.mkdir(parents=True)
    for sub in ("inbox", "outputs", "specs"):
        (d / sub).mkdir()
    sha = flow_sha(flow)
    flow = settled(flow)
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID")
    oc = "" if sid else store.opencode_session()
    ag = "" if (sid or oc) else store.agy_session()
    spec = {"name": a.name, "flow": flow, "flow_name": flow["name"], "flow_sha": sha, "source": source,
            "params": params, **({"exists": exists} if exists else {}),
            "context": ctx, "repo": str(repo),
            # the repository's own git dir: where its checkout lives once `repo` is removed (#1930)
            **({"git_common": str(common)} if (common := gitops.common_dir(repo)) else {}),
            # and the package its items get (cli._package from it, wb start's walk: their
            # `subdir`, null for a plain subdirectory): the run's directory scope (_run_near)
            **({"package_dir": str(start_dir), "subdir": _package_of(repo, start_dir, base)}
               if start_dir != repo else {}), "base": base,
            # the branch it started from: its items get --base <sha>, which records no branch,
            # and wb accept --merge merged one into whatever branch was checked out by then
            # (#1541, 2026-11-26); null for a detached HEAD, tag or commit, as a task's
            "base_ref": a.base, "base_branch": gitops.start_branch(repo, a.base or "HEAD"), "cwd": os.getcwd(), "budget_usd": usd_, "budget_min": mins,
            "overnight": bool(a.overnight), "trial": bool(a.trial), "no_claude_md": bool(a.no_claude_md),
            # what an ask nobody answers does in the conversation that started it (#1710, permit.thread_mode)
            "unattended": unattended,
            **({"headless_thread": ht["thread"]} if (ht := cli._headless_caller()) else {}),
            "side": routes.run_side(),  # as it started; the items read it live (#1627)
            "created": store.now(),
            **({"session": sid} if sid else {}),
            # or an OpenCode driver session's (#1309, as wb start's task.json): `wb run stop` and
            # `wb stop --all` there take its runs, the Claude Code mod's never by directory; under a
            # scheduled OpenCode fire, its fire pid (`cli._headless_fire`, #1906)
            **({"session": oc, "session_kind": "opencode"} if oc else {}),
            **({"session": ag, "session_kind": "agy"} if ag else {}),
            "driver": {"python": sys.executable, "machine": store.machine(),
                       **(cli._headless_fire() if (oc or ag) else {})},
            **({"claude_pid": int(pid), "claude_start": models._started(int(pid))}
               if (pid := os.environ.get("CLAUDE_PID", "")).isdigit() else {})}
    store.write_json(d / "run.json", spec)
    Run(a.name).set_status(phase="running", why="", stages={}, spent_usd=0.0, budget_usd=usd_)
    run = Run(a.name)
    run.log(kind="start", flow=flow["name"], flow_sha=spec["flow_sha"])
    console.say("run", "started", run=a.name, flow=flow["name"], source=source, sha=str(sha)[:12],
                repo=console.where(repo), base=str(base)[:12], budget_usd=usd_, budget_min=mins,
                overnight=bool(a.overnight) or None)
    pid = spawn(run)
    side = routes.RUN_SIDE_SAID.get(routes.run_side())
    print(f"run {a.name}: flow {flow['name']} ({source}) · {roles}" + (f" · {side} (wb deepmode side)" if side else "")
          + f" · estimate {est}"
          + (f" (and {', '.join(later)} as their items come)" if later else "")
          + (f" · budget {meter.usd(usd_)}" if usd_ is not None else "") + f" · driver pid {pid}")
    for line in dirty + said:
        print(line)
    # its notices wake the session that started it, through the mod or the OpenCode plugin, as a
    # task's do (#1278's S9); with neither, wb wait in the background is the wake (#1278's review)
    print(f"stop: wb run stop {a.name}. Its notices (a checkpoint, a pause, the end) wake this session as a "
          f"task's do: end your turn; without the mod or the OpenCode plugin, wb wait {a.name} in the "
          f"background, again after each. Don't poll.")


def dry_run(name: str, flow: dict, params: dict, exists: dict, ctx: str, base: str, est: str,
            later: list[str], usd_) -> list[str]:
    """`wb run start --dry-run` (#1295): what the run would do, writing and starting nothing: a
    line per stage (its role and side, where its items come from), the first item's spec of each
    stage whose items are known before the run (cut at DRY_SPEC_CUT), and the estimate."""
    out = [f"dry run {name}: flow {flow['name']} at {base[:12]} (nothing written, nothing started)"]
    for s in stages(flow):
        sid = s["id"]
        if s.get("final"):
            out.append(f"  {sid}: final, yours" + (f" (over {s['from']})" if s.get("from") else ""))
            continue
        if s.get("claude"):
            out.append(f"  {sid}: a checkpoint of yours over {s['from']} (wb run feed)")
            continue
        if is_decide(s):
            try:
                at = f"{threshold_of(s, params):g}"
            except ValueError as e:
                at = f"nothing ({e}: it passes every one on)"
            out.append(f"  {sid}: the decision model over {s['from']}"
                       + (f" split by {s['split']}" if s.get("split") else "")
                       + f" · with decide on suggest, sets aside an item at or over {at}; otherwise passes every one on")
            continue
        side = "API" if stage_model(s) else "GPU"
        what = s.get("card") or "code"
        if "items" in s:
            n = len(_items_of(s, Run("-"), params))
            skip = len((exists or {}).get(sid) or ())
            src = f"{n} item(s)" + (f" from {s['items']}" if isinstance(s["items"], str) else "") + \
                (f", {skip} skipped: exists at base" if skip else "")
            cap = int(s.get("max_items") or MAX_ITEMS)
            if n - skip > cap:
                src += f", {n - skip - cap} past max_items {cap}"
        else:
            src = f"from {s['from']}" + (f" split by {s['split']}" if s.get("split") else "") + \
                (", once all are in" if s.get("flow") == "barrier" else ", as each comes")
        att = int(s.get("attempts") or 1)
        then = "".join(f" · then {role} ({'API' if em else 'GPU'})" for role, em in escalate_models(s))
        out.append(f"  {sid}: {what} on {stage_role(s)} ({side}){then} · {src}" + (f" · {att} attempts" if att > 1 else "")
                   + (f" · batches of {s['batch']}" if (s.get("batch") or 1) > 1 else ""))
    for s in stages(flow):
        if "items" not in s or s.get("final") or s.get("claude"):
            continue
        there = set((exists or {}).get(s["id"]) or ())
        first = next((v for v in _items_of(s, Run("-"), params)
                      if not (there and unless_path(s, v, params) in there)), None)
        if first is None:
            continue
        b = int(s.get("batch") or 1)
        if b > 1:  # the first batch, its members as the judge gets them
            first = [member(str(i + 1), v) for i, v in enumerate(_items_of(s, Run("-"), params)[:b])]
        text = render(s.get("prompt") or DEFAULT_PROMPT, {
            "item": first, "params": params,
            "context": ctx, "run": name, "stage": s["id"], "base": base})
        cut = text if len(text) <= DRY_SPEC_CUT else text[:DRY_SPEC_CUT] + f"\n[… {len(text) - DRY_SPEC_CUT:,} characters more]"
        out += [f"--- {s['id']}'s first item's spec ---", cut]
    out.append(f"estimate {est}" + (f" (and {', '.join(later)} as their items come)" if later else "")
               + (f" · budget {meter.usd(usd_)}" if usd_ is not None else ""))
    return out


def _package_of(repo, start_dir, base) -> str | None:
    """The package (repo-relative, or None) that wb start gives a run's items: they start with
    `--repo <package_dir>` from the run's `cwd`, and cli._package walks up from there."""
    from . import cli
    try:
        return cli._package(Path(repo), Path(start_dir), base or "HEAD")
    except (OSError, ValueError):
        return None


def _run_near(sp: dict, where) -> bool:
    """Whether a run is in directory `where`'s scope, by cli._scope's directory rule for its
    items' tasks: its `cwd` or `repo` is `where` or inside it, or `where` is inside the spot its
    items get: their package (run.json `subdir`, repo/subdir), else its `cwd` when that is inside
    the repo, else the repo (real paths, case folded where the file system ignores case).
    Inside the repo alone, a monorepo's sibling package claimed the run: `wb stop --all --repo
    /mono/pkgB` stopped pkgA's driver and left its items, which _scope left pkgA's, running
    (#1792's review, 2026-12-04; #695 for tasks). Its `package_dir` (where `wb run start` ran,
    each item's --repo) is no spot of its own: from /r with --repo /r/src, or from
    /mono/pkgA/src, `--repo /r/lib` or `/mono/pkgA/test` stopped every item and left the driver
    starting more (the second review, 2026-12-04). A run from before `subdir` was recorded has
    its package found again from `package_dir`. From ~ or /, only a run started in that very
    directory. A run recording neither is everyone's."""
    cwd, repo = sp.get("cwd"), sp.get("repo")
    if not cwd and not repo:
        return True
    fold = store.folds_case(where)
    real = lambda p: Path(os.path.realpath(p).lower() if fold else os.path.realpath(p))  # noqa: E731
    here = real(where)
    if here in (real(Path.home()), Path("/")):
        return bool(cwd) and real(cwd) == here
    sub = sp["subdir"] if "subdir" in sp else \
        repo and sp.get("package_dir") and _package_of(repo, sp["package_dir"], sp.get("base"))
    spot = repo and (real(Path(repo) / sub) if sub else None)
    cwd, repo = cwd and real(cwd), repo and real(repo)
    spot = repo and (spot or (cwd if cwd and cwd.is_relative_to(repo) else repo))
    return bool(cwd and cwd.is_relative_to(here)
                or repo and (repo.is_relative_to(here) or here.is_relative_to(spot)))


def _runs_in_scope(a) -> list[Run]:
    """The runs of the caller's scope (cli._caller): a run a session recorded is that session's;
    any other, or every run when no session is given (`--repo` alone, from a terminal), goes by
    directory. `--repo` without a session id scoped nothing, so `wb stop --all --repo alpha`
    stopped beta's run too (#1792, 2026-12-04)."""
    from . import cli
    where, sessions, _ = cli._caller(a)
    ht = cli._headless_scope() if where or sessions else ""
    out = []
    for n in all_runs():
        run = Run(n)
        sp = run.spec
        if ht:  # a conversation wb runs for an agent: its own thread's runs alone (#1815)
            if sp.get("headless_thread") != ht and sp.get("session") not in (sessions or ()):
                continue
        elif sessions and sp.get("session"):
            if sp["session"] not in sessions:
                continue
        elif where and not _run_near(sp, where):
            continue
        out.append(run)
    return out


def cmd_status(a) -> None:
    runs_ = [need(a.name)] if a.name else [r for r in _runs_in_scope(a) if a.all or r.status.get("phase") != "closed"]
    for r in runs_:
        reap(r)
    if a.json:
        print(json.dumps([{"run": r.name, "flow": r.flow.get("name"), **r.status} for r in runs_]))
        return
    if not runs_:
        print("no open runs" + ("" if a.all else " (--all lists closed ones too)"))
    for r in runs_:
        print(status_line(r.name))


def cmd_report(a) -> None:
    run = need(a.name)
    reap(run)
    rep = report_of(run.name)
    if a.stage and stage_by(run.flow, a.stage) is None:
        _die(f"run {run.name} has no stage {a.stage!r}")
    if a.json:
        print(json.dumps(rep, ensure_ascii=False))
        return
    for line in report_lines(rep, a.stage):
        print(line)


def _resume(run: Run) -> str:
    """The run running again, its driver started unless one lives: '' or why not. The items a
    stop or an interruption left go on where they were (_resume_items): by the new driver as it
    starts, so their notices are its, or here under a live one."""
    if why := _ended(run):
        return why
    run.set_status(phase="running", why="")
    _ack_run(run)
    if driver_alive(run):
        _resume_items(run)
        return ""
    spawn(run)
    return ""


def _ended(run: Run) -> str:
    """Why run can't go on (closed, or at its end, `review`), else ''. wb run feed skipped it, and
    on a closed run set the phase back to running and spawned a driver (the review of #1278)."""
    phase = run.status.get("phase")
    return f"run {run.name} is {phase}" if phase in ("closed", "review") else ""


def _ack_run(run: Run) -> None:
    rows = [r for r in store.notices(runs=True) if r.get("run") == run.name and "task" not in r]
    if rows:
        run.claim_ack(max(r["ts"] for r in rows))


def claude_why(stage: dict) -> str:
    """The status `why` of the checkpoint tick raises at a `claude` stage (awaiting_feed reads it)."""
    return f"stage {stage['id']} is the orchestrator's"


def claude_whys(stage: dict) -> tuple[str, ...]:
    """claude_why's text and its old one, "stage X is Claude's" until 2026-12-03 (the owner,
    2026-12-02: "a workbench orchestrator may technically be anything"): a run raised before the
    reword still reads as raised."""
    return claude_why(stage), f"stage {stage['id']} is Claude's"


def awaiting_feed(run: Run) -> dict | None:
    """The `claude` stage whose inputs are all in, whose checkpoint tick has raised (its notice
    row journalled, or the status that raises it written) and that Claude hasn't fed yet, or None.
    Unraised, it sits under an item's checkpoint, and only the resume lets tick raise it (#1510):
    #1546's refusal took that resume too, exit 1, and the merge was never raised (#1546's review,
    2026-11-26)."""
    cur = run.status  # before the journal: the raise writes it first
    st = state(run)
    complete = st.get("_complete") or {}
    raised = {r.get("stage") for r in run.journal() if r.get("kind") == "notice" and r.get("stage")}
    # the raise is its status, the journal row a moment after: read between the two, a held fire
    # named `wb run resume` for the merge and a resume there went through, #1546's wedge (CI,
    # 2026-12-02: check run 46973753648, suite (6), test_runs' claude checkpoint test)
    if cur.get("phase") == "checkpoint" and not cur.get("cause"):
        raised |= {s["id"] for s in stages(run.flow) if s.get("claude") and cur.get("why") in claude_whys(s)}
    return next((s for s in stages(run.flow) if s.get("claude") and complete.get(s.get("from"))
                 and st.get(s["id"]) is None and s["id"] in raised), None)


def cmd_resume(a) -> None:
    run = need(a.name)
    reap(run)
    # at a claude stage only its feed goes on: a resume set the run running, acked the checkpoint
    # tick raises once, and left it with nothing due, every later scheduled fire skipped (#1546)
    if not _ended(run) and (s := awaiting_feed(run)):
        _die(f"run {run.name} waits for the orchestrator's merge at stage {s['id']}: wb run report {run.name} --stage "
             f"{s['from']}, then wb run feed {run.name} {s['id']} --file <list.json> (a resume can't go on)")
    phase = run.status.get("phase")
    if phase == "running" and driver_alive(run):
        print(f"run {run.name} is running")
        return
    if why := routes.admit():  # Orchestrator only (2026-12-07): it would only pause again
        _die(why, 3)
    if why := _resume(run):
        _die(why)
    print(f"resumed {run.name}: done work kept, the rest goes on")


def _stop_driver(run: Run) -> None:
    # a driver just spawned writes its pid within a moment: wait for it, or a stop missed it
    deadline = time.time() + 5
    while not driver_alive(run) and isinstance(sp := run.status.get("spawned"), int) and sp > 0 \
            and models._alive(sp) and time.time() < deadline:
        time.sleep(0.1)
    # status.json is read once: the driver clears its pid as it ends, and a second read between
    # the check and the kill handed wait_exit None (the WSL nightly, 2026-11-27)
    st = run.status
    pid = st.get("pid")
    if driver_alive(run) and isinstance(pid, int) and pid > 0 and not store.elsewhere(st):
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError as e:
            console.detail("run", "driver's SIGTERM not sent", run=run.name, pid=pid, err=console.err(e))
        from .watch import wait_exit
        if not wait_exit(pid, 10):  # it outlives the stop: its items' stop goes on without it
            console.say("run", "driver still alive 10 s after its SIGTERM", run=run.name, pid=pid)


def cmd_stop(a) -> None:
    run = need(a.name)
    # the web app's Stop (settings.py's run row): the user's, so the run's session hears of it as a
    # notice (Claude's own stop is news to no one); a run-* row is no settings change (#1278's S12)
    web = store.web_child() and store.caller_kind() == "terminal"
    stopped = stop(run, WEB_STOP if web else "stopped (wb run stop)")
    if stopped is None:
        _die(f"run {run.name} is {run.status.get('phase')}, not running")
    if web:
        run.notify("run_stopped", f"{WEB_STOP}; done work is kept"
                   + (f", and {len(stopped)} item(s) stopped" if stopped else "")
                   + f". wb run report {run.name} says what is in; wb run resume {run.name} goes on, on the user's word")
    print(f"stopped {run.name}" + (f" and {len(stopped)} item(s): {', '.join(stopped)}" if stopped else "")
          + f". Done work is kept: wb run report {run.name}; wb run resume {run.name} goes on")


def stop(run: Run, why: str, items: bool = True) -> list[str] | None:
    """Stop the driver, then (``items``) the items still running: the run kept, stopped. None when
    it wasn't open. wb stop --all stops the items itself, with every other task."""
    if run.status.get("phase") not in OPEN:
        return None
    run.set_status(phase="stopped", why=why)
    _stop_driver(run)
    out = []
    for n in run_tasks(run) if items else ():
        t = store.Task(n)
        if t.exists and t.status.get("phase") in store.ACTIVE:
            r = _wb(["stop", n], run)
            # only a stop that took (wb stop's `last`): an item that ended its round as the stop
            # came keeps its review, and journalled `stopped` wb run resume ran it again (#1799)
            if r.returncode == 0 and t.status.get("last") == STOPPED_BY_CLAUDE:
                run.log(kind="stopped", task=n)  # wb run resume's to take up (_resumable)
                out.append(n)
    run.set_status(pid=None)
    return out


def cmd_amend(a) -> None:
    run = need(a.name)
    if run.status.get("phase") == "closed":
        _die(f"run {run.name} is closed")
    fields, said = {}, []
    if a.budget_usd is not None:
        fields["budget_usd"] = a.budget_usd
        said.append(f"budget {meter.usd(a.budget_usd)}")
    if a.budget_min is not None:
        fields["budget_min"] = a.budget_min
        said.append(f"GPU budget {a.budget_min:g} min")
    if a.overnight is not None:
        if a.overnight and (fields.get("budget_usd", run.spec.get("budget_usd")) is None):
            _die("--overnight goes with --budget-usd")
        fields["overnight"] = a.overnight
        said.append("overnight" if a.overnight else "not overnight")
    if a.skip:
        bad = [s for s in a.skip if stage_by(run.flow, s) is None or stage_by(run.flow, s).get("final")]
        if bad:
            _die(f"no stage {', '.join(bad)} to skip (its stages: "
                 + ", ".join(s["id"] for s in stages(run.flow) if not s.get("final")) + ")")
        fields["skip"] = sorted(set(run.spec.get("skip") or ()) | set(a.skip))
        said.append(f"skip {', '.join(a.skip)}")
    if not fields:
        _die("nothing to amend: --budget-usd, --budget-min, --overnight or --skip")
    mark = len(run.journal())  # what the driver's tick stops after the amend is this amend's too
    run.amend(**fields)
    run.set_status(budget_usd=run.spec.get("budget_usd"), budget_min=run.spec.get("budget_min"))
    run.log(kind="amend", **fields)
    if a.skip:
        # the skipped stage's items at work stop: they ran on, paid, their results dropped and
        # their notices Claude's once the run ended under them (#1577, 2026-11-26)
        # the driver's tick reads the skip as soon as it is written and may stop an item first:
        # this pass then found none, and the line said none was running (CI, 2026-11-28)
        gone = list(dict.fromkeys([*_stop_skipped(run), *(r["task"] for r in run.journal()[mark:]
                                                           if r.get("kind") == "stopped" and r.get("skip"))]))
        said[-1] += (f"; stopped {len(gone)} running item(s): {', '.join(gone)}" if gone
                     else "; none of its items running")
    print(f"amended {run.name}: {'; '.join(said)}"
          + (f". It is {run.status.get('phase')}: wb run resume {run.name} goes on"
             if run.status.get("phase") in ("paused", "checkpoint", "stopped") else ""))


def cmd_feed(a) -> None:
    """Claude's merge at a `claude` checkpoint: the list of items the next stage takes."""
    run = need(a.name)
    s = stage_by(run.flow, a.stage)
    if not s or not s.get("claude"):
        _die(f"stage {a.stage!r} of run {run.name} isn't a claude checkpoint")
    if why := _ended(run):  # before the inbox is written: nothing reopens a closed run
        _die(why)
    try:
        got = json.loads(Path(a.file).read_text(encoding="utf-8") if a.file != "-" else sys.stdin.read())
    except (OSError, ValueError) as e:
        _die(f"--file: a JSON list ({e})")
    if not isinstance(got, list):
        _die("--file: a JSON list, one entry per item of the next stage")
    store.write_json(run.dir / "inbox" / f"{a.stage}-feed", got)
    run.log(kind="fed", stage=a.stage, n=len(got))
    if why := _resume(run):
        _die(why)
    print(f"fed {run.name} {a.stage}: {len(got)} item(s); the run goes on")


def cmd_close(a) -> None:
    run = need(a.name)
    # code is any item not started as a report, from its own task (#1470): never the card as it
    # reads now, which an edit may have made unloadable
    open_code = [n for n in run_tasks(run) if store.Task(n).exists
                 and store.Task(n).status.get("phase") not in store.CLOSED
                 and not store.Task(n).spec.get("report")]
    if open_code:
        # an item's escalation tries as the one change they are (#1597)
        code = [n for n in run_tasks(run) if store.Task(n).exists and not store.Task(n).spec.get("report")]
        said = []
        for _, g in change_groups(run, code):
            if not (left := [n for n in g if n in open_code]):
                continue
            said.append(", ".join(left) + (f" (one change: {tries_said(g, kept_try(g, run), run)})" if len(g) > 1 else ""))
        _die(f"run {run.name} has code waiting on you: {', '.join(said)} (wb accept or wb discard each)")
    if run.status.get("phase") in OPEN:
        stop(run, "closed")
    for n in run_tasks(run):  # a report item never taken (stopped first): its worktree goes
        t = store.Task(n)
        if t.exists and t.status.get("phase") not in store.CLOSED:
            _wb(["discard", n, "--reason", f"run {run.name} closed"], run)
    if not (run.dir / "result.json").exists():
        store.write_json(run.dir / "result.json", report_of(run.name))
    run.set_status(phase="closed", why="closed (wb run close)", pid=None)
    _ack_run(run)
    print(f"closed {run.name}: its report stays (wb run report {run.name})")


def flow_rows(repo: Path | None = None) -> list[dict]:
    """Every flow as `wb run flows --json` gives it: {name, where, description, mark (a user's
    shadowing a shipped one, cards.shadow_mark), command (the user's and shipped only, valid:
    what the hosts register as /<command>), params ({name: {type, …}})}."""
    out = []
    for name, where, desc in flow_names(repo):
        d = dict(flow_places(repo))[where]
        path = d / f"{name}.json"
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError) as e:
            doc = {}
            _say_unread(path, e)
        doc = doc if isinstance(doc, dict) else {}
        cmd = doc.get("command") if where != "repo" else None
        if cmd is not None and (command_errors(doc) or validate(doc)):
            cmd = None  # a flow wb run start would refuse has no command
        out.append({"name": name, "where": where, "description": desc,
                    "mark": cards.shadow_mark(path, SHIPPED / f"{name}.json", cards.recorded_from(path))
                    if where == "yours" else "hidden characters: refused" if where == "repo" and hidden_text(doc)
                    else "",
                    "command": cmd, "params": {k: param_decl(v) for k, v in (doc.get("params") or {}).items()}
                    if isinstance(doc.get("params"), dict) else {}})
    return out


def cmd_flows(a) -> None:
    repo = Path(a.repo).resolve() if a.repo else Path(os.getcwd())
    rows = flow_rows(repo)
    if getattr(a, "json", False):
        print(json.dumps(rows))
        return
    if not rows:
        print("no flows")
    for r in rows:
        marks = [r["mark"]] if r["mark"] else []
        if r["where"] == "repo":
            marks.append("read it first, then --plan")
        print(f"{r['name']} ({r['where']}{', ' + ', '.join(marks) if marks else ''})"
              + (f" /{r['command']}" if r["command"] else "") + f": {r['description']}")


def cmd_flow_copy(a) -> None:
    """wb flow copy|diff|reset <name> (#1295; diff #1463 P6): a shipped flow to customize as yours,
    what yours changed, or yours set aside."""
    if not RUN_RE.match(a.name or ""):
        _die(f"{a.name!r}: a flow's name is lowercase letters, digits and hyphens, at most 24")
    try:
        if a.flow_cmd == "copy":
            print(cards.copy_shipped(SHIPPED / f"{a.name}.json", flows_dir() / f"{a.name}.json", a.force))
        elif a.flow_cmd == "diff":
            print(cards.diff_said(cards.diff_shipped(SHIPPED / f"{a.name}.json", flows_dir() / f"{a.name}.json"), a.name))
        else:
            print(cards.reset_shipped(SHIPPED / f"{a.name}.json", flows_dir() / f"{a.name}.json"))
    except (RuntimeError, OSError, ValueError) as e:
        _die(str(e))


def cmd_ack(a) -> None:
    run = need(a.name)
    if getattr(a, "if_ts", None) is not None:  # a host's rollback, only over its own mark
        if not run.release_ack(a.ts, a.if_ts):
            _die(f"run {a.name}: acknowledged since", 3)
        print(f"released run {a.name}")
        return
    if not run.claim_ack(a.ts):
        _die(f"run {a.name}: already acknowledged", 3)
    print(f"acknowledged run {a.name}")


def archive(days: float) -> int:
    """wb gc (#1278): runs closed over ``days`` ago moved to runs/.archive/, their names kept
    taken. How many."""
    n = 0
    for name in all_runs():
        run = Run(name)
        st = run.status
        if st.get("phase") == "closed" and time.time() - (st.get("updated_at") or 0) > days * 86400:
            dest = runs_dir() / ARCHIVE / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            if not dest.exists():
                os.replace(run.dir, dest)
                n += 1
                console.say("run", "archived", run=name)
            else:
                console.detail("run", "not archived: the archive has a run of its name", run=name)
    return n


COMMANDS = {"start": cmd_start, "status": cmd_status, "report": cmd_report, "resume": cmd_resume,
            "stop": cmd_stop, "amend": cmd_amend, "feed": cmd_feed, "close": cmd_close, "flows": cmd_flows}


def wait_line(row: dict) -> str:
    return f"[{row['kind']}] run {row['run']}\n{row.get('text', '')}"


def due(name: str | None, scope: set | None = None) -> dict | None:
    """The newest run notice not yet taken (for run ``name``, or any in ``scope``), claimed; one
    no longer true (its `phase`, NOTICE_PHASE, isn't the run's now: a pause since resumed) is
    skipped, as the hosts skip it."""
    rows = [r for r in store.notices(runs=True) if "task" not in r and (name is None or r["run"] == name)
            and (scope is None or r["run"] in scope)]
    for r in reversed(rows):
        run = Run(r["run"])
        phase = run.status.get("phase")
        if run.exists and r["ts"] > run.acked and phase != "closed" and r.get("phase") in (None, phase) \
                and run.claim_ack(r["ts"]):
            return r
    return None


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "drive":
        drive(sys.argv[2])
    else:
        _die("usage: python3 -m workbench.runs drive <run>")
