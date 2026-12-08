"""The studio (`wb studio`): what the driver makes pictures, sound, video and 3D with, three kinds
of truth with three owners, so the driver's choice of tool is traced, never secret (the owner,
2026-12-02: "There should be a way to ask AI to do things and it does things, in the best interest
with and for the user, and it is described in the dashboard, no secret magic").

1. **What the driver can use** is found, never stored by hand: `wb studio`, run in the driver's own
   shell (the environment that really runs the tools), looks generically and writes a dated
   snapshot, `$WB_HOME/studio/found.json`. The web server never looks: its PATH is a setup-time
   copy and it holds no keys, so a look from there would show false facts.
2. **How you work** is the user's page (`$WB_STUDIO/how-you-work.md`), plain text they edit and the
   driver keeps up to date as it learns them, each change said (the owner, 2026-12-02: "the
   workbench is automatically molded to him"), their paid limit (`$WB_STUDIO/studio.json`),
   which the driver sets only to a number they named, and how the tools are kept up to date
   (`tool_updates` there, `wb studio updates`): Settings writes, logged in
   settings-changes.jsonl as every other (settings.key_for, cli._setting_write). A write names the
   version it read (`--base`), and one made over a newer page is refused (exit 3), so a phone draft
   and the driver never erase each other.
3. **The driver's notes** (`$WB_HOME/studio/notes.json`): short tool facts that change a future
   choice, at most NOTES_MAX, each with a short id so a Drop from the phone can't remove the wrong
   line. Not settings; not logged. A declined offer is no tool fact: it goes to `wb notes` with the
   rest of Asking's `offers` answers (notes.md, handed to every workbench-mode session), and one
   written here before is moved there (move_declined, #1751); `wb studio`, `wb studio learned` and
   `wb scout` print the declined ones, so a session in any mode that reads them doesn't offer again.

Discovery names no tool, service or model (the stack changes weekly: the owner's grew nine
connected servers and five apps in one morning): the OS's own catalogue of apps (freedesktop
desktop entries, macOS bundles' Info.plist), the commands the agents' lane already names (ffmpeg,
ffprobe, magick) and those the user's page names in `backticks`, the drivers' connected (MCP)
servers and how-tos (skills) by name only, and wb's own engines. A probe that fails is skipped:
the look never stops on one.

`wb studio check` measures what a model that can't see or hear can read: an image's size, alpha
and colours (PNG decoded here with zlib: the standard library only), a sound's length, rate,
loudness and peaks, a video's length, size, rate and audio.

Imports at the top are the store and the story only: context imports this module (its private
paths), and the rest come in where they are used.
"""
from __future__ import annotations

import configparser
import difflib
import hashlib
import ipaddress
import json
import math
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import wave
import zlib
from pathlib import Path
from urllib.parse import urlparse

from . import console, store, story

# The operator's log (console.py, the design of 2026-12-06), from here as `studio`: How you work
# saved (its versions and line counts, never a line of it), an Asking or Roles line written or
# removed (the topic or role, never the user's words), the level, the paid limit and the tools
# switch changed, a note kept or dropped (its id), what a look found that the last didn't (names
# and counts), a refusal; at verbose each gate's verdict, each look, each probe skipped and each
# child of wb studio check. The lines are written past the studio lock, never under it.
_CLOCK = time.monotonic  # bound at import, as console's own clocks are


def _by() -> str:
    """Who runs this wb, for a `by=` of the log: patches.ran_by (the web app's own child is `web`,
    a delegate's `web:<name>`, never `terminal`: Settings writes most of what is logged here)."""
    from .patches import ran_by
    return ran_by()

PAGE = "how-you-work.md"
CONFIG = "studio.json"
PAGE_MAX = 8000          # bytes of the user's page: a page, not a document (and Claude reads it whole)
NOTES_MAX = 30           # the driver's notes kept; the 31st drops the oldest
NOTE_CHARS = 200
NOTES_SHOWN = 20         # `wb studio` prints the newest these many; `wb studio learned` all
CHOOSE_MAX = 5           # How Claude will choose: at most these many lines
CHOOSE_CHARS = 80
RECIPES_KEPT = 10        # the project recipes earlier looks saw, newest first
LIMIT_MAX = 100_000      # a paid limit past this is a typo, not a limit
# "services", last: the online services the driver can use, a category apart from the local tools
# (the owner, 2026-12-04: "placed in a separate category of studio from the local tools, but they
# are definitely something that Claude can use")
GROUPS = ("pictures", "3d", "sound", "video", "other", "services")
GROUP_NAMES = {"pictures": "Pictures", "3d": "3D", "sound": "Sound and music", "video": "Video", "other": "Other",
               "services": "Online services"}
KIND_MAKES = {"image": "pictures", "audio": "sound", "video": "video"}  # a service's models' kind, its group
GROUP_SHOWN = 8          # names on one group's line of the report, then "+N more"
# Each line of How Claude will choose ends with where it comes from, so the generated section is
# auditable (the UX panel's trust lens, 2026-12-02): the page, the limit, what was found, a note,
# the project's recipe, or wb's default. A note by its id only: a number in `wb studio learned`
# moves with every note added or dropped, so a saved `(note 2)` soon named another note (the
# PR A review, 2026-12-02)
CHOOSE_TAG = re.compile(r"\((?:your page|your limit|found|note [0-9a-f]{6}|recipe|default)\)$")
# A word in backticks on the page that looks like a command; a name with a dot is said missing
# only when it is found (`main.gpl` is a file, not a tool the user lacks)
NAMED = re.compile(r"`([A-Za-z][A-Za-z0-9._+-]{1,39})`")
# The three commands the agents' lane already names (context.ALLOWED_COMMANDS): the only tool
# names in this module
COMMANDS = {"ffmpeg": "video", "ffprobe": "video", "magick": "pictures"}
# Name tokens that say nothing of which tool a server or how-to drives
STOP = frozenset({"ai", "mcp", "server", "app", "studio", "tool", "pro", "lite", "cli", "skill"})
# freedesktop main and additional categories, in the order they decide (a 3D app is often in
# Graphics too; an audio editor in AudioVideo too)
CATEGORIES = (("3d", {"3DGraphics"}),
              ("pictures", {"2DGraphics", "RasterGraphics", "VectorGraphics", "Photography", "Graphics"}),
              ("sound", {"Audio", "Music"}),
              ("video", {"Video", "AudioVideo"}))
# The categories of an app that makes things, beside its media group: Graphics or AudioVideo alone
# also cover the players, viewers, rippers and volume mixers every desktop ships, which listed 30
# of 57 "apps" on the owner's machine (Elisa, Dragon Player, Okular, KMix...) as tools to make
# media with (2026-12-02). Viewer or Player rule an app out unless it edits too (Kwave, Mixxx).
MAKES = frozenset({"2DGraphics", "3DGraphics", "RasterGraphics", "VectorGraphics", "Photography", "Publishing",
                   "AudioVideoEditing", "Sequencer", "Recorder"})
EDITS = frozenset({"AudioVideoEditing", "Sequencer"})
JUST_SHOWS = frozenset({"Viewer", "Player", "TV", "Tuner", "DiscBurning"})
MAC_CATEGORIES = {"public.app-category.graphics-design": "pictures", "public.app-category.photography": "pictures",
                  "public.app-category.video": "video", "public.app-category.music": "sound"}
# how the driver reaches a tool, most direct first: rows it drives come first in a group
HOW_RANK = {"connected": 0, "command": 1, "howto": 2, "service": 3, "generator": 4, "app": 5}
LAN_SUFFIXES = (".local", ".lan", ".home", ".home.arpa", ".internal", ".localdomain", ".ts.net")


class Clash(Exception):
    """The page changed since the version the writer read: (base, now)."""


# --- where things live -----------------------------------------------------------------------

def studio_dir() -> Path:
    """The user's studio folder: $WB_STUDIO, else ~/.config/workbench/studio (beside the other
    config, which no agent's lane reads: context.private_paths)."""
    v = os.environ.get("WB_STUDIO")
    return Path(os.path.abspath(os.path.expanduser(v))) if v else Path.home() / ".config" / "workbench" / "studio"


def page_path() -> Path:
    return studio_dir() / PAGE


def config_path() -> Path:
    return studio_dir() / CONFIG


def state_dir() -> Path:
    return store.home() / "studio"


def found_path() -> Path:
    return state_dir() / "found.json"


def notes_path() -> Path:
    return state_dir() / "notes.json"


def _lock():
    return store.locked(store.home() / "locks" / "studio.lock")


def driver_name() -> str:
    """The driver as the page and the report name it: OpenCode from an OpenCode driver's shell,
    Antigravity from an agy driver's (#1974), the orchestrator agent from another driver's
    (store.caller_kind's `other`: it read "Claude", 2026-12-02: "a workbench orchestrator may
    technically be anything"), else Claude (the web app's names follow driver.who)."""
    return {"opencode": "OpenCode", "agy": "Antigravity",
            "other": "the orchestrator agent"}.get(store.caller_kind(), "Claude")


def who() -> str:
    """found.json's `who`: Claude, OpenCode, Antigravity (#1974), another driver (`other`: it
    read "you", the user, for a model's look, 2026-12-02), or you (a terminal of the user's own)."""
    return {"claude": "Claude", "opencode": "OpenCode", "agy": "Antigravity",
            "other": "another driver"}.get(store.caller_kind(), "you")


def _cap(s: str) -> str:
    """``s`` opening a line: "the orchestrator agent's notes" starts with a capital."""
    return s[:1].upper() + s[1:]


def may_write_found() -> bool:
    """Whether this `wb studio` may write found.json: never from an agent's shell (not the
    driver's environment) or the web server's children (WB_ACTOR=web: its PATH is a copy and it
    holds no keys, so what it found would be false facts)."""
    kind = store.caller_kind()
    return kind != "agent" and not (kind == "terminal" and store.web_child())


# --- the user's page and limit ------------------------------------------------------------------

def version_of(data: bytes | None) -> str:
    """A page's version: the first 12 hex digits of its sha256, "" for no page at all."""
    return "" if data is None else hashlib.sha256(data).hexdigest()[:12]


def page_bytes() -> bytes | None:
    try:
        return page_path().read_bytes()
    except FileNotFoundError:
        return None


def page() -> tuple[str, str]:
    """(text, version) of the user's page: ("", "") when it was never written."""
    data = page_bytes()
    return ("" if data is None else data.decode("utf-8", errors="replace")), version_of(data)


def line_count(text: str) -> int:
    return len(text.splitlines())


def lines_word(n: int) -> str:
    return f"{n} line" if n == 1 else f"{n} lines"


def page_facts() -> dict | None:
    """{version, lines} of the page, None when it was never written (the settings log's before
    and after)."""
    data = page_bytes()
    if data is None:
        return None
    return {"version": version_of(data), "lines": line_count(data.decode("utf-8", errors="replace"))}


def changed_lines(old: str, new: str) -> tuple[int, int]:
    """(added, dropped) lines from ``old`` to ``new``: what Recent changes says, never the text."""
    added = dropped = 0
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old.splitlines(), new.splitlines(),
                                                      autojunk=False).get_opcodes():
        if op != "equal":
            dropped += i2 - i1
            added += j2 - j1
    return added, dropped


def write_page(text: str, base: str, allow_empty: bool = False) -> tuple[str, str, int, int, list[str]]:
    """_write_page, and its line in the operator's log, written past the studio lock: the versions,
    the line counts and the Settings rows it wrote through, never a line of the page."""
    try:
        now, new, added, dropped, settings = _write_page(text, base, allow_empty)
    except Clash as e:
        console.say("studio", "How you work not saved: it changed since the version the writer read",
                    base=(e.args[0] if e.args else "") or "not written",
                    now=(e.args[1] if len(e.args) > 1 else "") or "not written", by=_by())
        raise
    except ValueError:
        console.say("studio", "How you work not saved: empty, or over its size", size=console.size(text),
                    most=f"{PAGE_MAX:,} bytes", by=_by())
        raise
    if new != now or settings:
        console.say("studio", "How you work saved", version=new or "not written", was=now or "not written",
                    lines=line_count(text), added=added, dropped=dropped, by=_by(),
                    settings="; ".join(settings) or None)
    else:
        console.detail("studio", "How you work unchanged", version=new or "not written", by=_by())
    return now, new, added, dropped, settings


def _write_page(text: str, base: str, allow_empty: bool = False) -> tuple[str, str, int, int, list[str]]:
    """Write the user's page if it is still at version ``base`` ("" for never written): (old
    version, new version, lines added, lines dropped, the Settings rows it changed). Clash(base,
    now) when it moved on; ValueError for empty text (unless ``allow_empty``) or more than PAGE_MAX
    bytes. Under the studio lock, so two writers can't both pass the check. A MAPPED topic's
    Asking line the edit set or turned (never, always) is written through to its Settings row, as
    set_ask's (#1758, 2026-12-04: a line turned in the page's editor left tool_updates, coding.json
    and upstream.json saying the opposite, and their gates acted on those); a line removed leaves
    the row, which then decides, as the card says."""
    data = text.encode("utf-8")
    if not text.strip() and not allow_empty:
        raise ValueError("the text is empty: --allow-empty empties How you work")
    if len(data) > PAGE_MAX:
        raise ValueError(f"{len(data):,} bytes: How you work holds {PAGE_MAX:,} at most")
    with _lock():
        old = page_bytes()
        now = version_of(old)
        if now != base:
            raise Clash(base, now)
        new = version_of(data)
        was = (old or b"").decode("utf-8", errors="replace")
        if new != now:
            store.replace_bytes(page_path(), data)
        settings = [said for topic in MAPPED if (m := line_mode(topic, text)) != "default"
                    and m != line_mode(topic, was) and (said := _write_through(topic, m))]
        added, dropped = changed_lines(was, text)
    return now, new, added, dropped, settings


def limit() -> float | None:
    """The paid limit: ask before a paid request over this many dollars; None (Off, the default)
    is no limit, Asking first's `spend` deciding (asked at careful: #1720, 2026-12-03; it asked before
    any paid call). A file that can't be read is Off."""
    doc = store.read_json(config_path(), {}) or {}
    v = doc.get("ask_paid_over_usd") if isinstance(doc, dict) else None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0:
        return None
    return float(v)


def parse_limit(value: str) -> float | None:
    """`wb studio limit`'s value: dollars (`2`, `$2`, `0.50`, `0,50`) or off, rounded to cents.
    ValueError otherwise: a comma grouping thousands (`1,000` read as a decimal comma set $1, the
    PR A review, 2026-12-02) and anything under a cent, which the limit would show as $0.00."""
    s = value.strip().lower().lstrip("$")
    if s in ("off", "none", ""):
        return None
    if "," in s:
        if not re.fullmatch(r"\d+,\d{1,2}", s):
            raise ValueError(f"{value!r}: dollars without a thousands comma (1000, 0.50), or off")
        s = s.replace(",", ".")
    try:
        v = round(float(s), 2)
    except ValueError:
        raise ValueError(f"{value!r}: dollars (2, 0.50) or off") from None
    if not (math.isfinite(v) and 0.01 <= v <= LIMIT_MAX):
        raise ValueError(f"{value!r}: at least $0.01 and at most ${LIMIT_MAX:,}, or off")
    return v


def set_limit(v: float | None) -> None:
    with _lock():
        doc = store.read_json(config_path(), {}) or {}
        doc = doc if isinstance(doc, dict) else {}
        store.write_json(config_path(), {**doc, "ask_paid_over_usd": v})
    console.say("studio", "the paid limit", to="off" if v is None else v, by=_by())


def money(v: float) -> str:
    return f"${int(v)}" if float(v).is_integer() else f"${v:.2f}"


def limit_said(v: float | None) -> str:
    return f"{money(v)} a request" if v is not None else "off (no limit: Asking first decides)"


