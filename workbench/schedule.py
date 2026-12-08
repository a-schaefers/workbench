"""wb schedule (#1204): a backlog that starts on a timer, with no driver's session open.

The night itself was built already (an overnight backlog: `wb start … --queue --backlog`, the
keep-awake inhibitors, the web chat, `wb backlog` as the morning summary); what was missing is the
trigger. `wb schedule add` writes the user's own timer, a systemd user .timer/.service pair (Linux,
WSL2 with systemd) or a launchd agent (macOS), whose one command is `wb schedule fire <name>`:
under a lock, and only when the day cap leaves an API role room, it runs the schedule's driver
headless on the backlog file, Claude Code (`claude -p`) or OpenCode (`opencode run`, its Workbench
agent), with wb commands and read-only tools alone, and writes one row per fire to
schedules/<name>/runs.jsonl: the run history and its costs.

A schedule of a flow (`--flow`, #1295) needs no Claude at night: each fire runs `wb run start
<name>-YYMMDD --flow … --overnight --budget-usd N` itself, and the run's own driver, budget and
final stage (Claude's, in the morning) do the rest; its row names the run.

Not OpenCode's own automations: they run OpenCode sessions from its server, with no Claude spec
or review, outside wb's runner and so outside the lane and the keyhole.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import plistlib
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import console, gitops, meter, models, routes, store
from .runner import PKG_ROOT

# a schedule's name, short enough that its batch, `<name>-YYYY-MM-DD` or a second fire's that day
# `<name>-YYYY-MM-DD-2` (up to -99: batch_name), is a backlog name (store.NAME_RE)
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,33}\Z")
# a flow schedule's (#1295) is shorter: its run, `<name>-YYMMDD[-NN]`, is a run name (runs.RUN_RE, 24)
FLOW_NAME_MAX = 14
SAME_DAY = 99         # fires on one date, each its own batch
TURNS = 300           # claude -p's --max-turns (OpenCode: the agent's steps) for one fire, unless `--max-turns`
FIRE_HOURS = 12       # a fire's driver is stopped past this, whatever its turns
# headless Claude's Bash timeouts (ms), unless the user set theirs: the whole fire, so driving.md's
# one `wb wait --backlog <batch>` blocks, outside Claude, until a task needs it or the batch is done
# (cli._batch_left). Under Bash's 120 s default it polled every 100 s, a paid turn re-reading the
# whole conversation each, and a long GPU night ran out of TURNS (#1602); polled every 280 s, a
# batch held at the day cap still paid ~140 idle turns until the 12 h stop (#1622, 2026-11-27)
BASH_TIMEOUT_MS = dict.fromkeys(("BASH_DEFAULT_TIMEOUT_MS", "BASH_MAX_TIMEOUT_MS"), str(FIRE_HOURS * 3600_000))
UNIT = "wb-schedule-"             # systemd: wb-schedule-<unit>.timer / .service
LABEL = "workbench.schedule."     # launchd: workbench.schedule.<unit>
# <unit> is <name>-<profile_tag()>, schedule.json `unit`. The name alone was every profile's: a
# second WB_HOME's `nightly` overwrote the first's timer, and removing either deleted the one
# both listed (#1797, 2026-12-04). A schedule.json without `unit` is older: its unit is <name>
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
LAUNCHD_DAY = {"Sun": 0, "Mon": 1, "Tue": 2, "Wed": 3, "Thu": 4, "Fri": 5, "Sat": 6}
# What headless Claude may use: wb, and reading. No Edit or Write (a spec goes to `wb start --spec -`
# on stdin), no git or gh: `dontAsk` refuses whatever isn't allowed rather than prompting nobody,
# whatever the user's own default mode is; `--tools` takes the rest out of its tool list. The
# user's own allow rules still add to `--allowedTools` (Claude Code merges them), so the two that
# reach outside the machine are denied by name too: a deny wins.
TOOLS = "Bash,Read,Grep,Glob"
ALLOWED = ("Bash(wb:*)", "Read", "Grep", "Glob")
DENIED = ("Bash(git push:*)", "Bash(gh:*)")
# Claude Code's own marks: inherited from a session the fire was started from (`wb schedule run`),
# CLAUDECODE made claude refuse to start nested, and the session id would have made the night's
# tasks that session's rather than headless Claude's; an OpenCode driver's session id the same
# (#1309: headless Claude's CLAUDECODE outranks it, but bench and optimize drop it too); and the
# generic agent marks and Antigravity's env (store.AGENT_MARKS, store.ANTIGRAVITY_ENV, #1974),
# which headless Claude sets again for its own
CLAUDE_MARKS = tuple(dict.fromkeys(("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_PID",
                                    "CLAUDE_CODE_ENTRYPOINT", "OPENCODE_SESSION_ID",
                                    *store.AGENT_MARKS, *store.ANTIGRAVITY_ENV)))
PROMPT = """\
A scheduled workbench run, `{name}`, with nobody at the terminal: Claude Code runs headless (claude -p).
First read the /workbench skill, {skill}, and in its reference/driving.md the sections *Overnight:
a backlog left to run* and *Headless: a scheduled run*; follow them. You may run wb commands and
read files, nothing else.
The batch: --backlog {batch}. The repository: {repo}.
The backlog ({file}):

{text}
"""
# A backlog's headless driver (2026-12-02; the owner: "we assume its claude a lot ... opencode is
# first class and a workbench orchestrator may technically be anything"): every fire ran
# `claude -p`, so a user with OpenCode alone could schedule a flow but no backlog. schedule.json
# `driver` (absent: claude, as every schedule before it) picks the binary.
DRIVERS = ("claude", "opencode", "agy")
DRIVER_NAMES = {"claude": "Claude Code", "opencode": "OpenCode", "agy": "Antigravity"}
# OpenCode's fire: `opencode run --standalone` (a private server of its own, which takes the
# fire's config and loads the user's global plugins, as the runner's rounds run) as wb's
# driver agent, the plugin's `workbench` (agent.ts AGENT: its prompt is the rendered skill), never
# the user's default_agent (#1290's reason). OPENCODE_CONFIG_CONTENT defines it too, so it exists
# without the plugin, with its steps (claude -p's --max-turns) and its rules last: an agent's own
# rules come after the top-level ones (checked on 2.4.1: `opencode debug agents`). The rules are
# claude -p's: everything denied, then reading, wb in the shell and the plugin's own tools
# (workbench_*: their gates' forms fail closed with no TUI, consent.ts SHOWN_MS); `--auto` then
# answers no ask, as nothing is left unmatched; doom_loop as MCP_RULES give it.
FIRE_AGENT = "workbench"
FIRE_ALLOW = ("read", "grep", "glob", "list", "skill", "todowrite", "todoread", "external_directory",
              "doom_loop", "workbench_*")
FIRE_DENY_READ = ("*.env", "*.env.*")  # the agent's own asks, a prompt nobody answers: refused
PROMPT_OPENCODE = """\
A scheduled workbench run, `{name}`, with nobody at the terminal: OpenCode runs headless (opencode run).
{first} In it, follow the sections *Overnight: a backlog left to run* and *Headless: a scheduled run*.
You may run wb commands ({wb}) and read files, nothing else.
The batch: --backlog {batch}. The repository: {repo}.
The backlog ({file}):

{text}
"""
PROMPT_AGY = """\
A scheduled workbench run, `{name}`, with nobody at the terminal: Antigravity CLI runs headless (agy -p).
{first} In it, follow the sections *Overnight: a backlog left to run* and *Headless: a scheduled run*.
You may run wb commands ({wb}) and read files, nothing else.
The batch: --backlog {batch}. The repository: {repo}.
The backlog ({file}):

{text}
"""
# its first line: the plugin's Workbench agent has the procedure in its prompt and each reference
# part as a skill; without the plugin, the files themselves
FIRST_PLUGIN = "You are the Workbench agent: first load the `workbench-driving` skill."
FIRST_FILES = ("First read the /workbench skill, {skill} (its Bash is your shell tool), and its "
               "reference/driving.md.")


class ScheduleError(RuntimeError):
    pass


class ScheduleRefused(ScheduleError):
    """What only the user decides, asked where nobody at the computer answers for them: exit 3."""


# A lasting timer is the user's own (#1817, 2026-12-04): a headless conversation another agent
# opened, or a scheduled fire (store.unattended), ran `wb schedule add` unasked, and a systemd timer
# ran claude -p for up to 300 turns every night after the conversation ended; `wb schedule rm` there
# deleted one the user had set. #1762 made roles, the cap and settings fail closed there; a timer is
# the same kind of decision, refused at any Asking first level with nothing written or installed.
UNATTENDED_REFUSAL = ("{who}: nobody at the computer can say yes for the user here, so a schedule is "
                      "{what} only by the user, and nothing changed: they run `{command}` themselves")


def refuse_unattended(what: str, command: str) -> None:
    """ScheduleRefused under store.unattended(): a schedule ``what`` (added, removed) is the user's."""
    if who := store.unattended():
        raise ScheduleRefused(UNATTENDED_REFUSAL.format(who=who, what=what, command=command))


def _macos() -> bool:
    return sys.platform == "darwin"


def root() -> Path:
    return store.home() / "schedules"


def sched_dir(name: str) -> Path:
    return root() / name


def read(name: str) -> dict | None:
    return store.read_json(sched_dir(name) / "schedule.json", None)


def names() -> list[str]:
    try:
        return sorted(p.name for p in root().iterdir() if (p / "schedule.json").is_file())
    except OSError:
        return []


def runs(name: str) -> list[dict]:
    return [r for r in store.read_jsonl(sched_dir(name) / "runs.jsonl")[0] if isinstance(r, dict)]


def lock_path(name: str) -> Path:
    # in $WB_HOME/locks, which no lane reads (store.task_lock's reason)
    return store.home() / "locks" / f"schedule-{name}.fire.lock"


