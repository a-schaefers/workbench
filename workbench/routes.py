"""Roles: which model a kind of work goes to (#1014).

Three fixed roles, `significant` (complex coding), `trivial` and `writing` (prose), each with a
selector (`via`: gpu or api), its GPU model (`gpu`: an id, or `auto`, the router's pick), its API
model (`api`: an exact OpenCode id, kept while the role is on the GPU), `thinking` (off or
on, either side) and `thinking_review` (on: a task's self-review round alone thinks, #1059). Kept in
~/.config/workbench/routes.json (`$WB_ROUTES`), with one day cap (`day_usd`). A missing file or
role is the GPU, exactly as before roles; a file that can't be read is an error, never "all GPU":
that would move the user off their API choice without a word.

Claude never changes the API side on its own: under Claude Code (CLAUDECODE=1), an OpenCode
driver (#1309) or in an agent's shell (WB_TASK, #1310; store.under_model), `wb route` applies such
a change only when the host's dialog approved exactly it (`approved`, route-ok.json in
$WB_HOME, one-shot, fresh for ROUTE_OK_SECS). A GPU model pin needs no dialog; the mod echoes
every change as a [workbench] row. A role's `said`/`by`/`ts` record its last gated change (who
sent its code where), `gpu_by`/`gpu_ts` its last change that needed no yes: a pin never rewrites
the record of the user's yes (2026-11-23 review). The change line is the dialog's text: the mod shows what
`wb route --dry-run --json` prints, so both come from `change` here (Couplings).

A role's `fallback` (#1196, the user's own, none by default): an exact API id on another provider,
or `gpu` (the role's GPU side), which a task of the role on its API model moves to when that
provider is down or out of credit: at wb start, and once in the runner. Claude never sets one.

The top-level `driver` (#1316, the OpenCode path): an optional standing default for the driver,
the model with the final say, which the plugin's /workbench applies to its session; `session`
(no key) leaves each session's own /models choice. `wb route driver` sets it (driver_change)."""
from __future__ import annotations

import copy
import json
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import store
from .privacy import FREE_LINE, OPENROUTER  # OPENROUTER: the provider whose roles keep an `order` (#1021)
# An OpenRouter role with no `order`: OpenRouter picks the backend by its own and the user's
# account settings, no fallbacks (keyhole.route_body). Said in the dialog, never refused: wb
# once refused it until Claude asked the user which backends, before a dialog that asks anyway.
OPENROUTER_ANY = "via OpenRouter to its choice of backend"

ROLES = ("significant", "trivial", "writing")
# how the pane names them (#1023); files and commands keep the role names
LABELS = {"significant": "Complex coding", "trivial": "Trivial coding", "writing": "English writing"}
# Every role's Used for (#1652, the owner, 2026-11-28): what the orchestrator agent reads to decide
# which role a piece of work goes to. A user's role must have one (required: it is all the
# orchestrator has to pick it by); the built-ins have these until the user rewrites theirs
# (routes.json `about`, the key #1625 gave a custom role's "what it's for")
USED_FOR = {"significant": "Code changes that need care: features, fixes across files, refactors, anything with tests to get right",
            "trivial": "Small mechanical code changes: a rename, a one-line fix, a value or a comment",
            "writing": "English prose: docs, a README section, release notes, a message"}
# A role's Skills (#1652): `auto` (the default), the orchestrator hands library skills per task
# as ever (wb start --skill, skills.suggest); `mine`, the role's own list (`skills`, the user's,
# uploaded in Settings or named from the library) and nothing else: wb start hands exactly those
# and refuses a --skill. The list is kept while the mode is auto, so Mine comes back as it was.
SKILLS_MODES = ("auto", "mine")
# A role's handbook (#1652, 2026-11-28): what stands in agent/HANDBOOK.md's place in its prompts.
# #1625's Works as (a custom role's `like`) decided by a built-in's name a role's protocol,
# handbook, --size default, probe and self-review, so a "Music generator" had to pretend to be
# coding or writing. Now every role gets wb's base handbook and protocol (HANDBOOK.md,
# cli.PROTOCOL), its specialty from its skills, unless its row names one of HANDBOOKS: `writing`,
# agent/WRITING.md with its own protocol (cli.WRITING_PROTOCOL), probe off and self-review off
# unless asked (prose has no code to find its way in or tests to mutate). Data, not a name check:
# the built-in writing role has it by default (HANDBOOK_OF), and a #1625 role with like "writing"
# gets it pinned (normalize, add_change), so it behaves as before; any other like means nothing.
HANDBOOKS = ("writing",)
HANDBOOK_OF = {"writing": "writing"}
SKILLS_MAX = 10
SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")  # skills.NAME
# A role's generator (#1652): its model is an image, audio or video engine of the user's
# (images.json, audio.json, videos.json) in place of a chat model: `generator` "image:<engine>",
# "audio:<engine>" or "video:<engine>" (video, one more generator kind: the owner, 2026-11-28).
# Such a role makes files from a brief (`wb image|audio|video --role <role>`), no agent loop; its
# GPU/API side is kept, unused, so "none" brings the chat model back as it was. The engine is
# checked where it is set and where it runs: an engine taken out of its file leaves the role
# saying so, never an unreadable routes.json.
GENERATOR_KINDS = ("image", "audio", "video")
GENERATOR_RE = re.compile(r"^(image|audio|video):[^\s:]+$")
GENERATOR_SAID = "image:<engine>, audio:<engine> or video:<engine>"
MAKES = {"image": "images", "audio": "audio", "video": "video"}  # "<role> makes <this> with <engine>"
GENERATOR_NONE = "none"
# The user's own roles (#1625, the owner, 2026-11-27: "unable to create my own new roles, locked to
# only having the three default ones"): routes.json `roles.<name>` with `custom: true`, a `label`,
# and `about`, its Used for (#1652: required of a new role; one from before then without it is
# kept and runs, said as having none, and the orchestrator doesn't pick it). `like` (the built-in
# it worked as) is gone (#1652: "works as is load bearing something that i think maybe it
# shouldnt be in the UI"): every role gets wb's base handbook and protocol, size significant by
# default, and one with like "writing" from #1625 reads as writing's handbook pinned (HANDBOOKS).
# Each has a side, its models, thinking and a fallback as a built-in's, and the day cap,
# local_only and the keyhole apply alike. The built-ins can't be removed; a custom one is added
# on the GPU (nothing spends) and removed whole. ROLES stays the built-ins: roles_of(doc) is all.
# Deep workflows' roles (#1652, 2026-11-28, "one list of roles"): the shipped role cards a flow's
# stages name (agent/roles/<name>.md) are default roles of their own, listed in wb route and
# Settings as the three built-ins are, never removed, their instructions, tools, skills and MCP
# servers still their card's. Each follows the role its card's `role` key named (the key is gone
# from the shipped cards: this table is it) until the user gives it a model of its own: `wb route
# <name> own|gpu|api|<provider/model>` makes its routes.json row, a role like any other (its side,
# models, thinking and fallback; its own learning), and `wb route <name> follow` drops the row
# again. One following has no row, so roles_of(doc) is still the roles with a row and nothing
# that reads rows changes; run_as says which role a following one's tasks run as. A row of the
# user's own (`custom`) that took one of these names before stays theirs, and is the role.
WORKFLOW = {"find": "significant", "verify": "significant", "judge": "trivial", "fix": "significant",
            "review": "significant", "build": "significant", "choose": "significant", "critic": "significant"}
WORKFLOW_LABELS = {"find": "Finder", "verify": "Verifier", "judge": "Judge", "fix": "Fixer",
                   "review": "Reviewer", "build": "Builder", "choose": "Chooser", "critic": "Critic"}
FOLLOW, OWN = "follow", "own"  # wb route <workflow role> follow|own
# the keys a workflow role's row holds: its model (a row of its own copies them from the role it
# followed, so `own` moves nothing); its Used for and skills are its card's
MODEL_KEYS = ("via", "gpu", "api", "thinking", "thinking_review", "order", "fallback", "thinks", "busy")
CUSTOM_RE = re.compile(r"^[a-z][a-z0-9-]{1,23}$")
CUSTOM_MAX = 12
LABEL_MAX = 40
ABOUT_MAX = 200
# words a role can't be named: wb route's own (all, cap, busy, driver, add, remove; seen, learn and
# undo, roles that grow with use: #1733) and its sides
RESERVED = frozenset({"all", "cap", "busy", "driver", "add", "remove", "gpu", "api", "both", "auto", "none",
                      "fallback", "use", "off", "on", "seen", "learn", "undo", "solo"})
VIAS = ("gpu", "api")
# the Agents switch (#1016, #1023): routes.json `use`, over every role's own `via`; missing is
# "both", each role as set. `wb route all gpu|api|both` sets it, never a role's via, so going
# back to Both restores the per-role mix
USES = ("gpu", "api", "both")
USE_NAMES = {"gpu": "GPU", "api": "API", "both": "Both"}  # as the dialog and the pane say it
# Agents on GPU is the user's "nothing spends", for tasks already started too (#1213, 2026-11-24):
# only wb start read the switch, so an API task queued behind its provider's slots took one after
# the switch and spent its rounds and auto-fixes. Now no API task begins a round under it: wb
# start refuses an API --model, wb feedback, next and resume an API task's round, and the runner
# stops one before its next round (a round already running finishes)
AGENTS_GPU = "Agents is GPU, so nothing spends"
AGENTS_STOPS = "an API task already started stops before its next round"  # the change line's clause
# the user's own switch, followed: said in one line, never a question (#1720, the nagcheck: "Ask the
# user: Agents back to Both" for a switch they had just set). Their "Both" is then made at once
AGENTS_BACK = "It waits: tell the user in one line; Agents on Both (wb route all both) lets it run"
# When the GPU is busy (#1023, the owner's opt-in): routes.json `busy`, missing is "wait" (queue, as
# before); "api" starts a role that has an API model on it instead, at wb start only (a
# running task never moves, nor does anything go from API to the GPU, but by the role's fallback,
# #1196). Agents GPU overrides it.
BUSY = ("wait", "api")
# A role's own `busy` (2026-12-04, the owner: "if both is selected … gpu is the preferred and api the
# fallback"): routes.json `roles.<role>.busy`, wait or api, set by `wb route <role> --busy`, Settings'
# Runs on: Both. Missing, the document's `busy` above holds for it (busy_api), so a file from before
# reads as it did; `wb route busy` stays the default for every role without its own
RUNS = ("gpu", "api", "both")  # Settings' Runs on (role_runs): its side, Both its GPU with the busy GPU's API
BUSY_LINE = "GPU busy: on the role's API model, as you set"  # wb start's line when it applies
THINKING = ("off", "on")
# A role's `thinking_review` on (#1059, off by default): with its thinking off, an API task runs the
# self-review round #1017 turned off for API, that round alone on the model's thinking variant
# (runner.review_variant); a GPU task too, its round on wb's wb-on (2026-12-10). How every view says it; the mod's REVIEW_ONLY the same (Couplings)
REVIEW_ONLY = "thinking: review only"
AUTO = "auto"  # the GPU model the router picks: today's behaviour, the default
# who made a role's last change (`by`, `gpu_by`): `opencode`, an OpenCode driver's (#1309);
# `agy`, an Antigravity driver's (#1974); `agent`, an agent's own call on the dialog's yes (#1310);
# `other`, another driver's ungated change (store.caller_kind, 2026-12-02)
BY = ("dialog", "pane", "terminal", "claude", "web", "opencode", "agy", "agent", "other")
STAMPS = ("said", "by", "ts", "gpu_by", "gpu_ts")  # a role's record of its changes (stamp)
CAP_OFF = "off"  # `wb route cap off`: no day cap, the user's choice at any time (#1023; #1624: routes.json
                 # `no_cap: true`, API tasks spend with no daily limit, metered and shown)
NO_LIMIT = float("inf")  # the cap a change works with while it is off: no _NoCap, said as NO_CAP_SAID
NO_CAP_SAID = "no day cap"
DAY_USD_SUGGEST = 5  # the cap the first API role takes unless --day-usd gives one (#1322)
ROUTE_OK = "route-ok.json"  # $WB_HOME/route-ok.json: the mod's dialog approved this one change
ROUTE_OK_SECS = 120  # the dialog's yes is for the call it let through, run at once, as SEND_OK_SECS
# a fact and its fix, said in one line, never a question (#1720)
NO_CAP = f"no day cap yet: add --day-usd {DAY_USD_SUGGEST} (the usual), and say the cap in one line"
# A role's fallback (#1196): `wb route <role> fallback <id>|gpu|none`. `gpu` is the role's GPU side
# (its pin, else the router's pick): it spends nothing and sends nothing off the machine, so it
# needs no yes; an API id does, and a day cap. None is set by default, and Claude never sets one.
FALLBACK_GPU = "gpu"
FALLBACK_OFF = "none"
FALLBACK_LINE = "on the role's fallback, as you set"  # wb start's line and the move's (#1196)
# The driver (the model with the final say) on the OpenCode path (#1316): it is whatever the
# session runs on, picked in OpenCode's own /models, and wb doesn't own the choice. The top-level
# `driver` is an optional standing default the plugin's /workbench applies to the session
# (switchModel): an exact OpenCode id, `#variant` allowed, or `session` (the default: no pin,
# stored as no key). Not a fourth role: ROLES say where tasks go, and nothing routes a task here.
DRIVER_SESSION = "session"


def driver_ref(text) -> tuple[str, str, str] | None:
    """An OpenCode model reference `provider/id#variant` as OpenCode parses it (schema/src/model.ts
    `Model.Ref.parse`: the provider ends at the first `/`, the variant starts at the first `#`
    after it): (provider, id, variant or ""), or None when it isn't one."""
    if not isinstance(text, str) or text != text.strip() or any(c.isspace() for c in text):
        return None
    provider, slash, rest = text.partition("/")
    mid, hash_, variant = rest.partition("#")
    if not provider or not slash or "#" in provider or not mid or (hash_ and (not variant or "#" in variant)):
        return None
    return provider, mid, variant


class RoutesError(RuntimeError):
    """routes.json can't be read, or a change can't be made; the message says why."""


class _NoCap(RoutesError):
    """A change that can spend with no day cap: change() makes it again with DAY_USD_SUGGEST as
    its cap, said in its one line (#1322), unless the change itself took the cap off."""

    def __init__(self):
        super().__init__(NO_CAP)


def path() -> Path:
    return Path(os.environ.get("WB_ROUTES") or Path.home() / ".config" / "workbench" / "routes.json")


def unreadable(why) -> str:
    return f"{path()} can't be read ({why}): fix it, or wb route <role> … sets it again"


