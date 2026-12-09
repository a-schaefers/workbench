"""The story (#1355): every sentence the chat, the web app and the docs tell the user about where
the driver lives and what the chat is for, in one place, with the driver's name filled in. The
owner's rule (2026-11-24, on #1340 and #1355): the terminal is where the driver lives, and a
prompt it raises is answered there; most work can still run from the chat, more so with
permissions granted; the web app's Settings are the source of truth. The README, the page, the
chat's waiting line and its state line said it in their own words, and drifted: the page said
"Run Claude" to an OpenCode user, and the docs said the chat was off by default after 2.0 turned
it on (#1281).

`TEXTS` holds each sentence once, a template whose `{field}`s come from `DRIVERS` (the driver's
`who`, `app`, `grant`) and the caller (`where`, `what`, `tool`); `{Field}` is the same value with
its first letter capitalized. `text(key, driver)` fills one: Python's callers (chat.py's notice and
state lines) call it, and `scripts/gen_story.py` writes the same tables and `fill` into the web
app's `chat_static/src/story.ts` and the doc blocks (`<!-- story:KEY[:driver] -->`), which its
`--check` (and tests/test_story.py) holds to this file. One fixture, tests/fixtures/story/fill.json,
holds Python's fill and the page's to the same answers. No sentence lives in the kernel
(kernel/BOUNDARY.md: wording is never the kernel's).

Standard library only, nothing at import but the tables.
"""
from __future__ import annotations

import re

# The drivers by the name the story uses: `claude-code`, `opencode`, and `any` (no driver known:
# the page before a session listened, the README; both drivers named, never "your driver", the
# story's own word beside the box's "Message Claude" on the first screen, #1339, 2026-11-26).
# `who` is the name the user talks to; `app` the
# program they run; `listen` how a session there starts listening to the chat (Claude Code's in
# workbench mode; OpenCode's plugin, the session the user last typed in, #1319, on the Workbench
# agent, which a new session isn't: "type in a session" sent them to Build, which never listens,
# #1695's review, 2026-12-03; /workbench switches the session to it); `grant` the way
# to run it with permissions granted, said only for a
# permission (Claude Code's `--permission-mode auto` still asks on some calls, which the line
# doesn't hide: it says "with permissions granted", never "never asks"; OpenCode's `--auto`
# approves what the rules don't deny); `reply` how the driver answers in the chat (the mod's
# Bash, the OpenCode plugin's tool: opencode-plugin/chat.ts's REPLY_ID); `prompts` the kinds of
# prompt it raises in its terminal (OpenCode has no plan dialog: Plan is an agent); `answered`
# and `raised` where they are answered (OpenCode's permissions and questions on their cards too, with
# Settings' Web app row on, #1708; Claude Code's permissions, #1712).
# `orchestrator` the role's name in the web app's tour, the program by name and "the orchestrator
# agent" when none is known, never a bare "Claude": the orchestrator may be anything (the owner's
# rule, 2026-12-02); `orchestrator_intro` the same, said the first time, with what it is. The
# OpenCode workers are "subagents", never a bare "agents" (the owner's unslop request, 2026-12-04).
# `modeline` the name the host's pane's last row says: `Claude's Workbench` in Claude Code alone,
# `Workbench` in OpenCode and Antigravity (issue #2001: agy said Claude's); `linkplace` where that
# host shows the web app's link (`link.where`: Claude Code's pane, OpenCode's panel, agy's status line).
DRIVERS: dict[str, dict[str, str]] = {
    "claude-code": {"who": "Claude", "app": "Claude Code", "listen": "and run /workbench",
                    "grant": "claude --permission-mode auto", "reply": "`wb chat reply`",
                    "prompts": "a permission, an AskUserQuestion question, a plan, an MCP server's form",
                    "answered": "in the terminal; with the user's Settings row Answer prompts here on, a "
                                "permission is a card in the chat too, the first answer wins (never Always)",
                    "raised": "here (or a permission on its card in the chat, when the user turned that on in Settings)",
                    "orchestrator": "Claude Code", "orchestrator_intro": "Claude Code, the orchestrator agent in your terminal,",
                    "modeline": "Claude's Workbench",
                    "linkplace": "its link is on the /workbench pane's modeline"},
    "opencode": {"who": "OpenCode", "app": "OpenCode", "listen": "and run /workbench", "grant": "opencode --auto",
                 "reply": "the workbench_chat_reply tool", "prompts": "a permission, a question, an MCP server's form",
                 "answered": "in the terminal; with the user's Settings row Answer prompts here on, a "
                             "permission or a question is a card in the chat too, the first answer wins (never Always)",
                 "raised": "here (or on its card in the chat, when the user turned that on in Settings)",
                 "orchestrator": "OpenCode", "orchestrator_intro": "OpenCode, the orchestrator agent in your terminal,",
                 "modeline": "Workbench",
                 "linkplace": "its link is on the Workbench panel's modeline"},
    "agy": {"who": "Antigravity", "app": "Antigravity CLI", "listen": "and run /workbench",
            "grant": "agy --mode auto", "reply": "the mcp_workbench_wb_chat_reply tool",
            "prompts": "a permission, an ask_question question", "answered": "in the terminal",
            "raised": "here", "orchestrator": "Antigravity CLI",
            "orchestrator_intro": "Antigravity CLI, the orchestrator agent in your terminal,", "modeline": "Workbench",
            "linkplace": "its link is on the Workbench status line under the prompt"},
    "any": {"who": "Claude or OpenCode", "app": "Claude Code or OpenCode", "listen": "and run /workbench", "grant": "",
            "reply": "`wb chat reply`", "prompts": "a permission, a question, a plan, an MCP server's form",
            "answered": "in the terminal", "raised": "here",
            "orchestrator": "the orchestrator agent",
            "orchestrator_intro": "the orchestrator agent in your terminal (Claude Code or OpenCode)",
            "modeline": "Workbench",
            "linkplace": "its link is on the pane's modeline"},
}