def running(name: str) -> dict | None:
    """The fire under way (schedules/<name>/fire.json), when its lock is held; else None."""
    path = lock_path(name)
    if not path.exists():
        return None
    with open(path, "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return store.read_json(sched_dir(name) / "fire.json", {}) or {"started": None}
        fcntl.flock(fh, fcntl.LOCK_UN)
    return None


# --- When: "Sun 02:00", or systemd's own OnCalendar ------------------------------------------------

def _day(word: str) -> str:
    # the day's name or a start of it (`Sun`, `Sunday`, `thurs`): not any text that starts with
    # one, or `Mon *` read as Monday and systemd's OnCalendar after it never seen
    for d, full in zip(DAYS, ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")):
        if len(word) >= 3 and full.startswith(word.lower()):
            return d
    raise ScheduleError(f"{word!r} is not a day (Mon … Sun)")


def _days(text: str) -> list[str]:
    """`Sun`, `Mon,Wed`, `Mon..Fri` (or `Mon-Fri`), `daily` → the days in week order ([] daily)."""
    if text.lower() in ("", "daily", "*"):
        return []
    out = []
    for part in text.split(","):
        ends = re.split(r"\.\.|-", part.strip())
        if len(ends) == 1:
            out.append(_day(ends[0]))
        elif len(ends) == 2:
            a, b = DAYS.index(_day(ends[0])), DAYS.index(_day(ends[1]))
            out += [DAYS[i % 7] for i in range(a, (b if b >= a else b + 7) + 1)]
        else:
            raise ScheduleError(f"{part!r} is not a day or a range of days")
    return [d for d in DAYS if d in out]


def parse_at(text: str) -> dict:
    """--at: `[DAYS] HH:MM` (`Sun 02:00`, `Mon..Fri 01:30`, `daily 03:00`, `02:00`), the one form
    both systemd and launchd take, as {said, calendar (OnCalendar), launchd (StartCalendarInterval)};
    on Linux any other text is systemd's own OnCalendar (`systemd-analyze calendar` checks it), with
    no launchd form. ScheduleError when neither."""
    text = " ".join(text.split())
    m = re.fullmatch(r"(?:(.+?)\s+)?([01]?\d|2[0-3]):([0-5]\d)", text)
    try:
        days = _days(m[1] or "") if m else None
    except ScheduleError as e:
        # systemd's own forms end in HH:MM too (`*-*-* 02:00`, `*-*-01 03:00`, `Mon *-*-* 02:00`):
        # read as [DAYS] they were turned away before systemd-analyze saw them (the review of #1204)
        if _macos():
            raise
        days, not_days = None, e
    else:
        not_days = None
    if days is not None:
        hh, mm = int(m[2]), int(m[3])
        cal = (",".join(days) + " " if days else "") + f"*-*-* {hh:02d}:{mm:02d}:00"
        when = [{"Hour": hh, "Minute": mm, **({"Weekday": LAUNCHD_DAY[d]} if days else {})}
                for d in (days or [None])]
        said = (",".join(days) if days else "daily") + f" {hh:02d}:{mm:02d}"
        return {"said": said, "calendar": cal, "launchd": when}
    if _macos():
        raise ScheduleError(f"{text!r}: on macOS --at is [DAYS] HH:MM (Sun 02:00, Mon..Fri 01:30, daily 03:00)")
    if not shutil.which("systemd-analyze"):
        raise ScheduleError(f"{text!r} is not [DAYS] HH:MM{f' ({not_days})' if not_days else ''}, and no "
                            "systemd-analyze here checks it as OnCalendar")
    began = _CLOCK()
    r = subprocess.run(["systemd-analyze", "calendar", text], capture_output=True, text=True, timeout=10)
    _say_child(["systemd-analyze", "calendar", text], r.returncode, began, quiet=True)  # its no is an answer
    if r.returncode != 0:
        raise ScheduleError(f"{text!r} is neither [DAYS] HH:MM{f' ({not_days})' if not_days else ''} nor "
                            f"an OnCalendar systemd takes: {(r.stderr or r.stdout).strip()[:200]}")
    return {"said": text, "calendar": text, "launchd": None}


# --- The units ---------------------------------------------------------------------------------

def unit_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "systemd" / "user"


def profile_tag() -> str:
    """What makes this profile's unit names its own: 8 hex digits of its WB_HOME's real path."""
    return hashlib.sha256(os.path.realpath(store.home()).encode()).hexdigest()[:8]


def unit_name(name: str, s: dict) -> str:
    """The <unit> of a schedule's units (UNIT, LABEL): schedule.json `unit`, else (one written
    before #1797) the name alone."""
    return s.get("unit") or name


def plist_path(unit: str) -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}{unit}.plist"


def unit_files(unit: str) -> list[Path]:
    if _macos():
        return [plist_path(unit)]
    return [unit_dir() / f"{UNIT}{unit}.timer", unit_dir() / f"{UNIT}{unit}.service"]


def _unit_home(unit: str) -> str | None:
    """The WB_HOME a unit fires in, as its own environment says (the default when it names none),
    resolved as the fired wb's store.home() resolves it: `~` expanded, a relative one against the
    unit's WorkingDirectory, where the fire runs. None when there is no such unit. unit_env copies
    WB_HOME as it was set, `~/wbA` or relative (store.PATH_VARS), and the raw text against the
    real path called this profile's own pre-#1797 unit another's: rm left its timer firing a
    schedule gone, doctor said BAD, an add never moved it (#1797's review, 2026-12-04)."""
    try:
        if _macos():
            plist = plistlib.loads(plist_path(unit).read_bytes())
            home = (plist.get("EnvironmentVariables") or {}).get("WB_HOME")
            cwd = plist.get("WorkingDirectory")
        else:
            lines = unit_files(unit)[1].read_text(encoding="utf-8").splitlines()
            line = next((l for l in lines if l.startswith('Environment="WB_HOME=')), None)
            # _sd_quote's escapes undone: %% and a backslash before any character
            home = line and re.sub(r"\\(.)", r"\1", line[len('Environment="WB_HOME='):-1].replace("%%", "%"))
            # written unquoted, only % doubled (systemd_units)
            cwd = next((l[len("WorkingDirectory="):].replace("%%", "%") for l in lines
                        if l.startswith("WorkingDirectory=")), None)
    except (OSError, ValueError, plistlib.InvalidFileException, AttributeError):
        return None
    if not home:
        return str(Path.home() / ".local/state/workbench")
    home = os.path.expanduser(home)
    return os.path.join(cwd, home) if cwd and not os.path.isabs(home) else home


def _ours(unit: str) -> bool:
    """Whether a unit under a pre-#1797 name fires in this profile: another WB_HOME's schedule of
    the same name may have overwritten it, and it is that one's to remove (#1797)."""
    home = _unit_home(unit)
    return home is None or os.path.realpath(home) == os.path.realpath(store.home())


# A fire from OpenCode's install: the newest generation's bin/wb under the cache key, found at
# fire time (newest_wb's, standard library only: it runs before any wb). A unit naming the adding
# generation's ran its code until OpenCode collected it, then exited 2 unseen (#1497, 2026-11-26)
_NEWEST = ("import glob,os,sys; k,r,*a=sys.argv[1:]; "
           "f=sorted(glob.glob(os.path.join(glob.escape(k),'*',r)),"
           "key=lambda p:os.path.relpath(p,k).split(os.sep)[0].zfill(20)); "
           "f or sys.exit('no Workbench left under '+k+': OpenCode removed its install'); "
           "os.execv(sys.executable,[sys.executable,'-X','utf8',f[-1],*a])")


def unit_wb() -> dict:
    """The wb a schedule's unit runs, kept in schedule.json: `wb`, this copy's bin/wb; from
    OpenCode's install, whose every update is a new generation `<key>/<n>/node_modules/<package>`
    and which removes the old ones, also `wb_cache`: [the key's directory, bin/wb's path under a
    generation] (#1497)."""
    from . import ocplugin
    root = PKG_ROOT.resolve()
    out: dict = {"wb": str(PKG_ROOT / "bin" / "wb")}
    key = root.parent.parent.parent
    if ocplugin.runs_from_cache(root) and root.parent.name == "node_modules" and any(
            key != c.resolve() and key.is_relative_to(c.resolve()) for c in ocplugin.package_caches()):
        out["wb_cache"] = [str(key), str(Path("node_modules", root.name, "bin", "wb"))]
    return out


def newest_wb(s: dict) -> Path | None:
    """The wb a schedule's fire would run now (_NEWEST's choice for a cache install), None when
    it is gone; a schedule from before #1497 names none: this copy's."""
    if cache := s.get("wb_cache"):
        key, rel = cache
        found = sorted(Path(key).glob(f"*/{rel}"), key=lambda p: p.relative_to(key).parts[0].zfill(20))
        return found[-1] if found else None
    wb = Path(s.get("wb") or PKG_ROOT / "bin" / "wb")
    return wb if wb.exists() else None


def fire_argv(name: str, s: dict | None = None) -> list[str]:
    """What the unit runs: this Python and this clone's bin/wb, by full path, so neither the unit's
    PATH nor a missing ~/.local/bin link decides which wb fires; from OpenCode's install the newest
    generation's (``s``'s `wb_cache`, _NEWEST)."""
    w = s if s is not None else read(name) or unit_wb()
    if cache := w.get("wb_cache"):
        return [sys.executable, "-X", "utf8", "-c", _NEWEST, *cache, "schedule", "fire", name]
    return [sys.executable, "-X", "utf8", w.get("wb") or str(PKG_ROOT / "bin" / "wb"), "schedule", "fire", name]


def unit_env() -> dict:
    """The unit's environment: this PATH (Claude Code's, where claude, opencode and git were found;
    a user manager's is /usr/local/bin:/usr/bin) and the WB_* and config paths set here
    (store.PATH_VARS). Paths only: never a key."""
    env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")}
    env.update({v: os.environ[v] for v in store.PATH_VARS if os.environ.get(v)})
    return env


def _sd_quote(word: str, exec_line: bool = False) -> str:
    """One quoted word of a systemd unit line: `%` is a specifier everywhere, `$` a variable only
    in ExecStart (``exec_line``); Environment= takes `$` as it is."""
    word = word.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return '"' + (word.replace("$", "$$") if exec_line else word) + '"'


def _repo_of(s: dict) -> Path:
    """The schedule's live checkout via gitops.repo_of once a starting linked worktree is gone (#1946)."""
    return gitops.repo_of(s)


def systemd_units(name: str, s: dict) -> dict[str, str]:
    env = "".join(f"Environment={_sd_quote(f'{k}={v}')}\n" for k, v in s["env"].items())
    what = f"a run of flow {s['flow']}" if s.get("flow") else f"{DRIVER_NAMES[driver_of(s)]} runs the backlog {s['file']}"
    workdir = s.get("workdir") or s["repo"]
    service = (f"[Unit]\nDescription=workbench schedule {name}: {what.replace('%', '%%')}\n\n"
               "[Service]\nType=oneshot\n"
               f"WorkingDirectory={workdir.replace('%', '%%')}\n{env}"  # a path, never quoted
               f"ExecStart={' '.join(_sd_quote(w, exec_line=True) for w in fire_argv(name, s))}\n"
               # a night's run: no start timeout (FIRE_HOURS bounds it); the runners it starts
               # live on in scopes of their own (cli.detach), and KillMode=process keeps them where
               # systemd-run can't make one
               "TimeoutStartSec=infinity\nKillMode=process\n")
    timer = (f"[Unit]\nDescription=workbench schedule {name}: {s['at']['said'].replace('%', '%%')}\n\n"
             f"[Timer]\nOnCalendar={s['at']['calendar']}\n"
             # a fire missed while the machine was off or asleep runs once when it is back
             "Persistent=true\n\n[Install]\nWantedBy=timers.target\n")
    unit = unit_name(name, s)
    return {f"{UNIT}{unit}.service": service, f"{UNIT}{unit}.timer": timer}


def launchd_plist(name: str, s: dict) -> bytes:
    when = s["at"]["launchd"]
    log = str(sched_dir(name) / "fire.log")
    return plistlib.dumps({"Label": f"{LABEL}{unit_name(name, s)}", "ProgramArguments": fire_argv(name, s),
                           "EnvironmentVariables": s["env"], "WorkingDirectory": s.get("workdir") or s["repo"],
                           "StartCalendarInterval": when[0] if len(when) == 1 else when,
                           "StandardOutPath": log, "StandardErrorPath": log})


_CLOCK = time.monotonic  # bound now: a test that patches time.monotonic with a list of answers loses none to a line


def _say_child(argv: list[str], code: int, began: float, quiet: bool = False, **fields) -> None:
    """A child of a schedule in the operator's log (console.py, 2026-12-06), at the one place each
    passes: systemctl and launchctl (_run), a flow fire's `wb run start`, a backlog fire's headless
    driver. VERBOSE with its command line (console.argv: never what follows `--`, the fire's
    prompt with the user's backlog in it, nor a --title's or a --param's value), its exit status
    and milliseconds; NORMAL when it failed or could not start, unless ``quiet``: a failure that
    is an answer (no earlier unit to boot out, a text systemd reads as no calendar). Never what
    it printed: a driver's output is the conversation. Uninstall's exits were dropped unsaid."""
    loud = bool(code) and not quiet
    if not loud and not console.verbose():
        return
    (console.say if loud else console.detail)("schedule", console.argv(argv), exit=code,
                                              ms=round((_CLOCK() - began) * 1000), **fields)


def _run(argv: list[str], quiet: bool = False) -> tuple[int, str]:
    began = _CLOCK()
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        _say_child(argv, 127, began, quiet, err=console.err(e))
        return 127, str(e)
    said = (r.stderr or r.stdout).strip()
    _say_child(argv, r.returncode, began, quiet, said=console.foreign(said) if r.returncode else None)
    return r.returncode, said


def install(name: str, s: dict) -> None:
    """Write the unit and have the service manager take it; ScheduleError, files undone, when it
    won't. Then this profile's unit of the same schedule under its pre-#1797 name, if any, goes."""
    unit = unit_name(name, s)
    if _macos():
        if not shutil.which("launchctl"):
            raise ScheduleError("no launchctl here")
        path = plist_path(unit)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(launchd_plist(name, s))
        _run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}{unit}"], quiet=True)  # an earlier one, if any
        code, said = _run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(path)])
        if code:
            path.unlink(missing_ok=True)
            raise ScheduleError(f"launchctl bootstrap refused it: {said[:300]}")
        _drop_old(name, unit)
        return
    if not shutil.which("systemctl"):
        raise ScheduleError(NO_SYSTEMD.format(name=name, why="no systemctl"))
    d = unit_dir()
    d.mkdir(parents=True, exist_ok=True)
    written = []
    for file, text in systemd_units(name, s).items():
        (d / file).write_text(text, encoding="utf-8")
        written.append(d / file)
    for argv in (["systemctl", "--user", "daemon-reload"],
                 ["systemctl", "--user", "enable", "--now", f"{UNIT}{unit}.timer"]):
        code, said = _run(argv)
        if code:
            for p in written:
                p.unlink(missing_ok=True)
            _run(["systemctl", "--user", "daemon-reload"])
            raise ScheduleError(NO_SYSTEMD.format(name=name, why=f"{' '.join(argv[1:])}: {said[:300]}"))
    _drop_old(name, unit)