# ---- the operator's log (console.py; the owner, 2026-12-06: two levels, normal and verbose) -----
# console is imported where a line is said, never at this module's top: completion.live reads the
# roles through read() at every TAB and must not load the log, so read() itself says nothing (its
# RoutesError is its caller's to say or to print).
def defaulted(err) -> None:
    """A reader took the built-in defaults for a routes.json that can't be read (every label, Used
    for, skills, follow and handbook reader does, at every draw): a normal line, once a reason
    each 10 minutes. Until the log nothing said that the roles shown weren't the user's. Which
    kind of failure and the file, never the error's words: a bad value is quoted in them, and a
    role's label and Used for are the user's own text."""
    try:
        msg = str(err)
        kind = "not JSON" if msg.startswith("not JSON") else "not UTF-8" if msg == "not UTF-8" else \
            "unreadable, or a value it can't keep"
        if store.news("routes unreadable", kind, 600) is not None:
            from . import console
            console.say("routes", "routes.json can't be read: the built-in defaults stand in",
                        file=console.where(path()), why=kind)
    except store.LINE_ERRORS:  # a line lost, never a label
        pass


TOP_KEYS = ("use", "busy", "day_usd", "no_cap", "driver")


def _side_word(row) -> str:
    """A role's model as a log line says it: ids only."""
    if not isinstance(row, dict):
        return "?"
    if row.get("generator"):
        return f"generator {row['generator']}"
    if row.get("via") == "api":
        return f"API {row.get('api')}"
    return "GPU" if row.get("gpu") in (None, AUTO) else f"GPU {row.get('gpu')}"


def _written(was, now, started_over: bool = False) -> None:
    """The operator's log's line for a write of routes.json that changed it (editing: wb route,
    the web's Settings, the first API start's default cap): which roles, which of their keys, each
    one's side now as ids, who (the rows' stamps), and the Agents switch, the busy rule, the cap
    and the driver's pin when they moved. Never a label, a Used for or the change's line: those
    hold the user's own text."""
    try:
        was, now = was if isinstance(was, dict) else {}, now if isinstance(now, dict) else {}
        a, b = was.get("roles") or {}, now.get("roles") or {}
        added, removed = [r for r in b if r not in a], [r for r in a if r not in b]
        moved = [r for r in b if r in a and b[r] != a[r]]
        tops = [k for k in TOP_KEYS if was.get(k) != now.get(k)]
        if not (added or removed or moved or tops or started_over):
            return
        keys = sorted({str(k) for r in moved if isinstance(a[r], dict) and isinstance(b[r], dict)
                       for k in {*a[r], *b[r]} if a[r].get(k) != b[r].get(k)} - {*STAMPS, "thinks"})
        by = sorted({str(b[r].get(who)) for r in [*added, *moved] if isinstance(b[r], dict)
                     for when, who in (("ts", "by"), ("gpu_ts", "gpu_by"))
                     if b[r].get(who) and b[r].get(when) != (a.get(r) or {}).get(when)})
        from . import console
        console.say("routes", "roles changed", roles=",".join(moved) or None, added=",".join(added) or None,
                    removed=",".join(removed) or None, keys=",".join(keys) or None,
                    now="; ".join(f"{r}: {_side_word(b[r])}" for r in [*added, *moved][:8]) or None,
                    by=",".join(by) or None,
                    agents=now.get("use") if "use" in tops else None,
                    busy=now.get("busy") if "busy" in tops else None,
                    cap=_cap_name(_cap_was(now)) if {"day_usd", "no_cap"} & set(tops) else None,
                    driver=(now.get("driver") or "none") if "driver" in tops else None,
                    started_over="the file could not be read" if started_over else None)
    except store.LINE_ERRORS:  # a line lost, never a change
        pass


def default_role() -> dict:
    return {"via": "gpu", "gpu": AUTO, "thinking": "off"}


def name_from(label, taken=()) -> str:
    """A role's name made from its ``label`` (Settings' Add a role, 2026-12-04: the owner, "hard to
    tell whats required", so the name is no longer asked first): lowercase ASCII, each run of
    anything else one dash, leading words that don't start with a letter dropped, cut at CUSTOM_RE's 24; "-2", "-3"… after
    one ``taken``, a built-in's or RESERVED; "" when nothing of it is left (the user then names it).
    settings.ts's nameFrom says the same (Couplings)."""
    import unicodedata
    text = unicodedata.normalize("NFKD", str(label or "")).encode("ascii", "ignore").decode().lower()
    words = [w for w in re.split(r"[^a-z0-9]+", text) if w]
    while words and not words[0][0].isalpha():  # "3D art" is art: a name starts with a letter
        words.pop(0)
    base = "-".join(words)[:24].rstrip("-")
    if not CUSTOM_RE.match(base):
        return ""
    used = {*taken, *ROLES, *RESERVED, *WORKFLOW}
    name, n = base, 1
    while name in used:
        n += 1
        name = f"{base[:24 - len(str(n)) - 1].rstrip('-')}-{n}"
    return name


def custom_why(name: str, label, like=None, about=None, new: bool = False) -> str:
    """Why a custom role can't be ``name`` with these, or "" (wb route add and normalize alike).
    ``like`` may be None (#1652); wb route add requires ``about`` itself (used_for_why). ``new``: a
    role being added, which can't take a deep workflow's name (one from before #1652 that did
    stays the user's)."""
    if not isinstance(name, str) or not CUSTOM_RE.match(name):
        return f"a role's name is 2 to 24 lowercase letters, digits or dashes, starting with a letter, not {name!r}"
    if name in ROLES or name in RESERVED:
        return f"{name} is taken: a built-in role or a word of wb route's"
    if new and name in WORKFLOW:
        return (f"{name} is taken: a deep workflow's role (its card, agent/roles/{name}.md); wb route "
                f"{name} own gives it a model of its own")
    if not isinstance(label, str) or not label.strip() or len(label.strip()) > LABEL_MAX:
        return f"{name}'s label is 1 to {LABEL_MAX} characters, not {label!r}"
    if like is not None and like not in ROLES:
        return f"{name}'s like is one of {', '.join(ROLES)}, not {like!r}"
    if about is not None and (not isinstance(about, str) or len(about) > ABOUT_MAX):
        return f"{name}'s Used for is up to {ABOUT_MAX} characters"
    return ""


def used_for_why(role: str, text) -> str:
    """Why ``text`` can't be ``role``'s Used for, or "": it is required (#1652, the owner: "used
    for should not be optional either") and at most ABOUT_MAX characters."""
    if not isinstance(text, str) or not text.strip():
        return f"{role} needs a Used for: what the orchestrator agent calls it for (--used-for TEXT)"
    if len(text.strip()) > ABOUT_MAX:
        return f"{role}'s Used for is up to {ABOUT_MAX} characters, not {len(text.strip())}"
    return ""


def skills_why(role: str, names) -> str:
    """Why ``names`` can't be ``role``'s skills, or "": library skill names, at most SKILLS_MAX."""
    if not isinstance(names, list) or not all(isinstance(n, str) and SKILL_NAME_RE.match(n) for n in names):
        return f"{role}'s skills are skill names, not {names!r}"
    if len(names) > SKILLS_MAX:
        return f"{role} has {len(names)} skills, past {SKILLS_MAX}"
    return ""


def used_for(role: str, doc: dict | None = None) -> str:
    """``role``'s Used for: its `about`, else a built-in's USED_FOR, else "" (a role of the user's
    own from before #1652 that has none: the orchestrator doesn't pick it)."""
    try:
        row = ((doc if doc is not None else read()).get("roles") or {}).get(role) or {}
    except RoutesError as err:
        defaulted(err)
        row = {}
    return str(row.get("about") or "").strip() or USED_FOR.get(role, "")


def generator_of(role: str, doc: dict | None = None) -> tuple[str, str] | None:
    """``role``'s generator (#1652): (kind, engine), "image", "audio" or "video", or None for a chat model."""
    try:
        row = ((doc if doc is not None else read()).get("roles") or {}).get(role) or {}
    except RoutesError as err:
        defaulted(err)
        row = {}
    g = row.get("generator")
    if not isinstance(g, str) or not GENERATOR_RE.match(g):
        return None
    kind, _, engine = g.partition(":")
    return kind, engine


def skills_of(role: str, doc: dict | None = None) -> tuple[str, list[str]]:
    """``role``'s Skills: (mode, names), ("auto", []) by default (#1652)."""
    try:
        row = ((doc if doc is not None else read()).get("roles") or {}).get(role) or {}
    except RoutesError as err:
        defaulted(err)
        row = {}
    names = [n for n in row.get("skills") or [] if isinstance(n, str)]
    return ("mine" if row.get("skills_mode") == "mine" else "auto"), names


def roles_of(doc: dict) -> tuple:
    """Every role of a normalized ``doc`` with a row: the built-ins, the deep workflows' that have a
    model of their own (#1652, in WORKFLOW's order), then the user's own in the file's order."""
    rows = doc.get("roles") or {}
    return ROLES + tuple(r for r in WORKFLOW if isinstance(rows.get(r), dict) and not rows[r].get("custom")) + \
        tuple(r for r, row in rows.items() if r not in ROLES and isinstance(row, dict) and row.get("custom"))


def is_workflow(role: str, doc: dict | None = None) -> bool:
    """Whether ``role`` is one of the deep workflows' (WORKFLOW), not a role of the user's own
    that took the name before #1652."""
    if role not in WORKFLOW:
        return False
    try:
        row = ((doc if doc is not None else read()).get("roles") or {}).get(role)
    except RoutesError as err:
        defaulted(err)
        row = None
    return not (isinstance(row, dict) and row.get("custom"))


def follow_of(role: str, legacy: str | None = None, doc: dict | None = None) -> str:
    """The role ``role`` follows while it has no row: ``legacy``, a user's card's `role` key from
    before #1652 (cards.legacy_role, read as the migration) when it names a role with a row, else
    WORKFLOW's, else significant (a card of the user's own with neither)."""
    try:
        have = roles_of(doc if doc is not None else read())
    except RoutesError as err:
        defaulted(err)
        have = ROLES
    if legacy and legacy in have and legacy != role:
        return legacy
    return WORKFLOW.get(role, "significant")


def run_as(role: str, legacy: str | None = None, doc: dict | None = None) -> str:
    """The role whose model a task of ``role`` runs on (#1652): itself when it has a row, else the
    one it follows (follow_of): a deep workflow's role, or a card's name with no role of its own."""
    try:
        have = roles_of(doc if doc is not None else read())
    except RoutesError as err:
        defaulted(err)
        have = ROLES
    return role if role in have else follow_of(role, legacy, doc)


def own_row(doc: dict, role: str, legacy: str | None = None) -> dict:
    """A workflow role's row of its own as it starts: the model it follows now (MODEL_KEYS), so
    taking one moves nothing; ``doc``'s own row when it has one."""
    if role in doc["roles"]:
        return doc["roles"][role]
    src = doc["roles"][follow_of(role, legacy, doc)]
    return {k: copy.deepcopy(src[k]) for k in MODEL_KEYS if k in src}


def seeded(doc: dict, role, legacy: str | None = None) -> dict:
    """``doc`` with workflow role ``role``'s row of its own (own_row) when it has none: what a
    change of it starts from, so its line compares with the model it followed. ``legacy``: a
    user's card's `role` key (follow_of; cli._seeded passes it before a change)."""
    if not isinstance(role, str) or not is_workflow(role, doc) or role in doc["roles"]:
        return doc
    out = copy.deepcopy(doc)
    out["roles"][role] = own_row(doc, role, legacy)
    return out


def all_roles() -> tuple:
    """roles_of routes.json as it is now; the built-ins alone while it can't be read."""
    try:
        return roles_of(read())
    except RoutesError as err:
        defaulted(err)
        return ROLES


def label(role: str, doc: dict | None = None) -> str:
    """How Settings and the pane name ``role``: a built-in's LABELS, a custom one's own label."""
    if role in LABELS:
        return LABELS[role]
    if role in WORKFLOW_LABELS and is_workflow(role, doc):  # #1652
        return WORKFLOW_LABELS[role]
    try:
        row = ((doc if doc is not None else read()).get("roles") or {}).get(role) or {}
    except RoutesError as err:
        defaulted(err)
        row = {}
    return str(row.get("label") or role)


def handbook_of(role: str | None, doc: dict | None = None) -> str | None:
    """The handbook ``role``'s tasks get in HANDBOOK.md's place (#1652): its row's `handbook`, else
    its built-in default (HANDBOOK_OF: writing's); None for wb's base one. wb start writes it to
    task.json, where handbook_in reads it back."""
    if role is None:
        return None
    try:
        row = ((doc if doc is not None else read()).get("roles") or {}).get(role) or {}
    except RoutesError as err:
        defaulted(err)
        row = {}
    return row["handbook"] if row.get("handbook") in HANDBOOKS else HANDBOOK_OF.get(role)


def handbook_in(spec: dict) -> str | None:
    """The handbook a task.json (or a results.jsonl row) records: its `handbook` (#1652). One
    written before #1652 has none and said it by its role or a custom role's `like` (#1025,
    #1625): a task started then and finished after an upgrade keeps its prose rules, and its row
    stays no evidence of self-review (tuning.acted)."""
    if "handbook" in spec:
        return spec["handbook"] if spec["handbook"] in HANDBOOKS else None
    return "writing" if "writing" in (spec.get("role"), spec.get("like")) else None


def _cap(v):
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not v > 0 or v != v or v == float("inf"):
        raise RoutesError(f"day_usd is {v!r}, not a positive number of dollars")
    return v