# Each sentence once. Keys by family: `purpose` (the chat's first-open line, #1341), `rule.*` (the
# rules), `state.*` (the driver's state line) and `next.*` (what to do about it), `wait.*`
# (what a waiting dialog is, for `state.waiting`'s {what}), `note.*` (the thread's waiting row,
# whose bytes the mod's tests and the phone's pushes know), `receipt.*` (a message's meta),
# `lane` (Settings' How the chat works, beside `rule.terminal`: the lines that said "prompts wait in
# the terminal" five times over three cards, the web app's review, 2026-11-26), `settings.lead`
# (Settings' opening line, 2026-12-04), `link.*` (wb's own
# lines on where the web app is: wb setup, wb server on, wb doctor), `moved.deepmode` (`wb deepmode
# --moved`'s one line, which both hosts toast once: a 2.1 Dynamic workflows on starts 2.2 off,
# #1507), `refusal.*` (what a host tells
# its driver instead of a dialog nobody watches: the mod's AWAY_QUESTION, AWAY_PLAN and
# CONSENT_WAITING, the plugin's AWAY_QUESTION, through the generated mod/hooks/story.ts), and
# `skill.*` (the driver's own procedure: SKILL.md's, reference/driving.md's and creative.md's blocks, which the
# OpenCode plugin's skill.ts swaps for OpenCode's text from the same module), and `tasks.pickup`
# (the open-tasks context block's last line, both hosts' word for word: it named `wb watch`, which
# follows a task until it closes, so a driver on one at review waited out its shell's timeout,
# #1515, 2026-11-26; `wb wait` ends when the task needs the driver), and `firstrun.note` (what a
# fresh install's /workbench sends after the procedure, both hosts' word for word: the mod's
# FIRSTRUN_NOTE, #1190, and the OpenCode plugin's, which sent nothing, #1574, 2026-11-26; with a
# request too, which it keeps for after First run, #1606, 2026-11-27; SKILL.md's *First task*
# reads its `[workbench-firstrun]` tag by name). `studio.*`: the studio's (`wb studio`,
# studio.py): the Studio view's opening line and precedence footer, and what the driver asks before,
# as the skill quotes it (`skill.asks`, below the table): Asking first's normal, the default (#1720,
# 2026-12-03: studio.asks, the level and the user's lines; `wb studio`'s first line is the live one),
# so `asks.tail` and the view's fixed block went.
# `tour.*`: the web app's tour (tour.ts), a slide each, in its order: what Workbench is,
# the terminal first, then the views it points at (the owner, 2026-12-02: "only up and running
# essentials", in plain words, naming the orchestrator as the page's state does).
TEXTS: dict[str, str] = {
    "purpose": "Message {who} from anywhere: most work can run from here. A prompt it raises waits in its "
               "terminal, unless you run it with permissions granted.",
    "rule.terminal": "The terminal is where {who} lives, on this machine or over `ssh` + `tmux`: a prompt {who} "
                     "raises (a permission, a question, a plan) is answered there, never here, and the line at the "
                     "top of the chat says while one waits.",
    # Settings' lead (the owner, 2026-12-04: "currently theres so much in the settings i cant find
    # anything"): above its section bar, once; it took in `rule.settings`, which said half of it
    # again in How the chat works
    # the owner, 2026-12-04: the longer lead's grammar was broken ("Everything it set is shown here");
    # the page says what the tour's Settings slide says, in the same words
    "settings.lead": "These are set by {orchestrator} as it learns what you want. Change anything yourself "
                     "whenever you like; you work on it together.",
    "modeline": "{modeline}",
    "state.none": "No session is listening: messages wait.",
    "state.idle": "{Who} is listening in {where}.",
    "state.working": "{Who} is working in {where}.",
    "state.waiting": "{Who} is waiting for you in the terminal: {what}.",
    "state.off": "The web chat is off: no session listens here.",
    "next.none": "To talk to {who} here, start {app} in a terminal {listen}.",
    "next.idle": "Send a message: {who} answers here.",
    "next.working": "A message now reaches {who} while it works.",
    "next.waiting": "Answer it in the terminal; a message sent now waits behind it.",
    "next.off": "Turn it on in a terminal: `wb server on`.",
    "next.grant": "To work from the chat, run {app} with permissions granted: `{grant}`.",
    "wait.permission": "a permission for {tool}",
    "wait.question": "a question",
    "wait.plan": "a plan to approve",
    "wait.elicitation": "a form from {tool}",
    "wait.consent": "a yes for {tool}",
    "note.waiting": "{Who} is waiting for you in the terminal.",
    "receipt.blocked": "Waiting behind the prompt in the terminal",
    "lane": "This chat is a second lane to {who}, not a copy of the terminal: {who} answers here with what "
            "matters, and most work can run from here, more so with {who} run with permissions granted.",
    "link.where": "Open the web app to message {who} from anywhere and change your settings: {linkplace}, and "
                  "`wb server url` prints it (the token in it is the key: keep it private).",
    "moved.deepmode": "Deepmode is off: in 2.2, on runs every substantive request as a deep workflow (wb run) on "
                      "your agents, within the day cap, so 2.1's Dynamic workflows on didn't carry over. "
                      "/workbench-deepmode on turns it on.",
    "tasks.pickup": "Pick them up from here: `wb report <name>` for one (`wb run report <name>` for a run), "
                    "`wb wait <name>` to follow it until it needs you.",
    # #1720 (2026-12-03, the nagcheck): one choice question, never a yes per install, and the
    # request is never held behind setup; a first no ends it (`wb setup --done`), so it never repeats
    "firstrun.note": "[workbench-firstrun] A fresh install: setup was never completed here and no task has run. "
                     "Run the skill's *First run* now, from its step 1: its one question is the user's choice, each "
                     "install or download after it said in a line as it starts. End it with `wb setup --done`, at "
                     "their first no too; don't wait for a first request. A request given with /workbench is never "
                     "held for it: start it as soon as a role can run.",
    # Orchestrator only (2026-12-07): the block both hosts put in the delegation rules' place while
    # subagents are paused, after "Subagents are paused <until 15:00>." (subagents.json's `said`), and
    # the row the mod adds when they are back (the plugin's mode block comes back by itself)
    "solo.rule": "Agents is Orchestrator only, the user's choice: until then do each request's work yourself, "
                 "directly, without delegating; this overrides the delegation procedure. `wb start`, `wb run "
                 "start`, `wb feedback`, `wb next` and `wb resume` are refused (exit 3). A round already running "
                 "finishes and wakes you: `wb accept <name>` as it is, `wb takeover <name>` and finish it in its "
                 "worktree (no coding question while paused), or leave it. Media, Settings and the web chat work "
                 "as before. Never end the pause yourself: a `[workbench]` note says when subagents are back.",
    "solo.back": "Subagents are back (Agents left Orchestrator only): hand each request's coding to subagents with "
                 "wb again, as the delegation procedure says. A task the pause stopped goes on with `wb resume "
                 "--all`, a run with `wb run resume <run>`.",
    "refusal.question": "The user is away: ask in the web chat ({reply}) and end your turn.",
    "refusal.plan": "Post the plan in the web chat and end your turn; approval is at the terminal.",
    "refusal.consent": "Waiting on your yes (Settings › Asking first); {who} goes on with the rest, and asks "
                       "again once you're back at the terminal:",
    "skill.rule": "The terminal is primary: it is where you live (this machine, or over `ssh` + `tmux`), the work "
                  "is asked for and reviewed here, and a prompt you raise is answered {raised}; "
                  "the web chat is a second lane for while the user is away, and most work still runs from it, "
                  "more so when they run you with permissions granted (`{grant}`). The settings live in the web "
                  "app's Settings (the link on the pane's modeline), the source of truth: what they say is what "
                  "wb runs by, and you never undo a change the user made there.",
    # what {who} finds and learns (the owner-approved Studio vs Settings review, 2026-12-04): the
    # choices from a set or a number, Asking first and the paid limit with them, are Settings'
    # the owner, 2026-12-04: the Studio opens with the tour's Studio slide, in the same words
    "studio.intro": "Pictures, sound, video and 3D: the tools and online services {orchestrator} makes them "
                    "with, and its notes on how you like your work done. It keeps this page up to date as it "
                    "finds your tools and learns what you want.",
    "studio.precedence": "When these disagree: what you say in the chat wins, then the project's recipe, then "
                         "How you work, then {who}'s notes.",
    "tour.welcome": "In Workbench, {orchestrator_intro} hands work to subagents that run on your graphics card "
                    "or on API models, then reviews what they make. This page follows that work.",
    "tour.terminal": "Open {app} in your project, type `/workbench` and ask for work as you usually do. "
                     "The line up here shows whether it is listening.",
    "tour.chat": "Message {orchestrator} here while you're away from the terminal. Its replies and finished work "
                 "arrive here, and on your phone.",
    "tour.stats": "The tasks running now, and what this week's work has spent.",
    # when it asks first is Settings' since the owner-approved Studio vs Settings review (2026-12-04)
    # the owner, 2026-12-04: the orchestrator runs Settings and the Studio for the user by default
    # ("overwhelmed yet? we are too - don't worry about it!"), and the tour says so
    "tour.studio": "Pictures, sound, video and 3D: the tools and online services {orchestrator} makes them "
                   "with, and its notes on how you like your work done. It keeps this page up to date as it "
                   "finds your tools and learns what you want.",
    # the owner, 2026-12-04: "tour says nothing of the connect button"
    "tour.connect": "Let other programs talk to {orchestrator}: scripts, bots and other AI tools. Each gets "
                    "a token of its own, and the setup for each is filled in for this computer.",
    # the owner, 2026-12-04: the longer card ("a lot to take in …", "tells you each change") was too long
    "tour.settings": "These are set by {orchestrator} as it learns what you want. Change anything yourself "
                     "whenever you like; you work on it together.",
    # Settings' lead line has the link since 2026-12-04 (the owner): This device's was a screen down
    "tour.done": "You can show this tour again from Settings: Show the tour, at the top.",
    "skill.prompts": "Your prompts ({prompts}) are answered {answered}: the terminal "
                     "is where work gets done, the chat is for a message in a pinch. While one waits, the chat "
                     "shows one line at the top within seconds, \"{Who} is waiting for you in the terminal\" and "
                     "what it is (the first permission on a device adds the way to run you with permissions "
                     "granted, `{grant}`, to copy); their phone is notified only while they're away, never while "
                     "they're at the terminal; it clears when the prompt is answered.",
}