def limit_word(v: float | None) -> str:
    return money(v) if v is not None else "off"


# --- keeping the tools up to date (the owner, 2026-12-02: "keeping them up to date automatically
# as part our basic systems including upstream PRs"): automatic by default, each update said in one
# line; `ask` makes the due ones one batch question; `off` only reports (toolupdates.py)
UPDATES = ("auto", "ask", "off")
UPDATES_DEFAULT = "auto"
UPDATES_WORDS = {"auto": "automatically", "ask": "tell me first", "off": "off"}


def updates_mode() -> str:
    """studio.json's `tool_updates`: auto, ask or off as chosen; none chosen (missing, unreadable or
    odd) is Asking first's `updates` verdict, ask at Careful, else auto (UPDATES_DEFAULT): toolupdates
    reads this, so Careful's "asks" is what it does (the core's review, 2026-12-03). A choice is read
    with the user's Asking line over it (row_as_read, #1758)."""
    doc = store.read_json(config_path(), {}) or {}
    v = doc.get("tool_updates") if isinstance(doc, dict) else None
    if v in UPDATES:
        return row_as_read("updates", v)
    return "ask" if asks("updates")[0] else UPDATES_DEFAULT


def set_updates_mode(v: str) -> None:
    if v not in UPDATES:
        raise ValueError(f"{v!r}: {'|'.join(UPDATES)}")
    with _lock():
        doc = store.read_json(config_path(), {}) or {}
        doc = doc if isinstance(doc, dict) else {}
        store.write_json(config_path(), {**doc, "tool_updates": v})
    console.say("studio", "keeping the tools up to date", to=v, by=_by())


# --- Asking first (#1720, the owner, 2026-12-03): how often the driver stops to ask before it acts.
# One level (studio.json's `ask_level`, Settings' "Asking first") and the user's own lines in How
# you work's `## Asking` section, read by one function, asks(), so every gate, the mods' dialogs and
# the driver's instructions agree and nothing asks about a topic the user turned off. The levels are
# the owner's (#1720, "Revised (2026-12-04)": a level earns its place only by changing a lot at once):
# never asks nothing, each act said in one line as it happens (unattended work); normal, the default,
# asks only before posting to GitHub, merging, a real person's likeness and an erase that can't be
# undone; careful is the old high, unchanged. Low and medium were one level but for two topics
LEVELS = ("never", "normal", "careful")
LEVEL_DEFAULT = "normal"
# the levels before 2026-12-04, read as the new ones (studio.json is never rewritten just for this)
OLD_LEVELS = {"low": "normal", "medium": "normal", "high": "careful"}
LEVEL_LABEL = "Asking first"
# Custom (the owner's redesign, 2026-12-04, #1747): every topic's switch unlocked, starting from the
# level it was chosen on. Stored as `ask_level` staying that level (the base) and `ask_custom: true`;
# each switch the user sets is its line in How you work's Asking section, so the gates read nothing
# new (a line beats the level, as it always did), and a topic with no line (one a later version
# adds) follows the base. Choosing a level again drops the lines (set_ask_level, preset_drops)
CUSTOM = "custom"
CHOICES = (*LEVELS, CUSTOM)  # what `wb studio level` and Settings' row take
LEVEL_SAYS = {
    "never": "I never stop to ask; I tell you what I did.",
    "normal": "I ask only before posting to GitHub, merging, using a real person's likeness, or erasing something "
              "for good.",
    "careful": "I also ask before anything that spends, installs, changes a setting or runs long on the GPU.",
    "custom": "You set each topic yourself; one you haven't set follows the level you started from."}
# a topic the level doesn't ask about at never, said: the act happens and is told (the owner's Never)
NEVER_WHY = "done and said in one line"
MENTION = "a one-line mention, never a question"
# topic -> (what it covers, its default at never, normal, careful: True asks, and the level's own
# words where a bare yes or no would mislead). The keys are an API: the gates, the mod, the OpenCode
# plugin and the driver's instructions name them (`wb studio asks --json`), so one is never renamed
TOPICS: dict[str, tuple[str, tuple[bool, bool, bool], dict[str, str]]] = {
    "github": ("Posting to GitHub for you: issues, pull requests, comments, pushes, wb patch send, the outbox, "
               "publishing media", (False, True, True), {}),
    "spend": ("Spending money: an API role or --model, raising the day cap or turning it off, deep workflows on "
              "API, a paid service or media cost", (False, False, True), {}),
    "roles": ("Changing a role, its model, thinking, fallback, Agents, the busy GPU, the driver pin",
              (False, False, True), {}),
    "installs": ("Installing or downloading: tools, media engines, gh, probe, models", (False, False, True), {}),
    "settings": ("Changing a setting: Settings rows, wb optimize apply, deepmode on or off", (False, False, True), {}),
    "gpu-time": ("Long jobs on your graphics card", (False, False, True), {}),
    # normal asks only before an erase that can't be undone; a gate that can't tell which it is
    # (each of wb's today: a local patch dropped, routes.json overwritten) asks at normal
    "delete": ("Deleting or overwriting your own files, models or local patches", (False, True, True),
               {"normal": "an erase that can't be undone"}),
    "real-person": ("Using a real person's face or voice", (False, True, True),
                    {"normal": "once per person, the answer remembered",
                     "careful": "once per person, the answer remembered"}),
    "offers": ("Offering what you didn't ask for: a patch upstream, a schedule, global instructions",
               (False, False, True), {"never": MENTION, "normal": MENTION}),
    "merge": ("Merging accepted work into your checkout", (False, True, True),
              {"never": "merges and says so", "normal": "left on its branch with the merge command said",
               "careful": "left on its branch with the merge command said"}),
    "media-picks": ("Stopping for you to pick, listen to or watch what was made", (False, False, True),
                    {"never": "picks itself and says which", "normal": "picks itself and says which"}),
    "coding": ("Writing a task's code itself (Orchestrator coding)", (False, False, True),
               {"never": "decides", "normal": "decides"}),
    "updates": ("Updating the tools it uses", (False, False, True),
                {"never": "updates and says so", "normal": "updates and says so"}),
}
ASKING_HEAD = "## Asking"
# `## Asking`, or `## Asking first`, the card's own name, typed by hand (the core's review,
# 2026-12-03: that heading was skipped without a word)
ASKING_SECTION = re.compile(r"^##\s+asking(?:\s+first)?\s*:?\s*$", re.I)
HEADING = re.compile(r"^#{1,6}\s")
# `- never ask: <key>` / `- always ask: <key>`, an optional parenthesised note: the only parsed part
# of the page; anything else in the section is the user's and kept as written. Any text after the
# colon makes it a rule line (the core's review, 2026-12-03: `- never ask: GitHub.` and `real
# person` were skipped silently, the user never told): case, spaces or underscores for the dash
# and trailing punctuation are forgiven, and what still names no topic is shown as not a topic
ASK_LINE = re.compile(r"^\s*[-*]\s*(never|always)\s+ask\s*:\s*(.*?)\s*$", re.I)
_NOTE = re.compile(r"^(.*?)\s*\((.*)\)$")
ASK_MODES = ("never", "always", "default")
SAID_CHARS = 160  # the user's words kept in a line's note: a quote, not a transcript
# How each topic asks at each level, where a bare yes or no would mislead the gates (the core's
# review, 2026-12-03): `once` asks once and remembers the answer, `branch` leaves accepted work on
# its branch with the merge command said, `mention` (offers below careful) says in one line what
# could be done and never waits for an answer; every other verdict is `every` (asks each time) or
# `no`. A line or a Settings choice is `every` or `no` ("never ask: offers" makes none at all)
HOW: dict[str, tuple[str, str, str]] = {"real-person": ("no", "once", "once"),
                                        "offers": ("mention", "mention", "every"),
                                        "merge": ("no", "branch", "branch")}
# not a stop before an action the driver takes: whether it volunteers, whether it merges itself.
# They stay out of "asks before:" (#1720's line: "asks before: github, delete, real-person")
NOT_BEFORE = ("offers", "merge")


def level_of(v) -> str | None:
    """``v`` as one of LEVELS, an old name (OLD_LEVELS) mapped: low and medium are normal, high is
    careful (#1720, 2026-12-04). None for anything else."""
    v = OLD_LEVELS.get(v, v) if isinstance(v, str) else None
    return v if v in LEVELS else None


def ask_level() -> str:
    """studio.json's `ask_level`: never, normal or careful, an old low or medium read as normal and
    high as careful (OLD_LEVELS, the file left as it is); missing, unreadable or odd is normal (#1720)."""
    doc = store.read_json(config_path(), {}) or {}
    return level_of(doc.get("ask_level") if isinstance(doc, dict) else None) or LEVEL_DEFAULT


def set_ask_level(v: str) -> None:
    """studio.json's `ask_level` written as ``v``, an old name written as its new one (level_of): the
    level alone, under Custom its base (choose_level is the user's choice, which resets)."""
    if (new := level_of(v)) is None:
        raise ValueError(f"{v!r}: {'|'.join(LEVELS)}")
    with _lock():
        doc = store.read_json(config_path(), {}) or {}
        doc = doc if isinstance(doc, dict) else {}
        store.write_json(config_path(), {**doc, "ask_level": new})
    console.say("studio", "Asking first's level", to=new, by=_by())


def choose_level(v: str) -> list[str]:
    """Asking first chosen as ``v`` (`wb studio level`, Settings' row, the card; #1747): `custom`
    writes `ask_custom: true` and keeps the level as its base, every line as it is; a level (an old
    name taken as its new one, level_of) resets every topic to it: the lines and the Settings choices
    preset_drops names are dropped, `ask_custom` removed and `ask_level` written. What was dropped,
    in preset_drops' words ([] for `custom`). Under the studio lock: the page, the rows and
    studio.json in one write's time."""
    if v == CUSTOM:
        with _lock():
            doc = store.read_json(config_path(), {}) or {}
            doc = doc if isinstance(doc, dict) else {}
            if doc.get("ask_custom") is not True:
                store.write_json(config_path(), {**doc, "ask_custom": True})
        console.say("studio", "Asking first", to=CUSTOM, by=_by())
        return []
    if (new := level_of(v)) is None:
        raise ValueError(f"{v!r}: {'|'.join(CHOICES)}")
    v = new
    with _lock():
        text = (page_bytes() or b"").decode("utf-8", errors="replace")
        dropped = preset_drops(v, text)
        lines = overrides(text)
        for k in lines:
            text = with_ask_line(text, k, "default")
        if lines:
            _put_page(text)
        i = LEVELS.index(v)
        for topic in MAPPED:
            if (got := _settings_override(topic)) is not None and got[0] != TOPICS[topic][1][i]:
                _write_through(topic, "default")
        doc = store.read_json(config_path(), {}) or {}  # read after: _write_through may write tool_updates
        doc = doc if isinstance(doc, dict) else {}
        doc.pop("ask_custom", None)
        store.write_json(config_path(), {**doc, "ask_level": v})
    # what the preset dropped as a count: a dropped line is the user's own, a row's choice Settings'
    console.say("studio", "Asking first", to=v, dropped=len(dropped), by=_by())
    return dropped


def custom_flag() -> bool:
    """studio.json's `ask_custom`: true only as written (#1747)."""
    doc = store.read_json(config_path(), {}) or {}
    return isinstance(doc, dict) and doc.get("ask_custom") is True


def is_custom(text: str | None = None) -> bool:
    """Whether Asking first is Custom: `ask_custom`, or any line of the user's for a known topic in
    How you work (#1747: a line made before Custom, or typed by hand, is a topic set by the user, and
    a preset drawn over it would show a locked switch the line contradicts)."""
    return custom_flag() or bool(overrides(text))


def level_said(text: str | None = None) -> str:
    """The level as `wb studio` says it: `normal`, or `custom (from normal)` (#1747)."""
    lv = ask_level()
    return f"{CUSTOM} (from {lv})" if is_custom(text) else lv


def preset_drops(level: str, text: str | None = None) -> list[str]:
    """What choosing ``level`` (a preset) drops now, in order (#1747): every known topic's line in How
    you work's Asking section (`never ask: github`), then each Settings row choice (studio.MAPPED)
    whose verdict differs from the preset's, which would leave that topic off it (`Settings › Posting
    to GitHub: Automatic`). A row that agrees stays: `Only when I say` at careful. The card's inline
    confirm lists them; `wb studio level` says them."""
    if (lv := level_of(level)) is None:
        raise ValueError(f"{level!r}: {'|'.join(LEVELS)}")
    text = page()[0] if text is None else text
    out = [f"{v['mode']} ask: {k}" for k, v in overrides(text).items()]
    i = LEVELS.index(lv)
    for topic in MAPPED:
        if (got := _settings_override(topic)) is not None and got[0] != TOPICS[topic][1][i]:
            out.append(got[1])
    return out


def _split(text: str) -> list[str]:
    """``text``'s lines on "\\n" alone, each keeping a "\\r" it ends with, no empty last one for a
    final newline: with_ask_line puts them back byte for byte (splitlines also broke at U+2028, a
    form feed and \\x1c-\\x1e, and lost a CRLF page's line ends: the core's review, 2026-12-03)."""
    lines = text.split("\n")
    return lines[:-1] if lines and lines[-1] == "" else lines


def _section(lines: list[str], heading: re.Pattern = ASKING_SECTION) -> tuple[int, int] | None:
    """(heading index, end index) of the first section in ``lines`` whose heading ``heading``
    matches (`## Asking` by default, `## Roles`: ROLES_SECTION): it runs to the next heading of any
    level, or the end. None for no section."""
    head = next((i for i, x in enumerate(lines) if heading.match(x)), None)
    if head is None:
        return None
    end = next((j for j in range(head + 1, len(lines)) if HEADING.match(lines[j])), len(lines))
    return head, end


def parse_ask_line(line: str) -> dict | None:
    """``line`` read as an Asking rule: {mode, key, raw, note, known}, `key` the topic it names
    (lowercased, spaces and underscores as dashes, trailing punctuation off), `raw` that text as
    written, `known` whether `key` is one of TOPICS. None for a line that is no rule."""
    m = ASK_LINE.match(line)
    if not m:
        return None
    rest, note = m.group(2), ""
    if n := _NOTE.match(rest):
        rest, note = n.group(1), n.group(2).strip()
    raw = rest.strip()
    key = re.sub(r"[\s_]+", "-", raw.lower().rstrip(".,;:!?").strip()).strip("-")
    return {"mode": m.group(1).lower(), "key": key, "raw": raw, "note": note, "known": key in TOPICS}


def asking_lines(text: str | None = None) -> list[dict]:
    """The rule lines of How you work's Asking section, in order: parse_ask_line's dicts (an
    unknown one is kept and shown, never read)."""
    text = page()[0] if text is None else text
    lines = _split(text)
    sec = _section(lines)
    return [r for x in (lines[sec[0] + 1:sec[1]] if sec else []) if (r := parse_ask_line(x))]


def unknown_lines(text: str | None = None) -> list[str]:
    """The rule lines naming no topic, as written (`""` for none), each once: `wb studio asks`'
    and the card's "not a topic (ignored)"."""
    return list(dict.fromkeys(r["raw"] or '""' for r in asking_lines(text) if not r["known"]))


def overrides(text: str | None = None) -> dict[str, dict]:
    """The known topics' lines: {key: {mode, note}}, a later line for a key winning over an earlier."""
    return {r["key"]: {"mode": r["mode"], "note": r["note"]} for r in asking_lines(text) if r["known"]}


def line_mode(topic: str, text: str | None = None) -> str:
    """``topic``'s line in How you work: never, always, or default (none)."""
    return (overrides(text).get(topic) or {}).get("mode", "default")