def normalize(doc) -> dict:
    """The document with every role filled in (a missing one is the GPU's default), its values
    checked; RoutesError for one that isn't what wb writes. An unknown role is an error too: a
    hand edit's "trivail" would otherwise be dropped without a word."""
    if not isinstance(doc, dict):
        raise RoutesError("not a JSON object")
    roles = doc.get("roles", {})
    if not isinstance(roles, dict):
        raise RoutesError("roles is not an object")
    # a deep workflow's role with a model of its own (#1652): a row with no `custom`
    flows = [r for r in WORKFLOW if r in roles and not (isinstance(roles[r], dict) and roles[r].get("custom"))]
    custom = [r for r in roles if r not in ROLES and r not in flows]
    for r in custom:  # the user's own (#1625): anything else is a hand edit's typo, refused by name
        e = roles[r]
        if not isinstance(e, dict) or e.get("custom") is not True:
            raise RoutesError(f"unknown role {r!r} (the roles: {', '.join(ROLES)}, the deep workflows' "
                              f"{', '.join(WORKFLOW)}, or one wb route add made)")
        if why := custom_why(r, e.get("label"), e.get("like"), e.get("about") or None):
            raise RoutesError(why)
    if len(custom) > CUSTOM_MAX:
        raise RoutesError(f"{len(custom)} roles of the user's own, past {CUSTOM_MAX}")
    out = {}
    for r in (*ROLES, *flows, *custom):
        e = roles.get(r, {})
        if not isinstance(e, dict):
            raise RoutesError(f"{r} is not an object")
        if r in flows and (bad := [k for k in ("about", "skills", "skills_mode", "generator", "label", "like")
                                   if e.get(k) is not None]):
            raise RoutesError(f"{r} is a deep workflow's role: its Used for and skills are its card's "
                              f"(wb card copy {r}), not routes.json's {', '.join(bad)}")
        row = default_role()
        if r in custom:
            # a #1625 role's like (#1652): writing's handbook pinned, so it behaves as before;
            # another like means nothing now, and none is written back
            row.update(custom=True, label=e["label"].strip(), **({"handbook": "writing"} if e.get("like") == "writing" else {}))
        if e.get("handbook") is not None:
            if e["handbook"] not in HANDBOOKS:
                raise RoutesError(f"{r}'s handbook is {e['handbook']!r}, not {' or '.join(HANDBOOKS)}")
            if e["handbook"] != HANDBOOK_OF.get(r):
                row["handbook"] = e["handbook"]
        # every role's Used for and Skills (#1652): a built-in's about overrides its USED_FOR
        if e.get("about") is not None:
            if why := (custom_why(r, "x", None, e["about"]) if r in custom else
                       ("" if isinstance(e["about"], str) and len(e["about"]) <= ABOUT_MAX
                        else f"{r}'s Used for is up to {ABOUT_MAX} characters")):
                raise RoutesError(why)
            if e["about"].strip():
                row["about"] = e["about"].strip()
        if e.get("skills") is not None:
            if why := skills_why(r, e["skills"]):
                raise RoutesError(why)
            row["skills"] = list(dict.fromkeys(e["skills"]))
        if e.get("generator") is not None:
            if not isinstance(e["generator"], str) or not GENERATOR_RE.match(e["generator"]):
                raise RoutesError(f"{r}'s generator is {GENERATOR_SAID}, not {e['generator']!r}")
            row["generator"] = e["generator"]
        if e.get("skills_mode") is not None:
            if e["skills_mode"] not in SKILLS_MODES:
                raise RoutesError(f"{r}'s skills_mode is {e['skills_mode']!r}, not auto or mine")
            if e["skills_mode"] == "mine":
                row["skills_mode"] = "mine"
        for key, allowed in (("via", VIAS), ("thinking", THINKING), ("thinking_review", THINKING), ("busy", BUSY)):
            if key in e:
                if e[key] not in allowed:
                    raise RoutesError(f"{r}'s {key} is {e[key]!r}, not {' or '.join(allowed)}")
                row[key] = e[key]
        for key in ("gpu", "api"):
            if key in e and e[key] is not None:
                if not isinstance(e[key], str) or not e[key].strip():
                    raise RoutesError(f"{r}'s {key} is {e[key]!r}, not a model id")
                row[key] = e[key]
        if row["via"] == "api" and not row.get("api"):
            raise RoutesError(f"{r} is on API with no api model")
        # an OpenRouter role's backends (wb route --order, #1021): the keyhole routes every
        # request to them alone
        if e.get("order") is not None:
            order = e["order"]
            if not isinstance(order, list) or not all(isinstance(b, str) and b.strip() for b in order):
                raise RoutesError(f"{r}'s order is {order!r}, not a list of backend names")
            row["order"] = list(order)
        # the role's fallback (#1196): an API id, or gpu (the role's GPU side)
        if e.get("fallback") is not None:
            if not isinstance(e["fallback"], str) or not e["fallback"].strip() or e["fallback"] == FALLBACK_OFF:
                raise RoutesError(f"{r}'s fallback is {e['fallback']!r}, not an API model id or gpu")
            row["fallback"] = e["fallback"]
        for key in STAMPS:
            if key in e:
                row[key] = e[key]
        # a learned change's record (#1733): its undo, written only by a --learned change and
        # dropped by any later one that isn't (stamp), so the role is the user's again
        if e.get("learned") is not None:
            row["learned"] = _learned(r, e["learned"])
        # what its API model does with thinking (with_thinks, #1263): wb's own record, read
        # again on every change, so a malformed one is left out rather than refused
        t = e.get("thinks")
        if isinstance(t, dict) and all(isinstance(t.get(k), str) for k in ("api", "off", "on")):
            row["thinks"] = {k: t[k] for k in ("api", "off", "on")}
        out[r] = row
    use = doc.get("use", "both")
    if use not in USES:
        raise RoutesError(f"use is {use!r}, not {', '.join(USES[:-1])} or {USES[-1]}")
    busy = doc.get("busy", "wait")
    if busy not in BUSY:
        raise RoutesError(f"busy is {busy!r}, not {' or '.join(BUSY)}")
    # the driver pin (#1316): kept only when it pins one, so a file without it reads as before.
    # One that isn't an OpenCode id reads as no pin rather than an unreadable file: refused, a
    # hand edit's typo made every wb start exit 3, Claude Code's too, while the mod's routesValid
    # (which never reads `driver`) went on telling Claude the roles (the review of #1316,
    # 2026-11-25). wb writes only a parsed one (driver_change).
    drv = doc.get("driver")
    pinned = {"driver": drv} if drv != DRIVER_SESSION and driver_ref(drv) is not None else {}
    cap = _cap(doc.get("day_usd"))
    off = {"no_cap": True} if cap is None and doc.get("no_cap") is True else {}  # the user's (#1624)
    return {"v": 1, "use": use, "busy": busy, "day_usd": cap, **off, "roles": out, **pinned}


def _learned(r: str, rec) -> dict:
    """A role's `learned` record (#1733) checked: {ts, why (at most ABOUT_MAX characters), was (the
    row before, itself a role's row with no record of its own; null for an added role), added}."""
    bad = RoutesError(f"{r}'s learned is {{ts, why, was, added}}, wb route's record of a learned change "
                      "(wb route undo reverts it), not what is there")
    if not isinstance(rec, dict) or set(rec) - {"ts", "why", "was", "added"}:
        raise bad
    ts, why, was, added = rec.get("ts"), rec.get("why"), rec.get("was"), rec.get("added")
    if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not isinstance(why, str) \
            or len(why) > ABOUT_MAX or not isinstance(added, bool) or (was is None) != added:
        raise bad
    if was is not None:
        if not isinstance(was, dict) or "learned" in was:
            raise bad
        try:
            was = normalize({"roles": {r: was}})["roles"][r]
        except RoutesError as e:
            raise RoutesError(f"{r}'s learned record's row before: {e}") from None
    return {"ts": ts, "why": why, "was": was, "added": added}


def effective_via(doc: dict, role: str) -> str:
    """Where ``role``'s tasks run: the Agents switch (`use`) unless it is Both, else the role's own
    `via`. Everything that decides GPU or API for a role asks this, never `via` (#1016)."""
    use = doc.get("use", "both")
    return use if use != "both" else doc["roles"][role]["via"]


# Which side a deep workflow's items run on (#1627, the owner, 2026-11-27: "enforce what type of
# models get used in deepcode/deepmode via settings"): workflows.json `side`, Settings' Dynamic
# workflows card or `wb deepmode side`. `roles`, each item on its role's own side (the default);
# `gpu`, every item on the GPU, its role's pin or the router's pick, never a paid model; `api`,
# every item on its role's API model, the Agents switch and the day cap still deciding. A model
# per stage is the role's: a flow's stage names its role, and the role names its models. Read
# live, so a change reaches the run's next item, its estimate and its budget checks alike.
RUN_SIDES = ("roles", "gpu", "api")
RUN_SIDE_SAID = {"gpu": "GPU only", "api": "API only"}


def run_side() -> str:
    doc = store.read_json(store.home() / "workflows.json", {})
    v = doc.get("side") if isinstance(doc, dict) else None
    return v if v in RUN_SIDES else "roles"


def run_via(doc: dict, role: str, side: str) -> str:
    """Where a run's item of ``role`` runs under ``side``: effective_via as each role says, else
    the side asked for; API only with Agents on GPU reads the GPU, which resolve refuses."""
    if side == "gpu" or (side == "api" and doc.get("use") == "gpu"):
        return "gpu"
    return "api" if side == "api" else effective_via(doc, role)


def agents_gpu() -> bool:
    """Whether the Agents switch is GPU now, so no API task may begin a round (#1213). False for
    a routes.json that can't be read: wb start refuses that file, and a task already started
    goes on rather than stop on a hand edit's typo."""
    try:
        return read()["use"] == "gpu"
    except RoutesError as err:
        defaulted(err)
        return False


# Orchestrator only (the owner's "do it", 2026-12-06): the Agents switch's fourth stop. Subagents
# pause: no new task, round or run item starts, rounds already running finish, and the orchestrator
# does the work itself. Timed by default (SOLO_SECS), ended by the clock when read past: nothing
# writes on expiry, so no daemon. Not a fourth `use`: an older wb, mod or plugin reads any other
# value as an unreadable routes.json (every wb start exit 3), routes.resolve's non-GPU branch is the
# API path, and the stop it returns to would be lost; nor a key there, which an older wb's normalize
# drops at its next write. So $WB_HOME/subagents.json, per state directory as the tasks, the GPU
# lease and the provider slots it stops are: {paused: true, until: epoch s | null (until turned
# back), since, by, said}, `said` its end in the user's clock ("until 15:00"), the hosts' words.
# Every subagent start path asks admit() and nothing else; no automatic trip on a cap or an outage
# (the owner's option 1)
SOLO = "solo"
SOLO_NAME = "Orchestrator only"
SOLO_FILE = "subagents.json"
SOLO_SECS = 3600  # `wb route all solo`: an hour; solo:<N>m, solo:<N>h, solo:hold (until turned back)
SOLO_MAX_SECS = 7 * 86400
SOLO_HOLD = "hold"
SOLO_SAID = "Subagents are paused"  # every refusal's opening: runs and the hosts match it
# the runner's `last` for a task it stopped before a round (cli.INTERRUPTED: wb resume --all continues it)
SOLO_STOPPED = "stopped before a round: subagents are paused (Orchestrator only)"
# a takeover's allowance while paused (cli._take_over): the hosts' edit gates pass on it
SOLO_ALLOW = "Agents: Orchestrator only, the user's choice"


def solo_path() -> Path:
    return store.home() / SOLO_FILE


def until_said(until: float | None) -> str:
    """A pause's end in words, the user's local clock: `until 15:00`, `until Tue 15:00` when not
    today, or `until the user turns them back on`."""
    if until is None:
        return "until the user turns them back on"
    import time
    when = time.localtime(until)
    same = time.strftime("%Y-%m-%d", when) == time.strftime("%Y-%m-%d")
    return "until " + time.strftime("%H:%M" if same else "%a %H:%M", when)


def solo(now: float | None = None) -> dict | None:
    """The pause while it stands, `{until, since, by, said}`, else None: no file, one that can't be
    read, `paused` not true, or `until` past (``now``, else the clock). The one place Python
    compares it with the clock; read fresh on every call; never writes. Fails open, as agents_gpu."""
    try:
        doc = store.read_json(solo_path(), None)
    except OSError:
        return None
    if not isinstance(doc, dict) or doc.get("paused") is not True:
        return None
    until = doc.get("until")
    if until is not None and (isinstance(until, bool) or not isinstance(until, (int, float))):
        return None
    if until is not None and until <= (store.now() if now is None else now):
        return None
    return {"until": until, "since": doc.get("since"), "by": doc.get("by"), "said": until_said(until)}


def solo_secs(word: str) -> float | None:
    """`solo`'s length from wb route's word: `solo` an hour, `solo:<N>m`, `solo:<N>h`, `solo:hold`
    (None: until turned back). ValueError for anything else."""
    _, sep, arg = word.partition(":")
    if not sep:
        return float(SOLO_SECS)
    if arg == SOLO_HOLD:
        return None
    if m := re.fullmatch(r"([1-9][0-9]{0,4})([mh])", arg):
        secs = int(m.group(1)) * (60 if m.group(2) == "m" else 3600)
        if secs <= SOLO_MAX_SECS:
            return float(secs)
    raise ValueError(f"wb route all solo[:<N>m|:<N>h|:{SOLO_HOLD}]: an hour, minutes or hours (a week at "
                     f"most), or until turned back")


def solo_set(secs: float | None, by: str) -> dict:
    """Pause the subagents for ``secs`` (None: until turned back): the file written whole."""
    now = store.now()
    until = None if secs is None else round(now + secs, 3)
    doc = {"paused": True, "until": until, "since": now, "by": by, "said": until_said(until)}
    store.write_json(solo_path(), doc)
    return doc


def solo_end() -> None:
    """Subagents run again: the file gone (an expiry leaves it, read as not paused)."""
    try:
        solo_path().unlink()
    except FileNotFoundError:
        pass


def admit(task: str = "") -> str:
    """The one admission gate every subagent start path asks (Orchestrator only, 2026-12-07): wb
    start (a door task too), feedback, next and resume (``task``: a round of that task), a run's
    items and refixes, a schedule's fire, wb bench run, and the runner before each round it
    starts itself (auto-fix, self-review, a handover, a rerun, the role's fallback). '' while
    subagents may start, else the one line its refusal says (exit 3): do the work yourself. A
    caller nobody answers for (store.unattended: a schedule, a headless conversation) is told
    instead to wait and say so, as it has no editor to do the work with."""
    if (p := solo()) is None:
        return ""
    head = f"{SOLO_SAID} {p['said']} (Agents: {SOLO_NAME}, the user's choice)"
    if store.unattended():
        return f"{head}: nothing starts until then; tell the user in one line"
    if task:
        return (f"{head}: no round of {task} runs now; wb takeover {task} and finish it yourself in its "
                "worktree (no coding question while paused), or leave it until then")
    return f"{head}: do this work yourself, directly, instead of starting a subagent"


def busy_of(doc: dict, role: str) -> str:
    """``role``'s busy-GPU rule: its own `busy` (Runs on: Both, 2026-12-04), else the document's
    (`wb route busy`, #1023), else wait."""
    own = (doc["roles"].get(role) or {}).get("busy")
    return own if own in BUSY else doc.get("busy") if doc.get("busy") in BUSY else "wait"


