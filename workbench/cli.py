"""wb: hand a coding task to an OpenCode agent (GPU or API), review it, accept or discard it.

Every command prints a short, plain report: it is read by the orchestrator agent, whose tokens
are the scarce resource, and by a person at a terminal.
"""
import argparse
import contextlib
import copy
import datetime
import fnmatch
import functools
import hashlib
import io
import ipaddress
import json
import math
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
import traceback
from collections import defaultdict
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

from . import (__version__, ask_mcp, audio, bench, cards, chat, claude_code, completion, console, context, door, driver, gitops, hardware, images,
               lane, lessons, media, models, ocplugin, optimize, patches, progress, results, roster, router, routes, runs,
               savings, scan, skills, stats, store, story, studio, transcript, tuning, upstream, verify, videos,
               webpush)
from .watch import Watcher, wait_exit
from . import runner
from . import keyhole
from . import meter
from . import privacy
from . import decide
from . import schedule
from .runner import PKG_ROOT

# `{spec}`: the file this prompt is written to, rounds/<n>/prompt.md (wb start, wb next). In the
# user's message, not the system prompt alone (context.spec_note's `## Your task`): OpenCode 2.3.2's
# compaction template keeps exact paths, so a compacted agent's checkpoint still names the file.
# E11 of #1134: 6 of the 16 asks on record were an agent asking Claude for its spec again after a
# compaction; on the GPU (3 pairs, 2026-11-24) naming it here cut tokens x0.40 (3/3 lower) and
# minutes x0.81.
PROTOCOL = """

---
How to work (workbench protocol):
- You are in a git worktree on branch {branch}. Git is read-only for you; leave the changes
  uncommitted. Your reviewer commits, pushes and deploys.
{test_line}{experiment_protocol}- This step's full text, this message as it was sent, is saved in `{spec}`. If your
  session is compacted and only a summary of the task is left, read that file again before
  you go on; don't ask for it.
- If the spec is genuinely ambiguous, you may call the `ask_reviewer` tool ({budget} \
question(s) for this task). Otherwise make reasonable choices and say what you assumed.
- Finish with a short summary: the files you changed, the test result, and any assumptions.
  If you hit something the next agent would trip on too (a library's quirk, a pitfall, a check
  worth running), add a line `Lesson: <the rule, and why>` to it.
"""

# The writing role's protocol (#1025): prose under its own rules, not the coding ones. Its fold
# and first bullet, `{test_line}`, the `{spec}` and ask_reviewer bullets and the
# `Lesson: <the rule, and why>` line are PROTOCOL's word for word: bench.FOLD and bench.TEST_LINE,
# transcript's fold and runner.outline_section's split read them, lessons.LESSON the summary's
# `Lesson:` lines. Its summary bullet is its own (the [TK] gaps, the check's result).
WRITING_PROTOCOL = """

---
How to work (workbench protocol):
- You are in a git worktree on branch {branch}. Git is read-only for you; leave the changes
  uncommitted. Your reviewer commits, pushes and deploys.
{test_line}{experiment_protocol}- This step's full text, this message as it was sent, is saved in `{spec}`. If your
  session is compacted and only a summary of the task is left, read that file again before
  you go on; don't ask for it.
- If the spec is genuinely ambiguous, you may call the `ask_reviewer` tool ({budget} \
question(s) for this task). Otherwise make reasonable choices and say what you assumed.
- This is a writing task: change only the prose the brief names, or clearly means. No code,
  config or dependency changes.
- Facts come from the brief, the repository and the sources it names. Never invent a number,
  quote, name, command or link: write [TK: what is missing] and list it in your summary.
- Don't reflow, rewrap or reformat text you aren't changing: your reviewer reads the diff line by
  line.
- Finish with a short summary: the files you changed, every [TK] gap, the check's result if there
  is one, and any assumptions. If you hit something the next agent would trip on too, add a line
  `Lesson: <the rule, and why>` to it.
"""
WRITING = "writing"  # the prose role (#1025; the roles: #1014)
# Each handbook's protocol (#1652): a role's handbook (routes.HANDBOOKS) brings its own, wb's
# base PROTOCOL for every other role, never picked by the role's name
PROTOCOLS = {"writing": WRITING_PROTOCOL}

# A report task's protocol (#1278): it reads and returns one object, never a diff. Its fold, its
# first two bullets' shape, the `{spec}` and ask_reviewer bullets and the `Lesson: <the rule, and
# why>` line are PROTOCOL's word for word (bench.FOLD, transcript's fold, runner.outline_section,
# lessons.LESSON read them); its last bullet ends with the object, not a summary of files
# changed: that bullet cost 1-2K characters of prose before each object (#1278's study,
# 2026-11-25). "(workbench report protocol)" is how tests/fake_opencode.py knows one.
REPORT_PROTOCOL = """

---
How to work (workbench report protocol):
- You are in a git worktree on branch {branch}, read-only to you, and git is read-only too: this
  is a report task, you read and report and change nothing. To run anything, copy what it needs
  under $TMPDIR first.
{test_line}{experiment_protocol}- This step's full text, this message as it was sent, is saved in `{spec}`. If your
  session is compacted and only a summary of the task is left, read that file again before
  you go on; don't ask for it.
- If the spec is genuinely ambiguous, you may call the `ask_reviewer` tool ({budget} \
question(s) for this task). Otherwise make reasonable choices and say what you assumed.
- End with your result, one JSON object matching the schema in `{schema}`: call the
  `submit_result` tool with the whole object, once; if you can't call it, end your last message
  with the object, nothing after it. If you hit something the next agent would trip on too,
  add a line `Lesson: <the rule, and why>` before the object.
"""


def protocol_for(spec: dict) -> str:
    """The protocol a task's prompts end with: REPORT_PROTOCOL for a report task (#1278),
    its handbook's (PROTOCOLS: WRITING_PROTOCOL for writing's, the writing role's and a #1625 role's
    with like writing, #1652), else PROTOCOL. ``spec``: task.json, or what wb start is about to
    write there."""
    if spec.get("report"):
        return REPORT_PROTOCOL
    return PROTOCOLS.get(routes.handbook_in(spec), PROTOCOL)


def self_review(asked: bool | None, handbook: str | None) -> bool | None:
    """task.json `self_review`: --self-review/--no-self-review, else None (the tuning's pick, any
    role's, #1652). A task on writing's handbook is off unless asked: its check is a code check,
    mutating tests a prose task hasn't, a round spent (on an API model, paid) for nothing (#1025)."""
    return False if asked is None and handbook == WRITING else asked


def test_line(test: str | None) -> str:
    """The protocol's acceptance line (bench.TEST_LINE reads it back for a task from before status
    `step_tests`, #941). It names the command and
    keeps the agent to it: two agents in a row ran the whole suite for half an hour after theirs
    passed (2026-11-18, #127), and the runner runs the command after each round anyway."""
    return (f"- The acceptance command is `{test}`. Run it before you finish and make it pass. "
            "Never weaken, skip or delete tests to get there. Don't run the whole suite unless the "
            "spec asks: it can outlast your round, and your reviewer runs it at review.\n") if test else ""



# The last refusal, kept for main's record of the command in the operator's log (console.py,
# 2026-12-06): a refusal went to the caller's stderr and nowhere else, so one made under the mod, a
# schedule or the web's own child was never seen by anyone. [its message as printed, and what the
# record says in its place when the message can't be said (None: the message, through _said)].
_DIED: list = []


def die(msg: str, code: int = 1, said: str | None = None):
    """Refuse: the message on stderr, the exit status. ``said``: what the operator's log records
    in the message's place, already fit for a line, when the message holds what a line may not
    (a failed git call's whole argv: main's)."""
    _DIED[:] = [msg, said]
    print(f"wb: {msg}", file=sys.stderr)
    sys.exit(code)


# ---- the operator's log, inside the commands (console.py; the design of 2026-12-06) -------------
# main's record says each wb command once it ends. These say what that line cannot: what a command
# did on the way (a runner spawned, a dead one reaped, a SIGKILL, a commit, a merge or not) and
# the children it ran and waited for. src `wb`, task=<name> where there is one. None of them
# raises or prints: both of a command's streams are parsed, and a line lost is only a line lost.
def _log_child(argv, began: float, r=None, e=None, loud: bool = False, **fields) -> None:
    """A child wb ran and waited for (git, loginctl, systemd-run, a lane's probe), VERBOSE: its
    command line through console.argv (never its output, never its environment), its exit status
    and milliseconds. A status is often the answer (git cat-file -e, check-ignore), so a non-zero
    one is no failure here: the caller says one. A child that timed out is NORMAL, and with
    ``loud`` one that could not start: ``e`` through console.err, never str() of it (a
    TimeoutExpired's is the whole argv)."""
    try:
        failed = e is not None and (loud or isinstance(e, subprocess.TimeoutExpired))
        if not failed and not console.verbose():
            return
        ms = int((_STOPWATCH() - began) * 1000)
        if e is not None:
            (console.say if failed else console.detail)(
                "wb", "child failed", argv=console.argv(argv), err=console.err(e), ms=ms, **fields)
        else:
            console.detail("wb", "child", argv=console.argv(argv), exit=getattr(r, "returncode", None),
                           ms=ms, **fields)
    except Exception:  # a log line never changes how a command runs
        pass


def _run_logged(argv, **kw):
    """subprocess.run(argv, **kw), the child in the operator's log (_log_child). What it returns
    and what it raises are subprocess.run's own."""
    began = _STOPWATCH()
    try:
        r = subprocess.run(argv, **kw)
    except (OSError, subprocess.SubprocessError) as e:
        _log_child(argv, began, e=e)
        raise
    _log_child(argv, began, r)
    return r


# A sentence of gitops' own that lists commits by `%h %s` (put_on_branch's refusal, merge's "doesn't
# hold the task's base"): from the list on it is other commits' subjects, which a line never says.
_SUBJECTS = re.compile(r"(\bcommit\(s\)[^(]{0,80})\(.*", re.S)


def _log_why(e, hidden=()) -> str:
    """An exception as a line of the operator's log says it: a failed git call as its arguments
    through console.argv and git's answer as foreign text (_git_said: its message holds a
    commit's whole -m), anything else as console.err. Never str(e), never repr(e). A GitError
    that carries no argv is a sentence gitops made, and it may quote the call that failed, a
    commit's message with it (merge's `squashing … failed and was backed out: git … commit -m
    <the message>`, commit's `not committed: … (git … -m <the message>: no answer)`): console.err
    wrote the message's subject into `accept: not merged` (the reviewers, 2026-12-06). So the
    caller names the texts it gave git (``hidden``: each whole and its first line, which is all
    a sentence cut at a line's end keeps of it) and they are `<N chars>` here, as is a list of
    other commits' subjects (_SUBJECTS)."""
    try:
        if (said := _git_said(e)) is not None:
            return said
        if isinstance(e, gitops.GitError):
            texts = [str(h) for h in hidden if h]
            texts += [ln for t in texts for ln in t.strip().splitlines()[:1]]
            return _said(_SUBJECTS.sub(r"\1(their subjects are not said here)", str(e)), texts)
        return console.err(e)
    except Exception:
        return "error"


def _log_refusal() -> str | None:
    """The last die()'s message as a line may say it (_said), for a batch that went on past one
    task's refusal (wb resume a b c, wb takeover --all, wb remote): the reason was on stderr
    alone, and the batch's outcome per task was recorded nowhere."""
    try:
        msg, ready = (*_DIED, None, None)[:2]
        if ready is not None:
            return console.scrub(ready)[:SAID_MAX]
        return _said(msg, []) if msg else None
    except Exception:
        return None


def _log_said(msg, hidden=()) -> str | None:
    """What wb said on stderr (a refusal's line, a child wb's) as a line may say it: _said,
    without the argument values in ``hidden`` (a Settings row's value is How you work's text)."""
    try:
        return _said(str(msg), [str(h) for h in hidden if h is not None]) or None
    except Exception:
        return None


def _child_said(e) -> str | None:
    """die's said= for a failure that may be a child's timeout: a TimeoutExpired's own words are
    its whole command line (a media engine's with the prompt filled in, git clone's with the
    URL), so the record says console.err's instead. None for any other failure: the message."""
    return console.err(e) if isinstance(e, subprocess.SubprocessError) else None


def _log_by() -> str | None:
    """_ran_by for a line's by=: who ran this wb, or nothing when that can't be read."""
    try:
        return _ran_by()
    except Exception:
        return None


def _rmtree_said(d, what: str, under=None) -> None:
    """shutil.rmtree(d, ignore_errors=True), and a NORMAL line when ``d`` is still there after
    it: a half-made task directory or a rules directory left behind was said nowhere, and the
    first keeps its name refused until gc finds it. ``under``: the directory the line names in
    ``d``'s place (under=), for a ``d`` whose own name is not wb's to say (a skill import's copy
    is named after its URL, a password in it with its `:` and `@` gone: no shape left to scrub)."""
    shutil.rmtree(d, ignore_errors=True)
    try:
        if os.path.lexists(d):
            where = {"under": console.where(under)} if under is not None else {"path": console.where(d)}
            console.say("wb", f"{what} could not be removed: left behind", **where)
    except Exception:
        pass


def read_text(src: str, what: str) -> str:
    """A spec or message: the file `src`, or stdin for "-", as strict UTF-8. A Latin-1 or CP1252
    file raised a traceback, and piped from a C-locale shell (stdin's surrogateescape) passed every
    check and died writing prompt.md, leaving a task with no status that only discard cleared
    (#873, Claude's audit of 1.90.24)."""
    if src == "-" and not hasattr(sys.stdin, "buffer"):  # already text (a StringIO)
        return sys.stdin.read()
    data = sys.stdin.buffer.read() if src == "-" else Path(src).read_bytes()
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as e:
        die(f"{'stdin' if src == '-' else src}: {what} isn't UTF-8 (byte {e.start}): save it as UTF-8")


def need(name: str) -> store.Task:
    """The task a command names, by its name exactly. 'foo/', './foo' (or 'Foo' on macOS) opened
    tasks/foo too, but the runner's command line says 'foo': its live runner read as dead, so
    reap failed the task under a notice no reader takes, and discard removed the worktree under
    the agent (#782)."""
    if not store.NAME_RE.match(name):
        canon = os.path.normpath(name.strip()).lower()
        hint = f": wb … {canon}" if store.NAME_RE.match(canon) and store.Task(canon).exists else ""
        die(f"{name!r} isn't a task name (lowercase letters, digits and hyphens){hint}")
    t = store.Task(name)
    if not t.exists:
        die(f"no task named {name!r} (wb status lists them)")
    return t


# When the driver may write code for a delegated task (#92): the user's choice, `wb coding`. The
# local agent gets the first shot in all three; the driver can always review and advise. Without a
# saved choice it is "decide", which is how Claude worked before there was a choice. `{who}` is
# the driver's name (coding_said): every line said Claude to an OpenCode user too (the owner,
# 2026-12-02: "we assume its claude a lot ... opencode is first class").
CODING_LABEL = "Orchestrator coding"
CODING = {"only": ("Only when I say", "You tell {who} when to write code."),
          "ask": ("Ask me first", "{Who} asks you in a dialog before it edits code in a task."),
          "decide": ("Let {who} decide",
                     "{Who} uses its judgment to guide the agent or make a fix itself.")}


def _driver_name(other: str = "your orchestrator") -> str:
    """The calling driver's name for a line it or the user reads (story.who): Claude, OpenCode,
    else ``other`` (a terminal, or a driver wb can't name: the orchestrator may be anything, the
    owner, 2026-12-02)."""
    return story.who(store.caller_kind(), other)


def _actor() -> str:
    """Who a task's event or status says acted, from the calling driver: Claude, OpenCode, else
    "the reviewer" (whoever reviews: a terminal's user, another driver). Each said Claude."""
    return _driver_name("the reviewer")


def coding_said(mode: str, who: str | None = None) -> tuple[str, str]:
    """CODING[``mode``]'s label and sentence with ``who`` (default: the caller's, _driver_name) filled in."""
    return tuple(story.fill(t, {"who": who or _driver_name()}) for t in CODING[mode])


def coding_mode() -> str:
    """coding.json's `mode` as chosen; none chosen is Asking first's `coding` verdict: ask at Careful,
    else decide (#1720's review, 2026-12-03: the old High said "asks" while this said decide). A
    choice is read with the user's Asking line over it (studio.row_as_read, #1758)."""
    mode = (store.read_json(store.home() / "coding.json", {}) or {}).get("mode")
    if mode in CODING:
        return studio.row_as_read("coding", mode)
    return "ask" if studio.asks("coding")[0] else "decide"


def _allowances(task: store.Task) -> list[dict]:
    return (store.read_json(task.dir / "coding.json", {}) or {}).get("allowed") or []


def _allow(task: store.Task, edit: str, said: str, when: str | None = None) -> None:
    rows = _allowances(task) + [{"edit": edit, "said": said, "ts": store.now(), "used": None,
                                 **({"when": when} if when else {})}]
    store.write_json(task.dir / "coding.json", {"allowed": rows})
    task.event({"ts": store.now(), "round": task.status.get("round"), "kind": "coding",
                "text": f"the user allowed {_actor()}: {edit}" + (f", if {when}" if when else "")})


def coding_allowed(task: store.Task) -> dict | None:
    """What the user allowed Claude to edit in this task and Claude hasn't handed back yet."""
    return next((x for x in _allowances(task) if not x.get("used")), None)


def _spent(x: dict) -> bool:
    """Whether handing the work back spends this allowance: a plain yes always; a one-task
    exception (#94, its `when`) only once Claude has started on it (the mod stamps `started` at
    its first edit), so one granted for "if the next try still fails" waits through that try."""
    return not x.get("when") or bool(x.get("started"))


def _coding_used(task: store.Task) -> None:
    """An allowance ends when the work goes back to the agent: a retried or resumed task
    remembers it was used, and the next edit needs the user again."""
    rows = _allowances(task)
    if any(not x.get("used") and _spent(x) for x in rows):
        store.write_json(task.dir / "coding.json", {"allowed": [
            {**x, "used": x.get("used") or (store.now() if _spent(x) else None)} for x in rows]})


def _model_still_listed(task: store.Task, prompt: str | None = None, fresh: bool | None = None,
                        images: int = 0) -> None:
    """An API task's model must still be in OpenCode's catalog before feedback, next or resume
    writes a round: exit 3 with runner.left_catalog's line, never another model (#1016). And
    wb start's spend refusal (meter.refusal: no price, no day cap (#1089), today at the cap or
    within one request at its worst of it, #1150), the same exit: the round written past it
    stopped at once as a spend `stuck`, a Claude wake for nothing, with a review counted or a
    step committed for a round that never ran (#1118, 2026-11-23). That request's input is the
    round's first (runner.first_tokens of ``prompt`` and ``fresh``): the session's context
    left out, the check passed and the room refused it at once (#1173, 2026-11-24); ``images``,
    --image's, besides the task's own (#1199's review). Its advice
    is a running task's: the role on the GPU for the next tasks only, as this one keeps its API
    model (#1171). And Agents on GPU (#1213), whose stop the runner's would be at once."""
    if task.spec.get("via") != "api":
        return
    if why := _agents_gpu_now(task):
        die(why, 3)
    if (m := models.lookup(task.spec.get("model") or "")) is None:
        die(runner.left_catalog(task), 3)
    if why := meter.refusal(m, task.spec.get("role"), task=task,
                            tokens=runner.first_tokens(task, prompt, fresh, images)):
        die(why, 3)


def _agents_gpu_now(task: store.Task) -> str:
    """Why an API task can't take a round now: the Agents switch on GPU, the user's "nothing
    spends" (routes.AGENTS_GPU, #1213), the runner's stop before its next round; else ""."""
    if task.spec.get("via") != "api" or not routes.agents_gpu():
        return ""
    n = task.name
    return (f"{routes.AGENTS_GPU}: {n} runs on its API model {task.spec.get('model')}, so no round of it "
            f"runs now. {routes.AGENTS_BACK}, then this again; or wb takeover {n} or wb discard {n}")


def _solo_gate(task: store.Task | None = None) -> None:
    """Orchestrator only (2026-12-07): exit 3 with routes.admit's line while subagents are paused,
    before a start or a round writes anything (a task, a prompt, wb next's commit)."""
    if why := routes.admit(task.name if task is not None else ""):
        console.say("wb", "refused: subagents are paused", task=task.name if task is not None else None)
        die(why, 3)


def _opencode_again(task: store.Task) -> None:
    """wb start's check of OpenCode, again before feedback, next or resume writes anything:
    reinstalled from npm or GitHub's Latest (1.x) mid-task, the round failed as "opencode exited
    1" and was charged to the model (#866). The version it finds is the runner's to compare with
    (status `opencode`, runner.opencode_moved)."""
    if (have := runner.opencode_version()) and have < (2, 0):
        die(f"OpenCode {have[0]}.{have[1]} can't run tasks: workbench needs OpenCode 2.x: "
            f"{runner.OPENCODE_GET}", 3)
    if have:  # outside OPENCODE_TESTED: wb doctor says it, not every command (#1322)
        task.set_status(opencode=f"{have[0]}.{have[1]}")


def _credit_turn(task: store.Task) -> None:
    """A task its API provider stopped (status `infra: provider`), resumed by the user: its
    provider's `no_credit` mark, if one holds, becomes its turn to ask (models.credit_ask), so a
    top-up's resume runs at once, not after the mark's 900 s (the review of #1178, 2026-11-24)."""
    if task.status.get("infra") != "provider" or not runner.api_task(task):
        return
    try:
        models.credit_ask(runner.provider_of(task), task.name)
    except Exception as e:  # an unreadable file: its runner's credit_turn reads it as no mark either
        console.detail("wb", "the provider's no-credit mark not turned into this task's ask", task=task.name,
                       err=console.err(e))


def spawn_runner(task: store.Task) -> int:
    _coding_used(task)  # work handed (back) to the agent: Claude's allowance, if any, is spent
    env = context.detached_env()  # the user's PYTHONPATH kept for the agent (#512)
    env.pop("WB_TASK", None)  # the agent's mark (runner.sweep kills what carries it), not the runner's
    # a stop wb made earlier says nothing about this runner, nor an earlier runner's beat (#872)
    task.set_status(stopping=None, parked=None, beat=None, rewound_to=None)  # said once (#1198)
    # handed back to the agent: no longer Claude's, so a later session adopting its review turns
    # workbench mode back on (#926: the mod's delegatedWork read the old takeover). Kept for a
    # task not checked out, whose runner's #655 guard reads it
    if task.status.get("taken_over") and runner.checked_out(task):
        task.set_status(taken_over=None)
    # the phase before a takeover says nothing once an agent runs again: the next takeover
    # records the phase this runner leaves (#1592's second hand-back, 2026-11-27)
    task.set_status(prior_phase=None)
    with open(task.dir / "runner.log", "a") as log:
        # -X utf8: the runner reads and writes its files as UTF-8 under any locale (the
        # 2026-11-16 audit); a flag, not PYTHONUTF8, so the agent and its tests keep their own
        proc = detach([sys.executable, "-X", "utf8", "-m", "workbench.runner", task.name],
                      awake=f"task {task.name}", cwd=PKG_ROOT, env=env, stdout=log, stderr=log)
    task.set_status(pid=proc.pid, machine=store.machine(), host=store.host())  # whose pid (#849)
    _log_spawned(task, proc.pid)
    return proc.pid


def _log_spawned(task: store.Task, pid: int) -> None:
    """The one place every runner starts (start, feedback, next, resume): its NORMAL line in the
    operator's log. Ids and names only: never the prompt, the spec or the environment."""
    try:
        st, spec = task.status, task.spec
        console.say("wb", "runner spawned", task=task.name, pid=pid, model=spec.get("model") or spec.get("generator"),
                    role=spec.get("role"), side=spec.get("via") or "gpu", round=st.get("round"),
                    **{"for": st.get("round_for")}, by=_log_by())
    except Exception:  # a line never fails the start it tells of
        pass


def _loginctl(*argv) -> str:
    """loginctl's answer, or "" when it has none (absent, failing, slow)."""
    began = _STOPWATCH()
    try:
        r = subprocess.run(["loginctl", *argv], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError) as e:
        _log_child(["loginctl", *argv], began, e=e)  # read as "" (KillUserProcesses unknown is no)
        return ""
    _log_child(["loginctl", *argv], began, r)
    return r.stdout.strip() if r.returncode == 0 else ""


def kills_sessions() -> bool:
    """logind kills every process of a login session at logout (KillUserProcesses=yes). The
    manager's property: `show-session` with no session (systemd 262 has no `show` verb, and
    asking it found nothing to warn about anywhere)."""
    return bool(shutil.which("loginctl")) and \
        _loginctl("show-session", "-p", "KillUserProcesses", "--value") == "yes"


SELF_CGROUP = Path("/proc/self/cgroup")


def in_service(unit: str | None = None) -> bool:
    """This process runs in a systemd service's own cgroup (wb-chat.service's, for every wb the
    web app runs), which a stop or restart of the unit kills whole. A terminal's is a scope; an
    INVOCATION_ID alone says nothing, as terminals pass theirs on. False off Linux. ``unit``
    ("wb-chat.service"): that service's alone; any service's read a scheduled backlog's wb update
    (wb-schedule-<x>.service) as the web app's own (the review of 2026-12-04)."""
    try:
        lines = SELF_CGROUP.read_text().splitlines()
    except OSError:
        return False
    end = f"/{unit}" if unit else ".service"
    return any(ctl in ("", "name=systemd") and path.rstrip().endswith(end)
               for _, ctl, path in (ln.split(":", 2) for ln in lines if ln.count(":") >= 2))


@functools.cache
def runner_scope() -> tuple[str, ...]:
    """What starts a detached process (`detach`) in a scope of its own under the user's systemd
    manager, where logind kills a login session's processes at logout: a runner started from an
    SSH or desktop session died with it, and the night's backlog too (#351, the audit of 1.4).
    So does one started from a service (`in_service`): the web app's Measure now ran wb optimize
    in wb-chat.service's cgroup, and wb setup's restart of the unit killed the run (#1407,
    2026-11-25). `--scope` execs the command, so the pid is the command's. Empty anywhere else,
    or when the manager doesn't answer."""
    if not (in_service() or kills_sessions()) or not shutil.which("systemd-run"):
        return ()
    argv = ("systemd-run", "--user", "--scope", "--quiet", "--collect")
    began = _STOPWATCH()
    try:
        r = subprocess.run([*argv, "true"], capture_output=True, timeout=10)
        ok = r.returncode == 0
        _log_child([*argv, "true"], began, r)
    except (OSError, subprocess.SubprocessError) as e:
        ok = False
        _log_child([*argv, "true"], began, e=e)
    if not ok:  # once a process (cached): what it starts detached can die at logout (#351), unsaid until now
        console.say("wb", "no systemd scope for detached processes: the user's manager did not answer the probe, "
                    "so a runner started here may end with this login session or service")
    return argv if ok else ()


def detach(argv: list[str], awake: str = "", env: dict | None = None, **kw) -> subprocess.Popen:
    """Start what outlives this command: a runner, the bench driver, wb optimize, the chat `wb
    server on` starts. Its own session, stdin from /dev/null, and its own scope where logind kills
    a session's processes at logout (runner_scope): the runners alone had one, so the others
    still died there (#531). With ``awake`` (why, for the inhibitor's list), the machine is kept
    from idle-sleeping while it runs (keep_awake). ``env``: its whole environment, else this
    one's (the chat's has no Claude Code variables, #1281)."""
    scope = runner_scope()
    try:
        proc = subprocess.Popen([*scope, *argv], stdin=subprocess.DEVNULL,
                                start_new_session=True, env=env, **kw)
    except OSError as e:  # raised on as before: the command's record says its refusal, this which child
        console.say("wb", "could not start a detached process", argv=console.argv(argv), err=console.err(e))
        raise
    if console.verbose():  # the command line through console.argv: a prompt after `--` is cut, never an environment
        console.detail("wb", "detached", argv=console.argv(argv), pid=getattr(proc, "pid", None), scope=bool(scope),
                       cwd=console.where(kw.get("cwd")) or None, awake=bool(awake))
    if awake:
        keep_awake(proc.pid, awake)
    return proc


# Waits for a pid to exit (argv[1]): a pidfd where Linux has one, a kqueue NOTE_EXIT where
# there is one (macOS), else kill -0 every 15 s. Both events fire at the exit itself: kill -0
# still finds a pid its parent hasn't reaped, and on macOS the tests' runs held their wait past
# the run (#950)
AWAIT_PID = """import os, select, sys, time
pid = int(sys.argv[1])
try:
    fd = os.pidfd_open(pid)
except (AttributeError, OSError):
    fd = None
if fd is not None:
    select.select([fd], [], [])
elif hasattr(select, "kqueue"):
    kq = select.kqueue()
    try:  # returns at the exit, or at once with an error event for a pid already gone
        kq.control([select.kevent(pid, select.KQ_FILTER_PROC, select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                                  select.KQ_NOTE_EXIT)], 1, None)
    except OSError:
        pass
else:
    while True:
        try:
            os.kill(pid, 0)
        except OSError:
            break
        time.sleep(15)
"""


def awake_how() -> str:
    """What keeps this machine awake while a run lives: "caffeinate" (macOS), "systemd-inhibit"
    (Linux booted with systemd), "windows" (WSL2 with interop and Windows' powershell.exe: Windows
    sleeps whatever Linux holds, so the request is made on its side, #777), or "" where nothing
    can."""
    kind = hardware.system()
    if kind == "macos":
        return "caffeinate" if shutil.which("caffeinate") else ""
    if kind == "wsl":
        return "windows" if context.interop_on() and hardware.powershell() else ""
    if kind == "linux" and shutil.which("systemd-inhibit") and Path("/run/systemd/system").is_dir():
        return "systemd-inhibit"
    return ""


def keep_awake(pid: int, why: str) -> bool:
    """Hold an idle-sleep inhibitor for as long as ``pid`` lives: an overnight backlog, wb
    optimize or wb bench froze with the machine when it idle-slept, runner, lease and model server
    alike, and the monotonic guards counted none of the gap (#516). macOS: `caffeinate -i -w
    <pid>`. Linux: `systemd-inhibit --what=idle:sleep --mode=block` around a wait for the pid;
    logind lets a local active session block sleep, and where it refuses (polkit: an SSH session,
    a scope outside any session) an idle lock alone. Started in this session, not a scope, for
    that reason. WSL2: Windows' powershell.exe asks SetThreadExecutionState(ES_CONTINUOUS |
    ES_SYSTEM_REQUIRED) and blocks reading its stdin, a pipe from the wait for the pid: once the
    pid is gone the pipe closes, the read returns and the request ends with the process (#777;
    idle sleep only, a closed lid or a chosen sleep still sleeps). Where nothing can (WSL2 without
    interop, no tool) or the start fails: nothing, and False."""
    how = awake_how()
    if how == "caffeinate":
        argv = ["caffeinate", "-i", "-w", str(pid)]
    elif how == "windows":
        ps = hardware.powershell()
        if not ps:
            console.say("wb", "keep-awake not started: no powershell.exe to ask Windows", **{"for": pid})
            return False
        argv = ["sh", "-c", shlex.join([sys.executable, "-c", AWAIT_PID, str(pid)]) + " | "
                + shlex.join([ps, "-NoProfile", "-NonInteractive", "-Command", WINDOWS_AWAKE])]
    elif how == "systemd-inhibit":
        def lock(what: str) -> str:
            return shlex.join(["systemd-inhibit", f"--what={what}", "--who=workbench", f"--why={why}",
                               "--mode=block", sys.executable, "-c", AWAIT_PID, str(pid)])
        argv = ["sh", "-c", f"{lock('idle:sleep')} 2>/dev/null || exec {lock('idle')}"]
    else:
        # nothing here can (wb doctor says why): the run goes on, and a machine that idle-sleeps
        # pauses it. Said per run, as its start is: until now a night's backlog began unsaid
        console.say("wb", "keep-awake not started: nothing here keeps the machine from idle-sleeping",
                    **{"for": pid})
        return False
    try:
        child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as e:
        console.say("wb", "keep-awake not started", how=how, **{"for": pid}, err=console.err(e))
        return False
    # its end is the watched pid's own: nothing waits for this child. Never its command line (the
    # inhibitor's --why names the task or the conversation, in a script)
    console.say("wb", "keep-awake started", how=how, pid=getattr(child, "pid", None), **{"for": pid})
    return True


def awake_line() -> tuple[bool, str]:
    """For wb doctor: whether runs keep the machine awake here, and how (or why not)."""
    how = awake_how()
    if how == "caffeinate":
        return True, "runs keep the Mac awake (caffeinate -i)"
    if how == "systemd-inhibit":
        probe = ["systemd-inhibit", "--what=idle:sleep", "--who=workbench",
                 "--why=wb doctor", "--mode=block", "true"]
        began = _STOPWATCH()
        try:
            r = subprocess.run(probe, capture_output=True, timeout=10)
            ok = r.returncode == 0
            _log_child(probe, began, r)
        except (OSError, subprocess.SubprocessError) as e:
            ok = False
            _log_child(probe, began, e=e)
        return ok, ("runs keep the machine from idle-sleeping (systemd-inhibit)" if ok else
                      "runs hold an idle lock only (systemd-inhibit): logind refuses a sleep lock "
                      "from this session (polkit grants one to a local active session)")
    if how == "windows":
        return True, WINDOWS_AWAKE_SAID
    if hardware.system() == "wsl":
        return False, WSL_SLEEPS
    return False, ("nothing here keeps the machine from idle-sleeping during a run (no "
                   "systemd-inhibit): a machine that sleeps pauses its tasks until it wakes")


# Windows' side of keep_awake on WSL2 (#777): ES_CONTINUOUS | ES_SYSTEM_REQUIRED, written in
# decimal since Windows PowerShell reads 0x80000001 as a negative Int32, which no uint takes;
# held by this thread until stdin closes
WINDOWS_AWAKE = ("$k = Add-Type -Name Awake -Namespace Workbench -PassThru -MemberDefinition "
                 "'[DllImport(\"kernel32.dll\")] public static extern uint SetThreadExecutionState"
                 "(uint flags);'; [void]$k::SetThreadExecutionState([uint32]2147483649); "
                 "[void][Console]::In.ReadLine()")
WINDOWS_AWAKE_SAID = ("runs keep Windows from idle-sleeping (powershell.exe, SetThreadExecutionState); "
                      "closing the lid or choosing sleep still sleeps it")
WSL_SLEEPS = ("WSL2 can't keep Windows awake: when the laptop sleeps, its tasks pause until it "
              "wakes; for a night's run set Windows' sleep to Never while plugged in (Settings, "
              "System, Power)")


def runner_alive(task: store.Task) -> bool:
    pid = task.status.get("pid")
    if not pid:
        return False
    if store.elsewhere(task.status):  # another machine's, on a shared state directory: its pid
        return _beats(task)           # isn't in this process table (#849), its lock file beats
    try:
        os.kill(pid, 0)
    except ProcessLookupError:  # gone
        return False
    except PermissionError as e:  # a recycled pid that isn't ours: read as dead, which a reap follows
        console.detail("wb", "runner read as dead: its pid is another user's process now", task=task.name,
                       pid=pid, err=console.err(e))
        return False
    # A recycled pid of ours runs something else: trusting any live pid let wb discard, after a
    # reboot, SIGKILL an unrelated process group given the dead runner's pid (the 2026-11-16
    # audit). Whole words: task "a" isn't the runner of task "ab".
    return models.runs(pid, "workbench.runner", task.name)


# Another machine's runner is dead once its lock file hasn't beaten (runner.BEAT_SECS) for this
# long: one killed with its machine kept its task live for good (#872). Generous, for clock skew
# between machines and a machine asleep, whose runner finds its task failed when it wakes.
BEAT_DEAD = 30 * 60


def _beats(task: store.Task) -> bool:
    """Whether another machine's runner still beats (BEAT_DEAD). A runner from before the beat
    (no status `beat`) is trusted, as before."""
    if not task.status.get("beat"):
        return True
    try:
        at = runner.lock_file(task.name, "runner").stat().st_mtime
    except OSError:
        return False
    return time.time() - at < BEAT_DEAD


# A live task whose runner is gone without a word (SIGKILL, out of memory, a reboot) would sit
# in its phase forever: `wb wait` blocked, feedback and resume refused it (the 2026-11-16
# audit). After REAP_GRACE seconds with no status change (feedback, resume and next set phase
# queued just before spawn_runner writes the new pid, their slow work done first) it is failed,
# with one notice.
REAP_GRACE = 15
_DISK_SAID: list = []
RUNNER_DIED = "the runner died (see runner.log)"
# A runner recorded under another boot (status `boot`, store.boot_id): a restart ended it. After
# one, every live task was failed with a wake of its own guessing why, and resumed one at a
# time (#544): one notice now names them all, and `wb resume --all` continues them.
RESTARTED = "interrupted by a restart (the machine started again under it)"


def _restarted(st: dict) -> bool:
    return bool(st.get("boot")) and store.boot_id() not in (None, st["boot"])


def reap(task: store.Task, quiet: bool = False) -> bool:
    """Fail a live task whose runner is dead; True when this call did it. quiet: no notice (a
    restart's batch, which one notice names)."""
    far = store.elsewhere(task.status)  # its pids and boot are another machine's (#872)
    agent = None if far else task.status.get("agent_pid")
    restart = _restarted(task.status) and not far
    try:
        st = task.set_status_if(  # one reaper wins: two waiters, one notice
            lambda st: st.get("phase") in LIVE and not runner_alive(task)
            and time.time() - (st.get("updated_at") or 0) >= REAP_GRACE,
            phase="failed", last=RESTARTED if restart else RUNNER_DIED, pid=None,
            agent_pid=None, asking=None,  # infra: the machine's, wb bench grades none of it (#508)
            infra="restart" if restart else "runner died")
    except OSError as e:
        if not store.disk_full(e):
            raise
        # wb status, wb wait and the mod's poll ended in a traceback until space was freed
        # (#342): said once a command, and reaped on the first call that can write
        if not _DISK_SAID:
            _DISK_SAID.append(True)
            print(f"wb: the disk is full ({store.home()}): a task whose runner died can't be "
                  "marked failed until there is room", file=sys.stderr)
            console.say("wb", "the disk is full: a task whose runner died can't be marked failed until there is room",
                        task=task.name, home=console.where(store.home()))
        return False
    if st is None:
        return False
    # Only here, once this call really failed the task: status, wait, log -f, watch and the hosts'
    # events all call reap, several processes at once, and set_status_if lets one of them win
    console.say("wb", "reaped: the runner is dead, the task failed", task=task.name,
                cause="restart" if restart else "no heartbeat" if far else "died", round=st.get("round"),
                machine=far or None, by=_log_by())
    # The agent it left, if the kernel didn't take it with the runner. Off Linux nothing else
    # does (no PDEATHSIG, no /proc for sweep), and it went on editing a task reported failed
    # (the 2026-11-19 audit): its group, once its command line shows it is still that agent
    if agent and models.runs(agent, "run", "--standalone"):
        try:
            store.killpg(agent, signal.SIGKILL)
        except (ProcessLookupError, PermissionError) as e:
            console.detail("wb", "the dead runner's agent group not killed", task=task.name, pgid=agent,
                           err=console.err(e))
        else:
            console.say("wb", "killed the agent its dead runner left running (SIGKILL to its group)",
                        task=task.name, pgid=agent)
    runner.sweep(task)
    # what its keyhole had in flight, billed all the same: the ledger's now (#1801, 2026-12-04),
    # claimed, so another machine's runner that was only asleep books none of it again on waking
    meter.book_left(task)
    if not far:  # a self-review's edits aside, as wb stop's (#1610); another machine's tree isn't here
        runner.stopped_aside(task, "its runner died")
    runner.hands_off(task)  # the agent is gone: what is written next is Claude's (#1179)
    ask_mcp.close_all(task)  # and its questions, which nothing will relay (the 0.90 review)
    task.event({"ts": store.now(), "round": st.get("round"), "kind": "error",
                "text": "the runner was " + RESTARTED if restart else "the runner died without a report"})
    if restart:
        if not quiet:
            _restart_notice(task)
        return True
    free = store.free_bytes()
    full = free is not None and free < DISK_SPARE  # a full disk is the likely why (#342)
    silent = f"no heartbeat for {BEAT_DEAD // 60} min: " if far else ""  # #872
    task.notify("failed", f"task {task.name}: the runner{' on ' + far if far else ''} died "
                f"without a report ({silent}killed, out of memory or a reboot{'; the disk has ' + store.gb(free) + ' free' if full else ''}); "
                f"see {task.dir / 'runner.log'}. wb resume {task.name} "
                # a generator's: the candidates it made are kept (#1801, 2026-12-04)
                + (runner.resume_words(task) if generator_task(task.spec) else "continues it in a fresh session"),
                round=st.get("round"), cause="died")  # #582
    return True


_owner = store.owner


def _restart_notice(task: store.Task) -> None:
    """One notice for the tasks one restart interrupted in task's session (its others reaped
    here, quietly), raised on the first started, the rest acknowledged with it: the mod woke
    Claude once per task (#544). A run's items are a batch of their own (_batch_key)."""
    key = _batch_key(task)
    batch = [t for t in store.all_tasks() if t.name == task.name or (
        _batch_key(t) == key and t.status.get("phase") in LIVE
        and _restarted(t.status) and reap(t, quiet=True))]
    ts = store.now()
    run = runs.Run(key[1]) if key[1] else None
    if run is not None:
        runs.reap(run, quiet=True)  # its driver died in the restart too: this notice says so
    # the batch by name: `wb resume --all --repo <cwd>` resumed nothing for a session in ~ (a
    # broad directory claims no task) and, in a repo two sessions share, the other's tasks too (#692)
    then = (f". wb run resume {run.name} continues its run, them first"
            if run is not None and run.exists and not runs._ended(run) else f". wb resume {' '.join(t.name for t in batch)} continues them in the order they were "
            "started (one that never ran a round starts it again)")
    row = batch[0].notify("failed", (f"task {task.name}: {RESTARTED}" if len(batch) == 1 else
                               f"{len(batch)} tasks were {RESTARTED.replace('it)', 'them)')}: "
                               + ", ".join(t.name for t in batch)) + then,
                          round=batch[0].status.get("round"), ts=ts,
                          tasks=[t.name for t in batch], cause="died")  # not the step's size (#582)
    store.ack_batch(batch, row, ts)  # had with the first's notice: neither wb wait nor the mod wakes for it
    # the batch, never the notice's text: one notice named them all, raised on the first
    console.say("wb", "a restart interrupted tasks: one notice for the batch", task=batch[0].name, n=len(batch),
                tasks=",".join(t.name for t in batch), run=key[1])


def _batch_key(t) -> tuple:
    """Which one-notice batch a stopped task joins: its owner's (store.owner), and a run's items
    (task.json `run`, #1278) apart from the user's own. One batch held both, as a run's driver
    inherits the session and the directory: led by a run item, its notice went to the run's
    notify.jsonl and the user's own tasks were acknowledged with it, Claude never told of them
    (the review of #1278, 2026-11-25)."""
    run = t.spec.get("run")
    return _owner(t), run if isinstance(run, str) and runs.RUN_RE.match(run) else None


def _whose(t) -> str:
    """Whose a task is, for a line naming it: its Claude Code session and directory."""
    sid, where = store.owner(t)
    return (f"session {sid}" if sid else "no session") + (f" in {where}" if where else "")


def _stop_for_update(tasks) -> str:
    """`wb update --stop`: every running agent stopped, each task left stuck with UPDATE_STOP and
    a notice per owner (store.owner, as a restart's batch) naming `wb resume`, so each session,
    this one or another, is woken to continue its own. `wb stop --all` parked them and
    acknowledged their news: another session's Claude waited for a wake that never came (#694).
    A run's items (#1278): its driver stopped first, so it neither takes them as null nor resumes
    them under the update, and their batch apart from the user's own (_batch_key)."""
    stopped = []
    for name in dict.fromkeys(k for t in tasks if (k := _batch_key(t)[1])):
        if runs.Run(name).open():
            runs.stop(runs.Run(name), UPDATE_STOP, items=False)
    for t in tasks:
        with store.locked(runner.lock_file(t.name, "cmd")):
            if t.status.get("phase") in store.CLOSED or (t.status.get("pid") and store.elsewhere(
                    t.status) and runner_alive(t)):
                continue  # another machine's live runner (#849): that machine's wb stops it
            if _ended_itself(t):
                continue  # finished since the listing: no update's stop to resume (#1799)
            _stop_aside(t, "wb update --stop")  # a self-review's edits aside, as wb stop's (#1610)
            # `infra`: not the step's, so a discard (the wake offers one) isn't scored as the
            # model's failed try, nor a wb feedback counted a review (#1260, 2026-11-24)
            if not t.set_status_if(_unended, phase="stuck", last=UPDATE_STOP, pid=None, infra=UPDATE):
                continue
            t.event({"ts": store.now(), "round": t.status.get("round"), "kind": "stopped",
                     "by": "user", "text": UPDATE_STOP})
            stopped.append(t)
    groups: dict = {}
    for t in stopped:
        groups.setdefault(_batch_key(t), []).append(t)
    for (_, run), batch in groups.items():
        names, ts = [t.name for t in batch], store.now()
        row = batch[0].notify("stuck", (f"task {names[0]}: {UPDATE_STOP}" if len(batch) == 1 else
                                  f"{len(batch)} tasks were {UPDATE_STOP}: " + ", ".join(names))
                        + (f". wb run resume {run} continues its run, "
                           + ("it" if len(batch) == 1 else "them") + " first"
                           if run and runs.Run(run).exists and not runs._ended(runs.Run(run))
                           else f". wb resume {' '.join(names)} continues "
                           + ("it" if len(batch) == 1 else "them") + " in a fresh session"),
                        round=batch[0].status.get("round"), ts=ts, tasks=names, cause="update")
        store.ack_batch(batch, row, ts)  # had with the first's notice, as a restart's batch (#544)
    return "stopped for the update: " + (", ".join(f"{t.name} ({_whose(t)})" for t in stopped)
                                          or "nothing was running")


def _worktree_problem(task: store.Task) -> str | None:
    """Why the task can't go on where it stands, its worktree missing. A worktree removed by hand
    turned the next round into a runner crash (the 2026-11-16 audit). Its committed steps are on
    the branch; discard --keep-branch keeps them. Or its repository is nowhere (moved, renamed:
    not even a main worktree of its git dir): wb feedback, next and resume sent a runner that
    crashed and never named wb relocate, as accept's _repo does (#776)."""
    if task.spec.get("repo") and not gitops.repo_of(task.spec).is_dir():  # damaged: the runner says (#475)
        return (f"{task.spec['repo']} moved or was deleted: wb relocate {task.name} --repo <its "
                "new path>, then try again")
    if why := _accepting(task):  # before the discard advice (#878)
        return why
    if task.worktree.is_dir():
        return None
    if not runner.checked_out(task):
        return (f"{task.name} never got its worktree (its checkout didn't finish): wb discard "
                f"{task.name}, then start the task again under a new name")
    return (f"{task.name}'s worktree is gone ({task.worktree}): its committed work is on branch "
            f"{task.spec.get('branch')}; wb discard {task.name} --keep-branch drops the task and "
            "keeps the branch")


def _accepting(task: store.Task) -> str | None:
    """Why the task can't be changed or dropped: an earlier wb accept got past its commit
    (status `closing`) and stopped before it finished (Claude's Bash limit, an Esc, a signer
    waiting on a touch). It looked like a task still in review: discard recorded committed work
    as discarded, and feedback or next added work that the retried accept's forced worktree
    removal then deleted (#878, Claude's audit of 1.90.24)."""
    close = task.status.get("closing")
    if not close or task.status.get("phase") in store.CLOSED:
        return None
    return (f"{task.name} is being accepted: an earlier wb accept committed {close.get('commit')} "
            f"and stopped partway; wb accept {task.name} finishes it")


def _need_worktree(task: store.Task) -> None:
    if why := _worktree_problem(task):
        die(why)


def _stale_notes(task: store.Task) -> list[dict]:
    """The notes the last runner never delivered (sent as its round ended, or before a stuck
    stop), marked taken: else the next runner delivered them first, and a stale --now note cut a
    feedback round short (the 2026-11-16 audit). Claude's own come back, for the caller to carry
    or report; the runner's nudges are dropped."""
    rows = runner.pending_steer(task)
    if rows:
        task.set_status(steer_taken=task.status.get("steer_taken", 0) + len(rows))
        console.detail("wb", "notes the last runner never delivered marked taken", task=task.name, n=len(rows),
                       own=sum(1 for r in rows if r.get("by") != "workbench"))  # how many: never a note's text
    return [r for r in rows if r.get("by") != "workbench"]


def _say_dropped(notes: list[dict]) -> None:
    for r in notes:
        print("not delivered, dropped (put it in the feedback if it still matters): "
              + r["text"].strip().replace("\n", " ")[:120])


def one_at_a_time(cmd):
    """Run a command that changes a task under the task's command lock, so two at once (two
    sessions woken by one review, the chat and the terminal) run one after the other, the second
    seeing what the first did: an accept racing a discard once deleted the accepted commit and
    wrote two results rows (the 2026-11-16 audit). The lock (runner.lock_file) is where no lane
    reads it: an agent holding it would wedge every command. The runner never takes it."""
    @functools.wraps(cmd)
    def run(a):
        name = getattr(a, "name", None)
        if getattr(a, "all", False) or getattr(a, "more", None) or not name \
                or not store.NAME_RE.match(name) \
                or not store.Task(name).exists:
            return cmd(a)
        began = _STOPWATCH()
        with store.locked(runner.lock_file(name, "cmd")):
            # only a wait worth a line: another command on the task ran first (two sessions woken by
            # one review). The task's own lock, held for this command's whole run in any case
            if (waited := _STOPWATCH() - began) >= 0.5:
                console.detail("wb", "waited for the task's command lock", task=name, ms=int(waited * 1000))
            return cmd(a)
    return run


def ago(ts) -> str:
    if not ts:
        return "-"
    s = int(time.time() - ts)
    return f"{s}s" if s < 90 else f"{s // 60}m" if s < 5400 else f"{s // 3600}h"


CLAUDE_CODE_ONLY = ("runs on your Claude Code subscription, which Workbench uses only for a sandbox "
                    "profile's turns (the door, a sandboxed conversation), never a coding task")


def pick_model(role: str, size: str, wanted: str | None, stack=(), name: str | None = None,
               tokens: int | None = None, side: str = "roles", instead: str = "") -> tuple[models.Model, dict, str, dict]:
    """The task's model, its state, why, and how it was routed (task.json's `via`, `role` and an
    API model's keys): routes.resolve (#1016), the one asked for (an API one needs the user's yes in
    the mod's dialog, #1014, which cmd_start takes last: cli.start_gate), else the role's side: the router's choice on the evidence for the
    GPU (the record on this kind of work first: router.score; ``name``: the task's, which decides
    whether it explores, router.explores), or the role's API model. Exit 3 with one line for a
    role that can't run, never another model. ``tokens``: round 1's first request's input, for
    the day cap's look ahead (runner.first_tokens, #1173). A role's API model that can't run at all
    here (no key, not in the catalog: Refused.gpu_ok) runs this one task on the role's GPU side
    when a GPU model can take it, said in one line, the role unchanged (#1720, the nagcheck,
    2026-12-03: the driver was told to ask the user with that free local fix at hand). ``instead``:
    the line to die with if the side asked for (the GPU, for a task wb start moved there) can't
    run it either."""
    def gate(m):  # the dialog's yes is cmd_start's, after every refusal (#1104)
        if not API_RUNS:
            die(f"{m.id} {API_NOT_YET}", 3)
    try:
        got = routes.resolve(role, size, wanted, stack, name, gate=gate, tokens=tokens, side=side)
        if claude_code.is_model(got[0]):
            # the subscription runs Claude Code itself, which runs only a sandbox profile's turns
            # (#1895): a coding task's round is OpenCode's, its lane, layer and handovers
            die(f"{got[0].id} {CLAUDE_CODE_ONLY} (wb route {role} --api <an OpenCode model> for this "
                "role's coding tasks, or a role of its own for the profile)", 3)
        return got
    except routes.Refused as e:
        if instead:
            die(instead, 3)
        if not (e.gpu_ok and not wanted and side == "roles"):
            die(str(e), e.code)
        got = pick_model(role, size, None, stack, name, tokens, "gpu", instead=str(e))
        print(gpu_side_note(role, str(e).split(". No GPU model", 1)[0], got[0]))
        _log_moved(name, role, got[0], "the GPU side", "the role's API model can't run here")
        return got


def _log_moved(name, role, m, to: str, why: str, **fields) -> None:
    """A start that runs somewhere other than the side its role says (the GPU side for a task the
    API can't take, the role's fallback, the API side while the GPU is busy): NORMAL, the model by
    its id. ``why`` is wb's own few words, never a provider's text."""
    try:
        console.say("wb", f"start moved to {to}: {why}", task=name, role=role, model=m.id, **fields)
    except Exception:
        pass


def _log_admission(name, m, api: bool, holding: str, slots_full: bool, after, state: dict, held_up: bool) -> None:
    """Whether a started task runs at once, in the operator's log: NORMAL when it waits (held by
    --after, behind the GPU's holders, for a slot of its provider, on a model that can't run
    now), VERBOSE when nothing holds it. Names, ids and counts; a provider's reason as foreign
    text."""
    try:
        if after:
            console.say("wb", "queued: held until its --after time", task=name, at=runner.clock(after))
        elif not state.get("available"):
            console.say("wb", "queued: its provider is held up, the round waits it out" if held_up
                        else "queued although its model can't run now", task=name, model=m.id,
                        why=console.foreign(state.get("why"), 120))
        elif api and slots_full:
            console.say("wb", "queued for a slot of its provider", task=name, model=m.id,
                        provider=models.api_provider(m), slots=models.API_PARALLEL)
        elif holding:
            console.say("wb", "queued behind the GPU's holders", task=name, model=m.id, holders=holding)
        else:
            console.detail("wb", "admitted: nothing holds it", task=name, model=m.id)
    except Exception:
        pass


def gpu_side_note(role: str, reason: str, m: models.Model) -> str:
    """The one line wb start says when a role's task runs on the role's GPU side because its API
    side can't take it (#1720): the reason, the model, and that the role itself is unchanged."""
    return f"note: {reason}, so this task runs on the GPU ({m.id}); the {role} role stays as set"


def _default_cap(a, role: str) -> str:
    """meter.take_default_cap's line for a start on a priced API model (--model, or the role's
    API side) with no day cap at all, else '': it stopped before its first request and the driver
    was told to ask the user for a cap (#1720, the nagcheck, 2026-12-03); the first API role takes
    the same cap in wb route (#1322)."""
    try:
        if a.model:
            m = models.resolve(a.model)
        else:
            doc = routes.read()
            mid = (doc["roles"].get(role) or {}).get("api")
            if not mid or routes.effective_via(doc, role) != "api":
                return ""
            m = models.lookup(mid)
    except (KeyError, routes.RoutesError):
        return ""
    if m is None or m.kind != "api" or meter.is_plan(m) or meter.is_free(m) or meter.price(m) is None:
        return ""
    return meter.take_default_cap()


def _role_cant_run(m: models.Model, state: dict, routed: dict) -> str | None:
    """The one line for a role's API model that can't run now (routes.cant_run), or None for
    any other model (wb start's own line, as before roles)."""
    if routed.get("via") != "api" or (routed.get("said") or "").startswith("asked for"):
        return None
    try:
        doc = routes.read()
    except routes.RoutesError as e:
        console.detail("wb", "routes.json could not be read for the role's can't-run line: read as empty",
                       role=routed.get("role"), err=console.err(e))
        doc = {}
    return routes.cant_run(routed["role"], m.id, state["why"], models.remedy(m, state), doc)


def _routed_keys(routed: dict) -> dict:
    """task.json's routing keys (#1016), fixed at start as `model` is: `via` and `role` always;
    for API `provider`, `provider_name`, `thinking`, `said` and `said_ts` (when the role has one),
    an OpenRouter role's `order` (#1021), which the keyhole routes every request by, and `busy`
    when the busy opt-in sent it there (#1023); `fallback` and `fallback_from` (the role's API model
    it stands in for) on the role's fallback, either side (#1196); `thinking_review` when the role's
    is on (#1059: runner.with_thinking gives the task its `review_model`)."""
    keys = ("via", "role", "fallback", "fallback_from") + (
        ("provider", "provider_name", "thinking", "said", "said_ts", "order", "busy", "thinking_review")
        if routed.get("via") == "api" else ())
    return {k: routed[k] for k in keys if routed.get(k) is not None}


def _busy_api(role: str, a, repo: Path, sub: str | None, tokens: int | None = None):
    """When the GPU is busy and the user opted in (routes.json `busy` api, #1023): the role's API
    model as pick_model gives one, (m, state, why, routed); "" when the opt-in doesn't apply (off,
    Agents GPU, a --model asked for, a role with no API model or a claude-code/* one: it queues as before); a
    line saying why the role's API model can't take it now, which never changes the start either.
    Only here, at a start: a running task never moves, and nothing goes from API to the GPU, but
    by the role's fallback, the user's explicit exception (_fallback_start, #1196). Never a run's
    item (--run): the run sequences its own GPU items, and its estimate and budget are the GPU
    side's, so item 2 went to the paid API model behind item 1 on a "$0" run (#1567, 2026-11-26)."""
    if a.model or getattr(a, "run", None):
        return ""
    try:
        doc = routes.read()
    except routes.RoutesError as e:
        console.detail("wb", "routes.json could not be read: no move to the API side while the GPU is busy",
                       role=role, err=console.err(e))
        return ""
    if not (mid := routes.busy_api(doc, role)):
        return ""
    if mid.startswith(claude_code.PREFIX):
        # #1916 (2026-12-08): claude-code/* runs only a sandbox profile's turns (#1895), never a
        # coding task, so treat it as "doesn't apply" and queue on the GPU as before
        return ""
    m = models.lookup(mid)
    if m is None or m.kind != "api":
        return f"the GPU is busy, and the {role} role's API model {mid} isn't in OpenCode's catalog now"
    if claude_code.is_model(m):
        return ""
    state = models.status(m)
    why = None if state["available"] else state["why"]
    if why is None and not _api_slots_free(m, getattr(a, "name", None)):
        why = f"every one of {models.api_provider(m)}'s {models.API_PARALLEL} slots is taken"
    if why is None and a.local_only:  # wb start --local-only (#1021)
        why = "this task is kept local (--local-only)"
    # commands.json's (#1021), on anything the lane reads (#1267, #1268, #1269)
    if why is None and (kept := privacy.local_only_reach(repo, sub, getattr(a, "base", None),
                                                         lane_places(repo, sub, a))):
        why = (f"{privacy.home_path(kept[0])}, which the task's lane reads ({kept[1]}), is kept local"
               if kept[1] else f"{repo.name} is kept local ({kept[0]})")
    if why is None:  # commands.json's standing copy that holds a credential, as an API start's
        why = _standing_gap(context.repo_conf(repo, sub), repo, sub, advice=False) or None
    if why is None:  # no price, or today at the day cap (#1019), without an API start's advice:
        # the role is on the GPU and this start only waits for it (wave 2's merge)
        why = meter.refusal(m, role, advice=False,  # round 1's input too (#1173)
                            tokens=meter.FIRST_TOKENS if tokens is None else tokens)
    if why:
        return f"the GPU is busy, and the {role} role's API model {mid} can't take it: {why}"
    routed = routes.busy_routed(doc, role, m)
    return m, state, f"{routes.routed_line(m.id, routed)} · {routes.BUSY_LINE}", routed


def _fallback_start(role: str, size: str, a, repo: Path, sub: str | None, stack, m: models.Model,
                    routed: dict, tokens: int | None = None, held: bool = False):
    """The role's fallback (#1196) for a start whose role's API model ``m`` its provider holds now
    (api-health.json: out of credit, rate-limited or unreachable), the user's own choice in wb
    route: (m, state, why, routed) as pick_model gives one; "" when it doesn't apply (no fallback,
    a --model asked for, the provider not marked, a busy start); else the line saying why the
    fallback can't take it either, which leaves the start as it was (exit 3, or a held start that
    waits). The user's explicit exception to "an API role never runs on the GPU" (#1016) and to
    one model a role; at a start, and once in the runner (runner._fallback_move), nowhere else.
    An API fallback meets _busy_api's checks but one: --local-only and commands.json's local_only
    and standing copy/siblings, the day cap. Its provider's slots all taken, a start ``m`` can't
    take (out of credit) is still the fallback's: cmd_start queues it for a slot, as any API start
    (#1322). Refused here, the 4th --queue start of a backlog exited 3, "wb never switches
    models" (the review of #1196, 2026-11-24), where waiting for a slot is what a queue means. A
    ``held`` one (rate-limited or unreachable) runs on ``m`` and waits it out in the round, as with
    no fallback: a full fallback can't take it, so it stays there (the second review, 2026-11-24);
    so does a GPU fallback the GPU's holders would make it wait for (the third review). Out of
    credit, a busy GPU is still the fallback's: cmd_start queues it behind the holders, the line
    said."""
    if a.model or routed.get("via") != "api" or routed.get("busy") \
            or (routed.get("said") or "").startswith("asked for") or models.api_health(m.provider) is None:
        return ""
    try:
        doc = routes.read()
    except routes.RoutesError as e:
        console.detail("wb", "routes.json could not be read: no move to the role's fallback", role=role,
                       err=console.err(e))
        return ""
    local = ("this task is kept local (--local-only)" if a.local_only else
             f"{repo.name} is kept local ({kept})" if (kept := privacy.local_only(repo, sub)) else "")
    got = routes.fallback_pick(doc, role, size, stack, getattr(a, "name", None), m, tokens, local,
                               side=routes.run_side() if getattr(a, "run", None) else "roles")
    if not isinstance(got, tuple):
        return got
    fb = got[0]
    # a run's item never moves to a paid fallback past the run's budget: its role's plan or free
    # model priced every start at $0 and each ran on the fallback, a $0.60 run spending $2.00
    # (#1798, 2026-12-04). Refused, exit 3 with the budget's line: the driver pauses the run there
    if fb.kind == "api" and (over := runs.budget_hold(getattr(a, "run", None), fb, pause=False)):
        return f"the {role} role's fallback {fb.id} can't take it: {over}"
    if fb.kind != "api":
        # a held start the GPU would make wait stays on ``m`` too, as a full API fallback's: the
        # move made a start that runs with no fallback exit 4 on the GPU's holders (the third
        # review of #1196, 2026-11-24)
        if held and (gpu := _gpu_wait(fb, getattr(a, "name", None)))[1]:
            return f"the {role} role's fallback {fb.id} can't take it: " + models.busy(
                gpu[0], f"{fb.id} would wait behind {'it' if len(gpu[0]) == 1 else 'them'}")
        return got
    if held and not _api_slots_free(fb, getattr(a, "name", None)):
        return (f"the {role} role's fallback {fb.id} can't take it: every one of "
                f"{models.api_provider(fb)}'s {models.API_PARALLEL} slots is taken")
    if gap := _standing_gap(context.repo_conf(repo, sub), repo, sub):
        return f"the {role} role's fallback {fb.id} can't take it: {gap}"
    return got


def _gpu_holders(me: str | None = None, of: models.Model | None = None) -> dict:
    # An API task is never one (#1015), twice over: discover() is GPU-only, so `m` below is None
    # for one, and models.pool() of an API model is None, never ``of``'s pool. Neither direction
    # refuses: an API task never waits for the GPU, nor does a GPU task for an API one.
    """Who holds or waits for the GPU (``of``'s: a remote model's server, else this machine's),
    but ``me``: its gpu.json's live entries, plus each task whose runner is alive but hasn't
    reached the lease yet (one just started), as an entry of its own. A runner that has (status
    `leased`, its pid) and isn't in gpu.json stepped aside for its tests or a server's wait:
    counted, wb start refused (exit 4) a task the lease would have let in (#805). Another
    machine's task (a network home's) isn't, with this machine's own lease: it is on that
    machine's GPU, and its checkout or base check here refused an idle GPU (#895)."""
    pool = models.pool(of)
    held = {p: h for p, h in models.holders(pool=pool).items() if h.get("task") != me}
    named = {h.get("task") for h in held.values()}
    found = models.discover()
    own = not models.lease_shared()
    for t in store.all_tasks():
        m = found.get(t.spec.get("model") or "")
        if t.name not in named and t.name != me and m and models.pool(m) == pool \
                and not (own and store.elsewhere(t.status)) \
                and t.status.get("phase") in store.ACTIVE and runner_alive(t) \
                and t.status.get("leased") != t.status.get("pid") \
                and runner.held_until(t) is None:  # held by --after: nothing until then (#1204)
            held[f"task {t.name}"] = {"model": m.id, "task": t.name}
    return held


def _gpu_wait(m: models.Model, me: str | None = None) -> tuple[dict, bool]:
    """The GPU's other holders, and whether ``m`` would have to wait for them (queued) rather
    than run beside them. A remote model waits for the other tasks on its server (#116). A live
    OpenCode driver's model resident on this GPU is one too (models.driver_holders, #1317): the
    note names it and its GB, and the lease waits for it as for a task."""
    held = {**_gpu_holders(me, m), **models.driver_holders(m)}
    return held, bool(held) and not models.admits(m, held)


def _driver_way_out(held: dict) -> str:
    """What a wait on a live driver's model needs said (#1317, the review of 2026-11-25): it ends
    only when Ollama lets the model go (its keep-alive) or the session has been idle
    store.DRIVER_HOLD, and the driver's own session, polling its task, keeps both fresh. ""
    when no driver holds the GPU. A server engine's model never unloads and shares the GPU with
    nothing, so there no smaller model helps: only the driver's own one (#1476, 2026-11-26)."""
    drv = sorted(h["model"] for h in held.values() if h.get("driver"))
    if not drv:
        return ""
    sid = store.opencode_session()
    own = sorted(set(drv) & store.driver_models(sid)) if sid else []
    who = f"this session's own {', '.join(own)}" if own else "the driver's model"
    found = models.discover()
    server = [d for d in drv if (m := found.get(d)) and m.engine != "ollama"]
    waits = f"{store.DRIVER_HOLD // 60} min{', so it waits on this session' if own else ''}"
    if server:
        return (f"; {who} stays loaded on its server (it never unloads) until its session is idle "
                f"{waits}: the driver's own model ({', '.join(server)}), an API role or an API driver "
                "runs it sooner")
    return (f"; {who} leaves only once Ollama unloads it or its session is idle {waits}: "
            "a smaller model for either side, an API role or an API driver runs it sooner")


def _preempt_bench(m: models.Model, me: str | None = None) -> str:
    """Real work first: the bench's replays that keep `m` off the GPU are stopped (the driver
    records them preempted and replays them once no real task runs). An overnight run must
    never make the morning's task queue."""
    held, waits = _gpu_wait(m, me)
    # never another machine's: _stop_runner refuses it, and wb start, feedback, next and resume
    # died with "runs on <host>" before their --queue check (#895)
    names = sorted({h["task"] for h in held.values() if h.get("task") and not h.get("driver")
                    and store.Task(h["task"]).spec.get("bench")
                    and not store.elsewhere(store.Task(h["task"]).status)}) if waits else []
    for name in names:
        t = store.Task(name)
        with store.locked(runner.lock_file(name, "cmd")):
            if t.status.get("phase") in store.CLOSED:
                continue
            # said before the stop too: a replay's grade runs in the bench's driver, with no
            # runner, and reads it once the sweep ends its command, to let the GPU go rather
            # than run its next one (the review of #1098, 2026-11-23)
            t.set_status(last=bench.PREEMPTED)
            _stop_runner(t)
            t.set_status(phase="stuck", last=bench.PREEMPTED, pid=None)
    if names:  # and the grade's hold, the driver's (who lives on), gone before the caller reads
        # the GPU's holders: the real task was refused (exit 4) the room it had just made
        console.say("wb", "preempted the bench's replays to make room", task=me, model=m.id, n=len(names),
                    replays=",".join(names))
        began = _STOPWATCH()
        deadline, pool = time.time() + BENCH_EXIT, models.pool(m)
        while time.time() < deadline and any(h.get("task") in names
                                             for h in models.holders(pool=pool).values()):
            time.sleep(0.1)
        console.detail("wb", "waited for the preempted replays to let the GPU go", task=me,
                       ms=int((_STOPWATCH() - began) * 1000))
    out = [f"the bench's replay ({', '.join(names)})"] if names else []
    if waits and any(h.get("task") == optimize.HOLDER for h in held.values()) and (pid := optimize.stop()):
        out.append("wb optimize (what it measured is kept)")  # real work first, here too
        console.say("wb", "stopped wb optimize to make room", task=me, model=m.id, pid=pid)
        # and gone before the caller reads the GPU's holders: a stop is a SIGTERM, and wb try
        # right after wb setup's run was refused by the entry it hadn't yet let go (#161)
        wait_exit(pid, OPTIMIZE_EXIT)
    return f"note: stopped {' and '.join(out)} to make room" if out else ""


OPTIMIZE_EXIT = 30  # seconds a stopped wb optimize gets to let go of the GPU (it stops between requests)
BENCH_EXIT = 30  # seconds a preempted replay's grade gets to let go of the GPU (#1098)


def _fixed_line(task: store.Task, m: models.Model) -> str:
    """A line when the agent's fixed prompt takes FIXED_SHARE of the model's window or more."""
    window = (m.config.get("limit") or {}).get("context")
    try:
        tokens, parts = context.fixed_prompt(task)
    except (OSError, gitops.GitError) as e:
        console.detail("wb", "the fixed prompt's size could not be read: no note of it", task=task.name,
                       err=_log_why(e))
        return ""
    if not window or tokens < context.FIXED_SHARE * window:
        return ""
    big = ", ".join(f"{name} {n / 1000:.1f}K" for name, n in parts[:3])
    return (f"the agent reads about {tokens / 1000:.0f}K tokens before its first step, "
            f"{100 * tokens // window}% of {m.id}'s {window // 1024}K window ({big}): it will hand "
            "over to fresh sessions early and often; trim the largest, or --model one with a bigger window")


def _api_pending(m: models.Model, me: str | None = None) -> list[str]:
    """The open tasks on ``m``'s provider, but ``me``, whose runner is alive and hasn't reached
    its slot yet (the checkout, the setup, the base check: minutes) or waits for one, as
    _gpu_holders counts the GPU's (#805). Five starts in a row all passed, none holding a slot
    yet, and the fourth and fifth waited as queued with no word to Claude (#1116, 2026-11-23)."""
    p = models.api_provider(m)
    held = set(models.api_holders(p))
    return sorted(t.name for t in store.all_tasks()
                  if t.name != me and t.name not in held and t.spec.get("via") == "api"
                  and (t.spec.get("provider") or (t.spec.get("model") or "").split("/", 1)[0]) == p
                  and t.status.get("phase") in store.ACTIVE and runner_alive(t)
                  and t.status.get("leased") != t.status.get("pid")
                  and runner.held_until(t) is None)  # held by --after (#1204)


def _api_slots_free(m: models.Model, me: str | None = None) -> int:
    """How many of ``m``'s provider's slots a start may still take: those no runner holds, less
    the tasks on their way to one (_api_pending)."""
    return max(0, models.api_slots_free(models.api_provider(m)) - len(_api_pending(m, me)))


def _slot_note(m: models.Model, me: str | None = None) -> str:
    """An API task started past its provider's limit: it waits as queued for a slot, and the note
    names who holds them (wb start queues it by default, #1322)."""
    p = models.api_provider(m)
    held = models.api_holders(p) + _api_pending(m, me)
    return (f"{models.API_PARALLEL} tasks run on {p}'s API"
            + (f" ({', '.join(held)})" if held else "")
            + f"; {me or 'this task'} waits as queued for a slot")


def _gpu_note(task: store.Task) -> str:
    """For wb feedback/next/resume, which queue the task anyway: who it will wait for. An API
    task's: its provider's slots (#1015)."""
    m = models.lookup(task.spec.get("model") or "", cached=True)
    if m and m.kind == "api":
        if _api_slots_free(m, task.name):
            return ""
        console.say("wb", "queued for a slot of its provider", task=task.name, model=m.id,
                    slots=models.API_PARALLEL)
        return f"note: {_slot_note(m, task.name)}"
    if m and not task.spec.get("bench"):
        _say(_preempt_bench(m, task.name))
    held, waits = _gpu_wait(m, task.name) if m else ({}, False)
    if waits:  # feedback's, next's and resume's admission, as wb start's (_log_admission)
        console.say("wb", "queued behind the GPU's holders", task=task.name, model=m.id,
                    holders=", ".join(sorted({str(h.get("task")) for h in held.values()})))
    return (f"note: the GPU is busy with {', '.join(sorted({_holder(h['task']) for h in held.values()}))}; "
            f"{task.name} waits as queued until it's free{_driver_way_out(held)}") if waits else ""


# --- commands -----------------------------------------------------------------------------------

def _has_file(repo: Path, ref: str, path: str) -> bool:
    return _run_logged(["git", "-C", str(repo), "cat-file", "-e", f"{ref}:{path}"],
                       capture_output=True).returncode == 0


def _ignored(repo: Path, path: str) -> bool:
    """Whether git ignores ``path`` in ``repo`` (a tracked file never is)."""
    return _run_logged(["git", "-C", str(repo), "check-ignore", "-q", path],
                       capture_output=True).returncode == 0


# Where a project's committed instructions may live, as Claude Code reads them (context.ROOT_FILES
# loads both): a repo with only .claude/CLAUDE.md was refused as having none (the 2026-11-16
# audit). CLAUDE.local.md is the user's own, rarely committed, so it doesn't count.
PROJECT_MEMORY = ("CLAUDE.md", ".claude/CLAUDE.md")


def _local_claude_md(repo: Path, names: tuple[str, ...] = PROJECT_MEMORY) -> str | None:
    """The first of ``names`` kept out of git on purpose, or None: the agents get the checkout's
    copy (context.instruction_files), so it is never to be committed (the 2026-11-16 audit).
    Only the root CLAUDE.md was looked at, so a repo that gitignores .claude/ and keeps its
    instructions in .claude/CLAUDE.md had every wb start refused as having none (#1298,
    2026-11-24). wb init asks for the root's alone: that is the file AGENTS.md links to."""
    return next((p for p in names if (repo / p).is_file() and _ignored(repo, p)), None)


def _claude_md_at(repo: Path, ref: str, under: str = "") -> str | None:
    """The first of PROJECT_MEMORY committed at ``ref`` (in directory ``under``), or None."""
    return next((p for p in PROJECT_MEMORY if _has_file(repo, ref, f"{under}/{p}".lstrip("/"))), None)


def _agents_md_at(repo: Path, ref: str, under: str = "") -> bool:
    """Whether an AGENTS.md (a file, not a link) is committed at ``ref`` in directory ``under``:
    the OpenCode and Codex convention, which the layer hands the agent (context.agents_files).
    A repo with only that was refused as one whose agent "would start blind", and a package with
    only its own ran at the root (#1394, 2026-11-25). A link counts only through what it names."""
    out = _run_logged(["git", "-C", str(repo), "ls-tree", ref, "--", f"{under}/AGENTS.md".lstrip("/")],
                      capture_output=True, text=True).stdout
    return out.startswith(("100644 ", "100755 "))


def _package(repo: Path, given: Path, base: str) -> str | None:
    """The nearest directory from ``given`` up to (not including) the repo's top with a CLAUDE.md
    of its own at ``base``: a monorepo's package, where the agent, the setup and the tests then
    run (task.json `subdir`). From packages/app, wb start refused the repo for a CLAUDE.md at its
    root, and the agent worked from the root (#375, the audit of 1.6); from packages/app/src it
    still did, since only ``given`` itself was looked at (#606, the audit of v1.90). Claude Code
    loads the nearest CLAUDE.md above it too. A plain subdirectory still means the whole repo."""
    try:
        parts = given.relative_to(repo).parts
    except ValueError:
        return None
    for n in range(len(parts), 0, -1):
        # not a `.claude` directory: its CLAUDE.md is its parent's .claude/CLAUDE.md, and from
        # .claude/skills/x the walk took the repo's own for a package at .claude (review of #606)
        if parts[n - 1] != ".claude" and (_claude_md_at(repo, base, sub := "/".join(parts[:n]))
                                          or _local_package_md(repo, sub)
                                          or _agents_md_at(repo, base, sub)):  # #1394
            return sub
    return None


def _local_package_md(repo: Path, sub: str) -> bool:
    """A package's CLAUDE.md (or .claude/CLAUDE.md) kept out of git, as _local_claude_md at the
    root: only committed ones made a package, so the agent, the setup and the tests ran at the
    root and the package's instructions never reached the agent (#785)."""
    return any((repo / sub / p).is_file() and _ignored(repo, f"{sub}/{p}") for p in PROJECT_MEMORY)


def _need_claude_md(repo: Path, base: str, a, sub: str | None = None) -> None:
    if sub and not _claude_md_at(repo, base, sub):
        if _local_package_md(repo, sub):  # a package's own, kept local (#785)
            print(f"note: {sub}'s CLAUDE.md is gitignored: the agent gets your checkout's copy")
        else:  # its AGENTS.md alone (#1394)
            print(f"note: {sub} has AGENTS.md and no CLAUDE.md: the agent gets it")
    if a.no_claude_md or sub:  # a package's own CLAUDE.md counts
        return
    if not _claude_md_at(repo, base) and (md := _local_claude_md(repo)):
        print(f"note: {md} is gitignored: the agent gets your checkout's copy")
    elif not _claude_md_at(repo, base) and _agents_md_at(repo, base):  # #1394
        print(f"note: AGENTS.md and no CLAUDE.md: the agent gets it; for Claude Code, wb init "
              f"{shlex.quote(str(repo))} moves it to CLAUDE.md and links it back")
    elif not _claude_md_at(repo, base):
        # either file passes (#1394), so the refusal names both: an OpenCode driver wrote a
        # CLAUDE.md for its project because only that name was said (the live trial, 2026-12-03)
        die(f"{repo} has no AGENTS.md or CLAUDE.md (or .claude/CLAUDE.md) at {base}: the agent would "
            "start blind. Write one (what the project is, how to build and test it, its conventions), "
            f"commit it, and run wb init {shlex.quote(str(repo))} to link the other (a monorepo "
            "package with its own: --repo <the package's directory>); --no-claude-md skips this check")


NO_IDENTITY = ("git has no user.name/user.email here: the user's identity signs the commits "
               "(git config --global user.name/user.email)")


def _identity(repo: Path) -> bool:
    """Whether git can sign a commit in ``repo`` as someone: what `git commit` itself resolves
    (repo config, includeIf, GIT_AUTHOR_*/EMAIL), strictly. Without one a task ran for its whole
    length and only wb accept found out (the 2026-11-16 audit)."""
    return all(gitops.git(repo, "var", v, check=False).strip()
               for v in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"))


def _signed(spec: dict, a) -> bool:
    """Whether accept's or next's commit is signed as the user's git says: not after --no-sign,
    given at start (task.json `sign`) or now (#374)."""
    return spec.get("sign", True) and not getattr(a, "no_sign", False)


def _lane_fits(repo: Path, test: str | None, *, off: bool = False) -> None:
    """Refuse a task the agent's lane can't hold (the 2026-11-16 audit): a repo that is the home
    directory (the lane would read all of it) or lies where credentials live (it couldn't read
    the repo at all), and an acceptance command that is a snap (no-new-privileges, which the
    lane sets, stops snap-confine, so every test round would fail). `off`: `--allow-path '*'`
    turned the lane off for this task (the 0.90 review: it was refused all the same)."""
    if off or not context.lane_on():
        return
    real = os.path.realpath(repo)
    if real in ("/", os.path.realpath(Path.home())):
        die(f"{repo} is your home directory: the agent's lane would read all of it. Delegate "
            "from the project's own repository")
    # the user's hidden list first, in its own words (2026-12-06): no agent reads the place,
    # and only the user takes it off the list
    if entry := context.hidden_over(real):
        die(f"{repo} is on your hidden list ({entry}: commands.json \"hidden\"), which no "
            "agent's lane reads: delegate from a repository outside it, or the user takes it "
            "off the list (wb hide --remove, in a terminal of their own)")
    # Emacs's own directory is hidden whole (context.EMACS_DIRS, 2026-12-06), but a repository
    # there starts: the user's Emacs configuration is one, and its task works on the worktree
    # and reads the git directory and the package trees, never the rest of the checkout (its
    # backups, history and tokens: context.checkout_hidden)
    emacs = context.emacs_dirs()
    if any(real == h or real.startswith(h + os.sep) for h in context.secret_paths() - emacs):
        die(f"{repo} lies where credentials live (context.SECRETS), which the agent can't read: "
            "delegate from a repository outside it")
    _snap_test(test, "start with --allow-path '*'")


def _snap_test(test: str | None, lift: str, *, off: bool = False, kept: str | None = None) -> None:
    """Refuse an acceptance command that is a snap while the lane is on: no-new-privileges, which
    the lane sets, stops snap-confine, so every test round and every auto-fix round would fail
    and tell the agent the bug is its change. wb start's and wb next's --test both (#1271,
    2026-11-24: wb next took one wb start refused). `lift`: how this command turns the lane off
    for the task; `kept`: a local_only mark that keeps an API task's lane on, so no lift is
    offered (wb allow --path '*' and a standing "*" are refused or stop it: the bar7 merge's
    review, 2026-11-24, #1268 with #1271)."""
    if off or not context.lane_on():
        return
    try:
        first = shlex.split(test)[:1] if test else []
    except ValueError:
        first = []
    if first and sys.platform.startswith("linux") and context.snaps(first):
        lead = (f"{first[0]} is a snap, which can't run in the agent's lane (no-new-privileges stops "
                "snap-confine): install it another way")
        if kept:
            die(f"{lead}; the lane stays on for this API task while {privacy.home_path(kept)} is "
                "local-only (commands.json \"repos\")")
        die(f"{lead}, or {lift} (the lane off for this task), or "
            'commands.json "paths": ["*"] for every task')


# Ignored directories a worktree lacks that are only caches, not worth a note at wb start
CACHE_DIRS = ("__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".nox",
              ".cache", ".idea", ".vscode")


def _worktree_setup(repo: Path, a, sub: str | None = None, via: str = "gpu") -> dict:
    """The task's `setup`, `copy` and `siblings`: commands.json's `repos` entry for the repo,
    with --setup in its place and --copy/--sibling added, each checked (#201, the 2026-11-19
    audit). A copied path must be ignored in the checkout (else it shows in the review diff) and
    no secret (SECRET_FILES): the user's settings stay theirs. A sibling is a directory beside
    the repo the lane may read."""
    conf = context.repo_conf(repo, sub)  # the package's entry, not the repo's first (#778)
    if via == "api":  # no standing copy that holds a credential (#1021, #1322)
        _standing_refusal(conf, repo, sub)
    setup = a.setup if a.setup is not None else conf.get("setup") or ""
    copy, sibs = [], []
    home = context.repo_conf_dir(repo, sub)
    # a standing setup runs from its key's directory, as its copy paths are read (#1346): a root
    # entry's ./scripts/bootstrap.sh ran in the package and failed every package task before
    # round 1 (#1376, 2026-11-25); a --setup still runs at the spot. "." is the top.
    setup_dir = (home or ".") if a.setup is None and setup and home != (sub or "").strip("/") else ""
    for raw, given in [*((x, False) for x in conf.get("copy", [])), *((x, True) for x in a.copy or [])]:
        # a --copy from a package is read from it (#1158), a commands.json entry from its key's
        # directory (#1346); a standing entry's refusal names the entry, not a flag never given
        p = _copy_path(repo, raw, sub if given else home).rstrip("/")
        what = f"--copy {raw}" if given else f'commands.json "repos" copy {raw}'
        if os.path.isabs(p) or p == ".." or p.startswith("../") or p in (".", ""):
            die(f"{what}: a path inside the repo, ignored there (e.g. node_modules)")
        parts = p.split("/")
        if any(x not in NOT_SECRET and any(fnmatch.fnmatch(x, pat) for pat in SECRET_FILES)
               for x in parts):
            die(f"{what}: looks like a secret or a user's setting "
                f"({', '.join(SECRET_FILES[:4])}…), which stays out of the agent's worktree")
        if not os.path.lexists(repo / p):
            if given:
                die(f"{what}: no {p} in {repo}")
            # a standing entry matches a linked worktree by git dir (#498), which has none of the
            # main checkout's installs: its refusal blocked every start there, and no flag got
            # past it (#1377, 2026-11-25); the task goes without it, the note says how to set it up
            print(f"note: {what}: no {p} in {repo}, so the task goes without it; --setup "
                  "'<install command>' sets it up")
            continue
        # a virtualenv can't move: its activate and its scripts' shebangs name the checkout, so a
        # copied .venv ran the developer's environment, and its writes left the lane (#260, the
        # audit of 1.2)
        if venv := runner.venv_in(repo / p):
            die(f"{what}: {venv.relative_to(repo)} is a Python virtualenv, which still runs "
                f"from {repo} once copied; recreate it with --setup instead, e.g. --setup "
                f"'python3 -m venv {venv.relative_to(repo)} && {venv.relative_to(repo)}/bin/pip "
                "install -r requirements.txt' or, with a committed uv.lock, --setup 'uv sync --locked'")
        if not gitops.ignored(repo, p):
            die(f"{what}: not ignored in {repo}, so a copy would show in the review diff; "
                "a tracked file is in the worktree already")
        # ignored in the checkout isn't untracked where the task starts: a tag given as --base
        # tracked generated/config, the developer's local copy went over it, and it reached the
        # accepted commit; nor is an ignored directory empty of tracked files (#244, the audit of 1.2)
        base = gitops.base_commit(repo, a.base) or "HEAD"
        held = [x for x in gitops.git(repo, "ls-tree", "-r", "--name-only", "-z", base, "--", p).split("\0")
                + gitops.git(repo, "ls-files", "-z", "--", p).split("\0") if x]
        if held:
            die(f"{what}: {held[0]} under it is tracked (at {a.base} or in the checkout's "
                "index), and the copy would replace it in the task's worktree and its commit; "
                "copy only the ignored files inside")
        if p not in copy:
            copy.append(p)
    guard = context.repo_dirs(SimpleNamespace(spec={"repo": str(repo)}))
    for name in [*conf.get("siblings", []), *(a.sibling or [])]:
        ups, rest = context.sibling_parts(name.strip().rstrip("/"))
        parts = rest.split("/")
        if not rest or any(c in ("", ".", "..") for c in parts) or ups > len(repo.parents):
            die(f"--sibling {name}: a directory beside the repo (<name> or ../<name>) or further up "
                "(../../<path>), by the path the project's own files use")
        name = rest if ups == 1 else "../" * ups + rest  # kept as `lib` when one up, as before
        real = context.sibling_real(repo, name)
        if not os.path.isdir(real):
            die(f"--sibling {name}: no directory {repo.parents[ups - 1] / rest}")
        if why := context.lane_refusal(real):
            die(f"--sibling {why}")
        if any(g == real or g.startswith(real.rstrip(os.sep) + os.sep) for g in guard):
            die(f"--sibling {name}: it holds the repo itself")
        if name not in sibs:
            sibs.append(name)
    # each link is made where the worktree reaches it, under the task's directory: one inside
    # another would be made through the first link, in the real directory (#261)
    wt = context.tree(Path("/t"), repo, sibs, "worktree")
    for n in sibs:
        at = context.sibling_link(wt, n)
        if wt.parent == Path("/t") and at.relative_to("/t").parts[0] in context.TASK_FILES:
            die(f"--sibling {n}: the name of one of the task's own files; link it by hand")
        for other in [*(m for m in sibs if m != n), None]:
            there = context.sibling_link(wt, other) if other else wt
            if at == there or there.is_relative_to(at) or at.is_relative_to(there):
                die(f"--sibling {n}: " + (f"it overlaps --sibling {other}: name one of them"
                                          if other else "its link would be the task's worktree"))
    limit = a.setup_timeout if getattr(a, "setup_timeout", None) is not None \
        else conf.get("setup_timeout")
    if limit is not None and limit <= 0:
        die("--setup-timeout is seconds: a positive whole number")
    return {k: v for k, v in (("setup", setup), ("setup_dir", setup_dir), ("copy", copy),
                              ("siblings", sibs), ("setup_timeout", limit if setup else None)) if v}


def _copy_path(repo: Path, raw: str, sub: str | None) -> str:
    """A --copy path as the repo-relative path it names; a commands.json `copy` entry's too, with
    ``sub`` its key's directory (context.repo_conf_dir, #1346). From a package (`sub`), read from
    the package, where wb start's note names the ignored directories from and the setup runs: from
    packages/app, `--copy node_modules` copied the root's node_modules/, the package's stayed
    missing and every round ran against a worktree that couldn't pass, and the note's
    `../../node_modules` was refused (#1158, 2026-11-24). A path only the root has is still the
    root's (`packages/app/node_modules`, as given before); `.` and a path outside stay refused."""
    p = os.path.normpath(raw.strip())
    if not sub or os.path.isabs(p) or p == ".":
        return p
    there = os.path.normpath(f"{sub.strip('/')}/{p}")
    if os.path.lexists(repo / there) or p == ".." or p.startswith("../") \
            or not os.path.lexists(repo / p):
        return there
    return p


def _standing_refusal(conf: dict, repo: Path, sub: str | None) -> None:
    """An API task takes commands.json's standing `copy` and `siblings` as configured (the setup
    line says so), but a copied file that holds a credential: exit 3 (#1021, #1322)."""
    if why := _standing_gap(conf, repo, sub):
        die(why, 3)


def _standing_gap(conf: dict, repo: Path, sub: str | None, advice: bool = True) -> str:
    """_standing_refusal's line, or '': also the busy opt-in's (#1023), which moves a GPU start to
    an API model after _worktree_setup checked it as a GPU one (wave 2's merge), and the mod's
    dry run's (_route_start), so the dialog never asks for a start wb start then refuses (#1227).
    An entry is the path from its key's directory, as _worktree_setup copies it
    (context.repo_conf_dir, _copy_path, #1346): from the root, a package key's node_modules was
    the root's. A file is read if it is text under the cap, as a directory's config files outside
    its package trees are, for a strong signal only (privacy.copy_holds_credential; a file's by
    the token-file matcher refused an llm.json's max_tokens, #1381): only files were,
    by holds_credential, which refused a binary test.db and let config/local/ go unread (#1322's
    review), and its matcher refused a models/ copy for tokenizer_config.json's bos_token. Naming
    the entry once let it through, which every start then repeated (#1322)."""
    home = context.repo_conf_dir(repo, sub)
    for raw in conf.get("copy", []):
        entry = _copy_path(repo, raw, home).rstrip("/")
        if privacy.copy_holds_credential(repo / entry):
            return privacy.standing_refusal(entry, advice)
    return ""


def _role(a) -> str:
    """The role a start runs on: --role (#1016), else the size's (routes.role_and_size)."""
    return routes.role_and_size(getattr(a, "role", None), a.size)[0]


def _local_only_check(a, repo: Path, role: str, sub: str | None, side: str = "roles") -> str:
    """An API model for a local-only spot before any model is picked (#1021): a --model, or a
    deep workflow's item held to API, refused, exit 3 with the choices (local_only_refusal); a
    role's start gets the line back, and wb start runs the task on the role's GPU side, said in one
    line (#1720, the nagcheck, 2026-12-03: refused with a free GPU move the user had to approve),
    dying with the line only if no GPU model can take it. '' when nothing is kept local."""
    why = local_only_refusal(repo, sub, role, a.model, a.local_only, lane_places(repo, sub, a), a.base, side=side)
    if why and (a.model or side == "api" or not routes.gpu_side_ok()):  # Agents API: never the GPU
        die(why, 3)
    return why


def lane_places(repo: Path, sub: str | None, a) -> list[tuple[str, str]]:
    """What a start's lane reads beyond its checkout, as (path, how) for
    privacy.local_only_reach: commands.json's siblings for the spot and the --sibling ones, the
    --allow-path ones, commands.json's standing `paths` (those context.lane_paths keeps). Only
    the repo was asked, so a local-only repo went to the provider as a sibling or a path
    (#1268, #1269, the bar loop, 2026-11-24). wb start, its busy opt-in and the mod's dry run."""
    out = []
    for name, how in [*((n, 'commands.json "repos" siblings')
                        for n in context.repo_conf(repo, sub).get("siblings", [])),
                      *((n, f"--sibling {n}") for n in getattr(a, "sibling", None) or [])]:
        ups, rest = context.sibling_parts(name.strip().rstrip("/"))
        if rest and ups <= len(repo.parents):  # else _worktree_setup refuses it
            out.append((context.sibling_real(repo, name.strip().rstrip("/")), how))
    out += [(p, f"--allow-path {p}") for p in getattr(a, "allow_path", None) or []]
    out += [(p, 'commands.json "paths"' + (' "*"' if p == "*" else ""))
            for p in context.commands_conf().get("paths", [])
            if p == "*" or not context.lane_refusal(p)]
    return out


def local_only_refusal(repo: Path, sub: str | None, role: str, model: str | None,
                       this_task: bool = False, places=(), base: str | None = None, side: str = "roles") -> str:
    """Why an API model may not take this spot (commands.json `repos.<path>.local_only`, or
    --local-only: ``this_task``), or '': ``model`` (--model) when it is an API id, else the
    role's side as it runs (routes.effective_via: the Agents switch over the role's own `via`).
    The line wb start dies with; #1014's `wb route --dry-run --model` gives it
    the start's repo and prints it in place of a dialog line, so the user is never asked to
    approve a start that would be refused (#1021's review). ``places``: what the lane reads
    beyond the checkout (lane_places), ``base``: whose submodules (privacy.local_only_reach)."""
    key, how = privacy.local_only_reach(repo, sub, base, places) or ("", "")
    if not key and not this_task:
        return ""
    if model:
        try:
            m = models.resolve(model)
        except KeyError:
            return ""  # pick_model says why
        if m.kind != "api":
            return ""
        model_id, asked = m.id, True
    else:
        try:  # unreadable: wb start refuses it (routes.resolve) before anything is sent
            doc = routes.read()
        except routes.RoutesError:
            return ""
        # the Agents switch over the role's own via: its `use: api` once sent a local-only repo's
        # code with the role's via on gpu, and `use: gpu` refused a start the GPU ran (wave 2's review)
        entry = doc["roles"].get(role) or {}
        # and a deep workflow's side over both (#1627): API only sends a GPU role's item there
        if routes.run_via(doc, role, side) != "api" or not entry.get("api"):
            return ""
        model_id, asked = str(entry["api"]), False
    at = privacy.home_path(Path(key).expanduser() if key else repo)
    why = 'commands.json "repos"' if key else "--local-only"
    return privacy.local_only_line(at, why, role, model_id, asked, how)


def _local_only_now(task: store.Task) -> str:
    """For an API task whose repo became local-only after it started, the line wb next, feedback
    and resume refuse it with (takeover or discard: its model is fixed per task), else ''. The
    runner's own check, before the lease and every round, is the same (#1215)."""
    return runner.local_only_now(task)


def _local_only_since(task: store.Task) -> None:
    """wb next/feedback/resume on an API task whose repo became local-only since it started:
    exit 3 (#1021)."""
    if why := _local_only_now(task):
        die(why, 3)


def _api_notes(task_name: str, repo: Path) -> list[str]:
    """An API task's start notes: the token files its lane hides that this checkout's build
    reads (context.api_hidden_note, #1021), when it has a lane (#1156), on the repo's first API
    task, and a token in a remote URL (#1072). Where the code goes is the role's dialog's, said once when the user agreed:
    a note on every start that named the provider and its policy again guarded nothing (#1322)."""
    notes = []
    # none with no lane (#1156); on the repo's first API task only: a refusal of one names it
    # again, API_HIDDEN_WHY in the report (#1093, #1322)
    real = os.path.realpath(str(repo))
    first = not any(t.name != task_name and privacy.is_api_task(t)
                    and os.path.realpath(t.spec.get("repo") or "") == real
                    for t in store.all_tasks(archived=True))
    if first and (gap := context.api_hidden_note(store.Task(task_name))):
        notes.append(gap)
    if gap := context.git_url_note(repo):  # a token in a remote URL (#1072)
        notes.append(gap)
    return notes


def _standing_setup(conf: dict, a, repo: Path, sub: str | None) -> list[str]:
    """What a start's worktree setup takes from commands.json "repos" (``conf``, the repo's
    entry) rather than its own flags: wb start says only that, as Claude knows what it passed
    (#1322). --setup takes the standing command's place (_worktree_setup). A copy is named by the
    path it copies, from its key's directory (#1346); a setup run from there, not the package,
    says where (#1376)."""
    home = context.repo_conf_dir(repo, sub)
    links = conf.get("siblings") or []
    copies = [p for x in conf.get("copy") or []  # but one the checkout lacks (#1377)
              if os.path.lexists(repo / (p := _copy_path(repo, x, home).rstrip("/")))]
    cmd = conf.get("setup") if a.setup is None else None
    where = "" if home == (sub or "").strip("/") else " (from " + (home or "the repo's top") + ")"
    return [*(["links " + ", ".join(n if n.startswith("../") else f"../{n}" for n in links)] if links else []),
            *([f"copies {', '.join(copies)}"] if copies else []),
            *([f"runs `{cmd}`{where}"] if cmd else [])]

# The commands.json `repos` keys that set a task's worktree up: an entry with none of them still
# gets wb start's note on the ignored directories the worktree lacks (#1299)
SETUP_KEYS = frozenset({"setup", "copy", "siblings"})

# What an install makes, at any depth: a monorepo's per-package node_modules or .venv
INSTALL_DIRS = ("node_modules", ".venv", "venv", "target", "vendor")


def _missing_dirs(repo: Path, sub: str | None = None) -> list[str]:
    """The checkout's ignored directories (but caches), which a task's worktree won't have:
    what a --setup would install (node_modules/, .venv/, target/). Those at the top, directly
    in the package (`sub`) and any install directory (INSTALL_DIRS) deeper, named from the
    package: only the top level was looked at, so a monorepo's services/api/.venv and
    web/node_modules got no note, and every round ran against a base that could never pass
    (#877, Claude's audit of 1.90.24)."""
    try:
        out = gitops.git(repo, "ls-files", "--others", "--ignored", "--exclude-standard",
                         "--directory", "-z")
    except gitops.GitError:
        return []
    pre = f"{sub.strip('/')}/" if sub else ""
    keep = []
    for p in out.split("\0"):
        if not p.endswith("/"):
            continue
        name = p[:-1].rsplit("/", 1)[-1]
        if name in CACHE_DIRS or name.endswith("cache"):
            continue
        if p.count("/") == 1 or (pre and p.startswith(pre) and p[len(pre):].count("/") == 1) \
                or name in INSTALL_DIRS:
            keep.append(os.path.relpath(p, pre or ".") + "/" if pre else p)
    return keep


# A task takes its checkout and --copy paths, then the base check's and wb verify's scratch
# checkouts copy them again (a full copy on ext4, where reflinks don't exist) (#342, the audit
# of 1.4). The setup's build output can't be measured before it runs: runner._no_room_for checks
# it before each scratch copy (#860).
DISK_COPIES, DISK_SPARE = 3, runner.CHECKOUT_SPARE


def history_held(budget: float = 2) -> str:
    """What the state directory's history holds that wb can prune, for the disk advice: the
    archive and wb bench's cases and runs, each with what frees it; '' when they hold little.
    The advice named only open tasks, never the space history took for good (#740)."""
    parts = []
    for path, what, fix in ((store.archive_dir(), "the archive", "wb gc trims its old logs"),
                            (bench.home() / "cases", "wb bench's cases", "wb bench rm <case>"),
                            (bench.home() / "runs", "wb bench's runs", "a new run trims old ones")):
        size, whole = store.dir_size(path, budget=budget)
        if size >= 100_000_000:
            parts.append(f"{what} {'' if whole else 'at least '}{store.gb(size)} ({fix})")
    return "; ".join(parts)


def noexec_line() -> str:
    """wb start's refusal and wb doctor's BAD line for a state directory on a noexec mount (#851)."""
    return (f"the state directory {store.home()} is on a noexec mount: the agent's git shim and the "
            "worktree's own programs (./gradlew, node_modules/.bin, .venv/bin, built tests) can't run "
            "there; set WB_HOME to a directory on a mount that allows exec, or remount it exec")


def _disk_room(repo: Path, base: str, setup: dict) -> int | None:
    """Refuse a task the disk has no room for: a full one mid-round failed every status write.
    The checkouts the open tasks' runners haven't made yet count as taken: since the runner makes
    the checkout (#529), a batch of starts each saw the disk as the first did, and four 8 GB
    checkouts ran at once on 40 GB (#676). Returns the size it measured (task.json
    `checkout_bytes`), or None when the free space is unknown."""
    free = store.free_bytes()
    if free is None:
        return None
    # Git LFS files at their own size (#382), the sparse cone only, a partial clone's local blobs
    size, unknown = gitops.checkout_size(repo, base)  # (#436)
    for p in setup.get("copy", ()):
        size += store.dir_size(repo / p, budget=5)[0]
    need = size * DISK_COPIES + DISK_SPARE
    gap = (f"; {unknown} of its files aren't fetched yet (a partial clone), so their size isn't "
           "counted" if unknown else "")
    pending = runner.pending_checkouts()
    if pending:
        gap += f"; {store.gb(pending)} more is promised to the checkouts of tasks just started"
        free = max(free - pending, 0)
    if free >= need:
        if unknown:
            print(f"note: the disk check counted {store.gb(size)} of the checkout{gap}")
        return size
    held = sorted(((store.dir_size(t.dir, budget=2)[0], t.name) for t in store.all_tasks()
                   if t.status.get("phase") not in store.CLOSED), reverse=True)
    die(f"{store.gb(free)} free where the state directory is ({store.home()}), and a task of this "
        f"repo wants {store.gb(need)} (its checkout and --copy paths, {store.gb(size)}, three "
        f"times over, and 2 GB{gap}): free some, or wb discard an open task"
        + ("; the open tasks: " + ", ".join(f"{n} {store.gb(b)}" for b, n in held[:8]) if held else "")
        + (f"; history: {kept}" if (kept := history_held()) else ""))


# A batch is started in one sitting: a backlog whose tasks are all closed, the newest started
# this long ago, is an earlier night's
BACKLOG_GAP = 6 * 3600


def _backlog_done(name: str) -> str | None:
    """Why `--backlog name` is refused: an earlier batch had the name. Reused, the morning's
    `wb backlog` listed both nights' tasks and added their savings, and on WSL2 the second
    night's first task found the first's and never said nothing keeps Windows awake (#880,
    Claude's audit of 1.90.24)."""
    ts = [t for t in store.all_tasks(archived=True) if t.spec.get("backlog") == name]
    if not ts or any(t.status.get("phase") not in store.CLOSED for t in ts) or time.time() - max(
            t.spec.get("created_at") or 0 for t in ts) < BACKLOG_GAP:
        return None
    fresh = f"{name[:37].rstrip('-')}-{time.strftime('%Y-%m-%d')}"
    return (f"backlog {name!r} was an earlier batch ({len(ts)} task(s), all closed): give this "
            f"one a fresh name, as --backlog {fresh}")


# --auto-fix when not given (#1017): each round Claude never sees costs an API task money, so one
# there; a given value is Claude's word, kept and printed on the start line.
AUTO_FIX = {"gpu": 2, "api": 1}
ASK_DEFAULT = 2  # a task's ask_reviewer questions with no --ask-budget nor a card's `ask` (a repo flow's most: runs.tighten)


def auto_fix(a, m: models.Model) -> int:
    return a.auto_fix if a.auto_fix is not None else AUTO_FIX.get(m.kind, AUTO_FIX["gpu"])


GROUP_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}\Z")  # a task name's characters, up to 32


SCHEMA_FILE = "schema.json"  # a report task's schema, in rules/<task>/ (the lane reads it, #1278)
REPORT_TOOLS = ("read", "none")


def _report_args(a) -> tuple:
    """--report, --card, --schema and --tools (#1278), checked before anything is made: (the card
    or None, None for a code task or {schema, schema_name, tools}). A card's role, skills and
    question budget stand in for --role, --skill and --ask-budget not given."""
    card = None
    if not getattr(a, "card", None) and a.role in routes.WORKFLOW and routes.is_workflow(a.role):
        a.card = a.role  # a deep workflow's role is its card's too (#1652): --role find is --card find
    if getattr(a, "card", None):
        try:
            card = cards.load(a.card)
        except RuntimeError as e:
            die(str(e))
        # the card's role (#1652): role <card> with a model of its own, else the one it follows
        if a.role == card.name or (a.role is None and a.size is None):
            a.role = cards.role_for(card)
        a.skill = list(dict.fromkeys([*(a.skill or []), *card.skills]))
        _say(cards.said_dropped(card))
        _say(cards.said_overridden(card))
    if a.role in routes.WORKFLOW:  # a deep workflow's role beside another card: the role it runs as (#1652)
        a.role = routes.run_as(a.role, cards.legacy_role(a.role))
    report = bool(getattr(a, "report", False))
    if card and card.report and not report:
        die(f"card {card.name} is a report card (tools {card.tools}): start it with --report")
    if card and not card.report and report:
        die(f"card {card.name} is a code card (tools code): start it without --report")
    if not report:
        for flag, v in (("--schema", getattr(a, "schema", None)), ("--tools", getattr(a, "tools", None))):
            if v:
                die(f"{flag} goes with --report")
        return card, None
    if a.test:
        die("a report task runs no acceptance command: its result is checked against its schema; "
            "drop --test")
    name = getattr(a, "schema", None) or (card.schema if card else None)
    if not name:
        die("a report task names its result's schema: --schema FILE or a shipped name "
            f"({', '.join(sorted(p.stem for p in cards.SCHEMAS.glob('*.json')))}), or a --card that names one")
    try:
        doc = cards.load_schema(name)
    except RuntimeError as e:
        die(str(e))
    return card, {"schema": doc, "schema_name": name,
                  "tools": getattr(a, "tools", None) or (card.tools if card else "read")}


def _run_item(a) -> None:
    """--run, --stage and --item (#1278): a run's item, which only the run's driver starts. Its
    notices go to the run (store.Task.notify), never to Claude, while the run is open."""
    given = [f for f, v in (("--run", getattr(a, "run", None)), ("--stage", getattr(a, "stage", None)),
                            ("--item", getattr(a, "item", None))) if v is not None]
    if not given:
        return
    if len(given) != 3:
        die("--run, --stage and --item go together: a run's driver starts its items (wb run start)")
    if not runs.RUN_RE.match(a.run) or not (runs.run_dir(a.run) / "run.json").is_file():
        die(f"no run {a.run!r}: wb run start makes one")


def _check_group(group: str | None) -> None:
    """--group: the tasks one request fanned out to, which the pane draws under one header. Given
    by Claude, never guessed from names: a shared prefix joined unrelated tasks (fix-crash,
    fix-menu; #1048). Refused before anything is made."""
    if group is not None and not GROUP_RE.match(group):
        die("a group name is lowercase letters, digits and hyphens, at most 32")


def _start_branch(a, repo: Path) -> str | None:
    """The branch a task started from (task.json base_branch). A run's driver starts each item
    with --base <sha>, which names none, so an item merged into whatever branch was checked out
    by accept, a feature branch nobody chose (#1541, 2026-11-26): it takes the run's. A run.json
    from before base_branch was recorded keeps the sha's None."""
    if getattr(a, "run", None):
        spec = runs.Run(a.run).spec
        if "base_branch" in spec:
            return spec["base_branch"]
    return gitops.start_branch(repo, a.base)


def _cant_run(m: models.Model, state: dict) -> str:
    """wb start's refusal of a model status() says can't run, with its next step."""
    fix = models.remedy(m, state)
    return (f"{m.id} can't run: {state['why']}" + (f": {fix}" if fix else "")
            + (" (--force queues it anyway, to wait for it)" if models.may_come_up(state) else ""))


def _no_base(repo: Path, base: str) -> str:
    """Why ``base`` names no commit in ``repo`` (an unborn repo, a typo), or ""."""
    if gitops.base_commit(repo, base):
        return ""
    if not gitops.base_commit(repo, "HEAD") and gitops.current_branch(repo):  # unborn (#476)
        return (f"{repo} has no commits yet: commit, or wb init {shlex.quote(str(repo))} (it "
                "commits the project as it is)")
    return f"no commit {base} in {repo}: a typo, or a ref not fetched yet (git fetch)"


# --image (#1199): what OpenCode's `run -f` attaches as an image, OpenCode 2.3.2's limits. Its
# read tool takes these four (MEDIA_MIMES, core/src/tool/read-filesystem.ts), by extension, so
# the copy gets the type's own; over ATTACH_FILE_MAX_BYTES (cli/src/run/run.ts) `run` exits 1
# before any request, and the round would fail mid-task. At most IMAGE_MAX a command.
IMAGE_MAX = 4
IMAGE_BYTES = 10 * 1024 * 1024
# A task's images in all, GPU or API (#1199's review): OpenCode 2.3.2 sends every image of the
# session as base64 (4/3 of its bytes, the read tool's copy too) in each request, and its
# boundImages (core/src/session/model-request.ts) swaps the oldest for "[This image was removed
# to reduce the request size…]" once they pass IMAGE_BYTES_TRIGGER, 25 MiB of base64, cutting
# down to IMAGE_BYTES_TARGET, 15 MiB, with nothing said to wb or Claude: two 10 MiB PNGs that
# passed every other check left the agent one, four left it one. 8 MiB is 10.7 MiB of base64,
# under the target, with room for one re-read under the trigger. On an API task it also keeps
# the body well under the keyhole's BODY_CAP (32 MB, a 413 past it).
OPENCODE_IMAGE_TRIGGER = 25 * 1024 * 1024
OPENCODE_IMAGE_TARGET = 15 * 1024 * 1024
IMAGE_TOTAL = 8 * 1024 * 1024
IMAGE_KINDS = ((b"\x89PNG\r\n\x1a\n", ".png"), (b"\xff\xd8\xff", ".jpg"), (b"GIF87a", ".gif"),
               (b"GIF89a", ".gif"))


def _image_kind(head: bytes) -> str | None:
    """An image's extension from its first bytes (WebP: RIFF....WEBP), or None."""
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    return next((ext for magic, ext in IMAGE_KINDS if head.startswith(magic)), None)


def _images_given(paths: list[str] | None) -> list[tuple[Path, str]]:
    """--image's files, each (path, extension), checked before anything is written: there, a
    file, PNG, JPEG, GIF or WebP by its bytes, 10 MiB at most, IMAGE_MAX of them."""
    if not paths:
        return []
    if len(paths) > IMAGE_MAX:
        die(f"--image: at most {IMAGE_MAX} images a command")
    found = []
    for p in paths:
        path = Path(p).expanduser()
        try:
            st = path.stat()
            if not stat.S_ISREG(st.st_mode):  # never opened: a FIFO would hang the command
                die(f"--image {p}: not a file")
            size = st.st_size
            with path.open("rb") as fh:
                head = fh.read(12)
        except FileNotFoundError:
            die(f"--image {p}: no such file")
        except OSError as e:
            die(f"--image {p}: {e.strerror or e}")
        if not (ext := _image_kind(head)):
            die(f"--image {p}: not a PNG, JPEG, GIF or WebP image, the kinds OpenCode attaches")
        if size > IMAGE_BYTES:
            die(f"--image {p}: {size / 2**20:.1f} MiB, over OpenCode's 10 MiB for an attachment")
        found.append((path.resolve(), ext))
    return found


def _images_fit(m: models.Model | None, model_id: str) -> None:
    """--image only for a model that takes images (models.takes_images): one line otherwise, so
    Claude says it in words instead. Never another model, never dropped unsaid (#1199)."""
    said = models.takes_images(m) if m else None
    if said is False:
        die(f"{model_id} takes no image input: describe the image in the spec")
    if said is None:
        die(f"{model_id} doesn't say it takes image input (OpenCode's config: modalities.input): "
            "describe the image in the spec")


def _images_room(found: list[tuple[Path, str]], task: store.Task | None = None) -> None:
    """A task's images, its own (``task``: what a fresh session resends) and ``found``, at most
    IMAGE_TOTAL in all, on any model: one line over it, before anything is written, as OpenCode
    would drop the oldest unsaid (#1199's review)."""
    if not found:
        return
    had = [runner.images_dir(task) / Path(str(r["file"])).name for r in
           (task.status.get("images") or () if task is not None else ()) if isinstance(r, dict) and r.get("file")]
    total = 0
    for p in [path for path, _ in found] + had:
        with contextlib.suppress(OSError):
            total += p.stat().st_size
    if total > IMAGE_TOTAL:
        die(f"--image: {total / 2**20:.1f} MiB of images on this task{' with its own' if had else ''}, "
            f"over {IMAGE_TOTAL >> 20} MiB in all (OpenCode drops the oldest unsaid past "
            f"{OPENCODE_IMAGE_TRIGGER >> 20} MiB of base64 in a request): fewer or smaller images "
            "(a crop, a JPEG), or describe the rest in the spec")


def _task_images(task: store.Task, paths: list[str] | None) -> list[tuple[Path, str]]:
    """wb feedback's and wb next's --image, checked against the task's own model and, with the
    task's own images, against IMAGE_TOTAL (_images_room)."""
    shown = _images_given(paths)
    if shown:
        mid = task.spec.get("model") or ""
        _images_fit(models.lookup(mid), mid)
        _images_room(shown, task)
    return shown


def _keep_images(task: store.Task, found: list[tuple[Path, str]], rnd: int) -> dict:
    """Copy --image's files into tasks/<task>/images/<k>-<name> (out of the worktree, so never
    in the review diff; the lane reads the task's directory): the status fields that list them
    for round ``rnd`` (`images`, {file, round} each), which runner.attachments sends with it.
    Empty with none, so the caller's status write keeps the task's own."""
    if not found:
        return {}
    rows = list(task.status.get("images") or [])
    where = runner.images_dir(task)
    where.mkdir(parents=True, exist_ok=True)
    for path, ext in found:
        stem = re.sub(r"[^A-Za-z0-9._-]+", "-", path.stem).strip("-.")[:40] or "image"
        name = f"{len(rows) + 1}-{stem}{ext}"
        shutil.copyfile(path, where / name)
        rows.append({"file": name, "round": rnd})
    return {"images": rows}


def _images_line(fields: dict, rnd: int) -> str:
    """What wb start, feedback and next say of the images going with round ``rnd``."""
    names = [r["file"] for r in fields.get("images") or () if r.get("round") == rnd]
    return f"images: {', '.join(names)} go with the agent's message (OpenCode's run -f)" if names else ""


def after_time(text: str, now: float | None = None) -> float:
    """--after HH:MM (#1204): the next such local time, as epoch seconds: today's while it is
    ahead, else tomorrow's. A time zone's change in between (DST) is mktime's."""
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", text.strip())
    if not m:
        raise argparse.ArgumentTypeError(f"{text!r} is not a time of day as HH:MM (24-hour)")
    now = time.time() if now is None else now
    day = time.localtime(now)
    for ahead in (0, 1):
        at = time.mktime((day.tm_year, day.tm_mon, day.tm_mday + ahead, int(m[1]), int(m[2]), 0, 0, 0, -1))
        if at > now:
            return at
    raise argparse.ArgumentTypeError(f"{text!r}: no such time ahead")  # never: tomorrow's is


def _start_refusals(a, dry: bool = False, generator: bool = False) -> tuple[Path, str, tuple[int, int] | None, "cards.Card | None", dict | None]:
    """wb start's refusals before a model is picked, and (its repo, the spec, OpenCode's version,
    and _report_args' card and report, #1278).
    The dry run behind the start dialog (`_route_start`, ``dry``) runs them too: it put a dialog
    up for a start under a taken or malformed name, from a missing spec or outside a repo, which
    wb start then refused, and the retry asked again (#1395, 2026-11-25)."""
    if not store.NAME_RE.match(a.name):
        die("a task name is lowercase letters, digits and hyphens, at most 48")
    if a.backlog is not None and not store.NAME_RE.match(a.backlog):
        die("a backlog name is lowercase letters, digits and hyphens, at most 48")
    if a.backlog and (why := _backlog_done(a.backlog)):
        die(why)
    _check_group(getattr(a, "group", None))
    card, report = _report_args(a)  # #1278: before anything is read or made
    _run_item(a)
    task = store.Task(a.name)
    if task.exists:  # discarding never frees a name, so the refusal doesn't suggest it (the audit)
        die(f"task {a.name!r} exists ({task.status.get('phase')}): task names are never reused, "
            "pick a new one")
    if (runs.run_dir(a.name) / "run.json").exists() or (runs.runs_dir() / runs.ARCHIVE / a.name).exists():
        die(f"a run is named {a.name!r}: a task takes a name of its own")  # #1278: either way
    try:
        repo = gitops.toplevel(Path(a.repo).resolve())
    except gitops.GitError as e:  # git's own reason when it isn't "not a repo": dubious ownership
        if not Path(a.repo).is_dir():  # would otherwise send Claude to git init a repo (the audit)
            die(f"{a.repo} is not a directory")
        if not isinstance(e, gitops.NotARepo):
            die(f"{a.repo}: {str(e).split(': ', 1)[-1]}")
        die(f"{a.repo} is not inside a git repository: wb init {shlex.quote(a.repo)} sets the "
            "project up")
    tasks = store.tasks_dir().resolve()
    if repo.resolve().is_relative_to(tasks):  # gone at that task's accept, wedging this one (the audit)
        owner = store.Task(repo.resolve().relative_to(tasks).parts[0])
        die(f"{repo} is task {owner.name}'s worktree, not a project: start from its repo "
            f"(--repo {owner.spec.get('repo', '<the project>')})")
    _lane_fits(repo, a.test, off="*" in (a.allow_path or []))
    # stdin's is wb start's alone to read: the dry run behind the start dialog leaves it
    spec_text = read_text(a.spec, "the spec") if a.spec != "-" or not dry else ""
    if not spec_text.strip() and not (dry and a.spec == "-"):
        die("the spec is empty")
    if generator:  # #1652 (2026-11-28): an engine makes its files, no OpenCode and no agent's git
        return repo, spec_text, None, card, report
    if not shutil.which(exe := runner.opencode_bin()[0]):  # else the runner emptied the GPU, then
        # the round died as "opencode exited 1" (the 2026-11-16 audit)
        # the host by name where the caller is one (it was "Claude Code" to any caller until
        # 2026-12-03, the owner, 2026-12-02: "a workbench orchestrator may technically be anything")
        host = story.DRIVERS[d]["app"] if (d := story.driver_of(store.caller_kind())) != "any" else "your orchestrator"
        die(f"{exe} isn't on PATH: install OpenCode 2.x ({runner.OPENCODE_GET}), or put it on the "
            f"PATH {host} runs wb with; wb doctor checks the setup")
    # before anything is written: 1.x has no `run --standalone --auto` nor the layer's config
    # shape, so every round died as "opencode exited 1" after the GPU was emptied (#654)
    if (have := runner.opencode_version()) and have < (2, 0):
        die(f"OpenCode {have[0]}.{have[1]} can't run tasks: workbench needs OpenCode 2.x: "
            f"{runner.OPENCODE_GET}", 3)
    if store.noexec():  # every git call the agent makes would exit 126 (#851)
        die(noexec_line())
    return repo, spec_text, have, card, report


def _owner_keys() -> dict:
    """task.json's keys saying whose task it is, wb start's for a code task and a generator's
    alike (#1652, 2026-11-28: factored out so both write the same ones)."""
    return {
        # the Claude Code session whose Bash ran this (_scope, the mod's `mine`); none by hand.
        # And its process: once that is gone, the directory rule may hand the task to a new one
        **({"session": sid} if (sid := os.environ.get("CLAUDE_CODE_SESSION_ID")) else {}),
        # and its machine: on a state directory two machines share, the other's pid means
        # nothing there, and each machine's mod adopted the other's live session's tasks (#922)
        **({"claude_pid": int(pid), "claude_start": models._started(int(pid)),
            "claude_machine": store.machine()}
           if (pid := os.environ.get("CLAUDE_PID", "")).isdigit() else {}),
        # or the OpenCode driver session whose tool or shell ran it (#1309): its id, never a pid
        # (shells run in OpenCode's long-lived service), and `driver` saying whose it is
        **({"session": oc, "driver": {**store.driver_record(oc), **_headless_fire()}}
           if not sid and (oc := store.opencode_session()) else {}),
        # or the Antigravity CLI conversation whose MCP tool or shell ran it (#1976): its root id
        **({"session": ag, "driver": {"tool": "agy", "machine": store.machine(), **_headless_fire()}}
           if not sid and not oc and (ag := store.agy_session()) else {}),
        # a headless conversation wb runs (#1748): its tasks stay its own, whoever is near them,
        # until a terminal takes the conversation over (_fenced)
        **({"headless_thread": ht["thread"]} if (ht := _headless_caller()) else {}),
    }


def _chat_asked() -> dict:
    """task.json's `chat` (message ids) and `asked_by` (the agent of the newest of them, if any) for
    a task the caller's conversation starts while it has web chat messages in its turn or owes
    them an answer (chat.asked_in, #1705): whoever owns the task when it ends answers them. {} for
    none, or for a caller in no conversation (a terminal, an agent)."""
    try:
        got = chat.asked_in(chat.writer_thread())
    except (OSError, ValueError) as e:  # the task loses its link to the web chat message it answers
        console.say("wb", "the web chat messages this start answers could not be read: the task records none",
                    err=console.err(e))
        return {}
    agents = [o["from"] for o in got if o["from"] != "user"]
    return {"chat": [o["id"] for o in got], **({"asked_by": agents[-1]} if agents else {})} if got else {}


def _headless_caller() -> dict | None:
    from . import headless
    return headless.caller_thread()


def _headless_scope() -> str:
    """The thread of the headless conversation wb runs that the caller is a turn or host of
    (headless.caller_thread), else "": such a caller's tasks and runs are its own thread's alone
    (task.json and run.json `headless_thread`) or its own ids', never any by directory nor a gone
    owner's (#1815, 2026-12-04: its tmux host adopted, and was woken for, the user's own tasks
    near its project, and an agent's turn acted on them)."""
    t = _headless_caller()
    return str(t.get("thread") or "") if t else ""


def _headless_refusal(name: str, spec: dict) -> str:
    """Why a headless conversation's caller may not adopt task ``name`` (its task.json ``spec``),
    else "": only its own thread's tasks are its (_headless_scope, #1815)."""
    ht = _headless_scope()
    if not ht or spec.get("headless_thread") == ht:
        return ""
    return f"{name} isn't this conversation's: a conversation wb runs for an agent ({ht}) takes none of the user's tasks"


def _fenced(name: str, spec: dict, sessions=()) -> str:
    """Why task ``name`` (its task.json ``spec``) is no other session's to take, else "": a
    headless conversation wb runs started it (task.json `headless_thread`, #1748) and still runs it
    (chat.dispatched), and none of ``sessions`` is that conversation's. A Claude turn's process
    ends with each turn, so the directory rule would have handed its tasks to any session near
    them, and the conversation's next turn found them gone."""
    tid = spec.get("headless_thread")
    if not isinstance(tid, str) or not tid:
        return ""
    t = chat.thread_record(tid)
    if not chat.dispatched(t) or set(sessions or ()) & set(t.get("sessions") or []):
        return ""
    who = t.get("dispatch") or t.get("by") or "an agent"
    return (f"{name} belongs to the conversation from {who} wb runs headless ({tid}): "
            f"{chat.attach_command(t) or 'wb attach ' + tid} takes it over")


# A scheduled fire's OpenCode session (#1699, 2026-12-03): `opencode run --standalone` exits with
# the fire, its beat with it, and an OpenCode owner was gone only once a beat of its store left
# the session out (store.driver_server), which a session nobody deletes never is: the morning's
# OpenCode session in the repo never owned, nor was woken for, the night's tasks, while Claude
# Code's took a headless Claude fire's by its pid. The fire's own process is the evidence, as
# Claude Code's is: task.json `driver.headless` records it, and its exit hands the tasks on, for
# OpenCode sessions only (_scope's `kind`). A session the user resumes (`opencode -s`) keeps its
# tasks by id; another nearby may take them too, as any gone owner's.
def _headless_fire() -> dict:
    """task.json `driver.headless` ({schedule, pid, start}) for a `wb start` a scheduled fire's
    OpenCode driver runs: WB_SCHEDULE set and that schedule's fire (fire.json's `pid`) among this
    process's ancestors; else nothing."""
    name = os.environ.get("WB_SCHEDULE", "")
    if not schedule.NAME_RE.fullmatch(name):
        return {}
    fire = store.read_json(schedule.sched_dir(name) / "fire.json", {})
    pid = fire.get("pid") if isinstance(fire, dict) else None
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1 or pid not in store._lineage():
        return {}
    return {"headless": {"schedule": name, "pid": pid, "start": models._started(pid)}}


def cmd_start(a):
    # a card naming a sandbox profile (the orchestrator's door, 2026-12-07): its own lean start,
    # before a repo, a model or a grant is looked at, none of which its task has
    if getattr(a, "card", None) and (door_card := door.card_of(a.card)) is not None:
        _solo_gate()  # its turn is a subagent's (Orchestrator only, 2026-12-07)
        return door.start(a, door_card)
    if getattr(a, "after", None):  # held until then: the GPU's or a slot's room now says nothing
        a.queue = True
    # a role whose model is a generator (#1652, 2026-11-28): no agent, no OpenCode, its own start
    if (a.role is None or a.role in routes.all_roles()) and \
            (gen := routes.generator_of(routes.role_and_size(a.role, a.size)[0])):
        return _start_generator(a, routes.role_and_size(a.role, a.size)[0], gen)
    # Orchestrator only (2026-12-07): every new agent task, before anything is written, a bench
    # or optimize run preempted (_preempt_bench) or a dialog's yes taken; a generator's engine
    # above is no subagent and runs on. wb try, bench replays, a run's items and a fire's driver
    # all come here
    _solo_gate()
    if getattr(a, "candidates", None) is not None:
        die("--candidates is a generator role's (wb route <role> --generator): this role runs an agent", 2)
    repo, spec_text, have, card, report = _start_refusals(a)
    shown = _images_given(getattr(a, "image", None))  # #1199, before anything is written
    task = store.Task(a.name)
    handed = _skill_names(a.skill)
    # the repo's own directories (context.repo_dirs reads only the spec's repo: task.json is to come)
    guard = context.repo_dirs(SimpleNamespace(spec={"repo": str(repo)}))
    lane_dirs = [_lane_dir(p, guard) for p in a.allow_path or []]
    # the package first: its stack is the task's, not the whole monorepo's (#820). Read again
    # below, after the base is checked; a base that names no commit finds none here
    stack = gitops.stack(repo, _package(repo, Path(a.repo).resolve(), a.base))
    # the role (#1016): --role, else from --size; routes.json read there, never as all GPU
    # (that would move the user off their API choice unsaid, #1014)
    if a.role in routes.WORKFLOW:  # a deep workflow's role still following another runs as it (#1652)
        a.role = routes.run_as(a.role)
    if a.role is not None and a.role not in (roles := routes.all_roles()):  # argparse's choices once (#1625)
        die(f"no role {a.role!r}: the roles are {', '.join(roles)} (wb route shows them)", 2)
    role, size = routes.role_and_size(a.role, a.size)
    if routes.generator_of(role):  # a card's role (#1278) that is a generator's: no agent to give it to
        die(f"{role}'s model is a generator, no agent: a card is an agent's (start {role} without --card)", 2)
    # the role's Skills (#1652): Mine is the user's list and nothing else, so a --skill is refused
    # (the orchestrator's pick would override the user's), and the library's suggestions aren't said
    mine = (sk := routes.skills_of(role))[0] == "mine"
    if mine and handed:
        die(f"{role}'s skills are the user's own (Skills: mine, {', '.join(sk[1]) or 'none'}): start it "
            "without --skill, or the user sets the role's Skills to auto (Settings, wb route "
            f"{role} --skills auto)", 2)
    if mine:
        lib = skills.available()
        if gone := [n for n in sk[1] if n not in lib]:
            print(f"note: {role}'s skills {', '.join(gone)}: not in the library (wb skill list), left out")
        handed = [n for n in sk[1] if n in lib]
    sub0 = _package(repo, Path(a.repo).resolve(), a.base)
    side = routes.run_side() if getattr(a, "run", None) else "roles"
    kept = _local_only_check(a, repo, role, sub0, side)  # #1021; the GPU side takes it (#1720)
    # round 1's first request, input and all, for the day cap's look ahead: without its input a
    # start within that of the cap passed, then the room refused that request at once (#1173)
    first = runner.first_tokens(prompt=spec_text, images=len(shown))  # each image too (#1199's review)
    # a paid API start with no day cap at all takes the usual one by itself, said (#1720); never
    # for a task the GPU side takes (a kept-local repo's), which spends nothing
    if not kept and (capped := _default_cap(a, role)):
        print(f"note: {capped}")
        console.say("wb", "wb start set the usual day cap: a paid API start had none", task=a.name, role=role)
    # a deep workflow's item: the side Settings' Dynamic workflows card holds them to (#1627)
    m, state, why, routed = pick_model(role, size, a.model, stack, a.name, tokens=first,
                                       side="gpu" if kept else side, instead=kept)
    if kept:
        print(gpu_side_note(role, kept.split(": ", 1)[0], m))
        _log_moved(a.name, role, m, "the GPU side", "the repo, or a place its lane reads, is kept local")
    # a rate limit or outage a task met on this provider (api-health.json) is no refusal: the
    # keyhole waits it out inside the round, which stops as rate_limited or outage if it holds.
    # One 503 any task saw blocked every start of the role for 60 s, --queue and --force too, and
    # told Claude to ask the user to put the role on the GPU (#1088, 2026-11-23)
    held_up = m.kind == "api" and not state["available"] and state["why"].startswith(TRANSIENT)
    # the role's fallback, the user's own (#1196): a provider out of credit, rate-limited or
    # unreachable starts it there instead, so an overnight --queue backlog drains
    fell = ""
    if not state["available"] and isinstance(moved := _fallback_start(
            role, size, a, repo, _package(repo, Path(a.repo).resolve(), a.base), stack, m, routed, first, held_up), tuple):
        fell = f"{m.id}: {state['why']}: {routes.FALLBACK_LINE} ({moved[0].id})"
        _log_moved(a.name, role, moved[0], "the role's fallback", "its provider holds the role's API model",
                   was=m.id, held=console.foreign(state.get("why"), 120))
        m, state, why, routed = moved
        held_up = False
    elif not state["available"] and moved:
        print(f"note: {moved}")
    # an API role's model: no fallback but the user's (above), and --force (a --model's) never starts it anyway: the task
    # went on to fail in the runner, the user never asked (#1016's review)
    if not state["available"] and not held_up and (line := _role_cant_run(m, state, routed)):
        # its GPU side, when a GPU model can run it, for this task alone (#1720, the nagcheck:
        # "Ask the user: fix that, or put the role on the GPU" with that free fix at hand)
        if side == "api" or not routes.gpu_side_ok():  # Agents API: the user's switch keeps it off the GPU
            die(line, 3)
        reason = f"{m.id} can't run ({state['why']})"
        m, state, why, routed = pick_model(role, size, None, stack, a.name, tokens=first, side="gpu", instead=line)
        if not state["available"]:
            die(line, 3)
        print(gpu_side_note(role, reason, m))
        _log_moved(a.name, role, m, "the GPU side", "the role's API model can't run now")
    # commands.json copies a credential into every task, which an API task never takes: its GPU
    # side runs it, said (#1720, the nagcheck: refused, the user asked); with none, the refusal
    if m.kind == "api" and not a.model and side != "api" and not routed.get("busy") and routes.gpu_side_ok() \
            and (gap := _standing_gap(context.repo_conf(repo, sub0), repo, sub0, advice=False)):
        m, state, why, routed = pick_model(role, size, None, stack, a.name, tokens=first, side="gpu",
                                           instead=_standing_gap(context.repo_conf(repo, sub0), repo, sub0))
        print(gpu_side_note(role, gap.split(": an API task", 1)[0], m)
              + " (with the secret in an environment variable instead, it could run on API)")
        _log_moved(a.name, role, m, "the GPU side", "commands.json copies a credential into every task")
    if not state["available"] and not held_up and not a.force:
        die(_cant_run(m, state), 3)
    # tracked files only: an untracked scratch file said so on every start (#1322)
    dirty = gitops.git(repo, "status", "--porcelain", "--untracked-files=no").strip()
    if nobase := _no_base(repo, a.base):  # first: a typo read as a missing CLAUDE.md (the audit)
        die(nobase)  # `nobase`, not `why`: that is the router's reason, task.json's route
    if not _identity(repo):
        die(NO_IDENTITY)
    sub = _package(repo, Path(a.repo).resolve(), a.base)
    _need_claude_md(repo, a.base, a, sub)
    # the repo's standing acceptance command and skills (commands.json "repos", #1295 P2): its
    # `test` runs before the task's own --test, in the agent's lane, as one acceptance command
    # (granted, base-checked, sent back to auto-fix as --test is); a report task runs none
    standing = context.repo_conf(repo, sub)
    # from its key's directory, as a standing setup (#1490)
    if not report and (test := context.with_repo_test(standing.get("test"), a.test,
                                                      context.repo_test_at(repo, sub))) != a.test:
        a.test = test
        _lane_fits(repo, a.test, off="*" in (a.allow_path or []))  # a snap there too (#1271)
    if listed := standing.get("skills"):
        lib = skills.available()
        if gone := [n for n in listed if n not in lib]:
            print(f'note: commands.json "repos" skills {", ".join(gone)}: not in the library (wb '
                  "skill list), left out")
        handed = list(dict.fromkeys([*handed, *(n for n in listed if n in lib)]))
    if sub:
        print(f"package: {sub} (its own CLAUDE.md): the agent, the setup and the tests run there")
    if not a.no_sign:  # said now, not after the whole task at wb accept (#374)
        _say(gitops.sign_problem(repo, a.base))
    setup = _worktree_setup(repo, a, sub, m.kind)
    # the user's MCP servers commands.json names for this repo (#1202): one that holds a
    # credential is refused by name and key, never its value, like a token file (API_HIDDEN)
    # a card narrows them to its own (#1463 P8), before the refusal: one it leaves out isn't given
    mcp, unlisted = cards.narrow_mcp(card, context.mcp_names(repo, sub))
    if unlisted:
        print(f"note: card {card.name} names MCP server(s) {', '.join(unlisted)} that commands.json "
              "\"mcp\" doesn't give this repo: left out")
    if bad := context.mcp_servers(mcp)[1]:
        die(bad[0], 3)
    checkout_bytes = _disk_room(repo, a.base, setup)
    # Two projects, one GPU: a task that can't run beside the GPU's holders used to queue in
    # silence behind them, maybe for hours (the 2026-11-16 audit), so its note names them. It
    # queues by default: the refusal (exit 4) was always answered with --queue (#1322). An API
    # model takes no GPU (#1015): no bench to stop, no holders to wait for, but one of its
    # provider's slots (models.API_PARALLEL), whose note says it waits for one.
    api = m.kind == "api"
    slots_full = api and not _api_slots_free(m, a.name)
    if api:
        held, waits = {}, False
    else:
        if not getattr(a, "bench", None) and not getattr(a, "after", None):  # not for a later run's sake
            _say(_preempt_bench(m, a.name))
        held, waits = _gpu_wait(m, a.name)
    # held by --after, the GPU now says nothing of then: no busy move (#1204)
    if getattr(a, "after", None):
        moved = ""
    elif waits and not isinstance(moved := _busy_api(role, a, repo, sub, first), str):  # #1023, the user's opt-in
        m, state, why, routed = moved
        api, held, waits, slots_full = True, {}, False, False
        _log_moved(a.name, role, m, "the role's API model", "the GPU is busy and the user opted in")
    elif waits and moved:
        print(f"note: {moved}")
    if shown:  # the model the task runs on, once nothing moves it (_busy_api above)
        _images_fit(m, m.id)
        _images_room(shown)

    try:
        task.dir.mkdir(parents=True)
    except FileExistsError:  # a start under way, or one that died before task.json
        if (half := _dead_start(task)) is None:
            die(f"{task.dir} exists without a task.json: another wb start {a.name} is under way; "
                "pick a new name")
        _drop_start(task, half)  # killed (Claude's Bash limit): its name was refused for good (#376)
        task.dir.mkdir(parents=True)
    # The checkout is the runner's (runner.checkout): made here, a big repo, one on /mnt/c or with
    # Git LFS data passed Claude's two-minute Bash limit, and each start was killed the same way
    # (#529). What it would refuse is checked here first, the branch, a commit's own submodules.
    wt = context.tree(task.dir, repo, setup.get("siblings"), "worktree")  # #261
    base = gitops.base_commit(repo, a.base)
    if clash := gitops.branch_clash(repo, a.name):  # a branch `delegate` too (#792)
        _rmtree_said(task.dir, "a refused start's directory")
        die(clash)
    if base and (clash := gitops.case_clash(repo, base, task.dir, a.base)):
        _rmtree_said(task.dir, "a refused start's directory")
        die(clash)  # #797: the checkout would have two paths in one file
    # the dialog's yes last, once nothing refuses the start: taken in pick_model, it was used up
    # by a start that then exited 4 (the provider's slots), or 1 (a --base typo), and Claude's
    # retry brought up a second dialog (#1104, 2026-11-23)
    if a.model and m.kind == "api":
        try:
            start_gate(a.name, m)
        except SystemExit:
            _rmtree_said(task.dir, "a refused start's directory")
            raise
    # `clash`, not `why`: reused, these checks emptied the router's reason, and task.json's route
    # (wb watch's "routed:" line) was blank on every start since #792 (2026-11-21)
    store.write_json(task.dir / STARTING, {"repo": str(repo), "worktree": str(wt),
                                           "pid": os.getpid(), "at": store.now(),
                                           "start": models._started(os.getpid()),
                                           "machine": store.machine()})  # whose pid (#876)
    subs = gitops.fill_submodules(repo, base, wt, dry=True)
    # a card's own question budget (0 for a report card) unless --ask-budget says (#1278)
    budget = a.ask_budget if a.ask_budget is not None else card.ask if card and card.ask is not None else ASK_DEFAULT
    # round 1's prompt before task.json: a write that fails leaves a dead start for gc, not a
    # task with no status (#873)
    exps = context.task_experiments()  # what this task's agent has: the prompt says it too
    probe, off = {}, {}
    # off where it can't help: no file in a language probe reads over PROBE_FILE_LINES in the
    # repo, so the task runs as with probe off (the owner, #857). On is large files only, one
    # setting: its levels went (the owner, 2026-11-22, #857: off and on, on is large files only)
    handbook = routes.handbook_of(role)  # writing's for the writing role, or pinned on a role (#1652)
    if exps.get("probe") and handbook == WRITING:  # prose has no code to find its way in (#1025)
        exps, off = {**exps, "probe": False}, {"probe": context.PROBE_OFF_WRITING}
    elif exps.get("probe") and (no_probe := context.probe_off(spec_text, repo, sub, base))[0]:
        exps, off = {**exps, "probe": False}, {"probe": no_probe[0]}
    elif exps.get("probe"):
        probe = {"probe_files": no_probe[1]}  # the long files the spec names, in probe's languages
    if report:  # the lane reads rules/<task>/, the ask server too (submit_result's inputSchema)
        store.write_json(context.rules_dir(task) / SCHEMA_FILE, report["schema"])
    prompt = spec_text.rstrip() + protocol_for({"role": role, "handbook": handbook,
                                                "report": bool(report)}).format(
        branch=gitops.branch_name(a.name), test_line=test_line(a.test), budget=budget,
        experiment_protocol=context.experiment_protocol(experiments=exps),
        spec=task.round_dir(1) / "prompt.md", schema=context.rules_dir(task) / SCHEMA_FILE)
    task.round_dir(1).mkdir(parents=True)
    task.round_dir(1).joinpath("prompt.md").write_text(prompt, encoding="utf-8")
    pictures = _keep_images(task, shown, 1)  # before task.json too: a dead start's, for gc
    # from the model's measured speed on this machine, else defaults; its identity (cached:
    # weights_id below) finds the speed it had under an id it was renamed from (#905)
    limits = router.budgets(m, models.identity(m))
    store.write_json(task.dir / "task.json", runner.with_thinking(m, {  # fixed per task (#1018)
        "name": a.name, "repo": str(repo), "cwd": os.getcwd(), "base": base, "base_ref": a.base,
        # the repository's own git dir: where its branch is once `repo` is removed (#498)
        **({"git_common": str(common)} if (common := gitops.common_dir(repo)) else {}),
        **_owner_keys(),  # whose task it is: the session, its process, or an OpenCode driver's
        **_chat_asked(),  # the web chat messages it answers (#1705)
        # where wb accept --merge lands; a run's item, the run's (#1541: its --base is a sha)
        "base_branch": _start_branch(a, repo),
        # the weights behind the id: a record on other weights under it isn't this model's (#726)
        **({"weights_id": w} if (w := models.identity(m)) else {}),
        "branch": gitops.branch_name(a.name), "model": m.id, "model_label": models.task_label(m),
        "opencode_model": m.id, "route": why, "size": size, "stack": stack,
        **_routed_keys(routed),  # via, role; an API model's provider, thinking, said (#1016)
        # the role's handbook, when not wb's base one (#1652, in #1625's `like` place): its prompt,
        # HANDBOOK.md, and its row no evidence of self-review (routes.handbook_in reads it back)
        **({"handbook": handbook} if handbook else {}),
        **({"trial": True} if a.trial else {}), "test_cmd": a.test, "test_timeout": a.test_timeout,
        **({"local_only": True} if a.local_only else {}),  # this task's alone (#1021)
        **setup,  # setup, copy, siblings: runner.prepare, before the base check (#201)
        **({"mcp": mcp} if mcp else {}),  # the user's MCP servers its agent gets (#1202)
        # the global OpenCode skills the user turned off, fixed for the task (#1463 P4)
        **({"deny_skills": denied} if (denied := context.users_denied_skills()) else {}),
        **({"worktree": str(wt.relative_to(task.dir))} if wt != task.dir / "worktree" else {}),
        "checkout": "runner",  # the runner makes the worktree, before its setup (#529)
        # the next start counts it as taken until the runner has made it (#676)
        **({"checkout_bytes": checkout_bytes} if checkout_bytes else {}),
        **({"backlog": a.backlog} if a.backlog else {}),  # a batch left to run: wb backlog
        **({"not_before": round(at)} if (at := getattr(a, "after", None)) else {}),  # runner.hold (#1204)
        **({"group": g} if (g := getattr(a, "group", None)) else {}),  # one request's fan-out (#1048)
        # a report task (#1278): its schema's name, its tools, its card; a run's item
        **({"report": True, "schema": report["schema_name"], "tools": report["tools"]} if report else {}),
        **({"card": cards.dumps(card)} if card else {}),
        **{k: v for k in ("run", "stage", "item") if (v := getattr(a, k, None)) is not None},
        # a replay of the bench driver's (bench.replay): no notices, no results row, not listed
        **({"bench": b} if (b := getattr(a, "bench", None)) else {}),
        **({"no_base_check": True} if a.no_base_check else {}),
        **({"unload_for_tests": True} if getattr(a, "unload_for_tests", False) else {}),
        **({"sign": False} if a.no_sign else {}),
        **({"subdir": sub} if sub else {}),
        # a report runs no tests: nothing to fix, and no self-review of a diff it hasn't (#1278)
        "auto_fix": (fixes := 0 if report else auto_fix(a, m)), "ask_budget": budget, "ask_timeout": a.ask_timeout,
        # periodic check-ins are opt-in: each wakes Claude, re-reading its whole context, and they
        # were 500K of one task's 1.2M (2026-11-17); the pane shows progress, and the warnings
        # (a nudge, a full window, handovers, a cut base check) still wake
        "checkin": a.checkin or 0, "self_review": False if report else self_review(a.self_review, handbook),
        "experiments": exps,  # what this task's agent has: wb experiment
        **probe,  # the long files its spec names, with probe on
        **({"experiments_off": off} if off else {}),  # set, but off for this task, and why
        "round_timeout": a.round_timeout or limits["round"],
        "silence_timeout": a.silence_timeout or limits["silence"],
        "think_timeout": a.think_timeout if a.think_timeout is not None else limits["think"],
        # the rest stretch when a round measures the model slow (runner.stretch_limits, #814)
        "timeouts_given": [k for k, v in (("round", a.round_timeout), ("silence", a.silence_timeout))
                           if v] + (["think"] if a.think_timeout is not None else []),
        "created_at": store.now(), "wb_version": __version__}))
    (task.dir / STARTING).unlink(missing_ok=True)  # a task now: wb discard drops it from here on
    task.set_status(phase="queued", round=1, round_for="start", reviews=0, auto_fixes=0, tools=0,
                    tok_in=0, tok_out=0, session=None, last="starting",
                    opencode=f"{have[0]}.{have[1]}" if have else None,  # runner.opencode_moved
                    skills=handed, skills_ever=handed, skills_rev=skills.revs(handed),
                    # each step's acceptance command, as data: bench add read it back from the
                    # prompt alone, whose one-line pattern missed a command of several lines
                    # (#941, the v1.90.24 review); task.json's test_cmd is only the latest
                    step_tests={"1": a.test}, **pictures)
    exact, tools = context.test_allowances(a.test)
    context.grant(task, "allow", [p.strip() for p in a.allow or [] if p.strip()] + exact)
    context.grant(task, "test_tools", tools)
    context.grant(task, "paths", lane_dirs)
    context.grant(task, "ports", list(dict.fromkeys(a.allow_port or [])))  # the bench's replays
    fixed = _fixed_line(task, m)  # before the runner, which writes the same rules files
    if console.verbose():  # the start as decided: ids, names, counts and sizes, never the spec or --test
        try:
            console.detail("wb", "start decided", task=a.name, role=role, size=size, side=routed.get("via"),
                           model=m.id, asked=a.model, available=state.get("available"), base=str(base)[:12],
                           sub=sub, spec=console.size(spec_text), images=len(shown), skills=len(handed),
                           auto_fix=fixes, ask_budget=budget, tests=bool(a.test), report=bool(report),
                           card=card.name if card else None, mcp=len(mcp), allow=len(a.allow or []),
                           paths=len(lane_dirs), ports=len(a.allow_port or []), setup=",".join(sorted(setup)) or None,
                           experiments=",".join(sorted(k for k, v in exps.items() if v)) or None,
                           round_s=a.round_timeout or limits["round"], checkout_bytes=checkout_bytes)
        except Exception:
            pass
    spawn_runner(task)
    print(f"started {a.name} on {f'{m.id} (API)' if api else m.label} · branch {gitops.branch_name(a.name)} · "
          f"base {base[:8]}" + (f" · tests `{a.test}`, auto-fix {fixes}" if a.test else ""))
    if report:  # #1278
        print(f"report: one object, checked against {report['schema_name']}; tools {report['tools']}"
              + (f"; card {card.name}" if card else "") + f"; wb accept {a.name} keeps it, no commit")
    elif card:
        print(f"card: {card.name} (its role's text after the handbook)")
    if mcp:  # each server's tools go into every request: prefill on the GPU (#1202)
        print(f"MCP: {', '.join(mcp)} (commands.json \"mcp\""
              + (f", card {card.name}" if card is not None and card.mcp is not None else "")
              + "): each server's tools go into every request")
        # only where a lane hides the checkout (Landlock, or Seatbelt on macOS: #1194): with none
        # or the lane off the server reads it, and the note had Claude tell the user to change a
        # config that works (#1202's review, 2026-11-24; api_hidden_note's gate, #1156)
        hides = api and lane.held() and context.writable(task) is not None
        for note in context.mcp_checkout_notes(mcp, [repo]) if hides else ():
            print(note)
    if dirty:
        print("note: the repo has uncommitted changes; the agent's worktree starts from "
              f"{a.base}, without them")
    if "*" in lane_dirs and (n := _hidden_count()):  # the user's own terminal (_lane_off_refused)
        print("note: " + LANE_OFF_SAID.format(n=n, whom=a.name, its="its"))
    # a hidden-list entry git tracks here (2026-12-06): the checkout's copy is hidden, the
    # worktree's and the history's can't be, and a start that said nothing left the user
    # believing `wb hide` had covered it
    for raw, n in context.hidden_tracked(repo) if lane.held() and context.lane_on() else ():
        print(f"note: {raw} is on your hidden list, but git tracks it here ({n} file"
              f"{'s' if n != 1 else ''}): the agent's worktree carries a copy and its git "
              "directory the history, which no lane hides from this task (wb doctor)")
    if subs:
        print(f"note: submodules ({', '.join(subs[:5])}) are empty in the agent's worktree (your "
              "checkout lacks them at the base's commit): a build or test that needs them fails there")
    lack: list[str] = []  # the missing-dirs note's, which the venv note defers to
    if setup:  # what Claude didn't pass itself: commands.json's standing setup (#1322)
        if does := _standing_setup(context.repo_conf(repo, sub), a, repo, sub):
            print(f"setup from commands.json: {'; '.join(does)}")
    # only an entry that says how the worktree is set up (an explicit "setup": "" is the opt-out)
    # silences the note: one holding only local_only or merge did, and rounds ran on a base that
    # couldn't find its node_modules (#1299, bar round 8, 2026-11-24)
    elif not SETUP_KEYS & context.repo_conf(repo, sub).keys():
        if lack := _missing_dirs(repo, sub):
            print(f"note: the worktree has only committed files, not the checkout's ignored "
                  f"{', '.join(lack[:4])}: --setup '<install command>' sets a task up (--copy "
                  "<path> copies one in); commands.json \"repos\" for every task")
    if proxies := runner.dropped_proxies():  # #380 (the audit of 1.6)
        print(f"note: {runner.proxy_line(proxies)}")
    # #490; not beside a --setup, nor when the missing-dirs note named the venv already (#1322)
    if not (setup and setup.get("setup")) and not any(d.rstrip("/").rsplit("/", 1)[-1] in ("venv", ".venv")
                                                      for d in lack[:4]) and (venvs := context.venv_line(task)):
        print(f"note: {venvs}")
    if context.mise_trusted(task) is False:  # #674
        print(f"note: mise doesn't trust {repo}'s config (mise trust --show), so it trusts no "
              "copy of it either: every mise shim fails in the agent's worktree, its setup and its "
              f"tests; `mise trust` in {repo} first, if the task needs its tools")
    if a.backlog and hardware.system() == "wsl" and awake_how() != "windows" and not any(  # #516, #777
            t.spec.get("backlog") == a.backlog for t in store.all_tasks() if t.name != a.name):
        print(f"note: {WSL_SLEEPS}")
    # finding 30 (the 2026-11-19 audit); on the repo's first task only, not every start (#1322)
    if context.on_windows(str(repo), context.windows_drives()) and not any(
            t.name != a.name and t.spec.get("repo") == str(repo) for t in store.all_tasks(archived=True)):
        print("note: the repo is on a Windows drive, where git is many times slower and wb checks "
              "the worktree at every step: a clone in WSL's own filesystem (~/...) runs faster")
    if fixed:
        print(f"note: {fixed}")
    # an API task's ends with today's spend against the cap, or its plan's usage (meter.tail, #1019)
    print(routes.model_line(m.id, routed) + meter.tail(m) if api else f"model: {why}" if why != "asked for"
          else f"model: {m.id} (asked for)")
    _say(routes.BUSY_LINE if routed.get("busy") else "")
    _say(fell)  # on the role's fallback (#1196): what held its API model
    for note in _api_notes(a.name, repo) if api else ():  # #1016, #1021
        print(f"note: {note}")
    print(f"slice: {router.slice(m).line()}")
    _say(_images_line(pictures, 1))
    if handed:
        print("skills handed: " + ", ".join(handed) + (f" (the {role} role's own)" if mine else ""))
    elif mine:
        print(f"skills: none (the {role} role's Skills are the user's own, its list empty)")
    elif fits := skills.suggest(spec_text, used_for=routes.used_for(role)):  # #1652: weighs the role's Used for
        use = skills.usage()
        print(f"library skills that may fit: {', '.join(_elsewhere(n, use.get(n), repo, stack) for n in fits)}"
              f" (wb skill hand {a.name} <name>)")
    holding = ", ".join(sorted({_holder(h["task"]) for h in held.values()}))
    _log_admission(a.name, m, api, holding if waits else "", slots_full, getattr(a, "after", None), state, held_up)
    if held_up:
        print(f"note: {state['why']}: the round waits for it (held {runner.RATE_WAIT_S // 60} min, "
              "it stops as rate_limited or outage)")
    if not state["available"] and not held_up:
        print(f"note: queued although {state['why']}")
    elif getattr(a, "after", None):  # who holds the GPU or the slots now says nothing of then
        pass
    elif api:  # none of the GPU's notes: it takes no GPU
        if slots_full:
            print(f"note: {_slot_note(m, a.name)}")
    elif waits:  # where it runs beside others or loads first is the runner's to do (#1322)
        print(f"note: the GPU is busy with {holding}; this task waits as queued until it's free"
              + _driver_way_out(held))
    if state["available"] and not api and (others := models.box_others(m)):  # another machine's task on the same box (#812)
        print(f"note: {urlparse(m.root).hostname} has {', '.join(others)} loaded, which no task here "
              f"runs: the runner loads {m.name} once it has gone {models.BOX_QUIET} s without a "
              f"request (up to {models.BOX_WAIT // 60} min); {models.BOX_SHARED}")
    if at := getattr(a, "after", None):
        print(f"note: held until {runner.clock(at)} (--after): queued until then, checkout and all; "
              "the machine is kept awake meanwhile where wb can, and a reboot before then fails it "
              f"as interrupted (wb resume {a.name} holds it again)")
    # Only a terminal caller is told to wait: under Claude Code the mod wakes Claude (#1322), and an
    # OpenCode driver's procedure is to end its turn for the plugin's wake, or with wakes off to wait
    # only on the user's ask; the line held a driver's turn in a wait (#1514, 2026-11-26). Another
    # driver's (`other`) and Antigravity's (`agy`, #1974) direct shell calls have no wake, so they are
    # told as a terminal is (2026-12-02).
    if store.caller_kind() in ("terminal", "other", "agy"):
        print(f"next: wb wait {a.name}")


# A generator role's task (#1652, 2026-11-28; the issue's open question answered: the chosen file
# lands in the repo as a commit). No agent, no OpenCode, no prompt: the spec is the engine's brief,
# the runner makes the candidates into tasks/<task>/candidates/ (GENERATED) and raises a review;
# `wb accept --pick FILE [--as PATH]` copies the one chosen into the worktree and commits it as any
# task's commit is. Candidates by default as wb image and wb audio make them.
GENERATED, BRIEF = runner.GENERATED, runner.BRIEF  # what the runner reads and writes
CANDIDATES = {"image": 4, "audio": 3, "video": 2}  # video: slow to make (#1652, 2026-11-28)
CANDIDATES_MAX = 12
# wb start's flags that are an agent's: refused for a generator role, by name, never ignored
AGENT_FLAGS = (("--model", "model"), ("--test", "test"), ("--skill", "skill"), ("--image", "image"),
               ("--setup", "setup"), ("--copy", "copy"), ("--sibling", "sibling"), ("--report", "report"),
               ("--card", "card"), ("--allow", "allow"), ("--allow-path", "allow_path"),
               ("--allow-port", "allow_port"), ("--run", "run"))


def generator_task(spec: dict) -> tuple[str, str] | None:
    """A task's generator (task.json `via: generator`, `generator` "image:<engine>"), as (kind,
    engine), or None for an agent's task (#1652)."""
    g = spec.get("generator")
    if spec.get("via") != "generator" or not isinstance(g, str) or not routes.GENERATOR_RE.match(g):
        return None
    kind, _, engine = g.partition(":")
    return kind, engine


def _no_agent(task: store.Task, what: str, why: str = "has no one to reach") -> None:
    """Refuse ``what`` (wb feedback, next, steer, rewind, takeover, verify, shot) on a generator
    role's task: it has no agent to tell or take over from, nor code to run (#1652), so the line
    says what its phase takes instead. A failed or stopped one's is wb resume: the wake of a
    failed engine (cause `model`, outside the step) says `wb feedback --text "carry on"`, and its
    refusal named only --pick, of candidates that were never made (the review, 2026-11-28). A door
    task (2026-12-07) has an agent, in a profile's sandbox, which none of these may reach."""
    if door.is_door(task):
        door.refuse(task, what)
    if gen := generator_task(task.spec):
        name, phase = task.name, task.status.get("phase")
        then = (f"wb resume {name} {runner.resume_words(task)}; wb discard {name} drops it"
                if phase in ("stuck", "failed") else
                f"wb wait {name}: its review notice names the candidates" if phase in LIVE else
                f"wb accept {name} --pick <file> keeps a candidate; wb discard {name}, then a new "
                "wb start with a new brief, makes others")
        die(f"{name} is the {task.spec.get('role')} role's {gen[0]} engine {gen[1]}, no agent: {what} "
            f"{why}. {then}", 2)


def candidates_of(task: store.Task) -> list[Path]:
    """A generator task's candidates: the files its engine made (not their .json sidecars, nor an
    audio clip's .png spectrogram), oldest name first."""
    d = task.dir / GENERATED
    side = {".json", ".log"}
    files = sorted(p for p in d.iterdir() if p.is_file() and not p.is_symlink() and p.suffix not in side
                   and not p.name.startswith(".")) if d.is_dir() else []
    sounds = {p.stem for p in files if p.suffix != ".png"}
    return [p for p in files if not (p.suffix == ".png" and p.stem in sounds)]  # a clip's spectrogram


def _start_generator(a, role: str, gen: tuple[str, str]) -> None:
    """wb start on a role whose model is a generator (#1652): the engine runs detached, as any
    task, from a lean start of its own (no model to pick, no prompt, no OpenCode). The repo, the
    name, the base and the branch are checked as a code task's are."""
    kind, engine = gen
    noun = routes.MAKES[kind]
    if given := [flag for flag, key in AGENT_FLAGS if getattr(a, key, None)]:
        die(f"{role} makes {noun} with {engine}, no agent: {', '.join(given)} "
            f"{'is' if len(given) == 1 else 'are'} an agent's (start it without)", 2)
    if (c := getattr(a, "candidates", None)) is not None and not 1 <= c <= CANDIDATES_MAX:
        die(f"--candidates is 1 to {CANDIDATES_MAX}, not {c}", 2)
    repo, brief, _, _, _ = _start_refusals(a, generator=True)
    if why := _generator_why(f"{kind}:{engine}"):  # taken out of images.json, or can't run
        die(f"{role}: {why}", 3)
    from . import privacy
    # pickable: a role's generator may be an online service's model (services.py, 2026-12-04)
    e = {"image": images, "audio": audio, "video": videos}[kind].pickable().get(engine)
    host = _online(kind, engine, e, privacy.local_only(repo) if e and media.online(e) else None, False)
    n = c if c is not None else _media_n(kind, host)
    if nobase := _no_base(repo, a.base):
        die(nobase)
    if not _identity(repo):
        die(NO_IDENTITY)
    if not a.no_sign:
        _say(gitops.sign_problem(repo, a.base))
    task = store.Task(a.name)
    try:
        task.dir.mkdir(parents=True)
    except FileExistsError:  # as a code task's start (#376)
        if (half := _dead_start(task)) is None:
            die(f"{task.dir} exists without a task.json: another wb start {a.name} is under way; "
                "pick a new name")
        _drop_start(task, half)
        task.dir.mkdir(parents=True)
    base = gitops.base_commit(repo, a.base)
    if clash := gitops.branch_clash(repo, a.name):
        _rmtree_said(task.dir, "a refused start's directory")
        die(clash)
    if base and (clash := gitops.case_clash(repo, base, task.dir, a.base)):
        _rmtree_said(task.dir, "a refused start's directory")
        die(clash)
    wt = task.dir / "worktree"
    store.write_json(task.dir / STARTING, {"repo": str(repo), "worktree": str(wt), "pid": os.getpid(),
                                           "at": store.now(), "start": models._started(os.getpid()),
                                           "machine": store.machine()})
    (task.dir / BRIEF).write_text(brief, encoding="utf-8")
    store.write_json(task.dir / "task.json", {
        "name": a.name, "repo": str(repo), "cwd": os.getcwd(), "base": base, "base_ref": a.base,
        **({"git_common": str(common)} if (common := gitops.common_dir(repo)) else {}),
        **_owner_keys(), **_chat_asked(), "base_branch": _start_branch(a, repo), "branch": gitops.branch_name(a.name),
        # no `model`: no router, slice, tuning or OpenCode reads a generator's task (#1652). Its
        # label is what wb status, wb top and the web app's task list show in a model's place
        "role": role, "via": "generator", "generator": f"{kind}:{engine}", "n": n,
        "model_label": f"generator {kind} {engine}",
        **({"trial": True} if a.trial else {}),
        **({"backlog": a.backlog} if a.backlog else {}),
        **({"not_before": round(at)} if (at := getattr(a, "after", None)) else {}),  # runner.hold
        **({"group": g} if (g := getattr(a, "group", None)) else {}),
        **({"sign": False} if a.no_sign else {}),
        "checkout": "runner", "created_at": store.now(), "wb_version": __version__})
    (task.dir / STARTING).unlink(missing_ok=True)
    task.set_status(phase="queued", round=1, round_for="start", reviews=0, auto_fixes=0, tools=0,
                    tok_in=0, tok_out=0, session=None, last="starting")
    spawn_runner(task)
    print(f"started {a.name}: {role} makes {n} {'image' if kind == 'image' else 'video' if kind == 'video' else 'clip'}(s) with {kind} engine "
          f"{engine} · branch {gitops.branch_name(a.name)} · base {base[:8]}")
    print(f"at review its notice names each candidate: wb accept {a.name} --pick <file> [--as <repo "
          f"path>] -m \"<subject>\" commits the one chosen (default assets/<file>)")
    if host:
        print(f"online: {host} makes them, and wb spend doesn't count what it costs: say what the "
              "service reported" + (", and ask the user before more (--candidates)" if studio.asks("spend")[0] else ""))
    if at := getattr(a, "after", None):
        print(f"note: held until {runner.clock(at)} (--after)")
        console.say("wb", "queued: held until its --after time", task=a.name, at=runner.clock(at))
    if store.caller_kind() in ("terminal", "other", "agy"):  # no host wakes either (_start's, 2026-12-02)
        print(f"next: wb wait {a.name}")


def _elsewhere(name: str, u: dict | None, repo: Path, stack: list[str]) -> str:
    """A suggested skill, and where it has worked so far when that was only other projects: one
    project's knowledge in the library shouldn't spread unnoticed."""
    seen = {r for r in (u or {}).get("repos") or () if r}
    if not seen or str(repo) in seen:
        return name
    kinds = {k for r in seen for k in router.row_stack({"repo": r})}
    other = f", {'/'.join(sorted(kinds))} work" if kinds and not kinds & set(stack) else ""
    return f"{name} (loaded so far only in {', '.join(sorted(Path(r).name for r in seen))}{other})"


def _spec_gaps(task: store.Task, gaps: list[str] | None) -> None:
    """What the spec missed, by Claude's own account (--spec-gap): a review round the spec cost,
    not the agent. Kept with the task, counted in results, and gathered as lessons."""
    if not gaps:
        return
    rnd = task.status.get("round", 1)
    task.set_status(spec_gaps=(task.status.get("spec_gaps") or [])
                    + [{"round": rnd, "text": g.strip()} for g in gaps])
    for g in gaps:
        task.event({"ts": store.now(), "round": rnd, "kind": "spec_gap", "text": g.strip()})


@one_at_a_time
def cmd_feedback(a):
    task = need(a.name)
    _no_agent(task, "wb feedback")  # #1652
    reap(task)
    _local_only_since(task)  # #1021
    st = task.status
    if st.get("phase") not in ("review", "stuck", "failed"):
        die(f"{a.name} is {st.get('phase')}; feedback goes to a task waiting for review")
    if why := _accepting(task):  # (#878)
        die(why)
    if runner_alive(task):
        die(f"{a.name}'s runner is still running")
    _need_worktree(task)
    _solo_gate(task)  # Orchestrator only (2026-12-07): no round of it while subagents are paused
    _opencode_again(task)
    text = a.text if a.text is not None else \
        read_text(a.message, "the feedback")
    if not text.strip():  # before anything is written: an empty one cost a round (the audit)
        die("the feedback is empty")
    shown = _task_images(task, getattr(a, "image", None))  # #1199
    rerun = " re-run the acceptance command and" if task.spec.get("test_cmd") else ""
    # after wb rewind (#1198): in the head paragraph, which lessons never read as an item
    back = st.get("rewound_to")
    reset = f" {REWOUND_LINE.format(back)}" if back else ""
    said = (f"{lessons.FEEDBACK_HEAD}{reset} Make exactly these changes, then{rerun} finish with a "
            "short summary:\n\n" + text.strip())
    # the old session remembers edits that are gone: a fresh one, handed the work as it is now
    fresh = a.fresh or bool(back and not a.keep_context)
    # Round n stopped before it reached the agent (its model couldn't load, the GPU server was
    # down, the API key gone): its prompt, wb next's step or the last review's feedback, was
    # never sent. Written as round n + 1 from the new text alone, the agent got "carry on" and
    # never the step, and a paid round and a review were spent on "files changed: (none)"
    # (#1180, 2026-11-24). So round n runs again, the text after its own prompt, as a note sent
    # before a round began goes with it (runner._early_notes); and no review is counted, for
    # nothing the agent did was reviewed.
    unsent = st.get("phase") != "review" and not runner.reached(task, st.get("round", 1)) \
        and task.round_dir(st.get("round", 1)).joinpath("prompt.md").is_file()
    n = st.get("round", 1) + (0 if unsent else 1)
    # after the text: the round's first request carries it (#1173), after round n's own prompt
    # when that runs again: the text alone passed, and the room refused the rerun's first
    # request at once, a spend wake for nothing (the merge of #1173 and #1180, 2026-11-24)
    own = store.round_prompt(task, n).read_text() + "\n\n" if unsent else ""
    _model_still_listed(task, own + said, True if fresh else False if a.keep_context else None,
                        len(shown))
    _spec_gaps(task, a.spec_gap)
    dropped = _stale_notes(task)
    if unsent:
        runner.add_to_round(task, n, said)
    else:
        task.round_dir(n).mkdir(parents=True, exist_ok=True)
        task.round_dir(n).joinpath("prompt.md").write_text(said, encoding="utf-8")
    # a stop that wasn't the step's (stopped_outside: an API provider's, the spend cap's, a reaped
    # runner's, a restart's, a model server's, an update's, a signal's, wb stop --all's): the
    # round it resumes is no review. Counted, the "carry on" the provider's stop notice advises
    # plus one real review read as two, and the step went badly, shrinking the model's slice
    # (#1153, #1260, 2026-11-24). drive clears `infra` at each round's start, so a task in review
    # never has it. Nor is the round after a skipped auto-fix whose remedy it is (status
    # `env_skip`: a tool the agent's environment lacked, a path the lane refused): it gives the
    # environment what it lacked, not the code a review, and counted, it plus one real review
    # made the step go badly too (#1257, 2026-11-24).
    outside = stopped_outside(st)
    resumed = bool(outside)
    env = st.get("env_skip")  # set only in review, so never with an unsent round
    # ... nor the round after a smaller step (status `step_note`, wb steer --step): the agent did
    # the part it was told, and the rest Claude sends now is the step's plan, not a correction;
    # counted, a step Claude shrank went badly for the model's slice (#1300, 2026-11-24). Unlike
    # an env skip it is the new ask round_asks stops at, and the step ends with it.
    step = bool(st.get("step_note")) and not (resumed or unsent or env)
    # ... and no review for round_asks either: it stopped at this round, so a later handover or
    # wb resume carried only "carry on" and dropped the review feedback the stop interrupted
    # (#1169, 2026-11-24). Unlinked otherwise: a feedback that died before its round was counted
    # leaves round n's directory for the next one. An unsent round run again (#1180) keeps its
    # own mark: its prompt is what it was, the new text only added after it.
    mark = task.round_dir(n) / runner.RESUMED
    if unsent:
        pass
    elif resumed or env:
        mark.touch()
    else:
        mark.unlink(missing_ok=True)
    reviews = st.get("reviews", 0) + (0 if resumed or unsent or env or step else 1)
    handled = store.now()  # everything before the new round; what its runner raises stays news
    # An unsent round keeps its own `context` unless a flag says otherwise: the runner clears it
    # only once the round starts, so wb resume's or wb next --fresh's "fresh" (or a handover's
    # "full") still stands. Cleared here, the "carry on" a failed notice advises ran the resume
    # in the old stuck session, its RESUME prompt claiming a fresh one, and the day cap priced a
    # fresh first request for a continued one (#1230, 2026-11-24). ``fresh``: --fresh, or a
    # rewind since the last round (#1198)
    if not unsent or fresh or a.keep_context:
        task.set_status(context="fresh" if fresh else "keep" if a.keep_context else None)
    gpu = _gpu_note(task)  # before the task looks live (REAP_GRACE): it may probe model servers
    pictures = _keep_images(task, shown, n)
    task.set_status(round=n, reviews=reviews, phase="queued",  # the pane: "resumed", not "feedback 0"
                    # an unsent round keeps its own (`next`: the pane's `step 2`)
                    # an infra stop's or an env skip's: no review counted, the pane's "resumed"
                    # (#1228, #1257), but never a self-review's green tree carried on: this round
                    # is Claude's ask, not the self-review's. Carried, a quit on the green tree
                    # (nothing set aside, no `rewound_to`) held the feedback round to it, and its
                    # failing tests set the asked change aside as the self-review's under a
                    # tests: PASS notice, which wb accept committed without (#1610, 2026-11-27);
                    # wb resume, the carry-on itself, still carries it
                    **({} if unsent else {"round_for": "feedback"} if not (resumed or env) else
                       {"round_for": "resume", "self_review_tree": None}),
                    **({"step_note": None} if step else {}),  # #1300
                    auto_fixes_total=st.get("auto_fixes_total", 0) + st.get("auto_fixes", 0),
                    auto_fixes=0, **pictures)
    _credit_turn(task)
    # what this feedback is counted as, and why: the size of its text, never the text
    console.detail("wb", "feedback round", task=a.name, round=n, reviews=reviews,
                   case="unsent" if unsent else "resumed" if resumed else "env" if env else "step" if step else "review",
                   infra=outside, context="fresh" if fresh else "keep" if a.keep_context else None,
                   text=console.size(text), images=len(shown), dropped=len(dropped))
    spawn_runner(task)
    _ack_all(task, upto=handled)
    if unsent:
        print(f"feedback sent to {a.name} (round {n}): after round {n}'s own prompt, which never "
              "reached the agent" + (f" ({outside})" if outside else "")
              + ", so no review round is counted")
    elif resumed:
        print(f"feedback sent to {a.name} (round {n}): it resumes after a stop that wasn't the "
              f"agent's ({outside}), so no review round is counted")
    elif env:
        print(f"feedback sent to {a.name} (round {n}): it follows a skipped auto-fix that wasn't "
              f"the code's ({env}), so no review round is counted")
    elif step:
        print(f"feedback sent to {a.name} (round {n}): it follows a smaller step (wb steer "
              "--step), so no review round is counted")
    else:
        print(f"feedback round {reviews} sent to {a.name} (round {n})"
              + (f", from round {back}'s files" if back else "")
              + ("  — that is past the usual 3 review rounds" if reviews > 3 else ""))
    _say(_images_line(pictures, n))
    _say(gpu)
    _say_dropped(dropped)
    _say(lessons.nudge(task))


# The next feedback's word on a rewind, in its head paragraph (#1198)
REWOUND_LINE = "Your files were reset to round {}'s state; the edits after it are gone."


def _tests_on(task: store.Task, rnd: int) -> str | None:
    """Round ``rnd``'s tests, from its tests.txt: they ran on the tree its review notice showed."""
    try:
        text = task.round_dir(rnd).joinpath("tests.txt").read_text(errors="replace")
    except OSError:
        return None
    code = next((line[len("exit: "):].strip() for line in text.splitlines()[:3]
                 if line.startswith("exit: ")), None)
    return None if code is None else "passed" if code == "0" else \
        "timed out" if code == "timeout" else f"failed (exit {code})"


def _drop_reviews(task: store.Task) -> None:
    """The step's review trees go (gitops.drop_reviews): at wb next, accept and discard (#1198)."""
    if (repo := gitops.repo_of(task.spec)).is_dir():
        gitops.drop_reviews(repo, task.name)
    if task.status.get("review_trees") is not None or task.status.get("rewound_to") is not None:
        task.set_status(review_trees=None, rewound_to=None)


def _round_key(key: str):
    """A review_trees key in round order: "2", "2h" (edits by hand on round 2, #1566), "10"."""
    m = re.match(r"\d+", key)
    return (int(m.group()) if m else 0, key)


def _hand_label(trees: dict, on) -> str:
    """The key edits by hand made on round ``on``'s files are kept as: "<N>h", then "<N>h2"
    when that holds other edits, kept too (#1566)."""
    m = re.match(r"\d+", str(on))
    label = base = f"{m.group() if m else on}h"
    k = 2
    while label in trees:
        label, k = f"{base}{k}", k + 1
    return label


@one_at_a_time
def cmd_rewind(a):
    """Put the worktree back to the tree an earlier review notice of this step showed (#1198)."""
    task = need(a.name)
    _no_agent(task, "wb rewind")  # #1652
    reap(task)
    st = task.status
    if st.get("phase") not in ("review", "stuck", "failed"):
        die(f"{a.name} is {st.get('phase')}; a rewind goes to a task waiting for review")
    if why := _accepting(task):  # (#878)
        die(why)
    if runner_alive(task):
        die(f"{a.name}'s runner is still running")
    _need_worktree(task)
    steps, wt, now_round = st.get("steps", 1), task.worktree, st.get("round", 1)
    trees = {k: v for k, v in (st.get("review_trees") or {}).items() if v.get("step") == steps}
    want = trees.get(str(a.round))
    if not want:
        have = ", ".join(sorted(trees, key=_round_key)) or "none yet"
        die(f"{a.name} has no review of round {a.round} in step {steps} (its reviewed rounds: "
            f"{have}; a rewind never goes back past wb next's commit)")
    if not gitops.has_tree(wt, want["tree"]):  # its ref deleted by hand, and gc pruned it
        die(f"round {a.round}'s tree is gone from the repo (its ref "
            f"{gitops.REVIEW_REF.format(a.name, a.round)} was deleted)")
    # the ignored files the agent wrote, as the runner's review trees hold them (#1259): without
    # them every rewind from a reviewed round said "your edits … kept nowhere" and named the
    # restored file "not as round N's" (the merge of 2.1 into main, 2026-11-25)
    ignored, caches = runner.ignored_to_commit(task), runner.run_caches(task)  # as the trees (#1593)
    try:
        now, now_left, now_keep = gitops.review_snapshot(wt, force=ignored, skip=caches)
    except (gitops.GitError, OSError) as e:
        die(f"can't read the worktree: {e}")
    saved = ""
    if now not in {v["tree"] for v in trees.values()} and str(now_round) not in trees:
        # a stuck or failed round's files, which no review showed: kept, so a rewind comes back
        trees[str(now_round)] = {"step": steps, "tree": now, "left": now_left, "keep": now_keep,
                                 "reviewed": False}
        gitops.keep_review(wt, a.name, now_round, now)
        saved = (f"\nround {now_round}'s files (not reviewed) are kept: wb rewind {a.name} "
                 f"{now_round} brings them back")
    elif now not in {v["tree"] for v in trees.values()}:
        # no round ran since (it would be a new round): edits by hand, in the stat above. Kept
        # as round "<N>h", N the round they were made on: they were undone and kept nowhere, so
        # a hand fix SKILL.md asks for, or the user's own in an editor, was lost to a rewind
        # asked to undo the agent's rounds (#1566, the bar loop of 2026-11-26)
        hand = _hand_label(trees, st.get("rewound_to") or now_round)
        trees[hand] = {"step": steps, "tree": now, "left": now_left, "keep": now_keep,
                       "reviewed": False, "hand": True}
        gitops.keep_review(wt, a.name, hand, now)
        saved = (f"\nyour edits since the last review are kept: wb rewind {a.name} {hand} "
                 "brings them back")
    task.set_status(review_trees=trees)
    if now == want["tree"]:
        print(f"{a.name}'s files are round {a.round}'s already")
        return
    try:
        done = gitops.restore_tree(wt, want["tree"], want.get("keep") or [], now=now,
                                   now_keep=now_keep, force=ignored, skip=caches)
    except (gitops.GitError, OSError) as e:
        die(f"the rewind stopped partway ({e}): wb rewind {a.name} {a.round} again")
    # the stat names no file left as it is: a grown file the tree has read as deleted (#1198)
    undone = gitops.git(wt, "diff", "--no-ext-diff", "--no-color", "--stat",
                        f"--stat-count={gitops.CHANGED_SHOWN}", want["tree"], now, "--", ".",
                        *(f":(exclude,literal){p}" for p in done["left"]), check=False).rstrip()
    # the next review's diff counts from here; the next round starts a fresh session (feedback)
    task.set_status(reviewed={"step": steps, "tree": want["tree"]},
                    rewound_to=int(a.round) if a.round.isdigit() else a.round, context="fresh")
    task.event({"ts": store.now(), "round": now_round, "kind": "rewound",
                "text": f"{_actor()} rewound the files to round {a.round}'s"})
    if console.verbose():  # tree ids and counts: no path of the work, no diff
        try:
            console.detail("wb", "rewound", task=a.name, to=a.round, step=steps, round=now_round, tree=want["tree"],
                           was_tree=now, kept=len(done.get("kept") or ()), left=len(done.get("left") or ()),
                           differs=len(done.get("differs") or ()), unignored=len(done.get("unignored") or ()),
                           saved=bool(saved))
        except Exception:
            pass
    _ack_all(task)
    print(f"rewound {a.name} to round {a.round}'s files (step {steps}); undone:\n{undone}")
    tests = _tests_on(task, a.round) if task.spec.get("test_cmd") else None
    if tests:
        print(f"round {a.round}'s tests on these files: {tests}")
    left = list(dict.fromkeys((want.get("left") or []) + now_left))
    left += gitops.brief([k for k in done["kept"] if not any(x.startswith(k) for x in left)])
    if left:
        print(f"left as they are, in no review snapshot: {', '.join(left)}")
    if done["unignored"]:  # a later round's .gitignore hid them; round N's doesn't (#1198)
        print(f"deleted, not in round {a.round}'s files (a later .gitignore hid them): "
              f"{', '.join(gitops.brief(done['unignored']))}")
    if done["differs"]:  # never said to match round N's: wb accept would take them as they are
        print(f"not as round {a.round}'s files, left as they are: "
              f"{', '.join(gitops.brief(done['differs']))}")
    if saved:
        print(saved.lstrip("\n"))
    force = "" if st.get("phase") == "review" else " --force"
    print(f"next: wb accept {a.name}{force} -m \"…\", or wb feedback {a.name} --text \"…\" (a fresh "
          "session unless --keep-context)")


@contextmanager
def _settle_proposals(task: store.Task, take: bool):
    """The agent's proposed instruction files (runner.proposals) are never committed as they are:
    --take-claude-md puts each over its file, else it is dropped. Around the commit, and undone
    when it fails: wb next dropped the proposal, then died on its commit, so a retry with
    --take-claude-md had nothing to take (#507, Claude's audit of 1.90). Said once it stands."""
    done, local = [], {}
    if take and (problem := runner.link_problem(task.worktree)):  # never over a link (#871)
        raise gitops.GitError(problem)
    if take:  # a file git ignores is in no commit: the checkout's own copy takes it (#506)
        for real, prop in runner.proposals(task.worktree):
            rel = real.relative_to(task.worktree)
            if not gitops.ignored(task.worktree, str(rel)):
                continue
            # a removed starting linked worktree: write over the live checkout's copy (#1912, 2026-12-08)
            mine = gitops.repo_of(task.spec) / rel
            if mine.is_symlink() or not mine.parent.is_dir() or not gitops.ignored(
                    mine.parent, mine.name):
                raise gitops.GitError(
                    f"git ignores {rel}, so no commit would hold the agent's proposal, and "
                    f"{mine} can't take it ({'a link' if mine.is_symlink() else 'not a local file'}"
                    f"): apply {prop} by hand, then accept without --take-claude-md")
            local[real] = mine
    try:
        for real, prop in runner.proposals(task.worktree):
            was = (("link", os.readlink(real)) if real.is_symlink() else
                   ("file", real.read_bytes()) if real.is_file() else None)
            done.append((real, prop, prop.read_bytes(), was))
            if take and real not in local:
                prop.replace(real)
            else:
                prop.unlink()
        yield
    except BaseException:
        for real, prop, data, was in reversed(done):
            prop.write_bytes(data)
            if take and real not in local:
                real.unlink(missing_ok=True)
                if was and was[0] == "link":
                    os.symlink(was[1], real)
                elif was:
                    real.write_bytes(was[1])
        raise
    for real, _, data, _ in done:
        rel = real.relative_to(task.worktree)
        if real in local:  # the commit stands: now the checkout's copy, which no commit holds
            tmp = local[real].with_name(f".{local[real].name}.wb-{os.getpid()}")
            tmp.write_bytes(data)
            if local[real].exists():
                shutil.copymode(local[real], tmp)
            tmp.replace(local[real])
            print(f"took the agent's proposed {rel}: written over {local[real]} (gitignored, "
                  "so in no commit)")
            # a file of the user's own checkout written over: its path, never what it says
            console.say("wb", "took the agent's proposed instructions: written over the checkout's own copy",
                        task=task.name, file=str(rel), at=console.where(local[real]))
        else:
            print(f"took the agent's proposed {rel}" if take else
                  f"dropped the agent's proposed {rel} (--take-claude-md takes it)")
            (console.say if take else console.detail)(
                "wb", "took the agent's proposed instructions into the commit" if take
                else "dropped the agent's proposed instructions", task=task.name, file=str(rel))


@one_at_a_time
def cmd_next(a):
    """Commit the approved step on the task's branch and give the same agent the next one: same
    worktree, same session (so it keeps what it has read), unless it is full or --fresh."""
    task = need(a.name)
    _no_agent(task, "wb next")  # #1652
    reap(task)
    _local_only_since(task)  # #1021
    spec, st = task.spec, task.status
    if spec.get("report"):  # #1278: no diff, so no step to commit
        die(f"{a.name} is a report task: it has no next step (wb feedback asks it again, wb accept "
            "keeps its result)")
    if st.get("phase") != "review":
        die(f"{a.name} is {st.get('phase')}; wb next follows an approved step under review")
    if why := _accepting(task):  # (#878)
        die(why)
    handed = _skill_names(a.skill) if a.skill else None
    if handed is not None:
        _not_mine(task)
    if runner_alive(task):
        die(f"{a.name}'s runner is still running")
    _need_worktree(task)
    _solo_gate(task)  # Orchestrator only (2026-12-07): no round of it while subagents are paused
    _opencode_again(task)
    step = st.get("steps", 1)
    try:  # read before anything is committed: a bad path must leave the step as it was
        nxt = read_text(a.spec, "the next step's spec")
    except OSError as e:
        die(f"can't read the next step's spec: {e}")
    if not nxt.strip():
        die("the next step's spec is empty")
    shown = _task_images(task, getattr(a, "image", None))  # #1199: before the commit
    if a.test:  # before the commit, as wb start refuses it (#1271)
        _snap_test(a.test, f"wb allow {a.name} --path '*' first",
                   off="*" in context.lane_paths(task),
                   kept=privacy.local_only_place("*") if runner.api_task(task) else None)
    # after the spec, before the commit: the step's first request carries the session's context
    # and the spec with the protocol (#1173)
    fresh = a.fresh or bool(st.get("rewound_to"))  # the session remembers edits rewound away
    _model_still_listed(task, nxt + protocol_for(spec), True if fresh else None, len(shown))
    commit = _step_landed(task, step)
    measured = results.step(task, landed=True, gaps=a.spec_gap)
    if not commit:
        msg = f"{a.message}\n\nWorkbench-Task: {a.name} (step {step})\nOpenCode-Session: {st.get('session')}"
        try:
            with _settle_proposals(task, a.take_claude_md):
                # a step that changed nothing advances with no commit: it died on "nothing to
                # commit" and the task stayed on the step (#507, Claude's audit of 1.90)
                # Claude's too (#1179), and the agent's shell's (#1210)
                wrote = runner.accept_writes(task)
                left = _left_out(task, wrote, a.include)
                if _to_commit(task, wrote):
                    commit = gitops.commit_all(task.worktree, msg, a.include, _signed(spec, a), wrote,
                                               left, dropped := [])
                    if dropped:  # a test run's __pycache__, said (#1580)
                        print(gitops.run_caches_line(dropped))
                if left:  # still in the worktree, for a later commit (#1179's review)
                    print(gitops.left_out_line(left, task.worktree))
        except gitops.GitError as e:
            # the record never says the commit's -m, nor another commit's subject (console.py)
            die(str(e), said=_log_why(e, [msg, a.message]))
    # the step's commit on the task's branch, which the command's record cannot name
    console.say("wb", "step committed" if commit else "step had no changes: nothing committed", task=a.name,
                step=step, commit=commit)
    _spec_gaps(task, a.spec_gap)  # after the commit: a retry after a failed one counts them once
    dropped = _stale_notes(task)
    if a.test is not None and not spec.get("report"):  # the repo's standing one first (#1295 P2)
        # a removed starting linked worktree: match commands.json via the main checkout (#1912, 2026-12-08)
        repo = gitops.repo_of(spec)
        a.test = context.with_repo_test(context.repo_conf(repo, spec.get("subdir")).get("test"),
                                        a.test, context.repo_test_at(repo, spec.get("subdir")))
    if a.allow or a.test:
        exact, tools = context.test_allowances(a.test)
        context.grant(task, "allow", [p.strip() for p in a.allow or [] if p.strip()] + exact)
        context.grant(task, "test_tools", tools)
    if a.test is not None:  # the one change to task.json after start
        store.write_json(task.dir / "task.json", {**spec, "test_cmd": a.test})
    test = a.test if a.test is not None else spec.get("test_cmd")
    used = ask_mcp.used(task) if "asks" in st else sum(  # the budget is the task's: what's left
        1 for p in (task.dir / "ask").glob("*.json") if not ask_mcp._permission(store.read_json(p, {})))
    budget = max(0, spec.get("ask_budget", 0) - used)
    n = st.get("round", 1) + 1
    task.round_dir(n).mkdir(parents=True, exist_ok=True)
    task.round_dir(n).joinpath("prompt.md").write_text(
        f"Step {step} of this task is done and committed ({commit or 'no changes to commit'}). "
        # after a rewind or a self-review's set-aside (#1610): its edits are in no commit
        + (f"{REWOUND_LINE.format(st['rewound_to'])} " if st.get("rewound_to") else "")
        + "The next step:\n\n"
        + nxt.rstrip()
        + protocol_for(spec).format(branch=spec["branch"], test_line=test_line(test), budget=budget,
                                    schema=context.rules_dir(task) / SCHEMA_FILE,
                          experiment_protocol=context.experiment_protocol(task),
                          spec=task.round_dir(n) / "prompt.md"),
        encoding="utf-8")
    handled = store.now()
    # the next step's comparison base, whether this step committed or not: found by its trailer
    # alone, a step with no changes left the following one with none, and wb verify and wb shot
    # refused it (#652, Claude's and Codex's audits)
    approved = gitops.git(task.worktree, "rev-parse", "HEAD").strip()
    # the step's own active work and progress checks start here: set against a step's typical
    # length, the chain's total put step 2 past it in its first minutes (#815)
    advance = dict(round=n, round_for="next", steps=step + 1, step_round=n, reviews=0, step_base=approved,
                   step_note=None,  # a smaller step's note held only the step it came in (#1300)
                   step_active_s=st.get("active_s") or 0, progress_checks=0,
                   step_sizes=(st.get("step_sizes") or []) + [measured],
                   step_tests={**(st.get("step_tests") or {}), str(step + 1): test},  # #941
                   context="fresh" if fresh else None, review_trees=None, rewound_to=None,
                   auto_fixes_total=st.get("auto_fixes_total", 0) + st.get("auto_fixes", 0),
                   auto_fixes=0, phase="queued", last=f"step {step} " + (
                       "committed" if commit else "had no changes") + "; next step queued",
                   **({} if handed is None else dict(
                       skills=handed, skills_ever=_union(st.get("skills_ever"), handed),
                       skills_rev={**(st.get("skills_rev") or {}), **skills.revs(handed)})))
    # The slow part first, the step's whole advance then in one status write right before the
    # runner: fresh_reason exports the session (up to 30 s), and a task queued with no runner
    # that long was reaped as dead (the 0.90 review); written before it, the counters moved
    # while the phase stayed review, and an interrupt there left step 2 sent to no runner, a
    # retry dying on "nothing to commit" and accept closing the task on step 1 (#191, the
    # 2026-11-19 audit). Interrupted before the write, a retry advances from the step's commit.
    began = _STOPWATCH()
    why = runner.fresh_reason(task, {**task.status, **advance})
    console.detail("wb", "next step's session decided", task=a.name, step=step + 1, fresh=bool(why),
                   why=console.foreign(why, 120) or None, ms=int((_STOPWATCH() - began) * 1000))
    gpu = _gpu_note(task)
    advance.update(_keep_images(task, shown, n))
    task.set_status(**advance)
    gitops.drop_reviews(task.worktree, a.name)  # a rewind never crosses the step's commit (#1198)
    task.event({"ts": store.now(), "round": n, "kind": "next_step",
                "text": f"step {step} " + (f"committed as {commit}" if commit else
                                           "had no changes") + "; next step sent"})
    spawn_runner(task)
    _ack_all(task, upto=handled)
    print(f"step {step} of {a.name} " + (f"committed as {commit}" if commit else "had no changes")
          + f"; step {step + 1} sent "
          + (f"to a fresh session ({why})" if why else "to the same session"))
    _say(_images_line(advance, n))
    _say(gpu)
    _say_dropped(dropped)
    _say(lessons.nudge(task))


def _to_commit(task: store.Task, wrote=()) -> bool:
    """Whether the worktree holds something since its last commit that wb next or wb accept
    commits, or must refuse to (gitops.commit_all): git's changes, the ignored files the agent or
    Claude wrote (``wrote``), and edits in a filled submodule, which git status can't see (the
    gitlink hides them). Without those, once a wb next had committed a step, a step whose only
    change was in a submodule "had no changes", and wb accept exited 0 and removed the worktree,
    edit and all: #419's refusal only fired with something else to commit (#1307, 2026-11-24)."""
    # a run's caches alone aren't: commit_all leaves them out (#1580), so a step whose only
    # change was a test run's __pycache__ died on "nothing to commit"
    caches = gitops.run_caches(task.worktree, wrote) if task.worktree.is_dir() else []
    return bool(gitops.changed(task.worktree, caches) or gitops.ignored_files(task.worktree, wrote)
                or gitops.submodule_edits(task.worktree))


def _step_landed(task: store.Task, step: int) -> str | None:
    """The commit an interrupted wb next made for this step before it recorded the next one: the
    worktree's tip carries the step's trailer and nothing has changed since. A retry then
    advances from it once; it died on "nothing to commit" (the 2026-11-18 audit, #85)."""
    try:
        body = gitops.git(task.worktree, "log", "-1", "--format=%B", "HEAD")
        if (f"Workbench-Task: {task.name} (step {step})" not in body.splitlines()
                or _to_commit(task, runner.accept_writes(task))):
            return None
        return gitops.git(task.worktree, "rev-parse", "--short", "HEAD").strip()
    except gitops.GitError:
        return None


def cmd_answer(a):
    task = need(a.name)
    qid = a.id or task.status.get("asking")
    if not qid:
        die(f"{a.name} has no open question")
    if not ask_mcp.QID.match(qid) or not (task.dir / "ask" / f"{qid}.json").exists():
        die(f"no question {qid} in {a.name}")
    if not ask_mcp.is_open(task, qid):  # an answer to it would say "answered" to nobody (the 0.90 review)
        die(f"{qid} is closed: answered, or the agent stopped waiting for it")
    text = a.text if a.text is not None else Path(a.file).read_text(encoding="utf-8")
    if not text.strip():  # the question stays open: an empty answer unblocked the agent (the audit)
        die("the answer is empty")
    if why := ask_mcp.too_long(text):  # the server would never read it (#605)
        die(f"{why} ({task.worktree})")
    handled = store.now()  # the question; a newer notice, raised after the answer, stays news
    # whole, never through a link in the lane, and only while still open: another answer or the
    # runner's NO_ANSWER may have landed since the check above (#938)
    if not ask_mcp.answer_once(task, qid, text):
        die(f"{qid} was already answered (or closed with NO_ANSWER)")
    if (task.status.get("asks") or {}).get(qid) == "q":  # what the Stats tab may call answered:
        # here, outside the lane (an answer file the agent could write itself), never a NO_ANSWER (#562)
        task.set_status(answered=sorted({*(task.status.get("answered") or []), qid}))
    _ack_all(task, upto=handled)
    print(f"answered {a.name}/{qid}")


def _ack_file(task):
    return task.dir / "acked"


_write_ack = store.write_ack  # the runner writes one too (a shutdown's batch, #544)


def _acked(task):
    try:
        return float(_ack_file(task).read_text() or 0)
    except (OSError, ValueError):  # none yet, or garbled: nothing acknowledged
        return 0.0


def _ack_all(task, upto: float | None = None):
    """Claude acted on the task: whatever it was notified about so far is handled, except news
    still true now. A note or a diff run seconds after the task failed must not swallow the
    failure notice Claude hasn't seen: the mark stops just short of it. A command that handles
    the news itself (answer, feedback, next, resume) passes `upto`, the moment it acted: all
    before it is handled, even news still true then (an answered question once came back from
    wb wait, the 2026-11-16 audit), and what its runner raises after it isn't; but the mark still
    stops short of another question still open (answer and allow write their answer first, so
    theirs isn't): answering the first of two acknowledged the second's notice before anything
    delivered it, and the agent waited out the ask timeout (the 0.90 review). Read and written
    under the ack lock claim_ack takes, and never lowered: unlocked, a claim made between the
    read and the write (the mod's `wb ack` of a question) was written over with a lower mark,
    and the same notice was delivered again (#786)."""
    with store.locked(store.task_lock(task.name, "ack")):
        acked = _acked(task)
        phase = task.status.get("phase")
        if upto is None:
            news = "question" if phase == "asking" else "checkin" if phase in LIVE else phase
            pending = [r["ts"] for r in store.notices()
                       if r["task"] == task.name and r["kind"] == news and r["ts"] > acked]
            upto = min(pending) - 0.001 if pending else store.now()
        elif phase == "asking":  # not in review: a question from an older round is closed by then
            still = [r["ts"] for r in store.notices()
                     if r["task"] == task.name and r["kind"] == "question" and r["ts"] > acked
                     and ask_mcp.is_open(task, str(r.get("id") or ""))]
            upto = min([upto, *(ts - 0.001 for ts in still)])
        _write_ack(task, max(acked, upto))  # acked as read under the lock: never lower


def release_ack(task, back: float, mine: float) -> bool:
    """The mod's rollback of a wake the engine dropped or refused (`wb ack <task> <back> --if
    <mine>`): the mark goes back to ``back`` only while it is still ``mine``, the value that
    session set, under the ack lock. Its unconditional write put the old mark back over a notice
    another session or wb wait had claimed since, which was then delivered twice (#786)."""
    with store.locked(store.task_lock(task.name, "ack")):
        if _acked(task) != mine:
            return False
        _write_ack(task, back)
        return True


def claim_ack(task, ts: float) -> bool:
    """Move task's `acked` mark up to ts, unless it is there already: a compare-and-set under the
    task's ack lock, shared by wb wait and the mod (`wb ack`), so one notice is taken once. Each
    read `acked`, then wrote it, and two sessions woken by one `wb events` line both delivered it
    (#687, #696). False: someone took it first."""
    with store.locked(store.task_lock(task.name, "ack")):
        if _acked(task) >= ts:
            return False
        _write_ack(task, ts)
        return True


def cmd_ack(a):
    """The mod's acknowledgement before a wake (claim_ack): exit 3 when another session or a
    wb wait took this notice first."""
    if getattr(a, "run", False):
        return runs.cmd_ack(a)
    task = need(a.name)
    if a.if_ts is not None:  # a rollback: only over this session's own mark (#786)
        if not release_ack(task, a.ts, a.if_ts):
            die(f"{a.name}: acknowledged since", 3)
        print(f"released {a.name}")
        return
    if not claim_ack(task, a.ts):
        die(f"{a.name}: already acknowledged", 3)
    print(f"acknowledged {a.name}")


def cmd_adopt(a):
    """The mod's claim of a task whose Claude Code process is gone (#687): under the task's command
    lock, task.json's `session`, `claude_pid`, `claude_start` and `claude_machine` (#922) become
    the claimer's, so the first
    session to claim it owns it and the others drop it. Nothing recorded it: once the process that
    ran `wb start` ended, every live session near the task, and the one resumed with `claude
    --resume`, owned it for good, and both woke for its review. The resumed session (its id is the
    task's `session`) stamps its new process the same way. Refused (exit 1) while the recorded
    process lives and isn't the claimer. From an OpenCode driver (#1309): `_adopt_opencode`."""
    if a.pid is None and store.caller_kind() in ("opencode", "agy"):
        return _adopt_opencode(a)
    if not a.session:  # argparse's own words: required under Claude Code, as before #1309
        die("wb adopt: the following arguments are required: --session", 2)
    task = need(a.name)
    pid = a.pid or (int(p) if (p := os.environ.get("CLAUDE_PID", "")).isdigit() else os.getppid())
    start = models._started(pid)
    if pid <= 1 or not models._alive(pid, start):
        die(f"pid {pid} is no running process to give {a.name} to")
    with store.locked(runner.lock_file(a.name, "cmd")):
        spec = dict(task.spec)
        old = spec.get("claude_pid")
        if old == pid and spec.get("claude_start") == start and spec.get("session") in a.session:
            print(f"{a.name} is this session's already")
            return
        if not spec.get("session"):
            die(f"{a.name} records no session: it goes by directory")
        if why := _fenced(a.name, spec, a.session) or _headless_refusal(a.name, spec):
            die(why)
        if (drv := store.driver_of(spec)) in ("opencode", "agy"):  # an OpenCode or Antigravity session's (#1309, #1976)
            if not _owner_gone(spec):
                who = "OpenCode" if drv == "opencode" else "Antigravity"
                die(f"{a.name} belongs to an {who} session ({spec['session']}) not known to be gone")
            spec.pop("driver")
        elif not _gone(old, spec.get("claude_start"), spec.get("claude_machine")):
            die(f"{a.name} belongs to a live Claude Code session (pid {old}"
                + (" on another machine" if store.elsewhere({"machine": spec.get("claude_machine")})
                   else "") + ")")
        if spec.get("session") not in a.session:
            spec["session"] = a.session[0]
        spec.update(claude_pid=pid, claude_start=start, claude_machine=store.machine())
        store.write_json(task.dir / "task.json", spec)
    # only here, once the task really moved: the mod asks again and again, and "already" is no news
    console.say("wb", "adopted: the task is this session's now", task=a.name, driver="claude",
                session=spec.get("session"), pid=pid, was_pid=old)
    print(f"adopted {a.name}")


def _adopt_opencode(a):
    """`wb adopt <task>` from an OpenCode or Antigravity driver's tool or shell (#1309, #1977): the
    task becomes this session's (`--session`, else OPENCODE_SESSION_ID / store.agy_session()):
    task.json `session` and `driver` (store.driver_record for OpenCode, `{"tool": "agy",
    "machine": ...}` for Antigravity), a Claude Code task's `claude_pid`, `claude_start` and
    `claude_machine` dropped. Refused (exit 1) while the recorded owner may live: an OpenCode
    session not `gone` by the heartbeat (store.driver_state), a Claude Code process not gone
    (`_gone`). Unlike the directory rule, it takes a task across drivers: a user who moves a
    project between drivers hands its tasks over with it."""
    kind = store.caller_kind()
    sid = (a.session or [store.agy_session() if kind == "agy" else store.opencode_session()])[0]
    if not store.SESSION_RE.fullmatch(sid or ""):
        who = "Antigravity" if kind == "agy" else "OpenCode"
        die(f"wb adopt: no {who} session to give the task to (--session ID)")
    task = need(a.name)
    with store.locked(runner.lock_file(a.name, "cmd")):
        spec = dict(task.spec)
        if spec.get("session") == sid and store.driver_of(spec) == kind:
            print(f"{a.name} is this session's already")
            return
        if not spec.get("session"):
            die(f"{a.name} records no session: it goes by directory")
        if why := _fenced(a.name, spec, [sid]) or _headless_refusal(a.name, spec):
            die(why)
        if not _owner_gone(spec):
            if (drv := store.driver_of(spec)) in ("opencode", "agy"):
                who = "OpenCode" if drv == "opencode" else "Antigravity"
                die(f"{a.name} belongs to an {who} session ({spec['session']}) not known to be gone")
            pid = spec.get("claude_pid")  # none recorded: unknown, not gone, as _gone says
            die(f"{a.name} belongs to a Claude Code session not known to be gone (no pid recorded)"
                if pid is None else f"{a.name} belongs to a live Claude Code session (pid {pid})")
        for k in ("claude_pid", "claude_start", "claude_machine"):
            spec.pop(k, None)
        drv = {"tool": "agy", "machine": store.machine()} if kind == "agy" else store.driver_record(sid)
        spec.update(session=sid, driver=drv)
        store.write_json(task.dir / "task.json", spec)
    console.say("wb", "adopted: the task is this session's now", task=a.name, driver=kind, session=sid)
    print(f"adopted {a.name}")


def _oldest_open(task: store.Task, rows: list[dict]) -> str | None:
    """The id of the task's oldest question still open, by its notice: the one a wait delivers
    next. status.asking lags an answer until the runner's next tick (the 0.90 review)."""
    asked = [r for r in rows if r["task"] == task.name and r["kind"] == "question" and r.get("id")
             and ask_mcp.is_open(task, str(r["id"]))]
    return min(asked, key=lambda r: r["ts"])["id"] if asked else None


def _stale(row, st: dict, oldest: str | None = None) -> bool:
    """A notice no longer true, as the mod judges it: a review, stuck or failed notice for a task
    since sent back, resumed or closed, a question no longer asked, a check-in for a task no
    longer running. Of the questions, only the oldest still open (`oldest`, _oldest_open) is
    news: oldest first, as the runner's status.asking orders them, but judged by the answer
    files, so the second of two is delivered once the first is answered, not the first again
    (the 0.90 review). An old notice without an id stands for whatever is asked."""
    phase = st.get("phase")
    if row["kind"] in ("review", "stuck", "failed"):
        return phase != row["kind"]
    if row["kind"] == "question":
        return phase != "asking" or ("id" in row and row["id"] != oldest)
    if row["kind"] == "checkin":
        return phase not in ("queued", "running", "testing")
    return False


def cmd_wait(a):
    """Block until a task (or any task) raises a notification nobody has acknowledged yet."""
    deadline = time.time() + a.timeout if a.timeout else None
    path = store.home() / "notify.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    if a.name and not store.Task(a.name).exists and runs.Run(a.name).exists:
        return _wait_run(a, deadline)
    watcher = Watcher(store.home(), *([need(a.name).dir] if a.name else []))
    if a.name and (a.repo or a.session or a.all_sessions or getattr(a, "backlog", None)):
        die("--repo, --session, --all-sessions and --backlog go with a bare wb wait")
    batch = getattr(a, "backlog", None)  # one batch's tasks alone: a scheduled run's (#1204)
    where, sessions, kind = (None, None, None) if a.name or batch else _caller(a)
    while True:
        for t in [need(a.name)] if a.name else store.all_tasks():
            if t.status.get("phase") in LIVE:
                reap(t)  # a dead runner's task becomes failed, with the notice this wait delivers
        if not a.name and not batch:  # a run's notice (#1278), the caller's runs only
            scope = {r.name for r in runs._runs_in_scope(a)}
            for n in scope:
                runs.reap(runs.Run(n))
            if row := runs.due(None, scope):
                print(runs.wait_line(row))
                return
        rows = store.notices()
        # a bare wait takes only the caller's tasks (_caller): one in another session's terminal
        # acknowledged a notice its owner's mod then never woke for (#696)
        theirs = ({t.name for t in store.all_tasks() if t.spec.get("backlog") != batch} if batch
                  else set() if a.name or not (where or sessions) else {
                      t.name for t in _scope(store.all_tasks(), where, sessions, kind)[1]})
        for row in reversed(rows):
            if a.name and row["task"] != a.name or row["task"] in theirs:
                continue
            task = store.Task(row["task"])
            if not task.exists or _stale(row, task.status, _oldest_open(task, rows)
                                         if row["kind"] == "question" else None):
                continue  # its directory removed by hand, or no longer true
            # taken under the ack lock: two waits (or a wait and the mod) both printed it (#696)
            if row["ts"] > _acked(task) and claim_ack(task, row["ts"]):
                # the notice's kind and task, never its text (a review's carries the diff)
                console.detail("wb", "wait delivered a notice", task=row["task"], kind=row["kind"])
                print(f"[{row['kind']}] {row['task']}\n{row.get('text', '')}")
                return
        if a.name:
            task = need(a.name)
            st = task.status
            phase = st.get("phase")
            if phase in store.CLOSED:
                die(f"{a.name} is closed", 2)
            # Already waiting on Claude, its notice taken by the mod or another waiter: say so
            # now rather than block until a notice that will never come. A task stopped or taken
            # over by hand has none at all (the 2026-11-16 audit: a wait on it blocked forever).
            if phase in store.NEEDS_CLAUDE and (phase == "asking" or not runner_alive(task)):
                want = "question" if phase == "asking" else phase
                mine = [r for r in rows if r["task"] == a.name and r["kind"] == want
                        and not _stale(r, st, _oldest_open(task, rows))
                        and r.get("round", st.get("round")) == st.get("round")]
                if mine:
                    print(f"[{want}] {a.name} (already delivered once)\n{mine[-1].get('text', '')}")
                    return
                if phase == "failed" and st.get("last") == RUNNER_DIED \
                        and time.time() - (st.get("updated_at") or 0) < 10 \
                        and not (deadline and time.time() > deadline):
                    # another wb is reaping it (reap writes the phase, then sweeps, then the
                    # notice): said "no notice", and the notice came again on the next wait (the
                    # 0.90 review). Bounded: a reaper killed meanwhile ends in "no notice".
                    watcher.wait(1.0)
                    continue
                if phase != "asking":  # a question always has its notice, which carries its id
                    print(f"[{phase}] {a.name} (no notice: {st.get('last') or phase})")
                    return
        elif batch and (left := _batch_left(batch)):
            die(f"nothing left running in backlog {batch}: {left} wait on you; the batch is done"
                + (", the held left for the morning" if "(held for the user:" in left else ""), 2)
        elif not any(t.status.get("phase") not in store.CLOSED and t.name not in theirs
                     for t in store.all_tasks()) and (batch or not any(
                         r.open() for r in runs._runs_in_scope(a))):
            die("no open tasks to wait for (wb status --all)"
                + (f" in backlog {batch}" if batch else
                   " in this session (--all-sessions waits on every session's)" if theirs else ""), 2)
        if deadline and time.time() > deadline:
            if batch:  # what still goes on, never "timed out" while it does (#1622, 2026-11-27)
                going = ", ".join(f"{t.name} ({t.status.get('phase')})" for t in store.all_tasks()
                                  if t.spec.get("backlog") == batch and t.status.get("phase") not in store.CLOSED)
                die(f"still going in backlog {batch}: {going}; wb wait --backlog {batch} again", 2)
            die("timed out waiting", 2)
        # woken by the change itself; the minute bound re-checks the runner is alive
        watcher.wait(min(60.0, deadline - time.time()) if deadline else 60.0)


def _batch_left(batch: str) -> str:
    """The open tasks of backlog ``batch`` ("bl2 (review), bl3 (stuck)") when each waits on
    Claude with no runner, every notice of theirs claimed by then (wb wait prints an unclaimed one
    first), else "": none queued (--after too), running, testing or asking. The batch is done,
    what is left for the morning. Review, stuck and failed aren't CLOSED, so a task left in
    review with `wb note`, as driving.md says, kept the fire's `wb wait --backlog` saying "timed
    out" every 280 s, a paid turn each, until FIRE_HOURS stopped it with no summary posted (#1613,
    bar loop #1030 round 6, M4, 2026-11-27). A task queued with infra `spend` (runner._cap_wait's,
    _agents_wait's: behind the day cap or the Agents switch, which only the user, or midnight for
    the cap, lifts) is held for the user, its live runner and all: such a batch never ended, and
    headless Claude waited out its 12 h (#1622, bar loop #1030 round 7, M4, 2026-11-27)."""
    open_ = [t for t in store.all_tasks() if t.spec.get("backlog") == batch
             and t.status.get("phase") not in store.CLOSED]
    if not open_ or any(not _held_for_user(t) and (t.status.get("phase") not in ("review", "stuck", "failed")
                                          or runner_alive(t))
                        # another wb reaping it writes the phase before the notice (as cmd_wait's
                        # named wait, the 0.90 review)
                        or t.status.get("last") == RUNNER_DIED
                        and time.time() - (t.status.get("updated_at") or 0) < 10
                        for t in open_):
        return ""
    return ", ".join(f"{t.name} (held for the user: {why})" if (why := _held_for_user(t))
                     else f"{t.name} ({t.status['phase']})" for t in open_)


def _held_for_user(t: store.Task) -> str:
    """Why ``t`` is queued behind a stop only the user (or the cap's midnight) lifts, its status
    last's first clause ("the day's API spend cap is reached: …"), else ""."""
    st = t.status
    if st.get("phase") != "queued" or st.get("infra") != runner.SPEND:
        return ""
    return str(st.get("last") or "").removeprefix("waiting: ").split("; ")[0] or "waiting"


def _wait_run(a, deadline) -> None:
    """wb wait <run> (#1278): its next notice, claimed; exit 2 once it is closed or times out."""
    run = runs.Run(a.name)
    watcher = Watcher(store.home(), run.dir)
    while True:
        runs.reap(run)
        if row := runs.due(a.name):
            print(runs.wait_line(row))
            return
        phase = run.status.get("phase")
        if phase == "closed":
            die(f"run {a.name} is closed", 2)
        if phase not in runs.OPEN:
            print(f"[{phase}] run {a.name} (already delivered once)\n{run.status.get('why') or ''}")
            return
        if deadline and time.time() > deadline:
            die("timed out waiting", 2)
        watcher.wait(min(60.0, deadline - time.time()) if deadline else 60.0)


def cmd_watch(a):
    """The live conversation between Claude and the agent: for a person, in a terminal."""
    if a.name:
        task = need(a.name)
        if door.is_door(task):  # its agent's words are its sandbox's (2026-12-07)
            door.refuse(task, "wb watch")
    else:
        # not a wb bench replay, as wb status leaves them out: a bare watch followed one (#555);
        # nor a door task, whose agent's words are its sandbox's (2026-12-07)
        tasks = sorted((t for t in store.all_tasks() if not t.spec.get("bench") and not door.is_door(t)),
                       key=lambda t: t.status.get("updated_at") or 0)
        live = [t for t in tasks if t.status.get("phase") not in store.CLOSED]
        if not tasks:
            die("no tasks yet")
        task = (live or tasks)[-1]
    if a.export:  # the OpenCode plugin's child sessions (#1331): the messages, one JSON object
        print(json.dumps({"task": task.name, **transcript.exports(task)}, ensure_ascii=False))
        return
    try:
        transcript.follow(task, verbose=a.verbose, once=a.once or a.json, as_json=a.json,
                          color=False if a.no_color else None, last=a.last if a.json else 0,
                          reap=reap)
    except KeyboardInterrupt:
        print()
    except BrokenPipeError:  # piped into head/less and the reader quit
        sys.stdout = open(os.devnull, "w")


def _gone(pid, start=None, machine=None) -> bool:
    """Whether the Claude Code process a task recorded (task.json `claude_pid`) has exited. One we
    can't signal isn't it either: it ran as this user. Nor is one that started at another time
    than `claude_start` says: the pid was recycled, and a new `claude` in the project never
    adopted the task (#532). Unknown (no pid) is not gone, nor is one of another machine
    (`claude_machine`): its pid means nothing here, and on a shared state directory each
    machine's session adopted the other's tasks, back and forth (#922, as store.elsewhere, #849)."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if isinstance(machine, str) and machine and machine != store.machine():
        return False
    return not models._alive(pid, start if isinstance(start, str) else None)


def _owner_gone(spec: dict) -> bool:
    """Whether the driver session a task records is gone, so the directory rule may hand it on:
    a Claude Code task's process (`_gone`), an OpenCode task's session by its store's heartbeat
    (store.driver_state: only `gone`, never `unknown`, #1309), or a scheduled fire's session
    (`driver.headless`, #1699) once that fire's process has exited: a beat lists every session of
    its store, the fire's too, so `live` says nothing of one nobody drives (_headless_fire)."""
    if _fenced("", spec):  # a headless conversation wb still runs is its owner (#1748)
        return False
    if (drv := store.driver_of(spec)) in ("opencode", "agy"):  # against the store/host it recorded, never another's
        d = spec.get("driver")
        fire = d.get("headless") if isinstance(d, dict) else None
        if isinstance(fire, dict) and _gone(fire.get("pid"), fire.get("start"), d.get("machine")):
            return True
        return drv == "opencode" and store.driver_state(spec.get("session"), d) == "gone"
    return _gone(spec.get("claude_pid"), spec.get("claude_start"), spec.get("claude_machine"))


def _scope(tasks, where, sessions=None, kind=None):
    """The tasks of one Claude Code session, as the mod names it: `sessions` (`--session`, every
    id its process has had: /clear starts another) and `where` (`--repo`, its directory). A task
    `wb start` recorded a session for (task.json `session`) is that session's, wherever it ran;
    once the Claude Code process it ran in is gone (`claude_pid`, `_gone`), the directory rule
    claims it too, so a new process in the project adopts the old one's tasks (the 0.90 review:
    after a crash or an update, plain `claude` in the same repo was woken for none of them, and
    its quit left them running for nobody). One without a session (started by hand, or before
    0.90), or with no `sessions` given (by hand), goes by directory: its `repo` is `where`
    or inside it, or `where` is inside the task's spot (its package, repo/subdir; else its `cwd`
    inside the repo; else the repo, #695), or its `cwd` (where wb start ran) is `where` or inside it. A session
    in the home directory or / claims none by directory, but for a gone session's task whose
    `cwd` is exactly there (#1403). A task with neither key is everyone's.
    The others belong to another session, which its mod wakes and its quit commands stop (the
    2026-11-16 audit: two projects at once, one session's /workbench-quit stopped the other's
    agents; the 0.90 review: a task started from ~ belonged to every session under it, and one
    started after a `cd` elsewhere to none). ``kind``: the driver the sessions are (`claude` when
    None, as the mod's; `opencode`, #1309): a task of the other driver's is never claimed by
    directory, only by its own id, so the Claude Code mod and an OpenCode session never take each
    other's tasks, the gone ones included (`wb adopt` hands one across). Returns (mine, others)."""
    if not where and not sessions:
        return list(tasks), []
    if ht := _headless_scope():  # a conversation wb runs for an agent: its own alone (#1815)
        tasks = list(tasks)
        own = [t.spec.get("headless_thread") == ht
               or (bool(t.spec.get("session")) and t.spec.get("session") in (sessions or ())) for t in tasks]
        return [t for t, ok in zip(tasks, own) if ok], [t for t, ok in zip(tasks, own) if not ok]
    # real paths on both sides, in lower case where the file system ignores case (macOS): a
    # symlinked project, /tmp against /private/tmp, or ~/Repos typed for ~/repos once missed
    # (the 2026-11-19 audit)
    fold = bool(where) and store.folds_case(where)
    real = lambda p: Path(os.path.realpath(p).lower() if fold else os.path.realpath(p))  # noqa: E731
    here = real(where) if where else None
    broad = here in (real(Path.home()), Path("/"))
    mine, others = [], []
    for t in tasks:
        sid, cwd, repo = (t.spec.get(k) for k in ("session", "cwd", "repo"))
        cwd, repo = cwd and real(cwd), repo and real(repo)
        # a session inside the task's own spot: its package (repo/subdir), else where wb start ran
        # when that is inside the repo, else the repo. Inside the repo alone, a session in a
        # monorepo's sibling package claimed the task and was woken for its review (#695)
        sub = t.spec.get("subdir")
        spot = repo and (real(repo / sub) if sub else cwd if cwd and cwd.is_relative_to(repo) else repo)
        # Path.is_relative_to compares whole components: /x/ab isn't inside /x/a
        near = here is not None and not broad and bool(
            cwd and cwd.is_relative_to(here)
            or repo and (repo.is_relative_to(here) or here.is_relative_to(spot)))
        # in ~ or /, a gone session's task started in that very directory: claude restarted
        # there adopts it, which near (never there) left nobody's (#1403, 2026-11-25). Only
        # here: a task without a session started in ~ stays no ~ session's (the 0.90 review)
        if sessions and sid:
            store.driver_fill(t)  # an OpenCode task with no server recorded, from today's beat
            ok = sid in sessions or (near or here is not None and cwd == here) \
                and store.driver_of(t.spec) == (kind or "claude") and _owner_gone(t.spec)
        elif t.spec.get("headless_thread"):
            ok = False
        elif here is None or (not cwd and not repo):
            ok = True
        else:
            ok = near
        (mine if ok else others).append(t)
    return mine, others


def _caller(a) -> tuple:
    """The scope (`where`, `sessions`) a command without `--repo`/`--session` takes: run from
    Claude Code's Bash (CLAUDE_CODE_SESSION_ID set), the calling session's, as the mod passes it:
    every id its process has had (`claude-sessions/<CLAUDE_PID>`, store.claude_sessions) and the
    directory it runs in; `--all-sessions`, or a terminal, every session's. Plain `wb status`,
    which the skill and the compaction note send Claude to, listed every session's open tasks
    as one, so one session could review, accept or discard another's (#693). From an OpenCode
    driver's tool or shell (store.opencode_session), that session's: its one id (an OpenCode
    session keeps it) and the directory (#1309), with every subagent session under it
    (store.opencode_family, #1477). The third value is the driver (_scope's `kind`):
    `--session` given under an OpenCode driver is OpenCode's, else Claude Code's, as the mod's."""
    repo, sessions = getattr(a, "repo", None), getattr(a, "session", None)
    kind = store.caller_kind()
    kind = kind if kind in ("opencode", "agy") else "claude"
    if repo or sessions or getattr(a, "all_sessions", False):
        return repo, sessions, kind
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    if not sid:
        oc = store.opencode_session()
        if oc:
            console.detail("wb", "scope: the calling OpenCode session's tasks", session=oc,
                           cwd=console.where(os.getcwd()))
            return os.getcwd(), store.opencode_family(oc), "opencode"
        ag = store.agy_session()
        if ag:
            console.detail("wb", "scope: the calling Antigravity session's tasks", session=ag,
                           cwd=console.where(os.getcwd()))
            return os.getcwd(), [ag], "agy"
        return None, None, None
    pid = os.environ.get("CLAUDE_PID", "")
    # this process's ids only: a dead one's under the same pid were taken for its own (#787)
    ids = list(dict.fromkeys([*(store.claude_sessions(pid, start=models._started(int(pid)))
                                if pid.isdigit() else []), sid]))
    console.detail("wb", "scope: the calling Claude Code session's tasks", session=sid, ids=len(ids),
                   cwd=console.where(os.getcwd()))
    return os.getcwd(), ids, "claude"


def _adopt_hint(name: str) -> str:
    """The `wb adopt` that takes a gone owner's task into the caller's session: under Claude Code
    it needs the session's id (cmd_adopt's --session), under OpenCode or Antigravity none
    (_adopt_opencode)."""
    if store.caller_kind() in ("opencode", "agy"):
        return f"wb adopt {name}"
    return f"wb adopt {name} --session {os.environ.get('CLAUDE_CODE_SESSION_ID') or '<id>'}"


def _others_line(others, what):
    """The tasks another session owns, by name (all_tasks' order follows the file system's: flaky
    in CI on 0.90's merge); those whose session `_owner_gone` says is gone apart, each with the
    `wb adopt` that takes it here. In one list with the live ones, a Claude Code session's tasks
    read as another live session's from OpenCode (the directory rule never crosses drivers, #1309),
    and the driver left them alone, their reviews unwoken (#1482, 2026-11-26)."""
    if not others:
        return ""
    others = sorted(others, key=lambda t: t.name)
    gone = [t for t in others if t.spec.get("session") and _owner_gone(t.spec)]
    live = [t for t in others if t not in gone]
    lines = [f"{what} (other sessions'): " + ", ".join(f"{t.name} ({t.spec.get('repo')})" for t in live)
             ] if live else []
    for tool in ("claude", "opencode"):
        if mine := [t for t in gone if store.driver_of(t.spec) == tool]:
            lines.append(f"{what} (a gone {'OpenCode' if tool == 'opencode' else 'Claude Code'} "
                         "session's): " + ", ".join(f"{t.name} ({t.spec.get('repo')}; "
                                                    f"{_adopt_hint(t.name)} takes it here)" for t in mine))
    return "\n".join(lines)


# An OpenCode session keeps its tasks when the user runs /clear or /new, which start a new session
# with a new id (Claude Code's mod keeps every id of the process, register.tsx; OpenCode has no
# such thing): the new one lists them as open elsewhere and can't adopt them while the old one
# lives, so the line names the way back, OpenCode's /sessions (#1498, 2026-11-26)
OPENCODE_WAY_BACK = "; /sessions goes back to the OpenCode session one is open in (/clear and /new start a new one)"


def _elsewhere_line(others, kind) -> str:
    """wb status's `open elsewhere` lines; from an OpenCode driver, the live sessions' line ends with
    OPENCODE_WAY_BACK when a live OpenCode session holds one of them. A gone session's task has its
    own line and `wb adopt` instead, so the way back never follows that line (both on one merge,
    2026-11-26: #1482's gone lines, #1498's way back)."""
    line = _others_line(others, "open elsewhere")
    live = [t for t in others if not (t.spec.get("session") and _owner_gone(t.spec))]
    if line and kind == "opencode" and any(store.driver_of(t.spec) == "opencode" for t in live):
        first, nl, rest = line.partition("\n")              # the live line comes first
        line = first + OPENCODE_WAY_BACK + nl + rest
    return line


STATUS_MODEL = 24  # wb status's model column


def status_model(sp: dict) -> tuple[str, str]:
    """wb status's via and model columns (#1016): an API task's `provider/model` to fit, the
    provider never cut (one model served by two providers read alike, cut to its first 16
    characters: robustness minor 3); a GPU task's last segment, as before. Cut, a vendor segment
    between goes to `…/` and the model's own name (the last segment) stays, its end when it alone
    overflows: kept from the left, `deepinfra/deepseek-ai/D…` was DeepSeek Flash and Pro alike
    (#1117, 2026-11-23)."""
    if gen := generator_task(sp):  # #1652: an engine, no model: `gen  image <engine>`
        return "gen", f"{gen[0]} {gen[1]}"[:STATUS_MODEL]
    mid = sp.get("model", "")
    if sp.get("via") != "api":
        return "gpu", mid.split("/")[-1][:STATUS_MODEL]
    if len(mid) <= STATUS_MODEL:
        return "api", mid
    pid, _, rest = mid.partition("/")
    name = rest.rpartition("/")[2]
    head = f"{pid}/…/" if "/" in rest else f"{pid}/"
    if len(head) + len(name) <= STATUS_MODEL:
        return "api", head + name
    room = STATUS_MODEL - len(pid) - 2  # `<provider>/…`, then the name's end
    return "api", f"{pid}/…{name[-room:]}" if room > 0 else f"{pid}/…"


def _caller_thread(sessions) -> str:
    """The conversation (chat.threads) the caller's sessions (_caller's: the current one last)
    are in; "" for none."""
    rows = store.thread_rows() if sessions else []
    for s in reversed(sessions or []):
        if tid := store.thread_of(s, rows):
            return tid
    return ""


def _owed(caller, every=None) -> list[dict]:
    """What the caller's conversation owes the web chat (chat.owed_list, #1705): its own receipts'
    messages, and those its tasks recorded (`chat`), the tasks scoped as `wb status` scopes them
    (a task it adopted is its own). Read only where a task records one or a conversation is known."""
    held = [t for t in (store.all_tasks() if every is None else every) if t.spec.get("chat")]
    tid = _caller_thread(caller[1])
    if not tid and not held:
        return []
    items = chat.owed_list(tid, _scope(held, *caller)[0] if held else [])
    # never a sandboxed conversation's message, its text or its id (cmd_chat's SANDBOX_REFUSED)
    if items and (sb := _sandbox_ids()):
        items = [o for o in items if not ((m := chat.inbound_at(o["id"])) and chat.row_thread(m) in sb)]
    return items


def cmd_status(a):
    every = None if a.name else store.all_tasks()
    tasks = [need(a.name)] if a.name else [t for t in every  # replays: wb bench report
                                           if a.all or (t.status.get("phase") not in store.CLOSED
                                                        and not t.spec.get("bench"))]
    caller = (None, None, None) if a.name else _caller(a)
    owed = "" if a.name else chat.owed_line(_owed(caller, every))  # only when something is (#1705)
    tasks, others = (tasks, []) if a.name else _scope(tasks, *caller)
    parked = [] if a.name or a.all else [t for t in tasks if store.parked(t.status)]
    tasks = [t for t in tasks if t not in parked]
    others = [t for t in others if a.all or not store.parked(t.status)]
    parked_line = (f"parked by wb stop --all (/workbench-quit): {', '.join(t.name for t in parked)}; "
                   "leave them unless the user asks (wb status --all lists them)") if parked else None
    if not tasks:
        print("no open tasks" + ("" if a.all else " (wb status --all shows closed ones)"))
        _say(parked_line)
        _say(_elsewhere_line(others, caller[2]))
        if not a.name:
            _run_lines(a)
            _say(_headless_here_line())
        _say(owed)
        return
    print(f"{'task':22} {'phase':9} {'rnd':>3} {'via':3} {'model':24} {'age':>5} {'idle':>5}  last")
    for t in tasks:
        if t.status.get("phase") in LIVE:
            reap(t)
        st, sp = t.status, t.spec
        phase = "parked" if store.parked(st) else st.get("phase", "?")
        if phase in store.ACTIVE and not runner_alive(t) and phase != "asking":
            phase += "?"  # the runner died seconds ago (reap waits REAP_GRACE)
        via, short = status_model(sp)
        on = f"on {where}: " if st.get("pid") and (where := store.elsewhere(st)) else ""  # #849
        print(f"{t.name:22} {phase:9} {st.get('round', 1):>3} {via:3} {short:24} "
              f"{ago(sp.get('created_at')):>5} {ago(st.get('updated_at')):>5}  "
              f"{(on + (st.get('last') or ''))[:70]}")
    if not a.name:
        _run_lines(a)
    _say(owed)
    if a.name and tasks[0].worktree.is_dir():
        print(f"worktree: {tasks[0].worktree}")
    if a.name and (line := use_line(tasks[0])):
        print(line)
    _say(parked_line)
    _say(_elsewhere_line(others, caller[2]))
    if not a.name:
        _say(_headless_here_line())


def _headless_here_line() -> str | None:
    """wb status's line for a conversation wb runs (or a terminal took) in this directory's project
    for an agent (#1748), never the caller's own: `A conversation from <token> runs here (<state>):
    wb attach takes it over.`"""
    if not (chat.chat_dir() / "threads.jsonl").exists() or _headless_caller():
        return None
    from . import headless
    mine = {os.environ.get("CLAUDE_CODE_SESSION_ID"), store.opencode_session()} - {None, ""}
    repo = chat._repo(os.getcwd()) or os.path.realpath(os.getcwd())
    sb = _sandbox_ids()  # the web chat's alone: no terminal takes one over
    for t in chat.threads(live=False):
        if t.get("dispatch") and t["thread"] not in sb and t.get("state") != "closed" and chat._where(t) == repo \
                and not mine & set(t.get("sessions") or [t.get("session")]) \
                and (chat.dispatched(t) or headless.running(t["thread"]) or headless.tmux_hosted(t)):
            return (f"A conversation from {t['dispatch']} runs here ({chat.thread_state(t)['state']}): "
                    "wb attach takes it over.")
    return None


def _run_lines(a) -> None:
    """wb status's line per run in the caller's scope, under its items (#1278); a dead driver
    reaped first (runs.reap: one run_stopped)."""
    for r in runs._runs_in_scope(a):
        if r.status.get("phase") != "closed" or a.all:
            runs.reap(r)
            print(runs.status_line(r.name))


def cmd_log(a):
    task = need(a.name)
    off = 0
    rows, off = store.read_jsonl(task.dir / "events.jsonl", off)
    # the agent's words and output, on a terminal: no raw escape sequences (transcript.plain)
    shown = transcript.plain if sys.stdout.isatty() else str

    # the agent's text, its tool calls, and every kind wb watch shows (transcript.LOG_KINDS,
    # transcript.log_body: the web chat's task sheet shows the same lines, #1201)
    def show(r):
        if (body := transcript.log_body(r, a.verbose)) is not None:
            t = time.strftime("%H:%M:%S", time.localtime(r.get("ts") or 0))
            # flushed: piped or redirected, a follow printed nothing for minutes (#545)
            print(shown(f"{t} r{r.get('round')} {body}"), flush=True)

    # -n counts the lines printed: the last N rows, cut before the filter, held step rows (one
    # per model request) that never print, and `-n 30` showed a dozen lines (#861)
    rows = [r for r in rows if r.get("kind") in transcript.LOG_KINDS]
    for r in rows[-a.n:] if a.n else rows:
        show(r)
    watcher = Watcher(task.dir) if a.follow else None
    while a.follow:
        # the phase before the wait, then the events after it: a finished task's follow waited 30 s
        # before it looked (the 2026-11-18 audit, #90), and the last events still print. A runner
        # that died without a word is reaped first, as wb wait does: its task was followed for
        # ever, still "running" (#545); reap's error event then prints and the follow ends
        if task.status.get("phase") in LIVE:
            reap(task)
        done = task.status.get("phase") in store.NEEDS_CLAUDE | store.CLOSED
        if not done:
            watcher.wait(30)
        more, off = store.read_jsonl(task.dir / "events.jsonl", off)
        for r in more:
            show(r)
        if done:
            break


LOGS_N = 20       # wb logs' lines when -n names none: the driver's tokens
LOGS_CHUNK = 200  # a follow's lines per look


def _log_shown(r: dict) -> str:
    """One of console.tail's lines as wb logs prints it: the time to the second, without its offset."""
    if not r["ts"]:
        return r["text"]
    return f"{r['ts'][:19].replace('T', ' ')} {'V' if r['level'] == 'verbose' else 'N'} {r['src']}[{r['pid']}] {r['text']}"


def cmd_logs(a):
    """`wb logs`: the operator's log (console.py; the owner, 2026-12-06: "like almost any serious
    dashboard app for a backend server"), written by every wb process of this machine and shown by
    the web app's Console: its last lines (-n, default LOGS_N), then each new one (-f). `wb logs
    level`: the level, said or set for every process (normal: everything that should be logged;
    verbose: everything that can be). `log` stays the task's (wb log <task>)."""
    if a.what == "level":
        if a.follow or a.n is not None:
            die("wb logs level [normal|verbose]: -n and -f go with wb logs", 2)
        if a.value is None:
            print(console.level())
            return
        # the lane keeps an agent from the file; outside a lane (`"paths": ["*"]`) its shell would
        # turn the user's log down, or up to every request's line
        if store.caller_kind() == "agent":
            die("wb logs level: an agent's shell never sets the user's log level", 3)
        was = console.level()
        console.set_level(a.value, by=_ran_by())  # says its own line in the log: who set it
        print(f"log level {a.value}" + (" (as it was)" if was == a.value else f" (was {was})"))
        return
    if a.n is not None and a.n < 1:
        die("wb logs -n N: 1 or more lines", 2)
    n = LOGS_N if a.n is None else a.n
    if not a.follow:
        got = console.tail(n=n)
        try:
            for r in got["lines"]:
                print(_log_shown(r))
            if not got["lines"]:
                print(f"nothing logged yet ({console.where(console.path())})")
            sys.stdout.flush()  # here, where a reader gone is caught: not at exit, as status 120
        except BrokenPipeError:  # piped into head or less, and the reader quit: `wb logs -n 3000 |
            sys.stdout = open(os.devnull, "w")  # head -1` said "wb: [Errno 32] Broken pipe" (2026-12-06)
        return
    logs = console.path().parent
    try:
        # woken by the log's own directory, as wb log -f is by the task's: never a sleep loop. The
        # watch before the first look, so no line falls between a look and the wait after it
        with Watcher(logs) as w:
            if not logs.is_dir():  # no line yet: its parent says when the first one makes it
                w.add(logs.parent)
            got = console.tail(n=n)
            while True:
                for r in got["lines"]:
                    # flushed: piped or redirected, a follow printed nothing for minutes (#545)
                    print(_log_shown(r), flush=True)
                if len(got["lines"]) < LOGS_CHUNK:  # caught up: until a line is written (30 s: a look anyway)
                    w.wait(30)
                    if logs not in w.dirs.values() and logs not in w.polled:
                        w.add(logs)
                # across a rotation the cursor's own file is read out first, then the new one
                # (console.tail): the burst that crossed the size loses no line
                got = console.tail(after=got["next"], n=LOGS_CHUNK)
    except KeyboardInterrupt:
        print()
    except BrokenPipeError:  # piped into head or less, and the reader quit
        sys.stdout = open(os.devnull, "w")


def cmd_report(a):
    task = need(a.name)
    text = task.report(a.round or task.status.get("round", 1))
    print(transcript.plain(text) if sys.stdout.isatty() else text)  # it quotes the agent's words
    if not a.round and (checks := verify.report_lines(task)):  # the live comparison, at review (#97)
        print("\n" + "\n".join(checks))


def cmd_diff(a):
    """The work under review: the whole task, or after `wb next` the current step (--all: all)."""
    task = need(a.name)
    tip = gitops.diff_tip(task)  # the accepted commit, not the branch (#477)
    repo = shlex.quote(str(gitops.repo_of(task.spec)))
    if not task.worktree.is_dir():
        die(f"{a.name} is {task.status.get('phase')} and its worktree is gone: "
            f"git -C {repo} diff {task.spec['base'][:12]} {tip}")
    base = gitops.diff_base(task, a.all)  # the web chat's task sheet's too (#1201)
    try:
        # the ignored files --include commits too, as the review diff shows them (#1259), and
        # not the run caches it leaves out (#1593)
        print(gitops.diff(task.worktree, base, stat=a.stat, paths=a.paths,
                          force=runner.ignored_to_commit(task), skip=runner.run_caches(task))
              or "(no changes)")
    except gitops.GitError as e:
        die(f"{e}\nthe branch's commits: git -C {repo} diff {task.spec['base'][:12]} {tip}")


def _stop_runner(task):
    pid = task.status.get("pid")
    if pid and (where := store.elsewhere(task.status)):  # #849: its pid here is another process
        if runner_alive(task):
            die(f"{task.name} runs on {where}, which shares this state directory: stop it there "
                f"(once its runner stops beating for {BEAT_DEAD // 60} min, here too)")
        meter.book_left(task)  # what it had in flight (#1801): claimed, so a wake there books none
        return  # dead there (#872): nothing to signal, and nothing of it runs here to sweep
    if pid and runner_alive(task):
        task.set_status(stopping=True)  # wb's stop, not a shutdown's (runner.SIGNAL_STOP)
        began = _STOPWATCH()
        try:
            os.kill(pid, signal.SIGTERM)  # the runner stops its agent's process group itself
        except ProcessLookupError:
            pass
        else:
            if not wait_exit(pid, 15):  # it stops its agent first; past that, end it all
                # before the act: the escalation left no trace, and nothing of the runner's own
                # says it (a SIGKILLed runner writes no last line)
                console.say("wb", "the runner ignored SIGTERM for 15 s: SIGKILL to its group and its agent's",
                            task=task.name, pid=pid)
                for group in (pid, task.status.get("agent_pid")):  # the agent has a session of its own
                    try:
                        if group:
                            store.killpg(group, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError) as e:
                        console.detail("wb", "SIGKILL not delivered", task=task.name, pgid=group, err=console.err(e))
            else:
                console.detail("wb", "runner stopped on SIGTERM", task=task.name, pid=pid,
                               ms=int((_STOPWATCH() - began) * 1000))
    runner.sweep(task)  # whatever the agent left running, the runner dead or alive
    # The runner is dead by now. One that outlived SIGTERM and was SIGKILLed above, or died (the
    # OOM killer, a power loss) before any reap, never closed its keyhole, and the stuck phase wb
    # stop sets next is never reaped: wb discard, accept, takeover or a bench's preemption left
    # its requests in flight unbooked for good (#1801's review, 2026-12-04)
    meter.book_left(task)
    runner.hands_off(task)  # a runner killed before its own mark: Claude's from now (#1179)


LIVE = ("queued", "running", "testing", "asking")


def _stop_aside(task, how: str, committed: bool = False) -> str:
    """_stop_runner, and for a runner stopped mid self-review off its green tree runner.set_aside's
    one rule (runner.stopped_aside, once a round): its files kept as review tree `<n>s`, the green
    tree put back (status `tests` stays the green round's: the tests aren't rerun, Claude's Bash
    stops at 2 minutes) and the line naming `wb rewind <task> <n>s`, else "". wb stop, wb stop
    --all and wb takeover left the unfinished tree, a check maybe still commented out, under a
    tests:ok that wb accept committed without a word (#1582, bar loop #1030 round 3,
    2026-11-26). Any round but one the runner ended in review: only the runner sets review, after
    its own finish (its tests passing) or its own set_aside, so a stuck or failed self-review is
    an outside stop. Gated on liveness, a runner already dead (a logout's SIGTERM before #1610:
    stuck, the runner gone) left the unfinished tree to wb takeover and the hand-back under
    tests:ok, which wb accept committed (#1582, 2026-11-26). ``committed``: wb accept --force's,
    set_aside's line for a tree it commits next (#1596)."""
    live = task.status.get("phase") != "review" or runner_alive(task)
    _stop_runner(task)
    if task.status.get("phase") == "review":
        live = False  # it ended the round itself as the stop came: review is its own (#1799)
    return runner.stopped_aside(task, how, committed) if live else ""


def _ended_itself(task) -> bool:
    """Whether the task's runner ended its round on its own (store.PARKS: review, stuck, failed)
    by the time a stop holds its command lock; a runner still in its exit (its notice, its
    sweep) is waited out, and past 15 s ended as wb stop's would be, its phase kept. A stop's
    listing goes stale while it stops the tasks before it (15 s each), and wb stop's own check
    ran while the runner, its review written, had not yet cleared its pid: a run's item that
    finished meanwhile was overwritten as stopped, and wb run resume ran its finished work
    again, paid twice (#1799, 2026-12-04)."""
    if task.status.get("phase") not in store.PARKS:
        return False
    pid = task.status.get("pid")
    if pid and not store.elsewhere(task.status) and runner_alive(task) and not wait_exit(pid, 15):
        _stop_runner(task)
    return True


def _unended(st: dict) -> bool:
    """A stop's own write, only over a task its runner hasn't ended (_ended_itself): one that
    wrote review, stuck or failed between the stop's check and its signal keeps it (#1799)."""
    return st.get("phase") not in store.PARKS and st.get("phase") not in store.CLOSED


def _open_tasks():
    return [t for t in store.all_tasks()
            if t.status.get("phase") not in store.CLOSED
            and (runner_alive(t) or t.status.get("phase") in LIVE)]




def stop_everything(tasks=None, ts=None) -> list[str]:
    """`wb stop --all`: every agent (or those of `tasks`). Nothing is finished or thrown away:
    tasks keep their worktrees (stopped, for wb feedback or wb discard later). ``ts``: the quit's
    one `parked` stamp (each stop can wait 15 s), which the hand-back groups by (#1550)."""
    stopped = []
    for t in _open_tasks() if tasks is None else tasks:
        # each task under its command lock, as one_at_a_time (which --all skips): an accept or
        # discard that closed it after the listing was set back to stuck (the 0.90 review)
        with store.locked(runner.lock_file(t.name, "cmd")):
            if t.status.get("phase") in store.CLOSED or (t.status.get("pid") and store.elsewhere(
                    t.status) and runner_alive(t)):
                continue  # another machine's live runner (#849): that machine's wb stops it
            if _ended_itself(t):
                continue  # finished since the listing: left as it ended, its notice standing (#1799)
            aside = _stop_aside(t, "wb stop --all")
            # `infra`: the user's quit (/workbench-quit), not the step's: as wb update --stop (#1260)
            if not t.set_status_if(_unended, phase="stuck", last=BAIL_OUT, pid=None, infra=BAILED,
                                   parked=ts or store.now()):  # out of the status line and new sessions (#541)
                continue
            t.event({"ts": store.now(), "round": t.status.get("round"), "kind": "stopped",
                     "by": "user", "text": "bail out: stopped by the user"})
            _ack_all(t)
            stopped.append(f"{t.name} (worktree kept: {t.worktree}" + (f"; {aside}" if aside else "") + ")")
    if stopped:  # after the locks: which tasks the bail-out stopped, which its record cannot name
        console.say("wb", "stop --all: agents stopped, their worktrees kept", n=len(stopped),
                    tasks=",".join(s.split(" ", 1)[0] for s in stopped), by=_log_by())
    return stopped


def _park_waiting(a, ts=None) -> str:
    """`wb stop --all --park-waiting` (the mod's /workbench-quit): the scope's tasks waiting on
    Claude (review, stuck, failed, no runner) parked as they stand, their news acknowledged, so
    the status line, the pick-up block and the jobs' gate leave them until the user asks. Only the
    running ones were parked, and a review left at the quit stayed "awaiting review" and was handed
    to every new conversation, against the quit (#698)."""
    waiting, _ = _scope([t for t in store.all_tasks() if t.status.get("phase") in store.PARKS
                         and not store.parked(t.status) and not runner_alive(t)], *_caller(a))
    parked = []
    for t in waiting:
        with store.locked(runner.lock_file(t.name, "cmd")):
            if t.status.get("phase") not in store.PARKS or runner_alive(t):
                continue  # picked up meanwhile
            t.set_status(parked=ts or store.now())
            _ack_all(t, upto=store.now())  # its news too, still true: the mod would wake for it
            parked.append(t.name)
    if parked:
        console.say("wb", "parked at a quit: tasks waiting on review, as they stand", n=len(parked),
                    tasks=",".join(parked))
    return f"parked as they stand (waiting on review): {', '.join(parked)}" if parked else ""


@one_at_a_time
def cmd_stop(a):
    if a.all:
        # everything, unscoped: the bench's driver too, first, so it starts nothing. Unscoped is
        # _caller's scope, not the flags: an OpenCode driver's bare `wb stop --all` (its quit) is
        # that session's, and killed a bench run another session or a terminal started (#1500,
        # 2026-11-26); a terminal, or --all-sessions, still stops it
        driver, far = None, ""
        scope = _caller(a)
        ts = store.now()  # one stamp for everything this quit parks: the hand-back's group (#1550)
        if not (scope[0] or scope[1]):
            try:
                driver = bench.stop_driver()
            except RuntimeError as e:  # another machine's run: that one's to stop there, and the
                far = str(e)           # bail-out died before stopping any task here (#876 review)
        # each run's driver next (#1278), so it starts no item; its items stop with the rest
        drivers = [f"wb run {r.name}" for r in runs._runs_in_scope(a)
                   if r.open() and runs.stop(r, "stopped with every agent (wb stop --all)", items=False) is not None]
        mine, others = _scope(_open_tasks(), *scope)
        if driver or drivers or far:  # the drivers a bail-out stops first, which its record cannot name
            console.say("wb", "stop --all: the drivers first", bench_pid=driver, runs=", ".join(drivers) or None,
                        left_running=len(others), far=console.foreign(far, 160) or None)
        stopped = ([f"wb bench (pid {driver})"] if driver else []) + drivers + stop_everything(mine, ts)
        print("stopped: " + ("; ".join(stopped) if stopped else "nothing was running"))
        _say(_others_line(others, "left running"))
        _say(far and f"left running: {far}")
        if a.park_waiting:
            _say(_park_waiting(a, ts))
        return
    if a.repo or a.session or a.park_waiting:
        die("--repo, --session and --park-waiting go with --all")
    if not a.name:
        die("name a task, or --all")
    task = need(a.name)
    if _ended_itself(task) or (task.status.get("phase") not in LIVE and not runner_alive(task)):
        # exit 1: wb run stop journals no `stopped` for it, so wb run resume never reruns it (#1799)
        die(f"{a.name} is {task.status.get('phase')}, not running")
    aside = _stop_aside(task, "wb stop")
    if not task.set_status_if(_unended, phase="stuck", last="stopped by the reviewer", pid=None):
        die(f"{a.name} ended its round itself as the stop came ({task.status.get('phase')}): "
            "left as it ended")
    _ack_all(task)  # else the mod's safety net wakes Claude about the stop it just made
    print(f"stopped {a.name}; " + (f"wb resume {runner.resume_words(task)}, wb discard drops it"
                                   if generator_task(task.spec) else  # no agent to correct (#1652)
                                   "wb resume continues it in a fresh session, wb feedback with "
                                   "corrections, wb discard drops it"))
    _say(aside)


ALL_SESSIONS = ("every session's tasks (from a driver's shell, the default is the calling "
                "session's: _caller)")
# --session's help: Claude Code's id or OpenCode's, as _caller reads it (it said Claude Code's only)
SESSION_HELP = "only the tasks of driver session ID (Claude Code's or OpenCode's; repeatable)"


# What `wb update --stop` leaves in status `last` (#694): resumed like a restart's. Before
# 2026-12-03 it ended ", not by Claude", whoever drove: a task stopped then still reads as one
UPDATE_STOP = "stopped for a workbench update (wb update --stop)"
UPDATE_STOPS = (UPDATE_STOP, UPDATE_STOP + ", not by Claude")
# ... and `wb stop --all`'s (the mod's /workbench-quit), which wb resume --all leaves alone
BAIL_OUT = "bail out: stopped"
# Their status `infra` (stopped_outside)
UPDATE, BAILED = "update", "stopped"
# What `wb resume --all` continues: tasks interrupted from outside, not those stopped for a
# reason of their own (a guard, a crash, a failed load), which want Claude's look first (#544)
# and the runner's stop before a round while subagents were paused (Orchestrator only, 2026-12-07)
INTERRUPTED = (RESTARTED, RUNNER_DIED, *runner.SIGNAL_STOPS, *UPDATE_STOPS, routes.SOLO_STOPPED)


def _interrupted(last) -> bool:
    """Whether status `last` says the task was interrupted from outside: one of INTERRUPTED, or
    what a runner before #1322 left when workbench (runner.UPDATED, then the task's own `wb
    resume <name>`, which no exact match could ever hit: after a pull under running tasks, wb
    resume --all resumed none, #788) or OpenCode (runner.OPENCODE_MOVED, #866) changed under it."""
    return last in INTERRUPTED or isinstance(last, str) and last.startswith(
        (runner.UPDATED + ":", runner.OPENCODE_MOVED + " ("))


def stopped_outside(st: dict) -> str | None:
    """Why a task's last stop wasn't its step's, or None: the one place wb discard (the row's
    `infra`, tuning.stopped_outside) and wb feedback (no review counted) decide it. Status `infra`,
    which every stop from outside the step sets (the provider, the cap, a restart, an update, a
    shutdown's signal, `wb stop --all`, the repo gone) and drive clears as a round starts; else,
    for a status written before its stop set one, read from `last`. Until #1260 (2026-11-24)
    `wb update --stop`, `wb stop --all` and a signal set none, and each reader had its own test:
    the discard their wake offers was scored as the model's failed try, and a wb feedback counted
    a review. The update that installs this stops its tasks with the old code."""
    if st.get("infra"):
        return st["infra"]
    if st.get("phase") != "stuck":
        return None
    return {**dict.fromkeys(runner.SIGNAL_STOPS, runner.SIGNAL_INFRA), **dict.fromkeys(UPDATE_STOPS, UPDATE),
            BAIL_OUT: BAILED}.get(st.get("last"))


@one_at_a_time
def cmd_resume(a):
    """Continue a task Claude stopped (wb stop) where the work stands: a fresh session, handed
    the task, the work so far and what the step's rounds asked. Not a review round. --all: every
    task in scope a restart, a kill or a signal interrupted, in the order they were started."""
    if a.name and a.all:
        die("give a task or --all, not both")
    if (a.repo or a.session or a.backlog) and not a.all:
        die("--repo, --session and --backlog go with --all")
    if a.more:  # a restart's or a signal's batch, as its notice names it (#692)
        names = list(dict.fromkeys([a.name, *a.more]))
        tasks = sorted((need(n) for n in names), key=lambda t: t.spec.get("created_at", 0))
        failed = []
        for t in tasks:  # the order they were started, which the GPU queue follows
            with store.locked(runner.lock_file(t.name, "cmd")):  # as one_at_a_time, task by task
                try:
                    _resume(t)
                except SystemExit:  # said on stderr, as a lone resume would; the rest go on
                    failed.append(t.name)
                    console.say("wb", "resume refused for one of a batch: the rest go on", task=t.name,
                                said=_log_refusal())
        if failed:
            die(f"not resumed: {', '.join(failed)}")
        return
    if not a.all:
        if not a.name:
            die("name a task, or --all")
        return _resume(need(a.name))
    tasks = [t for t in store.all_tasks() if t.status.get("phase") in LIVE + ("stuck", "failed")]
    for t in tasks:
        reap(t)
    tasks = [t for t in tasks if t.status.get("phase") in ("stuck", "failed")
             and _interrupted(t.status.get("last")) and not runner_alive(t)
             and (not a.backlog or t.spec.get("backlog") == a.backlog)]
    tasks, _ = _scope(tasks, *_caller(a))
    if not tasks:
        print("nothing to resume: no task in scope was interrupted (a restart, a kill, a signal or an "
              "update)")
        return
    _solo_gate()  # once for the batch, not a line a task (Orchestrator only, 2026-12-07)
    for t in tasks:  # all_tasks' order: the order they were started, which the GPU queue follows
        if not _rechecks_out(t) and (why := _worktree_problem(t)):
            print(why)  # as _resume would say it, without ending the batch
            console.say("wb", "resume --all skipped a task", task=t.name, why=console.foreign(why, 160))
            continue
        if why := _local_only_now(t) or _agents_gpu_now(t):  # the rest still go on (#1021, #1213)
            print(why)
            console.say("wb", "resume --all skipped a task", task=t.name, why=console.foreign(why, 160))
            continue
        with store.locked(runner.lock_file(t.name, "cmd")):  # as one_at_a_time, task by task
            _resume(t)


def _first_round(st: dict) -> bool:
    """It never ran a round: queued behind the GPU, its model, its checkout or the base check."""
    return st.get("round", 1) == 1 and not st.get("round_started_at") and not st.get("session")


def _rechecks_out(task: store.Task) -> bool:
    """A task interrupted from outside before its checkout finished: its runner makes the
    checkout again from nothing (runner.checkout), so it resumes at round 1 (#529, #544). One
    whose checkout failed still goes through wb discard. A `--after` task the user stopped
    before its checkout too (#1204): held, it had none to fail, and a stopped hold was a task
    only wb discard could end."""
    st = task.status
    held = bool(task.spec.get("not_before")) and st.get("last") == "stopped by the reviewer"
    return _first_round(st) and not runner.checked_out(task) and (_interrupted(st.get("last")) or held)


def _resume(task: store.Task) -> None:
    reap(task)
    st, name = task.status, task.name
    if st.get("phase") not in ("stuck", "failed"):
        die(f"{name} is {st.get('phase')}; wb resume continues a stopped task")
    _local_only_since(task)  # #1021
    if why := _accepting(task):  # (#878)
        die(why)
    if runner_alive(task):
        die(f"{name}'s runner is still running")
    if door.is_door(task):  # 2026-12-07: its question asked again in its sandbox, a new session
        _solo_gate(task)
        return door.resume(task)
    if generator_task(task.spec):  # #1652: its engine makes the candidates from the brief
        handled = store.now()
        # the candidates made before are kept, only the rest made (#1801, 2026-12-04), and said so
        does = runner.resume_words(task)
        task.set_status(phase="queued", last="resumed by the reviewer", round_for="resume")
        task.event({"ts": store.now(), "round": st.get("round", 1), "kind": "resumed",
                    "text": f"{_actor()} resumed the task: its engine {does}"})
        spawn_runner(task)
        _ack_all(task, upto=handled)
        print(f"resumed {name}: its engine {does}")
        return
    if not _rechecks_out(task):
        _need_worktree(task)
    _solo_gate(task)  # Orchestrator only (2026-12-07): no round of it while subagents are paused
    _opencode_again(task)
    n = st.get("round", 1)
    # a fresh session (#1173): round 1's own prompt, else the handoff of the round written below,
    # back to the step's feedback and with Claude's undelivered notes: the bare RESUME left them
    # out, and the cap named was too low for its first request (#1173's review, 2026-11-24).
    # The notes peeked, not taken: a refusal here leaves them for the next runner
    peek = [r for r in runner.pending_steer(task) if r.get("by") != "workbench"]
    # round n + 1 begins fresh, in a handoff even when round n never made a session; round 1
    # again begins as wb start's did, its own prompt alone (#1173's review)
    first = _first_round(st)
    _model_still_listed(task, None if first else _resume_prompt(
        runner.round_asks(task, n), runner.steer_prompt(peek, False) if peek else ""),
        fresh=None if first else True)
    if _first_round(st):
        # it never ran a round (queued behind the GPU, its model or the base check): round 1
        # again, its prompt as wb start wrote it, not "Your reviewer stopped your last session…"
        handled = store.now()
        gpu = _gpu_note(task)
        task.set_status(phase="queued", last="resumed by the reviewer", round_for="resume",
                        self_review_tree=runner.carried_tree(task))  # as below (#1228)
        task.event({"ts": store.now(), "round": 1, "kind": "resumed",
                    "text": f"{_actor()} resumed the task: it starts its first round again"})
        spawn_runner(task)
        _ack_all(task, upto=handled)
        print(f"resumed {name}: its first round, which it never ran")
        _say(gpu)
        return
    asks = runner.round_asks(task, n)
    notes = _stale_notes(task)  # resume means carry on: a note never delivered still applies
    task.round_dir(n + 1).mkdir(parents=True, exist_ok=True)
    task.round_dir(n + 1).joinpath("prompt.md").write_text(_resume_prompt(
        asks, runner.folded_notes(task, n + 1, notes) if notes else ""))
    handled = store.now()
    gpu = _gpu_note(task)  # before the task looks live (REAP_GRACE): it may probe model servers
    # a self-review stopped from outside (an update before it ran, wb stop, a signal, a reaped
    # runner) goes on here: without its green tree, the resumed session that read on was stopped
    # as stuck on a green change, the step counted against it (#1228, 2026-11-24)
    task.set_status(round=n + 1, context="fresh", phase="queued", last="resumed by the reviewer",
                    round_for="resume", self_review_tree=runner.carried_tree(task),
                    **runner.step_noted(notes))  # a smaller step's note carried on (#1300)
    task.event({"ts": store.now(), "round": n + 1, "kind": "resumed",
                "text": f"{_actor()} resumed the task in a fresh session"})
    _credit_turn(task)
    spawn_runner(task)
    _ack_all(task, upto=handled)  # the stuck or failed notice is handled: wb wait must not hand it out again
    print(f"resumed {name} in a fresh session (round {n + 1})")
    _say(gpu)
    _say(lessons.nudge(task))


def _left_out(task: store.Task, wrote: list[str], include: bool) -> list[str]:
    """The ignored files changed in the worktree that a commit of it leaves out (runner.hand_left,
    since the agent stopped, and runner.shell_left, since its first round, #1210; with
    ``include``, less the ignored ones of ``wrote`` it adds); [] when git can't say. A .csv Claude
    wrote beside its module under lib/ was dropped without a word, and deleted with the worktree
    (#1179's review, 2026-11-24)."""
    try:
        left = gitops.ignored_files(task.worktree, runner.hand_left(task) + runner.shell_left(task))
        return sorted(set(left) - set(gitops.ignored_files(task.worktree, wrote) if include else ()))
    except (gitops.GitError, OSError) as e:
        # read as none, so none is copied to left-out/ and no line of the command names one: an
        # accept then removes the worktree with the only copy, and nothing said so (the
        # reviewers, 2026-12-06). git's call without the files it was asked about (console.argv
        # cuts at its `--`), and git's answer
        console.say("wb", "the files a commit leaves out could not be listed: none is copied or said",
                    task=task.name, err=_log_why(e))
        return []


LEFT_KEPT_MAX = 64 << 20  # bytes of left-out files wb accept copies; past it the worktree stays


def _keep_left(task: store.Task, left: list[str]) -> tuple[str, bool]:
    """wb accept's note for the files the commit leaves out (_left_out), a copy of them kept in
    the task's `left-out/` first, as the worktree goes next. With it, whether the worktree must
    stay: a copy that failed (a read-only left-out/, a full disk) was passed over, "a copy is in"
    said, and the worktree removed with the only one (#1787, 2026-12-04); past NEW_FILES_MAX files
    or LEFT_KEPT_MAX bytes nothing is copied and the worktree stays too: "they go with the
    worktree" removed a 70 MB measurements file in the same command (the fix's review). An
    install's or a test run's files never reach here (runner.hand_left filters them)."""
    root, dest = Path(task.worktree), task.dir / "left-out"
    sizes = {}
    for p in left:
        with contextlib.suppress(OSError):
            if stat.S_ISREG((st := os.lstat(root / p)).st_mode):
                sizes[p] = st.st_size
    if not sizes:
        return gitops.left_out_line(left, task.worktree), False
    if len(sizes) > gitops.NEW_FILES_MAX or sum(sizes.values()) > LEFT_KEPT_MAX:
        console.say("wb", "the files the commit leaves out are too many or too large to copy: the worktree stays",
                    task=task.name, n=len(sizes), bytes=sum(sizes.values()))
        return gitops.left_out_line(left, task.worktree, gone=True), True
    unsaved, why = [], ""
    for p in sizes:
        try:
            (dest / p).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(root / p, dest / p, follow_symlinks=False)
        except OSError as e:
            unsaved.append(p)
            why = why or (e.strerror or str(e))
    if unsaved:  # counts and the system's reason: never the files' names (they are the work)
        console.say("wb", "files the commit leaves out could not be copied: the worktree stays", task=task.name,
                    n=len(unsaved), of=len(sizes), why=console.foreign(why, 120))
    else:
        console.detail("wb", "files the commit leaves out copied to the task's left-out/", task=task.name,
                       n=len(sizes), bytes=sum(sizes.values()))
    return gitops.left_out_line(left, task.worktree, kept=dest, unsaved=unsaved, why=why), bool(unsaved)


def _resume_prompt(asks: list[str], notes: str) -> str:
    """wb resume's round: RESUME with the step's instructions (runner.round_asks) and the notes
    folded in (runner.folded_notes' text), as the day cap's look ahead must count it (#1173)."""
    return (runner.RESUME.format(asked=runner.ASKED.format("\n\n".join(asks)).rstrip() if asks else "")
            + (f"\n\n{notes}" if notes else ""))


# `--path '*'` over the user's hidden list (2026-12-06): the list is the user's word that no agent
# reads a place, and `wb hide --remove` is refused to a model and to an unattended turn, yet one
# `wb allow <task> --path '*'` (or `wb start --allow-path '*'`, or --always for every task) from
# the same shell turned the lane off and the agent read every place on it, with "allowed the
# directory *" the only word said. With a list, that is the user's alone, as taking a place off it
# is; with none, as before. In the user's own terminal it goes through, and says what it lifts
LANE_OFF_REFUSED = ("--path '*' turns the lane off, and with it the user's hidden list ({n}: "
                    "commands.json \"hidden\", wb hide lists it), which only the user lifts, in a "
                    "terminal of their own, and nothing changed: name the directory the task "
                    "needs instead (--path <dir>)")
LANE_OFF_SAID = ("the hidden list ({n}: commands.json \"hidden\") hides nothing from {whom} "
                 "while {its} lane is off")


def _hidden_count() -> str:
    """"3 places" for the user's hidden list, "" for none."""
    n = len(context.commands_conf().get("hidden") or [])
    return f"{n} place{'s' if n != 1 else ''}" if n else ""


def _lane_off_refused() -> str:
    """Why this caller may not turn a lane off (`--path '*'`), or "": there is a hidden list,
    and a model's shell or an unattended turn runs this wb (LANE_OFF_REFUSED)."""
    if not (n := _hidden_count()) or not (store.under_model() or store.unattended()):
        return ""
    return LANE_OFF_REFUSED.format(n=n)


def _lane_dir(raw: str, guard: set[str] = frozenset(), task: store.Task | None = None) -> str:
    """A directory Claude adds to an agent's lane, made if it isn't there yet (the kernel's rule
    is on a real directory). Not through a link: the agent can plant one in its lane (/tmp/out ->
    another project), and the grant went to the link's target (the 2026-11-16 audit), so Claude
    names the real directory itself; nor a place the lane hides (context.lane_refusal); nor a
    place in the task's repo or its git directory (`guard`, context.repo_dirs), which
    context.writable leaves out of every lane: the grant was said "allowed", the agent restarted,
    and its retry was refused again (the 0.90 review); nor, for ``task``, a file its API lane hides
    (context.api_hidden_refusal, #1093). One that holds the repo is split around it."""
    if raw == "*":
        if why := _lane_off_refused():
            die(why, 3)
        return raw  # the lane off for this task
    given = os.path.abspath(os.path.expanduser(raw))
    real = os.path.realpath(given)
    if real != given:
        die(f"{raw} is a link to {real}: allow {real} itself if that is what the task needs")
    if why := context.lane_refusal(real) or context.kept_out(real) or (
            task and context.api_hidden_refusal(task, real)):
        die(why)  # kept_out: writable() would split the grant away, the retry refused (#912)
    if any(real == g or context._under(real, g) for g in guard):
        die(f"{raw}: inside the task's own repo or its git directory, which no lane may write (wb's "
            "git runs there, and a hook planted in it would run outside the lane); take what the "
            "task needs there yourself")
    path = Path(real)
    # a file not made yet (debug.keystore, a lockfile) is no directory: made as one, it broke the
    # next round's keytool or Gradle with 'Is a directory' and stayed (#670)
    if not path.exists() and path.suffix:
        die(f"{raw} doesn't exist and its name looks like a file's: allow the directory it goes "
            f"in ({path.parent}), or make {raw} first if it is a directory")
    if not path.exists():
        path.mkdir(parents=True)
    return str(path)


def tcp_port(text: str) -> int:
    """A TCP port number (wb allow --port), or argparse's refusal."""
    try:
        n = int(text)
    except ValueError:
        n = 0
    if not 0 < n < 65536:
        raise argparse.ArgumentTypeError(f"{text!r} isn't a TCP port (1-65535)")
    return n


def _permission_asked(task: store.Task) -> str | None:
    """The oldest permission request still open. status.asking is the oldest question of any
    kind, and `wb allow` answered a plain question asked before the request with its leave,
    the request left open (the 0.90 review)."""
    def made(qid):
        try:
            return (task.dir / "ask" / f"{qid}.json").stat().st_mtime
        except OSError:  # the agent can delete its ask files
            return float("inf")
    perms = [q for q, k in (task.status.get("asks") or {}).items()
             if k == "p" and ask_mcp.is_open(task, q)]
    return min(perms, key=lambda q: (made(q), q), default=None)


def cmd_allow(a):
    """Let a task's agent run commands outside the everyday list (context.ALLOWED_COMMANDS), or
    use a directory outside its lane (--path, context.writable) or connect to a TCP port the lane
    refuses (--port, context.deny_ports): for this task, or --always for every task. A pending
    request is answered, and a running agent is restarted on its session at
    once so the new rule applies (OpenCode reads it at start, the lane is drawn at start)."""
    task = need(a.name)
    if door.is_door(task):  # its lane is the profile's, which takes no grant (2026-12-07)
        door.refuse(task, "wb allow")
    pats = [p.strip() for p in a.pattern if p.strip()]
    # an API task's lane never reads what local_only marks: the grant went to the provider, and
    # the skill leans towards yes on a PERMISSION ask (#1268, the bar loop, 2026-11-24). Before
    # _lane_dir, which makes a directory not there yet
    for d in [p for p in a.path or [] if p.strip()] if runner.api_task(task) else ():
        if key := privacy.local_only_place(d):
            die(f"{privacy.home_path(key)} is local-only (commands.json \"repos\") and {a.name} is on "
                f"API ({task.spec.get('provider') or 'its provider'}), whose lane never reads it: take "
                "what the task needs from it yourself, or the user lifts local_only there", 3)
    dirs = [_lane_dir(p, context.repo_dirs(task), task) for p in a.path or [] if p.strip()]
    ports = list(dict.fromkeys(a.port or []))
    refused = context.daemon_ports()  # the Emacs MCP ports its registry names too (2026-12-06)
    if free := [p for p in ports if p not in refused]:  # nothing to lift: say so
        die(f"the lane doesn't refuse TCP port {', '.join(map(str, free))} (only local daemons' "
            f"{', '.join(map(str, sorted(refused)))}): the agent can connect to it "
            "already, so a refusal there is something else")
    if not pats and not dirs and not ports:
        die("nothing to allow")
    context.commands_conf()  # refused unless it parses, before any grant: rewriting it would lose it
    said = ", ".join([f"`{p}`" for p in pats] + [f"the directory {d}" for d in dirs]
                     + [f"TCP port {p}" for p in ports])
    text = (f"Your reviewer allowed {said}" + (" from now on" if a.always else " for this task")
            + ". Run it again now and carry on." + (f" {a.text.strip()}" if a.text else ""))
    # the answer as written, before any grant (#605): a guess at the words around --text let
    # many patterns past it, the grants were saved and write_answer's refusal was a traceback
    if why := ask_mcp.too_long(text):
        die(f"--text: {why} ({task.worktree})")
    for key, new in (("allow", pats), ("paths", dirs), ("ports", ports)):
        if not new:
            continue
        context.grant(task, key, new)
        if a.always:
            context.allow_always(key, new)
    # how many of each, the directories and ports as they are: never a command's pattern (a
    # command line can hold a credential) nor --text. --always writes every task's list
    (console.say if a.always else console.detail)(
        "wb", "allow --always: every task's grants changed" if a.always else "allow: the task's grants changed",
        task=a.name, commands=len(pats), paths=", ".join(console.where(d) for d in dirs) or None,
        ports=",".join(map(str, ports)) or None, by=_log_by())
    task.event({"ts": store.now(), "round": task.status.get("round"), "kind": "allow",
                "text": f"allowed {said}" + (" always" if a.always else "")})
    qid = _permission_asked(task) or task.status.get("asking")
    handled = None
    if qid and ask_mcp.is_open(task, qid):
        handled = store.now()  # the request is answered: handled, as wb answer does
        if not ask_mcp.answer_once(task, qid, text):  # answered or closed meanwhile (#938)
            handled = None
    if (phase := task.status.get("phase")) in LIVE and runner_alive(task):
        store.append_jsonl(task.dir / "steer.jsonl", {"ts": store.now(), "text": text, "now": True})
        print(f"allowed {said} on {a.name}" + (" (always)" if a.always else "") + ": "
              + _when_delivered(task, phase, "the agent restarts on its session with it"))
    else:
        print(f"allowed {said} on {a.name}" + (" (always)" if a.always else "")
              + ": it applies from the next round")
    if "*" in dirs and (n := _hidden_count()):  # the user's own terminal (_lane_off_refused)
        print("note: " + LANE_OFF_SAID.format(n=n, whom="every task" if a.always else a.name,
                                              its="the" if a.always else "its"))
    _ack_all(task, upto=handled)


HIDE_REMOVE_REFUSED = ("wb hide --remove: only the user takes a place off the hidden list, in "
                       "a terminal of their own, and nothing changed (hiding more is open to "
                       "you: wb hide <path>)")


def _hide_gap() -> str:
    """What makes the hidden list hide nothing on this machine now, or "": no lane is drawn
    here (no Landlock, no sandbox-exec), or commands.json `"paths": ["*"]` turns it off. `wb
    hide` said "hidden from every agent's lane" all the same (2026-12-06)."""
    if not lane.held():
        return "this machine draws no lane (no Landlock, no sandbox-exec: wb doctor)"
    if not context.lane_on():
        return 'commands.json "paths": ["*"] turns every lane off'
    return ""


def _lanes_off() -> list[str]:
    """The open tasks whose own grants turn their lane off (`--path '*'`)."""
    return [t.name for t in store.all_tasks() if t.status.get("phase") not in store.CLOSED
            and "*" in (context.grants(t).get("paths") or [])]


def _no_delegate(command: str, what: str) -> None:
    """Refuse a delegate's token (#1724: WB_ACTOR `web:<name>`, a Settings write the chat's API
    asked for) what only the user decides, as the Console's Stop is refused one (_owners_alone):
    it speaks as the user, and a leaked one could undo the user's protections. The user's own page
    (WB_ACTOR `web`) is the user (2026-12-07: Settings' Sandboxes and Hidden from agents)."""
    if store.web_child() and (name := store.web_via()):
        die(f"{command}: {what} is the user's alone, never a token's that speaks for them ({name}): the "
            "user does it in Settings or in a terminal of their own", 3)


def cmd_hide(a):
    """`wb hide`: the user's hidden list (commands.json `hidden`, context.user_hidden,
    2026-12-06), the places every agent's lane hides for reading and writing beyond the
    credentials it knows by name: what code can't name, a personal settings file, a mail store,
    an outbox, any private directory. Bare, it lists them, each one no lane can honour said so
    (context.hidden_unmet) and each that would break tasks (context.hidden_breaking); with a
    path it adds one, the user's or a driver's (hiding more is never the dangerous direction),
    refused when no lane could honour it or every lane needs it (context.hidden_breaks);
    `--remove` takes one away, the user's alone: refused in a model's shell and for an
    unattended turn. Never an agent's, to read or to change. Lanes are drawn at a round's
    start: a change holds from each task's next round. Where nothing is hidden (no lane here,
    the lane off, a task's own `--path '*'`) it says so (_hide_gap)."""
    if store.caller_kind() == "agent":
        die("wb hide: the user's hidden list is never an agent's to read or change", 3)
    if a.remove is not None and a.path is not None:
        die("wb hide [<path>] | wb hide --remove <path>: one at a time", 2)
    raw = a.remove if a.remove is not None else a.path
    gap = _hide_gap()
    off = [] if gap else _lanes_off()
    if raw is None:
        entries = context.commands_conf().get("hidden") or []
        unmet, breaking = dict(context.hidden_unmet()), dict(context.hidden_breaking())
        if not entries:
            print("nothing on the hidden list: wb hide <path> adds a file or directory every "
                  "agent's lane then hides (beyond the credentials, mail and browser files it "
                  "hides by name)")
            return
        print("hidden from every agent's lane (commands.json \"hidden\"):" if not gap else
              f"on the hidden list (commands.json \"hidden\"), which hides NOTHING here: {gap}:")
        for e in entries:
            place = context.hidden_place(e)[0]
            print(f"  {e}" + (f"  NOT HIDDEN: {unmet[e]}" if e in unmet else
                              f"  BREAKS TASKS: {breaking[e]}" if e in breaking else
                              "" if os.path.lexists(place) else "  (not there yet: kept)"))
        if off:
            print(f"not hidden from {', '.join(off)}: its lane is off (--path '*')")
        return
    if not raw.strip():
        die("wb hide <path>: a file or a directory", 2)
    # as a shell reads it: `~` expands, a relative path is from here. Kept with `~` for the home
    typed = os.path.expanduser(raw.strip())
    if typed.startswith("~"):
        die(f"{raw}: its ~name names no user here")
    entry = privacy.home_path(os.path.abspath(typed))
    if a.remove is not None:
        if store.under_model():
            die(HIDE_REMOVE_REFUSED, 3)
        if refused := user_decides("a place comes off the hidden list", f"wb hide --remove {raw}"):
            die(refused, 3)
        _no_delegate("wb hide --remove", "taking a place off the hidden list")
        listed = context.commands_conf().get("hidden") or []
        if not context.set_hidden(raw if raw in listed else entry, False):
            die(f"{raw} isn't on the hidden list (wb hide lists it)")
        still = context.lane_refusal(entry)  # one of the lane's own: credentials, Emacs's directory
        print(f"no longer on the hidden list: {entry}, from each task's next round"
              + ("; every lane still hides it as one of its own (credentials, a personal "
                 "profile, workbench's files)" if still else ""))
        return
    place, why = context.hidden_place(entry)
    if why or (why := context.hidden_breaks(place) or context.hidden_unmet_why(place)):
        die(f"{raw}: {why}; nothing changed")
    added = context.set_hidden(entry, True)
    real = os.path.realpath(place)
    inside = [t.name for t in store.all_tasks() if t.status.get("phase") not in store.CLOSED
              and any(context._under(w, real) for w in context.task_work(t))]
    print((f"hidden: {entry}" if added else f"already on the hidden list: {entry}")
          + (", from every agent's lane (each task's next round)" if not gap else
             f", on the list, which hides NOTHING here: {gap}")
          + ("" if os.path.lexists(place) else "; not there yet: kept for when it is")
          + (f"; {', '.join(inside)} keeps its own repository inside it until it closes"
             if inside else "")
          + (f"; not from {', '.join(off)}, whose lane is off (--path '*')" if off else ""))


def cmd_profiles(a):
    """`wb profiles` (2026-12-07): the sandbox profiles (profiles.py: a sandboxed agent with
    exactly one MCP server, `mail`, `browse`), each a file in ~/.config/workbench/profiles/.
    Bare, the verify command: a line per profile, `mail: ok` or `mail: cannot run: <what is
    missing> (<the fix>)`, then its description; exit 0 when every profile can run, 1 otherwise
    (its answer, never a refusal: nothing is said on stderr). `--json`: the list GET
    /api/v1/thread/new answers as `profiles`. `add` writes one file, the user's alone to decide:
    refused in an agent's shell and where nobody is at the computer (a headless conversation, a
    scheduled run); a driver runs it on the user's word, having shown them the file first. What
    that holds and what it does not: profiles.py's "what the user confirmed"."""
    from . import profiles
    if a.profiles_cmd == "add":
        if store.caller_kind() == "agent":
            die("wb profiles add: a sandbox profile is the user's to add, never an agent's", 3)
        if refused := user_decides("a sandbox profile is added",
                                   f"wb profiles add {a.name} --server <name> --model {a.model}"):
            die(refused, 3)
        _no_delegate("wb profiles add", "a sandbox profile")
        try:
            p, replaced = profiles.add(a.name, a.server, a.model, role=a.role, socket=a.socket,
                                       description=a.description, force=a.force, by=_ran_by(),
                                       private=a.private)
        except profiles.Refused as e:
            die(f"wb profiles add: {e}", e.code)
        print(profiles.wrote_line(p, replaced))
        return
    if a.profiles_cmd == "remove":  # 2026-12-07: Settings' Remove; gated exactly as add
        if store.caller_kind() == "agent":
            die("wb profiles remove: a sandbox profile is the user's to remove, never an agent's", 3)
        if refused := user_decides("a sandbox profile is removed", f"wb profiles remove {a.name}"):
            die(refused, 3)
        _no_delegate("wb profiles remove", "a sandbox profile")
        try:
            path = profiles.remove(a.name, by=_ran_by())
        except profiles.Refused as e:
            die(f"wb profiles remove: {e}", e.code)
        print(f"removed {console.where(path)}: profile {a.name} (its server and the cards that name it are untouched)")
        return
    found = profiles.verdicts()
    print(json.dumps(profiles.detail(found)) if a.json else "\n".join(profiles.lines(found)))
    if not all(ok for _, ok, _ in found):
        sys.exit(1)


# A program given a token and run in a lane (2026-12-07, the builders' pathways): the user's own act,
# in their terminal. From a model's or an agent's shell (store.under_model), a headless conversation or
# a scheduled run (store.unattended) it is refused in one line, as minting a delegate's token is
# (AS_USER_REFUSED): an agent that could run a program of its choosing with a token would hand that
# token on, and nobody would have chosen the program.
SANDBOX_RUN_REFUSED = ("wb sandbox-run: a program is given a token and run in a lane only by the user, in "
                       "their own terminal, never from a model's or an agent's shell")


def cmd_sandbox_run(a):
    """`wb sandbox-run [--token NAME] [--dir DIR] [--read PATH]... -- PROGRAM [ARGS...]`
    (sandbox_run.py): the program in an empty lane whose network is the web app's port alone;
    exits with its status. Refused (exit 3, nothing run) under a model or unattended, where the
    lane can't hold, or for a token that can't be given."""
    from . import sandbox_run
    if store.under_model() or store.unattended():
        die(SANDBOX_RUN_REFUSED, 3)
    argv = a.argv[1:] if a.argv[:1] == ["--"] else a.argv
    if not argv:
        die("wb sandbox-run [--token NAME] [--dir DIR] [--read PATH]... -- PROGRAM [ARGS...]", 2)
    if a.token_file and not a.token:
        die("--token-file goes with --token NAME", 2)
    try:
        code = sandbox_run.run(argv, token=a.token, token_file=a.token_file, workdir=a.dir, reads=a.read)
    except sandbox_run.Refused as e:
        die(f"wb sandbox-run: {e}", sandbox_run.REFUSED_EXIT)
    sys.exit(code)


def cmd_steer(a):
    """A note to a running agent: delivered when its current run ends, or at once with --now."""
    task = need(a.name)
    _no_agent(task, "wb steer")  # #1652
    reap(task)
    phase = task.status.get("phase")
    if phase not in ("queued", "running", "testing", "asking") or not runner_alive(task):
        die(f"{a.name} is {phase}, not running: use wb feedback (or wb answer for a question)")
    text = (Path(a.message).read_text() if a.message else a.text).strip()
    if not text:
        die("empty note")
    if a.step:  # a smaller step: the agent finishes this part and stops (#95)
        text = runner.STEP_NOTE + text  # the runner knows a step round by it (#1300)
    store.append_jsonl(task.dir / "steer.jsonl", {"ts": store.now(), "text": text, "now": a.now})
    task.event({"ts": store.now(), "round": task.status.get("round"), "kind": "steer",
                "now": a.now, "text": text})
    progress.record(task, "smaller" if a.step else "hint")  # recorded, unsaid (#1322)
    if phase in ("testing", "queued"):
        print(f"note queued for {a.name}: " + _when_delivered(task, phase, ""))
    elif a.now:
        print(f"interrupting {a.name}: it stops within a few seconds and continues with your note")
    else:
        print(f"note queued for {a.name}: delivered when its current run ends, before the tests")


def cmd_progress(a):
    """The user's opt-in to progress checks (#95): on, off, or what it is. --after alone moves
    the threshold of checks already on (it was ignored, and "on: …" printed as if saved: #602)."""
    if a.after is not None and a.state == "off":
        die("--after goes with on: wb progress on --after MIN")
    if a.after is not None and a.after != 0 and progress.user_after({"after": a.after}) is None:
        die("--after is minutes of active work: a positive number, or 0 to clear it")  # #1401
    if a.after is not None and not a.state:
        if not progress.settings().get("on"):
            die("progress checks are off: wb progress on --after MIN")
        a.state = "on"
    if a.state:
        progress.set_enabled(a.state == "on", a.after)  # --after kept unless given (0 clears it, #578)
    s = progress.settings()
    after = progress.user_after(s)
    print("progress checks: " + (f"on: a task past {after:g} min of active work" if after
                                  else "on: a task past its typical length of active work (until a model "
                                  f"and size have {progress.TYPICAL_MIN} timed tasks: "
                                  + ", ".join(f"{m} min {k}" for k, m in progress.DEFAULT_MIN.items()) + ")")
          + " gets a check and a recommendation, again at 2x and 4x it" if s.get("on") else
          "progress checks: off (the default): check-ins only as --checkin sets them")


def _when_delivered(task: store.Task, phase: str, running: str) -> str:
    """When a note reaches the agent: --now promised "within a few seconds" while the tests ran
    (up to the test timeout) or the task waited for the GPU (the 2026-11-16 audit), and the
    GPU's wait before a round's tests (--unload-for-tests) read as `running` (#943's review)."""
    if phase == "testing":
        return (f"its tests are running (up to {int(task.spec.get('test_timeout') or 900)}s); "
                "the agent gets it when they end")
    if phase == "queued":  # an API task waits for a provider slot, never the GPU (#1112, 2026-11-23)
        return (("it is waiting for a provider slot or its setup" if runner.api_task(task) else
                 "it is waiting for the GPU or its model") + ", before a round or a round's tests; "
                "the agent gets it when the round starts, or once the tests end")
    return running


def cmd_note(a):
    """Claude's own words in the task's transcript: a captain's log entry the user sees."""
    task = need(a.name)
    task.event({"ts": store.now(), "round": task.status.get("round"), "kind": "captain",
                "text": a.text.strip()})
    _ack_all(task)
    print(f"noted on {a.name}")


def _coding_gate(task: store.Task, user: bool) -> None:
    """Orchestrator coding (#92): taking a task over is writing its code, so outside "decide"
    it needs the user: their yes recorded for this task (wb coding allow), or their own command
    (the hand-back, which passes --user)."""
    mode = coding_mode()
    # Orchestrator only (2026-12-07): the user's switch is their say, so a takeover needs no other
    if mode == "decide" or user or coding_allowed(task) or routes.solo():
        return
    if mode == "ask":
        die(f"{CODING_LABEL} is {CODING['ask'][0]}: ask the user; on their yes, wb coding allow "
            f"{task.name}, then take it over. Unanswered, the work stays with the agent", 3)
    die(f"{CODING_LABEL} is {CODING['only'][0]}: report the blocker to the user and keep the work "
        f"with the agent (wb feedback, a smaller step); they say when you write code "
        f"(then wb coding allow {task.name} --edit \"…\" --said \"<their words>\")", 3)


def use_line(task: store.Task) -> str | None:
    """What a task's agent has used of its experiments so far, live (#857), and each one set but
    off for this task with why (task.json `experiments_off`), or None when neither."""
    on = [k for k, v in (task.spec.get("experiments") or {}).items() if v]
    off = task.spec.get("experiments_off")
    out = [f"{k}: off for this task ({why})" for k, why in (off if isinstance(off, dict) else {}).items()
           if isinstance(why, str)]
    if on:
        st = task.status
        used = st.get("experiment_use") or {}
        out.append("; ".join(f"{k}: {used.get(k, 0)} call(s)" for k in on)
                   + f"; whole reads of files over {context.LONG_FILE_LINES} lines: {st.get('long_reads', 0)}")
    return "\n".join(out) or None


USE_RECENT = 5  # the tasks with an experiment on that wb experiment reports its use over


def use_recent(name: str) -> str:
    """Whether the agents used experiment ``name`` in the latest tasks that had it on (bench
    replays and trials too), "" before any did: on and installed said nothing of whether the agent
    ran it, and it never had in 14 replays (#857)."""
    rows = [r for r in store.results(trials=True) if name in (r.get("experiments") or ())
            and "experiment_use" in r][-USE_RECENT:]
    if not rows:
        return ""
    calls = [(r.get("experiment_use") or {}).get(name, 0) for r in rows]
    return (f"; the agent used it in {sum(c > 0 for c in calls)} of the last {len(rows)} task(s) "
            f"with it on ({sum(calls)} call(s))")


def experiment_lines() -> list[str]:
    """One line per experiment: its setting and whether it can work here (probe installed)."""
    on = context.experiments()
    out = []
    for name in context.EXPERIMENTS:
        best = "; on is recommended" if name == "probe" and context.PROBE_RECOMMENDED else ""
        if on[name] == "off":
            out.append(f"{name}: off (wb experiment {name} on)" + best)
        elif name == "probe" and not (path := context.probe_bin()):
            out.append(f"{name}: {on[name]}, but not set up: no probe with `symbols` is on PATH, so it "
                       f"changes nothing yet (probe, a code-search tool: {context.PROBE_HOME}; "
                       f"its release binary from {context.PROBE_RELEASES}, not crates.io's "
                       "probe-code 0.6.0)" + best)  # the recommendation, set up or not (review, 2026-11-21)
        else:
            found = _tool_version([path])[1] if name == "probe" else ""
            out.append(f"{name}: {on[name]}" + (f" and working ({found})" if found else "")
                       + use_recent(name) + best)
    return out


def cmd_experiment(a):
    """List the experiments, or turn one on or off for the tasks started from now on."""
    if a.name is None:
        for name, what in context.EXPERIMENTS.items():
            print(f"{name}: {what}")
        print("\n".join(experiment_lines()))
        return
    if a.name not in context.EXPERIMENTS:
        die(f"no experiment {a.name} (wb experiment lists them)")
    # an old level of probe's still sets on, unshown (the owner, 2026-11-22, #857: off and on, on
    # is large files only): a running A/B calls `wb experiment probe adaptable`
    if a.state not in (None, "on", "off", *context.OLD_LEVELS.get(a.name, ())):
        die(f"{a.name} is on|off")
    if a.state is not None:
        context.set_experiment(a.name, a.state)
    print(next(r for r in experiment_lines() if r.startswith(f"{a.name}:"))
          + ("; tasks already started keep theirs" if a.state is not None else ""))


def splash_on() -> bool:
    """Whether the pane opens with its animation (#963): on unless splash.json says off."""
    d = store.read_json(store.home() / "splash.json")
    return not (isinstance(d, dict) and d.get("on") is False)  # as the mod's splashOn reads it


def cmd_splash(a):
    """The pane's opening animation on the first /workbench of a session (#963): show it, or
    turn it on or off. The mod's Settings row runs this and reads splash.json back; the mod
    keeps no setting of its own."""
    if a.state:
        store.write_json(store.home() / "splash.json", {"on": a.state == "on", "ts": store.now()})
    print("opening animation: " + ("Enabled (default): the first /workbench of a session plays it; "
                                   "any key skips it" if splash_on() else "Off: the Tasks page opens at once"))


# wb settings (#1287): the web app's Settings rows (settings.py, the source of truth), for Claude
# to explain the options and, when the user asks for it in the conversation, change one
# through the same writer the web app uses (the owner, 2026-11-24: "claude is an interactive
# assistant to the web panel, in case a user gets confused about the options"; "We trust Claude")
SETTINGS_GROUPS = {**routes.LABELS, "shared": "Shared", "web": "Web app", "gpu": "GPU", "api": "API", "terminal": "Terminal",
                   "experimental": "Experimental", "studio": "Studio", "asking": "Asking first", "addrole": "Add a role",
                   "media": "Media engines", "console": "Console", "hidden": "Hidden from agents",
                   "sandboxes": "Sandboxes", "addprofile": "Add a profile"}
SETTINGS_SET = ("wb settings set <key> <value> changes one, when the user asks for that change or as you learn how "
                "they want Workbench to run (said in a line with its way back; spend, limits, GitHub posting and "
                "Asking first only on their word)")


def settings_lines(rows: list[dict]) -> list[str]:
    """wb settings: each row by group, `key: label: value`, then its choices, `*` the current
    one, each with its line (an API model's, its label alone; of an API row's, the ones in use
    alone); a read-only row says so."""
    from . import settings  # it imports this module
    out: list[str] = []
    group = None
    for r in rows:
        if r["group"] != group:
            group = r["group"]
            # a role of the user's own by its label; a sandbox profile's card by its name (2026-12-07)
            out.append(SETTINGS_GROUPS.get(group) or (f"Sandbox profile {group.partition(':')[2]}"
                                                      if group.startswith(settings.PROFILE_GROUP) else routes.label(group)))
        kind = r["kind"]
        if kind == "form":  # Add a role (#1625), a role's Used for and skill upload (#1652)
            head, _, role = r["key"].partition("-")
            how = {"usedfor": f"wb route {role} --used-for TEXT (now: {r.get('brief') or 'not set'})",
                   "skillup": f"wb route {role} --skill-from <SKILL.md or its directory>"}.get(
                       head, "wb route add <name> --label TEXT --used-for TEXT [--generator <kind>:<engine>], then "
                             "its side as any role's")
            how = {"add-profile": "wb profiles add <profile> --server NAME --model local|any [--private] [--role ROLE] "
                                  "[--description TEXT] [--socket PATH]",
                   "hide-add": "wb hide <path>"}.get(r["key"], how)  # Sandboxes, the hidden list (2026-12-07)
            out.append(f"  {r['key']}: {r['label']}: {how}, on the user's ask")
            continue
        if kind == "note":
            out.append(f"  {r['text']}")
            continue
        if kind == "info":
            out.append(f"  {r['key']} (read-only): {r['text']}")
            continue
        if kind == "number":
            v = r["value"]
            now = "off" if v is None else routes.money(v) if r.get("unit") == "usd" else \
                f"{routes.money(v)} a request" if r.get("unit") == settings.STUDIO_UNIT else f"{v:g} per kWh"
            out.append(f"  {r['key']}: {r['label']}: {now}. {r['says']} Takes a number, or off.")
            continue
        # the studio's (the Studio view's rows): what each says in words, never the page's text or
        # the whole look, which `wb studio` prints
        if kind == "page":
            now = f"{r['lines']} lines, version {r['version']}" if r.get("version") else "not written"
            # kept up to date by the driver as it learns the user, unasked (the owner, 2026-12-02:
            # "automatically updated by claude/orchestrators"); "on the user's ask" here told the
            # driver the opposite of the asks line printed below it
            out.append(f"  {r['key']}: {r['label']}: {now} (wb studio page prints it; --set-file F --base V "
                       "writes it: keep it up to date as you learn the user, each change said in a line)")
            continue
        if kind == "found":
            doc = r.get("found") or {}
            c = doc.get("counts") or {}
            now = (f"{c.get('apps', 0)} apps · {c.get('connected', 0)} connected · {c.get('commands', 0)} commands, "
                   f"found by {doc.get('who') or '?'} {ago(doc['ts'])} ago" if isinstance(doc.get("ts"), (int, float))
                   else "not looked yet")
            out.append(f"  {r['key']} (read-only): {r['label']}: {now} (wb studio looks again)")
            continue
        if kind == "learned":
            out.append(f"  {r['key']} (read-only): {r['label']}: {len(r.get('notes') or [])} (wb studio learned); "
                       f"standing notes: {len(r.get('user_notes') or [])} (wb notes)")
            continue
        if kind == "choose":
            out.append(f"  {r['key']} (read-only): {r['label']}: {len(r.get('choose') or [])} lines"
                       + (", before the last change to How you work" if r.get("stale") else ""))
            continue
        if kind == "asking":  # Settings' Asking first card (#1720): its topics' lines are wb studio ask's
            out.append(f"  {r['key']}: {r['text']} (wb studio asks says why; wb studio ask <topic> "
                       "never|always|default --said \"<the user's words>\" writes a topic's line)")
            continue
        choices = r.get("choices") or []
        if kind == "action":
            out.append(f"  {r['key']}: {r['text']}")
            if r["key"] == settings.STUDIO_USER_DROP:
                # a Drop per wb note was up to 20 lines of 300 characters that the driver's
                # user-notes block already holds (#1751's second review, 2026-12-04): the learned
                # row's count says how many, `wb notes` lists them
                continue
        else:
            out.append(f"  {r['key']}: {r['label']}: {r['value'] if r['value'] is not None else 'none'}")
            if r["value"] not in [c["value"] for c in choices] and r.get("says"):
                out.append(f"      {r['says']}")
        # an API row lists every catalog model now, a group per provider (#1617, 2026-11-27): here only
        # the ones in use, as 111 models four times over was 444 lines for Claude to read
        # never the row's own value: a pin outside In use kept its `*` line (#1617's review, 2026-11-27)
        rest = [c for c in choices if r.get("other") and c["value"] != r["value"]
                and c.get("group") not in (None, settings.IN_USE, "GPU")]
        # an online service's models counted, never listed, but the one chosen: Studio and media's rows list
        # them now (2026-12-04), a service lists hundreds, five kinds over and each role's Engine too
        online = [c for c in choices if c.get("service") and c["value"] != r["value"]]
        for c in choices:  # an API model's line is its name, provider and price: its says only repeat them
            if c in rest or c in online:
                continue
            mark = "*" if kind == "choice" and c["value"] == r["value"] else " "
            out.append(f"    {mark} {c['value']}: {c['label']}" + ("" if r.get("other") else f". {c['says']}"))
        if online:
            out.append(f"      and {len(online)} online service model{'' if len(online) == 1 else 's'} "
                       "(wb image, wb audio or wb video --list names them)")
        if r.get("other"):
            out.append(f"      or any of the {len(rest)} other API models' exact provider/model id (wb models lists them)"
                       if rest else "      or any API model's exact provider/model id (wb models lists them)")
    out.append(SETTINGS_SET)
    return out


def cmd_settings(a):
    """List every Settings row, or set one as Claude (#1287): through settings.apply, wb's own
    command for the row run with this environment, so under Claude Code a change wb route gates
    (a role to API, the cap) still waits for the mod's dialog. A change that went through is a
    settings-changes.jsonl row that child logs (cli.main), by claude (opencode under an OpenCode
    driver, terminal outside both)."""
    from . import settings  # it imports this module
    if a.action == "offers":  # the web's changes due a word to the driver (#1334)
        got = settings.offers(spend=a.if_due)
        if a.json:
            print(json.dumps(got))
        else:
            for r in got["offers"] + got["notes"]:
                print(r["text"])
        return
    if a.action == "help":  # an old web offer still true? (#1557's review: the mod asks before it offers)
        note = settings.help_now(a.key)
        print(json.dumps({"key": a.key, "help": note}) if a.json else note or "", end="\n" if a.json or note else "")
        return
    if a.action is None:
        rows = settings.rows(fresh=True)
        print(json.dumps(rows) if a.json else "\n".join(settings_lines(rows)))
        return
    said = a.said if a.said is None or a.said.strip() else die("--said is the user's own words", 2)
    # #1733's second review: busy and an Undo became wb route busy|undo, which a model's call runs
    # only on the user's words, and wb settings set had no way to pass them: the user's own ask
    # was refused. Said here in this command's own words, before anything runs
    # a setting is the user's (#1762): never another agent's request or a backlog's text
    if refused := user_decides("a setting changes", f"wb settings set {a.key} {a.value}"):
        die(refused, 3)
    try:
        if store.under_model() and said is None and settings.needs_said(a.key, a.value):
            die(f"{a.key} changes only on the user's words: wb settings set {a.key} {a.value} --said "
                "\"<their words>\"", 2)
        if a.dry_run:  # the mod's dialog: what the change's wb route --dry-run --json says
            code, out, err = settings.dry_run(a.key, a.value, said=said)
            print(out, end="")
            print(err, end="", file=sys.stderr)
            if err.strip():  # the dry run's own refusal: its words without the value asked for
                console.say("wb", "settings dry run refused", key=a.key, exit=code, said=_log_said(err, [a.value]))
            if code:
                sys.exit(code)
            return
        done = settings.apply(a.key, a.value, by="claude", said=said)
    except KeyError:
        die(f"no setting {a.key!r}: wb settings lists them", 2)
    except ValueError as e:
        die(f"{e}: wb settings lists its choices", 2)
    if not done["ok"]:
        said = done["said"]
        print(said if said.startswith("wb:") else f"wb: {said}", file=sys.stderr)
        # the row's own wb refused: its words without the value asked for (How you work's text)
        console.say("wb", "settings set refused", key=a.key, by=_log_by(), said=_log_said(said, [a.value]))
        sys.exit(3)
    print(done["said"])  # the row's own wb, its child, logged the change (cli.main, #1355)
    if done.get("help"):
        print(done["help"])


# The roles (#1014): wb route
ROUTE_CATALOG = "not in OpenCode's catalog: wb models lists the API models"
API_NOT_YET = ("is an API model, and this workbench doesn't start tasks on API models yet: wb "
               "route sets a role's (wb start --role, which runs it, comes next)")
# a provider's passing states: wb start goes on through these two with a note (#1088)
TRANSIENT = ("rate-limited by ", "can't reach ")
HEALTH = ("out of credit", *TRANSIENT)  # passing states: a role may name it
# whether wb start runs a task on an API model: on since #1016 (wb start --role, the keyhole of
# #1015). Off, such a start is refused before any dialog: the dialog once asked the user to send
# their code to a provider for a start that then refused (2026-11-23 review)
API_RUNS = True


# What only the user decides, where nobody at the computer can answer for them (#1762, 2026-12-04):
# a headless conversation another agent opened, or a scheduled fire (store.unattended). Refused at
# any Asking first level, no dialog shown and no approval read: before, the default level asked
# about neither roles nor spend, and another agent's request moved a role to API and raised the cap
USER_DECIDES = ("{who}: nobody at the computer can say yes for the user here, so {what} only on "
                "their own word, and nothing changed: the user decides, at the computer ({command}) "
                "or in the web app's Settings")


def user_decides(what: str, command: str) -> str:
    """The refusal of what only the user decides under store.unattended(), else ""."""
    who = store.unattended()
    return USER_DECIDES.format(who=who, what=what, command=command) if who else ""


def gate_refusal(what: str, command: str, tool: str = "workbench_route", topics=("roles", "spend")) -> str:
    """The refusal under Claude Code when the mod's dialog approved none of this (#1014), as
    patches' for a send (#1005): nothing Claude can type is the user's yes. Under an OpenCode
    driver (#1309) the same, naming the workbench plugin's ``tool``, whose form asks the user
    (#1314): nothing the driver types is either. In an agent's shell (WB_TASK, #1310) no dialog is
    the agent's: its reviewer or the user decides. Another driver's shell (`other`, 2026-12-02) has
    no dialog wb knows of: the user runs it in a terminal of their own. Reached only when Asking
    first asks about one of ``topics`` (routes.asked, #1720), so a driver's refusal names the line
    that stops the asking, which the user's own words write."""
    again = ask_off_hint(topics)
    if store.caller_kind() == "other":
        return (f"from a model's shell {what} only on the user's yes, and no dialog asks for it here, "
                f"so nothing changed: the user runs it in a terminal of their own: {command}{again}")
    if store.caller_kind() == "agent":
        return (f"in an agent's shell {what} only on the user's yes in the driver's dialog, and the "
                f"user approved none for this change, so nothing changed. Ask the reviewer "
                f"(ask_reviewer); or the user runs it in a terminal of their own: {command}")
    if store.caller_kind() == "opencode":
        return (f"in OpenCode {what} only through the workbench plugin's form, and the user "
                f"approved none for this change, so nothing changed (the plugin's {tool} tool asks "
                f"them; is the plugin loaded?). Or the user runs it {patches.PANE_OR_TERMINAL}: {command}{again}")
    if store.caller_kind() == "agy":
        agy_tool = "mcp_workbench_wb_" + tool[len("workbench_"):] if tool.startswith("workbench_") else tool
        return (f"in Antigravity CLI {what} only through the workbench plugin's prompt, and the user "
                f"approved none for this change, so nothing changed (the plugin's {agy_tool} tool asks "
                f"them; is the plugin installed? wb doctor says). Or the user runs it in a terminal of "
                f"their own: {command}{again}")
    return (f"in Claude Code {what} only through the workbench mod's dialog, and the user approved "
            f"none for this change, so nothing changed (is the mod loaded? wb doctor says). Or the "
            f"user runs it in a terminal of their own: {command}{again}")


def ask_off_hint(topics) -> str:
    """A refusal's way to stop being asked (#1720: every ask that remains offers "don't ask me
    about this again"): the topics asked about now, each the line the user's words write. "" for
    none asked (or an agent's call, which never writes one)."""
    on = [t for t in topics if t in studio.TOPICS and studio.asks(t)[0]]
    if not on or store.caller_kind() == "agent":
        return ""
    return ("; if the user says not to ask about this again: "
            + " and ".join(f'wb studio ask {t} never --said "<their words>"' for t in on))


def _skipped() -> list[tuple[str, str]]:
    """models.skipped_providers(), or none when OpenCode's config can't be read (doctor says so)."""
    try:
        return models.skipped_providers()
    except (RuntimeError, OSError, ValueError):
        return []


# Tailscale's addresses (CGNAT's 100.64/10), which ipaddress counts neither private nor global
TAILNET = ipaddress.ip_network("100.64.0.0/10")
LAN_SUFFIXES = (".local", ".lan", ".home.arpa", ".internal", ".localdomain", ".ts.net")
CONNECT_TOO = "a hosted provider's key: /connect in OpenCode adds it"


def _on_lan(host: str) -> bool:
    """Whether a host another machine answers is a private one (RFC 1918, link-local, ULA, a
    tailnet, a bare or .local name): a server of the user's, never a hosted cloud provider."""
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        name = host.lower().rstrip(".")
        return "." not in name or name.endswith(LAN_SUFFIXES)
    return ip.is_private or ip.is_link_local or ip in TAILNET


def _off_lan() -> dict[str, str]:
    """{provider: discovery's `local: true` hint} for each configured provider on another host of
    the LAN, not opted in. A public host (Together, Groq added by hand) is left out: its fix is a
    key, which the hint alone hid (#1109's review, 2026-11-23)."""
    try:
        rows = models.configured_providers()
    except (RuntimeError, OSError, ValueError):
        return {}
    # "isn't this machine": _scan's why for exactly this case (disabled ones are remote too)
    return {pid: why for pid, _, url, why, remote in rows
            if remote and "isn't this machine" in why and _on_lan(urlparse(url).hostname or "")}


def _runs_held(m: models.Model, seen: dict | None = None) -> bool:
    """Whether an API model's key is one a task can run with: stored by /connect (the keyhole
    holds it outside the lane), or in a variable of this environment the keyhole reads and the
    agent never gets (models.key_runs, #1189), or an Ollama cloud model's, which this machine's
    Ollama holds and no keyhole needs (runner.needs_keyhole). Refused, doctor's "set a role to use
    it" led nowhere, with a /connect that changes nothing for Ollama (#1077, 2026-11-23). GitHub
    Copilot's sign-in is held as a key (models.HELD_KEYS, in key_runs: #1191). And OpenCode Zen's
    free models with no key stored (models.keyless_free, #1193): Zen's own `public` goes through
    the keyhole in place of a key, so a user with no GPU and no key can try wb; another
    provider's keyless free model has nothing a task could send, and stays refused.
    ``seen``: {provider: answer} kept over a pass through the catalog (one config read each)."""
    if (m.cloud and m.key == "ollama") or models.keyless_free(m):
        return True
    if seen is None:
        return models.key_runs(m.provider, m.key)
    if (m.provider, m.key) not in seen:
        seen[m.provider, m.key] = models.key_runs(m.provider, m.key)
    return seen[m.provider, m.key]


def _catalog_miss(mid: str) -> str:
    """wb route's refusal of an id the catalog doesn't list: for a provider OpenCode holds no key
    for, its fix too (models.no_key_note): ROUTE_CATALOG alone led to another provider's model
    (#1529, 2026-11-26)."""
    if pid := models.keyless_provider(mid):
        return f"{ROUTE_CATALOG}; {models.no_key_note(pid)}"
    failed = models.hosted_error()
    return ROUTE_CATALOG + (f" (its read failed: {failed})" if failed else "")


def _route_api(mid: str, role: str) -> models.Model:
    """The API model a role may name: OpenCode's exact id (fragments never match an API id), of
    kind api, with a key a task runs with (_runs_held); else exit 3 with discovery's why."""
    m = models.lookup(mid)
    if m is None:
        die(_catalog_miss(mid), 3)
    if m.kind != "api":
        die(f"{mid} is a GPU model: wb route {role} --gpu {mid} pins it", 3)
    st = models.status(m)
    if not _runs_held(m):  # status wrote a key stored since the cache's read back (#1388)
        m = models.lookup(mid) or m
    # a server of the user's on another host of the LAN, not opted in, reads as an API provider
    # with no key: its own fix, never /connect, which a LAN server has no use for (#1109,
    # 2026-11-23); a public host keeps /connect, a hosted provider's fix (#1109's review). Nor
    # the keyhole's refusal of its package (#1066: a config provider's `npm` is
    # @ai-sdk/openai-compatible), which `local: true` makes moot: it runs as a GPU model then
    if not st["available"] and (st["why"].startswith("no key for ") or
                                st["why"] == models.keyhole_refusal(m)) and \
            (off := _off_lan().get(m.provider)):
        die(f"{mid} can't be a role's model: provider {m.provider}: {off}", 3)
    if not _runs_held(m) or (not st["available"] and not st["why"].startswith(HEALTH)):
        why = st["why"] if not st["available"] else (
            f"can't run: needs a key wb can hold outside the lane ({models.provider_name(m)}'s is "
            + ("none: a free model takes no key" if m.key == "none" else
               "Ollama's own login" if m.key == "ollama" else m.key or "not stored") + ")")
        fix = models.remedy(m, st) if not st["available"] else \
            f"store an API key for {models.provider_name(m)} with /connect in OpenCode"
        # once: "no key for p: run /connect …" came with its remedy's own /connect line (#1109)
        said = fix and (fix in why or "/connect" in why or "opencode auth login" in why)
        die(f"{mid} can't be a role's model: {why}" + (f": {fix}" if fix and not said else ""), 3)
    return m


def _route_gpu(wanted: str, role: str) -> str:
    """A role's GPU model: auto, or a GPU model as wb start --model takes one (a fragment too)."""
    if wanted == routes.AUTO:
        return wanted
    try:
        m = models.resolve(wanted)
    except KeyError as e:
        die(str(e).strip('"'), 3)
    if m.kind == "api":
        die(f"{m.id} is an API model: wb route {role} --api {m.id} sets it", 3)
    return m.id


def _who(mid: str) -> str:
    m = models.lookup(mid)
    return models.provider_name(m) if m is not None and m.kind == "api" else mid.split("/", 1)[0]


def _free(mid: str) -> bool:
    """Whether an API id is a free model (meter.is_free): the route line says privacy.FREE_LINE,
    and a change putting only free models on API asks no day cap (#1193)."""
    m = models.lookup(mid)
    return m is not None and m.kind == "api" and meter.is_free(m)


def _thinks(mid: str, thinking: str) -> str:
    """routes.change's ``thinks``: what API model ``mid`` does with that thinking setting, as its
    task would run it (routes.thinking_of, #1237); the setting itself for one not in the catalog."""
    m = models.lookup(mid)
    return routes.thinking_of(m, thinking) if m is not None and m.kind == "api" else routes.plain_thinks(mid, thinking)


def _route_argv(role, target, gpu, api, thinking, day, order=None, review=None, busy=None) -> list[str]:
    """The change as one canonical command (after `wb`): what the dialog approved and the gate
    compares, whatever spelling (an abbreviation, `--flag=value`) Claude used."""
    out = ["route", *([role] if role else []), *([str(target)] if target is not None else [])]
    for flag, v in (("--gpu", gpu), ("--api", api), ("--thinking", thinking), ("--thinking-review", review),
                    ("--day-usd", f"{day:g}" if day is not None else None),
                    ("--order", ",".join(order) if order is not None else None), ("--busy", busy)):
        if v is not None:
            out += [flag, v]
    return out


def start_line(name: str, m: models.Model) -> str:
    """The dialog's line for `wb start --model <API id>` (#1014), its thinking what the task will
    do (routes.thinking_of): `thinking off` was said for a model that can't turn it off (#1237)."""
    return f"start {name} on API {m.id} (not a role's choice) · your code goes to " \
           f"{models.provider_name(m)} · {routes.thinking_of(m, 'off')}"


def start_gate(name: str, m: models.Model) -> bool:
    """Under Claude Code, an OpenCode driver or an agent's shell (store.under_model: #1309,
    #1310), an API --model starts on the host's dialog's yes (#1014) when Asking first asks about
    `spend` (routes.asked, #1720: not at the default level; always from an agent's shell); exit 3
    without it. True when the dialog was asked and said yes. GPU models pass as before. With
    nobody at the computer (store.unattended, #1762) refused, no approval read."""
    if m.kind != "api" or not (store.under_model() or store.unattended()) or not routes.asked(["spend"])[0]:
        return False
    if why := user_decides("an API model starts", f"wb start {name} … --model {m.id}"):
        die(why, 3)
    if not routes.approved({"start": {"task": name, "model": m.id}, "change": start_line(name, m)}):
        die(gate_refusal("an API model starts", f"wb start {name} … --model {m.id}", "workbench_start",
                         topics=["spend"]), 3)
    console.say("wb", "an API --model start approved in the host's dialog", task=name, model=m.id, by=_log_by())
    return True


def _route_start(a) -> None:
    """`wb route --dry-run --json --start <wb start's args>`: the dialog line for that start on an
    API model, or none (a GPU model, no --model, args wb start would refuse). Parsed by wb
    start's own parser, so the mod never guesses the task's name or an abbreviated --model."""
    empty = {"change": "", "gate": False}
    try:
        with redirect_stderr(io.StringIO()):
            ns = parser().parse_args(["start", *a.start])
    except SystemExit:
        ns = None
    m = None
    if ns is not None and ns.model:
        try:
            m = models.resolve(ns.model)
        except KeyError:
            m = None
    if m is None or m.kind != "api":
        print(json.dumps(empty) if a.json else "")
        return
    if not API_RUNS:  # exit 3: the mod lets the call through, and wb start refuses it, unasked
        die(f"{m.id} {API_NOT_YET}", 3)
    # Agents on GPU: wb start's refusal (routes.resolve), here before the dialog, so the user is
    # never asked to approve a start that then exits 3 (#1213's review, 2026-11-24)
    _solo_gate()  # Orchestrator only (2026-12-07): wb start's refusal, before the dialog too
    if routes.agents_gpu():
        die(f"{routes.AGENTS_GPU}: {m.id} is an API model. {routes.AGENTS_BACK}, or a GPU model", 3)
    # wb start's first refusals (a taken or malformed name, the spec, the repo, OpenCode): its
    # own line and exit, and no dialog for a start it refuses (#1395, 2026-11-25). Its notes
    # aren't the JSON the mod parses. Round 1's input as wb start reckons it (#1173): stdin's is
    # read by wb start alone
    with redirect_stdout(io.StringIO()):
        repo, spec_text, *_ = _start_refusals(ns, dry=True)
    sub = _package(repo, Path(ns.repo).resolve(), ns.base)
    # a local-only spot's refusal in place of a dialog line (#1021): never ask the user to
    # approve a start wb start refuses
    if why := local_only_refusal(repo, sub, _role(ns), ns.model, ns.local_only,
                                 lane_places(repo, sub, ns), ns.base):
        die(why, 3)
    shown = _images_given(getattr(ns, "image", None))  # wb start's checks of --image (#1199)
    if shown:
        _images_fit(m, m.id)
        _images_room(shown)
    # no price, no cap, or today at the cap (#1019, #1089): wb start's too, its images counted
    if (why := meter.refusal(m, tokens=runner.first_tokens(prompt=spec_text, images=len(shown)), asked=True)) \
            and not why.endswith(meter.NO_CAP):  # wb start takes the usual cap itself (#1720)
        die(why, 3)
    # wb start's cheap refusals too, in place of a dialog for a start that then exits 1 or 3
    # (#1104, 2026-11-23): the model can't run, a --base naming no commit
    state = models.status(m)
    if not state["available"] and not state["why"].startswith(TRANSIENT) and not ns.force:
        die(_cant_run(m, state), 3)
    if why := _no_base(repo, ns.base):
        die(why)
    if not _identity(repo):  # #1395
        die(NO_IDENTITY)
    with redirect_stdout(io.StringIO()):  # its notes (#1395)
        _need_claude_md(repo, ns.base, ns, sub)
    # commands.json's standing copy that holds a credential: wb start's exit 3, here before
    # the dialog, which had the user approve a start wb start then refused (#1227)
    if (why := _standing_gap(context.repo_conf(repo, sub), repo, sub)):
        die(why, 3)
    line = start_line(ns.name, m)
    # nobody to show a dialog to (#1762): exit 3, the call goes through and wb start refuses it
    if refused := user_decides("an API model starts", f"wb start {ns.name} … --model {m.id}"):
        die(refused, 3)
    ask, why = routes.asked(["spend"])  # the dialog only when Asking first asks (#1720)
    print(json.dumps({"change": line, "gate": ask, "ask": ask, "topics": ["spend"], "asks": why, "why": why,
                      **({"approval": {"start": {"task": ns.name, "model": m.id}, "change": line}} if ask else {})})
          if a.json else line)


def _route_show(as_json: bool) -> None:
    try:
        doc = routes.read()
    except routes.RoutesError as e:
        die(routes.unreadable(e), 3)
    # what each API model does with thinking, from the catalog now (#1263): the pane's rows the
    # cached one's, as every lookup of theirs (#1023)
    doc = routes.with_thinks(doc, cached=as_json)
    if as_json:
        out = {**doc, "summary": routes.summary(doc), "roles": {}, "workflow": _workflow_rows(doc), **_route_pane(),
               # Orchestrator only (2026-12-07): the pause beside `use`, the stop it returns to
               "subagents": _subagents()}
        for r in routes.roles_of(doc):
            row = doc["roles"][r]
            # the cached catalog: the pane draws from this, and never waits on OpenCode (#1023)
            m = models.lookup(row["api"], cached=True) if row.get("api") else None
            api = None if not row.get("api") else \
                {"available": False, "resident": False, "why": models.unlisted_why(row["api"])} \
                if m is None else models.status(m)
            mode, names = routes.skills_of(r, doc)  # #1652: what Settings' role card shows
            out["roles"][r] = {**row, "label": routes.label(r, doc), "api_status": api,
                               "used_for": routes.used_for(r, doc), "skills_mode": mode, "skills": names,
                               "gpu_found": None if row["gpu"] == routes.AUTO else row["gpu"] in models.discover()}
        print(json.dumps(out, indent=2))
        return
    if (p := routes.solo()) is not None:  # first: it holds over every role below (2026-12-07)
        print(f"Agents: {routes.SOLO_NAME} {p['said']}: subagents are paused, so no task starts; the orchestrator "
              f"does the work itself. Then {routes.USE_NAMES[doc['use']]} again (wb route all {doc['use']} sooner)")
    elif line := _agents_line(doc):
        print(line)
    _say("When the GPU is busy: a role with an API model starts on it (wb route busy wait: queue "
         "instead)" if doc["busy"] == "api" else "")
    width = max(map(len, routes.roles_of(doc))) + 2
    for r in routes.roles_of(doc):
        row = doc["roles"][r]
        gone = row.get("api") and models.lookup(row["api"]) is None
        gone = gone and f" ({models.unlisted_why(row['api'])})"  # a missing key says so (#1529)
        if gen := routes.generator_of(r, doc):  # #1652: an engine in place of a chat model
            why = _generator_why(f"{gen[0]}:{gen[1]}")
            bits = [f"generator: {gen[0]} engine {gen[1]} (wb {gen[0]} --role {r})" + (f" ({why})" if why else "")]
        elif row["via"] == "api":
            bits = [f"API {row['api']} ({_who(row['api'])})" + (gone or ""),
                    routes.thinking_said(row), *([f"backends {', '.join(row['order'])}"] if row.get("order") else [])]
        else:
            bits = ["GPU (the router picks)" if row["gpu"] == routes.AUTO else f"GPU {row['gpu']} (pinned)"]
            if row.get("api"):
                bits.append(f"API kept: {row['api']}" + (gone or ""))
                # its own busy-GPU rule (Runs on: Both, 2026-12-04), where it differs from the default's line
                if row.get("busy") == "api" and doc["busy"] != "api":
                    bits.append("on it when the GPU is busy")
                elif row.get("busy") == "wait" and doc["busy"] == "api":
                    bits.append("waits when the GPU is busy")
            if row["thinking"] == "on":
                bits.append("thinking on")
            elif row.get("thinking_review") == "on":  # kept for API, as routes.summary says it (#1059)
                bits.append(routes.REVIEW_ONLY)
        # on API: who sent its code there (the gated change), a GPU pin since never replacing
        # it; on the GPU: the newer of the two records
        keys = (("ts", "by"),) if row["via"] == "api" else (("ts", "by"), ("gpu_ts", "gpu_by"))
        made = [(row[t], row.get(b)) for t, b in keys if isinstance(row.get(t), (int, float))]
        if made:
            ts, by = max(made, key=lambda x: x[0])
            bits.append(f"set by {_by_word(by)} {time.strftime('%m-%d', time.localtime(ts))}")
        if fb := row.get("fallback"):  # #1196: where its code goes when its provider is down or out of credit
            bits.append(f"fallback {routes.fallback_name(fb, row['gpu'])}" + (
                f" ({_who(fb)})" if fb != routes.FALLBACK_GPU else "")
                + (" (not used while Agents is API)" if routes.fallback_of(doc, r) is None else ""))
        print(f"{r:<{width}}" + " · ".join(bits))
        if isinstance(rec := row.get("learned"), dict):  # the orchestrator's own change, and its undo (#1733)
            print(f"{'':<{width}}learned {time.strftime('%m-%d', time.localtime(rec['ts']))}: {rec['why']} "
                  f"(wb route undo {r})")
        # what the orchestrator agent picks the role by, and whose skills it gets (#1652): the
        # OpenCode plugin's roles note is this output
        if routes.is_workflow(r, doc):  # #1652: its card is what it's for; a flow's stages pick it
            print(f"{'':<{width}}used for: deep workflows' {routes.label(r, doc)} ({_card_said(r)})")
            continue
        mode, names = routes.skills_of(r, doc)
        used = routes.used_for(r, doc) or "nothing yet (the user gives it one; until then, never pick it)"
        print(f"{'':<{width}}used for: {used}"
              + ("" if mode == "auto" else f" · skills: only {', '.join(names)}" if names else " · skills: none"))
    # the deep workflows' roles that follow another still (#1652): one line, by the role they follow
    by: dict[str, list] = {}
    for r, w in _workflow_rows(doc).items():
        if w["follows"]:
            by.setdefault(w["follows"], []).append(r)
    if by:
        print("deep workflows' roles on another's model: " + "; ".join(f"{', '.join(rs)} follow{'s' if len(rs) == 1 else ''} {t}" for t, rs in by.items())
              + " (wb route <name> own gives one a model of its own)")
    if doc["day_usd"] is not None:
        print(f"day cap {routes.money(doc['day_usd'])}")
    elif doc.get("no_cap"):  # the user's (#1624)
        print("day cap off: API tasks spend with no daily limit")
    elif routes.any_api(doc):
        print("no day cap yet: wb route cap <usd> sets one")
    if pin := doc.get("driver"):  # the OpenCode path's standing default (#1316)
        print(f"driver {pin} ({routes.DRIVER_APPLIED})")


# a provider's key as the pane says it (#1023): only a stored one runs (the keyhole holds it)
# a key a task runs with too, as the Settings tab counts one connected (#1077's review, 2026-11-23)
KEY_STATES = {"stored": "stored", "copilot": "copilot", "oauth": "oauth", "signing": "oauth",
              "ollama": "ollama", "": "none"}
KEY_HELD = {"oauth": "an OAuth login", "signing": "a cloud login that signs each request",
            "config": "written in OpenCode's config", "ollama": "Ollama's own login", "": "none stored"}


CATALOG_LATER = "hosted.reading"  # in the state dir: when _route_pane last started a catalog read
# How old a cache listing no key a task runs with may be before the pane reads the catalog again
# (#1069's review, 2026-11-23): /connect changes no stamp, so a cache written before it kept saying
# NO_PROVIDER for HOSTED_TTL; the pane reads wb route on a Settings open or a Stats load, and only
# polls it while an API task works (a key that runs, so never this), so a minute costs little.
# A key that runs is a stored one or an exported one (models.key_runs): counting only "stored"
# read the catalog in the background about once a minute through a whole API task whose only key
# was exported (#1189's review, 2026-11-24)
PANE_REREAD_SECS = 60


def _read_catalog_later() -> None:
    """A catalog read in the background, at most one per CATALOG_TIMEOUT: the pane reads only the
    cache (never inline: #1013's review), and with keys stored but no cache yet, it said 'No API
    provider connected' until some other command built one, sending the user to /connect again
    for nothing (#1069, 2026-11-23). Always a fresh read: /connect changes no stamp, so a cache
    read before it would otherwise stand for HOSTED_TTL (the review of #1069)."""
    mark = store.home() / CATALOG_LATER
    try:
        if time.time() - mark.stat().st_mtime < models.CATALOG_TIMEOUT + 10:
            return
    except OSError:
        pass
    try:
        mark.touch()
        child = subprocess.Popen([sys.executable, "-X", "utf8", "-c",
                                  "from workbench import models; models.hosted_doc(fresh=True)"],
                                 cwd=PKG_ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
        # at most one per CATALOG_TIMEOUT (the mark), however often the pane asks
        console.detail("wb", "catalog read started in the background", pid=getattr(child, "pid", None))
    except OSError as e:  # the next poll tries again once the mark is old
        console.detail("wb", "catalog read not started: the next poll tries again", err=console.err(e))


def _route_pane() -> dict:
    """`wb route --json`'s keys for the pane's Settings tab (#1023): `spend_today` (the day
    ledger's, spend-api.jsonl: {usd, prices, by_provider}), `catalog_error` (models.hosted_error,
    "" when the last read worked, #1342) and `providers` ({id: {name, key, why}}, key
    stored, ollama (Ollama cloud's login), env, oauth or none, from the cached catalog: never a
    network probe or OpenCode run inline; with no cache, or one past PANE_REREAD_SECS that lists no
    key a task runs with (models.key_runs), one read in the background, _read_catalog_later)."""
    doc = models._read_hosted()
    ts = doc.get("ts")
    if not any(models.key_runs(pid, str(p.get("key") or ""))
               for pid, p in (doc.get("providers") or {}).items()) \
            and not (isinstance(ts, (int, float)) and 0 <= time.time() - ts < PANE_REREAD_SECS):
        _read_catalog_later()
    provs = {}
    for pid, p in (doc.get("providers") or {}).items():
        raw, name, pkg = str(p.get("key") or ""), str(p.get("name") or pid), str(p.get("package") or "")
        key = "env" if raw.startswith("env:") else KEY_STATES.get(raw, "none")
        own = models.signin(pid) if raw == "oauth" else None  # the provider's own cause (#1191)
        held = f"key in {raw[4:]}" if key == "env" else f"signed in with {own[0]}: {own[1]}" if own else \
            KEY_HELD.get(raw, raw)
        # a key the keyhole reads from this environment runs as a stored one (#1189): `runs`
        # tells the pane so, `why` where it comes from, or why it can't
        env_why = models.env_why(pid, raw[4:]) if key == "env" else ""
        if key == "env" and not env_why and not models.unspoken(pid, pkg):
            provs[pid] = {"name": name, "key": key, "why": f"key from ${raw[4:]}", "runs": True}
            continue
        if key == "env" and env_why:
            provs[pid] = {"name": name, "key": key, "why": f"can't run: {env_why}"}
            continue
        if key in ("stored", "env") and models.unspoken(pid, pkg):
            # a stored key the keyhole can't carry read "Google (key stored)" while wb setup said
            # it can't run and wb models --json left its models out (#1066, 2026-11-23)
            provs[pid] = {"name": name, "key": "none", "why": models.unspoken_why(name, pkg)}
            continue
        provs[pid] = {"name": name, "key": key,
                      **({} if key == "stored" else
                         # its cloud models run through this machine's Ollama (#1077)
                         {"why": "signed in through Ollama: its cloud models need no key here"}
                         if raw == "ollama" else
                         # Copilot's sign-in runs as a stored key does (#1191)
                         {"why": "signed in to Copilot in OpenCode"} if raw == "copilot" else
                         {"why": f"can't run: needs a key wb can hold outside the lane ({held})" if raw
                          # Zen's free models run keyless (#1193): "/connect adds one" alone read as needed
                          else "no key: its free models need none; /connect in OpenCode adds one for "
                               "the rest" if pid == models.ZEN
                          else "no key: /connect in OpenCode adds one"})}
    return {"spend_today": _spend_today(), "providers": provs, "catalog_error": models.hosted_error()}


def _spend_today() -> dict:
    """Today's API spend (local day) by provider, from the day ledger (#1019's spend-api.jsonl:
    `step` and `reconcile` rows, each with `day`, `provider` and `usd`); none yet is 0. `usd` is
    meter.today()'s, the sum the day cap is checked against, so the pane never shows another
    (wave 2's merge: this read the ledger a second way)."""
    day, t = meter.day(), meter.today()
    rows, _ = store.read_jsonl(meter.ledger_path())
    by: dict = {}
    for r in rows:
        if isinstance(r, dict) and r.get("day") == day and r.get("kind") in ("step", "reconcile") \
                and meter._num(r.get("usd")):
            p = str(r.get("provider") or "?")
            by[p] = by.get(p, 0.0) + r["usd"]
    # `prices`: the pane's ≈ and "(catalog prices)" unless every row is at the user's (#1135)
    return {"usd": t["usd"], "prices": t["basis"], "by_provider": {p: round(v, 6) for p, v in by.items()}}


SOLO_ONLY = "wb route all solo takes only its length: solo (an hour), solo:<N>m, solo:<N>h or solo:hold"


def _solo_who(a, what: str) -> None:
    """Who may pause the subagents or end the pause (Orchestrator only, 2026-12-07): never an
    agent's shell, nor a caller nobody answers for (a schedule, a headless conversation)."""
    if store.caller_kind() == "agent":
        die(f"in an agent's shell {what} is the user's, never the agent's: nothing changed", 3)
    if refused := user_decides(what, f"wb route all {a.target}"):
        die(refused, 3)


def _solo_by() -> str:
    by = store.caller_kind()
    return "web" if by == "terminal" and store.web_child() else by


def _route_solo(a, target: str) -> None:
    """`wb route all solo[:<N>m|:<N>h|:hold]`: Orchestrator only, the Agents switch's fourth stop
    (2026-12-07). Pauses the subagents (routes.solo_set), an hour unless said; `use` stays as it is,
    the stop it returns to. Ungated, as Agents on GPU is: it sends nothing and spends nothing; it
    stamps no role (a role's `learned` undo stays). The change line says what the runner keeps."""
    if a.thinking is not None or a.thinking_review is not None or a.day_usd is not None or a.more:
        die(SOLO_ONLY)
    try:
        secs = routes.solo_secs(target)
    except ValueError as e:
        die(str(e))
    try:
        use = routes.read()["use"]
    except routes.RoutesError:
        use = "both"
    back = routes.USE_NAMES[use]
    was = routes.SOLO_NAME if routes.solo() is not None else back
    now = store.now()
    said = routes.until_said(None if secs is None else now + secs)
    line = (f"Agents: {was} → {routes.SOLO_NAME} {said} (subagents paused: rounds running now finish and a GPU "
            "model unloads as its round ends; no task, round or run item starts; the orchestrator does the work "
            "itself; then back to " + (f"{back})" if secs is not None else f"{back} with wb route all {use})"))
    if a.dry_run:
        print(json.dumps({"change": line, "gate": False}) if a.json else line)
        return
    _solo_who(a, "pausing the subagents")
    routes.solo_set(secs, _solo_by())
    console.say("wb", "subagents paused", by=_solo_by(), secs=None if secs is None else int(secs))
    print(f"changed: {line}")


def _solo_ends(a, target: str) -> bool:
    """`wb route all gpu|api|both` while the subagents are paused: the pause ends. Whether that was
    all (``target`` is `use` already: the change it would make is none, which said `unchanged`);
    else the pause ends here and the switch's own change follows (gated as it is today)."""
    try:
        use = routes.read()["use"]
    except routes.RoutesError:
        return False  # its own refusal says why
    if target != use:  # ended once the switch's change is written (_route_apply's after), never before
        if not a.dry_run:
            _solo_who(a, "ending the subagents' pause")
            a.solo_ends = True
        return False
    line = (f"Agents: {routes.SOLO_NAME} → {routes.USE_NAMES[use]} (subagents start again; a task stopped by "
            "the pause goes on with wb resume --all, a run with wb run resume)")
    if a.dry_run:
        print(json.dumps({"change": line, "gate": False}) if a.json else line)
        return True
    _solo_who(a, "ending the subagents' pause")
    routes.solo_end()
    console.say("wb", "subagents' pause ended", by=_solo_by())
    print(f"changed: {line}")
    return True


def _subagents() -> dict:
    """The pause as `wb route --json` and the Console say it: `{paused, until, since, by, said}`,
    `paused` false (and nothing else) while subagents run."""
    p = routes.solo()
    return {"paused": False} if p is None else {"paused": True, **p}


def _agents_line(doc: dict) -> str:
    """wb route's first line while the Agents switch holds every role on one side (#1016); ''
    for Both, where each role runs as its row says."""
    if doc["use"] == "gpu":
        return "Agents: GPU (every role runs on the GPU; wb route all both goes back to each role's own below)"
    if doc["use"] == "api":
        return ("Agents: API (every role runs on its API model, one with none can't start; wb route all "
                "both goes back to each role's own below)")
    return ""


def cmd_route(a):
    """Show or change the roles: which model each kind of work goes to (#1014). Under a model a
    change to the API side (a role's selector, API model, thinking on API, raising the cap) takes
    the user's yes in the host's dialog (route-ok.json) only when Asking first asks about its
    topics (routes.asked, #1720), from an agent's shell always; a GPU model pin, or lowering the
    cap, never."""
    if a.start is not None:
        if not a.dry_run:
            die("--start goes with --dry-run (the mod's dialog for wb start --model)")
        return _route_start(a)
    what, target = a.what, a.target
    _route_roster_checks(a)  # #1733: who may add, learn or undo a role, and what --learned may change
    if what == "seen":
        return _route_seen(a)
    if what == "learn":
        return _route_learn(a)
    if what == "undo":
        return _route_undo(a)
    if what is None:
        if any(v is not None for v in (target, a.gpu, a.api, a.thinking, a.thinking_review, a.day_usd, a.order)):
            die("name a role: wb route <role> gpu|api|<provider/model>, wb route all gpu|api|both, wb route cap <usd>, "
                "wb route busy wait|api, or wb route <role> fallback <provider/model>|gpu|none")
        if a.dry_run:
            print(json.dumps({"change": "", "gate": False}) if a.json else "")
            return
        return _route_show(a.json)
    if what == "driver":
        return _route_driver(a)
    if what in ("add", "remove"):  # the user's own roles (#1625)
        return _route_custom(a)
    roles = _route_roles()
    if a.role_busy is not None and (target in ("fallback", routes.FOLLOW, routes.OWN) or a.about is not None
                                    or a.skills is not None or a.skill_from is not None or a.generator is not None):
        die("--busy goes with a role's side or models: wb route <role> [gpu|api] [--api <id>] --busy api|wait", 2)
    if what in routes.WORKFLOW and target in (routes.FOLLOW, routes.OWN):
        return _route_follow(a)  # a deep workflow's role: a model of its own, or the one it follows (#1652)
    if what in roles and (a.about is not None or a.skills is not None or a.skill_from is not None
                          or a.generator is not None):
        return _route_describe(a)  # a role's Used for and Skills (#1652)
    if what in roles and target == "fallback":
        return _route_fallback(a)
    if a.more:
        return _route_pairs(a)
    if a.role_busy is not None and what not in roles:
        # a role's own busy-GPU rule (Settings' Runs on: Both, 2026-12-04); every role's default is wb route busy
        die("--busy goes with one role: wb route <role> --busy api|wait (wb route busy wait|api sets the default "
            "for every role without its own)", 2)
    role, via, api, gpu, day, use = None, None, a.api, a.gpu, a.day_usd, None
    order = privacy.parse_order(a.order) if a.order is not None else None
    if a.order is not None and (what not in roles or not order):
        die("--order names an OpenRouter role's backends: wb route <role> openrouter/<model> --order <name>[,<name>]")
    busy = None
    if what == "cap":
        if a.gpu or a.api or a.thinking or a.thinking_review or a.day_usd is not None:
            die("wb route cap <usd> takes only the amount")
        try:
            day = float(target) if target not in (None, routes.CAP_OFF) else target
        except ValueError:
            day = None
        if day != routes.CAP_OFF and (day is None or not day > 0 or day == float("inf")):
            die(f"wb route cap <usd>|off: a day cap in dollars, such as {routes.DAY_USD_SUGGEST}, or off")
    elif what == "busy":  # #1023: the opt-in for a busy GPU
        if a.gpu or a.api or a.thinking or a.thinking_review or a.day_usd is not None or target not in routes.BUSY:
            die("wb route busy wait|api: when the GPU is busy, wait (queue, as before) or start a role "
                "that has an API model on it")
        busy = target
        # #1733 (the owner, 2026-12-04): it newly spends money, so a driver changes it only on the
        # user's words ("don't make me wait for the GPU", "keep it local"), never from a guess
        if store.under_model() and not (a.said or "").strip():
            die(f"the busy-GPU fallback changes only on the user's words: wb route busy {busy} --said "
                "\"<their words>\"", 2)
    elif what == "all":
        role = "all"
        if a.gpu or a.api:
            die("--gpu and --api name one role's model: wb route <role> --gpu|--api <id>")
        if target is not None and target.partition(":")[0] == routes.SOLO:
            return _route_solo(a, target)
        if target in routes.USES and routes.solo() is not None and _solo_ends(a, target):
            return
        if target not in (None, *routes.USES) or (target is None and a.thinking is None
                                                   and a.thinking_review is None):
            die("wb route all gpu|api|both|solo: the Agents switch, every role on the GPU, every role on its API "
                "model, each role as set, or Orchestrator only (subagents paused)")
        use = target  # the Agents switch: no role's own via changes (#1016)
    elif what in roles:
        role = what
        # a role's own busy rule to api is wb route busy api for one role: the same spend, so a
        # driver sets it only on the user's words too (#1733; the correctness review, 2026-12-04:
        # role by role, every role could be put on Both with no words of theirs)
        if a.role_busy == "api" and store.under_model() and not (a.said or "").strip() \
                and getattr(a, "learned", None) is None:  # a learned one: NOT_LEARNED's refusal, exit 3
            die(f"the busy-GPU fallback changes only on the user's words: wb route {role} "
                f"{'gpu ' if target == 'gpu' else ''}--busy api --said \"<their words>\"", 2)
        if target in ("gpu", "api"):
            via = target
        elif target is not None:
            if a.api is not None and a.api != target:
                die(f"two API models: {target} and --api {a.api}")
            api, via = target, "api"
    else:
        die(f"no role {what!r}: the roles are {', '.join(roles)} (or all, cap, busy or driver; "
            "wb route add <name> --label … --used-for … adds one)")
    if api is not None:
        api = _route_api(api, role).id
    if gpu is not None:
        gpu = _route_gpu(gpu, role)
    if what == "cap":
        argv = _route_argv("cap", day if day == routes.CAP_OFF else f"{day:g}", None, None, None, None)
    elif what == "busy":
        argv = _route_argv("busy", busy, None, None, None, None)
    else:  # an API id as resolved, given as the positional or --api
        argv = _route_argv(what, target if target in (None, *routes.USES) else api, gpu,
                           api if a.api is not None and target in (None, *routes.USES) else None,
                           a.thinking, a.day_usd, order, a.thinking_review, a.role_busy)

    def changed(doc) -> routes.Change:
        if use == "api" and not routes.any_api(doc):
            die("no role has an API model yet: wb route <role> <provider/model>", 3)
        doc = _seeded(doc, [role])
        try:
            ch = routes.change(doc, None if what == "cap" else role, via=via, gpu=gpu, api=api,
                               thinking=a.thinking, day_usd=day, who=_who, use=use, order=order, busy=busy,
                               free=_free, thinks=_thinks, thinking_review=a.thinking_review,
                               role_busy=a.role_busy)
        except routes.RoutesError as e:
            die(str(e), 3)
        # a kept API model a role newly runs on (its own flip, or the Agents switch) must still be
        # one it may run
        for r in routes.roles_of(ch.doc):
            if routes.effective_via(ch.doc, r) == "api" and (kept := ch.doc["roles"][r].get("api")) \
                    and kept != api and routes.effective_via(routes.seeded(doc, r), r) != "api":
                _route_api(kept, r)
        return ch

    if what == "busy":
        return _route_apply(a, argv, changed, after=_busy_after(a, busy))
    after = _said_after(a, [role] if role not in (None, "all") else [])
    if getattr(a, "solo_ends", False):  # Orchestrator only ends with the switch's change (2026-12-07)
        def after(ch, said=after):
            routes.solo_end()
            console.say("wb", "subagents' pause ended", by=_solo_by())
            print(f"changed: subagents start again ({routes.SOLO_NAME} ended)")
            if said is not None:
                said(ch)
    _route_apply(a, argv, _learned_change(a, role, changed), after=after)


def _seeded(doc: dict, roles: list) -> dict:
    """``doc`` with a row of its own for each deep workflow's role in ``roles`` still following
    another (#1652): the model it follows, a user's card's legacy `role` key counted, which
    routes.seeded alone can't read (routes doesn't import cards), so a first change of one starts
    from the model it ran on and moves nothing else."""
    for r in roles:
        if isinstance(r, str) and r in routes.WORKFLOW:
            doc = routes.seeded(doc, r, cards.legacy_role(r))
    return doc


def _card_said(name: str) -> str:
    """A deep workflow's role's card as wb route says it: `card find: <its description>`."""
    try:
        return f"card {name}: {cards.load(name).description}"
    except RuntimeError as e:
        return f"card {name}: {e}"


def _workflow_rows(doc: dict) -> dict:
    """wb route --json's `workflow` (#1652): each deep workflow's role, {label, follows (the role it
    runs as while it has no model of its own, else null), description (its card's)}; Settings'
    Workflows rows."""
    out = {}
    for r in routes.WORKFLOW:
        if not routes.is_workflow(r, doc):
            continue  # a role of the user's own took the name before #1652: theirs, listed with theirs
        try:
            desc = cards.load(r).description
        except RuntimeError:
            desc = ""
        out[r] = {"label": routes.WORKFLOW_LABELS[r], "description": desc,
                  "follows": None if r in doc["roles"] else routes.follow_of(r, cards.legacy_role(r), doc)}
    return out


def _route_roles() -> tuple:
    """The roles wb route can name: every role with a row, and the deep workflows' still following
    another (#1652), which a change gives a row of their own."""
    have = routes.all_roles()
    return have + tuple(r for r in routes.WORKFLOW if r not in have)


def _route_follow(a) -> None:
    """`wb route <workflow role> own|follow` (#1652): a model of its own (the one it follows,
    copied: nothing moves), or back on the role it follows, which takes the dialog's yes when
    that sends its code somewhere new (routes.follow_change)."""
    role, to = a.what, a.target
    if a.more or a.gpu or a.api or a.thinking or a.thinking_review or a.order is not None or a.day_usd is not None:
        die(f"wb route {role} {to} takes nothing else: then wb route {role} gpu|api|<provider/model> sets its model")
    argv = ["route", role, to]

    def changed(doc) -> routes.Change:
        try:
            return routes.follow_change(doc, role, to, cards.legacy_role(role), who=_who, free=_free, thinks=_thinks)
        except routes.RoutesError as e:
            die(str(e), 3)

    _route_apply(a, argv, changed, after=_said_after(a, [role]))


def _route_custom(a) -> None:
    """`wb route add <name> --label TEXT --used-for TEXT` and `wb route remove <name>` (#1625):
    a role of the user's own, through _route_apply as any change (its dry run, the lock, the log);
    neither sends code anywhere, so neither takes the dialog. Used for is required (#1652); `--like`
    is taken this release as #1652's mapping (writing: writing's handbook pinned; else nothing)."""
    name = a.target
    if not name or a.more or a.gpu or a.api or a.thinking or a.thinking_review or a.order is not None \
            or a.day_usd is not None or a.skills is not None or a.skill_from is not None or a.role_busy is not None:
        die("wb route add <name> --label TEXT --used-for TEXT, or wb route remove <name>: in a wb route of its "
            "own; then wb route <name> gpu|api|<provider/model> and --skills as any role")
    if a.what == "add":
        if not a.label or a.about is None:
            die("wb route add <name> takes --label (its name in Settings) and --used-for (what the orchestrator "
                "agent calls it for)")
        # --generator with add: dropped without a word until 2026-12-04 (the owner's VidLab role came
        # out a chat role on the GPU), so it is checked and set here as `wb route <role> --generator` does
        if a.generator is not None and a.generator != routes.GENERATOR_NONE and (why := _generator_why(a.generator)):
            die(why, 3)
        argv = ["route", "add", name, "--label", a.label, "--used-for", a.about, *(["--like", a.like] if a.like else []),
                *(["--generator", a.generator] if a.generator not in (None, routes.GENERATOR_NONE) else [])]
    else:
        if a.label or a.like or a.about is not None or a.generator is not None:
            die("wb route remove <name> takes the name alone")
        argv = ["route", "remove", name]

    before: dict = {}

    def changed(doc) -> routes.Change:
        before["row"] = copy.deepcopy(doc["roles"].get(name))
        try:
            return routes.add_change(doc, name, a.label, a.about, a.like,
                                     None if a.generator == routes.GENERATOR_NONE else a.generator) if a.what == "add" \
                else routes.remove_change(doc, name)
        except routes.RoutesError as e:
            die(str(e), 3)

    stale = _lines_after([name])

    def removed(ch) -> None:
        # a learned role the user removes is never proposed again (#1733): their terminal or the web,
        # or a driver on their words (--said)
        if a.said is not None:
            return _said_after(a, [name])(ch)
        if (((before.get("row") or {}).get("learned") or {}).get("added") and not store.under_model()
                and name not in ch.doc["roles"]):
            said = studio.set_role_line("no-role", name, name, where=_said_where("removed"))
            _say(said and f"Added to How you work: {said}")
            return
        stale(ch)  # their own role gone: its `role <name>:` line goes with it (#1733's second review)

    _route_apply(a, argv, _learned_change(a, name, changed),
                 after=_said_after(a, [name]) if a.what == "add" else removed)


def _generator_why(gen: str) -> str:
    """Why ``gen`` ("image:<engine>", "audio:<engine>", "video:<engine>") can't be a role's
    generator, or "": an engine of images.json, audio.json (not audio's listener) or videos.json,
    or an online service's model ("<service>/<model>", services.py, 2026-12-04), that can run (#1652)."""
    if not routes.GENERATOR_RE.match(gen):
        return f"--generator is image:<engine>, audio:<engine>, video:<engine> or none, not {gen!r}"
    kind, _, name = gen.partition(":")
    mod = {"image": images, "audio": audio, "video": videos}[kind]
    try:
        have = mod.pickable()
    except (RuntimeError, OSError, ValueError) as e:
        return f"{mod.config_path()} can't be read: {e}"
    if name not in have:
        return (f"no {kind} engine {name!r} in {mod.config_path()}"
                + (" or an online service's list (wb services)" if "/" in name else "")
                + (f" (have: {media.have_said(have)})" if have else "") + f": wb {kind} --list shows them")
    if kind == "audio" and audio.kind_of(have[name]) == "listen":
        return f"{name} is the listener (it checks speech), not an engine that makes audio"
    if why := mod.ready(have[name]):
        return f"{kind} engine {name} can't run: {why}"
    return ""


def _route_describe(a) -> None:
    """`wb route <role> --used-for TEXT`, `--skills auto|mine|NAME[,NAME]` and `--skill-from PATH`
    (#1652): a role's Used for, which the orchestrator agent picks it by, and its Skills: auto (the
    orchestrator's per task) or mine (the role's own list, exactly). `--skill-from` adds the
    SKILL.md (or a directory holding one) to the library under its frontmatter's name, as wb skill
    add does (linted and scanned), and puts it on the role's list, Mine: the web app's upload.
    Nothing spends, so no dialog."""
    role = a.what
    if a.target is not None or a.more or a.gpu or a.api or a.thinking or a.thinking_review \
            or a.order is not None or a.day_usd is not None or a.label or a.like:
        die(f"wb route {role} --used-for TEXT | --skills auto|mine|NAME[,NAME] | --skill-from PATH | --generator "
            "image:<engine>|audio:<engine>|video:<engine>|none: in a wb route of its own")
    mode, names = None, None
    if a.skills is not None:
        if a.skills in routes.SKILLS_MODES:
            mode = a.skills
        else:
            names = [n.strip() for n in a.skills.split(",") if n.strip()]
            lib = skills.available()
            if gone := [n for n in names if n not in lib]:
                die(f"not in the skill library: {', '.join(gone)} (wb skill list; a SKILL.md of your own: "
                    f"wb route {role} --skill-from <path>)")
    if a.skill_from is not None:
        if a.dry_run:
            die("--skill-from adds to the skill library: no dry run")
        src = Path(a.skill_from).expanduser()
        md = src / "SKILL.md" if src.is_dir() else src
        try:
            name = str(skills.parse(md).get("name") or "").strip()
        except (OSError, ValueError) as e:
            die(f"{a.skill_from}: {e}")
        if not routes.SKILL_NAME_RE.match(name):
            die(f"{a.skill_from}: its frontmatter names no skill (name: lowercase-words), so it can't be added")
        if name in set(context.denied_skills()):
            die(f"{name} is the name of one of the user's own skills; rename it in its frontmatter")
        try:
            verb, warns = skills.add(src, name, f"the user's own skill for the {role} role (#1652)", "")
        except (ValueError, OSError, RuntimeError) as e:
            die(f"not added: {_skill_failure(e)}")
        print(f"{verb} {name}" + "".join(f"\nwarning: {w}" for w in warns))
        names = list(dict.fromkeys([*routes.skills_of(role)[1], name]))
    if a.generator is not None and a.generator != routes.GENERATOR_NONE:
        if why := _generator_why(a.generator):
            die(why, 3)
    argv = ["route", role, *(["--used-for", a.about] if a.about is not None else []),
            *(["--skills", ",".join(names) if names is not None else mode] if names is not None or mode else []),
            *(["--generator", a.generator] if a.generator is not None else [])]

    def changed(doc) -> routes.Change:
        try:
            return routes.describe_change(doc, role, about=a.about, mode=mode, names=names, generator=a.generator)
        except routes.RoutesError as e:
            die(str(e), 3)

    _route_apply(a, argv, _learned_change(a, role, changed), after=_said_after(a, [role]))


def _route_fallback(a) -> None:
    """`wb route <role> fallback <id>|gpu|none` (#1196): the role's fallback, where a task of the
    role on its API model goes when that provider is out of credit, rate-limited or unreachable
    (at wb start, and once mid-task). An API id is checked as a role's model is (_route_api) and
    takes the dialog's yes and a day cap; gpu (the role's GPU side) and none take neither."""
    role = a.what
    if len(a.more) != 1 or a.gpu or a.api or a.thinking or a.thinking_review or a.order is not None \
            or a.day_usd is not None:
        die(f"wb route {role} fallback <provider/model>|gpu|none: one choice, in a wb route of its own")
    fb = a.more[0]
    if fb not in (routes.FALLBACK_GPU, routes.FALLBACK_OFF):
        if fb.startswith(claude_code.PREFIX):
            # #1916 (2026-12-08): refuse claude-code/* as a role fallback before _route_api checks
            # whether Claude Code or a subscription token is present
            try:
                routes._fallback_check(role, fb, None)
            except routes.RoutesError as e:
                die(str(e), 3)
        fb = _route_api(fb, role).id
    argv = ["route", role, "fallback", fb]

    def changed(doc) -> routes.Change:
        doc = _seeded(doc, [role])
        try:
            # free and thinks as a role's own model's change (#1619)
            return routes.change(doc, role, fallback=fb, who=_who, free=_free, thinks=_thinks)
        except routes.RoutesError as e:
            die(str(e), 3)

    _route_apply(a, argv, changed, after=_said_after(a, [role]))


def _route_driver(a) -> None:
    """`wb route driver [<id>|session]` (#1316): the driver's standing default, which the
    OpenCode plugin's /workbench applies to its session; alone, the pin as it is. A GPU model's
    pin needs no yes; an API model's (anything discover() doesn't find, failing closed) takes the
    dialog's from a model's call, as a role's API change does (routes.driver_change)."""
    if a.more or a.gpu or a.api or a.thinking or a.thinking_review or a.order is not None \
            or a.day_usd is not None:
        die("wb route driver <provider/model>[#variant]|session: one choice, in a wb route of its own")
    if a.target is None:
        try:
            pin = routes.read().get("driver")
        except routes.RoutesError as e:
            die(routes.unreadable(e), 3)
        # whether it runs, which the plugin's /workbench reads before it switches (#1530)
        why = driver.pin_why(pin) if pin else ""
        print(json.dumps({"driver": pin or routes.DRIVER_SESSION,
                          **({"runs": not why, "why": why} if pin else {})}) if a.json else
              f"driver: {pin} ({routes.DRIVER_APPLIED})" + (f"; can't run now: {why}" if why else "") if pin else
              "driver: each OpenCode session's own (/models), no pin")
        return
    pin = a.target
    if pin != routes.DRIVER_SESSION and routes.driver_ref(pin) is None:
        die(f"{pin!r} isn't an OpenCode model id: provider/model, #variant allowed (opencode models "
            f"lists them), or {routes.DRIVER_SESSION}", 3)
    # a pin OpenCode can't route, refused before the dialog asks: switchModel takes any id, and
    # every turn of the session failed (#1530, 2026-11-26)
    if why := driver.pin_why(pin):
        die(f"{pin} can't be the driver: {why}", 3)
    argv = ["route", "driver", pin]

    def changed(doc) -> routes.Change:
        try:  # the GPU side as a role's is told (models.gpu_side: no catalog asked)
            return routes.driver_change(doc, pin, models.gpu_side, _who)
        except routes.RoutesError as e:
            die(str(e), 3)

    _route_apply(a, argv, changed)


def _route_pairs(a) -> None:
    """wb route <role> <choice> <role> <choice>… [--day-usd N] (#1024): several roles in one
    change, so the first run's one question is one dialog. A choice is gpu, api or an API model's
    exact id. All or nothing: any pair wb refuses (an id not in the catalog, a key wb can't hold, a
    role named twice) exits 3 naming it, before anything is written."""
    if a.gpu or a.api or a.thinking or a.thinking_review or a.order is not None or a.start is not None \
            or a.role_busy is not None or a.what in ("all", "cap", "busy") or "fallback" in a.more:
        die("several roles take a choice each (gpu, api or an API model's exact id) and --day-usd; "
            "--gpu, --api, --thinking, --thinking-review, --order, --busy, all, cap, busy and fallback go in a wb "
            "route of their own")
    words = [a.what, a.target, *a.more]
    if len(words) % 2:
        die(f"{words[-1]} has no choice: wb route <role> gpu|api|<provider/model> <role> …")
    pairs: list = []
    for role, target in zip(words[::2], words[1::2]):
        if role not in (roles := _route_roles()):
            die(f"no role {role!r}: the roles are {', '.join(roles)}")
        if any(role == p[0] for p in pairs):
            die(f"{role} is named twice: one choice a role")
        if target in ("gpu", "api"):
            pairs.append((role, target, None))
            continue
        if models.lookup(target) is None:
            die(f"{role} {target}: {_catalog_miss(target)}", 3)
        m = _route_api(target, role)
        if m.provider == routes.OPENROUTER:  # its backends (--order) are chosen in a wb route of their own
            die(f"{role} {m.id}: an OpenRouter role is set in a wb route of its own", 3)
        pairs.append((role, "api", m.id))
    argv = ["route", *(w for r, via, mid in pairs for w in (r, mid or via)),
            *(["--day-usd", f"{a.day_usd:g}"] if a.day_usd is not None else [])]

    def changed(doc) -> routes.Change:
        doc = _seeded(doc, [r for r, _, _ in pairs])
        try:
            ch = routes.change_pairs(doc, pairs, day_usd=a.day_usd, who=_who, free=_free, thinks=_thinks)
        except routes.RoutesError as e:
            die(str(e), 3)
        for r, via, mid in pairs:  # a kept API model a role newly runs on must still be one it may run
            if mid is None and routes.effective_via(ch.doc, r) == "api" and \
                    routes.effective_via(routes.seeded(doc, r), r) != "api":  # a following one's (#1652)
                _route_api(ch.doc["roles"][r]["api"], r)
        return ch

    _route_apply(a, argv, changed, after=_said_after(a, [r for r, _, _ in pairs]))


# What a --learned change may be (#1733): a role added, or a role's model (its side, GPU or API
# model, generator). The rest moves only on the user's words: money (the cap, busy), where the code
# may go when a provider is down (a fallback), the Agents switch, thinking, skills, the driver pin,
# a removal; local_only and the paid limit have no wb route path at all
NOT_LEARNED = ("a learned change is a role added or a role's model, never the day cap, the busy GPU, the Agents "
               "switch, a fallback, thinking, skills, a deep workflow's role, the driver or a removal: those "
               "change only on the user's words")


def _route_roster_checks(a) -> None:
    """#1733's refusals before anything is read: an agent's call never tallies, adds, learns, undoes
    or removes a role, nor speaks for the user (--said); --learned only where NOT_LEARNED allows;
    --said only where a role's (or the busy GPU's) line is written."""
    what = a.what
    if store.caller_kind() == "agent" and (what in ("seen", "add", "undo", "remove")
                                           or a.learned is not None or a.said is not None):
        die(roster.AGENT_REFUSED, 3)
    if (a.what_line is not None or a.makes is not None) and what != "seen":
        die("--what and --makes go with wb route seen <kind>", 2)
    if a.learned is not None:
        if a.said is not None:
            die("--learned is your own initiative, --said the user's words: one or the other", 2)
        if not a.learned.strip() or len(" ".join(a.learned.split())) > routes.ABOUT_MAX:
            die(f"--learned is the evidence, one line of at most {routes.ABOUT_MAX} characters", 2)
        if what in (None, "cap", "busy", "all", "driver", "remove", "seen", "learn", "undo") \
                or a.target in ("fallback", routes.FOLLOW, routes.OWN) or (what in routes.WORKFLOW and what != "add") \
                or a.thinking or a.thinking_review or a.skills is not None or a.skill_from is not None \
                or a.order is not None or a.day_usd is not None or a.more or a.start is not None \
                or a.role_busy is not None or (a.about is not None and what != "add"):
            die(NOT_LEARNED, 3)
    if a.said is not None:
        if what in (None, "cap", "all", "driver", "seen", "learn"):
            die("--said writes the user's own line for a role or the busy GPU (How you work's Roles section): "
                "with a change of one", 2)
        if not a.said.strip():
            die("--said is the user's own words", 2)


def _said_where(verb: str) -> str:
    """A Roles line's note when no words came with it: where it was done (#1733)."""
    if store.web_child():
        return f"{verb} in Settings"
    return f"{verb} on the user's ask" if store.under_model() else f"{verb} in the terminal"


def _lines_after(roles: list):
    """A change without --said or --learned keeps How you work's Roles lines true (#1733's second
    review): a role whose model this change moved, or that it removed, had its `role <name>:` line
    left saying the old model (or a role gone), and that stale line then refused the second half of a
    later learned proposal (a role added, its engine refused as "the user set" it). A line is
    rewritten to the new model (the newer choice decides; a change made in the terminal, in Settings
    or on the user's ask is theirs) or dropped with its role; a line whose role's model this change
    didn't move is the user's text, kept byte for byte."""
    try:
        was = {r: roster.side_text(row) for r, row in routes.read()["roles"].items() if r in roles}
    except routes.RoutesError:
        was = {}

    def after(ch: routes.Change) -> None:
        if not roles:
            return
        try:
            doc = routes.read()
        except routes.RoutesError:
            doc = ch.doc
        have = studio.role_lines()["roles"]
        for r in roles:
            if r not in have:
                continue
            row = doc["roles"].get(r)
            if row is None:
                studio.set_role_line("role", r, None)
                print(f"Removed from How you work: role {r}: {have[r]} (the role is gone)")
            elif (now := roster.side_text(row)) != was.get(r) and now != have[r]:
                said = studio.set_role_line("role", r, now, where=_said_where("changed"))
                _say(said and f"Changed in How you work: {said} (the newer choice decides)")
    return after


def _said_after(a, roles: list):
    """--said's after (#1733): each of ``roles``' line in How you work, `role <name>: <its model>`, or
    `no role: <name>` for one gone. Without --said, _lines_after (a --learned change: None, as one
    never reaches a role the user has a line for: roster.learned_refusal)."""
    if a.said is None:
        return None if getattr(a, "learned", None) is not None else _lines_after(roles)

    def after(ch: routes.Change) -> None:
        try:
            doc = routes.read()
        except routes.RoutesError:
            doc = ch.doc
        for r in roles:
            row = doc["roles"].get(r)
            said = studio.set_role_line("role", r, roster.side_text(row), a.said) if row is not None else \
                studio.set_role_line("no-role", r, r, a.said)
            _say(said and f"Added to How you work: {said}")
    return after


def _busy_after(a, busy: str):
    """`wb route busy`'s after (#1733): on the user's words (--said) their `GPU busy:` line; a change
    from the terminal or the web removes one that says the other (the newer choice decides)."""
    def after(ch: routes.Change) -> None:
        if (a.said or "").strip():
            said = studio.set_role_line("busy", "", busy, a.said)
            _say(said and f"Added to How you work: {said}")
            return
        had = studio.role_lines()["busy"]
        if had and had != busy and not store.under_model():
            studio.set_role_line("busy", "", None)
            print(f"Removed from How you work: GPU busy: {had} (the newer choice decides)")
    return after


def _online_gen(gen: str) -> bool:
    """Whether generator ``gen`` ("image:<engine>") is an online engine (media.online): a service the
    work goes to, which may bill (#1733)."""
    kind, _, name = gen.partition(":")
    mod = {"image": images, "audio": audio, "video": videos}.get(kind)
    try:
        e = mod.pickable().get(name) if mod else None
    except (RuntimeError, OSError, ValueError):
        e = None
    return bool(e and media.online(e))


def _learned_change(a, role, changed):
    """``changed`` as a --learned change (#1733): checked by roster.learned_refusal (exit 3, nothing
    written), its line ending with the evidence and its undo, gated as a role change is (Asking
    first's `roles`, and `spend` where it newly pays, with what a task costs on its model for the
    paid limit). ``changed`` itself without --learned."""
    if a.learned is None:
        return changed
    why = " ".join(a.learned.split())

    def wrapped(doc) -> routes.Change:
        ch = changed(doc)
        if not ch.line:
            return ch
        if refused := roster.learned_refusal(doc, ch, role, online=_online_gen):
            die(refused, 3)
        ch.line += f" · learned: {why} · undo: wb route undo {role}"
        ch.gated = True
        ch.topics = list(dict.fromkeys(["roles", *ch.topics]))
        new, old = ch.doc["roles"].get(role) or {}, doc["roles"].get(role) or {}
        gen = new.get("generator")
        if gen and gen != old.get("generator") and _online_gen(gen):
            ch.topics = list(dict.fromkeys([*ch.topics, "spend"]))
            ch.usd, ch.usd_unknown = None, True  # a service's price isn't metered here
        elif "spend" in ch.topics and new.get("api"):
            ch.usd = roster.median_cost(store.results(generators=True), role, new["api"])
            ch.usd_unknown = ch.usd is None
        return ch
    return wrapped


def _ready_engines(kind: str) -> list[str]:
    """The engines of ``kind`` (image, audio, video) that can run here (_generator_why): the user's
    own only, as `wb route seen` proposes one for a new role unasked, and an online service's model
    may bill (it stays the user's or the orchestrator's pick by name, 2026-12-04)."""
    mod = {"image": images, "audio": audio, "video": videos}[kind]
    try:
        have = mod.engines()
    except (RuntimeError, OSError, ValueError):
        return []
    return [n for n in have if not _generator_why(f"{kind}:{n}")]


def _route_seen(a) -> None:
    """`wb route seen <kind> --what "<one line>" [--makes image|audio|video]` (#1733): a job no role's
    Used for fitted, tallied in roles-seen.jsonl; its line proposes the role at the third in a week
    (roster.seen_line). Its dry run writes nothing."""
    kind = a.target
    if not kind or a.more or a.what_line is None or a.gpu or a.api or a.thinking or a.thinking_review \
            or a.order is not None or a.day_usd is not None or a.label or a.about is not None or a.generator \
            or a.skills is not None or a.skill_from is not None:
        die('wb route seen <kind> --what "<the job, one line>" [--makes image|audio|video]: <kind> the role '
            "you would name for it, the same name for the same kind of work", 2)
    try:
        doc = routes.read()
    except routes.RoutesError as e:
        die(routes.unreadable(e), 3)
    if why := roster.kind_why(kind, doc):
        die(why, 3)
    what = " ".join(a.what_line.split())
    if not what or len(what) > routes.ABOUT_MAX:
        die(f"--what is the job in one line, at most {routes.ABOUT_MAX} characters", 2)
    if a.dry_run:
        print(json.dumps({"change": "", "gate": False}) if a.json else "")
        return
    roster.record_seen(kind, what, a.makes)
    rows = roster.seen_rows(kind)
    makes = a.makes or next((r.get("makes") for r in reversed(rows) if r.get("makes") in roster.MAKES), None)
    engines, runnable, api = None, "", None
    if makes:
        engines = _ready_engines(makes)
        if not engines:
            runnable = f"no {makes} engine here can run (wb {makes} --list)"
    elif not models.discover():
        # #1733's second review: with no GPU model, a user whose roles are on API gets the role on
        # the API model their roles already use; a GPU-only user, none
        api = roster.api_for_new(doc, ok=lambda mid: not _can_run_target(mid))
        if not api:
            runnable = "no GPU model here, and a role starts on the GPU"
    print(roster.seen_line(kind, doc, rows, studio.role_lines(), runnable, engines, api))


def _can_run_target(target: str) -> str:
    """Why a model or engine can't take a role's work here now, or "" (roster.learn's can_run)."""
    if routes.GENERATOR_RE.match(target):
        return _generator_why(target)
    m = models.lookup(target)
    if m is not None and m.kind == "api":
        return ""
    return "" if target in models.discover() else f"{target} isn't found here"


def _route_learn(a) -> None:
    """`wb route learn [--json]` (#1733): each role's model from its own record (roster.learn), one
    line a role with something to say; it changes nothing (the printed command does)."""
    if a.target or a.more or a.gpu or a.api or a.thinking or a.thinking_review or a.order is not None \
            or a.day_usd is not None or a.label or a.about is not None or a.generator:
        die("wb route learn [--json]: it reads the roles' records and changes nothing", 2)
    if a.dry_run:
        print(json.dumps({"change": "", "gate": False}) if a.json else "")
        return
    try:
        doc = routes.read()
    except routes.RoutesError as e:
        die(routes.unreadable(e), 3)
    rows = store.results(generators=True)
    props = roster.learn(doc, rows, can_run=_can_run_target)
    now = store.now()
    n = sum(1 for r in rows if r.get("role") and isinstance(r.get("ts"), (int, float))
            and now - r["ts"] <= roster.LEARN_DAYS * 86400)
    if a.json:
        print(json.dumps({"proposals": props, "roles": len(routes.roles_of(doc)), "rows": n}))
        return
    for p in props:
        print(p["line"])
    if not props:
        print(f"nothing to learn ({len(routes.roles_of(doc))} roles, {n} rows in {roster.LEARN_DAYS} days)")


def _route_undo(a) -> None:
    """`wb route undo <role> [--said "<the user's words>"]` (#1733): a learned change reverted
    (roster.undo_change), then the user's line written so it is never learned again: `no role:
    <name>` for an added role, else `role <name>: <its model>`. A driver's undo is on the user's
    words (--said); the terminal's and the web's are the user's own."""
    role = a.target
    if not role or a.more or a.gpu or a.api or a.thinking or a.thinking_review or a.order is not None \
            or a.day_usd is not None or a.label or a.about is not None or a.generator:
        die('wb route undo <role> [--said "<the user\'s words>"]', 2)
    if store.under_model() and not (a.said or "").strip():
        die(f'wb route undo {role} --said "<the user\'s words>": a driver undoes a learned change on the '
            "user's words (their \"undo that\")", 2)
    before: dict = {}

    def changed(doc) -> routes.Change:
        before["row"] = copy.deepcopy(doc["roles"].get(role))
        try:
            return roster.undo_change(doc, role, who=_who, free=_free, thinks=_thinks)
        except routes.RoutesError as e:
            die(str(e), 3)

    def after(ch: routes.Change) -> None:
        rec = (before.get("row") or {}).get("learned") or {}
        where = _said_where("undone")
        if role not in ch.doc["roles"] or rec.get("added"):
            said = studio.set_role_line("no-role", role, role, a.said, where)
        else:
            said = studio.set_role_line("role", role, roster.side_text(ch.doc["roles"][role]), a.said, where)
        _say(said and f"Added to How you work: {said}")

    _route_apply(a, ["route", "undo", role], changed, after=after)


class _Unchanged(Exception):
    """Nothing to write: leaves routes.editing without a write."""


def _route_apply(a, argv: list[str], changed, after=None) -> None:
    """A change of wb route's, ``changed`` (doc -> routes.Change) computed on routes.json as it is:
    --dry-run prints it (the mod's dialog when `gate`), else it is written under the lock. A
    model's call waits for the dialog's approval of exactly ``argv`` and its line only when Asking
    first asks about the change's topics (routes.asked, #1720: at the default level it is made on
    the driver's call and its `changed:` line is what the driver tells the user), or always from an
    agent's shell. One role or several (#1024). ``after``: what the change does once written (or
    found unchanged), the user's line in How you work (--said, #1733); a --learned change's argv
    carries its evidence, and its roles their `learned` record (roster.record)."""
    learned = " ".join(a.learned.split()) if getattr(a, "learned", None) else ""
    if learned:
        argv = [*argv, "--learned", learned]

    def noted(ch: routes.Change, broken: str) -> routes.Change:
        if broken and ch.line:  # never a silent start over: the line (the dialog) says it
            ch.line = f"routes.json couldn't be read ({broken}), so every role starts over on the GPU: {ch.line}"
            ch.gated = True
            # it overwrites the user's file: Asking first's `delete`, asked at the default level
            # (#1720's review, 2026-12-03: as `roles` it was written over with no dialog at all)
            ch.topics = [*ch.topics, *(["delete"] if "delete" not in ch.topics else [])]
        return ch

    if a.dry_run:
        broken = ""
        try:
            doc = routes.read()
        except routes.RoutesError as e:
            doc, broken = routes.normalize({}), str(e)
        ch = noted(changed(doc), broken)
        # nobody to show a dialog to (#1762): exit 3 before one, as the change itself is refused
        if (ch.gated or routes._cap_was(ch.doc) != routes._cap_was(doc)) and \
                (refused := user_decides("a role changes", "wb " + shlex.join(argv))):
            die(refused, 3)
        if a.json:
            # `ask`/`gate`: whether the host's dialog asks now (Asking first, #1720), so a change it
            # doesn't ask about runs with no dialog and the host shows its line instead
            ask, why = routes.asked(ch.topics, ch.usd, ch.usd_unknown) if ch.gated else (False, "")
            print(json.dumps({"change": ch.line, "gate": ask, "ask": ask,
                              # what Asking first decided it by: the host's toast says the line
                              **({"topics": ch.topics, "asks": why, "why": why} if ch.gated else {}),
                              **({"approval": {"argv": argv, "change": ch.line}} if ask else {})}))
        else:
            print(ch.line or "unchanged")
        return
    # agent (#1310), claude, opencode (an OpenCode driver, #1309) or terminal; or the web app's
    # Settings (#1279): its server runs wb with WB_ACTOR=web and Claude's variables and an OpenCode
    # driver's id scrubbed (settings.child_env), the user's click the yes as their terminal is; an
    # agent's WB_TASK, CLAUDECODE and an OpenCode driver's id win, so a model setting WB_ACTOR
    # changes nothing
    by = store.caller_kind()
    by = "web" if by == "terminal" and store.web_child() else by
    try:
        with routes.editing(lenient=True) as held:  # the gate compares the line computed under the lock
            ch = noted(changed(held[0]), held[1])
            if not ch.line:
                print(f"unchanged: {routes.summary(held[0])}")
                if after is not None:
                    after(ch)  # the user's words, said of what already is (#1733)
                raise _Unchanged
            # a model's call, never the web's click, and only on a topic Asking first asks about.
            # Lowering the cap, or a first one, has no topic, but an agent's call changes no cap at
            # all (#1720's review, 2026-12-03: it was let through once no dialog guarded it)
            # nor one nobody at the computer can answer for (store.unattended, #1762): the cap either way
            capped = routes._cap_was(ch.doc) != routes._cap_was(held[0]) and (
                store.caller_kind() == "agent" or bool(store.unattended()))
            if (ch.gated or capped) and (store.under_model() or store.unattended()) \
                    and routes.asked(ch.topics or ["spend"], ch.usd,
                                                                             ch.usd_unknown)[0]:
                if refused := user_decides("a role changes", "wb " + shlex.join(argv)):
                    die(refused, 3)
                ok = routes.approved({"argv": argv, "change": ch.line})
                if not ok:
                    die(gate_refusal("a role changes", "wb " + shlex.join(argv), topics=ch.topics), 3)
                by = "pane" if ok.get("by") == "pane" else "dialog"
            # each role's `thinks` read again: what the mod says of its thinking (#1263)
            was = copy.deepcopy(held[0]["roles"])
            new = routes.with_thinks(routes.stamp(ch, by))
            if learned:  # the orchestrator's own change (#1733): its undo, which stamp dropped for any other
                for r in (r for r in ch.roles if r in new["roles"]):
                    new["roles"][r]["learned"] = roster.record(was.get(r), learned)
            held[0].clear()
            held[0].update(new)
    except _Unchanged:
        return
    try:  # who made it and how it was let through (the dialog's or the pane's yes), which the
        # command's record cannot say; the roles by name, never the change's line (a Used for's text).
        # NORMAL for a gated change alone, where that yes is the news. An ungated one is VERBOSE:
        # what changed is routes.py's own normal line (`routes roles changed`), the row's is
        # Settings' (`settings changed key= by= was= to=`) and who ran it the command's record, so
        # this was the fourth normal line of one `wb route cap 5` (the 2026-12-07 merge)
        (console.say if ch.gated else console.detail)(
            "wb", "routes.json changed", by=by, roles=",".join(map(str, ch.roles)) or None,
            gated=bool(ch.gated), topics=",".join(map(str, ch.topics)) or None, learned=bool(learned) or None)
    except Exception:
        pass
    print(f"changed: {ch.line}")
    if after is not None:
        after(ch)


def _driver_text(d: dict) -> list[str]:
    """`wb driver`'s lines for one session's driver (driver.info)."""
    side = {"gpu": "GPU", "api": "API", "unknown": "not a model wb finds"}.get(d.get("kind"), "")
    out = [f"driver: {d['label']}" + (f" ({side})" if side and d.get("model") else "")
           + (f" · session {d['session']}" if d.get("session") else "")]
    return out + [f"note: {n['text']}" for n in d.get("notes") or []]


def _driver_line(v: dict) -> str:
    """A conversation's driver as `wb driver` says it (chat.driver_view)."""
    return (f"Model: {v['model'] or 'its own default'}" + (f" · effort: {v['effort']}" if v["effort"] else ""))


def _driver_hosted(tid: str) -> bool:
    """Whether the caller's own thread ``tid`` is on, so its host reads its setting: a stood-by or
    closed one's row is applied by nothing (the driver's nineteenth review, 2026-12-06). One on whose
    `wb events` restarted still is: the mod keeps reading its row."""
    return (chat.thread_record(tid) or {}).get("state") == "on"


def driver_setting(a) -> None:
    """`wb driver --model M --effort E [--thread T]` (2026-12-05): the model and effort a
    conversation runs on from its next turn, as POST /api/driver sets them (chat.driver_set):
    ``T``'s, else the caller's own conversation's; "" clears one (the host's own again). `wb driver
    --thread T` alone shows it. Never an agent's; no dialog under a model (the owner: no cost confirms)."""
    if store.caller_kind() == "agent":
        die("wb driver: an agent sets no conversation's model")
    if a.thread is not None:
        _sandbox_refuse("wb driver", (a.thread,))  # its model is set on the page (cmd_chat's SANDBOX_REFUSED)
        try:
            target = chat.interrupt_target(thread=a.thread)
        except chat.RouteRefused as e:
            die(f"wb driver: {e}")
        # a headless conversation's or scheduled fire's shell sets only its own conversation's: with
        # no token's record here, interrupt_target checks no scope, so another's was the way around
        # the API's 403s (the driver's twentieth review, 2026-12-06); as `wb chat interrupt` refuses
        if (a.model is not None or a.effort is not None) and target["thread"] != chat.writer_thread() \
                and (refused := user_decides("setting another conversation's model", "wb driver")):
            die(refused)
    elif own := chat.writer_thread():
        # stood by or closed, no host applies it: POST's 409 (the driver's nineteenth review,
        # 2026-12-06: a stood-by thread took the setting and said "from the next turn", run never)
        if not _driver_hosted(own):
            die(f"wb driver: {chat.DRIVER_NOT_REGISTERED}")
        target = {"thread": own, "session": None}
    elif store.caller_kind() in ("claude", "opencode"):
        # an orchestrator's own conversation not registered yet: POST /api/driver's 409
        # `not_registered`, in its words (the driver's fourteenth review, 2026-12-05)
        die(f"wb driver: {chat.DRIVER_NOT_REGISTERED}")
    else:
        die("wb driver: name the conversation with --thread <id> (wb chat thread list), or run it from "
            "a conversation Workbench has on its roster")
    if a.model is None and a.effort is None:
        got = chat.driver_choices(target)
        if a.json:
            print(json.dumps(got))
            return
        efforts = got["efforts"]
        print(f"{target['thread']}: {_driver_line(got['driver'])}"
              + (f" (efforts: {', '.join(efforts)})" if efforts else " (no effort levels)"))
        return
    by = "terminal" if store.caller_kind() == "terminal" else store.caller_kind()
    try:
        view = chat.driver_set(target, a.model, a.effort, by)
    except chat.RouteRefused as e:
        die(f"wb driver: {e}")
    print(json.dumps({"thread": target["thread"], "driver": view, "applies": "next_turn"}) if a.json
          else f"{target['thread']}: {_driver_line(view)}, from the next turn")


def cmd_driver(a):
    """The driver, the model with the final say (#1316): which one an OpenCode session runs on,
    routes.json's standing pin, and the notes wb says of it once (--once); `beat`, the OpenCode
    plugin's heartbeat. Under Claude Code: Claude Code, with its conversation's setting (2026-12-05).
    --effort, --thread, or --model without --session: a conversation's setting (driver_setting)."""
    if a.action == "beat":
        if a.session or a.once or a.json or a.model or a.effort is not None or a.thread is not None:
            die("wb driver beat takes the plugin's heartbeat on stdin, and no flag")
        try:
            doc = json.loads(sys.stdin.read() or "null")
        except ValueError:
            die("wb driver beat reads the plugin's heartbeat, a JSON object, on stdin")
        try:
            driver.write_beat(doc)
        except ValueError as e:
            die(f"no heartbeat written: {e}")
        return
    if a.session is not None and not store.SESSION_RE.fullmatch(a.session):
        die(f"{a.session!r} isn't an OpenCode session id")
    if a.effort is not None or a.thread is not None or (a.model is not None and a.session is None):
        if a.session is not None or a.once:
            die("wb driver --session and --once go without --effort and --thread")
        return driver_setting(a)
    sid = a.session or store.opencode_session()
    if not sid and store.caller_kind() == "claude":
        d = driver.claude_info()
        # its conversation's model and effort (2026-12-05): what was set, else what last ran
        own = chat.writer_thread()
        # never a stood-by or closed thread's row: nothing applies it (the driver's nineteenth review)
        v = chat.driver_view({"thread": own, "session": None}) if own and _driver_hosted(own) else None
        if v:
            d.update(model=v["model"], effort=v["effort"])
        print(json.dumps(d) if a.json else f"driver: Claude Code · {_driver_line(v)} (wb driver --model/--effort "
              "sets them from the next turn)" if v else f"driver: {d['label']}")
        return
    if sid:
        # the caller's own session runs wb in its directory (a tool's wb child, its shell);
        # --session (the plugin's RPC) from the server's: the beat's `dir` then
        row = driver.session_row(sid)
        if a.model is not None:
            try:
                row = driver.selected(row, a.model)
            except ValueError as e:
                die(str(e))
        d = driver.info(sid, where=None if a.session else os.getcwd(), row=row)
        if a.once:
            d["notes"] = driver.once(d["notes"])
        print(json.dumps(d) if a.json else "\n".join(_driver_text(d)))
        return
    try:
        pin = routes.read().get("driver") or routes.DRIVER_SESSION
    except routes.RoutesError:
        pin = routes.DRIVER_SESSION
    found = [driver.info(s, row=row) for s, row in driver.live()]
    for d in found if a.once else ():
        d["notes"] = driver.once(d["notes"])
    if a.json:
        print(json.dumps({"drivers": found, "pin": pin}))
        return
    for d in found:
        print("\n".join(_driver_text(d)))
    if not found:
        print(f"no OpenCode session has driven here in the last {store.DRIVER_HOLD // 60} min "
              "(the plugin's heartbeat lists none)")
    why = driver.pin_why(pin)  # #1530
    print(f"pin: {pin} ({routes.DRIVER_APPLIED})" + (f"; can't run now: {why}" if why else "")
          if pin != routes.DRIVER_SESSION else "pin: none (each session's own /models; wb route driver <id> sets one)")


def cmd_coding(a):
    """Show or set when the driver may write code for a delegated task, or record the user's yes
    for one task (#92)."""
    if a.what == "used":
        if not a.task or not a.did:
            die("wb coding used <task> --did \"<what you changed>\"")
        task = need(a.task)
        rows = _allowances(task)
        i = next((i for i, x in enumerate(rows) if not x.get("used")), None)
        if i is None:
            die(f"{a.task} has no allowance to use: the user's yes comes first (wb coding allow)")
        rows[i] = {**rows[i], "used": store.now(), "did": a.did}
        store.write_json(task.dir / "coding.json", {"allowed": rows})
        task.event({"ts": store.now(), "round": task.status.get("round"), "kind": "coding",
                    "text": f"{_actor()} used the user's allowance: {a.did}"})
        print(f"{a.task}: recorded. Hand the testing back to the agent: wb feedback {a.task} "
              "--message <file> (what you changed, and what it checks next)")
        return
    if a.what == "allow":
        # --edit and --said optional (#1322): the mod's dialog records a plain yes for the task
        if not a.task:
            die("wb coding allow <task> [--edit \"<the edit>\"] [--said \"<the user's words>\"] "
                "[--when \"<the condition>\"]")
        task = need(a.task)
        if task.status.get("phase") in store.CLOSED:
            die(f"{a.task} is {task.status.get('phase')}")
        a.edit = a.edit or "its code"
        _allow(task, a.edit, a.said or "", a.when)
        print(f"{a.task}: {_actor()} may make this edit " + (f"once, if {a.when}" if a.when else
              "until it hands the task back") + f": {a.edit}")
        return
    if a.task or a.edit or a.said or a.when or a.did:
        die("a task, --edit, --said and --when go with wb coding allow; --did with wb coding used")
    if a.what:
        store.write_json(store.home() / "coding.json", {"mode": a.what, "ts": store.now()})
        # a line in How you work that says the opposite goes: the newer choice decides (#1720)
        if gone := studio.settle_line("coding", a.what != "decide"):
            print(gone)
    label, why = coding_said(coding_mode())
    print(f"{CODING_LABEL}: {label}. {why}")
    for t in store.all_tasks():
        if t.status.get("phase") not in store.CLOSED and (x := coding_allowed(t)):
            print(f"  {t.name}: " + (f"allowed once, if {x['when']}: " if x.get("when") else
                  "allowed until handed back: ") + f"{x['edit']}"
                  + (f" (the user: \"{x['said']}\")" if x.get("said") else ""))


# Dynamic workflows (#1041): whether Claude may split one request into several tasks that run at
# once, each on its own role's model. The user's choice, beside `wb coding`'s and kept as it is
# (`$WB_HOME/workflows.json`); off (no saved choice) is one task at a time, as before there was a
# choice. Nothing runs that couldn't anyway: the GPU lease and the provider slots still decide.
# #1278 named it deepmode: on, a substantive request runs as a deep workflow (wb run), as the word
# `deepcode` asks for one request; the hosts read the same file and runs.DEEPCODE_RULE
WORKFLOWS = {"off": ("Off", "One task at a time; deepcode asks for a deep workflow once."),
             "on": ("On", "substantive requests run as deep workflows (wb run) on the user's agents, each "
                          "item on its role's model; the GPUs, the provider slots and the day cap decide.")}
WORKFLOWS_LABEL = "Dynamic workflows (deepmode)"
# #1507 (2026-11-26): the choice is kept under `deepmode`, not 2.1's `mode`. 2.1's on meant Claude
# may start several tasks at once for a request; 2.2's runs every substantive request as a deep
# workflow, budgeted at what is left of the day cap, so a 2.1 on read as 2.2's changed what every
# request did without the user asked. A 2.1 on starts 2.2 off, and `wb deepmode --moved` (each
# host, once a load) says so once, the story's `moved.deepmode`.
DEEPMODE_KEY = "deepmode"
RUN_SIDE_LABEL = "Deep workflows run on"
RUN_SIDES_SAID = {"roles": "each role's own side (default)", "gpu": "the GPU only: never a paid model",
                  "api": "API only: each role's API model, within the day cap"}


def workflows_mode() -> str:
    doc = store.read_json(store.home() / "workflows.json", {})
    mode = doc.get(DEEPMODE_KEY) if isinstance(doc, dict) else None
    return mode if mode in WORKFLOWS else "off"


def deepmode_moved() -> str:
    """The one line a 2.1 Dynamic workflows on gets (#1507), once: workflows.json holding 2.1's
    `mode: on` and no `deepmode` is written as deepmode off, the choice 2.2 reads it as, under a
    lock so two hosts loading at once say it once; "" for any other file."""
    path = store.home() / "workflows.json"
    with store.locked(store.home() / "locks" / "workflows.lock"):
        doc = store.read_json(path, {})
        if not isinstance(doc, dict) or DEEPMODE_KEY in doc or doc.get("mode") != "on":
            return ""
        store.write_json(path, {DEEPMODE_KEY: "off", "ts": store.now()})
    return story.text("moved.deepmode")


def cmd_workflows(a):
    """Show or set Dynamic workflows (deepmode, #1041, #1278); the mod reads workflows.json back."""
    if getattr(a, "rule", False):
        if a.state:
            die("--rule prints the deepcode rule; set deepmode without it")
        print(runs.DEEPCODE_RULE)
        return
    if getattr(a, "moved", False):
        if a.state:
            die("--moved says once that 2.1's Dynamic workflows didn't carry over; set deepmode without it")
        if line := deepmode_moved():
            print(line)
        return
    path = store.home() / "workflows.json"
    if a.state == "side":  # which side the runs' items take (#1627)
        if a.side is None:
            print(f"{RUN_SIDE_LABEL}: {RUN_SIDES_SAID[routes.run_side()]}")
            return
        # API only sends a GPU role's items to its API model: Asking first's `spend` (#1720, the
        # nagcheck: it was refused to every model, the user sent to Settings). A driver sets it on
        # the user's words and says so; asked (Careful, or their "always ask" line), it stays theirs
        # to set, as an agent's call always is
        if a.side == "api" and (store.under_model() or store.unattended()) and routes.asked(["spend"])[0]:
            die(user_decides(f"{RUN_SIDE_LABEL} API only is set", "wb deepmode side api") or f"{RUN_SIDE_LABEL} API only is the user's to set here: in the web app's Settings "
                "(Dynamic workflows) or a terminal (wb deepmode side api)" + ask_off_hint(["spend"]), 3)
        with store.locked(store.home() / "locks" / "workflows.lock"):
            doc = store.read_json(path, {})
            doc = doc if isinstance(doc, dict) else {}
            store.write_json(path, {**doc, "side": a.side, "ts": store.now()})
        print(f"{RUN_SIDE_LABEL}: {RUN_SIDES_SAID[routes.run_side()]}")
        return
    if a.side is not None:
        die("a side goes with side: wb deepmode side roles|gpu|api")
    if a.state:
        with store.locked(store.home() / "locks" / "workflows.lock"):
            doc = store.read_json(path, {})
            keep = {"side": doc["side"]} if isinstance(doc, dict) and doc.get("side") in routes.RUN_SIDES else {}
            store.write_json(path, {DEEPMODE_KEY: a.state, **keep, "ts": store.now()})
    label, why = WORKFLOWS[workflows_mode()]
    side = routes.RUN_SIDE_SAID.get(routes.run_side())
    print(f"{WORKFLOWS_LABEL}: {label}{' (default)' if label == 'Off' else ''}. {why}"
          + (f" Their items run {side} (wb deepmode side)." if side else ""))


def cmd_run(a):
    """wb run (#1278): runs.py's commands."""
    runs.COMMANDS[a.run_cmd](a)


PARK_GROUP_SECS = 5  # one quit's `parked` stamps: one since #1550, one per task stopped before
# how long after a quit the hand-back is still that quit's own: a quit a day back, then
# /workbench and the hand-back with nothing delegated between, took over yesterday's parked
# tasks and Claude was told to finish and accept them (#1550's review, 2026-11-26)
PARK_FRESH_SECS = 600


def _just_parked(scoped) -> set[str]:
    """The tasks of the scope (`scoped`, closed ones too) that the latest quit parked, while that
    quit is under PARK_FRESH_SECS old and nothing in the scope has moved since: its newest
    `parked` stamp and those within PARK_GROUP_SECS of it. A task started, resumed, accepted or
    changed after that quit means the work went on, and the quit is an earlier one, whose tasks
    stay parked (#1540), as do an older quit's; a quit straight before the hand-back is the
    hand-back's own, and its tasks are taken over (#1550)."""
    parked = [t for t in scoped if store.parked(t.status)]
    if not parked:
        return set()
    last = max(float(t.status["parked"]) for t in parked)
    if store.now() - last > PARK_FRESH_SECS:
        return set()
    group = {t.name for t in parked if float(t.status["parked"]) >= last - PARK_GROUP_SECS}
    moved = any(max(t.status.get("updated_at") or 0, t.spec.get("created_at") or 0) > last
                for t in scoped if t.name not in group)
    return set() if moved else group


@one_at_a_time
def cmd_takeover(a):
    """Stop the agent and hand the worktree to the driver, to finish by hand or hand back."""
    if a.all:  # "just get it done claude"
        # each open run's driver in the scope first, as wb stop --all's (#1278): left going, it
        # read the taken-over item as done, started the next stage's agents after the user's stop,
        # could send the item back to an agent (a refix) and reported the half-done code approved
        # (#1471, the #1373 audit, 2026-11-26)
        drivers = [f"wb run {r.name}" for r in runs._runs_in_scope(a)
                   if r.open() and runs.stop(r, f"handed back to {_actor()} (wb takeover --all)", items=False) is not None]
        if drivers:
            print("stopped: " + "; ".join(drivers))
            console.say("wb", "takeover --all: run drivers stopped first", runs=", ".join(drivers))
        scoped, others = _scope(store.all_tasks(), *_caller(a))
        tasks = [t for t in scoped if t.status.get("phase") not in store.CLOSED]
        others = [t for t in others if t.status.get("phase") not in store.CLOSED]
        # a task an earlier /workbench-quit parked stays the user's to pick up by name: the
        # hand-back took it over too, and the driver was told to finish and accept it without
        # asking (#1540, the 2.2 bar, 2026-11-26). Its line never starts "took over", which the
        # mod's and the plugin's turn key on. Those the latest quit just parked are the hand-back's
        # own: a quit, then the hand-back straight after, took over nothing (#1550, 2026-11-26)
        fresh = _just_parked(scoped)
        held = [t.name for t in tasks if store.parked(t.status) and t.name not in fresh]
        tasks = [t for t in tasks if not store.parked(t.status) or t.name in fresh]
        if not tasks and not held:
            print("no open delegated tasks to take over")
        refused = 0
        attempts: dict[tuple, list[str]] = {}
        for t in tasks:  # each refusal said (die's line) and the rest still taken: one refused
            # first left every other runner going (#601, the audit of v1.90). Not ready is skipped,
            # not refused: a task still checking out, or failed at checkout, made every hand-back
            # exit 1, and the mod queued no turn for the tasks it had taken over (#918)
            if not runner.checked_out(t):
                print(f"not ready: {t.name} (its checkout hasn't finished): wait for it, "
                      f"or wb discard {t.name}")
                console.say("wb", "takeover --all skipped a task: its checkout hasn't finished", task=t.name)
                continue
            if generator_task(t.spec):  # no agent to stop (#1652): its candidates wait at review
                print(f"not an agent's: {t.name} (a generator's): wb accept {t.name} --pick <file>, or wb discard {t.name}")
                console.say("wb", "takeover --all skipped a task: a generator's, no agent to stop", task=t.name)
                continue
            try:
                task, aside = _take_over(t.name, a.user, hand_back=True)
            except SystemExit as e:
                refused = max(refused, e.code if isinstance(e.code, int) else 1)
                console.say("wb", "takeover refused for one of a batch: the rest go on", task=t.name,
                            said=_log_refusal())
                continue
            # a compare item's attempts are alternatives for one change: each said apart, with its
            # own "wb accept (it commits)", a hand-back of a best-of run had Claude finish and
            # merge all three (#1576, the 2.2 bar, 2026-11-26): one line for them, by run and item;
            # an escalation and the try it escalated from too (#1592, 2026-11-27)
            if (at := runs.tries_of(task)) is not None and not task.spec.get("report"):
                run, stage, item, _tries = at
                attempts.setdefault((run.name, stage, item), []).append(task.name)
            else:
                print(_took_over_line(task))
            _say(aside)  # after its line: "took over" opens the line the mod and plugin key on
        for (run_name, stage, item), names in attempts.items():
            print(_attempts_line(run_name, stage, item, names))
        if held:
            print("left parked by an earlier quit (leave them unless the user asks): "
                  + ", ".join(held))
        _say(_others_line(others, "left alone"))
        if refused:
            sys.exit(refused)
        return
    if getattr(a, "repo", None) or getattr(a, "session", None):
        die("--repo and --session go with --all")
    if not a.name:
        die("name a task, or --all")
    task, aside = _take_over(a.name, getattr(a, "user", False))
    print(_took_over_line(task))
    _say(aside)


# The hand-back each host's user runs, which an allowance records as their words: OpenCode's has
# no "-claude", and every task recorded Claude Code's (the owner, 2026-12-02)
HAND_BACK = {"claude": "/workbench-quit-and-hand-back-claude", "opencode": "/workbench-quit-and-hand-back",
             "agy": "/workbench-quit-and-hand-back"}


def _take_over(name: str, user: bool, hand_back: bool = False) -> tuple[store.Task, str]:
    """One task stopped and made Claude's (wb takeover <name>, and each of --all's), and
    _stop_aside's line ("" for none)."""
    task = need(name)
    if task.status.get("phase") in store.CLOSED:
        die(f"{name} is {task.status.get('phase')}")
    _no_agent(task, "wb takeover")  # #1652
    if why := _accepting(task):  # (#878)
        die(why)
    if not runner.checked_out(task):  # the runner's checkout, running or failed: a hand-back made
        # it again from nothing, and Claude's edits went with the old worktree (#655)
        die(f"{name}: its worktree isn't ready yet: wait for it, or wb discard {name}")
    _coding_gate(task, user)
    if user and coding_mode() != "decide":  # the user's hand-back: the driver finishes it (the mod's
        _allow(task, f"the whole task: the user handed it to {_actor()}",  # gate reads this)
               HAND_BACK.get(store.caller_kind(), "the user's hand-back"))
    elif routes.solo() and not coding_allowed(task):  # recorded in any mode: the hosts' edit gates pass
        # on it, and a mode changed mid-takeover doesn't start asking (Orchestrator only, 2026-12-07)
        _allow(task, "the whole task: subagents are paused", routes.SOLO_ALLOW)
    aside = _stop_aside(task, "the user's hand-back" if user else "wb takeover")  # #1582
    took = f"{_actor()} took over"
    task.event({"ts": store.now(), "round": task.status.get("round"), "kind": "takeover", "text": took})
    # the phase it had before Claude took it over, kept across another takeover: a second
    # /workbench-quit-and-hand-back-claude read every try as review, and the escalated item's
    # line had Claude discard the reviewed cheap try, maybe holding Claude's own edits by then,
    # for the crashed escalation (#1592's second hand-back, 2026-11-27)
    # A by-name takeover is Claude choosing to write that try: it counts as at review, so a
    # later hand-back keeps it (Claude's own edits are in its worktree), never the cheap try
    # (#1592's review, 2026-11-27); only --all's own takeover records the phase it found
    prior = (task.status.get("prior_phase") if task.status.get("taken_over") else None) \
        or (task.status.get("phase") if hand_back else "review")
    # and marked Claude's choice, kept across later takeovers: with the escalation at review too,
    # the hand-back kept the latest try at review and had Claude wb discard the one it took over
    # and wrote in (#1595, 2026-11-27). When, not whether: a choice the run escalated past (taken
    # over while slow, handed back with wb feedback, then refixed and escalated) still won, and
    # the hand-back had Claude discard the paid escalation (#1595's review, 2026-11-27)
    chosen = {} if hand_back else {"chosen_at": store.now()}
    # and no self-review's any more: a hand-back after an infra stop carried its green tree on,
    # and Claude's edits, their tests failing, were set aside for it (#1610, 2026-11-27)
    task.set_status(phase="review", last=took, pid=None, taken_over=True,
                    parked=None, prior_phase=prior, self_review_tree=None, **chosen)  # Claude's now (#698)
    console.say("wb", "taken over: its agent stopped, the worktree is the driver's now", task=name, by=_log_by(),
                was=prior, user=bool(user) or None, hand_back=hand_back or None, aside=bool(aside) or None)
    _ack_all(task)
    return task, aside


def _took_over_line(task: store.Task) -> str:
    """What Claude does with a task it took over. A report item commits nothing: "wb accept (it
    commits)" sent Claude to an accept that refused it, a round trip each (#1576, 2026-11-26)."""
    if task.spec.get("report"):
        run = task.spec.get("run")
        keep = (f"wb accept {task.name} keeps the result it wrote (wb report {task.name}), "
                if (task.dir / runner.RESULT).is_file() else "")
        return (f"took over {task.name}: the agent is stopped. A report item, nothing to commit: "
                f"{keep}wb discard {task.name} drops it"
                + (f" (wb run close {run} does that)" if isinstance(run, str) and run else ""))
    return (f"took over {task.name}: the agent is stopped. Edit in {task.worktree} and leave it "
            f"uncommitted, then wb accept {task.name} -m \"…\" (it commits), or hand it back with "
            f"wb feedback {task.name} --message <file>")


_PHASE_SAID = {"failed": "failed", "stuck": "got stuck", "queued": "never started",
               "running": "was still running", "testing": "was still testing", "asking": "was still asking"}


def _edited_by_hand(task: store.Task) -> bool:
    """Whether ``task``'s worktree holds edits made since its agent's last round: its files are
    none of the trees its step's review notices kept (status `review_trees`, edits by hand that
    wb rewind kept left out). False when it has no such tree, or the worktree can't be read: a
    hand-back named the try Claude fixed by hand at review for wb discard (#1595, 2026-11-27)."""
    st = task.status
    steps = st.get("steps", 1)
    trees = {v.get("tree") for v in (st.get("review_trees") or {}).values()
             if v.get("step") == steps and not v.get("hand")}
    trees.discard(None)
    if not trees or not task.worktree.is_dir():
        return False
    try:  # as the review notice snapshots it: what accept would commit (#1259, #1593)
        now = gitops.review_snapshot(task.worktree, force=runner.ignored_to_commit(task),
                                     skip=runner.run_caches(task))[0]
    except (gitops.GitError, OSError):
        return False
    return now not in trees


def _attempts_line(run: str, stage, item: str, names: list[str]) -> str:
    """--all's one line for the tries it took over at one code item (runs.tries_of): a compare
    item's attempts (#1576), one kept, the rest discarded, which records them as not chosen
    (runs.not_chosen), never as rejected; or an escalation and the tries it escalated from
    (#1592), the one holding Claude's work kept (taken over by name since the latest try began,
    status ``chosen_at``, or edited by hand at review: _edited_by_hand, #1595), else the latest
    finished one (at review before Claude first took it over: status ``prior_phase``, which
    _take_over keeps across another takeover), else the latest, the others discarded, no pick to
    count them against."""
    tries = runs.tries_of(store.Task(names[0]))[3]
    rest = [t.name for t in tries if t.name not in names]
    kept = [n for n in rest if store.Task(n).status.get("phase") == "accepted"]
    where = f"item {item} of stage {stage} in run {run}"
    escalated = not any("#a" in str(t.spec.get("item") or "") for t in tries)
    if kept:  # the pick is in: these lost to it
        return (f"took over {', '.join(names)}: the agents are stopped. "
                + ("Tries" if escalated else "Attempts") + f" at {where}, whose {kept[0]} is accepted: "
                "wb discard each of these" + ("" if escalated else " (they count as not chosen)"))
    others = [n for n in rest if store.Task(n).status.get("phase") not in store.CLOSED]
    if len(names) == 1 and not others:  # the last attempt left: no alternative to weigh
        return _took_over_line(store.Task(names[0]))
    if escalated:  # the run's own pick: its latest try, started from the base on the next role
        live = [t.name for t in tries if t.name in names or t.name in others]
        # the phase before the first takeover, not this one's: a second hand-back read every
        # try as review, the first one's (#1592's second hand-back, 2026-11-27)
        phase = {n: (st := store.Task(n).status).get("prior_phase") or st.get("phase") for n in live}
        # the latest try with a finished change, not merely the latest: a fix-escalate cheap try
        # kept at review (asks left after its refixes) whose escalation crashed was named to
        # discard, and Claude dropped the reviewed change to redo it in the crashed try's worktree
        # (#1592, the bar loop's M5, 2026-11-27)
        # Claude's own work first, whatever the others' phases: the latest at review was kept and
        # the try Claude chose and wrote in named for wb discard, its edits deleted with its
        # worktree (#1595, 2026-11-27). A try taken over by name since the latest try began
        # (`chosen_at`; one taken earlier the run escalated past), or one at review whose files
        # differ from every tree its agent left (Claude's edits by hand at review, SKILL.md's
        # small fixes, with no takeover)
        how = runs.claude_work(live)  # the one rule wb run report and close keep too (#1611)
        chosen = [n for n in live if n in how]
        if len(chosen) > 1:  # Claude's own pick to make: none of them named for wb discard
            return (f"took over {', '.join(names)}: the agents are stopped. They are alternatives for "
                    f"one change, {where}: the run escalated {', '.join(live[:-1])} to {live[-1]}, and "
                    f"your work is in {', '.join(f'{n} ({how[n]})' for n in chosen)}. Finish the one "
                    f"you chose in its worktree and wb accept only it -m \"…\" (it commits), then wb "
                    f"discard the rest")
        keep = chosen[0] if chosen else next((n for n in reversed(live) if phase[n] == "review"), live[-1])
        drop = [n for n in live if n != keep]
        why = ("" if keep == live[-1] else
               f", and you chose {keep} ({how[keep]})" if chosen else
               f", which {_PHASE_SAID.get(phase[live[-1]], 'never finished')}: {keep} holds the latest "
               f"finished change")
        return (f"took over {', '.join(names)}: the agents are stopped. They are alternatives for one "
                f"change, {where}: the run escalated {', '.join(live[:-1])} to {live[-1]}{why}. Finish "
                f"{keep} in its worktree and wb accept only it -m \"…\" (it commits), then wb discard "
                f"{', '.join(drop)}")
    return (f"took over {', '.join(names)}: the agents are stopped. "
            + ("They are alternatives" if len(names) > 1 else "It is one of the alternatives")
            + f" for one change, the attempts at {where}"
            + (f" (with {', '.join(others)})" if others else "")
            + ": finish the best one in its worktree and wb accept only that one -m \"…\" (it "
            "commits), then wb discard the rest (they count as not chosen)")


@contextmanager
def _ends_cleanly():
    """SIGTERM and SIGHUP end the command as an error would, so its cleanups run: the tests' group
    killed and swept (run_in_lane's finally), the scratch clone removed. Killed by Claude's Bash at
    its 2 minutes, wb verify left a clone and a test still running (#372, the audit of 1.6)."""
    def end(signum, _frame):
        raise SystemExit(128 + signum)
    old = {s: signal.signal(s, end) for s in (signal.SIGTERM, signal.SIGHUP)}
    try:
        yield
    finally:
        for s, h in old.items():
            signal.signal(s, h)


def cmd_verify(a):
    """A regression test on the base and on the candidate, each in a scratch checkout under the
    task's lane (#96): whether the test shows the bug the change fixes."""
    task = need(a.name)
    # an engine's files: its lane is an agent's, and task.json "damaged" was said for no model (#1652)
    _no_agent(task, "wb verify", "has no code to test")
    reap(task)
    if task.status.get("phase") in store.CLOSED:
        die(f"{a.name} is {task.status.get('phase')}")
    if task.status.get("phase") in store.ACTIVE:
        die(f"{a.name} is {task.status.get('phase')}: verify it at review, once the agent has stopped")
    cmd = a.test or task.spec.get("test_cmd")
    if not cmd:
        die("name the regression test's command: --test '<cmd>'")
    try:
        with _ends_cleanly():
            r = verify.run(task, cmd, a.files, a.timeout, a.expect or "", a.setup)
    except (RuntimeError, gitops.GitError) as e:
        die(str(e))
    print("\n".join(verify.lines(r)))


def cmd_shot(a):
    """The same interaction captured on the base and on the candidate, for a visual task (#98)."""
    task = need(a.name)
    _no_agent(task, "wb shot", "has no code to run")  # as wb verify (#1652)
    reap(task)
    if task.status.get("phase") in store.CLOSED | store.ACTIVE:
        die(f"{a.name} is {task.status.get('phase')}: capture it at review")
    try:
        with _ends_cleanly():
            m = verify.shot(task, a.capture, a.files, a.viewport, a.timeout, a.setup)
    except (RuntimeError, gitops.GitError) as e:
        die(str(e))
    print("\n".join(verify.shot_lines(m)))
    if a.chat:  # to the web chat, for a review from the phone (#99)
        n = int(Path(m["dir"]).name)
        left = f" {verify.LEFT_OUT.format(', '.join(m['left_out']))}." if m.get("left_out") else ""  # #836
        chat.send(" ".join(verify.shot_lines(m)[:1]) + left + " Reply here to send feedback on it.",
                  "claude", shots=chat.shots(task.name, n))
        print("sent to the web chat")


@one_at_a_time
def cmd_accept(a):
    a.merge = a.merge or bool(a.merge_as)  # --merge-as says how, so it merges (#352)
    if a.merge and os.environ.get("WB_SCHEDULE"):  # a scheduled run's headless driver (#1204)
        die(f"a scheduled run ({os.environ['WB_SCHEDULE']}) never merges: accept without --merge, "
            "and the user merges the branch when they are back")
    # an agent's headless conversation (#1710): never the user's yes; on OpenCode's service, where
    # WB_HEADLESS can't reach, known by its session (headless.caller_thread, #1748)
    if a.merge and (ht := _headless_caller()):
        die(f"a headless conversation ({ht['thread']}) never merges: accept without --merge, "
            "and the user merges the branch")
    task = need(a.name)
    # the user's standing word (#1720, Asking first's `merge`: "never ask: merge" in How you work, or
    # commands.json repos.<path>.merge_on_accept): every accept merges; a scheduled fire's or a
    # headless conversation's never, as its --merge (the user merges what ran while they were away,
    # or what another agent asked for: #1761, 2026-12-04, a headless turn's plain accept merged)
    a.merge = a.merge or (not store.unattended() and merge_on_accept(task))
    # a repo kept to linear history says so once, in commands.json `repos` (#352)
    a.merge_as = a.merge_as or (a.merge and context.repo_conf(
        gitops.repo_of(task.spec), task.spec.get("subdir")).get("merge")) or None  # its package's (#778)
    reap(task)
    spec, st = task.spec, task.status
    if st.get("phase") in store.CLOSED:
        if _finish_record(task):
            if reason := (st["unrecorded"].get("extra") or {}).get("merge_refused"):
                print(f"wb: not merged: {reason}", file=sys.stderr)
                # never the recorded reason itself: it is git's whole words, a squash's -m among them
                console.say("wb", "accept: not merged, as its interrupted try recorded", task=a.name,
                            exit=NOT_MERGED)
                sys.exit(NOT_MERGED)
            return
        die(f"{a.name} is already {st.get('phase')}")
    if st.get("phase") != "review" and not a.force:
        die(f"{a.name} is {st.get('phase')}, not waiting for review (--force accepts anyway)")
    if door.is_door(task):  # the orchestrator's door (2026-12-07): no repo, no branch, no results row
        return door.accept(task, a)
    if spec.get("report"):  # #1278: its result kept, nothing committed
        return _accept_report(task, a)
    # a generator role's task (#1652): the candidate chosen is copied in, then committed as any is
    gen = generator_task(spec)
    if a.pick is not None and not gen:
        die(f"--pick is a generator role's task's: {a.name} ran an agent, and its worktree is the work", 2)
    if a.pick_as is not None and a.pick is None:
        die("--as goes with --pick: the candidate to keep", 2)
    pick = _picked(task, a) if gen and not st.get("closing") else None
    if not a.message:  # optional in the parser for a report task's sake (#1278)
        die(f"wb accept {a.name} -m \"<commit subject>\": the commit needs its subject")
    repo = _repo(task)  # moved: said before anything is stopped or changed (#498)
    # A doomed accept once stopped the runner first, then died on "nothing to commit", leaving
    # the task running with no runner (the 2026-11-16 audit): check before stopping anything,
    # and a stopped task whose commit fails is stuck, for wb resume, feedback or discard.
    was_live = st.get("phase") in LIVE
    # an earlier accept that got past its commit: its record, not the branch's name, says what
    # is left. A retry recorded merged=false for a merge git had made and named a branch it had
    # deleted, and a last step with no new edits stayed in review once its worktree was gone
    # (#246, the audit of 1.2)
    close = st.get("closing")
    if (not close and was_live and st.get("steps", 1) == 1 and task.worktree.is_dir()
            and not gitops.changed(task.worktree, gitops.run_caches(task.worktree))):  # #1580
        die(f"{a.name} has no changes to accept yet: wait for it, or wb stop {a.name} first")
    # under --force it may still be running, and would set its phase back; stopped mid self-review
    # off its green tree, set_aside's one rule puts that tree back first, so the tree its tests
    # passed on is what's committed: _stop_runner alone committed the unfinished one, a check
    # still broken, without a word (#1596, bar loop #1030 round 5, M2, 2026-11-27). At review the
    # runner ended the round itself (a self-review's own finish, its tests passing, stands)
    if st.get("phase") == "review":
        _stop_runner(task)
    else:
        _say(_stop_aside(task, "wb accept --force", committed=True))
    checked = None if close else verify.note(task)  # before the commit: what Claude accepts it on (#97)
    rounds, autofix = st.get("round", 1), st.get("auto_fixes_total", 0) + st.get("auto_fixes", 0)
    msg = (f"{a.message}\n\nDelegated to {spec['model_label']} via OpenCode: {rounds} round(s), "
           f"{autofix} automatic test-fix, {st.get('reviews', 0)} review round(s)."
           f"\n\nWorkbench-Task: {a.name}\nOpenCode-Session: {st.get('session')}") if not gen else (
        # no agent and no OpenCode session: the engine and the candidate chosen are its provenance
        f"{a.message}\n\nMade by the {spec.get('role')} role's {gen[0]} engine {gen[1]}"
        + (f": {pick[0].name}, chosen of {spec.get('n')} candidate(s)." if pick else ".")
        + f"\n\nWorkbench-Task: {a.name}\nWorkbench-Generator: {gen[0]}:{gen[1]}")
    if close:
        commit, measured = close["commit"], close.get("step")
        if _gained_work(task, repo, commit):
            # the forced worktree removal below would delete what changed, and the merge leave
            # it out (#878)
            die(f"{a.name}'s worktree changed after an earlier wb accept committed {commit}: "
                f"put it back to that commit (git -C {shlex.quote(str(task.worktree))} status), "
                f"or keep the changes elsewhere, then wb accept {a.name} again")
    else:
        # from where the step began (gitops.step_base), not HEAD: a retry after an accept
        # killed between its commit and `closing` (#879, Claude's audit of 1.90.24), or a step
        # an interrupted wb next committed (#1302), read as 0 files and 0 lines, and the savings
        # card priced the task at nothing
        if pick:  # into the worktree before anything reads it (#1652)
            _place_pick(task, *pick)
        measured = results.step(task, landed=True, gaps=a.spec_gap)  # recorded below (#904)
        keep_tree = False  # _keep_left's
        try:
            commit, reused = _landed(task), False
            if not commit:
                head = gitops.git(task.worktree, "rev-parse", "HEAD").strip()
                with _settle_proposals(task, a.take_claude_md):  # kept if the commit fails (#507)
                    # Claude's ignored files too: a takeover's lib/ module was lost (#1179); and
                    # the agent's shell's: its `cat > lib/util.py` was (#1210)
                    wrote = runner.accept_writes(task) + ([pick[1]] if pick else [])
                    # the pick is the one file there and chosen by name: a 2 MB PNG or a WAV is
                    # no build output, and a path the user gave is theirs even where git ignores
                    include = a.include or bool(pick)
                    left = _left_out(task, wrote, include)
                    if head == spec["base"] or _to_commit(task, wrote):
                        commit = gitops.commit_all(task.worktree, msg, include, _signed(spec, a),
                                                   wrote, left, dropped := [])
                        if dropped:  # a test run's __pycache__, said (#1580)
                            print(gitops.run_caches_line(dropped))
                    else:  # nothing new: the branch's commits past the base are the work (the
                        # steps wb next committed, or Claude's own after a takeover: the audit)
                        commit = gitops.git(task.worktree, "rev-parse", "--short", "HEAD").strip()
                        reused = True
                    if left:  # kept before the worktree goes (#1179's review)
                        line, keep_tree = _keep_left(task, left)
                        print(line)
            # the branch must hold it before the worktree goes: on a detached HEAD the commit was
            # left in no branch at all (#417, the audit of 1.8)
            gitops.put_on_branch(repo, spec["branch"], commit, task.worktree)
            # inside: the commit is made, and a retry finds it (#498: outside, it died every time)
            tip = gitops.git(repo, "rev-parse", "--verify", f"{commit}^{{commit}}").strip()
        except gitops.GitError as e:  # nothing removed: the uncommitted work is still in the worktree
            if pick:
                _unplace_pick(task, pick[1])
            if was_live:
                task.set_status(phase="stuck", last=f"accept failed: {e}"[:200], pid=None)
                console.say("wb", "accept failed at its commit: the task, stopped for it, is left stuck",
                            task=a.name, err=_log_why(e, [msg, a.message]))
                die(f"{e}\n{a.name} is stopped: fix the cause and wb accept again, or wb resume, "
                    "wb feedback or wb discard it", said=_log_why(e, [msg, a.message]))
            # the record never says the commit's -m, nor another commit's subject (console.py)
            die(str(e), said=_log_why(e, [msg, a.message]))
        into = _merge_into(spec, repo) if a.merge else None
        if a.merge and into in (None, "HEAD"):
            into = gitops.current_branch(repo)
        close = {"commit": commit, "step": measured, "merge": bool(a.merge), "merge_into": into,
                 "merge_as": a.merge_as or "merge", "sign": _signed(spec, a)}
        if keep_tree:  # a left-out file it didn't copy: the worktree is its only copy (#1787)
            close["keep_worktree"] = True
        if reused:  # no commit of accept's: its message for a squash, and said unused otherwise (#1393)
            close["message"] = msg
        task.set_status(closing=close, tip=tip,  # before anything is removed
                        last=f"being accepted: wb accept {a.name} finishes it if this stops")  # #878
        # the commit, now, not once all of it is done: an accept killed in its merge leaves no end
        console.say("wb", "accept: committed", task=a.name, commit=commit, branch=spec.get("branch"),
                    reused=reused or None, merge=close["merge_as"] if a.merge else None, into=into, by=_log_by())
        _spec_gaps(task, a.spec_gap)
    tip = task.status["tip"]
    # before the branch can go: wb bench add reads the steps (#649), from a bundle in the task's
    # own state, not a ref in the user's repo (#799); the ref only if the bundle can't be made
    if gitops.bundle_steps(repo, spec["base"], tip, task.dir / gitops.STEPS_BUNDLE):
        gitops.drop_accepted(repo, a.name, tip)  # a retry's, made when an earlier try's failed
        task.set_status(accepted_ref_gone=True)
    else:
        gitops.keep_accepted(repo, a.name, tip)
        console.say("wb", "accept: the steps bundle could not be made, so a ref in the user's repo keeps them",
                    task=a.name, ref=gitops.ACCEPTED_REF.format(a.name))
    if close.get("keep_worktree"):  # said in the left-out line, a retry's too (#1787)
        pass
    elif warn := gitops.remove_worktree(repo, task.worktree):  # committed: the rest is cleanup
        print(f"wb: {warn}", file=sys.stderr)
        console.say("wb", "accept: the worktree was not removed cleanly", task=a.name, said=console.foreign(warn))
    context.drop_runtime_dir(task)
    context.drop_opencode_scratch(task)  # its OpenCode's snapshots; the sessions stay (#1010)
    merged, refused = close.get("merged_head"), None
    if close.get("merge") and not merged:
        into = close.get("merge_into")
        if into and into != "HEAD" and close.get("merge_from"):
            # an earlier try got into its merge, and a SIGKILL there left it half made: the retry
            # blamed it as uncommitted changes, or said merged with MERGE_HEAD still there
            # (#1231). No merge lock: while it's there, every other wb merge refuses the checkout.
            # Its signing git first, if it still waits: it landed the merge after this backed
            # it out, over the unmerged files (#1246)
            # Only its own paths, while they hold what it staged (`merge_tree`): its reset took
            # what the user staged meanwhile with it; changed since, nothing is undone (#1802)
            try:
                gitops.clear_killed_merge(repo, close["merge_from"], tip,
                                          close.get("merge_as", "merge"), close.get("merge_git"),
                                          close.get("merge_tree"))
            except gitops.GitError as e:
                refused = str(e)
                print(f"wb: not merged: {e}", file=sys.stderr)
                console.say("wb", "accept: not merged, an earlier try's killed merge could not be backed out",
                            task=a.name, into=into, err=_log_why(e, [msg, close.get("message"), a.message]))
        if refused:
            pass
        elif into and into != "HEAD" and gitops.contains(repo, f"refs/heads/{into}", tip):
            # made already: the commit that landed it, not the branch's head, which may be the
            # user's own commit made since (#1800)
            merged = gitops.landed(repo, into, close.get("merge_from"), tip)
        elif into and into != "HEAD" and (merged := gitops.squashed(
                repo, into, close.get("merge_from"), tip, close.get("message"))):
            pass  # a squash made already: it never holds the tip, so the retry squashed again (#432)
        else:
            try:
                if not into:
                    raise gitops.GitError(gitops.detached(repo, spec["branch"], had=True))
                # one merge into the checkout at a time, another task's or profile's too: one
                # backed out over another's landed merge rewound it (#639)
                with _ends_cleanly(), gitops.merge_lock(repo, say=_merge_waits(a.name)):
                    # where the target stood before: a squash interrupted before merged_head was
                    # saved is found from it on the retry (#432, the audit of 1.8)
                    # an earlier try's staged tree belongs with its merge_from (#1802)
                    close = {**{k: v for k, v in close.items() if k != "merge_tree"},
                             "merge_from": gitops.git(
                                 repo, "rev-parse", "--verify", "-q", f"refs/heads/{into}",
                                 check=False).strip()}
                    task.set_status(closing=close)

                    def note(**kw):  # into closing, for a retry: neither write drops the other
                        close.update(kw)
                        task.set_status(closing=close)
                    # every target is held to the base, a named branch too: reset or rebased
                    # since the start, the merge brought back what was withdrawn from it (#418)
                    # signed as the task's commit was, and a kill backs the checkout out: SIGTERM
                    # left MERGE_HEAD and the staged merge in the user's checkout (#420)
                    # its signing git, which outlives a SIGKILL of wb, for a retry to end (#1246)
                    merged = gitops.merge(repo, a.name, into, spec["base"], tip=tip,
                                          how=close.get("merge_as", "merge"),
                                          sign=close.get("sign", True) and _signed(spec, a),
                                          message=close.get("message"),
                                          staged=lambda tree: note(merge_tree=tree),
                                          started=lambda pid: note(
                                              merge_git=[pid, models._started(pid)]))
            except gitops.GitError as e:
                refused = str(e)
                print(f"wb: not merged: {e}", file=sys.stderr)
                # a squash's commit is made with -m <the message>, and its failure quotes it whole
                console.say("wb", "accept: not merged", task=a.name, into=into, how=close.get("merge_as"),
                            err=_log_why(e, [msg, close.get("message"), a.message]))
        if merged:
            task.set_status(closing={**close, "merged_head": merged})
            # VERBOSE: git's own normal line says the merge, with the commit, the head it moved
            # from and the repo (gitops.merge: `git merged task= how= commit= into= was= repo=`);
            # this one beside it said the same merge twice (the 2026-12-07 merge)
            console.detail("wb", "accept: merged", task=a.name, into=close.get("merge_into"), head=merged,
                           how=close.get("merge_as"))
    # landed by a merge or a fast-forward, the target keeps the steps alive; a squash doesn't.
    # Only a ref kept because the steps bundle couldn't be made (#799)
    into = close.get("merge_into")
    if merged and into and into != "HEAD" and not task.status.get("accepted_ref_gone") and \
            gitops.contains(repo, f"refs/heads/{into}", tip):
        if gitops.drop_accepted(repo, a.name, tip):  # (#799)
            task.set_status(accepted_ref_gone=True)
    if merged and gitops.git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{spec['branch']}",
                             check=False).strip() == tip:
        if close.get("merge_as") == "squash":  # never an ancestor of the squash: -d would keep it
            gitops.git(repo, "branch", "-D", spec["branch"], check=False)
        else:
            gitops.drop_merged_branch(repo, spec["branch"])
    extra = {"commit": commit, "merged": bool(merged)}
    if refused:  # asked and refused: the row says so, and the exit status (#247)
        extra["merge_refused"] = refused[:300]
    task.set_status(phase="accepted", last=f"accepted as {commit}" +
                    (f", merged {merged}" if merged else ", not merged" if refused else ""),
                    unrecorded={"outcome": "accepted", "step": measured, "extra": extra}, closing=None,
                    **({"kept_worktree": True} if close.get("keep_worktree") else {}))  # gc's archive leaves it (#1787)
    row = results.record(task, "accepted", measured, **extra)
    task.set_status(unrecorded=None)
    console.detail("wb", "accepted: its result row recorded", task=a.name, commit=commit, merged=bool(merged),
                   refused=bool(refused))
    # a best-of attempt's siblings discarded before this pick: their rows lost (#1568, 2026-11-26)
    store.mark_not_chosen(runs.discarded_siblings(task))
    _ack_all(task)
    _closed(task)
    try:  # a reminder: it once turned a finished accept into exit 1 (the 2026-11-16 audit)
        # the task's own commit counts: by its recorded object, as --merge deleted the branch,
        # and every merged accept then said the repo had no CLAUDE.md (#269, the audit of 1.2)
        rev, sub = gitops.git(repo, "rev-parse", "--short", tip).strip(), spec.get("subdir") or ""
        note = claude_md_status(repo, rev, sub)  # the package's own (#783)
        # a committed AGENTS.md is the agent's instructions, as wb start just said: told to
        # write a CLAUDE.md at every accept, it contradicted start (#1513, 2026-11-26)
        if note == "no CLAUDE.md" and (_agents_md_at(repo, rev, sub) or _agents_md_at(repo, rev)):
            note = None
    except (gitops.GitError, OSError, ValueError) as e:
        console.detail("wb", "accept: whether the repo has a CLAUDE.md could not be read", task=a.name,
                       err=_log_why(e))
        note = None
    if note == "no CLAUDE.md":  # how current it is, and "keep it current", went (#1322)
        print("the repo has no CLAUDE.md: write one (wb init)")
    # an API task's money on its line; the savings estimate isn't said on every close (#1322)
    paid = f" · {p}" if (p := savings.paid(row)) else ""
    # the branch ends on a commit that isn't accept's (a step's, Claude's own): -m went nowhere
    # but a squash, and nothing said so (#1393, 2026-11-25)
    if close.get("message") and not (merged and close.get("merge_as") == "squash"):
        paid += f" (-m unused: nothing changed since {commit})"
    print(f"accepted {a.name}: commit {commit} on {spec['branch']}" +
          (f", merged into {close['merge_into']} as {merged}{paid}" if merged else
           f"{paid}\n" + _merge_line(repo, spec, close, a)))
    if not merged and not refused and (offer := _merge_offer()):
        print(offer)
    _say(checked)
    _say(lessons.nudge(task, "accepted"))
    _say(_learn_note(row))
    if refused:  # accepted, not merged: a script or Claude reading 0 went on as if main had it
        sys.exit(NOT_MERGED)  # (#247, the audit of 1.2)


def _learn_note(row: dict) -> str:
    """After an accept or a discard (#1733): a note when the row just written tipped its role's record
    to a model `wb route learn` now proposes (or recommends), "" otherwise and on any failure: a
    close never fails on its note."""
    if not isinstance(row, dict) or not row.get("role") or row.get("trial"):
        return ""
    try:
        return roster.tipped(row, routes.read(), store.results(generators=True), can_run=_can_run_target)
    except (routes.RoutesError, OSError, ValueError) as e:
        console.detail("wb", "no learn note: the roles or the results could not be read", role=row.get("role"),
                       err=console.err(e))
        return ""


def _picked(task: store.Task, a) -> tuple[Path, str]:
    """wb accept --pick FILE [--as PATH] on a generator task (#1652): the candidate (by its name,
    or a path inside the task's candidates) and its repo-relative destination, assets/<file> by
    default. Refused before anything is stopped or changed: no pick (the candidates named), one
    that isn't a candidate, and a destination that is absolute, leaves the repo or is in .git."""
    have = candidates_of(task)
    names = ", ".join(p.name for p in have) or "none"
    if a.pick is None:
        die(f"{a.name} is a generator's task: wb accept {a.name} --pick <file> [--as <repo path>] -m "
            f"\"<subject>\" keeps one of its candidates ({names}, in {task.dir / GENERATED})", 2)
    given = Path(a.pick).expanduser()
    at = given if given.is_absolute() or len(given.parts) > 1 else task.dir / GENERATED / given
    try:
        at = at.resolve()
    except OSError:
        at = None
    if at not in [p.resolve() for p in have]:
        die(f"--pick {a.pick}: not one of {a.name}'s candidates ({names})", 2)
    rel = a.pick_as if a.pick_as is not None else f"assets/{at.name}"
    parts = Path(rel).parts
    if not rel.strip() or Path(rel).is_absolute() or ".." in parts or (parts and parts[0] == ".git") \
            or rel.endswith(("/", os.sep)):
        die(f"--as {rel}: a file's path inside the repo, relative to its root (assets/{at.name})", 2)
    return at, Path(rel).as_posix()


def _place_pick(task: store.Task, src: Path, rel: str) -> None:
    """The chosen candidate copied to ``rel`` in the task's worktree, a directory made for it: a
    path that resolves outside the worktree (a link in the base) is refused."""
    wt = task.worktree.resolve()
    dest = wt / rel
    if not dest.parent.resolve().is_relative_to(wt) or dest.is_symlink() or dest.is_dir():
        die(f"--as {rel}: it isn't a file's place in {task.name}'s worktree", 2)
    try:  # a file on the way (--as answer.txt/x.png) is no directory: said, never a traceback
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
    except OSError as e:
        die(f"--as {rel}: {e.strerror or e}", 2)
    print(f"picked {src.name}: {rel}")


def _unplace_pick(task: store.Task, rel: str) -> None:
    """An accept whose commit failed takes back the pick it copied while git doesn't track it: left
    there, a retry with another --pick committed both files (the review of #1652, 2026-11-28)."""
    if gitops._run(task.worktree, ("ls-files", "--error-unmatch", "--", rel), check=False).returncode:
        (task.worktree / rel).unlink(missing_ok=True)


def _accept_report(task: store.Task, a) -> None:
    """wb accept of a report task (#1278): its result kept (tasks/<task>/result.json), nothing
    committed. Its worktree goes, and its branch, which holds no commit of its own; its results row
    is `reported` and marked `report`, which store.results leaves out of the router's, the
    slices', the tuning's and the skills' evidence: a report is no coding step."""
    if not (task.dir / runner.RESULT).is_file() and not a.force:
        die(f"{a.name} has no valid result to keep (wb report {a.name}); wb feedback asks again, "
            f"wb discard drops it")
    _stop_runner(task)
    repo = gitops.repo_of(task.spec)
    if warn := gitops.remove_worktree(repo, task.worktree):
        print(f"wb: {warn}", file=sys.stderr)
        console.say("wb", "accept: the worktree was not removed cleanly", task=a.name, said=console.foreign(warn))
    context.drop_runtime_dir(task)
    context.drop_opencode_scratch(task)
    branch = task.spec["branch"]
    tip = gitops.git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False).strip() \
        if repo.is_dir() else ""
    gone = bool(tip) and tip == task.spec.get("base") and gitops.delete_branch(repo, a.name, at=tip)
    task.set_status(phase="accepted", last="report kept", pid=None,
                    unrecorded={"outcome": "reported", "step": None, "extra": {}})
    row = results.record(task, "reported")
    task.set_status(unrecorded=None)
    console.say("wb", "accept: the report kept, nothing committed", task=a.name, branch_deleted=bool(gone),
                by=_log_by())
    _ack_all(task)
    _closed(task)
    print(f"accepted {a.name}: its report is kept ({task.dir / runner.RESULT}), nothing committed"
          + (f"; branch {branch} deleted" if gone else "") + (f" · {p}" if (p := savings.paid(row)) else ""))


def _gained_work(task: store.Task, repo: Path, commit: str) -> bool:
    """Whether a retried accept's worktree holds work its commit doesn't: an intact worktree with
    a change other than a deleted file, or moved off the commit. One the earlier try's removal
    left half-deleted is not: its files gone read as deletions, its `.git` gone as a GitError,
    and every retry refused it while discard, feedback and the rest pointed back at wb accept
    (the review of #878). Nothing a deletion drops is lost: the commit has it."""
    if not task.worktree.is_dir():
        return False
    try:
        # not the run caches the commit left out (#1580): a retry refused every accept of a
        # task whose tests ran in the worktree
        left = [ln for ln in gitops.changed(task.worktree, gitops.run_caches(task.worktree)).splitlines()
                if ln[:2].strip() != "D"]
        head = gitops.git(task.worktree, "rev-parse", "HEAD", check=False).strip()
    except gitops.GitError:  # its .git removed (or not what it said): being removed
        return False
    return bool(left) or head != gitops.git(
        repo, "rev-parse", "--verify", "-q", f"{commit}^{{commit}}", check=False).strip()


NOT_MERGED = 5  # wb accept --merge's exit status when the accept stands and the merge was refused


MERGE_OFFERED = "merge-offered.json"  # $WB_HOME: the first accept's offer to merge every one, said (#1720)


def merge_on_accept(task: store.Task) -> bool:
    """Whether wb accept merges ``task`` unasked: Asking first's `merge` not asked (the level never,
    or the user's "never ask: merge" line in How you work; normal and careful leave the branch, its
    merge command said), or commands.json's
    repos.<path>.merge_on_accept for its repo (#1720, the nagcheck's ask-once-then-remember: the
    user merged or said "merge" for every task). A merge it refuses leaves the accept standing,
    as --merge's (NOT_MERGED)."""
    if not studio.asks("merge")[0]:
        return True
    return context.repo_conf(gitops.repo_of(task.spec), task.spec.get("subdir")).get("merge_on_accept") is True


MERGE_OFFER = ('tell the user once, in one line: say "always merge" and every accept merges from now on '
               '(on their word: wb studio ask merge never --said "<their words>")')


def _merge_offer() -> str:
    """The first accept's offer, once ever ($WB_HOME/merge-offered.json), unless the user's line
    already answered it either way, the merge isn't asked about (Never merges and says so), or
    the user's "never ask: offers" line makes no offers (the nagcheck's review, 2026-12-03): below
    careful an offer is a one-line mention, never a question (#1720, 2026-12-04), which this is:
    MERGE_OFFER, a line the driver says to the user, where the text before it was an instruction
    for a word they had never been told to say. Never in a turn nobody at the computer reads
    (store.unattended, #1761): the one offer went to another agent or a morning summary."""
    path = store.home() / MERGE_OFFERED
    if (store.unattended() or studio.line_mode("merge") != "default" or not studio.asks("merge")[0]
            or studio.verdict("offers")[2] == "no" or path.exists()):
        return ""
    store.write_json(path, {"at": store.now()})
    return MERGE_OFFER


def _merge_line(repo: Path, spec: dict, close: dict, a) -> str:
    """The line for merging the task's branch by hand, wb accept's and (``close`` empty) wb
    discard's for the steps it kept: into the branch --merge chose, else the one the task
    started from, else the checkout's, switching there first. It merged into whatever was out,
    so after "has feature-x out, not main" it landed on feature-x, or on a detached HEAD the next
    checkout dropped (#1154, 2026-11-24; discard's plain `git merge` the same, and in no mode
    or signing of the repo's, #1174). No branch known on a detached HEAD: no line to run."""
    if gitops.jj_colocated(repo):  # jj keeps git's HEAD detached: jj merges it (#385)
        return f"merge with: {gitops.jj_merge(repo, spec['branch'])}"
    into = close.get("merge_into") if close.get("merge") else _merge_into(spec, repo)
    if into in (None, "HEAD"):
        into = gitops.current_branch(repo)
    if not into:
        return (f"to merge: {repo} has a detached HEAD and the task recorded no branch; check out "
                f"the branch {spec['branch']} belongs on, then merge it there")
    return f"merge into {into} with: " + gitops.merge_by_hand(
        repo, spec["branch"], close.get("merge_as") if close.get("merge") else
        # a removed starting linked worktree: ``repo`` is already repo_of(spec) (#1912, 2026-12-08)
        context.repo_conf(repo, spec.get("subdir")).get("merge") or "merge",
        close.get("sign", True) and _signed(spec, a), into)


def _merge_waits(name: str):
    """gitops.merge_lock's `say` for wb accept: its line on stderr, as before, and in the
    operator's log (said once a wait, never per look at the lock)."""
    def say(m):
        print(f"wb: {m}", file=sys.stderr)
        console.say("wb", "accept: waiting for another merge into the checkout", task=name)
    return say


def _merge_into(spec: dict, repo: Path) -> str | None:
    """The branch wb accept --merge lands on: the one the task started from, or None (a tag or a
    commit: any checked-out branch holding the base). The tag itself was passed for a branch
    name, and every merge of a task started from one was refused (the 2026-11-18 audit, #87)."""
    if "base_branch" in spec:
        return spec["base_branch"]
    ref = spec.get("base_ref") or "HEAD"  # a task from before base_branch was recorded
    return ref if ref == "HEAD" else gitops.start_branch(repo, ref)


def _finish_record(task: store.Task) -> bool:
    """A closed task whose results row an interrupted accept or discard never wrote (status
    `unrecorded`, set with the phase): write it now, from what that run measured. The
    task was missing from stats and the router's evidence for good, and a retry said only "already
    accepted" (the 2026-11-18 audit, #88)."""
    todo = task.status.get("unrecorded")
    if not todo:
        return False
    if not any(r.get("task") == task.name for r in store.results(trials=True, generators=True)):  # once
        results.record(task, todo["outcome"], todo.get("step"), **(todo.get("extra") or {}))
    task.set_status(unrecorded=None)
    console.say("wb", "the result row an interrupted accept or discard never wrote: recorded now",
                task=task.name, outcome=todo.get("outcome"))
    _ack_all(task)
    try:
        _drop_reviews(task)  # the interrupted close never reached _closed (#1198)
    except (OSError, gitops.GitError) as e:
        console.detail("wb", "the step's review refs not dropped", task=task.name, err=_log_why(e))
    commit = (todo.get("extra") or {}).get("commit")
    print(f"{task.name} was {todo['outcome']}" + (f" as {commit}" if commit else "")
          + "; its result is recorded now")
    return True


GC_EVERY = 86400  # a close runs gc at most once a day (gc.json): a task closed is a moment's work
RULES_GRACE = 3600  # a rules directory with no task yet may be a start in progress
STARTING = "starting.json"  # a start's repo, worktree and pid, until its task.json is written (#376)


def _dead_start(task: store.Task) -> dict | None:
    """A half-made start of ``task`` whose wb start is gone: its starting.json ({} when it died
    before writing one and RULES_GRACE has passed), or None while it may still be under way."""
    if task.exists or not task.dir.is_dir():
        return None
    info = store.read_json(task.dir / STARTING)
    if isinstance(info, dict) and info.get("machine") not in (None, store.machine()):
        # another machine's start, on a shared state directory: its pid means nothing here, and
        # gc took a start under way there for a dead one (#876); none outlives RULES_GRACE
        at = info.get("at")
        return None if not isinstance(at, (int, float)) or time.time() - at < RULES_GRACE else info
    if isinstance(info, dict) and isinstance(info.get("pid"), int):
        # with its start: a recycled pid refused a retry and kept the worktree from gc (#532)
        return None if models._alive(info["pid"], info.get("start")) else info
    try:
        young = time.time() - task.dir.stat().st_mtime < RULES_GRACE
    except OSError:
        return None
    return None if young else {}


def _drop_start(task: store.Task, info: dict) -> None:
    """Undo a half-made start: its worktree and registration, its branch (it holds no work: the
    agent never ran), its directory and its rules. The branch only when starting.json says this
    start made it, and only while it still points at the commit it was made at: an earlier
    task's branch, or one moved since, stays (#416)."""
    repo = Path(info.get("repo") or "/nonexistent")
    if repo.is_dir():
        if info.get("worktree"):  # unlocked first when git left it "initializing" (#376, #529)
            gitops.remove_worktree(repo, Path(info["worktree"]))  # its registration only (#641)
        if info.get("branch") == gitops.branch_name(task.name) and info.get("branch_at"):
            gitops.delete_branch(repo, task.name, at=info["branch_at"])
    gitops._rmtree(task.dir)
    _rmtree_said(context.rules_dir(task), "a dead start's rules directory")
    # wb start's own retry of a killed start's name, and gc's sweep: the one place both pass
    console.say("wb", "dropped a dead half-made start", task=task.name, pid=info.get("pid"),
                repo=console.where(info.get("repo")) or None, worktree=bool(info.get("worktree")),
                branch=bool(info.get("branch_at")))


# Another machine's scratch directory (its name's machine tag, store.scratch) is left to that
# machine's gc this long: gc here removed a live one, its pid not in this process table (#876)
FAR_SCRATCH_AGE = 86400


def _maker_alive(pid: str, tag: str) -> bool:
    """Whether a scratch directory's maker (its name's <pid>.<start tag>[.<machine tag>],
    store.scratch) still runs: a pid recycled since is another process, and its clone was kept
    for ever (#532). An untagged name (made before the tag, or where no start could be read) goes
    by the pid alone; another machine's, by its age (FAR_SCRATCH_AGE, #876)."""
    tag, _, mach = tag.partition(".")
    if mach and mach != store.machine_tag():
        return True  # _drop_scratches judges it by its age
    if not (pid.isdigit() and models._alive(int(pid))):
        return False
    return not tag or models.same_tag(int(pid), tag)


def _scratch_pid(name: str) -> str | None:
    """The maker in a scratch directory's name, `<pid>` or `<pid>.<start tag>` (store.scratch,
    or wb bench add's `.<case>.<pid>.tmp`), or None when it is no scratch directory."""
    if pre := next((p for p in store.SCRATCH_PREFIXES if name.startswith(p)), None):
        return name[len(pre):].split("-")[0]
    if name.startswith(".") and name.endswith(".tmp") and name.count(".") >= 3:
        return name[:-4].rsplit(".", 1)[1]
    return None


def _scratch_homes() -> list[Path]:
    """Where scratch directories are made: the home; the bench's, its cases; and each default
    output directory of wb image, wb audio and wb video (`.wb-image-`, `.wb-audio-`, `.wb-video-`:
    #1652, 2026-11-28). A command killed at Claude's Bash limit left them all (#589, the audit of 1.90)."""
    home = store.home()
    outs = [d for kind in ("images", "audio", "videos") if (home / kind).is_dir()
            for d in sorted((home / kind).iterdir()) if d.is_dir() and not d.is_symlink()]
    return [home, home / "bench", home / "bench" / "cases", *outs]


def _drop_scratches() -> int:
    """The scratch directories (_scratch_pid) SCRATCH_AGE old whose maker is gone (#376, #439,
    #589): the home's, bench/'s, where a killed `wb bench add` leaves its clones, and the rest."""
    n = 0
    for d in [d for h in _scratch_homes() if h.is_dir() for d in sorted(h.iterdir())]:
        maker = _scratch_pid(d.name)
        if maker is None or not d.is_dir() or d.is_symlink():
            continue
        pid, _, tag = maker.partition(".")
        far = tag.partition(".")[2] not in ("", store.machine_tag())  # #876
        try:
            age = time.time() - d.stat().st_mtime
        except OSError:
            continue
        if far and age > FAR_SCRATCH_AGE or age > store.SCRATCH_AGE and not _maker_alive(pid, tag):
            gitops._rmtree(d)
            n += 1
            console.detail("wb", "gc: a scratch directory whose maker is gone removed", path=console.where(d),
                           maker=pid, days=round(age / 86400, 1))
    return n


def _keep_grants(task: store.Task) -> None:
    """The task's grants into its status (`grants_kept`) before its rules go: wb bench add,
    later, replays a case with them, and found them empty once the close had deleted the rules
    (#250, the audit of 1.2)."""
    kept = store.read_json(store.home() / "rules" / task.name / "grants.json", {}) or {}
    if kept and task.exists and not task.status.get("grants_kept"):
        task.set_status(grants_kept=kept)


def _closed(task: store.Task) -> None:
    """A task just closed: its rules go (55 were left over here, the 2026-11-19 audit), and once
    a day the rest of gc. Never an accept's or discard's failure."""
    _keep_grants(task)
    _rmtree_said(store.home() / "rules" / task.name, "a closed task's rules directory")
    try:
        _drop_reviews(task)  # its review trees' refs (#1198)
    except (OSError, gitops.GitError) as e:
        print(f"wb: {e}", file=sys.stderr)
        console.say("wb", "a closed task's review refs were not dropped", task=task.name, err=_log_why(e))
    if time.time() - ((store.read_json(store.home() / "gc.json", {}) or {}).get("at") or 0) > GC_EVERY:
        try:
            gc()
        except (OSError, gitops.GitError, RuntimeError) as e:
            print(f"wb: gc: {e}", file=sys.stderr)
            console.say("wb", "gc failed", after=task.name, err=_log_why(e))


def gc(days: float = store.ARCHIVE_DAYS, branches: bool = False) -> dict:
    """What history leaves behind (the 2026-11-19 audit, finding 18): closed tasks archived after
    ``days`` (store.archive), handled notices older than that moved to notify.old.jsonl, the
    rules of closed or vanished tasks, stale runtime directories, and with ``branches`` the
    delegate branches of tasks accepted and merged (wb gc), the web chat's uploads past
    ``days`` once their message is read, and the backing task of a sandboxed conversation closed
    ``days`` ago (sandbox.drop_closed). The counts of each."""
    out = {"archived": len(store.archive(days)), "notices": _rotate_notices(days),
           "runs": runs.archive(days)}
    rules = store.home() / "rules"
    out["rules"] = 0
    for d in sorted(rules.iterdir()) if rules.is_dir() else []:
        t = store.Task(d.name)
        if t.status.get("phase") in store.CLOSED or (
                not t.exists and time.time() - d.stat().st_mtime > RULES_GRACE):
            _keep_grants(t)
            _rmtree_said(d, "gc: a rules directory")
            out["rules"] += 1
            console.detail("wb", "gc: a closed or vanished task's rules removed", task=d.name)
    out["runtime"] = context.drop_stale_runtime_dirs(store.all_tasks())
    out["scratch"] = _drop_scratches()
    out["starts"] = 0
    for d in sorted(store.tasks_dir().iterdir()) if store.tasks_dir().is_dir() else []:
        t = store.Task(d.name)
        if store.NAME_RE.match(d.name) and (half := _dead_start(t)) is not None:
            _drop_start(t, half)
            out["starts"] += 1
    out["uploads"] = chat.drop_old_uploads(days)  # the web chat's attachments, once delivered (#623)
    from . import sandbox  # a sandboxed conversation's backing task, once it is closed that long (2026-12-07)
    out["sandboxes"] = sandbox.drop_closed(days)
    out["slimmed"] = store.slim_archive()  # the old archive's logs and test outputs (#740)
    out["old_notices"] = _cap_old_notices()
    out["leftovers"] = _drop_leftovers(days)
    out["branches"] = _merged_branches() if branches else 0
    out["refs"] = _released_refs() if branches else 0
    store.write_json(store.home() / "gc.json", {"at": store.now(), **out})
    try:  # gc.json keeps the last run alone: each run's counts, here (bytes for the two that free them).
        # NORMAL when it removed something; a pass that found nothing is VERBOSE: every accept and
        # discard runs one, and thirteen zeros after each was the log's most common line (2026-12-07)
        counts = {k: v if isinstance(v, (int, float)) else len(v) for k, v in out.items()}
        (console.say if any(counts.values()) else console.detail)("wb", "gc: done", days=f"{days:g}", by=_log_by(),
                                                                  **counts)
    except Exception:
        pass
    return out


NOTIFY_OLD_MAX = 8 << 20  # notify.old.jsonl past this keeps its newest half: no code reads it


def _cap_old_notices() -> int:
    """notify.old.jsonl cut to its newest half once past NOTIFY_OLD_MAX: each review notice there
    carries up to 32,000 characters of diff, and it only grew (#740, the 2026-11-21 audit). The
    bytes dropped."""
    path = store.home() / "notify.old.jsonl"
    with store.locked(store.home() / "notify.jsonl.lock"):  # as _rotate_notices appends to it
        try:
            size = path.stat().st_size
            if size <= NOTIFY_OLD_MAX:
                return 0
            with open(path, "rb") as fh:
                fh.seek(size - NOTIFY_OLD_MAX // 2)
                tail = fh.read()
        except OSError:
            return 0
        tail = tail[tail.find(b"\n") + 1:]  # from a whole line
        store.replace_bytes(path, tail)
        return size - len(tail)


def _drop_leftovers(days: float) -> int:
    """What other commands leave in the state directory and nothing removed (#740): a skill
    import's copy (imports/, read once by Claude before its own version is added) older than
    ``days``, and claude-sessions/<pid> of a Claude Code process gone ``days`` ago that no open
    task records. How many went."""
    cutoff, gone = time.time() - days * 86400, 0
    imports = store.home() / "imports"
    # never a copy's name: skills.fetch names it after its URL, userinfo and all, the `:` and `@`
    # made `-`, so a password in it has no shape the scrubber knows (the reviewers, 2026-12-06)
    for d in sorted(imports.iterdir()) if imports.is_dir() else ():
        age = None
        try:
            if (at := d.lstat().st_mtime) < cutoff:
                age = int((time.time() - at) // 86400)
                shutil.rmtree(d) if d.is_dir() and not d.is_symlink() else d.unlink()
                gone += 1
                console.detail("wb", "gc: an old skill import's copy removed", days=age)
        except OSError as e:
            # an OSError's own words name the file: its type and the system's words alone
            console.detail("wb", "gc: a skill import's copy not removed", days=age,
                           err=f"{type(e).__name__}: {e.strerror or 'error'}")
            continue
    sessions = store.home() / "claude-sessions"
    held = {str(t.spec.get("claude_pid")) for t in store.all_tasks()
            if t.status.get("phase") not in store.CLOSED}
    for f in sorted(sessions.iterdir()) if sessions.is_dir() else ():
        try:
            if not f.name.isdigit() or f.name in held or f.stat().st_mtime >= cutoff:
                continue
            try:
                os.kill(int(f.name), 0)
                continue  # alive, or a process by that number: kept
            except ProcessLookupError:
                pass
            except OSError:  # alive and someone else's
                continue
            f.unlink()
            gone += 1
            console.detail("wb", "gc: a gone Claude Code process's session record removed", pid=f.name)
        except OSError as e:
            console.detail("wb", "gc: a session record not removed", pid=f.name, err=console.err(e))
            continue
    return gone


def _rotate_notices(days: float) -> int:
    """Move notify.jsonl's notices older than ``days`` that are handled (acknowledged, or their
    task closed or gone) to notify.old.jsonl: each carries up to 32K of report, and every wb wait
    wake and acknowledgement parsed the whole file, 529 KB for 158 notices (the 2026-11-19
    audit). Under the file's own lock, so no notice appended meanwhile is lost."""
    path = store.home() / "notify.jsonl"
    cutoff = time.time() - days * 86400

    def handled(r) -> bool:
        if not isinstance(r, dict) or not isinstance(r.get("ts"), (int, float)):
            return True  # no notice at all (store.notices skips it)
        if r["ts"] > cutoff:
            return False
        if "task" not in r and isinstance(r.get("run"), str) and store.NAME_RE.match(r["run"]):
            run = runs.Run(r["run"])  # #1278: a run's notice, handled once taken or its run closed
            return not run.exists or run.status.get("phase") == "closed" or r["ts"] <= run.acked
        if not (isinstance(r.get("task"), str) and store.NAME_RE.match(r["task"])):
            return True
        t = store.Task(r["task"])
        return not t.exists or t.status.get("phase") in store.CLOSED or r["ts"] <= _acked(t)

    with store.locked(path.with_name(path.name + ".lock")):
        rows = store.read_jsonl(path)[0]
        line = lambda r: json.dumps(r, ensure_ascii=False).encode() + b"\n"  # noqa: E731
        old, kept = [], []
        for r in rows:
            (old if handled(r) else kept).append(r)
        if old:
            with open(path.with_name("notify.old.jsonl"), "ab") as fh:
                fh.write(b"".join(map(line, old)))
                store._synced(fh)  # on the disk before they leave notify.jsonl
            store.replace_bytes(path, b"".join(map(line, kept)))  # synced (#734)
    return len(old)


def _refs_read(repo: Path, under: str) -> tuple[dict, int, str]:
    """A repo's refs under ``under`` as {refname: object}, as gc reads them once a repo, with
    git's exit status and what it said: a listing that failed reads as no ref at all, and gc
    then records each task's branch or ref as gone for good (_log_gone says so)."""
    r = gitops._run(repo, ("for-each-ref", "--format=%(objectname) %(refname)", under), check=False)
    lines = r.stdout.decode("utf-8", "replace").splitlines()
    return (dict(line.split(" ", 1)[::-1] for line in lines if " " in line), r.returncode,
            (r.stderr or b"").decode("utf-8", "replace"))


def _log_gone(what: str, repo: Path, marked: list[str], refs: dict, code: int, err: str) -> None:
    """gc recorded tasks' delegate branches (status `branch_gone`) or accepted refs
    (`accepted_ref_gone`) as gone, never to be looked at again: a state change of wb's own that
    was said nowhere. NORMAL when git could not list the repo's refs, so that "gone" is a failed
    read's (the reviewers, 2026-12-06: the marks are for good, and gc then never deletes that
    branch or ref); VERBOSE when git answered and they are not there (an accept --merge deleted
    its own branch, the user theirs)."""
    if not marked:
        return
    try:
        (console.say if code else console.detail)(
            "wb", f"gc: {what} read as gone: their tasks are not looked at again", repo=console.where(repo),
            n=len(marked), tasks=",".join(marked[:8]) + (",…" if len(marked) > 8 else ""), refs_read=len(refs),
            exit=code, err=console.foreign(err, 120) or None if code else None)
    except Exception:
        pass


def _merged_branches() -> int:
    """Delete the delegate branches of accepted tasks that have landed: merged by wb accept
    --merge before it deleted them itself, or by hand after a plain accept (the skill's default,
    whose `git merge` line left delegate/<task> for good). Each tip is recorded first (status
    `tip`), which wb bench finds the task's commits from; a branch moved past that tip since is
    the user's and stays (#930); then `branch -d` (merged into the checkout's HEAD or its
    upstream), else a compare-and-delete when the task's base branch holds the tip, never while a
    worktree has the branch out (#930: its HEAD was left naming no ref). A branch gone, or deleted here, is recorded (status `branch_gone`) and never looked
    at again: every merged task ever recorded cost a git call on every run, 2,828 of them in
    1.8 s on tmpfs, minutes on /mnt/c (#686). Each repo's delegate refs are listed once. A branch
    squash-merged (a PR) holds commits its target lacks, so it stays."""
    by_repo: dict[Path, list] = {}
    for name in sorted({r["task"] for r in store.results(trials=True) if r.get("outcome") == "accepted"}):
        t = store.Task(name)
        if not t.exists or t.status.get("branch_gone") or not (branch := t.spec.get("branch")):
            continue
        if (repo := gitops.repo_of(t.spec)).is_dir():
            by_repo.setdefault(repo, []).append((t, branch))
    n = 0
    for repo, tasks in by_repo.items():
        refs, code, err = _refs_read(repo, "refs/heads/delegate/")
        marked = []
        for t, branch in tasks:
            if not (tip := refs.get(f"refs/heads/{branch}")):
                t.set_status(branch_gone=True)
                marked.append(t.name)
                continue
            if not (accepted := t.status.get("tip")):  # accepted before accept recorded it
                accepted = tip
                t.set_status(tip=tip)
            if tip != accepted:  # moved since accept (more work on it): the user's now, it stays
                continue  # (#930: the tip compared was the one read here, so it went if merged)
            if gitops.drop_landed_branch(repo, branch, tip, t.spec.get("base_branch")):
                n += 1
                t.set_status(branch_gone=True)
                # a deletion in the user's own repository: by name and tip, so it can be put back
                console.say("wb", "gc: a landed delegate branch deleted in the user's repo", task=t.name,
                            repo=console.where(repo), branch=branch, tip=tip[:12])
        _log_gone("delegate branches", repo, marked, refs, code, err)
    return n


def _released_refs() -> int:
    """Delete each accepted task's refs/workbench/accepted/<task>, the ref wb accept kept in the
    user's repo before #799 (or when it couldn't write the task's steps bundle): kept for good, each
    task's steps showed in `git log --all`, mirrors copied them and git's gc never pruned them (the
    second 2026-11-21 audit). wb bench add reads the steps from gitops.STEPS_BUNDLE now, so the ref
    is moved into that bundle first; one whose tip landed in the task's base branch (which keeps
    every step alive) just goes, and so does one whose bundle can't be made once each step has its
    case (#649). The bundle stays as long as the task: removed once every step had its case, a
    case removed with wb bench rm (#740) could never be made again after a squash accept, once
    git's gc pruned the steps (#940, the v1.90.24 review); it holds base..tip alone. A ref gone,
    or deleted here, is recorded (status `accepted_ref_gone`) and never looked at again, and each
    repo's refs are listed once, with one `for-each-ref --merged` per base branch: not a call per
    task on every run (#686)."""
    cased: dict[str, set] = {}
    for c in bench.cases().values():
        cased.setdefault(c.get("task"), set()).add(c.get("step"))
    by_repo: dict[Path, list] = {}
    done: dict[str, bool] = {}
    for name in sorted({r["task"] for r in store.results(trials=True) if r.get("outcome") == "accepted"}):
        t = store.Task(name)
        if not t.exists:
            continue
        done[name] = set(range(1, int(t.status.get("steps") or 1) + 1)) <= cased.get(name, set())
        if not t.status.get("accepted_ref_gone") and (repo := gitops.repo_of(t.spec)).is_dir():
            by_repo.setdefault(repo, []).append(t)
    n = 0
    for repo, tasks in by_repo.items():
        refs, code, err = _refs_read(repo, "refs/workbench/accepted/")
        marked = []
        landed: dict[str, set] = {}
        for t in tasks:
            base = t.spec.get("base_branch")
            if refs and base and base not in landed:
                landed[base] = set(gitops.git(
                    repo, "for-each-ref", f"--merged=refs/heads/{base}", "--format=%(refname)",
                    "refs/workbench/accepted/", check=False).split())
        for t in tasks:
            ref = gitops.ACCEPTED_REF.format(t.name)
            if not (tip := refs.get(ref)):  # one from before #649, or deleted by hand
                t.set_status(accepted_ref_gone=True)
                marked.append(t.name)
                continue
            # into the bundle even when each step has its case: a case removed could be made
            # again only from it (#940); dropped outright then only when it can't be made
            if (ref in landed.get(t.spec.get("base_branch"), ()) or
                    gitops.bundle_steps(repo, t.spec["base"], tip, t.dir / gitops.STEPS_BUNDLE)
                    or done[t.name]) and gitops.drop_accepted(repo, t.name, tip):
                t.set_status(accepted_ref_gone=True)
                n += 1
                console.say("wb", "gc: an accepted task's ref deleted in the user's repo", task=t.name,
                            repo=console.where(repo), ref=ref, tip=tip[:12])
        _log_gone("accepted refs", repo, marked, refs, code, err)
    return n


def cmd_gc(a):
    """Tidy what history leaves behind (gc); wb accept and discard run it once a day too."""
    out = gc(a.days, branches=True)
    print(f"archived {out['archived']} task(s) and {out['runs']} run(s) closed over {a.days:g} days ago; moved "
          f"{out['notices']} old notice(s) to notify.old.jsonl; removed {out['rules']} rules "
          f"dir(s), {out['runtime']} runtime dir(s), {out['scratch']} scratch dir(s), "
          f"{out['starts']} half-made start(s), {out['uploads']} web chat upload(s), "
          f"{out['branches']} merged branch(es), {out['refs']} accepted ref(s) no longer needed, "
          f"{out['leftovers']} old import(s) and session "
          f"record(s); freed {store.gb(out['slimmed'] + out['old_notices'])} of old logs and "
          "test outputs")
    if left := bench.sweep():  # not in gc(): a discard runs that, and this discards (#511)
        print(f"closed {len(left)} bench replay(s) whose driver died, with their clones: "
              + ", ".join(left[:5]))
        console.say("wb", "gc: bench replays whose driver died closed, with their clones", n=len(left))


def _landed(task: store.Task) -> str | None:
    """The commit an earlier wb accept made before its cleanup failed: the worktree is gone or
    broken and the branch's tip carries accept's own trailer (a step's says "(step N)"). A retry
    then finishes the job; it once died on "nothing to commit" for good (the 2026-11-16 audit)."""
    try:
        gitops.git(task.worktree, "rev-parse", "HEAD")
        return None  # a working worktree: commit from it
    except gitops.GitError:
        pass
    repo = gitops.repo_of(task.spec)
    branch = task.status.get("tip") or task.spec["branch"]  # merged and deleted: its recorded tip
    if f"Workbench-Task: {task.name}" in gitops.git(repo, "log", "-1", "--format=%B", branch,
                                                    check=False).splitlines():
        return gitops.git(repo, "rev-parse", "--short", branch).strip()
    return None


def _repo(task: store.Task) -> Path:
    """gitops.repo_of, or a stop when the repo is nowhere: it moved (#498)."""
    repo = gitops.repo_of(task.spec)
    if not repo.is_dir():
        die(f"{task.spec['repo']} moved or was deleted: wb relocate {task.name} --repo <its new "
            "path>, then try again")
    return repo


@one_at_a_time
def cmd_relocate(a):
    """Tell a task where its repository is now: moved or renamed (`mv proj proj2`), or the
    checkout it started from removed. Repairs its worktree's link (gitops.relocate) and rewrites
    task.json `repo`, `git_common` and a `cwd` that was inside it, and the filled submodules'
    checkouts (submodules.json `src`). Without it the task could only
    be discarded: every git call on its worktree failed, and `git worktree repair` was refused
    by the pinning (#498, the audit of 1.90)."""
    task = need(a.name)
    spec = task.spec
    try:
        repo = gitops.toplevel(Path(a.repo).resolve())
    except gitops.GitError:
        die(f"{a.repo} is not inside a git repository")
    if not gitops.base_commit(repo, spec["base"]):
        die(f"{repo} is not {a.name}'s repository: it has no commit {spec['base'][:12]}, the "
            "task's base")
    if task.worktree.is_dir():
        try:
            gitops.relocate(repo, task.worktree)
        except (gitops.GitError, OSError) as e:
            die(str(e))
    old = Path(spec["repo"])
    old_common = Path(spec["git_common"]) if spec.get("git_common") else None
    new_common = gitops.common_dir(repo)
    cwd = Path(spec.get("cwd") or old)
    if cwd == old or cwd.is_relative_to(old):
        spec["cwd"] = str(repo / cwd.relative_to(old))
    # the filled submodules' checkouts, which submodule_edits checks an edit against: left at the
    # old path, every check failed and was skipped, and an edit there vanished at accept (#682)
    subs = context.rules_dir(task) / gitops.SUBMODULES
    if isinstance(rows := store.read_json(subs, None), list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            if (src := row.get("src")) and Path(src).is_relative_to(old):
                row["src"] = str(repo / Path(src).relative_to(old))
            if gd := row.get("gitdir"):
                if Path(gd).is_relative_to(old):
                    row["gitdir"] = str(repo / Path(gd).relative_to(old))
                elif old_common and new_common and Path(gd).is_relative_to(old_common):
                    row["gitdir"] = str(new_common / Path(gd).relative_to(old_common))
        store.write_json(subs, rows)
    spec.update(repo=str(repo), git_common=str(gitops.common_dir(repo)))
    store.write_json(task.dir / "task.json", spec)
    console.say("wb", "relocated: the task's repository is elsewhere now", task=a.name, repo=console.where(repo),
                was=console.where(old))
    print(f"relocated {a.name}: {repo} (was {old})")


def _held(repo: Path, branch: str) -> str:
    """Why discard kept ``branch``: a worktree has it out, which update-ref would have left
    naming no ref (#930); else it moved under the compare-and-delete."""
    if at := gitops.checked_out_in(repo, branch):
        return f"; branch {branch} kept: it is checked out in {at}"
    return f"; branch {branch} kept: it moved while being deleted"


@one_at_a_time
def cmd_discard(a):
    task = need(a.name)
    if door.is_door(task):  # the orchestrator's door (2026-12-07): no worktree, branch or results row
        return door.discard(task, a)
    spec = task.spec
    if task.status.get("phase") in store.CLOSED:
        if _finish_record(task):
            return
        die(f"{a.name} is already {task.status.get('phase')}")
    if why := _accepting(task):  # its commit exists, perhaps merged: not a discard (#878)
        die(why)
    # the last stop wasn't the step's (stopped_outside): in the row, so the discard the stop
    # notice offers isn't scored as the model's rejected work (#1245, #1260, 2026-11-24). Read
    # before this discard's own stop. A skipped auto-fix's tool or path the agent's environment
    # lacked (status `env_skip`) too: GIVE_TOOL offers this discard to start again with a --setup
    # (#1257). Not in stopped_outside: wb feedback says that one apart.
    st = task.status
    outside = stopped_outside(st) or ("environment" if st.get("env_skip") else None)
    _stop_runner(task)
    _spec_gaps(task, a.spec_gap)
    repo = gitops.repo_of(spec)  # a removed linked worktree: the repository's main one (#498)
    measured = results.step(task, landed=False)
    if warn := gitops.remove_worktree(repo, task.worktree):  # never stops a discard (the audit)
        print(f"wb: {warn}", file=sys.stderr)
        console.say("wb", "discard: the worktree was not removed cleanly", task=a.name, said=console.foreign(warn))
    context.drop_runtime_dir(task)
    context.drop_opencode_scratch(task)  # its OpenCode's snapshots; the sessions stay (#1010)
    branch, said = spec["branch"], ""
    if a.keep_branch:
        pass
    elif not repo.is_dir():  # moved: its branch is still in it, wherever it is now (#498)
        said = (f"; {spec['repo']} moved or was deleted: branch {branch} wasn't deleted (git "
                f"branch -D {branch} where it is now)")
    elif not runner.checked_out(task):
        # a checkout cut short (#529): the branch is this task's only where its runner recorded
        # making it, and only while it still points there; an earlier task's, or one moved
        # since, stays (#416)
        made = task.status.get("branch_made")
        tip = gitops.git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}",
                         check=False).strip()
        if tip and made and tip == made:
            said = f"; branch {branch} deleted" if gitops.delete_branch(repo, a.name, at=made) \
                else _held(repo, branch)
        elif tip:
            said = (f"; branch {branch} kept: this task's checkout "
                    + ("made it, but it has moved since" if made else "didn't make it"))
    elif tip := gitops.git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}",
                           check=False).strip():
        task.set_status(tip=tip)  # before any delete: the commits stay findable (#494)
        # the steps wb next committed (or Claude's own, after a takeover) were approved: force-
        # deleted with the step that stuck, they were reachable from no ref (#494, the audit)
        past = gitops.git(repo, "rev-list", "--count", f"{spec['base']}..{tip}", check=False).strip()
        if past.isdigit() and int(past) and not a.drop_steps:
            # the merge line accept prints (#1174, 2026-11-24): a plain `git merge` here merged
            # into whatever the checkout had out since, feature-y and not main, or a detached HEAD
            said = (f"; branch {branch} kept: its {past} commit(s) past the base are approved "
                    f"steps\n{_merge_line(repo, spec, {}, a)}\nto drop them: git -C "
                    f"{shlex.quote(str(repo))} branch -D {branch} (wb discard --drop-steps "
                    "deletes it at once)")
        elif gitops.delete_branch(repo, a.name, at=tip):
            said = f"; branch {branch} deleted (was {tip[:8]})"
        else:
            said = _held(repo, branch)
    # --drop-steps deleted the approved steps with the branch: no longer kept work (#722)
    extra = {"steps_dropped": True} if getattr(a, "drop_steps", False) else {}  # bench's own call lacks it
    extra |= {"infra": outside} if outside else {}
    # a best-of attempt another one beat: not the model's rejected work (#1473, 2026-11-26)
    extra |= {"not_chosen": True} if runs.not_chosen(task) else {}
    task.set_status(phase="discarded", last=a.reason or "discarded", pid=None,
                    unrecorded={"outcome": "discarded", "step": measured,
                                "extra": {"reason": a.reason, **extra}})
    row = results.record(task, "discarded", measured, reason=a.reason, **extra)
    task.set_status(unrecorded=None)
    # what became of its branch, which the record cannot say; never --reason's words
    console.say("wb", "discarded", task=a.name, by=_log_by(),
                branch="deleted" if said.startswith(f"; branch {branch} deleted") else "kept" if said or a.keep_branch
                else "none", infra=outside, steps_dropped=extra.get("steps_dropped"),
                not_chosen=extra.get("not_chosen"))
    _ack_all(task)
    _closed(task)
    print(f"discarded {a.name}{said}" + (f" · {p}" if (p := savings.paid(row)) else ""))
    _say(lessons.nudge(task, "discarded"))
    _say(_learn_note(row))


def cmd_models(a):
    """What OpenCode offers, whether each can run, and who the router would pick per size."""
    if getattr(a, "json", False):
        print(json.dumps(_models_json()))
        return
    if a.api is not None:
        return _api_list(a.api)
    found = models.discover()
    if not found:
        if a.set_default or not (api := _api_section(False))[1]:
            die(f"no local models: {models.why_none()}")
        print(f"no local models: {models.why_none()}\n\n" + "\n".join(api[0]))
        return
    # one pass's answers for every status and ranking below: a server asleep is asked once,
    # not per model and again per size (31 s for a wb remote box of 4 models, #705)
    down, catalog = set(), {}
    for m in found.values():
        st = models.status(m, down, catalog)
        print(f"{m.id:34} {('on GPU' if st['resident'] else 'ready' if st['available'] else 'no'):6}"
              f"  {m.label}" + ("" if st["available"] else f"  ({st['why']})"))
        print(f"{'':36}slice: {router.slice(m).line()}")
        if router.weights_changed(m):  # #726
            print(f"{'':36}weights changed since its record: starting fresh")
        if sp := router.speed_line(m.id):
            print(f"{'':36}speed: {sp} on this machine")
        if b := bench.model_line(m.id):
            print(f"{'':36}bench: {b} (wb bench report)")
        if st["available"] and not models.weights(m):  # the router can't rank it by size (#704)
            guess = models.guessed_weights(m)
            print(f"{'':36}size: " + (f"~{guess / 1e9:.0f} GB guessed from its name" if guess else "unknown")
                  + " (the server says none; models.json weights_gb sets it)")
    for size in router.SIZES:
        print(f"\n{size}:")
        ranked = router.rank(size, down=down, catalog=catalog)
        few = {sc.model.id for sc in router.unproven(ranked)}
        for i, sc in enumerate(ranked):
            mark = "→" if i == 0 and sc.state["available"] else " "
            print(f" {mark} {sc.model.id:34} {sc.line()}" + (
                f" · out of the band on {sc.tries} task(s): one task in {router.EXPLORE_ONE_IN} "
                "explores it" if sc.model.id in few else "")
                + (f" · waits on the driver's {', '.join(sc.waits_on)}" if sc.waits_on else ""))
        for m in found.values():
            if not router.allowed(m, size):
                print(f"   {m.id:34} not for {size} tasks (wb model sizes)")
    print("\n" + "\n".join(_api_section(True)[0]))
    if a.set_default:
        # OpenCode's default outlives the driver's session: never moved off by it (#1476)
        top, why = router.choose("significant", down=down, catalog=catalog, drivers=False)
        if top is None:
            die(why)
        try:
            old = models.set_default(top.model.id)
        except RuntimeError as e:
            die(str(e))
        print(f"\nOpenCode's default model: {old} → {top.model.id} ({why})")


def _models_json() -> dict:
    """`wb models --json`, the pane's GPU and API lists (#1023), from the config, models.json,
    optimize.json and the cached catalog only: no server is asked (a sleeping LAN box held the
    pane's draw, #705, #819), no catalog rebuilt. `gpu`: [{id, label, window, sizes, cards}],
    cards the numbers of the cards its Ollama sees (models.card_numbers; None when unknown);
    `api`: the models a task runs with (_runs_held: a key stored by /connect, on a package the
    keyhole speaks, #1066, or Ollama cloud), [{id, name, provider, provider_name, window, price
    {input, output} per million, prices (catalog or yours: wb model price, #1135), free}]; `used`: the API
    models tasks ran on, newest first; `optimize`: {done_at, models, running}; `media`: the image
    and audio engines and their defaults (_media_json, #1047)."""
    seen: dict = {}
    gpu = [{"id": m.id, "label": m.label, "window": (m.config.get("limit") or {}).get("context"),
            "sizes": list(m.extra.get("sizes") or []),
            "cards": models.card_numbers(m.root, seen) if m.engine == "ollama" and not m.remote else None}
           for m in models.discover().values()]
    api, held = [], {}
    for m in models._models_of(models._read_hosted()).values():
        if not _runs_held(m, held) or models.keyhole_refusal(m):  # a package the keyhole can't carry (#1066)
            continue
        cost = next((c for c in m.config.get("cost") or [] if isinstance(c, dict)), None) \
            if isinstance(m.config.get("cost"), list) else m.config.get("cost")
        api.append({"id": m.id, "name": m.config.get("title") or m.name, "provider": m.provider,
                    "provider_name": models.provider_name(m),
                    "window": (m.config.get("limit") or {}).get("context"),
                    "price": {k: cost.get(k) for k in ("input", "output")} if isinstance(cost, dict) else None,
                    "prices": meter.model_basis(m), "free": m.free})
    used: list = []
    for t in sorted(store.all_tasks(archived=True), key=lambda t: -(t.spec.get("created_at") or 0)):
        if t.spec.get("via") == "api" and (mid := t.spec.get("model")) and mid not in used:
            used.append(mid)
    st = optimize.state()
    return {"gpu": gpu, "api": api, "used": used, "free_line": privacy.FREE_LINE,
            "optimize": {"done_at": st.get("done"), "models": len(st.get("models") or {}),
                         "running": bool(optimize.running(st))}, "media": _media_json()}


API_LIST_MAX = 30  # wb models --api: ids at most (OpenRouter alone lists 300+, #1026)
FREE_NOTE = privacy.FREE_LINE.removeprefix("free: ")  # #1021's words
CANT_HOLD = "can't run, needs a key wb can hold outside the lane"


def _set_on(ts) -> str:
    """A role's `· set by you MM-DD`, or "" when its ts isn't a time: a hand-edited 1e20 or NaN
    (json reads it) crashed wb models for every user (#1026's review)."""
    if not isinstance(ts, (int, float)) or isinstance(ts, bool):
        return ""
    try:
        return f" · set by you {time.strftime('%m-%d', time.localtime(ts))}"
    except (OverflowError, ValueError, OSError):
        return ""


def _key_held(key: str, pid: str = "") -> str:
    """A provider's key source as wb models says it (Model.key, #1013). Not ``_held``:
    that name is discard's, and a second def of it replaced the first (#1090, 2026-11-23). A key
    in the environment says its variable, and why it can't run when it can't (#1189)."""
    if key == "stored":
        return "stored"
    if key == "copilot":  # held as a key (#1191)
        return "Copilot sign-in"
    if key == "ollama":
        return "Ollama's login"
    if key.startswith("env:"):
        why = models.env_why(pid, key[4:])
        return f"key from ${key[4:]}" + (f": can't run: {why}" if why else "")
    what = "OAuth login" if key == "oauth" else "cloud signing" if key == "signing" else "in a config file"
    return f"{what}: {CANT_HOLD}"


def _api_section(gpu: bool) -> tuple[list[str], bool]:
    """wb models' API section (#1026): each role, each provider's key, one count per provider of
    OpenCode's catalog, never its ids (hundreds of lines in Claude's tokens). No completion and no
    probe of a provider: hosted.json, status's key source and api-health.json only, and the
    catalog read again (hosted_doc) only with no GPU model or a role on API. (the lines, whether
    the user uses API at all: a role on API or a stored key; the GPU-only user gets two lines)."""
    try:
        doc_r = routes.read()
    except routes.RoutesError:
        doc_r = None
    on_api = [r for r in routes.roles_of(doc_r) if routes.effective_via(doc_r, r) == "api"] if doc_r else []
    # the catalog is read again (two OpenCode starts, a hung one CATALOG_TIMEOUT) only for a user
    # of API: a GPU-only user's wb models reads hosted.json as it is, and waits as before (#1026's
    # review: 4 s on a slow read, every HOSTED_TTL)
    doc = models.hosted_doc() if on_api or not gpu else models._read_hosted()
    cat = models._models_of(doc)
    provs = doc.get("providers") if isinstance(doc.get("providers"), dict) else {}
    keys = {pid: str(p.get("key") or "") for pid, p in sorted(provs.items())
            if isinstance(p, dict) and str(p.get("key") or "") not in ("", "none")}
    used = bool(on_api) or any(models.key_runs(pid, k) for pid, k in keys.items())
    counts: dict = {}
    for m in cat.values():
        n, free = counts.get(m.provider, (0, 0))
        counts[m.provider] = (n + 1, free + m.free)
    listed = ", ".join(f"{pid} {n}" + ("" if not free else f" (free: {FREE_NOTE})" if free == n
                                       else f" ({free} free: {FREE_NOTE})")
                       for pid, (n, free) in sorted(counts.items()))
    catalog = f"catalog: {listed}" if listed else \
        "catalog: not read yet (wb models --api <text> reads it)" if not doc else "catalog: none" + (
            f" (OpenCode's catalog can't be read: {err})" if (err := str(doc.get("error") or "")) else "")
    if not used and not keys and doc_r and not any(x.get("api") for x in doc_r["roles"].values()):
        return (["API (OpenCode /connect): none set up, every role on the GPU",
                 f"  {catalog}" + (" (wb models --api <text> lists ids)" if listed else "")], False)
    lines = ["API (OpenCode /connect):"]
    if not doc_r:
        lines.append("  roles: routes.json can't be read: wb route sets them again")
    else:
        for role in routes.roles_of(doc_r):
            r = doc_r["roles"][role]
            when = _set_on(r.get("ts"))
            if routes.effective_via(doc_r, role) == "api":
                mid = str(r.get("api") or "")
                m = cat.get(mid)
                st = models.status(m) if m else None
                state = ("no API model set" if not mid else models.unlisted_why(mid) if not st
                         else "ready" if st["available"] else st["why"])
                lines.append(f"  {role:12} {mid or 'api'}  {state} · thinking {r.get('thinking') or 'off'}{when}")
                if m:  # what plan mode sizes a step to, before any wb start prints it (#1131, 2026-11-23)
                    lines.append(f"  {'':12} slice: {router.slice(m).line()}")
            else:
                pick = r.get("gpu") or "auto"
                lines.append(f"  {role:12} gpu " + (
                    ("(the router's pick above)" if gpu else "(no local model: none can run)")
                    if pick == "auto" else pick) + (f" · API kept: {r['api']}" if r.get("api") else "") + when)
    lines.append("  keys: " + (", ".join(f"{pid} ({_key_held(k, pid)})" for pid, k in keys.items())
                               or "none: /connect in OpenCode stores one"))
    lines.append(f"  {catalog}")
    if listed:
        lines.append("  wb models --api <text> lists ids")
    return lines, used


def _window(n) -> str:
    return "?" if not isinstance(n, int) or n <= 0 else f"{n / 1e6:.3g}M" if n >= 1e6 else f"{n // 1000}K"


def _api_list(text: str) -> None:
    """wb models --api TEXT: the catalog's ids containing TEXT (any case), sorted, at most
    API_LIST_MAX, each with its window, its price per 1M tokens, the free-model note and `no tool
    calls` for a model the catalog says has none (#1193). It lists only: a role is set by wb
    route, with the user's yes (#1026)."""
    def match(found: dict) -> list:
        return sorted((m for mid, m in found.items() if text.lower() in mid.lower()), key=lambda m: m.id)
    hits = match(models.hosted())
    if not hits and models.miss_rereads():  # a just-connected provider: /connect changes no stamp (#1076)
        hits = match(models.hosted(fresh=True))
    if not hits:
        err = models.hosted_error()
        # OpenCode lists a provider's models only once it holds a key: "contains 'claude'" with
        # no Anthropic key read as no such model (#1529, 2026-11-26)
        print(f"no API model in OpenCode's catalog contains {text!r}"
              + (f" (the catalog can't be read: {err})" if err else
                 ": wb models counts them per provider; OpenCode lists a provider's models only once "
                 "it holds a key (`opencode auth login <provider>` in a terminal adds one)"))
        return
    for m in hits[:API_LIST_MAX]:
        cost = m.config.get("cost")
        rate = next((c for c in cost if isinstance(c, dict) and not c.get("tier")), None) \
            if isinstance(cost, list) else None
        price = f" · ${rate.get('input') or 0:g}/${rate.get('output') or 0:g} per 1M in/out" \
            if rate and not m.free else ""
        if meter.is_plan(m) and meter.is_free(m):  # a coding plan's 0s are no price (#1396)
            price = " · plan usage"
        # the catalog's own window, the model's fact (an API task runs capped: models.api_window)
        own = (m.extra.get("catalog_limit") or m.config.get("limit") or {}).get("context")
        # a model without tool calls can't be a coder: the first run's free pick reads this (#1193)
        print(f"{m.id}  {_window(own)}{price}"
              + (f" · free: {FREE_NOTE}" if m.free else "")
              + (" · no tool calls" if m.config.get("tool_call") is False else ""))
    if len(hits) > API_LIST_MAX:
        print(f"and {len(hits) - API_LIST_MAX} more: a longer text narrows it")


def cmd_stats(a):
    """Results by model and size; `wb stats set KEY VALUE` changes what the Stats tab records
    and shows (stats.py)."""
    if a.action == "set":
        if not (a.key and a.value):
            die("wb stats set live on|off, or wb stats set every 1|2|5")
        try:
            stats.set_setting(a.key, a.value)
        except ValueError as e:
            die(str(e))
        print(stats.line())
        return
    if a.json:  # the Stats tab's history (#405)
        print(json.dumps(stats.feed()))
        return
    f = stats.feed(only=(*stats.SUMMARY, "model_lines"))  # the headline: none of the rest (#565)
    head, shown = stats.summary(f), f.get("model_lines") or {}
    # the models OpenCode has now, as the Stats tab shows them; --all every one that ran (#638).
    # None of them now (every one renamed, idle 90 days, a config it can't read): every one, or
    # the table said "no finished tasks yet" under a headline of N tasks (#1400, 2026-11-25)
    only = None if a.all or not shown.get("lines") else {v for x in shown["lines"] for v in x["variants"]}
    # the newest stats.STATS_MODEL_LINES of them, the rest counted on one line (2026-11-21)
    more, old = (shown.get("more"), shown.get("older")) if only is not None else (None, None)
    rest = (more or {}).get("models", 0) + (old or {}).get("models", 0)
    print("\n".join(head + [""] if head else []) + results.table(only)
          + (f"\n(+{rest} more model{'' if rest == 1 else 's'}: wb stats --all)" if rest else ""))


def cmd_spend(a):
    """What the delegated tasks spent over a period, as facts (savings.py, #1618): Claude's tokens,
    the GPU's energy and its cost, the API tasks' dollars. `--price` sets the electricity price the
    energy is costed at."""
    if a.price is not None:  # "off" clears it: nothing else could, once set (#609)
        try:
            kwh = None if a.price.strip().lower() == "off" else float(a.price)
        except ValueError:
            kwh = 0.0
        if kwh is not None and not (kwh > 0 and math.isfinite(kwh)):
            die("--price is the electricity price per kWh: a positive number, or off to clear it")
        savings.set_price(kwh)
    period = "month" if a.month else "all" if a.all else "week"
    span = savings.PERIODS[period]
    since = store.now() - span if span else 0
    if a.share:  # to paste into a discussion: sizes, never names (#119)
        found = models.discover()
        rows = store.results()
        print(savings.share(rows, period, since, hardware.gpus(windows=False),
                            {m: models.weights(found[m]) for m in {r.get("model") for r in rows}
                             if m in found}, hardware.system()))
        return
    if a.api:  # the API tasks' money by provider and day (#1022)
        return _api_spend(a, period, since)
    t = savings.totals(store.results(), since=since)
    if a.json:
        print(json.dumps({"period": period, **t, "price": savings.price(),
                          "api": savings.api_totals(store.results(trials=True), since)}))
    else:
        api_t = savings.api_totals(store.results(trials=True), since)
        _say(savings.summary(t, period, api_t["tasks"]))
        _say(savings.api_summary(api_t))
        _say(savings.unmeasured_note(t["opencode"], api_t["opencode"]))  # OpenCode's tokens (2026-12-02)


def _api_spend(a, period: str, since: float) -> None:
    """`wb spend --api`: the period's closed API tasks by provider, trials in, the day ledger's
    spend and by day (savings.spent, #1094), and the bench's replays (bench.paid_since)."""
    t = savings.api_totals(store.results(trials=True), since)
    replays, paid = bench.paid_since(since), savings.spent(since)
    if a.json:
        print(json.dumps({"period": period, **t, "bench": replays, "spent": paid}))
    else:
        print(savings.api_report(t, period, replays, paid))


def cmd_backlog(a):
    """A batch of tasks started with `--backlog`: each one's phase, rounds, minutes and branch,
    and what the batch spent (the morning summary). Without a name, the batches."""
    tasks = [t for t in store.all_tasks(archived=True) if t.spec.get("backlog")]  # #270
    if not a.name:
        names = {}
        for t in tasks:
            names.setdefault(t.spec["backlog"], []).append(t)
        if a.json:  # it printed the text (#602)
            print(json.dumps([{"backlog": name, "tasks": len(ts),
                               "open": sum(1 for t in ts if t.status.get("phase") not in store.CLOSED)}
                              for name, ts in names.items()]))
            return
        if not names:
            print("no backlogs (wb start --backlog NAME starts one)")
        for name, ts in names.items():
            left = sum(1 for t in ts if t.status.get("phase") not in store.CLOSED)
            print(f"{name}: {len(ts)} task(s), {left} open")
        return
    tasks = [t for t in tasks if t.spec["backlog"] == a.name]
    if not tasks:
        die(f"no backlog {a.name!r} (wb backlog lists them)")
    rows = {r.get("task"): r for r in store.results(trials=True)}
    out = []
    for t in tasks:
        if t.status.get("phase") in LIVE:
            reap(t)
        st, row = t.status, rows.get(t.name) or {}
        since = t.spec.get("created_at") or store.now()
        out.append({"task": t.name, "phase": st.get("phase", "?"), "rounds": st.get("round", 1),
                    "minutes": row.get("minutes") or round((store.now() - since) / 60, 1),
                    "branch": t.spec.get("branch") if st.get("phase") == "accepted" else None})
    batch = savings.totals([r for t in tasks if (r := rows.get(t.name)) and not r.get("trial")])
    # the batch's API money, trials in as wb spend counts it: never summed (#1121, 2026-11-23)
    api_t = savings.api_totals([r for t in tasks if (r := rows.get(t.name))])
    if a.json:
        print(json.dumps({"backlog": a.name, "tasks": out, "totals": {**batch, "api": api_t}}))
        return
    phases = {}
    for o in out:
        phases[o["phase"]] = phases.get(o["phase"], 0) + 1
    print(f"backlog {a.name}: {len(out)} task(s) · "
          + " · ".join(f"{n} {p}" for p, n in phases.items()))
    for o in out:
        print(f"{o['task']:22} {o['phase']:9} {o['rounds']:>3} {o['minutes']:>5.0f}m  {o['branch'] or ''}".rstrip())
    _say(savings.summary(batch, "the batch", api_t["tasks"]))
    _say(savings.api_summary(api_t))
    _say(savings.unmeasured_note(batch["opencode"], api_t["opencode"]))


def cmd_tune(a):
    print(tuning.table())


def cmd_trial(a):
    """Closed tasks that were checks of workbench itself, not work: their results stop counting.
    An open task is refused: it has no results row yet, so it was marked as nothing while its
    lessons were dropped, and its accept later counted (the 2026-11-16 audit)."""
    live = [n for n in a.names if store.Task(n).exists
            and store.Task(n).status.get("phase") not in store.CLOSED]
    if live:
        die(f"{', '.join(live)} still open: wb trial marks closed tasks (wb start --trial marks "
            "one up front)")
    hit = store.mark_trials(set(a.names))
    open_ = [i for i, x in lessons._all()[0].items() if x["task"] in a.names]
    shut = lessons.close(open_, "dropped", "a trial run: a check of workbench, not work")
    print(f"trial runs now, left out of the record: {', '.join(hit)}" if hit
          else "no unmarked results for those tasks")
    if shut:
        print(f"lessons dropped with them: {len(shut)}")


def cmd_bench(a):
    """Replays of accepted tasks, graded by their hidden checks (bench.py)."""
    if a.bench_cmd == "add":
        with _ends_cleanly():  # a kill at Claude's Bash limit: the clones and the tests go (#589)
            print("\n".join(bench.add(a.task, a.step, a.hidden, a.check, a.name)))
    elif a.bench_cmd == "list":
        print("\n".join(bench.list_lines()))
    elif a.bench_cmd == "rm":
        print(f"removed case(s) {', '.join(bench.remove(a.case))}; their results stay in the report")
    elif a.bench_cmd == "run":
        if a.repeat < 1:
            die("--repeat is at least 1")
        _solo_gate()  # its replays are subagents' (Orchestrator only, 2026-12-07): never a row refused per pair
        _, lines = bench.start(a.model or [], a.case or [], _skill_names(a.skill), a.label or "",
                               a.repeat)
        print("\n".join(lines))
    elif a.bench_cmd == "self":  # spends Claude's tokens: run when the user asked, its spend said (#118)
        # --yes is kept and ignored: it was demanded on every call, a cost confirmation Claude
        # Code itself never asks (#1720, the nagcheck, 2026-12-03)
        try:
            with _ends_cleanly():  # claude -p and the checkout go with it, and a row says so (#589)
                row = bench.self_run(a.case, a.turns)
        except RuntimeError as e:
            die(str(e))
        store.append_jsonl(bench.runs_file(), row)
        print("\n".join(bench.self_lines([row])[1:]) if row.get("outcome") != "error" else
              f"{a.case}: didn't run: {row['why']}")
    elif a.bench_cmd == "stop":
        pid = bench.stop_driver()
        print(f"stopped the bench run (pid {pid})" if pid else "no bench run is running")
    else:
        print(bench.report(a.run, a.label))


def cmd_optimize(a):
    """On request only: measure each Ollama model's window fit here (optimize.py)."""
    try:
        if a.action == "estimate":
            ms = optimize.candidates()
            if not ms:
                die("no Ollama model here to measure (wb models)")
            mins = optimize.estimate(ms) / 60
            print(f"wb optimize would load {len(ms)} model(s) at a few windows each: about "
                  f"{max(1, round(mins))} min, holding the GPU alone (a task that wants it stops it). "
                  "Nothing wakes your session.")
            cases = bench.cases()
            if a.bench and cases:
                hours = sum(((c.get("original") or {}).get("minutes") or 30)
                            for c in cases.values()) * len(ms) / 60
                print(f"--bench then replays the bench's {len(cases)} case(s) on each model: about "
                      f"{hours:.1f} h more, best overnight")
        elif a.action == "start":
            if lines := optimize.start(a.bench, a.if_due):
                print("\n".join(lines))
        elif a.action == "stop":
            pid = optimize.stop()
            print(f"stopped wb optimize (pid {pid}); what it measured is kept" if pid
                  else "wb optimize is not running")
        elif a.action == "apply":
            if not a.ids:
                die("name the model(s): wb optimize apply <id>…")
            for i in a.ids:
                print(optimize.apply(models.resolve(i)))
        else:
            print("\n".join(optimize.report()))
    except (KeyError, RuntimeError, OSError) as e:
        die(e.args[0] if e.args else str(e))


SCOUT_EVERY_DAYS = 7
# the media engines' step of the weekly check, printed by wb scout when it lists one (#398, #1322)
LICENCE_CHECK = ("  for each engine: check its model's licence today against its licence text, not its tag "
                 "(one audio model went non-commercial mid-2026), keep its notes true, and recommend "
                 "keep / add / retire as for the coding models")


def scout_state() -> dict:
    return store.read_json(store.home() / "scout.json", {}) or {}


# wb scout --if-due's line, which the OpenCode plugin toasts (#1334); the mod says its own
# SCOUT_DUE, naming /workbench-models
SCOUT_OFFER = "the weekly model check is due: ask your driver to run it (wb scout lists what to check)"


def scout_offer_due(st: dict, now: float) -> bool:
    """Whether the weekly model check is due an offer (wb scout --if-due, #1334): its last check
    (`done_at`) SCOUT_EVERY_DAYS old, and no offer since it fell due (`offered_at`, which either
    host writes: the mod's scoutIfDue keeps the same rule in register.tsx, so a toast by one
    spends the period's offer for both)."""
    every = SCOUT_EVERY_DAYS * 86400
    done = float(st.get("done_at") or 0)
    return now - done >= every and float(st.get("offered_at") or 0) < done + every


def cmd_scout(a):
    """The weekly model check's facts: this machine, what is installed, how each model does.
    Claude reads it, looks up what is newest and best for this hardware, and recommends."""
    path = store.home() / "scout.json"
    st = scout_state()
    if a.notes is not None and not a.done:  # saved nothing, and printed the report (#602)
        die("--notes goes with --done: wb scout --done --notes \"…\"")
    if a.done:
        store.write_json(path, {**st, "done_at": store.now(), "notes": a.notes or ""})
        print(f"model check recorded; the next one is due in {SCOUT_EVERY_DAYS} days")
        return
    watch = store.home() / "watch.json"
    items = store.read_json(watch, []) or []
    if a.watch:
        store.write_json(watch, items + [{"ts": store.now(), "text": a.watch}])
        print("added to the watch list")
        return
    if a.unwatch is not None:  # 0 printed the weekly report as if it had done something (#602)
        if not 1 <= a.unwatch <= len(items):
            die(f"the watch list has {len(items)} item(s)")
        store.write_json(watch, items[:a.unwatch - 1] + items[a.unwatch:])
        print("removed from the watch list")
        return
    if a.due:
        due = store.now() - st.get("done_at", 0) > SCOUT_EVERY_DAYS * 86400
        print("due" if due else "not due")
        sys.exit(0 if due else 1)
    if a.if_due:  # the OpenCode plugin's idle check (#1334): the offer, once a due period
        with store.locked(store.home() / "locks" / "scout.lock"):
            st = scout_state()
            if not scout_offer_due(st, store.now()):
                print("not due")
                sys.exit(1)
            store.write_json(path, {**st, "offered_at": store.now()})
        print(SCOUT_OFFER)
        return
    when = st.get("done_at")
    print("last model check: " + (f"{time.strftime('%Y-%m-%d', time.localtime(when))}, "
                                  f"{(store.now() - when) / 86400:.0f} days ago"
                                  + (f": {st['notes']}" if st.get("notes") else "") if when else "never"))
    if items:
        print("\nwatch list: what would reopen a past decision; check each against what is new")
        for i, r in enumerate(items, 1):
            print(f"  {i}. ({time.strftime('%Y-%m-%d', time.localtime(r['ts']))}) {r['text']}")
    have = skills.available()
    use = skills.usage(skills.revs(list(have)))
    flagged = [(n, skills.advice(use.get(n), store.now())) for n in have]
    flagged = [(n, w) for n, w in flagged if w and w != "never offered yet"]
    print(f"\nskill library: {len(have)} skill(s)" + (", all pulling their weight" if have and not flagged else ""))
    for n, w in flagged:
        print(f"  {n}: {w}")
    if flagged:  # the step said here, only when it applies (#1322: it was the weekly prompt's)
        print("  rewrite or retire (wb skill retire <name>) what is flagged")
    pending = lessons.survey()
    if pending:
        print(f"lessons waiting: {len(pending)}, {sum(bool(x['again']) for x in pending)} seen in "
              "more than one task (wb lessons)")
    print("\nhardware")
    print("\n".join(hardware.report()))
    print("  " + gpu_line())
    if said := ollama_line():
        print("  " + said)
    print("\nimage engines (wb image)")
    # the user's own engines only: a service's hundreds of models are one line below (2026-12-04)
    print("\n".join(image_lines(services=False)) or f"  none: describe one in {images.config_path()}")
    if said := image_server_lines():
        print("\n".join(said))  # #753: one already running, before any install
    print("\naudio engines (wb audio)")
    print("\n".join(audio.lines(services=False)) or f"  none: describe one in {audio.config_path()}")
    print("\nvideo engines (wb video)")  # #1652: one more generator kind
    print("\n".join(videos.lines(services=False)) or f"  none: describe one in {videos.config_path()}")
    if said := services_scout_line():
        print(said)
    if images.engines() or audio.engines() or videos.engines():  # #398's licence check, said only with an engine to check (#1322)
        print(LICENCE_CHECK)
    if said := audio.coverage():
        print(said)
    provs = models.providers()
    registered = models.discover()
    print("\nmodel servers here (work with what the user runs)")
    print("\n".join(server_lines(provs)))
    print("\nmodels OpenCode can use (opencode.json)")
    real = defaultdict(list)
    for r in store.results():
        if tuning.judged(r):  # a discard Claude put down to its own spec says nothing of the model
            real[r.get("model")].append(r)
    for pid, prov in provs.items():
        # an Ollama that doesn't answer is asked once, not for every model (the 2026-11-16 audit)
        up = prov["engine"] == "ollama" and (models._fake() or models.ollama_answers(prov["root"]))
        if prov["engine"] == "ollama" and not up:
            print(f"  {pid}: Ollama isn't answering at {prov['root']}, so what it has and serves is unknown")
        installed = {x["name"]: x for x in models.ollama_installed(prov["root"])} if up else {}
        other = prov["engine"] != "ollama" and not models._fake() and \
            models._ask(f"{models.openai_base(prov['url'])}/models", prov["key"], timeout=1) is not None
        for name, e in prov["models"].items():
            if models._cloud_name(name):  # off this machine (#1013), whatever the engine (#1074)
                print(f"  {pid}/{name}: " + ("an Ollama cloud model, an API model now (run only through a role)"
                                             if models._ollama_ish(pid, prov["url"], prov["engine"]) else
                                             "named like an Ollama cloud model, so wb runs it on neither side"))
                continue
            m = registered.get(f"{pid}/{name}")
            asked = served_name(name, e)  # the server's name for it: an alias's id (#588)
            disk = installed.get(asked) or installed.get(f"{asked}:latest") or {}
            said = models.server_facts(prov["root"], asked, prov["key"]) if other else {}
            if said.get("weights"):
                disk = {"size": said["weights"]}
            served = models.ollama_served_context(prov["root"], asked) if up else said.get("context")
            ctx = ((m.config.get("limit") or {}).get("context") or 0) if m else 0
            facts = " · ".join(x for x in (
                f"{hardware.size(disk.get('size'))} on disk" if disk.get("size") else "",
                disk.get("params") or "", disk.get("quant") or "",
                f"{ctx // 1024}K context" if ctx else "no limit.context" if m else "",
                f"{'Ollama' if up else 'the server'} serves {served // 1024}K" if served else "") if x)
            rs = real.get(f"{pid}/{name}", [])
            used = (f"{len(rs)} real task(s), {sum(r['outcome'] == 'accepted' for r in rs)} accepted, "
                    f"last {time.strftime('%Y-%m-%d', time.localtime(max(r['ts'] for r in rs)))}"
                    if rs else "no real tasks yet")
            replayed = bench.model_line(f"{pid}/{name}")
            print(f"  {pid}/{name}: {facts or prov['engine']} · {used}"
                  + (f" · bench: {replayed}" if replayed else "")
                  + (f"\n    slice: {router.slice(m).line()}" if m else ""))
        names = {served_name(n, e).removesuffix(":latest") for n, e in prov["models"].items()}
        extra = [x for x in installed if x.removesuffix(":latest") not in names]
        local = [x for x in extra if not installed[x]["cloud"]]
        if local:
            print(f"  installed in {pid} but not registered: " + ", ".join(
                f"{x} ({hardware.size(installed[x]['size'])})" for x in local))
        if cloud := [x for x in extra if installed[x]["cloud"]]:  # stubs: ollama.com runs them
            print(f"  Ollama cloud models in {pid} (off this machine: API models, not GPU candidates): "
                  + ", ".join(cloud))
    if not provs:
        print("  none: " + models.why_none())
        if models.ollama_answers(root := models.ollama_root_here()):
            print(f"  Ollama answers at {root} but OpenCode has no provider for it (wb model add "
                  "ollama/<model> adds one); it has: " + (", ".join(
                      x["name"] for x in models.ollama_installed(root)) or "nothing pulled"))
    cfg = models.read_config()
    print(f"  OpenCode's default: {cfg.get('model') or '(none)'}")
    for line in scout_api_lines():  # the roles and API models, when any (#1024)
        print(line)
    for line in scout_learn_lines():  # each role's model from its own record (#1733)
        print(line)
    for line in studio.scout_lines():  # pictures, sound and video tools, when a look or the page is there
        print(line)
    print("\nreal results (wb stats)")
    print(results.table())
    print("\nnext: compare with what is newest and best for this hardware, recommend to the user, "
          "and when done: wb scout --done --notes \"…\"")


def scout_learn_lines() -> list[str]:
    """wb scout's `Roles learned` (#1733): roster.learn's lines, so the weekly check runs each learned
    change it prints with a command (and recommends the rest); none when there is nothing to learn."""
    try:
        props = roster.learn(routes.read(), store.results(generators=True), can_run=_can_run_target)
    except routes.RoutesError:
        return []
    if not props:
        return []
    return ["", "Roles learned (wb route learn): run each command, say each in one line with its undo; "
                "recommend the rest"] + [f"  {p['line']}" for p in props]


SCOUT_API_DAYS = 30    # wb scout: an API model's record, over this many days (#1024)
SCOUT_SPEND_DAYS = 7   # and the API spend


def _by_word(by) -> str:
    """Who a role's `by`/`gpu_by` says set it: Claude, OpenCode (#1309; it read "the driver", as
    if only OpenCode were one, 2026-12-03), Antigravity (#1974), an agent (#1310), another driver
    (`other`, 2026-12-02: it read "you"), else you."""
    return {"claude": "Claude", "opencode": "OpenCode", "agy": "Antigravity", "agent": "an agent",
            "other": "another driver"}.get(by, "you")


def _role_where(doc: dict, r: str) -> str:
    """A role as wb scout says it: `GPU (router)`, `GPU <id> (pinned)` or `API <id>, set by you
    11-20, thinking off` (what the model does with it: routes.thinking_said, #1263)."""
    row = doc["roles"][r]
    if routes.effective_via(doc, r) != "api":
        return "GPU (router)" if row["gpu"] == routes.AUTO else f"GPU {row['gpu']} (pinned)"
    if not row.get("api"):
        return "API: no model (can't start)"
    out = f"API {row['api']}"
    if isinstance(row.get("ts"), (int, float)):
        out += (f", set by {_by_word(row.get('by'))} "
                f"{time.strftime('%m-%d', time.localtime(row['ts']))}")
    return out + f", {routes.thinking_said(row)}"


def _api_record(mid: str, since: float) -> str:
    """An API model's real tasks since ``since``: tasks, accepted, paid a task (results.task_cost,
    #1019), rounds a provider rate-limited."""
    rows = [r for r in store.results() if r.get("model") == mid and (r.get("ts") or 0) >= since]
    if not rows:
        return "no real tasks yet"
    out = [f"{len(rows)} task(s)", f"{100 * sum(r.get('outcome') == 'accepted' for r in rows) // len(rows)}% accepted"]
    if paid := [c for r in rows if (c := results.task_cost(r)) is not None]:
        out.append(f"~{meter.usd(sum(paid) / len(paid))}/task")  # as wb stats' `paid` (#1106)
    limited = set()
    for r in rows:
        evs, _ = store.read_jsonl(store.home() / "tasks" / str(r.get("task")) / "events.jsonl")
        limited |= {(r.get("task"), e.get("round")) for e in evs
                    if isinstance(e, dict) and e.get("kind") == "rate_limited"}
    if limited:
        out.append(f"{len(limited)} rate-limited round(s)")
    return " · ".join(out)


def scout_api_lines() -> list[str]:
    """wb scout's API section (#1024), when OpenCode lists an API provider or a role has an API
    model: the roles, each API model in a role and its record (SCOUT_API_DAYS), the API spend
    (SCOUT_SPEND_DAYS) beside the day cap, and one count per connected provider, never each id (a
    provider lists hundreds). The catalog is hosted.json's: no network beyond it."""
    try:
        doc = routes.read()
    except routes.RoutesError as e:
        return ["", routes.unreadable(e)]
    hosted = models.hosted()
    mids = list(dict.fromkeys(doc["roles"][r]["api"] for r in routes.roles_of(doc) if doc["roles"][r].get("api")))
    if not hosted and not mids:
        return []
    out = ["", "roles" + (f" ({line})" if (line := _agents_line(doc)) else "")]
    doc = routes.with_thinks(doc)  # hosted.json's, as the rest (#1263)
    out += [f"  {r:<12} {_role_where(doc, r)}" for r in routes.roles_of(doc)]
    now = store.now()
    if mids:
        out.append(f"api models in roles (the last {SCOUT_API_DAYS} days)")
        out += [f"  {mid}  {_api_record(mid, now - SCOUT_API_DAYS * 86400)}" for mid in mids]
    cap = (f"{routes.money(doc['day_usd'])}/day at most" if doc["day_usd"] is not None else
           "no day cap (off)" if doc.get("no_cap") else "no day cap")
    # the day ledger's dollars, as wb spend --api's `spent` and the cap beside them count them:
    # the closed tasks' said $3.00 for a week the ledger said $5.00 (#1094, 2026-11-23); the
    # tasks with no known cost are the closed rows' (#1022)
    since = now - SCOUT_SPEND_DAYS * 86400
    paid, t = savings.spent(since), savings.api_totals(store.results(trials=True), since)
    # meter.usd, as wb spend --api and the pane say the same dollars: :.2f said $0.00 for a
    # task paid a fraction of a cent (wave 2's merge)
    by = ", ".join(f"{p} {meter.usd(v)}" for p, v in sorted(paid["by_provider"].items(), key=lambda x: -x[1])
                   if v)
    out.append(f"api spend, the last {SCOUT_SPEND_DAYS} days: {meter.money(paid['usd'], paid['prices'])} of {cap}"
               + (f" ({by})" if by else "")
               + (f"; task(s) {', '.join(u)}" if (u := savings.unknown_parts(t)) else ""))  # #1106
    by_prov: dict[str, list] = {}
    for m in hosted.values():
        by_prov.setdefault(m.provider, []).append(m)
    if by_prov:
        out.append("connected providers (models with tool calls)")
        for pid, ms in sorted(by_prov.items()):
            tools = [m for m in ms if m.config.get("tool_call")]
            free, unsaid = sum(m.free for m in tools), sum(m.config.get("tool_call") is None for m in ms)
            key = ms[0].key
            out.append(f"  {pid}: {len(tools)}" + (f", {free} of them free" if free else "")
                       + (f", {unsaid} the catalog doesn't say" if unsaid else "")
                       + ("" if key in ("stored", "copilot", "none", "ollama") or any(m.free for m in ms)
                          or models.key_runs(pid, key)  # a variable the keyhole reads (#1189)
                          else f" (can't run: {models.env_why(pid, key[4:])})" if key.startswith("env:")
                          else f" (can't run: {_held_elsewhere(pid, key) if key else 'no key'})"))
    elif err := models.hosted_error():
        out.append(f"connected providers: OpenCode's catalog couldn't be read ({err})")
    return out


def served_name(key: str, entry) -> str:
    """The name the server knows a config entry by: its `id` (an alias, #203), else its key."""
    return str((entry.get("id") if isinstance(entry, dict) else None) or key)


def server_lines(provs: dict) -> list[str]:
    """wb scout's view of the model servers on this machine, whichever they are: the commands on
    PATH, and each default port that answers, with whether OpenCode has a provider for it."""
    on_path, answering = models.servers_here()
    keys = {models.server_key(p.get("url") or p["root"]) for p in provs.values()}  # ::1, a LAN IP (#588)
    lines = [f"  on PATH: {', '.join(on_path)}"] if on_path else []
    for x in answering:
        listed = ", ".join(x["models"][:8]) + (", ..." if len(x["models"]) > 8 else "") or (
            "it wants an API key (its provider's options.apiKey)" if x.get("key") else "no models")
        known = models.server_key(x["root"]) in keys
        if x.get("windows"):  # WSL2's Windows host, beyond this machine (#663)
            lines.append(f"  {x['root']} answers on Windows (usually {x['usually']}): {listed}"
                         + ("" if known else f"; it needs local: true (wb remote {x['windows']} "
                            f"for an Ollama; else local: true for its provider in "
                            f"{models.overrides_path()}, then wb model add <provider>/<model> --url "
                            f"{x['root']}/v1 --context N)"))
            continue
        lines.append(f"  {x['root']} answers (usually {x['usually']}): {listed}" + (
            "" if known else f"; OpenCode has no provider for it (wb model add <provider>/<model> "
                             f"--url {x['root']}/v1 --context N)"))
    if not answering and models.windows_host():  # whatever is on PATH here (#663)
        lines.append(f"  none answering here: {models.WSL_NAT}")
    return lines or ["  none found on PATH or answering on the usual ports"]


def _skill_names(names) -> list[str]:
    """Library skills named on the command line (repeatable, or comma-separated), checked."""
    out = [x for n in names or [] for x in n.split(",") if x]
    try:
        skills.resolve(out)
    except KeyError as e:
        die(f"no skill {e.args[0]} in the library (wb skill list)")
    return list(dict.fromkeys(out))


def _union(a, b) -> list[str]:
    return list(dict.fromkeys([*(a or []), *(b or [])]))


def _say(line: str | None) -> None:
    if line:
        print(line)


def _one_project(ids, name: str) -> list[str]:
    """A warning when every lesson behind a new skill came from one repo: the library is for
    every project, and a rule only that one needs belongs in it."""
    from_ = lessons.repos([x for i in ids or [] for x in i.split(",") if x])
    if len(from_) != 1 or None in from_:
        return []
    repo = next(iter(from_))
    return [f"every lesson behind it came from {Path(repo).name}: if only that project needs it, "
            f"move it to {repo}/.claude/skills/{name}/ (committed there) and wb skill retire {name}"]


def _closed_by(ids, name: str) -> str:
    """Close the lessons a skill change took in; the line saying so."""
    done = lessons.close([x for i in ids or [] for x in i.split(",") if x], f"skill:{name}")
    return f"\nlessons closed: {', '.join(done)}" if done else ""


def cmd_skill(a):
    """Claude's skill library for the agents: write, hand out, take back, retire."""
    if a.action == "list":
        have, now = skills.available(), store.now()
        use = skills.usage(skills.revs(list(have)))
        if not have:
            print(f"the skill library is empty ({skills.library()}); "
                  "wb skill add <name> --from <file> -m \"why\" starts it")
            return
        personal = set(context.denied_skills()) - {"workbench"}
        for name, info in have.items():
            note = skills.advice(use.get(name), now)
            print(f"{name}: {info['description']}\n  {skills.record_line(use.get(name))}"
                  + (f" · {note}" if note else "")
                  # handed, the library's loads (#515); unhanded, the agent sees neither
                  + (" · one of the user's own skills has this name too: a task it is handed "
                     "to gets this one" if name in personal else ""))
        return
    if a.action == "show":
        have = skills.available()
        if a.name not in have:
            die(f"no skill {a.name} in the library")
        print((have[a.name]["path"] / "SKILL.md").read_text().rstrip())
        print("\nhistory:\n" + "\n".join("  " + h for h in skills.history(a.name)))
        return
    if a.action == "add":
        personal = set(context.denied_skills())
        if a.name in personal:
            die(f"{a.name} is the name of one of the user's own skills; pick another")
        try:
            verb, warns = skills.add(Path(a.source), a.name, a.message, a.origin or "",
                                     tuple(a.reviewed or ()))
        except (ValueError, OSError, RuntimeError) as e:  # a copy or git failure too (#604)
            die(f"not added: {_skill_failure(e)}")
        print(f"{verb} {a.name}" + "".join(f"\nwarning: {w}" for w in warns + _one_project(a.lesson, a.name))
              + _closed_by(a.lesson, a.name))
        return
    if a.action == "patch":
        old = Path(a.old_file).read_text() if a.old_file else a.old
        new = Path(a.new_file).read_text() if a.new_file else a.new
        if not old or new is None:
            die("say what to replace: --old and --new (or --old-file and --new-file)")
        try:
            warns = skills.patch(a.name, old, new, a.message)
        except KeyError:
            die(f"no skill {a.name} in the library")
        except (ValueError, OSError, RuntimeError) as e:
            die(f"not patched: {_skill_failure(e)}")
        print(f"patched {a.name} ({skills.rev(a.name)}); tasks from now on are judged on this version"
              + "".join(f"\nwarning: {w}" for w in warns) + _closed_by(a.lesson, a.name))
        return
    if a.action == "scan":
        target = skills.available().get(a.name, {}).get("path") or Path(a.name)
        if not target.exists():
            die(f"no skill or path {a.name}")
        found = scan.scan(target)
        print(f"{scan.verdict(found)}: {target}" + "".join(f"\n  {x}" for x in scan.lines(found)))
        return
    if a.action == "import":
        cmd_skill_import(a)
        return
    if a.action == "opencode":
        return _skill_opencode(a)
    if a.action == "retire":
        try:
            skills.retire(a.name, a.message)
        except KeyError:
            die(f"no skill {a.name} in the library")
        except (OSError, RuntimeError) as e:
            die(f"not retired: {_skill_failure(e)}")
        print(f"retired {a.name} (wb skill restore {a.name} brings it back)")
        return
    if a.action == "restore":
        try:
            skills.restore(a.name)
        except KeyError:
            die(f"no retired skill {a.name}")
        except ValueError as e:
            die(str(e))
        except (OSError, RuntimeError) as e:
            die(f"not restored: {_skill_failure(e)}")
        print(f"restored {a.name}")
        return
    # hand / take: change what one task's agent holds, from its next run on
    task = need(a.task)
    names = _skill_names(a.names) if a.action == "hand" else \
        [x for n in a.names for x in n.split(",") if x]
    st = task.status
    held = st.get("skills") or []
    if a.action == "hand":
        _not_mine(task)
        held = _union(held, names)
        task.set_status(skills=held, skills_ever=_union(st.get("skills_ever"), names),
                        skills_rev={**(st.get("skills_rev") or {}), **skills.revs(names)})
    else:
        held = [x for x in held if x not in names]
        task.set_status(skills=held)
    when = "from its next run" + (" (`wb steer --now` starts that run now)" if runner_alive(task)
                                  else "")
    print(f"{task.name} holds: {', '.join(held) or 'no skills'}; the agent is told {when}")


def _not_mine(task: store.Task) -> None:
    """A skill handed to a task whose role's Skills are the user's own (Mine, #1652) is refused:
    the orchestrator's pick never overrides the user's list. The role as it is now, routes.json."""
    role = task.spec.get("role")
    if role and (sk := routes.skills_of(role))[0] == "mine":
        die(f"{task.name}'s role {role} has the user's own skills (Skills: mine, {', '.join(sk[1]) or 'none'}): "
            f"no skill is handed to its tasks (the user sets Skills to auto: Settings, wb route {role} "
            "--skills auto)", 2)


def _skill_failure(e: Exception) -> str:
    """One line for a skill command's failure: shutil.Error carries a list of (src, dst, why), one
    per file it couldn't copy (#604)."""
    if isinstance(e, shutil.Error) and e.args and isinstance(e.args[0], list) and e.args[0]:
        rows = e.args[0]
        first = rows[0]
        said = (f"{first[0]}: {first[2]}" if isinstance(first, tuple) and len(first) == 3
                else str(first))
        return f"couldn't copy {said}" + (f" (and {len(rows) - 1} more)" if len(rows) > 1 else "")
    return str(e).splitlines()[0] if str(e) else type(e).__name__


SWEEP_WHAT = {"skill": "a library skill: wb skill import <path>, read it, wb skill add",
              "agent": "a role card in ~/.config/workbench/roles/ (wb card list)",
              "command": "a flow: wb flow import <file>"}


def _sweep_desc(md: Path) -> str:
    """The description in a skill's, agent's or command's frontmatter, one line, else its first
    line of text."""
    try:
        text = md.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    front, body = cards.parse(text)
    desc = front.get("description") if isinstance(front, dict) else None
    line = str(desc) if desc else next((ln.strip("# ").strip() for ln in body.splitlines() if ln.strip()), "")
    return " ".join(line.split())[:140]


def skill_sweep(repo: Path | None = None) -> list[dict]:
    """`wb skill import --sweep` (#1463 P4): the user's own skills, agents and commands from the
    other tools' places, each {kind, name, path, description, twin?}, for Claude to bring the ones
    worth keeping into the library, the role cards or the flows, once, on the user's ask for the
    import (no yes per item, #1720), each listed after. `twin`: what already has its name here (a library skill, a card, a flow). Nothing is
    read past the frontmatter, copied or changed. ``repo``: the project whose .claude/agents count."""
    home, ch = Path.home(), context.claude_home()
    oc = context.opencode_dirs()
    places = [("skill", d, "*/SKILL.md") for d in dict.fromkeys([ch / "skills", home / ".claude" / "skills",
                                                                  home / ".agents" / "skills"])]
    places += [("skill", d / sub, "**/SKILL.md") for d in oc for sub in ("skill", "skills")]
    places += [("agent", d, "*.md") for d in dict.fromkeys([ch / "agents", home / ".claude" / "agents",
                                                            *([repo / ".claude" / "agents"] if repo else [])])]
    places += [("agent", d / sub, "*.md") for d in oc for sub in ("agent", "agents")]
    places += [("command", d, "*.md") for d in dict.fromkeys([ch / "commands", home / ".claude" / "commands"])]
    places += [("command", d / sub, "*.md") for d in oc for sub in ("command", "commands")]
    lib, have_cards = skills.available(), set(cards.names())
    have_flows = {n for n, _, _ in runs.flow_names(repo)}
    out, seen = [], set()
    for kind, d, pat in places:
        for md in sorted(d.glob(pat)) if d.is_dir() else ():
            real = os.path.realpath(md)
            if real in seen or not md.is_file():
                continue
            seen.add(real)
            name = md.parent.name if kind == "skill" else md.stem
            twin = (f"library skill {name}" if kind == "skill" and name in lib
                    else f"role card {name}" if kind == "agent" and name in have_cards
                    else f"flow {name}" if kind == "command" and name in have_flows else None)
            out.append({"kind": kind, "name": name, "path": str(md.parent if kind == "skill" else md),
                        "description": _sweep_desc(md), **({"twin": twin} if twin else {})})
    return out


def _skill_sweep(a) -> None:
    try:
        repo = gitops.toplevel(Path.cwd())
    except gitops.GitError:  # NotARepo too: no project's .claude/agents then
        repo = None
    found = skill_sweep(repo)
    if a.json:
        print(json.dumps(found))
        return
    if not found:
        print("nothing to bring in: no skill, agent or command of yours in Claude Code's or OpenCode's places")
        return
    for kind in ("skill", "agent", "command"):
        items = [x for x in found if x["kind"] == kind]
        if items:
            print(f"{kind}s ({len(items)}; each as {SWEEP_WHAT[kind]}):")
        for x in items:
            print(f"  {x['name']}  {context.home_short(x['path'])}: {x['description'] or '(no description)'}"
                  + (f" · has a twin here: {x['twin']}" if x.get("twin") else ""))
    # the user asked for the import: every item worth keeping goes in, listed after in one line,
    # never a question per item (#1720, the nagcheck, 2026-12-03)
    print("read each one, rewrite the ones worth keeping in our format and add them; then list what you "
          "added in one line with how to undo it (wb skill retire <name>; a card's or flow's file "
          "removed); a global OpenCode skill reaches every agent until turned off: wb skill opencode <name> off")


def _skill_opencode(a) -> None:
    """`wb skill opencode [<name> on|off]` (#1463 P4): the user's global OpenCode skills, each
    reaching every agent until turned off (commands.json `denied_skills`, for tasks started
    after this; context.set_opencode_skill)."""
    have, off = context.opencode_skills(), set(context.users_denied_skills())
    if not a.name:
        if not have:
            print("no global OpenCode skill (OpenCode's skills/ directories are empty)")
        for n, d in have.items():
            print(f"{n}: {'off' if n in off else 'on'} ({context.home_short(d)})")
        return
    if not a.state:
        die(f"wb skill opencode {a.name} on|off")
    if a.name not in have and a.state == "off" and a.name not in off:
        die(f"no global OpenCode skill {a.name} (wb skill opencode lists them)")
    try:
        context.set_opencode_skill(a.name, a.state == "on")
    except RuntimeError as e:
        die(str(e))
    print(f"{a.name}: {a.state} for agents, from the next task started")


def cmd_skill_import(a):
    """Fetch a skill from outside (a git URL, owner/repo on GitHub, or a path) for Claude to read.
    Nothing enters the library here: a dangerous one is refused and removed; anything else
    waits in the state directory until Claude has read it, made it ours and added it. `--sweep`
    lists the user's own setup in the other tools' places instead (skill_sweep, #1463 P4)."""
    if a.sweep:
        return _skill_sweep(a)
    if not a.src:
        die("wb skill import <git URL | owner/repo | path> [--path DIR], or --sweep")
    try:
        root, meta, found = skills.fetch(a.src, a.path)
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        die(str(e), said=_child_said(e))  # a timeout's words are git's whole argv, the URL in it
    if not found:
        die(f"no SKILL.md {'at ' + a.path if a.path else 'anywhere'} in {meta['source']}")
    if len(found) > 1:
        print(f"{len(found)} skills in {meta['source']}; pick one with --path:")
        for d in found[:40]:
            print(f"  {d.relative_to(root)}: {skills.parse(d / 'SKILL.md')['description'][:120]}")
        return
    d = found[0]
    findings = scan.scan(d)
    verdict = scan.verdict(findings)
    origin = f"{meta['source']}" + (f"@{meta['rev'][:12]}" if meta["rev"] else "") + \
        (f" {d.relative_to(root)}" if d != root else "")
    print(f"{d.relative_to(root) if d != root else d.name} from {origin}\n"
          f"license: {skills.license_of(d, root)}\nsha256: {scan.content_hash(d)}\nscan: {verdict}"
          + "".join(f"\n  {x}" for x in scan.lines(findings)))
    if verdict == "dangerous":
        if root.is_relative_to(store.home() / "imports"):
            _rmtree_said(root, "a refused skill import's copy", under=root.parent)  # never its name: the URL's
        die("refused: don't take anything from this skill")
    problems, warns = skills.check(d / "SKILL.md", a.name or d.name)
    for w in problems + warns:
        print(f"  lint: {w}")
    print(f"\nread it all: {d}\nthen make it ours (our format, our voice, only what fits the "
          "agents' work), write it to the scratchpad, and:\n"
          f"  wb skill add {a.name or d.name} --from <dir> -m \"why\" --source \"{origin}, "
          f"{skills.license_of(d, root)}\"")


NOTES_MAX, NOTE_CHARS = 20, 300  # the mod puts them in every workbench-mode prompt: keep them few
DECLINED_MAX = 30  # `declined:` lines, apart from NOTES_MAX: the 31st drops the oldest one, as the studio's
#                  notes held them before #1751 (its second review, 2026-12-04)


def _notes() -> list[str]:
    try:
        text = (store.home() / "notes.md").read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    notes = []
    for line in text.splitlines():  # a hand-wrapped line belongs to the note above it
        if line.startswith("- ") or not notes:
            notes.append(line.removeprefix("- ").strip())
        elif line.strip():
            notes[-1] += " " + line.strip()
    return [n for n in notes if n]


def note_id(text: str) -> str:
    """A wb note's id (#1751): its text's sha256, 6 hex, so Studio's Drop names the line it showed,
    never a number that a note added or dropped meanwhile moves; a line edited by hand gets a new
    one, and a Drop of the old one is refused, never another line dropped."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:6]


def user_notes() -> list[dict]:
    """The notes as Studio's notes card lists them (#1751): [{id, text}], in wb notes' order."""
    return [{"id": note_id(n), "text": n} for n in _notes()]


def _write_notes(notes: list[str]) -> None:
    store.replace_bytes(store.home() / "notes.md", "".join(f"- {n}\n" for n in notes).encode("utf-8"))  # #734


def _notes_lock():
    return store.locked(store.home() / "notes.lock")


def add_note(text: str) -> tuple[str, bool]:
    """`wb notes add`'s note, under the lock: (the note, whether it is new; one already there word
    for word is kept as it was). ValueError for an empty one, one past NOTE_CHARS, or a 21st
    preference. A declined offer (`declined: …`) counts apart, against DECLINED_MAX, and is never
    refused: the newest DECLINED_MAX are kept, the oldest dropped. #1751's second review
    (2026-12-04): counted with the preferences, a declined offer was refused at 20 (`wb studio
    learn "declined: …"` had always succeeded), so the driver had to drop one of the user's own
    notes or lose the no and make the offer again, and declined lines used up the user's 20."""
    text = " ".join(text.split())
    if not text:
        raise ValueError('wb notes add "<what the user wants, in any project>"')
    if len(text) > NOTE_CHARS:
        raise ValueError(f"{len(text)} chars (max {NOTE_CHARS}): one preference, in a sentence")
    with _notes_lock():
        notes = _notes()
        if text in notes:
            return text, False
        if studio.is_declined(text):
            old = [i for i, n in enumerate(notes) if studio.is_declined(n)]
            gone = set(old[:max(0, len(old) - (DECLINED_MAX - 1))])
            notes = [n for i, n in enumerate(notes) if i not in gone]
        elif sum(not studio.is_declined(n) for n in notes) >= NOTES_MAX:
            raise ValueError(f"{NOTES_MAX} notes already (declined offers not counted): drop or merge one "
                             "first (wb notes drop N)")
        _write_notes(notes + [text])
    return text, True


def keep_notes(texts: list[str]) -> list[str]:
    """``texts`` appended to notes.md under its lock, each one not already there word for word,
    past NOTES_MAX and DECLINED_MAX too: a move into wb notes (studio.move_declined, #1751) loses no line. The ones
    appended."""
    with _notes_lock():
        notes = _notes()
        new = [t for t in dict.fromkeys(" ".join(t.split()) for t in texts) if t and t not in notes]
        if new:
            _write_notes(notes + new)
    return new


def cmd_notes(a):
    """What Claude has learned about how the user wants delegation run, in any project: the mod
    hands them to every workbench-mode session, so they follow the user from repo to repo. Answers
    to offers, `declined:` ones too, are kept here alone (#1751): any studio/notes.json still holds
    is moved here first."""
    try:
        studio.move_declined()
    except OSError as e:  # notes.md as it is: the move waits for the next call
        console.detail("wb", "notes: the declined offers not moved into notes.md yet", err=console.err(e))
    if a.action == "add":
        try:
            add_note(" ".join(a.args))
        except ValueError as e:
            die(str(e))
    with _notes_lock():
        notes = _notes()
        if a.action == "drop":
            ids = {}
            for i, n in enumerate(notes, 1):
                ids.setdefault(note_id(n), i)
            gone = set()
            for x in a.args:
                if x.lower() in ids:  # Studio's Drop names the note by its id (#1751)
                    gone.add(ids[x.lower()])
                elif x.isdigit() and 1 <= int(x) <= len(notes):
                    gone.add(int(x))
                elif NOTE_ID.fullmatch(x.lower()):
                    die(f"no note {x}: it was dropped or changed since it was listed (wb notes lists them)")
                else:
                    die(f"wb notes drop N: a number from 1 to {len(notes)}" if notes else "no notes yet")
            notes = [n for i, n in enumerate(notes, 1) if i not in gone]
            _write_notes(notes)
    if not notes:
        print("no notes yet: wb notes add \"<what the user wants, in any project>\"")
    for i, n in enumerate(notes, 1):
        print(f"{i}. {n}")


NOTE_ID = re.compile(r"[0-9a-f]{6}")


def cmd_lessons(a):
    """What tasks taught, waiting for Claude: write or patch a skill, or close it with why."""
    if a.action == "close":
        done = lessons.close([x for i in a.ids for x in i.split(",") if x], "dropped", a.message)
        print(f"closed: {', '.join(done)}" if done else "none of those is open")
        return
    pending = [x for x in lessons.survey() if not a.task or x["task"] == a.task]
    if not pending:
        print("no open lessons")
        return
    shown = pending if a.all else pending[:12]
    again = sum(bool(x["again"]) for x in pending)
    print(f"open lessons: {len(pending)}" + (f", {again} seen in more than one task" if again else ""))
    for x in shown:
        print("  " + lessons.line(x))
    if len(shown) < len(pending):
        print(f"  … and {len(pending) - len(shown)} more (--all)")
    print("next: a lesson in a skill: wb skill patch|add … --lesson <id>; not one (a one-task "
          "detail, the environment, a dead end): wb lessons close <id> -m why")


def image_lines(services: bool = True) -> list[str]:
    """Each image engine for `wb image --list` and `wb scout`; with ``services`` (--list, not scout)
    each online service's image models after them (services.lines, 2026-12-04)."""
    from . import services as svc
    out, have = [], images.engines()
    marked = media.named_default(images.config_path(), "default")  # the user's pick (#1047); none: as before
    for name, e in have.items():
        why = images.ready(e)
        out.append(f"  {name}{' (default)' if name == marked else ''}{'' if media.on_gpu(e) else ' (off the GPU)'}: "
                   f"{str(e.get('label') or e.get('command') or e.get('url') or '')[:60]}"
                   f" · {'ready' if not why else why}"
                   + media.online_mark(e)
                   + (" · a server: it holds its GPU memory while it runs"
                      + ("" if e.get("unload") else " (no unload URL)")  # #749, as audio's
                      if e.get("url") and not e.get("command") and media.on_gpu(e) else "")
                   # a licence never written down is said, as audio's and video's are: an image
                   # model's licence can bar commercial use or whole regions, and scout's licence
                   # step (LICENCE_CHECK) reads these lines (ARCHITECTURE.md said so of every engine
                   # while images printed nothing, 2026-12-02)
                   + (f"\n    {e['notes']}" if e.get("notes") else
                      "\n    licence: not noted (check it, then put it in notes)"))
    return out + (svc.lines("image", {marked} if marked else set()) if services else [])


def services_scout_line() -> str:
    """wb scout's one line of the online services (services.py): how many models each kind has, or
    "" with none. Their models are listed by wb image|audio|video --list, never one by one here."""
    from . import services as svc
    have, _ = svc.load()
    if not have:
        return ""
    rows = svc.read_cache()["services"]
    by: dict[str, int] = {}
    for n in have:
        for k, c in svc.counts((rows.get(n) or {}).get("models") or []).items():
            by[k] = by.get(k, 0) + c
    return (f"online services: {len(have)} ({', '.join(have)})"
            + (f", {', '.join(f'{c} {k}' for k, c in by.items())} models" if by else ", no models listed yet")
            + ": wb services; online and paid, picked by name (wb image|audio|video --list)")


IMAGE_SERVERS = {
    "comfyui": ("ComfyUI", '{{"url": "{root}", "workflow": "<a workflow saved with Export (API)>"}}'),
    "a1111": ("AUTOMATIC1111's API (A1111, Forge, SD.Next)",
              '{{"url": "{root}/sdapi/v1/txt2img", "unload": "{root}/sdapi/v1/unload-checkpoint"}}'),
}


def image_server_lines() -> list[str]:
    """An image server answering on its default port here that no engine names, with the entry
    that would use it: the skill proposed an 11 GB install to a user already running ComfyUI or
    Forge (#753)."""
    named = set()  # (host, port): the host as the url has it, and "" for this machine's
    for e in images.engines().values():
        try:
            u = urlparse(str(e.get("url") or ""))
            if u.port:
                named.add(((u.hostname or "").lower(), u.port))
                if models._this_host(u.hostname):
                    named.add(("", u.port))
        except ValueError:  # a url that doesn't parse: listed as not usable (#748)
            pass
    out = []
    for s in images.servers_here():
        port = urlparse(s["root"]).port
        if ((s.get("windows") or "").lower(), port) in named:
            continue
        # one on Windows (WSL2's NAT, #923) answers at the host's address: it listens beyond
        # Windows' own localhost (ComfyUI's --listen), which it has to keep for this to reach it
        where = " on Windows (keep it started with --listen)" if s.get("windows") else ""
        if s["api"] in IMAGE_SERVERS:
            what, entry = IMAGE_SERVERS[s["api"]]
            out.append(f"  {what} answers at {s['root']}{where}, and no engine uses it: "
                       + entry.format(root=s["root"]))
        else:
            usual = next(IMAGE_SERVERS[k][0] for p, k, _ in images.PORTS if p == port)
            out.append(f"  something answers at {s['root']}{where} ({usual}'s port), but not its API"
                       + (" (AUTOMATIC1111 needs --api)" if port == 7860 else ""))
    return out


# an online engine's candidates unless asked for more: each may be billed (the owner, 2026-12-02). A
# silent spend limit, as #1720 lets stay: only "ask the user before more" follows Asking first's `spend`
ONLINE_N = 1


def _media_n(kind: str, host: str) -> int:
    """How many candidates wb image|audio|video and a generator role make unless told (--n,
    --candidates): ONLINE_N for an online engine (each may be billed), else CANDIDATES[kind]."""
    return ONLINE_N if host else CANDIDATES[kind]


def media_pick(kind: str, where) -> str:
    """What the driver does with the candidates (#1720): ask the user to pick, listen or watch when
    Asking first asks about media-picks, else deliver its best by the checks, said."""
    if studio.asks("media-picks")[0]:
        return {"image": "then ask the user to pick", "audio": "then ask the user to listen to the ones you'd keep",
                "video": "then ask the user to watch the ones you'd keep"}[kind]
    return f"then deliver your best by those checks and say which; the others stay in {where}"


def _online(kind: str, name: str | None, e: dict | None, kept: str | None, refs: bool) -> str:
    """The host an online engine (media.online) sends the brief to, or "". In a place kept off API
    models (privacy's local_only) it is refused, exit 3: the owner, 2026-12-02, a paid service set up
    as an engine took a local-only repo's brief and references off the machine with no word of it."""
    host = media.online(e) if e else ""
    if host and kept:
        die(f"{kind} engine {name} is online ({host}): the brief{' and references' if refs else ''} would "
            f"leave this machine, and {kept} is kept local (local_only): use an engine of the user's "
            f"own (wb {kind} --list), or ask the user to lift it", 3)
    return host


def _log_media(kind: str, what: str, engine, n, out, host, /, **fields) -> None:
    """wb image, audio and video in the operator's log: VERBOSE as a generation starts (the
    engine, how many, where to, the brief's size), NORMAL once it ended (how many it made, and
    where: with no --out the command's record cannot say). Never the prompt, the text or the
    lyrics; an online engine by its host. Its own arguments by position only: wb audio's line has
    a field named kind= (speech, sfx, music), and as a keyword it was this function's ``kind``
    given twice, a TypeError that ended every wb audio before its engine ran (found by the first
    test that ran the command, 2026-12-06)."""
    try:
        (console.say if what == "ended" else console.detail)(
            "wb", f"{kind} generation {what}", engine=engine, n=n, out=console.where(out), online=host or None,
            **fields)
    except Exception:
        pass


def _online_said(host: str) -> None:
    if host:
        print(f"online: {host} made these, and wb spend doesn't count what it cost: say what the "
              "service reported" + (", and ask the user before making more" if studio.asks("spend")[0] else ""))


# What wb image|audio|video tells the driver to do with what it made: (to one that sees pictures,
# to any other). A text-only driver's session breaks on an opened image, so the media skill says to
# open one only when `wb studio` says "Sees pictures: yes"; this line used to tell every driver to
# look, and a driver acts on the output it just got (Studio's review, 2026-12-02). Unknown (a
# terminal, a model wb can't place) gets the second: a person at a terminal sees both ways.
LOOK = {
    "image": ("look at each before choosing",
              "check each with wb studio check before choosing (open one only if you can see pictures)"),
    "audio": ("you can't hear them, so read each check line and look at each spectrogram",
              "you can't hear them, so read each check line (open a spectrogram only if you can see "
              "pictures)"),
    "video": ("look at each frames strip and read its checks",
              "read each clip's checks (open its frames strip only if you can see pictures)"),
}


def look_hint(kind: str) -> str:
    return LOOK[kind][0 if studio.sees_images() is True else 1]


def _media_entry(mod, name: str | None, *kind) -> tuple[str | None, dict | None]:
    """The engine wb image|audio|video will run (its name and entry), or (name, None) when it can't
    be told: generate then says why, as before."""
    try:
        return mod.engine(name, *kind)
    except (KeyError, RuntimeError, OSError, ValueError):
        return name, None


def _kept_here(refs) -> str | None:
    """The local_only key covering where a foreground wb image|audio|video runs (the current
    directory's repo) or any reference it would send."""
    from . import privacy
    for place in (Path.cwd(), *(Path(r).parent for r in refs or ())):
        if key := privacy.local_only_place(place):
            return key
    return None


def _takes(given: list[str]) -> list[Path]:
    """wb image pick's takes: each file, a directory's images (its sidecars left out), in order."""
    out: list[Path] = []
    for g in given:
        p = Path(g).expanduser()
        if p.is_dir():
            out += sorted(x for x in p.iterdir() if x.is_file() and x.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"))
        elif p.is_file():
            out.append(p)
        else:
            die(f"no such take {g}")
    if not out:
        die(f"no images in {', '.join(given)}")
    if len(out) > decide.TAKES_MAX:
        die(f"{len(out)} takes: pick from at most {decide.TAKES_MAX} (name them)")
    return [x.resolve() for x in out]


def _image_pick(a):
    """`wb image pick FILE… --brief TEXT` (#1722): with decide on suggest, the takes ranked by the
    decision model's probability that each fits the brief best, so the driver views the top one
    first; on record they are asked and recorded, listed as they are; off (or the model out of
    reach: one line why) listed as they are. Nothing here grants anything: the driver picks."""
    if not (a.brief or "").strip():
        die("--brief TEXT: what the image is for, as its prompt said it")
    takes = _takes(a.files)
    mode, ranked, why = decide.pick_takes(takes, a.brief, place=Path.cwd())
    if mode == "suggest" and not why:
        print("decide (suggest): the takes, most likely to fit the brief first; view the first, and "
              "another only if it is wrong")
        for p, f in ranked:
            print(f"  {p:.2f}  {f}")
    else:
        if mode == "off":
            print(f"decide is off{' (' + why + ')' if why else ''}: the takes as they are")
        elif why and mode == "suggest":
            print(f"decide could not rank them ({why}): the takes as they are")
        else:  # record: nothing the driver reads changes (an error stays in the ledger's silence)
            print("the takes:")
        for _, f in ranked:
            print(f"  {f}")
    print(f"then: {look_hint('image')}; the one you keep: wb image kept <file>")


def _image_kept(a):
    """`wb image kept FILE` (#1722): the take kept, the outcome a decision on its batch is graded
    by (`wb decide` says how often the model's top pick was the one kept)."""
    if len(a.files) != 1:
        die("one file: wb image kept FILE")
    f = Path(a.files[0]).expanduser()
    if not f.is_file():
        die(f"no such image {a.files[0]}")
    try:
        got = decide.kept_image(f)
    except (OSError, decide.DecideError) as e:
        die(str(e))
    print(f"kept: {f}" + ("" if got else " (decide is off: nothing graded)" if decide.mode_or_off()[0] == "off"
                          else " (no decision had it: nothing to grade)"))


def cmd_decide(a):
    """`wb decide` (#1722): the optional decision model's mode, endpoint and agreement so far;
    off|record|suggest with --url/--model/--images; hosted on|off, the user's own (it sends text
    off the machine); ask, one raw request."""
    try:
        cfg = decide.config()
    except decide.DecideError as e:
        if a.what not in decide.MODES:  # a mode written over a broken file is refused by write()
            die(str(e))
        cfg = None
    if a.what == "hosted":
        if a.value not in ("on", "off"):
            die("wb decide hosted on|off", 2)
        if a.value == "on" and store.under_model():
            die("hosted sends text and images off this machine: the user's own choice, at their terminal "
                "(wb decide hosted on)", 3)
        decide.write({"hosted": a.value == "on"})
        print(f"decide hosted: {a.value}" + (" (a url off this machine is asked; never for a local-only repo)"
                                            if a.value == "on" else ""))
        return
    if a.what == "ask":
        return _decide_ask(a, cfg)
    if a.what == "via":
        return _decide_via(a, cfg)
    if a.what in decide.MODES:
        if a.value is not None:
            die(f"wb decide {a.what} [--url URL | --command CMD] [--model NAME] [--images FORM] [--provider ID]", 2)
        change = {"mode": a.what}
        if a.url is not None and a.command is not None:
            die("--url or --command, not both", 2)
        if a.command is not None:
            # an agent's call never names a program wb runs outside its lane (the user's config)
            if store.caller_kind() == "agent":
                die("decide's command runs outside the lane: the user's or the orchestrator's to set", 3)
            try:
                decide.command_argv(a.command)
            except ValueError as e:
                die(f"--command {e}", 2)
            change.update(command=a.command, url=None)
        if a.url is not None:
            try:
                url = decide.check_url(a.url)
            except ValueError as e:
                die(str(e), 2)
            if not decide.on_this_machine(url) and (store.under_model() or not (cfg or {}).get("hosted")):
                die(f"{a.url} is off this machine: the user turns hosted on and sets that url, at their "
                    "terminal (wb decide hosted on)", 3)
            change.update(url=url, command=None)
        if a.model is not None:
            if not a.model.strip() or a.model.startswith("-"):
                die("--model NAME: the decision model's name on that server", 2)
            change["model"] = a.model.strip()
        if a.images is not None:
            change["images"] = a.images
        if a.provider is not None:
            # whose stored key goes to the hosted url: the user's alone, as the url is (a model naming
            # another provider would send that key to the user's hosted server)
            if store.under_model():
                die("--provider names the key sent off this machine: the user's, at their terminal", 3)
            if not a.provider.strip() or a.provider.startswith("-") or "/" in a.provider:
                die("--provider NAME: the OpenCode provider id whose stored key is sent", 2)
            change["provider"] = a.provider.strip()
        try:
            cfg = decide.write(change)
        except (OSError, RuntimeError) as e:
            die(str(e))
        if why := decide.missing(cfg):
            print(f"decide: {decide.MODE_WORDS[a.what]}, but {why}")
            return
        print(f"decide: {decide.MODE_WORDS[a.what]}")
        return
    if a.what is not None:
        die(f"wb decide [off|record|suggest|via WHERE|hosted on|off|ask]: not {a.what!r}", 2)
    m = cfg.get("mode", "off")
    line = f"decide: {decide.MODE_WORDS[m]}"
    if cfg.get("command"):  # this machine's; where it sends the request is its own business
        line += (f" · command: {decide.shown_command(cfg['command'])} · {cfg.get('model') or 'its own model'}"
                 f" · {decide.reachable(cfg)}")
        by = next((r["by"] for r in reversed(decide.rows()) if r.get("kind") == "decision"
                   and isinstance(r.get("by"), dict)), None)
        if by:
            line += f" · last answered by {by.get('model') or '?'} on {by.get('host') or '?'} (as it reports)"
    elif cfg.get("url"):  # never a userinfo or query: a hosted url can carry a key there
        line += f" · {decide.shown_url(cfg['url'])} · {cfg.get('model') or 'no model'} · {decide.reachable(cfg)}"
        line += " · hosted on" if cfg.get("hosted") else ""
    if why := decide.missing(cfg):  # a half-set state is never silent (#1722)
        line += f" · {why}"
    print(line)
    got = decide.agreement()
    for point, g in sorted(got.items()):
        if point == "flow":  # the verifier's end, never "was it a repeat": by the model's pick
            parts = []
            for pick, word in (("drop", "would set aside"), ("keep", "would keep")):
                b = g["picks"].get(pick) or {"decisions": 0, "graded": 0, "outcomes": {}}
                o = b["outcomes"]
                parts.append(f"{word} {b['decisions']}: {b['graded']} verified, {o.get('confirmed', 0)} confirmed, "
                             f"{o.get('refuted', 0)} refuted")
            print(f"  flow: {g['decisions']} decision(s); " + "; ".join(parts)
                  + " (a confirmed set-aside is a repeat or a loss; one set aside on suggest is never verified)")
            continue
        print(f"  {point}: {g['decisions']} decision(s), {g['graded']} graded, "
              + (f"{g['agreed']} agreed ({100 * g['agreed'] / g['graded']:.0f}%)" if g["graded"] else "none graded yet"))


def _decide_via(a, cfg: dict | None) -> None:
    """`wb decide via gpu|jev|tureen|url` (#1722, Settings' Decision model runs on): where the decision
    model runs, decide.json `via`, which the setup offer sets up (settings.DECIDE_HELP). This GPU only
    with a GPU found with room, Tureen only on PATH (decide.offered). Tureen sets itself up (its
    command, checked on PATH); Jev turns hosted on only by the user's own act, never under a model
    (the text it ranks goes to TypeSafe), and takes TypeSafe's image form, which This GPU and
    Another server put back to Ollama's; its url, model and key
    stay the user's (`wb decide <mode> --url … --provider …` at their terminal)."""
    if cfg is None:
        die(f"{decide.path()} can't be read: fix or remove it")
    if a.value not in decide.VIAS:
        die(f"wb decide via {'|'.join(decide.VIAS)}", 2)
    if any(x is not None for x in (a.url, a.command, a.model, a.images, a.provider)):
        die("wb decide via WHERE takes no flags: the endpoint is wb decide <mode>'s", 2)
    shown, why = decide.offered()
    if a.value == "gpu" and "gpu" not in shown:
        die(f"This GPU isn't offered: {why}", 3)
    if a.value == "tureen":
        if store.caller_kind() == "agent":
            die("decide's command runs outside the lane: the user's or the orchestrator's to set", 3)
        if "tureen" not in shown:
            die(f"{decide.command_argv(decide.TUREEN)[0]} isn't on PATH", 3)
    change: dict = {"via": a.value}
    if a.value == "tureen":
        change.update(command=decide.TUREEN, url=None)
    elif a.value == "jev":
        change["images"] = "assets"  # TypeSafe's image form
        if not store.under_model():  # the user's own act: their click, their terminal
            change["hosted"] = True
    elif cfg.get("images") == "assets":  # Jev's form, which Ollama and qev don't read: Jev then This GPU
        change["images"] = "ollama"      # sent every take's image unread, ranked blind (the #1722 review)
    try:
        cfg = decide.write(change)
    except (OSError, RuntimeError) as e:
        die(str(e))
    line = f"decide runs on: {decide.VIA_WORDS[a.value]}"
    if a.value == "tureen":
        line += f" · {decide.reachable(cfg)}"
    elif a.value == "jev":
        line += (" · hosted on: the text it ranks goes to TypeSafe" if cfg.get("hosted") else
                 " · hosted off: the user's (wb decide hosted on); the text it ranks would go to TypeSafe")
    if why := decide.missing(cfg):
        line += f" · {why}"
    print(line)


def _decide_ask(a, cfg: dict) -> None:
    """`wb decide ask --state TEXT|@FILE --question JSON [--image PATH]…`: one request as it is,
    the answers as JSON; recorded nowhere. Asked whatever the mode, never off the machine without
    hosted, never for a local-only place."""
    if not a.state or not a.question:
        die("wb decide ask --state TEXT|@FILE --question JSON [--image PATH]", 2)
    state, sources = a.state, []
    if state.startswith("@"):
        sources = [Path(state[1:]).expanduser()]
        try:
            state = sources[0].read_text(encoding="utf-8")
        except OSError as e:
            die(f"--state {a.state}: {e.strerror or e}")
    try:
        q = json.loads(a.question)
    except ValueError:
        q = None
    if not (isinstance(q, dict) and q and all(isinstance(v, dict) and v.get("type") in decide.QUESTION_TYPES
                                               for v in q.values())):
        die("--question: a JSON object of named questions, each {type: noul|choice|score|box, instructions, "
            "criteria?} (the endpoint refuses a type it doesn't take)", 2)
    try:
        got = decide.ask(state, q, images=[Path(i).expanduser() for i in a.image or ()], place=Path.cwd(), cfg=cfg,
                         sources=sources)
    except decide.DecideError as e:
        die(f"decide: {e}")
    if decide.last_by:  # a command's own report of where it asked: stderr, so stdout stays the JSON
        print(f"decide: answered by {decide.last_by.get('model') or '?'} on {decide.last_by.get('host') or '?'} "
              "(as the command reports)", file=sys.stderr)
        # what the endpoint's command said of itself: foreign text, a model's name and a host
        console.say("wb", "decide ask: answered", model=console.foreign(decide.last_by.get("model"), 80) or None,
                    host=console.foreign(decide.last_by.get("host"), 80) or None)
    print(json.dumps(got, ensure_ascii=False))


def cmd_image(a):
    """Local image generation: Claude writes the prompt, looks at the candidates, keeps one."""
    if a.default is not None:  # "" too: it listed, exit 0, as if set (#1047 review, 2026-11-23)
        return _media_default(images, a.default, a.prompt)
    if a.prompt in ("pick", "kept"):  # the decision model's (#1722); bare, never four pictures of "pick"
        if not a.files:
            die("wb image pick FILE…|DIR --brief TEXT, or wb image kept FILE", 2)
        return (_image_pick if a.prompt == "pick" else _image_kept)(a)
    if a.files:
        die('one prompt, quoted: wb image "<prompt>" (or wb image pick FILE… --brief TEXT, wb image kept FILE)', 2)
    if a.brief is not None:
        die("--brief goes with pick: wb image pick FILE… --brief TEXT", 2)
    # `wb image list`, like `wb skill list`, used to draw four pictures of "list" (the 2026-11-16 audit)
    if a.list or not a.prompt or a.prompt.strip().lower() in ("list", "ls"):
        print("\n".join(image_lines()) or f"no image engine: describe one in {images.config_path()}")
        return
    try:
        w, h = (int(x) for x in a.size.lower().split("x"))
    except ValueError:
        die(f"--size {a.size!r}: WIDTHxHEIGHT, e.g. 1024x1024")
    a.engine = _role_engine(a, "image")
    name, e = _media_entry(images, a.engine)
    host = _online("image", name, e, _kept_here(a.ref) if e and media.online(e) else None, bool(a.ref))
    a.n = a.n or _media_n("image", host)
    out = Path(a.out) if a.out else store.home() / "images" / time.strftime("%Y%m%d-%H%M%S")
    _log_media("image", "starts", name, a.n, out, host, brief=console.size(a.prompt), refs=len(a.ref or []))
    try:
        # a kill at Claude's Bash limit ends it as an error would: the engine's group killed, the
        # GPU lease and the temp directory let go (#589, the audit of 1.90)
        with _ends_cleanly():
            made = images.generate(a.prompt, out, n=a.n, size=(w, h), seed=a.seed, name=a.engine,
                                   refs=a.ref or [], say=lambda m: print(m, flush=True), wait=a.wait)
    except (KeyError, RuntimeError, OSError, subprocess.TimeoutExpired) as e:
        die(str(e).strip("'\""), said=_child_said(e))  # a timeout's words: the engine's argv, the prompt in it
    _log_media("image", "ended", name, len(made), out, host)
    print(f"{len(made)} image(s) in {out}: {look_hint('image')}, {media_pick('image', out)}; the .json "
          "beside each holds its prompt and seed")
    _decide_on_batch(made, a.prompt, out)
    _online_said(host)


def _decide_on_batch(made: list, prompt: str, out: Path) -> None:
    """The decision model's point A after a batch (#1722): on record wb asks it here, the prompt the
    brief, and says nothing (record changes nothing the orchestrator sees: a cue cost it two calls a
    batch only to fill the ledger, the #1722 review); on suggest with an endpoint set, the cue to
    `wb image pick`. Never the batch's failure."""
    if len(made) < 2:
        return
    try:
        cfg = decide.config()
    except decide.DecideError as e:
        console.detail("wb", "decide: its config could not be read, so the batch is not ranked", err=console.err(e))
        return
    m = cfg.get("mode", "off")
    if m == "record" and len(made) <= decide.TAKES_MAX:
        try:
            decide.pick_takes(made, prompt, place=Path.cwd())
        except Exception as e:  # noqa: BLE001 — a measurement: never the batch's
            console.detail("wb", "decide: the batch's ranking on record failed", takes=len(made), err=console.err(e))
    elif m == "suggest" and (cfg.get("command") or (cfg.get("url") and cfg.get("model"))):
        print(f'decide is on: first wb image pick {out} --brief "<the prompt>"')


def cmd_audio(a):
    """Local audio: Claude writes the brief, reads each candidate's checks (it can't hear them) and
    keeps one, said (media_pick: the user listens only when Asking first asks about media-picks)."""
    if a.default is not None:
        return _media_default(audio, a.default, a.text)
    if a.list or not a.text or a.text.strip().lower() in ("list", "ls"):
        print("\n".join(audio.lines()) or f"no audio engine: describe one in {audio.config_path()}")
        return
    lyrics = ""
    if a.lyrics:
        try:
            lyrics = sys.stdin.read() if a.lyrics == "-" else Path(a.lyrics).read_text()
        except OSError as e:
            die(f"--lyrics {a.lyrics}: {e.strerror or e}")
    a.engine = _role_engine(a, "audio")
    name, e = _media_entry(audio, a.engine, a.kind)
    host = _online("audio", name, e, _kept_here(a.ref) if e and media.online(e) else None, bool(a.ref))
    a.n = a.n or _media_n("audio", host)
    out = Path(a.out) if a.out else store.home() / "audio" / time.strftime("%Y%m%d-%H%M%S")
    _log_media("audio", "starts", name, a.n, out, host, kind=a.kind, brief=console.size(a.text),
               lyrics=console.size(lyrics) if lyrics else None, refs=len(a.ref or []))
    try:
        with _ends_cleanly():  # as wb image: the engine, the lease, the unload, the temp (#589)
            made = audio.generate(a.text, out, kind=a.kind, n=a.n, seconds=a.seconds, voice=a.voice,
                                  lyrics=lyrics.strip(), refs=a.ref or [], seed=a.seed, name=a.engine,
                                  check=not a.no_check, say=lambda m: print(m, flush=True), wait=a.wait)
    except (KeyError, RuntimeError, OSError, subprocess.TimeoutExpired) as e:
        die(str(e).strip("'\""), said=_child_said(e))  # a timeout's words: the engine's argv, the text in it
    _log_media("audio", "ended", name, len(made), out, host)
    print(f"{len(made)} clip(s) in {out}: {look_hint('audio')}, {media_pick('audio', out)}")
    _online_said(host)


def cmd_video(a):
    """Local video (#1652, one more generator kind): Claude writes the brief, looks at each
    candidate's strip of frames and reads its checks, and keeps one, said (media_pick, #1720)."""
    if a.default is not None:
        return _media_default(videos, a.default, a.prompt)
    if a.list or not a.prompt or a.prompt.strip().lower() in ("list", "ls"):
        print("\n".join(videos.lines()) or f"no video engine: describe one in {videos.config_path()}")
        return
    size = None
    if a.size is not None:
        if not (m := videos.SIZE_RE.match(a.size.lower())):
            die(f"--size {a.size!r}: WIDTHxHEIGHT, e.g. 1280x720")
        size = (int(m.group(1)), int(m.group(2)))
    if a.seconds is not None and a.seconds <= 0:
        die(f"--seconds {a.seconds:g}: a length above 0")
    a.engine = _role_engine(a, "video")
    name, e = _media_entry(videos, a.engine)
    host = _online("video", name, e, _kept_here(()) if e and media.online(e) else None, False)
    a.n = a.n or _media_n("video", host)
    out = Path(a.out) if a.out else store.home() / "videos" / time.strftime("%Y%m%d-%H%M%S")
    _log_media("video", "starts", name, a.n, out, host, brief=console.size(a.prompt))
    try:
        with _ends_cleanly():  # as wb image: the engine's group, the lease, the temp (#589)
            made = videos.generate(a.prompt, out, n=a.n, seconds=a.seconds, size=size, seed=a.seed,
                                   name=a.engine, say=lambda m: print(m, flush=True), wait=a.wait)
    except (KeyError, RuntimeError, OSError, subprocess.TimeoutExpired) as e:
        die(str(e).strip("'\""), said=_child_said(e))  # a timeout's words: the engine's argv, the prompt in it
    _log_media("video", "ended", name, len(made), out, host)
    print(f"{len(made)} clip(s) in {out}: {look_hint('video')}, {media_pick('video', out)}; the .json "
          "beside each holds its prompt and seed")
    _online_said(host)


def cmd_services(a):
    """`wb services` (2026-12-04): the online media services of services.json, each with its key
    (set here or in the login shell, or not; never the value), its models by kind, the list's age and last error;
    `wb services refresh [NAME]` runs their models commands now. Their models are engines of
    wb image|audio|video, "<service>/<model>" (services.py)."""
    from . import services
    if a.services_cmd != "refresh":
        print("\n".join(services.report()))
        return
    try:
        rows = services.refresh([a.name] if a.name else None)
    except KeyError as e:
        die(str(e).strip("'\""), 2)
    if not rows:
        print(f"no services: describe one in {services.config_path()}")
        return
    failed = False
    for n, row in rows.items():
        by = services.counts(row.get("models") or [])
        listed = ", ".join(f"{c} {k}" for k, c in by.items())
        if row.get("error"):
            failed = True
            print(f"{n}: refresh failed: {row['error']}; kept the last list ({listed or 'no models'})")
            # what its models command or its server said, as foreign text; the command's own exit 1 has no message
            console.say("wb", "services refresh failed: the last list is kept", name=n, models=sum(by.values()),
                        err=console.foreign(row["error"], 160))
        else:
            print(f"{n}: {sum(by.values())} models" + (f" ({listed})" if listed else "")
                  + ": wb image|audio|video --list shows them")
    if failed:
        sys.exit(1)


def _role_engine(a, kind: str) -> str | None:
    """wb image|audio|video's engine: --engine, or with --role the role's generator (#1652), which must
    be a ``kind`` engine; both given is refused, as two engines."""
    role = getattr(a, "role", None)
    if role is None:
        return a.engine
    if role not in routes.all_roles():
        die(f"no role {role!r}: the roles are {', '.join(routes.all_roles())} (wb route shows them)", 2)
    gen = routes.generator_of(role)
    if gen is None:
        die(f"{role} has no generator: its model is a chat model (wb start --role {role}); wb route {role} "
            f"--generator {kind}:<engine> gives it one", 2)
    if gen[0] != kind:
        die(f"{role} makes {routes.MAKES[gen[0]]} with {gen[1]}: wb {gen[0]} --role {role}", 2)
    if a.engine is not None and a.engine != gen[1]:
        die(f"two engines: --engine {a.engine} and {role}'s {gen[1]}", 2)
    return gen[1]


def _media_default(mod, name: str, prompt: str | None) -> None:
    """`wb image|audio --default NAME` (#1047; the pane's Images and Audio rows): the engine used
    without --engine, written into images.json/audio.json. Only that: with a prompt it would read as
    a run on NAME, which is --engine's."""
    if prompt:
        die("--default only sets the default engine; --engine picks one for a run")
    try:
        print(mod.set_default(name))
    except (KeyError, RuntimeError, OSError) as e:
        die(str(e).strip("'\""))


def _media_json() -> dict:
    """`wb models --json`'s media (#1047): {image|speech|sfx|music|video: {default, engines: [{name,
    gpu}]}}, from images.choices, audio.choices and videos.choices (#1652); a file that doesn't
    parse leaves its kinds out (wb image/audio/video --list says why), so the pane draws the rest."""
    out: dict = {}
    for read in (lambda: {"image": images.choices()}, audio.choices, lambda: {"video": videos.choices()}):
        try:
            out.update(read())
        except (RuntimeError, OSError) as e:
            console.detail("wb", "a media config could not be read: its kinds are left out of the models' JSON",
                           err=console.err(e))
    return out


API_SIZES = "sizes are for GPU models; API models run by role"


def _per_m(v: float) -> str:
    return f"${v:g}"


def _model_price(mid: str, inp, out, read, write, clear: bool = False) -> None:
    """wb model price: the user's own prices for an API model, per million tokens (models.json
    `cost`), or --clear for the catalog's again. Opt-in only: wb never fetches or guesses one, and
    never asks for one; the catalog's ran about 2x DeepInfra's bill (#1135, 2026-11-23)."""
    if clear:
        if any(v is not None for v in (inp, out, read, write)):
            die("--clear takes no prices")
        if (models._overrides().get(mid) or {}).get("cost") is None:
            print(f"{mid}: no prices of yours set; its costs are the catalog's (≈, an estimate)")
            return
        models.set_override(mid, "cost", None)
        print(f"{mid}: back to the catalog's prices; its costs are estimates again (≈)")
        return
    if inp is None or out is None:
        die("wb model price <id> --input X --output Y [--cache-read Z] [--cache-write W]: dollars "
            "per million tokens, as the provider bills them; or --clear")
    if any(v < 0 or v != v for v in (inp, out, read, write) if v is not None):
        die("prices are dollars per million tokens, 0 or more")
    if not any(v for v in (inp, out, read, write) if v is not None):
        # every price 0 is meter.is_free: the day cap would stop counting the model, unsaid
        # (#1135's review, 2026-11-23); a free model is the catalog's to say, never a typo's
        die(f"{mid}: prices all 0 would make it free, outside the day cap: there is no price to set at 0")
    try:
        m = models.lookup(mid)
    except RuntimeError as e:
        die(str(e))
    if m is None or m.kind != "api":
        die(f"{mid} is not an API model in OpenCode's catalog (wb models --api TEXT lists the exact ids)")
    if meter.is_plan(m) or m.free:
        die(f"{mid} is {'plan usage, not dollars' if meter.is_plan(m) else 'free'}: there is no price to set")
    if models.catalog_doc(m) is None:
        # its OpenCode reckons from another catalog (its config entry, the bundled one): its own
        # estimate would stay there, and the meter's reconcile book the difference back in
        die(f"{mid}: wb can't hand its OpenCode a price (not a plain catalog entry); a model in your "
            "OpenCode config takes its cost there")
    cache = {k: v for k, v in (("read", read), ("write", write)) if v is not None}
    row = {"input": inp, "output": out, **({"cache": cache} if cache else {})}
    models.set_override(mid, "cost", [row])
    # a cache price left out is the catalog's ratio to input, at theirs (models.own_cache: priced
    # as input, cache reads booked a task at 18x its bill, #1155, 2026-11-24); said, so it's seen
    catalog = m.extra.get("catalog_cost") if models.own_price(m) else m.config.get("cost")
    priced = models.own_cache(row, catalog)
    scaled = [k for k in priced if k not in cache]
    print(f"{mid}: your prices, {_per_m(inp)} in / {_per_m(out)} out"
          + "".join(f" / {_per_m(priced[k])} cache {k}" for k in ("read", "write") if k in priced)
          + " per 1M tokens"
          + (f" (cache {' and '.join(scaled)} at the catalog's ratio to input: "
             + ", ".join(f"--cache-{k}" for k in scaled) + " to set)" if scaled else "")
          + "; its costs are plain, no ≈, from its next task (--clear: the catalog's)")


def _api_id(model_id: str) -> bool:
    """Whether the id names an API model (hosted(), #1013), asked only when discover() lacks it
    and it isn't the GPU side's (models.gpu_side: `wb model rename OLD`'s OLD is gone from the
    config by definition, and asking the catalog for it cost two OpenCode starts, #1013's review)."""
    return "/" in (model_id or "") and model_id not in models.discover() \
        and not models.gpu_side(model_id) and model_id in models.hosted()


def _model_rename(old: str, rest: list) -> None:
    """wb model rename OLD NEW: NEW carries on OLD's record (models.json `renamed_from`, #818)."""
    if len(rest or []) != 1:
        die("wb model rename <old id> <new id>")
    try:
        m = models.resolve(rest[0])
    except KeyError as e:
        die(e.args[0] if e.args else f"no model {rest[0]}")
    if m.kind == "api" or _api_id(old):
        die(API_SIZES)
    if old == m.id:
        die(f"{old} is already its id")
    if old in models.discover():  # two configured ids on one record would count its tasks twice
        die(f"{old} is still in OpenCode's config: retire it first (wb model retire {old}), or "
            "leave the two apart")
    if not (any(r.get("model") == old for r in store.results(trials=True))
            or (store.read_json(router._speed_path(), {}) or {}).get(old)):
        die(f"nothing is recorded under {old}: no task or speed to carry over")
    models.set_override(m.id, "renamed_from", old)
    print(f"{m.id} carries on {old}'s record: its routing, slice, tuned settings, speed and "
          "Stats line")


def cmd_model(a):
    """Add a model to OpenCode's config (pulling it first with --pull), or retire one."""
    # before sizes, which returned first: a flag for another action was accepted and ignored (#602);
    # --thinking too, missed when #1187 added it (2026-11-24): retire took it with exit 0
    if a.action != "add" and (a.url or a.start or a.stop or a.label or a.context or a.pull
                              or a.thinking):
        die("--url, --start, --stop, --label, --context, --pull and --thinking go with wb model add")
    if a.action != "retire" and a.delete:
        die("--delete goes with wb model retire")
    priced = [a.price_in, a.price_out, a.cache_read, a.cache_write]
    if a.action != "price" and (a.clear or any(v is not None for v in priced)):
        die("--input, --output, --cache-read, --cache-write and --clear go with wb model price")
    if a.action == "price":
        if a.sizes:
            die("wb model price <id> takes no sizes")
        return _model_price(a.id, *priced, clear=a.clear)
    if a.action == "rename":
        return _model_rename(a.id, a.sizes)
    if a.action != "sizes" and a.sizes:
        die(f"sizes ({' '.join(a.sizes)}) go with wb model sizes <id>")
    if a.action == "retire" and _api_id(a.id):
        die(API_SIZES)
    if a.action == "sizes":
        try:
            m = models.resolve(a.id)
        except KeyError as e:
            die(e.args[0] if e.args else f"no model {a.id}")
        if m.kind == "api":
            die(API_SIZES)
        bad = set(a.sizes or ()) - set(router.SIZES)
        if bad:
            die(f"sizes are {', '.join(router.SIZES)}")
        models.set_override(m.id, "sizes", sorted(set(a.sizes)) if a.sizes else None)
        print(f"{m.id}: routed " + (" and ".join(sorted(set(a.sizes))) + " tasks only"
                                    if a.sizes else "tasks of every size"))
        return
    provider, _, name = a.id.partition("/")
    if a.action == "add" and name and a.url:
        try:  # any OpenAI-compatible server, not only Ollama (the server is the user's choice)
            if models.add_server_provider(provider, a.url):
                print(f"added provider {provider} to {models.opencode_config_path()}: {a.url}")
        except RuntimeError as e:
            die(str(e))
    if a.action == "add" and name:  # how wb starts and stops a server that runs one model each
        for key, cmd in (("start", a.start), ("stop", a.stop)):
            if cmd:
                models.set_override(a.id, key, cmd)
    provs = models.providers()
    if a.action == "add" and name and provider == "ollama" and provider not in provs:
        try:  # the first run: Ollama answers, OpenCode has no provider for it
            root = models.add_ollama_provider(provider)
        except RuntimeError as e:
            die(str(e))
        if root:
            print(f"added provider {provider} to {models.opencode_config_path()}: the Ollama at {root}")
            provs = models.providers()
    if provider not in provs or not name:
        skipped = dict(models.skipped_providers())
        die(f"provider {provider}: {skipped[provider]}" if provider in skipped else
            f"name it provider/model, with one of OpenCode's local providers: {', '.join(provs)}"
            if provs else f"no local provider: {models.why_none()}")
    prov = provs[provider]
    if a.action == "add":
        # the server's name for it: an existing alias's id, not its key (#588, the audit of 1.90)
        asked = served_name(name, prov["models"].get(name))
        if prov["problem"]:
            die(f"provider {provider}: {prov['problem']}")
        _say(prov.get("engine_note"))  # an Ollama emulator, driven as a server (#580)
        own = models._overrides().get(a.id) or {}
        if not prov["engine_known"] and not prov["start"] and not own.get("start"):
            # a guess would write an Ollama entry without its output cap, or the reverse
            # (the 2026-11-16 audit)
            die(f"{prov['root']} is not answering, so wb can't tell whether {provider} is Ollama: "
                f"start it, or pass --start (the command that starts it), or set \"engine\" for "
                f"{provider} in {models.overrides_path()}, and retry")
        if prov["engine"] == "ollama" and not models._fake() and not models.ollama_answers(prov["root"]):
            # a pull then died with a urllib traceback, and a describe blamed a missing pull
            # (the 2026-11-16 audit)
            die(f"Ollama isn't answering at {prov['root']}: start it (ollama serve, or its "
                "service or app), then retry")
        if prov["engine"] == "ollama" and models.ollama_cloud(prov["root"], asked):
            if not models._cloud_name(asked):
                # forwarded under a plain name, it stays in discover() and status refuses it for
                # good: "local": true let it in, said it was an API model, and nothing could run
                # it (#1013's review)
                die(f"{a.id} is an Ollama cloud model under a plain name: it runs on ollama.com, "
                    "off this machine, so it is never a GPU model, and only a cloud name (:cloud, "
                    "-cloud) makes one an API model: add it by its cloud name")
            if not models.cloud_allowed(a.id):
                die(f"{a.id} is an Ollama cloud model: it runs on ollama.com, off this machine, so it "
                    "would be an API model, run only through a role you set, never a GPU one the "
                    f"router picks. To add it anyway, give it \"local\": true in "
                    f"{models.overrides_path()} first")
        if a.pull:
            if prov["engine"] != "ollama":
                die(f"{provider} is not an Ollama provider; install the model the server's own way")
            try:
                models.ollama_pull(prov["root"], asked, say=lambda m: print(m, flush=True))
            except (OSError, RuntimeError, ValueError) as e:  # URLError and HTTPError are OSErrors
                die(f"pulling {asked} failed: {getattr(e, 'reason', e)}")
        try:
            facts = models.ollama_show(prov["root"], asked) if prov["engine"] == "ollama" else {}
        except Exception as e:
            die(f"{provider} can't describe {asked} ({e}): is it pulled? (--pull downloads it)")
        caps = facts.get("capabilities") or []
        # the context the server actually serves: what it says it gives this model, else what
        # this provider's other models are set to. Never Ollama's trained length: it serves its
        # own small default then, and the prompt was cut off silently (the 2026-11-16 audit)
        other = {} if prov["engine"] == "ollama" or models._fake() else \
            models.server_facts(prov["root"], asked, prov["key"])
        served = models.ollama_served_context(prov["root"], asked) if prov["engine"] == "ollama" \
            else other.get("context")
        # never a sibling's window for Ollama: it serves each model its own (a `wb optimize`
        # variant's 64K is its Modelfile's), and llama3.1:8b beside qwen3:8b-64k was registered
        # 64K while Ollama served its default (#464, the audit of 1.8)
        siblings = [] if prov["engine"] == "ollama" else \
            [(e.get("limit") or {}).get("context") for e in prov["models"].values()]
        ctx = a.context or served or next((c for c in siblings if c), None)
        if prov["engine"] == "ollama":
            if not ctx:
                die(f"Ollama would serve {name} its own default context (often 4K-8K, too small for "
                    "OpenCode's ~10K-token prompt): set OLLAMA_CONTEXT_LENGTH (e.g. 32768) in the "
                    f"Ollama service and restart it, then wb model add {a.id} again; or pass "
                    "--context N if you know what it serves")
            ctx = min(ctx, facts.get("context_length") or ctx)  # never past what it was trained on
        elif not ctx and not ((prov["models"].get(name) or {}).get("limit") or {}).get("context"):
            # an entry with no window: no handovers, no compaction, and the server cut the
            # session off mid-task (the 2026-11-16 audit)
            die(f"{provider} doesn't say what window it serves {name} (LM Studio: not loaded yet): "
                "pass --context N, the context the server was started with (llama.cpp -c, LM "
                "Studio's context length, vLLM --max-model-len)")
        if ctx and ctx < models.MIN_WINDOW:
            die(f"{a.id}: {models.small_window_why(ctx)}")
        if a.context and other.get("context") and a.context > other["context"]:
            print(f"--  {provider} serves {name} a {other['context'] // 1024}K window, below --context "
                  f"{a.context}: it would cut prompts off until the server is started with more")
        tools = "tools" in caps if caps else other.get("tools") is not False  # LM Studio says
        entry = {"name": a.label or name,
                 "tool_call": tools,
                 "reasoning": "thinking" in caps if caps else True}
        if ctx:
            out = ctx // 8  # 4K on a 32K window; a bigger window writes bigger files in one call
            entry["limit"] = {"context": ctx, "input": ctx - out, "output": out}
        had = (prov["models"].get(name) or {}).get("options") or {}
        if prov["engine"] == "ollama":
            entry["options"] = {"max_tokens": models.ollama_cap(entry)}
            # Thinking off unless --thinking (#1187, 2026-11-24): the 2026-11-18 stall was a
            # thinking entry silent 14 minutes at a time, doctor already advised "none", and API
            # roles are off by default (#1018). Ollama alone: other servers may ignore or reject
            # reasoning_effort "none". A new entry only: a re-add (a new --context) keeps the
            # thinking the entry has, the user's own effort included, but --thinking takes back
            # a "none" (None drops the key in write_entry).
            if entry["reasoning"] and not a.thinking and name not in prov["models"]:
                entry["options"]["reasoningEffort"] = "none"
            elif a.thinking and had.get("reasoningEffort") == "none":
                entry["options"]["reasoningEffort"] = None
        if prov["engine"] == "ollama" and caps:  # what --image checks, and OpenCode sends (#1199)
            entry["modalities"] = {"input": ["text", models.IMAGE_INPUT] if "vision" in caps
                                   else ["text"], "output": ["text"]}
        try:
            models.write_entry(provider, name, entry)
        except RuntimeError as e:
            die(str(e))
        ctx = ctx or prov["models"][name]["limit"]["context"]  # kept from the entry as it was
        now = {**had, **entry.get("options", {})}
        think = "no reasoning" if not entry["reasoning"] else \
            "thinking off (--thinking for on)" if "none" in (now.get("reasoningEffort"),
                                                             now.get("reasoning_effort")) else \
            "thinking on" if prov["engine"] == "ollama" else "reasoning"
        print(f"registered {a.id}: "
              f"{'tools' if entry['tool_call'] else 'NO tool calls, so wb will not route tasks to it'}, "
              f"{think}, "
              + ("images, " if models.IMAGE_INPUT in (entry.get("modalities") or {}).get("input", ()) else "")
              + f"{ctx // 1024}K context", flush=True)
        if prov["engine"] == "ollama":
            # pull, register and measure the window in one command: a first run took a separate
            # yes for wb optimize start after this one (#1195). Quiet when not due or a task holds
            # the GPU, as at wb setup
            try:
                for line in optimize.start(if_due=True):
                    print(f"--  {line}")
            except (RuntimeError, OSError) as e:
                console.detail("wb", "model add: wb optimize did not start", model=a.id, err=console.err(e))
        print(f"next: wb model sizes {a.id} … if it should only take some task sizes; the router "
              "guesses from its size until real tasks show more")
        return
    # retire
    cfg = models.read_config()
    if cfg.get("model") == a.id:
        die(f"{a.id} is OpenCode's default model; wb models --set-default picks another first")
    if cfg.get("small_model") == a.id:  # left naming it, other OpenCode sessions broke (#708)
        die(f"{a.id} is OpenCode's small_model; set small_model in {models.opencode_config_path()} "
            "to another model (or remove it) first")
    if name not in prov["models"]:
        die(f"{a.id} is not registered")
    if a.delete and prov["engine"] == "ollama":
        # Two aliases of one Ollama model share its weights: retiring one with --delete left the
        # default "not pulled", since only the entry names were compared (#333, the audit of 1.4)
        def weights(n, e):
            w = str((e or {}).get("id") or n)
            return w if ":" in w else w + ":latest"  # Ollama's own name for an untagged model
        mine = weights(name, prov["models"][name])
        here = models.server_key(prov["url"])  # localhost and 127.0.0.1 are one Ollama (#368)
        # every provider the config has, disabled ones too: one left out of disabled_providers
        # again would have to pull the weights again (#458, the audit of 1.8)
        sharing = [f"{pid}/{n}" for pid, p, url, _, _ in models.configured_providers()
                   if models.server_key(url) == here for n, e in (p.get("models") or {}).items()
                   if (pid, n) != (provider, name) and weights(n, e) == mine]
        if sharing:
            die(f"--delete would delete the weights {', '.join(sharing)} also use ({mine}): "
                f"wb model retire {a.id} without --delete keeps them")
    try:
        models.write_entry(provider, name, None)
    except RuntimeError as e:
        die(str(e))
    for key in list(models._overrides().get(a.id) or {}):  # its sizes, labels, start/stop
        if key not in ("variant_of", "replaces"):  # its rows stay in its source's record (#723)
            models.set_override(a.id, key, None)
    done = f"retired {a.id}: removed from OpenCode's config (its measurements stay in the history)"
    if a.delete:
        if prov["engine"] != "ollama":
            done += f"; {provider} is not Ollama, so delete its weights the server's own way"
        else:  # the entry is gone already: say what's left rather than crash (the 2026-11-16 audit)
            try:  # an alias's weights are its id's (the 2026-11-19 audit)
                name = str((prov["models"].get(name) or {}).get("id") or name)
                models.ollama_delete(prov["root"], name)
                done += "; its weights were deleted from Ollama"
            except OSError as e:  # URLError and HTTPError are OSErrors
                done += ("; Ollama had no weights for it" if getattr(e, "code", None) == 404 else
                         f"; its weights were NOT deleted ({getattr(e, 'reason', e)}): ollama rm {name}")
                if getattr(e, "code", None) != 404:  # the entry is gone and its weights are not
                    console.say("wb", "model retired, but Ollama did not delete its weights", model=a.id,
                                status=getattr(e, "code", None), err=console.err(e))
    print(done)


LOCAL_NOTE = " is gitignored: agents get the checkout's copy"  # after the file's name
LOCAL_CLAUDE_MD = "CLAUDE.md" + LOCAL_NOTE


def claude_md_status(repo: Path, ref: str = "HEAD", under: str = "") -> str:
    """One line on the repo's CLAUDE.md at ref: missing, local, or how far behind the code it
    may be. With ``under`` (a monorepo package, task.json `subdir`) the package's own file first,
    measured against the package's commits only: accept said a repo whose packages each have
    one had none, sending Claude to write a root CLAUDE.md nobody needed (#783)."""
    if under and not _claude_md_at(repo, ref, under) and _local_package_md(repo, under):
        return LOCAL_CLAUDE_MD  # the package's, kept out of git (#785)
    if under and (md := _claude_md_at(repo, ref, under)):
        md = f"{under}/{md}"
        last = gitops.git(repo, "log", "-1", "--format=%h", ref, "--", md).strip()
        since = int(gitops.git(repo, "rev-list", "--count", f"{last}..{ref}", "--", under,
                               f":!{md}", f":!{under}/AGENTS.md").strip() or 0)
        return (f"{md} is current with {ref}" if not since else
                f"{md} last changed {since} commit(s) before {ref} ({last})")
    md = _claude_md_at(repo, ref)  # CLAUDE.md before .claude/CLAUDE.md: AGENTS.md links to it
    if not md:
        return local + LOCAL_NOTE if (local := _local_claude_md(repo)) else "no CLAUDE.md"
    last = gitops.git(repo, "log", "-1", "--format=%h", ref, "--", md).strip()
    since = int(gitops.git(repo, "rev-list", "--count", f"{last}..{ref}", "--", ".",
                           f":!{md}", ":!AGENTS.md").strip() or 0)  # commits that changed code
    return (f"{md} is current with {ref}" if not since else
            f"{md} last changed {since} commit(s) before {ref} ({last})")


# What wb init won't put in a project's first commit (the 2026-11-16 audit: an .env with an API
# key, node_modules and .venv all went in). Matched on a file's name, and on a path's directories.
SECRET_FILES = (".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "id_rsa", "id_ed25519",
                "id_ecdsa", "id_dsa", "credentials.json", ".npmrc", ".pypirc", ".netrc")
NOT_SECRET = (".env.example", ".env.sample", ".env.template")
VENDORED = ("node_modules", ".venv", "venv", "__pycache__", ".tox", ".mypy_cache")


def _unfit_for_commit(d: Path) -> tuple[list[str], list[str]]:
    """(likely secrets, vendored or generated directories) among the files the first commit
    would take: the untracked ones `git add -A` adds, and what is already staged (a staged .env
    went in, whatever .gitignore said: #80, the 2026-11-18 audit); `target/` counts only beside
    a Cargo.toml."""
    secrets, vendored = [], set()
    files = gitops.git(d, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
    files += gitops.git(d, "ls-files", "--cached", "-z").split("\0")
    for n in dict.fromkeys(files):
        if not n:
            continue
        parts = n.rstrip("/").split("/")
        if parts[-1] not in NOT_SECRET and any(fnmatch.fnmatch(parts[-1], p) for p in SECRET_FILES):
            secrets.append(n)
        for i, c in enumerate(parts[:-1] if not n.endswith("/") else parts):
            if c in VENDORED or c == "target" and (d.joinpath(*parts[:i]) / "Cargo.toml").is_file():
                vendored.add("/".join(parts[:i + 1]) + "/")
                break
    return secrets, sorted(vendored)


class InitRefused(Exception):
    """Why wb init won't set a directory up (init_repo): the home or above, inside another repo,
    no git identity, files that mustn't be committed, a commit git refused."""


def cmd_init(a):
    """Set a project up as Claude keeps every project: a git repo (on git's init.defaultBranch)
    with an initial commit, AGENTS.md a symlink to CLAUDE.md. Safe to run again; no remote is ever
    added. ``--claude-md -`` (or a file): then its CLAUDE.md, written once (#1748: a new project's
    first headless turn writes it)."""
    sign = not a.no_sign
    text = None
    if getattr(a, "claude_md", None) is not None:  # wb try's own call names none
        text = _claude_md_text(a.claude_md)
        sign = sign and not _headless_caller()  # a headless turn: no key to unlock, as the project's first commit (#1226)
    try:
        d, did, note = init_repo(Path(a.dir), sign)
        if text is not None:
            did.append(_write_claude_md(d, text, sign))
    except InitRefused as e:
        die(str(e))
    if note:
        print(note)
    local = _local_claude_md(d, ("CLAUDE.md",))
    claude = d / "CLAUDE.md"
    status = claude_md_status(d)
    print(f"{d}: " + (", ".join(did) if did else "already set up") + f"; {status}"
          + (" (AGENTS.md not linked)" if local else "")
          + ("\nnote: CLAUDE.md is a link to a missing file" if claude.is_symlink() and not claude.exists() else "")
          + ("\nnext: write CLAUDE.md (what the project is, how to build and test it, its "
             "conventions), commit it, then wb init again to link AGENTS.md"
             if status == "no CLAUDE.md" else ""))


CLAUDE_MD_MAX = 64 * 1024  # wb init --claude-md: a project's instructions, never a dump


def _claude_md_text(src: str) -> str:
    """wb init --claude-md's text: stdin for `-`, else the file; at most CLAUDE_MD_MAX bytes."""
    try:
        raw = sys.stdin.buffer.read(CLAUDE_MD_MAX + 1) if src == "-" else Path(src).expanduser().read_bytes()
    except OSError as e:
        die(f"wb init --claude-md {src}: {e.strerror or e}")
    if len(raw) > CLAUDE_MD_MAX:
        die(f"wb init --claude-md: more than {CLAUDE_MD_MAX // 1024} KB: keep CLAUDE.md to what every session needs")
    text = raw.decode("utf-8", "replace").strip()
    if not text:
        die("wb init --claude-md: the text is empty")
    return text + "\n"


def _write_claude_md(d: Path, text: str, sign: bool) -> str:
    """A new project's CLAUDE.md (wb init --claude-md, #1748), AGENTS.md linked to it, committed
    alone without hooks. Once: a project that has either already changes it through a task."""
    claude, agents = d / "CLAUDE.md", d / "AGENTS.md"
    if claude.exists() or claude.is_symlink() or (agents.exists() and not agents.is_symlink()):
        raise InitRefused(f"{d} has its CLAUDE.md already: change it through a task (wb start)")
    claude.write_text(text)
    if not agents.is_symlink():
        agents.symlink_to("CLAUDE.md")
    gitops.git(d, "add", "--", "CLAUDE.md", "AGENTS.md")
    try:
        gitops.commit(d, *gitops.NO_HOOKS, "commit", "-q", "-m", "Add CLAUDE.md", "--", "CLAUDE.md", "AGENTS.md",
                      sign=sign)
    except gitops.GitError as e:
        raise InitRefused(f"{d}: {e}") from None
    return "CLAUDE.md written and committed, AGENTS.md → CLAUDE.md"


def init_repo(d: Path, sign: bool = True) -> tuple[Path, list[str], str]:
    """wb init's work on directory ``d`` (made if missing): (the project's real path, what was done,
    a note to print or ""). InitRefused, and nothing changed, for the home directory or above, a
    directory inside another repo, no git identity, or files that mustn't be committed. The chat
    server makes a new project with it (#1748: chat.route), unsigned, as a locked key could hang it."""
    d = d.expanduser().resolve()
    if Path.home().resolve().is_relative_to(d):  # the home directory, or above it (/ included)
        raise InitRefused(f"wb init takes a project's own directory, not {d}: make one (e.g. ~/projects/<name>)")
    d.mkdir(parents=True, exist_ok=True)
    try:
        inside = str(gitops.toplevel(d))
    except gitops.NotARepo:
        inside = ""
    except gitops.GitError as e:  # a repo git refuses (dubious ownership) is no place to git init
        raise InitRefused(f"{d}: {str(e).split(': ', 1)[-1]}") from None
    if inside and Path(inside) != d and Path.home().resolve().is_relative_to(inside):
        # a home kept as a git repo (dotfiles, `git init` in ~) is no project: a repo of its own
        # nested in it is. Refused, wb try could never run there and the advice didn't apply (#684)
        inside = ""
    if inside and Path(inside) != d:
        raise InitRefused(f"{d} is inside the git repo {inside}; init the project in a directory of its own, "
                          "outside that repo")
    if not _identity(d):
        raise InitRefused("git has no user.name/user.email: the user's identity signs the commits "
                          "(git config --global user.name/user.email)")
    did, note = [], ""
    if not inside:
        gitops.git(d, "init", "-q")  # on the user's init.defaultBranch
        did.append("git repo on " + (gitops.git(d, "symbolic-ref", "--short", "HEAD",
                                                check=False).strip() or "its default branch"))
    has_commits = bool(gitops.git(d, "rev-parse", "--verify", "-q", "HEAD", check=False).strip())
    # HEAD's and the index's CLAUDE.md and AGENTS.md before anything changes: the commit below
    # holds only what wb init made, built from these (#931)
    head, index = (_md_entries(d, "ls-tree", "HEAD"), _md_entries(d, "ls-files", "-s")) \
        if has_commits else ({}, {})
    moved = False  # AGENTS.md's file became CLAUDE.md
    if not has_commits:  # before anything is changed: a run after the fix starts clean
        secrets, vendored = _unfit_for_commit(d)
        if secrets or vendored:
            raise InitRefused(f"not committing {d} as it is: "
                + (f"these look like secrets, which never go in git: {', '.join(secrets[:10])}"
                   + (f" (+{len(secrets) - 10})" if len(secrets) > 10 else "") + "; " if secrets else "")
                + (f"these are installed or generated: {', '.join(vendored[:10])}; " if vendored else "")
                + f"add them to {d / '.gitignore'} (or remove them) and run wb init again")
    claude, agents = d / "CLAUDE.md", d / "AGENTS.md"
    if claude.is_symlink() and agents.is_file() and not agents.is_symlink() \
            and claude.resolve() == agents.resolve():
        # CLAUDE.md -> AGENTS.md, the reverse convention: swap them. Comparing the two names'
        # text once deleted AGENTS.md, the only copy (the audit)
        claude.unlink()
        agents.rename(claude)
        agents.symlink_to("CLAUDE.md")
        did.append("AGENTS.md moved to CLAUDE.md, which it now links to")
        moved = True
    if agents.is_file() and not agents.is_symlink() and not claude.exists():
        agents.rename(claude)  # the project's instructions live in CLAUDE.md, AGENTS.md points at it
        did.append("AGENTS.md moved to CLAUDE.md")
        moved = True
    if claude.is_file() and agents.is_file() and not agents.is_symlink():
        if not os.path.samefile(claude, agents) and agents.read_bytes() == claude.read_bytes():
            agents.unlink()
        else:
            note = "AGENTS.md and CLAUDE.md differ: merge them into CLAUDE.md, delete AGENTS.md, and run wb init again"
    local = _local_claude_md(d, ("CLAUDE.md",))  # kept out of git: a link to it would dangle in every clone
    if claude.is_file() and not local and not agents.exists() and not agents.is_symlink():
        agents.symlink_to("CLAUDE.md")
        did.append("AGENTS.md → CLAUDE.md")
    if not has_commits:
        gitops.git(d, "add", "-A")  # the agents work from commits: the project as it is now
        n = len(gitops.git(d, "diff", "--cached", "--name-only", "-z").split("\0")) - 1
        # signed as accept's are, or unsigned for wb try: a locked key hung it (#1226). No hooks,
        # as no commit of wb's runs them: a global core.hooksPath's commit-msg policy failed wb
        # try on every retry, and a hook reading /dev/tty could hang it (#1254, 2026-11-24)
        try:
            gitops.commit(d, *gitops.NO_HOOKS, "commit", "-q", "--allow-empty", "-m",
                          "Initial commit", sign=sign)
        except gitops.GitError as e:  # left staged: wb init again, once unlocked, commits it
            raise InitRefused(f"{d}: {e}") from None
        did.append(f"initial commit of the {n} file(s) here (git show --stat to check)" if n
                   else "initial commit")
    elif any("AGENTS.md" in x for x in did) or not local and "AGENTS.md" not in head \
            and agents.is_symlink() and os.readlink(agents) == "CLAUDE.md":
        # or the link an earlier run made and couldn't commit: a key that needed unlocking, which
        # "or --no-sign" sends back here (#1226)
        did.append(_commit_link(d, head, index, moved, sign))
    return d, did, note


def _md_entries(d: Path, *ls) -> dict:
    """{path: (mode, blob)} for CLAUDE.md and AGENTS.md from ``git ls-tree HEAD`` or ``git
    ls-files -s`` (the index): the two lines differ only in what sits between mode and hash."""
    out = {}
    for line in gitops.git(d, *ls, "-z", "--", "CLAUDE.md", "AGENTS.md").split("\0"):
        if "\t" in line:
            meta, path = line.split("\t", 1)
            f = meta.split()
            out[path] = (f[0], f[1] if ls[0] == "ls-files" else f[2])
    return out


def _commit_link(d: Path, head: dict, index: dict, moved: bool, sign: bool = True) -> str:
    """Commit what wb init made in a repo with commits, and nothing of the user's: the AGENTS.md
    link and, when AGENTS.md's file moved to CLAUDE.md, the committed text under its new name.
    `git add -A -- CLAUDE.md AGENTS.md` and a path-limited commit took CLAUDE.md's working copy
    into "chore: AGENTS.md links to CLAUDE.md" and dropped whatever of it was staged (#931, the
    outside review of 1.90.24), so the commit is built in a scratch index from HEAD and the
    user's index and working tree keep their bytes. A path whose index already differed from
    HEAD (a staged change of theirs), or a link whose CLAUDE.md isn't committed, is left to them."""
    import tempfile
    if moved and _local_claude_md(d, ("CLAUDE.md",)):
        # a committed AGENTS.md moved to a gitignored CLAUDE.md, which gets no link: the commit
        # held a link the worktree lacked and force-tracked the CLAUDE.md that is never to be
        # committed (the review of #931). Git sees AGENTS.md deleted: the user's call
        return ("not committed: CLAUDE.md is gitignored, so AGENTS.md's move to it is yours to "
                "commit" if "AGENTS.md" in head else "nothing to commit: CLAUDE.md is gitignored")
    with tempfile.TemporaryDirectory(prefix="wb-init-") as tmp:
        (link := Path(tmp, "link")).write_text("CLAUDE.md")
        agents = d / "AGENTS.md"
        new = {"AGENTS.md": ("120000", gitops.git(d, "hash-object", "-w", "--no-filters",
                                                  str(link)).strip())} \
            if agents.is_symlink() and os.readlink(agents) == "CLAUDE.md" else {}  # only what is there
        if moved and head.get("AGENTS.md", ("",))[0].startswith("100"):
            new["CLAUDE.md"] = head["AGENTS.md"]  # its committed text: unstaged edits stay unstaged
        changed = {p: e for p, e in new.items() if head.get(p) != e}
        if not changed:
            return "already committed"
        if what := gitops.under_way(d):  # its commit is the user's (the review of #931)
            return (f"not committed: {what} is under way here, so commit "
                    + " and ".join(sorted(changed)) + " yourself once it is done")
        if (moved and "CLAUDE.md" not in new) or any(index.get(p) != head.get(p) for p in changed) \
                or not {**head, **changed}.get("CLAUDE.md", ("",))[0].startswith("100"):
            return ("not committed: CLAUDE.md or AGENTS.md has changes of yours (staged, or not "
                    "committed yet), so commit them yourself")
        env = {"GIT_INDEX_FILE": str(Path(tmp, "index"))}
        gitops.git(d, "read-tree", "HEAD", env=env)
        for p, (mode, blob) in changed.items():
            gitops.git(d, "update-index", "--add", "--cacheinfo", f"{mode},{blob},{p}", env=env)
        # no hooks: one with a scratch GIT_INDEX_FILE (lint-staged's stash) could rewrite the tree
        try:  # signed as wb accept signs: no prompt to wait on (#1226)
            gitops.commit(d, *gitops.NO_HOOKS, "commit", "-q", "-m",
                          "chore: AGENTS.md links to CLAUDE.md", sign=sign, env=env)
        except gitops.GitError as e:  # the link stays in the working tree, for wb init again
            return str(e)
    for p, (mode, blob) in changed.items():  # their index matched HEAD here: now the new HEAD
        gitops.git(d, "update-index", "--add", "--cacheinfo", f"{mode},{blob},{p}")
    return "committed"


# The operator's log's directory (console.py, 2026-12-06; a machine's own on a network home,
# store.machine_dir): every wb command may append a line there, a host woken by one calls wb
# again, and that call logs, a loop. Never watched (EVENT_SKIP), and its own making by the first
# line is no news either (_news).
LOG_DIRS = ("logs", "machines/*/logs")
# What `wb events` reports: the state, not the work (worktrees) or the noise. rules/ (the agents'
# config layers and shims) is nothing the mod reads; each closed task is skipped too (cmd_events):
# a thousand finished tasks were 4,000 inotify watches per Claude session, or a rescan of them
# four times a second without inotify (the 2026-11-16 audit).
EVENT_SKIP = ("tasks/*/worktree", "tasks/*/tree", "tasks/*/rounds", "rules", "imports", "images", "audio",
              "videos",  # wb video's outputs: its engine.log grows for minutes, a wake each write (#1652, 2026-11-28)
              "archive", "chat/audio",  # chat/audio: the takes copied for the page (#397)  # clones (tree/: one nested for a sibling further up, #261), outputs
              # and the scratch clones and indexes (the base check, verify, shot, bench, a
              # submodule fill, a merge): one with a copied node_modules took a wb events from 2
              # watched directories to 605, and each write there woke the mod (#373, the audit
              # of 1.6); and the bench's (`wb bench add`'s .base-/.check- clones, a run's
              # replays): 1,209 of 1,211 watches were there (#439)
              "bench/.?*", "bench/runs",
              # the web chat's uploads (one directory each, kept ARCHIVE_DAYS) and each bench case's
              # hidden tests: nothing the mod acts on is written there, and each upload's rename
              # woke it for nothing (#842)
              "chat/uploads", "bench/cases",
              *LOG_DIRS,
              *(SCRATCH := (".?*", "wb-index-*", "wb-merge-*")))  # .?*: not "." (the home itself)
QUIET = (".lock", ".tmp", "runner.log")


def _scratch(rel: str) -> bool:
    """Whether a path under the state directory is in a scratch clone or index (SCRATCH)."""
    top = rel.split("/")[0]
    return any(fnmatch.fnmatch(top, pat) for pat in SCRATCH)


def _news(paths, home: Path) -> set[str]:
    """What `wb events` says of a wake's changed paths, below ``home``: not the noise (QUIET,
    dotfiles, the scratch clones), nor the operator's log's directory being made."""
    return {rel for p in paths
            if not p.name.endswith(QUIET) and not p.name.startswith(".")
            and not _scratch(rel := str(p.relative_to(home)))
            and not any(fnmatch.fnmatch(rel, pat) for pat in LOG_DIRS)}


def cmd_events(a):
    """One JSON line the moment workbench's state changes: what the mod listens to instead of
    polling. The first line is {"hello": pid}; it ends when the process that started it does."""
    home = store.home()
    (home / "tasks").mkdir(parents=True, exist_ok=True)
    chat.chat_dir()
    parent = os.getppid()
    # its start too: the mod records both in chat/listener.json, so a recycled pid isn't a listener (#532)
    # and its parent's, the Claude Code process: the mod claims tasks for it (wb adopt, #687)
    # and this machine, which the mod records beside its pids: on a shared state directory a pid
    # of another machine's is never read as gone here (#922)
    print(json.dumps({"hello": os.getpid(), "start": models._started(os.getpid()),
                      "parent": parent, "parent_start": models._started(parent),
                      "machine": store.machine()}), flush=True)
    # accepted and discarded are final and names aren't reused; tasks/ itself stays watched, so a
    # new task is picked up, and one that closes while this runs simply stays watched
    closed = tuple(f"tasks/{t.name}" for t in store.all_tasks() if t.status.get("phase") in store.CLOSED)
    reaped = time.time()
    with Watcher(home, recursive=True, skip=EVENT_SKIP + closed) as w:
        while os.getppid() == parent:
            changed = _news(w.wait(10), home)
            if time.time() - reaped > 60:  # a runner that died silently: its failed notice
                reaped = time.time()       # wakes the mod like any other (reap)
                for t in store.all_tasks():
                    if t.status.get("phase") in LIVE:
                        reap(t)
            if changed:
                try:
                    print(json.dumps({"changed": sorted(changed)}), flush=True)
                except BrokenPipeError:
                    console.detail("wb", "events: its reader is gone, so it ends", parent=parent)
                    return
        console.detail("wb", "events: the process that started it is gone, so it ends", parent=parent)


def cmd_top(a):
    """A live feed of the machine: GPUs, running tasks, the rack of models, the GPU's queue."""
    from . import top
    # a finite, sane interval: inf printed `"every": Infinity` (not JSON) and then overflowed
    # time.sleep, and 1e-6 spun a core re-reading every task's files (#611)
    if a.every is not None and not TOP_EVERY[0] <= a.every <= TOP_EVERY[1]:
        die(f"--every takes seconds from {TOP_EVERY[0]:g} to {TOP_EVERY[1]:g}")
    top.main(every=a.every, as_json=a.json)


TOP_EVERY = (0.2, 3600)  # wb top --every's range, in seconds (NaN and inf fail the comparison)


def _chat_started() -> str:
    """Who started the chat `wb server on` just brought up: the service, or wb's own server."""
    rec = store.read_json(chat.chat_dir() / "serve.pid", None) or {}
    if isinstance(rec, dict) and rec.get("pid") and chat._alive(rec["pid"], rec.get("start")):
        return f"pid {rec['pid']}, {chat.chat_dir() / 'serve.log'}"
    return chat.service_name()


def _chat_link_shown(url: str) -> str:
    """The link `wb server on` prints: whole at the user's terminal, without its token to a model's
    shell (#1707, 2026-12-03). The token is the user's key to the web app, never an orchestrator's;
    the hosts' panes show the whole link (their own `wb server url --json`, no tool call). Refusing
    `wb server on` instead left an orchestrator unable to turn the chat on when `wb chat listen` said
    it was off (the review of fence-1707). The web's own child (the Console's Start, 2026-12-06)
    gets no key either: its last line is the page's answer (`said`), which a delegate's client reads
    too, and the page it answers already holds the link."""
    if "#" in url and store.web_child():
        return url.split("#", 1)[0]
    if not store.under_model() or "#" not in url:
        return url
    return url.split("#", 1)[0] + " (its key is the user's: the link in the pane, or `wb server url` in their terminal)"


def _chat_writer() -> dict:
    """The Claude Code session writing a `wb chat reply`, as task.json records it (`session`,
    `claude_pid`, `claude_start`, `claude_machine`): the user's answer to the row is that
    session's, which its mod takes even while another session listens. With one listener for
    all, the answer to session B's report reached A, which leaves B's tasks alone (#1096,
    2026-11-23). An OpenCode driver's (#1319): its `opencode_session`, which the plugin's
    owed-reply check reads (`chat.owed`), beside the `driver` {tool, model?} chat.send stamps on
    every row of Claude's (`chat.writer_driver`, #1366); no `session`, which the Claude Code mod
    would hand to a session it can't judge. Empty outside either."""
    if (oc := store.opencode_session()) and not os.environ.get("CLAUDE_PID", "").isdigit():
        return {"opencode_session": oc}
    out = {"session": os.environ.get("CLAUDE_CODE_SESSION_ID", "")}
    if (pid := os.environ.get("CLAUDE_PID", "")).isdigit():
        out.update(claude_pid=int(pid), claude_start=models._started(int(pid)), claude_machine=store.machine())
    return {k: v for k, v in out.items() if v}


def chat_theme(name: str | None) -> None:
    """`wb server theme [opencode-dark|claude-light|claude-dark]`: say the web app's theme, or set it
    for every device (chat.json `theme`, #1719); an open page takes it with no reload."""
    if name is not None:
        if name not in chat.THEMES:
            die(f"wb server theme {name}: one of {', '.join(chat.THEMES)}")
        try:
            chat.set_theme(name)
        except chat.ConfigError as e:
            die(str(e))
    now = chat.theme()
    print(f"web app theme: {chat.THEMES[now]['label']}" + (" (default)" if now == chat.THEME_DEFAULT else ""))


def chat_answers(on: str | None) -> None:
    """`wb server answers [on|off]`: say whether the web app answers prompts, or set it (chat.json
    `answers`, off by default, #1708): on, each permission ask and question of an OpenCode
    conversation the chat knows, and each permission prompt of a Claude Code session at its terminal
    (#1712), is a card there too, first answer wins. A model may turn it on: only the user's key
    answers a card (the server's mark on the answer, chat.answer_sig)."""
    if on is not None:
        try:
            chat.set_answers(on == "on")
        except chat.ConfigError as e:
            die(str(e))
    print("answering prompts from the web app: " + ("on" if chat.answers_on() else "off (default)"))


# The mirror (#1706) puts the terminal's answers on the user's phone and pushes nothing: the user's
# to turn on, in Settings or their own terminal, never a model's (as a delegate's token, #1724).
MIRROR_REFUSED = ("wb server mirror on|off: the user's switch, in the web app's Settings (Web app) or their "
                  "own terminal")


def chat_mirror(a) -> None:
    """`wb server mirror [on|off]`: say whether the hosts mirror each turn's answer into the chat, or
    set it (chat.json `mirror`, off by default, #1706; refused in a model's shell). `wb chat mirror
    --text <answer> --after <bytes> [--turn <id>] [--thread <id>] [--driver claude]`: the hosts'
    post of one turn's answer (chat.mirror), `mirrored <id>` or why not (`off`, `empty`, `replied`:
    the turn wrote into its conversation already)."""
    if a.text is not None:
        if a.id is not None or a.after is None:
            die("wb chat mirror --text <answer> --after <bytes> [--turn <id>] [--thread <id>]")
        if store.caller_kind() == "agent":
            die("wb chat mirror: the hosts', never an agent's")
        got = chat.mirror(a.text, a.after, a.turn or "", a.thread, **_chat_writer(),
                          **({} if chat.writer_driver() or not a.driver else {"driver": {"tool": a.driver}}))
        print(f"mirrored {got['id']}" if isinstance(got, dict) else got)
        return
    if a.id is not None:
        if store.under_model():
            die(MIRROR_REFUSED)
        try:
            chat.set_mirror(a.id == "on")
        except chat.ConfigError as e:
            die(str(e))
    print("each turn's answer mirrored into the web chat: " + ("on" if chat.mirror_on() else "off (default)"))


def chat_ask(a) -> None:
    """`wb chat ask`, the OpenCode plugin's (#1708) and the Claude Code mod's (#1712): `--ask
    permission|question --tool <t> --text <what> [--questions <json>] --pid <its server>` as the
    asking conversation's session posts a card and prints its id (`off` while the web's answers are
    off: nothing written); the mod's, a permission, names its Claude Code (`--pid`) and session
    (`--session`); `--wait=<id>` waits up to chat.ASK_WAIT_S for the web's answer (the mod's hook:
    once, reject, answer (a headless question's, #1806), settled, off or waiting, chat.ask_wait); `--answer-of=<id>` looks once (the
    OpenCode plugin's, #1776: the signed answer as JSON, `none` or `settled`, chat.ask_answered);
    `--done <id> --ended web|terminal|cancelled|refused [--reply once|reject|answer]` settles one. `wb chat ask list`:
    the cards not settled, one JSON line each. Never an agent's. `--headless`: the mod's hook in a
    Claude Code live in tmux (WB_HEADLESS, #1710; chat_ask_headless)."""
    if a.id == "list":
        for c in chat.asks_open():
            print(json.dumps(c))
        return
    if a.id is not None or a.verdict is not None:
        die("wb chat ask: list, or flags only")
    if store.caller_kind() == "agent":
        die("wb chat ask: a driver's, never an agent's")
    if a.headless:
        return chat_ask_headless(a)
    oc = store.opencode_session()
    driver = "opencode" if oc and not a.session else "claude"  # the mod names its session (#1712)
    if a.wait:
        try:
            print(chat.ask_wait(a.wait))
        except KeyError:
            die(f"wb chat ask --wait: no ask {a.wait[:64]}")
        return
    if a.answer_of:
        try:
            got = chat.ask_answered(a.answer_of)
        except KeyError:
            die(f"wb chat ask --answer-of: no ask {a.answer_of[:64]}")
        print(got if isinstance(got, str) else json.dumps(got))
        return
    if a.done:
        if a.ended not in chat.ASK_HOW or (a.reply and a.reply not in (*chat.ASK_REPLIES, "answer")):
            die(f"wb chat ask --done <id> --ended {'|'.join(chat.ASK_HOW)} [--reply once|reject|answer]")
        if not chat.ask_settle(a.done, a.ended, a.reply):
            die(f"wb chat ask --done: no ask {a.done}")
        print("settled", a.done)
        return
    if a.ask_kind not in chat.ASK_KINDS or not a.tool:
        die("wb chat ask needs --ask permission|question and --tool")
    if not a.pid or a.pid not in store._lineage():
        die(f"wb chat ask: --pid {a.pid or '?'} isn't a process this wb runs under")
    session = a.session or oc or os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    if not session:
        die("wb chat ask: a driver's, as its session (the OpenCode plugin's, or the mod's --session)")
    try:
        qs = json.loads(a.questions) if a.questions else None
        row = chat.ask_open(a.ask_kind, a.tool, a.text or "", session, a.pid, qs, a.thread, driver)
    except ValueError as e:
        die(f"wb chat ask: {e}")
    print(row["id"] if row else "off")


def chat_ask_headless(a) -> None:
    """`wb chat ask --headless`, the mod's PermissionRequest hook in a headless conversation's
    Claude Code live in tmux (#1710; WB_HEADLESS, headless.caller_thread): `--tool <t> --text <what>
    [--questions <json>] --pid <Claude Code> --session <id>` posts the ask's card and its thread's
    row (permit.hook_open) and prints its id, or with the web's answers off the deny, JSON;
    `--wait=<id>` waits a step (chat.ASK_WAIT_S, never past its permit.ASK_WAIT deadline) and prints
    `waiting` or the decision, JSON (permit.hook_step: unanswered at the deadline, a deny)."""
    from . import permit
    t = _headless_caller()
    if not t or not t.get("thread"):
        die("wb chat ask --headless: a headless conversation's own (WB_HEADLESS)")
    if a.wait:
        try:
            got = permit.hook_step(a.wait, t)
        except KeyError:
            die(f"wb chat ask --headless --wait: no ask {a.wait[:64]} of {t['thread']}")
        print("waiting" if got is None else json.dumps(got))
        return
    if not a.tool:
        die("wb chat ask --headless needs --tool")
    if not a.pid or a.pid not in store._lineage():
        die(f"wb chat ask: --pid {a.pid or '?'} isn't a process this wb runs under")
    print(permit.hook_open(t, a.tool, a.text or "", a.questions, a.pid, a.session or ""))


# The web app's New chat (#1713): a conversation started from the page runs headless at the
# user's cost, so only the user turns it on, as only the user lets a token dispatch (#1710)
NEWCHAT_REFUSED = ("wb server newchat on: only the user turns New chat on, in the web app's Settings "
                   "(Web app) or their own terminal")


def chat_newchat(value: str | None) -> None:
    """`wb server newchat [on|off]`: say whether the web app offers New chat, or turn it on or off for
    every device (chat.json `new_chat`, #1713); on is refused in a model's shell (NEWCHAT_REFUSED)."""
    if value is not None:
        if value not in ("on", "off"):
            die(f"wb server newchat {value}: on or off")
        if value == "on" and store.under_model():
            die(NEWCHAT_REFUSED)
        try:
            chat.set_new_chat(value == "on")
        except chat.ConfigError as e:
            die(str(e))
    print("web app New chat: " + ("on" if chat.new_chat_on() else "off (default)"))


def chat_lang(code: str | None) -> None:
    """`wb server lang [auto|<code>]`: say the web app's language, or set it for every device
    (chat.json `lang`): `auto` (the default) is each browser's own, else English; a code needs a
    catalog (docs/translations.md). An open page loads again in it. With none installed (none
    ships: the owner, 2026-12-04) there is nothing to choose, and it says how to add one."""
    if chat.langs() == ["en"]:
        say = f"no translations installed: {chat.LANG_HOWTO}"
        if code not in (None, chat.LANG_DEFAULT):
            die(f"wb server lang {code}: {say}")
        print(say)
        return
    if code is not None:
        try:
            chat.set_lang(code)
        except ValueError as e:
            die(f"wb server lang {e}")
        except chat.ConfigError as e:
            die(str(e))
    now = chat.lang()
    print("web app language: " + ("auto, the browser's own (default)" if now == chat.LANG_DEFAULT
                                  else f"{chat.LANGS[now]} ({now})"))


# Settings' Restart the web app (2026-12-04): seconds its detached restart waits, so the click's
# answer (and the rows read after it) reaches the page before the server goes
RESTART_DELAY = 3
RESTART_SOON = "restarting the web app: the page reconnects by itself in a few seconds"
# The Console's Stop, Start and Start at boot (the owner, 2026-12-06; the design's section 4), as
# the web's own child answers them. Stop is the switch alone: the server that answers for the page
# stays up, so Start can be pressed there (until then `wb server off` from the page stopped wb's own
# server, and the page with it, which is why Settings had no Off). Start never says the link: its
# fragment is the user's key, and this line is the page's answer, which a delegate's client reads too
STOPPED_HERE = ("web app stopped: no conversation hears from it and its link left the pane; this page "
                "stays up, and Start turns it on again")
STARTED_HERE = "web app started: conversations hear from it again, and its link is back in the pane"
# Start at boot from the page: chat.json's `boot` is written at the click (the row reads back, and
# its change is logged, by the web); the service manager's part is detached and delayed as the
# restart is, since install_service stops the server wb started and restarts a unit whose drop-in
# changed, each of which killed the child mid-command and left the click unanswered
BOOT_SOON = {"on": "start at boot is being set up: the log says how it went, and this page reconnects by itself "
                   "if the web app restarts",
             "off": "start at boot is being turned off: the web app stays up now, and the log says how it went"}
SWITCH_DOES = {"on": "starts", "off": "stops"}  # the switch in the Console's words, for its refusals
# Restart pressed after Stop, where wb runs its own server (the review, 2026-12-06): see _restart_ends_it
RESTART_STOPPED = "the web app is stopped: Start it, then Restart"
BOOT_STOPPED = ("the web app is stopped: Start it, then set Start at boot (its service is installed only "
                "while the web app is on)")

# Who asked for this wb, when nobody typed it: the page's click detaches the restart, Start at boot
# and the update (_detached_wb), each without WB_ACTOR, so every line they wrote and their own
# record said `by=terminal`, and a delegate's name was on the click's line alone (the review,
# 2026-12-06). The click hands its asker on in the hidden `wb --asked-by web|web:<name> …` (main
# takes it: _asker); _ran_by answers it. It names who, for the log: no gate reads it.
_ASKED: list[str] = []
ASKED_BY = "--asked-by"


def _asker_arg(v: str) -> str:
    """--asked-by's value: `web`, or `web:<name>` for a token that speaks for the user."""
    head, colon, name = v.partition(":")
    if head != "web" or colon and not chat.AGENT_NAME.fullmatch(name):
        raise argparse.ArgumentTypeError(f"{v!r}: web, or web:<a token's name>")
    return v


def _asker(a) -> None:
    """Take --asked-by for the calls a click detaches (the restart, Start at boot, the update and
    the calls those start), and for no other command: a line's `by` is never a word someone typed
    after `wb status`. main empties _ASKED before each command."""
    who = getattr(a, "asked_by", None)
    if who is None:
        return
    if not (a.cmd == "update" or a.cmd in ("server", "chat") and a.action in ("restart", "boot")):
        die(f"{ASKED_BY} goes with the calls the web app's page detaches (wb server restart, wb server boot, wb update)")
    _ASKED[:] = [who]


def _asked() -> list[str]:
    """The words that hand this wb's asker on to a wb it starts: [] when somebody typed this one."""
    who = _ran_by()
    return [ASKED_BY, who] if who.partition(":")[0] == "web" else []


def _detached_wb(*argv: str) -> None:
    """A wb the web's own child starts to outlive its click (the restart, Start at boot, the
    update): in its own scope (detach), its output nowhere, since its outcome is in the operator's
    log (console.py; until 2026-12-06 a failed restart from the page left no line anywhere). Never
    WB_ACTOR: the server it starts when wb runs its own would keep `web` for good, and every child it
    starts unlabelled would read as Settings' (the review, 2026-12-04); who asked goes in its first
    words instead (_ASKED), ahead of the command, whose last words tests and readers know."""
    detach([sys.executable, str(PKG_ROOT / "bin/wb"), *_asked(), *argv], stdout=subprocess.DEVNULL,
           stderr=subprocess.DEVNULL, env={k: v for k, v in os.environ.items() if k != "WB_ACTOR"})


def _restart_ends_it() -> bool:
    """Whether a restart now would stop the web app's server for good: the switch off, and the
    server the one wb started (serve.pid's, alive). The Console's Stop made that state (it leaves
    wb's own server up for the page): chat.restart stops that server first, beside a running unit
    too, then ensure, the switch off, started none, and the page was gone with its Start (the
    review, 2026-12-06). Read without touching anything, as chat.restart reads it; a server the
    unit alone runs is the unit's to restart, and comes back whatever the switch says."""
    if chat.is_on():
        return False
    rec = store.read_json(chat.chat_dir() / "serve.pid", None) or {}
    pid = rec.get("pid") if isinstance(rec, dict) else None
    return bool(pid and chat._valid_port(rec.get("port")) and chat._alive(pid, rec.get("start"))
                and models.runs(int(pid), "chat", "serve"))


def _owners_alone(command: str, never: str, what: str, only: str) -> None:
    """The refusals `wb server restart` has (an agent's shell; a headless conversation or a
    scheduled run, where nobody can say yes: user_decides), for Stop, Start and the page's Update,
    which are the owner's alone besides (the Console's design, 2026-12-06): never a token that
    speaks for them (`via`), which may press any other Settings row. ``never``, ``what`` and
    ``only`` are the three refusals' words for what ``command`` does."""
    if store.caller_kind() == "agent":
        die(f"{command}: an agent's shell never {never}")
    if refused := user_decides(what, command):
        die(refused)
    if store.web_child() and (name := store.web_via()):
        die(f"{command}: only the user {only}, never a token that speaks for them ({name})")


# A sandboxed conversation (Phase 4, 2026-12-07; PLAN 4.1): a headless OpenCode thread whose roster
# rows carry `profile`, its agent in an empty lane with one Emacs's tools. Its words are the user's
# and the web chat's alone: an unsandboxed model with a shell (a driver, an agent) that read them
# would undo the lane. So every `wb` command leaves it out, whoever runs it (a terminal user has the
# page, and no caller kind is there to get wrong): the chat's log, pending and owed, the thread
# list, wb status's line; and none writes into it, stops it or takes it over (attach, reply, mirror,
# notice, claim, ack, interrupt, a turn's end, a host's report or registration, a token's loan):
# the page and the commander, through the API, are its controls. Its backing task lives under
# sandbox/, never tasks/, named sb_<hex>, which store.NAME_RE refuses: no task command finds it,
# and a GPU lease it holds reads store.SANDBOX_HOLDER, never its thread or profile.
SANDBOX_REFUSED = "{what} is a sandboxed conversation{s}: the web chat's alone, never a terminal's or a driver's"


def _sandbox_ids() -> set[str]:
    """Every sandboxed conversation's id (chat.sandbox_ids: the roster's `profile`, chat.sandboxed)."""
    return set(chat.sandbox_ids())


_holder = store.holder_name  # a GPU holder's task as wb prints it: a sandboxed one by what it is


def _sandbox_refuse(cmd: str, threads=(), ids=()) -> None:
    """Dies when one of ``threads``, or the conversation one of messages ``ids`` went to, is
    sandboxed (SANDBOX_REFUSED)."""
    if not (sb := _sandbox_ids()):
        return
    for tid in threads:
        if tid and tid in sb:
            die(f"{cmd}: {SANDBOX_REFUSED.format(what=tid[:80], s='')}")
    for i in ids:
        if isinstance(i, str) and i and (m := chat.inbound_at(i)) and chat.row_thread(m) in sb:
            die(f"{cmd}: " + SANDBOX_REFUSED.format(what=f"message {i[:64]}", s="'s"))


def cmd_chat(a):
    """The web chat: the user's side door to Claude while away from the terminal; `wb server`'s
    verbs (cmd_server) and the old `wb chat <server verb>` forms run here too."""
    if a.more and a.action not in ("listen", "ended"):
        die(f"wb {a.cmd} {a.action}: too many arguments")
    # the hosts' verbs that write into a conversation or take a message of one, and a loan (above)
    if a.action in ("reply", "mirror", "notice", "claim", "ack", "ended", "owed", "interrupt") \
            or (a.action == "token" and a.id == "lend"):
        _sandbox_refuse(f"wb chat {a.action}", (getattr(a, "thread", None),),
                        [*(getattr(a, "to", None) or ()),
                         *((a.id, a.verdict, *a.more) if a.action in ("claim", "ack", "ended") else ())])
    if a.action == "lang":  # the web app's language: Settings' Language row runs this
        if a.verdict is not None:
            die("wb server lang: one language at most")
        return chat_lang(a.id)
    if a.action == "theme":  # the web app's theme (#1719): Settings' Theme row runs this
        if a.verdict is not None:
            die("wb server theme: one theme at most")
        return chat_theme(a.id)
    if a.action == "newchat":  # the web app's New chat (#1713): Settings' New chat row runs this
        if a.verdict is not None:
            die("wb server newchat: on or off")
        return chat_newchat(a.id)
    if a.action == "answers":  # OpenCode's prompts answered from the web (#1708): Settings' row runs this
        if a.verdict is not None or a.id not in (None, "on", "off"):
            die("wb server answers [on|off]")
        return chat_answers(a.id)
    if a.action == "ask":  # the OpenCode plugin's cards (#1708)
        return chat_ask(a)
    if a.action == "mirror":  # each turn's answer in the chat (#1706): Settings' row, and the hosts' post
        if a.verdict is not None or a.id not in (None, "on", "off"):
            die("wb server mirror [on|off]")
        return chat_mirror(a)
    if a.action == "restart":  # after wb update (2026-12-04, the owner: "make a wb chat restart command")
        if a.id is not None or a.verdict is not None:
            die("wb server restart: no arguments")
        if store.caller_kind() == "agent":  # its restart would cut the user's page mid-use
            die("wb server restart: an agent's shell never restarts the user's web app")
        # a headless conversation or a scheduled run, as Settings' web-restart refuses there: another
        # agent's dispatched request restarted the user's web app, cutting off its own conversation
        # (the review, 2026-12-04)
        if refused := user_decides("the web app restarts", "wb server restart"):
            die(refused)
        delay = getattr(a, "delay", None)
        if delay is None and store.web_child():
            # Settings' Restart the web app (2026-12-04, the owner): run here, the server this child
            # answers for went down mid-request (a unit's restart kills its whole cgroup, this child
            # too), so the click never heard back. Detached, in its own scope, it waits RESTART_DELAY
            # for the click's answer to reach the page; the page reconnects by itself. What it would
            # refuse (a server run by hand, the switch off) is said here, as nothing hears it there
            if why := chat.restart_refused():
                die(f"wb server restart: {why}")
            if _restart_ends_it():
                die(f"wb server restart: {RESTART_STOPPED}")
            _detached_wb("server", "restart", "--delay", str(RESTART_DELAY))
            # the click's line: who asked, and when it goes. The restart's own (chat.restart, in the
            # detached call) says how it ended, as that call's record does with its refusal
            console.say("server", "restart asked", by=_ran_by(), in_s=RESTART_DELAY)
            print(RESTART_SOON)
            return
        if delay:
            time.sleep(delay)
        if _restart_ends_it():  # Stop pressed since the click, or `wb server restart` typed after it
            die(f"wb server restart: {RESTART_STOPPED if _asked() else chat.RESTART_OFF}")
        ok, said = chat.restart()
        if not ok:
            die(f"wb server restart: {said}")
        print(said)
        return
    if a.action in ("on", "off"):  # the switch, the Console's Start and Stop: restart's refusals, and the owner's alone
        does = SWITCH_DOES[a.action]
        _owners_alone(f"wb server {a.action}", f"{does} the user's web app", f"the web app {does}", f"{does} their web app")
    asked = a.port
    if a.boot and (a.action != "on" or store.under_model()):
        die(BOOT_REFUSED if a.action == "on" else "--boot goes with wb server on")
    if a.action == "on" and a.id is not None:  # wb server on <port>: the user's from now on (#1616)
        try:
            asked = int(a.id)
        except ValueError:
            die(f"wb server on {a.id}: a port number, as `wb server on 8090`")
    if a.action == "on" and asked is not None and not 1 <= asked <= 65535:  # serve's 0: any free one
        die(f"port {asked}: a number from 1 to 65535")
    if a.port is None:  # named: that port; else the running server's, else the user's (#349, #1616)
        a.port = chat.chosen_port() if a.action == "serve" else chat.port()
    if a.action == "serve":
        try:
            chat.serve(a.port, say=lambda m: print(m, flush=True))
        except chat.ConfigError as e:  # 78 (EX_CONFIG): wb-chat.service stops, no retry fixes it
            die(str(e), 78)
    elif a.action == "url":  # silent but for the link: the mod reads it whole
        got = chat.ensure(a.port)  # up unless turned off: a reboot, a crash, no service (#449, #1281)
        if a.json:  # with the mirror on, the hosts post each turn's answer (#1706)
            print(json.dumps({**got, **({"mirror": True} if got.get("state") != "off" and chat.mirror_on() else {})}))
        elif not got["url"]:  # chat.json it can't follow
            die(f"wb server url: {got['why']}")
        else:
            print(got["url"])  # the token is the key: keep it private
    elif a.action == "on":  # the switch, kept: the link shows and a session listens
        # a failure puts the switch back as it was: turned on and left on when this died, the
        # pane's row read On and pinned a link that gave a 401 or nothing (#690); left off, an
        # on-by-default chat (#1281) stayed off after a port taken once
        if asked is not None and (asked != chat.port() or asked != chat.chosen_port()):
            # a port something else answers isn't kept: ensure refuses it below, as ever (#690)
            if chat.who_answers(asked) != "other":
                chat.move(asked)
            a.port = asked
        # No line of the log from here: the switch, the port kept, a server started or one that
        # would not start are each said where they happen (chat.set_on, set_port, start, ensure),
        # and this command's record says who ran it and how it ended. Said here too, one `wb server
        # on` was three lines of the same news (the review, 2026-12-06)
        was = chat.is_on()
        chat.set_on(True)
        got = chat.ensure(a.port)
        if got["state"] == "blocked" and a.port == chat.chosen_port():
            # the user's "on" is kept: something holds their port now, and the next `wb server url`
            # (the hosts' check, every minute) starts it once that is gone; the hosts show a link
            # only once it answers (#690). Put back, a port taken once (a test's stray server)
            # left it off after the port came free, and a second `wb server on` was needed (2026-11-28)
            die(f"web chat on, not up yet: {got['why']}; it comes up by itself once the port is free")
        if got["state"] not in ("up", "started"):
            chat.set_on(was)
            said, why = "left off" if not was else "not up", got["why"]
            if got["state"] == "failed" and not why.startswith(chat.service_name()):
                why = f"its server didn't start: {why} ({chat.chat_dir() / 'serve.log'})"
            die(f"web chat {said}: {why}")
        if store.web_child() and not a.boot:  # the Console's Start: one line, the page's answer, and no link in it
            print(STARTED_HERE)
            return
        link = _chat_link_shown(got["url"])  # a model's shell: no token (#1707)
        print(f"web chat on: {link}" if got["state"] == "up" else
              f"web chat on: started its server ({_chat_started()}): {link}")
        if a.boot:  # and with the machine (#1748): boot_setup's lines say what linger needs
            for said in boot_setup():
                print(said)
            return
        for why in logout_stops():  # its unit is a user service: a logout stops it (#351)
            print(f"--  {why}")
    elif a.action == "off":
        # the switch and a server stopped are said where they happen (chat.set_on, stop_started);
        # here only what those cannot know: a server that stays up after the off, and why
        chat.set_on(False)
        if store.web_child():
            # the Console's Stop (2026-12-06): the switch alone. The server this child answers for
            # is never stopped from here: stop_started took down wb's own server, and the page with
            # it, so nothing there could turn it on again
            console.say("server", "off: its server stays up for the page", by=_ran_by())
            print(STOPPED_HERE)
        elif chat.stop_started():
            print("web chat off: stopped the server it started")
        elif chat.running(a.port):
            console.say("server", "off: a server still runs", by=_ran_by(), kept_by=chat.service_name())
            print("web chat off: no link in the pane and no session listens; a server still runs "
                  f"({chat.service_name()}: {chat.service_hint('stop')} stops it)")  # #756
        else:
            print("web chat off")
    elif a.action == "reply":
        text = (a.text if a.text is not None else
                Path(a.message).read_text() if a.message and a.message != "-" else sys.stdin.read()).strip()
        if not text:
            die("the reply is empty")
        if a.error is not None:  # the hosts': a turn that failed (2026-12-05)
            try:
                chat.failed_reply(text, a.to or [], a.error, a.retry or "manual", a.resets_at, **_chat_writer(),
                                  **({"thread": a.thread} if a.thread else {}))
            except ValueError as e:
                die(f"wb chat reply --error: {e}")
            print(f"error sent to the web chat: {' '.join(a.to or [])}")
            return
        if a.retry or a.resets_at is not None:
            die("wb chat reply: --retry and --resets-at go with --error")
        # the mod's: a turn's own answer for a web message it didn't reply to, cut (#1352)
        auto = {"auto": True} if a.turn_answer else {}
        if auto:
            text = chat.turn_answer(text)
        to = a.to
        if a.if_owed:  # the OpenCode plugin's: only the messages its session still owes (#1340 F)
            if not (a.turn_answer and to):
                die("wb chat reply --if-owed goes with --turn-answer and --to")
            if not (to := chat.owed(to, store.opencode_session())):
                print("not owed: the session replied")
                return
        if to and (stopped := chat.interrupted(to)):
            # a message an interrupt settled is cancelled, not owed (the owner's report, 2026-12-05:
            # the next message's turn carried out the stopped request and replied to it); the others go
            for i in stopped:
                print(f"wb chat reply: {chat.REPLY_STOPPED.format(id=i)}", file=sys.stderr)
            if not (to := [i for i in to if i not in stopped]):
                sys.exit(1)
        try:  # what it answers (`re`, `to`): --to, else the messages this turn took (#1042)
            chat.reply(text, to, **auto, **_chat_writer(), **({"thread": a.thread} if a.thread else {}))
        except ValueError as e:
            die(f"wb chat reply: {e}")
        print("sent to the web chat" + (f": {' '.join(to)}" if a.if_owed else ""))
    elif a.action == "token":  # other agents' tokens (#1042)
        chat_token(a.id, a.verdict, a.as_user, a.repo, a.thread, a.dispatch, a.driver, a.new_under,
                   a.no_new_under, a.no_boot, a.unattended)
    elif a.action == "boot":  # always on (#1748): Settings' Start at boot runs it too
        if a.verdict is not None or a.id not in (None, "on", "off"):
            die("wb server boot [on|off]")
        if a.id is not None and store.under_model():
            die(BOOT_REFUSED)
        delay = getattr(a, "delay", None)
        if a.id is not None and delay is None and store.web_child():
            # the Console's Start at boot (2026-12-06), BOOT_SOON's why: the choice kept now, the
            # service manager's part after the click's answer has reached the page. Never while
            # stopped: boot_setup turns the web app on for its service, and On pressed after Stop
            # had the web app back three seconds later, said nowhere (the review, 2026-12-06)
            if a.id == "on" and not chat.is_on():
                die(f"wb server boot on: {BOOT_STOPPED}")
            try:
                chat._set_conf("boot", a.id == "on", "start at boot")
            except chat.ConfigError as e:
                die(str(e))
            _detached_wb("server", "boot", a.id, "--delay", str(RESTART_DELAY))
            console.say("server", f"boot {a.id} asked", by=_ran_by(), in_s=RESTART_DELAY)
            print(BOOT_SOON[a.id])
            return
        if delay:
            time.sleep(delay)
        if a.id == "on":  # boot_setup and boot_off say who asked and how it ended, for every caller
            for said in boot_setup():
                print(said)
        elif a.id == "off":
            print(boot_off())
        else:
            for good, said in boot_lines() or [(None, "the web app isn't set to start at boot (wb server boot on)")]:
                print(said)
    elif a.action == "carry-on":  # after a restart (#1748): Settings' Carry on after a restart runs it
        if a.verdict is not None or a.id not in (None, "on", "off"):
            die("wb server carry-on [on|off]")
        from . import headless
        if a.id is not None:
            try:
                chat._set_conf("resume_after_restart", a.id == "on", "carry on after a restart")
            except chat.ConfigError as e:
                die(str(e))
        print("a headless conversation a restart cut: " + ("carried on at once" if headless.carry_on()
                                                            else "carried on at the next message (default)"))
    elif a.action == "live":  # Claude live in tmux (#1748's PR 5): Settings' Live Claude conversations runs it
        if a.verdict is not None or a.id not in (None, "on", "off"):
            die("wb server live [on|off]")
        from . import headless
        if a.id is not None:
            try:
                chat._set_conf("claude_host", "tmux" if a.id == "on" else "print", "live Claude conversations")
            except chat.ConfigError as e:
                die(str(e))
        print(LIVE_ON if headless.live_on() else LIVE_OFF)
        if headless.live_on() and not headless.tmux_bin():
            print(f"--  {LIVE_NO_TMUX}")
    elif a.action == "ended":  # the mod: a turn of Claude's ended, having taken these messages (#1042)
        chat.turn_ended([i for i in (a.id, a.verdict, *a.more) if i], a.by, a.thread)
    elif a.action == "listen":  # the takes the user picks from by ear (#397), or images by eye
        clips = [c for c in (a.id, a.verdict, *a.more) if c]
        try:
            m = chat.listen(clips, (a.text or "").strip(), a.check)
        except (ValueError, OSError) as e:
            die(f"wb chat listen: {e}")
        what = "image(s)" if m.get("images") else "take(s)"
        print(f"sent {len((m.get('images') or m['audio'])['clips'])} {what} to the web chat: the user's "
              "pick comes back as a chat message")
    elif a.action == "ack":
        chat.ack(a.id, a.by or "claude", a.how, a.thread)
        if a.away:  # the OpenCode plugin's: the user's message reached the session (#1319)
            chat.went_away(a.by or "opencode")
    elif a.action == "listener":  # the OpenCode plugin's claim on the chat (#1319)
        if a.drop:
            print("dropped" if a.pid and chat.drop(a.pid) else "not this server's")
            return
        if not a.id:
            lst = chat.listener()
            print(json.dumps(lst) if lst else "none")
            return
        try:
            waiting = json.loads(a.waiting) if a.waiting else None
            ok, claim = chat.hold(a.id, a.pid or 0, a.busy, waiting=waiting)
        except ValueError as e:
            die(f"wb chat listener: {e}")
        if not ok and claim is None:  # switched off (#1480): `wb server on` turns it on
            die("the web chat is off: `wb server on` turns it on")
        if not ok:
            die(f"standing by: {story.who(chat.listener_driver(claim or {})['tool'], 'another session')} listens in "
                f"{(claim or {}).get('cwd', '?')}")
        print("listening")
    elif a.action == "thread":  # the hosts' registration of their conversation (#1702)
        chat_thread(a)
    elif a.action == "away":  # the OpenCode and Antigravity plugins': is the user away from the terminal (#1319, #1976)
        print("away" if chat.away(store.opencode_session() or store.agy_session() or a.by or "") else "here")
    elif a.action == "back":  # and back at it: they typed, or answered a dialog there
        chat.back()
        print("back")
    elif a.action == "claim":  # the mod, before it submits a message: exit 1 if another has it
        if a.id and chat.expired(a.id):  # one threshold, wb's: the page shows it unsent (#536)
            die(f"{a.id} expired: over {chat.MESSAGE_EXPIRE // 3600} hours unread, so not passed to "
                "a session; the page offers to send it again")
        try:  # a message sent to one conversation: only a caller naming it (#1704), never an older host
            if not a.id or not chat.claim(a.id, a.by or "claude", a.thread):
                die(f"{a.id} is another session's to submit")
        except chat.ClaimRefused as e:
            die(str(e))
    elif a.action == "pending":
        sb = _sandbox_ids()  # a sandboxed conversation's message is never a host's to take
        for r in chat.pending():
            if chat.row_thread(r) not in sb:
                print(json.dumps(r))
    elif a.action == "owed":  # what the caller's conversation still owes an answer (#1705)
        chat_owed(a)
    elif a.action == "interrupt":  # stop a conversation's running turn; a host's answer (2026-12-05)
        chat_interrupt(a)
    elif a.action == "control":  # a host's answer to a compaction or mode switch asked of it (2026-12-05)
        chat_control(a)
    elif a.action == "notice":  # the mod: a dialog waits in the terminal (#959, #1350)
        if a.done:  # and settled there: no push for it, and the page's line clears
            if not chat.notice_done(a.done, a.thread):
                die(f"wb chat notice --done: no notice {a.done} in the thread")
            print("answered", a.done)
            return
        if not a.tool or a.kind not in chat.KINDS:
            die("wb chat notice needs --tool, and --kind permission|plan|question|elicitation")
        # whose dialog: an OpenCode session's says so (#1319, labels from the driver)
        row = chat.notice(a.tool, a.text or "", a.kind,
                          "opencode" if store.caller_kind() == "opencode" else "", a.thread)
        print(row["id"] if row else "skipped: no chat page in use in a day, and no device with push on")
    else:  # log: never a sandboxed conversation's rows (its words are the page's alone)
        sb = _sandbox_ids()
        rows = chat.thread(keep=(lambda r: chat.row_thread(r) not in sb) if sb else None)
        for r in rows[-a.n:]:
            who = (f"agent {r['from']}" if r.get("role") == "agent"
                   else {"user": "you", "notice": "notice"}.get(r["from"], _row_writer(r)))
            files = "".join(f" [attached: {f.get('path')}]" for f in r.get("files") or [] if isinstance(f, dict))
            print(f"{time.strftime('%H:%M', time.localtime(r['ts']))} {who}: {r['text']}{files}")
        print(chat.driver_state(rows=rows)["line"])  # the page's state line, word for word (#1355)


def chat_owed(a) -> None:
    """`wb chat owed`: the web chat messages the caller's conversation (or `--thread`'s) still owes
    an answer, oldest first (chat.owed_list, #1705): its own, and those its tasks recorded, a task
    adopted from a gone session's included. One line each, then how to answer; `--json`: the list."""
    if a.thread:
        if not store.THREAD_RE.fullmatch(a.thread):
            die(f"wb chat owed: no conversation {a.thread[:80]} (wb chat thread list)")
        items = chat.owed_list(a.thread, [t for t in store.all_tasks() if t.spec.get("chat")
                                          and store.thread_of(t.spec.get("session")) == a.thread])
    else:
        items = _owed(_caller(SimpleNamespace()))
    if a.json:
        print(json.dumps(items))
        return
    if not items:
        print("nothing owed")
        return
    for o in items:
        about = (f"; its task {', '.join(o['tasks'])} is open: answer once it ends" if o["tasks"]
                 else f"; its task {', '.join(o['done'])} ended" if o["done"] else "")
        print(f"{o['id']} {chat.owed_who(o)}, {ago(o['ts'])} ago{about}: {json.dumps(o['text'], ensure_ascii=False)}")
    print("answer each with `wb chat reply --to <id> --text \"…\"`")


def chat_interrupt(a) -> None:
    """`wb chat interrupt [--thread T]`: stop the turn the listening conversation (or ``T``) is
    running, as Escape would in its terminal, its messages answered as interrupted (chat.interrupt);
    `wb chat interrupt <id> stopped|idle [--to <id>]…`: a host's answer to that request (the mod's,
    the OpenCode plugin's), with the debts its stopped turn dropped."""
    if store.caller_kind() == "agent":
        die("wb chat interrupt: an agent stops no conversation")
    if a.id is not None:
        try:
            chat.interrupt_answered(a.id, a.verdict or "", a.thread, a.to or ())
        except ValueError as e:
            die(f"wb chat interrupt: {e}")
        print("ok")
        return
    if refused := user_decides("stopping a conversation's turn", "wb chat interrupt"):
        die(refused)
    try:
        target = chat.interrupt_target(thread=a.thread)
    except chat.RouteRefused as e:
        die(f"wb chat interrupt: {e}")
    # the caller's own conversation: its host would stop the very turn running this (its review:
    # the headless-only check before it could never fire, user_decides refusing those first)
    own = chat.writer_thread()
    if (target["thread"] and target["thread"] == own) or (target["session"] and chat.caller_listens()):
        die("wb chat interrupt: that is this conversation's own turn")
    got = chat.interrupt(target, by="terminal")
    who = got["thread"] or "the listening session"
    # `idle` is also a host that couldn't stop it, and a host that answers past the wait still
    # stops it (its sixth review)
    print(f"{who}: stopped" if got["stopped"] else f"{who}: nothing was stopped" if got["answered"]
          else f"{who}: no answer yet (its host may still stop it, or predates wb chat interrupt)")


def chat_thread(a) -> None:
    """`wb chat thread`: a host registers the conversation it runs (#1702, 2026-12-03), and says
    `<thread> open|alias|attach|same` (or `<thread> standby|close`, `none` for no thread to mark):
    the Claude Code mod with `--session`, `--pid` (its Claude Code) and `--events` (its `wb events`
    child), the OpenCode plugin as its session (OPENCODE_SESSION_ID) with `--pid` its server and
    `--follows` the session a /new left. `wb chat thread list`: the roster, one JSON line each,
    with the command that continues each in a terminal (`resume`, #1711); `wb chat thread attach
    <thread>`: that command, once wb runs no turn in it (chat_attach). Never an agent's (WB_TASK),
    and `--pid` must be a process this wb runs under, as a beat's (driver.write_beat): no caller
    registers another's conversation."""
    if a.id == "list":
        from . import headless
        sb = _sandbox_ids()  # never a sandboxed conversation, its title or its spend
        for t in chat.threads():
            if t["thread"] in sb:
                continue
            # every one's way back into it (#1711); a headless one's spend (#1710)
            print(json.dumps({**t, "resume": chat.attach_command(t), **headless.extra(t)}))
        return
    if store.caller_kind() == "agent":
        die("wb chat thread: an agent has no conversation of the chat's")
    # no host registers, follows or reports for a sandboxed conversation, nor attaches to one: a
    # terminal that held it would run its turns unsandboxed (cmd_chat's SANDBOX_REFUSED)
    _sandbox_refuse("wb chat thread" + (" attach" if a.id == "attach" else ""),
                    (getattr(a, "thread", None), getattr(a, "follows", None), a.verdict if a.id == "attach" else None))
    if a.id == "attach":
        try:
            wait = float(a.wait) if a.wait is not None else None
        except ValueError:
            die(f"wb chat thread attach --wait: seconds, not {a.wait[:32]!r}")
        chat_attach(a.verdict, wait)
        return
    oc = store.opencode_session()
    driver = "opencode" if oc and not a.session else "claude"
    session = a.session or oc or os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    pid = a.pid or (int(os.environ["CLAUDE_PID"]) if os.environ.get("CLAUDE_PID", "").isdigit() else 0)
    # the conversation the session names, for every verb, before any of them (the reach review,
    # 2026-12-07): `--session <a sandbox's> --model …` reported a model, an effort, usage or a
    # turn for a sandboxed conversation, read back by the page as what runs its agent
    _sandbox_refuse("wb chat thread", (store.thread_of(session), store.thread_of(
        store.opencode_root(session) if store.SESSION_RE.fullmatch(session or "") else "")))
    if (a.usage is not None or a.mode is not None or a.modes is not None or a.working is not None
            or a.chat_mode is not None):
        return chat_thread_report(a, session, pid)
    if a.model is not None or a.effort is not None or a.set_ts is not None or a.refused is not None:
        return chat_thread_ran(a, session, pid)
    if a.standby or a.close:
        # nor stands one by or closes it (2026-12-07): the page's to end, as its turns are wb's
        # (refused above, by the thread its session names, as thread_mark finds it)
        tid = chat.thread_mark("close" if a.close else "standby", driver, session, pid or None)
        print(f"{tid} {'close' if a.close else 'standby'}" if tid else "none")
        return
    if not pid or pid not in store._lineage():
        die(f"wb chat thread: --pid {pid or '?'} isn't a process this wb runs under")
    try:
        tid, what = chat.thread_register(driver, session, pid, events=a.events, cwd=a.cwd, follows=a.follows,
                                         title=a.title, headless=a.headless,
                                         by="schedule" if os.environ.get("WB_SCHEDULE") else None)
    except ValueError as e:
        die(f"wb chat thread: {e}")
    # a TUI on OpenCode's background service took wb's conversation over (#1748's PR 4): its rules
    # the user's from its next turn; one server writes it, so no fork to warn of
    if what in ("open", "attach", "alias") and not (driver == "opencode" and _service_took(tid, pid)):
        _say(_fork_line(tid))
    print(f"{tid} {what}")


def chat_thread_ran(a, session: str, pid: int) -> None:
    """`wb chat thread --model M --effort E [--set-ts TS] [--refused SET] [--thread T]` (2026-12-05): a
    host's report of what its conversation ran on (``T``, else the one ``session`` names on the roster), for GET
    /api/driver and health where no listener claim or heartbeat says it (chat.driver_report); "" for
    none. `--refused`: the set model its engine refused, so ``M`` ran instead (the driver's second review).
    `--pid` a process this wb runs under, as a registration's; prints `<thread> reported`."""
    if not pid or pid not in store._lineage():
        die(f"wb chat thread: --pid {pid or '?'} isn't a process this wb runs under")
    tid = a.thread or store.thread_of(session)
    if not (tid and store.THREAD_RE.fullmatch(tid) and chat.thread_record(tid)):
        die("wb chat thread --model/--effort: no conversation of this session's on the roster (register it first)")
    for v in (a.model, a.effort, a.refused):
        if v is not None and (len(v) > chat.DRIVER_MODEL_MAX or not v.isprintable()):
            die(f"wb chat thread: a model or effort is a name of up to {chat.DRIVER_MODEL_MAX} printable characters")
    try:
        chat.driver_report(tid, a.model or None, a.effort or None, a.set_ts, a.refused or None)
    except ValueError as e:  # a sandboxed conversation's (chat.SANDBOX_NO_HOST)
        die(f"wb chat thread: {e}")
    print(f"{tid} reported")


def chat_thread_report(a, session: str, pid: int) -> None:
    """`wb chat thread --usage JSON --mode M --modes A,B --working 0|1 [--thread T]` (2026-12-05): a
    host's report of its conversation (``T``, else the one ``session`` names on the roster, else that
    session's listener key) for GET /api/usage, /api/mode and /api/activity (chat.host_report): its
    context and rate limits, its permission mode or agent, the modes it can switch to, whether a
    turn runs (a terminal that isn't the listener: the batch's first review, 2026-12-05). `--chat-mode
    M`: the agent the chat itself switched it to (POST /api/mode), "" for none, which OpenCode's
    plugin reads back after a restart (the batch's eighth review, 2026-12-05). `--pid` a process
    this wb runs under, as a registration's; prints `<thread or session> reported`."""
    if not pid or pid not in store._lineage():
        die(f"wb chat thread: --pid {pid or '?'} isn't a process this wb runs under")
    tid = a.thread or store.thread_of(session)
    if tid and not (store.THREAD_RE.fullmatch(tid) and chat.thread_record(tid)):
        die(f"wb chat thread --usage/--mode: no conversation {tid[:80]} on the roster")
    if not (tid or session):
        die("wb chat thread --usage/--mode: no conversation or session to report for")
    try:
        usage = json.loads(a.usage) if a.usage is not None else None
        modes = [m for m in a.modes.split(",") if m] if a.modes is not None else None
        chat.host_report(tid or None, None if tid else session, usage=usage, mode=a.mode or None, modes=modes,
                         busy=None if a.working is None else a.working == "1", chat_mode=a.chat_mode)
    except ValueError as e:
        die(f"wb chat thread: {e}")
    print(f"{tid or session} reported")


def chat_control(a) -> None:
    """`wb chat control <id> <verdict> [--why TEXT]` (2026-12-05): a host's answer to a request in
    chat/control.json: a compaction (`now`, `next_turn`, `nothing`, `refused`) or a mode switch
    (`switched`, `refused`), for POST /api/compact and /api/mode (chat.control_answered)."""
    if store.caller_kind() == "agent":
        die("wb chat control: an agent answers no conversation's request")
    try:
        chat.control_answered(a.id or "", a.verdict or "", a.why)
    except ValueError as e:
        die(f"wb chat control: {e}")
    print("ok")


def _service_took(tid: str, pid: int) -> bool:
    from . import headless
    return headless.took_over(tid, pid)


def _fork_line(tid: str) -> str | None:
    """The fork guard (#1748): a terminal registering a conversation wb's turn still writes (a
    `claude --resume` by hand, past `wb attach`), its one line; the registration already holds wb's
    next turns. Typing now would write the conversation from two processes, which forks it (E15).
    None for the tmux host wb's driver is starting (turn.json `host: tmux`): that host is the one
    registering, and no -p turn runs."""
    from . import headless
    if (began := headless.turn_began(tid)) is None:
        return None
    if (store.read_json(headless.thread_dir(tid) / "turn.json", {}) or {}).get("host") == "tmux":
        return None
    return (f"--  a headless turn still runs here (since {time.strftime('%H:%M', time.localtime(began))}): "
            "typing now forks the conversation; wait, or wb attach --stop")


def chat_attach(tid: str | None, wait: float | None) -> None:
    """`wb chat thread attach <thread>` (#1711, 2026-12-03): the way back into a conversation in a
    terminal, one writer at a time. A headless one wb runs (#1710) is stood by first (no turn starts
    after it, a message to it goes to the terminal that resumes it) and its running turn waited for
    (`--wait`, else headless.ATTACH_WAIT): still running, it says since when and when it is stopped
    at the latest, and prints no command (exit 1). Then the command, the last line alone; a note
    first while another process still runs it (a terminal, a scheduled run). The resumed session's
    registration is the roster's `attach`."""
    from . import headless
    t = chat.thread_record(tid) if tid and store.THREAD_RE.fullmatch(tid) else None
    if t is None:
        die(f"wb chat thread attach: no conversation {(tid or '?')[:80]} (wb chat thread list)")
    cmd = chat.resume_command(t)
    if not cmd:
        die(f"wb chat thread attach: {tid} has no session id a command line carries")
    if name := headless.tmux_hosted(t):  # live in tmux (#1748's PR 5): that session, never a second writer
        print(TMUX_DETACH)
        print(shlex.join(headless.tmux_attach_argv(name)))
        return
    if not _attach_take_over(t, headless.ATTACH_WAIT if wait is None else wait, "wb chat thread attach",
                      "run this again once it ends"):
        _other_host_note(t)
    if name := headless.tmux_hosted(chat.thread_record(tid)):  # came up while it waited (#1772)
        print(TMUX_DETACH)
        print(shlex.join(headless.tmux_attach_argv(name)))
        return
    print(cmd)


def _wb_side(t: dict) -> bool:
    """Whether wb runs thread ``t`` (or did until a stand-by): its turns are what a terminal takes over."""
    from . import headless
    return chat.dispatched(t) or headless.running(t["thread"]) or (t.get("headless") and not t.get("pid")) \
        or (bool(t.get("dispatch")) and t.get("state") == "standby" and not t.get("pid"))


def _attach_take_over(t: dict, wait: float | None, who: str, then: str, stop: bool = False, follow: bool = False) -> bool:
    """Stand wb's turns in thread ``t`` by for a terminal (#1711, #1748): none starts after this,
    what waits goes to the terminal, and the running one is stopped (``stop``) or waited for up to
    ``wait`` seconds (None: until it ends), its steps shown (``follow``). Still running: dies,
    saying since when, with ``then``. False for a thread wb doesn't run (nothing done)."""
    from . import headless
    if not _wb_side(t):
        return False
    tid, me = t["thread"], os.getpid()
    # this process holds the stand-by while it waits, however long the turn runs (#1770); once the
    # wait is over, by any way, the terminal has STANDBY_GRACE from then (headless.release)
    headless.stop(tid, 0, holder=me)
    # a terminal takes a conversation wb runs: no turn of wb's starts in it from here. The thread
    # by its id, never its title
    console.say("wb", "attach: wb's turns in the conversation stand by for a terminal", thread=tid, holder=me,
                stop=stop or None, wait=wait, by=_log_by())
    try:
        if headless.running(tid):
            if stop:
                headless.kill(tid, hand_off=True, holder=me)
                console.say("wb", "attach: its running turn stopped (--stop)", thread=tid)
                print(f"{tid}: its turn is stopped; what it was asked waits here")
            else:
                try:
                    if follow:
                        headless.follow(tid, wait)
                    else:
                        deadline = None if wait is None else time.monotonic() + max(0.0, wait)
                        while headless.running(tid) and (deadline is None or time.monotonic() < deadline):
                            time.sleep(0.1)
                except KeyboardInterrupt:
                    die(f"{who}: its turn runs on; wb attach --stop ends it now")
        if (began := headless.turn_began(tid)) is not None:
            by = time.strftime("%H:%M", time.localtime(began + headless.TURN_HOURS * 3600))
            die(f"{who}: wb starts no more turns in {tid}, but its turn has run {_ago(time.time() - began)} "
                f"(stopped by {by} at the latest): {then}")
    finally:
        headless.release(tid, me)
    print(f"{tid}: wb runs no more turns in it; a message to it now waits for this terminal")
    return True


def _other_host_note(t: dict) -> None:
    """A `--` note while another process still runs thread ``t`` (its Claude Code, an OpenCode
    server showing it, a scheduled run): two writers fork it."""
    if t.get("machine") in (None, store.machine()) and (
            # a Claude Code process runs its conversation, in workbench mode or not; an OpenCode
            # server hosts many sessions, so only one a TUI shows (or that listens) is held there
            chat._alive(t.get("pid"), t.get("start")) if t["driver"] == "claude" or t.get("by") == "schedule"
            else chat._thread_live(t, chat.listener())):
        who = "a scheduled run" if t.get("by") == "schedule" else story.who(t["driver"], "the driver")
        print(f"--  {who} (pid {t['pid']}) still runs it: close it there first, or two write one conversation")


# `wb server live` (#1748's PR 5): where Claude's headless conversations run
LIVE_ON = ("Claude's headless conversations: live in tmux where it is found and Claude Code trusts the "
           "project (wb attach joins them mid-turn; a dialog waits for you)")
LIVE_OFF = "Claude's headless conversations: claude -p, joined between turns (default)"
LIVE_NO_TMUX = "tmux isn't on this PATH: they run as claude -p until it is"


TRUST_NOTE = ("--  Claude Code asks whether you trust this folder: answer Yes (its \"No, exit\" is "
              "preselected; wb never answers it for you)")


def cmd_attach(a):
    """`wb attach [THREAD] [--stop] [--wait S] [--print]` (#1748): open a conversation in this
    terminal, the one wb runs for an agent above all. With no THREAD, the one of this directory's
    project (headless.pick_here; none or several: the list, exit 2). wb's turns are stood by first
    and a running one is followed to its end (its steps shown; Ctrl-C leaves it running) or ended
    now (`--stop`). Then, on a terminal and never in a model's shell, it becomes the conversation's
    Claude Code (`claude --permission-mode default --resume <id>`) or OpenCode (`opencode -s <id>`),
    in this process, registered as the thread's host first, so wb runs it again once it exits; else
    (or `--print`) the command is the last line. Without tmux, Claude Code's conversation is joined
    between turns, OpenCode's (`--standalone`) too."""
    from . import headless
    if store.caller_kind() == "agent":
        die("wb attach: an agent has no terminal to open a conversation in")
    if a.thread:
        t = chat.thread_record(a.thread) if store.THREAD_RE.fullmatch(a.thread) else None
        if t is None:
            die(f"wb attach: no conversation {a.thread[:80]} (wb chat thread list)")
        _sandbox_refuse("wb attach", (t["thread"],))  # the web chat's alone (cmd_chat's SANDBOX_REFUSED)
    else:
        t, among = headless.pick_here(os.getcwd())
        if t is None:
            if not among:
                print("wb attach: no conversation in this project (cd into one, or wb attach <thread>)",
                      file=sys.stderr)
                console.say("wb", "attach: no conversation in this project", exit=2)
            else:
                print("wb attach: several conversations here; name one:", file=sys.stderr)
                for n, x in enumerate(among[:20], 1):
                    print(f"  {n}. wb attach {x['thread']}  ({headless.status_line(x)})", file=sys.stderr)
                # one line for the list: how many, never their status lines (a title is in each)
                console.say("wb", "attach: several conversations in this project, none named", n=len(among), exit=2)
            sys.exit(2)
    if (own := _headless_caller()) and own.get("thread") == t["thread"]:
        die("wb attach: this is the conversation's own turn; the user attaches at their terminal")
    how = headless.resume_argv(t)
    if how is None:
        die(f"wb attach: {t['thread']} has no session id a command line carries")
    here = not a.print and sys.stdin.isatty() and sys.stdout.isatty() and not store.under_model()
    print(headless.status_line(t))
    # per driver and host (#1748): OpenCode on the background service opens live; Claude in tmux is
    # joined there (or its session ended and opened here); any other is taken over as PR 3's
    if t.get("dispatch") and headless.on_service(t):  # OpenCode's background service: live (PR 4)
        return _attach_live(t, how, here, a.stop)
    wait = a.wait if a.wait is not None else (None if here else headless.ATTACH_WAIT)
    if not a.stop and headless.tmux_starting(t["thread"]):
        # its tmux host is starting (#1772): that Claude Code hosts it once it registers, so this
        # joins it there, never a second `claude --resume` beside it; `--stop` ends it (kill)
        t = _tmux_started(t, wait)
    if name := headless.tmux_hosted(t):
        if _attach_tmux(t, name, a, here):
            return
        t = chat.thread_record(t["thread"]) or t  # its tmux host ended: wb's again, opened here
    elif a.live:
        die(f"wb attach --live: {t['thread']} doesn't run in tmux (wb server live on runs Claude's there)")
    taken = _attach_take_over(t, wait, "wb attach", "wb attach --stop ends it now, or run this again once it ends",
                       stop=a.stop, follow=True)
    if not taken:
        _other_host_note(t)
    t = chat.thread_record(t["thread"]) or t
    if name := headless.tmux_hosted(t):  # a tmux host that came up while it followed (#1772)
        if _attach_tmux(t, name, a, here):
            return
        t = chat.thread_record(t["thread"]) or t
    cwd, argv = how
    # a project wb made, or any Claude Code hasn't been told to trust (E19: one under a trusted
    # directory still asks), opens at its trust dialog
    if t["driver"] == "claude" and (t.get("created") or not headless.trusted(cwd)):
        print(TRUST_NOTE)
    if not here:
        print(f"cd {shlex.quote(cwd)} && {shlex.join(argv)}")
        return
    try:
        # this process becomes the conversation's: registered as its host first (exec keeps the pid
        # and its start), so wb runs no turn while it is open and runs it again once it exits
        chat.thread_register(t["driver"], t["session"] if t["driver"] == "claude" else t["thread"].partition(":")[2],
                             os.getpid(), cwd=cwd, title=t.get("title"))
        os.chdir(cwd)
        os.environ["PWD"] = cwd  # OpenCode's project is $PWD's
        sys.stdout.flush()
        # before the exec: this process becomes the driver, and no line of wb's comes after
        console.say("wb", "attach: this terminal becomes the conversation's host", thread=t["thread"],
                    driver=t["driver"], argv=console.argv(argv), cwd=console.where(cwd))
        os.execvp(argv[0], argv)
    except (OSError, ValueError) as e:
        if taken or t.get("dispatch"):  # what waits is wb's again: its next turn takes it
            if headless.redispatch(t["thread"]) and headless.waiting(t["thread"]):
                try:
                    headless.start(t["thread"])
                except (OSError, ValueError) as e2:
                    console.say("wb", "attach: the conversation, handed back to wb, did not start its next turn",
                                thread=t["thread"], err=console.err(e2))
            console.say("wb", "attach: the driver did not start, so the conversation is wb's again",
                        thread=t["thread"], err=console.err(e))
        die(f"wb attach: {argv[0]}: {getattr(e, 'strerror', None) or e}")


def _attach_live(t: dict, how: tuple[str, list[str]], here: bool, stop: bool) -> None:
    """`wb attach` on OpenCode's background service (#1748's PR 4): no stand-by and no wait. One
    server writes the session, so `opencode -s <id>` shows wb's running turn live, and wb runs its
    next ones there until the user types (the plugin's `wb chat thread`: theirs from then on, until
    the TUI stops showing it). `--stop` ends the running turn first."""
    from . import headless
    tid = t["thread"]
    if stop and headless.kill(tid):
        print(f"{tid}: its turn is stopped; what it was asked waits here")
    cwd, argv = how
    if not here:
        print(f"cd {shlex.quote(cwd)} && {shlex.join(argv)}")
        return
    print(f"{tid}: live on OpenCode's background service: wb's turns show here as they run; "
          "what you type takes the conversation over")
    try:
        os.chdir(cwd)
        os.environ["PWD"] = cwd
        sys.stdout.flush()
        console.say("wb", "attach: this terminal opens the conversation live on OpenCode's service", thread=tid,
                    argv=console.argv(argv), cwd=console.where(cwd))
        os.execvp(argv[0], argv)
    except OSError as e:
        die(f"wb attach: {argv[0]}: {e.strerror or e}")


# Claude live in tmux (#1748's PR 5). A conversation wb runs in tmux is joined where it runs while a
# turn or a dialog is up there, or someone is attached already (`--live` always): `tmux attach`, the
# same session, detaching leaves it running. Idle (`--own` always), its session is ended and the
# conversation opened in this terminal as any other, so the user's own terminal is theirs.
TMUX_NESTED = ("--  this terminal runs in tmux already: wb's session opens inside it (press your prefix "
               "twice to reach it; detach it with prefix prefix d)")
TMUX_DETACH = "--  detaching (prefix d) leaves it running; wb attach joins it again"


TMUX_STARTING = "{tid}: its Claude Code is starting in tmux; it opens there once it has"


def _tmux_started(t: dict, wait: float | None) -> dict:
    """Wait up to ``wait`` s (None: no limit) for the tmux host thread ``t``'s driver is starting
    (#1772): the thread as it is then, hosted there or (it failed) running as -p. Still starting,
    or Ctrl-C: dies, nothing opened."""
    from . import headless
    tid = t["thread"]
    print(TMUX_STARTING.format(tid=tid))
    deadline = None if wait is None else time.monotonic() + max(0.0, wait)
    try:
        while headless.tmux_starting(tid) and (deadline is None or time.monotonic() < deadline):
            time.sleep(0.1)
    except KeyboardInterrupt:
        die("wb attach: its Claude Code starts on in tmux; wb attach joins it there")
    if headless.tmux_starting(tid):
        die("wb attach: its Claude Code is still starting in tmux: run this again in a moment, or wb attach --stop")
    return chat.thread_record(tid) or t


def _attach_tmux(t: dict, name: str, a, here: bool) -> bool:
    """`wb attach` on a conversation its tmux host runs: True once joined there (or its command
    printed); False once that host is ended (`--own`, `--stop`, or idle with nobody attached), the
    conversation the caller's to open in this terminal."""
    from . import headless
    view, users = headless.screen(headless.pane_text(name)), headless.attached(name)
    # what its mod has yet to answer, handed to it or taken (recover's test too): busy, whatever the
    # pane shows. Joined as it registers (#1772), it shows its idle prompt: the driver handed the
    # batch over, and the mod takes it at its next poll
    owes = headless.host_owes(t["thread"], float(headless.host_record(t["thread"]).get("ts") or 0))
    if a.live or (not a.own and not a.stop and (view in ("running", "waiting") or users or owes)):
        argv = headless.tmux_attach_argv(name)
        if not here:
            print(shlex.join(argv))
            return True
        print(TMUX_DETACH)
        if os.environ.get("TMUX"):
            print(TMUX_NESTED)
        sys.stdout.flush()
        console.say("wb", "attach: this terminal joins the conversation's tmux session", thread=t["thread"],
                    session=name, view=view, attached=users, owes=bool(owes), argv=console.argv(argv))
        try:  # its own server (-L): $TMUX names the user's, and tmux refuses to nest under it
            os.execvpe(argv[0], argv, {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")})
        except OSError as e:
            die(f"wb attach: {argv[0]}: {e.strerror or e}")
        return True
    if users:
        die(f"wb attach: {users} terminal(s) are attached to its tmux session: detach there first, or wb attach --live")
    # what it took since (by --stop or --own, or just now: a take between the look above and this)
    # is answered as a stopped turn's, or the wait on it would never end (the #1772 review)
    headless.tmux_stop(t, "taken over in a terminal")
    console.say("wb", "attach: the conversation's tmux session ended, to open it in this terminal",
                thread=t["thread"], session=name, view=view, own=a.own or None, stop=a.stop or None)
    print(f"{t['thread']}: its tmux session ended; it opens in this terminal")
    return False


def _ago(secs: float) -> str:
    """A duration as `N s`, `N min` or `H h M min`."""
    secs = max(0, int(secs))
    return f"{secs} s" if secs < 60 else f"{secs // 60} min" if secs < 3600 else f"{secs // 3600} h {secs % 3600 // 60} min"


def _row_writer(r: dict) -> str:
    """Who wrote a thread row of the driver's, by its `driver` (#1366): Claude, OpenCode; with none,
    Claude Code's before 2.2 (its `claude_pid` or `session`), else "the driver" (a terminal's `wb
    chat reply`, another driver's): every such row read "Claude" (the owner, 2026-12-02)."""
    d = r.get("driver") if isinstance(r.get("driver"), dict) else {}
    return story.who(d.get("tool"), "Claude" if r.get("claude_pid") or r.get("session") else "the driver")


# A delegate's token speaks as the user (#1724): only the user makes one, at their own terminal or
# in the web app's Connect page. A model's shell (store.under_model: Claude Code's Bash, an OpenCode
# driver's, another driver's, an agent's) is refused in one line, never a dialog: an orchestrator
# that could mint one would answer its own asks.
AS_USER_REFUSED = ("wb server token add --as-user: a token that speaks as the user is made only by the user: "
                   "in their own terminal, or the web app's Connect page")
AS_USER_SAID = ("its holder's words count as yours, a model's included; give it as WORKBENCH_TOKEN_FILE "
                "(a 0600 file), with WORKBENCH_URL the chat's address")


# A conversation lent to a token (#1709) takes that token's requests as they come: only the user
# lends one, as only the user makes a delegate's token.
LEND_REFUSED = ("wb server token lend: a conversation is lent to another agent only by the user, in "
                "their own terminal")
TOKEN_USAGE = ("wb server token add <name> [--as-user] [--repo <path>]... [--dispatch [--driver claude|opencode] "
               "[--new-under <dir>]... [--unattended refuse|fail] [--no-boot]] | set <name> --new-under <dir>... | "
               "--no-new-under | --unattended refuse|fail | list | revoke <name> | lend|unlend <name> --thread <id>")
# what an ask nobody answers does in an agent's conversations (#1710): only the user sets it
UNATTENDED_REFUSED = ("wb server token --unattended: only the user says what an unanswered ask does, "
                      "in their own terminal")
# A token whose sends may open a headless conversation (#1710): each turn is a driver run at the
# user's cost, so only the user lets one, as only the user makes a delegate's token.
DISPATCH_REFUSED = ("wb server token add --dispatch: only the user lets an agent open headless conversations, "
                    "in their own terminal")
# where a dispatch may make a new project (#1748): only the user names it
NEW_UNDER_REFUSED = ("wb server token --new-under: only the user lets an agent's conversation make projects, "
                     "in their own terminal")


def chat_token(what: str | None, name: str | None, as_user: bool = False, repos: list | None = None,
               thread: str | None = None, dispatch: bool = False, driver: str | None = None,
               new_under: list | None = None, no_new_under: bool = False, no_boot: bool = False,
               unattended: str | None = None) -> None:
    """`wb server token add|list|revoke <name>`: another agent's token for the web chat's API
    (#1042), or with --as-user a delegate's, which speaks as the user (#1724); printed once by
    add, only its sha256 kept. ``repos`` (add's --repo): the projects its sends reach (#1709).
    ``dispatch`` (add's --dispatch, ``driver`` its --driver): its sends may open a headless
    conversation where none can take them (#1710); with it ``new_under`` (--new-under), where its
    sends may have wb make a new project, and the web app made to start at boot unless ``no_boot``
    (#1748), and ``unattended`` (--unattended), what an ask nobody answers on the page does in its
    conversations (#1710). `set <name> --new-under DIR... | --no-new-under | --unattended MODE`
    changes them.
    `lend|unlend <name> --thread <id>`: a conversation its sends may name (#1709)."""
    if as_user and what != "add":
        die("--as-user goes with wb server token add <name>")
    if repos and what != "add":
        die("--repo goes with wb server token add <name>")
    if (dispatch and what != "add") or (driver and not dispatch) or (no_boot and not dispatch):
        die("--dispatch [--driver claude|opencode] [--no-boot] goes with wb server token add <name>")
    if (new_under or no_new_under) and store.under_model():
        die(NEW_UNDER_REFUSED)
    if (new_under and what not in ("add", "set")) or (no_new_under and what != "set") or (new_under and no_new_under):
        die("--new-under <dir> goes with wb server token add|set <name>, --no-new-under with set")
    if unattended and (what not in ("add", "set") or (what == "add" and not dispatch)):
        die("--unattended refuse|fail goes with wb server token add <name> --dispatch, or token set <name>")
    if unattended and store.under_model():
        die(UNATTENDED_REFUSED)
    if what == "set":
        if not name or not (new_under or no_new_under or unattended):
            die("wb server token set <name> --new-under <dir>... | --no-new-under | --unattended refuse|fail")
        said = []
        try:  # both when both are given (#1710's review: --unattended beside --new-under was dropped)
            if (new_under or no_new_under) and not chat.token_new_under(name, None if no_new_under else new_under):
                die(f"no token named {name}")
            if unattended and not chat.token_unattended(name, unattended):
                die(f"no token named {name}")
        except ValueError as e:
            die(f"wb server token set: {e}")
        if new_under or no_new_under:
            roots = chat.token_roots(chat.agent_tokens()[name])
            said.append(f"{name} may make new projects under {', '.join(roots)}" if roots else f"{name} makes no new projects")
        if unattended:
            said.append(f"{name}: an ask nobody answers on the web app is "
                        + ("refused and its turn ends" if unattended == "fail" else "refused, and its conversation carries on"))
        print("\n".join(said))
        return
    if what in ("lend", "unlend"):
        if not (name and thread):
            die(f"wb server token {what} <name> --thread <id> (wb chat thread list names them)")
        if what == "lend" and store.under_model():
            die(LEND_REFUSED)
        try:
            if not chat.token_lend(name, thread, on=what == "lend"):
                die(f"no token named {name}")
        except ValueError as e:
            die(f"wb server token lend: {e}")
        print(f"lent {thread} to {name}" if what == "lend" else f"{name} no longer has {thread}")
        return
    if what == "add" and name:
        if as_user and store.under_model():
            die(AS_USER_REFUSED)
        if dispatch and store.under_model():
            die(DISPATCH_REFUSED)
        from . import headless
        try:
            secret = chat.agent_add(name, as_user=as_user, repos=repos,
                                    dispatch=headless.pick_driver(driver) if dispatch else None, new_under=new_under,
                                    unattended=unattended)
        except ValueError as e:
            die(f"wb server token add: {e}")
        print(secret)
        if dispatch and not no_boot:  # always on in one step (#1748): a dispatch from the road finds the chat up
            for said in boot_setup():
                print(said, file=sys.stderr)
        if roots := chat.token_roots(chat.agent_tokens()[name]):
            print(f"--  {name} may make new projects directly under {', '.join(roots)}", file=sys.stderr)
        if dispatch and (why := headless.unavailable(chat.agent_tokens()[name]["driver"])):
            print(f"--  note: its headless conversations can't start here now: {why}", file=sys.stderr)
        said = AS_USER_SAID if as_user else ("give it to that agent as WORKBENCH_TOKEN (or WORKBENCH_TOKEN_FILE), "
                                             "with WORKBENCH_URL the chat's address (docs/chat-api.md)")
        print(f"--  {name}'s token, shown this once: {said}; wb server token revoke {name} ends it", file=sys.stderr)
    elif what == "list" and not name:
        agents = chat.agent_tokens()
        day = lambda ts: time.strftime("%Y-%m-%d %H:%M", time.localtime(ts or 0))  # noqa: E731
        for n, rec in sorted(agents.items()):
            tier = "user (speaks as you)" if chat.token_tier(rec) == "user" else "agent"
            print(f"{n}  {tier}  made {day(rec.get('ts'))}  "
                  + (f"last used {day(rec['used'])}" if rec.get("used") else "never used")
                  + (f"  repos {' '.join(chat.token_scopes(rec))}" if chat.token_scopes(rec) else "")
                  + (f"  dispatch {rec.get('driver') or 'claude'}" if rec.get("dispatch") is True else "")
                  + (f"  unattended {rec['unattended']}" if rec.get("unattended") in chat.UNATTENDED else "")
                  + (f"  lent {' '.join(rec['threads'])}" if rec.get("threads") else ""))
        if not agents:
            print("no tokens (wb server token add <name>)")
    elif what == "revoke" and name:
        if not chat.agent_revoke(name):
            die(f"no token named {name}")
        print(f"revoked {name}'s token")
    else:
        die(TOKEN_USAGE)


# Always on (#1748, 2026-12-03): a dispatch from the road needs the web app up with nobody logged in,
# as Hermes's own service is. One step: `wb server on --boot`, or `wb server token add <name> --dispatch`
# (unless --no-boot): the chat on, its service installed (install_service: linked, enabled,
# started), and on Linux the user's linger, so the user manager starts it at boot before any login
# (loginctl enable-linger, which polkit lets a user do for themselves on most desktops; never sudo:
# refused, the line to run is printed). `wb server boot off` disables the unit only: linger may keep
# other services up (Hermes's). Only the user's own terminal: never a model's shell.
BOOT_REFUSED = ("wb server on --boot, wb server boot: only the user makes the web app start with the machine, "
                "in their own terminal")


def boot_setup() -> list[str]:
    """Make the web app start with the machine (chat.json `boot`): its lines, `ok  …` or `--  …`.
    One line of the operator's log says who asked and how it ended, for each of its callers (`wb
    server boot on`, `wb server on --boot`, `wb server token add --dispatch`); each step says its
    own (install_service, the linger)."""
    out = _boot_setup()
    console.say("server", "boot on", by=_ran_by(), steps_ok=sum(x.startswith("ok") for x in out),
                notes=sum(x.startswith("--") for x in out), said=console.foreign((out or [""])[-1], SAID_MAX))
    return out


def _boot_setup() -> list[str]:
    chat._set_conf("boot", True, "start at boot")
    # a dispatch needs the chat up to reach it, so a terminal's call turns it on, and says so (the
    # switch's own line cannot say why). Never the page's: its Stop stays stopped until its Start
    # (the review, 2026-12-06: On pressed after Stop turned the web app back on, said nowhere). Its
    # click refuses while stopped (cmd_chat); stopped since, install_service's line is the answer
    if not chat.is_on() and not _asked():
        chat.set_on(True)
        console.say("server", "on: start at boot needs the web app on", by=_ran_by())
    out = [x for x in [install_service()] if x]
    if chat._macos():
        return out + ["--  macOS starts the web app when you log in: turn on automatic login for a start at boot"]
    if not out:
        return [schedule.wsl_idle_note() or "--  no systemd user manager here: the web app starts with the next "
                "wb server url (a session's /workbench), not at boot"]
    user = os.environ.get("USER") or str(os.getuid())
    lingers = _loginctl("show-user", user, "-p", "Linger", "--value")
    if lingers == "no":
        good, said = _service_run(["loginctl", "enable-linger", user])
        console.say("server", "linger turned on" if good else "linger refused: sudo loginctl enable-linger is the user's",
                    why=None if good else console.foreign((said.splitlines() or [""])[-1]))
        out.append(f"ok  linger on for {user}: your user services start at boot, before anyone logs in" if good else
                   f"--  loginctl enable-linger {user} was refused ({(said.splitlines() or ['no reason'])[-1]}): "
                   f"run sudo loginctl enable-linger {user} yourself, once")
    elif lingers == "yes":
        out.append(f"ok  linger on for {user}: your user services start at boot")
    if note := schedule.wsl_idle_note():
        out.append(f"--  {note}")
    return out


def boot_off() -> str:
    """`wb server boot off`: the web app no longer starts with the machine (its unit disabled, still up
    now; linger left as it is, which other services may need)."""
    out = _boot_off()
    console.say("server", "boot off", by=_ran_by(), said=console.foreign(out, SAID_MAX))  # who asked, how it ended
    return out


def _boot_off() -> str:
    chat._set_conf("boot", False, "start at boot")
    if chat._macos():
        good, said = _service_run(argv := ["launchctl", "disable", f"gui/{os.getuid()}/{chat.LAUNCHD_LABEL}"])
    elif shutil.which("systemctl"):
        good, said = _service_run(argv := ["systemctl", "--user", "disable", "wb-chat"])
    else:
        return "web app: no longer started at boot (no service manager here)"
    if not good:  # chat.json says off and the unit may still be enabled: the one line that says so
        console.say("server", "service command failed", cmd=console.argv(argv),
                    said=console.foreign((said.splitlines() or [""])[-1]))
    return ("web app: no longer started at boot (still up now; linger left as it is)" if good
            else f"--  web app: no longer marked to start at boot, but the service manager said: "
                 f"{(said.splitlines() or ['nothing'])[-1]}")


def _user_systemd() -> dict[str, str] | None:
    """The systemd user manager's environment when it answers and serves this HOME, else None
    (WSL without systemd, a container, or a HOME not the manager's, #1964)."""
    if not shutil.which("systemctl"):
        return None
    good, said = _service_run(["systemctl", "--user", "show-environment"])
    if not good:
        return None
    env = dict(x.split("=", 1) for x in said.splitlines() if "=" in x)
    if Path(env.get("HOME") or Path.home()).resolve() != Path.home().resolve():
        return None  # it would never read a unit linked under this HOME
    return env


def boot_lines() -> list[tuple[bool | None, str]]:
    """wb doctor's, only once chat.json `boot` is set or a token dispatches: whether the web app
    starts at boot (Linux: linger on and wb-chat enabled), else the one command that makes it."""
    conf = store.read_json(chat.config_path(), {})
    if not (isinstance(conf, dict) and conf.get("boot") is True) and \
            not any(r.get("dispatch") is True for r in chat.agent_tokens().values()):
        return []
    if chat._macos():
        return [(None, "the web app starts when you log in (launchd): turn on automatic login for a start at boot")]
    if not shutil.which("loginctl") or _user_systemd() is None:
        return [(None, schedule.wsl_idle_note() or "the web app can't start at boot here (no systemd user manager)")]
    user = os.environ.get("USER") or str(os.getuid())
    linger = _loginctl("show-user", user, "-p", "Linger", "--value") == "yes"
    enabled = _service_run(["systemctl", "--user", "is-enabled", "wb-chat"])[1].strip().splitlines()[-1:] == ["enabled"]
    if linger and enabled:
        return [(True, "starts at boot (linger on, wb-chat enabled)")]
    missing = ", ".join(x for x, ok in (("linger off", linger), ("wb-chat not enabled", enabled)) if not ok)
    return [(False, f"doesn't start at boot ({missing}): wb server on --boot")]


def chat_line() -> tuple[bool | None, str]:
    """wb doctor's one line on the web app, never its token (#1281): (True, "web app answers on
    localhost:<port> (<who keeps it>)"), (None, "web app off (wb server on)") for the user's off,
    (False, "web app down: <why> (wb server on)"). Doctor only looks: `wb server url` and the mod
    start it. A chat gone after a reboot or a crash once went unnoticed (#449). No token file
    means no server of ours ever ran: who_answers would make one, and doctor made the user's
    ~/.config/workbench/chat-token (and the tests' HOME's) just by looking (#1281's review)."""
    if not chat.is_on():
        return None, "web app off (wb server on)"
    try:
        port = chat.port()
        if not chat.token_path().exists():
            return False, f"web app down: no server answers on port {port} (wb server on)"
        who = chat.who_answers(port)
    except RuntimeError as e:  # chat.json it can't follow
        return False, f"web app down: {e} (wb server on)"
    if who == "workbench":
        return True, (f"web app answers on localhost:{port} "
                      f"({chat.service_name() if chat._unit_keeps_it() else 'started by wb'})")
    why = chat.blocked_why(port) if who == "other" else f"no server answers on port {port}"
    return False, f"web app down: {why} (wb server on)"


def logout_stops() -> list[str]:
    """What a logout would stop, from logind: the user manager (so wb-chat.service, and every
    scope `detach` made) unless the user lingers, and every process in the login session, under
    KillUserProcesses=yes, all that `detach` started too (runners, wb bench and wb optimize runs,
    the chat `wb server on` started: #531) when it can't give them a scope.
    A headless box reached by SSH, or a desktop logged out overnight, lost the chat and the night's
    backlog without a word (#351, the audit of 1.4). Empty when logind can't say (macOS, WSL
    without systemd, a container): unknown isn't a warning."""
    if not shutil.which("loginctl"):
        return []
    out = []
    user = os.environ.get("USER") or str(os.getuid())
    lingers = _loginctl("show-user", user, "-p", "Linger", "--value")
    scoped = runner_scope()
    if lingers == "no":
        out.append(f"logind stops your user services at logout, the web chat's wb-chat.service "
                   f"{'and the runners, bench and optimize runs going then ' if scoped else ''}too: "
                   f"loginctl enable-linger {user} keeps them up")
    if kills_sessions() and not scoped:
        out.append("logind kills every process of a login session at logout (KillUserProcesses=yes),"
                   " running tasks, wb bench and wb optimize runs and a chat wb server on started too,"
                   " and systemd-run --user can't give them a scope of their own: start wb from a"
                   " session that stays, or set KillUserProcesses=no in /etc/systemd/logind.conf")
    return out


def mod_wb(wb_bin, on_path, linked) -> str:
    """Which wb the mod runs, by register.tsx's rule (`findWb`, #1200): WB_BIN, else `wb` by name
    while PATH has one, else wb setup's ~/.local/bin/wb. A desktop app or an IDE started from the
    GUI may lack ~/.local/bin on its PATH, and the mod only said to put wb there. Doctor reads its
    own PATH, which may not be the app's: by name, the link is said as the mod's fallback."""
    if wb_bin:
        return f"WB_BIN={wb_bin}"
    if on_path:
        return "it by name" + (", else ~/.local/bin/wb where its PATH has no wb" if linked else "")
    return "~/.local/bin/wb (wb setup's link)" if linked else "nothing: no wb on PATH or in ~/.local/bin"


def path_advice(claude: bool = True) -> str:
    """How to put ~/.local/bin on PATH for the user's own shell, then restart Claude Code. "Add
    it" was all wb setup said, and on macOS, or in a Claude Code started from the Dock or an IDE,
    PATH comes from places users don't know (#274, the audit of 1.2). Without `claude`, for the
    user's own terminal alone: the plugin's bin/ gives Claude Code its wb (#1190)."""
    shell = Path(os.environ.get("SHELL") or "sh").name
    if shell == "fish":
        how = "run: fish_add_path ~/.local/bin"
    else:
        rc = {"zsh": "~/.zshrc", "bash": "~/.bash_profile" if sys.platform == "darwin" else "~/.bashrc"}
        how = (f"run: echo 'export PATH=\"$HOME/.local/bin:$PATH\"' >> {rc.get(shell, '~/.profile')}")
    if not claude:
        return f"For {shell}, {how}; then open a new terminal"
    return (f"For {shell}, {how}; then quit Claude Code and start it again from a new terminal "
            "(the desktop app or an IDE too: each reads PATH only when it starts)")


def plugins_dir() -> Path:
    """Where Claude Code keeps its plugins, installed_plugins.json and known_marketplaces.json:
    CLAUDE_CODE_PLUGIN_CACHE_DIR when set, else <CLAUDE_CONFIG_DIR or ~/.claude>/plugins."""
    cache = os.environ.get("CLAUDE_CODE_PLUGIN_CACHE_DIR")
    return Path(os.path.expanduser(cache)) if cache else context.claude_home() / "plugins"


def mod_listed() -> bool:
    """The Claude Code mod among the installed plugins. Its bin/wb launcher then puts wb on Claude
    Code's Bash PATH and the mod runs the marketplace clone's (#1190), so ~/.local/bin off PATH
    leaves only the user's own terminal without wb. False when unreadable; a mod loaded another
    way (--plugin-dir, a dev mod) isn't listed."""
    try:
        return any(k.startswith("workbench@") for k in json.loads(
            (plugins_dir() / "installed_plugins.json").read_text()).get("plugins", {}))
    except (OSError, ValueError, AttributeError):
        return False


def plugin_launcher(path: str | Path) -> bool:
    """`path` is the plugin's bin/wb launcher (mod/bin/wb, in Claude Code's copy of the plugin):
    it runs the marketplace clone's bin/wb, not a copy of its own (#1190)."""
    p = Path(path).resolve()
    try:
        return p.parent.name == "bin" and json.loads(
            (p.parent.parent / ".claude-plugin/plugin.json").read_text()).get("name") == "workbench"
    except (OSError, ValueError, AttributeError):
        return False


def _service_run(argv: list[str]) -> tuple[bool, str]:
    """A service manager's command: whether it worked, and what it printed. Each is a VERBOSE line
    of the operator's log (its words, exit status and milliseconds), never what it printed: `show-
    environment` answers the user manager's whole environment. A non-zero exit is often an answer
    (`is-enabled`: disabled; `show-environment`: no user manager here), so what failed is said at
    NORMAL by the caller that reads it so (_failed)."""
    began = _STOPWATCH()
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        console.detail("server", console.argv(argv), failed=console.err(e), ms=round((_STOPWATCH() - began) * 1000))
        return False, str(e)
    console.detail("server", console.argv(argv), exit=r.returncode, ms=round((_STOPWATCH() - began) * 1000))
    return r.returncode == 0, (r.stdout + r.stderr).strip()


def _child_ran(src: str, argv: list[str], began: float, r=None, e=None, **fields) -> None:
    """A child wb ran itself and waited for (the update's git calls), as a VERBOSE line of ``src``:
    its words through console.argv, its exit status and milliseconds, or why it never ran or ended
    (``e``, through console.err: str() of a timeout is the whole command line). Never what it
    printed, never its environment. A non-zero exit is often its answer (merge-base, diff --quiet):
    what failed is said at NORMAL by the caller that reads it so."""
    ms = round((_STOPWATCH() - began) * 1000)
    if e is not None:
        console.detail(src, console.argv(argv), failed=console.err(e), ms=ms, **fields)
    else:
        console.detail(src, console.argv(argv), exit=getattr(r, "returncode", None), ms=ms, **fields)


def _failed(argv: list[str], said: str, stopped: bool = False) -> str:
    """wb setup's line for a service manager's command that failed, and the log's. ``stopped``:
    install_service had stopped the server wb started for the unit, so it is started again here
    (not left down by setup), and the line says whether it came up: the answer was dropped, and
    after `service command failed` nothing said whether the web app was up (the review, 2026-12-06)."""
    last = (said.splitlines() or ['(nothing)'])[-1]
    got = chat.ensure(chat.port()) if stopped else None
    back = got is None or got.get("state") in ("up", "started")
    console.say("server", "service command failed", cmd=console.argv(argv), said=console.foreign(last),
                own_server=None if got is None else "started" if back else "didn't start",
                why=None if back else console.foreign(got.get("why") or got.get("state")))
    return f"--  web app service: {' '.join(argv)} failed: {last}"


# The service manager's PATH (systemd's /usr/local/bin:/usr/bin, the plist's Homebrew one) has
# none of the user's shell: a Python 3.11+ from pyenv, conda or uv was missing, so bin/wb exited 78
# and the unit stayed down for good (#1343); OpenCode from its own installer (~/.opencode/bin) and a
# probe in ~/.local/bin were missing, so the web Settings said OpenCode isn't installed (#1342). wb
# setup writes what it runs with into the service: this drop-in on Linux (a `systemctl --user
# edit`'s override.conf sorts after it and wins), the plist's EnvironmentVariables on macOS.
SERVICE_DROPIN = "wb-chat.service.d/10-wb-setup.conf"
SERVICE_MARK = "Written by `wb setup`"  # a plist that says so is wb's to rewrite; any other the user's
# sha256 of launchd/workbench.chat.plist as releases before 2.0 shipped it, whose comment said to cp
# it into ~/Library/LaunchAgents by hand: kept as the user's, the agent ran on without the PATH and
# WB_* variables (#1406, 2026-11-25). A released change to that file adds its old sha256 here.
# 7f50…: 2.0 to 2.6.4's, `wb chat serve`, before the shipped one ran `wb server serve` (2026-12-04)
SHIPPED_PLISTS = frozenset({"40c21dc91f5f2788cd015e2e2ee11545de9df4bfc8a6d6b4b5407e750b937001",
                            "7f502301dce38e46ab25e2be6e7dadac34a86b506dad84e91b9c3e43f47ba8bd"})


def service_env(manager_path: str = "") -> dict[str, str]:
    """The environment wb setup gives the web app's service (#1342, #1343): PATH with the
    directory of the Python running setup first (bin/wb re-execs into a 3.11+, so it is one), then
    setup's own PATH, then the manager's; and every set store.PATH_VARS (WB_HOME, WB_CHAT_TOKEN, ...),
    made absolute. A value with a newline is left out: neither file could carry it."""
    dirs = [os.path.dirname(sys.executable), *os.environ.get("PATH", "").split(os.pathsep),
            *manager_path.split(os.pathsep)]
    env = {"PATH": os.pathsep.join(dict.fromkeys(d for d in dirs if os.path.isabs(d)))}
    for var in store.PATH_VARS:
        if os.environ.get(var):
            env[var] = os.path.abspath(os.path.expanduser(os.environ[var]))
    return {k: v for k, v in env.items() if "\n" not in v}


def _systemd_dropin(env: dict[str, str]) -> str:
    def quoted(v: str) -> str:  # systemd's quoting; % is a specifier
        return v.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return (f"# {SERVICE_MARK} (#1342, #1343): the PATH and WB_* variables it ran with, so the web\n"
            "# app runs the same Python, OpenCode and probe as your shell. wb setup rewrites it; your own\n"
            "# `systemctl --user edit wb-chat` (override.conf) loads after it and wins.\n[Service]\n"
            + "".join(f'Environment="{k}={quoted(v)}"\n' for k, v in env.items()))


def _launchd_plist(env: dict[str, str]) -> bytes:
    import plistlib  # only here: wb setup's on macOS
    with open(PKG_ROOT / "launchd/workbench.chat.plist", "rb") as f:
        agent = plistlib.load(f)
    agent["EnvironmentVariables"] = env
    note = (f"<!-- {SERVICE_MARK} from launchd/workbench.chat.plist (#1342, #1343), with the PATH and "
            "WB_* variables it ran with. wb setup rewrites it; remove this line to keep your edits. -->\n")
    return plistlib.dumps(agent).replace(b"<plist ", note.encode() + b"<plist ", 1)


def _write_if_changed(at: Path, body: bytes) -> bool:
    try:
        if at.read_bytes() == body:
            return False
    except OSError:
        pass
    at.parent.mkdir(parents=True, exist_ok=True)
    tmp = at.with_name(at.name + ".tmp")
    tmp.write_bytes(body)
    os.replace(tmp, at)
    return True


def _came_up(stop: list[str]) -> str | None:
    """None when the service's chat answers within chat.START_WAIT, else wb setup's `--` line, the
    service stopped with ``stop`` and wb's own server started (chat.ensure): enable --now and
    bootstrap succeed when the server exits at once (exit 78: a Python 3.11+ not on the unit's
    PATH), and setup said `ok  kept up` over a web app left down for good (#1343)."""
    if chat.wait_up(chat.chosen_port(), None):
        return None
    _service_run(stop)
    got = chat.ensure(chat.port())
    console.say("server", f"{chat.service_name()} didn't answer: stopped", waited_s=chat.START_WAIT,
                own_server="started" if got["state"] in ("up", "started") else "didn't start either",
                why=None if got["state"] in ("up", "started") else console.foreign(got.get("why")))
    kept = ("wb started its own server instead" if got["state"] in ("up", "started")
            else f"and wb's own server didn't start either: {got.get('why')}")
    why = ("journalctl --user -u wb-chat" if not chat._macos()
           else f"launchctl print gui/$(id -u)/{chat.LAUNCHD_LABEL}")
    return (f"--  web app service: {chat.service_name()} didn't answer within {chat.START_WAIT} s, so "
            f"setup stopped it ({' '.join(stop)}) and {kept}; {why} says why, then wb setup again")


def install_service(force: bool = False) -> str | None:
    """wb setup's service for the web app (#1281), so it is up after a reboot with no Claude
    session open: on Linux, where `systemctl --user` answers, systemd/wb-chat.service linked into
    the user manager's unit directory with setup's environment in a drop-in (service_env,
    SERVICE_DROPIN), then daemon-reload, enable, and start (restart when the drop-in changed); on
    macOS the launchd agent written into ~/Library/LaunchAgents with that environment, enabled, and
    bootstrapped. First the server `wb server on` started is stopped (chat.stop_started), so the unit
    gets the port; a service whose chat doesn't answer then is stopped again and wb's own server
    started (_came_up). Its one line, or None where neither manager serves this HOME (WSL without
    systemd, a container, a HOME not the manager's: a test's, or sudo's), which the mod's `wb chat
    url` covers. Safe to run again. The user's off stays off: nothing is installed while the
    switch is."""
    if not chat.is_on():
        return "--  web app off: no service installed (wb server on, then wb setup)"
    if chat._macos():
        return _install_launchd()
    if (env := _user_systemd()) is None:
        return None
    units = Path(env.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd/user"
    at, to = units / "wb-chat.service", PKG_ROOT / "systemd/wb-chat.service"
    made, theirs = "", False
    if at.is_symlink() and at.resolve() == to.resolve():
        pass
    elif at.is_symlink() and force:
        at.unlink()
    elif at.is_symlink() or at.exists():
        theirs = True  # the user's own unit (a copy they edited): kept, and used
    if not theirs and not at.is_symlink():
        at.parent.mkdir(parents=True, exist_ok=True)
        at.symlink_to(to)
        made = " (linked)"
    changed = _write_if_changed(units / SERVICE_DROPIN, _systemd_dropin(service_env(env.get("PATH", ""))).encode())
    stopped = chat.stop_started()
    console.detail("server", "service install", unit="the user's own" if theirs else "linked now" if made else "linked",
                   dropin="changed" if changed else "as it was", own_server="stopped" if stopped else None,
                   then="restart" if changed else "start")
    for argv in (["systemctl", "--user", "daemon-reload"], ["systemctl", "--user", "enable", "wb-chat"],
                 ["systemctl", "--user", "restart" if changed else "start", "wb-chat"]):
        good, said = _service_run(argv)
        if not good:
            return _failed(argv, said, stopped)  # wb's own server, stopped above, is started again there
    if down := _came_up(["systemctl", "--user", "disable", "--now", "wb-chat"]):
        return down
    console.say("server", "kept up by systemd's wb-chat: enabled, " + ("restarted" if changed else "started"),
                unit=console.where(at), own_server="stopped" if stopped else None)
    return f"ok  web app kept up by systemd's wb-chat ({at}{', yours' if theirs else ' → ' + str(to)}{made})"


def _install_launchd() -> str | None:
    import pwd  # only here: Unix's, and wb setup's alone
    if not shutil.which("launchctl"):
        return None
    if Path(pwd.getpwuid(os.getuid()).pw_dir).resolve() != Path.home().resolve():
        return None  # launchd's agents run in the account's own home
    at = Path.home() / "Library/LaunchAgents" / f"{chat.LAUNCHD_LABEL}.plist"
    shipped = PKG_ROOT / "launchd/workbench.chat.plist"
    made, changed = "", False
    try:
        was = at.read_bytes()
    except OSError:
        was = None
    # an earlier setup's plain copy, an earlier release's (SHIPPED_PLISTS), or its own written one,
    # is wb's to rewrite; a copy the user edited (and took the mark off) is theirs: kept
    import hashlib
    theirs = not (was is None or was == shipped.read_bytes() or SERVICE_MARK.encode() in was
                  or hashlib.sha256(was).hexdigest() in SHIPPED_PLISTS)
    if not theirs:
        import plistlib
        with open(shipped, "rb") as f:
            base = plistlib.load(f).get("EnvironmentVariables", {}).get("PATH", "")
        changed = _write_if_changed(at, _launchd_plist(service_env(base)))
        made = " (written)" if changed else ""
    domain = f"gui/{os.getuid()}"
    target = f"{domain}/{chat.LAUNCHD_LABEL}"
    stopped = chat.stop_started()
    loaded = chat._unit_keeps_it()
    console.detail("server", "service install", plist="the user's own" if theirs else "written" if changed else "as it was",
                   own_server="stopped" if stopped else None, loaded=loaded)
    # Clear any persistent `launchctl disable` override (`wb server boot off`, #1949) before
    # bootstrap (which fails on a disabled label) and when an unchanged agent is already loaded.
    argv = ["launchctl", "enable", target]
    ok, said = _service_run(argv)
    if not ok:
        return _failed(argv, said, stopped)
    if loaded and changed:  # launchd reads a plist when it is bootstrapped
        _service_run(["launchctl", "bootout", target])
        loaded = False
    if not loaded:
        argv = ["launchctl", "bootstrap", domain, str(at)]
        good, said = _service_run(argv)
        if not good:
            return _failed(argv, said, stopped)
    if down := _came_up(["launchctl", "bootout", target]):
        return down
    console.say("server", f"kept up by launchd's {chat.LAUNCHD_LABEL}", plist=console.where(at),
                own_server="stopped" if stopped else None)
    return f"ok  web app kept up by launchd's {chat.LAUNCHD_LABEL} ({at}{', yours' if theirs else made})"


def cmd_setup(a):
    """Link `wb` onto PATH and /workbench into Claude Code's skills, from wherever this copy lives:
    the marketplace's clone (~/.claude/plugins/marketplaces/workbench) for users, a git clone for
    development (2026-11-16: the plugin install copies only mod/, so these two come from here);
    then the web app's service (install_service), unless --no-service. With --opencode, the
    OpenCode path's fallback (#1311): the wb link and the OpenCode plugin's entry
    (ocplugin.install), never Claude Code's skill link, which OpenCode would also list (it scans
    ~/.claude/skills: #1296, row 8); without it the same for an OpenCode user (_setup_opencode).
    With --done, only setup.json: First run is over. With --claude-code, only the Claude Code
    subscription's token for sandboxed turns (#1895: claude_code.setup, `claude setup-token` in
    the user's terminal, the token stored 0600 and never shown)."""
    if a.done:
        setup_done()
        sys.exit(0)
    if a.claude_code:
        from . import claude_code
        sys.exit(claude_code.setup())
    if _install_kind() == "opencode":
        # a generation directory OpenCode replaces on its next update and later removes: links, a
        # service unit and options naming it would outlive it, and pin the plugin to an old wb.
        # The checklist still: refused before it, First run's step 1 failed on the main OpenCode
        # install and its API keys line was never said (#1496, 2026-11-26)
        print(f"--  wb setup links nothing to OpenCode's install at {PKG_ROOT}: OpenCode replaces that "
              f"directory when it updates, and its plugin runs the wb it brings as it is. For wb in "
              f"your own terminal, a clone: git clone https://github.com/{ocplugin.REPO}, then bin/wb "
              f"setup --opencode there")
        print("first run:")
        for line in first_run(host="opencode"):
            print(line)
        print("next: wb doctor")
        sys.exit(0)
    opencode = _setup_opencode(a)
    if opencode and not a.opencode:
        print("--  set up for OpenCode (an OpenCode session, or its plugin and no Claude Code here), "
              "as --opencode: no Claude Code skill link")
    links = [(Path.home() / ".local/bin/wb", PKG_ROOT / "bin/wb")]
    if not opencode:
        links.append((context.claude_home() / "skills/workbench", PKG_ROOT / "skill/workbench"))
    bad = False
    for at, to in links:
        if at.is_symlink() and at.resolve() == to.resolve():
            print(f"ok  {at} → {to}")
            console.detail("wb", "setup: a link is as it should be", at=console.where(at))
            continue
        # a link to another copy is replaced: its refusal's --force was always the answer (#1322);
        # a real file or directory is the user's, left as it is
        was = os.readlink(at) if at.is_symlink() else None
        if was is not None:
            at.unlink()
        elif at.exists():
            bad = True
            print(f"BAD {at} is already there: left as it is")
            console.say("wb", "setup: BAD, a file is where the link goes: left as it is", at=console.where(at))
            continue
        at.parent.mkdir(parents=True, exist_ok=True)
        at.symlink_to(to)
        print(f"ok  {at} → {to} " + (f"(was {was})" if was is not None else "(made)"))
        console.say("wb", "setup: link replaced" if was is not None else "setup: link made", at=console.where(at),
                    to=console.where(to), was=console.where(was) or None)
    if opencode:
        try:
            n = 0
            for said in ocplugin.install():
                print(said)
                n += 1
            console.say("wb", "setup: the OpenCode plugin's entry is in place", lines=n)
        except RuntimeError as e:  # own_config's refusal: the change, to make by hand
            bad = True
            print(f"BAD {e}")
            # its refusal names the change, never the config (which can hold an apiKey)
            console.say("wb", "setup: BAD, the OpenCode plugin was not installed", err=console.err(e))
        try:  # the clone holding this user's patches, as wb patch init's is: a later init from a
            # marketplace install reuses it, never a second clone splitting them (#1321's finding 14)
            patches.note_install(PKG_ROOT)
        except (gitops.GitError, OSError) as e:
            console.detail("wb", "setup: this clone not noted as the one holding the user's patches", err=_log_why(e))
    for said in _completion_lines():  # wb's own files: written when they differ, nothing asked
        print(said)
    old = context.claude_home() / "skills/delegate"  # /delegate became /workbench (2026-11-17)
    if old.is_symlink() and not old.exists() and os.readlink(old).rstrip("/").endswith("skill/delegate"):
        old.unlink()
        print(f"ok  {old} removed: /delegate is now /workbench")
        console.say("wb", "setup: the old /delegate skill link removed", at=console.where(old))
    bindir = str(Path.home() / ".local/bin")
    if bindir not in os.environ.get("PATH", "").split(os.pathsep):
        if opencode:  # the plugin runs the wb its options name, whatever OpenCode's PATH
            print(f"--  {bindir} isn't on PATH: OpenCode's plugin runs {PKG_ROOT / 'bin/wb'} (its "
                  f"options), so only your own terminal lacks it. {path_advice(claude=False)}")
        elif mod_listed():  # the plugin's bin/ and the mod's lookup cover Claude Code (#1190)
            print(f"--  {bindir} isn't on PATH: Claude Code runs wb from the plugin's bin/ and the "
                  f"marketplace clone, so only your own terminal lacks it. {path_advice(claude=False)}")
        else:
            print(f"--  {bindir} isn't on PATH: Claude Code runs wb by name (the mod finds {bindir}/wb "
                  f"without it, #1200). {path_advice()}")
    if not a.no_service and (said := install_service(a.force)):
        print(said)
        # the service's step, as its one line says it (install_service's own lines tell each unit call)
        (console.say if not said.startswith("ok") else console.detail)(
            "wb", "setup: the web app's service", ok=said.startswith("ok"), said=console.foreign(said, 200))
        if said.startswith("ok") and (note := schedule.wsl_idle_note()):  # a WSL unit stops with the distro (#1511)
            print(f"--  {note}")
    try:  # a minute or two, said up front; a task started meanwhile goes first
        for line in optimize.start(if_due=True):
            print(f"--  {line}")
    except (RuntimeError, OSError) as e:
        console.detail("wb", "setup: wb optimize did not start", err=console.err(e))
    print("first run:")  # what a working setup still needs, each with its fix (#111)
    for line in first_run(host="opencode" if opencode else "claude-code"):
        print(line)
    if chat.is_on():  # where the web app is: setup printed no word of it (#1355)
        print("--  " + story.text("link.where", "opencode" if opencode else "claude-code"))
    print("next: wb doctor")
    console.say("wb", "setup ended", host="opencode" if opencode else "claude-code", bad=bad,
                service=None if a.no_service else "asked", copy=console.where(PKG_ROOT))
    sys.exit(1 if bad else 0)


def cmd_completion(a):
    """`wb completion bash|zsh|fish`: the script, from the parser (completion.py). --refresh is
    wb update's, run through the updated copy: the installed files that changed, rewritten."""
    if a.refresh:
        for line in completion.install(refresh=True):
            print(line)
        return
    if not a.shell:
        die("which shell: wb completion bash, zsh or fish", 2)
    sys.stdout.write(completion.script(a.shell))


def cmd_man(a):
    sys.stdout.write(completion.man_page())


def _completion_lines() -> list[str]:
    """wb setup's completion and man page (completion.install): never a failure of setup."""
    try:
        return completion.install()
    except Exception as e:  # noqa: BLE001: a convenience; the rest of setup goes on
        console.say("wb", "setup: wb's completion and man page could not be written", err=console.err(e))
        return [f"--  couldn't write wb's completion: {e}"]


def _setup_opencode(a) -> bool:
    """Whether `wb setup` takes the OpenCode path: --opencode; or run from an OpenCode driver's
    shell (the Workbench agent runs First run's plain `wb setup` through the clone's bin/wb); or
    the OpenCode plugin installed and no Claude Code here (no `claude` on PATH, nothing Claude
    Code writes in its config directory, workbench not in its plugins). Without --opencode a clone's setup always
    took Claude Code's path: an OpenCode user got a ~/.claude/skills link OpenCode lists too, so
    /workbench twice, and Claude Code's First run lines (2026-12-02: "opencode is first class").
    With both, or neither, Claude Code's, as before."""
    if a.opencode or store.caller_kind() == "opencode":
        return True
    # what Claude Code itself makes, never ~/.claude alone: an earlier setup's skill link made that
    ran = any((context.claude_home() / f).exists() for f in ("projects", "settings.json", "plugins"))
    if store.caller_kind() == "claude" or shutil.which("claude") or ran or _claude_has_workbench():
        return False
    try:
        return any(f["kind"] != "off" for f in ocplugin.installs())
    except (RuntimeError, OSError) as e:  # a config that can't be read: doctor says so
        console.detail("wb", "setup: OpenCode's config could not be read, so Claude Code's path is taken",
                       err=console.err(e))
        return False


SETUP_DONE = "setup.json"


def setup_done() -> None:
    """`wb setup --done`, First run's last step: $WB_HOME/setup.json, so neither host's /workbench
    sends FIRSTRUN_NOTE again. Guessing "set up" from a role on API missed an install whose roles
    were set before setup finished, so First run never came back (#1606, 2026-11-27). Ungated:
    either driver, Claude or OpenCode's, runs it; a second call keeps the first `done`."""
    path = store.home() / SETUP_DONE
    was = store.read_json(path)
    if isinstance(was, dict) and was.get("done"):
        print(f"ok  setup done already ({was['done']})")
        return
    when = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    store.write_json(path, {"done": when, "version": __version__})
    print(f"ok  setup done ({when}): /workbench now goes straight to work")


def _tool_version(argv: list[str]) -> tuple[bool, str]:
    began = _STOPWATCH()
    try:
        r = subprocess.run([*argv, "--version"], capture_output=True, text=True, timeout=30)
        _log_child([*argv, "--version"], began, r)
        return r.returncode == 0, r.stdout.strip() or r.stderr.strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        _log_child([*argv, "--version"], began, e=e)  # not installed is an answer: said by the caller's line
        return False, f"not found ({e})"


# wb setup's first run with an API key stored and no local model (#1024): the GPU is optional
NO_SERVER_OPTIONAL = ("--  no model server answers here (optional: an API role can do the coding; for a "
                      "local model, run /workbench)")
NO_LOCAL_OPTIONAL = "--  no local model registered (optional: an API role can do the coding; run /workbench)"
NO_KEY = ("--  no API key connected (optional: /connect in OpenCode adds a provider, then /workbench "
          "sets the roles; or, with no key and no account, /workbench can try it on OpenCode's free "
          "models, whose provider may keep or train on the code)")  # #1193


def _held_elsewhere(pid: str, key: str) -> str:
    """A provider whose key the keyhole can't hold, as wb setup says it (decision 6); one in the
    environment has its own line (api_key_lines, #1189)."""
    own = models.signin(pid)  # a ChatGPT or OpenCode Console sign-in (#1191)
    return {"oauth": f"{pid} is signed in with {own[0] if own else 'OAuth'}",
            "signing": f"{pid} signs with a cloud login",
            "config": f"{pid}'s key is written in {models._key_file(pid)}"}.get(key, f"{pid}'s key is {key}")


def _holds_key(mid: str) -> bool:
    """Whether a role's API model runs on a key wb holds (runner.needs_keyhole): not an Ollama
    cloud model, whose login this machine's Ollama holds, nor a keyless free one. connected()
    leaves the GPU side's `ollama` out, so wb setup told a user with every role on an Ollama
    cloud model that those tasks "can't start" until /connect added a key, which changes nothing
    for Ollama (#1242, 2026-11-24). A model the catalog can't find, or a read that fails, counts
    as needing one: its line stays as it was."""
    try:
        m = models.lookup(mid)
    except (RuntimeError, OSError):
        return True
    return m is None or runner.needs_keyhole(m)


def api_key_lines(keys: dict | None) -> list[str]:
    """wb setup's API keys (#1024), from models.connected(): one `ok` line for the providers with
    a stored key and which roles use them, one `--` line for those whose key wb can't hold
    outside the lane (an environment variable, OAuth, a cloud login) with the fix, one for each
    key written in a config file (remove it there, #1075), one for a stored key on a package the
    keyhole can't carry (models.unspoken_providers, #1066), and one for each provider a role on API
    uses with no key at all, required (#1067), never for a model that needs none held (_holds_key,
    #1242), nor for roles on OpenCode Zen's free models, which need none (models.keyless_free,
    #1193); else NO_KEY for none; nothing when `auth list` can't be read."""
    if keys is None:
        return []
    try:
        doc = routes.read()
    except routes.RoutesError:
        doc = None
    uses = {} if doc is None else {r: doc["roles"][r]["api"].split("/", 1)[0] for r in routes.roles_of(doc)
                                   if routes.effective_via(doc, r) == "api" and doc["roles"][r].get("api")
                                   and _holds_key(doc["roles"][r]["api"])}
    # a provider a role on API uses with no key at all: required, not NO_KEY's "optional" (#1067)
    unkeyed, keyless = {}, {}
    for r, p in uses.items():
        if p not in keys:
            free = models.keyless_free(models.lookup(doc["roles"][r]["api"], cached=True))
            (keyless if free else unkeyed).setdefault(p, []).append(r)
    # OpenCode's one terminal command for the key, not its TUI's /connect (#1189)
    need = [f"--  no API key for {p}, which {' and '.join(rs)} use{'s' if len(rs) == 1 else ''}: "
            f"`{keyhole.login(p)}` in a terminal adds it (required: those tasks can't start without it)"
            for p, rs in unkeyed.items()]
    need += [f"ok  no API key needed for {p}'s free models, which {' and '.join(rs)} "
             f"use{'s' if len(rs) == 1 else ''} ({privacy.FREE_LINE})" for p, rs in keyless.items()]
    if not keys:
        return need or [NO_KEY]
    out = []
    # a key in this environment's variable that the keyhole reads runs as a stored one (#1189);
    # Copilot's sign-in is held as a key (#1191): `ok` beside the stored ones
    stored = [p for p, k in keys.items() if models.key_runs(p, k["key"])]
    # a stored key on a package the keyhole can't carry read `ok`, and every task failed (#1066)
    odd = models.unspoken_providers(stored)
    if stored := [p for p in stored if p not in odd]:
        used = [r for r, p in uses.items() if p in stored]
        said = ("" if doc is None else "; no role uses one yet" if not used else
                f"; {' and '.join(used)} use{'s' if len(used) == 1 else ''} it" if len(stored) == 1 else
                "; " + ", ".join(f"{r} uses {uses[r]}" for r in used))
        held = {p: "stored via /connect" if keys[p]["key"] == "stored" else "signed in to Copilot"
                if keys[p]["key"] == "copilot" else f"key from ${keys[p]['key'][4:]}" for p in stored}
        out.append(f"ok  API keys: {', '.join(f'{p} ({held[p]})' for p in stored)}{said}")
    other = [(p, k["key"]) for p, k in keys.items() if p not in stored and p not in odd]
    # a variable the keyhole can't read from (one agents get too, unset, or named where the
    # agent's OpenCode expands it): its own fix, which the line says (#1189)
    out += [f"--  {p}'s key is in ${k[4:]}, which wb can't use: {models.env_why(p, k[4:])}"
            for p, k in other if k.startswith("env:")]
    other = [x for x in other if not x[1].startswith("env:")]
    # a key written in a config file: /connect alone changed nothing while the apiKey stayed, so
    # the line said "/connect stores a key it can" to a user who had (#1075, 2026-11-23)
    written, other = [p for p, k in other if k == "config"], [x for x in other if x[1] != "config"]
    if other:
        if len(other) == 1 and other[0][1] == "oauth" and (own := models.signin(other[0][0])):
            # the provider's own cause (#1191): ChatGPT's and the OpenCode Console's tokens rotate
            out.append(f"--  {other[0][0]} is signed in with {own[0]}: {own[1]}, so wb can't hold "
                       f"it outside the lane; {own[2]}")
        elif len(other) == 1 and other[0][1] == "oauth":
            out.append(f"--  {other[0][0]} is signed in with OAuth: wb can't hold that outside the lane; an API "
                       "key through /connect works")
        else:
            out.append(f"--  {', '.join(_held_elsewhere(p, k) for p, k in other)}: wb can't hold "
                       f"{'that' if len(other) == 1 else 'those'} outside the lane; /connect stores a key it can")
    out += [f"--  {_held_elsewhere(p, 'config')}: remove its apiKey there, and store the key with /connect"
            for p in written]
    if odd:
        one, nopkg = len(odd) == 1, "no provider package"
        names = ", ".join(f"{p} ({pkg or nopkg})" for p, pkg in odd.items())
        out.append(f"--  {names}: the keyhole doesn't speak {'its' if one else 'their'} API, so wb can't run "
                   f"{'its' if one else 'their'} models; another provider's key works")
    return out + need


def first_run(host: str = "claude-code") -> list[str]:
    """wb setup's checklist, one line each: OpenCode 2.x, a model server answering, a registered
    model, the API keys OpenCode holds (#1024), Landlock; a missing one says how to get it. It
    names no model: Claude picks one for this machine (wb scout), so a newer one slots in without a
    code change. With an API key stored and no local model, the GPU lines read as optional.
    ``host``: "opencode" (wb setup --opencode, or from OpenCode's install) names /workbench in
    OpenCode, not Claude Code (#1496)."""
    out = []
    good, said = _tool_version(runner.opencode_bin())
    major = re.search(r"(\d+)\.\d+", said) if good else None
    if not good:
        out.append(f"--  OpenCode isn't installed: install OpenCode 2.x: {runner.OPENCODE_GET}")
    elif major and int(major[1]) < 2:
        out.append(f"--  opencode {said}: workbench needs OpenCode 2.x: {runner.OPENCODE_GET}")
    else:
        out.append(f"ok  {said if said.lower().startswith('opencode') else 'opencode ' + said}")
    try:
        found = models.discover()
    except RuntimeError:  # an OpenCode config that doesn't parse: wb doctor says which
        found = {}
    on_windows = []
    if models._fake():
        answering = bool(found)
    else:
        answering = any(models.ollama_answers(p["root"]) or
                        isinstance(models._get(f"{p['root']}/v1/models", timeout=1), dict)
                        for p in models.providers().values())
        answering = answering or models.ollama_answers(models.ollama_root_here())
        if not answering:
            here = models.servers_here()[1]
            on_windows = [x for x in here if x.get("windows")]
            answering = len(here) > len(on_windows)
    keys = models.connected() if good else None  # an API key makes a local model optional (#1024)
    try:  # and so does every role on API, key or not: the key line then says it is required (#1067)
        doc = routes.read()
        api_only = all(routes.effective_via(doc, r) == "api" for r in routes.ROLES)  # the built-ins: a custom role is extra
    except routes.RoutesError:
        api_only = False
    stored = not found and (api_only or any(models.key_runs(p, k["key"]) for p, k in (keys or {}).items()))
    # a key stored that the cache doesn't list as stored (none yet, or one read before /connect):
    # the pane's API settings read this cache (#1069); an OpenCode config that doesn't parse
    # stops no checklist (the review of #1067, 2026-11-23: wb setup exited 1 at it)
    cached = models._read_hosted().get("providers") or {}
    if any(k["key"] in models.HELD_KEYS and (cached.get(pid) or {}).get("key") != k["key"]
           for pid, k in (keys or {}).items()):
        try:
            models.hosted_doc(fresh=True)
        except (RuntimeError, OSError) as e:
            console.detail("wb", "first run: OpenCode's catalog could not be read afresh", err=console.err(e))
    if not answering and on_windows:  # WSL2: answering at the Windows host only (#663)
        out.append(f"--  a model server answers on Windows at {on_windows[0]['root']} (usually "
                   f"{on_windows[0]['usually']}): it needs local: true (wb remote "
                   f"{on_windows[0]['windows']} for an Ollama; else local: true for its provider "
                   f"in {models.overrides_path()}, then wb model add <p>/<m> --url "
                   f"{on_windows[0]['root']}/v1)")
    else:
        out.append("ok  a model server answers" if answering else NO_SERVER_OPTIONAL if stored else
                   "--  no model server answers here: start yours, or run /workbench and it "
                   "lays out the ones that fit this machine; any OpenAI-compatible server works "
                   "(wb model add <p>/<m> --url <baseURL>)"
                   + (f"; {models.WSL_NAT}" if models.windows_host() else ""))
    out.append(f"ok  {len(found)} local model(s) registered" if found else NO_LOCAL_OPTIONAL if stored else
               ("--  no local model registered yet: run /workbench in OpenCode (the Workbench agent), and "
                "it picks one for this machine (wb scout)" if host == "opencode" else
                "--  no local model registered yet: run /workbench in Claude Code, and Claude picks one "
                "for this machine (wb scout)"))
    # a provider of the user's that discovery passed over (another host, not opted in): its fix
    # here too, as wb doctor and wb models say it; wb setup said nothing of it (#1109, 2026-11-23).
    # One on a public host may be a hosted one added by hand: /connect too (#1109's review)
    if not found and (skipped := _skipped()):
        lan = _off_lan()
        out.append("--  " + "; ".join(
            f"provider {pid}: {why}" + (f"; {CONNECT_TOO}" if "isn't this machine" in why and pid not in lan else "")
            for pid, why in skipped))
    out += api_key_lines(keys)
    v = lane.abi()
    out.append(f"ok  Landlock ABI {v}: each agent writes only inside its task" if v else
               "ok  Seatbelt: each agent writes only inside its task" if lane.kind() == "seatbelt" else
               "--  no lane here: agents run unconfined (on Linux, a 5.13+ kernel with Landlock "
               "on; on macOS, /usr/bin/sandbox-exec)")
    return out


TRY = PKG_ROOT / "workbench" / "try"  # wb try's sample: project/, spec.md, check.py (the hidden check)


def try_dir() -> Path:
    """Where wb try's samples go: beside the skill library, never in the state directory, which
    the lane hides from agents: the first real run's agent had no git there, its worktree's git
    directory being the sample's (#164)."""
    return skills.library().parent / "try"


def cmd_try(a):
    """A sample task that proves the setup: a tiny project copied into try_dir()/<n>, set up
    as wb init sets any project up, its spec started as a trivial trial (never the router's
    evidence), and the hidden check printed for Claude to run at review (#112)."""
    if a.model:  # before any copy: an API start meets a dialog the mod can't show for try-<n>
        try:
            m = models.resolve(a.model)
        except KeyError:
            m = None  # wb start says why
        if m is not None and m.kind == "api":
            die(f"{m.id} is an API model: wb try runs on GPU models only", 3)
    base = try_dir()
    n = 1 + max((int(p.name) for p in base.glob("*") if p.name.isdigit()), default=0)
    while store.Task(f"try-{n}").exists:  # task names are never reused
        n += 1
    d = base / str(n)
    name = f"try-{n}"
    # the Python wb runs on, not PATH's python3: on RHEL 8 that is 3.6, and the untouched base
    # failed its tests (#530)
    py = shlex.quote(sys.executable)
    # unsigned, its first commit and its accept's: a throwaway sample, and a key that needed
    # unlocking failed wb try at once, or with a terminal (WSL2) hung it on a prompt (#1226)
    argv = ["start", name, "--spec", str(TRY / "spec.md"), "--repo", str(d), "--size", "trivial",
            "--trial", "--no-sign", "--test", f"{py} -m unittest",
            *(["--model", a.model] if a.model else []),  # it queues behind the GPU's holders (#1322)
            # wb start's down-server refusal names --force, which wb try once refused as an
            # unknown argument: with Ollama or LM Studio not started, the advised retry died on
            # exit 2 (#1297, 2026-11-24)
            *(["--force"] if a.force else [])]
    try:
        # the copy and its init inside: wb init refusing (no git identity, a home that is a
        # git repo) left try/<n> behind, one more at each retry (#530)
        # without Python's caches: one left in the clone's sample (its tests run in place) made
        # wb init refuse the copy as generated files (2026-11-21)
        shutil.copytree(TRY / "project", d, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        with redirect_stdout(io.StringIO()):
            cmd_init(argparse.Namespace(dir=str(d), no_sign=True))
        s = parser().parse_args(argv)
        s.f(s)
    except BaseException:  # refused (the GPU busy, no model): no sample left behind without a task
        if not store.Task(name).exists:
            _rmtree_said(d, "wb try's sample project")
        raise
    print(f"the sample project: {d}")
    print(f"hidden check, at review: {py} {shlex.quote(str(TRY / 'check.py'))} "
          f"{shlex.quote(str(store.Task(name).worktree))}")


def cmd_remote(a):
    """Another machine's Ollama as this one's models: its provider, marked local, and each
    tool-capable model it has pulled registered as wb model add would (#114); --remove undoes it."""
    if a.remove:
        try:
            pid, names = models.remove_remote(a.host)
        except RuntimeError as e:
            die(str(e))
        print(f"removed {pid} from OpenCode's config" + (f", with {', '.join(names)}" if names else ""))
        return
    try:
        pid, root, names = models.add_remote(a.host, a.port)
    except RuntimeError as e:
        die(str(e))
    print(f"{pid}: the Ollama at {root}, marked local in {models.overrides_path()}")
    if not names:
        print(f"--  it has no model with tool calls pulled: pull one there, then wb remote {a.host} again")
        return
    for name in names:
        out, err = io.StringIO(), io.StringIO()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                # every flag of wb model's parser: #1135's price flags, missing here, made
                # every wb remote die on an AttributeError (caught integrating, 2026-11-23)
                cmd_model(argparse.Namespace(action="add", id=f"{pid}/{name}", sizes=[], pull=False,
                                             url=None, start=None, stop=None, label=None,
                                             context=a.context, delete=False, price_in=None,
                                             price_out=None, cache_read=None, cache_write=None,
                                             clear=False, thinking=False))
            print(out.getvalue().splitlines()[0])
        except SystemExit:  # die: why this one wasn't registered, and the rest go on
            print(f"--  {pid}/{name}: {err.getvalue().strip().removeprefix('wb: ')}")
            console.say("wb", "remote: one of its models was not registered, the rest go on", model=f"{pid}/{name}",
                        said=_log_refusal())
    print("next: wb models (where each one ranks); wb optimize start measures them")


UPDATE_EVERY = 7 * 24 * 3600  # the mod's weekly check (wb update --check --if-due)


def _fetch_origin() -> None:
    """The update check's fetch: never prompts and never hangs. The user's own ssh command
    (GIT_SSH_COMMAND, GIT_SSH, core.sshCommand) is kept, as replacing it picked the wrong key for
    good; with none, ssh runs in BatchMode. No terminal, so nothing can ask, and a time limit
    inside the mod's (the 2026-11-16 audit). From the remote the branch's upstream is on
    (`branch.<name>.remote`), origin only when there is none: a fork's clone tracking
    `upstream/main` read "already up to date" against a stale ref, and a clone with no origin
    couldn't check at all (#875, Claude's audit of 1.90.24)."""
    branch = gitops.git(PKG_ROOT, "symbolic-ref", "-q", "--short", "HEAD", check=False).strip()
    remote = branch and gitops.git(PKG_ROOT, "config", f"branch.{branch}.remote",
                                   check=False).strip() or "origin"
    if remote == ".":  # its upstream is a local branch: nothing to fetch
        return
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "SSH_ASKPASS_REQUIRE": "never"}
    ssh = "the user's"
    if not (env.get("GIT_SSH_COMMAND") or env.get("GIT_SSH")
            or gitops.git(PKG_ROOT, "config", "core.sshCommand", check=False).strip()):
        env["GIT_SSH_COMMAND"], ssh = "ssh -o BatchMode=yes -o ConnectTimeout=15", "BatchMode"
    # the update's one call to the network, at verbose: the remote's name (never its URL, which can
    # hold a credential), whose ssh command it ran with, its exit and time, or that it timed out
    argv, began = ["git", "-C", str(PKG_ROOT), "fetch", "-q", "--", remote], _STOPWATCH()
    try:
        r = subprocess.run(argv, env=env, capture_output=True, stdin=subprocess.DEVNULL, start_new_session=True,
                           timeout=FETCH_SECS)
    except subprocess.TimeoutExpired as e:
        _child_ran("update", argv, began, e=e, remote=remote, ssh=ssh)
        raise gitops.GitError(f"{remote} didn't answer in {FETCH_SECS}s") from None
    _child_ran("update", argv, began, r, remote=remote, ssh=ssh)
    if r.returncode:
        # git's arguments and its answer apart, for the operator's log (console.py): the answer can
        # name the remote's URL, a credential in it too
        said = r.stderr.decode("utf-8", "replace").strip()
        raise gitops.GitError(said or "git fetch failed", argv=["fetch", "-q", "--", remote], err=said)


FETCH_SECS = 60  # under the mod's 120 s for a wb command


def _mod_behind() -> str | None:
    """A clone's Claude Code mod older than the clone: the commit Claude Code installed it from
    (installed_plugins.json, `gitCommitSha`) when the clone's mod/ has changed since. Claude Code
    runs that cached copy, which only `claude plugin update` refreshes; a clone pulled by hand
    said "up to date" while every new session opened a four-day-old pane, no splash, no modeline
    (2026-11-21). None when it is current, not installed from this clone, or unreadable."""
    try:
        rows = json.loads((plugins_dir() / "installed_plugins.json").read_text()
                          ).get("plugins", {}).get("workbench@workbench") or []
    except (OSError, ValueError, AttributeError):
        return None
    for row in rows if isinstance(rows, list) else []:
        sha = row.get("gitCommitSha") if isinstance(row, dict) else None
        if not (isinstance(sha, str) and sha):
            continue
        argv, began = ["git", "-C", str(PKG_ROOT), "diff", "--quiet", sha, "HEAD", "--", "mod"], _STOPWATCH()
        r = subprocess.run(argv, capture_output=True, stdin=subprocess.DEVNULL)  # 1: changed; 128: not this clone's
        _child_ran("update", argv, began, r)
        if r.returncode == 1:
            return sha[:7]
    return None


def _install_kind() -> str:
    """"marketplace": this copy is Claude Code's own clone, which its update re-clones; "opencode":
    OpenCode's install, a package in its package cache that OpenCode replaces, no git clone
    (ocplugin.runs_from_cache: git's errors were said for it, #1311's third review); "clone":
    one the user owns (a developer's, or wb patch init's). Under either plugins root the mod's
    gateConf counts: <CLAUDE_CONFIG_DIR or ~/.claude>/plugins, and CLAUDE_CODE_PLUGIN_CACHE_DIR,
    where Claude Code keeps the marketplace clone when it is set: read there as the user's own,
    wb update skipped the rescue and Claude Code's re-clone wiped the local commits (#1099,
    2026-11-23)."""
    if ocplugin.runs_from_cache():
        return "opencode"
    here = PKG_ROOT.resolve()
    return "marketplace" if any(here.is_relative_to((r / "marketplaces").resolve()) for r in _plugin_roots()) else "clone"


def _claude_has_workbench() -> bool:
    """Whether Claude Code has workbench: the mod installed, or its marketplace known in either
    plugins root (known_marketplaces.json's `workbench`)."""
    if mod_listed():
        return True
    for r in _plugin_roots():
        try:
            if "workbench" in store.read_json(r / "known_marketplaces.json", {}):
                return True
        except (OSError, ValueError, TypeError):
            pass
    return False


def _plugin_roots() -> list[Path]:
    roots = [context.claude_home() / "plugins"]
    if cache := os.environ.get("CLAUDE_CODE_PLUGIN_CACHE_DIR"):
        roots.append(Path(os.path.expanduser(cache)))
    return roots


def _marketplace_clone() -> Path | None:
    """The git clone Claude Code's marketplace update re-clones: this copy on a marketplace
    install; from any other, known_marketplaces.json's `workbench` installLocation (or the usual
    place) when it is a git clone under a plugins root's marketplaces/. A developer clone's wb
    update rescued only itself, and the re-clone wiped that clone's commits, exit 0, nothing in
    rescued/ (#1326, 2026-11-24). A directory marketplace is never re-cloned, so it isn't one."""
    if _install_kind() == "marketplace":
        return PKG_ROOT
    roots, here = _plugin_roots(), PKG_ROOT.resolve()
    found = []
    for r in roots:
        try:
            at = store.read_json(r / "known_marketplaces.json", {}).get("workbench", {}).get("installLocation")
        except (OSError, ValueError, AttributeError):
            at = None
        found += [Path(os.path.expanduser(at))] if isinstance(at, str) and at else []
    for d in [*found, *(r / "marketplaces" / "workbench" for r in roots)]:
        d = d.resolve()
        if d == here or not d.is_dir() or not any(d.is_relative_to((r / "marketplaces").resolve()) for r in roots):
            continue
        top = subprocess.run(["git", "-C", str(d), "rev-parse", "--show-toplevel"], capture_output=True,
                             text=True, stdin=subprocess.DEVNULL)
        if top.returncode == 0 and Path(top.stdout.strip()).resolve() == d:
            return d
    return None


def _running(live, a) -> str:
    """The running tasks, each with whose it is, for a refusal (#694)."""
    mine = {t.name for t in _scope(live, *_caller(a))[0]} if _caller(a)[1] else set()
    return ", ".join(t.name + (" (this session's)" if t.name in mine else f" ({_whose(t)})") for t in live)


UPDATE_IDLE = "update-when-idle.json"  # $WB_HOME: the queued update's waiter, {pid, start, at} (#1720)


def _queue_update(live, a) -> str:
    """`wb update --when-idle` with tasks running: a detached waiter (wb update --idle-wait, its
    output in update-when-idle.log) that updates once no runner is alive, one at a time; its line
    (#1720, the nagcheck, 2026-12-03: the refusal had the driver ask the user to stop or wait)."""
    path = store.home() / UPDATE_IDLE
    got = store.read_json(path, {}) or {}
    pid = got.get("pid") if isinstance(got, dict) else None
    if isinstance(pid, int) and got.get("start") is not None and models._started(pid) == got.get("start"):
        console.say("update", "queued already: it runs once the running tasks finish", tasks=len(live), waiter=pid)
        return f"update queued already: it runs once the running tasks finish ({_running(live, a)})"
    with open(store.home() / "update-when-idle.log", "a") as log:
        proc = detach([sys.executable, "-X", "utf8", str(PKG_ROOT / "bin" / "wb"), *_asked(), "update", "--idle-wait"],
                      cwd=PKG_ROOT, stdout=log, stderr=log)  # _asked: a page's update is still the page's once it ran
    store.write_json(path, {"pid": proc.pid, "start": models._started(proc.pid), "at": store.now()})
    console.say("update", "queued: it runs once the running tasks finish", tasks=len(live), waiter=proc.pid)
    return (f"update queued: it runs once the running tasks finish ({_running(live, a)}); "
            "wb update --stop runs it now")


def _idle_wait() -> None:
    """The queued update's waiter: until no task's runner is alive (looked at every 30 s). A line
    of the operator's log when the count it waits on changes, never one a look."""
    seen = None
    while n := sum(1 for t in store.all_tasks() if runner_alive(t)):
        if n != seen:
            console.say("update", "waiting for the running tasks", tasks=n)
            seen = n
        time.sleep(30)
    (store.home() / UPDATE_IDLE).unlink(missing_ok=True)


# The Console's Update, as the web's own child answers it (2026-12-06): the update itself runs
# detached, since it outlasts Settings' wait for a row's command (60 s) and the server that child
# answers for restarts under it; each step is a line of the operator's log
UPDATE_SOON = "updating Workbench: the log says each step, and the web app restarts itself onto new code"
# One update at a time (the review, 2026-12-06): the page's Update answers in a second and shows
# nothing for a minute, so it is pressed again, and two updates then fetched, merged and ran the
# plugin steps side by side, the loser's failure a `step failed … index.lock` in the log. The
# update that runs holds $WB_HOME/locks/update.lock (never a check, never the queued one's wait for
# the tasks); a second one, typed or pressed, is refused with these words
UPDATE_RUNS = "an update is already running: the log says its steps (wb logs)"


def _update_lock() -> Path:
    return store.home() / "locks" / "update.lock"


def _update_runs() -> bool:
    """Whether an update holds the lock now, asked without waiting and without keeping it (the
    page's click, which only hands its update on)."""
    try:
        with store.locked(_update_lock(), blocking=False):
            return False
    except BlockingIOError:
        return True
    except OSError:  # a lock that can't be made is nobody's: the update itself says what is wrong
        return False


def _no_check(e) -> None:
    """die for a fetch or a count that failed. Its record says git's call through console.argv and
    git's answer as foreign text (cli._git_said), never the message whole."""
    git = _git_said(e)
    die(f"couldn't check for an update: {e}", said=f"couldn't check for an update: {git}" if git else None)


def cmd_update(a):
    """Bring this copy up to date with its origin: the marketplace's clone through Claude Code
    (which also refreshes the mod's cached copy), a developer's clone with a fast-forward pull,
    and a clone's patches on branch `local` rebased onto the news (#1005).
    --check only says whether there is news; --if-due asks the network at most weekly.
    --when-idle, with tasks running, queues it for when they finish (_queue_update, #1720).

    An update's progress and outcome are lines of the operator's log, src `update`, whoever runs it
    (the owner, 2026-12-06: the Console's Update is detached and has no other place to say them, and
    a queued one's failure lay in update-when-idle.log, which nothing reads): started (or asked, the
    web's own child), fetched, queued, each step's failure, updated or nothing new, the web app's
    restart, done; and failed with the refusal's words, wherever it left. A check says a line only
    when the count it found is news. One update runs at a time (UPDATE_RUNS)."""
    check, began, waiter = a.check or a.if_due, _STOPWATCH(), getattr(a, "idle_wait", False)
    # the Console's Update (2026-12-06): the page's press, which the web's own child hands on
    web = not check and store.web_child() and not waiter
    try:
        if waiter:  # before the lock: `wb update --stop` typed meanwhile is the update that runs
            _idle_wait()
        with contextlib.ExitStack() as held:
            if not (check or web):
                try:
                    held.enter_context(store.locked(_update_lock(), blocking=False))
                except BlockingIOError:
                    die(f"wb update: {UPDATE_RUNS}")
            ran = _update(a, web)
    except SystemExit as e:
        if not check and e.code not in (0, None):
            msg, ready = (*_DIED, None, None)[:2]
            console.say("update", "failed", by=_ran_by(),
                        why=console.scrub(ready)[:SAID_MAX] if ready is not None else _said(msg or "", []))
        raise
    except Exception as e:  # a patch that conflicts, a git call that failed: main's die says it
        if not check:
            console.say("update", "failed", by=_ran_by(), why=_git_said(e) or console.err(e))
        raise
    if ran:
        console.say("update", "done", s=f"{_STOPWATCH() - began:.1f}")


def _update(a, web: bool = False) -> bool:
    """cmd_update's work. True for an update that ran to its end, False for a check, the page's
    update handed on (``web``: detached), one queued, or OpenCode's install."""
    # the Console's Update (2026-12-06): the owner's alone, with restart's refusals, said at the
    # click before anything is written. Only the page's: a scheduled backlog's own wb update is an
    # expected caller (in_service)
    if web:
        _owners_alone("wb update", "updates the user's Workbench", "Workbench updates", "updates their Workbench")
        if _update_runs():  # pressed again while the first still fetches: refused where someone hears it
            die(f"wb update: {UPDATE_RUNS}")
    kind = _install_kind()
    if kind == "opencode":  # nothing of wb's to pull or rebase: never a git error (#1311's third review)
        print(f"OpenCode's install at {PKG_ROOT}: {ocplugin.updated_by()}" if a.check else
              f"wb update leaves OpenCode's install at {PKG_ROOT} to OpenCode: {ocplugin.updated_by()}")
        if not (a.check or a.if_due):
            console.say("update", "left to OpenCode: it updates its own install", by=_ran_by())
        return False
    if kind == "clone" and not a.check and patches.branch(PKG_ROOT) == patches.PATCH_BRANCH:
        patches.note_install(PKG_ROOT)  # the mod reads which clone holds the patches (#1005)
    path = store.home() / "update.json"
    last = store.read_json(path, {})
    if a.if_due:  # it pulled and updated at once, weekly or not (#602): it only checks (#1322)
        a.check = True
    # a `local` made with a plain `git switch -c local`, as the texts said, tracked nothing: both
    # paths died raw, "fatal: no upstream configured" (#1327, 2026-11-24). Set, else named
    tracked = patches.track_upstream(PKG_ROOT) if kind == "clone" else None
    if kind == "clone" and (fix := patches.no_upstream(PKG_ROOT)):
        die(f"couldn't check for an update: {fix}")
    if a.check:
        quiet = os.environ.get("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC")
        if a.if_due and (quiet or time.time() - last.get("checked_at", 0) < UPDATE_EVERY):
            try:  # no network: the last fetch's upstream against HEAD as it is now, which a hand
                # pull or Claude Code's own update moved (a stale count toasted for a week: the audit)
                behind = int(gitops.git(PKG_ROOT, "rev-list", "--count", "HEAD..@{u}"))
            except (gitops.GitError, ValueError):
                behind = last.get("behind", 0)
            console.detail("update", "check answered without the network", behind=behind)
        else:
            store.write_json(path, {**last, "checked_at": time.time()})  # a killed check waits too
            try:
                _fetch_origin()
                behind = int(gitops.git(PKG_ROOT, "rev-list", "--count", "HEAD..@{u}"))
            except gitops.GitError as e:
                _no_check(e)
            store.write_json(path, {"checked_at": time.time(), "behind": behind, "kind": kind})
            # the hosts ask weekly and the page whenever Check is pressed: a line when the answer is
            # news (a count that moved), each look at verbose
            (console.say if behind != last.get("behind", 0) else console.detail)(
                "update", f"checked: {behind} new commit(s)" if behind else "checked: nothing new",
                by=_ran_by(), was=last.get("behind") if isinstance(last.get("behind"), int) else None)
        stale = _mod_behind() if kind == "clone" and not behind else None
        try:  # Claude Code's update would re-clone over them: "up to date" hid that (#1005)
            mine = kind == "marketplace" and bool(patches.local_changes(PKG_ROOT))
        except gitops.GitError:
            mine = False
        news = (f"update available: {behind} new commit(s); /workbench-update (or wb update) installs it"
                if behind else f"update available: Claude Code runs the mod as of {stale}, older than "
                "this clone's; /workbench-update (or wb update) installs it" if stale else None)
        # the news first: the mod toasts only output that starts "update available"
        print("\n".join(x for x in (news, patches.CHECK_LINE if mine else None) if x) or "up to date")
        if tracked:
            print(tracked)
        return False
    flags = [f for f, on in (("--stop", a.stop), ("--when-idle", getattr(a, "when_idle", False))) if on]
    console.say("update", "asked" if web else "started", by=_ran_by(), kind=kind, version=__version__,
                flags=" ".join(flags) or None)
    # every check that can refuse comes before any task is stopped: --stop stopped every
    # session's tasks, then died on a dirty clone, a missing claude, a failed fetch, or found
    # nothing new, each task resumed in a fresh session on the same code (#775)
    # a clone OpenCode's plugin loads, which Claude Code doesn't have (wb setup --opencode, the
    # OpenCode path's fallback): pulled and rebased alone. Claude's steps refused it without
    # claude, and with claude failed on a marketplace it doesn't know (#1321's findings 4 and 15)
    claude_steps = not (kind == "clone" and ocplugin.loaded_from() and not _claude_has_workbench())
    steps = [["claude", "plugin", "marketplace", "update", "workbench"],
             ["claude", "plugin", "update", "workbench@workbench"]] if claude_steps else []
    behind = None  # a marketplace copy is one commit deep: its news can't be counted beforehand
    rebased = None  # a clone's patches on `local`, rebased onto the news (#1005)
    diverged, on_local = None, False  # a clone's alone: for the plan's line of the log
    settled = patches.Settled(set(), [], [], [])  # what became of the pull requests wb patch send opened
    # what wb update says of them once the update is said: the mod reloads the plugin only on output
    # that starts "updated", and these lines first hid that (#1005, 2026-11-22)
    later = [tracked] if tracked else []

    def say_later():  # before a refusal too, so a line isn't lost to it
        if later:
            print("\n".join(later))
        later.clear()

    if kind == "clone":  # a clone: pull, then let Claude Code re-read its marketplace
        if gitops.git(PKG_ROOT, "status", "--porcelain", "--untracked-files=no").strip():
            die(f"{PKG_ROOT} has uncommitted changes: commit or stash them, then wb update")
    if (market := _marketplace_clone()) and (refusal := patches.marketplace_refusal(  # saved first,
            market, None if market == PKG_ROOT else PKG_ROOT)):  # then refused (#1005, #1326)
        die(refusal)
    if claude_steps and not shutil.which("claude"):  # before the pull: a clone once pulled, then died (the audit)
        die("claude isn't on PATH: wb update refreshes the plugin through it (run /workbench-update "
            "in Claude Code, or put claude on PATH)")
    if web:
        # the Console's Update: what refuses at once (a clone with changes, no claude, no upstream)
        # was said above, at the click, where someone hears it; the fetch and everything after run
        # detached, as the page's restart does, and say their steps in the log. Run here it was cut
        # at Settings' 60 s (a fetch alone may take that, a plugin step 300), or lost its reader
        # when the server restarted onto the code it had just pulled
        _detached_wb("update", *flags)
        say_later()
        print(UPDATE_SOON)
        return False
    if kind == "clone":
        try:
            _fetch_origin()
            behind = int(gitops.git(PKG_ROOT, "rev-list", "--count", "HEAD..@{u}"))
            # the commit checked is the one merged: `git pull` fetched again after the files in
            # its way were saved and the tasks stopped, so a push meanwhile went in unchecked (the
            # #1789 fix's review, 2026-12-04)
            tip = gitops.git(PKG_ROOT, "rev-parse", "--verify", "@{u}^{commit}").strip()
        except (gitops.GitError, ValueError) as e:
            _no_check(e)
        console.say("update", f"fetched: {behind} new commit(s)" if behind else "fetched: nothing new")
        # only a clone behind and diverged: one only ahead (a local patch) has nothing to pull,
        # and died here, skipping the plugin steps too (#875)
        diverged = 0
        if behind:
            argv, at = ["git", "-C", str(PKG_ROOT), "merge-base", "--is-ancestor", "HEAD", "@{u}"], _STOPWATCH()
            r = subprocess.run(argv, capture_output=True, stdin=subprocess.DEVNULL)
            _child_ran("update", argv, at, r)  # 1: diverged, its answer
            diverged = r.returncode
        on_local = patches.branch(PKG_ROOT) == patches.PATCH_BRANCH
        if on_local:  # a squashed or reworded merge of the user's own pull request: its patch would
            # conflict or double up, so it is left out of the rebase (#1005, 2026-11-22)
            try:
                settled = patches.settle_sent(PKG_ROOT)
            except gitops.GitError as e:
                later.append(f"couldn't check the pull requests wb patch send opened: {e}")
            later += settled.lines
        if on_local and (diverged or settled.skip):
            # the user's patches (#1005): rebased in a scratch worktree now, before any task is
            # stopped, so a conflict refuses with nothing changed; the live branch moves below
            try:
                rebased = patches.rebase_patches(PKG_ROOT, settled.skip)
                patches.check_move(PKG_ROOT, rebased.tip)  # an untracked file in the way: refused now
            except patches.PatchError:
                # a pull request closed unmerged whose patch also conflicts was never said: the
                # refusal came before closed_lines (#1005, 2026-11-22). Nothing has moved, so
                # HEAD's shas are the ones to name
                try:
                    later += patches.closed_lines(PKG_ROOT, settled)
                except gitops.GitError:
                    pass
                say_later()
                raise
        elif diverged:
            die(f"{PKG_ROOT} has commits its upstream hasn't: a fast-forward pull can't update it "
                "(push or rebase them, then wb update)")
        elif behind:  # nothing to pull: no task needs stopping, the plugin steps still run
            try:  # an untracked file in the way: refused now, as the rebased patches' is. The
                # merge refused it only after --stop, and "writes over files of yours" was said
                # of a pull that wrote nothing (the #1789 fix's review, 2026-12-04)
                patches.check_move(PKG_ROOT, tip, "upstream's news")
            except patches.PatchError:
                say_later()
                raise
            steps.insert(0, ["git", "-C", str(PKG_ROOT), "merge", "-q", "--ff-only", tip])
    live = [t for t in store.all_tasks() if runner_alive(t)] if behind != 0 or rebased else []
    # what it decides on, at verbose, before it queues, refuses, stops a task or runs a step: counts
    # and yes or no, never a path or a name
    console.detail("update", "plan", kind=kind, behind=behind, diverged=None if diverged is None else bool(diverged),
                   on_local=on_local, rebase=bool(rebased), skip=len(settled.skip), claude_steps=claude_steps,
                   steps=len(steps), live=len(live), stop=bool(a.stop), when_idle=bool(getattr(a, "when_idle", False)))
    if live and not a.stop and getattr(a, "when_idle", False):  # #1720: queued, said in one line
        say_later()
        print(_queue_update(live, a))
        return False
    if live and not a.stop:  # a pull would change the git shim, the lane and the ask server under them
        # whose each is: the advice was an unscoped `wb stop --all`, which parked other live
        # sessions' agents and acknowledged their news, so no wake ever came there (#694). No
        # question to relay either (#1720): --when-idle queues it, said in one line
        say_later()
        die(f"tasks are running ({_running(live, a)}): wb update --when-idle runs it once they finish "
            "(say so in one line), or wb update --stop stops them now (each one's session is told to wb "
            "resume it)")
    wrote_over = None  # said once HEAD has moved: a refused merge wrote over nothing (the fix's review)
    if kind == "clone" and (rebased or behind):
        # git writes upstream's new file over one it ignores here, the pull and the patches' move
        # alike: a user's data became the template, said "updated" (#1789, 2026-12-04). Copied
        # first, before any task stops: a copy that fails (a full disk) refuses with nothing moved
        try:
            kept, saved = patches.save_in_the_way(PKG_ROOT, rebased.tip if rebased else tip)
        except (gitops.GitError, OSError) as e:
            say_later()
            die(f"couldn't save the files the update would write over, so nothing changed: {e}")
        if saved:
            wrote_over = (f"upstream's update wrote over files of yours git doesn't track "
                          f"({', '.join(gitops.brief(saved))}): a copy of each is in {kept}")
    stopped = ""
    if live:
        print(_stop_for_update(live))
        console.say("update", "stopped the running tasks for it", tasks=len(live))
        names = [t.name for t in live if t.status.get("last") in UPDATE_STOPS]
        if names:  # a step failing after the stop says what was stopped and how to go on (#775)
            stopped = f"; the tasks were stopped for it: wb resume {' '.join(names)} continues them"
    before = gitops.git(PKG_ROOT, "rev-parse", "HEAD").strip()
    stale = _mod_behind() if kind == "clone" else None  # the plugin steps below refresh it
    if stale:
        console.detail("update", "the mod Claude Code runs is older than the clone", mod=stale)
    # said only once HEAD has moved: the patches' branch once failed to move and was called pulled
    pulled, done = "", ("; the pull is done: finish with claude plugin marketplace update workbench "
                        "&& claude plugin update workbench@workbench, then /reload-plugins")
    if rebased:  # the live branch moves only now, after any stop; HEAD must still be the rebased one
        try:
            patches.move_branch(PKG_ROOT, rebased.old, rebased.tip)
        except (patches.PatchError, gitops.GitError) as e:
            say_later()
            die(f"{e}{stopped}")
        store.write_json(path, {"checked_at": time.time(), "behind": 0, "kind": kind})
        pulled = done  # the move's own line of the log is patches.move_branch's
        if wrote_over:
            later.insert(0, wrote_over)
    for step in steps:
        at = _STOPWATCH()
        try:
            r = subprocess.run(step, capture_output=True, text=True, timeout=300)
            err = (r.stderr or r.stdout).strip()[-300:] if r.returncode else None
            # each step at its choke point: the command, its exit and time, never what it printed
            console.detail("update", console.argv(step), exit=r.returncode, ms=round((_STOPWATCH() - at) * 1000))
            if err is not None:
                console.say("update", "step failed", cmd=console.argv(step), exit=r.returncode,
                            said=console.foreign((err.splitlines() or [""])[-1]))
        except (OSError, subprocess.TimeoutExpired) as e:
            err = str(e)
            console.say("update", "step failed", cmd=console.argv(step), why=console.err(e))
        if err is not None:
            if rebased:  # the branch moved: what it dropped is said now or never (#1005, 2026-11-22)
                print("\n".join([*settled.dropped, *patches.landed_lines(rebased)]))
            say_later()
            die(f"{' '.join(step[:4])} failed: {err}" + pulled + stopped)
        if step[0] == "git":  # landed: the count is 0 whatever the claude steps do next
            store.write_json(path, {"checked_at": time.time(), "behind": 0, "kind": kind})
            pulled = done
            if wrote_over:
                later.insert(0, wrote_over)
    after = gitops.git(PKG_ROOT, "rev-parse", "HEAD").strip()
    store.write_json(path, {"checked_at": time.time(), "behind": 0, "kind": kind})
    if before == after:
        still = _mod_behind() if stale else None
        console.say("update", "nothing new" if not stale else "nothing new in the clone; the mod refreshed" if not still
                    else "nothing new in the clone; the mod is still older", at=after[:7])
        print("already up to date" if not stale else
              f"the clone was up to date; the mod was as of {stale}, now {after[:7]}: /reload-plugins "
              "or a restart picks it up" if not still else
              f"the clone is up to date, but Claude Code still has the mod as of {still} after claude "
              "plugin update: reinstall it (/plugin), then a restart")
    else:
        try:  # Claude Code keeps its marketplace's clone shallow, one commit, and its update
            # replaces it: the old HEAD is gone, and counting from it failed a good update (a
            # user's 0.94 to 1.4, 2026-11-20)
            to = rebased.upstream if rebased else after  # upstream's news, not the rebased patches
            n = f" ({int(gitops.git(PKG_ROOT, 'rev-list', '--count', f'{before}..{to}'))} commit(s))"
        except (gitops.GitError, ValueError):
            n = ""
        print(f"updated {kind} {before[:7]}..{after[:7]}{n}; " + ("/reload-plugins or a restart picks up "
              "the pane" if claude_steps else "OpenCode loads its plugin from this clone: restart "
              "OpenCode if it doesn't pick it up"))
        console.say("update", f"updated{n}", kind=kind, was=before[:7], now=after[:7])
        if rebased:
            print("\n".join([*settled.dropped, *patches.landed_lines(rebased)]))
        # the completion and man page wb setup wrote, from the updated parser: the new code's run
        try:
            r = subprocess.run([sys.executable, str(PKG_ROOT / "bin/wb"), "completion", "--refresh"],
                               capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
            if r.returncode == 0 and r.stdout.strip():
                print(r.stdout.strip())
            (console.say if r.returncode else console.detail)("update", "wb completion --refresh", exit=r.returncode)
        except (OSError, subprocess.TimeoutExpired) as e:  # the update stands: the old completion files stay
            console.say("update", "wb completion --refresh failed", why=console.err(e))
        if said := _restart_chat_after_update():
            print(said)
    say_later()
    # OpenCode's plugin loads a copy of the clone's committed opencode-plugin/ (#1321's findings 16
    # and N2): moved to HEAD's when that changed. Claude Code's marketplace clone too, which wb
    # setup --opencode copies from as well: gated to "clone", its copy stayed at the setup commit
    # while setup, doctor and /workbench-update said wb update refreshes it (#1479, 2026-11-26)
    if kind in ("clone", "marketplace"):
        try:
            for line in ocplugin.refresh():
                print(line)
        except (RuntimeError, OSError, gitops.GitError) as e:
            console.say("update", "couldn't refresh the OpenCode plugin's copy", why=_git_said(e) or console.err(e))
            print(f"couldn't refresh the OpenCode plugin's copy (wb setup --opencode does): {e}")
    if kind == "clone":  # a pull request merged: its pr/ branch, worktree and body go (#1005)
        try:
            for line in [*patches.closed_lines(PKG_ROOT, settled), *patches.retire_sent(PKG_ROOT),
                         *patches.retire_landed(PKG_ROOT)]:
                print(line)
        except gitops.GitError as e:
            console.say("update", "couldn't check the upstream branches", why=_git_said(e) or console.err(e))
            print(f"couldn't check the upstream branches (wb patch list): {e}")
    return True


def _restart_chat_after_update() -> str | None:
    """After an update that moved HEAD: the web app's unit, when it runs, restarted by the updated
    copy's `wb server restart`, and its line (2026-12-04, the owner, after wb update: "how do i reload
    or restart the server so that the web app is up to date too?"): now, where the server's own
    watch (chat.watch_code) restarts it once the code has settled. A failure is a line, never a
    failed update. None with the unit stopped (off, or wb's own server, which that watch restarts),
    and inside the unit (a wb the web app runs), whose restart would kill this update with it:
    the watch restarts it there."""
    if not chat.unit_active():
        console.detail("update", "the web app's unit isn't running: its own watch restarts a server onto the new code")
        return None
    if in_service("wb-chat.service"):
        console.say("update", "the web app restarts itself onto the new code (this update runs inside its unit)")
        return None
    # _asked: a page's update restarts it as the page's, never as a terminal's
    argv, began = [sys.executable, str(PKG_ROOT / "bin/wb"), *_asked(), "server", "restart"], _STOPWATCH()
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=chat.START_WAIT + 30, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        console.say("update", "couldn't restart the web app", why=console.err(e))
        return f"couldn't restart the web app (wb server restart): {e}"
    console.detail("update", "wb server restart", exit=r.returncode, ms=round((_STOPWATCH() - began) * 1000))
    said = ((r.stdout if r.returncode == 0 else r.stderr or r.stdout).strip().splitlines() or [""])[-1]
    if r.returncode == 0:
        console.say("update", "restarted the web app")  # the restart's own line says the port (chat.restart)
        return said or None
    why = said.removeprefix("wb: ").removeprefix("wb server restart: ") or f"exit {r.returncode}"
    console.say("update", "couldn't restart the web app", exit=r.returncode, why=console.foreign(why, SAID_MAX))
    return f"couldn't restart the web app (wb server restart): {why}"


def _send_queued_pr(row: dict, body: str) -> str:
    """A pull request the outbox held (upstream.py), already approved: one from a tracked clone
    of another repo (its `dir`) through patches.open_pr, recorded on the clone; workbench's own
    (its `slug`) as wb patch send."""
    if row.get("dir"):
        link = patches.open_pr(row["dir"], row["repo"], row["base"], row["branch"], row["sha"], row["title"],
                               body, draft=bool(row.get("draft")), rerun=f"wb upstream send {row['id']}")
        upstream.note_sent(row["dir"], row, link)
        return link or "sent"
    patches.send(PKG_ROOT, _install_kind(), row["slug"], row["title"], body, draft=bool(row.get("draft")),
                 anyway=bool(row.get("anyway")), approved=True)
    return "sent"


def _tool_updates(a):
    """wb upstream outdated|record|revert|hold|health|pin: keeping the tools the driver uses up to date
    (toolupdates.py; the owner, 2026-12-02)."""
    from . import toolupdates as tu
    try:
        if a.action == "outdated":
            doc = tu.outdated(fresh=a.fresh)
            print(json.dumps(doc, ensure_ascii=False) if a.json else "\n".join(tu.report(doc)))
        elif a.action == "record":
            if len(a.args) != 1:
                die('wb upstream record <name> --from X --to Y --how "<the command that undoes it>"', 2)
            row = tu.record(a.args[0], a.from_ or "", a.to or "", a.how or "")
            print(f"recorded {row['id']}: {row['name']} {row['from']} → {row['to']} (undo: wb upstream revert {row['id']})")
        elif a.action == "pin":
            if len(a.args) != 1:
                die("wb upstream pin <name> --from <word now> --to <new word>", 2)
            print(tu.pin(a.args[0], a.from_ or "", a.to or ""))
        elif a.action == "hold":
            if len(a.args) != 2:
                die('wb upstream hold <name> <version> --why "<the red flag>"', 2)
            print(tu.hold(a.args[0], a.args[1], a.why or ""))
        elif a.action == "revert":
            if not a.args:
                print("\n".join(tu.recent()))
                return
            if len(a.args) != 1:
                die("wb upstream revert <id> [--run]", 2)
            lines, code = tu.revert(a.args[0], run=a.run, why=a.why)
            print("\n".join(lines))
            if code:
                sys.exit(code)
        else:
            if len(a.args) != 1:
                die("wb upstream health <name>", 2)
            lines, ok = tu.health(a.args[0])
            print("\n".join(lines))
            if not ok:
                sys.exit(1)
    except tu.ToolError as e:
        die(str(e))


def cmd_upstream(a):
    """wb upstream: Posting to GitHub, the user's mode (auto, daily, never) and the outbox of
    posts waiting for them (upstream.py; the owner, 2026-11-27); the clones of other repos it
    tracks, and upstream drift (2026-12-02)."""
    try:
        if a.action is None:
            print("\n".join(upstream.summary()))
        elif a.action in ("track", "untrack"):
            if len(a.args) != 1:
                die(f"wb upstream {a.action} DIR")
            print(upstream.track(a.args[0]) if a.action == "track" else upstream.untrack(a.args[0]))
        elif a.action == "drift":
            print("\n".join(upstream.drift(a.args)))
        elif a.action in ("outdated", "record", "revert", "hold", "health", "pin"):
            _tool_updates(a)
        elif a.action == "mode":
            if not a.args:
                print(upstream.mode_line())
            elif len(a.args) == 1:
                # never from a turn nobody at the computer answers for (#1762, the review, 2026-12-04):
                # auto there let another agent's request post to GitHub as the user, nobody asked;
                # `wb settings set github` refused already, and it is only a wrapper for this call
                if refused := user_decides("Posting to GitHub changes", f"wb upstream mode {a.args[0]}"):
                    die(refused, 3)
                said = upstream.set_mode(a.args[0])
                # a line in How you work that says the opposite goes: the newer choice decides (#1720)
                if gone := studio.settle_line("github", a.args[0] != "auto"):
                    print(gone)
                print(said)
            else:
                die("wb upstream mode auto|daily|never")
        elif a.action == "post":
            kind = a.args[0] if a.args else ""
            if kind not in ("issue", "comment", "pr") or len(a.args) != (2 if kind == "comment" else 1) \
                    or (kind == "pr") != bool(a.dir and a.branch):
                die("wb upstream post issue --title T --body-file F, or post comment <number> --body-file F, "
                    "or post pr --dir D --branch B --title T --body-file F (a pull request to workbench: "
                    "wb patch send)")
            if kind == "comment" and not a.args[1].isdigit():
                die(f"{a.args[1]!r}: a comment goes on an issue or pull request by its number")
            if not a.body_file:
                die("--body-file is needed")
            if kind == "pr":  # from a tracked clone of another repo (2026-12-02): tracked first if not yet
                repo, fields, said = upstream.pr_fields(a.dir, a.branch, a.repo)
                if said:
                    print(said)
                row = upstream.add("pr", repo, a.body_file, title=a.title, draft=a.draft, **fields)
            else:
                row = upstream.add(kind, a.repo or upstream.default_repo(), a.body_file, title=a.title,
                                   number=int(a.args[1]) if kind == "comment" else None)
            # the outbox: never a dialog mid-work; one the user asked for goes on with send --now
            if (store.under_model() or store.unattended()) and upstream.effective_mode() != "auto":
                print(upstream.queued_line(row))
            else:
                print("\n".join(upstream.send([row["id"]], _send_queued_pr)))
        elif a.action == "send":
            # --now (#1720): a post the user asked for this turn, which their host asks about at once
            # (the mod's and the OpenCode plugin's dialog on the call, #1781, writes upstream-ok.json
            # as the daily one does; their no refuses the call, saying so). Here without that yes, no
            # host asked: said so, never "the user didn't approve", which no host had asked (#1781)
            try:
                print("\n".join(upstream.send(a.args, _send_queued_pr)))
            except upstream.UpstreamError as e:
                if not (a.now and store.under_model() and store.caller_kind() != "agent"
                        and str(e).startswith("not sent: the posts wait")):
                    raise
                print(upstream.NOW_UNASKED)
        elif a.action == "drop":
            gone = upstream.drop(a.args)
            print(f"dropped {', '.join(gone)}" if gone else "nothing to drop")
        elif a.action == "ask":  # the hosts' daily dialog (once a day: marks today asked)
            rows = upstream.ask()
            if a.json:
                print(json.dumps({"mode": upstream.mode(), "repo": upstream.default_repo(),
                                  "items": [{**r, "line": upstream.line(r)} for r in rows]}))
            else:
                print("\n".join(upstream.line(r) for r in rows) or "nothing to ask")
    except upstream.UpstreamError as e:
        die(str(e))
    except patches.PatchError as e:
        die(str(e))


def cmd_patch(a):
    """wb patch: the user's own fixes to workbench, as commits on branch `local` of a clone they
    own, kept across wb update and offered upstream (#1005)."""
    kind = _install_kind()
    if kind == "opencode":  # every action reads or moves a clone's branch `local`
        die(f"wb patch works on a clone of workbench: this wb is OpenCode's install at {PKG_ROOT}, "
            f"which OpenCode replaces when it updates (git clone https://github.com/{ocplugin.REPO}, "
            f"then bin/wb setup --opencode there)")
    if a.action == "init":
        if kind == "clone":
            print(patches.clone_note(PKG_ROOT))
            if line := patches.track_upstream(PKG_ROOT):  # a plain switch -c local tracks nothing (#1327)
                print(line)
            return
        if not shutil.which("claude"):
            die("claude isn't on PATH: wb patch init switches Claude Code's marketplace through it "
                "(put claude on PATH)")
        live = [t for t in store.all_tasks() if runner_alive(t)]
        if live:  # it moves the code, the git shim and the lane out from under them
            die(f"tasks are running ({_running(live, a)}): run wb patch init when they finish")
        patches.init(PKG_ROOT, patches.source_dir(a.dir, PKG_ROOT))
    elif a.action == "list":
        patches.list_patches(PKG_ROOT, kind)
    elif a.action == "drop":
        patches.drop(PKG_ROOT, kind, a.commit)
    elif a.action == "send":  # the mod's consent gate asks the user about this command (#1005)
        patches.send(PKG_ROOT, kind, a.slug, a.title, a.body_file, draft=a.draft, anyway=a.anyway)
    elif a.action == "check":
        patches.check(PKG_ROOT, kind, a.commit)
    elif a.action == "zip":  # local: it sends nothing, so no dialog asks (#1291)
        patches.zip_patches(PKG_ROOT, kind, a.commit, a.name)
    else:
        patches.upstream(PKG_ROOT, kind, a.commit, a.name)


def _card_example(names: list[str]) -> str:
    """A card with memory of its own of the vendor ``names`` name, for gpu_line's hint: it said
    "an Intel Arc" of a Radeon seen from WSL (#522)."""
    text = " ".join(names).lower()
    for words, example in ((("radeon", "amd"), "a Radeon card"), (("intel", "arc"), "an Intel Arc"),
                           (("nvidia", "geforce", "rtx", "quadro"), "a GeForce card")):
        if any(w in text for w in words):
            return f" ({example})"
    return ""


def gpu_line() -> str:
    """What the GPU budget counts (wb doctor, wb scout): sharing and the router's fit rest on it."""
    budget, _, why = models.budget_devices()
    gs = [] if models._fake() or why == "models.json gpu_gb" else hardware.gpus()
    # a GPU that publishes no memory size (Intel's i915 and xe) is left out of the budget: with
    # none, tasks never share and the user's other Ollama models are unloaded every round; the
    # fix was gpu_gb, and nothing said how to set it (#272, the audit of 1.2)
    unknown = sorted({g["name"] for g in gs if g.get("vram") is None and not g.get("unified")
                      and (g.get("driver") or "").split(" ")[0] in hardware.COMPUTE})  # #710
    hand = (f'set its memory in {models.overrides_path()}: {{"gpu_gb": <the card\'s memory in '
            'decimal GB: 12.9 for a 12 GiB card>}'
            if unknown else "models.json gpu_gb sets it by hand")
    if budget:
        return (f"GPU budget {budget / 1e9:.0f} GB, from {why or 'the GPU'}: tasks share the GPU when "
                "their Ollama models fit in it together" +
                (f"; {', '.join(unknown)} publishes no memory size: if models run on it, {hand}"
                 if unknown else " (models.json gpu_gb sets it by hand)"))
    if gs:
        return (f"GPU memory unknown here ({', '.join(sorted({g['driver'] for g in gs}))}): tasks take "
                "turns on the GPU, and the router can't hold back a model too big for it; "
                + (f"if {', '.join(unknown)} has memory of its own{_card_example(unknown)}, {hand}"
                   if unknown else hand))
    return ("no GPU memory found: local models run on the CPU, slowly; "
            "wb model sizes <id> trivial keeps a big one off small tasks")


def ollama_line() -> str:
    """Where the Ollama here had its settings read (wb doctor, wb scout), or that nothing could
    say: sharing and the GPU budget rest on them (#379, the audit of 1.6). "" without a local
    Ollama model."""
    if models._fake() or not any(m.engine == "ollama" and not m.remote for m in models.discover().values()):
        return ""
    env, source = hardware.ollama_settings()
    if source:
        knobs = ", ".join(f"{k}={env[k]}" for k in hardware.OLLAMA_KNOBS if env.get(k))
        return f"ollama's settings: from {source}" + (
            f" ({knobs})" if knobs else "" if hardware.UNREAD in source else " (Ollama's defaults)")
    return ("ollama's settings unknown: no ollama process here wb may read, no systemd unit, no "
            "ollama container (Ollama for Windows, another user's, a container docker won't show), so "
            "OLLAMA_NUM_PARALLEL, OLLAMA_MAX_LOADED_MODELS and the GPU masks are guessed from wb's own "
            "environment: tasks may share where Ollama swaps, or take turns where they'd fit; "
            f"{models.overrides_path().name}'s gpu_gb sets the GPU budget and each model's vram_gb its size")


# A task waiting on Claude this long was left (a quit, a reboot, a project put down): nothing
# else ever named it, and one such gated the weekly check for good (#541). wb doctor does.
IDLE_DAYS = 3


def idle_line() -> str | None:
    """The tasks waiting on review (review, stuck, failed, asking) untouched for IDLE_DAYS+."""
    cutoff = time.time() - IDLE_DAYS * 86400
    old = [t for t in store.all_tasks() if t.status.get("phase") in store.NEEDS_CLAUDE
           and not t.spec.get("bench") and (t.status.get("updated_at") or 0) < cutoff]
    if not old:
        return None
    said = ", ".join(f"{t.name} ({t.status['phase']} {int((time.time() - (t.status.get('updated_at') or 0)) // 86400)}d"
                     + (", parked" if store.parked(t.status) else "") + ")" for t in old)
    return (f"waiting on review for {IDLE_DAYS}+ days: {said}: wb resume <name> continues a stuck "
            "or failed one, wb report <name> shows where one stands, wb discard <name> drops one")


def _api_role_lines(doc: dict) -> list[tuple[bool, str]]:
    """wb doctor's line for each role on API: `<role> role: <id> ready`, or wb start's own refusal
    for it (routes.resolve and _role_cant_run: no key, a key wb can't hold, gone from the
    catalog, out of credit, no price, the day cap). Doctor never asked, so it said the same
    whether the API roles could run or not (#1067, 2026-11-23). No request to a provider: the
    catalog as wb start reads it, the key's source and api-health.json (models.status)."""
    out = []
    for role in routes.roles_of(doc):
        if routes.effective_via(doc, role) != "api":
            continue
        try:
            m, state, _, routed = routes.resolve(role, routes.role_and_size(role, None)[1], None)
        except routes.Refused as e:
            out.append((False, str(e)))
            continue
        if state["available"]:
            out.append((True, f"{role} role: {m.id} ready"))
        else:
            out.append((False, _role_cant_run(m, state, routed) or f"{role} role: {m.id} can't run: {state['why']}"))
    return out


def _tcp_refused() -> tuple[bool, str]:
    """Whether a real lane refuses a TCP connect to a port it denies: a listener of this
    process's own, on a port the kernel picked, denied to a lane drawn for it (a daemon's port
    can't be borrowed: it may be in use). (held, why not)."""
    import socket
    import tempfile
    with socket.socket() as srv, tempfile.TemporaryDirectory() as inside:
        srv.bind(("127.0.0.1", 0))
        srv.listen()
        port = srv.getsockname()[1]
        # an MPTCP socket too, which Landlock's rule doesn't see (#1197's review): the lane's
        # seccomp filter refuses making one, as a kernel without MPTCP does
        probe = [sys.executable, "-c", "import socket,sys\ntry:\n socket.create_connection("
                 f"('127.0.0.1', {port}), 5)\nexcept PermissionError:\n pass\nelse:\n"
                 " sys.exit('the connect went through')\ntry:\n socket.socket(2, 1, 262)"
                 f".connect(('127.0.0.1', {port}))\nexcept OSError:\n sys.exit(13)\n"
                 "sys.exit('an MPTCP socket connected')"]
        r = _run_logged(lane.wrap([inside], probe, deny_ports=[port]), capture_output=True,
                        text=True, timeout=30)
    if r.returncode == 13:
        return True, ""
    return False, r.stderr.strip()[-200:] or "the connect went through"


def _mcp_named() -> dict[str, str]:
    """Each MCP server commands.json names (`mcp`, `repos.<path>.mcp`), with whose tasks get it:
    "every task", else the repos', for wb doctor (#1202)."""
    conf = context.commands_conf()
    out = {n: "every task" for n in conf.get("mcp") or ()}
    for repo, v in (conf.get("repos") or {}).items():
        for n in v.get("mcp") or ():
            if out.get(n) != "every task":
                out[n] = f"{out[n]}, {repo}" if n in out else repo
    return out


def cmd_doctor(a):
    ok = True

    def line(good, what):
        nonlocal ok
        ok &= good
        print(f"{'ok ' if good else 'BAD'} {what}")
        # every line of doctor's passes here: a BAD one is NORMAL (doctor's own exit 1 is a read's
        # answer, said nowhere), an ok one VERBOSE. As foreign text: a line quotes a server's
        # answer, a child's last words, a config's error
        (console.detail if good else console.say)("wb", "doctor: ok" if good else "doctor: BAD",
                                                  said=console.foreign(what, 240))

    def elsewhere(what, at, mine):
        """Another copy's (a clone and a marketplace install both linked once): it runs, not this
        one, which doctor was checking (the 2026-11-16 audit)."""
        if at and Path(at).exists() and Path(at).resolve() != mine.resolve():
            print(f"--  {what} comes from {Path(at).resolve().parent.parent}, not this copy ({PKG_ROOT}): "
                  "wb setup --force from the copy you want" if Path(at).is_symlink() or what == "wb" else
                  f"--  {at} is a directory of its own, not a link to this copy's {mine}")

    version = _tool_version
    good, said = version(runner.opencode_bin())
    major = re.search(r"(\d+)\.\d+", said) if good else None
    if good and not major:  # an odd build string: say it, don't fail on it
        print(f"--  opencode {said}: its version doesn't parse; workbench needs OpenCode 2.x")
    else:  # the config layer and `run --standalone --auto` are 2.x only (the 2026-11-16 audit)
        old = bool(major) and int(major[1]) < 2
        line(good and not old, f"opencode {said}"
             + (f": workbench needs OpenCode 2.x (checked against 2.3): {runner.OPENCODE_GET}"
                if old else "")
             + ("" if good else f": install OpenCode 2.x: {runner.OPENCODE_GET}"))
        if good and not old and (drift := runner.untested(runner.opencode_version())):
            print(f"--  {drift}")
    files = models.opencode_config_files()
    try:  # the roles (#1014), read once here: with none on the GPU, no local model is needed
        roles_doc = routes.read()
    except routes.RoutesError:
        roles_doc = None  # said BAD with the roles below
    # every role on API: the GPU's lines inform, as wb setup's first run says them; a healthy
    # API-only setup read BAD twice and exit 1, the same verdict as one whose key was gone (#1067)
    on_gpu = roles_doc is None or any(routes.effective_via(roles_doc, r) == "gpu" for r in routes.roles_of(roles_doc))
    try:
        models.read_config()
        if files or on_gpu:
            line(bool(files), "OpenCode config " + (" + ".join(map(str, files)) or
                                                    f"{models.opencode_config_path()} (none)")
                 + (" (OpenCode layers them; wb won't rewrite either)" if len(files) > 1 else ""))
        else:
            print(f"--  OpenCode config {models.opencode_config_path()} (none: every role runs on API, "
                  "which needs none)")
    except RuntimeError as e:  # "<file> doesn't parse (…)"
        line(False, str(e))
        sys.exit(1)  # nothing below can read the models
    if os.environ.get("OPENCODE_CONFIG_CONTENT"):  # loaded after the files (#347, the audit of 1.4)
        print("--  OPENCODE_CONFIG_CONTENT is set: OpenCode loads it last, wb and the agents too"
              + ("" if models.users_config_content() or os.environ.get("WB_OPENCODE_CONFIG")
                 else "; it doesn't parse as a JSON object, so wb ignores it"))
    # the Python wb runs on, and when the launcher handed over from an older python3 (#259)
    handed = "wb-python" in sys._xoptions
    print(f"ok  python {sys.version.split()[0]} ({sys.executable})"
          + ("; python3 on PATH is older, so the launcher found this one" if handed else ""))
    good, said = version(["git"])
    have = gitops.version() if good else None
    old = bool(have) and have < gitops.GIT_FLOOR  # #527: init -b and the rest, unchecked
    line(good and not old, said + (f": workbench needs git {'.'.join(map(str, gitops.GIT_FLOOR))} "
                                   "or newer; upgrade it" if old else ""))
    try:  # the OpenCode path's installs (#1311): optional, so none only informs
        oc_lines = ocplugin.doctor_lines()
    except RuntimeError as e:  # a config file that doesn't parse or can't be read (#1311's review)
        oc_lines = [(None, f"the OpenCode plugin: {e}")]
    # the OpenCode path alone: Claude Code's wb link and skill aren't BAD there (#1321's finding 26)
    kind = _install_kind()
    opencode_only = not mod_listed() and (kind == "opencode" or any(good is not None for good, _ in oc_lines))
    # Claude's Bash runs `wb` by name whatever WB_BIN says: WB_BIN only moves the mod's own calls
    # (the 2026-11-16 audit: doctor said ok beside "the mod can't run it")
    on_path, wb_bin = shutil.which("wb"), os.environ.get("WB_BIN")
    # the plugin's bin/ launcher (Claude Code's Bash, #1190) runs the marketplace clone's wb, not
    # a copy of its own: no "comes from" another copy
    launcher = bool(on_path) and plugin_launcher(on_path)
    linked = (Path.home() / ".local/bin/wb").is_file()  # wb setup's link, maybe not on PATH (#274)
    if on_path:
        line(True, f"wb on PATH: {on_path}" + (" (the plugin's bin/: it runs the marketplace clone's)"
                                               if launcher else "")
             + f"; the mod runs {mod_wb(wb_bin, on_path, linked)}")
    elif mod_listed():  # Claude Code's Bash has the plugin's bin/, the mod the clone's (#1190)
        print("--  wb isn't on this shell's PATH: Claude Code gets it from the plugin's bin/; for "
              "your own terminal, " + (path_advice(claude=False) if linked
                                       else "link bin/wb into a PATH directory (wb setup)"))
    elif opencode_only:  # the plugin runs the wb it names or brings (#1311)
        print("--  wb isn't on this shell's PATH: OpenCode's plugin runs its own (its line below says "
              "which); for your own terminal, " + (
                  path_advice(claude=False) if linked else
                  f"a clone's: git clone https://github.com/{ocplugin.REPO}, then bin/wb setup --opencode "
                  "there" if kind == "opencode" else "link bin/wb into a PATH directory (wb setup --opencode)"))
    else:
        line(False, f"wb isn't on PATH: Claude Code runs it by name in Bash; the mod runs {mod_wb(wb_bin, on_path, linked)}; "
             + (path_advice() if linked else "link bin/wb into a PATH directory (wb setup)")
             + (f"; WB_BIN={wb_bin} covers only the mod's calls" if wb_bin else ""))
    elsewhere("wb", wb_bin or (None if launcher else on_path), PKG_ROOT / "bin/wb")
    try:  # a convenience, never BAD: wb setup writes them (completion.py)
        current, said = completion.doctor_line()
        print(f"{'ok ' if current else '-- '} {said}")
    except Exception as e:  # noqa: BLE001
        print(f"--  shell completion: {e}")
    # a warning, not BAD: a desktop that never logs out is fine (#351). The chat's line only
    # with the chat on: nearly every desktop lingers off, and most never turn the chat on
    for why in logout_stops():
        if chat.is_on() or "wb-chat" not in why or "runners" in why:
            print(f"--  {why}")
    if (chat.is_on() or schedule.names()) and (note := schedule.wsl_idle_note()):  # #1511
        print(f"--  {note}")
    good, said = chat_line()
    if good is None:
        print(f"--  {said}")
    else:
        line(good, said)
    for good, said in schedule.doctor_lines():  # wb schedule (#1204)
        line(good, said)
    from . import headless
    for good, said in headless.doctor_lines():  # a token that may dispatch (#1710)
        line(good, said)
    for good, said in boot_lines():  # starts at boot, once asked or a token dispatches (#1748)
        print(f"--  {said}") if good is None else line(good, said)
    if said := headless.tmux_line():  # Claude live in tmux, found and never required (#1748's PR 5)
        print(f"--  {said[1]}") if said[0] is None else line(*said)
    # #516: a warning, not BAD: a server or a desktop that never sleeps is fine. Its own name: once
    # it reassigned `ok`, forgetting every BAD above it and failing a healthy WSL2 install (#653)
    awake, said = awake_line()
    if awake:
        line(True, said)
    else:
        print(f"--  {said}")
    try:  # an API role's keyhole needs them too (#1080): every request failed, unsaid here
        api_roles = routes.any_api(routes.read())
    except routes.RoutesError:
        api_roles = False
    needs = [what for what, yes in (("web chat notifications", webpush.subscriptions()),
                                    ("API roles", api_roles)) if yes]
    if needs and not webpush.has_cas():  # every push failed, unsaid (#539)
        line(False, f"{' and '.join(needs)}: this Python has no CA certificates, so no request "
             "reaches its service: on macOS run Install Certificates.command (in your Python's "
             "Applications folder); elsewhere install ca-certificates, or set SSL_CERT_FILE")
    found = models.discover()
    if found or on_gpu:
        line(bool(found), f"{len(found)} local model(s)")
    else:
        print("--  0 local model(s): every role runs on API")
    for pid, why in models.skipped_providers():  # once dropped without a word (the 2026-11-16 audit)
        print(f"--  provider {pid}: {why}")
    provs = models.providers()
    if not provs and models.ollama_answers(root := models.ollama_root_here()):
        print(f"--  Ollama answers at {root} but OpenCode has no provider for it "
              "(wb model add ollama/<model> adds one)")
    # each Ollama is asked once whether it answers: a sleeping LAN box cost 35 s a model, and
    # doctor ran past Claude's 2-minute Bash limit (the 2026-11-16 audit)
    down = set() if models._fake() else {
        p["root"] for p in provs.values() if p["engine"] == "ollama" and not models.ollama_answers(p["root"])}
    for pid, prov in provs.items():
        if prov["root"] in down:
            print(f"--  provider {pid}: Ollama isn't answering at {prov['root']}; its context checks are skipped")
    states = {mid: models.status(m, down) for mid, m in found.items()}
    for mid, st in states.items():
        print(f"{'ok ' if st['available'] else '-- '} model {mid}: {st['why']}")
    if found and not any(st["available"] for st in states.values()):  # doctor said all was well
        mid = next(iter(found))                                         # (the 2026-11-16 audit)
        fix = models.remedy(found[mid], states[mid])
        line(False, "no model can run now" + (f" ({mid}: {fix})" if fix else ""))
    for pid, prov in provs.items():
        if prov["problem"]:
            line(False, f"provider {pid}: {prov['problem']}")
        if prov.get("engine_note"):  # an Ollama emulator, or a server on Ollama's port (#580)
            print(f"--  provider {pid}: {prov['engine_note']}")
        ollama = prov["engine"] == "ollama"
        for name, e in prov["models"].items():
            # whatever the probed engine, as discover() leaves it out: behind a proxy hiding
            # /api/version, or `engine: server`, a cloud model got the server checks and no word,
            # and one on a provider not like Ollama was on neither side, unsaid (#1074, 2026-11-23)
            if models._cloud_name(name):  # a GPU candidate before #1013: said once
                print(f"--  {pid}/{name} " + (
                    "is an Ollama cloud model, an API model now: set a role to use it"
                    if models._ollama_ish(pid, prov["url"], prov["engine"]) else
                    "reads as an Ollama cloud model by its name, so wb runs it on neither side: rename "
                    "its opencode.json entry (an `id` keeps the server's name)"))
                continue
            said = (e.get("limit") or {}).get("context")
            asked = served_name(name, e)  # the server's name for it: an alias's id (#588)
            if not said and f"{pid}/{name}" in found:  # it passed, and the runner never handed
                # over (the 2026-11-16 audit)
                line(False, f"{pid}/{name} has no limit.context, so its tasks never hand over and "
                     "nothing compacts before the server cuts them off: wb model add "
                     f"{pid}/{name}" + ("" if ollama else " --context N (the window it serves)"))
            if said and (gap := runner.handover_warning(e)):  # any server (#595)
                print(f"--  {pid}/{name}: {gap}")
            if not ollama:
                # only a server running this model is asked: a down one cost seconds a model
                served = models.server_facts(prov["root"], asked, prov["key"])["context"] \
                    if (states.get(f"{pid}/{name}") or {}).get("resident") else None
                if said and served and said > served:
                    line(False, f"{pid}/{name} says a {said // 1024}K context but the server serves "
                         f"{served // 1024}K: it would cut prompts off (start it with a bigger "
                         f"window, or wb model add {pid}/{name} --context {served})")
                elif said and served and served > said:
                    print(f"--  {pid}/{name}: the server serves {served // 1024}K, the entry says "
                          f"{said // 1024}K; wb model add {pid}/{name} --context {served} lets its tasks grow")
                if (sized := found.get(f"{pid}/{name}")) and states[sized.id]["available"] \
                        and not models.weights(sized):
                    # vLLM, SGLang, llama-swap say no size: routing went by config order (#704)
                    print(f"--  {pid}/{name}: its size is unknown (the server says none), so routing "
                          "ranks it by the size in its name, else the config's order: models.json "
                          "weights_gb sets it")
                continue
            capped = "max_tokens" in (e.get("options") or {})
            line(capped, f"{pid}/{name} caps its output on Ollama (options.max_tokens; Ollama ignores "
                 "the max_completion_tokens OpenCode sends)" + ("" if capped else f": wb model add {pid}/{name}"))
            if stall := router.thinking_stall(f"{pid}/{name}", e):
                print(f"--  {stall}")
            measured = (optimize.state().get("models") or {}).get(f"{pid}/{name}")
            if measured and (fit := optimize.advice(f"{pid}/{name}", measured)):
                print(f"--  {fit}")
            if prov["root"] in down:
                continue
            served = models.ollama_served_context(prov["root"], asked)
            if said and not served:  # a stock Ollama serves 4K-8K (the 2026-11-16 audit)
                print(f"--  {pid}/{name}: Ollama's served context is unknown (not loaded, no num_ctx, "
                      f"no OLLAMA_CONTEXT_LENGTH); its default may be below the entry's "
                      f"{said // 1024}K and cut prompts off: set OLLAMA_CONTEXT_LENGTH")
            if said and served and said > served:
                line(False, f"{pid}/{name} says a {said // 1024}K context but Ollama serves "
                     f"{served // 1024}K: it would cut prompts off silently (raise OLLAMA_CONTEXT_LENGTH"
                     + (f", or wb model add {pid}/{name} --context {served})" if served >= models.MIN_WINDOW
                        else f": tasks need {models.MIN_WINDOW // 1024}K+)"))
            elif said and said < models.MIN_WINDOW:
                line(False, f"{pid}/{name}: {models.small_window_why(said)}")
            elif said and served and served > said:
                print(f"--  {pid}/{name}: Ollama serves {served // 1024}K, the entry says {said // 1024}K; "
                      f"wb model add {pid}/{name} --context {served} lets its tasks grow")
    try:  # the roles (#1014): one that can't be read stops every wb start
        doc = routes.read()
        if doc != routes.normalize({}):
            print(f"--  roles: {routes.summary(doc)} (wb route)")
    except routes.RoutesError as e:
        line(False, routes.unreadable(e))
    else:
        for good, said in _api_role_lines(doc):  # whether each API role can start now (#1067)
            line(good, said)
        if any(routes.effective_via(doc, r) == "api" for r in routes.roles_of(doc)) and (keys := models.connected()):
            for said in api_key_lines(keys):
                print(said)
    try:  # every wb command makes it: a fresh home has no ~/.local/state yet (the 2026-11-16 audit)
        store.home().mkdir(parents=True, exist_ok=True)
        why = "" if os.access(store.home(), os.W_OK | os.X_OK) else "not writable"
    except OSError as e:
        why = f"can't make it: {e.strerror or e}"
    line(not why, f"state dir {store.home()}" + (f": {why}" if why else ""))
    if not why and store.noexec():  # os.access passes a noexec directory: search is allowed (#851)
        line(False, noexec_line())
    if not why and (fs := store.network_fs(os.path.realpath(store.home()))):  # #849
        print(f"--  the state dir is on {fs}: every machine sharing it lists its tasks; each one "
              "runs, reaps and stops only its own, and takes the GPU under its own lease")
    if not why:  # what it holds and what is left: nothing watched the disk (#342)
        held, whole = store.dir_size(store.home(), budget=3)
        free = store.free_bytes()
        if free is not None:
            line(free >= DISK_SPARE, f"the state dir holds {'' if whole else 'at least '}"
                 f"{store.gb(held)}, with {store.gb(free)} free"
                 + ("" if free >= DISK_SPARE else ": a task's writes fail on a full disk; wb "
                    "discard an open task, or free some")
                 + (f"; history: {kept}" if (kept := history_held()) else ""))
        if hardware.system() == "wsl" and not context.on_windows(str(store.home()), context.windows_drives()):
            drive = store.host_drive(store.home())  # the virtual disk's free space alone hid a full C: (#897)
            print(f"--  free space is at most {drive}'s, the Windows drive WSL's virtual disk is on "
                  "unless it was moved (a moved one's drive isn't seen)" if drive else
                  "--  no Windows drive is mounted: the free space is the virtual disk's, and a "
                  "full Windows drive behind it isn't seen")
        if gitops._modes_hold(str(store.home())) is False:  # exFAT, NTFS, CIFS, drvfs (#683)
            print("--  the state dir's file system keeps no file modes: a task's git ignores them, "
                  "so a script the agent makes executable lands as the repo had it")
    if idle := idle_line():
        print("--  " + idle)
    print("--  " + gpu_line())  # informs only: a CPU-only machine isn't broken
    if said := ollama_line():
        print("--  " + said)
    if unheld := models.unheld_loaded(skip=down):  # a shared Ollama: another user's, a tool's (#378)
        print(f"--  ollama has {', '.join(unheld)} loaded, which no task here holds: a task that "
              "needs the room unloads it (after it goes idle). If others use this Ollama, "
              f"{models.overrides_path().name}'s keep_loaded lists models wb never unloads, and "
              "gpu_gb (when the GPU budget is unknown) lets a model that fits beside them leave them loaded")
    if models.lease_shared():
        print(f"--  the GPU lease is shared at {models.lease_dir()}: every account using it takes turns")
        if closed := models.unshared_lease_files():  # made under a umask 077 before #802
            line(False, f"the GPU lease's {', '.join(p.name for p in closed)} can't be read by the "
                 "other accounts, whose tasks then fail to take the GPU: "
                 f"chmod g+r {' '.join(shlex.quote(str(p)) for p in closed)} (as their owner, or sudo)")
    elif os.path.isdir(models.SHARED_GPU) and not os.environ.get("WB_GPU_DIR"):  # #850
        line(False, f"{models.SHARED_GPU} is the machine's shared GPU lease, and this account can't "
             "write it: add it to the directory's group, then log in again")
    v = lane.abi()
    name = f"Landlock ABI {v}" if v else "Seatbelt"   # macOS's sandbox-exec (#1194)
    if lane.held():  # draw a real lane and try a write outside it: the check is the refusal itself
        import tempfile
        with tempfile.TemporaryDirectory() as inside, tempfile.TemporaryDirectory(dir=Path.home()) as out:
            probe = [sys.executable, "-c", f"open({str(Path(out) / 'x')!r}, 'w')"]
            r = _run_logged(lane.wrap([inside], probe), capture_output=True, text=True, timeout=30)
            # refused by the lane, not by the kernel refusing the lane (exit 126, "workbench
            # lane: …") and not some other failure; a home named "delaney" holds "lane" in the
            # PermissionError's path (the 2026-11-16 audit)
            held = (r.returncode not in (0, 126) and "PermissionError" in r.stderr
                    and not (Path(out) / "x").exists())
        line(held, f"agents write only in their lane ({name})" if held else
             f"the lane didn't hold a write outside it: {r.stderr.strip()[-200:] or 'the write went through'}")
        for gap in lane.gaps(v or "seatbelt"):  # what this kernel's lane breaks for the agent's tools
            print(f"--  {name}: {gap}")
        if gap := context.interop_gap():  # WSL: a Windows program escapes it (the 0.90 review)
            print(f"--  {gap}")
        if gap := context.home_gap():  # doctor's alone: wb start said it on every task (#1322)
            print(f"--  {gap}")
        # from ABI 4 the lane refuses local daemons' ports (#1197, 2026-11-24): checked by a
        # refused connect, as the write above is by a refused write
        if v >= context.NET_ABI:
            refused = set(context.daemon_ports())
            try:
                granted = sorted(context.granted_ports() & refused)
            except RuntimeError:  # commands.json doesn't parse: its own BAD line follows
                granted = []
            denied = sorted(refused - set(granted))
            held, why = _tcp_refused() if denied else (True, "")
            line(held, f"local daemons' TCP ports are out of the lane ({len(denied)} ports)"
                 if held else f"the lane didn't refuse a TCP connect to a denied port: {why}")
    else:
        print("--  agents' writes outside their lane and reads of credentials aren't refused here "
              "(no Landlock, no sandbox-exec): only OpenCode's file tools keep to it; " +
              ("sudo still is (no-new-privileges)" if sys.platform.startswith("linux")
               else "nor is sudo"))
    try:
        context.commands_conf()
        line(True, f"commands.json {context.commands_path()}"
             + ("" if context.commands_path().exists() else " (none: no standing allowances)"))
    except RuntimeError as e:
        line(False, str(e))
        sys.exit(1)  # every task reads it: nothing runs until it is fixed
    # the user's hidden list (wb hide, 2026-12-06): an entry no lane can honour is said, never
    # dropped in silence; one not there yet is fine (kept for when it is made)
    for raw, why in context.hidden_unmet():
        line(False, f'commands.json "hidden": {raw} is not hidden: {why} (wb hide lists them)')
    # one written by hand that hides what every lane must read: hidden as written, so said
    for raw, why in context.hidden_breaking():
        line(False, f'commands.json "hidden": {raw} breaks tasks: {why} (wb hide --remove {raw})')
    # and where the list hides nothing at all: no lane here, the lane off for every task, or
    # for an open task by its own `--path '*'` (the verifiers, 2026-12-06: only the
    # commands.json form was said)
    if n := _hidden_count():
        if gap := _hide_gap():
            line(False, f'commands.json "hidden" ({n}) hides nothing here: {gap}')
        elif off := _lanes_off():
            line(False, f'commands.json "hidden" ({n}) hides nothing from {", ".join(off)}: '
                        "its lane is off (--path '*')")
    from . import profiles
    for good, said in profiles.doctor_lines():  # wb profiles' own lines, only when a profile file exists
        print(f"--  {said}") if good is None else line(good, said)
    for name, where in _mcp_named().items():  # the user's MCP servers for agents (#1202)
        why = context.mcp_servers([name])[1]
        line(not why, why[0] if why else f"MCP server {name} (commands.json): the agents of {where}")
        # one named in a repo its tasks run in, which an API task's lane hides (#1202's review);
        # none with no lane to hide it (neither Landlock nor Seatbelt, or "paths": ["*"]), as wb start
        repos = (context.commands_conf().get("repos") or {}) if lane.held() and context.lane_on() else {}
        for note in context.mcp_checkout_notes([name], list(repos) if where == "every task" else
                                               [r for r in repos if name in (repos[r].get("mcp") or ())]):
            print(f"--  {note.removeprefix('note: ')}")
    for said in setup_lines():  # what the agents get, the user's global OpenCode setup too (#1295 P1)
        print(f"--  {said}")
    snapped = context.snaps(context.TOOLCHAINS) if context.lane_on() else []
    if snapped and sys.platform.startswith("linux"):
        print(f"--  {', '.join(snapped)}: snaps, which can't run in the agent's lane "
              "(no-new-privileges stops snap-confine): install them another way, or turn the lane "
              'off with commands.json "paths": ["*"]')
    skill = context.claude_home() / "skills/workbench/SKILL.md"
    listed = mod_listed()  # information only: a mod loaded another way isn't listed here
    if skill.exists() or not opencode_only:
        line(skill.exists(), f"/workbench skill at {skill.parent}" if skill.exists() else
             f"/workbench isn't in {skill.parent.parent}: wb setup links it")
    else:  # OpenCode alone, set up by wb setup --opencode, which links no Claude Code skill
        print(f"--  /workbench isn't in {skill.parent.parent}: Claude Code's path only (wb setup links it)")
    elsewhere("/workbench", skill.parent, PKG_ROOT / "skill/workbench")
    stale = _mod_behind() if listed else None
    print(f"--  the Claude Code mod is installed as of {stale}, older than this clone's mod: wb update "
          "refreshes it" if stale else
          "ok  the Claude Code mod is installed (workbench@workbench)" if listed else
          "--  the Claude Code mod (the pane, the wake-ups) isn't among Claude Code's installed "
          "plugins: claude plugin install workbench@workbench, unless it loads another way")
    for good, said in oc_lines:
        if good is None:
            print(f"--  {said}")
        else:
            line(good, said)
    for said in driver.doctor_lines():  # a live driver on the agents' own model (#1316): informs
        print(f"--  {said}")
    if kind == "opencode":  # no clone: git's error was said (#1311's third review)
        print(f"ok  install: OpenCode's, at {PKG_ROOT}: {ocplugin.updated_by()}")
    else:
        try:  # how workbench is installed, its local patches, and gh when they need it (#1005)
            for row in patches.doctor_lines(PKG_ROOT, kind):
                print(row)
        except (gitops.GitError, OSError) as e:
            print(f"--  install: {PKG_ROOT}, which git can't read: {e}")
    for row in experiment_lines():
        print(f"--  experiment {row}")
    sys.exit(0 if ok else 1)


def setup_lines() -> list[str]:
    """wb doctor's "what your agents get" (context.agent_setup, #1295 P1): what reaches every
    agent before a task's own files, and what is kept from them. Informs: the user's own setup,
    shown, never judged."""
    try:
        said = context.setup_said(context.agent_setup())
    except (OSError, RuntimeError) as e:
        return [f"what your agents get can't be read: {e}"]
    got = [*said["instructions"], *(f"skill {x}" for x in said["skills"]),
           *(f"plugin {x}" for x in said["plugins"]), *said["runs"]]
    out = [f"agents get {', '.join(got)}: about {said['tokens'] / 1000:.1f}K tokens with OpenCode's "
           "own, before a task's project files and spec (wb start counts those)"]
    if said["kept"]:
        out.append(f"kept from agents: {', '.join(said['kept'])}")
    return out


def _image_flag(s) -> None:
    s.add_argument("--image", action="append", metavar="PATH",
                   help=f"an image for the agent to see (a mockup, a screenshot): PNG, JPEG, GIF or "
                   f"WebP, 10 MiB at most, up to {IMAGE_MAX}; only for a model that takes images")


# ---- every wb command's record in the operator's log (console.py; the owner, 2026-12-06) --------
def _server_reads(a) -> bool:
    """Whether a server verb only looks: none (does it answer), url, the tokens' list, a switch
    asked with no value. The same under `wb server` and under `wb chat`, which still takes every
    one of them (ServerVerbs) and is what both hosts call each minute (`wb chat url --json`)."""
    return (a.action in (None, "url") or a.action == "token" and a.id in (None, "list")
            or a.action in ("boot", "live", "carry-on", "theme", "lang", "newchat", "answers", "mirror")
            and a.id is None)


# Which commands only look: their record is VERBOSE. Every other command changes state, and is one
# NORMAL line when it ends. None: always a read; else whether this call of it is one (the parsed
# arguments; a test that fails reads as a change, the louder side). The hosts poll most of these
# (status, wait, ack, route --json, driver beat, settings offers and help, chat url, away, the
# thread, listener and pending, update --check, top, events), so at normal they would be the whole
# log. A read that exits non-zero is logged at normal all the same when it was refused or failed
# (die's message, a crash), not when the exit status is its answer (wb scout --due: 1 for "not
# due", asked at every idle; ANSWERS), its reader quit (a broken pipe) or it was interrupted.
# `logs` is one though `wb logs level verbose` writes: the change says its own normal line
# (console.set_level). A new command is a change until it is named here.
READS = {
    "status": None, "log": None, "report": None, "diff": None, "watch": None, "wait": None,
    "ack": None,  # moves only a notice's mark, at each wake
    "events": None, "top": None, "backlog": None, "doctor": None, "tune": None, "man": None, "logs": None,
    "verify": None,  # scratch checkouts only
    "shot": lambda a: not a.chat,
    "models": lambda a: not a.set_default,
    "stats": lambda a: a.action is None,
    "spend": lambda a: a.price is None, "savings": lambda a: a.price is None,
    "lessons": lambda a: a.action is None,
    "notes": lambda a: a.action is None,
    "studio": lambda a: (a.studio_cmd in (None, "asks", "learned", "check")
                         or a.studio_cmd == "page" and a.set_file is None
                         or a.studio_cmd in ("limit", "updates", "level") and a.value is None),
    "services": lambda a: a.services_cmd is None,
    "profiles": lambda a: a.profiles_cmd is None,  # the verify command; its exit 1 is its answer (no die)
    "skill": lambda a: a.action in ("list", "show", "scan"),
    "settings": lambda a: a.action in (None, "offers", "help") or a.dry_run,
    # --json is how the show is printed, never what makes a call one: `wb route cap 5 --json`
    # changed the day cap and left no line (the reviewers, 2026-12-06)
    "route": lambda a: (a.what is None or a.dry_run or a.what == "learn"
                        or a.what == "driver" and a.target is None),
    "driver": lambda a: a.model is None and a.effort is None,  # show, and the plugin's beat
    "experiment": lambda a: a.state is None,
    "progress": lambda a: a.state is None and a.after is None,
    "splash": lambda a: a.state is None,
    "deepmode": lambda a: a.state is None, "workflows": lambda a: a.state is None,
    "coding": lambda a: a.what is None,
    "decide": lambda a: a.what is None,
    "scout": lambda a: not (a.done or a.watch or a.unwatch is not None),
    "optimize": lambda a: a.action in ("report", "estimate"),
    "run": lambda a: a.run_cmd in ("status", "report", "flows") or a.run_cmd == "start" and a.dry_run,
    "flow": lambda a: a.flow_cmd == "diff",
    "card": lambda a: a.card_cmd in ("list", "check", "diff"),
    "bench": lambda a: a.bench_cmd in ("list", "report"),
    "schedule": lambda a: a.action == "list",
    "patch": lambda a: a.action == "list",
    "upstream": lambda a: a.action in (None, "ask", "drift", "outdated", "health") or a.action == "mode" and not a.args,
    "update": lambda a: a.check or a.if_due,
    "completion": lambda a: not a.refresh,
    "image": lambda a: a.list, "audio": lambda a: a.list, "video": lambda a: a.list,
    "server": _server_reads,
    # the server's verbs as the server's (but mirror --text, the hosts' post of a turn's answer,
    # which only `wb chat` takes); then the thread, what waits and what is owed, whether
    # the user is away (asked before each wake), the hosts' registration, claim on the chat and
    # receipts, and the plugin's wait on a card
    "chat": lambda a: (_server_reads(a) if a.action in SERVER_VERBS and not (a.action == "mirror" and a.text is not None)
                       else a.action in ("log", "pending", "owed", "listener", "thread", "ack", "away")
                       or a.action == "ask" and bool(a.wait or a.id == "list")),
}
# The exit statuses that are a command's ANSWER though die() says them: a host asks again and
# again, and each "no" was a normal line (the reviewers, 2026-12-06: `wb wait --timeout` timing
# out every few minutes of a long task, a second host's `wb chat listener` standing by each
# minute, a notice or a message another session took first). Verbose-only, as a read's; a crash
# never is, nor any other status.
ANSWERS = {
    "wait": lambda a: (2,),   # timed out, nothing open, the batch done
    "ack": lambda a: (3,),    # already acknowledged
    "chat": lambda a: (1,) if a.action in ("listener", "claim") else (),  # standing by; another session's
}
# The commands that run for as long as something watches (or become another program, attach): a
# VERBOSE line when they start too, since their end may never be written (killed at the host's
# limit, a SIGTERM, an exec).
LONG_LIVED = {
    "events": None, "wait": None, "top": None, "attach": None,
    "watch": lambda a: not (a.once or a.json or a.export),
    "log": lambda a: a.follow, "logs": lambda a: a.follow,
    "server": lambda a: a.action == "serve", "chat": lambda a: a.action == "serve",
}
# A command's positional arguments that are text whatever they look like (a prompt, a note, How
# it will choose's lines, a Settings row's value: How you work's text, a role's Used for):
# `<N chars>` in its record, but for a number or one of RECORD_WORDS. Any other positional is
# shown only when it reads as a name, an id, a number or a path (_NAMELIKE): JSON, quotes and
# text with spaces never.
RECORD_TEXT = {("image", "prompt"), ("video", "prompt"), ("audio", "text"), ("studio", "text"),
               ("studio", "lines"), ("notes", "args"), ("settings", "value"),
               ("sandbox-run", "argv")}  # a program's arguments may hold anything: one `<N chars>`
RECORD_WORDS = frozenset({"on", "off", "true", "false", "yes", "no", "none", "auto", "default", *console.LEVELS})
_NAMELIKE = re.compile(r"(?!-)[A-Za-z0-9_./:@+~,=%\-]{1,120}")
_NUMBER = re.compile(r"[-+]?\$?\d[\d.,]*%?")
# The flags whose VALUE a record shows, by argparse dest: names, ids, paths, model ids, sizes. Any
# other flag's value is `<N chars>` unless it is a number or one of the flag's own choices, so a
# flag added later that takes text (a message, a command, the user's words) is elided without
# anyone remembering to list it; --url and --param are shown as console.argv cuts them.
RECORD_SHOWN = frozenset("""
    after allow_path api ask_kind asked_by at backlog base body_file branch by card case chat_mode context_file
    copy cwd default dir effort engine file files flow follows from_ generator gpu group id image item
    kind lyrics mode model name new_file new_under old_file order origin out palette param path pick
    pick_as price provider ref repo role run schema session set_file sibling size skill skill_from
    skills skip socket source spec stage task thread to tool turn url viewport voice wait""".split())
SAID_MAX = 300    # characters of a refusal in its record
SAID_READ = 2000  # and of its message that are looked at: scrubbing is work per character


# The record's stopwatch, the clock as it was at import: a test that patches time.monotonic for
# the command it runs (a list of answers) must not find main taking two of them.
_STOPWATCH = time.monotonic


def _on(table: dict, a) -> bool:
    """Whether the parsed command ``a`` is in ``table`` (READS, LONG_LIVED)."""
    cmd = getattr(a, "cmd", None)
    if cmd not in table:
        return False
    try:
        return table[cmd] is None or bool(table[cmd](a))
    except AttributeError:  # a flag renamed since: a change, the louder side
        return False


def _ran_by() -> str:
    """Who ran this wb, for its record: store.caller_kind(), or `web` (`web:<name>` for a
    delegate's token) for the web app's own child, and for a call that child detached (_ASKED:
    the page's restart, Start at boot and update, which nobody typed). Only at a terminal's mark:
    a model's `--asked-by` stays the model's."""
    kind = store.caller_kind()
    if kind == "terminal" and store.web_child():
        return f"web:{via}" if (via := store.web_via()) else "web"
    if kind == "terminal" and _ASKED:
        return _ASKED[0]
    return kind


def _command_words(p, a, raw: list[str]) -> tuple[str, list[str]]:
    """The command as its record says it, and the argument values it left out (for _said). From
    the parsed arguments, never the raw command line (an abbreviated `--mess` is `--message` to
    argparse and a stranger to any list): the command and its verbs, its positional arguments
    (text elided: RECORD_TEXT, and whatever does not read as a name), then each flag given, a
    value only where it is no text (RECORD_SHOWN, a number, one of the flag's choices). Each word
    is finished here, so a positional is never read as a flag by anything after (`wb allow t --
    --out "some text"` kept the text, as --out's path); then the scrubber."""
    if a is None:  # never parsed: a usage error, --help or --version
        top = next((x for x in p._actions if isinstance(x, argparse._SubParsersAction)), None) if p else None
        cmd = raw[0] if raw and top is not None and raw[0] in top.choices else "--version" if "--version" in raw else "?"
        return " ".join([cmd, *(["--help"] if {"-h", "--help"} & set(raw) else [])]), []
    words, flags, hidden, node, cmd, given = [], [], [], p, getattr(a, "cmd", ""), set()

    def elided(x: str) -> str:
        hidden.append(x)
        return console.elide(x)
    while node is not None:
        nxt = None
        for act in node._actions:
            v = getattr(a, act.dest, None)
            if isinstance(act, argparse._SubParsersAction):
                if isinstance(v, str) and v in act.choices:
                    words.append(v)
                    nxt = act.choices[v]
                continue
            if v is None or isinstance(act, (argparse._HelpAction, argparse._VersionAction)):
                continue
            items = [y for x in (v if isinstance(v, list) else [v]) for y in (x if isinstance(x, list) else [x])]
            if not act.option_strings:
                items = [str(x) for x in items]
                plain = [bool(_NUMBER.fullmatch(x) or x in RECORD_WORDS or act.choices is not None and x in act.choices)
                         for x in items]
                if (cmd, act.dest) in RECORD_TEXT and not all(plain):  # a note's words: one text
                    hidden.extend(items)
                    words.append(elided(" ".join(items)))
                else:
                    words += [x if ok or _NAMELIKE.fullmatch(x) else elided(x) for x, ok in zip(items, plain)]
                continue
            if v == act.default or act.dest in given:  # --json of a command and of its verb: one flag
                continue
            given.add(act.dest)
            longs = [o for o in act.option_strings if o.startswith("--")]
            flag = longs[0] if longs else act.option_strings[0]
            if act.nargs == 0:
                if v is False and len(longs) > 1:  # --no-self-review, never its opposite (BooleanOptionalAction)
                    flag = next((o for o in longs if o.startswith("--no-")), flag)
                flags.append(flag)
                continue
            for x in items:
                if isinstance(x, (int, float)) or act.choices is not None and x in act.choices:
                    flags += [flag, str(x)]
                elif act.dest in RECORD_SHOWN:  # a name, an id, a path, a URL: as console.argv shows one
                    flags.append(shown := console.argv([flag, str(x)]))
                    if str(x) not in shown:
                        hidden.append(str(x))
                else:
                    flags += [flag, elided(str(x))]
        node = nxt
    return console.scrub(" ".join(words + flags)), hidden


def _hide(msg: str, hidden: list[str]) -> str:
    """``msg`` without the argument values the record's words left out (``hidden``), in whatever
    form it quotes them (as given, shell-quoted, as a repr or a JSON string, on one line): each
    is `<N chars>` here too."""
    msg = str(msg)[:64 * 1024]
    forms: dict[str, str] = {}
    for raw in hidden:
        for form in (raw, raw.strip(), " ".join(raw.split()), shlex.quote(raw), repr(raw)[1:-1], json.dumps(raw)[1:-1]):
            if len(form) >= 4:
                forms.setdefault(form, console.elide(raw))  # as the words say it, whatever the quoting added
    for form in sorted(forms, key=len, reverse=True):
        msg = msg.replace(form, forms[form])
    return msg


def _said(msg: str, hidden: list[str]) -> str:
    """A refusal's message as its record says it. Without the argument values the record's words
    left out: die's messages echo them (`'<the text>' isn't a task name`, a Settings refusal's
    whole command with How you work's text), and said= put back what the words had elided (the
    reviewers, 2026-12-06). Then scrubbed by value while it is as it was said, on one line, and
    as text wb did not make (console.foreign: a message carries git's stderr, an exception's
    words, a provider's body), cut to SAID_MAX."""
    msg = _hide(msg, hidden)
    if len(msg) > SAID_READ:  # cut at a word's end: half a secret has no shape
        msg = msg[:SAID_READ].rsplit(None, 1)[0][:SAID_READ]
    return console.foreign(" ".join(console.scrub(msg).split()), SAID_MAX)


def _crash_said(e, hidden: list[str]) -> str:
    """A crash as its record says it: console.err's words, and an exception's message (a
    KeyError's key, a ValueError's value) without the argument values it quotes."""
    if isinstance(e, (OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError)) or not hidden:
        return f"crashed: {_hide(console.err(e), hidden)}"
    said = console.foreign(_hide(str(e), hidden))
    return f"crashed: {type(e).__name__}" + (f": {said}" if said else "")


def _git_said(e) -> str | None:
    """What the record says of a failed git call: its arguments through console.argv (a commit's
    -m is `<N chars>`) and git's answer as foreign text; None for any other failure."""
    args = getattr(e, "argv", None)
    if args is None:
        return None
    return f"{console.argv(['git', *map(str, args)])}: {console.foreign(getattr(e, 'err', None) or '')}"[:SAID_MAX]


def _seen(seen: dict, p, a, raw: list[str]) -> None:
    """What the record needs of the parsed command, taken before the command runs: handlers
    change the arguments they were given (`wb chat url --json` gained --port 8090, `wb accept t`
    --merge, `wb update --if-due` --check), and the record said what they made of them."""
    seen["p"], seen["a"] = p, a
    try:
        seen["words"], seen["hidden"] = _command_words(p, a, raw)
        seen["read"], seen["long"] = _on(READS, a), _on(LONG_LIVED, a)
        seen["answers"] = tuple(ANSWERS[a.cmd](a)) if getattr(a, "cmd", None) in ANSWERS else ()
    except Exception:  # a record never changes how a command runs
        seen.setdefault("words", str(getattr(a, "cmd", None) or "?"))


def _record(raw: list[str], seen: dict, code: int, crash, secs: float) -> None:
    """One line of the operator's log for a wb command that ended: its words, who ran it, its exit
    status and seconds, and why when it was refused or failed (die's message through _said; a
    crash's type). NORMAL for a state change and for any refusal or failure, VERBOSE for a read
    (READS), an exit status that is the command's answer (ANSWERS), a read whose reader quit or
    that was interrupted. Never raises: a record never changes how a command ends."""
    try:
        a = seen.get("a")
        if a is None and crash is not None:
            return  # nothing parsed and nothing exited: not a command (a test's stand-in parser)
        said = None
        if isinstance(crash, KeyboardInterrupt):
            said = "interrupted"
        elif crash is not None:
            said = _crash_said(crash, seen.get("hidden") or [])
        elif code and _DIED:
            msg, ready = (*_DIED, None, None)[:2]
            said = console.scrub(ready)[:SAID_MAX] if ready is not None else _said(msg, seen.get("hidden") or [])
        read = seen.get("read")
        quiet = (a is None and not code
                 or read and (not code or said is None or seen.get("pipe") or isinstance(crash, KeyboardInterrupt))
                 or crash is None and bool(code) and code in seen.get("answers", ()))
        if quiet and not console.verbose():
            return
        words = seen["words"] if "words" in seen else _command_words(seen.get("p"), None, raw)[0]
        (console.detail if quiet else console.say)("wb", words, by=_ran_by(), exit=code, s=f"{secs:.2f}", said=said)
    except Exception:
        pass


def main(argv=None):
    store.absolute_env()  # before anything reads a path from the environment or a child inherits it
    gitops.drop_repo_env()  # a git hook's GIT_INDEX_FILE, a vcsh shell's GIT_DIR: never ours (#798)
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw[:1] == ["complete"]:  # the shells' live names (bin/wb starts it before this import)
        from . import completion  # every TAB: nothing logged, nothing more imported (2026-12-06)
        sys.exit(completion.live(raw[1:]))
    # Around all of it, the parse too: argparse's usage error and die() leave by SystemExit, which
    # nothing below catches, so only here are the exit status and the seconds known (_record).
    # Whatever is raised goes on unchanged: the tests call this in-process and catch it.
    began, seen, code, crash = _STOPWATCH(), {}, 0, None
    _DIED.clear()
    _ASKED.clear()  # as _DIED: the tests run many commands in one process
    try:
        _run(argv, raw, seen)
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 0 if e.code is None else 1
        raise
    except BaseException as e:  # Ctrl-C; in-process, a bug (it is re-raised for the tests)
        code, crash = 130 if isinstance(e, KeyboardInterrupt) else 1, e
        raise
    finally:
        _record(raw, seen, code, crash, _STOPWATCH() - began)


def _run(argv, raw: list[str], seen: dict) -> None:
    """main's work: parse, then the command. ``seen`` takes the parser and the parsed arguments
    for the command's record."""
    seen["p"] = p = parser()
    a = p.parse_args(argv)
    _seen(seen, p, a, raw)
    _asker(a)  # --asked-by: whose click a detached call answers, before its first line
    if seen.get("long") and console.verbose():
        console.detail("wb", f"{seen['words']}: started", by=_ran_by())
    try:
        store.note_claude_session()  # which sessions a /clear gave this process (spend.usage)
        store.note_task_session(getattr(a, "name", None) or getattr(a, "task", None))  # (#719)
    except OSError:
        pass  # a measurement's record never stops a command
    try:
        write = _setting_write(raw)
        if write is None:
            a.f(a)
        else:
            with write:
                a.f(a)
    except RuntimeError as e:  # wb's own failures (git, a config that doesn't parse): a message
        die(str(e), said=_git_said(e))
    except UnicodeError as e:  # text no encoding takes: a line, not a traceback (#873)
        die(str(e))
    except OSError as e:  # a --spec, --message or --file that isn't there: a line, not a traceback
        seen["pipe"] = isinstance(e, BrokenPipeError)  # a reader that quit (| head): no failure of a read's
        if store.disk_full(e):  # (#342)
            kept = history_held(budget=1)
            die(f"the disk is full ({e.filename or store.home()}: {e.strerror}): free some, or wb "
                "discard an open task (wb status lists them)" + (f"; history: {kept}" if kept else ""))
        die(f"{e.filename}: {e.strerror}" if e.filename else str(e))  # (the 2026-11-16 audit)
    except Exception as e:  # a bug: the traceback, then the way to a fix the user keeps (#1005)
        if argv is not None:  # in-process (the tests): a crash caught as SystemExit passed ~160
            raise             # refusal tests as if it were the refusal (#1005, 2026-11-22)
        traceback.print_exc()
        _DIED[:] = [None, _crash_said(e, seen.get("hidden") or [])]  # the record's why: the traceback stays on stderr
        who = patches.driver_name()  # "the orchestrator agent" outside a known driver (2026-12-02)
        print(f"wb crashed: a bug in workbench. {who[:1].upper() + who[1:]} can fix it for you as a local patch "
              f"(wb patch) and offer it upstream ({PKG_ROOT / 'CONTRIBUTING.md'})", file=sys.stderr)
        sys.exit(1)


class _Said:
    """sys.stdout as it was, remembering the last line written: a Settings write's `said`."""

    def __init__(self, out):
        self.out, self.text = out, ""

    def write(self, data):
        self.text = (self.text + data)[-4096:]
        return self.out.write(data)

    def last(self) -> str:
        return next((ln.strip() for ln in reversed(self.text.splitlines()) if ln.strip()), "")

    def __getattr__(self, name):
        return getattr(self.out, name)


class _SettingWrite:
    """One Settings row's write, logged once in one place (#1355): the row's value before the
    command runs, wb's last line while it runs, and after it exits 0 settings.logged's row of
    settings-changes.jsonl (from, to, by whom: settings.actor), which stamps chat/settings-rev.json
    so an open page redraws. A refusal (a nonzero exit, an error) logs nothing; nor does a no-op."""

    def __init__(self, settings, key: str, value: str):
        self.settings, self.key, self.value = settings, key, value

    def __enter__(self):
        self.before = self.settings.current(self.key)
        self.out = sys.stdout
        sys.stdout = self.said = _Said(self.out)
        return self

    def __exit__(self, et, e, tb):
        sys.stdout = self.out
        if et is None or (et is SystemExit and e.code in (0, None)):
            try:
                self.settings.logged(self.key, self.value, self.before, self.said.last())
            except OSError as err:  # the log never fails the change it logs; the setting changed with
                # no row, so no page and no driver heard of it: the operator's log says that much
                console.say("settings", "a change went through, but its row wasn't written", key=self.key,
                            by=_ran_by(), why=console.err(err))
        return False


def _setting_write(raw: list[str]) -> _SettingWrite | None:
    """The log of a Settings row's own command line (settings.key_for), or None for any other."""
    if not raw or raw[0] not in ("route", "coding", "workflows", "deepmode", "progress", "splash", "experiment",
                                 "optimize", "model", "image", "audio", "video", "chat", "server", "skill",
                                 "upstream", "studio", "decide", "logs", "profiles", "hide"):  # settings.LOGGED: no import for the rest
        return None
    from . import settings  # it imports this module
    hit = settings.key_for(raw)
    return _SettingWrite(settings, *hit) if hit else None


def _restart_delay(v: str) -> float:
    """wb server restart's --delay: seconds, 0 to 60. `nan` reached time.sleep and crashed with a
    traceback (the review, 2026-12-04)."""
    try:
        s = float(v)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{v!r} is not a number of seconds") from None
    if not math.isfinite(s) or not 0 <= s <= 60:
        raise argparse.ArgumentTypeError(f"{v}: seconds from 0 to 60")
    return s


def _candidates(v: str) -> int:
    """--n for wb image and wb audio: 0 or below exited 0 having made nothing, a GPU engine's
    lease taken all the same (#592)."""
    try:
        n = int(v)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{v!r} is not a whole number") from None
    if n < 1:
        raise argparse.ArgumentTypeError(f"{n}: at least 1")
    return n


# The verbs of `wb chat` (the messages) and of `wb server` (the web app's server: it runs and
# configures it), split on 2026-12-04 (the owner: "wb chat is maybe not the best acronym, i think it
# should change to wb server"). The rule: a verb that starts, stops, links or configures the server
# (a switch Settings' Web app rows show, a token) is the server's; one that moves a message, a receipt,
# a card or a conversation's registration is chat's. `mirror` is both: its switch (on|off) the
# server's, the hosts' post of a turn's answer (--text) chat's: `wb chat` takes both forms, `wb server`
# only on|off (its parser has no --text, --after or --turn: nothing posts a turn's answer through it).
CHAT_VERBS = ("reply", "listen", "log", "ack", "claim", "pending", "notice", "ended", "listener", "away", "back",
              "thread", "ask", "owed", "mirror", "interrupt", "control")
SERVER_VERBS = ("serve", "on", "off", "restart", "url", "token", "boot", "live", "carry-on", "theme", "lang",
                "newchat", "answers", "mirror")


class ServerVerbs(tuple):
    """`wb chat`'s verbs as --help, its usage error and completion list them (iterated: the messages
    alone), and as argparse checks one (`in`): the server's too, so `wb chat serve` (every unit wb
    installed before 2026-12-04), `wb chat on` and the rest still run."""

    def __new__(cls, shown, hidden):
        out = super().__new__(cls, shown)
        out.hidden = frozenset(hidden)
        return out

    def __contains__(self, verb) -> bool:
        return tuple.__contains__(self, verb) or verb in self.hidden


def _server_flags(s, hide: bool) -> None:
    """The flags of the server's verbs: shown on `wb server`, hidden but parsed on `wb chat` (its old forms)."""
    hide = argparse.SUPPRESS if hide else None
    s.add_argument("--as-user", action="store_true", help=hide or "token add: a token that speaks as you (wbu-), "
                   "for a client of your own; only you make one, here or in the web app's Connect page")
    s.add_argument("--repo", action="append", metavar="PATH", help=hide or "token add: a project its sends may "
                   "reach (again for more; default: any), the one it reaches when it names none")
    s.add_argument("--dispatch", action="store_true", help=hide or "token add: its sends may open a headless "
                   "conversation where none can take them (only you let one; off with a local orchestrator model)")
    s.add_argument("--driver", choices=["claude", "opencode"], help=hide or "token add --dispatch: the driver its "
                   "headless conversations run (default: the one on this PATH, Claude Code when both are)")
    s.add_argument("--new-under", action="append", metavar="DIR", help=hide or "token add --dispatch, token set: a "
                   "directory its sends may have wb make a new project directly under (again for more)")
    s.add_argument("--no-new-under", action="store_true", help=hide or "token set: it makes no new projects")
    s.add_argument("--unattended", choices=["refuse", "fail"], help=hide or "token add --dispatch, token set: what an ask "
                   "nobody answers on the web app does in its conversations (refuse, the default: the driver "
                   "carries on without it; fail: the turn ends)")
    s.add_argument("--no-boot", action="store_true", help=hide or "token add --dispatch: leave the web app's start "
                   "at boot as it is (by default it is turned on: wb server boot on)")
    s.add_argument("--boot", action="store_true", help=hide or "on: and start it with the machine (its service enabled; "
                   "on Linux, your linger on)")
    s.add_argument("--port", type=int, help=hide or f"on: the port to keep, as `wb server on <port>`; default: "
                   f"the running server's (chat/port.json), else the one kept, else {chat.PORT}")


def cmd_server(a):
    """`wb server`: the web app's server (cmd_chat's server verbs); no verb: whether it answers."""
    if a.action is None:
        print(chat_line()[1])
        return
    if a.delay is not None and not (a.action == "restart" or a.action == "boot" and a.id in ("on", "off")):
        die("--delay goes with wb server restart")  # and the page's detached boot on|off (cmd_chat)
    cmd_chat(a)


def parser() -> argparse.ArgumentParser:
    """wb's commands and flags (main; the bench driver starts its replays through it)."""
    ap = argparse.ArgumentParser(prog="wb", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"wb {__version__}")
    # who asked, for a call the web app's page detached (_ASKED). Ahead of the command, never one
    # of its flags: `… server restart --delay 3` stays the detached call's last words
    ap.add_argument(ASKED_BY, type=_asker_arg, help=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("start", help="hand a task to an OpenCode agent (GPU or API)")
    s.add_argument("name")
    s.add_argument("--spec", required=True, help="spec file, or - for stdin")
    _image_flag(s)
    s.add_argument("--repo", default=".")
    s.add_argument("--role", metavar="ROLE",
                   help="the kind of work, whose model the user set (wb route): significant, trivial, "
                   "writing, a deep workflow's (its card too, #1652) or a role of the user's own (#1625); "
                   "default: --card's, else from --size (trivial, else significant)")
    s.add_argument("--size", choices=["trivial", "significant"],
                   help="the slice and the GPU router's size; default: from --role (trivial for the "
                   "trivial role, else significant)")
    s.add_argument("--model", help="an OpenCode model id or a fragment of one; default: the role's "
                   "model (wb route), on the GPU the router's choice for --size: its guess from "
                   "model size, corrected by past results")
    s.add_argument("--test", help="acceptance command, run in the worktree after every round")
    s.add_argument("--candidates", type=int, metavar="N", help="a generator role (wb route <role> "
                   "--generator): how many files its engine makes (default 4 images, 3 clips; #1652)")
    s.add_argument("--checkin", type=float, metavar="MIN",
                   help="wake the driver every MIN minutes while it runs, with a digest of progress "
                   "(default off: each wake costs the driver its whole context)")
    s.add_argument("--self-review", action=argparse.BooleanOptionalAction, default=None,
                   help="once the tests pass, one more automatic round in which the agent "
                   "reviews its own change against the spec's checks, before the driver is woken "
                   "(default: learned per model, on until its record says otherwise)")
    s.add_argument("--auto-fix", type=int, default=None,
                   help="rounds that send failing tests back without waking the driver (default 2 "
                   "on the GPU, 1 on API)")
    s.add_argument("--ask-budget", type=int, default=None,
                   help="questions the agent may ask (default 2; a --card's own, 0 for a report card)")
    s.add_argument("--ask-timeout", type=int, default=1200)
    s.add_argument("--round-timeout", type=int, help="seconds a round may run (default 2400, "
                   "longer for a model measured slow on this machine)")
    s.add_argument("--silence-timeout", type=int, help="seconds with no output before the round "
                   "is stopped (default 900, longer for a model measured slow)")
    s.add_argument("--think-timeout", type=int, help="seconds of generating with no tool call or "
                   "word before the runner nudges the agent to act (default 420, or what the "
                   "model's measured speed gives; 0 turns it off)")
    s.add_argument("--test-timeout", type=int, default=900, metavar="SECS",
                   help="seconds the acceptance command may run (default 900)")
    s.add_argument("--unload-for-tests", action="store_true",
                   help="free this GPU of every model (keep_loaded aside) before each test run, "
                        "for tests that need the GPU")
    s.add_argument("--no-sign", action="store_true",
                   help="commit this task's work unsigned, whatever commit.gpgsign says")
    s.add_argument("--no-base-check", action="store_true",
                   help="don't run the acceptance command once on the base before the agent starts")
    s.add_argument("--base", default="HEAD")
    s.add_argument("--force", action="store_true", help="queue the --model asked for even if it "
                   "can't run now")
    # the default since #1322: a start that can't run yet queues; kept for old callers
    s.add_argument("--queue", action="store_true", help=argparse.SUPPRESS)
    s.add_argument("--trial", action="store_true", help="a check of workbench itself (a scratch "
                   "repo): its result and lessons don't count as evidence")
    s.add_argument("--local-only", action="store_true", help="this task's code stays on this "
                   "machine: an API model is refused (exit 3), as for a repo commands.json marks "
                   "local_only")
    s.add_argument("--backlog", metavar="NAME", help="one of a batch left to run (overnight): "
                   "wb backlog NAME reports on the batch")
    s.add_argument("--after", metavar="HH:MM", type=after_time,
                   help="hold the task, queued, until this local time (the next one: tomorrow's "
                   "once today's has passed), its checkout too; implies --queue")
    s.add_argument("--group", metavar="NAME", help="one of the tasks a request fans out to (dynamic "
                   "workflows): the pane draws them under one header")
    s.add_argument("--no-claude-md", action="store_true",
                   help="start even though the repo has no AGENTS.md or CLAUDE.md (or .claude/CLAUDE.md)")
    s.add_argument("--allow", action="append", metavar="PATTERN",
                   help="let the agent run a command outside the everyday list, e.g. \"curl *\"")
    s.add_argument("--allow-path", action="append", metavar="DIR",
                   help="let the agent read and write this directory outside its lane")
    s.add_argument("--allow-port", action="append", metavar="N", type=tcp_port,
                   help="let the agent connect to this TCP port, which the lane refuses")
    s.add_argument("--skill", action="append", metavar="NAME",
                   help="hand the agent this library skill (repeatable; wb skill list)")
    s.add_argument("--setup", metavar="CMD",
                   help="run this in the agent's lane to set the worktree up before the base check "
                   "(e.g. 'npm ci'); a failure stops the task before any round (default: "
                   "commands.json \"repos\")")
    s.add_argument("--setup-timeout", type=int, metavar="SECS",
                   help="seconds the setup may run, in the worktree and in each scratch checkout "
                   "(default 1800, or commands.json \"repos\" \"setup_timeout\")")
    s.add_argument("--copy", action="append", metavar="PATH",
                   help="copy this ignored path from your checkout into the worktree (repeatable; "
                   "from a package, read from the package; never a secret)")
    s.add_argument("--sibling", action="append", metavar="PATH",
                   help="let the agent read a directory around the repo at the same relative "
                   "path: NAME or ../NAME beside it, ../../shared/lib further up (repeatable)")
    s.add_argument("--report", action="store_true",
                   help="a report task (#1278): read-only, no diff; it returns one JSON object, "
                   "checked against --schema, and wb accept keeps it without a commit")
    s.add_argument("--card", metavar="NAME", help="a role card (agent/roles, $WB_ROLES): its "
                   "instructions, schema, tools, steps and skills; its tasks run on role NAME's model "
                   "(a deep workflow's follows another until it has its own: wb route, #1652)")
    s.add_argument("--schema", metavar="FILE|NAME", help="with --report: the result's JSON Schema "
                   "(a file, or a shipped name: findings, verdict, judgments, review, triage)")
    s.add_argument("--tools", choices=REPORT_TOOLS, help="with --report: read (the default: read "
                   "and run in a scratch copy, never edit) or none (no tools: text in, object out)")
    s.add_argument("--run", metavar="RUN", help=argparse.SUPPRESS)  # the run's driver's (wb run)
    s.add_argument("--stage", metavar="ID", help=argparse.SUPPRESS)
    s.add_argument("--item", metavar="KEY", help=argparse.SUPPRESS)
    s.set_defaults(f=cmd_start)

    s = sub.add_parser("feedback", help="send review feedback for another round")
    s.add_argument("name")
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--text"); g.add_argument("--message", help="a file, or - for stdin")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--fresh", action="store_true",
                   help="start the agent on a fresh session, handed the task and the work so far")
    g.add_argument("--keep-context", action="store_true",
                   help="continue the session even if it is getting full")
    s.add_argument("--spec-gap", action="append", metavar="WHAT",
                   help="this round is the spec's fault: what it missed (repeatable)")
    _image_flag(s)
    s.set_defaults(f=cmd_feedback)
    s = sub.add_parser("rewind", help="put the worktree back to an earlier review round's files")
    s.add_argument("name"); s.add_argument("round", help="the review round, as its notice says, "
                                           "or <N>h: edits by hand a rewind kept")
    s.set_defaults(f=cmd_rewind)
    s = sub.add_parser("next", help="commit the approved step and send the same agent the next one")
    s.add_argument("name"); s.add_argument("--spec", required=True, help="the next step's spec file, or - for stdin")
    _image_flag(s)
    s.add_argument("--message", "-m", required=True, help="commit subject for the approved step")
    s.add_argument("--test", help="the next step's acceptance command (default: unchanged)")
    s.add_argument("--include", action="store_true", help="commit it even with more than "
                   f"{gitops.NEW_FILES_MAX} new files or a large new binary (build output?), and the files "
                   "the agent wrote that git ignores")
    s.add_argument("--no-sign", action="store_true",
                   help="commit it unsigned, whatever commit.gpgsign says (a key that needs unlocking)")
    s.add_argument("--fresh", action="store_true", help="a fresh session instead of the same one")
    s.add_argument("--take-claude-md", action="store_true",
                   help="put the agent's proposed CLAUDE.md/AGENTS.md (<name>.proposed) over the "
                   "file before committing; without it they are dropped")
    s.add_argument("--spec-gap", action="append", metavar="WHAT",
                   help="a round this step took was the spec's fault: what it missed (repeatable)")
    s.add_argument("--allow", action="append", metavar="PATTERN",
                   help="let the agent run a command outside the everyday list, e.g. \"curl *\"")
    s.add_argument("--skill", action="append", metavar="NAME",
                   help="the skills for the next step (repeatable; replaces the set; default: unchanged)")
    s.set_defaults(f=cmd_next)

    s = sub.add_parser("skill", help="the skill library for the agents: list, show, add, "
                       "patch, scan, import, retire, restore; hand a task a skill or take it back")
    ss = s.add_subparsers(dest="action", required=True)
    ss.add_parser("list", help="every skill, how often it was offered, loaded and helped")
    x = ss.add_parser("show"); x.add_argument("name")
    x = ss.add_parser("add", help="add or update a skill: a SKILL.md, or a directory holding one")
    x.add_argument("name"); x.add_argument("--from", dest="source", required=True)
    x.add_argument("--message", "-m", required=True, help="why: what review taught")
    x.add_argument("--source", dest="origin", help="where an imported skill came from (url@commit, license)")
    x.add_argument("--lesson", action="append", metavar="ID", help="the lessons this takes in (wb lessons)")
    x.add_argument("--reviewed", action="append", metavar="RULE", help="a scan rule whose critical "
                   "findings you have read and judged safe: they pass, recorded in the commit (repeatable)")
    x = ss.add_parser("patch", help="fix one passage of a skill in place")
    x.add_argument("name")
    x.add_argument("--old", help="the passage to replace (it must occur exactly once)")
    x.add_argument("--new", help="what replaces it")
    x.add_argument("--old-file"); x.add_argument("--new-file")
    x.add_argument("--message", "-m", required=True, help="why: what review taught")
    x.add_argument("--lesson", action="append", metavar="ID", help="the lessons this takes in (wb lessons)")
    x = ss.add_parser("import", help="fetch a skill from outside for the driver to read: scanned, never added by itself")
    x.add_argument("src", nargs="?", help="a git URL, owner/repo (GitHub), or a local path")
    x.add_argument("--path", help="the skill's directory inside it")
    x.add_argument("--as", dest="name", help="the name it would take here")
    x.add_argument("--sweep", action="store_true", help="list your own skills, agents and commands in "
                   "Claude Code's and OpenCode's places, and which have a twin here (#1463)")
    x.add_argument("--json", action="store_true", help="with --sweep: as JSON")
    x = ss.add_parser("opencode", help="your global OpenCode skills, on or off for agents (all on by default)")
    x.add_argument("name", nargs="?"); x.add_argument("state", nargs="?", choices=("on", "off"))
    x = ss.add_parser("scan", help="the security scan, for a library skill or any path")
    x.add_argument("name")
    x = ss.add_parser("retire"); x.add_argument("name")
    x.add_argument("--message", "-m", required=True, help="why it is no longer needed")
    x = ss.add_parser("restore"); x.add_argument("name")
    for verb, what in (("hand", "give a task's agent skills"), ("take", "take skills back")):
        x = ss.add_parser(verb, help=what + ", from its next run")
        x.add_argument("task"); x.add_argument("names", nargs="+")
    s.set_defaults(f=cmd_skill)
    s = sub.add_parser("lessons", help="what tasks taught, waiting to become skills")
    s.add_argument("action", nargs="?", choices=["close"])
    s.add_argument("ids", nargs="*")
    s.add_argument("--task", help="only this task's")
    s.add_argument("--all", action="store_true")
    s.add_argument("--message", "-m", default="", help="why it isn't a skill")
    s.set_defaults(f=cmd_lessons)
    s = sub.add_parser("notes", help="what the driver learned about how the user wants delegation "
                       "run, carried into every project")
    s.add_argument("action", nargs="?", choices=["add", "drop"])
    s.add_argument("args", nargs="*", help="the note (add), or its numbers or ids (drop)")
    s.set_defaults(f=cmd_notes)
    s = sub.add_parser("studio", help="what the driver makes pictures, sound, video and 3D with: look and "
                       "report (found.json), How you work, the paid limit, tool updates, Asking first, its notes, How it will "
                       "choose, checks")
    s.add_argument("--json", action="store_true", help="the look, the page, the notes and Asking first as JSON")
    ss = s.add_subparsers(dest="studio_cmd")
    x = ss.add_parser("page", help="print How you work and its version, or write it over that version")
    x.add_argument("--set-file", metavar="F", help="write F's text (UTF-8, 8,000 bytes at most; - for stdin)")
    x.add_argument("--base", metavar="VERSION", help="with --set-file: the version read ('' for not written); "
                   "another one now is refused, exit 3")
    x.add_argument("--allow-empty", action="store_true", help="with --set-file: let empty text empty the page")
    x = ss.add_parser("limit", help="print or set the paid limit: ask before a paid request over USD")
    x.add_argument("value", nargs="?", metavar="USD|off")
    x = ss.add_parser("updates", help="print or set how the driver keeps the tools it uses up to date: "
                      "auto (default: updates them and says so), ask (one question first), off (reports only)")
    x.add_argument("value", nargs="?", metavar="auto|ask|off")
    # Asking first (#1720): the level, a topic's line in How you work, and every topic's verdict
    x = ss.add_parser("level", help="print or set Asking first: never, normal (default) or careful, each "
                      "resetting every topic to it (the lines it drops said), or custom: each topic set by its line, "
                      "starting from the level it was on (the old low and medium are normal, high is careful)")
    x.add_argument("value", nargs="?", metavar="never|normal|careful|custom")
    x = ss.add_parser("ask", help="write a topic's line in How you work's Asking section: never or always "
                      "ask (under a level, Asking first becomes custom from it), or default (the line removed: the "
                      "level decides); github, coding and updates write their Settings row through")
    x.add_argument("topic")
    x.add_argument("mode", metavar="never|always|default")
    x.add_argument("--said", metavar="WORDS", help="the user's own words, kept in the line's note "
                   "(needed from a driver for any change: a line, or a default that removes one or a Settings choice)")
    x.add_argument("--base", metavar="VERSION", help="the page version read ('' for not written); "
                   "another one now is refused, exit 3")
    x = ss.add_parser("asks", help="whether the driver asks before each topic, and why")
    x.add_argument("topic", nargs="?")
    x.add_argument("--json", action="store_true", dest="asks_json", help="{topic: {ask, why, how, line}}")
    x = ss.add_parser("choose", help="replace How the driver will choose: up to 5 lines of 80 characters, "
                      "each ending with its source tag")
    x.add_argument("lines", nargs="+", metavar="LINE")
    x = ss.add_parser("learn", help="add a note (a tool fact that changes a future choice), or drop one")
    x.add_argument("text", nargs="?")
    x.add_argument("--drop", metavar="ID|N", help="drop the note with this id, or number N in wb studio learned")
    ss.add_parser("learned", help="the driver's notes, newest first")
    x = ss.add_parser("check", help="what a model that can't see or hear can read of pictures, sounds and videos")
    x.add_argument("files", nargs="+", metavar="FILE")
    x.add_argument("--palette", metavar="FILE", help="count the colours outside this palette (a PNG, a .gpl, "
                   "or one #rrggbb a line)")
    s.set_defaults(f=studio.cmd_studio)
    s = sub.add_parser("image", help="generate images with a local image model, for the driver to "
                       "look at and choose from")
    s.add_argument("prompt", nargs="?", help="the prompt; or pick (rank takes with the decision model, "
                   "#1722) or kept (the take kept)")
    s.add_argument("files", nargs="*", metavar="FILE", help="with pick: the takes or their batch directory; "
                   "with kept: the take kept")
    s.add_argument("--brief", help="with pick: what the image is for, as the prompt said it")
    s.add_argument("--n", type=_candidates, help="candidates (seeds SEED, SEED+1, ...; default 4, an online engine's 1)")
    s.add_argument("--size", default="1024x1024")
    s.add_argument("--seed", type=int)
    s.add_argument("--out", help="directory (default: a new one under $WB_HOME/images)")
    s.add_argument("--engine", help="an engine from images.json (default: its \"default\", else the first)")
    s.add_argument("--role", help="a role whose model is an image engine (wb route <role> --generator image:<engine>, #1652)")
    s.add_argument("--ref", action="append", help="a reference image (repeatable), for engines "
                   "that take them")
    s.add_argument("--list", action="store_true", help="the configured engines")
    s.add_argument("--default", metavar="NAME", help="make NAME the engine used without --engine "
                   "(images.json's \"default\")")
    s.add_argument("--wait", action="store_true", help="wait for the tasks holding the GPU instead "
                   "of refusing (long: run it in the background)")
    s.set_defaults(f=cmd_image)
    s = sub.add_parser("audio", help="generate speech, sound effects or music with a local audio "
                       "model, each candidate checked for the driver, which can't hear it")
    s.add_argument("text", nargs="?", help="the script (speech) or the description (sfx, music)")
    s.add_argument("--kind", choices=audio.KINDS, help="this kind's default engine, else its first "
                   "(default: the first engine's kind)")
    s.add_argument("--n", type=_candidates, help="candidates (seeds SEED, SEED+1, ...; default 3, an online engine's 1)")
    s.add_argument("--seconds", type=float, help="the length, for engines that take one")
    s.add_argument("--voice", help="one of the engine's voices")
    s.add_argument("--ref", action="append", help="a reference clip (repeatable): a voice the "
                   "user has the right to, for engines that take them")
    s.add_argument("--lyrics", metavar="FILE", help="lyrics for a song (- reads stdin)")
    s.add_argument("--seed", type=int)
    s.add_argument("--engine", help="an engine from audio.json")
    s.add_argument("--role", help="a role whose model is an audio engine (wb route <role> --generator audio:<engine>, #1652)")
    s.add_argument("--out", help="directory (default: a new one under $WB_HOME/audio)")
    s.add_argument("--no-check", action="store_true", help="skip the listener and the spectrograms")
    s.add_argument("--list", action="store_true", help="the configured engines")
    s.add_argument("--default", metavar="NAME", help="make NAME its kind's engine used without "
                   "--engine (audio.json's \"default_<kind>\")")
    s.add_argument("--wait", action="store_true", help="wait for the tasks holding the GPU instead "
                   "of refusing (long: run it in the background)")
    s.set_defaults(f=cmd_audio)
    s = sub.add_parser("video", help="generate video clips with a video model of the user's, each "
                       "checked and drawn as a strip of frames for the driver to look at (#1652)")
    s.add_argument("prompt", nargs="?")
    s.add_argument("--n", type=_candidates, help="candidates (seeds SEED, SEED+1, ...; default 2, an online engine's 1)")
    s.add_argument("--seconds", type=float, help="the length (default: the engine's \"seconds\", else 5)")
    s.add_argument("--size", help="WIDTHxHEIGHT (default: the engine's \"size\", else 1280x720)")
    s.add_argument("--seed", type=int)
    s.add_argument("--out", help="directory (default: a new one under $WB_HOME/videos)")
    s.add_argument("--engine", help="an engine from videos.json (default: its \"default\", else the first)")
    s.add_argument("--role", help="a role whose model is a video engine (wb route <role> --generator video:<engine>)")
    s.add_argument("--list", action="store_true", help="the configured engines")
    s.add_argument("--default", metavar="NAME", help="make NAME the engine used without --engine "
                   "(videos.json's \"default\")")
    s.add_argument("--wait", action="store_true", help="wait for the tasks holding the GPU instead "
                   "of refusing (long: run it in the background)")
    s.set_defaults(f=cmd_video)
    s = sub.add_parser("services", help="the online media services of services.json: each one's key (set "
                       "or not), its models by kind and the list's age; their models are engines of wb "
                       "image|audio|video, <service>/<model>")
    ss = s.add_subparsers(dest="services_cmd")
    x = ss.add_parser("refresh", help="run the services' models commands now (a list refreshes by itself "
                      "after a day)")
    x.add_argument("name", nargs="?", help="only this service")
    s.set_defaults(f=cmd_services)
    s = sub.add_parser("answer", help="answer the agent's ask_reviewer question")
    s.add_argument("name"); s.add_argument("--id")
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--text"); g.add_argument("--file")
    s.set_defaults(f=cmd_answer)
    s = sub.add_parser("wait", help="block until a task needs its driver; prints its report")
    s.add_argument("name", nargs="?"); s.add_argument("--timeout", type=int, default=0)
    s.add_argument("--repo", metavar="DIR", help="unnamed: only the tasks of a session started in DIR")
    s.add_argument("--session", action="append", metavar="ID",
                   help="unnamed: " + SESSION_HELP)
    s.add_argument("--all-sessions", action="store_true", help=ALL_SESSIONS)
    s.add_argument("--backlog", metavar="NAME", help="unnamed: only that batch's tasks (a scheduled "
                   "run's), whichever session started them")
    s.set_defaults(f=cmd_wait)
    s = sub.add_parser("watch", help="follow a task live: the conversation between its driver and "
                       "the agent, every tool call and test")
    s.add_argument("name", nargs="?", help="default: the most recently active task")
    s.add_argument("-v", "--verbose", action="store_true",
                   help="everything in full: reasoning, outputs, the protocol")
    s.add_argument("--once", action="store_true", help="print what happened so far and exit")
    s.add_argument("--no-color", action="store_true")
    s.add_argument("--json", action="store_true", help=argparse.SUPPRESS)  # the mod's pane
    s.add_argument("--last", type=int, default=0, help=argparse.SUPPRESS)  # with --json: the newest N lines
    s.add_argument("--export", action="store_true", help=argparse.SUPPRESS)  # the OpenCode plugin's child sessions
    s.set_defaults(f=cmd_watch)

    s = sub.add_parser("status", help="open tasks at a glance")
    s.add_argument("name", nargs="?"); s.add_argument("--all", action="store_true")
    s.add_argument("--repo", metavar="DIR", help="only the tasks of a session started in DIR")
    s.add_argument("--session", action="append", metavar="ID",
                   help=SESSION_HELP + "; the hosts pass theirs")
    s.add_argument("--all-sessions", action="store_true", help=ALL_SESSIONS)
    s.set_defaults(f=cmd_status)
    s = sub.add_parser("log", help="the agent's events")
    s.add_argument("name"); s.add_argument("-n", type=int, default=0)
    s.add_argument("-f", "--follow", action="store_true")
    s.add_argument("-v", "--verbose", action="store_true")
    s.set_defaults(f=cmd_log)
    s = sub.add_parser("logs", help="the operator's log, written by every wb process (the web app's Console shows "
                       "it): its last lines, or follow it; level: say the log level, or set it for every process "
                       "(normal: everything that should be logged; verbose: everything that can be)")
    s.add_argument("what", nargs="?", choices=["level"], help="level: the log level")
    s.add_argument("value", nargs="?", choices=console.LEVELS, help="level: normal or verbose, to set it")
    s.add_argument("-n", type=int, metavar="N", help=f"the last N lines (default {LOGS_N})")
    s.add_argument("-f", "--follow", action="store_true", help="then each new line as it is written")
    s.set_defaults(f=cmd_logs)
    s = sub.add_parser("report", help="a round's compact report")
    s.add_argument("name"); s.add_argument("--round", type=int)
    s.set_defaults(f=cmd_report)
    s = sub.add_parser("diff", help="the agent's changes against the task's base")
    s.add_argument("name"); s.add_argument("--stat", action="store_true")
    s.add_argument("--all", action="store_true", help="every step, not just the current one")
    s.add_argument("paths", nargs="*")
    s.set_defaults(f=cmd_diff)
    s = sub.add_parser("allow", help="let a task's agent run a command outside the everyday list "
                       "(a shell pattern, e.g. \"curl *\"); answers its request")
    s.add_argument("name"); s.add_argument("pattern", nargs="*")
    s.add_argument("--path", action="append", metavar="DIR",
                   help="let it read and write this directory outside its lane (repeatable)")
    s.add_argument("--port", action="append", metavar="N", type=tcp_port,
                   help="let it connect to this TCP port, which the lane refuses (repeatable)")
    s.add_argument("--always", action="store_true", help="for every task from now on (commands.json)")
    s.add_argument("--text", help="a word for the agent with it")
    s.set_defaults(f=cmd_allow)
    s = sub.add_parser("hide", help="the places every agent's lane hides beyond the credentials "
                       "it knows by name (commands.json \"hidden\"): list them, add one, or "
                       "--remove one")
    s.add_argument("path", nargs="?", help="a file or directory no agent then reads or writes "
                   "(a personal settings file, a mail store, a private directory)")
    s.add_argument("--remove", metavar="PATH", help="take one off the list: the user's own, in "
                   "their terminal")
    s.set_defaults(f=cmd_hide)
    s = sub.add_parser("profiles", help="the sandbox profiles (a sandboxed agent with exactly one MCP "
                       "server: mail, browse), each a file in ~/.config/workbench/profiles/: a line per "
                       "profile, `mail: ok` or `mail: cannot run: <what is missing> (<the fix>)`, then its "
                       "description; exit 0 when every one can run, 1 otherwise")
    s.add_argument("--json", action="store_true", help="[{profile, ok, why, code, description, server, socket, "
                   "model, private, role, cards}]: the first five are what the web app's API lists as `profiles`; the rest, "
                   "what a file wb can follow says and the door cards that name it")
    ss = s.add_subparsers(dest="profiles_cmd")
    x = ss.add_parser("add", help="write one profile's file. The user's to decide: refused in an agent's "
                      "shell, a headless conversation and a scheduled run; a driver runs it on the user's "
                      "word, after showing them the file it will write (the one line it prints says what "
                      "was written)")
    x.add_argument("name", metavar="profile", help="the profile's name, which is its file's and "
                   "emacs-os-mcp's launcher's: 1 to 32 of A-Z a-z 0-9 _ . -, not starting with . or -")
    x.add_argument("--server", required=True, metavar="NAME", help="its one MCP server's name (letters, "
                   "digits, hyphens): the agent's tools are <NAME>_*")
    x.add_argument("--model", required=True, choices=["local", "any"], help="local: only a model server on "
                   "this machine (what the agent reads never leaves it); any: the role's model as it is set")
    x.add_argument("--private", action="store_true", help="it holds your data on --model any too (mail on "
                   "an API model): its answer to the orchestrator closed and its network closed, the keyhole "
                   "its one way out; a local profile always is")
    x.add_argument("--role", metavar="ROLE", help="the role whose model it runs on (default: significant)")
    x.add_argument("--socket", metavar="PATH", help="the server's unix socket (default: emacs-os-mcp's, "
                   "$XDG_RUNTIME_DIR/emacs-os-mcp-profiles/<profile>/s/mcp.sock, up when its launcher's "
                   "descriptor says so and it answers a ping; a profile for any other server names its "
                   "socket, in a directory of its own outside that one, and is up when it answers a ping)")
    x.add_argument("--description", metavar="SENTENCE", help="one plain sentence shown where the user "
                   "picks a profile (mail and browse have emacs-os-mcp's own by default)")
    x.add_argument("--force", action="store_true", help="replace the profile's file when it has one, "
                   "which also confirms it again")
    x = ss.add_parser("remove", help="delete one profile's file (and its confirmed record), nothing else. The "
                      "user's to decide, refused as add is, and for a token that speaks for the user")
    x.add_argument("name", metavar="profile", help="the profile's name")
    s.set_defaults(f=cmd_profiles)
    s = sub.add_parser("sandbox-run", help="run a program that calls Workbench (a bot, a script, another "
                       "agent) in an empty lane: it reads the system and its own files, writes only an empty "
                       "home of its own (and --dir), and connects only to the web app's port, given "
                       "WORKBENCH_URL and, with --token, WORKBENCH_TOKEN; its exit status is the program's")
    s.add_argument("--token", metavar="NAME", help="give it this token of wb server token's (an agent's or "
                   "a delegate's), read from ~/.workbench-tokens/NAME and checked against the one Workbench keeps")
    s.add_argument("--token-file", metavar="FILE", help="read --token's secret from this file instead")
    s.add_argument("--dir", metavar="DIR", help="one directory it may read and write, its working directory "
                   "(default: its own empty home)")
    s.add_argument("--read", action="append", default=[], metavar="PATH", help="a file or directory it may "
                   "read too, such as its interpreter's library (repeatable)")
    s.add_argument("argv", nargs=argparse.REMAINDER, metavar="-- PROGRAM [ARGS...]",
                   help="the program and its arguments, after --")
    s.set_defaults(f=cmd_sandbox_run)
    s = sub.add_parser("steer", help="a note to a running agent: at the end of its current run, "
                       "or --now to interrupt it")
    s.add_argument("name")
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--text"); g.add_argument("--message", help="a file")
    s.add_argument("--now", action="store_true",
                   help="interrupt the agent mid-step; the note goes first, marked high priority")
    s.add_argument("--step", action="store_true", help="a smaller step: the agent does only this, "
                   "then stops and reports")
    s.set_defaults(f=cmd_steer)
    s = sub.add_parser("progress", help="the user's opt-in to progress checks: a task past its "
                       "typical length of active work gets a check and a recommendation")
    s.add_argument("state", nargs="?", choices=["on", "off"])
    s.add_argument("--after", type=float, metavar="MIN", help="check after this many minutes of "
                   "active work (default: the task's typical length on its model); kept until "
                   "given again, 0 clears it")
    s.set_defaults(f=cmd_progress)
    s = sub.add_parser("decide", help="the optional decision model (off by default): ranks options, such as "
                       "image takes and flow findings, before the driver looks")
    s.add_argument("what", nargs="?", help="off, record or suggest (the mode); via WHERE; hosted on|off; ask; nothing: status")
    s.add_argument("value", nargs="?", help="hosted's on or off; via's gpu, jev, tureen or url")
    s.add_argument("--url", help="the endpoint (a server root gets /v1/systemone)")
    s.add_argument("--command", help='or a command that speaks it, e.g. "tureen decide" (its flags and --json; '
                   "counts as this machine)")
    s.add_argument("--model", help="the decision model's name on that server")
    s.add_argument("--images", choices=decide.IMAGE_FORMS, help="how images ride along: ollama (images), "
                   "media (OneJev's qev serve), assets (TypeSafe)")
    s.add_argument("--provider", help="with a mode: the OpenCode provider id whose stored key goes to a hosted "
                   "url (the user's)")
    s.add_argument("--state", help="ask: the state, TEXT or @FILE")
    s.add_argument("--question", help="ask: the questions, JSON")
    s.add_argument("--image", action="append", help="ask: an image for the state (repeatable)")
    s.set_defaults(f=cmd_decide)
    s = sub.add_parser("note", help="the driver's captain's-log line in the task's transcript")
    s.add_argument("name"); s.add_argument("--text", required=True); s.set_defaults(f=cmd_note)
    s = sub.add_parser("verify", help="run a regression test on the base and on the candidate, "
                       "each in a scratch checkout under the task's lane: does it show the bug?")
    s.add_argument("name")
    s.add_argument("--test", metavar="CMD", help="the regression test's command (default: the "
                   "task's --test)")
    s.add_argument("--files", nargs="+", metavar="PATH", help="the test's files, copied from the "
                   "candidate onto the base (default: the changed files that look like tests)")
    s.add_argument("--expect", metavar="TEXT", help="the failure the base must print to be "
                   "proven (an assertion's message); without it, any assertion line")
    s.add_argument("--timeout", type=int, default=verify.LIMIT, help="seconds for each run (300)")
    s.add_argument("--setup", action="store_true", help="run the task's setup in each scratch "
                   "checkout (default: copy what it made in the task's worktree)")
    s.set_defaults(f=cmd_verify)
    s = sub.add_parser("shot", help="capture the same interaction on the base and the candidate "
                       "(the project's own capture command), for a visual task's review")
    s.add_argument("name")
    s.add_argument("--capture", metavar="CMD", required=True, help="writes a PNG to $WB_SHOT_OUT, "
                   "at the size in $WB_SHOT_VIEWPORT")
    s.add_argument("--viewport", default="1280x800", help="WIDTHxHEIGHT (1280x800)")
    s.add_argument("--files", nargs="+", metavar="PATH", help="the candidate's files the capture "
                   "needs on the base too (a new fixture or script)")
    s.add_argument("--timeout", type=int, default=verify.LIMIT, help="seconds for each capture (300)")
    s.add_argument("--setup", action="store_true", help="run the task's setup in each scratch "
                   "checkout (default: copy what it made in the task's worktree)")
    s.add_argument("--chat", action="store_true", help="post the pair to the web chat, where a "
                   "reply is tied to this task and step")
    s.set_defaults(f=cmd_shot)
    s = sub.add_parser("takeover", help="stop the agent and finish the task by hand")
    s.add_argument("name", nargs="?")
    s.add_argument("--all", action="store_true", help="every open delegated task")
    s.add_argument("--repo", metavar="DIR", help="with --all: only those of a session started in DIR")
    s.add_argument("--session", action="append", metavar="ID",
                   help="with --all: " + SESSION_HELP)
    s.add_argument("--all-sessions", action="store_true", help=ALL_SESSIONS)
    s.add_argument("--user", action="store_true", help="the user's own command asked for it (the "
                   "mod's hand-back): past the Orchestrator coding choice")
    s.set_defaults(f=cmd_takeover)
    s = sub.add_parser("splash", help="the pane's opening animation on a session's first "
                       "/workbench: show it, or turn it on (the default) or off")
    s.add_argument("state", nargs="?", choices=["on", "off"])
    s.set_defaults(f=cmd_splash)
    s = sub.add_parser("coding", help="when the driver may write code for a delegated task: show, "
                       "set (only, ask, decide), or allow one task's edit on the user's yes")
    s.add_argument("what", nargs="?", choices=[*CODING, "allow", "used"])
    s.add_argument("task", nargs="?", help="allow, used: the task")
    s.add_argument("--edit", help="allow: the exact edit the user agreed to")
    s.add_argument("--said", help="allow: the user's words")
    s.add_argument("--when", help="allow: a one-task exception granted ahead, for when this holds "
                   "(e.g. the next try still gets the units wrong)")
    s.add_argument("--did", help="used: what the driver changed under the allowance")
    s.set_defaults(f=cmd_coding)
    for word in ("deepmode", "workflows"):  # workflows: the name before #1278
        s = sub.add_parser(word, help="Dynamic workflows (deepmode): whether substantive requests run as "
                           "deep workflows (wb run): show, or set on or off (the default)"
                           if word == "deepmode" else "the same as wb deepmode")
        s.add_argument("state", nargs="?", choices=["on", "off", "side"],
                       help="on or off; side: which side deep workflows' items run on (#1627)")
        s.add_argument("side", nargs="?", choices=list(routes.RUN_SIDES),
                       help="side: roles (each role's own, the default), gpu (never a paid model) or api")
        s.add_argument("--rule", action="store_true", help="the rule a host adds when the user types deepcode")
        s.add_argument("--moved", action="store_true", help="once, for a host: the line saying a 2.1 Dynamic "
                       "workflows on starts 2.2 with deepmode off (#1507); nothing otherwise")
        s.set_defaults(f=cmd_workflows)
    s = sub.add_parser("run", help="deep workflows (#1278): a flow's items as tasks on the user's agents, "
                       "driven in the background; the orchestrator is woken at checkpoints and the end")
    rs = s.add_subparsers(dest="run_cmd", required=True)
    x = rs.add_parser("start", help="start a run of a flow (once: its notices wake the orchestrator)")
    x.add_argument("name", help="the run's name: lowercase, digits, hyphens, at most 24")
    x.add_argument("--flow", help="a flow's name (wb run flows)")
    x.add_argument("--plan", metavar="FILE", help="a flow file the driver wrote or read")
    x.add_argument("--param", action="append", metavar="K=V", help="a flow param (repeatable)")
    x.add_argument("--args", metavar="TEXT", help="a flow's slash command's line as typed: its one "
                   "param whole, else k=v words")
    x.add_argument("--dry-run", action="store_true", help="check it and say what it would run, its "
                   "first specs and estimate: nothing written or started")
    x.add_argument("--repo", metavar="DIR", help="default: the current directory")
    x.add_argument("--base", metavar="REF", help="the commit every item starts from (default HEAD)")
    x.add_argument("--budget-usd", type=float, metavar="USD", help="the run's dollars (default: the "
                   "flow's, else what today's cap leaves)")
    x.add_argument("--budget-min", type=float, metavar="MIN", help="the run's GPU minutes")
    x.add_argument("--overnight", action="store_true", help="go on past the day cap's midnight (needs --budget-usd)")
    x.add_argument("--context", help="text every item's {context} carries (4 KB)")
    x.add_argument("--context-file", metavar="FILE", help="the same, from a file")
    x.add_argument("--trial", action="store_true", help="its items are trials: kept from the learners")
    x.add_argument("--no-claude-md", action="store_true", help="for a repo without a committed CLAUDE.md")
    x.add_argument("--unattended", choices=["refuse", "fail"], help="what an ask nobody answers on the web app "
                   "does in the conversation that started it (default: the flow's, else refuse; a repo's flow "
                   "only tightens it)")
    x = rs.add_parser("status", help="each open run, or one: its phase, stages and spend")
    x.add_argument("name", nargs="?"); x.add_argument("--all", action="store_true", help="closed runs too")
    x.add_argument("--json", action="store_true")
    x.add_argument("--repo", metavar="DIR", help=argparse.SUPPRESS)
    x.add_argument("--session", action="append", metavar="ID", help=argparse.SUPPRESS)
    x.add_argument("--all-sessions", action="store_true", help=ALL_SESSIONS)
    x = rs.add_parser("report", help="what a run's items returned: every item accounted for")
    x.add_argument("name"); x.add_argument("--stage", help="one stage's results (a checkpoint's merge)")
    x.add_argument("--json", action="store_true")
    x = rs.add_parser("stop", help="stop a run and its running items; done work is kept")
    x.add_argument("name")
    x = rs.add_parser("resume", help="go on with a stopped, paused or checkpointed run")
    x.add_argument("name")
    x = rs.add_parser("amend", help="change a run's budget or skip a stage")
    x.add_argument("name")
    x.add_argument("--budget-usd", type=float, metavar="USD")
    x.add_argument("--budget-min", type=float, metavar="MIN")
    x.add_argument("--overnight", action=argparse.BooleanOptionalAction, default=None)
    x.add_argument("--skip", action="append", metavar="STAGE", help="a stage not to run (repeatable)")
    x = rs.add_parser("feed", help="a claude checkpoint's merge: the list its next stage takes")
    x.add_argument("name"); x.add_argument("stage")
    x.add_argument("--file", required=True, metavar="FILE", help="a JSON list (- for stdin)")
    x = rs.add_parser("close", help="close a run once each code item is accepted or discarded")
    x.add_argument("name")
    x = rs.add_parser("flows", help="the flows a run can take: yours, the shipped ones, a repo's")
    x.add_argument("--repo", metavar="DIR")
    x.add_argument("--json", action="store_true", help="each with its params and /command (the hosts' read)")
    s.set_defaults(f=cmd_run)
    s = sub.add_parser("flow", help="deep workflows' flows (#1278): import a slash command's file as one; "
                       "copy a shipped one to customize, or reset yours")
    fs = s.add_subparsers(dest="flow_cmd", required=True)
    for verb, what in (("copy", "a shipped flow to $WB_FLOWS as yours, to edit (its `from` records the shipped one)"),
                       ("diff", "what yours changed from the shipped flow (#1463 P6)"),
                       ("reset", "use the shipped flow again: yours moved aside to <file>.bak")):
        x = fs.add_parser(verb, help=what)
        x.add_argument("name")
        if verb == "copy":
            x.add_argument("--force", action="store_true", help="replace a copy of yours already there")
        x.set_defaults(f=runs.cmd_flow_copy)
    x = fs.add_parser("import", help="a command's Markdown (its prompt, $ARGUMENTS as each item) as a flow "
                      "of yours: one task per item of --param items; or a bundle (wb flow export), scanned "
                      "for the driver to read, then --install")
    x.add_argument("file", help="the command's .md (Claude Code's .claude/commands/, OpenCode's command/), "
                   "or a bundle's directory, git URL or owner/repo")
    x.add_argument("--install", action="store_true", help="a bundle's directory, read: its flows, cards and schemas "
                   "into yours (its skills each through wb skill import)")
    x.add_argument("--name", help="the flow's name (default: the file's)")
    x.add_argument("--card", help="a role card for its stage (default: a code task)")
    x.add_argument("--out", metavar="FILE", help="where to write it (default: $WB_FLOWS/<name>.json)")
    x.add_argument("--force", action="store_true", help="replace a flow file already there")
    x.set_defaults(f=runs.cmd_flow_import)
    x = fs.add_parser("export", help="a flow as a bundle to share: the flow, your cards and schemas it names, "
                      "and the library skills those cards name (#1463 P7)")
    x.add_argument("name")
    x.add_argument("--to", metavar="DIR", help="a new directory (default: ./<name>)")
    x.set_defaults(f=runs.cmd_flow_export)
    s = sub.add_parser("card", help="role cards (#1278): list them, copy a shipped one to customize, or "
                       "reset yours; --schema for the schemas")
    cs = s.add_subparsers(dest="card_cmd", required=True)
    for verb, what in (("list", "every card: yours, shipped, and yours that shadow a shipped one"),
                       ("check", "load a card as wb start would (its keys, its schema; a door card's profile "
                                 "and its no-free-text rule) and say whether it can be used"),
                       ("copy", "a shipped card to $WB_ROLES as yours, to edit (its `from` records the shipped one)"),
                       ("diff", "what yours changed from the shipped card (#1463 P6)"),
                       ("reset", "use the shipped card again: yours moved aside to <file>.bak")):
        x = cs.add_parser(verb, help=what)
        if verb != "list":
            x.add_argument("name")
        if verb == "copy":
            x.add_argument("--force", action="store_true", help="replace a copy of yours already there")
        x.add_argument("--schema", action="store_true", help="a schema (agent/schemas, $WB_ROLES/schemas)")
    s.set_defaults(f=cards.cmd_card)
    s = sub.add_parser("route", help="the roles: which model each kind of work goes to (show, or "
                       "change one on the user's yes)")
    s.add_argument("what", nargs="?", metavar="role|all|cap|busy|driver|add|remove|seen|learn|undo",
                   help="significant, trivial, writing, a deep workflow's (find, verify, judge, fix, review, "
                   "build, choose, critic: #1652) or a role of the user's own; all (the Agents switch); "
                   "cap (the day cap); busy (when the GPU is busy); driver (the OpenCode path's standing "
                   "driver, #1316); add <name> or remove <name>: a role of the user's own (#1625); seen "
                   "<kind>: a job no role fitted, tallied (a role proposed at the third in a week); learn: "
                   "each role's model from its own record; undo <role>: a learned change reverted (#1733)")
    s.add_argument("target", nargs="?", metavar="gpu|api|both|solo|wait|fallback|own|follow|<provider/model>|<usd>",
                   help="a role: gpu or api flips its selector, an API model's exact id sets it and goes to "
                   "API, own|follow (a deep workflow's role: a model of its own, or the role it follows, #1652), "
                   "fallback <provider/model>|gpu|none sets where its tasks go when its API model's "
                   "provider is down or out of credit (#1196); all: gpu, api or both (each role as set), or solo "
                   "(Orchestrator only: subagents paused an hour; solo:<N>m, solo:<N>h, solo:hold until turned "
                   "back; gpu, api or both ends it); cap: "
                   "the day cap in dollars; busy: wait (the default) or api (a role with an API model starts "
                   "on it while the GPU is busy); driver: an OpenCode model id (#variant allowed) the "
                   "plugin's /workbench switches its session to, or session (no pin, the default)")
    s.add_argument("more", nargs="*", metavar="<role> <choice>",
                   help="more roles in the same change, one dialog (#1024): wb route trivial <id> "
                   "significant <id> --day-usd 5")
    s.add_argument("--gpu", metavar="ID|auto", help="the role's GPU model (a fragment will do), or auto: "
                   "the router picks (the default)")
    s.add_argument("--api", metavar="ID", help="the role's API model, its exact OpenCode id; the "
                   "selector stays as it is")
    s.add_argument("--thinking", choices=routes.THINKING, help="the role's thinking (off by default)")
    s.add_argument("--thinking-review", choices=routes.THINKING, help="on: with the role's thinking off, "
                   "an API task reviews its own change in one more round before review, that round alone "
                   "thinking (off by default, #1059)")
    s.add_argument("--busy", dest="role_busy", choices=routes.BUSY, help="a role: api starts it on its API model "
                   "while the GPU is busy (Settings' Runs on: Both), wait queues it; unset, wb route busy decides")
    s.add_argument("--order", metavar="NAME[,NAME]", help="an OpenRouter role's backends, which every "
                   "request goes to alone (the model's Providers tab on openrouter.ai): the user's choice")
    s.add_argument("--label", metavar="TEXT", help="add: the role's name as Settings shows it")
    s.add_argument("--like", choices=routes.ROLES, help="add: taken this release only, then gone (#1652): writing "
                   "gives the role the writing handbook and protocol; trivial and significant change nothing")
    s.add_argument("--used-for", "--about", dest="about", metavar="TEXT", help="add (required) or a role: what "
                   "the role is for, which the orchestrator agent picks it by (#1652)")
    s.add_argument("--skills", metavar="auto|mine|NAME[,NAME]", help="a role's Skills: auto (the orchestrator "
                   "hands library skills per task), mine (only the role's own list), or the list itself (#1652)")
    s.add_argument("--skill-from", metavar="PATH", help="a role: add this SKILL.md (or a directory holding one) "
                   "to the skill library and to the role's own list, Skills mine (#1652)")
    s.add_argument("--generator", metavar="image:ENGINE|audio:ENGINE|video:ENGINE|none", help="a role: its model "
                   "is an engine of images.json, audio.json or videos.json, called by wb image|audio|video --role "
                   "(none: its chat model again, #1652)")
    s.add_argument("--day-usd", type=float, metavar="N", help="the day cap in dollars ($"
                   f"{routes.DAY_USD_SUGGEST:g} when the first role goes to API, unless set)")
    s.add_argument("--learned", metavar="EVIDENCE", help="the orchestrator's own change, on this evidence "
                   "(#1733): a role added or a role's model, never one the user set, the cap, the busy GPU, "
                   "Agents, a fallback or thinking; said with its undo (wb route undo <role>)")
    s.add_argument("--said", metavar="WORDS", help="the user's words this change is made on (#1733): written "
                   "as their line in How you work's Roles section, which nothing learned reverses")
    s.add_argument("--what", dest="what_line", metavar="TEXT", help="seen: the job, in one line")
    s.add_argument("--makes", choices=roster.MAKES, help="seen: the job makes images, audio or video "
                   "(a role proposed for it runs an engine)")
    s.add_argument("--json", action="store_true", help="show: the roles as JSON, each API model's "
                   "status; --dry-run: the change, whether it needs the dialog, and its approval")
    s.add_argument("--dry-run", action="store_true", help="print the change line and write nothing "
                   "(the mod's dialog reads it)")
    s.add_argument("--start", nargs=argparse.REMAINDER, metavar="ARGS",
                   help="with --dry-run: the dialog line for wb start ARGS on an API --model (the mod's)")
    s.set_defaults(f=cmd_route)
    s = sub.add_parser("driver", help="the driver, the model with the final say: which one an "
                       "OpenCode session runs on, its pin and notes (beat: the OpenCode plugin's heartbeat)")
    s.add_argument("action", nargs="?", choices=["beat"], help="beat: write the OpenCode plugin's "
                   "heartbeat, its JSON on stdin (the plugin's server part, every 30 s)")
    s.add_argument("--session", metavar="ID", help="this OpenCode session's driver (default: the "
                   "caller's, OPENCODE_SESSION_ID; none: every session that drove lately)")
    s.add_argument("--once", action="store_true", help="only the notes not said before, then "
                   "recorded as said (the plugin's /workbench)")
    s.add_argument("--model", metavar="REF", help="the model a conversation runs on from its next "
                   "turn (its own, or --thread's; \"\" clears it); with --session, the session's TUI "
                   "selection over its beat's (the plugin's RPC)")
    s.add_argument("--effort", metavar="LEVEL", help="the effort a conversation runs on from its next turn "
                   "(Claude Code: low, medium, high, xhigh or max; OpenCode: the model's variants; \"\" clears it)")
    s.add_argument("--thread", metavar="T", help="the conversation to set (default: the caller's own); "
                   "alone, show its model, effort and choices")
    s.add_argument("--json", action="store_true", help="as JSON (the plugin's RPC)")
    s.set_defaults(f=cmd_driver)
    s = sub.add_parser("experiment", help="the experiments (changes measured before they are "
                       "supported): list them, or turn one on or off for the tasks started from now")
    s.add_argument("name", nargs="?")
    # no choices: an old level of probe's is accepted (cmd_experiment) but never shown
    s.add_argument("state", nargs="?", metavar="on|off",
                   help="on or off; probe's on means large files only (wb experiment says what it does)")
    s.set_defaults(f=cmd_experiment)
    s = sub.add_parser("settings", help="the web app's Settings: list every row and its choices, or "
                       "`set` one when the user asks, or as you learn them (SKILL.md)")
    s.add_argument("--json", action="store_true", help="the rows as JSON (the web app's)")
    s.set_defaults(f=cmd_settings, action=None, dry_run=False)
    sp = s.add_subparsers(dest="action", metavar="set|offers|help")
    x = sp.add_parser("offers", help="the web app's changes due a word to the driver: a turn "
                      "offering help for each with help, a note for the rest (the OpenCode plugin's)")
    x.add_argument("--if-due", action="store_true", help="record them as said, so none is said twice "
                   "(settings-offered.json)")
    x.add_argument("--json", action="store_true", help='{"offers": [...], "notes": [...]}')
    x = sp.add_parser("help", help="the note a setting needs its driver's help with now (probe on "
                      "but not set up), or nothing (the mod's check of an old offer)")
    x.add_argument("key", metavar="KEY", help="a row's key, as wb settings lists it")
    x.add_argument("--json", action="store_true", help='{"key": KEY, "help": the note or null}')
    x = sp.add_parser("set", help="change one row: on the user's ask, or as you learn them (SKILL.md)")
    x.add_argument("key", metavar="KEY", help="a row's key, as wb settings lists it")
    x.add_argument("value", metavar="VALUE", help="one of its choices; a number or off for a number "
                   "row; any exact API model id where the row says so")
    x.add_argument("--dry-run", action="store_true", help="the change as JSON, whether it needs the "
                   "mod's dialog, and its approval; nothing written (the mod's dialog reads it)")
    x.add_argument("--json", action="store_true", help="with --dry-run: JSON (it always is)")
    x.add_argument("--said", metavar="WORDS", help="the user's words, passed to the row's wb route as its "
                   "--said: busy and undo-<role> need them from a model's call (#1733), a role's rows take them")
    s = sub.add_parser("stop",help="stop a running task (wb resume or wb feedback continues it)")
    s.add_argument("name", nargs="?")
    s.add_argument("--all", action="store_true", help="every running agent")
    s.add_argument("--repo", metavar="DIR", help="with --all: only those of a session started in DIR")
    s.add_argument("--session", action="append", metavar="ID",
                   help="with --all: " + SESSION_HELP)
    s.add_argument("--all-sessions", action="store_true", help=ALL_SESSIONS)
    s.add_argument("--park-waiting", action="store_true", help="with --all: also park the tasks "
                   "waiting on review (review, stuck, failed) as they stand (/workbench-quit)")
    s.set_defaults(f=cmd_stop)
    s = sub.add_parser("resume", help="continue a stopped task in a fresh session (not a review round)")
    s.add_argument("name", nargs="?")
    s.add_argument("more", nargs="*", metavar="name", help="more tasks, resumed in the order they "
                   "were started (a restart's or a signal's batch)")
    s.add_argument("--all", action="store_true", help="every task a restart, a kill or a signal "
                   "interrupted, in the order they were started")
    s.add_argument("--repo", metavar="DIR", help="with --all: only those of a session started in DIR")
    s.add_argument("--session", action="append", metavar="ID",
                   help="with --all: " + SESSION_HELP)
    s.add_argument("--all-sessions", action="store_true", help=ALL_SESSIONS)
    s.add_argument("--backlog", metavar="NAME", help="with --all: only that backlog's")
    s.set_defaults(f=cmd_resume)
    s = sub.add_parser("accept", help="commit the work on its branch and close the task (a report "
                       "task: keep its result, no commit)")
    s.add_argument("name"); s.add_argument("--message", "-m", help="the commit's subject (none for a report task)")
    s.add_argument("--merge", action="store_true"); s.add_argument("--force", action="store_true")
    s.add_argument("--merge-as", choices=context.MERGE_AS, help="how --merge lands (implies "
                   "it): a merge commit (the default, or commands.json repos' merge), fast-forward "
                   "only, or one squashed commit, for a repo kept to linear history")
    s.add_argument("--include", action="store_true", help="commit it even with more than "
                   f"{gitops.NEW_FILES_MAX} new files or a large new binary (build output?), and the files "
                   "the agent wrote that git ignores")
    s.add_argument("--no-sign", action="store_true",
                   help="commit it unsigned, whatever commit.gpgsign says (a key that needs unlocking)")
    s.add_argument("--take-claude-md", action="store_true",
                   help="put the agent's proposed CLAUDE.md/AGENTS.md (<name>.proposed) over the "
                   "file before committing; without it they are dropped")
    s.add_argument("--spec-gap", action="append", metavar="WHAT",
                   help="a round this task took was the spec's fault: what it missed (repeatable)")
    s.add_argument("--pick", metavar="FILE", help="a generator role's task (#1652): the candidate to keep "
                   "(its name, or its path in the task's candidates)")
    s.add_argument("--as", dest="pick_as", metavar="PATH", help="with --pick: where it goes in the repo "
                   "(relative to its root; default assets/<file>)")
    s.set_defaults(f=cmd_accept)
    s = sub.add_parser("discard", help="drop the work and close the task")
    s.add_argument("name"); s.add_argument("--reason")
    s.add_argument("--spec-gap", action="append", metavar="WHAT",
                   help="the spec's part in it: what it missed (repeatable)")
    s.add_argument("--keep-branch", action="store_true")
    s.add_argument("--drop-steps", action="store_true",
                   help="delete the branch even when it holds steps wb next committed")
    s.set_defaults(f=cmd_discard)
    s = sub.add_parser("relocate", help="where a task's repo is now: moved, renamed, or the "
                                        "checkout it started from removed")
    s.add_argument("name"); s.add_argument("--repo", required=True)
    s.set_defaults(f=cmd_relocate)
    s = sub.add_parser("models", help="the local models, and which the router picks per task size")
    s.add_argument("--set-default", action="store_true",
                   help="make the router's pick for significant tasks OpenCode's default model "
                   "(a GPU model: never an API one)")
    s.add_argument("--json", action="store_true", help="the pane's lists, asking no server: the GPU "
                   "models (window, sizes, cards), the API models wb can run, optimize's state")
    s.add_argument("--api", metavar="TEXT", help="list the API model ids in OpenCode's catalog that "
                   f"contain TEXT (at most {API_LIST_MAX}), with window and price; lists only")
    s.set_defaults(f=cmd_models)
    s = sub.add_parser("model", help="add a model to OpenCode (--pull downloads it), retire one, "
                                     "limit the task sizes it is routed, carry a renamed one's record, "
                                     "or set an API model's prices to yours")
    s.add_argument("action", choices=["add", "retire", "sizes", "rename", "price"])
    s.add_argument("id", help="provider/model (rename: the id it had before)")
    s.add_argument("sizes", nargs="*", help="sizes: the only task sizes it gets (none: all); "
                   "rename: the id it has now")
    s.add_argument("--pull", action="store_true", help="add: download it into Ollama first")
    s.add_argument("--url", help="add: the baseURL of the OpenAI-compatible server it runs on "
                   "(e.g. http://127.0.0.1:8080/v1), when OpenCode has no provider for it yet")
    s.add_argument("--start", metavar="CMD", help="add: the shell command that starts its server "
                   "(models.json start), for a server that runs one model at a time")
    s.add_argument("--stop", metavar="CMD", help="add: the shell command that stops it (models.json stop)")
    s.add_argument("--label", help="add: the name OpenCode shows")
    s.add_argument("--context", type=int, help="add: context tokens (default: what Ollama serves "
                   "it, else what the provider's other models use; another server needs it)")
    s.add_argument("--thinking", action="store_true", help="add: an Ollama model that thinks keeps "
                   "thinking on (default: a new entry's is off, options.reasoningEffort \"none\")")
    s.add_argument("--delete", action="store_true", help="retire: also delete its weights")
    s.add_argument("--input", dest="price_in", type=float, metavar="X", help="price: an API model's "
                   "input price, dollars per 1M tokens, as your provider bills it (models.json cost)")
    s.add_argument("--output", dest="price_out", type=float, metavar="Y", help="price: its output price")
    s.add_argument("--cache-read", type=float, metavar="Z", help="price: its cache-read price")
    s.add_argument("--cache-write", type=float, metavar="W", help="price: its cache-write price")
    s.add_argument("--clear", action="store_true", help="price: back to the catalog's (estimates)")
    s.set_defaults(f=cmd_model)
    s = sub.add_parser("scout", help="the weekly model check: hardware, installed models, results")
    s.add_argument("--done", action="store_true", help="record that the check was done")
    s.add_argument("--notes", help="with --done: what was recommended or changed")
    s.add_argument("--due", action="store_true", help="exit 0 if a check is due, else 1")
    s.add_argument("--if-due", action="store_true",
                   help="offer the check when it is due and wasn't offered since: print the offer "
                   "and record it (scout.json offered_at), else `not due`, exit 1 (the OpenCode "
                   "plugin's idle check)")
    s.add_argument("--watch", metavar="TEXT", help="add what would reopen a decision (a model "
                                                   "set aside, and what it needs to return)")
    s.add_argument("--unwatch", type=int, metavar="N", help="drop watch-list item N, once settled")
    s.set_defaults(f=cmd_scout)
    s = sub.add_parser("events", help="print a line whenever workbench's state changes (the mod's ears)")
    s.set_defaults(f=cmd_events)
    s = sub.add_parser("adopt", help="the mod's: make a task whose Claude Code process is gone "
                       "this session's")
    s.add_argument("name")
    s.add_argument("--session", action="append", metavar="ID",
                   help="this process's session ids, the current one first (required under "
                   "Claude Code; from an OpenCode driver, default $OPENCODE_SESSION_ID)")
    s.add_argument("--pid", type=int, help="the claiming Claude Code process (default: "
                   "$CLAUDE_PID, else wb's parent)")
    s.set_defaults(f=cmd_adopt)
    s = sub.add_parser("ack", help="the hosts': take a task's notice before waking the driver "
                       "(exit 3 when taken already)")
    s.add_argument("name"); s.add_argument("ts", type=float)
    s.add_argument("--run", action="store_true", help="name is a run: take its notice (#1278)")
    s.add_argument("--if", dest="if_ts", type=float, metavar="TS",
                   help="move the mark back to ts, only while it is still TS (a dropped wake's rollback)")
    s.set_defaults(f=cmd_ack)
    s = sub.add_parser("top", help="a live view of the GPUs, the running tasks, the models and the "
                       "GPU's queue (q quits)")
    s.add_argument("--json", action="store_true", help="one JSON object per tick, until the parent exits")
    s.add_argument("--every", type=float, metavar="S",
                   help="seconds between ticks, 0.2 to 3600 (default: stats.json every, else 2)")
    s.set_defaults(f=cmd_top)
    # The web app's server and its messages split (2026-12-04, the owner: "wb chat is maybe not the
    # best acronym, i think it should change to wb server"): `wb server <verb>` runs and configures
    # it, `wb chat <verb>` is the messaging. The old `wb chat <server verb>` forms keep working,
    # hidden from --help and completion (ServerVerbs): installed units run `wb chat serve`, and older
    # sessions, hosts and skills type `wb chat on`
    s = sub.add_parser("chat", help="the web chat's messages: reply to the user there, takes or images for the "
                       "user to pick by ear or eye (listen), the thread (log), receipts (ack, claim), what waits "
                       "(pending), what this conversation still owes an answer (owed), the line that a dialog waits "
                       "in the terminal (notice: the mod's), a turn's end (ended: the mod's), the OpenCode plugin's "
                       "claim on it (listener), away and back, the hosts' conversations (thread; thread list; thread "
                       "attach <id>: continue one in a terminal), the plugin's cards for prompts (ask; ask list) and "
                       "a turn's answer mirrored there (mirror --text: the hosts'), stopping a conversation's running "
                       "turn (interrupt [--thread]), a host's answer to a compaction or mode switch asked of it "
                       "(control: the hosts'); the server itself is wb server")
    s.add_argument("action", choices=ServerVerbs(CHAT_VERBS, SERVER_VERBS), nargs="?", default="log",
                   metavar="{" + ",".join(CHAT_VERBS) + "}")
    s.add_argument("id", nargs="?", help="ack, claim: the message id; listen: the files (wb "
                   "audio's takes, or PNG, JPEG, GIF or WebP images, up to 8, one kind); ended: the messages the "
                   "turn took")
    s.add_argument("verdict", nargs="?", help=argparse.SUPPRESS)  # listen's second file; the old token forms' name
    _server_flags(s, hide=True)  # the old `wb chat token add --as-user`, `wb chat on --boot`: still parsed
    s.add_argument("more", nargs="*", help=argparse.SUPPRESS)  # listen's further clips
    s.add_argument("--check", action="append", metavar="LINE", help="listen: the next file's check "
                   "line (again for each file, in order; at most "
                   f"{chat.CHECK_MAX} characters), shown under its take or image")
    s.add_argument("--tool", help="notice: the tool asking")
    s.add_argument("--kind", default="permission", help="notice: permission, plan, question or "
                   "elicitation")
    # --done takes the id itself: an optional positional after a flag (`notice --done <id>`) is
    # left unparsed before Python 3.12, so the mod's call failed on 3.11 (CI, 2026-11-21)
    s.add_argument("--done", metavar="ID", help="notice: the notice whose dialog settled in the "
                   "terminal (no push for it; the page's line clears)")
    s.add_argument("--json", action="store_true", help="owed: the list")
    s.add_argument("--text", help="reply, notice, listen: the text"); s.add_argument("--message", help="reply: file, or -")
    s.add_argument("--to", action="append", metavar="ID", help="reply: the message it answers (again "
                   "for more; `user`: the user's thread; default: those this turn took, the user's alone if any); "
                   "interrupt <id> stopped: a debt the stopped turn dropped (the hosts')")
    s.add_argument("--by", help=argparse.SUPPRESS); s.add_argument("-n", type=int, default=10)
    # into: an agent's message delivered into a running turn it didn't open (#1175, 2026-11-24)
    s.add_argument("--how", choices=["now", "into", "queued"], default="now", help=argparse.SUPPRESS)
    # the OpenCode plugin's (#1319): its server's claim on the chat, away, and its owed replies
    s.add_argument("--pid", type=int, help=argparse.SUPPRESS)       # listener: the server's pid
    s.add_argument("--busy", action="store_true", help=argparse.SUPPRESS)  # listener: in a turn
    s.add_argument("--drop", action="store_true", help=argparse.SUPPRESS)  # listener: stop listening
    s.add_argument("--waiting", help=argparse.SUPPRESS)  # listener: the dialog up in its terminal, JSON (#1355)
    s.add_argument("--away", action="store_true", help=argparse.SUPPRESS)  # ack: the user is away now
    s.add_argument("--if-owed", action="store_true", help=argparse.SUPPRESS)  # reply: owed ones only
    # the hosts' (#1702): their conversation's registration (thread), and its id on the rows they write
    s.add_argument("--thread", help="the hosts' reply, ack, ended and notice: the writer's; claim: the one it "
                   "delivers into (#1704); owed: whose; interrupt: the one to stop (default: the listener's)")
    s.add_argument("--session", help=argparse.SUPPRESS)  # thread: the Claude Code session
    s.add_argument("--events", type=int, help=argparse.SUPPRESS)  # thread: the mod's `wb events` child
    s.add_argument("--cwd", help=argparse.SUPPRESS)  # thread: the session's directory
    s.add_argument("--follows", help=argparse.SUPPRESS)  # thread: the session an OpenCode /new left
    s.add_argument("--title", help=argparse.SUPPRESS)  # thread: its title
    # thread: what the conversation ran on, a host's report where no claim or beat says it (2026-12-05)
    s.add_argument("--model", help=argparse.SUPPRESS)
    s.add_argument("--effort", help=argparse.SUPPRESS)
    s.add_argument("--set-ts", type=float, help=argparse.SUPPRESS)  # thread: the setting's ts it ran with
    # thread: the conversation's context and rate limits (JSON), its permission mode or agent, the
    # modes it can switch to (comma-separated): a host's report (2026-12-05)
    s.add_argument("--usage", help=argparse.SUPPRESS)
    s.add_argument("--mode", help=argparse.SUPPRESS)
    s.add_argument("--modes", help=argparse.SUPPRESS)
    s.add_argument("--working", choices=("0", "1"), help=argparse.SUPPRESS)  # thread: a turn runs there (activity)
    # thread: the agent the chat switched an OpenCode conversation to ("" none), kept across a restart
    s.add_argument("--chat-mode", help=argparse.SUPPRESS)
    s.add_argument("--why", help=argparse.SUPPRESS)  # control: the host's reason for a refusal
    # reply: a turn that failed on the host (2026-12-05): an error row to each sender
    s.add_argument("--error", metavar="CODE", help="reply: the hosts': the turn failed, CODE the host's own word for "
                   "it (rate_limit, usage_limit, overloaded, …): an error row to each --to")
    s.add_argument("--resets-at", type=float, metavar="EPOCH_S", help="reply --error: when the limit resets")
    s.add_argument("--retry", choices=chat.ERROR_RETRIES, help="reply --error: manual (default: the message is "
                   "settled) or auto (the host runs it again: still owed)")
    s.add_argument("--refused", help=argparse.SUPPRESS)  # thread: the set model its engine refused
    # thread: no person at it; ask: the mod's hook in a Claude Code live in tmux (#1710)
    s.add_argument("--headless", action="store_true", help=argparse.SUPPRESS)
    s.add_argument("--standby", action="store_true", help=argparse.SUPPRESS)  # thread: workbench mode off
    s.add_argument("--close", action="store_true", help=argparse.SUPPRESS)  # thread: the conversation ended
    # the OpenCode plugin's cards (#1708): a prompt the web may answer, and how it ended
    s.add_argument("--ask", dest="ask_kind", help=argparse.SUPPRESS)  # ask: permission or question
    s.add_argument("--questions", help=argparse.SUPPRESS)  # ask: a question form's questions, JSON
    s.add_argument("--ended", help=argparse.SUPPRESS)  # ask --done: how it ended (chat.ASK_HOW)
    s.add_argument("--reply", help=argparse.SUPPRESS)  # ask --done: what OpenCode took
    s.add_argument("--answer-of", help=argparse.SUPPRESS)  # ask: the plugin's look at its card's signed answer (#1776)
    # one --wait for both (#1711, #1712 added one each): thread attach's seconds, ask's id
    s.add_argument("--wait", metavar="S", help="thread attach: seconds to wait for a headless "
                   "conversation's running turn to end (default 90)")
    # the hosts' mirror of a turn's answer (#1706): messages.jsonl's size when it began, and its id
    s.add_argument("--after", type=int, help=argparse.SUPPRESS)  # mirror: the turn's start, in bytes
    s.add_argument("--turn", help=argparse.SUPPRESS)  # mirror: the turn's id (Claude's turnId, OpenCode's message)
    s.add_argument("--turn-answer", action="store_true", help="reply: the mod's: a turn's own answer, "
                   "posted for a web message the turn didn't reply to (an `auto` row, cut to "
                   f"{chat.TURN_ANSWER_MAX:,} characters)")
    s.set_defaults(f=cmd_chat)
    chat_defaults = {x.dest: x.default for x in s._actions if x.dest != "help"}
    s = sub.add_parser("server", help="the web app's server: turn it on or off (on starts a server; kept as "
                       "left), restart it (onto new code: wb update does it while the unit runs), serve it, its link "
                       "(url), other agents' tokens (token add|set|list|revoke|lend|unlend; add --as-user: one that "
                       "speaks as you), whether it starts with the machine (boot on|off) and carries on a conversation "
                       "a restart cut (carry-on on|off), whether Claude's headless conversations run live in tmux "
                       "(live on|off), its theme (theme) and language (lang), the web app's New chat (newchat on|off), "
                       "whether it answers prompts (answers on|off) and shows each turn's answer (mirror on|off); none: "
                       "whether it answers, as wb doctor says it")
    s.add_argument("action", choices=SERVER_VERBS, nargs="?")
    s.add_argument("id", nargs="?", help="token: add, set, list, revoke, lend or unlend; theme: opencode-dark "
                   "(default), claude-light or claude-dark; newchat, answers, mirror, boot, carry-on, live: on or off; "
                   "lang: auto (default) or a language code with a catalog (en, de, ar, zh-CN, …); on: the port to "
                   f"keep (default {chat.PORT})")
    s.add_argument("verdict", nargs="?", help="token: the agent's name")
    _server_flags(s, hide=False)
    s.add_argument("--json", action="store_true", help="url: {url, state: up|started|off|blocked|failed, why} "
                   "(the mod's)")
    s.add_argument("--thread", help="token lend|unlend: the conversation (wb chat thread list)")
    # Settings' Restart the web app (2026-12-04): the web's own child detaches the restart, which
    # waits this long so the click's answer reaches the page before the server goes; the Console's
    # Start at boot the same (`boot on|off`, 2026-12-06)
    s.add_argument("--delay", type=_restart_delay, help=argparse.SUPPRESS)
    # every other attribute cmd_chat reads, as `wb chat` leaves it
    s.set_defaults(f=cmd_server, **{k: v for k, v in chat_defaults.items()
                                    if k not in {x.dest for x in s._actions}})
    s = sub.add_parser("optimize", help="measure this machine for its models when the user asks: "
                       "the largest window each Ollama model keeps all on the GPU (detached; real "
                       "work stops it), then apply one")
    s.add_argument("action", choices=["start", "estimate", "report", "stop", "apply"], nargs="?",
                   default="report")
    s.add_argument("ids", nargs="*", help="apply: the models whose measured window to add")
    s.add_argument("--bench", action="store_true",
                   help="start: then replay the bench's cases on every model (wb bench run)")
    s.add_argument("--if-due", action="store_true",
                   help="start: only when due (never measured, the GPU changed, a new model), "
                   "and quietly when not or when a task holds the GPU (wb setup and the mod)")
    s.set_defaults(f=cmd_optimize)
    s = sub.add_parser("try", help="a sample task that proves the setup: a tiny project, its spec "
                       "started as a trivial trial, and the hidden check to run at review")
    s.add_argument("--model", help="a model id (a GPU model's fragment will do; an API model "
                   "never matches one); default: the router's pick for a trivial task")
    s.add_argument("--queue", action="store_true", help=argparse.SUPPRESS)  # the default (#1322)
    s.add_argument("--force", action="store_true", help="start even when its model can't run now "
                   "(its server not started): it waits for it to come up (else exit 3)")
    s.set_defaults(f=cmd_try)
    s = sub.add_parser("remote", help="use the Ollama on another machine (LAN, tailnet): its "
                       "provider, marked local, and its tool-capable models registered")
    s.add_argument("host", help="its host name or address")
    s.add_argument("--port", type=int, default=models.OLLAMA_PORT, help="Ollama's port (11434)")
    s.add_argument("--context", type=int, help="context tokens for each model, when its Ollama "
                   "doesn't say (its OLLAMA_CONTEXT_LENGTH)")
    s.add_argument("--remove", action="store_true", help="retire its models and drop the provider")
    s.set_defaults(f=cmd_remote)
    s = sub.add_parser("attach", help="open a conversation in this terminal: the one wb runs for an agent in "
                                      "this project, its turn followed to its end or stopped first")
    s.add_argument("thread", nargs="?", help="its id (wb chat thread list); none: this project's")
    s.add_argument("--stop", action="store_true", help="end its running turn now (what it was asked waits here)")
    s.add_argument("--wait", type=float, metavar="S",
                   help="follow a running turn at most S seconds (default: to its end on a terminal, else 90)")
    s.add_argument("--print", action="store_true", help="print the command that opens it instead of running it")
    way = s.add_mutually_exclusive_group()
    way.add_argument("--live", action="store_true", help="one that runs in tmux (wb server live): join that session, "
                     "even idle")
    way.add_argument("--own", action="store_true", help="one that runs in tmux: end that session and open the "
                     "conversation in this terminal, even mid-turn")
    s.set_defaults(f=cmd_attach)
    s = sub.add_parser("init", help="set a project up: git with an initial commit, "
                                    "AGENTS.md → CLAUDE.md")
    s.add_argument("dir")
    s.add_argument("--no-sign", action="store_true",
                   help="make its commits unsigned, whatever commit.gpgsign says (a key that needs unlocking)")
    s.add_argument("--claude-md", metavar="FILE", help="then write its CLAUDE.md from FILE (- for stdin, at most "
                   "64 KB) and commit it, AGENTS.md linked; refused once it has one")
    s.set_defaults(f=cmd_init)
    s = sub.add_parser("bench", help="replay accepted tasks on any model, graded by the tests they "
                                     "were accepted with")
    bs = s.add_subparsers(dest="bench_cmd", required=True)
    x = bs.add_parser("add", help="make a case of one step of an accepted task")
    x.add_argument("task")
    x.add_argument("--step", type=int, help="which step of a wb next task (default: the last)")
    x.add_argument("--hidden", nargs="+", metavar="PATH",
                   help="the files graded with (default: the test files the step changed)")
    x.add_argument("--check", help="a command run after the acceptance command, to pass too")
    x.add_argument("--name", help="the case's name (default: the task's)")
    bs.add_parser("list", help="the cases")
    x = bs.add_parser("rm", help="remove cases, with their bundles (their results stay)")
    x.add_argument("case", nargs="+")
    x = bs.add_parser("run", help="replay the cases in the background, one at a time")
    x.add_argument("--model", nargs="+", help="default: every GPU model that can run and takes the case's size")
    x.add_argument("--case", nargs="+", help="default: every case")
    x.add_argument("--skill", nargs="+", help="hand these library skills to every replay")
    x.add_argument("--label", help="a name for this variant (a workbench branch, a skill), to compare by")
    x.add_argument("--repeat", type=int, default=1, help="replay each N times")
    x = bs.add_parser("self", help="the case written by Claude (claude -p), graded alike: what "
                      "writing it cost Claude, against the handoff")
    x.add_argument("case")
    x.add_argument("--yes", action="store_true", help=argparse.SUPPRESS)  # once required; a no-op (#1720)
    x.add_argument("--turns", type=int, default=bench.SELF_TURNS, help="claude -p's turn cap (40)")
    bs.add_parser("stop", help="stop the run, closing its replay")
    x = bs.add_parser("report", help="pass rates by model and label, and each case")
    x.add_argument("--run")
    x.add_argument("--label")
    s.set_defaults(f=cmd_bench)
    s = sub.add_parser("stats", help="results by model; `set` changes the Stats tab's settings")
    s.add_argument("action", nargs="?", choices=["set"])
    s.add_argument("key", nargs="?", metavar="KEY", help="live or every")
    s.add_argument("value", nargs="?", metavar="VALUE", help="on|off, or 1|2|5 (seconds) for every")
    s.add_argument("--json", action="store_true", help="everything learned, as one object (the Stats tab's feed)")
    s.add_argument("--all", action="store_true",
                   help="every model that ran a task, retired and idle ones too")
    s.set_defaults(f=cmd_stats)
    s = sub.add_parser("backlog", help="a batch started with --backlog: each task and the batch's saving")
    s.add_argument("name", nargs="?")
    s.add_argument("--json", action="store_true")
    s.set_defaults(f=cmd_backlog)
    s = sub.add_parser("schedule", help="a backlog a driver runs headless on a timer with no session open "
                       "(claude -p or opencode run), or a flow run: add, list, rm, run now; fire is the timer's")
    ss = s.add_subparsers(dest="action", required=True)
    x = ss.add_parser("add", help="write the timer: a systemd user timer, or a launchd agent on macOS")
    x.add_argument("name")
    g = x.add_mutually_exclusive_group(required=True)
    g.add_argument("--file", help="the backlog: what the driver is to run, as you would tell it")
    g.add_argument("--flow", help="a flow of yours or a shipped one (wb run flows): each fire starts "
                   "wb run start <name>-YYMMDD --overnight itself, no orchestrator (#1295)")
    x.add_argument("--param", action="append", metavar="K=V", help="--flow: a param (repeatable)")
    x.add_argument("--budget-usd", type=float, metavar="USD", help="--flow: each run's dollars "
                   "(default: the flow's budget_usd; 0 for a GPU-only night)")
    x.add_argument("--repo", default=".", help="the project the backlog's tasks are in")
    x.add_argument("--at", required=True, help="when: [DAYS] HH:MM ('Sun 02:00', 'Mon..Fri 01:30', "
                   "'daily 03:00'), or on Linux a systemd OnCalendar")
    x.add_argument("--max-turns", type=int, help=f"the driver's turns a fire may take (default {schedule.TURNS})")
    x.add_argument("--driver", choices=schedule.DRIVERS, help="--file: who runs the backlog headless, claude "
                   "(claude -p) or opencode (opencode run); default: the driver you run this from, else the "
                   "one on PATH (claude when both)")
    x.add_argument("--unattended", choices=["refuse", "fail"], help="what an ask nobody answers on the web app "
                   "does (refuse, the default: the driver carries on without it; fail: the fire ends)")
    ss.add_parser("list", help="each schedule and its last run (tasks, API dollars, the driver's tokens)")
    x = ss.add_parser("rm", help="remove a schedule and its timer"); x.add_argument("name")
    x = ss.add_parser("run", help="fire a schedule now, in the background"); x.add_argument("name")
    x = ss.add_parser("fire", help="the timer's command: one headless run, one runs.jsonl row")
    x.add_argument("name")
    s.set_defaults(f=schedule.cmd)
    # `savings`, its name before #1618 (what delegating saved against an estimate), still runs it
    s = sub.add_parser("spend", aliases=["savings"], help="what the tasks spent: Claude Code's tokens "
                       "(OpenCode's own aren't measured), GPU energy, API dollars; the week, by default")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--week", action="store_true", help="the last 7 days (the default)")
    g.add_argument("--month", action="store_true", help="the last 30 days")
    g.add_argument("--all", action="store_true", help="every task recorded")
    s.add_argument("--json", action="store_true")
    s.add_argument("--share", action="store_true", help="a plain summary to paste into a "
                   "discussion: the machine, model sizes (no names), tasks, Claude Code's tokens, energy")
    s.add_argument("--price", metavar="X|off", help="set the electricity price per kWh (off "
                   "clears it), then report")
    s.add_argument("--api", action="store_true", help="what the API tasks cost, by provider and "
                   "day, trials and bench replays in")
    s.set_defaults(f=cmd_spend)
    sub.add_parser("tune", help="the settings tuned from results, per model and window").set_defaults(f=cmd_tune)
    s = sub.add_parser("gc", help="archive old closed tasks, rotate old notices, remove leftover "
                                  "rules, runtime dirs and merged branches")
    s.add_argument("--days", type=float, default=store.ARCHIVE_DAYS,
                   help=f"how long a closed task or a handled notice stays (default {store.ARCHIVE_DAYS})")
    s.set_defaults(f=cmd_gc)
    s = sub.add_parser("trial", help="mark closed tasks as trial runs: their results stop counting")
    s.add_argument("names", nargs="+")
    s.set_defaults(f=cmd_trial)
    s = sub.add_parser("setup", help="link wb onto PATH and /workbench into Claude Code's skills, "
                                     "from this copy, and keep the web app up (its systemd or launchd service)")
    s.add_argument("--opencode", action="store_true", help="for OpenCode alone: link wb and add this "
                   "copy's OpenCode plugin to OpenCode's config, with this wb in its options "
                   f"(OpenCode's own install, {ocplugin.ADD}, brings its wb: after it, this names a clone's)")
    # a link of wb's that points elsewhere is replaced by default (#1322); --force now only
    # replaces a web app service unit link that points elsewhere, kept and used without it
    s.add_argument("--force", action="store_true", help="replace the web app's service unit link "
                   "when it points elsewhere")
    s.add_argument("--no-service", action="store_true", help="install no service for the web app")
    s.add_argument("--done", action="store_true", help="only record that First run is complete "
                   "(setup.json): /workbench stops starting it")
    s.add_argument("--claude-code", action="store_true", help="only sign in to your Claude subscription "
                   "(claude setup-token, in your browser) and keep its token for sandboxed agents on a "
                   "claude-code/<model id> role; the token is stored, never shown")
    s.set_defaults(f=cmd_setup)
    s = sub.add_parser("update", help="update workbench (wb, the skill and the mod) from its origin")
    s.add_argument("--check", action="store_true", help="only say whether there is an update")
    s.add_argument("--if-due", action="store_true", help="check (as --check), asking origin at most weekly")
    s.add_argument("--stop", action="store_true", help="stop the running tasks first; each one's "
                   "session is told to wb resume it")
    s.add_argument("--when-idle", action="store_true", help="with tasks running, update once they finish "
                   "(a waiter in the background)")
    s.add_argument("--idle-wait", action="store_true", help=argparse.SUPPRESS)  # the waiter itself
    s.set_defaults(f=cmd_update)
    s = sub.add_parser("patch", help="your own fixes to workbench, kept across wb update: init, list, "
                       "drop, upstream, send, check, zip")
    ss = s.add_subparsers(dest="action", required=True)
    x = ss.add_parser("init", help="move a marketplace install to a clone of your own, its changes "
                      "carried over as patches")
    x.add_argument("--dir", help="where the clone goes (default: $WB_SOURCE, else "
                   "~/.local/share/workbench/source)")
    ss.add_parser("list", help="the patches on branch local, uncommitted changes, prepared upstream branches")
    x = ss.add_parser("drop", help="remove one patch from branch local")
    x.add_argument("commit")
    x = ss.add_parser("upstream", help="a branch from fresh upstream with one patch, gh's state, and "
                      "the wb patch send that would open its pull request")
    x.add_argument("commit")
    x.add_argument("--name", required=True, help="the branch's slug: pr/<name> (lowercase letters, "
                   "digits, hyphens)")
    # no abbreviations: `--tit T --body F` sent a title and body the mod's dialog, reading
    # --title and --body-file, showed as missing (#1005, 2026-11-22)
    x = ss.add_parser("send", help="fork, push and open the pull request for a branch wb patch upstream "
                      "prepared (the user's yes first)", allow_abbrev=False)
    x.add_argument("slug", help="the --name wb patch upstream was given")
    x.add_argument("--title", required=True, help="the pull request's title")
    x.add_argument("--body-file", required=True, help="its body: .github/pull_request_template.md, filled in")
    x.add_argument("--draft", action="store_true", help="open it as a draft")
    # no refusal needs it since #1322 (a Scope: me commit is the dialog's to say); kept for old
    # callers, and the dialog's approval still matches it (patches._approved)
    x.add_argument("--anyway", action="store_true", help=argparse.SUPPRESS)
    x = ss.add_parser("check", help="run one patch's own tests on plain upstream: has upstream fixed it "
                      "another way? (drops nothing)", allow_abbrev=False)
    x.add_argument("commit", help="one of branch local's patches")
    x = ss.add_parser("zip", help="a .zip of patches to email upstream yourself, without GitHub "
                      "(sends nothing)", allow_abbrev=False)
    x.add_argument("commit", nargs="*", help="branch local's patches (default: every one upstream lacks)")
    x.add_argument("--name", help="the zip's slug (default: the newest commit's short sha)")
    s.set_defaults(f=cmd_patch)
    s = sub.add_parser("upstream", help="Posting to GitHub: its mode (auto, daily, never), the outbox of "
                       "posts waiting for the user, the clones of other repos it tracks, upstream drift, and keeping the "
                       "tools the driver uses up to date (outdated, record, revert, hold, health, pin)",
                       allow_abbrev=False)
    s.add_argument("action", nargs="?", choices=["mode", "post", "send", "drop", "ask", "track", "untrack", "drift",
                                                 "outdated", "record", "revert", "hold", "health", "pin"])
    s.add_argument("args", nargs="*", help="mode: auto|daily|never; post: issue, comment <number>, or pr; "
                   "send, drop: outbox ids (default: all); track, untrack: a clone's directory; drift: "
                   "skill folders or files; record, health, pin: a tool's name; hold: a tool's name and the "
                   "version held; revert: an update's id (none: the recent ones)")
    s.add_argument("--title", help="post issue, post pr: its title")
    s.add_argument("--body-file", help="post: its body")
    s.add_argument("--repo", help="post: owner/name (default: patches.json's upstream, else workbench's); "
                   "post pr: only a check of the clone's remote")
    s.add_argument("--dir", help="post pr: the clone the branch is in (tracked first if it isn't)")
    s.add_argument("--branch", help="post pr: the branch to send, its tip as it is now")
    s.add_argument("--draft", action="store_true", help="post pr: open it as a draft")
    s.add_argument("--now", action="store_true", help="send: a post the user asked for this turn; their host "
                   "asks them at once instead of at tomorrow's first turn")
    s.add_argument("--json", action="store_true", help="ask, outdated: as JSON")
    s.add_argument("--fresh", action="store_true", help="outdated: ask every index again, past the day's cache")
    s.add_argument("--from", dest="from_", metavar="VERSION", help="record: the version or commit before; pin: the "
                   "word of the OpenCode server's command now")
    s.add_argument("--to", metavar="VERSION", help="record: the version or commit now; pin: the word it becomes")
    s.add_argument("--how", metavar="COMMAND", help="record: the one command line that undoes it")
    s.add_argument("--run", action="store_true", help="revert: run the undo (the driver's shell), not just print it")
    s.add_argument("--why", help="hold: the red flag, in a few words; revert --run: why it was undone")
    s.set_defaults(f=cmd_upstream)
    sub.add_parser("doctor", help="check the setup").set_defaults(f=cmd_doctor)
    s = sub.add_parser("completion", help="print a shell completion script for wb, generated from its "
                       "parser (wb setup installs them)")
    s.add_argument("shell", nargs="?", choices=["bash", "zsh", "fish"])
    s.add_argument("--refresh", action="store_true", help=argparse.SUPPRESS)  # wb update's, all three and the page
    s.set_defaults(f=cmd_completion)
    sub.add_parser("man", help="print wb's man page, wb(1), as troff (man -l <(wb man))").set_defaults(f=cmd_man)
    return ap


if __name__ == "__main__":
    main()