# The three topics a Settings row decided before Asking first (#1720's migration): {topic: (the
# row's label, its file's key, {value: (asks, the row's word)})}. Read as the user's choice when
# no line says otherwise, so nothing they chose changes; written through by set_ask, so the gates
# that still read the row (the mods' daily dialog, the coding gate, toolupdates) agree with the
# card at once, and `default` clears it back to the level (the core's review, 2026-12-03: a
# `default` left the old choice deciding while it said "follows Asking first")
MAPPED: dict[str, tuple[str, str, dict[str, tuple[bool, str]]]] = {
    "github": ("Posting to GitHub", "mode", {"auto": (False, "Automatic"), "ask": (True, "Ask each time"),
                                             "never": (True, "Never: nothing is posted")}),
    "coding": ("Orchestrator coding", "mode", {"only": (True, "Only when I say"), "ask": (True, "Ask me first"),
                                               "decide": (False, "Let it decide")}),
    "updates": ("Keep tools up to date", "tool_updates", {"auto": (False, UPDATES_WORDS["auto"]),
                                                          "ask": (True, UPDATES_WORDS["ask"]),
                                                          "off": (True, UPDATES_WORDS["off"])}),
}
# what a line writes through: never → the row's doesn't-ask value, always → its asking one (one
# already asking, or already not, is kept: "Only when I say" stays, Posting's Never stays)
_THROUGH = {"github": ("auto", "ask"), "coding": ("decide", "ask"), "updates": ("auto", "ask")}
_STAMP = {"github": "at", "coding": "ts"}  # the row's own time key, dropped with its choice


def _mapped_path(topic: str) -> Path:
    if topic == "github":
        from . import upstream  # routes and store only: never this module
        return upstream.path()
    if topic == "coding":  # cli.coding_mode's file, read here: cli imports this module
        return store.home() / "coding.json"
    return config_path()


def _settings_override(topic: str) -> tuple[bool, str] | None:
    """A choice the user made in a Settings row (MAPPED), read as their line: (asks, why). Posting
    to GitHub's only as written (missing, or its default `daily`, is no choice). None for none."""
    if topic not in MAPPED:
        return None
    label, key, said = MAPPED[topic]
    doc = store.read_json(_mapped_path(topic), None)
    m = doc.get(key) if isinstance(doc, dict) else None
    if m in said:
        ask, word = said[m]
        return ask, f"Settings › {label}: {word}"
    return None


def row_as_read(topic: str, value: str, text: str | None = None) -> str:
    """A MAPPED topic's Settings row value ``value`` as its gate reads it: the user's line in How
    you work wins where it says the opposite (never: the row's doesn't-ask value; always: its asking
    one), as asks() reads them, else ``value`` (#1758, 2026-12-04: updates_mode and coding_mode read
    the row first, so a line written past wb studio ask, by hand or in the page's editor, said
    "asks" while the gate didn't ask). What _write_through would write, read without writing."""
    mode = line_mode(topic, text)
    if topic not in MAPPED or mode == "default":
        return value
    want = mode == "always"
    said = MAPPED[topic][2]
    return value if value in said and said[value][0] == want else _THROUGH[topic][1 if want else 0]


def _write_through(topic: str, mode: str) -> str:
    """``topic``'s Settings row made to agree with its line (``mode``): never → doesn't ask, always
    → asks, default → the choice removed (the level decides). What changed, in Settings' words, or
    "" for nothing. Under the studio lock (studio.json is one of the files)."""
    if topic not in MAPPED:
        return ""
    label, key, said = MAPPED[topic]
    path = _mapped_path(topic)
    doc = store.read_json(path, {}) or {}
    doc = doc if isinstance(doc, dict) else {}
    was = doc.get(key)
    if mode == "default":
        if key not in doc:
            return ""
        doc.pop(key)
        doc.pop(_STAMP.get(topic, ""), None)
        if doc or topic == "updates":
            store.write_json(path, doc)
        else:
            path.unlink(missing_ok=True)
        return f"Settings › {label}: as Asking first says"
    want = mode == "always"
    if was in said and said[was][0] == want:
        return ""
    v = _THROUGH[topic][1 if want else 0]
    stamp = {_STAMP[topic]: store.now()} if topic in _STAMP else {}
    store.write_json(path, {**doc, key: v, **stamp})
    return f"Settings › {label}: {said[v][1]}"


def settle_line(topic: str, ask: bool) -> str:
    """After ``topic``'s Settings row was set (`wb upstream mode`, `wb coding`, `wb studio
    updates`), its line in How you work removed when it says the opposite, so the newer choice
    decides and the card never shows a line the gate ignores (#1720's review, 2026-12-03). The
    removal in one line ("Removed from How you work: …"), or "" for none."""
    if topic not in MAPPED:
        return ""
    with _lock():
        old = page_bytes()
        text = (old or b"").decode("utf-8", errors="replace")
        mode = line_mode(topic, text)
        if mode == "default" or (mode == "always") == ask:
            return ""
        _put_page(with_ask_line(text, topic, "default"))
    console.say("studio", "an Asking line removed from How you work: the newer Settings choice decides", topic=topic,
                was=mode, by=_by())
    return f"Removed from How you work: {mode} ask about {topic} (the newer Settings choice decides)"


def _level_why(topic: str, level: str) -> str:
    """The level's reason: "normal level", "normal level: decides"; at never a topic with no words
    of its own is NEVER_WHY ("never level: done and said in one line")."""
    note = TOPICS[topic][2].get(level) or (NEVER_WHY if level == "never" else "")
    return f"{level} level" + (f": {note}" if note else "")


def verdict(topic: str, usd: float | None = None, *, text: str | None = None,
            level: str | None = None) -> tuple[bool, str, str]:
    """asks()' verdict with how it asks: (ask, why, how), `how` one of every, once, branch, no
    (HOW)."""
    if topic not in TOPICS:
        raise KeyError(topic)
    hit = overrides(text).get(topic)
    if hit:
        note = f" ({hit['note']})" if hit["note"] else ""
        ask = hit["mode"] == "always"
        return ask, f"your line in How you work: {hit['mode']} ask{note}", "every" if ask else "no"
    if (got := _settings_override(topic)) is not None:
        return got[0], got[1], "every" if got[0] else "no"
    lv = ask_level() if level is None else level_of(level)  # an old name mapped, as the file's
    if lv is None:
        raise ValueError(f"{level!r}: {'|'.join(LEVELS)}")
    i = LEVELS.index(lv)
    level = lv
    ask = TOPICS[topic][1][i]
    why = _level_why(topic, level)
    how = HOW[topic][i] if topic in HOW else "every" if ask else "no"
    if topic == "spend" and not ask and (lim := limit()) is not None:
        if usd is not None and usd > lim:
            return True, f"over your paid limit, {money(lim)} a request", "every"
        why += f"; your paid limit asks over {money(lim)} a request"
    return ask, why, how


def asks(topic: str, usd: float | None = None, *, text: str | None = None, level: str | None = None) -> tuple[bool, str]:
    """Whether the driver asks the user before ``topic`` (TOPICS' keys), and why, in a few words
    (#1720): the user's line in How you work's Asking section wins either way, then a choice they
    made in a Settings row (MAPPED: set_ask writes it through, settle_line drops a line it
    contradicts, so the two agree), then the level's default. `spend` with ``usd``, a request's
    cost: the user's paid limit (`ask_paid_over_usd`) asks when it is crossed. A limit unset no
    longer means "ask before any paid call" (the nagcheck, 2026-12-03: the default asked before
    every paid call); only a number the user set is a limit, and it asks at every level, never
    included. KeyError for an unknown topic. Hard rules sit outside this and never move with the
    level (#1720: never is about questions to the user): an agent can't answer for the user at any
    level, the lane, a repo's local_only, the day cap, the one-shot approvals' anti-forgery."""
    ask, why, how = verdict(topic, usd, text=text, level=level)
    if console.verbose():
        # a gate's verdict: which of the four decided, never the reason's words (a line's note is
        # the user's own, quoted)
        by = ("the user's line" if why.startswith("your line") else "a Settings row" if why.startswith("Settings")
              else "the paid limit" if why.startswith("over your paid limit") else "the level")
        console.detail("studio", "ask verdict", topic=topic, ask="yes" if ask else "no", by=by, how=how, usd=usd)
    return ask, why


def ask_inputs() -> list[Path]:
    """Every file a verdict reads (#1720's review, 2026-12-03: a cache refreshed on studio.json and
    How you work alone missed a Settings change of Posting to GitHub): studio.json (the level, the
    limit, tool_updates), How you work, upstream.json, coding.json."""
    return [config_path(), page_path(), _mapped_path("github"), _mapped_path("coding")]


def asks_all(text: str | None = None) -> dict[str, dict]:
    """Every topic's verdict, TOPICS' order: {topic: {ask, why, how, before, line, about}}, `before`
    whether "asks before:" names it (asks, and not NOT_BEFORE), `line` the user's line's mode
    (never, always or default) and `about` what the topic covers: `wb studio asks --json`, the
    Studio view's card."""
    text = page()[0] if text is None else text
    level = ask_level()
    lines = overrides(text)
    out = {}
    for k, (about, _, _) in TOPICS.items():
        ask, why, how = verdict(k, text=text, level=level)
        out[k] = {"ask": ask, "why": why, "how": how, "before": ask and k not in NOT_BEFORE,
                  "line": (lines.get(k) or {}).get("mode", "default"), "about": about}
    return out


def asking_line(verdicts: dict[str, dict] | None = None) -> str:
    """`wb studio`'s line near its top: "Asking first: normal · asks before: github, delete, real-person"."""
    verdicts = asks_all() if verdicts is None else verdicts
    on = [k for k, v in verdicts.items() if v["before"]]
    return f"{LEVEL_LABEL}: {level_said()} · asks before: {', '.join(on) if on else 'nothing'}"


def _said_note(said: str | None) -> str:
    """A line's note: today's date and the user's words, quoted, one line, at most SAID_CHARS."""
    day = time.strftime("%Y-%m-%d")
    words = " ".join((said or "").split()).replace("(", "[").replace(")", "]")
    if len(words) > SAID_CHARS:
        words = words[:SAID_CHARS - 1].rstrip() + "…"
    return f'{day}: "{words}"' if words else day


def with_ask_line(text: str, topic: str, mode: str, note: str = "") -> str:
    """``text`` with ``topic``'s line in the Asking section set to ``mode`` (never, always; default
    removes it), every other line byte for byte (a CRLF page keeps its line ends): the section made
    at the end when there is none, and dropped, heading too, when its last line goes and nothing
    else is in it."""
    nl = "\r\n" if "\r\n" in text else "\n"
    cr = nl[:-1]
    lines = _split(text)
    sec = _section(lines)
    new = f"- {mode} ask: {topic}" + (f" ({note})" if note else "") if mode != "default" else None
    if sec is None:
        if new is None:
            return text
        body = text.rstrip("\r\n")
        return (body + nl + nl if body else "") + f"{ASKING_HEAD}{nl}{new}{nl}"
    head, end = sec
    inside = [x for x in lines[head + 1:end] if not ((r := parse_ask_line(x)) and r["key"] == topic)]
    if new is not None:
        last = max((i for i, x in enumerate(inside) if x.strip()), default=-1)
        inside.insert(last + 1, new + cr)
    if not any(x.strip() for x in inside):  # nothing left in it: no empty heading kept
        rest = lines[:head]
        if end == len(lines):  # the last section: the blank lines before it go too
            while rest and not rest[-1].strip():
                rest.pop()
        out_lines = rest + lines[end:]
    else:
        out_lines = lines[:head + 1] + inside + lines[end:]
    return "\n".join(out_lines) + "\n" if out_lines else ""


def _put_page(text: str) -> None:
    """How you work written as ``text``, or removed when nothing is left: back to "not written",
    never a 0-byte page write_page itself refuses (the core's review, 2026-12-03). Under the lock."""
    data = text.encode("utf-8")
    if len(data) > PAGE_MAX:
        raise ValueError(f"{len(data):,} bytes: How you work holds {PAGE_MAX:,} at most")
    if not text.strip():
        page_path().unlink(missing_ok=True)
    elif version_of(data) != version_of(page_bytes()):
        store.replace_bytes(page_path(), data)


def set_ask(topic: str, mode: str, said: str | None = None,
            base: str | None = None) -> tuple[str, str, str, bool]:
    """_set_ask, and its line in the operator's log, written past the studio lock: the topic, the
    mode and what it wrote through, the user's words as their size."""
    try:
        old, new, setting, became = _set_ask(topic, mode, said, base)
    except Clash as e:
        console.say("studio", "Asking line not written: How you work changed since the version the writer read",
                    topic=topic, base=(e.args[0] if e.args else "") or "not written",
                    now=(e.args[1] if len(e.args) > 1 else "") or "not written", by=_by())
        raise
    if old != new or setting or became:
        console.say("studio", "Asking line " + ("removed" if mode == "default" else "written"), topic=topic, mode=mode,
                    page="changed" if old != new else "as it was", through=setting or None,
                    custom="yes" if became else None, said=console.elide(said) if said else None,
                    by=_by())
    else:
        console.detail("studio", "Asking line unchanged", topic=topic, mode=mode, by=_by())
    return old, new, setting, became


def _set_ask(topic: str, mode: str, said: str | None = None,
             base: str | None = None) -> tuple[str, str, str, bool]:
    """Write ``topic``'s line (never, always) or remove it (default) in How you work's Asking
    section, nothing else on the page touched, and a MAPPED topic's Settings row through
    (_write_through): (old version, new version, what changed in Settings or "", whether Asking
    first became Custom), the versions equal when the page didn't change. A never or always line
    under a level switches to Custom from it, in the same write (#1747: the card's grayed switch,
    the driver's "don't ask me about X"); a default never does. ``base``, when given, is the version the writer read:
    Clash(base, now) when the page moved on, as write_page's. KeyError for an unknown topic,
    ValueError for a mode or a page past PAGE_MAX. Under the studio lock."""
    if topic not in TOPICS:
        raise KeyError(topic)
    if mode not in ASK_MODES:
        raise ValueError(f"{mode!r}: {'|'.join(ASK_MODES)}")
    with _lock():
        old = page_bytes()
        now = version_of(old)
        if base is not None and now != base:
            raise Clash(base, now)
        text = (old or b"").decode("utf-8", errors="replace")
        became = mode != "default" and not is_custom(text)
        if not (line_mode(topic, text) == mode == "default"):
            _put_page(with_ask_line(text, topic, mode, _said_note(said) if mode != "default" else ""))
        setting = _write_through(topic, mode)
        if mode != "default" and not custom_flag():
            doc = store.read_json(config_path(), {}) or {}
            doc = doc if isinstance(doc, dict) else {}
            store.write_json(config_path(), {**doc, "ask_custom": True})
        new = version_of(page_bytes())
    return now, new, setting, became


# --- How you work's Roles section (#1733) ---------------------------------------------------------
# The user's own word on their roles, which a learned change never reverses: `- role <name>: <its
# model>` (their "use X for sprites", or an undo that restored a role), `- no role: <name>` (an
# added role they undid or removed: never proposed again) and `- GPU busy: api|wait` (their "don't
# make me wait for the GPU" or "keep it local"). wb route writes them (--said, undo, remove, busy),
# each with its date and the user's words or where it was done; the only parsed lines of the
# section, the rest of it kept as written. A driver's whole-page write keeps them (_rules).
ROLES_HEAD = "## Roles"
ROLES_SECTION = re.compile(r"^##\s+roles\s*:?\s*$", re.I)
ROLE_LINE = re.compile(r"^\s*[-*]\s*(?:role\s+([a-z][a-z0-9-]{1,23})|(no)\s+role|(gpu)\s+busy)\s*:\s*(.*?)\s*$", re.I)
ROLE_KINDS = ("role", "no-role", "busy")
# a Roles line's note: the last parenthesis, opened by the date wb writes (_said_note, set_role_line),
# so a model said with its own parenthesis keeps it: `GPU (the router picks) (2026-12-04: …)` once
# read as `GPU`, and a role's line never matched what wb route writes for it (#1733's second review)
ROLE_NOTE = re.compile(r"^(.*?)\s*\((\d{4}-\d{2}-\d{2}[^()]*)\)$")