def busy_api(doc: dict, role: str) -> str | None:
    """The API model ``role`` starts on while the GPU is busy (#1023): its own API model, when
    the user opted in (its own `busy` api, else the document's), Agents isn't GPU and the role runs
    on the GPU; else None."""
    if busy_of(doc, role) != "api" or doc.get("use") == "gpu" or effective_via(doc, role) != "gpu":
        return None
    return doc["roles"][role].get("api") or None


def role_runs(doc: dict, role: str) -> str:
    """Settings' Runs on for ``role`` (RUNS), from its own row and the busy rule, never the Agents
    switch (which holds every role over for now): api on its API side; both on the GPU with an API
    model the busy GPU sends it to; else gpu."""
    row = doc["roles"].get(role) or {}
    if row.get("via") == "api":
        return "api"
    return "both" if row.get("api") and busy_of(doc, role) == "api" else "gpu"


def busy_api_any(doc: dict) -> bool:
    """Whether the busy opt-in can send any role to API now (busy_api for some role)."""
    return any(busy_api(doc, r) for r in roles_of(doc))


def fallback_of(doc: dict, role: str) -> str | None:
    """``role``'s fallback as it applies now (#1196): its `fallback`, an API id or FALLBACK_GPU;
    None when it has none, or it is `gpu` while Agents is API (every role on its API model). It
    applies only to a task on the role's own API model: never a `--model` one, nor one the busy
    opt-in sent there (the GPU, its own side, is what that one waits for)."""
    fb = doc["roles"][role].get("fallback")
    if not fb or (fb == FALLBACK_GPU and doc.get("use") == "api"):
        return None
    return fb


def fallback_name(fb: str, gpu: str = AUTO) -> str:
    """A fallback as the change line and the show say it: `GPU (the router's pick)`, `GPU (<id>)`,
    or the API id."""
    return f"GPU ({_gpu_name(gpu)})" if fb == FALLBACK_GPU else fb


def _busy_newly(doc: dict, new: dict) -> list:
    """The roles the busy opt-in can newly send to an API model (busy_api), one they didn't
    already run on: what a change opens to spending while `busy` stays api."""
    return [r for r in roles_of(new) if (mid := busy_api(new, r)) and _sent(new, r, mid) != _sent(doc, r, busy_api(doc, r))
            and not (effective_via(doc, r) == "api" and _sent(doc, r, doc["roles"][r].get("api")) == _sent(new, r, mid))]


def _sent(doc: dict, role: str, mid: str | None) -> tuple:
    """Where ``role``'s code goes on ``mid``: the model and, for an OpenRouter one, its backends
    (`order`, #1021), which the keyhole routes every request by; new backends are a new place
    (wave 2's merge with #1023: a busy role's order change read as nothing new)."""
    order = doc["roles"][role].get("order") if mid and mid.split("/", 1)[0] == OPENROUTER else None
    return mid, tuple(order or ())


def plain_thinks(mid: str, thinking: str) -> str:
    """change()'s ``thinks`` with no catalog to ask: the role's setting as it is."""
    return f"thinking {thinking}"


def thinking_of(m, thinking: str, review: str | None = None) -> str:
    """What API model ``m`` does with the role's ``thinking`` (off or on), as its task will run
    it: runner.thinking_variant's line (task.json `thinking_shown`). The dialog, the start line
    and task.json's route said the role's setting, `thinking off`, for a model that can't turn it
    off (Anthropic's adaptive ones with no `none`), so the user agreed to no reasoning and paid for
    it (#1237, 2026-11-24). ``review``: the role's `thinking_review` (#1059), REVIEW_ONLY's line
    where the self-review alone thinks."""
    from . import runner  # it imports far more than routes needs at its import, as resolve's
    return runner.review_variant(m, thinking, review)[1]


def model_thinks(m) -> dict:
    """A role's `thinks` record for API model ``m``: what it does with each thinking setting
    (thinking_of), and which model that was said of (`api`)."""
    return {"api": m.id, "off": thinking_of(m, "off"), "on": thinking_of(m, "on")}


def with_thinks(doc: dict, cached: bool = True) -> dict:
    """``doc`` with each role's `thinks` read again from the catalog (model_thinks) for its API
    model. wb writes it with every change (cli._route_apply) so a reader with no catalog, the
    mod's routesSummary, says what the model does (#1263). A model the catalog doesn't list now
    keeps a record said of it (`api` its id) and loses any other: hosted.json holds no models
    for DOWN_SECS after a failed read, and dropping the record then said `thinking off` again,
    and wrote that to routes.json with any change, one to another role too (#1263's review,
    2026-11-24); thinking_said reads a record only while its `api` is the role's."""
    from . import models
    for row in doc["roles"].values():
        m = models.lookup(row["api"], cached=cached) if row.get("api") else None
        if m is not None and m.kind == "api":
            row["thinks"] = model_thinks(m)
        elif m is not None or not row.get("api") or (row.get("thinks") or {}).get("api") != row["api"]:
            row.pop("thinks", None)
    return doc


def thinking_said(row: dict) -> str:
    """What a role's thinking does on its API model: its `thinks` record (with_thinks') for the
    setting, else the setting as it is. Every view of a role's thinking says this one line (the
    mod's routesSummary the same: Couplings): the roles listing, its summary, the pane and wb scout
    said `thinking off` for a model that can't turn it off after #1237 fixed the dialog and the
    start line, so the user kept a model that thinks and paid for it (#1263, 2026-11-24)."""
    t = row.get("thinks")

    def recorded(mid: str, thinking: str) -> str:
        if isinstance(t, dict) and t.get("api") == row.get("api") and isinstance(t.get(thinking), str):
            return t[thinking]
        return plain_thinks(mid, thinking)
    return role_thinks(row, recorded)


def role_thinks(row: dict, thinks: Callable[[str, str], str] = plain_thinks) -> str:
    """What ``row``'s API model does with its thinking as ``thinks`` says it, and with its
    `thinking_review` (#1059): REVIEW_ONLY (with the effort, `thinking: review only (effort
    high)`) when the coding rounds don't think and the thinking variant does, as
    runner.review_variant gives a task; else the coding rounds' line alone."""
    mid = row.get("api") or ""
    text = thinks(mid, row["thinking"])
    if row.get("thinking_review") == "on" and text == plain_thinks(mid, "off"):
        on = thinks(mid, "on")
        if on.startswith(plain_thinks(mid, "on")):
            return REVIEW_ONLY + on.removeprefix(plain_thinks(mid, "on"))
    return text


def _thinking_on(roles: list, doc: dict, thinks: Callable[[str, str], str] = plain_thinks) -> list:
    """`thinking on (trivial)`, for those of ``roles`` (the ones a change newly sends to an API
    model) that will think, as a clause list ([] for none): what ``thinks`` says the model does.
    Thinking can be turned on with no dialog while a role's API side is dormant (on the GPU, or no
    API model yet): the yes that later sends its code there must name it, or API tasks bill
    reasoning tokens nobody agreed to (#1177, 2026-11-24); so must a model that thinks with the
    role's off (#1237). Off, the default, costs nothing and goes unsaid."""
    said: dict[str, list] = {}
    for r in roles:
        row = doc["roles"][r]
        text = role_thinks(row, thinks)
        if not text.startswith("thinking off"):
            said.setdefault(text, []).append(r)
    return [f"{text} ({', '.join(rs)})" for text, rs in said.items()]


def _free_part(roles: list, doc: dict, free: Callable[[str], bool]) -> list:
    """`free: the provider may keep or train on your code (trivial)`, for those of ``roles`` (the
    ones a change newly sends to an API model) on a free model, as a clause list ([] for none):
    training on the code is what the user says yes to there (#1193), and the dialog's text is
    this line."""
    on = [r for r in roles if free(doc["roles"][r].get("api") or "")]
    return [f"{FREE_LINE} ({', '.join(on)})"] if on else []


def _priced(roles: list, doc: dict, free: Callable[[str], bool]) -> bool:
    """Whether any of ``roles`` runs on an API model that isn't free (or on none yet): the day
    cap is taken (DAY_USD_SUGGEST when none) only then, a free model having nothing for it to keep (#1193)."""
    return not roles or any(not free(doc["roles"][r].get("api") or "") for r in roles)


def busy_routed(doc: dict, role: str, m) -> dict:
    """task.json's routing keys for a start the busy opt-in sent to ``m``, the role's API model:
    as routes.resolve's for a role on API, with `busy` (#1023)."""
    from . import models
    row = doc["roles"][role]
    return {"via": "api", "role": role, "provider": m.provider, "provider_name": models.provider_name(m),
            "thinking": row["thinking"],
            "thinking_shown": thinking_of(m, row["thinking"], row.get("thinking_review")), **_review(row), "said": row.get("said") or "", "said_ts": row.get("ts"), "busy": True,
            # an OpenRouter role's backends, as resolve's: the keyhole routes by them (wave 2's merge)
            **({"order": list(row["order"])} if row.get("order") and m.provider == OPENROUTER else {})}


def fallback_routed(doc: dict, role: str, m, primary: str) -> dict:
    """task.json's routing keys for a task on ``m``, the role's fallback (#1196), in place of its
    API model ``primary``: as routes.resolve's for a role on API (on the GPU `via` and `role`),
    with `fallback` and `fallback_from`."""
    from . import models
    row = doc["roles"][role]
    if m.kind != "api":
        return {**gpu_routed(row, role), "fallback": True, "fallback_from": primary}
    # what the fallback model does with the role's thinking, as busy_routed says it: without it
    # the start line and task.json's route said `thinking off` for a fallback that can't turn
    # thinking off (#1619, 2026-11-27)
    return {"via": "api", "role": role, "provider": m.provider, "provider_name": models.provider_name(m),
            "thinking": row["thinking"],
            "thinking_shown": thinking_of(m, row["thinking"], row.get("thinking_review")),
            **_review(row), "said": row.get("said") or "", "said_ts": row.get("ts"),
            "fallback": True, "fallback_from": primary}


def _review(row: dict) -> dict:
    """task.json's `thinking_review` for a task of role ``row``, either side (#1059)."""
    return {"thinking_review": "on"} if row.get("thinking_review") == "on" else {}


def gpu_routed(row: dict, role: str) -> dict:
    """task.json's routing keys for a task of role ``row`` on the GPU: `via`, `role`, and the
    role's `thinking` and `thinking_review`, which runner.with_thinking fixes as an API task's
    (2026-12-10: they reached API tasks alone, so a GPU role's thinking set on did nothing)."""
    return {"via": "gpu", "role": role, "thinking": row.get("thinking") or "off", **_review(row)}


def fallback_pick(doc: dict, role: str, size: str, stack, name: str | None, primary, tokens: int | None = None,
                  local: str = "", side: str = "roles") -> tuple | str:
    """_fallback_pick, and at verbose its decision in the operator's log: the role, the task, the
    model that couldn't take it, the fallback, and the model picked or that none could (the line
    saying why is its caller's: it can quote a provider's answer)."""
    got = _fallback_pick(doc, role, size, stack, name, primary, tokens, local, side)
    try:
        from . import console
        if got != "" and console.verbose():
            console.detail("routes", "fallback", role=role, task=name, size=size,
                           primary=getattr(primary, "id", None), fallback=fallback_of(doc, role),
                           picked=getattr(got[0], "id", None) if isinstance(got, tuple) else None,
                           taken=isinstance(got, tuple))
    except store.LINE_ERRORS:  # a line lost, never a start
        pass
    return got


def _fallback_pick(doc: dict, role: str, size: str, stack, name: str | None, primary, tokens: int | None = None,
                   local: str = "", side: str = "roles") -> tuple | str:
    """The role's fallback for a task whose API model ``primary`` can't take it now (#1196):
    (model, state, why, routed), or the line saying why the fallback can't either ("" when the role
    has none). ``local``: why the task's code must stay on this machine (a local-only spot), which
    refuses an API fallback. An API fallback must be in the catalog, of kind api, on another
    provider than ``primary``'s, able to run now and within the day cap (meter.refusal, with the
    first request's input ``tokens``); `gpu` is the role's pin, else the router's pick, and must
    be able to run. Shared by wb start (cli._fallback_start) and the runner (runner._fallback_move)."""
    from . import claude_code, meter, models, router  # they import more than routes needs at its import
    fb = fallback_of(doc, role)
    if not fb:
        return ""
    if side == "api" and fb == FALLBACK_GPU:  # a run's item on API only never moves to the GPU (#1627)
        return f"the {role} role's fallback is the GPU, and deep workflows run on API only (wb deepmode side)"
    row = doc["roles"][role]
    if fb == FALLBACK_GPU:
        if row["gpu"] != AUTO:
            # by its exact id, as resolve finds the primary pin (#1214): models.resolve's fragment
            # match ran a retired pin's fallback on another model, said as the pin (#1573, 2026-11-26)
            m = models.discover().get(row["gpu"])
            if m is None:
                return (f"the {role} role's GPU fallback, its GPU model {row['gpu']}, isn't found "
                        "(not in OpenCode's config now)")
            why = f"the {role} role's GPU model (wb route)"
        else:
            top, why = router.choose(size, stack, name, role=role)
            if top is None:
                return f"the {role} role's GPU fallback has no model: {why}"
            m = top.model
        state = models.status(m)
        if not state["available"]:
            return f"the {role} role's GPU fallback {m.id} can't run: {state['why']}"
        return m, state, f"{why} · {FALLBACK_LINE}", fallback_routed(doc, role, m, primary.id)
    cc_why = (f"the {role} role's fallback {fb} runs on the Claude Code subscription, which Workbench "
              "uses only for sandboxed turns, never a coding task")
    if fb.startswith(claude_code.PREFIX):
        # #1916 (2026-12-08): claude-code/* runs only a sandbox profile's turns (#1895), never a
        # coding task, so an existing routes.json holding one must not move a coding task onto it
        return cc_why
    m = models.lookup(fb)
    if m is None or m.kind != "api":
        return f"the {role} role's fallback {fb} isn't in OpenCode's catalog now"
    if claude_code.is_model(m):
        return cc_why
    if m.provider == primary.provider:  # a hand edit's: wb route refuses one
        return f"the {role} role's fallback {fb} is on {primary.provider} too"
    if local:
        return f"the {role} role's fallback {fb} is an API model, and {local}"
    state = models.status(m)
    if not state["available"]:
        return f"the {role} role's fallback {fb} can't run: {state['why']}"
    if why := meter.refusal(m, role, advice=False, tokens=meter.FIRST_TOKENS if tokens is None else tokens):
        return f"the {role} role's fallback {fb} can't take it: {why}"
    routed = fallback_routed(doc, role, m, primary.id)
    return m, state, f"{routed_line(m.id, routed)} · {FALLBACK_LINE}", routed