def _drop_old(name: str, unit: str) -> None:
    """A schedule's unit under its pre-#1797 name (the name alone), moved now that it is written
    under its own: removed when it fires in this profile, another profile's left alone."""
    if unit != name and any(p.exists() for p in unit_files(name)) and _ours(name):
        _uninstall(name)
        console.say("schedule", "its unit under the old name removed", name=name, unit=name, now=unit)


NO_SYSTEMD = ("no systemd user manager takes the timer here ({why}): wb schedule needs one (WSL2: "
              "systemd=true under [boot] in /etc/wsl.conf), or run `wb schedule fire {name}` from your "
              "own cron")


def uninstall(name: str, s: dict) -> bool:
    """Remove a schedule's units; False, nothing touched, for a pre-#1797 one whose unit another
    profile's schedule of the same name has taken over (_ours, #1797)."""
    unit = unit_name(name, s)
    if not s.get("unit") and not _ours(unit):
        return False
    _uninstall(unit)
    return True


def _uninstall(unit: str) -> None:
    if _macos():
        _run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}{unit}"])
        plist_path(unit).unlink(missing_ok=True)
        return
    if shutil.which("systemctl"):
        _run(["systemctl", "--user", "disable", "--now", f"{UNIT}{unit}.timer"])
    for p in unit_files(unit):
        p.unlink(missing_ok=True)
    if shutil.which("systemctl"):
        _run(["systemctl", "--user", "daemon-reload"])


def linger_note() -> str | None:
    """A user manager without linger stops at the last logout, its timers with it."""
    if _macos():
        return ("launchd runs it while you are logged in (a fire missed asleep runs at wake, one "
                "missed logged out does not)")
    from .cli import _loginctl
    if not shutil.which("loginctl"):
        return None
    user = os.environ.get("USER") or str(os.getuid())
    if _loginctl("show-user", user, "-p", "Linger", "--value") == "no":
        return (f"logind stops your user manager at logout, and the timer with it: loginctl "
                f"enable-linger {user} keeps it (a fire missed meanwhile runs once at the next login)")
    return None


# WSL stops a distro about 15 s after its last terminal closes (.wslconfig's instanceIdleTimeout,
# 15000 ms by default), and its user manager's timers and services with it: a 02:00 fire ran the
# next morning, and the web app was down overnight, with nothing saying why (#1511, 2026-11-26)
WSL_IDLE = ("WSL stops this distro about 15 s after its last terminal closes, its timers and the web "
            "app's service with it (a missed fire runs when it next starts): instanceIdleTimeout=-1 "
            "under [general] in %UserProfile%\\.wslconfig keeps it running")


def wsl_idle_note() -> str | None:
    """WSL_IDLE on WSL, else None: wb schedule add's, wb setup's service line's, wb doctor's."""
    from . import hardware
    return WSL_IDLE if hardware.system() == "wsl" else None


# macOS privacy (TCC) keeps a launchd job out of these unless its program has Full Disk Access or
# a Files and Folders grant, which Terminal's own covers for a hand run: a schedule on a repo in
# ~/Documents (GitHub Desktop's default) passed wb schedule run, then never fired, nothing saying
# why (#1539, 2026-11-26). A note, never a refusal: the user may have granted it already.
PROTECTED = ("Desktop", "Documents", "Downloads", "Library/Mobile Documents", "Library/CloudStorage")


def protected(path) -> str | None:
    """The macOS-protected folder ``path`` is in, as `~/Documents`; None off macOS."""
    if not _macos() or not path:
        return None
    home, p = Path(os.path.realpath(Path.home())), Path(os.path.realpath(path))
    return next((f"~/{d}" for d in PROTECTED if p.is_relative_to(home / d)), None)


def privacy_note(s: dict) -> str | None:
    """wb schedule add's and wb doctor's: what of a schedule (its repo, backlog, wb) is in a
    protected folder, and the fix; None when nothing is, or off macOS."""
    repo = str(_repo_of(s)) if s.get("repo") else None
    hits = [(p, f) for p in dict.fromkeys((repo, s.get("workdir"), s.get("file"), s.get("wb"))) if (f := protected(p))]
    if not hits:
        return None
    where = ", ".join(f"{p} is in {f}" for p, f in hits)
    return (f"{where}: macOS privacy keeps the timer's fire out, so it never runs (wb schedule run from "
            f"Terminal still does): give {os.path.realpath(sys.executable)} Full Disk Access (System "
            f"Settings, Privacy & Security), or move it out of {hits[0][1]}")


# --- The commands --------------------------------------------------------------------------------