# What asks first, as the skill's reference/creative.md quotes it to the driver: Asking first at
# normal, the default (#1720, the owner, 2026-12-03: "never more annoying than Claude"; it was a fixed
# list that asked before every paid call and every long GPU job; his levels, 2026-12-04: Never,
# Normal, Careful). A `skill.*` key, so the OpenCode plugin's skill.ts puts OpenCode's in its place.
# `wb studio`'s first line is the user's own, live
_ASKS = {
    "head": "At Asking first's default, Normal, {Who} asks you first before:",
    "github": "Posting to GitHub for you",
    "merge": "Merging accepted work into your checkout (it waits on its branch, the merge command said)",
    "person": "Using a real person's face or voice, once per person",
    "delete": "Erasing your own files, models or local patches for good",
    # How you work is the driver's to keep as it learns the user, each change said in a line (the
    # owner, 2026-12-02: "i'd prefer this stuff is automatically updated by claude/orchestrators")
    "never": "Spending, installs, settings and long graphics card jobs are asked at Careful, or past a paid limit "
             "you set; at Never nothing is asked and each act is said in one line; under Custom you set each "
             "topic yourself, and your own lines in How you work's Asking section beat the level. It keeps How "
             "you work up to date as it learns you, and tells you each change.",
}
TEXTS["skill.asks"] = "\n".join(["> " + _ASKS["head"],
                                 *(f"> - {_ASKS[k]}" for k in ("github", "merge", "person", "delete")),
                                 ">", "> " + _ASKS["never"]])