def parse_role_line(line: str) -> dict | None:
    """``line`` read as a Roles rule: {kind (role, no-role, busy), name (the role; "" for busy),
    value, note}, or None for a line that is no rule (kept as the user's text)."""
    m = ROLE_LINE.match(line)
    if not m:
        return None
    rest, note = m.group(4), ""
    if n := ROLE_NOTE.match(rest):
        rest, note = n.group(1), n.group(2).strip()
    rest = rest.strip()
    if m.group(1):
        return {"kind": "role", "name": m.group(1).lower(), "value": rest, "note": note}
    if m.group(2):
        name = rest.lower().rstrip(".,;:!?")
        return {"kind": "no-role", "name": name, "value": name, "note": note} if name else None
    word = rest.lower().split(" ", 1)[0].rstrip(".,;:!?") if rest else ""
    return {"kind": "busy", "name": "", "value": word if word in ("api", "wait") else rest, "note": note}


def _role_rules(text: str) -> list[dict]:
    lines = _split(text)
    sec = _section(lines, ROLES_SECTION)
    return [r for x in (lines[sec[0] + 1:sec[1]] if sec else []) if (r := parse_role_line(x))]


def role_lines(text: str | None = None) -> dict:
    """How you work's Roles section as wb reads it: {roles: {name: what the user set}, no_role: the
    role names they said no to, busy: "api", "wait" or None, notes: {(kind, name): note}}, a later
    line for the same role winning."""
    text = page()[0] if text is None else text
    out: dict = {"roles": {}, "no_role": set(), "busy": None, "notes": {}}
    for r in _role_rules(text):
        if r["kind"] == "role":
            out["roles"][r["name"]] = r["value"]
            out["no_role"].discard(r["name"])
        elif r["kind"] == "no-role":
            out["no_role"].add(r["name"])
            out["roles"].pop(r["name"], None)
        else:
            out["busy"] = r["value"] if r["value"] in ("api", "wait") else None
        out["notes"][(r["kind"], r["name"])] = r["note"]
    return out


def with_role_line(text: str, kind: str, name: str, value: str | None, note: str = "") -> str:
    """``text`` with the Roles section's line for ``kind`` and ``name`` set (``value``; None removes
    it), every other line byte for byte: a `role <name>` line replaces a `no role: <name>` one and
    the other way round (the newer word decides). The section is made at the end when there is
    none, and dropped, heading too, when its last line goes and nothing else is in it."""
    if kind not in ROLE_KINDS:
        raise ValueError(f"{kind!r}: {'|'.join(ROLE_KINDS)}")
    nl = "\r\n" if "\r\n" in text else "\n"
    cr = nl[:-1]
    lines = _split(text)
    sec = _section(lines, ROLES_SECTION)
    said = f" ({note})" if note else ""
    new = None if value is None else (f"- role {name}: {value}{said}" if kind == "role" else
                                      f"- no role: {name}{said}" if kind == "no-role" else f"- GPU busy: {value}{said}")

    def same(x: str) -> bool:
        r = parse_role_line(x)
        if not r:
            return False
        if kind == "busy":
            return r["kind"] == "busy"
        return r["kind"] in ("role", "no-role") and r["name"] == name
    if sec is None:
        if new is None:
            return text
        body = text.rstrip("\r\n")
        return (body + nl + nl if body else "") + f"{ROLES_HEAD}{nl}{new}{nl}"
    head, end = sec
    inside = [x for x in lines[head + 1:end] if not same(x)]
    if new is not None:
        last = max((i for i, x in enumerate(inside) if x.strip()), default=-1)
        inside.insert(last + 1, new + cr)
    if not any(x.strip() for x in inside):
        rest = lines[:head]
        if end == len(lines):
            while rest and not rest[-1].strip():
                rest.pop()
        out_lines = rest + lines[end:]
    else:
        out_lines = lines[:head + 1] + inside + lines[end:]
    return "\n".join(out_lines) + "\n" if out_lines else ""


def set_role_line(kind: str, name: str, value: str | None, said: str | None = None, where: str = "") -> str:
    """Write (or with ``value`` None remove) a Roles line in How you work, nothing else on the page
    touched, under the studio lock. Its note is today's date and the user's words (``said``,
    quoted, at most SAID_CHARS), else where it was done (``where``: `undone in Settings`). The line
    as written, without its note ("" when it was removed or nothing changed)."""
    note = _said_note(said) if (said or "").strip() else (f"{time.strftime('%Y-%m-%d')}: {where}" if where else
                                                          time.strftime('%Y-%m-%d'))
    with _lock():
        old = page_bytes()
        text = (old or b"").decode("utf-8", errors="replace")
        new = with_role_line(text, kind, name, value, note if value is not None else "")
        if new == text:
            return ""
        _put_page(new)
    # the role's name and what was done: never the note (the user's words) nor the model it names
    console.say("studio", "a Roles line " + ("removed from" if value is None else "written in") + " How you work",
                kind=kind, role=name or None, by=_by())
    if value is None:
        return ""
    return f"role {name}: {value}" if kind == "role" else f"no role: {name}" if kind == "no-role" else f"GPU busy: {value}"


def view_texts(driver: str = "any") -> dict:
    """The Studio view's fixed sentences: its opening line and the precedence footer."""
    return {"intro": story.text("studio.intro", driver), "precedence": story.text("studio.precedence", driver)}


# --- the driver's notes ---------------------------------------------------------------------------

def notes() -> list[dict]:
    """The notes, oldest first: [{id, ts, text}]."""
    doc = store.read_json(notes_path(), {}) or {}
    rows = doc.get("notes") if isinstance(doc, dict) else None
    return [r for r in rows or [] if isinstance(r, dict) and isinstance(r.get("id"), str)
            and isinstance(r.get("text"), str) and isinstance(r.get("ts"), (int, float))]


def _write_notes(rows: list[dict]) -> None:
    store.write_json(notes_path(), {"v": 1, "notes": rows})


DECLINED = "declined:"  # a declined offer's line: `declined: <offer>, <MM-DD>`, kept in wb notes (#1751)


def is_declined(text: str) -> bool:
    return text.strip().lower().startswith(DECLINED)


def move_declined() -> int:
    """Declined offers kept in one store (#1751, the owner-approved Studio vs Settings review,
    2026-12-04): a `declined:` note here (where creative.md once had the driver write them) moved
    to wb notes (notes.md, handed to every workbench-mode session, with Asking's other `offers`
    answers; wb studio and wb scout print the declined ones: declined_line), each
    line kept, past wb notes' cap too. notes.md is written first, so a crash between the two writes
    leaves a line in both, moved the next time, never in neither. The number moved; nothing written
    when there is none."""
    if not notes_path().exists():
        return 0
    with _lock():
        rows = notes()
        moving = [r for r in rows if is_declined(r["text"])]
        if not moving:
            return 0
        from .cli import keep_notes
        keep_notes([r["text"] for r in moving])
        _write_notes([r for r in rows if not is_declined(r["text"])])
    console.say("studio", "declined offers moved from the studio's notes to wb notes", moved=len(moving))
    return len(moving)


def declined() -> list[str]:
    """The declined offers kept in wb notes (#1751), in their order."""
    from .cli import _notes
    return [n for n in _notes() if is_declined(n)]


def declined_line(rows: list[str] | None = None) -> str | None:
    """The declined offers in one line, for `wb studio` and `wb studio learned` (#1751's review,
    2026-12-04): before the move they were among the driver's notes these print, and wb notes reach
    only workbench-mode sessions, so a session in another mode that reads the studio still sees
    them and doesn't make one again. None when there is none."""
    rows = declined() if rows is None else rows
    return f"Declined offers (never made again; wb notes): {'; '.join(rows)[:300]}" if rows else None


def learn(text: str) -> tuple[dict, bool]:
    """Add a note: (the note, whether it is new). One already there word for word is kept as it
    was. ValueError for an empty one, one over NOTE_CHARS or a declined offer (wb notes' to keep,
    #1751: cmd_studio hands it there). The 31st drops the oldest."""
    text = " ".join(text.split())
    if not text:
        raise ValueError('wb studio learn "<a tool fact that changes a future choice>"')
    if is_declined(text):
        raise ValueError('a declined offer goes to wb notes add "declined: <offer>, <MM-DD>", with the other answers to offers')
    if len(text) > NOTE_CHARS:
        raise ValueError(f"{len(text)} characters (at most {NOTE_CHARS}): one fact, in a sentence")
    with _lock():
        rows = notes()
        for r in rows:
            if r["text"] == text:
                return r, False
        ts = store.now()
        ids = {r["id"] for r in rows}
        n = 0
        while (nid := hashlib.sha256(f"{text}{ts}{n or ''}".encode()).hexdigest()[:6]) in ids:
            n += 1  # two notes can't share an id: a Drop names one
        note = {"id": nid, "ts": ts, "text": text}
        rows = (rows + [note])[-NOTES_MAX:]
        _write_notes(rows)
    console.say("studio", "a note kept", id=nid, size=console.size(text), notes=len(rows), by=_by())
    return note, True


def drop(which: str) -> dict:
    """Drop a note by its id, or by its number in `wb studio learned` (1 the newest). ValueError
    for neither."""
    with _lock():
        rows = notes()
        newest = list(reversed(rows))
        hit = next((r for r in rows if r["id"] == which.lower()), None)
        if hit is None and which.isdigit() and 1 <= int(which) <= len(newest):
            hit = newest[int(which) - 1]
        if hit is None:
            raise ValueError(f"no note {which!r}: wb studio learned lists them" if rows else "no notes yet")
        _write_notes([r for r in rows if r is not hit])
    console.say("studio", "a note dropped", id=hit.get("id"), notes=len(rows) - 1, by=_by())
    return hit


def day(ts: float) -> str:
    lt = time.localtime(ts)
    return f"{time.strftime('%b', lt)} {lt.tm_mday}"


def note_lines(rows: list[dict], n: int | None = None) -> list[str]:
    """`<id> <Mon D> <text>`, newest first, the newest ``n``."""
    newest = list(reversed(rows))[:n]
    return [f"{r['id']} {day(r['ts'])} {r['text']}" for r in newest]


# --- How Claude will choose ----------------------------------------------------------------------

def check_choose(lines: list[str]) -> list[str]:
    """The lines as given, stripped; ValueError naming the first that breaks a rule."""
    out = [" ".join(x.split()) for x in lines]
    if len(out) > CHOOSE_MAX:
        raise ValueError(f"{len(out)} lines: How Claude will choose holds {CHOOSE_MAX} at most")
    for x in out:
        if len(x) > CHOOSE_CHARS:
            raise ValueError(f"{x!r}: {len(x)} characters, at most {CHOOSE_CHARS}")
        if not CHOOSE_TAG.search(x):
            raise ValueError(f"{x!r}: end it with where it comes from: (your page), (your limit), (found), "
                             "(note <id>), (recipe) or (default)")
    return out


def choose(lines: list[str]) -> dict:
    """Replace found.json's How Claude will choose. RuntimeError with no found.json yet."""
    out = check_choose(lines)
    with _lock():
        doc = read_found()
        if doc is None:
            raise RuntimeError("nothing found yet: run wb studio first, then wb studio choose")
        doc.update(choose=out, choose_ts=store.now())
        store.write_json(found_path(), doc)
    console.say("studio", "how the driver will choose, written", lines=len(out), by=_by())
    return doc


def read_found() -> dict | None:
    doc = store.read_json(found_path(), None)
    return doc if isinstance(doc, dict) and doc.get("v") == 1 else None


# --- discovery -------------------------------------------------------------------------------------

def tokens(name: str) -> frozenset[str]:
    """A name's tokens for pairing: lowercase, split on anything not a letter or digit, without
    the words that say nothing of which tool (STOP)."""
    return frozenset(t for t in re.split(r"[^a-z0-9]+", name.lower()) if t and t not in STOP)


# Words that name a kind of thing, not a tool: a name made only of them pairs only exactly. The
# owner's `sfx` server (a jsfxr wrapper) read as Workbench's moss-sfx generator, connected (the
# live trial, 2026-12-03)
KIND_WORDS = frozenset({"sfx", "sound", "sounds", "audio", "music", "voice", "speech", "tts", "image", "images",
                        "picture", "pictures", "photo", "video", "videos", "3d", "2d", "art", "sprite", "sprites",
                        "texture", "textures", "model", "models", "pixel", "paint", "draw", "game", "level", "map"})


# A how-to's description's kind words, by the group they point to: a service's how-to (below) is
# listed where its description says it makes things. `model` is left out: a service's "model" is
# an AI model, not a 3D one (2026-12-04)
KIND_GROUP = {**dict.fromkeys(("image", "images", "picture", "pictures", "photo", "art", "sprite", "sprites",
                               "texture", "textures", "pixel", "paint", "draw", "2d"), "pictures"),
              "3d": "3d",
              **dict.fromkeys(("sfx", "sound", "sounds", "audio", "music", "voice", "speech", "tts"), "sound"),
              **dict.fromkeys(("video", "videos"), "video")}
# A how-to that pairs with no tool here but names an API key's variable is a paid service the
# driver reaches through that skill alone (the owner's media API skill was only "Other how-tos: 1",
# 2026-12-04). The variable's name only: its value is never stored or printed (only checked for
# being non-empty)
def _skipped(what: str, e, at=None) -> None:
    """A probe the look passed over (the module's rule: one that fails is skipped, the look never
    stops on it), in the operator's log at verbose: what it was, where, and why."""
    if console.verbose():
        from .patches import err_said  # never the words of an exception that quotes a URL (a server's, its userinfo in it)
        console.detail("studio", "a probe was skipped", what=what, at=console.where(at) or None, err=err_said(e))


API_KEY_VAR = re.compile(r"\b[A-Z][A-Z0-9_]*_API_KEY\b")
SERVICE_READ = 64 * 1024  # bytes of a SKILL.md read for its key and description


def service_of(skill_md: Path) -> dict | None:
    """A how-to's service: {"group", "key", "key_set"} when its SKILL.md (the first SERVICE_READ
    bytes) names a `*_API_KEY` variable, else None. Whether the variable is set here or in the
    user's login shell (services.key_value: the web app's server reads no shell startup file,
    2026-12-04), never its value. Of several, its own (`_own_key`)."""
    try:
        with open(skill_md, "rb") as f:
            text = f.read(SERVICE_READ).decode("utf-8", "replace").lstrip("\ufeff")
    except OSError as e:
        _skipped("a how-to's SKILL.md", e, skill_md)
        return None
    names = API_KEY_VAR.findall(text)
    if not names:
        return None
    key = _own_key(skill_md.parent.name, names)
    # the front matter's description, its folded lines too (`description: >`)
    fm = re.match(r"---\r?\n(.*?)\r?\n---", text, re.S)
    d = re.search(r"^description:(.*(?:\n[ \t].*)*)", fm.group(1), re.M) if fm else None
    desc = d.group(1) if d else ""
    group = next((KIND_GROUP[w] for w in re.split(r"[^a-z0-9]+", desc.lower()) if w in KIND_GROUP), "other")
    from . import services
    return {"group": group, "key": key, "key_set": bool(services.key_value(key))}


def _own_key(skill: str, names: list[str]) -> str:
    """The skill's own key of the `*_API_KEY` names its SKILL.md gives: one whose prefix shares a
    word with the skill's folder name (kind words aside), else the most named, else the first.
    "Unlike OPENAI_API_KEY, set SVC_API_KEY" read as OpenAI's key (the review, 2026-12-04)."""
    own = tokens(skill) - KIND_WORDS
    flat = re.sub(r"[^a-z0-9]", "", skill.lower())

    def rank(k: str) -> tuple:
        pre = k[:-len("_API_KEY")]
        mine = bool(tokens(pre) & own) or re.sub(r"[^a-z0-9]", "", pre.lower()) == flat
        return (not mine, -names.count(k), names.index(k))
    return min(dict.fromkeys(names), key=rank)


