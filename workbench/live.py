"""What each view of the web app reads, so an open page hears the moment it changes.

The owner, 2026-12-04: "whenever claude/orchestrator does do something in the dashboard for a
user, in any section, on any of the tab pages, it is automatic reactive, nobody should ever have
to manually hit refresh, for any reason, whatsoever." Every view reads files that `wb` writes
(`wb settings set`, `wb route`, `wb studio`, `wb notes`, a task accepted, a token made), and before
this only the chat's own directory and the tasks' status woke the page's stream: Settings moved on
a row's logged change alone, Studio and Stats on a 30 and 60 s timer, Connect on a tab switch.

`sources()` names the directories those files live in and, for each, the views (`topics`) a
change there is news for; `topics()` maps the paths a watcher reports to them. The chat server's
hub (chat.Hub) watches the directories (watch.Watcher: inotify, else a look a few times a second,
as on macOS), counts each view's changes, and every open stream says `event: changed` {topics} for
the ones that moved; the page reads the view on screen again (app.ts, `liveView`). `STATE` is a
file the chat's state itself reads (the theme, the runs strip, the week's spend): a wake for the
state's own patch, never a view's event.

Standard library, store and console (the operator's log, which imports store alone) only at
import: the server imports this before anything else is loaded, and each module's path function
is the one place its file is named.
"""
from __future__ import annotations

from pathlib import Path

from . import console, store

VIEWS = ("settings", "studio", "stats", "connect")
STATE = "state"
_ALL = frozenset(VIEWS) | {STATE}
_SETTINGS = frozenset({"settings"})
_STUDIO = frozenset({"settings", "studio"})
_STATS = frozenset({"stats", STATE})

# $WB_HOME's own files a view shows, by name; the rest there (gpu.json's leases, driver
# heartbeats, notify.jsonl, the locks) change all day and no view reads them, so they wake nothing
HOME_FILES = {
    "results.jsonl": frozenset({"stats", STATE}),              # Stats' history, the week's spend
    "spend-api.jsonl": frozenset({"settings", "stats", STATE}),  # the cap row's today, Stats' Now
    "hosted.json": frozenset({"settings", "stats", STATE}),    # the catalog: every API model's name
    "settings-changes.jsonl": _STUDIO,                         # Recent changes, each row's `changed`
    "notes.md": _STUDIO,                                       # wb notes: Studio lists them
    # wb services: the online services' models, Studio's Online services and Settings' engine pickers
    "service-models.json": frozenset({"studio", "settings"}),
    "stats.json": _STATS, "optimize.json": frozenset({"settings", "stats"}),
    "speed.json": _STATS, "speed-api.json": _STATS, "lessons.jsonl": _STATS,
    **{n: _SETTINGS for n in ("coding.json", "workflows.json", "splash.json", "experiments.json",
                              "progress.json", "tuning.json", "upstream-asked.json",
                              "patches.json", "update.json", "scout.json")},
}
# chat/: every change there wakes the stream already (the chat's state); these are news for a view too
CHAT_FILES = {"messages.jsonl": frozenset({"connect"}),   # a token's messages, its latest
              "listener.json": frozenset({"connect"})}    # who listens: Connect's live line


def _junk(name: str) -> bool:
    """An atomic write's temporary file or a lock: its rename (the real name) is the news."""
    return name.startswith(".") or name.endswith((".tmp", ".lock", "~", ".swp", ".part"))


_FAILED: list = [None]  # sources' last failure said: the hub starts its watcher again every second
_WATCHED: list = [None]  # the count of directories last said at verbose: said when it changes