# The drivers a key is said for, when not all: the grant names a command only those two have.
# A refusal and a skill block are a host's own (OpenCode has no plan dialog to refuse).
HOSTS = ("claude-code", "opencode", "agy")
ONLY: dict[str, tuple[str, ...]] = {"next.grant": HOSTS, "refusal.question": HOSTS, "refusal.plan": ("claude-code",),
                                    "refusal.consent": HOSTS, "skill.rule": HOSTS, "skill.prompts": HOSTS,
                                    "tasks.pickup": HOSTS, "firstrun.note": HOSTS, "skill.asks": HOSTS,
                                    "solo.rule": HOSTS, "solo.back": HOSTS, "modeline": HOSTS}

# What the hosts' generated mod/hooks/story.ts carries, filled for each host a key is said for:
# the mod (register.tsx) and the OpenCode plugin (chat.ts, skill.ts) import it.
HOST: tuple[str, ...] = ("refusal.question", "refusal.plan", "refusal.consent", "skill.rule", "skill.prompts",
                         "tasks.pickup", "firstrun.note", "skill.asks", "solo.rule", "solo.back", "modeline")

# What the web app's generated story.ts carries: the keys its page reads (`data-story`, app.ts; tour.ts's slides).
PAGE: tuple[str, ...] = ("purpose", "rule.terminal", "settings.lead", "receipt.blocked", "lane",
                         "tour.welcome", "tour.terminal", "tour.chat", "tour.stats", "tour.studio", "tour.connect",
                         "tour.settings",                          "tour.done")