def pairs(a: frozenset, b: frozenset) -> bool:
    """Whether two names are one tool's: one's tokens all among the other's (`krita-mcp` and
    Krita; `godot` and Godot Engine), never a guess on a part of a word, and never on kind words
    alone (`sfx` and moss-sfx: KIND_WORDS)."""
    if not a or not b:
        return False
    if a == b:
        return True
    small = a if a <= b else b if b <= a else None
    return small is not None and bool(small - KIND_WORDS)


def _page_names(page_text: str, name: str, extra: tuple[str, ...] = ()) -> bool:
    """Whether the page names an app: its name, or its desktop id's last part, as a whole word."""
    low = page_text.lower()
    for n in (name, *extra):
        n = n.strip().lower()
        if len(n) >= 3 and re.search(rf"(?<![a-z0-9]){re.escape(n)}(?![a-z0-9])", low):
            return True
    return False


def _desktop_group(cats: set[str]) -> str | None:
    """A desktop entry's group by its Categories: AudioVideo with Audio is sound, alone video."""
    for group, names in CATEGORIES:
        if cats & names:
            return group
    return None


def desktop_dirs() -> list[Path]:
    """Where desktop entries are, most important first (the XDG base directories, Flatpak's
    exports among them, which a Flatpak install adds to XDG_DATA_DIRS only in a new session)."""
    home = Path.home()
    data_home = Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share")
    system = (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":")
    dirs = [data_home, *(Path(d) for d in system if d),
            data_home / "flatpak" / "exports" / "share", Path("/var/lib/flatpak/exports/share")]
    return list(dict.fromkeys(d / "applications" for d in dirs))


def desktop_apps(dirs: list[Path], page_text: str = "") -> list[dict]:
    """Apps from desktop entries: [{name, group}], one each by name, shown ones only (NoDisplay,
    Hidden skipped). A desktop id found first wins, as the XDG spec says."""
    seen_ids: set[str] = set()
    out: dict[str, dict] = {}
    for d in dirs:
        try:
            files = [p for p in d.rglob("*.desktop") if len(p.relative_to(d).parts) <= 2]
        except OSError as e:
            _skipped("a folder of desktop entries", e, d)
            continue
        for f in sorted(files):
            fid = "-".join(f.relative_to(d).parts)
            if fid in seen_ids:
                continue
            seen_ids.add(fid)
            entry = _desktop_entry(f)
            if not entry or entry.get("type", "Application") != "Application":
                continue
            if entry.get("nodisplay", "").lower() == "true" or entry.get("hidden", "").lower() == "true":
                continue
            name = entry.get("name", "").strip()
            if not name or name.lower() in out:
                continue
            cats = {c for c in entry.get("categories", "").split(";") if c}
            group = _desktop_group(cats)
            last = f.stem.rsplit(".", 1)[-1]
            named = _page_names(page_text, name, (last,))
            if group is None:
                if not named:
                    continue
                group = "other"
            makes = named or bool(cats & EDITS) or (bool(cats & MAKES) and not cats & JUST_SHOWS)
            out[name.lower()] = {"name": name, "group": group, "makes": makes,
                                 "exec": exec_argv(entry.get("exec", "")), "desktop": str(f)}
    return list(out.values())


FIELD_CODES = frozenset({"%f", "%F", "%u", "%U", "%d", "%D", "%n", "%N", "%i", "%c", "%k", "%v", "%m"})


def exec_argv(line: str) -> list[str]:
    """A desktop entry's Exec as the command it starts: `env` and its `VAR=x` (and `-u VAR`)
    skipped, the field codes (%f, %U …) dropped, `%%` a percent sign. For `wb upstream outdated`,
    which asks who installed the app (the owner, 2026-12-03: "if the apps were just found plain
    on the normal path … if homebrew installed it or if pacman or apt had installed it"); nothing
    here runs it."""
    try:
        argv = shlex.split(line)
    except ValueError:
        argv = line.split()
    argv = [x.replace("%%", "%") for x in argv if x not in FIELD_CODES]
    while argv and os.path.basename(argv[0]) == "env":
        argv = argv[1:]
        while argv and (re.match(r"[A-Za-z_]\w*=", argv[0]) or argv[0].startswith("-")):
            argv = argv[2:] if argv[0] in ("-u", "--unset", "-C", "--chdir") else argv[1:]
    return argv


def _desktop_entry(f: Path) -> dict | None:
    """The [Desktop Entry] group's unlocalized keys, lowercased: a hand-made file that doesn't
    parse is skipped."""
    try:
        text = f.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        _skipped("a desktop entry", e, f)
        return None
    out, inside = {}, False
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("["):
            if inside:
                break
            inside = line == "[Desktop Entry]"
            continue
        if inside and "=" in line and not line.startswith("#"):
            k, _, v = line.partition("=")
            k = k.strip()
            if "[" not in k:
                out.setdefault(k.lower(), v.strip())
    return out if inside or out else None


def mac_roots() -> list[Path]:
    return [Path("/Applications"), Path.home() / "Applications"]


def mac_apps(roots: list[Path], page_text: str = "") -> list[dict]:
    """Apps from macOS bundles: *.app one level down and one more (a vendor's folder), grouped by
    Info.plist's LSApplicationCategoryType; uncategorized ones only when the page names them."""
    out: dict[str, dict] = {}
    for root in roots:
        try:
            bundles = [*root.glob("*.app"), *root.glob("*/*.app")]
        except OSError as e:
            _skipped("a folder of app bundles", e, root)
            continue
        for b in sorted(bundles):
            try:
                with open(b / "Contents" / "Info.plist", "rb") as fh:
                    info = plistlib.load(fh)
            except (OSError, plistlib.InvalidFileException, ValueError) as e:
                _skipped("an app bundle's Info.plist", e, b)
                continue
            if not isinstance(info, dict):
                continue
            name = str(info.get("CFBundleDisplayName") or info.get("CFBundleName") or b.stem).strip()
            if not name or name in out:
                continue
            group = MAC_CATEGORIES.get(str(info.get("LSApplicationCategoryType") or ""))
            if group is None:
                if not _page_names(page_text, name, (b.stem,)):
                    continue
                group = "other"
            # what `wb upstream outdated` reads of a bundle: its version, a Sparkle feed (the app's
            # own updater), an App Store receipt (the owner, 2026-12-03). The marketing version and
            # the build number apart: a feed may carry either, and Sparkle compares like with like
            # (the review of 2026-12-03: 2.3.1 against a feed's build 1234 read as an update daily)
            out[name] = {"name": name, "group": group, "bundle": str(b),
                         "version": str(info.get("CFBundleShortVersionString") or ""),
                         "build": str(info.get("CFBundleVersion") or ""),
                         "feed": str(info.get("SUFeedURL") or ""),
                         "store": (b / "Contents" / "_MASReceipt" / "receipt").is_file()}
    return list(out.values())


def apps(page_text: str = "") -> list[dict]:
    try:
        if sys.platform == "darwin":
            return mac_apps(mac_roots(), page_text)
        return desktop_apps(desktop_dirs(), page_text)
    except (OSError, ValueError) as e:
        _skipped("the apps", e)
        return []


def named_commands(page_text: str) -> list[str]:
    """The words the page names in backticks that look like commands, in order, once each."""
    return list(dict.fromkeys(m.group(1) for m in NAMED.finditer(page_text)))


def _remote(entry: dict) -> tuple[bool, str]:
    """(online, host) of a connected server's entry: a url one whose host is off this machine and
    its network. A local (stdio) server, or one on localhost or the LAN, isn't online."""
    url = entry.get("url") or entry.get("serverUrl") or ""
    if not isinstance(url, str) or not url:
        return False, ""
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False, ""
    if not host or host == "localhost" or host.endswith(LAN_SUFFIXES) or ("." not in host and ":" not in host):
        return False, ""
    try:
        if not ipaddress.ip_address(host).is_global:
            return False, ""
    except ValueError:
        pass
    return True, host


def _ancestors(cwd: Path) -> list[Path]:
    return [cwd, *cwd.parents]


def claude_config() -> Path:
    """Claude Code's own config, where its user and project servers are."""
    cfg_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(cfg_dir) / ".claude.json" if cfg_dir else Path.home() / ".claude.json"


def claude_servers(cwd: Path) -> dict[str, dict]:
    """Claude Code's connected servers for this directory, by name: the user's (.claude.json's
    mcpServers), this project's (its projects[<dir or an ancestor>]) and the project's .mcp.json
    found walking up. Names and where they connect only: never a command, env or header."""
    out: dict[str, dict] = {}
    doc = _json_file(claude_config())
    blocks = [doc.get("mcpServers")]
    projects = doc.get("projects") if isinstance(doc.get("projects"), dict) else {}
    for d in _ancestors(cwd):
        row = projects.get(str(d))
        if isinstance(row, dict):
            blocks.append(row.get("mcpServers"))
            break
    for d in _ancestors(cwd):
        if (d / ".mcp.json").is_file():
            blocks.append(_json_file(d / ".mcp.json").get("mcpServers"))
            break
        if (d / ".git").exists() or d == Path.home():
            break
    for block in blocks:
        for name, entry in (block or {}).items() if isinstance(block, dict) else ():
            out[str(name)] = entry if isinstance(entry, dict) else {}
    return out


def opencode_servers() -> dict[str, dict]:
    """OpenCode's connected servers by name, as wb reads them for agents (context.
    users_mcp_servers: 2.x's mcp.servers over 1.x's mcp), but one turned off (`"enabled": false`);
    a config that doesn't parse gives none (wb doctor says so)."""
    from . import context
    try:
        found = context.users_mcp_servers()
    except (RuntimeError, OSError) as e:
        _skipped("OpenCode's connected servers", e)
        return {}
    return {str(n): e for n, e in found.items() if isinstance(e, dict) and e.get("enabled") is not False}


def drivers_here() -> set[str]:
    """The drivers this machine has, as `only_in` names them: Claude Code with its config file,
    OpenCode with a config file or `opencode` on PATH, and whichever is looking."""
    from . import models
    have = {"Claude Code"} if who() == "Claude" else {"OpenCode"} if who() == "OpenCode" else set()
    try:
        if claude_config().is_file():
            have.add("Claude Code")
    except OSError as e:
        _skipped("whether Claude Code is here", e)
    try:
        if shutil.which("opencode") or any(p.is_file() for p in models.opencode_config_files()):
            have.add("OpenCode")
    except (OSError, RuntimeError, ValueError) as e:
        _skipped("whether OpenCode is here", e)
    return have


def _json_file(f: Path) -> dict:
    try:
        doc = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        if not isinstance(e, FileNotFoundError):  # no such file is no failure: most have none
            _skipped("a driver's config file", e, f)
        return {}
    return doc if isinstance(doc, dict) else {}


def howto_names(cwd: Path) -> list[str]:
    """How-to (skill) names: Claude Code's (its skills directory), OpenCode's (context.
    opencode_skills) and this project's (context.PROJECT_SKILL_DIRS, walking up to the repo's
    root). Names only."""
    return list(howto_dirs(cwd))


def howto_dirs(cwd: Path) -> dict[str, tuple[Path, Path]]:
    """howto_names' skills with where each is: {name: (its folder as listed, the folder it was
    listed in)}, the first place a name is found winning. `wb upstream outdated` reads it: the
    tools to keep up to date are the ones this look finds, never a second finder."""
    from . import context
    found: list[tuple[str, Path, Path]] = []
    root = context.claude_home() / "skills"
    try:
        found += [(p.parent.name, p.parent, root) for p in sorted(root.glob("*/SKILL.md"), key=lambda p: p.parent.name)]
    except OSError as e:
        _skipped("Claude Code's how-tos", e, root)
    try:
        oc = context.opencode_skills()
        found += [(n, Path(oc[n]), Path(oc[n]).parent) for n in sorted(oc)]
    except (OSError, RuntimeError) as e:
        _skipped("OpenCode's how-tos", e)
    for d in _ancestors(cwd):
        for sub in context.PROJECT_SKILL_DIRS:
            try:
                found += [(p.parent.name, p.parent, d / sub)
                          for p in sorted((d / sub).glob("*/SKILL.md"), key=lambda p: p.parent.name)]
            except OSError as e:
                _skipped("a project's how-tos", e, d / sub)
        if (d / ".git").exists() or d == Path.home():
            break
    out: dict[str, tuple[Path, Path]] = {}
    for name, where, listed_in in found:
        out.setdefault(name, (where, listed_in))
    return out


def engines() -> list[dict]:
    """wb's own generators: each engine of wb image|audio|video as an item, and a generator role's
    engine that no config lists any more (missing). The user's own engine files only (mod.engines):
    an online service's models are its item's (service_items), never one item each."""
    from . import audio, images, media, routes, services, videos
    out: dict[str, dict] = {}
    for kind, mod, group in (("image", images, "pictures"), ("audio", audio, "sound"), ("video", videos, "video")):
        try:
            have = mod.engines()
        except (RuntimeError, OSError, ValueError) as e:
            _skipped(f"the {kind} engines", e)
            continue
        for name, e in have.items():
            host = media.online(e) if isinstance(e, dict) else ""
            item = {"name": name, "group": group, "how": ["generator"], "kind": kind}
            if host:
                item["online"] = True
                if host != "a service online":
                    item["files_to"] = host
            if isinstance(e, dict) and isinstance(e.get("paid"), bool):
                item["paid"] = e["paid"]
            out.setdefault(name, item)
    try:
        roles = routes.all_roles()
        doc = routes.read()
    except (routes.RoutesError, OSError) as e:
        _skipped("the roles' generators", e)
        roles, doc = [], {}
    have_svc = services.load()[0]
    for role in roles:
        g = routes.generator_of(role, doc)
        if g and "/" in g[1] and g[1].partition("/")[0] in have_svc:
            continue  # a service's model: its service's item marks it (service_items)
        if g and g[1] not in out:
            out[g[1]] = {"name": g[1], "group": {"image": "pictures", "audio": "sound"}.get(g[0], "video"),
                         "how": ["generator"], "missing": True}
    return list(out.values())


def service_items() -> list[dict]:
    """Each online service of services.json (services.py, 2026-12-04) as an item of the "services"
    group: `engine` true (its models are engines), its `label`, `key` and `key_set` (never the
    value), `models` (how many of each kind its cached list has), `makes` (the groups those kinds
    are), `used` (each role whose generator is one of its models: {role, kind, model, listed}) and
    `error` (its last refresh's line, the key never in it), `listed` (its models command has
    succeeded once)."""
    from . import routes, services
    have, _ = services.load()
    if not have:
        return []
    rows = services.read_cache()["services"]
    used: dict[str, list] = {}
    try:
        doc = routes.read()
        roles = routes.all_roles()
    except (routes.RoutesError, OSError) as e:
        _skipped("the roles that use a service", e)
        doc, roles = {}, []
    for role in roles:
        g = routes.generator_of(role, doc)
        if g and "/" in g[1]:
            svc, _, mid = g[1].partition("/")
            used.setdefault(svc, []).append({"role": role, "kind": g[0], "model": mid})
    out = []
    for name, e in have.items():
        row = rows.get(name) or {}
        listed = {m.get("id") for m in row.get("models") or [] if isinstance(m, dict)}
        by = services.counts(row.get("models") or [])
        it = _item(name, "services", ["service"], engine=True, online=True, paid=True, models=by,
                   makes=[KIND_MAKES[k] for k in by])
        if e.get("label") and e["label"] != name:
            it["label"] = e["label"]
        if e.get("key"):
            it.update(key=e["key"], key_set=services.key_set(e))
        if used.get(name):
            it["used"] = [{**u, "listed": u["model"] in listed} for u in used[name]]
        if row.get("error"):
            it["error"] = row["error"]
        # never listed (a key this shell lacks is never refreshed in the background, services._stale):
        # said on the row, not only by wb services (the review, 2026-12-04)
        it["listed"] = bool(row.get("ok_ts"))
        out.append(it)
    return out