def _flow_check(name: str, flow_name: str, params: list[str], budget: float | None, top: Path) -> tuple[dict, list[str]]:
    """A flow schedule's checks at add (#1295): the flow by name (the user's or a shipped one; a
    repo's never), its params against the repo's HEAD, a budget. (its budget, the notes to print)."""
    from . import runs
    if len(name) > FLOW_NAME_MAX:
        raise ScheduleError(f"a flow schedule's name is at most {FLOW_NAME_MAX} characters: its runs, "
                            "<name>-YYMMDD[-N], are run names (at most 24)")
    try:
        flow = runs.load_flow(flow_name)
        head = gitops.base_commit(top, "HEAD")
        runs.parse_params(flow, params, top, head)
    except RuntimeError as e:
        raise ScheduleError(str(e)) from None
    usd = budget if budget is not None else flow.get("budget_usd")
    if usd is None:
        raise ScheduleError(f"flow {flow_name} has no budget_usd: --budget-usd sets each run's dollars "
                            "(0 for a GPU-only night)")
    if usd < 0:
        raise ScheduleError("--budget-usd is 0 or more")
    notes = [f"note: stage {s['id']} is the orchestrator's checkpoint: each run waits there until you open a session"
             for s in runs.stages(flow) if s.get("claude")]
    return {"flow": flow_name, "params": list(params), "budget_usd": usd}, notes


def driver_of(s: dict) -> str:
    """A backlog schedule's headless driver: schedule.json `driver`, else claude (every schedule
    written before 2026-12-02)."""
    return s.get("driver") if s.get("driver") in DRIVERS else "claude"


def pick_driver(given: str | None, path: str) -> str:
    """wb schedule add's driver for a backlog: --driver; else the caller's (store.caller_kind: a
    Claude Code or an OpenCode session's shell); else the one on the unit's ``path``, Claude Code
    when both are; else opencode, which every fire needs anyway (its agents run in it)."""
    if given:
        return given
    if (kind := store.caller_kind()) in DRIVERS:
        return kind
    return next((d for d in DRIVERS if shutil.which(d, path=path)), "opencode")


def add(name: str, file: str | None, repo: str, at: str, turns: int | None = None, flow: str | None = None,
        params: list[str] | None = None, budget_usd: float | None = None, driver: str | None = None,
        unattended: str | None = None) -> list[str]:
    """`wb schedule add`: schedule.json and the unit. Returns the lines to print. ``unattended``
    (#1710): what an ask nobody answers on the page does in its fires, refuse (default) or fail."""
    refuse_unattended("added", f"wb schedule add {name} …")
    if not NAME_RE.match(name):
        raise ScheduleError("a schedule name is lowercase letters, digits and hyphens, at most 34 "
                            "(its batch, <name>-YYYY-MM-DD[-N], is a backlog name)")
    if read(name) is not None:
        raise ScheduleError(f"schedule {name!r} exists: wb schedule rm {name} first")
    if bool(file) == bool(flow):
        raise ScheduleError("--file <backlog.md> or --flow <name>, one of them")
    if not flow and (params or budget_usd is not None):
        raise ScheduleError("--param and --budget-usd go with --flow")
    if flow and driver:
        raise ScheduleError("--driver goes with --file: a flow's run has its own driver")
    if driver and driver not in DRIVERS:
        raise ScheduleError(f"--driver is {' or '.join(DRIVERS)}")
    if unattended is not None and unattended not in ("refuse", "fail"):
        raise ScheduleError("--unattended is refuse or fail")
    path = None
    if file:
        path = Path(file).expanduser().resolve()
        if not path.is_file():
            raise ScheduleError(f"{file}: no such file (the backlog: what the driver is to run, as you'd tell it)")
        if not path.read_text(encoding="utf-8").strip():
            raise ScheduleError(f"{file} is empty")
    try:
        top = gitops.toplevel(Path(repo).expanduser().resolve())
    except gitops.GitError:
        raise ScheduleError(f"{repo} is not inside a git repository") from None
    if turns is not None and (turns < 1 or flow):
        raise ScheduleError("--max-turns goes with --file (the driver's turns), and is at least 1")
    fl, notes = _flow_check(name, flow, params or [], budget_usd, top) if flow else ({}, [])
    common = gitops.common_dir(top)
    main = gitops.repo_of({"repo": "/nonexistent", "git_common": str(common)}) if common else top
    env = unit_env()
    s = {"name": name, **({"file": str(path)} if path else fl), "repo": str(top),
         # the repository's own git dir: where its checkout lives once `repo` is removed (#1946),
         # and the main checkout as the unit's WorkingDirectory so systemd/launchd still start
         **({"git_common": str(common)} if common else {}),
         **({"workdir": str(main)} if os.path.realpath(main) != os.path.realpath(top) else {}),
         "at": parse_at(at),
         **({} if flow else {"max_turns": turns or TURNS, "driver": pick_driver(driver, env["PATH"])}),
         **({"unattended": unattended} if unattended else {}),
         "env": env, **unit_wb(), "unit": f"{name}-{profile_tag()}", "created_at": store.now()}
    d = sched_dir(name)
    d.mkdir(parents=True, exist_ok=True)
    try:
        install(name, s)
    except BaseException:
        shutil.rmtree(d, ignore_errors=True)
        raise
    store.write_json(d / "schedule.json", s)
    console.say("schedule", "added", name=name, at=s["at"]["said"], repo=console.where(top), flow=flow or None,
                file=console.where(path) if path else None, driver=s.get("driver"), unit=s["unit"])
    if flow:
        out = [f"scheduled {name}: {s['at']['said']} · {top} · flow {flow}",
               f"each fire: wb run start {name}-YYMMDD --flow {flow} --overnight --budget-usd "
               f"{s['budget_usd']:g} (-2 for a second that day), its own driver, no orchestrator; the run waits "
               "at its final stage for you (wb run status; wb schedule list shows its runs)", *notes]
    else:
        how = ("claude -p" if s["driver"] == "claude"
               else "opencode run (the Workbench agent)" if s["driver"] == "opencode"
               else "agy -p")
        out = [f"scheduled {name}: {s['at']['said']} · {top} · {path}",
               f"each fire: {how} on the backlog as batch {name}-YYYY-MM-DD (-2 for a second that day), "
               f"wb commands and reading "
               f"only, at most {s['max_turns']} turns; wb schedule list shows its runs"]
    missing = [p for p in needs(s) if not shutil.which(p, path=s["env"]["PATH"])]
    if missing:
        out.append(f"note: {' and '.join(missing)} not on this PATH, which the unit runs with: "
                   "a fire fails until they are")
    if note := linger_note():
        out.append(f"note: {note}")
    out += [f"note: {n}" for n in _env_key_notes()]
    if note := wsl_idle_note():
        out.append(f"note: {note}")
    if note := privacy_note(s):
        out.append(f"note: {note}")
    return out


def _env_key_notes() -> list[str]:
    """env_key_note for each role on API (#1495); none when routes.json can't be read (a fire
    skips then, said in its row)."""
    try:
        doc = routes.read()
    except routes.RoutesError:
        return []
    out = []
    for role in routes.roles_of(doc):
        mid = doc["roles"][role].get("api")
        if routes.effective_via(doc, role) != "api" or not mid:
            continue
        try:
            m = models.lookup(mid, cached=True)
        except Exception as e:
            m = None
            _say_lookup(role, mid, e)
        if m is not None and (note := env_key_note(role, m)):
            out.append(note)
    return out


def needs(s: dict) -> tuple[str, ...]:
    """What a fire runs, which the unit's PATH must find: a flow's run needs no Claude (#1295),
    nor does a backlog OpenCode or Antigravity drives."""
    if s.get("flow") or driver_of(s) == "opencode":
        return ("opencode",)
    if driver_of(s) == "agy":
        return ("agy", "opencode")
    return ("claude", "opencode")


def remove(name: str) -> str:
    refuse_unattended("removed", f"wb schedule rm {name}")
    if (s := read(name)) is None:
        raise ScheduleError(f"no schedule {name!r} (wb schedule list)")
    if (r := running(name)) is not None:
        raise ScheduleError(f"{name}'s fire is running (pid {r.get('pid', '?')}): wait for it, or "
                            f"stop it (kill {r.get('pid', '<pid>')}), then wb schedule rm {name}")
    own = uninstall(name, s)
    shutil.rmtree(sched_dir(name), ignore_errors=True)
    lock_path(name).unlink(missing_ok=True)
    # its history (runs.jsonl, fire.log) goes with the directory: this line is what stays. What
    # rmtree could not remove was left unsaid
    console.say("schedule", "removed", name=name, timer="removed" if own else "another profile's: left",
                left=console.where(sched_dir(name)) if os.path.isdir(sched_dir(name)) else None)
    return (f"removed schedule {name} (its timer too; the tasks it started stay)" if own else
            f"removed schedule {name} (its timer was another profile's {name} by then, left; the tasks it started stay)")