# What the page shows that the server says in the story's words: chat.driver_state's line, next and
# grant, a notice's line (the service worker's title), Studio's opening line and footer (studio.py).
# The page translates them as they come, by the catalog's templates (i18n.ts), so scripts/web.py's
# `i18n strings` lists them beside PAGE's, each `$N` (a paid limit) as `{amount}`.
SERVED: tuple[str, ...] = ("state.none", "state.idle", "state.working", "state.waiting", "state.off",
                           "next.none", "next.idle", "next.working", "next.waiting", "next.off", "next.grant",
                           "wait.permission", "wait.question", "wait.plan", "wait.elicitation", "wait.consent",
                           "note.waiting", "studio.intro", "studio.precedence")

# The drivers' fields that are words, not names: the page says them in its language (story.ts's
# storyText, and a server sentence's captured part); `who`, `app` and the commands stay as they are
PROSE: tuple[str, ...] = ("listen", "prompts", "orchestrator", "orchestrator_intro")

# The doc blocks gen_story.py fills: {repo path: ((key, driver), ...)}, each one's text between
# `<!-- story:KEY[:driver] -->` and `<!-- /story -->`.
# The skill's blocks are Claude Code's text; on OpenCode skill.ts puts the host module's in their place.
DOCS: dict[str, tuple[tuple[str, str], ...]] = {
    "skill/workbench/SKILL.md": (("skill.rule", "claude-code"),),
    "skill/workbench/reference/driving.md": (("skill.prompts", "claude-code"),),
    "skill/workbench/reference/creative.md": (("skill.asks", "claude-code"),),
}