def sees_images() -> bool | None:
    """Whether the driver running this can look at a picture: Claude Code's can; an OpenCode
    driver's by its model (models.takes_images); None when nothing says (a terminal, a model wb
    doesn't know). A text-only driver that opens an image breaks its session."""
    kind = store.caller_kind()
    if kind == "claude":
        return True
    if kind != "opencode":
        return None
    from . import driver, models
    try:
        row = driver.session_row(store.opencode_session())
        mid = row.get("model") or ""
        # the cached catalog only, and a local Ollama asked for 1 s at most: driver._model's
        # uncached read could start OpenCode for up to CATALOG_TIMEOUT, and takes_images' default
        # waits 5 s, past the look's 2 s (the PR A review, 2026-12-02)
        m = models.lookup(mid, cached=True) if mid else None
        return models.takes_images(m, timeout=1) if m is not None else None
    except Exception as e:  # a probe never stops the look
        _skipped("whether the driver's model takes images", e)
        return None


def find_recipe(cwd: Path) -> Path | None:
    """The project's recipe, `.workbench/recipe.md`, found walking up from ``cwd``."""
    for d in _ancestors(cwd):
        f = d / ".workbench" / "recipe.md"
        if f.is_file():
            return f
    return None


def _item(name: str, group: str, how: list[str], **more) -> dict:
    return {"name": name, "group": group, "how": list(how), **more}


def _join(item: dict, how: str, extra: dict) -> None:
    if item.get("missing") and not item["how"]:
        item.pop("missing")  # a name How you work gave, found after all (a how-to, a server)
    if how not in item["how"]:
        item["how"].append(how)
    for k, v in extra.items():
        item.setdefault(k, v)


def discover(cwd: Path | None = None, page_text: str | None = None, before: dict | None = None) -> dict:
    """Look: found.json's document (without `choose`, which the caller carries over)."""
    cwd = Path(os.getcwd() if cwd is None else cwd)
    text = page()[0] if page_text is None else page_text
    items: list[dict] = []
    by_tokens: list[tuple[frozenset, dict]] = []

    def pair(name: str) -> dict | None:
        t = tokens(name)
        exact = next((it for tk, it in by_tokens if tk == t and t), None)
        # an engine is the user's own entry, named as they like: a how-to or a server joins it on its
        # exact name only. On a shared word a service's how-to merged into an engine running another
        # maker's model on it (the owner, 2026-12-04: "vidlab-grok … its two different companies").
        # An online service (services.json) likewise: its how-to joins it by its exact name only
        return exact or next((it for tk, it in by_tokens if pairs(t, tk) and it["how"] != ["generator"]
                              and it["group"] != "services"), None)

    def add(it: dict) -> dict:
        items.append(it)
        by_tokens.append((tokens(it["name"]), it))
        return it

    found_apps = apps(text)
    for a in found_apps:
        it = add(_item(a["name"], a["group"], ["app"]))
        if not a.get("makes", True):
            it["_shows_only"] = True  # dropped below unless a connection, how-to or command joins it
    commands = 0
    for name, group in COMMANDS.items():
        if shutil.which(name):
            commands += 1
            add(_item(name, group, ["command"]))
    for name in named_commands(text):
        if name in COMMANDS:
            continue
        exe = shutil.which(name)
        hit = pair(name)
        if exe:
            commands += 1
            if hit:
                _join(hit, "command", {})
            elif not any(it["name"] == name for it in items):
                add(_item(name, "other", ["command"]))
        elif "." not in name and not hit:
            add(_item(name, "other", [], missing=True))
    for e in engines():
        hit = next((it for it in items if it["name"] == e["name"]), None)
        if hit:
            _join(hit, "generator", {k: v for k, v in e.items() if k not in ("name", "group", "how", "kind")})
        else:
            add({k: v for k, v in e.items() if k != "kind"})
    for it in service_items():  # its own group, after the local tools: never joined to one
        add(it)
    claude = claude_servers(cwd)
    opencode = opencode_servers()
    # A name one driver lacks is `only_in` the other whenever both drivers are here, servers or
    # none: gated on both having servers, every Claude Code server was listed as OpenCode's to use
    # when OpenCode had none of its own (the PR A review, 2026-12-02). One driver alone marks none.
    both = drivers_here() >= {"Claude Code", "OpenCode"}
    for name in dict.fromkeys([*claude, *opencode]):
        entry = claude.get(name) or opencode.get(name) or {}
        online, host = _remote(entry)
        extra: dict = {}
        if online:
            extra.update(online=True, files_to=host)
        if both and (name in claude) != (name in opencode):
            extra["only_in"] = "Claude Code" if name in claude else "OpenCode"
        hit = pair(name)
        if hit:
            if "connected" in hit["how"] and hit.get("only_in") != extra.get("only_in"):
                hit.pop("only_in", None)  # one driver's server and the other's, each for this tool: both have it
                extra.pop("only_in", None)
            _join(hit, "connected", extra)
        else:
            add(_item(name, "other", ["connected"], **extra))
    howtos = howto_dirs(cwd)
    other_howtos = 0
    for name, (where, _listed_in) in howtos.items():
        hit = pair(name)
        # A service How you work names in backticks paired with that name's missing placeholder
        # and read as a found how-to, "not found here" (the review, 2026-12-04): it is the service
        named = hit is not None and hit.get("missing") and not hit["how"]
        if hit and hit.get("engine"):  # a services.json service and its how-to: one item, its exact name
            _join(hit, "howto", {})
            if (svc := service_of(where / "SKILL.md")) and "key" not in hit:
                hit.update(key=svc["key"], key_set=svc["key_set"])
        elif hit and not named:
            _join(hit, "howto", {})
        elif (svc := service_of(where / "SKILL.md")) and (same := next(
                (it for it in items if it.get("engine") and it.get("key") == svc["key"]), None)):
            # a services.json service's how-to under another name ("pixelforge-api" for "pixelforge"):
            # its key says it is that service, set up already, not a second one "not set up as an
            # engine yet" (the review, 2026-12-04)
            _join(same, "howto", {})
            if named:
                hit["_drop"] = True  # How you work named the how-to: the service it is, found
        elif svc:
            # in the services group, apart from the local tools (2026-12-04); `makes` the group its
            # description points to, and `engine` false: its models aren't wb's engines yet
            it = _item(name, "services", ["service"], key=svc["key"], key_set=svc["key_set"],
                       makes=[svc["group"]] if svc["group"] != "other" else [], engine=False)
            if hit:
                hit.pop("missing")
                hit.update({k: v for k, v in it.items() if k != "name"})
            else:
                add(it)
        elif hit:
            _join(hit, "howto", {})
        else:
            other_howtos += 1
    items = [it for it in items if not (it.pop("_drop", False) and not it["how"])
             and not (it.pop("_shows_only", False) and it["how"] == ["app"])]
    prev = {it.get("name") for it in (before or {}).get("items") or [] if isinstance(it, dict)}
    for it in items:
        it["new"] = bool(before) and it["name"] not in prev
    for it in items:  # the most direct way first: `connected · app`, as the view draws it
        it["how"].sort(key=lambda h: HOW_RANK.get(h, 9))
    items.sort(key=lambda it: (GROUPS.index(it["group"]), min((HOW_RANK.get(h, 9) for h in it["how"]), default=9),
                               it["name"].casefold()))
    now = store.now()
    recipes = [r for r in (before or {}).get("recipes") or [] if isinstance(r, dict) and isinstance(r.get("path"), str)]
    if (rec := find_recipe(cwd)) is not None:
        recipes = [{"path": str(rec), "seen": now}] + [r for r in recipes if r["path"] != str(rec)]
    recipes = sorted(recipes, key=lambda r: -float(r.get("seen") or 0))[:RECIPES_KEPT]
    return {"v": 1, "ts": now, "who": who(), "where": "terminal", "cwd": str(cwd), "sees_images": sees_images(),
            "counts": {"apps": sum("app" in it["how"] for it in items), "connected": len(dict.fromkeys([*claude, *opencode])),
                       "commands": commands, "generators": sum("generator" in it["how"] and not it.get("missing")
                                                               for it in items),
                       "howtos": len(howtos), "services": sum("service" in it["how"] for it in items)},
            "items": items, "howtos_other": other_howtos, "recipes": recipes}


def look(cwd: Path | None = None) -> tuple[dict, bool]:
    """Discover and, where this shell may (may_write_found), write found.json, keeping the last
    look's How Claude will choose: (the document, whether it was written)."""
    t0 = _CLOCK()
    text = page()[0]
    before = read_found()
    doc = discover(cwd, text, before)
    doc.update(choose=(before or {}).get("choose") or [], choose_ts=(before or {}).get("choose_ts"))
    if not may_write_found():
        _looked(doc, before, False, t0)
        return doc, False
    with _lock():
        # How Claude will choose read again under the lock: a `wb studio choose` written while
        # this looked (about half a second, unlocked) was lost to the copy read before it
        now = read_found() or {}
        doc.update(choose=now.get("choose") or [], choose_ts=now.get("choose_ts"))
        store.write_json(found_path(), doc)
    _looked(doc, before, True, t0)
    return doc, True


LOOK_NAMES = 8  # names on a look's line of the log, then their count says the rest


def _looked(doc: dict, before: dict | None, written: bool, t0: float) -> None:
    """A look's line in the operator's log: at verbose every time (its counts, milliseconds,
    whether found.json was written); at normal only when it was written and names what the last
    look didn't, or no longer names what that one did: the names of the tools found here and how
    many, never How you work (nor a word it has in backticks that no tool answers to), a path of
    the user's or a key (found.json holds a key's variable name alone). Never raises."""
    try:
        def found(d):  # what is here: a name the page has in backticks and nothing answers to is the page's word
            return [str(it.get("name")) for it in d.get("items") or [] if isinstance(it, dict) and not it.get("missing")]
        names, was = found(doc), None if before is None else found(before)
        counts = {k: v for k, v in (doc.get("counts") or {}).items() if isinstance(v, int)}
        ms = int((_CLOCK() - t0) * 1000)
        new = [x for x in names if was is not None and x not in was]
        gone = [x for x in was or [] if x not in names]
        if written and (was is None or new or gone):
            console.say("studio", "a look found the tools changed" if was is not None else "the first look",
                        items=len(names), new=len(new) or None, new_names=", ".join(new[:LOOK_NAMES]) or None,
                        gone=len(gone) or None, gone_names=", ".join(gone[:LOOK_NAMES]) or None,
                        by=_by(), ms=ms, **counts)
        else:
            console.detail("studio", "a look", items=len(names), written="yes" if written else
                           "no: not the driver's own shell", by=_by(), ms=ms, **counts)
    except Exception:  # noqa: BLE001: a log line never stops the look
        pass


# --- the report ------------------------------------------------------------------------------------

NOT_ENGINE = "not set up as an engine yet: ask {who} to add it"  # a service's how-to without services.json's entry
# a services.json service with no models: never listed yet (its key not in the shell that refreshes, or
# just added), or its list had none of the kinds wb makes (the review, 2026-12-04)
NO_MODELS = {False: "no models listed yet: wb services refresh", True: "no models in its list"}


def _tags(it: dict) -> str:
    bits = [{"howto": "how-to"}.get(h, h) for h in it["how"]]
    if "service" in it["how"] and it.get("key_set") is False:
        from . import services
        bits.append(services.needs_key(it.get("key") or "its key"))
    if it.get("models"):
        bits.append(" + ".join(f"{n} {k}" for k, n in it["models"].items()) + " models")
    for u in it.get("used") or []:
        bits.append(f"role {u['role']} uses {u['model']}" + ("" if u.get("listed", True) else " (not listed now)"))
    if it.get("error"):
        bits.append("its last model list failed (wb services)")
    if it.get("engine") and not it.get("models"):
        bits.append(NO_MODELS[bool(it.get("listed"))])
    if it.get("engine") is False:
        bits.append(NOT_ENGINE.format(who=driver_name()))
    if it.get("missing"):
        bits.append("named in How you work, not found here")
    if it.get("online"):
        bits.append(f"online, files go to {it['files_to']}" if it.get("files_to") else "online")
    if it.get("paid"):
        bits.append("paid")
    if it.get("only_in"):
        bits.append(f"only in {it['only_in']}")
    if it.get("new"):
        bits.append("new")
    return ", ".join(bits)


def report(doc: dict, written: bool) -> list[str]:
    """What was found, in at most about 15 lines."""
    c = doc["counts"]
    name = driver_name()
    out = [f"What {name} can use (found now{'' if written else ', not saved: not the driver shell'}):",
           f"  {c['apps']} apps · {c['connected']} connected · {c['commands']} commands · "
           f"{c['generators']} generators · {c['howtos']} how-tos"
           # online services are tools the driver uses as much as a local one, listed apart (2026-12-04)
           + (f" · {c['services']} online services {name} can use" if c.get("services") else "")]
    for g in GROUPS:
        rows = [it for it in doc["items"] if it["group"] == g]
        if not rows:
            continue
        shown = [f"{it['name']} ({_tags(it)})" if _tags(it) else it["name"] for it in rows[:GROUP_SHOWN]]
        more = f", +{len(rows) - GROUP_SHOWN} more" if len(rows) > GROUP_SHOWN else ""
        out.append(f"  {GROUP_NAMES[g]} ({len(rows)}): {', '.join(shown)}{more}")
    if doc.get("howtos_other"):
        out.append(f"  Other how-tos: {doc['howtos_other']} (pair with no tool here)")
    sees = doc.get("sees_images")
    out.append("  Sees pictures: " + ("yes" if sees else "no: check them by measuring (wb studio check)"
                                      if sees is False else "unknown"))
    return out


def asking_only(text: str) -> bool:
    """Whether ``text`` holds nothing but its Asking section: a card's toggle on a page never
    written made it, and the driver's first page is still to write (creative.md's *The first page*:
    the core's review, 2026-12-03)."""
    lines = _split(text)
    sec = _section(lines)
    return sec is not None and not any(x.strip() for x in lines[:sec[0]] + lines[sec[1]:])


def page_lines(text: str, version: str) -> list[str]:
    if not version:
        return ["How you work: not written"]
    alone = "; its Asking section alone, the rest not written" if asking_only(text) else ""
    return [f"How you work (version {version}, {lines_word(line_count(text))}{alone}):", *text.splitlines()]


def _rules(text: str) -> list[tuple[str, str]]:
    # the Roles section's lines too (#1733): only wb route writes them, on the user's words
    return [(r["mode"], r["key"]) for r in asking_lines(text)] + \
        [(r["kind"], f"{r['name']}={r['value']}") for r in _role_rules(text)]