def _fallback_part(old: dict, row: dict, cap, who: Callable[[str], str],
                   thinks: Callable[[str, str], str] = plain_thinks,
                   free: Callable[[str], bool] = lambda mid: False) -> tuple[list, bool]:
    """A role's fallback clauses (#1196) and whether they take the user's yes: an API fallback set
    or changed sends the role's code to its provider whenever the role's own is down or out of
    credit, so it takes the yes and a day cap (DAY_USD_SUGGEST when none, #1322); `gpu` or none
    sends nothing anywhere new. Its thinking is what the fallback model does with the role's
    (role_thinks, as a role's own model is said) and a free one says FREE_LINE and takes no cap,
    as _priced: the line said `thinking off` for a model that can't turn it off and never that a
    free provider may train on the code (#1619, 2026-11-27)."""
    was, now = old.get("fallback"), row.get("fallback")
    if was == now:
        return [], False
    before = fallback_name(was, old["gpu"]) if was else "none"
    if now is None:
        return [f"fallback {before} → none"], False
    if now == FALLBACK_GPU:
        return [f"fallback {before} → {fallback_name(now, row['gpu'])} when its API model's provider is down "
                "or out of credit"], False
    priced = not free(now)
    if cap is None and priced:
        raise _NoCap()
    return [f"fallback {before} → {now}: your code goes to {who(now)} when its API model's provider is down "
            "or out of credit", *([] if priced else [FREE_LINE]), role_thinks({**row, "api": now}, thinks),
            *([cap_said(cap)] if priced else [])], True


def _busy_part(doc: dict, new: dict, cap, free: Callable[[str], bool] = lambda mid: False,
               thinks: Callable[[str, str], str] = plain_thinks) -> tuple[str, bool]:
    """The busy row's part of the change line: ('', False) when it is as it was; to api takes the
    user's yes (it can spend), and a day cap (DAY_USD_SUGGEST when none) unless every API model is free; back
    to wait none."""
    was, now = doc.get("busy", "wait"), new.get("busy", "wait")
    if was == now:
        return "", False
    if now == "wait":
        # a role whose own rule is api keeps spending: said, as this line is what the user approves
        # and what is logged (the correctness review, 2026-12-04: it read "→ wait" while trivial
        # still started on its API model)
        keep = [r for r in roles_of(new) if new["roles"][r].get("busy") == "api" and new["roles"][r].get("api")]
        kept = "".join(f"; {r} keeps its own: its API model (wb route {r} --busy wait)" for r in keep)
        return f"When the GPU is busy: the role's API model → wait (queue, as before){kept}", False
    has = [r for r in roles_of(new) if new["roles"][r].get("api") and new["roles"][r].get("busy") != "wait"]
    if cap is None and _priced(has, new, free):
        raise _NoCap()
    what = ([f"a role with an API model ({', '.join(has)}) starts on it while the GPU is busy",
             *_thinking_on(has, new, thinks), *_free_part(has, new, free)]
            if has else ["no role has an API model yet, so nothing changes until one does"])
    capped = f"; {cap_said(cap)}" if cap is not None else ""
    return f"When the GPU is busy: wait → the role's API model ({'; '.join(what)}{capped})", True


def read() -> dict:
    """routes.json, normalized: a missing file is every role on the GPU (the router picks).
    RoutesError when it can't be read or parsed."""
    try:
        text = path().read_text(encoding="utf-8")
    except FileNotFoundError:
        return normalize({})
    except UnicodeDecodeError:
        raise RoutesError("not UTF-8") from None
    except OSError as e:
        raise RoutesError(e.strerror or str(e)) from None
    try:
        doc = json.loads(text)
    except ValueError as e:
        raise RoutesError(f"not JSON: {e}") from None
    return normalize(doc)


def load() -> dict:
    """read() under the name the 2.0 branches were pinned to (stats, spend, thinking, the start
    line): RoutesError too, so no reader shows a broken file as every role on the GPU."""
    return read()


@contextmanager
def editing(lenient: bool = False):
    """A locked read-modify-write of routes.json (store.edit_config: the config files' lock, a
    link kept, nothing written when the body raises). Yields [doc, why]: the body changes doc in
    place; ``lenient``: a file that can't be read starts from the defaults, its why given."""
    held = ["", ""]
    was: list = [None]

    def reader():
        try:
            held[0] = read()
        except RoutesError as e:
            if not lenient:
                raise
            held[0], held[1] = normalize({}), str(e)
        was[0] = copy.deepcopy(held[0])  # as it was read, for the log's line of what changed
        return held[0]
    with store.edit_config(path(), reader):
        yield held
    _written(was[0], held[0], bool(held[1]))  # written, and the config's lock let go


def write(doc: dict) -> None:
    """``doc`` (normalized first) as routes.json, under the lock."""
    new = normalize(doc)
    with editing(lenient=True) as held:
        held[0].clear()
        held[0].update(new)


def money(v) -> str:
    return f"${int(v)}" if float(v).is_integer() else f"${v:.2f}"


def cap_said(cap) -> str:
    """A change line's cap clause: `cap $5/day`, or NO_CAP_SAID while the user has it off."""
    return NO_CAP_SAID if cap == NO_LIMIT else f"cap {money(cap)}/day"


def _cap_was(doc: dict):
    """The cap a change starts from: NO_LIMIT while it is off (`no_cap`), else day_usd."""
    return NO_LIMIT if doc.get("no_cap") and doc.get("day_usd") is None else doc.get("day_usd")


def _cap_name(cap) -> str:
    return "none" if cap is None else "off" if cap == NO_LIMIT else money(cap)


def _side(row: dict) -> str:
    if row["via"] == "api":
        return f"API {row['api']}"
    return "GPU" if row["gpu"] == AUTO else f"GPU {row['gpu']}"


def _gpu_name(gpu: str) -> str:
    return "the router's pick" if gpu == AUTO else gpu


@dataclass
class Change:
    doc: dict            # the new document; nothing is written
    line: str            # the change, as the dialog shows it; "" for none
    gated: bool          # it touches the API side or raises the cap: asked when `topics` say (#1720)
    roles: list = field(default_factory=list)  # the roles it changes
    # Asking first's topics it is one of (#1720): `roles` for a change to the API side, `spend` for
    # one that starts paid API use or raises the cap (or takes it off). asked() reads them: at the
    # default level neither asks, and the change is made on the driver's call and said in one line
    topics: list = field(default_factory=list)
    # a learned change that newly spends (#1733): a task's dollars on its model (roster.median_cost),
    # which the paid limit asks over; `usd_unknown` when none is known (asked while a limit is set)
    usd: float | None = None
    usd_unknown: bool = False

    def __post_init__(self):
        if self.gated and not self.topics:  # a driver pin, a workflow role following again: a role's
            self.topics = ["roles"]


def asked(topics, usd: float | None = None, unknown: bool = False) -> tuple[bool, str]:
    """Whether a change of these Asking first ``topics`` waits for the user's yes in the host's
    dialog (#1720, the nagcheck, 2026-12-03: every API-side change Claude ran popped a dialog
    after the user had asked for it in words), and why in a few words. An agent's call (WB_TASK)
    always waits: it never answers for the user; so does a turn nobody at the computer answers for
    (store.unattended: a headless conversation, a scheduled fire, #1762), which the caller then
    refuses. Otherwise the first topic studio.asks says to ask about: at the default level none
    does, so the change is made and said."""
    if not topics:
        return False, ""
    if store.caller_kind() == "agent":
        return True, "an agent's call: the user's yes, at any level"
    if who := store.unattended():
        return True, f"{who}: the user's yes, at any level"
    from . import studio  # it imports more than routes needs at its import
    whys = []
    for t in topics:
        # a learned change's cost a task (#1733): the user's paid limit asks over it at every level,
        # and a cost not known asks while a limit is set
        cost = (float("inf") if unknown and usd is None else usd) if t == "spend" else None
        ask, why = studio.asks(t, cost)
        if ask:
            if cost == float("inf") and why.startswith("over your paid limit"):
                why = f"its cost a task unknown, with your paid limit {studio.money(studio.limit())} a request"
            return True, f"{t}: {why}"
        whys.append(f"{t}: {why}")
    return False, "; ".join(whys)


def _role_part(r: str, old: dict, row: dict, cap, who: Callable[[str], str],
               new: dict, free: Callable[[str], bool] = lambda mid: False,
               thinks: Callable[[str, str], str] = plain_thinks) -> tuple[list, bool]:
    """``r``'s clauses of the change line and whether they take the user's yes. ``new``: the
    document after the change (its `use` and `busy`), so what the role's code does is judged by
    where it actually goes: with Agents on API, or the busy opt-in on, a role whose own `via` is
    gpu still runs on its API model, and thinking turned on there billed reasoning tokens with no
    dialog (#1149, 2026-11-24)."""
    if new.get("use") == "api" and old["via"] != row["via"]:
        # Agents on API holds over only the role's own side (#1016): its API model, thinking and
        # backends are what its next start runs on, so they are said as if the role kept its side,
        # and the side as held (_held's `the move of ...`). Said as one held move, a new model
        # read as waiting for Both while the next start spent on it (#1236, 2026-11-24)
        clauses, _ = _role_part(r, old, {**row, "via": old["via"]}, cap, who, new, free, thinks)
        return [*clauses, f"{_side(old)} → {_side(row)}"], True
    clauses, gated = [], False
    on_api = row["via"] == "api"
    after = {**new, "roles": {**new["roles"], r: row}}
    sends = bool(row.get("api")) and (effective_via(after, r) == "api" or bool(busy_api(after, r)))
    moved = old["via"] != row["via"] or (on_api and old.get("api") != row.get("api"))
    if moved:
        gated = True
        clauses.append(f"{_side(old)} → {_side(row)}")
        if on_api:
            clauses += [f"your code goes to {who(row['api'])}",
                        *([FREE_LINE] if free(row["api"]) else []),  # what the yes is to (#1193)
                        role_thinks(row, thinks)]
            if row.get("order"):  # an OpenRouter role's backends (#1021): part of what is agreed to
                clauses.append(f"backends {', '.join(row['order'])}")
            elif str(row["api"]).split("/", 1)[0] == OPENROUTER:  # none named: OpenRouter's pick (#1322)
                clauses.append(OPENROUTER_ANY)
            if (fb := row.get("fallback")) and fb == old.get("fallback"):  # a kept one (#1196)
                clauses.append(f"fallback {fallback_name(fb, row['gpu'])}"
                               + (f" ({who(fb)})" if fb != FALLBACK_GPU else ""))
            if cap is not None:
                clauses.append(cap_said(cap))
        elif row.get("api"):
            clauses.append(f"API kept: {row['api']}")
        if not on_api and new.get("use", "both") == "both":
            # the role's own move keeps its started tasks where they are, as a thinking change
            # does; only Agents on GPU stops them (#1213): said, so the move isn't read as a stop
            clauses.append("its tasks already started keep their model")
    elif old.get("api") != row.get("api"):  # set while on the GPU: used by wb route <role> api
        gated = True
        # under Agents on API the role already runs there: the new model is the next start's
        now = effective_via(after, r) == "api"
        clauses.append(f"API model {old.get('api') or 'none'} → {row['api']} ({who(row['api'])}), "
                       + ("used from the next start" if now else "used once it goes to API"))
        # else the thinking clause says it: turned on with no dialog before it had a model
        # (#1177), or a model that thinks with the role's off (#1237)
        said = role_thinks(row, thinks)
        if now and old["thinking"] == row["thinking"] and not said.startswith("thinking off"):
            clauses.append(said)
        if now and free(row["api"]):  # once it goes to API, that change's line says it (#1193)
            clauses.append(FREE_LINE)
    if old["gpu"] != row["gpu"] and not (moved and not on_api):
        clauses.append(f"GPU model {_gpu_name(old['gpu'])} → {_gpu_name(row['gpu'])}")
    if old["thinking"] != row["thinking"] and not (moved and on_api):
        # what the model does with it (#1237): `thinking off → on (effort high)`, or `thinking on
        # → off: thinking as the model's default (…)` for one that can't turn it off
        new_said = plain_thinks("", row["thinking"])
        text = thinks(row["api"], row["thinking"]) if row.get("api") else new_said
        clauses.append(f"thinking {old['thinking']} → " + (text.removeprefix("thinking ") if text.startswith(new_said)
                                                          else f"{row['thinking']}: {text}"))
        gated |= on_api or sends
    was, now_review = old.get("thinking_review", "off"), row.get("thinking_review", "off")
    if was != now_review and not (moved and on_api):
        # #1059: on, the self-review is one more paid round on API, which the yes is to
        said = role_thinks(row, thinks)
        clauses.append(f"self-review thinking {was} → {now_review}" + (
            f" ({said}: the agent reviews its own change in one more round before review)"
            if said.startswith(REVIEW_ONLY) else ""))
        gated |= on_api or sends
    if row.get("order") and old.get("order") != row["order"] and not (moved and on_api):
        clauses.append(f"backends {', '.join(old.get('order') or ['none'])} → {', '.join(row['order'])}")
        gated = True  # where the code goes, within OpenRouter (#1021)
    was_b, now_b = busy_of(doc_of(new, r, old), r), busy_of(after, r)
    if old.get("busy") != row.get("busy") and was_b != now_b:
        # its own busy-GPU rule (2026-12-04): said here so the role's row is written; the start it
        # newly sends to API is _busy_newly's clause, with the yes and the cap. Only when what it
        # does changes: --busy wait on a role already waiting by the default wrote the row and said
        # "wait → wait" (the correctness review, 2026-12-04)
        clauses.append(f"when the GPU is busy: {'its API model' if was_b == 'api' else 'wait'} → "
                       f"{'its API model' if now_b == 'api' else 'wait'}")
    more, g = _fallback_part(old, row, cap, who, thinks, free)
    return clauses + more, gated or g


def doc_of(new: dict, role: str, row: dict) -> dict:
    """``new`` with ``role``'s row as ``row``: the document as it was for that role."""
    return {**new, "roles": {**new["roles"], role: row}}


def _goes_to(roles: list, doc: dict, who: Callable[[str], str]) -> str:
    """`your code goes to DeepSeek (trivial), Anthropic (significant, writing)`: by provider."""
    by: dict[str, list] = {}
    for r in roles:
        by.setdefault(who(doc["roles"][r]["api"]), []).append(r)
    return "your code goes to " + ", ".join(f"{p} ({', '.join(rs)})" for p, rs in by.items())