def sources() -> dict[Path, tuple[frozenset, dict[str, frozenset]]]:
    """Each directory to watch: (the topics of any entry in it, the topics of named entries,
    over those). The user's config directories count whole: a file added there later (a new
    command's) is news without a line here. A failure (a module's path function raising: an
    unreadable config) is the caller's, as before, and one line in the operator's log (src `live`,
    2026-12-06) until it changes or passes: the hub's watcher dies of it and no page hears a change."""
    try:
        out = _sources()
    except Exception as e:
        said = console.err(e)
        if _FAILED[0] != said:
            _FAILED[0] = said
            console.say("live", "the views' sources couldn't be listed: no watcher starts", err=said)
        _WATCHED[0] = None
        raise
    _FAILED[0] = None
    # when it changes, or after a failure of its own: a watcher that dies of anything else (its
    # select, listener.json) is started again every second, and each start asks (its review,
    # 2026-12-06: a line a second for as long as that lasted)
    if console.verbose() and _WATCHED[0] != len(out):
        _WATCHED[0] = len(out)
        console.detail("live", "watching the views' sources", dirs=len(out))
    return out


def _sources() -> dict[Path, tuple[frozenset, dict[str, frozenset]]]:
    from . import audio, cards, chat, context, images, models, routes, runs, savings, skills, studio, videos
    out: dict[Path, tuple[frozenset, dict[str, frozenset]]] = {}

    def add(d: Path, default: frozenset = frozenset(), named: dict | None = None) -> None:
        d = Path(d)
        was, had = out.get(d, (frozenset(), {}))
        merged = dict(had)
        for k, v in (named or {}).items():
            merged[k] = merged.get(k, frozenset()) | v
        out[d] = (was | default, merged)

    # the user's config (routes.json, chat.json, chat-agents.json, commands.json, the engines...):
    # any view may show any of it, and it changes only when someone changes it
    for f in (routes.path(), chat.config_path(), chat.token_path(), context.commands_path(), images.config_path(),
              audio.config_path(), videos.config_path(), savings._path(), models.overrides_path(),
              context.user_agents_md()):
        add(f.parent, _ALL)
    # the push key, made beside the token at the first state any page asks for: the state's alone
    add(chat.token_path().parent, named={chat.token_path().name + "-push": frozenset({STATE})})
    add(studio.studio_dir(), _STUDIO)                       # How you work, the paid limit, Asking first
    add(runs.flows_dir(), _SETTINGS | {STATE})              # the workflows rows, the composer's commands
    add(cards.roles_dir(), _SETTINGS)
    add(skills.library(), _SETTINGS)
    oc = models.opencode_config_path()                      # its directory holds OpenCode's own files too
    add(oc.parent, named={oc.name: frozenset({"settings", "stats", "studio", STATE})})
    home = store.home()
    add(home, named=HOME_FILES)
    add(home / "studio", _STUDIO)                           # found.json, notes.json (wb studio, wb notes)
    add(home / "bench", _STATS)
    add(home / "chat", named=CHAT_FILES)
    add(home / store.DRIVERS, frozenset({STATE}))              # an OpenCode driver's heartbeat: its model
    return out


def runs_dir() -> Path:
    """The deep workflows' runs: watched as tasks/ is, each run's directory and not below it
    (its run.json and status.json: the runs strip, the workflows rows)."""
    return store.home() / "runs"


RUNS = _SETTINGS | {STATE}


def topics(changed, table: dict[Path, tuple[frozenset, dict[str, frozenset]]]) -> set[str]:
    """The topics the changed paths are news for: a file by its directory's entry in ``table``,
    a file in a run's directory as RUNS; a watched directory itself (gone, or the watch's queue
    overflowed, so anything in it may have changed) as everything it could say."""
    out: set[str] = set()
    runs = runs_dir()
    for p in changed:
        p = Path(p)
        if p in table:
            default, named = table[p]
            out |= default
            for v in named.values():
                out |= v
            continue
        if _junk(p.name):
            continue
        if p == runs or p.parent == runs or p.parent.parent == runs:
            out |= RUNS
        elif p.parent in table:
            default, named = table[p.parent]
            out |= named.get(p.name, default)
    return out
