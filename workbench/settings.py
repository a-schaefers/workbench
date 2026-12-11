"""The admin rows (2.0, #1279): every row the pane's Settings tab had, and the wb call each one
makes, in one table the chat server renders the web app's Settings from. A new setting touches only
this file.

A row is a JSON-safe dict: `key` (the pane's name), `group` (GROUPS), `label`, `kind` (KINDS), and
by kind: a `choice` its `value`, `choices` [{value, label, says, group?}] (`group`: an API model's provider,
or IN_USE, drawn as an <optgroup>) and `says` (the sentence for the
current value), with `other: true` where any model id goes (the role command checks it); a
`number` its `value` (a float, or None for off) and `unit` (`usd`); an `info` its
`text`; an `action` its `text` and its `choices`, which are buttons; a `note` one line for the group
(NO_PROVIDER or CATALOG_FAILED, OLDER_WB or wb's own reason), drawn in its place beside the group's other rows.
`more: true`, a row the page draws under its card's More (a role's GPU and API model and thinking);
`hidden: true`, a row the page doesn't draw while it can do nothing (`wb settings` still lists it); `fixed:
true`, a choice the page draws as its `says` alone (a role's GPU|API with no API provider); a choice's
`needs`, the row whose value it needs first (a role's API, its `api-<role>`: the page opens that row's
list under it instead of sending); `ask`, a row
that carries a problem or a request, which the page gives an "Ask <driver>" link filling the chat's box
(true: "Help me with Settings › <its card>: <its line>"; a string: that request); a note, or a row with
`help`, gets the link without it. `brief`, what a folded card's one-line summary says of the row ("" for
nothing; without it, a choice's `<label>: <its choice>`). A row may carry `help`: the note for Claude while the setting is on but can't work yet (probe not set up),
which apply() also returns when that value was just chosen; the chat server records it, and the
mod turns it into a [workbench] turn where Claude offers to help (#1279's addendum, the owner,
2026-11-24: "the terminal still offers to help").

Reads: `wb route --json` and `wb models --json` as children (the JSON the pane read), the small
files in-process through their own modules; kept ROWS_CACHE_S. Writes: the pane's wb command, as a
child of child_env() (none of chat.CLAUDE_VARS: CLAUDECODE, CLAUDE_PID, CLAUDE_CODE_SESSION_ID, OPENCODE_SESSION_ID, AI_AGENT, AGENT; WB_ACTOR=web), one at a
time, then the cache is dropped. The user's click on the web app is the yes, as a command they
type at their terminal is: the child isn't Claude, so `wb route` doesn't gate it, and no approval
file is written. It stamps a role change `by: "web"` (WB_ACTOR; CLAUDECODE, or an OpenCode driver's
session id, wins over it).

Claude writes through the same apply() (#1287, `wb settings set`, when the user asks for the change
in the conversation, their ask the yes: the owner, 2026-11-24, "We trust Claude"; #1720), with
by="claude": its child keeps Claude's environment, so a change `wb route` gates (where Asking first
asks about its topics) waits for the mod's dialog (route-ok.json), as `wb route` typed by Claude does. Each change
that went through is a row of settings-changes.jsonl (record()), `by` who made it.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

from . import __version__, chat, cli, console, context, driver, models, ocplugin, progress, routes, runs, savings, store, story, upstream

# display order. A card per role first (#1553, 2026-11-26): its
# GPU or API, then its GPU model, API model and thinking under More (`more`), where one role's
# settings were spread over three cards, its API model 2,000 px below its GPU|API choice
# `studio`: the Studio view's rows (studio.py; the UX panel's spec, 2026-12-02), which the web
# app's Settings skips and its own view draws: a group here so they share the one write path, the
# rev and settings-changes.jsonl
# `web`: the web app's own look, one choice for every device (#1719)
# `asking`: Asking first's card (#1720): the level, every topic, the rows that mirror a topic
# (ASK_MIRROR) and the paid limit (asking_rows)
# The order is the page's sections' (the owner, 2026-12-04: "settings is just a bunch of bubble
# windows with no sections … i cant find anything"; settings.ts's SECTIONS name them): Roles (each
# role's card, then `addrole`, Add a role's form behind the button after them), Every subagent (`setup`,
# its own section since the owner read it as a role, 2026-12-04), Models and spending (`shared`, `gpu`,
# `api`), Asking first, Studio and media (`media`: the default engines, which sat in the GPU card, and
# Studio's pointer), Deep workflows, Terminal, Experimental, then Web app, which the page's device cards end
# `console`: the Console (the owner, 2026-12-06: "like almost any serious dashboard app for a backend
# server"): the web app's server stopped, started, restarted, started at boot and updated, and the
# log's level (console_rows). The page draws it first (settings.ts's SECTIONS); here it is last, where
# the server's rows were, so the roles stay GROUPS' first three and `wb settings` opens with them
# `hidden`, the user's hidden list, a card of Every subagent's beside `setup` (2026-12-07); `sandboxes`, this
# machine's line on sandbox profiles, then a card per profile (its group PROFILE_GROUP + its name, sorted in
# here), then `addprofile`, Add a profile's form behind the Sandboxes section's button
GROUPS = (*routes.ROLES, "addrole", "setup", "hidden", "sandboxes", "addprofile", "shared", "gpu", "api", "asking",
          "media", "studio", "workflows", "terminal", "experimental", "web", "console")
# form: Add a role's fields, #1625; page, found, learned, choose: the studio's (studio_rows)
# asking: Asking first's card (#1720), its topics' lines written through it
KINDS = ("choice", "number", "info", "action", "note", "form", "page", "found", "learned", "choose", "asking")
ACTOR = "WB_ACTOR"  # env var; "web" stamps a role change by="web" (cli._route_apply)
ROWS_CACHE_S = 10  # the pane's ROLES_CACHE_MS
READ_TIMEOUT_S = 15  # wb route --json, wb models --json (the pane's 15 s)
WRITE_TIMEOUT_S = 60
# the Console's Check for updates (`wb update --check`): its fetch alone may take cli.FETCH_SECS,
# which was this child's whole limit, so a remote that did not answer had the child killed just
# before it could say so: the page read "took longer than 60 s" and nothing said a check was tried
# (the review, 2026-12-06). Past the fetch's limit, inside the mod's 120 s for a wb command
CHECK_TIMEOUT_S = cli.FETCH_SECS + 30
WB = Path(__file__).resolve().parent.parent / "bin" / "wb"  # the clone's launcher; tests swap it
CLASH = 3  # `wb studio page --set-file`'s exit when the page changed since --base: HTTP 409 with it now
IN_USE = "In use"  # an API row's first group: the role's own model, the other roles', those used (#1617)

OLDER_WB = "wb is older than this page: wb update"
NO_PROVIDER = "No API provider connected: /connect in OpenCode adds one; every role runs on the GPU."
# in NO_PROVIDER's place when OpenCode's catalog couldn't be read: /connect was no fix for a
# server that couldn't find OpenCode, whose keys were stored (#1342)
CATALOG_FAILED = "OpenCode's catalog couldn't be read, so no API provider shows: {why}"
# With no model discover() finds: a next step, where "No GPU model found (wb models)" left a first
# `wb start` to exit 3 with the page never saying why (the web app's review, 2026-11-26). {who}: the
# driver to ask, as GPU_ONLY's; the note's Ask link asks for the local one (NO_GPU_ASK)
NO_GPU = "No GPU model yet: pick an API model on a role's card, or ask {who} to set up a local one."
NO_GPU_ASK = "Help me set up a local model"
# With no API provider, the one line that stands for every API control (the roles' API choice, Agents,
# When the GPU is busy, the day cap), which the page then hides (`hidden`, `fixed`): six API controls
# came before the line saying there was no provider, on the GPU-only path (the web app's review,
# 2026-11-26). The rows stay, for `wb settings`. {who}: the driver to ask
GPU_ONLY = "Every role runs on your GPU. To add an API model: /connect in OpenCode, or ask {who}."

_WRITE = threading.Lock()  # one write at a time: two clicks never interleave their wb calls
_READ = threading.Lock()  # one read of the rows at a time: the others wait for it, then share it
_cache: dict | None = None  # {"at", "rows", "routes", "models"}

# The pane's choices, each (value, label, says): its *_STOPS tables, moved here
# Every role on (`agents`, the Agents switch, #1016): under the shared card's More, read as an override
# of every role's own Runs on (the owner, 2026-12-04: each role's GPU | API | Both is the choice now);
# its key and values as they were
AGENTS = [("both", "As each role says (default)", "Each role runs where its card says."),
          ("gpu", "GPU only", "Every role runs on its GPU model, and an API task already running stops before its "
           "next round. Each role keeps its own choice for when this is back."),
          ("api", "API only", "Every role runs on its API model; a role with none can't start."),
          # the fourth stop (2026-12-07): `wb route all solo`, an hour; routes.json's `use` stays the
          # stop it returns to, and the row reads `solo` while the pause stands (routes.solo)
          ("solo", "Orchestrator only", "Subagents pause for an hour: no task starts, rounds running now finish, "
           "and the orchestrator does the work itself. Then back to the stop before it.")]
BUSY = [("wait", "Wait (default)", "A task waits until the GPU is free."),
        ("api", "Use the role's API model", "A task whose role has an API model starts on it while "
         "the GPU is busy; a running task never moves.")]
# `{who}`, `{Who}` in a stop's label or says: the page's driver (_driver_key, filled by _named):
# every one said Claude to an OpenCode user too (the owner, 2026-12-02: "opencode is first class")
CODING = [("only", "Only when I say", "You tell {who} when to write code."),
          ("ask", "Ask me first", "{Who} asks before it makes a fix itself."),
          ("decide", "Let {who} decide (default)", "{Who} decides whether to guide the subagent or make a "
           "fix itself.")]
WORKFLOWS = [("off", "Off (default)", "{Who} runs one task at a time."),
             ("on", "On", "{Who} may split a request into tasks that run at once, each on its own role's model.")]
# The workflows group (#1278's S12): deepmode, a row per run not closed (runs.snapshot) with its
# Stop and its Summary (the morning's look at an overnight run), and the flows there are. A run row
# is no setting: neither is recorded as a change (record), and the web's Stop is said to the run's
# session as its own notice (runs.cmd_stop under WB_ACTOR=web)
RUN_STOP = ("stop", "Stop", "Stops the run. Finished work is kept, and the session that started it is told.")
RUN_SUMMARY = ("summary", "Summary", "Shows below what the run has returned so far.")
RUN_DETAIL_CHARS = 16_000  # the Summary's text past this is cut: wb run report <run> has it all
# key prefixes whose action changes no setting (record): a run's Stop or Summary, and Optimize's
# Measure now, a button logged "Optimize: off → start", from a value that never was (the web app's
# review, 2026-11-26)
# `console-` and `web-restart`: the Console's buttons (Stop, Start, Update, Check, Restart). A press
# is a line of the operator's log (console.py), never a row here, so the driver isn't told "the user
# changed Stop the web app from off to stop" of a web chat that just went away (2026-12-06)
NOT_RECORDED = ("run-", "mine-", "outbox", "console-", "web-restart")  # outbox: a Send or Drop, no setting
# the rows that are a button, pressed and never changed from a value: logged() records one with no
# `from` (only Optimize's is recorded: NOT_RECORDED has the Console's)
ACTIONS = ("optimize", "web-restart", "console-stop", "console-start", "console-update")
# Customize (#1463 P6): a row per card and flow of the user's own, in the workflows group: its
# mark (cards.shadow_mark), and for one that shadows a shipped one its Diff (wb card|flow diff,
# drawn under the row as a run's Summary is) and Reset (yours moved aside to .bak, never lost).
# An edit is Ask Claude's: the driver edits the file, as it would from the terminal; no editor here
MINE_DIFF = ("diff", "Diff", "What yours changed from the shipped one, shown below.")
MINE_RESET = ("reset", "Reset", "Uses the shipped one again; yours is kept beside it as a .bak file.")
FLOWS_SAY = "Ask for one by name, or put deepcode in a message with your request."
# which side a deep workflow's items run on (#1627): `wb workflows side <value>`, routes.run_side
DEEP_SIDES = [("roles", "As each role says (default)", "Each item runs on its role's own side, GPU or API."),
              ("gpu", "GPU only", "Every item runs on the GPU, on its role's GPU model or the router's pick."),
              ("api", "API only", "Every item runs on its role's API model, within the day cap; a role "
               "without one can't take part.")]
PROGRESS_OFF = ("off", "Off (default)", "{Who} isn't woken while a task runs long.")
THINK = [("off", "Off (default)", "Faster and cheaper; for tasks started after this."),
         ("on", "On", "Better on hard steps, slower and costs more; for tasks started after this.")]
# A role's thinking on the GPU too (2026-12-10): a GPU model costs no money, so its rows say slower
# (_think_side picks the set: the side the role's tasks run on, Both the two in one sentence)
THINK_GPU = [("off", "Off (default)", "Faster; for tasks started after this. A model that doesn't reason "
              "is unchanged."),
             ("on", "On", "Better on hard steps, slower; for tasks started after this. A model that doesn't "
              "reason is unchanged.")]
THINK_BOTH = [("off", "Off (default)", "Faster, and cheaper on its API model; for tasks started after this."),
              ("on", "On", "Better on hard steps, slower, and on its API model it costs more; for tasks "
               "started after this.")]
# a role's `thinking_review` (#1059), either side
REVIEW = [("off", "Off (default)", "An API task skips its own review round: {who} reviews its work."),
          ("on", "On", "An API task reviews its own change in one more round, thinking in that round only, "
           "before {who} sees it. It costs more; for tasks started after this.")]
REVIEW_GPU = [("off", "Off (default)", "A task's own review round, when its model learned to keep one, "
               "thinks as its coding rounds do."),
              ("on", "On", "A task reviews its own change in one more round, thinking in that round only, "
               "before {who} sees it. Slower; for tasks started after this.")]
REVIEW_BOTH = [("off", "Off (default)", "A task's own review round thinks as its coding rounds do; an API task "
                "skips it: {who} reviews its work."),
               ("on", "On", "A task reviews its own change in one more round, thinking in that round only, "
                "before {who} sees it. Slower, and on its API model it costs more; for tasks started after this.")]
SIZES = [("all", "Any size (default)", "For roles on Auto, the router may give it any task."),
         ("trivial", "Trivial only", "For roles on Auto, the router gives it trivial coding tasks only."),
         ("significant", "Complex only", "For roles on Auto, the router gives it complex coding tasks only.")]
# The web app's theme (#1719, the owner, 2026-12-03): chat.THEMES, `wb server theme <value>`, kept
# in chat.json for every device; the page switches at once, other open pages on their next state
THEME = [("opencode-dark", "OpenCode dark (default)", "The web app in OpenCode's own dark theme, on every device."),
         ("claude-light", "Claude light", "The web app in Claude's light colours, on every device."),
         ("claude-dark", "Claude dark", "The web app in Claude's dark colours, on every device.")]
# The web app's New chat (#1713): `wb server newchat on|off`, chat.json `new_chat`. Off by default: the
# plan's GPU-only guarantee, no web action starts a turn in a session no TUI shows without an
# explicit click; on, each conversation is still the user's click
NEWCHAT = [("off", "Off (default)", "Conversations start in a terminal, or from a connected agent you let start one."),
           ("on", "On", "New chat starts a conversation without a terminal, in a project and with an orchestrator "
            "agent you pick. Each turn costs what that orchestrator agent costs, outside the API day cap. You "
            "can open it in a terminal later.")]
# the decision model (#1722, decide.py): `wb decide <mode>`; its endpoint and model are the command's,
# not the row's. A row in the web group, drawn as any choice: the studio group is Studio's view, by key
DECIDE_SAYS = ("A small model ranks options (image takes, flow findings) before the orchestrator agent "
               "reads them, so it reads less.")
DECIDE = [("off", "Off (default)", DECIDE_SAYS),
          ("record", "Record only", "Asks the model and records its answer to measure it, without showing or "
           "changing anything. " + DECIDE_SAYS),
          ("suggest", "Suggest", "Shows its ranking: the top image take first, and findings it reads as "
           "duplicates or out of scope set aside by name. " + DECIDE_SAYS)]

# Prompts answered from the web (#1708, the threads plan's Authority; Claude Code's permissions too,
# #1712, on probe E1): `wb server answers on|off`, chat.json `answers`, off by default; drawn on either
# driver's path (Claude Code's is every install's)
ANSWERS = [("off", "Off (default)", "Permission prompts and OpenCode's questions are answered in the terminal; "
            "the chat says when one waits."),
           ("on", "On", "A permission prompt or an OpenCode question that waits two seconds also shows in the chat, "
            "with Allow once and Reject. The first answer, here or in the terminal, wins.")]
# Each turn's answer mirrored into the chat (#1706): `wb server mirror on|off`, chat.json `mirror`, off by default
MIRROR = [("off", "Off (default)", "The chat shows the orchestrator agent's replies to the chat and its answers "
           "to messages sent from here."),
          ("on", "On", "Every final answer in the terminal also shows here, folded and without a notification.")]
# Always on (#1748): `wb server boot on|off` (chat.json `boot`) and `wb server carry-on on|off` (chat.json
# `resume_after_restart`); Carry on drawn once a token dispatches (headless conversations) or either is on
# Always shown since 2026-12-04 (the owner), in plain words: what each choice starts it with
BOOT = [("off", "Off (default)", "The web app starts when you log in."),
        ("on", "On", "The web app starts with the computer, before anyone logs in.")]
# macOS's: launchd starts a user's agent only at login, so On there is a start at login that comes back
# whenever it stops (cli.boot_setup says to turn on automatic login): "before anyone logs in" was
# untrue on a Mac (the review, 2026-12-04)
BOOT_MACOS = [BOOT[0], ("on", "On", "The web app starts when you log in and comes back whenever it stops; "
                        "turn on automatic login for a start with the computer.")]
CARRY = [("off", "Off (default)", "A headless conversation cut off by a restart tells whoever started it, and "
          "continues at the next message."),
         ("on", "On", "A headless conversation cut off by a restart continues by itself once the web app is back.")]
# Claude live in tmux (#1748's PR 5): `wb server live on|off`, chat.json `claude_host`; drawn once a
# token dispatches to Claude Code with tmux found, or while it is on
LIVE = [("off", "Off (default)", "Claude's headless conversations run as claude -p: wb attach opens one in your "
         "terminal between turns, and anything not allowed is refused."),
        ("on", "On", "Where tmux is found, each runs in a tmux session of wb's: wb attach joins it mid-turn, and "
         "anything not allowed waits for your answer there.")]
# The web app's language (chat.LANGS, `wb server lang <value>`, chat.json `lang`): Auto, then English
# and each language a catalog is written for, each named in itself (never translated, lang_stops)
LANG_AUTO = ("auto", "Auto (default)", "Each device in its browser's language when there is a translation for it, else English.")
LANG_SAYS = "The web app in this language, on every device."
SPLASH = [("on", "On (default)", "The first /workbench of a session opens with a short animation; any "
           "key skips it."),
          ("off", "Off", "The Tasks page opens at once.")]
PROBE = [("off", "Off (default)", "Subagents read whole files."),
         ("on", "On (large files only)", f"A subagent may read one function of a file over "
          f"{context.PROBE_FILE_LINES:,} lines with probe, instead of the whole file.")]
MEDIA = [("image", "Image engine", "image"), ("speech", "Speech engine", "audio"),
         ("sfx", "Sound effects engine", "audio"), ("music", "Music engine", "audio"),
         ("video", "Video engine", "video")]  # one more generator kind (#1652)
_MEDIA_WORDS = {"image": "images", "speech": "speech", "sfx": "sound effects", "music": "music", "video": "video"}
LOWEST_SAID = "thinking at its lowest effort"  # runner.THINKING_LOWEST's opening (the mod's thinkStops: Couplings)

# The note for Claude when Agent code navigation is just turned on and probe isn't set up: the
# pane's PROBE_SETUP_NOTE (the user, 2026-11-20: "let Claude offer to help the user get it fully
# set up"), with wb's own line; the mod's [workbench] turn says who changed what before it
PROBE_HELP = (
    "Subagent code navigation (the probe experiment) is on, but it can't work yet. wb says: {said}\n"
    "{setup} probe (github.com/probelabs/probe) "
    "is a code-search command-line tool; the agents need its release binary, whose `probe --help` "
    "lists `symbols` (crates.io's probe-code 0.6.0 doesn't, though it reports the same version). "
    "Pick the asset for this OS and CPU from github.com/probelabs/probe/releases, put `probe` in a "
    "directory on the PATH you and wb run with (such as ~/.local/bin), then run `wb experiment "
    'probe` until it says "and working". Tasks started from then use it; running ones keep '
    "what they started with. If they would rather not, `wb experiment probe off`.")
# What the driver does about a row the user turned on that needs setting up (#1720, the nagcheck,
# 2026-12-03: it offered, then installed nothing without a second yes): sets it up and says so,
# unless Asking first asks about installs (Careful, or the user's "always ask" line)
SETUP_DO = "They turned it on: set it up now, and say what you did in one line."
SETUP_ASK = "Offer to set it up, and install nothing without their yes."


def setup_line() -> str:
    """SETUP_ASK when Asking first asks about `installs`, else SETUP_DO."""
    from . import studio  # studio imports more than the rows need at their import
    return SETUP_ASK if studio.asks("installs")[0] else SETUP_DO


def _probe_help(value, said: str) -> str | None:
    return PROBE_HELP.format(said=said, setup=setup_line()) if value == "on" and "not set up" in said else None


# The decision model's setup (#1722; the owner, 2026-12-03: "if enabled, provide a simple way to set
# up … offer to set that up for the person … turnkey similar to … other sliders in settings that are
# disabled by default"): PROBE_HELP's pattern, a note for the driver when Decision model is on (or its
# Runs on chosen) and decide.missing says it can't ask yet, by where it runs, delivered as an offer
# (offers' closing line, Asking first's: set it up and say so, or offer it where `installs` is asked). No model is named here: the
# driver researches the one that fits, as the first run picks a server's model.
DECIDE_HELP_HEAD = "The decision model is on ({mode}), but it can't ask yet. wb says: {said}\n"
DECIDE_HELP = {
    None: ("Nothing says where it runs. Offer one by what this machine has: {offer} On their yes, `wb decide "
           "via <where>`, then `wb settings help decide` gives that one's steps."),
    "gpu": ("This GPU ({room}): research today the current best open decision model that fits it and that "
            "Ollama (or a local server the user already runs: `wb scout` lists them) serves on its decision "
            "endpoint, `/v1/systemone` (`{{model, state, questions}}` → calibrated answers). Name it in one line: "
            "the model, its download size and the server; then pull it through the server's own pull "
            "in the background (Ollama: `ollama pull <model>`; no server yet: reference/models.md, A local "
            "server in one yes), then `wb decide {mode} --url <the server's root on 127.0.0.1> --model <its "
            "name> --images ollama` and `wb decide`, which says reachable. If no "
            "local decision model fits, say so and offer Jev (hosted) or Tureen instead (`wb decide via jev|tureen`)."),
    "jev": ("Jev runs on TypeSafe's hosted API: the text and images it ranks go to TypeSafe; say so plainly. "
            "Read TypeSafe's docs today (docs.typesafe.ai, its System One page) for the endpoint URL and the "
            "model id, never from memory. The key never passes through you or the page: give the user one "
            "line for their own terminal (never your Bash or `!`): `opencode auth login` (its Other choice, a "
            "provider id such as `typesafe`, the key typed there) `&& wb decide hosted on && wb decide {mode} "
            "--url <the URL> --model <the id> --provider typesafe`. hosted, the url and the provider are theirs "
            "alone: wb refuses them from you. Then `wb decide`, which says reachable and hosted on."),
    "tureen": ("`wb decide {mode} --command \"tureen decide\"`, then `wb decide`, which says on PATH; tureen picks "
               "its own host and model (`tureen decide --help`)."),
    "url": ("Ask the user for the server's URL, the one question this can't do without, and the model's "
            "name there if the server doesn't list it. On this machine: `wb decide {mode} --url <URL> --model "
            "<name>` (`--images media` for OneJev's `qev serve`), then `wb decide`. Off this machine it sends "
            "text there: the user runs `wb decide hosted on && wb decide {mode} --url <URL> --model <name>` at "
            "their own terminal."),
}


def _decide_help(value=None, said: str = "", found: tuple | None = None) -> str | None:
    """The setup note for the decision model as decide.json stands now, None when it can ask (or is
    off, or can't be read): HELP's for both its rows, whatever the value just chosen. ``found``,
    decide.offered()'s answer when the caller has read it (one hardware read a page)."""
    from . import decide
    try:
        cfg = decide.config()
    except decide.DecideError:
        return None
    if not (why := decide.missing(cfg)):
        return None
    mode = cfg.get("mode", "off")
    v = cfg.get("via")
    shown, no_gpu = found or decide.offered()
    if v is None:
        here = [f"{decide.VIA_WORDS[x]}" for x in ("gpu", "tureen") if x in shown]
        offer = ((f"offered here: {' and '.join(here)}; offer the first (This GPU: a local model, nothing leaves "
                  "the machine). " if here else "neither This GPU nor Tureen is offered here, so ask the one "
                  "question: Jev (TypeSafe, hosted: the text goes to TypeSafe) or another server's URL. ")
                 + (f"This GPU isn't offered: {no_gpu}." if no_gpu else ""))
        body = DECIDE_HELP[None].format(offer=offer)
    else:
        room = "" if v != "gpu" else _gpu_words()
        body = DECIDE_HELP[v].format(mode=mode, room=room)
    return DECIDE_HELP_HEAD.format(mode=mode, said=said or why) + body


def _gpu_words() -> str:
    from . import hardware, models
    try:
        have = models.budget_devices()[0]
    except Exception:  # noqa: BLE001 — words only: gpu_room said why it is offered
        have = None
    return f"{hardware.size(have)} for models" if have else "its memory unknown"


# key -> (value, wb's line) -> the note for Claude, or None: a setting whose chosen value can need
# Claude's help to work names it here
HELP = {"probe": _probe_help, "decide": _decide_help, "decide-via": _decide_help}
# Rows that carry one note, offered as one setting: only the newest change's offer is made (the #1722
# review: Decision model and its Runs on changed before the driver read were two near-identical turns)
OFFER_AS = {"decide-via": "decide"}


def help_now(key: str) -> str | None:
    """The note HELP gives ``key`` as it stands now (its value and wb's line for it now), else None:
    an offer older than OFFER_MAX_AGE_S is made only while this still says one (#1557's review,
    2026-11-26: a help row days old was offered after probe was set up outside the offer, an untrue offer that started a paid turn). `wb settings help` prints it for
    the mod. A key added to HELP needs its own case here, or its old offers are never made."""
    try:
        if key == "probe":
            return _probe_row().get("help")
        if key in ("decide", "decide-via"):
            return _decide_help()
    except (chat.ConfigError, OSError, ValueError):
        return None
    return None


BY = ("web", "claude")  # apply()'s writers: the web app's click, Claude's `wb settings set`

# Each row's label, as the web app shows it and settings-changes.jsonl records it: the fixed ones
# here, a role's from routes.LABELS (label_of), a model's tasks row from its id
LABELS = {"agents": "Every role on", "busy": "When the GPU is busy", "driver": "Orchestrator model", "coding": cli.CODING_LABEL,
          "add-role": "Add a role",
          "workflows": "Dynamic workflows", "deep-side": "Deep workflows run on", "cap": "API day cap", "progress": "Progress checks",
          "splash": "Opening animation", "probe": "Subagent code navigation", "theme": "Theme", "lang": "Language", "newchat": "New chat",
          "web-answers": "Answer prompts here",
          "web-mirror": "Show the terminal's answers here",
          "web-boot": "Start at boot", "web-carry-on": "Carry on after a restart",
          "web-live": "Live Claude conversations", "web-restart": "Restart the web app",
          # the Console's (2026-12-06): Restart and Start at boot above, moved there under their keys
          "console-stop": "Stop the web app", "console-start": "Start the web app",
          "console-update": "Update Workbench", "log-level": "Log level",
          "optimize": "Optimize", "upstream": "Posting to GitHub", "outbox": "Waiting to post",
          "tool-updates": "Keep tools up to date", "decide": "Decision model",
          "decide-via": "Decision model runs on",
          # the studio's settings (studio.py): the user's page, the paid limit and Asking first (#1720)
          "studio.page": "How you work", "studio.limit": "Ask before paid media over", "studio.level": "Asking first",
          # Sandboxes and the hidden list (2026-12-07): `hidden` is the list's key in settings-changes.jsonl
          "add-profile": "Add a profile", "sandbox-net": "This machine", "sandbox-ready": "Opening one", "hidden": "Hidden from agents",
          "hide-add": "Hide a path"}
# a sandbox profile's rows, by their key's head (`pmodel-mail`), and the one key its change is logged under
# (`profile-mail`, its state row's): the profile's name follows the head
PROFILE_LABELS = {"profile": "Sandbox profile {}", "pabout": "{} description", "pmodel": "{} model",
                  "pprivate": "{} holds your data", "prole": "{} role", "pcards": "{} cards", "pserver": "{} server",
                  "premove": "Remove {}"}
# Posting to GitHub's stops, upstream.STOPS' but Automatic's, which named a bare "orchestrator" and
# `wb upstream` (the unslop judge, 2026-12-04): the driver by name, and the repos without the command
UPSTREAM_AUTO = ("{who} posts issues, comments and pull requests to GitHub without asking, for Workbench and for "
                 "the repos you've had it track.")
UPSTREAM_STOPS = [(v, lab, UPSTREAM_AUTO if v == "auto" else says) for v, lab, says in upstream.STOPS]
ROLE_LABELS = {"role": "{}", "gpu": "{} GPU model", "api": "{} API model", "think": "{} thinking",
               "review": "{} self-review thinking", "fallback": "{} fallback"}
# a role's Used for, Skills and skill upload rows (#1652): read and written apart from ROLE_LABELS'
# (current() reads them through routes.used_for and skills_of, not the row's model keys)
DESCRIBE_LABELS = {"usedfor": "{} used for", "skills": "{} skills", "skillup": "{} skill upload",
                   "gen": "{} generator", "does": "{} does"}
SKILL_UPLOAD_MAX = 64_000  # a SKILL.md's characters, the web app's upload: a skill is instructions, not data


def label_of(key: str) -> str:
    """Row ``key``'s label (a model's tasks row by its id: the web app's names it by its label)."""
    head, _, rest = key.partition("-")
    if key in LABELS:
        return LABELS[key]
    if head in ROLE_LABELS and rest in routes.LABELS:
        return ROLE_LABELS[head].format(routes.LABELS[rest])
    if head in ROLE_LABELS and rest in routes.all_roles():  # the user's own, by its label (#1625)
        return ROLE_LABELS[head].format(routes.label(rest))
    if head in DESCRIBE_LABELS and rest in routes.all_roles():
        return DESCRIBE_LABELS[head].format(routes.label(rest))
    if head == "remove" and rest in routes.all_roles():
        return f"Remove {routes.label(rest)}"
    if head == "undo":  # a learned change's undo (#1733): its role may be gone once undone
        return f"Undo {routes.label(rest) if rest in routes.all_roles() else rest}'s learned change"
    if head == "follow" and rest in routes.WORKFLOW_LABELS:  # #1652
        return f"{routes.WORKFLOW_LABELS[rest]}'s model"
    if head == "size":
        return f"{rest} tasks"
    if head == "args":
        return f"{rest} server options"
    if head == "media":
        return next((lab for kind, lab, _ in MEDIA if kind == rest), key)
    if head == "ocskill":
        return f"Skill {rest}"
    if head in PROFILE_LABELS and rest:
        return PROFILE_LABELS[head].format(rest)
    if head == "unhide" and rest:  # a hidden-list entry's row: the path, as the list has it
        return rest
    if key.startswith(STUDIO_ASK):  # a topic's line in How you work's Asking section (#1720), by its words' head
        return f"Asking first: {_ask_about(key.removeprefix(STUDIO_ASK)).split(':')[0]}"
    if head == "mine" and rest.partition("-")[0] in ("card", "flow"):
        kind, _, name = rest.partition("-")
        return f"{kind.title()} {name}"
    return key


def child_env(by: str = "web", via: str | None = None) -> dict[str, str]:
    """The environment of every wb the server runs: never Claude's (a server started under Claude
    Code carries CLAUDECODE=1, and wb would then gate the user's own click), marked as the web's.
    by="claude" (`wb settings set`): the caller's own, unmarked, so wb gates it as it gates Claude.
    ``via``: a delegate's change (#1724), WB_ACTOR `web:<name>`, so its logged row names it."""
    if by == "claude":
        return {k: v for k, v in os.environ.items() if k != ACTOR}
    env = {k: v for k, v in os.environ.items() if k not in chat.CLAUDE_VARS}  # what chat.start scrubs
    env[ACTOR] = f"web:{via}" if via and chat.AGENT_NAME.fullmatch(via) else "web"
    return env


def _call(argv: list[str], timeout: float, by: str = "web", via: str | None = None) -> tuple[int | None, str, str]:
    """wb ARGV as a child of child_env(by, via): (exit code, stdout, stderr); a timeout or a launch
    failure is None, its reason in stderr.
    In the operator's log (console.py): each child at VERBOSE, its words through console.argv, its
    exit status and milliseconds, never what it printed (a child that ended says its own record,
    refusal included). One that timed out or could not start is a NORMAL line here: it was killed
    before its record, so a Check cut at the limit left no line anywhere (the review, 2026-12-06)."""
    who = (f"web:{via}" if via and chat.AGENT_NAME.fullmatch(via) else "web") if by == "web" else actor()
    began = cli._STOPWATCH()  # the clock as it was at import: a test's patched time.monotonic is never asked
    try:
        p = subprocess.run([sys.executable, "-X", "utf8", str(WB), *argv], env=child_env(by, via),
                           capture_output=True, text=True, errors="replace", timeout=timeout,
                           stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        console.say("settings", "wb child timed out: killed", cmd=console.argv(["wb", *argv]), after_s=f"{timeout:g}", by=who)
        return None, "", f"wb {argv[0]} took longer than {timeout:g} s"
    except OSError as e:
        console.say("settings", "wb child could not start", cmd=console.argv(["wb", *argv]), why=console.err(e), by=who)
        return None, "", f"wb couldn't run: {e}"
    console.detail("settings", console.argv(["wb", *argv]), exit=p.returncode,
                   ms=round((cli._STOPWATCH() - began) * 1000), by=who)
    return p.returncode, p.stdout, p.stderr


def _run(argv: list[str], timeout: float, by: str = "web") -> tuple[bool, str, str]:
    """_call's (ok, stdout, stderr)."""
    code, out, err = _call(argv, timeout, by)
    return code == 0, out, err


def _last(text: str) -> str:
    return next((ln.strip() for ln in reversed(text.splitlines()) if ln.strip()), "")


def _read_json(argv: list[str]) -> tuple[dict | None, str]:
    """A `--json` read: (the document, "") or (None, why): wb's own line, or OLDER_WB for a wb
    without the flag (the pane's rolesRead)."""
    ok, out, err = _run(argv, READ_TIMEOUT_S)
    if ok:
        try:
            doc = json.loads(out)
            if isinstance(doc, dict):
                return doc, ""
        except ValueError:
            pass
        return None, OLDER_WB
    said = _last(err) or _last(out)
    return None, OLDER_WB if not said or "invalid choice" in said or "unrecognized arguments" in said else said


def _choice(key, group, label, stops, value, **extra) -> dict:
    # a stop is (value, label, says) or (value, label, says, group): an API model's provider, which
    # the page draws as the select's <optgroup> (#1617)
    choices = [{"value": v, "label": lab, "says": says, **({"group": g[0]} if g else {})} for v, lab, says, *g in stops]
    chosen = next((c for c in choices if c["value"] == value), choices[-1] if choices else None)
    return {"key": key, "group": group, "label": label, "kind": "choice", "value": value,
            "choices": choices, "says": chosen["says"] if chosen else "", "other": False, **extra}


def _info(key, group, label, text) -> dict:
    return {"key": key, "group": group, "label": label, "kind": "info", "text": text}


def _note(key, group, text) -> dict:
    return {"key": key, "group": group, "label": "", "kind": "note", "text": text}


def _number(key, group, label, value, unit, says) -> dict:
    return {"key": key, "group": group, "label": label, "kind": "number", "value": value, "unit": unit,
            "says": says}


def _window(n, label: str = "") -> str:
    """` (32K)` for a context window of ``n`` tokens; "" when ``label`` already ends with it: a GPU
    model named "… (Ollama) (40K)" read "(40K) (40K)" (the unslop pass, 2026-12-04)."""
    w = f" ({round(n / 1024)}K)" if isinstance(n, (int, float)) and not isinstance(n, bool) and n > 0 else ""
    return "" if w and label.endswith(w) else w


def _money(x, basis) -> str:
    """meter.money as the page says it: "under $0.01" where it writes `≈<$0.01` (the unslop rules,
    2026-12-04: one format, never a sign stacked on a sign)."""
    m = savings.money(x, basis)
    return "under " + m.lstrip("≈<") if "<" in m else m


def _role_stops(label: str, api: str | None, name: str | None, no_gpu: bool = False,
                provider: str | None = None) -> list:
    """A role's Runs on: GPU | API | Both (the owner, 2026-12-04: "it should be a choice one or the
    other … if both is selected … gpu is the preferred and api the fallback"); ``no_gpu``:
    discover() finds no model, so a task on the GPU can't start. The API side names its provider in
    its sentence, the model's name being its picker's, below it (the unslop pass, 2026-12-04)."""
    where = provider or (api.split("/", 1)[0] if api else "")
    gpu = "The GPU has no model yet: its tasks can't start." if no_gpu else "Runs on this machine's GPU: your code stays here."
    return [("gpu", "GPU", gpu),
            ("api", "API", f"Runs through the API: your code goes to {where}." if api else "Pick its API model."),
            ("both", "Both", f"Runs on this machine's GPU; while the GPU is busy, a new task starts on its API model "
                             f"instead, and your code goes to {where}." if api else "Pick its API model.")]


SUBSCRIPTION = "your Claude subscription (Claude Code)"  # the group and label of claude-code/<id> (#1895)


def _sandbox_roles() -> set[str]:
    """The user's own roles a sandbox profile runs on (profiles.listed), whose API picker offers the
    Claude Code subscription (#1895: it runs a profile's turns alone and refuses a coding task, so
    never wb's own roles, which every coding task runs on; the browse profile runs on significant).
    None readable: empty, and the pickers are as before."""
    from . import profiles
    try:
        return {p.role for p in profiles.listed() if p.role and p.role not in routes.ROLES}
    except Exception:  # noqa: BLE001 a profile's read: the roles' cards are drawn all the same
        return set()


def _gpu_stops(label: str, gpu: list, pinned: str) -> list:
    out = [("auto", "Auto (default)", "The router picks the GPU model for each task.")]
    for g in gpu:
        cards = f" · GPU {'+'.join(map(str, g['cards']))}" if g.get("cards") else ""
        name = g.get("label") or g["id"]
        # "this role", not its name: the card's title says it (the unslop judge, 2026-12-04)
        out.append((g["id"], f"{name}{_window(g.get('window'), name)}{cards}",
                    "Every task of this role runs on this model."))
    if pinned != routes.AUTO and not any(g["id"] == pinned for g in gpu):
        out.append((pinned, f"{pinned} (not found)",
                    "Its tasks can't start until this model is found again or you pick another."))
    return out


def _api_stops(label: str, m: dict | None, current: str, others: list[str], subscription: bool = False) -> list:
    """Every API model of `wb models --json`'s `api`, each (value, label, says, group): the role's own
    model, the other roles' and those used before first (IN_USE), then one group per provider, by
    its name, its models by name; any other id goes (`other`). A cap of 12 cut the rest (#1617,
    2026-11-27): with 111 models Anthropic's 18 filled the list, and DeepInfra's others and every
    xAI model never showed. ``subscription``: a role a sandbox profile runs on (#1895) also offers
    each Anthropic model of the catalog as `claude-code/<its id>`, the user's Claude subscription
    through Claude Code, while `claude` is installed; a claude-code id reads as one wherever it is."""
    from . import claude_code
    listed = {x["id"]: x for x in (m or {}).get("api") or [] if isinstance(x, dict) and x.get("id")}
    subs = {}
    for x in listed.values():
        name = x["id"].split("/", 1)[1] if "/" in x["id"] else ""
        if x.get("provider") == "anthropic" and claude_code.is_id(claude_code.PREFIX + name):
            subs[claude_code.PREFIX + name] = x.get("name") or name

    def who(x: dict) -> str:
        return str(x.get("provider_name") or x.get("provider") or x["id"].split("/", 1)[0])

    def line(mid: str, group: str) -> tuple:
        x = listed.get(mid)
        if claude_code.is_id(mid):
            why = claude_code.missing()
            return (mid, f"{subs.get(mid) or mid[len(claude_code.PREFIX):]} · {SUBSCRIPTION}",
                    "Sandboxed agents only: on your Claude subscription, through Claude Code. "
                    + (f"It can't run yet: {why}." if why else "Nothing goes on the API day cap."),
                    group)
        if not x:
            return mid, mid, "On API, this role runs on this model.", group
        p = x.get("price") or {}
        price = f" · ${p['input']}/${p['output']} per M" \
            if all(isinstance(p.get(k), (int, float)) for k in ("input", "output")) else ""
        free = f" · {(m or {}).get('free_line') or 'free'}" if x.get("free") else ""
        return (mid, f"{x.get('name') or mid} · {who(x)}{_window(x.get('window'))}{price}{free}",
                f"On API, your code goes to {who(x)}.", group)  # the role's name is its card's title
    ids: list[str] = []
    for mid in [current, *others, *[u for u in (m or {}).get("used") or [] if u in listed]]:
        if mid and mid not in ids:
            ids.append(mid)
    rest = sorted((x for x in listed.values() if x["id"] not in ids),
                  key=lambda x: (who(x).casefold(), str(x.get("name") or x["id"]).casefold(), x["id"]))
    offered = [mid for mid in sorted(subs, key=lambda k: subs[k].casefold())
               if mid not in ids] if subscription and claude_code.program() else []
    return [line(mid, IN_USE) for mid in ids] + [line(mid, SUBSCRIPTION) for mid in offered] + \
        [line(x["id"], who(x)) for x in rest]


def _think_side(row: dict, runs: str, use: str | None) -> str:
    """The side a role's thinking rows speak for: Every role on's (the Agents switch), else its Runs
    on (gpu, api or both); a role with no API model runs on the GPU whatever it says."""
    side = use if use in ("gpu", "api") else runs
    return side if row.get("api") else "gpu"


def _think_stops(row: dict, side: str = "api") -> list:
    """The pane's thinkStops: each choice a model can't keep says what it does instead (#1263);
    on the GPU alone THINK_GPU, which no API model's quirks reach."""
    if side == "gpu":
        return THINK_GPU
    base = THINK_BOTH if side == "both" else THINK
    row = {**row, "thinking_review": "off"}  # the coding rounds' thinking alone: its own row says the review's
    off = routes.thinking_said({**row, "thinking": "off"})
    on = routes.thinking_said({**row, "thinking": "on"})
    off_why = ("This model can't turn thinking off, but its lowest effort is still cheaper than On; for "
               "tasks started after this." if off.startswith(LOWEST_SAID) else
               "This model can't turn thinking off, so it isn't cheaper; for tasks started after this.")
    return [base[0] if off.startswith("thinking off") else ("off", f"Off (default): {off}", off_why),
            ("on", f"On: {on}", "This model doesn't reason, so this changes nothing; for tasks started "
             "after this.") if on.startswith("thinking off") else base[1]]


def _cap_row(r: dict, quiet: dict) -> dict:
    """The API day cap: a number of dollars, or off (`wb route cap off`) at any time, even with
    roles on API (#1624, the owner, 2026-11-27: "what if i was rich and didnt care?"). In the API
    card, beside the providers: in Agents and roles it went unfound."""
    cap, spent = r.get("day_usd"), _spent_today(r)
    so_far = f" Spent today: {spent}." if spent else ""
    says = (f"API tasks stop for the day at {routes.money(cap)}.{so_far}" if cap is not None else
            f"Off: API tasks have no daily limit.{so_far}" if r.get("no_cap") else
            f"None yet: the first API role sets ${routes.DAY_USD_SUGGEST}, which you can change or turn off.")
    return {**_number("cap", "api", LABELS["cap"], float(cap) if cap is not None else None, "usd", says), **quiet}


def _spend_brief(r: dict) -> str:
    """Today's API spend for the API card's summary: `today ≈$0.07 of $5`."""
    s = r.get("spend_today") or {}
    cap = r.get("day_usd")
    return f"today {_money(s.get('usd') or 0, s.get('prices') or 'catalog')}" + \
        (f" of {routes.money(cap)}" if cap is not None else "")


def _spent_today(r: dict) -> str | None:
    """Today's API spend, the ledger's (`wb route --json`'s `spend_today`), as the cap row's note
    says it (`≈$0.12`), or None while it says nothing: no role on API and nothing spent. Its own
    "Spend today" row sat 3.4k px down the page from the cap it is checked against (#1339's UX
    review, 2026-11-26); the Stats view's Now says it too, and the API card's folded line
    (`_spend_brief`, on its Connected row)."""
    s = r.get("spend_today") or {}
    total = s.get("usd") if isinstance(s.get("usd"), (int, float)) else 0
    on_api = isinstance(r.get("roles"), dict) and any(
        (r.get("use") if r.get("use") in ("gpu", "api") else (row or {}).get("via")) == "api"
        for row in r["roles"].values() if isinstance(row, dict))  # routes.effective_via
    if not total and not on_api:
        return None
    # the `≈` alone says the basis: a "(catalog prices)" note after it said it twice (#1322)
    return _money(total, s.get("prices") or "catalog")


# a provider whose key runs tasks, said by its name alone (the unslop judge, 2026-12-04): "(key
# stored)", "(key from $XAI_API_KEY)" and Zen's "(no key: its free models need none; /connect in
# OpenCode adds one for the rest)" were how, not whether; only a provider that can't run says why
RUNS_KEYS = ("stored", "ollama", "copilot")
ZEN_FREE = "free models only"


def _runs(p: dict) -> bool:
    return p.get("key") in RUNS_KEYS or p.get("runs") is True


def _zen_free(pid: str, p: dict) -> bool:
    return pid == models.ZEN and p.get("key") == "none" and not str(p.get("why") or "").startswith("can't")


def _connected_line(r: dict) -> str:
    provs = {k: p for k, p in (r.get("providers") or {}).items() if isinstance(p, dict)}
    return "Connected: " + " · ".join(
        str(p.get("name")) if _runs(p) else f"{p.get('name')} ({ZEN_FREE})" if _zen_free(k, p)
        else f"{p.get('name')} ({p.get('why') or p.get('key')})" for k, p in provs.items())


def _progress_stops(after) -> list:
    if not after:
        return [PROGRESS_OFF, ("on", "On", "A task that runs past its usual length gets a check with one "
                               "recommendation, which wakes {who}; again at twice and four times that length.")]
    return [PROGRESS_OFF, ("on", f"On, after {after:g} min",
                           f"A task past {after:g} min of active work gets a check and one recommendation, waking {{who}}.")]


def _decide_rows() -> list[dict]:
    """Decision model (#1722): its mode, and where it runs (decide-via); a decide.json that can't be
    read says why, as a note. Suggest reads "(recommended)" while decide.RECOMMENDED holds a reason,
    as probe's On does; on but unable to ask, the chosen stop says "not set up" and the row carries
    the setup note (`help`: the page's Ask, the driver's offer), as probe's does."""
    from . import decide
    try:
        cfg = decide.config()
    except decide.DecideError as e:
        return [_note("decide-why", "experimental", f"{LABELS['decide']} can't be read: {e}")]
    value = cfg.get("mode", "off")
    who = story.DRIVERS[_driver_key()]["who"]
    why = decide.missing(cfg)
    stops = []
    for v, lab, says in DECIDE:
        if v == "suggest" and decide.RECOMMENDED:
            lab, says = f"{lab} (recommended)", says + " Recommended: " + "; ".join(
                f"{k}: {r}" for k, r in decide.RECOMMENDED.items()) + "."
        if v == value != "off" and why:
            lab, says = f"{lab}, not set up", f"Not set up yet: pick where it runs, below, and {who} sets it up."
        stops.append((v, lab, says))
    row = _choice("decide", "experimental", LABELS["decide"], stops, value)
    shown, no_gpu = found = decide.offered()
    help = _decide_help(found=found)  # Runs on's Ask alone: one note, never two buttons for it (the review)
    where = decide.via(cfg)
    if where and where not in shown:
        shown = [x for x in decide.VIAS if x in shown or x == where]  # the one set stays, offered or not
    tail = f" This GPU isn't offered: {no_gpu}." if no_gpu else ""
    via_says = {"gpu": f"A small open decision model on this GPU: nothing leaves the machine; {who} picks one that fits.",
                "jev": "TypeSafe's hosted decision model: the text and images it ranks go to TypeSafe. You store its "
                       "key in your own terminal; it never passes through the page.",
                "tureen": "Your tureen decide asks for it, on the host and model tureen is set to.",
                "url": f"A decision server of yours: {who} asks for its URL."}
    vrow = _choice("decide-via", "experimental", LABELS["decide-via"],
                   [(x, decide.VIA_WORDS[x], via_says[x] + tail) for x in shown], where)
    if where is None:
        vrow["says"] = f"Pick one, and {who} sets it up when the decision model is on." + tail
    if value != "off" and help:
        vrow["help"] = help
    return [row, vrow]


def _named(stops: list, who: str) -> list:
    """``stops`` with `{who}` filled in each label and says (CODING's and the rest)."""
    return [(v, story.fill(label, {"who": who}), story.fill(says, {"who": who})) for v, label, says in stops]


# The driver row (#1316): the standing default routes.json's `driver` holds, which the OpenCode
# plugin's /workbench applies to its session; each session's own /models is the default. Claude
# Code's driver is Claude Code: the row reads so where the OpenCode plugin isn't installed.
DRIVER_SESSION = (routes.DRIVER_SESSION, "Each session's own (default)",
                  "In OpenCode, each session's orchestrator agent runs on the model picked in its /models. "
                  "Under Claude Code, the orchestrator agent is Claude.")
DRIVER_CLAUDE = (f"{driver.CLAUDE_CODE}: Claude has the final say. Workbench inside OpenCode lets you "
                 "pick the driver from its /models.")


def _opencode_path() -> bool:
    """Whether the OpenCode plugin is installed (ocplugin.installs): the OpenCode path, whose
    driver the user picks. A config that can't be read counts as not: the row then only reads."""
    try:
        return any(f["kind"] != "off" for f in ocplugin.installs())
    except (RuntimeError, OSError):
        return False


def _driver_row(r: dict, m: dict | None) -> dict:
    """The Driver row: an `other` choice (any OpenCode id, `#variant` allowed) of each session's
    own, the GPU models, then API models as the API rows list them; else, without the OpenCode
    plugin, an info row reading Claude Code (fixed)."""
    if not _opencode_path():  # the page shows the line only under OpenCode, where it is a choice
        return {**_info("driver", "shared", LABELS["driver"], DRIVER_CLAUDE), "hidden": True}
    pin = r.get("driver") or routes.DRIVER_SESSION
    stops = [DRIVER_SESSION]
    for g in (m or {}).get("gpu") or []:
        name = g.get("label") or g["id"]
        stops.append((g["id"], f"{name}{_window(g.get('window'), name)} · GPU",
                      f"/workbench in OpenCode switches the session to {name}, on this machine's GPU.", "GPU"))
    api = {x["id"]: x for x in (m or {}).get("api") or [] if isinstance(x, dict) and x.get("id")}
    # its own pin and the roles' API models lead its In use group, as on the roles' rows: with
    # every catalog model listed a pin sank into its provider's group, and wb settings lost its
    # `*` line (#1617's review, 2026-11-27)
    own = pin if pin != routes.DRIVER_SESSION and pin not in {s[0] for s in stops} else ""
    roles_api = [x.get("api") for x in (r.get("roles") or {}).values()  # the user's own too (#1625)
                 if isinstance(x, dict) and x.get("api")]
    for mid, label, _, group in _api_stops("The driver", m, own, roles_api):
        x = api.get(mid) or {}
        who = x.get("provider_name") or x.get("provider") or mid.split("/", 1)[0]
        stops.append((mid, label, f"/workbench in OpenCode switches the session to {x.get('name') or mid}; "
                                  f"the conversation, your code in it, goes to {who}.", group))
    if pin not in {s[0] for s in stops}:
        stops.append((pin, pin, f"/workbench in OpenCode switches the session to {pin}."))
    return _choice("driver", "shared", LABELS["driver"], stops, pin, other=True)


def _probe_row() -> dict:
    """Agent code navigation, as wb says it now (`wb experiment probe`'s line): working, with
    probe's version, or on but not set up, which carries the help note."""
    mode = context.experiments().get("probe", "off")
    line = next((ln for ln in cli.experiment_lines() if ln.startswith("probe:")), "")
    recommended = "on is recommended" in line
    stops = []
    for v, lab, says in PROBE:
        named = f"{lab} (recommended)" if v == "on" and recommended else lab
        if v == mode == "on" and "not set up" in line:
            named, says = f"{named}, not set up", ("probe isn't installed, so nothing changes yet: "
                                                   f"{story.DRIVERS[_driver_key()]['who']} can set it up.")
        elif v == mode == "on" and "and working" in line:
            found = line.split("and working (", 1)[1].split(")", 1)[0] if "and working (" in line else ""
            named, says = f"{named}, working", says.replace("with probe", f"with probe ({found})" if found else "with probe")
        stops.append((v, named, says))
    row = _choice("probe", "experimental", LABELS["probe"], stops, mode)
    if help := _probe_help(mode, line):
        row["help"] = help
    return row


def _media_rows(m: dict | None) -> list[dict]:
    """Studio and media's default engine rows: each kind with any engine to choose, the user's own
    first, then each online service's models under its service with its price (the page's filter past
    a few, as a role's Engine picker lists them). The owner (2026-12-04) saw only a card pointing to
    Studio: a kind needed two engines of the user's own, and a service's models were left out unless one
    was the default. The services review's rule stands (2026-12-04): the value is the kind's real
    default (images.default_name, audio.default_of: a named one, else the first of the user's own), and
    a kind with none, only services' models and none named, says "None set" with nothing chosen,
    never a paid model shown as the default."""
    out = []
    for kind, label, cmd in MEDIA:
        k = ((m or {}).get("media") or {}).get(kind) or {}
        engines = [e for e in k.get("engines") or [] if isinstance(e, dict) and isinstance(e.get("name"), str)]
        if not engines:
            continue
        names = [e["name"] for e in engines]
        default = k.get("default") if k.get("default") in names else None
        own = [e for e in engines if not e.get("service")]
        svc = [e for e in engines if e.get("service")]
        order = list(dict.fromkeys(str(e["service"]) for e in svc))  # each service's models together
        # by its label and marks as a role's Engine row has it (_engine_label): "vidlab-grok · off this GPU"
        # here was "Grok Imagine (VidLab) · online" there, one engine with two names (the UX review,
        # 2026-12-04); "off this GPU" only for a local engine on another GPU
        stops = [(e["name"], _engine_label(e) if e.get("service")
                  else f"{_engine_name(e)}{_engine_mark(e) or ('' if e.get('gpu') else ' · off this GPU')}",
                  f"{_engine_name(e)} makes {_MEDIA_WORDS[kind]} unless a request names another engine.",
                  *([str(e.get("service_label") or e["service"])] if e.get("service") else []))
                 for e in own + sorted(svc, key=lambda e: order.index(str(e["service"])))]
        row = _choice(f"media-{kind}", "media", label, stops, default)
        services = {e["name"]: str(e["service"]) for e in svc}
        for ch in row["choices"]:
            if ch["value"] in services:
                ch["service"] = services[ch["value"]]
        if default is None:
            row.update(none="None set", says=f"None set: a request names the engine that makes {_MEDIA_WORDS[kind]}.")
        out.append(row)
    return out


def _studio_pointer(m: dict | None) -> dict | None:
    """Studio and media's one line for the kinds with no engine at all, linking to Studio, or None when
    every kind has one: the bare "Open Studio" card stood in for the rows the owner wanted (2026-12-04).
    A kind left out of media is one whose engine file doesn't parse (cli._media_json), not one with no
    engine: a broken images.json said "No engine makes images" with its engines all there (the review,
    2026-12-04), so it is never named, and with no kind to name the old line points to Studio."""
    if not isinstance((m or {}).get("media"), dict):  # unread: the line that says where they are
        return {**_info(STUDIO_POINTER, "media", "Studio", STUDIO_POINTER_TEXT), "view": "studio"}
    media = m["media"]
    none = [_MEDIA_WORDS[kind] for kind, _, _ in MEDIA if isinstance(media.get(kind), dict)
            and not any(isinstance(e, dict) for e in media[kind].get("engines") or [])]
    if not none:
        if all(isinstance(media.get(kind), dict) for kind, _, _ in MEDIA):
            return None
        return {**_info(STUDIO_POINTER, "media", "Studio", STUDIO_POINTER_TEXT), "view": "studio"}
    what = none[0] if len(none) == 1 else f"{', '.join(none[:-1])} or {none[-1]}"
    return {**_info(STUDIO_POINTER, "media", "Studio", STUDIO_NONE_TEXT.format(what=what)), "view": "studio"}


def media_defaults(media: dict | None = None) -> list[dict]:
    """Each media kind's default engine as Settings › Studio and media's row has it (#1751: Studio's What <who>
    can use marks it, read-only, linking to that row): [{kind, label, name, key}], a kind only while
    its row has a default (_media_rows: a kind of only services' models, none named, has none, and no
    mark). ``media`` is `wb models --json`'s; None reads the engine files here (cli._media_json: small
    files, in-process)."""
    media = cli._media_json() if media is None else media
    rows = {r["key"]: r for r in _media_rows({"media": media})}
    return [{"kind": kind, "label": label, "name": rows[key]["value"], "key": key}
            for kind, label, _ in MEDIA if (key := f"media-{kind}") in rows and rows[key]["value"]]


def _outbox_row(waiting: list[dict]) -> dict:
    """The posts waiting for the user (upstream.py), with Send all and Drop all."""
    n = len(waiting)
    return {"key": "outbox", "group": "asking", "label": LABELS["outbox"], "kind": "action",
            "text": "\n".join([f"{n} post{'' if n == 1 else 's'} waiting for GitHub:", *(upstream.line(r) for r in waiting)]),
            "brief": f"{n} waiting",
            "choices": [{"value": "send", "label": "Send all", "says": "Posts them to GitHub now."},
                        {"value": "drop", "label": "Drop all", "says": "Deletes them, unsent."}]}


# The Console (the owner, 2026-12-06: "like almost any serious dashboard app for a backend server";
# the design's section 4): the web app's server run from its own page. Its rows are read in this
# process from small files (the switch, chat.json, update.json, the log's level), never through a wb
# child and never from the cache when one is pressed (console_rows, _row), as the studio's are.
# Stop and Start are the switch (`wb server off|on`). Run by the web's own child, off leaves the
# server that answers for the page up (cli.cmd_chat), so Start can be pressed there: until then there
# was no Off row ("off from its own page cuts the page off") and a note said to type it in a terminal.
# Restart (2026-12-04: `wb server restart`, which the web's own child detaches so the click is
# answered first) and Start at boot keep their keys, web-restart and web-boot, and moved here from
# the web group. Update is `wb update --when-idle`, detached the same way, each step a line of the
# log; Check is `wb update --check`. Log level is `wb logs level`. The buttons are no settings
# (NOT_RECORDED): of these rows only Start at boot and Log level are rows of settings-changes.jsonl
CONSOLE_KEYS = ("console-stop", "console-start", "web-restart", "web-boot", "console-update", "log-level")
LOG_LEVELS = [("normal", "Normal (default)", "The log holds what an operator needs: each start and stop, every "
               "change, error and refusal."),
              ("verbose", "Verbose", "The log also holds each request, each command run and each decision. "
               "Neither level logs a key, a message or a file's text.")]
UPDATE_CHECK = ("check", "Check for updates", "Looks for a newer Workbench. Changes nothing.")
UPDATE_NOW = ("update", "Update", "Updates Workbench once no task is running, then restarts the web app onto "
              "the new code. The log says each step.")


def _button(key: str, text: str, stops: list, **extra) -> dict:
    """One of the Console's action rows: its ``stops`` (value, label, says) are its buttons."""
    return {"key": key, "group": "console", "label": LABELS[key], "kind": "action", "text": text, "brief": "",
            "choices": [{"value": v, "label": lab, "says": says} for v, lab, says in stops], **extra}


def _restart_row() -> dict:
    return _button("web-restart", "Restarts the web app onto the code installed now. This page reconnects by itself.",
                   # "Restart", as the bar's other buttons are one word of what they do (Stop, Update): "Restart
                   # now" was its name as the Web app card's lone button, under a row named Restart the web app
                   [("restart", "Restart", "Restarts the web app; this page goes quiet for a few seconds and "
                     "comes back.")])


def _update_row() -> dict:
    """Update Workbench: how many commits behind its origin this copy is, as the last check left it in
    update.json ({checked_at, behind}: wb update's), never asked here; `version`, `behind` (None
    for not checked) and `checked` (its time, epoch seconds) say the same for a page that words it
    itself. On OpenCode's install the row only says that OpenCode updates it, and offers no button:
    wb update pulls nothing there."""
    head = f"Workbench {__version__}"
    if cli._install_kind() == "opencode":
        return _button("console-update", f"{head}, installed by OpenCode. {ocplugin.updated_by()}.", [],
                       brief="OpenCode updates it", version=__version__, behind=None, checked=None)
    last = store.read_json(store.home() / "update.json", {})
    at, behind = (last.get("checked_at"), last.get("behind")) if isinstance(last, dict) else (None, None)
    try:
        day = datetime.fromtimestamp(at).strftime("%Y-%m-%d %H:%M") if isinstance(at, (int, float)) and at > 0 else ""
    except (OverflowError, ValueError, OSError):  # a stamp no calendar has: as never checked
        day = ""
    if not day or isinstance(behind, bool) or not isinstance(behind, int):
        state, short, at, behind = "Not checked for an update yet.", "not checked", None, None
    elif behind > 0:
        state, short = f"{behind} new commit{'' if behind == 1 else 's'} to install, as of {day}.", f"{behind} behind"
    else:
        state, short = f"Up to date as of {day}.", "up to date"
    return _button("console-update", f"{head}. {state}", [UPDATE_CHECK, UPDATE_NOW], brief=short,
                   version=__version__, behind=behind, checked=at)


def console_rows() -> list[dict]:
    """The `console` group's rows, read now (none cached, no wb child): Stop (drawn while the web
    app is on) or Start (while it is off), the other `hidden`; Restart; Start at boot; Update; Log
    level. What can't be read is a `note` row."""
    try:
        on = chat.is_on()
        stop = _button("console-stop", "Stops the web app: messages sent here reach no conversation and its link "
                       "leaves the terminal, until Start. This page stays open.",
                       [("stop", "Stop", "Messages from the web app reach no conversation until you press Start.")],
                       **({} if on else {"hidden": True}))
        start = _button("console-start", "The web app is stopped: messages sent here reach no conversation. Start "
                        "turns it back on.",
                        [("start", "Start", "Conversations hear from the web app again, and its link is back in "
                          "the terminal.")], **({"hidden": True} if on else {}))
        return [stop, start, _restart_row(),
                # Start at boot always drawn (2026-12-04, the owner): hidden until a token dispatched, nobody found it
                _choice("web-boot", "console", LABELS["web-boot"], BOOT_MACOS if chat._macos() else BOOT, _always_on()[0]),
                _update_row(),
                _choice("log-level", "console", LABELS["log-level"], LOG_LEVELS, console.level())]
    except OSError as e:
        return [_note("console-why", "console", f"The Console can't be read: {e}")]


def _optimize_row(m: dict) -> dict:
    o = m.get("optimize") or {}
    if o.get("running"):
        state, short = "Measuring now.", "measuring"
    elif o.get("models"):
        n = o["models"]
        day = datetime.fromtimestamp(o["done_at"]).strftime("%Y-%m-%d") if isinstance(o.get("done_at"), (int, float)) else ""
        state = f"Last measured {n} model{'' if n == 1 else 's'}{f' on {day}' if day else ''}."
        short = f"measured {day}" if day else "measured"
    else:
        state, short = "Not measured yet.", "not measured"
    n = len(m.get("gpu") or [])
    # the label said once: "Optimize: measured …" under the row's own Optimize (the unslop pass, 2026-12-04)
    return {"key": "optimize", "group": "gpu", "label": LABELS["optimize"], "kind": "action",
            "text": f"Measures how each model runs on this machine. {state}",
            "brief": f"{n} model{'' if n == 1 else 's'}, {short}",
            "choices": [{"value": "start", "label": "Measure now", "says": "Measures this machine's models now."}]}


def _add_role_row(m: dict | None = None, gpu_only: bool = False, taken=()) -> dict:
    """Add a role (#1625, #1652; the owner, 2026-12-04: "hard to tell whats required and whats
    optional … no way to say API, GPU or both, nor the engine"): its own card, posted as one JSON
    string. Label and Used for first, required (the orchestrator agent picks the role by its Used
    for); its name made from the label (`from`, routes.name_from, which settings.ts's nameFrom
    mirrors), changed if the user wants (optional); What it does, Writes or Makes images, audio or
    video (a kind with an engine); Writes, Runs on GPU | API | Both and its model pickers as on a card
    (optional: the GPU, the router's pick); Makes, the engine (required). A field's `when` says
    which other field's values show it: one not shown is neither required nor sent."""
    fields: list[dict] = [
        {"name": "label", "label": "Label", "kind": "text", "max": routes.LABEL_MAX, "hint": "e.g. Docs (fr)"},
        {"name": "about", "label": "Used for", "kind": "text", "max": routes.ABOUT_MAX, "hint": "e.g. French docs"},
        # placeholders short enough to show whole (the unslop pass, 2026-12-04); `rule`, what a refused name is told
        {"name": "name", "label": "Its name", "kind": "text", "optional": True, "from": "label",
         "pattern": routes.CUSTOM_RE.pattern, "hint": "e.g. docs-fr", "rule": "2 to 24 lowercase letters, digits or dashes",
         "taken": sorted({*taken, *routes.ROLES, *routes.RESERVED, *routes.WORKFLOW})}]
    engines = _engines(m)
    if engines:
        fields.append({"name": "does", "label": "What it does", "kind": "choice", "value": "write",
                       "choices": [{"value": v, "label": lab, "says": says} for v, lab, says in DOES
                                   if v == "write" or v in engines]})
    write = {"does": ["write"]} if engines else {}
    if not gpu_only:
        fields.append({"name": "via", "label": "Runs on", "kind": "choice", "optional": True, "value": "gpu", "when": write,
                       "choices": [{"value": v, "label": lab, "says": says}
                                   for v, lab, says in _role_stops("", "x", None, provider="its API model's provider")]})
    if (m or {}).get("gpu"):
        fields.append({"name": "gpu", "label": "GPU model", "kind": "select", "optional": True, "value": routes.AUTO,
                       "when": {**write, **({} if gpu_only else {"via": ["gpu", "both"]})},
                       "choices": [{"value": v, "label": lab} for v, lab, _ in _gpu_stops("", m["gpu"], routes.AUTO)]})
    if not gpu_only:
        fields.append({"name": "api", "label": "API model", "kind": "select", "when": {**write, "via": ["api", "both"]},
                       "choices": [{"value": v, "label": lab, "group": g} for v, lab, _, g in _api_stops("", m, "", [])]})
    for kind, have in engines.items():
        # "" with no engine of the user's and none named the default: picked, never a service's paid
        # model that is merely listed first (the correctness review, 2026-12-04)
        fields.append({"name": f"engine-{kind}", "label": "Engine", "kind": "select", "when": {"does": [kind]},
                       "value": _default_engine(m, kind, have),
                       "choices": [{"value": v, "label": lab, **({"group": g, "service": svc} if svc else {})}
                                   for v, lab, svc, g in have]})
    return {"key": "add-role", "group": "addrole", "label": LABELS["add-role"], "kind": "form",
            "text": "The orchestrator agent gives it the tasks its Used for describes.",
            "fields": fields, "choices": [{"value": "add", "label": "Add", "says": "Adds the role."}]}


def _add_argvs(got: dict) -> list[list[str]]:
    """Add a role's wb calls, its fields checked (ValueError says the first wrong one): `wb route add`
    (its generator with it), then for a role that writes on a side or model of the user's, the role's
    change as one call, so a dialog it takes is one dialog (as a card's Runs on is)."""
    label, about = (got.get(k) if isinstance(got.get(k), str) else "" for k in ("label", "about"))
    if not label.strip() or not about.strip():
        raise ValueError("a role needs a label and what it's used for")
    name = (got.get("name") or "").strip() if isinstance(got.get("name"), str) else ""
    name = name or routes.name_from(label, routes.all_roles())
    if not name:
        raise ValueError("its name can't be made from that label: give it one, 2 to 24 lowercase letters, digits or "
                         "dashes, starting with a letter")
    if why := routes.custom_why(name, label, None, about) or routes.used_for_why(name, about):
        raise ValueError(why)
    does = got.get("does") or "write"
    if does not in [d[0] for d in DOES]:
        raise ValueError(f"what it does is {', '.join(d[0] for d in DOES)}, not {does!r}")
    add = ["route", "add", name, "--label", label.strip(), "--used-for", about.strip()]
    if does != "write":
        engine = got.get(f"engine-{does}")
        if not isinstance(engine, str) or not engine.strip() or engine.startswith("-"):
            raise ValueError("pick its engine")
        return [[*add, "--generator", f"{does}:{engine.strip()}"]]
    via, gpu, api = (str(got.get(k) or "").strip() for k in ("via", "gpu", "api"))
    via = via or "gpu"
    if via not in routes.RUNS:
        raise ValueError(f"Runs on is gpu, api or both, not {via!r}")
    if any(x.startswith("-") or any(c.isspace() for c in x) for x in (gpu, api)):
        raise ValueError("a model id has no spaces and doesn't start with -")
    if via in ("api", "both") and not api:
        raise ValueError("pick its API model")
    gpu = gpu if gpu and gpu != routes.AUTO and via != "api" else ""
    side = (["api", "--api", api] if via == "api" else
            ["gpu", "--api", api, "--busy", "api", *(["--gpu", gpu] if gpu else [])] if via == "both" else
            ["--gpu", gpu] if gpu else [])
    return [add, *([["route", name, *side]] if side else [])]


SKILLS_STOPS = [("auto", "Auto", "The orchestrator agent picks skills from the library for each task."),
                ("mine", "Mine", "Every task gets the skills you give this role, and no others.")]


# A role's What it does (`does-<role>`, 2026-12-04): Writes (a subagent on a chat model) or makes
# images, audio or video with an engine of the user's (`wb route <role> --generator`); a kind only
# while it has an engine (the listener is no engine that makes audio, as routes has it)
DOES = [("write", "Writes", "A subagent: it writes code or prose on its GPU or API model."),
        ("image", "Makes images", "Makes images with an engine of yours, no subagent."),
        ("audio", "Makes audio", "Makes speech, sound effects or music with an engine of yours, no subagent."),
        ("video", "Makes video", "Makes video with an engine of yours, no subagent.")]
_GEN_KINDS = {"image": ("image",), "audio": ("speech", "sfx", "music"), "video": ("video",)}


def _engine_name(e: dict) -> str:
    """An engine as the page names it: its `label`, else its name."""
    return e.get("label") or e["name"]


def _engine_mark(e: dict) -> str:
    """An online engine's mark after its name (media.listed's `online` and `paid`), else ""."""
    return " · paid, online" if e.get("paid") else " · online" if e.get("online") else ""


def _engine_label(e: dict, what: str = "") -> str:
    """An engine as a picker lists it: the user's own by `_engine_name` and its mark; an online
    service's model (media.choice's `service`, 2026-12-04) as "<label> · <price>", "paid" where the
    service lists no price. Its label names its service once already (services.entry): adding the
    service's name here again read "Flux Pro · Black Forest Labs · bfl" (the UX review, 2026-12-04)."""
    if not e.get("service"):
        return f"{_engine_name(e)}{what}{_engine_mark(e)}"
    return f"{_engine_name(e)}{what} · {e['price'] if e.get('price') else 'paid'}"


def _engines(m: dict | None) -> dict[str, list[tuple[str, str, str, str]]]:
    """Each generator kind's engines as a role's engine picker lists them: {kind: [(engine, label,
    service, group)]}, the user's own first (service and group ""), an online one marked (`· paid,
    online`, or `· online`: media.listed), then each online service's models under it (media.choice's
    `service`, its group the service's label: the short name in lower case headed the list, the UX
    review, 2026-12-04; a service lists hundreds, which the page filters), an audio one by what it
    makes; a kind with none left out."""
    media = (m or {}).get("media") or {}
    out: dict[str, list[tuple[str, str, str]]] = {}
    for kind, subs in _GEN_KINDS.items():
        own, svc = [], []
        for sub in subs:
            for e in (media.get(sub) or {}).get("engines") or []:
                if not isinstance(e, dict) or not isinstance(e.get("name"), str):
                    continue
                what = f" ({_MEDIA_WORDS[sub]})" if kind == "audio" else ""
                s = str(e["service"]) if e.get("service") else ""
                g = str(e.get("service_label") or s) if s else ""
                (svc if s else own).append((e["name"], _engine_label(e, what), s, g))
        # a service's models together, the services in the order first met (audio's kinds had split them)
        order = list(dict.fromkeys(s for _, _, s, _ in svc))
        if have := own + sorted(svc, key=lambda x: order.index(x[2])):
            out[kind] = have
    return out


def _default_engine(m: dict | None, kind: str, have: list[tuple[str, str, str, str]]) -> str:
    """The engine Makes <kind> starts a role on: its kind's default (Settings' default engine rows),
    else the first of the user's own, else "": never a service's model that isn't named, as
    images.default_name and audio.default_of never take one (the correctness review, 2026-12-04: the
    first of a service's list, paid and never chosen, became a role's engine on one click)."""
    media = (m or {}).get("media") or {}
    names = [n for n, *_ in have]
    for sub in _GEN_KINDS[kind]:
        if (d := (media.get(sub) or {}).get("default")) in names:
            return d
    return next((n for n, _, svc, _ in have if not svc), "")


def _gen_row(name: str, label: str, row: dict, m: dict | None) -> dict | None:
    """A role's engine (#1652), `wb route <role> --generator`: every engine of every kind, so wb
    settings sets any; the page draws only its kind's (`only`, each choice's `kind`) while the role
    makes something, under What it does, and hides it while the role writes. None while there is no
    engine to pick (wb models --json's `media`) and the role has none."""
    engines = _engines(m)
    stops = [(routes.GENERATOR_NONE, "Chat model (GPU or API)", "Runs as a subagent on its GPU or API model.")]
    kinds = {routes.GENERATOR_NONE: None}
    services = {}
    for kind, have in engines.items():
        for engine, shown, svc, g in have:
            # the whole name: split at " (" cut "Grok Imagine (VidLab)" to "Grok Imagine" (the UX review, 2026-12-04);
            # a service's model under its service (the page's <optgroup>, filtered past a few: 2026-12-04)
            stops.append((f"{kind}:{engine}", shown, f"Makes {routes.MAKES[kind]} with {shown}.", *([g] if svc else [])))
            kinds[f"{kind}:{engine}"] = kind
            if svc:
                services[f"{kind}:{engine}"] = svc
    now = row.get("generator") or routes.GENERATOR_NONE
    if len(stops) == 1 and now == routes.GENERATOR_NONE:
        return None
    if now not in kinds:  # an engine since taken out of its file: said, still choosable away
        stops.append((now, f"{now.partition(':')[2]} (gone)", f"{now.partition(':')[2]} is no longer in its file."))
        kinds[now] = now.partition(":")[0]
    c = _choice(f"gen-{name}", name, label_of(f"gen-{name}"), stops, now, caption="Engine")
    for ch in c["choices"]:
        if kinds.get(ch["value"]):
            ch["kind"] = kinds[ch["value"]]
        if ch["value"] in services:
            ch["service"] = services[ch["value"]]
    if now == routes.GENERATOR_NONE:
        c["hidden"] = True  # writes: What it does stands for it (wb settings still lists it)
    else:
        c["only"] = now.partition(":")[0]
        # What it does, right above, says "Makes images with <engine>." already: the same sentence
        # twice, the second shorter (the UX review, 2026-12-04); a pick's own sentence still shows
        c["says"] = ""
    return c


def _does_row(name: str, label: str, row: dict, m: dict | None) -> dict | None:
    """A role's What it does (2026-12-04): Writes, or Makes images, audio or video, each a kind with an
    engine (or the one the role makes now). On a role of the user's own, and a built-in only while it
    makes something (the built-ins write, the owner's ask: "Writes only"); None for none to choose. A
    Makes choice starts on the role's engine of that kind, else the kind's default (`pick`), which the
    Engine row under it then changes; a kind whose engines are only services' models, none named the
    default, isn't offered here unless the role makes it (Add a role picks one: the correctness review,
    2026-12-04)."""
    gen = routes.generator_of(name, {"roles": {name: row}})
    if not row.get("custom") and not gen:
        return None
    engines = _engines(m)
    pick = {k: gen[1] if gen and gen[0] == k else _default_engine(m, k, engines.get(k) or []) for k, *_ in DOES[1:]}
    kinds = [k for k, *_ in DOES[1:] if pick[k]]
    if not kinds:
        return None
    pick = {k: pick[k] for k in kinds}
    c = _choice(f"does-{name}", name, label_of(f"does-{name}"), [d for d in DOES if d[0] in ("write", *kinds)],
                gen[0] if gen else "write", caption="What it does", pick=pick)
    if gen:
        shown = {n: lab for n, lab, *_ in engines.get(gen[0]) or []}.get(gen[1], gen[1])
        c["says"] = f"Makes {routes.MAKES[gen[0]]} with {shown}."
    return c


ARGS_SAYS = "Passed to its start command, after it; applies when wb next starts it."


def _args_row(g: dict, name: str) -> dict:
    """A started server's options (`args-<model id>`, models.json `args`, the owner, 2026-12-10:
    "the dashboard should be fully tuneable"): one text field, the options as shell words, Save
    `wb model args <id> -- "<text>"`, an emptied field `--clear`. The page's form, as Used for's."""
    text = shlex.join(g.get("args") or [])
    return {"key": f"args-{g['id']}", "group": "gpu", "label": f"{name} server options", "kind": "form",
            "text": ARGS_SAYS, "value": text or None,
            "fields": [{"name": "args", "label": "Server options", "kind": "text", "max": ARGS_MAX,
                        "value": text, "optional": True, "hint": "e.g. -c 32768 --flash-attn on"}],
            "choices": [{"value": "save", "label": "Save", "says": ARGS_SAYS}],
            "brief": text or "none"}


ARGS_MAX = 4000  # characters of a server's options in its row's field


def _describe_rows(name: str, label: str, row: dict) -> list[dict]:
    """A role's Used for, Skills and skill upload (#1652), on its card: Used for a form of one
    field holding it now; Skills Auto or Mine; the upload a SKILL.md, into the library and onto the
    role's list (Mine), under More while the role is on Auto."""
    used = str(row.get("used_for") or "").strip()
    gen = bool(row.get("generator"))  # an engine has no skills: its rows wait, for wb settings
    mode = "mine" if row.get("skills_mode") == "mine" else "auto"
    names = [n for n in row.get("skills") or [] if isinstance(n, str)]
    out = [{"key": f"usedfor-{name}", "group": name, "label": label_of(f"usedfor-{name}"), "kind": "form",
            # one label (the card draws "Used for"), one help line, the field unlabelled under them and
            # two lines tall: "Complex coding used for / What … for. / Used for" stacked three labels, and
            # one line cut the value (the unslop pass, 2026-12-04)
            "text": "The orchestrator agent gives this role the tasks this describes." if used else
                    "Empty: the orchestrator agent gives this role no tasks until you describe them.",
            "fields": [{"name": "used_for", "label": "Used for", "kind": "text", "max": routes.ABOUT_MAX,
                        "value": used, "lines": 2}],
            "choices": [{"value": "save", "label": "Save", "says": "Saves it."}],
            "brief": used or "not set"}]
    # Skills under More (the owner, 2026-12-04: "hard to tell whats required and whats optional")
    c = _choice(f"skills-{name}", name, label_of(f"skills-{name}"),
                SKILLS_STOPS, mode, more=True, **({"hidden": True} if gen else {}),
                brief="Auto" if mode == "auto" else (", ".join(names) or "none"))
    if mode == "mine":
        c["says"] = f"Every task gets {', '.join(names)}." if names else \
            "No skills yet: upload one under More. Until then its tasks get none."
    out.append(c)
    out.append({"key": f"skillup-{name}", "group": name, "label": label_of(f"skillup-{name}"), "kind": "form",
                "more": True, **({"hidden": True} if gen else {}),
                "text": "Your own SKILL.md, checked and added to the skill library. Every task of this role "
                        "gets it, and Skills switches to Mine.",
                "fields": [{"name": "skill", "label": "SKILL.md", "kind": "file", "max": SKILL_UPLOAD_MAX,
                            "hint": "a SKILL.md with a name and a description"}],
                "choices": [{"value": "upload", "label": "Upload", "says": "Adds it."}]})
    return out


def _follow_rows(r: dict | None) -> list[dict]:
    """Each deep workflow's role's model (#1652), in Deep workflows: Follows (the role its card
    named, the default) or Its own, which gives it a card of its own among the roles; from wb
    route --json's `workflow`."""
    out = []
    for name, w in ((r or {}).get("workflow") or {}).items():
        if not isinstance(w, dict) or name not in routes.WORKFLOW:
            continue
        follows = w.get("follows")
        target = routes.LABELS.get(follows or routes.WORKFLOW[name], follows or routes.WORKFLOW[name])
        label = routes.WORKFLOW_LABELS[name]
        stops = [(routes.FOLLOW, f"Follows {target}", f"{label} runs on {target}'s model."),
                 (routes.OWN, "Its own model", f"{label} gets a card of its own among the roles, to pick its GPU "
                                               "or API model.")]
        out.append(_choice(f"follow-{name}", "workflows", label_of(f"follow-{name}"), stops,
                           routes.FOLLOW if follows else routes.OWN, more=bool(follows)))
    return out


def _learned_row(name: str, label: str, row: dict) -> dict | None:
    """A role the orchestrator changed on its own (#1733): routes.json's `learned` record said on its
    card, not under More, with its Undo (`wb route undo`), which puts back the row before (or removes
    a role it added) and writes the user's line in How you work, so it is never learned again. None
    for a role with no record: one the user set looks as it always did."""
    rec = row.get("learned")
    if not isinstance(rec, dict) or not isinstance(rec.get("ts"), (int, float)):
        return None
    day = time.strftime("%m-%d", time.localtime(rec["ts"]))
    what = "added this role" if rec.get("added") else "changed this role's model"
    back = "Removes the role" if rec.get("added") else "Puts back the model it had before"
    return {"key": f"undo-{name}", "group": name, "label": label_of(f"undo-{name}"), "kind": "action",
            "text": f"Learned {day}: the orchestrator agent {what}, on this evidence: {rec.get('why') or '?'}.",
            "brief": f"learned {day}",
            "choices": [{"value": "undo", "label": "Undo",
                         "says": f"{back}, and How you work keeps your choice so it isn't learned again."}]}


def _remove_row(name: str, label: str) -> dict:
    """A role of the user's own's Remove, under its card's More (#1625): `wb route remove`."""
    return {"key": f"remove-{name}", "group": name, "label": f"Remove {label}", "kind": "action", "more": True,
            "text": "Tasks already started keep their model.",
            "choices": [{"value": "remove", "label": "Remove role", "says": "Removes the role."}]}


def _role_rows(name: str, label: str, row: dict, ctx: dict) -> list[dict]:
    """A role's card (#1553; the owner, 2026-12-04: "frankly our settings are too damn confusing"),
    in its order: What it does (a role of the user's own, or one that makes something); a role that
    makes something, its Engine of that kind and nothing of GPU, API, thinking or the busy rule
    (those rows `hidden`, for wb settings); one that writes, Runs on GPU | API | Both and only the
    picker(s) that choice uses (`on`: the Runs on values a row is drawn for, so the page shows them
    at once from a click), Both's GPU model `aside` preferred and its API model when the GPU is busy;
    then its Used for; under More (`more`) its skills, thinking, self-review thinking, fallback and
    Remove."""
    r, m, who = ctx["r"], ctx["m"], ctx["who"]
    out: list[dict] = []
    gen = routes.generator_of(name, {"roles": {name: row}})
    flow = name in routes.WORKFLOW and not row.get("custom")
    runs = routes.role_runs({"busy": r.get("busy"), "roles": {name: row}}, name)
    off = {"hidden": True} if gen else {}  # a role that makes something: nothing of GPU or API drawn
    api = row.get("api")
    if not flow and (does := _does_row(name, label, row, m)):
        out.append(does)
    if not flow and gen and (g := _gen_row(name, label, row, m)):
        out.append(g)
    c = _choice(f"role-{name}", name, label_of(f"role-{name}"),
                _role_stops(label, api, ctx["api_name"].get(api), ctx["no_gpu"], ctx["api_prov"].get(api)), runs,
                caption="Runs on", gpu_busy=routes.busy_of({"busy": r.get("busy"), "roles": {name: row}}, name), **off)
    # a role on an API model that can't run says why: with no key for its provider the
    # rows said it runs there, and nothing said it couldn't (#1529, 2026-11-26)
    st = row.get("api_status")
    if runs in ("api", "both") and isinstance(st, dict) and st.get("available") is False:
        c["says"] = f"Can't run on {ctx['api_name'].get(api) or api}: {st.get('why') or 'wb route says why'}."
        c["ask"] = True  # the fix is a terminal's: the page's Ask link hands it to the driver
    if ctx["gpu_only"]:
        c["fixed"] = True  # its says alone: GPU_ONLY stands for its API choices
    elif not api:
        # API or Both with no model: the page opens api-<role>'s list under the row, a pick sends it
        # and then the choice (#1558), the side unchanged until one is picked
        for ch in c["choices"][1:]:
            ch["needs"] = f"api-{name}"
    if gen:  # #1652: the engine, not the side (wb settings' line; the page draws What it does)
        c["says"] = f"Makes {routes.MAKES[gen[0]]} with {gen[1]}."
    if row.get("custom"):  # the user's own: its card is titled by its label, under the built-ins'
        c["card"] = label
    elif flow:  # #1652: its Used for and skills are its card's, not rows here
        c["card"] = f"{label} (deep workflows)"
        c["section"] = "workflows"  # drawn in Deep workflows, beside the runs (2026-12-04)
    out.append(c)
    if not flow and (learned := _learned_row(name, label, row)):  # #1733: on its card, never only in the terminal
        out.append(learned)
    both = {"api": "when the GPU is busy", "gpu": "preferred"} if runs == "both" else {}
    # Runs on is the role's own choice, but Every role on (the Agents switch) holds every role on one
    # side: the picker for the side it really runs on is drawn whatever its own choice (the
    # correctness review, 2026-12-04: GPU only hid a role-on-API's GPU model, API only an on-GPU
    # role's API model, thinking and self-review, all reachable under More before)
    use = r.get("use")
    gpu_on = ["gpu", "both", *(["api"] if use == "gpu" else [])]
    api_on = ["api", "both", *(["gpu"] if use == "api" else [])]
    if m is not None and m.get("gpu"):
        gpu = row.get("gpu") or routes.AUTO
        out.append(_choice(f"gpu-{name}", name, label_of(f"gpu-{name}"), _gpu_stops(label, m["gpu"], gpu), gpu,
                           on=gpu_on, **({"aside": both["gpu"]} if both else {}), **off))
    if ctx["api_rows"]:
        others = [x.get("api") for n, _, x in ctx["roles"] if n != name and x.get("api")]
        a = _choice(f"api-{name}", name, label_of(f"api-{name}"), _api_stops(label, m, api or "", others, name in ctx.get("sandbox_roles", ())), api or None,
                    other=True, on=api_on, **({"aside": both["api"]} if both else {}), **off)
        # the model's name is the picker's and its provider Runs on's sentence: said once (the unslop pass)
        a["says"] = "" if api else "No API model yet."
        out.append(a)
    if not flow:
        out.extend(_describe_rows(name, label, row))
    if not flow and not gen and (g := _gen_row(name, label, row, m)):
        out.append(g)  # hidden while it writes: What it does stands for it
    # thinking, either side's (2026-12-10: a GPU role's did nothing, and its rows came only with an
    # API model): drawn for a role with a model to think on, a GPU one or its API one (a switch
    # with neither did nothing, the web app's review, 2026-11-26), whatever Runs on says
    if ctx["api_rows"] and api or not ctx["no_gpu"]:
        side = _think_side(row, runs, use)
        out.append(_choice(f"think-{name}", name, label_of(f"think-{name}"),
                           _think_stops({"api": None, "thinking": "off", **row}, side), row.get("thinking") or "off",
                           more=True, on=["api", "both", "gpu"], **off))
        out.append(_choice(f"review-{name}", name, label_of(f"review-{name}"),
                           _named({"gpu": REVIEW_GPU, "both": REVIEW_BOTH}.get(side, REVIEW), who),
                           row.get("thinking_review") or "off", more=True, on=["api", "both", "gpu"], **off))
    if ctx["api_rows"] and api:
        out.append(_fallback_row(name, label, row, m, **off, **({"on": ["api", "gpu", "both"]} if use == "api" else {})))
    if row.get("custom"):
        out.append(_remove_row(name, label))
    return out


FALLBACK_STOPS = [(routes.FALLBACK_OFF, "None (default)", "When its API model's provider is down or out of credit, its "
                   "task waits and says so."),
                  (routes.FALLBACK_GPU, "GPU", "When its API model's provider is down or out of credit, its task moves "
                   "to this machine's GPU.")]


def _fallback_row(name: str, label: str, row: dict, m: dict | None, **extra) -> dict:
    """A role's fallback (#1196), under its card's More (2026-12-04; `wb route <role> fallback`):
    none, the GPU, or an API model on another provider (any id: `other`, wb route checks it). Drawn
    while the role runs on API: a task the busy GPU sent there never takes it."""
    now = row.get("fallback") or routes.FALLBACK_OFF
    apis = [(v, lab, "When its API model's provider is down or out of credit, its task moves to this model.", g)
            for v, lab, _, g in _api_stops(label, m, now if now not in (routes.FALLBACK_OFF, routes.FALLBACK_GPU) else "", [])
            if v != row.get("api")]
    return _choice(f"fallback-{name}", name, label_of(f"fallback-{name}"), [*FALLBACK_STOPS, *apis], now,
                   other=True, more=True, caption="Fallback", **{"on": ["api"], **extra})


def run_text(r: dict) -> str:
    """A run's line as its row says it (runs.snapshot's row): flow, phase, each stage's counts,
    spend against the budget, and why it isn't running."""
    parts = [f"flow {r.get('flow') or '?'}", str(r.get("phase") or "?") + ("" if r.get("alive") or
                                                                           r.get("phase") not in runs.OPEN else " (no driver)")]
    for sid, c in (r.get("stages") or {}).items():
        bits = [f"{v} {k.replace('_', ' ')}" for k, v in (c or {}).items() if v]
        if bits:
            parts.append(f"{sid}: " + ", ".join(bits))
    b = r.get("budget_usd")
    parts.append(savings.usd(r.get("spent_usd") or 0) + (f" of {savings.usd(b)}" if isinstance(b, (int, float)) else ""))
    if r.get("gpu_min"):
        parts.append(f"GPU {r['gpu_min']:g} min" + (f" of {r['budget_min']:g}" if r.get("budget_min") else ""))
    why = r.get("why") if r.get("phase") != "running" else ""
    return " · ".join(parts) + (f". {why}" if why else "")


def _run_rows() -> list[dict]:
    """A row per run not closed, and the flows there are (runs.flow_rows: shipped and the user's)."""
    out = []
    try:
        snap = runs.snapshot()
    except (OSError, ValueError):
        snap = []
    for r in snap:
        stops = ([RUN_STOP] if r.get("phase") in runs.OPEN else []) + [RUN_SUMMARY]
        out.append({"key": f"run-{r['run']}", "group": "workflows", "label": f"Run {r['run']}", "kind": "action",
                    "text": run_text(r), "brief": f"run {r['run']} {r.get('phase') or '?'}", "choices": [{"value": v, "label": lab, "says": says} for v, lab, says in stops]})
    try:
        names = [f["name"] for f in runs.flow_rows() if f.get("where") != "repo"]
    except (OSError, ValueError):
        names = []
    if names:
        out.append({**_info("flows", "workflows", "Flows", f"Flows: {', '.join(names)}. {FLOWS_SAY}"), "ask": True,
                    "brief": f"{len(names)} flow{'' if len(names) == 1 else 's'}"})
    return out + _mine_rows()


def _mine_rows() -> list[dict]:
    """Customize (#1463 P6): the user's own cards and flows, each with its mark; Diff and Reset for
    one that shadows a shipped one; Ask Claude to change it."""
    from . import cards
    try:
        got = [("card", r) for r in cards.rows() if r["where"] == "yours"] + \
              [("flow", r) for r in runs.flow_rows() if r.get("where") == "yours"]
    except (OSError, ValueError, RuntimeError):
        return []
    out = []
    for kind, r in got:
        name, mark = r["name"], r.get("mark") or ""
        where = cards.roles_dir() / f"{name}.md" if kind == "card" else runs.flows_dir() / f"{name}.json"
        text = (f"Yours, {mark}" if mark else "Your own") + (f": {r['description']}" if r.get("description") else "")
        row = {"key": f"mine-{kind}-{name}", "group": "workflows", "label": f"{kind.title()} {name}",
               "kind": "action" if mark else "info", "text": text, "brief": f"{kind} {name}: {mark or 'yours'}",
               "ask": f"Help me change my {kind} {name} ({where}): ", "more": True}
        if mark:
            row["choices"] = [{"value": v, "label": lab, "says": says} for v, lab, says in (MINE_DIFF, MINE_RESET)]
        out.append(row)
    return out


def _build() -> dict:
    r, why = _read_json(["route", "--json"])
    m, mwhy = _read_json(["models", "--json"])
    if m is not None and not isinstance(m.get("gpu"), list):
        m, mwhy = None, OLDER_WB
    r = r if r is not None and isinstance(r.get("roles"), dict) else None
    out: list[dict] = []
    # the built-ins, then the user's own in routes.json's order (#1625), each by its label
    got = (r or {}).get("roles") or {}
    # and a deep workflow's with a model of its own (#1652), after the built-ins as roles_of has it
    roles = [(name, routes.LABELS[name], got.get(name) or {}) for name in routes.ROLES] + \
        [(name, routes.WORKFLOW_LABELS[name], got[name]) for name in routes.WORKFLOW
         if isinstance(got.get(name), dict) and not got[name].get("custom")] + \
        [(name, str(row.get("label") or name), row) for name, row in got.items()
         if name not in routes.ROLES and isinstance(row, dict) and row.get("custom")]
    api_name = {x.get("id"): x.get("name") for x in (m or {}).get("api") or [] if isinstance(x, dict)}
    api_prov = {x.get("id"): x.get("provider_name") or x.get("provider") for x in (m or {}).get("api") or []
                if isinstance(x, dict)}
    provs = (r or {}).get("providers") or {}
    # a key that runs tasks: a stored one, Ollama cloud's login, Copilot's sign-in, which the
    # keyhole holds as a key (#1191), or an exported one it can read (`runs`, #1189)
    stored = any(p.get("key") in ("stored", "ollama", "copilot") or p.get("runs") is True
                 for p in provs.values() if isinstance(p, dict))
    any_api = any(row.get("api") for _, _, row in roles)
    # no API provider (the api group's note alone): GPU_ONLY stands for every API control, which
    # wait until they can do something; not when the catalog couldn't be read (CATALOG_FAILED says why)
    gpu_only = r is not None and not stored and not any_api and not r.get("catalog_error")
    quiet = {"hidden": True} if gpu_only else {}
    no_gpu = m is not None and not m.get("gpu")  # discover() finds none: a GPU role's tasks can't start
    who = story.DRIVERS[_driver_key()]["who"]  # the page's driver, not only the installed plugin's

    # a card per role (_role_rows), then Add a role's, then the rows for every role (shared)
    if r is None:
        out.append(_note("roles-why", "shared", why or OLDER_WB))
    else:
        if gpu_only:
            out.append(_note("gpu-only", "shared", GPU_ONLY.format(who=who)))
        # Every role on (the Agents switch): under the shared card's More, an override of every
        # role's Runs on (2026-12-04)
        paused = routes.solo()  # Orchestrator only (2026-12-07): drawn while it stands, GPU-only or not
        out.append({**_choice("agents", "shared", LABELS["agents"], AGENTS,
                              routes.SOLO if paused else r.get("use") or "both"), "more": True,
                    **({} if paused else quiet),
                    **({"until": paused["until"], "back": r.get("use") or "both"} if paused else {})})
        # every role's own Runs on: Both is its busy-GPU rule now (2026-12-04): the page-wide row
        # stays for wb settings set busy, the default for a role without its own
        out.append({**_choice("busy", "shared", LABELS["busy"], BUSY, r.get("busy") or "wait"), "hidden": True})
        ctx = {"r": r, "m": m, "who": who, "no_gpu": no_gpu, "gpu_only": gpu_only, "api_rows": stored or any_api,
               "api_name": api_name, "api_prov": api_prov, "roles": roles, "sandbox_roles": _sandbox_roles()}
        for name, label, row in roles:
            out.extend(_role_rows(name, label, row, ctx))
        out.append(_add_role_row(m, gpu_only, [n for n, _, _ in roles]))
    if r is not None:
        out.append(_driver_row(r, m))
    out.append(_choice("coding", "asking", LABELS["coding"], _named(CODING, who), cli.coding_mode()))
    out.append(_choice("workflows", "workflows", LABELS["workflows"], _named(WORKFLOWS, who), cli.workflows_mode()))
    out.append(_choice("deep-side", "workflows", LABELS["deep-side"], DEEP_SIDES, routes.run_side()))
    out.extend(_follow_rows(r))
    out.extend(_run_rows())
    # Stats recording, Live view, Live refresh and the electricity price had rows here, as the
    # pane's Settings tab did until #1322 dropped them (recording always on; wb stats set and wb
    # spend --price keep the rest): a `recording` row read a key stats.settings() no longer has
    prog = progress.settings()
    after = progress.user_after(prog) or 0
    out.append(_choice("progress", "shared", LABELS["progress"], _named(_progress_stops(after), who),
                       "on" if prog.get("on") is True else "off"))
    # Posting to GitHub (upstream.py, the owner, 2026-11-27): the user's click is their yes, as
    # their terminal is (the child isn't Claude); Claude's `wb settings set` of it is refused
    out.append(_choice("upstream", "asking", LABELS["upstream"], _named(UPSTREAM_STOPS, who), upstream.mode()))
    if waiting := upstream.items():
        out.append(_outbox_row(waiting))
    # Keep tools up to date (toolupdates.py; the owner, 2026-12-02: "keeping them up to date
    # automatically as part our basic systems"): studio.json's, through `wb studio updates`
    # named from the driver's state as the Studio rows are (_driver_key), never the install's guess:
    # the install alone said Claude under OpenCode (the review of 2026-12-03)
    from . import studio
    found = studio.read_found()
    looked = found.get("who") if isinstance(found, dict) else None
    out.append(_choice("tool-updates", "asking", LABELS["tool-updates"],
                       _updates_stops(story.DRIVERS[_driver_key(looked)]["who"]), studio.updates_mode()))

    # gpu
    if r is None:
        out.append(_note("gpu-why", "gpu", why or OLDER_WB))
    elif m is None:
        out.append(_note("gpu-why", "gpu", mwhy or OLDER_WB))
    elif not m["gpu"]:
        out.append({**_note("gpu-none", "gpu", NO_GPU.format(who=who)), "ask": NO_GPU_ASK, "brief": "no model yet"})
    else:
        for g in m["gpu"]:  # every discovered model: the pane's six-row cap went with the pane
            sizes = g.get("sizes") or []
            # each with its window, as the role's GPU list names it: only a model whose own name
            # ended "(40K)" said one (the unslop judge, 2026-12-04)
            name = g.get("label") or g["id"]
            out.append(_choice(f"size-{g['id']}", "gpu", f"{name}{_window(g.get('window'), name)} tasks", SIZES,
                               sizes[0] if len(sizes) == 1 else "all", brief=""))
            if g.get("start"):  # a server wb starts itself: its options, after its start command
                out.append(_args_row(g, name))
        out.append(_optimize_row(m))
    # pictures, sound and video have a view of their own (Studio), whose rows these are; its pointer and
    # each kind's default engine are Studio and media's card (2026-12-04: the engines sat in the GPU card)
    # (2026-12-04: the owner saw only the pointer) the pointer only for kinds with no engine at all
    out.extend(_media_rows(m))
    if pointer := _studio_pointer(m):
        out.append(pointer)

    # api
    if r is None:
        out.append(_note("api-why", "api", why or OLDER_WB))
    else:
        cap_row = _cap_row(r, quiet)  # beside the providers, where spend is looked for (#1624)
        if not stored and not any_api:
            err = r.get("catalog_error")
            out.append({**_note("api-none", "api", CATALOG_FAILED.format(why=err) if err else NO_PROVIDER),
                        "brief": "catalog not read" if err else "no provider connected"})
            out.append(cap_row)
        else:
            if provs:
                c = {**_info("api-connected", "api", "Connected", _connected_line(r)),
                     # and today's spend: its Spend today row went to the cap row's note (#1339), and
                     # this card's folded line still says it
                     "brief": " · ".join(x for x in (", ".join(str(p.get("name")) for p in provs.values()
                                                               if isinstance(p, dict) and p.get("name")),
                                                     _spend_brief(r)) if x)}
                # a provider with no key it can run on; Zen with none runs its free models, nothing to ask
                if any(isinstance(p, dict) and not _runs(p) and not _zen_free(k, p) for k, p in provs.items()):
                    c["ask"] = True
                out.append(c)
            out.append(cap_row)

    out += setup_rows()
    out += hidden_rows()
    out += sandbox_rows({"r": r, "m": m, "roles": roles, "api_name": api_name, "api_prov": api_prov})
    out += asking_rows()
    out += studio_rows()
    out.append(_choice("theme", "web", LABELS["theme"], THEME, chat.theme()))
    if len(chat.langs()) > 1:  # none installed (the default: docs/translations.md): no row, Settings as it was
        out.append(_choice("lang", "web", LABELS["lang"], lang_stops(), chat.lang()))
    out.append(_choice("newchat", "web", LABELS["newchat"], NEWCHAT, "on" if chat.new_chat_on() else "off"))
    out += _decide_rows()
    answers = "on" if chat.answers_on() else "off"
    out.append(_choice("web-answers", "web", LABELS["web-answers"], ANSWERS, answers))
    out.append(_choice("web-mirror", "web", LABELS["web-mirror"], MIRROR, "on" if chat.mirror_on() else "off"))
    boot, carry = _always_on()  # Start at boot's own row is the Console's (console_rows)
    shown = boot == "on" or carry == "on" or any(r.get("dispatch") is True for r in chat.agent_tokens().values())
    out.append(_choice("web-carry-on", "web", LABELS["web-carry-on"], CARRY, carry, **({} if shown else {"hidden": True})))
    live = _live()
    seen = live == "on" or (bool(shutil.which("tmux")) and any(
        r.get("dispatch") is True and (r.get("driver") or "claude") == "claude" for r in chat.agent_tokens().values()))
    out.append(_choice("web-live", "web", LABELS["web-live"], LIVE, live, **({} if seen else {"hidden": True})))
    out += console_rows()
    out.append(_choice("splash", "terminal", LABELS["splash"], SPLASH, "on" if cli.splash_on() else "off"))
    out.append(_probe_row())
    order = {g: i for i, g in enumerate(GROUPS)}
    # a role of the user's own (#1625): its card after the built-ins', before Add a role. By
    # `addrole`'s place, never by a count of the roles: that held only while the roles were GROUPS'
    # first entries, and a group put ahead of them would have sorted it between two built-ins
    # (the Console's map, 2026-12-06)
    # a sandbox profile's card (2026-12-07) the same way, after `sandboxes`' line and before Add a profile
    out.sort(key=lambda x: order.get(x["group"], order["addprofile" if x["group"].startswith(PROFILE_GROUP)
                                                       else "addrole"] - 0.5))  # stable: each group's rows keep their order
    return {"at": time.monotonic(), "rows": out, "routes": r, "models": m}


def lang_stops() -> list:
    """The Language row's choices: Auto, then English and each language with a catalog (chat.langs)."""
    return [LANG_AUTO, *((code, chat.LANGS[code], LANG_SAYS) for code in chat.langs())]


def _updates_stops(who: str) -> list:
    return [("auto", "Automatically (default)", f"{who} updates the tools it uses and tells you in one line; say "
             "undo to go back. A release under a week old, or one with a known problem, waits."),
            ("ask", "Tell me first", f"{who} lists what's due and updates when you say so."),
            ("off", "Off", f"{who} only tells you what's due.")]


def _always_on() -> tuple[str, str]:
    """Start at boot and Carry on after a restart, as chat.json has them (#1748): "on" or "off"."""
    conf = store.read_json(chat.config_path(), {})
    conf = conf if isinstance(conf, dict) else {}
    return ("on" if conf.get("boot") is True else "off", "on" if conf.get("resume_after_restart") is True else "off")


def _live() -> str:
    """Live Claude conversations (#1748's PR 5), as chat.json has it: "on" or "off"."""
    from . import headless
    return "on" if headless.live_on() else "off"


def setup_rows() -> list[dict]:
    """The "What your agents get" group (#1295, P1): read-only info rows from context.agent_setup,
    what reaches every agent before a task's own files and what is kept from them, so the user
    (and Claude) can see a global OpenCode skill, instruction or plugin tool that reaches them."""
    try:
        said = context.setup_said(context.agent_setup())
    except (OSError, RuntimeError) as e:
        return [_note("setup-why", "setup", f"What every subagent gets can't be read: {e}")]
    from . import studio
    found = studio.read_found()
    who = story.DRIVERS[_driver_key(found.get("who") if isinstance(found, dict) else None)]["who"]  # Studio's driver: the line points there
    lines = [("setup-instructions", "Instructions", said["instructions"],
              "and each project's CLAUDE.md, AGENTS.md and rules"),
             ("setup-skills", "Skills", said["skills"],
              f"and what {who} hands a task from {said['library'] or 'the skill library'}"),
             ("setup-plugins", "Plugins", said["plugins"], "allowed: yours"),
             ("setup-runs", "Also running", said["runs"], "")]
    out = [_info(key, "setup", label, f"{label}: {', '.join(got)}"
                 + ((f", {tail}." if tail.startswith("and ") else f"; {tail}.") if tail else ".")
                 if got else f"{label}: {tail.removeprefix('and ')}.")
           for key, label, got, tail in lines if got or key in ("setup-instructions", "setup-skills")]
    if said["kept"]:
        out.append(_info("setup-kept", "setup", "Kept from subagents",
                         f"Kept from subagents: {kept_words(said['kept'])}. {who} itself still has them (Studio)."))
    out.append({**_info("setup-size", "setup", "Size", f"A task starts at about {said['tokens'] / 1000:.1f}K "
                        "tokens with OpenCode's own prompt and tools, before its project files and spec."),
                "brief": f"about {said['tokens'] / 1000:.1f}K tokens"})
    # each global OpenCode skill, on or off for agents (#1463 P4): on by default
    try:
        off = set(context.users_denied_skills())
    except RuntimeError:
        off = set()
    for name in context.opencode_skills():
        out.append(_choice(f"ocskill-{name}", "setup", f"Skill {name}", [
            ("on", "On (default)", f"Every subagent gets {name}, one of your global OpenCode skills."),
            ("off", "Off", f"Subagents don't get {name}; your own OpenCode still does. For tasks started after this.")],
            "off" if name in off else "on"))
    return out


# ---- Sandboxes and the hidden list (2026-12-07) --------------------------------------------------
# The owner (2026-12-07): "we've done a lot of work to make it so that the dashboard reflects reality
# always, so you can tweak any knob if I ask you or if you learn something about me, but I should also be
# able to look at the dashboard and see reality regardless of what you have done for me." The sandbox
# profiles (profiles.py), the door cards that ask them (cards.doors) and the user's hidden list (wb hide)
# had no row: a profile on an API model and private, its role, the two hidden paths were seen only by
# whoever ran `wb profiles` or `wb hide`. Read in this process (profiles.detail, the files and one ping
# a profile, LIST_CACHE_SECS kept; the hidden list from commands.json), never a wb child. Each change is
# ONE `wb profiles add <name> … --force` rebuilt from the profile's file as it is now with the one field
# changed (_profile_argv: its socket kept when it isn't the default, its description kept), so it is
# logged, gated and confirmed as the user's own command is; a removal `wb profiles remove`; the list `wb
# hide`. Who may: the user's page and the user's word to a driver, never a delegate's token, an agent's
# shell or a turn nobody watches (cli._no_delegate, user_decides): the commands refuse, the page shows it
PROFILE_GROUP = "profile:"  # a profile's card's group, PROFILE_GROUP + its name: no role's name has a ':'
PROFILE_MODELS = [("local", "On this machine only", "Its model is served on this machine: what its agent reads never "
                   "leaves it."),
                  ("any", "The role's model", "It runs on its role's model as that is set, an API model through "
                   "Workbench's keyhole too.")]
HOLDS_SAYS = "its answers to the orchestrator are ids, counts and dates only, and it runs only with its network closed whole"
PROFILE_PRIVATE = [("yes", "Yes", f"Holds your data: {HOLDS_SAYS}."),
                   ("no", "No", "Holds none of your data: its answers may carry words, and its network reaches its "
                    "model's one port.")]
# `fixed` with model local: context.profile_holds_data counts every "local" profile as holding data
HOLDS_LOCAL = f"Holds your data: yes, as every profile on this machine's model does: {HOLDS_SAYS}."
PROFILE_NONE = ("No sandbox profile yet. A profile is a sandboxed agent with exactly one MCP server (your mail in an "
                "Emacs of its own, a browser), reached over a unix socket.")
HIDDEN_ABOUT = ("Every subagent's lane hides these for reading and writing, beyond the credentials, mail and browser "
                "files it hides by name. A change holds from each task's next round.")


def _role_runs_said(name: str, row: dict, r: dict, m: dict | None, api_name: dict, api_prov: dict) -> str:
    """Where role ``name`` runs now, in a sentence's middle ("runs on DeepSeek V4.1 Flash through Deep
    Infra"): its GPU model or the router's pick, its API model and provider, or both, by its Runs on as
    Every role on holds it (routes.role_runs, `use`); a role that makes media says so."""
    if gen := routes.generator_of(name, {"roles": {name: row}}):
        return f"makes {routes.MAKES[gen[0]]} with {gen[1]}, no subagent"
    use = r.get("use")
    runs = use if use in ("gpu", "api") else routes.role_runs({"busy": r.get("busy"), "roles": {name: row}}, name)
    pin = row.get("gpu") or routes.AUTO
    named = {g["id"]: g.get("label") or g["id"] for g in (m or {}).get("gpu") or [] if isinstance(g, dict) and g.get("id")}
    gpu = "this machine's GPU, the router's pick" if pin == routes.AUTO else f"{named.get(pin, pin)}, on the GPU"
    api = row.get("api")
    on_api = f"{api_name.get(api) or api} through {api_prov.get(api) or api.split('/', 1)[0]}" if api else ""
    if runs == "api":
        return f"runs on {on_api}" if api else "runs on the API, with no API model yet"
    if runs == "both" and api:
        return f"runs on {gpu}, and on {on_api} while the GPU is busy"
    return f"runs on {gpu}"


def _profile_rows(d: dict, ctx: dict) -> list[dict]:
    """A profile's card (`wb profiles --json`'s row ``d``): its state as `wb profiles` says it and its
    description; its Model, Holds your data (fixed with model local) and Role, the role's model said; the
    door cards that ask it; under More its server and socket, and Remove. A file wb can't follow: its
    state and Remove alone."""
    from . import profiles
    name = d["profile"]
    g = f"{PROFILE_GROUP}{name}"
    state = "Ready: it can run now." if d.get("ok") else f"Can't run now: {d.get('why') or 'wb profiles says why'}."
    out = [{**_info(f"profile-{name}", g, label_of(f"profile-{name}"), state), "card": name, "section": "sandboxes",
            **({} if d.get("ok") else {"ask": True})}]
    if "model" not in d:  # its file can't be followed: nothing of it to show or change
        out.append(_remove_profile_row(name, g))
        return out
    if d.get("description"):
        out.append(_info(f"pabout-{name}", g, label_of(f"pabout-{name}"), d["description"]))
    local = d["model"] == "local"
    out.append(_choice(f"pmodel-{name}", g, label_of(f"pmodel-{name}"), PROFILE_MODELS, d["model"], caption="Model"))
    held = _choice(f"pprivate-{name}", g, label_of(f"pprivate-{name}"), PROFILE_PRIVATE,
                   "yes" if local or d.get("private") else "no", caption="Holds your data")
    if local:
        held.update(fixed=True, says=HOLDS_LOCAL)
    out.append(held)
    role = d.get("role") or routes.ROLES[0]
    r = ctx.get("r")
    if r is None:  # the roles unreadable: the role said, nothing offered (roles-why says why)
        out.append(_info(f"prole-{name}", g, label_of(f"prole-{name}"), f"Role: {routes.label(role)}."))
    else:
        stops = [(n, label, f"{label} {_role_runs_said(n, row, r, ctx['m'], ctx['api_name'], ctx['api_prov'])}.")
                 for n, label, row in ctx["roles"] if not routes.generator_of(n, {"roles": {n: row}})]
        if role not in [v for v, _, _ in stops]:
            stops.append((role, f"{role} (not one of your roles)", f"{role} isn't one of your roles: pick one, or it can't run."))
        out.append(_choice(f"prole-{name}", g, label_of(f"prole-{name}"), stops, role, caption="Role"))
    doors = d.get("cards") or []
    text = ("Cards that ask it: " + "; ".join(
        f"{c['card']} ({', '.join(c['server_tools'])} alone)" if c.get("server_tools") else f"{c['card']} (every tool of its server)"
        for c in doors) + "." if doors else "No door card asks it: only a conversation opened on it uses it.")
    out.append(_info(f"pcards-{name}", g, label_of(f"pcards-{name}"), text))
    sock = d.get("socket")
    where = (f"at {sock}" + (" (the default, from its name)" if sock == str(profiles.default_socket(name)) else "")
             if sock else "at the default socket, which this login can't place (no runtime directory)")
    out.append({**_info(f"pserver-{name}", g, label_of(f"pserver-{name}"), f"Its server is {d['server']}, reached {where}."),
                "more": True})
    out.append(_remove_profile_row(name, g))
    return out


def _remove_profile_row(name: str, group: str) -> dict:
    return {"key": f"premove-{name}", "group": group, "label": label_of(f"premove-{name}"), "kind": "action", "more": True,
            "text": "Deletes this profile's file. Its server, its socket and the cards that name it are untouched.",
            "choices": [{"value": "remove", "label": "Remove profile", "says": "Removes the profile."}]}


def _net_row() -> dict:
    """Whether this machine closes a sandboxed agent's network whole (profiles.net_line's rule, in the
    page's words): a profile that holds the user's data runs only where it can."""
    from . import lane
    try:
        if lane.kind() == "seatbelt":
            return _info("sandbox-net", "sandboxes", LABELS["sandbox-net"], "This Mac closes a sandboxed agent's network "
                         "whole: Seatbelt's sealed profile lets it reach its model alone.")
        why = context.profile_net_why()
    except (OSError, RuntimeError, ValueError) as e:
        why = f"wb couldn't ask: {e}"
    if not why:
        return _info("sandbox-net", "sandboxes", LABELS["sandbox-net"], "This machine closes a sandboxed agent's "
                     "network whole: a namespace of its own, nothing in it but its loopback and its model.")
    return {**_info("sandbox-net", "sandboxes", LABELS["sandbox-net"], f"This machine can't close a sandboxed agent's "
                    f"network whole: {why}. A profile that holds your data can't run here until it can; one that "
                    "doesn't runs with its network limited to its model's port."), "ask": True}


def _ready_row() -> dict:
    """What a program opening a sandboxed conversation for the user needs first (the owner's first
    /sandbox from the emacs-os commander, 2026-12-07: both stopped it before it worked): New chat on
    (chat.new_chat, else 403 `new_chat_off`) and a delegate's token (`authority: "user"`, #1724).
    Either missing is said with where to fix it; the switch and the tokens keep their own rows."""
    from . import chat
    delegates = sorted(n for n, r in chat.agent_tokens().items() if r.get("authority") == "user")
    on = chat.new_chat_on()
    said = [("New chat is on" if on else "New chat is off: turn it on under Web app, or no conversation opens on a "
             "profile"),
            (f"delegate token{'' if len(delegates) == 1 else 's'}: {', '.join(delegates)}" if delegates else
             "no delegate token yet: a program that opens one for you (the emacs-os commander's /sandbox) needs one, "
             "made on the Connect page")]
    return {**_info("sandbox-ready", "sandboxes", LABELS["sandbox-ready"], "; ".join(said) + "."),
            **({} if on and delegates else {"ask": True})}


def _add_profile_row(ctx: dict) -> dict:
    """Add a profile's form (Add a role's pattern, behind the Sandboxes section's button): name, server,
    model, holds your data (model any alone: local always does), role, description and socket (optional)."""
    from . import profiles
    roles = [(n, label) for n, label, row in ctx.get("roles") or [] if not routes.generator_of(n, {"roles": {n: row}})] \
        or [(n, routes.LABELS[n]) for n in routes.ROLES]
    fields = [
        {"name": "name", "label": "Name", "kind": "text", "max": profiles.NAME_MAX, "hint": "e.g. mail",
         "pattern": f"^(?:{profiles.NAME_RE.pattern})$", "rule": profiles.NAME_SAID},
        {"name": "server", "label": "Its MCP server", "kind": "text", "max": 64, "hint": "e.g. emacs-mail",
         "pattern": "^[A-Za-z0-9-]{1,64}$", "rule": "1 to 64 letters, digits and hyphens"},
        {"name": "model", "label": "Model", "kind": "choice", "value": "local",
         "choices": [{"value": v, "label": lab, "says": says} for v, lab, says in PROFILE_MODELS]},
        {"name": "private", "label": "Holds your data", "kind": "choice", "value": "yes", "when": {"model": ["any"]},
         "choices": [{"value": v, "label": lab, "says": says} for v, lab, says in PROFILE_PRIVATE]},
        {"name": "role", "label": "Role", "kind": "select", "optional": True, "value": routes.ROLES[0],
         "choices": [{"value": n, "label": label} for n, label in roles]},
        {"name": "description", "label": "Description", "kind": "text", "optional": True,
         "max": profiles.DESCRIPTION_MAX, "hint": "one sentence"},
        {"name": "socket", "label": "Socket", "kind": "text", "optional": True, "max": profiles.SOCKET_MAX,
         "hint": "default: emacs-os-mcp's, from its name"}]
    return {"key": "add-profile", "group": "addprofile", "label": LABELS["add-profile"], "kind": "form",
            "text": "A sandboxed agent with exactly one MCP server, reached over a unix socket.",
            "fields": fields, "choices": [{"value": "add", "label": "Add", "says": "Adds the profile."}]}


def sandbox_rows(ctx: dict) -> list[dict]:
    """The Sandboxes section: this machine's line, a card per profile (_profile_rows), Add a profile.
    ``ctx``: _build's `r` (wb route --json, None unread), `m`, `roles`, `api_name`, `api_prov`."""
    from . import profiles
    out = [_net_row()]
    try:
        out.append(_ready_row())
    except (OSError, ValueError) as e:
        out.append(_note("sandbox-ready", "sandboxes", f"Whether New chat and a delegate token are in place can't be read: {e}"))
    try:
        found = profiles.detail()
    except Exception as e:  # noqa: BLE001 — one part's read: the rest of Settings is drawn all the same
        found = None
        out.append(_note("sandbox-why", "sandboxes", f"The sandbox profiles can't be read: {type(e).__name__}: {e}"))
    if found == []:
        out.append(_info("sandbox-none", "sandboxes", "Sandbox profiles", PROFILE_NONE))
    for d in found or []:
        out.extend(_profile_rows(d, ctx))
    out.append(_add_profile_row(ctx))
    return out


def hidden_rows() -> list[dict]:
    """Hidden from agents, Every subagent's card: the list (commands.json `hidden`, `wb hide`), each
    entry with what `wb hide` says of it and its Remove; where the list hides nothing here, why
    (cli._hide_gap); the open tasks whose own lane is off; and a path to hide."""
    try:
        entries = [e for e in context.commands_conf().get("hidden") or [] if isinstance(e, str)]
        unmet, breaking = dict(context.hidden_unmet()), dict(context.hidden_breaking())
        gap = cli._hide_gap()
        off = [] if gap else cli._lanes_off()
    except (OSError, RuntimeError, ValueError) as e:
        return [_note("hidden-why", "hidden", f"The hidden list can't be read: {e}")]
    n = len(entries)
    out = [{**_info("hidden", "hidden", LABELS["hidden"], HIDDEN_ABOUT), "brief": f"{n} path{'' if n == 1 else 's'}"}]
    if gap:
        out.append(_note("hidden-gap", "hidden", f"The list hides nothing on this machine now: {gap}."))
    for e in entries:
        place = context.hidden_place(e)[0]
        state = (f"Not hidden: {unmet[e]}." if e in unmet else f"Breaks tasks: {breaking[e]}." if e in breaking
                 else "Not there yet: kept for when it is." if place and not os.path.lexists(place)
                 else "Hidden from every subagent.")
        out.append({"key": f"unhide-{e}", "group": "hidden", "label": e, "kind": "action", "text": state,
                    **({"ask": True} if e in unmet or e in breaking else {}),
                    "choices": [{"value": "remove", "label": "Remove", "says": "Takes it off the list: every subagent "
                                 "may read and write it again, from each task's next round."}]})
    if off:
        out.append(_info("hidden-off", "hidden", "Lanes off", f"Not hidden from {', '.join(off)}: its lane is off "
                         "(a grant of every path)."))
    out.append({"key": "hide-add", "group": "hidden", "label": LABELS["hide-add"], "kind": "form",
                "text": "A file or directory no subagent then reads or writes, here or not yet.",
                "fields": [{"name": "path", "label": "Path", "kind": "text", "hint": "e.g. ~/Mail"}],
                "choices": [{"value": "hide", "label": "Hide", "says": "Adds it to the list."}]})
    return out


def _profile_argv(name: str, field: str, value: str) -> list[str]:
    """One field of profile ``name`` changed (`model`, `private` yes|no, `role`): `wb profiles add <name>
    … --force` rebuilt from its file as it is now (profiles.load), everything else as it says (its socket
    when it isn't the default, its description, its role), each value as `--flag=value` (a description
    that starts with "-" is no flag). ValueError for a file wb can't follow, or Holds your data on a local
    profile (it always does)."""
    from . import profiles
    p = profiles.load(name)
    if not p.ok:
        raise ValueError(f"profile {name}'s file can't be followed, so none of it changes here: {p.why}")
    if field == "private" and p.model != "any":
        raise ValueError(f"profile {name} runs on this machine's model, so it always holds your data")
    model = value if field == "model" else p.model
    private = value == "yes" if field == "private" else p.private
    role = value if field == "role" else p.role
    sock = str(p.socket) if p.socket != Path("") and p.socket != profiles.default_socket(name) else None
    return ["profiles", "add", name, f"--server={p.server}", f"--model={model}", *(["--private"] if private else []),
            *([f"--role={role}"] if role else []), *([f"--socket={sock}"] if sock else []),
            *([f"--description={p.description}"] if p.description else []), "--force"]


def _add_profile_argv(got: dict) -> list[str]:
    """Add a profile's wb call, its fields checked as `wb profiles add` checks them (ValueError says the
    first wrong one): never --force, so a name that has a file is wb's refusal, never a replacement."""
    from . import profiles
    val = {k: got.get(k).strip() if isinstance(got.get(k), str) else "" for k in
           ("name", "server", "model", "private", "role", "description", "socket")}
    if not profiles.valid_name(val["name"]):
        raise ValueError(profiles.NAME_SAID)
    if why := profiles.server_why(val["server"]):
        raise ValueError(why)
    model = val["model"] or "local"
    if model not in profiles.MODELS:
        raise ValueError(f"its model is local or any, not {model!r}")
    if val["role"] and not routes.CUSTOM_RE.match(val["role"]):
        raise ValueError(f"{val['role']!r} is no role's name")
    if val["socket"]:  # `~/…` as a shell would hand it over: the file keeps an absolute path
        val["socket"] = os.path.expanduser(val["socket"])
        if why := profiles.socket_why(val["socket"]):
            raise ValueError(why)
    if val["description"] and (why := profiles.description_why(val["description"])):
        raise ValueError(why)
    return ["profiles", "add", val["name"], f"--server={val['server']}", f"--model={model}",
            *(["--private"] if model == "any" and val["private"] != "no" else []),
            *([f"--role={val['role']}"] if val["role"] else []), *([f"--socket={val['socket']}"] if val["socket"] else []),
            *([f"--description={val['description']}"] if val["description"] else [])]


def _profile_said(name: str) -> str:
    """Profile ``name`` in a line, for its logged change's from and to (current): "none" with no file,
    "unreadable" for one wb can't follow, else what it says ("any, holds your data, role mail")."""
    from . import profiles
    p = profiles.load(name)
    if not p.ok:
        return "none" if "has no profile file" in p.why else "unreadable"
    held = "holds your data" if context.profile_holds_data(p) else "holds none of your data"
    return f"{p.model}, {held}, role {p.role or routes.ROLES[0]}"  # never its server's name (profiles' log rule)


# The Studio view's rows (the UX panel's spec, 2026-12-02; studio.py has the three truths): How
# you work (`page`: the text, its version and line count; a Save writes it through `wb studio page
# --set-file <tmp> --base <version>`, refused over a newer page, HTTP 409 with the page as it is
# now), the paid limit (a `number` in dollars a request, through `wb studio limit`), what the driver
# can use (`found`: found.json as `wb studio` wrote it from the driver's own shell, never probed
# here, with `defaults`, each media kind's engine Settings › Studio and media has as the default, #1751), its
# notes (`learned`: the driver's tool facts, each one's Drop the `studio.drop` action's choice, the
# click the yes, `wb studio learn --drop <id>`; and `user_notes`, wb notes, Asking's answers to
# offers and every declined one, each Drop the `studio.user-drop` action's, `wb notes drop <id>`,
# #1751), How it will choose (`choose`, and whether the page changed
# after it was written) and Asking first (`studio.asks`, kind `asking`: the level and every topic's
# verdict, each topic's toggle writing its line in How you work; the level's row `studio.level`, in
# Agents and roles: #1720).
# Read from small files in-process, never a child: GET /api/settings?group=studio is this alone
STUDIO_FOUND, STUDIO_NOTES, STUDIO_CHOOSE = "studio.found", "studio.learned", "studio.choose"
STUDIO_DROP, STUDIO_ASKS, STUDIO_POINTER = "studio.drop", "studio.asks", "studio-pointer"
STUDIO_USER_DROP = "studio.user-drop"  # a wb note's Drop, by its id (#1751)
# Asking first's stops (#1720, the owner's, 2026-12-04): Never, Normal, Careful, and his words, studio.LEVEL_SAYS;
# Custom (#1747), every topic's switch unlocked from the level it was on
ASK_LEVEL_LABELS = {"never": "Never", "normal": "Normal (default)", "careful": "Careful", "custom": "Custom"}


# the levels' words in the page's voice, the driver by name: studio.LEVEL_SAYS is the owner's, in the
# driver's first person ("I ask only before…"), under a line that names it ("How often Claude stops to
# ask"), so the card changed voice from one line to the next (the unslop judge, 2026-12-04)
ASK_LEVEL_SAYS = {"never": "{who} never stops to ask: it tells you what it did.",
                  "normal": "{who} asks only before posting to GitHub, merging, using a real person's likeness, "
                            "or erasing something for good.",
                  "careful": "{who} also asks before anything that spends, installs, changes a setting or runs "
                             "long on the GPU."}
# a topic's words on the card, where studio.TOPICS' (`wb studio asks`, the driver's) name commands,
# flags and rows the page renamed ("wb patch send", "--model", "Agents", "the driver pin"; the unslop
# judge, 2026-12-04); a topic not here is said as studio.TOPICS says it
ASK_ABOUT = {
    "github": "Posting to GitHub for you: issues, pull requests, comments, pushes, your local fixes, the outbox, "
              "publishing media",
    "spend": "Spending money: a role or a task on an API model, raising the API day cap or turning it off, deep "
             "workflows on the API, paid services and media",
    "roles": "Changing a role's model, thinking or fallback, what runs when the GPU is busy, Every role on, or the "
             "orchestrator model",
    "installs": "Installing or downloading tools, media engines or models",
    "settings": "Changing a setting: a row on this page, Optimize's findings, deep workflows on or off",
    "updates": "Updating the tools the orchestrator agent uses"}
# a topic's line as Recent changes says it (the page's switch words, not How you work's keys)
ASK_MODE_WORDS = {"never": "Don't ask", "always": "Ask", "default": "as the level sets"}


def _ask_about(topic: str) -> str:
    from . import studio
    return ASK_ABOUT.get(topic) or (studio.TOPICS.get(topic) or (topic,))[0]


def _ask_levels(who: str = "Claude or OpenCode") -> list:
    from . import studio
    return [(v, ASK_LEVEL_LABELS[v], story.fill(ASK_LEVEL_SAYS[v], {"who": who}) if v in ASK_LEVEL_SAYS
             else studio.LEVEL_SAYS[v]) for v in studio.CHOICES]


def _ask_said(level: str, custom: bool) -> str:
    """The level in the card's and the row's words: `Normal`, or `Custom (from Normal)` (#1747)."""
    name = ASK_LEVEL_LABELS[level].removesuffix(" (default)")
    return f"Custom (from {name})" if custom else name


ASK_LEVEL_ABOUT = "How often {who} stops to ask you before it acts."
# the Settings rows that mirror a topic (studio.MAPPED), drawn in the card as that topic's control in
# place of its switch (their stops say more), and the rows drawn under a topic beside its control
ASK_MIRROR = {"github": "upstream", "coding": "coding", "updates": "tool-updates"}
ASK_UNDER = {"github": ("outbox",), "spend": ("studio.limit",)}
# How you work's pointer in Studio: Asking first's lines live in its Asking section, the card in Settings
ASKING_POINTER = "When to ask you before acting is set in Settings; your rules for it go in this text under an Asking heading."
STUDIO_UNIT = "usd-request"  # the paid limit's unit: dollars a request ($ … a request), never a day
STUDIO_POINTER_TEXT = "Pictures, sound and video have a view of their own."  # media not read (wb models failed)
STUDIO_NONE_TEXT = "No engine makes {what} yet."  # the kinds with none: Studio is where one is found
STUDIO_READ_ONLY = ("found", "learned", "choose")  # kinds with nothing to write: the page's are its own


def _driver_key(looked: str | None = None) -> str:
    """story.DRIVERS' name for the driver the studio rows name: the page's own (chat.driver_state:
    the live listener, else the thread's newest driver); when that is no one in particular, the
    driver that last looked (``looked``, found.json's `who`), else the one host installed (the
    OpenCode plugin or Claude Code's mod), else `any`, as studio.ts falls back to (the asks row's
    `who`): the install's guess named Claude Code wherever the plugin wasn't (the owner,
    2026-12-02: "a workbench orchestrator may technically be anything"). The install alone named OpenCode in the asks and the limit while the
    page's cards said Claude, with both drivers here and Claude Code listening (the PR B review,
    2026-12-02)."""
    try:
        got = chat.driver_state()["driver"]
    except (OSError, ValueError, KeyError, TypeError):
        got = "any"
    if got != "any":
        return got
    # nobody listening: the driver that last looked (found.json's `who`) wrote what the cards show,
    # so its name heads them; the install alone titled them OpenCode under "Written by Claude"
    # (2026-12-02, the integrated branch's own look)
    if key := {"Claude": "claude-code", "OpenCode": "opencode", "Antigravity": "agy"}.get(looked or ""):
        return key
    oc, cc = _opencode_path(), cli.mod_listed()
    return "opencode" if oc and not cc else "claude-code" if cc and not oc else "any"


def _newest_change(key: str) -> dict | None:
    """``key``'s newest settings-changes.jsonl row, whatever its age (`changed` stops at a week):
    {ts, by}, None for none in the tail."""
    for r in reversed(store.read_jsonl_tail(chat.changes_path(), CHANGES_TAIL)):
        k = r.get("key") if isinstance(r, dict) else None
        # a topic's Asking line is a write of How you work too (#1720): its clash names who made it
        hit = k == key or (key == STUDIO_PAGE and isinstance(k, str) and k.startswith(STUDIO_ASK))
        if hit and isinstance(r.get("ts"), (int, float)):
            return {"ts": r["ts"], "by": str(r.get("by") or "")}
    return None


def _limit_says(v: float | None, who: str) -> str:
    from . import studio
    if v is None:
        # drawn under the spend topic (the owner-approved review, 2026-12-04): its switch is the rest
        return f"Off: the switch above decides whether {who} asks before spending."
    return f"{who} pays without asking up to {studio.money(v)} a request, on a service you named."


def studio_rows(driver: str | None = None) -> list[dict]:
    """The `studio` group's rows, read now (none cached: small files), ``driver`` story.DRIVERS'
    name for the words (default: _driver_key). A file that can't be read is a `note` row, and the
    rest are still drawn."""
    from . import story, studio
    out: list[dict] = []
    try:
        text, version = studio.page()
        try:
            mtime = studio.page_path().stat().st_mtime
        except OSError:
            mtime = None
        found = studio.read_found()
        try:
            studio.move_declined()  # declined offers in one store, wb notes (#1751)
        except OSError:
            pass  # read as they are: the move waits for a write that can be made
        notes = list(reversed(studio.notes()))  # newest first, as the view and `wb studio learned` list them
        yours = cli.user_notes()  # wb notes' order: the numbers `wb notes drop N` takes
    except OSError as e:
        return [_note("studio-why", "studio", f"Studio can't be read: {e}")]
    driver = driver or _driver_key(found.get("who") if isinstance(found, dict) else None)
    who = story.DRIVERS.get(driver, story.DRIVERS["any"])["who"]
    lines = studio.line_count(text)
    edited = _newest_change(STUDIO_PAGE)
    view = studio.view_texts(driver)
    # the view's own words ride on its first row: its opening line, the footer and the driver they name
    out.append({"key": STUDIO_PAGE, "group": "studio", "label": label_of(STUDIO_PAGE), "kind": "page",
                "value": text, "version": version, "lines": lines, "max": studio.PAGE_MAX, "ts": mtime,
                "edited": edited, "brief": studio.lines_word(lines) if version else "not written",
                "intro": view["intro"], "precedence": view["precedence"], "who": who,
                "pointer": ASKING_POINTER})
    now = store.now()
    out.append({"key": STUDIO_FOUND, "group": "studio", "label": f"What {who} can use", "kind": "found",
                "value": None, "found": found, "defaults": media_defaults(),
                "age": max(0.0, now - float(found["ts"])) if found and isinstance(found.get("ts"), (int, float)) else None})
    out.append({"key": STUDIO_NOTES, "group": "studio", "label": f"{who}'s notes", "kind": "learned",
                "value": None, "notes": notes, "user_notes": yours})
    if notes:
        out.append({"key": STUDIO_DROP, "group": "studio", "label": f"Drop one of {who}'s notes", "kind": "action",
                    "text": f"Drop one of {who}'s notes (wb studio learn --drop <id>).",
                    "choices": [{"value": n["id"], "label": "Drop", "says": n["text"]} for n in notes]})
    if yours:
        out.append({"key": STUDIO_USER_DROP, "group": "studio", "label": "Drop one of your standing notes", "kind": "action",
                    "text": "Drop one of your standing notes (wb notes drop <id>).",
                    "choices": [{"value": n["id"], "label": "Drop", "says": n["text"]} for n in yours]})
    choose_ts = (found or {}).get("choose_ts")
    changed_at = max([t for t in (mtime, (edited or {}).get("ts")) if isinstance(t, (int, float))], default=None)
    out.append({"key": STUDIO_CHOOSE, "group": "studio", "label": f"How {who} will choose", "kind": "choose",
                "value": None, "choose": [x for x in (found or {}).get("choose") or [] if isinstance(x, str)],
                "ts": choose_ts if isinstance(choose_ts, (int, float)) else None,
                # the page changed after the lines were written: the view says so beside their age
                "stale": bool(version and isinstance(choose_ts, (int, float)) and changed_at is not None
                              and changed_at > choose_ts + 1)})
    return out


def asking_rows(driver: str | None = None) -> list[dict]:
    """Asking first's card (#1720), Settings' `asking` group after the role cards (the owner-approved
    Studio vs Settings review, 2026-12-04): the level (`studio.level`, Never / Normal / Careful /
    Custom, #1747), every topic's verdict with its switch (`studio.asks`), and the paid limit
    (`studio.limit`, drawn under `spend`: a threshold for when to ask). The rows that mirror a
    topic (ASK_MIRROR: Posting to GitHub, Orchestrator coding, Keep tools up to date) are made with
    the rest of the table in this group, and the card draws each as its topic's control. Read from
    small files in-process; a file that can't be read is a `note` row."""
    from . import story, studio
    try:
        text, version = studio.page()
        lim = studio.limit()
        found = studio.read_found()
    except OSError as e:
        return [_note("asking-why", "asking", f"Asking first can't be read: {e}")]
    driver = driver or _driver_key(found.get("who") if isinstance(found, dict) else None)
    who = story.DRIVERS.get(driver, story.DRIVERS["any"])["who"]
    # Custom (#1747): `level` stays the base preset, `custom` says the switches are unlocked, and
    # `drops` is what choosing each preset would drop now (the card's inline confirm lists it)
    level, custom = studio.ask_level(), studio.is_custom(text)
    chosen = studio.CUSTOM if custom else level
    said = _ask_said(level, custom)
    out = [_choice(STUDIO_LEVEL, "asking", label_of(STUDIO_LEVEL), _ask_levels(who), chosen,
                   about=ASK_LEVEL_ABOUT.format(who=who), brief=f"{label_of(STUDIO_LEVEL)}: {said}")]
    verdicts = studio.asks_all(text)
    on = [k for k, v in verdicts.items() if v["before"]]
    out.append({**_info(STUDIO_ASKS, "asking", studio.LEVEL_LABEL,
                        f"{studio.LEVEL_LABEL}: {said}. Asks before: {', '.join(on) or 'nothing'}."),
                "kind": "asking", "value": None, "level": level, "custom": custom,
                "drops": {lv: studio.preset_drops(lv, text) for lv in studio.LEVELS},
                "levels": out[0]["choices"], "topics": [{"topic": k, **v, "about": _ask_about(k)} for k, v in verdicts.items()],
                "unknown": studio.unknown_lines(text), "version": version,
                "mirror": dict(ASK_MIRROR), "under": {k: list(v) for k, v in ASK_UNDER.items()},
                "brief": f"{said} · asks before {len(on) or 'nothing'}", "who": who})
    out.append(_number(STUDIO_LIMIT, "asking", label_of(STUDIO_LIMIT), lim, STUDIO_UNIT, _limit_says(lim, who)))
    return out


def annotate(rows: list[dict]) -> list[dict]:
    """``rows`` with `changed` {ts, by} on each changed within CHANGED_FOR (#1355)."""
    last = changed()
    for r in rows:
        if r.get("key") in last:
            r["changed"] = last[r["key"]]
    return rows


KEPT_NAMES = 4  # the servers kept from agents named on the line, then "+N"


def kept_words(kept: list[str]) -> str:
    """What is kept from agents, short (the UX panel's spec, 2026-12-02: the run of server names
    shown here and in Studio with opposite meanings): the skills a count, the connected servers a
    count with the first KEPT_NAMES names, the rest as context.setup_said says them."""
    skills = next((k.split(" ", 1)[0] for k in kept if re.match(r"\d+ skills? kept out by name", k)), None)
    servers = [k.removeprefix("MCP server ") for k in kept if k.startswith("MCP server ")]
    rest = [k for k in kept if not k.startswith("MCP server ") and not re.match(r"\d+ skills? kept out by name", k)]
    parts = [f"{skills} skill{'' if skills == '1' else 's'}"] if skills else []
    if servers:
        more = f" +{len(servers) - KEPT_NAMES}" if len(servers) > KEPT_NAMES else ""
        parts.append(f"{len(servers)} MCP server{'' if len(servers) == 1 else 's'} "
                     f"({', '.join(servers[:KEPT_NAMES])}{more})")
    return ", ".join(parts + rest)


def _fresh(fresh: bool) -> dict:
    global _cache
    with _READ:
        c = _cache
        if fresh or c is None or time.monotonic() - c["at"] >= ROWS_CACHE_S:
            c = _cache = _build()
        return c


def rows(fresh: bool = False) -> list[dict]:
    """Every admin row, in GROUPS' order; kept ROWS_CACHE_S, `fresh` reads again. A row changed
    within CHANGED_FOR carries `changed` {ts, by}: its newest change (#1355)."""
    return annotate(copy.deepcopy(_fresh(fresh)["rows"]))


def reads(fresh: bool = False) -> dict:
    """The rows' reads, from the same cache: {"routes": `wb route --json` or None, "models": `wb
    models --json` or None}, for the Stats view's names (#1280's GET /api/stats)."""
    c = _fresh(fresh)
    return copy.deepcopy({"routes": c["routes"], "models": c["models"]})


def drop() -> None:
    """Forget the cached rows: the next rows() reads again."""
    global _cache
    with _READ:
        _cache = None


def _number_value(value) -> float | None:
    """A number row's value: a positive finite number, or None for off (None, "", "off")."""
    if value is None or (isinstance(value, str) and value.strip().lower() in ("", "off")):
        return None
    if isinstance(value, bool):
        raise ValueError("a number, or off")
    try:
        v = float(value.strip().replace(",", ".")) if isinstance(value, str) else float(value)
    except (TypeError, ValueError):
        raise ValueError("a number, or off") from None
    if not (v > 0 and math.isfinite(v)):
        raise ValueError("a positive number, or off")
    return v


def _argvs(row: dict, value) -> list[list[str]]:
    """Every wb call ``value`` on ``row`` makes, in order: one, but Add a role's (_add_argvs), which
    adds the role and then sets the side its form chose (2026-12-04)."""
    if row["key"] == "add-role":
        return _add_argvs(_form_value(row["key"], value))
    return [_argv(row, value)]


def _form_value(key: str, value) -> dict:
    try:
        got = json.loads(value) if isinstance(value, str) else None
    except ValueError:
        got = None
    if not isinstance(got, dict):
        raise ValueError(f"{key} takes its fields as one JSON object")
    return got


def _argv(row: dict, value) -> list[str]:
    """The (first) wb call for ``value`` on ``row`` (the pane's), after the value is checked:
    ValueError when it isn't one the row takes."""
    key, kind = row["key"], row["kind"]
    if kind in ("info", "note", *STUDIO_READ_ONLY):
        raise ValueError(f"{key} is read-only")
    if kind == "page":  # How you work's Save: {text, base} as one JSON string (studio_rows)
        return _page_argv(value)
    if kind == "asking":  # a topic's toggle on Studio's Asking first card: {topic, mode, base} (#1720)
        return _ask_argv(value)
    if kind == "form":  # Add a role (#1625), a role's Used for and skill upload (#1652): fields as one JSON string
        got = _form_value(key, value)
        if key == "add-profile":  # Sandboxes (2026-12-07): its fields; a path to hide, the hidden list's
            return _add_profile_argv(got)
        if key == "hide-add":
            path = got.get("path").strip() if isinstance(got.get("path"), str) else ""
            if not path:
                raise ValueError("a path to hide: a file or a directory")
            return ["hide", "--", path]
        head, _, role = key.partition("-")
        if head == "args":  # a started server's options (wb model args): one string, split by wb
            text = got.get("args")
            if not isinstance(text, str) or len(text) > ARGS_MAX:
                raise ValueError(f"server options are one line of text, up to {ARGS_MAX:,} characters")
            return ["model", "args", role, "--", text.strip()] if text.strip() else ["model", "args", role, "--clear"]
        if head == "usedfor":
            if why := routes.used_for_why(role, got.get("used_for")):
                raise ValueError(why)
            return ["route", role, "--used-for", got["used_for"].strip()]
        if head == "skillup":
            return ["route", role, "--skill-from", str(_uploaded(role, got.get("skill")))]
        return _add_argvs(got)[0]
    if kind == "number" and key == STUDIO_LIMIT:
        # wb studio limit's own rule: _number_value read "1,000" as a decimal comma, $1, past
        # parse_limit's thousands-comma refusal (the PR B review, 2026-12-02)
        from . import studio
        if isinstance(value, bool) or not (value is None or isinstance(value, (str, int, float))):
            raise ValueError("dollars (2, 0.50), or off")
        v = None if value is None else studio.parse_limit(str(value))
        return ["studio", "limit", "off" if v is None else f"{v:.2f}".rstrip("0").rstrip(".")]
    if kind == "number":
        v = _number_value(value)
        return ["route", "cap", "off" if v is None else f"{v:g}"]
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)  # a choice posted as a number
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} takes one of its choices")
    value = value.strip()
    if value not in {c["value"] for c in row["choices"]}:
        # any id where the row says so; never one wb would read as a flag
        if not row.get("other") or value.startswith("-") or any(ch.isspace() for ch in value):
            raise ValueError(f"{value!r} isn't one of {key}'s choices")
    head, _, rest = key.partition("-")
    if key in ("agents", "busy"):
        return ["route", "all" if key == "agents" else "busy", value]
    if key in ("coding", "workflows", "progress", "splash", "decide"):
        return [key, value]
    if key == "decide-via":
        return ["decide", "via", value]
    if key == "deep-side":
        return ["workflows", "side", value]
    if key == "probe":
        return ["experiment", "probe", value]
    if key == "optimize":
        return ["optimize", "start"]
    if key == "upstream":
        return ["upstream", "mode", value]
    if key == "theme":
        return ["server", "theme", value]
    if key == "lang":
        return ["server", "lang", value]
    if key == "web-answers":
        return ["server", "answers", value]
    if key == "web-mirror":
        return ["server", "mirror", value]
    if key == "newchat":
        return ["server", "newchat", value]
    if key == "web-boot":
        return ["server", "boot", value]
    if key == "web-carry-on":
        return ["server", "carry-on", value]
    if key == "web-live":
        return ["server", "live", value]
    if key == "web-restart":
        return ["server", "restart"]
    if key == "console-stop":  # the Console's (2026-12-06): the switch, a check or an update, the log's level
        return ["server", "off"]
    if key == "console-start":
        return ["server", "on"]
    if key == "console-update":
        return ["update", "--check" if value == "check" else "--when-idle"]
    if key == "log-level":
        return ["logs", "level", value]
    if key == "tool-updates":
        return ["studio", "updates", value]
    if key == STUDIO_LEVEL:
        return ["studio", "level", value]
    if key == "outbox":
        return ["upstream", "send" if value == "send" else "drop"]
    if key == "driver":
        return ["route", "driver", value]
    if key == STUDIO_DROP:  # a note's Drop, by its id: never a number, which a note added meanwhile moves
        return ["studio", "learn", "--drop", value]
    if key == STUDIO_USER_DROP:  # a wb note's, by its id as well (#1751)
        return ["notes", "drop", value]
    if head == "run":
        return ["run", "stop" if value == "stop" else "report", rest]
    if head == "mine":  # Customize (#1463 P6): mine-card-<name>, mine-flow-<name>
        kind, _, name = rest.partition("-")
        return [kind, "diff" if value == "diff" else "reset", name]
    if head == "remove":
        return ["route", "remove", rest]
    if head == "undo":  # #1733: a learned change undone from its card
        return ["route", "undo", rest]
    if head == "skills":
        return ["route", rest, "--skills", value]
    if head == "gen":
        return ["route", rest, "--generator", value]
    if head == "does":  # What it does (2026-12-04): Writes, or a kind's engine, the row's `pick`
        return ["route", rest, "--generator", routes.GENERATOR_NONE if value == "write" else f"{value}:{row['pick'][value]}"]
    if head == "fallback":
        return ["route", rest, "fallback", value]
    if head == "role":  # Runs on (2026-12-04): Both is the GPU with its busy-GPU rule api; GPU clears that rule
        if value == "both":
            return ["route", rest, "gpu", "--busy", "api"]
        return ["route", rest, value, *(["--busy", "wait"] if value == "gpu" and row.get("gpu_busy") == "api" else [])]
    if head == "follow":  # follow-<workflow role>: own|follow (#1652)
        return ["route", rest, value]
    if head == "gpu":
        return ["route", rest, "--gpu", value]
    if head == "api":
        return ["route", rest, "--api", value]
    if head == "think":
        return ["route", rest, "--thinking", value]
    if head == "review":
        return ["route", rest, "--thinking-review", value]
    if head == "size":
        return ["model", "sizes", rest, *([] if value == "all" else [value])]
    if head == "media":
        return [next(cmd for kind, _, cmd in MEDIA if kind == rest), "--default", value]
    if head == "ocskill":
        return ["skill", "opencode", rest, value]
    if head in ("pmodel", "pprivate", "prole"):  # a sandbox profile's field (2026-12-07): its file rebuilt
        return _profile_argv(rest, {"pmodel": "model", "pprivate": "private", "prole": "role"}[head], value)
    if head == "premove":
        return ["profiles", "remove", rest]
    if head == "unhide":  # a hidden-list entry's Remove, by the entry as the list has it
        return ["hide", f"--remove={rest}"]
    raise KeyError(key)  # a row this table makes but writes nothing for: never shipped