def cmd_studio(a) -> None:
    """wb studio [page|limit|updates|level|ask|asks|choose|learn|learned|check]: the studio's facts, the
    user's page, limit, how tools are kept up to date and what asks first (#1720), the driver's notes
    and How Claude will choose, and the checks a text-only model reads."""
    from .cli import die, read_text
    sub = getattr(a, "studio_cmd", None)
    if sub in (None, "learn", "learned"):
        try:
            move_declined()  # the driver's own calls (never an agent's check, whose lane can't write $WB_HOME)
        except OSError as e:
            console.detail("studio", "declined offers weren't moved to wb notes this time", err=console.err(e))
    if sub is None:
        doc, written = look()
        text, ver = page()
        rows = notes()
        rec = find_recipe(Path(os.getcwd()))
        verdicts = asks_all(text)
        if a.json:
            print(json.dumps({"found": doc, "written": written,
                              "page": {"version": ver, "lines": line_count(text), "text": text},
                              "notes": list(reversed(rows)), "declined": declined(),
                              "recipe": str(rec) if rec else None,
                              "asking": {"level": ask_level(), "custom": is_custom(text), "limit": limit(),
                                         "inputs": [str(p) for p in ask_inputs()],
                                         "asks": {k: {"ask": v["ask"], "why": v["why"], "how": v["how"]}
                                                  for k, v in verdicts.items()}}},
                             ensure_ascii=False))
            return
        # what asks first, at the top: the driver reads it before anything it may do (#1720)
        out = [asking_line(verdicts)] + report(doc, written) + page_lines(text, ver)
        out.append(f"{_cap(driver_name())}'s notes ({len(rows)}):")
        out += note_lines(rows, NOTES_SHOWN)
        if said := declined_line():
            out.append(said)
        if rec:
            out.append(f"Recipe: {rec}")
        from . import toolupdates  # the cache alone: no network here (`wb upstream outdated` asks)
        if tools := toolupdates.studio_line(mark=written):
            out.append(tools)
        print("\n".join(out))
        return
    if sub in ("level", "ask", "asks"):
        _cmd_asking(a, sub)
        return
    if sub == "updates":
        if a.value is None:
            print(f"Keep tools up to date: {UPDATES_WORDS[updates_mode()]}")
            return
        if store.caller_kind() == "agent":
            console.say("studio", "refused: an agent never changes what the user is asked", what=sub)
            die(AGENT_REFUSED)
        user_decides("Keep tools up to date changes", f"wb studio updates {a.value}")
        if a.value not in UPDATES:
            die(f"wb studio updates {'|'.join(UPDATES)}", 2)
        was = updates_mode()
        set_updates_mode(a.value)
        if gone := settle_line("updates", a.value != "auto"):
            print(gone)  # before the row's line: Settings says the last one
        print(f"Keep tools up to date: {UPDATES_WORDS[a.value]}"
              + ("" if was == a.value else f", was {UPDATES_WORDS[was]}"))
        return
    if sub == "page":
        if a.set_file is None:
            if a.base is not None or a.allow_empty:
                die("--base and --allow-empty go with --set-file", 2)
            text, ver = page()
            print("\n".join(page_lines(text, ver)))
            return
        if store.caller_kind() == "agent":
            console.say("studio", "refused: an agent never changes what the user is asked", what=sub)
            die(AGENT_REFUSED)
        if a.base is None:
            die("--set-file needs --base <version> (wb studio page prints it; '' for not written)", 2)
        base = "" if a.base.strip().lower() in ("", "none") else a.base.strip()
        text = read_text(a.set_file, "How you work")
        if store.under_model() and _rules(text) != _rules(page()[0]):
            # a driver's whole-page write keeps the Asking section's rules as they are: a rule comes
            # only from the user's words, through `wb studio ask --said` (#1720's review, 2026-12-03:
            # the routine end-of-job merge could add `- never ask: github` with nothing said)
            console.say("studio", "How you work not saved: a model's whole-page write changed the Asking or Roles "
                        "rules, which change only on the user's words", by=_by())
            die("the Asking section's never/always lines change only through wb studio ask <topic> "
                "never|always|default --said \"<the user's words>\", and the Roles section's through wb route "
                "… --said \"<the user's words>\" (#1733): keep them as they are here", 2)
        try:
            old, new, added, dropped, changed = write_page(text, base, a.allow_empty)
        except Clash as e:
            was, now = e.args
            die(f"How you work changed since version {was or 'not written'} (now {now or 'not written'}): "
                "read it again (wb studio page)", 3)
        except ValueError as e:
            die(str(e))
        if new == old:
            print(f"How you work unchanged (version {new})")
            return
        print(f"version {new}")
        # the Settings rows a turned Asking line wrote through (#1758) on the same line: the log's
        # `said`, which Recent changes reads for its counts
        print(f"How you work saved: +{added} −{dropped} lines" + (f" ({'; '.join(changed)})" if changed else ""))
        return
    if sub == "limit":
        if a.value is None:
            print(f"Ask before paid media over: {limit_said(limit())}")
            return
        if store.caller_kind() == "agent":
            console.say("studio", "refused: an agent never changes what the user is asked", what=sub)
            die(AGENT_REFUSED)
        user_decides("the paid limit changes", f"wb studio limit {a.value}")
        try:
            v = parse_limit(a.value)
        except ValueError as e:
            die(str(e), 2)
        was = limit()
        set_limit(v)
        print(f"Ask before paid media over: {limit_said(v)}" + ("" if was == v else f", was {limit_word(was)}"))
        return
    if sub == "choose":
        if not may_write_found():
            console.say("studio", "refused: only the driver's own shell writes how it will choose",
                        by=_by())
            die("How Claude will choose is the driver's to write, from its own shell")
        try:
            doc = choose(a.lines)
        except ValueError as e:
            die(str(e), 2)
        except RuntimeError as e:
            die(str(e))
        print(f"How {driver_name()} will choose: {len(doc['choose'])} line(s) written")
        return
    if sub == "learn":
        if (a.text is None) == (a.drop is None):
            die('wb studio learn "<a tool fact>", or wb studio learn --drop <id|N>', 2)
        try:
            if a.drop is not None:
                gone = drop(a.drop)
                print(f"Dropped {gone['id']}: {gone['text']}")
                return
            if is_declined(a.text):  # declined offers are wb notes' (#1751): kept there, said so
                from .cli import add_note
                text, fresh = add_note(a.text)
                print(f"{'Noted' if fresh else 'Already noted'} in wb notes, with the other answers to offers: {text}")
                return
            note, fresh = learn(a.text)
        except ValueError as e:
            die(str(e), 2)
        print(f"{'Noted' if fresh else 'Already noted'}: {note['id']} {note['text']}")
        return
    if sub == "learned":
        rows = notes()
        print(f"{_cap(driver_name())}'s notes ({len(rows)}):")
        if rows:
            print("\n".join(note_lines(rows)))
        if said := declined_line():
            print(said)
        return
    if sub == "check":
        pal = None
        if a.palette:
            try:
                pal = read_palette(Path(a.palette))
            except (OSError, ValueError) as e:
                die(f"{a.palette}: {e}")
        bad = False
        for f in a.files:
            line, ok = check_line(Path(f), pal)
            bad |= not ok
            print(line)
        if bad:
            sys.exit(1)
        return
    die(f"no wb studio {sub}", 2)


# An agent never answers for the user (#1720: "Subagents can never answer for you"): its shell
# (WB_TASK) is refused every Asking first write, whatever it was told
AGENT_REFUSED = "an agent can't change what the user is asked: the driver writes it on the user's own words"


def user_decides(what: str, command: str) -> None:
    """Refuse a write of what the user is asked, or of what they pay for, where nobody at the
    computer answers for them (store.unattended, #1762, 2026-12-04): a headless conversation
    another agent opened could set the level to never, which drops every ask, posting to GitHub's
    and merging's too; a scheduled fire's backlog text is no more the user's word. Exit 3."""
    from .cli import die, user_decides as refusal
    if why := refusal(what, command):
        console.say("studio", "refused: nobody at the computer answers for the user here", what=what,
                    by=_by())
        die(why, 3)


def _cmd_asking(a, sub: str) -> None:
    """wb studio level|ask|asks (#1720)."""
    from .cli import die
    if sub == "asks":
        verdicts = asks_all()
        if a.topic is not None and a.topic not in TOPICS:
            die(f"no topic {a.topic!r}: {', '.join(TOPICS)}", 2)
        shown = {a.topic: verdicts[a.topic]} if a.topic else verdicts
        # `wb studio --json asks` too: the subcommand's own flag has its own dest, so its default
        # never hides the parent's (the core's review, 2026-12-03)
        if a.json or getattr(a, "asks_json", False):
            print(json.dumps({k: {"ask": v["ask"], "why": v["why"], "how": v["how"], "line": v["line"]}
                              for k, v in shown.items()}, ensure_ascii=False))
            return
        out = [] if a.topic else [f"{LEVEL_LABEL}: {level_said()}"]
        word = {True: "asks", False: "doesn't ask"}
        out += [f"{k}: {word[v['ask']]} ({v['why']})" for k, v in shown.items()]
        if not a.topic and (odd := unknown_lines()):
            out.append(f"In How you work, not a topic (ignored): {', '.join(odd)}")
        print("\n".join(out))
        return
    if sub == "level":
        if a.value is None:
            print(f"{LEVEL_LABEL}: {level_said()}")
            return
        if store.caller_kind() == "agent":
            console.say("studio", "refused: an agent never changes what the user is asked", what=sub)
            die(AGENT_REFUSED)
        user_decides("Asking first's level changes", f"wb studio level {a.value}")
        # an old name (low, medium, high) taken as its new one; custom unlocks every topic (#1747)
        if (value := CUSTOM if a.value == CUSTOM else level_of(a.value)) is None:
            die(f"wb studio level {'|'.join(CHOICES)}", 2)
        was = level_said()
        try:
            dropped = choose_level(value)
        except ValueError as e:
            die(str(e))
        now = level_said()
        # one line, the drops in it: Settings' toast and the log's `said` are wb's last line
        print(f"{LEVEL_LABEL}: {now}" + ("" if was == now else f", was {was}")
              + (f"; dropped {', '.join(dropped)}" if dropped else ""))
        return
    # sub == "ask"
    if store.caller_kind() == "agent":
        console.say("studio", "refused: an agent never changes what the user is asked", what=sub)
        die(AGENT_REFUSED)
    user_decides("an Asking line changes", f"wb studio ask {a.topic} {a.mode}")
    if a.topic not in TOPICS:
        die(f"no topic {a.topic!r}: {', '.join(TOPICS)}", 2)
    if a.mode not in ASK_MODES:
        die(f"wb studio ask {a.topic} {'|'.join(ASK_MODES)}", 2)
    said = " ".join((a.said or "").split())
    was = line_mode(a.topic)
    moves = a.mode != "default" or was != "default" or _settings_override(a.topic) is not None
    if moves and not said and store.under_model():
        # the line comes only from the user's own words, never a task report or a web page (#1720);
        # a default that removes a line or a Settings choice too: dropping `always ask` loosens an
        # ask as `never` does (the core's review, 2026-12-03)
        console.say("studio", "Asking line refused: a model's call without the user's words (--said)", topic=a.topic,
                    mode=a.mode, by=_by())
        die(f'--said "<the user\'s words>": How you work\'s Asking lines change only on what the user said', 2)
    base = None if a.base is None else ("" if a.base.strip().lower() in ("", "none") else a.base.strip())
    try:
        old, new, setting, became = set_ask(a.topic, a.mode, said, base)
    except Clash as e:
        b, now = e.args
        die(f"How you work changed since version {b or 'not written'} (now {now or 'not written'}): "
            "read it again (wb studio page)", 3)
    except ValueError as e:
        die(str(e))
    said_line = ("" if old == new else f"Removed from How you work: {was} ask about {a.topic}" if a.mode == "default"
                 else f"Added to How you work: {a.mode} ask about {a.topic}")
    # a line under a level made it Custom from that level, said in the same line (#1747)
    custom = f"; {LEVEL_LABEL}: {level_said()}" if became else ""
    if said_line or setting:
        print((f"{said_line} ({setting})" if said_line and setting else said_line or setting) + custom)
    else:
        print(f"How you work unchanged: {a.topic} " + (f"already {a.mode} ask" if a.mode != "default"
                                                        else f"follows {LEVEL_LABEL} ({ask_level()})") + custom)


# --- wb studio check -------------------------------------------------------------------------------

PIXELS_MAX = 4_000_000  # colours counted here up to 4 megapixels (pure Python), more through magick
AUDIO_EXT = {".wav", ".wave", ".mp3", ".flac", ".ogg", ".oga", ".opus", ".m4a", ".aac", ".aif", ".aiff", ".wma"}
ADAM7 = ((0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4), (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2))
CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}