FIELD = re.compile(r"\{([A-Za-z_]+)\}")


def fill(t: str, fields: dict[str, str], partial: bool = False) -> str:
    """Template ``t`` with each `{name}` from ``fields``, `{Name}` capitalized. A name ``fields``
    lacks raises KeyError, or with ``partial`` stays as written (the page fills it later)."""
    def one(m: re.Match) -> str:
        name = m.group(1)
        low = name[:1].lower() + name[1:]
        if low in fields:
            v = str(fields[low])
            return v[:1].upper() + v[1:] if name != low else v
        if partial:
            return m.group(0)
        raise KeyError(name)
    return FIELD.sub(one, t)


def text(key: str, driver: str = "any", **fields) -> str:
    """Sentence ``key`` for ``driver`` (DRIVERS), with ``fields`` beside the driver's own. KeyError
    for no such key or driver, or a field left unfilled; ValueError for a driver the key isn't
    said for (ONLY)."""
    t, d = TEXTS[key], DRIVERS[driver]
    if key in ONLY and driver not in ONLY[key]:
        raise ValueError(f"{key} is said only for {', '.join(ONLY[key])}")
    return fill(t, {**d, **{k: str(v) for k, v in fields.items()}})


def driver_of(tool: str | None) -> str:
    """The story's driver for a listener's or a row's `driver.tool` (`claude`, `opencode`, `agy`)."""
    return {"claude": "claude-code", "opencode": "opencode", "agy": "agy"}.get(tool or "", "any")


# wb's own lines named Claude whoever drove (the owner, 2026-12-02: "we assume its claude a lot
# ... a workbench orchestrator may technically be anything"): a line about one driver's act or
# turn says that driver's `who`, and ``other`` when none is known (a terminal, another harness, a
# task started from a shell), never "Claude or OpenCode", which is `any`'s word for the page.
def who(tool: str | None, other: str = "the driver") -> str:
    """The name of driver ``tool`` (store.caller_kind's or store.driver_of's `claude`, `opencode`),
    else ``other``."""
    d = driver_of(tool)
    return DRIVERS[d]["who"] if d != "any" else other