def _page_argv(value) -> list[str]:
    """How you work's write for the page's Save, ``value`` {"text", "base"} as one JSON string:
    the text written to a file under $WB_HOME/studio/ (apply() removes it after the call), then
    `wb studio page --set-file <it> --base <base>`, with --allow-empty for an emptied page (the
    user's Save of an empty box is their ask). ValueError for any other shape or a page past
    studio.PAGE_MAX."""
    from . import studio
    try:
        got = json.loads(value) if isinstance(value, str) else None
    except ValueError:
        got = None
    if not isinstance(got, dict) or not isinstance(got.get("text"), str) or not isinstance(got.get("base"), str):
        raise ValueError(f"{STUDIO_PAGE} takes {{text, base}} as one JSON object")
    text, base = got["text"], got["base"].strip()
    if not re.fullmatch(r"[0-9a-f]{0,64}", base):
        raise ValueError("base is the version the page was read at ('' for not written)")
    data = text.encode("utf-8", errors="replace")
    if len(data) > studio.PAGE_MAX:
        raise ValueError(f"How you work holds {studio.PAGE_MAX:,} bytes at most, not {len(data):,}")
    studio.state_dir().mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="page-", suffix=".md", dir=studio.state_dir())
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return ["studio", "page", "--set-file", tmp, "--base", base, *([] if text.strip() else ["--allow-empty"])]