def summary(row: dict) -> str:
    """One runs.jsonl row as a line: when, what happened, its tasks, its API dollars, the driver's tokens."""
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(row.get("ts") or 0))
    if row.get("outcome") == "skipped":
        return f"{when} skipped: {row.get('why')}"
    if row.get("run"):  # a flow's fire (#1295): its run, as it stands now
        from . import runs as runs_
        if row.get("outcome") != "started":
            return f"{when} {row.get('outcome')}: run {row['run']}" + (f" ({row['why']})" if row.get("why") else "")
        r = runs_.Run(row["run"])
        live = runs_.status_line(row["run"]).split("\n")[0] if r.exists else f"run {row['run']} (gone)"
        return f"{when} started {live}"
    phases: dict = {}
    for t in row.get("tasks") or []:
        phases[t.get("phase")] = phases.get(t.get("phase"), 0) + 1
    tasks = (f"{len(row.get('tasks') or [])} task(s)"
             + (f" ({', '.join(f'{n} {p}' for p, n in phases.items())})" if phases else ""))
    parts = [f"{when} {row.get('outcome')}" + (f" ({row['why']})" if row.get("why") else ""),
             f"batch {row.get('batch')}", tasks]
    if row.get("api_usd"):
        parts.append(f"API {meter.usd(row['api_usd'])}")
    if c := row.get("claude"):
        parts.append(f"Claude {c.get('turns', 0)} turns, "
                     f"{_tok(sum(c.get(k) or 0 for k in ('input', 'cache_write_5m', 'cache_write_1h', 'cache_read', 'output')))} tokens")
    if o := row.get("opencode"):  # an OpenCode fire's driver (2026-12-02): its steps and tokens
        parts.append(f"OpenCode {o.get('steps', 0)} steps, "
                     f"{_tok(sum(o.get(k) or 0 for k in ('input', 'cache_write', 'cache_read', 'output')))} tokens"
                     + (f", {meter.usd(o['usd'])}" if o.get("usd") else ""))
    if a := row.get("agy"):  # an Antigravity fire's driver (#1982): its turns and tokens
        toks = a.get("total")
        if toks is None:
            toks = sum(a.get(k) or 0 for k in ("input", "output", "thinking", "cache_read"))
        parts.append(f"Antigravity {a.get('turns', 0)} turns, {_tok(toks)} tokens")
    return " · ".join(parts)


def _tok(n: int) -> str:
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.0f}K" if n >= 1e3 else str(n)


def listing() -> list[str]:
    out = []
    for name in names():
        s = read(name) or {}
        repo = str(_repo_of(s)) if s.get("repo") else s.get("repo")
        what = f"flow {s['flow']}" if s.get("flow") else f"{s.get('file')} · {DRIVER_NAMES[driver_of(s)]}"
        out.append(f"{name}: {(s.get('at') or {}).get('said')} · {repo} · {what}")
        if (r := running(name)) is not None:
            since = r.get("started")
            out.append("  running" + (f" since {time.strftime('%H:%M', time.localtime(since))}" if since else "")
                       + (f", batch {r['batch']}" if r.get("batch") else ""))
        rows = runs(name)
        out.append(f"  last: {summary(rows[-1])}" if rows else "  never fired yet")
        # the newest fire that recorded its driver's session: a skipped one after it has none (#1698)
        if back := next((line for r in reversed(rows) if (line := resume_line(s, r))), None):
            out.append(f"  resume its driver: {back}")
    return out or ["no schedules (wb schedule add <name> --file <backlog.md> | --flow <flow> --repo DIR --at 'Sun 02:00')"]


def run_now(name: str) -> str:
    """`wb schedule run`: a fire now, detached (it lasts the night; a driver's shell call stops at 2 min)."""
    from .cli import detach
    if (s := read(name)) is None:
        raise ScheduleError(f"no schedule {name!r} (wb schedule list)")
    if running(name) is not None:
        raise ScheduleError(f"{name}'s fire is running already (wb schedule list)")
    log = sched_dir(name) / "fire.log"
    with open(log, "a") as fh:
        detach(fire_argv(name, s), cwd=str(_repo_of(s)), stdout=fh, stderr=fh, env=_fire_env(name))
    return f"fired {name} (wb schedule list shows it; its log: {log})"


def _fire_env(name: str) -> dict:
    from .runner import DRIVER_ENV
    # and an OpenCode driver's marks (runner.DRIVER_ENV): a fire started from its shell (`wb schedule
    # run`) handed a headless driver that session's OPENCODE, AGENT and AI_AGENT (2026-12-02)
    env = {k: v for k, v in os.environ.items() if k not in CLAUDE_MARKS and k not in DRIVER_ENV}
    env["WB_SCHEDULE"] = name  # wb accept --merge refuses under it
    # OpenCode finds its project from $PWD, not the cwd (as runner.rules_env sets it): `wb schedule
    # run` from a shell in another directory handed the fire that PWD, and its `opencode run` opened
    # its session, shell and AGENTS.md in the wrong project (the review, 2026-12-02)
    if (s := read(name)) and s.get("repo"):
        env["PWD"] = str(_repo_of(s))
    for k, v in BASH_TIMEOUT_MS.items():
        env.setdefault(k, v)
    return env


def env_key_note(role: str, m) -> str | None:
    """A role whose model's key is only $VAR in the shell (#1495): wb writes no key into a unit, so
    a fire sees it only where the user manager has it. wb schedule add's note."""
    from . import keyhole
    if not str(m.key).startswith("env:"):
        return None
    return (f"the {role} role's key is ${m.key[4:]} in your shell, which a fire gets only if your user "
            f"manager has it (wb writes no key into a unit): `{keyhole.login(m.provider)}` stores it, "
            f"else such a fire is skipped")


def _env_key_skip(role: str, m) -> str | None:
    """Why a fire can't start ``m`` for want of its exported key here, else None: each of its wb
    starts exited 3, a flow's items not_run and a backlog's headless Claude spent its turns on
    them (#1495, 2026-11-26)."""
    from . import keyhole
    if m is None or not str(m.key).startswith("env:") or not (why := models.env_why(m.provider, m.key[4:])):
        return None
    # `auth list` again: a key stored since (`opencode auth login`, as add's note advised) left
    # hosted.json's env row in place until its TTL, so every fire skipped on advice already
    # followed (#1538, 2026-11-26); _fresh_key writes the new source back for the pane and Settings
    if models.key_runs(m.provider, models._fresh_key(m)[0]):
        return None
    if models._env_unseen(m.key):
        return (f"{role} role: its key is ${m.key[4:]}, which this fire's environment lacks (wb writes "
                f"no key into a unit): store it with `{keyhole.login(m.provider)}`")
    return f"{role} role: {why}"


def spend_skip(roles=None) -> str | None:
    """Why tonight's fire is skipped for money: an API role (routes.effective_via) that meter.refusal
    refuses: no day cap at all (meter.no_cap), today's spend at it, or no price; or whose key is
    an exported variable this fire's environment lacks (_env_key_skip, #1495). None when every
    role is on the GPU, or each API role has room. routes.json unreadable is a skip too.
    ``roles``: the only roles to check (a flow's, runs.flow_roles, #1621); a backlog's headless
    driver may start any, so its fire checks every one."""
    try:
        doc = routes.read()
    except routes.RoutesError as e:
        return f"routes.json can't be read ({e})"
    for role in routes.roles_of(doc):
        if roles is not None and role not in roles:
            continue
        mid = doc["roles"][role].get("api")
        if routes.effective_via(doc, role) != "api" or not mid:
            continue
        try:
            m = models.lookup(mid, cached=True)
        except Exception as e:
            m = None
            _say_lookup(role, mid, e)
        if m is not None:
            why = meter.refusal(m, role, advice=False)
        elif (cap := meter.cap()) is None:
            why = f"{role} role: {meter.no_cap()}"
        elif (t := meter.today()["usd"]) >= cap:
            why = f"{role} role: API spend today is {meter.usd(t)} of the {meter.usd(cap)} day cap"
        else:
            why = None
        why = why or _env_key_skip(role, m)
        console.detail("schedule", "spend check", role=role, model=mid, verdict="skip" if why else "room")
        if why:
            return why
    return None


def _say_lookup(role, mid, e) -> None:
    """A role's model models.lookup could not read, VERBOSE: the fire's (or add's) check of that
    role goes on without it, on the day cap alone, with no word of it before (2026-12-06)."""
    if console.verbose():
        console.detail("schedule", "a role's model can't be looked up: checked without it", role=role, model=mid,
                       err=console.err(e))


def _row(name: str, row: dict, said: str | None = None) -> dict:
    """One row of schedules/<name>/runs.jsonl, and with it the fire's outcome in the operator's log
    (console.py, 2026-12-06: under systemd a fire's output is in the user journal alone, and `wb
    schedule rm` deletes this history with the directory), NORMAL: `fire skipped`, `started` (a
    flow's run), `ran` or `error`, with its batch or run, the driver's exit status and session and
    how many tasks it left. ``said``: why, in wb's own words; never the row's `why`, which can
    quote the driver's output, a child's stderr or a run's status."""
    out = store.append_jsonl(sched_dir(name) / "runs.jsonl", row)
    tasks = row.get("tasks")
    console.say("schedule", f"fire {row.get('outcome')}", name=name, batch=row.get("batch"), run=row.get("run"),
                flow=row.get("flow"), driver=row.get("driver"), exit=row.get("exit"), session=row.get("session"),
                tasks=len(tasks) if isinstance(tasks, list) else None, api_usd=row.get("api_usd"), why=said)
    return out


def batch_name(name: str, started: float) -> str:
    """This fire's batch: `<name>-YYYY-MM-DD`, or `-2`, `-3` … after it when an earlier fire that
    day had the name (a task in it, or a runs.jsonl row that wasn't a skip). One name for every
    fire on a date gave the second the first's tasks to review and count again in its row, or,
    with those closed 6 h, every `wb start --backlog` refused (cli._backlog_done; the review of
    #1204). Called under the fire's lock: two fires never pick one name."""
    base = f"{name}-{time.strftime('%Y-%m-%d', time.localtime(started))}"
    used = {r.get("batch") for r in runs(name) if r.get("outcome") != "skipped"}
    used |= {t.spec.get("backlog") for t in store.all_tasks(archived=True)}
    for n in range(1, SAME_DAY + 1):
        if (batch := base if n == 1 else f"{base}-{n}") not in used:
            return batch
    raise ScheduleError(f"{name}: {SAME_DAY} fires on one date already")


def run_name(name: str, started: float) -> str:
    """A flow fire's run (#1295): `<name>-YYMMDD`, or `-2` … `-99` after it once a run had the
    name (run names are never reused, runs.taken). Under the fire's lock, as batch_name."""
    from . import runs as runs_
    base = f"{name}-{time.strftime('%y%m%d', time.localtime(started))}"
    for n in range(1, SAME_DAY + 1):
        if not runs_.taken(r := base if n == 1 else f"{base}-{n}"):
            return r
    raise ScheduleError(f"{name}: {SAME_DAY} fires on one date already")