def _agents_part(doc: dict, new: dict, cap, who: Callable[[str], str],
                 free: Callable[[str], bool] = lambda mid: False,
                 thinks: Callable[[str, str], str] = plain_thinks) -> tuple[str, bool, list]:
    """The Agents switch's part of the change line (#1016): ('', False, []) when `use` is as it
    was; else the clause, whether it takes the user's yes (to API, or to Both when that puts a
    role back on its API model; never to GPU) and the roles whose side it moves."""
    was, use = doc.get("use", "both"), new["use"]
    if was == use:
        return "", False, []
    moved = [r for r in roles_of(new) if r in doc["roles"] and effective_via(doc, r) != effective_via(new, r)]
    to_api = [r for r in moved if effective_via(new, r) == "api" and new["roles"][r].get("api")]
    if use == "gpu":
        what = [f"every role on the GPU; {AGENTS_STOPS}; each role's own choice is kept for Both"]
    elif use == "api":
        what = ["every role on its API model"]
        if none := [r for r in roles_of(new) if not new["roles"][r].get("api")]:
            what.append(f"{', '.join(none)} {'has' if len(none) == 1 else 'have'} no API model and "
                        "can't start")
    else:
        what = ["each role as set: " + ", ".join(f"{r} {_side(new['roles'][r])}" for r in roles_of(new))]
    if to_api:
        what += [_goes_to(to_api, new, who), *_free_part(to_api, new, free), *_thinking_on(to_api, new, thinks)]
        if cap is not None:
            what.append(cap_said(cap))
    # to Both only when it newly puts a role on API (from GPU): from API it sends nothing new
    gated = use == "api" or bool(to_api)
    return f"Agents: {USE_NAMES[was]} → {USE_NAMES[use]} ({'; '.join(what)})", gated, moved


def _held(doc: dict, new: dict, roles: list, chose: bool) -> str:
    """What the Agents switch holds over of ``roles``' own change, '' for none; ``chose``: the
    change set a side or an API model. Agents on GPU holds all of it (a role's API side is
    dormant there); Agents on API only the roles' moves between GPU and API, as their next start
    runs on their API model already (#1236, 2026-11-24)."""
    use = new.get("use", "both")
    if use == "gpu" and roles and chose:
        return "Agents is GPU, so this applies once Agents is Both (wb route all both)"
    moved = [r for r in roles if doc["roles"][r]["via"] != new["roles"][r]["via"]] if use == "api" else []
    if not moved:
        return ""
    to = ", ".join(f"{r} to {'API' if new['roles'][r]['via'] == 'api' else 'the GPU'}" for r in moved)
    return (f"Agents is API, so the move{'s' if len(moved) > 1 else ''} of {to} "
            f"appl{'y' if len(moved) > 1 else 'ies'} once Agents is Both (wb route all both)")


def change(doc: dict, role: str | None, via: str | None = None, gpu: str | None = None,
           api: str | None = None, thinking: str | None = None, day_usd=None,
           who: Callable[[str], str] = lambda mid: mid.split("/", 1)[0], use: str | None = None,
           order: list[str] | None = None, busy: str | None = None, fallback: str | None = None,
           free: Callable[[str], bool] = lambda mid: False,
           thinks: Callable[[str, str], str] = plain_thinks, thinking_review: str | None = None,
           role_busy: str | None = None) -> Change:
    """What a `wb route` does to ``doc``: ``role`` one of ROLES, "all" (``use``, the Agents
    switch, ``thinking`` and ``thinking_review`` only) or None (the cap alone). ``who``: an API
    id's provider, as the user knows it (the catalog's name); ``thinks``: what an API id does with a thinking setting,
    as its task would run it (thinking_of, #1237). Never writes. RoutesError for a change that can't be
    made: `api` with no API model kept. The first API role with no cap takes DAY_USD_SUGGEST as
    the change's cap, in its line (`cap $5/day`), so the dialog's one yes sets both: it was a
    refusal (NO_CAP) whose answer was always --day-usd 5 (#1322); with the cap taken off in
    this change it is still refused. ``order``: an OpenRouter role's backends (#1021), dropped
    when the role's API model is another provider's. ``free``: whether an API id is a free model
    (meter.is_free): its role's line says FREE_LINE, and no cap is taken while every model newly
    on API is free (#1193). ``fallback`` (#1196): an API id, FALLBACK_GPU, or FALLBACK_OFF to
    clear it; an API one that is the role's own API model, on the same provider, or OpenRouter's
    is refused. ``thinking_review`` (#1059): off or on, the role's self-review thinking.
    ``role_busy`` (2026-12-04): the role's own busy-GPU rule, wait or api (Settings' Runs on: Both),
    which needs an API model as the API side does."""
    args = dict(role=role, via=via, gpu=gpu, api=api, thinking=thinking, who=who, use=use,
                order=order, busy=busy, fallback=fallback, free=free, thinks=thinks,
                thinking_review=thinking_review, role_busy=role_busy)
    try:
        return _change(doc, day_usd=day_usd, **args)
    except _NoCap:
        if day_usd is not None:
            raise
    return _change(doc, day_usd=DAY_USD_SUGGEST, **args)


def add_change(doc: dict, name: str, label: str, about: str | None, like: str | None = None,
               generator: str | None = None) -> Change:
    """`wb route add <name> --label … --used-for …` (#1625, #1652): a role of the user's own, on the
    GPU with the router picking, thinking off and Skills auto, so nothing spends and no yes is
    taken; its side, models and skills are then set as a built-in's. RoutesError for a name taken,
    one past CUSTOM_MAX, a bad label or like, or a Used for missing or too long."""
    if name in doc["roles"]:
        raise RoutesError(f"{name} is a role already (wb route shows them)")
    if why := custom_why(name, label, like, about, new=True) or used_for_why(name, about):
        raise RoutesError(why)
    if sum(1 for row in doc["roles"].values() if row.get("custom")) >= CUSTOM_MAX:  # a deep workflow's isn't one (#1652)
        raise RoutesError(f"{CUSTOM_MAX} roles of your own at most: wb route remove <name> one first")
    new = copy.deepcopy(doc)
    # --like (#1625), taken this release as #1652's mapping: writing pins writing's handbook, the
    # others nothing; no like is written
    if generator is not None and not GENERATOR_RE.match(generator):
        raise RoutesError(f"a generator is image:<engine>, audio:<engine>, video:<engine> or none, not {generator!r}")
    new["roles"][name] = {**default_role(), "custom": True, "label": label.strip(), "about": about.strip(),
                          **({"handbook": "writing"} if like == "writing" else {}),
                          **({"generator": generator} if generator else {})}
    kind, _, engine = (generator or "").partition(":")
    where = f"makes {MAKES[kind]} with {engine} (a generator, no agent)" if generator else "on the GPU (the router picks)"
    return Change(new, f"{name}: added, {label.strip()}, used for {about.strip()}, {where}", False, [name])


def describe_change(doc: dict, role: str, about: str | None = None, mode: str | None = None,
                    names: list[str] | None = None, generator: str | None = None) -> Change:
    """A role's Used for, Skills mode or skill list, or its generator (#1652): `wb route <role>
    --used-for TEXT`, `--skills auto|mine|NAME[,NAME]`, `--skill-from PATH` (names given: the list,
    Mine), `--generator image:<engine>|audio:<engine>|video:<engine>|none` (the engine checked by the caller,
    cli._route_describe). Nothing spends here, so no yes is taken: a generator is the user's own
    engine, which wb image, wb audio and wb video run without one."""
    if is_workflow(role, doc):  # #1652: its card holds what it's for and its skills
        raise RoutesError(f"{role} is a deep workflow's role: its instructions, Used for and skills are its card's "
                          f"(wb card copy {role} makes it yours to edit); wb route {role} sets its model")
    if role not in doc["roles"]:
        raise RoutesError(f"no role {role!r}: the roles are {', '.join(roles_of(doc))}")
    new = copy.deepcopy(doc)
    row, said = new["roles"][role], []
    if about is not None:
        if why := used_for_why(role, about):
            raise RoutesError(why)
        if role in ROLES and about.strip() == USED_FOR[role]:
            row.pop("about", None)
        else:
            row["about"] = about.strip()
        said.append(f"used for {about.strip()}")
    if names is not None:
        if why := skills_why(role, names):
            raise RoutesError(why)
        row["skills"], mode = list(dict.fromkeys(names)), mode or "mine"
    if mode is not None:
        if mode not in SKILLS_MODES:
            raise RoutesError(f"skills are auto or mine, not {mode!r}")
        if mode == "mine":
            row["skills_mode"] = "mine"
        else:
            row.pop("skills_mode", None)
        have = row.get("skills") or []
        said.append("skills: the orchestrator's (auto)" if mode == "auto" else
                    f"skills: only {', '.join(have)}" if have else "skills: none (mine, the list empty)")
    if generator is not None:
        if generator == GENERATOR_NONE:
            row.pop("generator", None)
            said.append("its chat model again (no generator)")
        elif GENERATOR_RE.match(generator):
            row["generator"] = generator
            kind, _, engine = generator.partition(":")
            said.append(f"makes {MAKES[kind]} with {engine} (a generator, no agent)")
        else:
            raise RoutesError(f"a generator is image:<engine>, audio:<engine>, video:<engine> or none, "
                              f"not {generator!r}")
    if not said:
        raise RoutesError("nothing to change: --used-for TEXT, --skills auto|mine|NAME[,NAME] or "
                          "--generator image:<engine>|audio:<engine>|video:<engine>|none")
    return Change(new, f"{role}: " + "; ".join(said), False, [role])


def remove_change(doc: dict, name: str) -> Change:
    """`wb route remove <name>` (#1625): a role of the user's own, gone whole; its tasks keep what
    they started on. Removing sends nothing anywhere, so it takes no yes. The built-ins stay."""
    if name in ROLES:
        raise RoutesError(f"{name} is a built-in role: it can't be removed (wb route {name} gpu keeps it off API)")
    if is_workflow(name, doc):
        raise RoutesError(f"{name} is a deep workflow's role: it can't be removed (wb route {name} follow puts "
                          f"it back on {follow_of(name, doc=doc)}'s model)")
    if name not in doc["roles"]:
        raise RoutesError(f"no role {name!r}: the roles are {', '.join(roles_of(doc))}")
    new = copy.deepcopy(doc)
    del new["roles"][name]
    return Change(new, f"{name}: removed", False, [name])


def follow_change(doc: dict, role: str, to: str, legacy: str | None = None,
                  who: Callable[[str], str] = lambda mid: mid.split("/", 1)[0],
                  free: Callable[[str], bool] = lambda mid: False,
                  thinks: Callable[[str, str], str] = plain_thinks) -> Change:
    """`wb route <workflow role> own|follow` (#1652). ``own``: a row of its own, the model it
    follows now copied (own_row), so nothing moves and no yes is taken; its side and models are
    then set as any role's. ``follow``: the row dropped, back on the role it follows, which takes
    the user's yes when that sends its code somewhere new (_role_part's, as any move). ``legacy``:
    the user's card's `role` key from before (follow_of)."""
    if not is_workflow(role, doc):
        raise RoutesError(f"{role} isn't a deep workflow's role ({', '.join(WORKFLOW)}): own and follow are theirs")
    target = follow_of(role, legacy, doc)
    if to == OWN:
        if role in doc["roles"]:
            raise RoutesError(f"{role} has a model of its own already: wb route {role} gpu|api|<provider/model> sets it")
        new = seeded(doc, role, legacy)
        return Change(new, f"{role}: a model of its own, {target}'s for now ({_side(new['roles'][role])}); "
                           f"wb route {role} … sets it", False, [role])
    if to != FOLLOW:
        raise RoutesError(f"wb route {role} own|follow, not {to!r}")
    if role not in doc["roles"]:
        raise RoutesError(f"{role} follows {target} already")
    new = copy.deepcopy(doc)
    old = new["roles"].pop(role)
    clauses, gated = _role_part(role, old, own_row(new, role, legacy), _cap_was(new), who, new, free, thinks)
    return Change(new, f"{role}: follows {target} again" + (f" ({' · '.join(clauses)})" if clauses else ""),
                  gated, [role])