def _ask_argv(value) -> list[str]:
    """A topic's toggle on the Asking first card, ``value`` {"topic", "mode", "base"} as one JSON
    string: `wb studio ask <topic> never|always|default --base <base>`, the click the user's own
    words (the web's child is no model: no --said needed). ValueError for any other shape."""
    from . import studio
    try:
        got = json.loads(value) if isinstance(value, str) else None
    except ValueError:
        got = None
    if not isinstance(got, dict) or got.get("topic") not in studio.TOPICS or got.get("mode") not in studio.ASK_MODES \
            or not isinstance(got.get("base"), str) or not re.fullmatch(r"[0-9a-f]{0,64}", got["base"].strip()):
        raise ValueError(f"{STUDIO_ASKS} takes {{topic, mode, base}} as one JSON object: a topic, "
                         f"{'|'.join(studio.ASK_MODES)}, the page version read")
    return ["studio", "ask", got["topic"], got["mode"], "--base", got["base"].strip()]


def _page_file(argv: list[str]) -> Path | None:
    """The file _page_argv wrote for ``argv``, None for any other call."""
    return Path(argv[3]) if argv[:3] == ["studio", "page", "--set-file"] else None


def _said(argv: list[str], ok: bool, out: str, err: str) -> str:
    said = _last(out) if ok else (_last(err) or _last(out))
    return said or ("done" if ok else "wb refused, and said nothing")