def held_why(run) -> str:
    """Why a flow's fire waits on its last run: going, or held for Claude, with its why and the
    command that answers it. A checkpoint left open past the next night skipped that fire as
    `still going`, and every later night's too, with no word of what held it (#1510, 2026-11-26)."""
    from . import runs as runs_
    st, n = run.status, run.name
    phase, held = st.get("phase"), " ".join(str(st.get("why") or "").split())[:200]
    # each hold's own next step (#1546, 2026-11-26): `wb run resume` for every one wedged a run at
    # a claude stage (running, nothing due: only wb run feed goes on) and re-paused one at its budget
    if phase == "checkpoint":
        if st.get("cause") != "item" and (s := runs_.awaiting_feed(run)):
            return (f"run {n} waits for the orchestrator at a checkpoint ({held}): wb run report {n} --stage {s['from']}, "
                    f"then wb run feed {n} {s['id']} --file <list.json>")
        return f"run {n} waits for the orchestrator at a checkpoint ({held}): then wb run resume {n}"
    if phase == "paused":
        why = str(st.get("why") or "")
        if why.startswith(("the run's budget", "the run's GPU budget")):  # runs._budget_stop's
            flag = "--budget-min" if why.startswith("the run's GPU budget") else "--budget-usd"
            return f"run {n} is paused ({held}): wb run amend {n} {flag} N, then wb run resume {n}; or wb run stop {n}"
        return f"run {n} is paused ({held}): once that allows, wb run resume {n}; or wb run stop {n}"
    return f"run {n} is still going"


def _fire_flow(name: str, s: dict, started: float) -> int:
    """A flow's fire (#1295): `wb run start` itself, as the user would, with no Claude: the run's
    own driver, budget and `--overnight` carry the night, and its final stage waits for Claude in
    the morning (claimed by its directory, the repo: the run has no session)."""
    from . import runs as runs_
    last = next((r for r in reversed(runs(name)) if r.get("run")), None)
    if last and (lr := runs_.Run(last["run"])).exists and lr.open() and runs_.driver_alive(lr):
        why = held_why(lr)
        _row(name, {"ts": started, "outcome": "skipped", "why": why},
             said=f"its last run, {lr.name}, is {lr.status.get('phase')}")
        print(f"{name}: skipped, {why}")
        return 0
    try:  # only the roles its stages run on (#1621): wb run start says why for a flow it can't read
        used = runs_.flow_roles(runs_.load_flow(s["flow"]))
    except RuntimeError as e:
        used = set()
        console.detail("schedule", "the flow can't be read for its roles: none checked", name=name, err=console.err(e))
    if why := spend_skip(used):
        _row(name, {"ts": started, "outcome": "skipped", "why": why}, said=why)  # spend_skip's: wb's own words
        print(f"{name}: skipped: {why}")
        return 0
    try:
        run = run_name(name, started)
    except ScheduleError as e:
        _row(name, {"ts": started, "outcome": "skipped", "why": str(e).split(": ", 1)[-1]},
             said=str(e).split(": ", 1)[-1])
        print(f"{e}: skipped")
        return 0
    repo = str(_repo_of(s))
    argv = [sys.executable, "-X", "utf8", str(PKG_ROOT / "bin" / "wb"), "run", "start", run, "--flow", s["flow"],
            "--repo", repo, "--overnight", "--budget-usd", f"{float(s.get('budget_usd') or 0):g}"]
    for kv in s.get("params") or ():
        argv += ["--param", kv]
    if s.get("unattended") in ("refuse", "fail"):  # the run's own (#1710): a repo's flow only tightens it
        argv += ["--unattended", s["unattended"]]
    began = _CLOCK()
    try:
        p = subprocess.run(argv, cwd=repo, env=_fire_env(name), capture_output=True, text=True, timeout=115)
        ok, said, code = p.returncode == 0, (p.stdout if p.returncode == 0 else p.stderr or p.stdout).strip(), p.returncode
    except subprocess.TimeoutExpired:
        # never str() of it (2026-12-06): that is the whole argv, each --param's value with it,
        # and it went into the row's `why` and the fire's output
        ok, said, code = False, "wb run start timed out", 124
    except (OSError, subprocess.SubprocessError) as e:
        ok, said, code = False, str(e), 127
    _say_child(argv, code, began, name=name)
    # scrubbed: what wb run start said can quote a key (console.scrub; the row is kept and printed)
    row = {"ts": started, "run": run, "flow": s["flow"], "outcome": "started" if ok else "error",
           **({} if ok else {"why": console.scrub(said.removeprefix("wb: ")[:4096])[:300]}), "end": store.now()}
    _row(name, row, said=None if ok else f"wb run start: exit {code}")
    print(f"{name}: {summary(row)}")
    return 0 if ok else 1


def _tasks_of(batch: str) -> tuple[list[dict], float | None]:
    """The batch's tasks and their phases, and the API dollars of the closed ones (savings.api_totals)."""
    from . import savings
    ts = [t for t in store.all_tasks(archived=True) if t.spec.get("backlog") == batch]
    rows = {r.get("task"): r for r in store.results(trials=True)}
    api = savings.api_totals([r for t in ts if (r := rows.get(t.name))])
    return ([{"task": t.name, "phase": t.status.get("phase", "?")} for t in ts],
            round(api["cost"], 4) if api["tasks"] else None)


def fire(name: str) -> int:
    """`wb schedule fire`, the unit's command: one headless run of the driver on the backlog, one
    runs.jsonl row. Skips (a row saying why) while the last fire lives, or for money or a key (spend_skip)."""
    s = read(name)
    if s is None:
        print(f"wb schedule fire: no schedule {name!r}", file=sys.stderr)
        console.say("schedule", "fire: no such schedule", name=name)
        return 1
    started = store.now()
    lock = lock_path(name)
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:  # no batch of its own: it starts nothing
            _row(name, {"ts": started, "outcome": "skipped", "why": "the last fire is still running"},
                 said="the last fire is still running")
            print(f"{name}: skipped, the last fire is still running")
            return 0
        # Orchestrator only (2026-12-07): its driver could start nothing and has no editor to do the
        # work with, and a flow's run would only pause: skipped with a row, as for money (#1495)
        if why := routes.admit():
            _row(name, {"ts": started, "outcome": "skipped", "why": why}, said=why)
            print(f"{name}: skipped: {why}")
            return 0
        # the fire's life in the operator's log: this line, then its outcome's (_row), each NORMAL
        console.say("schedule", "fire begins", name=name, what="flow" if s.get("flow") else "backlog",
                    flow=s.get("flow"), driver=None if s.get("flow") else driver_of(s))
        if s.get("flow"):
            try:
                return _fire_flow(name, s, started)
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
        try:
            batch = batch_name(name, started)
        except ScheduleError as e:
            _row(name, {"ts": started, "outcome": "skipped", "why": str(e).split(": ", 1)[-1]},
                 said=str(e).split(": ", 1)[-1])
            print(f"{e}: skipped")
            fcntl.flock(fh, fcntl.LOCK_UN)
            return 0
        try:
            return _fire(name, s, started, batch)
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _opencode_bin() -> list[str] | None:
    """The opencode a fire runs (runner.opencode_bin's: the tests' fake too), None when the unit's
    PATH has none."""
    from .runner import opencode_bin
    if os.environ.get("WB_OPENCODE_BIN"):
        return opencode_bin()
    return [found] if (found := shutil.which("opencode")) else None


def plugin_loaded() -> bool:
    """Whether OpenCode loads the Workbench plugin, whose `workbench` agent carries the rendered
    skill: its last entry in load order (ocplugin.installs) adds it, not a removal."""
    from . import ocplugin
    try:
        found = ocplugin.installs()
    except (RuntimeError, OSError) as e:
        console.detail("schedule", "OpenCode's plugins can't be read: taken as without the Workbench plugin",
                       err=console.err(e))
        return False
    return bool(found) and found[-1]["kind"] != "off"


def _opencode_first() -> str:
    return FIRST_PLUGIN if plugin_loaded() else FIRST_FILES.format(skill=PKG_ROOT / "skill" / "workbench" / "SKILL.md")


def _agy_skill_dir() -> tuple[Path, Path]:
    """Installed `~/.gemini/config/skills/workbench` + `references/driving.md` when set up, else source tree."""
    from . import agyplugin
    installed_dir = agyplugin.skills_dir() / "workbench"
    if (installed_dir / "SKILL.md").is_file() and (installed_dir / "references" / "driving.md").is_file():
        return installed_dir, installed_dir / "references" / "driving.md"
    src_dir = PKG_ROOT / "skill" / "workbench"
    return src_dir, src_dir / "reference" / "driving.md"


def _agy_first() -> str:
    skill_dir, driving = _agy_skill_dir()
    return f"First read the /workbench skill, {skill_dir / 'SKILL.md'}, and {driving}."


def agy_fire_settings(repo: str, wb: str, env: dict | None = None) -> str:
    """Scoped `--settings` JSON for headless `agy -p` (#1982): pin `toolPermission` to
    `request-review` (never the user's own `settings.json` default, which may be `always-proceed`),
    allow wb, workbench_wb MCP, and reading repo/skill, and deny outward git push and gh. Sets
    modelProvider=gemini only when GOOGLE_GEMINI_BASE_URL is set (fake_gemini in tests/CI)."""
    skill_dir, _ = _agy_skill_dir()
    wbs = list(dict.fromkeys(("wb", wb, str(PKG_ROOT / "bin" / "wb"))))
    allow = [*(f"command({w})" for w in wbs), *(f"unsandboxed({w})" for w in wbs),
             "mcp(workbench_wb/*)", f"read_file({repo})", f"read_file({skill_dir})"]
    doc: dict = {
        "toolPermission": "request-review",
        "permissions": {"allow": allow, "deny": ["command(git push)", "command(gh)"]},
    }
    src = os.environ if env is None else env
    if src.get("GOOGLE_GEMINI_BASE_URL"):
        doc["modelProvider"] = "gemini"
    return json.dumps(doc, separators=(",", ":"))