def _change(doc: dict, role: str | None, via: str | None, gpu: str | None, api: str | None,
            thinking: str | None, day_usd, who: Callable[[str], str], use: str | None,
            order: list[str] | None, busy: str | None, fallback: str | None,
            free: Callable[[str], bool], thinks: Callable[[str, str], str],
            thinking_review: str | None = None, role_busy: str | None = None) -> Change:
    # a deep workflow's role still following (#1652): changed from the model it follows, its row
    # of its own made by the change
    doc = seeded(doc, role) if role not in (None, "all") and is_workflow(role, doc) else doc
    new = copy.deepcopy(doc)
    new.setdefault("use", "both")
    if day_usd == CAP_OFF:  # the user's, whatever spends (#1624): kept as no_cap, never a missing cap
        new["day_usd"], new["no_cap"] = None, True
    elif day_usd is not None:
        new["day_usd"] = _cap(day_usd)
        new.pop("no_cap", None)
    if use is not None:
        if use not in USES:
            raise RoutesError(f"Agents is gpu, api or both, not {use!r}")
        new["use"] = use
    if busy is not None:
        if busy not in BUSY:
            raise RoutesError(f"busy is wait or api, not {busy!r}")
        new["busy"] = busy
    cap, was = _cap_was(new), _cap_was(doc)
    parts, gated, changed, spend = [], False, [], False
    if role not in (None, "all") and role not in doc["roles"]:
        raise RoutesError(f"no role {role!r}: the roles are {', '.join(roles_of(doc))}")
    for r in (roles_of(doc) if role == "all" else (role,) if role else ()):
        old = doc["roles"][r]
        row = dict(old)
        if api is not None:
            row["api"] = api
        if gpu is not None:
            row["gpu"] = gpu
        if thinking is not None:
            row["thinking"] = thinking
        if thinking_review == "on":
            row["thinking_review"] = "on"
        elif thinking_review is not None:
            row.pop("thinking_review", None)
        if order is not None:
            row["order"] = list(order)
        if fallback == FALLBACK_OFF:
            row.pop("fallback", None)
        elif fallback is not None:
            row["fallback"] = fallback
        if (fb := row.get("fallback")) and fb != FALLBACK_GPU and (fallback is not None or api is not None):
            _fallback_check(r, fb, row.get("api"))
        if row.get("order") and str(row.get("api") or "").split("/", 1)[0] != OPENROUTER:
            row.pop("order")
        if via == "api" and not row.get("api"):
            raise RoutesError(f"{r} has no API model yet: wb route {r} <provider/model>")
        if via is not None:
            row["via"] = via
        if role_busy is not None:
            if role_busy not in BUSY:
                raise RoutesError(f"busy is wait or api, not {role_busy!r}")
            if role_busy == "api" and not row.get("api"):
                raise RoutesError(f"{r} has no API model yet: wb route {r} --api <provider/model>")
            row["busy"] = role_busy
        clauses, g = _role_part(r, old, row, cap, who, new, free, thinks)
        if not clauses:
            continue
        parts.append(f"{r}: " + " · ".join(clauses))
        gated |= g
        changed.append(r)
        new["roles"][r] = row  # its stamps kept: stamp() renews the side this change touched
    if changed and role != "all" and (held := _held(doc, new, changed, via is not None or api is not None)):
        parts.append(held)  # the role's own choice, which the Agents switch holds over for now
    agents, g, moved = _agents_part(doc, new, cap, who, free, thinks)
    if agents:
        parts.insert(0, agents)
        gated |= g
        changed += [r for r in moved if r not in changed]
    # a role newly sent to an API model, by its own change or the switch
    newly = [r for r in roles_of(new) if effective_via(new, r) == "api" and new["roles"][r].get("api")
             and (effective_via(doc, r) != "api" or doc["roles"][r].get("api") != new["roles"][r].get("api"))]
    to_api = bool(newly)
    # every one on a free model: no cap to take, as the guard keeps none for it (#1193); a
    # priced model set later takes one then
    if to_api and cap is None and _priced(newly, new, free):
        raise _NoCap()
    spend = to_api and _priced(newly, new, free)  # paid API use it starts: Asking first's `spend` (#1720)
    busy_line, g = _busy_part(doc, new, cap, free, thinks)
    capped = to_api or g  # a line that says "cap $N/day" already
    if busy_line:
        parts.append(busy_line)
        gated |= g
        spend |= g
    elif busy_now := _busy_newly(doc, new):
        # with the opt-in on, a GPU role given an API model, or Agents back from GPU, can now send
        # code to API while the GPU is busy: the user's yes and a cap, as any role newly on API
        # (2026-11-23 review: `wb route all both` re-enabled it with no dialog, and a role's API
        # model set after `cap off` spent with no cap)
        if cap is None and _priced(busy_now, new, free):
            raise _NoCap()
        said = [_goes_to(busy_now, new, who), *_free_part(busy_now, new, free),
                *_thinking_on(busy_now, new, thinks), *([cap_said(cap)] if cap is not None else [])]
        parts.append(f"when the GPU is busy, {', '.join(busy_now)} {'starts' if len(busy_now) == 1 else 'start'} "
                     f"on {'its' if len(busy_now) == 1 else 'their'} API model ({'; '.join(said)})")
        gated = capped = spend = True
    # `wb route cap off` (#1023) at any time: it was refused while a role could spend on API,
    # which assumed a budget the user may not keep (#1624, the owner, 2026-11-27: "what if i was
    # rich and didnt care?"); API spend stays metered and shown, only the daily limit goes
    if cap == NO_LIMIT and was != NO_LIMIT:
        parts.append(f"day cap {_cap_name(was)} → off: API tasks spend with no daily limit")
        spend = True
    elif cap != was:
        # raising it lets more be spent: `spend`; lowering it, or a first one, spends less and is
        # never asked at any level (#1720, the nagcheck: every cap change took the dialog)
        spend |= was is not None and cap is not None and cap > was
        # else the role's, its fallback's or busy's "cap $N/day" said it
        if was is not None or not (capped or cap_said(cap) in "; ".join(parts)):
            parts.append(f"day cap {_cap_name(was)} → {money(cap)}/day")
    if not changed and not agents and not busy_line and cap == was:
        return Change(new, "", False, [])
    topics = [*(["roles"] if gated else []), *(["spend"] if spend else [])]
    return Change(new, "; ".join(parts), bool(topics), changed, topics)


def _fallback_check(r: str, fb: str, api: str | None) -> None:
    """An API fallback wb route refuses (#1196): the role's own API model, one on its provider (a
    provider down or out of credit stops both), OpenRouter's (its backends are the role's own
    model's, chosen with --order, which already fail over among themselves), or claude-code/*
    (which runs only sandboxed profile turns, never coding tasks, #1916)."""
    from . import claude_code
    p = fb.split("/", 1)[0]
    if p == claude_code.PROVIDER:
        # #1916 (2026-12-08): claude-code/* runs only sandboxed profile turns (#1895), never coding
        # tasks, so it cannot be set as a role fallback
        raise RoutesError(f"{fb}: a {claude_code.PROVIDER} model can't be a fallback; it runs only a sandbox "
                          "profile's turns (conversations and doors), never a coding task")
    if p == OPENROUTER:
        raise RoutesError(f"{fb}: an OpenRouter model can't be a fallback; an OpenRouter role's own backends "
                          "(--order) already fail over among themselves")
    if fb == api:
        raise RoutesError(f"{fb} is the {r} role's own API model: a fallback is another provider's model, or gpu")
    if api and p == api.split("/", 1)[0]:
        raise RoutesError(f"the {r} role's fallback {fb} is on {p}, as its API model {api} is: a provider down "
                          "or out of credit stops both, so the fallback is another provider's model, or gpu")


def change_pairs(doc: dict, pairs: list, day_usd=None,
                 who: Callable[[str], str] = lambda mid: mid.split("/", 1)[0],
                 free: Callable[[str], bool] = lambda mid: False,
                 thinks: Callable[[str, str], str] = plain_thinks) -> Change:
    """Several roles in one change, one line and one yes (#1024: the first run's question):
    ``pairs`` [(role, via, api)] each as change() takes them, ``day_usd`` the cap for all. All or
    nothing: RoutesError for any pair change() refuses. The line: each role's move, then where
    the code goes once per provider, thinking and the cap once: `trivial: GPU → API a ·
    significant: GPU → API b · your code goes to DeepSeek · thinking off · cap $5/day`."""
    for r, _, _ in pairs:  # a deep workflow's role still following: from the model it follows (#1652)
        doc = seeded(doc, r) if is_workflow(r, doc) else doc
    new, roles, gated, topics = doc, [], False, []
    for i, (r, via, api) in enumerate(pairs):
        ch = change(new, r, via=via, api=api, day_usd=day_usd if i == 0 else None, who=who, free=free, thinks=thinks)
        new, gated = ch.doc, gated or ch.gated
        roles += [x for x in ch.roles if x not in roles]
        topics += [t for t in ch.topics if t not in topics]
    cap, was = _cap_was(new), _cap_was(doc)
    if not roles and cap == was:
        return Change(new, "", False, [])
    parts, sent = [], []
    for r in roles:
        old, row = doc["roles"][r], new["roles"][r]
        clauses, _ = _role_part(r, old, row, cap, who, new, free, thinks)
        if row["via"] == "api" and (old["via"] != "api" or old.get("api") != row.get("api")):
            sent.append(r)  # said once for all below, not per role
            once = {f"your code goes to {who(row['api'])}", role_thinks(row, thinks), FREE_LINE}
            # no cap with only free models (#1193): nothing to leave out, and money(None) raised
            clauses = [c for c in clauses if c not in once and (cap is None or c != cap_said(cap))]
        parts.append(f"{r}: " + " · ".join(clauses))
    if sent:
        by: dict[str, list] = {}
        for r in sent:
            by.setdefault(who(new["roles"][r]["api"]), []).append(r)
        parts.append(f"your code goes to {next(iter(by))}" if len(by) == 1 else _goes_to(sent, new, who))
        parts += _free_part(sent, new, free)
        said = {r: role_thinks(new["roles"][r], thinks) for r in sent}
        parts.append(next(iter(said.values())) if len(set(said.values())) == 1 else
                     "thinking " + ", ".join(f"{t.removeprefix('thinking ')} ({r})" for r, t in said.items()))
        if cap is not None:
            parts.append(cap_said(cap))
    if cap != was and (was is not None or not sent):
        parts.append(f"day cap {_cap_name(was)} → " + ("off" if cap == NO_LIMIT else f"{money(cap)}/day"))
    if held := _held(doc, new, roles, True):
        parts.append(held)
    return Change(new, " · ".join(parts), gated, roles, topics)


def stamp(ch: Change, by: str, now: float | None = None) -> dict:
    """ch.doc with each changed role's record: a gated change's `said` (the line), `by` and `ts`;
    one that needed no yes (a GPU pin, thinking on the GPU) only `gpu_by` and `gpu_ts`. Claude's
    pin on a role on API rewrote `by` to claude and `said` to the pin's line, so the user's own
    yes to send that role's code read as Claude's (2026-11-23 review)."""
    ts = store.now() if now is None else now
    for r in (r for r in ch.roles if r in ch.doc["roles"]):  # a removed role has none (#1625)
        ch.doc["roles"][r].update(dict(said=ch.line, by=by, ts=ts) if ch.gated else dict(gpu_by=by, gpu_ts=ts))
        # a learned record (#1733) is the last change's only: any other makes the role the user's
        # again (cli._route_apply writes a --learned change's own after this)
        ch.doc["roles"][r].pop("learned", None)
    return ch.doc


DRIVER_APPLIED = "the plugin's /workbench switches its OpenCode session to it"  # #1316


def driver_change(doc: dict, pin: str, gpu: Callable[[str], bool], who: Callable[[str], str]) -> Change:
    """`wb route driver <id>|session` (#1316): routes.json's top-level `driver`, the standing
    default the OpenCode plugin's /workbench applies to its session. A GPU model's pin (``gpu``:
    one discover() finds) sends nothing off the machine and needs no yes; any other id is taken
    for an API model, failing closed: the driver's whole conversation, the code in it, would go
    to its provider, so a model's call needs the host's dialog, as a role's API change does.
    `session` takes the pin off (no yes either). Nothing is stamped: no task goes by it."""
    new = copy.deepcopy(doc)
    old = doc.get("driver") or DRIVER_SESSION
    if pin == DRIVER_SESSION:
        new.pop("driver", None)
    elif driver_ref(pin) is None:
        raise RoutesError(f"{pin!r} isn't an OpenCode model id (provider/model, #variant allowed) "
                          f"or {DRIVER_SESSION}")
    else:
        new["driver"] = pin
    if pin == old:
        return Change(new, "", False)
    if pin == DRIVER_SESSION:
        return Change(new, "driver: each OpenCode session's own (/models), no pin", False)
    bare = pin.split("#", 1)[0]
    if gpu(bare):
        return Change(new, f"driver: {pin} (GPU): {DRIVER_APPLIED}", False)
    return Change(new, f"driver: {pin} (API, {who(bare)}): {DRIVER_APPLIED}, and that session's "
                       "conversation, the code in it, goes to its provider", True)


def summary(doc: dict) -> str:
    """The roles in one line, from the document alone (the mod's routesSummary says the same:
    Couplings): what the context block and the [workbench] echo tell Claude."""
    out = []
    for r in roles_of(doc):
        row = doc["roles"][r]
        # a role of the user's own (#1625): its label and its Used for, which the orchestrator agent
        # picks it by (`wb start --role <name>`); none (a role from before #1652): not to be picked.
        # A built-in's Used for only when the user rewrote it, and either's Skills when Mine (#1652).
        # A deep workflow's role is listed once it has a model of its own (a following one has no
        # row): a flow's stages run on it, so the orchestrator doesn't pick it for its own tasks
        own = (f" (the user's own, \"{row['label']}\", " + (f"used for: {row['about']}" if row.get("about")
               else "no Used for yet: don't pick it until the user gives one") + ")") if row.get("custom") \
            else f" (deep workflows' {WORKFLOW_LABELS[r]})" if r in WORKFLOW \
            else f" (used for: {row['about']})" if row.get("about") else ""
        if row.get("skills_mode") == "mine":
            own += f" [skills: only {', '.join(row['skills'])}]" if row.get("skills") else " [skills: none]"
        if gen := row.get("generator"):  # #1652: an engine in place of a chat model, called by wb image|audio|video --role
            kind, _, engine = gen.partition(":")
            out.append(f"{r}{own} generator {kind} {engine} (wb {kind} --role {r})")
            continue
        # an OpenRouter role's backends (`order`, #1021) are where its code goes: left out, a
        # change of them alone reached the conversation as nothing (#1126, 2026-11-23)
        backends = f", backends {', '.join(row['order'])}" if row.get("api") and row.get("order") else ""
        # the role's fallback (#1196): where its code may go too, so a change of it alone is a row
        fb = f", fallback {'GPU' if row['fallback'] == FALLBACK_GPU else row['fallback']}" if row.get("fallback") else ""
        if row["via"] == "api":
            out.append(f"{r}{own} API {row['api']}{backends}, {thinking_said(row)}{fb}")
            continue
        text = f"{r}{own} GPU " + ("(the router picks)" if row["gpu"] == AUTO else row["gpu"])
        if row.get("api"):
            text += f", API kept: {row['api']}{backends}"
            # its own busy-GPU rule (2026-12-04), where it differs from the document's tail
            if row.get("busy") == "api" and doc.get("busy") != "api":
                text += ", on it when the GPU is busy"
            elif row.get("busy") == "wait" and doc.get("busy") == "api":
                text += ", waits when the GPU is busy"
        if row["thinking"] == "on":
            text += ", thinking on"
        elif row.get("thinking_review") == "on":  # #1059: either side's, as thinking is
            text += f", {REVIEW_ONLY}"
        out.append(text + fb)
    use = doc.get("use", "both")
    head = f"Agents {USE_NAMES[use]}, over each role's own: " if use != "both" else ""
    tail = "; when the GPU is busy, a role with an API model runs on it" if doc.get("busy") == "api" else ""
    return head + "; ".join(out) + tail


def any_api(doc: dict) -> bool:
    return any(doc["roles"][r].get("api") for r in roles_of(doc))


def approved(expect: dict) -> dict | None:
    """The mod's approval of exactly this change, consumed (store.take_approval: one call takes
    it, matching or not), or None. ``expect``'s keys must all match: `argv` (the canonical
    command) or `start` ({task, model}), and `change`, the line computed now, so a file that
    moved between the dialog and the call is caught."""
    ok = store.take_approval(ROUTE_OK, ROUTE_OK_SECS)
    if ok is None or any(ok.get(k) != v for k, v in expect.items()):
        if ok is not None:  # a yes, spent, and to another change: which of its parts differ, never the parts
            from . import console
            console.say("routes", "approval taken, and not for this change",
                        differs=",".join(sorted(str(k) for k, v in expect.items() if ok.get(k) != v)))
        return None
    return ok