# the `studio.` keys Settings draws (Asking first's card, its `asking` group): a write of one answers
# with every row, as Settings draws the answer whole (studio_rows alone emptied its table: the
# core's review, 2026-12-03)
ASKING_KEYS = ("studio.level", "studio.asks", "studio.limit")  # STUDIO_LEVEL, STUDIO_ASKS, STUDIO_LIMIT


def studio_only(key: str) -> bool:
    """Whether a write of ``key`` is answered with studio_rows alone (the Studio view's, read
    in-process): a `studio.` row in the studio group, never Asking first's (ASKING_KEYS)."""
    return key.startswith("studio.") and key not in ASKING_KEYS


def console_only(key: str) -> bool:
    """Whether a write of ``key`` can be answered with console_rows alone (the Console's card, read
    in-process): a press there never needs the whole table's two wb children, and a Restart's
    answer must reach the page before the server goes."""
    return key in CONSOLE_KEYS


def _row(key: str) -> dict:
    # a studio or Asking first row read now, as both are cheap: never the whole table's children for a Save;
    # the Console's too, and as it stands now (Stop pressed twice, a level set in a terminal meanwhile)
    rows = (asking_rows() if key in ASKING_KEYS else studio_rows()) if key.startswith("studio.") \
        else console_rows() if key in CONSOLE_KEYS else _fresh(False)["rows"]
    row = next((x for x in rows if x["key"] == key), None)
    if row is None:
        raise KeyError(key)
    return row