def _fire_wb(env: dict) -> str:
    """The wb an OpenCode fire's prompt names: `wb` when the fire's PATH finds one, else this copy's
    by its full path (OpenCode's Git install puts none on PATH)."""
    return "wb" if shutil.which("wb", path=env.get("PATH")) else str(PKG_ROOT / "bin" / "wb")


def fire_rules(wb: str) -> list[dict]:
    """The OpenCode fire's agent rules, claude -p's tool set (TOOLS, ALLOWED): everything denied,
    then reading and the plugin's tools, wb alone in the shell (each simple command matched, so
    `wb x; git push` runs nothing past wb), and no .env read, an ask nobody answers."""
    rules = [{"action": "*", "resource": "*", "effect": "deny"}]
    rules += [{"action": a, "resource": "*", "effect": "allow"} for a in FIRE_ALLOW]
    rules += [{"action": "read", "resource": r, "effect": "deny"} for r in FIRE_DENY_READ]
    rules += [{"action": "read", "resource": "*.env.example", "effect": "allow"}]
    for w in dict.fromkeys(("wb", wb, str(PKG_ROOT / "bin" / "wb"))):
        rules += [{"action": "shell", "resource": w, "effect": "allow"},
                  {"action": "shell", "resource": f"{w} *", "effect": "allow"}]
    return rules


def opencode_fire_env(repo: str, turns: int, wb: str) -> dict:
    """The OpenCode fire's config: OPENCODE_CONFIG_CONTENT, the user's own with wb's `workbench`
    agent entry (FIRE_AGENT) over theirs, and the project's config off, as runner.rules_env has
    it: loaded after the content, a repo's opencode.json could lift the fire's denies. Its
    instructions come back by name (the repo's AGENTS.md, else CLAUDE.md), as claude -p reads them."""
    from . import models
    from .runner import CONFIG_CONTENT_MAX, PROJECT_CONFIG_OFF
    users = models.users_config_content()
    agents = users.get("agents") if isinstance(users.get("agents"), dict) else {}
    theirs = agents.get(FIRE_AGENT) if isinstance(agents.get(FIRE_AGENT), dict) else {}
    ours: dict = {"agents": {**agents, FIRE_AGENT: {**theirs, "mode": "primary", "steps": turns,
                                                    "permissions": fire_rules(wb)}}}
    if own := next((str(p) for n in ("AGENTS.md", "CLAUDE.md") if (p := Path(repo) / n).is_file()), None):
        listed = users.get("instructions") if isinstance(users.get("instructions"), list) else []
        ours["instructions"] = [*listed, own]
    text = json.dumps({**users, **ours}, separators=(",", ":"))
    if len(text.encode()) > CONFIG_CONTENT_MAX:  # the user's own, too long to add to: wb's alone
        text = json.dumps(ours, separators=(",", ":"))
    return {**dict.fromkeys(PROJECT_CONFIG_OFF, "1"), "OPENCODE_CONFIG_CONTENT": text}