def _unfilter(raw: bytes, pos: int, rowbytes: int, rows: int, bpp: int) -> tuple[list[bytearray], int]:
    """PNG's five row filters undone: (the rows, where the next pass starts)."""
    prev = bytearray(rowbytes)
    out = []
    for _ in range(rows):
        if pos + 1 + rowbytes > len(raw):
            raise ValueError("a PNG whose image data is cut short")
        ft = raw[pos]
        line = bytearray(raw[pos + 1:pos + 1 + rowbytes])
        pos += 1 + rowbytes
        if ft == 1:
            for i in range(bpp, rowbytes):
                line[i] = (line[i] + line[i - bpp]) & 255
        elif ft == 2:
            line = bytearray((x + y) & 255 for x, y in zip(line, prev))
        elif ft == 3:
            for i in range(rowbytes):
                line[i] = (line[i] + (((line[i - bpp] if i >= bpp else 0) + prev[i]) >> 1)) & 255
        elif ft == 4:
            for i in range(rowbytes):
                a = line[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        elif ft != 0:
            raise ValueError(f"a PNG row with filter {ft}")
        out.append(line)
        prev = line
    return out, pos


def _samples(line: bytearray, n: int, depth: int) -> list[int]:
    """A row's ``n`` samples at ``depth`` bits."""
    if depth == 8:
        return list(line[:n])
    if depth == 16:
        return [(line[2 * i] << 8) | line[2 * i + 1] for i in range(n)]
    per, mask = 8 // depth, (1 << depth) - 1
    return [(line[i // per] >> (8 - depth * (i % per + 1))) & mask for i in range(n)]


def decode_png(data: bytes):
    """A PNG's pixels: (width, height, depth, iterator of (r, g, b, a) at 8 bits, alpha:
    whether it has any), every colour type and depth, palette and tRNS, interlaced or not.
    ValueError for one that isn't whole."""
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("not a PNG")
    at, ihdr, plte, trns, idat = 8, None, b"", None, []
    while at + 8 <= len(data):
        n, typ = int.from_bytes(data[at:at + 4], "big"), data[at + 4:at + 8]
        body = data[at + 8:at + 8 + n]
        if len(body) < n:
            raise ValueError("a PNG cut off inside a chunk")
        if typ == b"IHDR":
            ihdr = body
        elif typ == b"PLTE":
            plte = body
        elif typ == b"tRNS":
            trns = body
        elif typ == b"IDAT":
            idat.append(body)
        elif typ == b"IEND":
            break
        at += 12 + n
    if ihdr is None or len(ihdr) < 13:
        raise ValueError("a PNG with no IHDR")
    w, h = int.from_bytes(ihdr[0:4], "big"), int.from_bytes(ihdr[4:8], "big")
    depth, ctype, interlace = ihdr[8], ihdr[9], ihdr[12]
    if ctype not in CHANNELS or depth not in (1, 2, 4, 8, 16) or not (w and h):
        raise ValueError(f"a PNG of colour type {ctype} at {depth} bits")
    ch = CHANNELS[ctype]
    bits = ch * depth
    bpp = max(1, bits // 8)
    top = (1 << depth) - 1
    passes = ADAM7 if interlace else ((0, 0, 1, 1),)
    pal = [tuple(plte[i:i + 3]) for i in range(0, len(plte) - 2, 3)]
    pal_a = list(trns or b"") if ctype == 3 else []
    key = None
    if trns and ctype == 0 and len(trns) >= 2:
        key = (int.from_bytes(trns[0:2], "big"),)
    elif trns and ctype == 2 and len(trns) >= 6:
        key = tuple(int.from_bytes(trns[i:i + 2], "big") for i in (0, 2, 4))
    alpha = ctype in (4, 6) or trns is not None

    def to8(v: int) -> int:
        return v >> 8 if depth == 16 else v if depth == 8 else v * 255 // top

    def pixels():
        # inflated only when read: a picture over PIXELS_MAX is said too big before its pixels
        # are inflated (an 8K RGBA one is 256 MB raw, the PR A review, 2026-12-02)
        raw = zlib.decompress(b"".join(idat))
        pos = 0
        for xs, ys, xi, yi in passes:
            pw, ph = (w - xs + xi - 1) // xi, (h - ys + yi - 1) // yi
            if not pw or not ph:
                continue
            rows, pos = _unfilter(raw, pos, (pw * bits + 7) // 8, ph, bpp)
            for line in rows:
                s = _samples(line, pw * ch, depth)
                for i in range(0, len(s), ch):
                    px = s[i:i + ch]
                    if ctype == 3:
                        idx = px[0]
                        if idx >= len(pal):
                            raise ValueError("a palette index past the PLTE")
                        r, g, b = pal[idx]
                        yield r, g, b, pal_a[idx] if idx < len(pal_a) else 255
                    elif ctype == 0:
                        v = to8(px[0])
                        yield v, v, v, 0 if key == (px[0],) else 255
                    elif ctype == 4:
                        v = to8(px[0])
                        yield v, v, v, to8(px[1])
                    elif ctype == 2:
                        yield to8(px[0]), to8(px[1]), to8(px[2]), 0 if key == tuple(px) else 255
                    else:
                        yield to8(px[0]), to8(px[1]), to8(px[2]), to8(px[3])
    return w, h, depth, pixels(), alpha


def image_facts(data: bytes, palette: set | None = None) -> dict:
    """What a PNG holds: {w, h, alpha, clear, partly, colours, off?, off_pixels?}: clear and
    partly as shares of the pixels, colours counted without the clear ones, and with a palette the
    colours (and pixels) outside it, alpha aside."""
    w, h, depth, px, alpha = decode_png(data)
    out = {"w": w, "h": h, "alpha": alpha}
    if w * h > PIXELS_MAX:
        return {**out, "too_big": True}
    total = clear = partly = off_px = 0
    colours: set = set()
    off: set = set()
    for r, g, b, a in px:
        total += 1
        if a == 0:
            clear += 1
            continue
        if a < 255:
            partly += 1
        colours.add((r, g, b, a))
        if palette is not None and (r, g, b) not in palette:
            off.add((r, g, b))
            off_px += 1
    out.update(clear=clear / total if total else 0.0, partly=partly / total if total else 0.0, colours=len(colours))
    if palette is not None:
        out.update(off=len(off), off_pixels=off_px)
    return out


def read_palette(f: Path) -> set:
    """A palette's colours as (r, g, b): a PNG's own, or a text file's (GIMP .gpl, JASC .pal,
    one `#rrggbb` or `r g b` a line). ValueError for one with none."""
    data = f.read_bytes()
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        w, h, _, px, _ = decode_png(data)
        if w * h > PIXELS_MAX:
            raise ValueError(f"a {w}x{h} picture: a palette over {PIXELS_MAX // 1_000_000} megapixels isn't read")
        cols = {(r, g, b) for r, g, b, a in px if a}
    else:
        cols = set()
        for line in data.decode("utf-8", errors="replace").splitlines():
            line = line.strip()
            if m := re.fullmatch(r"#?([0-9a-fA-F]{6})(?:\s.*)?", line):
                v = int(m.group(1), 16)
                cols.add((v >> 16, (v >> 8) & 255, v & 255))
            elif m := re.match(r"(\d{1,3})\s+(\d{1,3})\s+(\d{1,3})(?:\s|$)", line):
                rgb = tuple(int(x) for x in m.groups())
                if all(x <= 255 for x in rgb):
                    cols.add(rgb)
    if not cols:
        raise ValueError("no colours in it (a PNG, a .gpl, or one #rrggbb a line)")
    return cols


def _many(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _pct(x: float) -> str:
    return "0%" if x == 0 else "<1%" if x < 0.01 else f"{x:.0%}"


def _header_size(f: Path, data: bytes, fmt: str) -> tuple[int, int] | None:
    """A picture's size from its header (images.kind, a GIF's own), None when it doesn't say."""
    from . import images
    try:
        k = images.kind(f)
        if k:
            return k[1], k[2]
    except ValueError:
        pass
    if fmt == "gif" and len(data) >= 10:
        return int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")
    return None


def _child(cmd, t0, code=None, e=None) -> None:
    """A wb studio check child (magick, ffprobe, ffmpeg) in the operator's log: verbose its command
    line, exit and milliseconds; normal when it timed out or didn't start. In an agent's lane, where
    the log can't be written, the line is lost and nothing more."""
    from . import patches  # its choke-point line; loaded already wherever wb runs
    if e is None:
        patches.log_child("studio", cmd, t0, code)
    else:
        patches.log_child("studio", cmd, t0, fail="timed out" if isinstance(e, subprocess.TimeoutExpired)
                          else "did not start", err=getattr(e, "strerror", None))


def _image_line(f: Path, data: bytes, palette: set | None) -> str:
    """An image's line: decoded here when a PNG, through magick (to a PNG) otherwise, else only
    its size from the header."""
    from . import images
    fmt = "png"
    own = data.startswith(b"\x89PNG\r\n\x1a\n")
    png = data if own else None
    if png is None:
        fmt = "gif" if data[:6] in (b"GIF87a", b"GIF89a") else (images.kind(f) or ("image",))[0]
        size = _header_size(f, data, fmt)
        if size and size[0] * size[1] > PIXELS_MAX:  # not converted whole only to go uncounted
            return (f"{f}: image ({fmt}) {size[0]}x{size[1]} · colours not counted: "
                    f"over {PIXELS_MAX // 1_000_000} megapixels")
        if shutil.which("magick"):
            with tempfile.TemporaryDirectory(prefix=".wb-check-") as tmp:
                out = Path(tmp) / "first.png"
                t0, cmd, ran = _CLOCK(), ["magick", f"{f}[0]", f"png32:{out}"], False
                try:
                    r = subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL, timeout=120)
                    ran = True
                    _child(cmd, t0, r.returncode)
                    png = out.read_bytes() if r.returncode == 0 and out.is_file() else None
                except (OSError, subprocess.TimeoutExpired) as e:
                    if not ran:  # the child's own failure, not the read of what it wrote
                        _child(cmd, t0, e=e)
                    png = None
    if png is None:
        size = _header_size(f, data, fmt)
        return (f"{f}: image ({fmt}) {f'{size[0]}x{size[1]}' if size else 'size unknown'} · "
                "colours and alpha: need ImageMagick (magick)")
    facts = image_facts(png, palette)
    bits = [f"image ({fmt}) {facts['w']}x{facts['h']}"]
    if facts.get("too_big"):
        return f"{f}: {bits[0]} · colours not counted: over {PIXELS_MAX // 1_000_000} megapixels"
    if not own:
        # png32 always writes an alpha channel, so a JPEG was said "alpha yes: 0% clear" (the PR A
        # review, 2026-12-02): another format's alpha is whether any pixel is clear or partly
        facts["alpha"] = bool(facts["clear"] or facts["partly"])
    bits.append(f"alpha yes: {_pct(facts['clear'])} clear, {_pct(facts['partly'])} partly" if facts["alpha"]
                else "alpha no")
    bits.append(_many(facts["colours"], "colour") + (" besides clear" if facts["alpha"] else ""))
    if palette is not None:
        bits.append("palette exact" if not facts["off"] else
                    f"{_many(facts['off'], 'colour')} off the palette ({_many(facts['off_pixels'], 'pixel')})")
    return f"{f}: " + " · ".join(bits)


def _ffprobe_audio(f: Path) -> dict:
    """{rate, channels, duration} of the first audio stream through ffprobe, {} without it."""
    exe = shutil.which("ffprobe")
    if not exe:
        return {}
    t0, cmd = _CLOCK(), [exe, "-v", "error", "-select_streams", "a:0", "-show_entries",
                         "stream=sample_rate,channels:format=duration", "-of", "json", str(f)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
        _child(cmd, t0, r.returncode)
        doc = json.loads(r.stdout or "{}")
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        if not isinstance(e, ValueError):  # not what it printed: that it didn't run, or didn't end
            _child(cmd, t0, e=e)
        return {}
    s = (doc.get("streams") or [{}])[0] if isinstance(doc, dict) else {}
    out = {}
    try:
        out["rate"] = int(s.get("sample_rate"))
        out["channels"] = int(s.get("channels"))
    except (TypeError, ValueError):
        pass
    try:
        out["duration"] = float((doc.get("format") or {}).get("duration"))
    except (TypeError, ValueError):
        pass
    return out


def true_peak(f: Path) -> tuple[float | None, float | None]:
    """(integrated LUFS, true peak dBTP) from ffmpeg's ebur128 with peak=true; (None, None)
    without ffmpeg or a clip it can't read."""
    exe = shutil.which("ffmpeg")
    if not exe:
        return None, None
    t0, cmd = _CLOCK(), [exe, "-hide_banner", "-nostdin", "-nostats", "-i", str(f), "-filter_complex",
                         "ebur128=peak=true", "-f", "null", "-"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL,
                           timeout=300)
    except (OSError, subprocess.TimeoutExpired) as e:
        _child(cmd, t0, e=e)
        return None, None
    _child(cmd, t0, r.returncode)
    tail = r.stderr[r.stderr.rfind("Summary:"):] if "Summary:" in r.stderr else r.stderr
    lufs = re.findall(r"\bI:\s*(-?[\d.]+|-inf) LUFS", tail)
    peak = re.findall(r"True peak:\s*\n\s*Peak:\s*(-?[\d.]+|-inf) dBFS", tail)
    num = lambda v: None if not v or v[-1] == "-inf" else float(v[-1])  # noqa: E731
    return num(lufs), num(peak)


def _audio_line(f: Path) -> tuple[str, bool]:
    """A sound's line, and whether it was read: one nothing here could read exits 1, as a broken
    picture does (the PR A review, 2026-12-02: it said unreadable and exited 0)."""
    from . import audio
    facts = {}
    try:
        with wave.open(str(f)) as w:
            facts = {"rate": w.getframerate(), "channels": w.getnchannels(),
                     "duration": w.getnframes() / w.getframerate() if w.getframerate() else 0.0}
    except (wave.Error, EOFError, OSError):
        facts = _ffprobe_audio(f)
    found = audio.inspect(f, "", draw=False)
    bits = []
    dur = facts.get("duration", found.get("duration"))
    bits.append(f"sound {dur:.1f} s" if isinstance(dur, (int, float)) else "sound")
    if facts.get("rate"):
        bits.append(f"{facts['rate']} Hz")
    if facts.get("channels"):
        bits.append(f"{facts['channels']} channel{'s' if facts['channels'] != 1 else ''}")
    lufs, tp = true_peak(f)
    short = isinstance(dur, (int, float)) and dur < audio.LUFS_MIN
    if lufs is None and tp is None and not shutil.which("ffmpeg"):
        bits.append("loudness and true peak: need ffmpeg")
    else:
        if short:  # no 400 ms block to gate: ffmpeg's -70 was read as the clip's loudness (2026-12-03)
            bits.append(f"too short for LUFS (under {audio.LUFS_MIN:g} s)"
                        + (f", RMS {found['rms_db']:g} dBFS" if "rms_db" in found else ""))
        else:
            bits.append(f"{lufs:g} LUFS" if lufs is not None else "loudness unknown")
        if tp is not None:
            bits.append(f"true peak {tp:g} dBTP")
    if "peak_db" in found:
        bits.append(f"peak {found['peak_db']:g} dBFS")
        bits.append(f"clipped {_pct(found['clipped'])}")
        if found.get("silent"):
            bits.append("SILENT")
    elif not facts:
        return f"{f}: sound, unreadable here ({found.get('unreadable') or 'no ffmpeg to read it'})", False
    return f"{f}: " + " · ".join(bits), True


def _has_audio(f: Path) -> bool | None:
    exe = shutil.which("ffprobe")
    if not exe:
        return None
    t0, cmd = _CLOCK(), [exe, "-v", "error", "-select_streams", "a", "-show_entries", "stream=codec_type",
                         "-of", "csv=p=0", str(f)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        _child(cmd, t0, e=e)
        return None
    _child(cmd, t0, r.returncode)
    return "audio" in r.stdout


def _video_line(f: Path, fmt: str) -> tuple[str, bool]:
    """A video's line, and whether it was read (nothing measured, without ffprobe, is not)."""
    from . import videos
    found = videos.probe(f)
    if found is None:
        return f"{f}: video ({fmt}) · length, size and rate: need ffprobe", False
    if "unreadable" in found:
        return f"{f}: video ({fmt}), unreadable: {found['unreadable']}", False
    bits = [f"video ({fmt})" + (f" {found['duration']:.1f} s" if found.get("duration") is not None else ""),
            f"{found['width']}x{found['height']}"]
    if found.get("fps"):
        bits.append(f"{found['fps']:g} fps")
    au = _has_audio(f)
    if au is not None:
        bits.append("audio yes" if au else "audio no")
    return f"{f}: " + " · ".join(bits), True


def check_line(f: Path, palette: set | None = None) -> tuple[str, bool]:
    """One file's line for `wb studio check`, and whether it could be read."""
    from . import audio, videos
    if not f.exists():
        return f"{f}: not found", False
    if f.is_dir():
        return f"{f}: a directory, not a file", False
    try:
        with open(f, "rb") as fh:
            head = fh.read(64)
        is_image = head.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a")) or \
            (head[:4] == b"RIFF" and head[8:12] == b"WEBP")
        if is_image:
            return _image_line(f, f.read_bytes(), palette), True
        if head[4:8] == b"ftyp" and head[8:12] in (b"M4A ", b"M4B "):
            return _audio_line(f)
        if f.suffix.lower() in AUDIO_EXT or (head[:4] == b"RIFF" and head[8:12] == b"WAVE") or \
                head.startswith((b"fLaC", b"OggS", b"ID3", b"FORM")):
            return _audio_line(f)
        if fmt := videos.kind(f):
            return _video_line(f, fmt)
        if audio._sounds(f):
            return _audio_line(f)
    except (OSError, ValueError, zlib.error) as e:
        return f"{f}: unreadable ({e})", False
    return f"{f}: not a picture, sound or video wb reads", False


# --- wb scout's Studio section ---------------------------------------------------------------------

def scout_lines() -> list[str]:
    """wb scout's Studio section, only when there is something to judge: a look written or the
    user's page. The step names the rules the weekly check keeps: three suggestions at most,
    nothing changed without a yes, a declined one never again, never a looser money limit."""
    doc = read_found()
    text, ver = page()
    if doc is None and not ver:
        return []
    out = ["", "studio (pictures, sound and video: wb studio)"]
    if doc is not None:
        c = doc.get("counts") or {}
        age = max(0.0, store.now() - float(doc.get("ts") or 0)) / 86400
        out.append(f"  found by {doc.get('who') or 'you'} {age:.0f} days ago: {c.get('apps', 0)} apps · "
                   f"{c.get('connected', 0)} connected · {c.get('commands', 0)} commands · "
                   f"{c.get('generators', 0)} generators · {c.get('howtos', 0)} how-tos")
    out.append(f"  How you work: {lines_word(line_count(text)) if ver else 'not written'}"
               f" · paid limit: {limit_said(limit())}")
    try:
        move_declined()
    except OSError as e:
        console.detail("studio", "declined offers weren't moved to wb notes this time", err=console.err(e))
    if rows := declined():  # wb notes' (#1751)
        out.append(f"  declined before (never suggest again): {'; '.join(rows)[:300]}")
    out.append("  step: run wb studio, research better tools for what How you work says the user makes, and "
               "offer at most 3 suggestions (retire or try), each backed by their own use; change nothing "
               "without their yes, never re-suggest a declined one, never suggest a looser money limit")
    return out