def _uploaded(role: str, text) -> Path:
    """The web app's SKILL.md for ``role`` (#1652) written where `wb route --skill-from` reads it:
    $WB_HOME/uploads/<role>-<hash>/SKILL.md, the same text the same directory. ValueError for no
    text, too long, or none with a name in its frontmatter (wb's checks follow: lint and scan)."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("choose a SKILL.md to upload")
    if len(text) > SKILL_UPLOAD_MAX:
        raise ValueError(f"a SKILL.md is up to {SKILL_UPLOAD_MAX:,} characters, not {len(text):,}")
    if not re.search(r"^---\n(?:.*\n)*?name:\s*\S", text, re.M):
        raise ValueError("that file isn't a SKILL.md: its frontmatter (--- … ---) names no skill (name: …)")
    at = store.home() / "uploads" / f"{role}-{hashlib.sha256(text.encode()).hexdigest()[:12]}"
    at.mkdir(parents=True, exist_ok=True)
    (at / "SKILL.md").write_text(text)
    return at / "SKILL.md"


def with_said(argv: list[str], said: str | None) -> list[str]:
    """``argv`` with the user's words (`wb settings set … --said`, #1733's second review) as its wb
    route's --said: a role's row, busy, a removal or an Undo. ValueError for a row whose wb call
    writes no line of the user's (the cap, the Agents switch, the driver, any row not a route's)."""
    if said is None:
        return argv
    if argv[0] != "route" or argv[1] in ("cap", "all", "driver"):
        if (tmp := _page_file(argv)) is not None:
            tmp.unlink(missing_ok=True)  # How you work's text, written for a call that won't run
        raise ValueError("--said goes with a role's row, busy, a removal or an Undo (they write the user's line "
                         "in How you work)")
    return [*argv, "--said", said]


def apply(key: str, value, by: str = "web", via: str | None = None, said: str | None = None) -> dict:
    """Set ``key`` to ``value`` through its wb command: {"ok", "said", "help"?, "detail"?, "page"?}
    (`page`: a refusal in the page's words, or a note to a change that went through: page_line)
    (`detail`: a run's Summary, its report, cut at RUN_DETAIL_CHARS). KeyError for no
    such row, ValueError for a value it doesn't take (nothing runs for either); `ok` false is wb's
    refusal, `said` its line. `help`, when the value chosen needs Claude's help to work (HELP).
    `by` (BY): "web", the user's click, never gated; "claude", run as its caller (child_env).
    ``via``: the delegate whose token asked (#1724), named on the logged row. ``said``: the
    user's words, a driver's (with_said). The Console's rows (CONSOLE_KEYS) are read as they stand
    now, their `said` never holds the web app's link past its `#`, and its Update is the page's
    alone: by "claude" it is a ValueError naming the command to run."""
    if by not in BY:
        raise ValueError(f"by is one of {', '.join(BY)}")
    calls = [with_said(a, said) for a in _argvs(_row(key), value)]
    if by == "claude" and calls[0] == ["update", "--when-idle"]:
        # only the web's own child detaches it (cli.cmd_update): a driver's would run here, cut at
        # WRITE_TIMEOUT_S in the middle of a pull or a plugin step
        raise ValueError("an update outlasts wb settings set: run wb update --when-idle yourself")
    if by == "claude" and store.under_model():
        _one_call(key, calls)
    argv, lines = calls[0], []
    with _WRITE:
        try:
            for argv in calls:  # Add a role's add, then its side: each after the one before went through
                code, out, err = _call(argv, CHECK_TIMEOUT_S if argv == ["update", "--check"] else WRITE_TIMEOUT_S, by, via)
                lines.append(_said(argv, code == 0, out, err))
                if code != 0:
                    break
        finally:
            drop()
            if (tmp := _page_file(argv)) is not None:
                tmp.unlink(missing_ok=True)
    ok = code == 0
    # several calls' lines in one (Add a role's add and its side); a refusal after the add says both.
    # The add went through, so the change did: ok, and the page told the side wasn't set. Said as
    # "Add a role wasn't changed", the page kept the form, whose name was then taken, and one more
    # click added "<name>-2" (the correctness review, 2026-12-04)
    half = not ok and len(lines) > 1
    result = {"ok": ok or half, "said": " ".join(lines) if ok else lines[-1] if len(lines) == 1 else f"{lines[0]} But: {lines[-1]}"}
    if key in CONSOLE_KEYS:
        # the Console's commands are the server's: `wb server on` prints the link, whose fragment is
        # the user's key, at a terminal. The web's child gets it cut (cli._chat_link_shown); here, so
        # nothing a later wb prints there reaches a page, a delegate or the log either (2026-12-06)
        result["said"] = console.scrub(result["said"].split("#token=", 1)[0])
    if key == STUDIO_PAGE and code == CLASH:  # changed since the Save's base: the page as it is now
        from . import studio
        text, version = studio.page()
        result["clash"] = {"text": text, "version": version, "edited": _newest_change(STUDIO_PAGE)}
    if half:
        why = _page_words(lines[-1])
        added = calls[0][calls[0].index("--label") + 1]
        result["page"] = f"{added} was added, but its Runs on and model weren't set{f': {why}' if why else ''}. Set it on its card."
    elif line := page_line(key, result["said"], ok):
        result["page"] = line
    if ok and argv[0] in ("card", "flow") and argv[1] == "diff":  # Customize's Diff, drawn under the row
        text = out.strip()
        result["said"] = text.splitlines()[0] if text else "no change"
        result["detail"] = "\n".join(text.splitlines()[1:])
    if ok and argv[:2] == ["run", "report"]:  # a run's Summary: its report, drawn under the row
        text = out.strip()
        result["said"] = text.splitlines()[0] if text else "nothing in yet"
        result["detail"] = text if len(text) <= RUN_DETAIL_CHARS else \
            text[:RUN_DETAIL_CHARS] + f"\n… (cut at {RUN_DETAIL_CHARS:,} characters)"
    if ok and key in HELP and (note := HELP[key](argv[-1], result["said"])):
        result["help"] = note
    return result


# what wb's line says after a role or a value it names, cut at the first command it suggests: a
# `…` span, or a `wb …` (the page's toast has no command: the driver reads wb's whole line)
_COMMAND = re.compile(r"[\s:;,(]+(?:`|wb [a-z]|run\s+`)")
_ROLE_WORD = re.compile(r"\b(" + "|".join(routes.ROLES) + r")\b")


def page_line(key: str, said: str, ok: bool = False) -> str:
    """wb's line as the web app says it: in the page's words, by the row's label and the roles'
    (routes.LABELS), with no `wb:` and no command; wb's whole line stays `said`, which the driver
    reads (settings-changes.jsonl, Recent changes, the mods' relay). A refusal always has one; a
    change that went through only a note the page adds to its own words ("" for none). A role put
    on API before it had a model was told `wb route trivial <provider/model>`, a gated command
    naming the key the row calls Trivial coding (#1558), and every refusal was wb's stdout, `wb:`
    and its commands too (the web app's review, 2026-11-26)."""
    head, _, rest = key.partition("-")
    if ok:  # a role moved while Agents isn't Both: kept, applied once it is
        return (f"This applies once {LABELS['agents']} (Models and spending, under More) is back to As each role "
                "says." if "once Agents is Both" in said else "")
    if head == "role" and rest in routes.LABELS and "has no API model" in said:
        return f"Pick {routes.LABELS[rest]}'s API model first: tap API or Both and pick it in the list."
    text = _page_words(_verb_words(said) if key in CONSOLE_KEYS or _verb_key(key) else said)
    return f"{label_of(key)} wasn't changed: {text}." if text else f"{label_of(key)} wasn't changed."


# A Console row's refusal is a server verb's own line, "wb: wb server restart: <why> (wb server serve):
# <what to do>": its command's name first, and a command in brackets in its middle. Read as any row's,
# the page said "Restart the web app: wb server restart: the web app on port 8090 was started by hand."
# under the bar: wb's command where the reason goes, and the cut at the bracket took what to do with
# it (seen on the real page against a server run by hand, 2026-12-07). The name and the bracket go,
# the rest stays: "the web app on port 8090 was started by hand: restart it where it runs"
_VERB_HEAD = re.compile(r"^(?:wb: )?wb [a-z]+(?: [a-z-]+)?: ")
_VERB_ASIDE = re.compile(r" \(wb [a-z][^()]*\)")


def _verb_key(key: str) -> bool:
    """A Sandboxes or hidden-list row (2026-12-07), whose refusal is `wb profiles add: …` or `wb hide
    --remove: …`: said as a Console row's is, without the command's name ahead of its reason."""
    return key.partition("-")[0] in ("pmodel", "pprivate", "prole", "premove", "unhide") or key in ("add-profile", "hide-add")


def _verb_words(said: str) -> str:
    """A server verb's refusal without the verb's name ahead of it and without a wb command in brackets."""
    return _VERB_ASIDE.sub("", _VERB_HEAD.sub("", said.strip(), count=1))


def _page_words(said: str) -> str:
    """wb's line in the page's words: no `wb:`, cut at the first command, the roles by their labels."""
    text = said.strip().removeprefix("wb: ").strip()
    text = _COMMAND.split(text, 1)[0].strip(" :;,.")
    return _ROLE_WORD.sub(lambda r: routes.LABELS[r.group(1)], text)


def needs_said(key: str, value) -> bool:
    """Whether a model's `wb settings set key value` needs the user's words (--said, #1733): busy,
    an Undo, and a role's Runs on: Both (its own busy rule to api: the correctness review,
    2026-12-04). KeyError and ValueError for a key or value the row doesn't take, that refusal first."""
    if key == "busy" or key.startswith("undo-"):
        _argv(_row(key), value)
        return True
    # a role's Runs on alone (How you work's Save writes a file for its call: never made here; Add
    # a role with a side is refused by _one_call, naming its two commands)
    return key.startswith("role-") and "--busy" in (x := _argv(_row(key), value)) and x[x.index("--busy") + 1] == "api"


def _one_call(key: str, calls: list[list[str]]) -> None:
    """A model's `wb settings set` makes one wb call: Add a role with a side set makes two, and the
    dialog (dry_run) is asked of the first alone, the add, which takes none, so the side's call was
    refused by the gate and the role left half set up (the correctness review, 2026-12-04).
    ValueError naming the two commands to run instead, each with its own dialog."""
    if key == "add-role" and len(calls) > 1:
        raise ValueError("a role added with its side set is two changes: run "
                         f"{shlex.join(['wb', *calls[0]])}, then {shlex.join(['wb', *calls[1]])}")


def dry_run(key: str, value, said: str | None = None) -> tuple[int, str, str]:
    """What apply(key, value, by="claude", said=said) would ask the mod's dialog: for a row whose
    wb call is a `wb route`, that call's `--dry-run --json` (exit code, stdout, stderr), else no
    gate (`{"change": "", "gate": false}`). The mod shows its `change` and, on the user's Allow,
    writes its `approval` to route-ok.json, which the real call then takes (#1287). KeyError and
    ValueError as apply's."""
    _one_call(key, _argvs(_row(key), value))
    argv = with_said(_argv(_row(key), value), said)
    if argv[0] != "route":
        if (tmp := _page_file(argv)) is not None:
            tmp.unlink(missing_ok=True)  # How you work's text, written for a call that won't run
        return 0, json.dumps({"change": "", "gate": False}), ""
    ok, out, err = _run(["route", "--dry-run", "--json", *argv[1:]], WRITE_TIMEOUT_S, "claude")
    return (0 if ok else 3), out, err


def _same(a, b) -> bool:
    """Whether a row's value ``a`` and the value set ``b`` are one (`5` and `5.0`, None and "off")."""
    na, nb = (None if v is None or (isinstance(v, str) and v.strip().lower() in ("", "off")) else v for v in (a, b))
    if na is None or nb is None:
        return na is nb
    try:
        return float(na) == float(nb)
    except (TypeError, ValueError):
        return str(na) == str(nb)


# a value as a line of the operator's log may say it: a choice's word, a model's id, a number, a
# button's value, How you work's "6 lines". Text the user wrote never: a role's Used for, a new
# role's label of several words, anything with a space in it are their size (console.size)
TEXT_ROWS = ("usedfor-", "args-")
_VALUE_WORD = re.compile(r"[A-Za-z0-9_.:/@+~%=,-]{1,120}")


def _line_value(key: str, v):
    """``v``, row ``key``'s value before or after a change, for its line of the log; None (left
    out) for no value, a button's `from`."""
    if v is None or isinstance(v, (bool, int, float)):
        return v
    v = str(v)
    if key == STUDIO_PAGE:  # logged()'s own words for it: "6 lines", "not written"
        return v
    return v if not key.startswith(TEXT_ROWS) and _VALUE_WORD.fullmatch(v) else console.size(v)


def record(before: dict, key: str, value, done: dict, by: str) -> dict | None:
    """Append a change that went through to settings-changes.jsonl (chat.CHANGES): {ts, key,
    label, from, to, said, help?, by}, ``before`` the row as it was, and stamp chat/settings-rev.json
    with it, which wakes every open page's stream (the page draws who changed what, #1355). The mod
    tells Claude of the web's (#1283); Claude's own (by "claude") it made itself. None, nothing
    written, for a choice or a number set to the value it had: no change to tell anyone of.
    Each row written is one NORMAL line of the operator's log too, `settings changed key= by= was=
    to=` (_line_value: never a text's words), but the log level's, which console.set_level says."""
    if before.get("kind") in ("choice", "number") and _same(before.get("value"), value):
        return None
    if key.startswith(NOT_RECORDED):  # a run's Stop or Summary: no setting changed (a run's stop is a notice)
        return None
    # an action (Optimize's Measure now) is pressed, never changed from a value: logged with no
    # `from`, drawn "Optimize: started", never "off → start" (the web app's review, 2026-11-26)
    was = None if before.get("kind") == "action" else before.get("value")
    entry = {"ts": store.now(), "key": key, "label": before.get("label") or key, "from": was,
             "to": value, "said": done["said"], **({"help": done["help"]} if done.get("help") else {}),
             **({"version": done["version"]} if done.get("version") else {}), "by": by,
             **({"via": v} if by == "web" and (v := store.web_via()) else {})}  # a delegate's (#1724)
    store.append_jsonl(chat.changes_path(), entry)
    if key != "log-level":  # its change is console.set_level's own line: one a change
        # the operator's log (the review, 2026-12-06: no line said a setting changed): the row, who,
        # and its values where they are a choice's word, a number or a button; a text's size only
        console.say("settings", "changed", key=key, by=f"web:{entry['via']}" if entry.get("via") else by,
                    was=_line_value(key, was), to=_line_value(key, value))
    stamp = {k: entry[k] for k in ("ts", "key", "label", "to", "by")}
    if key == STUDIO_PAGE:  # its line counts too: an open page's toast says them (the UX panel's spec)
        stamp["said"] = entry["said"]
    store.write_json(chat.chat_dir() / REV, stamp)
    return entry


# Every write logged in one place (#1355): cli.main, around the command it runs. A Settings row is
# a wb command line (_argv); key_for reads that line back into the row and its value, so whoever
# types the row's own command (the web app's child, Claude's `wb settings set` child, the OpenCode
# driver's shell, the user at a terminal) logs one row of settings-changes.jsonl, `by` actor():
# before #1355's wave 3 only the web app's POST and `wb settings set` logged, so `wb coding ask`
# typed at a terminal changed the row with no stamp and no open page heard of it. Only the rows'
# own command lines count: a combined one (`wb route significant api --api x`) logs nothing.
ROUTE_FLAGS = {"--gpu": "gpu", "--api": "api", "--thinking": "think", "--thinking-review": "review"}
DESCRIBE_FLAGS = {"--used-for": "usedfor", "--about": "usedfor", "--skills": "skills", "--skill-from": "skillup",
                  "--generator": "gen"}
# `logs`: the Console's Log level (`wb logs level <value>`, 2026-12-06). `update` is none of them: the
# Console's Check and Update are buttons (NOT_RECORDED), and the hosts' weekly `wb update --check
# --if-due` needn't import this module to log nothing; key_for reads its line all the same
LOGGED = ("route", "coding", "workflows", "deepmode", "progress", "splash", "experiment", "optimize", "model",
          "image", "audio", "video", "chat", "server", "skill", "upstream", "studio", "decide", "logs",
          "profiles", "hide")  # the commands key_for reads: cli.main imports this module only for them
# the studio's settings (studio.py): How you work, written whole with its flags, the paid limit,
# Asking first's level and a topic's line in How you work (`studio.ask-<topic>`, logged as its own
# row: "Asking first: spend", default → never; #1720)
STUDIO_PAGE, STUDIO_LIMIT, STUDIO_LEVEL, STUDIO_ASK = "studio.page", "studio.limit", "studio.level", "studio.ask-"


def key_for(argv: list[str]) -> tuple[str, str] | None:
    """The row a wb command line writes and the value, _argv's inverse: (key, value), or None for
    a line that is no row's own (a read, a dry run, a flag a row's command doesn't take)."""
    a = [str(x) for x in argv]
    if a[:2] == ["model", "args"]:  # read before the split below: an option's `--ctx=4096` is its own
        return _args_key(a)
    for i, x in enumerate(a):  # `--api=x` as `--api x`
        if x.startswith("--") and "=" in x:
            a[i:i + 1] = x.split("=", 1)
            break
    # How you work's write is its flags (`wb studio page --set-file F --base V`): its value is the
    # page, which the log never holds (logged() says its line counts and version instead). Every
    # `--x=y` split and studio's own `--json` dropped: `wb studio --json limit 5` and `--base=`
    # wrote unlogged (the integrated review, 2026-12-02)
    if a[:1] == ["studio"]:
        s = [p for x in argv for p in (str(x).split("=", 1) if str(x).startswith("--") and "=" in str(x) else [str(x)])]
        s = [x for i, x in enumerate(s) if not (x == "--json" and i == 1)]
        if s[:2] == ["studio", "page"] and "--set-file" in s:
            return STUDIO_PAGE, "edit"
        if len(s) == 3 and s[:2] == ["studio", "limit"] and not s[2].startswith("-"):
            return STUDIO_LIMIT, s[2]
        if len(s) == 3 and s[:2] == ["studio", "updates"] and not s[2].startswith("-"):
            return "tool-updates", s[2]
        if len(s) == 3 and s[:2] == ["studio", "level"] and not s[2].startswith("-"):
            return STUDIO_LEVEL, s[2]
        if s[:2] == ["studio", "ask"]:  # #1720: --said and --base are its flags, the topic's line its value
            pos, i = [], 2
            while i < len(s):
                if s[i] in ("--said", "--base"):
                    i += 2
                    continue
                pos.append(s[i])
                i += 1
            return (f"{STUDIO_ASK}{pos[0]}", pos[1]) if len(pos) == 2 and not any(x.startswith("-") for x in pos) else None
        return None
    if a[:2] == ["route", "add"] and len(a) > 2 and "--dry-run" not in a and "--json" not in a:
        return "add-role", a[2]
    if a[:1] in (["profiles"], ["hide"]):  # Sandboxes and the hidden list (2026-12-07)
        return _sandbox_key(argv)
    # the Console's (2026-12-06): Update's two buttons, each its own line, and the log's level. A
    # check with --if-due is the hosts' weekly one, an update with --stop or bare the terminal's
    if a in (["update", "--check"], ["update", "--when-idle"]):
        return "console-update", "check" if a[1] == "--check" else "update"
    if len(a) == 3 and a[:2] == ["logs", "level"] and a[2] in console.LEVELS:
        return "log-level", a[2]
    # a learned change undone (#1733): the card's Undo, the terminal's, or a driver's on the user's
    # words (--said, which the row's value never holds)
    if a[:2] == ["route", "undo"] and len(a) in (3, 5) and not a[2].startswith("-") \
            and (len(a) == 3 or a[3] == "--said"):
        return f"undo-{a[2]}", "undo"  # Add a role's form (#1625): its flags are its fields
    # a role's fallback (#1196), on its card's More since 2026-12-04: `wb route <role> fallback X`
    if len(a) == 4 and a[0] == "route" and a[1] in routes.all_roles() and a[2] == "fallback" and not a[3].startswith("-"):
        return f"fallback-{a[1]}", a[3]
    # Runs on (2026-12-04): `wb route <role> [gpu|api] --busy api|wait`, and the side with its models in
    # one call (`wb route <role> gpu --api X --busy api`, Add a role's), the role's row with its value
    if hit := _runs_on(a):
        return hit
    # a role's Used for, Skills and upload (#1652): `wb route <role> --used-for|--skills|--skill-from X`
    if len(a) == 4 and a[0] == "route" and a[1] in routes.all_roles() and a[2] in DESCRIBE_FLAGS:
        head = DESCRIBE_FLAGS[a[2]]
        return f"{head}-{a[1]}", ("mine" if head == "skills" and a[3] not in routes.SKILLS_MODES else a[3])
    if not a or any(x.startswith("-") and x not in (*ROUTE_FLAGS, "--default", "--port") for x in a):
        return None  # a dry run, --json, a flag no row's command takes
    cmd, rest = a[0], a[1:]
    if cmd == "route" and len(rest) == 2 and rest[0] == "remove":
        return f"remove-{rest[1]}", "remove"
    if cmd == "route":
        if len(rest) == 2 and not rest[1].startswith("-"):
            if rest[0] in ("all", "busy"):
                return ("agents" if rest[0] == "all" else "busy"), rest[1]
            if rest[0] in ("cap", "driver"):
                return rest[0], rest[1]
            if rest[0] in routes.all_roles() and rest[1] in ("gpu", "api"):
                return f"role-{rest[0]}", rest[1]
            if rest[0] in routes.WORKFLOW and rest[1] in (routes.FOLLOW, routes.OWN):  # #1652
                return f"follow-{rest[0]}", rest[1]
        if len(rest) == 3 and rest[0] in routes.all_roles() and rest[1] in ROUTE_FLAGS and not rest[2].startswith("-"):
            return f"{ROUTE_FLAGS[rest[1]]}-{rest[0]}", rest[2]
        return None
    if cmd in ("workflows", "deepmode") and len(rest) == 2 and rest[0] == "side":
        return "deep-side", rest[1]
    if cmd in ("coding", "workflows", "progress", "splash", "decide") and len(rest) == 1 and not rest[0].startswith("-"):
        return cmd, rest[0]
    if cmd == "decide" and len(rest) == 2 and rest[0] == "via":
        return "decide-via", rest[1]
    if cmd == "experiment" and len(rest) == 2 and rest[0] == "probe":
        return "probe", rest[1]
    # the web app's rows: `wb server <verb>`, and the old `wb chat <verb>` an older driver types (2026-12-04)
    web = cmd in ("chat", "server")
    if web and len(rest) == 2 and rest[0] in ("theme", "newchat", "lang"):
        return rest[0], rest[1]
    if web and len(rest) == 2 and rest[0] == "answers":
        return "web-answers", rest[1]
    if web and len(rest) == 2 and rest[0] in ("boot", "carry-on", "live"):
        return f"web-{rest[0]}", rest[1]
    if web and len(rest) == 2 and rest[0] == "mirror":
        return "web-mirror", rest[1]
    if web and rest == ["restart"]:  # Settings' Restart the web app; its detached restart has --delay: no second row
        return "web-restart", "restart"
    # the Console's Stop and Start (2026-12-06): the switch alone, never `on <port>` (a move) or --boot
    if web and rest in (["off"], ["on"]):
        return ("console-stop", "stop") if rest == ["off"] else ("console-start", "start")
    if a == ["optimize", "start"]:
        return "optimize", "start"
    if cmd == "upstream" and len(rest) == 2 and rest[0] == "mode":
        return "upstream", rest[1]
    if cmd == "upstream" and rest in (["send"], ["drop"]):
        return "outbox", rest[0]
    if cmd in ("card", "flow") and len(rest) == 2 and rest[0] in ("diff", "reset"):
        return f"mine-{cmd}-{rest[1]}", rest[0]
    if cmd == "model" and len(rest) >= 2 and rest[0] == "sizes" and not any(x.startswith("-") for x in rest):
        sizes = sorted(set(rest[2:]))
        return f"size-{rest[1]}", sizes[0] if len(sizes) == 1 else "all"
    if cmd == "skill" and len(rest) == 3 and rest[0] == "opencode" and rest[2] in ("on", "off"):
        return f"ocskill-{rest[1]}", rest[2]
    if cmd in ("image", "audio", "video") and len(rest) == 2 and rest[0] == "--default":
        kind = cmd if cmd in ("image", "video") else _audio_kind(rest[1])
        return (f"media-{kind}", rest[1]) if kind else None
    return None


def _args_key(a: list[str]) -> tuple[str, str] | None:
    """key_for's `wb model args <id> -- ARG…` (`args-<id>`, the options as one line) and `--clear`;
    None for a read (no options) or any other line."""
    if len(a) < 4 or a[2].startswith("-"):
        return None
    if a[3:] == ["--clear"]:
        return f"args-{a[2]}", ""
    if a[3] == "--" and len(a) > 4:
        return f"args-{a[2]}", a[4] if len(a) == 5 else shlex.join(a[4:])
    return None


PROFILE_VALUED = ("--server", "--model", "--role", "--socket", "--description")  # wb profiles add's flags with a value


def _sandbox_key(argv: list[str]) -> tuple[str, str] | None:
    """key_for's `wb profiles add|remove` (`profile-<name>`, the profile's state row: one key for any
    change of its file, its value the file in a line, _profile_said) and `wb hide <path>|--remove <path>`
    (`hidden`, the list); None for a listing or anything else."""
    a = [str(x) for x in argv]
    if a[:2] == ["profiles", "remove"] and len(a) == 3 and not a[2].startswith("-"):
        return f"profile-{a[2]}", "removed"
    if a[:2] == ["profiles", "add"]:
        names, i = [], 2
        while i < len(a):
            x = a[i]
            if x == "--":
                names += a[i + 1:]
                break
            if x in PROFILE_VALUED:
                i += 2
                continue
            if not x.startswith("-"):
                names.append(x)
            i += 1
        return (f"profile-{names[0]}", "saved") if len(names) == 1 else None
    if a[:1] == ["hide"]:
        rest = a[1:]
        if len(rest) == 1 and rest[0].startswith("--remove="):
            return "hidden", rest[0].split("=", 1)[1]
        if len(rest) == 2 and rest[0] in ("--remove", "--"):
            return "hidden", rest[1]
        if len(rest) == 1 and not rest[0].startswith("-"):
            return "hidden", rest[0]
    return None


def _runs_on(a: list[str]) -> tuple[str, str] | None:
    """key_for's Runs on: (`role-<role>`, gpu|api|both) for a `wb route <role>` with --busy, or a side
    with --api, --gpu or --busy; None for any other line (a row's own `--api X` alone is its API
    model's row, a side alone the role's row as before)."""
    if len(a) < 4 or a[0] != "route" or a[1] not in routes.all_roles():
        return None
    side = a[2] if a[2] in ("gpu", "api") else None
    flags = a[3:] if side else a[2:]
    names = flags[::2]
    if not flags or len(flags) % 2 or any(f not in ("--api", "--gpu", "--busy") for f in names) \
            or len(set(names)) != len(names) or any(v.startswith("-") for v in flags[1::2]) \
            or (not side and "--busy" not in names):
        return None
    busy = dict(zip(names, flags[1::2])).get("--busy")
    if busy is not None and busy not in routes.BUSY:
        return None
    return f"role-{a[1]}", "api" if side == "api" else "both" if busy == "api" else "gpu"


def _audio_kind(engine: str) -> str | None:
    from . import audio
    try:
        # a service's model too (the services review, 2026-12-04): engines() is the user's own, and
        # `wb audio --default <service>/<model>` went unlogged
        e = audio.pickable().get(engine)
    except (RuntimeError, OSError):
        return None
    kind = audio.kind_of(e) if e else None
    return kind if any(k == kind for k, _, _ in MEDIA) else None


def current(key: str):
    """Row ``key``'s value now, read in this process from the files the row's command writes (never
    the rows' `wb route --json` and `wb models --json` children: cli.main asks before and after
    each write); None for none, an action, or a file that can't be read."""
    head, _, rest = key.partition("-")
    try:
        if key in (STUDIO_PAGE, STUDIO_LIMIT, STUDIO_LEVEL, "tool-updates") or key.startswith(STUDIO_ASK):
            from . import studio
            if key.startswith(STUDIO_ASK):
                return studio.line_mode(key.removeprefix(STUDIO_ASK))
            return studio.page_facts() if key == STUDIO_PAGE else studio.limit() if key == STUDIO_LIMIT \
                else (studio.CUSTOM if studio.is_custom() else studio.ask_level()) if key == STUDIO_LEVEL \
                else studio.updates_mode()
        if head == "args" and rest:  # a started server's options, as one line (wb model args)
            from . import models  # local, as size's below: one import there makes the name local
            m = models.discover().get(rest)
            return (shlex.join(models.server_args(m)) or None) if m and m.start else None
        if head == "profile" and rest:  # a sandbox profile's file in a line (2026-12-07)
            return _profile_said(rest)
        if key == "hidden":  # the user's hidden list as it stands
            return ", ".join(e for e in context.commands_conf().get("hidden") or [] if isinstance(e, str)) or "none"
        if key == "add-role":  # the user's own roles as they stand (#1625): an add moves it
            # the user's own (a deep workflow's with a model of its own isn't one, #1652)
            return ", ".join(r for r in routes.all_roles() if r not in routes.ROLES and not routes.is_workflow(r)) or "none"
        if head == "remove":
            return "kept" if rest in routes.all_roles() else "removed"
        if head == "undo":  # #1733: a role's learned record, until its undo (or any change of the user's)
            return "learned" if isinstance((routes.read()["roles"].get(rest) or {}).get("learned"), dict) else "undone"
        if head == "follow" and rest in routes.WORKFLOW:  # #1652: a row of its own, or none
            return routes.OWN if rest in routes.all_roles() else routes.FOLLOW
        if head in DESCRIBE_LABELS and rest in routes.all_roles():  # #1652
            if head == "usedfor":
                return routes.used_for(rest) or None
            if head == "gen":
                return ":".join(routes.generator_of(rest) or ()) or routes.GENERATOR_NONE
            if head == "does":  # 2026-12-04: the kind it makes, or write
                return (routes.generator_of(rest) or ("write",))[0]
            mode, names = routes.skills_of(rest)
            return mode if head == "skills" else (", ".join(names) or None)
        if key in ("agents", "busy", "cap", "driver") or (head in ROLE_LABELS and rest in routes.all_roles()):
            doc = routes.read()
            if key == "agents":  # the fourth stop while the pause stands (2026-12-07)
                return routes.SOLO if routes.solo() is not None else doc.get("use") or "both"
            if key == "busy":
                return doc.get("busy") or "wait"
            if key == "cap":
                return float(doc["day_usd"]) if doc.get("day_usd") is not None else None
            if key == "driver":
                return doc.get("driver") or routes.DRIVER_SESSION
            row = doc["roles"].get(rest) or {}
            if head == "role":  # Runs on (2026-12-04): GPU, API or Both, its busy-GPU rule counted
                return routes.role_runs(doc, rest)
            return {"gpu": row.get("gpu") or routes.AUTO, "api": row.get("api") or None,
                    "think": row.get("thinking") or "off", "review": row.get("thinking_review") or "off",
                    "fallback": row.get("fallback") or routes.FALLBACK_OFF}[head]
        if key == "coding":
            return cli.coding_mode()
        if key == "upstream":
            return upstream.mode()
        if key == "workflows":
            return cli.workflows_mode()
        if key == "deep-side":
            return routes.run_side()
        if key == "progress":
            return "on" if progress.settings().get("on") is True else "off"
        if key == "decide":
            from . import decide
            return decide.mode()
        if key == "decide-via":
            from . import decide
            return decide.via(decide.config())
        if key == "splash":
            return "on" if cli.splash_on() else "off"
        if key == "theme":
            return chat.theme()
        if key == "lang":
            return chat.lang()
        if key == "web-answers":
            return "on" if chat.answers_on() else "off"
        if key in ("web-boot", "web-carry-on"):
            return _always_on()[key == "web-carry-on"]
        if key == "log-level":  # the Console's (2026-12-06): logs/level.json, through its own module
            return console.level()
        if key == "web-live":
            return _live()
        if key == "web-mirror":
            return "on" if chat.mirror_on() else "off"
        if key == "newchat":
            return "on" if chat.new_chat_on() else "off"
        if key == "probe":
            return context.experiments().get("probe", "off")
        if head == "size":
            from . import models
            sizes = (models._overrides().get(rest) or {}).get("sizes") or []
            return sizes[0] if len(sizes) == 1 else "all"
        if head == "ocskill":
            return "off" if rest in context.users_denied_skills() else "on"
        if head == "media":
            from . import audio, images, videos
            kinds = {"image": images.choices()} if rest == "image" else {"video": videos.choices()} \
                if rest == "video" else audio.choices()
            return (kinds.get(rest) or {}).get("default")
    except (routes.RoutesError, chat.ConfigError, RuntimeError, OSError, ValueError, KeyError, TypeError):
        return None
    return None


def actor() -> str:
    """Who a write is by: the caller (store.caller_kind: `agent`, `claude`, `opencode`, `other`), else `web`
    for the web app's child (WB_ACTOR, which child_env sets; Claude's own WB_ACTOR=web stays
    Claude's), else `terminal`."""
    kind = store.caller_kind()
    return "web" if kind == "terminal" and store.web_child() else kind


def logged(key: str, value: str, before, said: str, by: str | None = None) -> dict | None:
    """Log a write that went through (cli.main's): record() with the row's value ``before`` and
    after it, wb's last line ``said`` and the note HELP gives for it; None for a no-op."""
    if key == STUDIO_PAGE:
        return _page_logged(before, said, by)
    kind = "action" if key in ACTIONS else "number" if key in ("cap", STUDIO_LIMIT) else "choice"
    after = current(key)
    to = value if kind == "action" or after is None else after
    said = said or "done"
    done = {"said": said, **({"help": h} if key in HELP and (h := HELP[key](value, said)) else {})}
    if key.startswith(STUDIO_ASK):  # How you work's new version, as a page write's: a draft checks against it
        from . import studio
        if facts := studio.page_facts():
            done["version"] = facts["version"]
    return record({"key": key, "label": label_of(key), "kind": kind, "value": before}, key, to, done,
                  by or actor())


def _page_logged(before: dict | None, said: str, by: str | None) -> dict | None:
    """How you work's write, logged in words: `from` and `to` its line counts ("6 lines", or "not
    written": a None there was told to the driver as "from off", change_said's word for an unset
    value, the PR A review, 2026-12-02), `said` wb's "+3 −1 lines", `version` the new one to
    check against; never the text. None when the version didn't move (the same text saved again)."""
    from . import studio
    after = current(STUDIO_PAGE)
    if (before or {}).get("version") == (after or {}).get("version"):
        return None
    words = lambda f: studio.lines_word(f["lines"]) if f else "not written"  # noqa: E731
    done = {"said": said or "done", **({"version": after["version"]} if after else {})}
    return record({"key": STUDIO_PAGE, "label": label_of(STUDIO_PAGE), "kind": "page", "value": words(before)},
                  STUDIO_PAGE, words(after), done, by or actor())


# Who changed a setting, as the page shows it (#1355, "A Settings change made while Claude is
# mid-turn, or by Claude itself, shows who changed what and when, and needs no reload"): each
# row's newest change within CHANGED_FOR (`changed`), the newest CHANGES_SHOWN (`changes`), and
# chat/settings-rev.json, the newest change's {ts, key, label, to, by}, which the chat's state
# carries as `settings` so an open page reads its rows again. Last writer wins: no lock.
REV = "settings-rev.json"  # under chat/ (chat.SETTINGS_REV, which the state reads)
CHANGED_FOR = 7 * 86400
CHANGES_SHOWN = 10
CHANGES_TAIL = 64 << 10


def changes(n: int = CHANGES_SHOWN) -> list[dict]:
    """The newest ``n`` changes, newest first: {ts, key, label, from, to, by}."""
    out = []
    for r in reversed(store.read_jsonl_tail(chat.changes_path(), CHANGES_TAIL)):
        if not isinstance(r, dict) or not isinstance(r.get("ts"), (int, float)) or not isinstance(r.get("key"), str):
            continue
        c = {k: r.get(k) for k in ("ts", "key", "label", "from", "to", "by")}
        # in the page's words (the unslop judge, 2026-12-04): a level stored before 2026-12-04 by the
        # one it reads as ("low → medium" named levels the page no longer has), a topic's line by
        # its switch, and a row logged as changed to the value it had (an older wb's: "DeepSeek V4.1
        # Flash 1017 → DeepSeek V4.1 Flash 1017") left out, as record() now never writes one
        if c["key"] == STUDIO_LEVEL:
            from . import studio
            c["from"], c["to"] = (studio.OLD_LEVELS.get(v, v) if isinstance(v, str) else v for v in (c["from"], c["to"]))
        elif c["key"].startswith(STUDIO_ASK):
            c["label"] = label_of(c["key"])
            c["from"], c["to"] = (ASK_MODE_WORDS.get(v, v) if isinstance(v, str) else v for v in (c["from"], c["to"]))
        if c["key"] != STUDIO_PAGE and c["from"] is not None and _same(c["from"], c["to"]):
            continue
        out.append(c)
        if r["key"] == STUDIO_PAGE and isinstance(r.get("said"), str):
            out[-1]["said"] = r["said"]  # "How you work saved: +3 −1 lines": Recent changes says the counts
        if len(out) >= n:
            break
    return out


def changed(now: float | None = None) -> dict[str, dict]:
    """Each key's newest change within CHANGED_FOR: {key: {ts, by}}."""
    now = store.now() if now is None else now
    out: dict[str, dict] = {}
    for r in store.read_jsonl_tail(chat.changes_path(), CHANGES_TAIL):
        if isinstance(r, dict) and isinstance(r.get("key"), str) and isinstance(r.get("ts"), (int, float)) \
                and now - r["ts"] <= CHANGED_FOR:
            out[r["key"]] = {"ts": r["ts"], "by": str(r.get("by") or "")}
    return out


def rev() -> dict | None:
    """chat/settings-rev.json: the newest change's {ts, key, label, to, by}, or None."""
    return chat.settings_rev()


# The settings offer (#1334, the OpenCode plugin's idle check; kernel/BOUNDARY.md: it stays in
# wb): each change the user made in the web app's Settings reaches the driver once. One with
# `help` (the value just chosen is on but can't work yet) is a turn that asks the driver to offer
# to set it up; any other a row the conversation reads, starting no turn, but the rows whose own
# notes say every change (SAID_ELSEWHERE). The Claude Code mod's settingsTurns keeps the same rule
# and words in register.tsx with its mark in its own store, so each host offers a row once.
OFFERED = "settings-offered.json"  # under $WB_HOME: {ts}, the newest row `wb settings offers --if-due` gave
OFFER_TAIL = 64 << 10  # the mod's SETTINGS_TAIL
OFFER_MAX_AGE_S = 3600  # the mod's OLDEST_WAKE_MS: a row without help older is no news
SAID_ELSEWHERE = re.compile(r"(?:agents|busy|cap|coding|workflows|(?:role|gpu|api|think)-[a-z]+)")


def _one(v, n: int) -> str:
    return " ".join(str("" if v is None else v).split())[:n]


def _value_word(v) -> str:
    return "off" if v is None or v == "" else _one(v, 120)


def change_said(r: dict) -> str:
    """A web change as the driver is told it (the mod's settingSaid)."""
    said = _one(r.get("said"), 300)
    return (f"The user changed {_one(r.get('label'), 80) or _one(r.get('key'), 80)} from "
            f"{_value_word(r.get('from'))} to {_value_word(r.get('to'))} on the web app."
            + (f" wb said: {said}" if said else ""))


def offers(spend: bool, now: float | None = None) -> dict:
    """The web changes due a word (`wb settings offers`): {"offers": [{ts, key, label, text,
    toast}], "notes": [{ts, key, text}]}, from settings-changes.jsonl's rows `by: "web"` newer
    than settings-offered.json's mark: a note under OFFER_MAX_AGE_S old, an offer however old
    while it is its setting's newest row (#1557, 2026-11-26: the page promises "your driver will
    offer to set it up", and a change made with no driver up lapsed after the hour; a later change
    of the same setting, anyone's, retires it), one older than the hour only while help_now still
    gives a note (else it is retired too). ``spend`` (--if-due) moves the mark past them under its
    lock, so one host's servers say each once."""
    now = store.now() if now is None else now
    mark_path = store.home() / OFFERED
    with store.locked(store.home() / "locks" / "settings-offered.lock"):
        mark = float((store.read_json(mark_path, {}) or {}).get("ts") or 0)
        got: dict = {"offers": [], "notes": []}
        newest = mark
        rows = [r for r in store.read_jsonl_tail(chat.changes_path(), OFFER_TAIL)
                if isinstance(r, dict) and isinstance(r.get("ts"), (int, float))]
        latest: dict[str, float] = {}  # each setting's newest row, by anyone (one note's rows as one)
        for r in rows:
            k = _one(r.get("key"), 80)
            k = OFFER_AS.get(k, k)
            latest[k] = max(latest.get(k, 0.0), float(r["ts"]))
        for r in rows:
            ts = r["ts"]
            if r.get("by") != "web" or ts <= mark:
                continue
            key, label = _one(r.get("key"), 80), _one(r.get("label"), 80) or _one(r.get("key"), 80)
            help = r.get("help").strip() if isinstance(r.get("help"), str) else ""
            if (ts < latest[OFFER_AS.get(key, key)]) if help else (ts < now - OFFER_MAX_AGE_S):
                continue
            newest = max(newest, float(ts))
            if help and ts < now - OFFER_MAX_AGE_S and not help_now(key):
                continue  # what it asked for is done, or moot: retired, said never (#1557's review)
            if help:
                got["offers"].append({
                    "ts": ts, "key": key, "label": label,
                    # the level now, not when the row was written: its note's sentence is swapped
                    "text": f"[workbench] {change_said(r)}\n"
                            + help[:4000].replace(SETUP_ASK, line := setup_line()).replace(SETUP_DO, line)
                            + ("" if SETUP_ASK in help or SETUP_DO in help else f"\n{line}"),
                    "toast": f"{label} changed on the web app: the driver will "
                             + ("offer to set it up" if line == SETUP_ASK else "set it up")})
            elif not SAID_ELSEWHERE.fullmatch(key):
                got["notes"].append({"ts": ts, "key": key, "text": change_said(r)})
        if spend and newest > mark:
            store.write_json(mark_path, {"ts": newest})
    return got