def opencode_outcome(code: int, out: str, err: str) -> dict:
    """An OpenCode fire's row fields from `run --format json`'s events (events.normalize): `opencode`
    {steps, input, output (reasoning in it), cache_read, cache_write, usd when OpenCode priced a
    step}, and `outcome` ran, or `why`: its error event's message, or the exit."""
    from . import events
    use = {"steps": 0, "input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
    usd, error, seen, sid = 0.0, None, False, None
    for line in out.splitlines():
        try:
            raw = json.loads(line)
        except ValueError:
            continue
        if sid is None and isinstance(raw, dict):  # every run event names its session (#1698)
            sid = session_of(raw.get("sessionID"))
        if not isinstance(ev := events.normalize(raw, 1), dict):
            continue
        seen = True
        if ev["kind"] == "step":
            use["steps"] += 1
            use["input"] += ev["in"]
            use["output"] += ev["out"] + ev.get("reasoning", 0)
            use["cache_read"] += ev["cache_read"]
            use["cache_write"] += ev["cache_write"]
            usd += ev.get("cost") or 0
        elif ev["kind"] == "error":
            error = ev["text"] or "an error event"
    row: dict = {"opencode": {**use, **({"usd": round(usd, 4)} if usd else {})}} if seen else {}
    if sid:
        row["session"] = sid
    # a why is scrubbed (console.scrub, 2026-12-06): the row is kept and printed, and an error
    # event or OpenCode's stderr can quote the provider's key
    if code == 0 and seen and error is None:
        row["outcome"] = "ran"
    elif error:
        row["why"] = console.scrub(error[:4096])[:200]
    elif not seen:
        row["why"] = f"opencode run exited {code} without an event: {console.scrub((err or out).strip()[:4096])[:200]}"
    else:
        row["why"] = f"exit {code}"
    return row


def _parse_agy_json(out: str) -> dict | None:
    """Parse `agy --output-format json` stdout into a dict, or None."""
    text = (out or "").strip()
    if not text:
        return None
    try:
        doc = json.loads(text)
        return doc if isinstance(doc, dict) else None
    except ValueError:
        pass
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            doc = json.loads(line)
            if isinstance(doc, dict):
                return doc
        except ValueError:
            continue
    return None


def _agy_denied_actions(doc: dict | None, err: str) -> list[str]:
    """Names of auto-denied actions from agy's JSON `denied_actions` or headless stderr."""
    names: list[str] = []
    raw = doc.get("denied_actions") if isinstance(doc, dict) else None
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                act = item.get("action") or item.get("display_name") or item.get("tool")
                if isinstance(act, str) and act.strip():
                    names.append(act.strip())
            elif isinstance(item, str) and item.strip():
                names.append(item.strip())
    err_text = err or ""
    if "auto-denied" in err_text or ('required the "' in err_text and "permission that headless mode cannot prompt for" in err_text):
        if not names:
            m = re.search(r'required the "([^"]+)" permission', err_text)
            names.append(m.group(1) if m else "unknown")
    return list(dict.fromkeys(console.scrub(n)[:80] for n in names if n))


def agy_outcome(code: int, out: str, err: str) -> dict:
    """An Antigravity CLI (`agy -p --output-format json`) outcome (#1982): `agy` usage/turns,
    `session` (`conversation_id`), and `outcome` ran; or `outcome` error with `denied` and `why`
    when headless auto-denied any action (even on exit 0 / status SUCCESS)."""
    doc = _parse_agy_json(out)
    denied = _agy_denied_actions(doc, err)
    if doc is None:
        if denied:
            return {"outcome": "error", "denied": denied,
                    "why": f"agy headless auto-denied {', '.join(denied)}: unattended mode cannot prompt"}
        tail = console.scrub(((err or "").strip() or (out or "").strip())[:4096])[:200]
        return {"outcome": "error",
                "why": f"agy -p exited {code} without a JSON result" + (f": {tail}" if tail else "")}
    usage = doc.get("usage") if isinstance(doc.get("usage"), dict) else {}
    row: dict = {
        "agy": {
            "turns": int(doc.get("num_turns") or 0),
            "input": int(usage.get("input_tokens") or 0),
            "output": int(usage.get("output_tokens") or 0),
            "thinking": int(usage.get("thinking_tokens") or 0),
            "cache_read": int(usage.get("cache_read_tokens") or 0),
            "total": int(usage.get("total_tokens") or 0),
        }
    }
    if cid := session_of(doc.get("conversation_id")):
        row["session"] = cid
    if denied:
        row["outcome"] = "error"
        row["denied"] = denied
        row["why"] = f"agy headless auto-denied {', '.join(denied)}: unattended mode cannot prompt"
        return row
    if code == 0 and doc.get("status") in (None, "SUCCESS"):
        row["outcome"] = "ran"
        return row
    row["outcome"] = "error"
    msg = doc.get("error") or doc.get("message") or (err or "").strip() or doc.get("status") or f"exit {code}"
    row["why"] = console.scrub(str(msg)[:4096])[:200]
    return row


# The conversation behind a night's work (#1698, 2026-12-03): a fire's output went to last.json(l),
# overwritten by the next, and its row kept no session id, so the driver's reasoning about the
# night's tasks could be neither found nor resumed. The row's `session`, from the driver's own
# output (Claude's result `session_id`, OpenCode's run events' `sessionID`), and `wb schedule
# list` prints the way back into it. Only an id a command line can carry as it is.
def session_of(sid) -> str | None:
    """A driver's session id fit to print in a command, else None."""
    return sid if isinstance(sid, str) and store.SESSION_RE.fullmatch(sid) else None


def resume_line(s: dict, row: dict) -> str | None:
    """The command that resumes a backlog fire's driver session, in the schedule's repo: Claude
    Code's `claude --resume <id>`, OpenCode's `opencode -s <id>`, or Antigravity's `agy -r <id>`;
    None when the row has no session."""
    if not (sid := session_of(row.get("session"))):
        return None
    cmd = (f"opencode -s {sid}" if row.get("driver") == "opencode"
           else f"agy -r {sid}" if row.get("driver") == "agy"
           else f"claude --resume {sid}")
    return f"cd {shlex.quote(str(_repo_of(s)))} && {cmd}" if s.get("repo") else cmd


# A fire's conversation as a thread (#1711, 2026-12-03): its session id was only in runs.jsonl
# (#1698), and `wb chat thread list`, the page and `wb chat thread attach` knew no conversation
# a night's work was done in. Once the fire has run, its session is a roster thread labelled "from
# schedule <name>", `headless` and `by: "schedule"`, naming the fire's own process: never a
# conversation wb runs turns in (chat.dispatched), never live once the fire ends, its `resume`
# the way back, and a terminal's `claude --resume` of it an `attach`.
FIRE_TITLE = "from schedule {name}"


def fire_thread(name: str, s: dict, driver: str, sid) -> str:
    """Record fire ``name``'s driver session ``sid`` as a roster thread: its id, else "" (none
    recorded, or a thread already). Never fails the fire."""
    from . import chat
    if not (sid := session_of(sid)) or driver not in DRIVERS:
        return ""
    try:
        if store.thread_of(sid):
            return ""
        tid, pid, repo = f"{driver}:{sid}", os.getpid(), str(_repo_of(s)) if s.get("repo") else ""
        chat._thread_row("open", tid, {"driver": driver, "session": sid, "pid": pid, "start": chat._started(pid),
                                       "machine": store.machine(), "cwd": repo, "repo": chat._repo(repo) or repo,
                                       "title": FIRE_TITLE.format(name=name), "headless": True, "by": "schedule"})
        return tid
    except OSError as e:
        print(f"{name}: its conversation isn't a thread: {e}", file=sys.stderr)
        console.say("schedule", "fire's conversation isn't a thread", name=name, err=console.err(e))
        return ""


def _event_lines(out: str) -> dict:
    """{lines, not_events} of an OpenCode fire's output, for its VERBOSE line: opencode_outcome
    passes over each line that is no JSON without counting it."""
    lines = out.splitlines()
    return {"lines": len(lines), "not_events": sum(1 for ln in lines if not ln.lstrip().startswith("{"))}


def _fire(name: str, s: dict, started: float, batch: str) -> int:
    from . import bench, cli, media
    if why := spend_skip():
        _row(name, {"ts": started, "outcome": "skipped", "batch": batch, "why": why}, said=why)  # wb's own words
        print(f"{name}: skipped: {why}")
        return 0
    row = {"ts": started, "batch": batch, "outcome": "error"}
    how = None  # why it ended in error, in words fit for the operator's log (_row's ``said``)
    driver = driver_of(s)
    if driver == "opencode":
        row["driver"] = driver
        exe = _opencode_bin()
    elif driver == "agy":
        row["driver"] = driver
        exe = [found] if (found := shutil.which("agy")) else None
    else:
        exe = [found] if (found := shutil.which("claude")) else None
    text = None
    try:
        text = Path(s["file"]).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as e:
        row["why"] = f"the backlog file: {e}"
        how = f"the backlog file: {console.err(e)}"
    if text is not None and not exe:
        row["why"] = how = f"{driver} ({DRIVER_NAMES[driver]}) isn't on the unit's PATH"
    if "why" in row:
        _row(name, {**row, "end": store.now()}, said=how)  # the log's line beside the print
        print(f"{name}: {row['why']}", file=sys.stderr)
        return 1
    store.write_json(sched_dir(name) / "fire.json", {"pid": os.getpid(), "started": started, "batch": batch})
    # a stop (systemctl stop, a kill) ends the driver's whole group through run_group, and the row is written
    old = signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    cli.keep_awake(os.getpid(), f"schedule {name}")  # the driver between tasks too, not only runners
    turns = int(s.get("max_turns") or TURNS)
    repo = str(_repo_of(s))
    env = _fire_env(name)
    if driver == "opencode":
        prompt = PROMPT_OPENCODE.format(name=name, first=_opencode_first(), wb=_fire_wb(env), batch=batch,
                                        repo=repo, file=s["file"], text=text.strip())
        argv = [*exe, "run", "--standalone", "--agent", FIRE_AGENT, "--auto", "--format", "json",
                "--title", f"wb schedule {name}: {batch}", "--", prompt]
        env.update(opencode_fire_env(repo, turns, _fire_wb(env)))
        last = "last.jsonl"
    elif driver == "agy":
        wb = _fire_wb(env)
        prompt = PROMPT_AGY.format(name=name, first=_agy_first(), wb=wb, batch=batch,
                                   repo=repo, file=s["file"], text=text.strip())
        p_flag = [f"-p={prompt}"] if prompt.startswith("-") else ["-p", prompt]
        argv = [*exe, "--settings", agy_fire_settings(repo, wb, env), "--output-format", "json", *p_flag]
        env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
        last = "last.json"
    else:
        from . import headless, permit
        prompt = PROMPT.format(name=name, skill=PKG_ROOT / "skill" / "workbench" / "SKILL.md", batch=batch,
                               repo=repo, file=s["file"], text=text.strip())
        # with the web's answers on, an ask waits for the user on the page up to permit.ASK_WAIT (#1710)
        (sched_dir(name) / permit.FAILED).unlink(missing_ok=True)
        argv = [*exe, "-p", "--output-format", "json", "--max-turns", str(turns),
                *headless.claude_permissions(sched_dir(name), s.get("unattended") or permit.DEFAULT),
                "--allowedTools", *ALLOWED, "--disallowedTools", *DENIED, "--", prompt]
        last = "last.json"
    began = _CLOCK()
    try:
        if console.verbose():  # a child that lasts the night: its start too
            console.detail("schedule", f"{console.argv(argv)}: started", name=name, turns=turns, hours=FIRE_HOURS)
        p = media.run_group(argv, FIRE_HOURS * 3600, src=None, cwd=repo, env=env,  # _say_child says it
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        (sched_dir(name) / last).write_text(p.stdout or "", encoding="utf-8")
        row["exit"] = p.returncode
        # its output's sizes, never a word of it; an OpenCode driver's lines that were no event too
        _say_child(argv, p.returncode, began, name=name, stdout_chars=len(p.stdout or ""),
                   stderr_chars=len(p.stderr or ""),
                   **(_event_lines(p.stdout or "") if driver == "opencode" and console.verbose() else {}))
        if driver == "opencode":
            row.update(opencode_outcome(p.returncode, p.stdout or "", p.stderr or ""))
        elif driver == "agy":
            row.update(agy_outcome(p.returncode, p.stdout or "", p.stderr or ""))
        else:
            try:
                result, calls = bench._self_result(json.loads(p.stdout))
            except ValueError:
                # scrubbed (console.scrub, 2026-12-06): the row is kept and printed, and claude's
                # stderr can quote a key
                row["why"] = (f"claude -p exited {p.returncode} without a JSON result: "
                              f"{console.scrub((p.stderr or p.stdout or '').strip()[:4096])[:200]}")
                how = "no JSON result from the driver"
            else:
                row["claude"] = bench._self_usage(result, calls)
                if sid := session_of(result.get("session_id")):
                    row["session"] = sid
                if p.returncode == 0 and not result.get("is_error"):
                    row["outcome"] = "ran"
                else:
                    row["why"] = str(result.get("subtype") or f"exit {p.returncode}")
    except subprocess.TimeoutExpired:
        row["why"] = how = f"stopped after {FIRE_HOURS} h"
    except SystemExit:
        row["why"] = how = "stopped by a signal"
    finally:
        signal.signal(signal.SIGTERM, old)
        if driver == "claude":  # its asks (#1710): how each ended, and under `fail` the one that ended it
            from . import permit
            if asked := permit.asked_since(sched_dir(name), started):
                row["asks"] = [{k: a[k] for k in ("tool", "how", "reply") if a.get(k)} for a in asked]
            if failed := permit.failed_since(sched_dir(name), started):
                row.update(outcome="error", why=failed.get("why") or "an ask nobody answered", unattended="fail")
                how = "an ask nobody answered"
        tasks, usd = _tasks_of(batch)
        _row(name, {**row, "end": store.now(), "tasks": tasks, **({"api_usd": usd} if usd is not None else {})},
             said=None if row["outcome"] == "ran" else how or "the driver failed")
        (sched_dir(name) / "fire.json").unlink(missing_ok=True)
        fire_thread(name, s, driver, row.get("session"))
    print(f"{name}: {summary(runs(name)[-1])}")
    return 0 if row["outcome"] == "ran" else 1


def doctor_lines() -> list[tuple[bool, str]]:
    """wb doctor's: each schedule, its last run, its unit, and whether its PATH finds what it needs
    (needs: claude for a backlog Claude Code drives, opencode always) and its wb is there."""
    out = []
    for name in names():
        s = read(name) or {}
        rows = runs(name)
        last = summary(rows[-1]) if rows else "never fired yet"
        path = (s.get("env") or {}).get("PATH", "")
        gaps = [f"{p} not on its PATH" for p in needs(s) if not shutil.which(p, path=path)]
        if newest_wb(s) is None:  # the unit's own, not this wb's (#1497): it said ok while each fire exited 2
            where = s["wb_cache"][0] if s.get("wb_cache") else s.get("wb") or PKG_ROOT / "bin" / "wb"
            gaps.append(f"its wb is gone ({where}): wb schedule rm {name}, then add")
        if not all(p.exists() for p in unit_files(unit_name(name, s))):
            gaps.append("its unit is gone (wb schedule rm, then add)")
        elif not s.get("unit") and not _ours(name):  # a pre-#1797 name another profile took
            gaps.append(f"its unit fires another profile's {name} (wb schedule rm {name}, then add)")
        # until a fire has run: one launchd kept out writes no row (#1539); a hand run's row clears it too
        if not any(r.get("outcome") != "error" for r in rows) and (note := privacy_note(s)):
            gaps.append(note)
        out.append((not gaps, f"schedule {name} ({(s.get('at') or {}).get('said')}): last {last}"
                    + (f"; {'; '.join(gaps)}" if gaps else "")))
    return out


def cmd(a) -> None:
    """wb schedule add | list | rm | run | fire."""
    from .cli import die
    try:
        if a.action == "add":
            print("\n".join(add(a.name, a.file, a.repo, a.at, a.max_turns, a.flow, a.param, a.budget_usd,
                                  a.driver, a.unattended)))
        elif a.action == "list":
            print("\n".join(listing()))
        elif a.action == "rm":
            print(remove(a.name))
        elif a.action == "run":
            print(run_now(a.name))
        elif a.action == "fire" and (code := fire(a.name)):
            sys.exit(code)
    except ScheduleError as e:
        die(str(e), 3 if isinstance(e, ScheduleRefused) else 1)