# wb start --role (#1016): a task's role resolved to its model, GPU or API, never the other side
class Refused(RoutesError):
    """wb start can't run the task as asked: the one line, and its exit code (3; 1 for a
    `--model` that names no model, as before roles)."""

    def __init__(self, msg: str, code: int = 3, gpu_ok: bool = False):
        super().__init__(msg)
        self.code = code
        # the role's API model can't run here (no key, not in the catalog): wb start runs this one
        # task on the role's GPU side instead when it can, and says so (#1720, cli.pick_model)
        self.gpu_ok = gpu_ok


def role_and_size(role: str | None, size: str | None) -> tuple[str, str]:
    """wb start's role and size, either given alone: no --role, the size's name (trivial, else
    significant); no --size, trivial for the trivial role, else significant (writing slices like
    significant, and so does every role of the user's own, #1652: the orchestrator sets --size per
    task). Both given: the role picks the model, the size the slice and the GPU router's size."""
    if role is None:
        role = "trivial" if size == "trivial" else "significant"
    if size is None:  # #1625's like no longer picks it (#1652): a like-trivial role slices as significant
        # a deep workflow's role slices as the role it follows by default (judge: trivial, #1652)
        size = "trivial" if role == "trivial" or (WORKFLOW.get(role) == "trivial" and is_workflow(role)) else "significant"
    return role, size


def no_api_model(role: str) -> str:
    return (f"{role} role has no API model, and Agents is set to API: tell the user in one line; it runs once "
            f"the role has one (wb route {role} --api <id>) or Agents is Both or GPU (wb route all both|gpu)")


def off_api(role: str | None, doc: dict | None = None) -> tuple[str, str, str] | None:
    """How the user keeps ``role``'s next starts off API, from routes.json as it is now (``doc``,
    else read): (noun, verb, command), as `the role on the GPU`, `put the role on the GPU`,
    `wb route <role> gpu`. With Agents on API that is the Agents switch (Both only when the role's
    own side is the GPU and no busy opt-in sends it back); a role on the GPU that the busy opt-in
    sends to API, `wb route busy wait`; None when its next starts are off API already. Every
    refusal and notice that offers the GPU asks this: `wb route <role> gpu` under Agents API, or for
    a busy opt-in's task, changed nothing, and the retry was refused with the same line (#1218,
    2026-11-24). No role, or routes.json unreadable: the role's own command, as before."""
    r = role or "<role>"
    plain = ("the role on the GPU", f"put {r} on the GPU", f"wb route {r} gpu")
    if role is None:
        return plain
    if doc is None:
        try:
            doc = read()
        except RoutesError as err:
            defaulted(err)
            return plain
    if role not in doc["roles"]:
        return plain
    if effective_via(doc, role) == "api":
        if doc.get("use") != "api":
            return plain
        if doc["roles"][role]["via"] == "gpu" and busy_of(doc, role) != "api":
            return "Agents on Both or GPU", "set Agents to Both or GPU", "wb route all both|gpu"
        return "Agents on GPU", "set Agents to GPU", "wb route all gpu"
    if busy_api(doc, role):
        # its own rule (Runs on: Both, 2026-12-04) is undone on the role, the default with wb route busy
        how = f"wb route {role} --busy wait" if doc["roles"][role].get("busy") == "api" else "wb route busy wait"
        return "waiting for a busy GPU", "have starts wait for a busy GPU", how
    return None


def cant_run(role: str, mid: str, why: str, fix: str, doc: dict) -> str:
    """The one line for a role whose API model can't run and no GPU model can take the task
    either: wb start runs it on the role's GPU side when one can (cli.pick_model, cmd_start: #1720,
    the nagcheck, 2026-12-03: the driver was told to ask the user with a free local fix at hand).
    So this is a fact said in one line, with what the user must provide. With Agents on API the
    GPU is never tried (gpu_side_ok): the user's own switch keeps agents off it."""
    off = off_api(role, doc) or off_api(None)
    api_only = doc.get("use") == "api"
    other = f"{off[1]} ({off[2]})" if api_only else f"the role on the GPU (wb route {role} gpu) with a GPU model"
    said = fix and (fix in why or any(w in why for w in ("/connect", "opencode auth login", "top it up")))  # its own remedy
    return (f"{role} role: {mid} can't run: {why}" + (f" ({fix})" if fix and not said else "")
            + (". Tell" if api_only else ". No GPU model can take it either: tell")
            + f" the user in one line; it runs once that is fixed, or {other}")


def gpu_side_ok(doc: dict | None = None) -> bool:
    """Whether wb start may run a role's task on the role's GPU side when its API side can't take
    it (#1720): not while Agents is API, the user's own switch to keep agents off the GPU (the
    nagcheck's review, 2026-12-03: the move ran them there anyway), nor when routes.json can't be
    read."""
    if doc is None:
        try:
            doc = read()
        except RoutesError as err:
            defaulted(err)
            return False
    return doc.get("use") != "api"


def said_part(routed: dict) -> str:
    """Why an API task runs where it does, as the start line and `routed` say it: `trivial role`
    (only the user sets a role, so no stamp says who or when: the roles' listing has it, #1322),
    or `asked for, approved in the dialog` for a gated --model."""
    said = routed.get("said") or ""
    if said.startswith("asked for"):
        return said
    return f"{routed.get('role')} role" + ("'s fallback" if routed.get("fallback") else "")


def _thinking_said(routed: dict) -> str:
    """What the task does with thinking: `thinking_shown` (thinking_of's, #1237), else, for a
    task.json from before it, the role's setting."""
    return routed.get("thinking_shown") or f"thinking {routed.get('thinking') or 'off'}"


def routed_line(model_id: str, routed: dict) -> str:
    """An API task's routing in one line (task.json's keys): `API <id> (<provider>) · <why> ·
    thinking off`. The start line, task.json `route` and wb watch's `routed` say it."""
    return (f"API {model_id} ({routed.get('provider_name') or routed.get('provider')}) · "
            f"{said_part(routed)} · {_thinking_said(routed)}")


def model_line(model_id: str, routed: dict) -> str:
    """wb start's model line for an API task: `model: <id> · API (<provider>) · trivial role ·
    thinking off`, which wb start ends with meter.tail (today's spend); a GPU task's
    line is as before roles."""
    return (f"model: {model_id} · API ({routed.get('provider_name') or routed.get('provider')}) · "
            f"{said_part(routed)} · {_thinking_said(routed)}")


def resolve(role: str, size: str, wanted: str | None, stack=(), name: str | None = None,
            gate: Callable | None = None, tokens: int | None = None, side: str = "roles",
            cached: bool = False) -> tuple:
    """wb start's model: (model, state, why, routed), `routed` the task.json keys (`via`, `role`,
    the role's `thinking` and `thinking_review` either side, gpu_routed; for API `provider`,
    `provider_name`, `said`, `said_ts`). Refused, with the one
    line, for what can't run as asked. In order: routes.json must read (never as all GPU); a
    `--model` is taken as asked (an API one through ``gate``; the user's yes is wb start's, last,
    #1104); the role's side
    (effective_via): the GPU, its pin or the router's pick (router.choose as before roles), or
    the role's API model by its exact id. No fallback in either direction: a GPU role with no
    GPU model never tries its stored API model, and an API role that can't run never the GPU (the
    user's own `fallback` is wb start's to apply, after this: cli._fallback_start, #1196).
    Either API path meets meter.refusal (no price, or today at the cap, #1019, or within one
    request at its worst of it, #1150, its input ``tokens``: round 1's, runner.first_tokens,
    #1173; None, a fresh session's least) first: the `--model` one before the dialog, the role's
    (agreed to in `wb route`'s) before it starts. ``side``: a deep workflow's item's (run_side,
    #1627), which overrides the role's own side. ``cached``: an API role's model found in
    hosted.json as it is, however old, before the catalog is read again (profiles.ready: a read
    takes OpenCode about 4 s, past `wb profiles`' 3 s deadline, so the rebuild never finished
    and every profile on an API role read "busy" once hosted.json was 10 minutes old,
    2026-12-07); a miss still reads it again.

    At verbose the decision goes to the operator's log with what it weighed (_resolved): never
    the refusal's words, which are wb start's to print and can quote a provider's answer."""
    try:
        got = _resolve(role, size, wanted, stack, name, gate, tokens, side, cached)
    except Refused as e:
        _resolved(role, size, wanted, name, side, refused=e)
        raise
    _resolved(role, size, wanted, name, side, got=got)
    return got


def _resolved(role, size, wanted, name, side, got=None, refused=None) -> None:
    try:
        from . import console
        if not console.verbose():
            return
        asked = str(wanted)[:80] if wanted else None
        if refused is not None:
            console.detail("routes", "start refused", role=role, size=size, task=name, asked_for=asked,
                           side=side if side != "roles" else None, exit=getattr(refused, "code", None),
                           gpu_side_may_take_it=getattr(refused, "gpu_ok", None) or None)
            return
        m, state, _, routed = got
        console.detail("routes", "resolved", role=role, size=size, task=name, asked_for=asked,
                       side=side if side != "roles" else None, model=getattr(m, "id", None),
                       via=routed.get("via"), provider=routed.get("provider"), thinking=routed.get("thinking"),
                       fallback_of=routed.get("fallback_of"), available=state.get("available"),
                       resident=state.get("resident"))
    except store.LINE_ERRORS:  # a line lost, never a start
        pass


def _resolve(role: str, size: str, wanted: str | None, stack=(), name: str | None = None,
             gate: Callable | None = None, tokens: int | None = None, side: str = "roles",
             cached: bool = False) -> tuple:
    from . import meter, models, router  # they import more than routes needs at its import
    first = meter.FIRST_TOKENS if tokens is None else tokens
    try:
        doc = read()
    except RoutesError as e:
        raise Refused(unreadable(e)) from None
    if wanted:
        try:
            m = models.resolve(wanted)
        except KeyError as e:
            raise Refused(str(e).strip('"'), 1) from None
        if m.kind != "api":
            return m, models.status(m), "asked for", {"via": "gpu", "role": role}  # thinking off: with_thinking's default
        if doc["use"] == "gpu":  # before the dialog: the runner would stop it at once (#1213)
            raise Refused(f"{AGENTS_GPU}: {m.id} is an API model. {AGENTS_BACK}, or a GPU model")
        if gate is not None:  # API_RUNS: the dialog's yes is wb start's own, last (#1104)
            gate(m)
        if why := meter.refusal(m, tokens=first, asked=True):  # before the dialog: never ask for a start that is refused
            raise Refused(why)
        # cli.start_gate asks only when Asking first does (#1720), an agent's call always (#1310)
        approved = store.under_model() and asked(["spend"])[0]
        return m, models.status(m), "asked for", {
            "via": "api", "role": role, "provider": m.provider, "provider_name": models.provider_name(m),
            "thinking": "off", "thinking_shown": thinking_of(m, "off"),
            "said": "asked for" + (", approved in the dialog" if approved else "")}
    row = doc["roles"][role]
    via = run_via(doc, role, side)
    forced = side in RUN_SIDE_SAID and via != effective_via(doc, role)
    if side == "api" and doc["use"] == "gpu":
        raise Refused(f"deep workflows run on API only (wb deepmode side), but {AGENTS_GPU}. {AGENTS_BACK}, "
                      "or set deep workflows to run as each role says (wb deepmode side roles)")
    if forced and via == "api" and not row.get("api"):
        raise Refused(f"{role} role has no API model, and deep workflows run on API only (wb deepmode side): "
                      f"it runs once the role has one (wb route {role} --api <id>) or deep workflows run as "
                      "each role says (wb deepmode side roles)")
    if via == "gpu":
        if row["gpu"] != AUTO:  # the user's pin: that model, never the router's other pick
            # by its exact id, as wb route stored it and its listing finds it: models.resolve's
            # fragment match ran a retired qwen3:8b pin's role on qwen3:8b-q8_0, said as the pin,
            # while wb route said not found (#1214, 2026-11-24)
            found = models.discover()
            m = found.get(row["gpu"])
            if m is None:
                # the router's pick for this task, said; the pin stays the user's (#1720, the
                # nagcheck: "Ask the user: fix that, or let the router pick" with the pick at hand)
                top, why = router.choose(size, stack, name, role=role)
                gone = f"{role} role: its GPU model {row['gpu']} isn't found (not in OpenCode's config now"
                if top is None:
                    known = ", ".join(found) or f"none ({models.why_none()})"
                    raise Refused(f"{gone}; known: {known}), and the router has none to pick ({why}): tell the "
                                  "user in one line")
                return top.model, top.state, (f"{gone}), so the router picked for this task; the pin stays "
                                              f"(wb route {role} --gpu auto drops it) · {why}"), gpu_routed(row, role)
            return m, models.status(m), f"the {role} role's GPU model (wb route)", gpu_routed(row, role)
        # the writing role ranks on its own record (#1025), a coding role on its size's: choose
        # reads that from the role, which also names it in the refusal's API choice (#1024)
        top, why = router.choose(size, stack, name, role=role)
        if top is None:
            raise Refused(why)
        return top.model, top.state, why, gpu_routed(row, role)
    mid = row.get("api")
    if not mid:  # only with Agents on API: a role on API of its own has one (normalize)
        raise Refused(no_api_model(role))
    m = (models.lookup(mid, cached=True) if cached else None) or models.lookup(mid)
    if m is None or m.kind != "api":  # a provider with no key named as such (#1529)
        raise Refused(cant_run(role, mid, models.unlisted_why(mid), "", doc),
                      gpu_ok=not forced and gpu_side_ok(doc))
    # a role on an unpriced model ran with no cap at all once #1016's path skipped this (wave 2's review)
    if why := meter.refusal(m, role, tokens=first):
        raise Refused(why)
    said = row.get("said") or ""
    if forced:  # the role is on the GPU: the run's API only sent it here (#1627)
        said = f"{said}; deep workflows API only (wb deepmode side)" if said else "deep workflows API only (wb deepmode side)"
    routed = {"via": "api", "role": role, "provider": m.provider, "provider_name": models.provider_name(m),
              "thinking": row["thinking"],
              "thinking_shown": thinking_of(m, row["thinking"], row.get("thinking_review")), **_review(row), "said": said, "said_ts": row.get("ts")}
    # an OpenRouter role's backends (#1021): task.json's `order`, which the keyhole routes every
    # request by; the user agreed to them in the dialog, and once they never reached the task
    if row.get("order") and m.provider == OPENROUTER:
        routed["order"] = list(row["order"])
    return m, models.status(m), routed_line(m.id, routed), routed
