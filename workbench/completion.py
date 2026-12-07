"""Shell completion and the man page, both generated from wb's own parser (cli.parser), never a
list kept by hand: `wb completion bash|zsh|fish` prints a script, `wb man` the troff page wb(1),
`wb setup` writes all four where each shell and man look for a user's (install), and `wb doctor`
says whether they are current (doctor_line). The scripts walk a table of every command,
subcommand and option, and call the hidden `wb complete <kind> [prefix]` (live) for the names a
positional or an option takes: tasks, runs, flows, roles, cards, models, skills, schedules.

`wb complete` runs on every TAB, so the launcher (bin/wb) starts it before cli is imported: this
module imports nothing of the package at load, and live() reads state files only, never
OpenCode, the network or a model server. Idea from a friend's CLI (Tureen), written our own.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path

# A name a shell inserts as it is: no space, quote, glob, `$`, backtick or `;`. Anything else is
# dropped from live()'s answer, never quoted: a task or model id needs none of them.
SAFE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/@:+=,#-]{0,199}\Z")

# What live() answers, and the positionals and options that take each kind's names, keyed by
# (command path, argparse dest). tests/test_portable.py's Completion checks every key against the
# parser, so a renamed command or dest fails there, not silently at a user's TAB.
KINDS: dict[tuple[tuple[str, ...], str], str] = {
    **{((c,), "name"): "tasks" for c in (
        "feedback", "rewind", "next", "answer", "wait", "watch", "status", "log", "report", "diff",
        "allow", "steer", "note", "verify", "shot", "takeover", "stop", "resume", "accept", "discard",
        "relocate", "adopt", "ack")},
    (("resume",), "more"): "tasks", (("trial",), "names"): "tasks",
    (("skill", "hand"), "task"): "tasks", (("skill", "take"), "task"): "tasks",
    (("coding",), "task"): "tasks", (("bench", "add"), "task"): "tasks", (("lessons",), "task"): "tasks",
    **{(("run", c), "name"): "runs" for c in ("status", "report", "stop", "resume", "amend", "feed", "close")},
    **{(("flow", c), "name"): "flows" for c in ("copy", "diff", "reset", "export")},
    (("run", "start"), "flow"): "flows", (("schedule", "add"), "flow"): "flows",
    **{(("card", c), "name"): "cards" for c in ("copy", "diff", "reset")},
    (("start",), "card"): "cards", (("flow", "import"), "card"): "cards",
    (("start",), "role"): "roles", (("route",), "what"): "roles", (("profiles", "add"), "role"): "roles",
    **{((c,), "role"): "roles" for c in ("image", "audio", "video")},
    (("start",), "model"): "models", (("try",), "model"): "models", (("bench", "run"), "model"): "models",
    (("model",), "id"): "models",
    **{(("skill", c), "name"): "skills" for c in ("show", "patch", "scan", "retire", "restore", "opencode")},
    (("skill", "hand"), "names"): "skills", (("skill", "take"), "names"): "skills",
    (("start",), "skill"): "skills", (("next",), "skill"): "skills", (("bench", "run"), "skill"): "skills",
    **{(("schedule", c), "name"): "schedules" for c in ("rm", "run", "fire")},
}
# a metavar's alternative that names a kind, not a word to type (route's `role|all|cap|…`)
KIND_WORDS = {"role", "name", "task", "model", "skill"}

SHELLS = ("bash", "zsh", "fish")
PITCH = ("Workbench turns OpenCode and Claude Code into an orchestrated creative studio. The lead agent "
         "plans, reviews, and makes media while OpenCode subagents (local GPU or API) write, test, and "
         "execute the work.")
# the environment a user sets (CLAUDE.md's *State and config*): store.PATH_VARS's own, then the mod's
ENV_HELP = {
    "WB_HOME": "the state directory: tasks, notices, results (default ~/.local/state/workbench)",
    "WB_MODELS": "models.json, what OpenCode's config can't say about a model (default ~/.config/workbench/models.json)",
    "WB_SKILLS": "the agents' skill library, a git repository (default ~/.local/share/workbench/skills)",
    "WB_IMAGES": "the image engines (default ~/.config/workbench/images.json)",
    "WB_AUDIO": "the audio engines (default ~/.config/workbench/audio.json)",
    "WB_VIDEOS": "the video engines (default ~/.config/workbench/videos.json)",
    "WB_SERVICES": "the online media services, their models engines too (default ~/.config/workbench/services.json)",
    "WB_COMMANDS": "commands.json: per repo setup, allowed commands, local_only (default ~/.config/workbench/commands.json)",
    "WB_CHAT_TOKEN": "the web app's token (default ~/.config/workbench/chat-token)",
    "WB_CHAT_CONFIG": "the web app's settings (default ~/.config/workbench/chat.json)",
    "WB_OPENCODE_CONFIG": "the OpenCode config file wb reads and writes, in place of OpenCode's own",
    "WB_SAVINGS": "the spend report's prices (default ~/.config/workbench/savings.json)",
    "WB_GPU_DIR": "where the GPU lease's files live, shared by every account on the machine",
    "WB_SOURCE": "the clone wb patch init makes (default ~/.local/share/workbench/source)",
    "WB_ROUTES": "routes.json, the roles: which model each kind of work goes to (default ~/.config/workbench/routes.json)",
    "WB_AGENTS_MD": "your instructions for every agent (default ~/.config/workbench/AGENTS.md)",
    "WB_FLOWS": "your deep workflows' flows (default ~/.config/workbench/flows)",
    "WB_ROLES": "your role cards (default ~/.config/workbench/roles)",
    "WB_STUDIO": "the studio folder: How you work, the paid limit (default ~/.config/workbench/studio)",
    "WB_BIN": "the wb the Claude Code mod runs (its calls only; Claude's own shell runs wb from PATH)",
    "WB_COMPACT_AT": "how far toward the engine's own compaction a driver's session compacts, a percentage (0: off)",
}
FILES = (
    ("$WB_HOME (~/.local/state/workbench)", "tasks, their worktrees and logs, notices, results, the web app's state"),
    ("~/.config/workbench/", "routes.json (the roles), models.json, commands.json, AGENTS.md, flows/, roles/, studio/"),
    ("$WB_SKILLS (~/.local/share/workbench/skills)", "the agents' skill library"),
    ("~/.local/share/bash-completion/completions/wb", "bash completion (wb setup; under $BASH_COMPLETION_USER_DIR "
     "or $XDG_DATA_HOME when set, as bash-completion reads it)"),
    ("~/.local/share/zsh/site-functions/_wb", "zsh completion (wb setup; add the directory to fpath)"),
    ("~/.config/fish/completions/wb.fish", "fish completion (wb setup; under $XDG_CONFIG_HOME when set)"),
    ("~/.local/share/man/man1/wb.1", "this page (wb setup)"),
)


# --- live names (wb complete) -----------------------------------------------------------------

def _dirs_with(root: Path, marker: str) -> list[str]:
    return [p.name for p in root.iterdir() if (p / marker).is_file()]


def _tasks() -> list[str]:
    from . import store
    return [n for n in _dirs_with(store.tasks_dir(), "status.json") if store.NAME_RE.match(n)]


def runs_dir() -> Path:
    """runs.runs_dir(), without importing runs (~60 ms a TAB): the test holds them equal."""
    from . import store
    return store.home() / "runs"


def schedules_dir() -> Path:
    """schedule.root(), likewise."""
    from . import store
    return store.home() / "schedules"


def flow_dirs() -> list[Path]:
    """runs.flow_places()'s directories but a repo's, likewise."""
    v = os.environ.get("WB_FLOWS")
    return [Path(v).expanduser() if v else Path.home() / ".config" / "workbench" / "flows",
            Path(__file__).resolve().parent.parent / "agent" / "flows"]


def _runs() -> list[str]:
    return _dirs_with(runs_dir(), "run.json")


def _flows() -> list[str]:
    return [p.stem for d in flow_dirs() if d.is_dir() for p in d.glob("*.json")]


def _cards() -> list[str]:
    from . import cards
    return cards.names()


def _roles() -> list[str]:
    from . import routes
    return list(routes.roles_of(routes.read()))


def _skills() -> list[str]:
    from . import skills
    lib = skills.library()
    return [md.parent.name for md in lib.glob("*/SKILL.md")] if lib.is_dir() else []


def _schedules() -> list[str]:
    return _dirs_with(schedules_dir(), "schedule.json")


def _models() -> list[str]:
    """The config's models (provider/model) and hosted.json's API ids: files only, never
    discover(), which asks each server."""
    from . import models
    out = []
    cfg = models.read_config()
    for pid, prov in models._providers_of(cfg).items():
        if isinstance(prov, dict) and isinstance(prov.get("models"), dict):
            out += [f"{pid}/{m}" for m in prov["models"]]
    out += list((models._read_hosted().get("models") or {}))
    return out


LIVE = {"tasks": _tasks, "runs": _runs, "flows": _flows, "roles": _roles, "cards": _cards,
        "models": _models, "skills": _skills, "schedules": _schedules}


def names(kind: str, prefix: str = "") -> list[str]:
    """``kind``'s names starting with ``prefix``, sorted, each one a shell can insert; [] on any
    error: a TAB never prints a traceback."""
    try:
        got = LIVE[kind]()
    except Exception:  # noqa: BLE001: a half-written file, a config that doesn't parse, anything
        return []
    return sorted({n for n in got if isinstance(n, str) and SAFE.match(n) and n.startswith(prefix)})


def live(argv: list[str]) -> int:
    """`wb complete <kind> [prefix]`: one name a line; always exit 0, nothing on a bad kind."""
    try:
        if 1 <= len(argv) <= 2:
            # cli.main's first step, skipped on this path: a `~` or relative WB_SKILLS, WB_ROLES or
            # WB_ROUTES listed nothing (2026-12-03 review)
            from . import store
            store.absolute_env()
            out = names(argv[0], argv[1] if len(argv) > 1 else "")
            if out:
                sys.stdout.write("\n".join(out) + "\n")
    except Exception:  # noqa: BLE001: a closed pipe, a bad encoding
        pass
    return 0


# --- the parser, as the scripts and the page read it -----------------------------------------

def _help(fmt, a) -> str:
    import argparse
    if not a.help or a.help == argparse.SUPPRESS:
        return ""
    try:
        h = fmt._expand_help(a)
    except (KeyError, TypeError, ValueError):
        h = a.help
    return " ".join(str(h).split())


def _spec(path: tuple, a) -> str:
    """What a value may be: "f" a file, "d" a directory, "w:<word,…>[@<kind>]" words and a
    live kind's names, "" anything."""
    kind = KINDS.get((path, a.dest))
    words: list[str] = []
    mv = a.metavar if isinstance(a.metavar, str) else ""
    if a.choices:
        words = [str(c) for c in a.choices]
    elif "|" in mv:
        words = [w for w in mv.split("|") if re.fullmatch(r"[a-z][a-z0-9-]*", w) and w not in KIND_WORDS]
    words = [w for w in words if SAFE.match(w) and "," not in w and "@" not in w]
    if kind or words:
        return "w:" + ",".join(words) + (f"@{kind}" if kind else "")
    if a.type in (int, float):
        return ""
    if mv:
        parts = set(re.split(r"[|\[\],]", mv))
        if "DIR" in parts:
            return "d"
        return "f" if parts & {"FILE", "PATH", "F"} else ""
    if a.dest in ("repo", "dir") and not a.help:
        return "d"
    h = a.help or ""
    if a.dest != "name" and re.search(r"\b(file|path)\b|^directory", h):
        return "d" if h.startswith("directory") else "f"
    return ""


def _count(a) -> list[str]:
    """A positional's slots: o one, q optional, m any number, p one or more."""
    n = a.nargs
    if n is None:
        return ["o"]
    if isinstance(n, int):
        return ["o"] * n
    return [{"?": "q", "*": "m", "+": "p"}.get(n, "m")]


def _takes(a) -> int:
    """An option's values: 0 none, 1 one (nargs None or ?), -1 several (*, +, a count, the
    rest): `--files a b`'s b is a value, not a positional (2026-12-03 review)."""
    n = a.nargs
    return 0 if n == 0 else 1 if n in (None, "?", 1) else -1


def tree() -> list[dict]:
    """Every parser of wb's, depth first: {path, parser, subs: [(name, help)], opts: [(strings,
    help, takes, spec)] (hidden ones help None: a value to skip, never offered; takes, _takes's),
    pos: [(slot, spec, name, help)]}. An alias (spend's savings) is a sub of its own, its node
    walked again."""
    import argparse
    from . import cli
    out = []

    def walk(p, path):
        # Python 3.14's argparse colours its usage and help when stdout is a terminal: `wb man`
        # in one wrote escape codes into wb.1 (groff: "invalid input character code 27"), and the
        # page then differed from wb update's, captured, so the two swapped (2026-12-03 review)
        if hasattr(p, "color"):
            p.color = False
        fmt = p._get_formatter()
        node = {"path": path, "parser": p, "subs": [], "opts": [], "pos": []}
        out.append(node)
        kids = []
        for a in p._actions:
            if isinstance(a, argparse._SubParsersAction):
                helps = {c.dest: _help(fmt, c) for c in a._choices_actions}
                for name, sp in a.choices.items():  # an alias has its command's help
                    h = helps.get(name) or next((helps.get(n, "") for n, q in a.choices.items() if q is sp), "")
                    node["subs"].append((name, h))
                    kids.append((sp, path + (name,)))
            elif a.option_strings:
                hidden = a.help == argparse.SUPPRESS
                node["opts"].append((tuple(a.option_strings), None if hidden else _help(fmt, a),
                                     _takes(a), _spec(path, a) if a.nargs != 0 else ""))
            elif a.help != argparse.SUPPRESS:
                for slot in _count(a):
                    node["pos"].append((slot, _spec(path, a), a.metavar or a.dest, _help(fmt, a)))
        for sp, sub in kids:
            walk(sp, sub)

    walk(cli.parser(), ())
    return out


def _short(text: str, n: int = 72) -> str:
    text = text.split("; ")[0].split(" (")[0] if len(text) > n else text
    return text if len(text) <= n else text[:n].rsplit(" ", 1)[0] + "..."


# --- the scripts ----------------------------------------------------------------------------

def _sq(text: str) -> str:
    """A POSIX shell single-quoted word."""
    return "'" + text.replace("'", "'\\''") + "'"


def _vopts(node) -> str:
    """`--opt=<spec>` for each option that takes a value, its spec after `*` when it takes several."""
    return " ".join(f"{s}={'*' if takes < 0 else ''}{spec}"
                    for strings, _, takes, spec in node["opts"] if takes for s in strings)


def _offered(node) -> list[tuple[str, str]]:
    return [(s, h) for strings, h, _, _ in node["opts"] if h is not None for s in strings]


def _pos(node) -> str:
    return " ".join(f"{slot}={spec}" for slot, spec, _, _ in node["pos"])


def _header(shell: str) -> str:
    from . import __version__
    return (f"# wb's {shell} completion, generated from its parser by `wb completion {shell}` "
            f"(workbench {__version__}).\n# wb setup writes it; the names a command takes come from "
            "`wb complete <kind>` at each TAB.\n")


def bash_script() -> str:
    cases = []
    for node in tree():
        key = " ".join(node["path"])
        cases.append(
            f"        {_sq(key)}) _wb_subs={_sq(' '.join(n for n, _ in node['subs']))}\n"
            f"            _wb_opts={_sq(' '.join(s for s, _ in _offered(node)))}\n"
            f"            _wb_vopts={_sq(_vopts(node))}\n"
            f"            _wb_pos={_sq(_pos(node))};;")
    return _header("bash") + _BASH.replace("@CASES@", "\n".join(cases))


_BASH = r"""
_wb_node() {
    case "$1" in
@CASES@
        *) _wb_subs= _wb_opts= _wb_vopts= _wb_pos=;;
    esac
}

_wb_vspec() {  # $1 an option: its value's spec, or status 1 for one that takes none
    case " $_wb_vopts " in
        *" $1="*) local r=" $_wb_vopts "; r=${r#* "$1"=}; printf '%s' "${r%% *}";;
        *) return 1;;
    esac
}

_wb_slot() {  # $1 the positional's index: its spec
    local n=$1 e
    for e in $_wb_pos; do
        case $e in
            [mp]=*) printf '%s' "${e#?=}"; return;;
        esac
        if [ "$n" -eq 0 ]; then printf '%s' "${e#?=}"; return; fi
        n=$((n - 1))
    done
}

_wb_words() {  # $1 a w: spec, $2 the word so far
    local s=${1#w:} k=
    case $s in *@*) k=${s##*@}; s=${s%@*};; esac
    if [ -n "$s" ]; then local IFS=,; printf '%s\n' $s; fi
    if [ -n "$k" ]; then command wb complete "$k" "$2" 2>/dev/null; fi
}

_wb_value() {  # $1 a spec (a leading * says the option takes several), $2 the word so far
    local IFS=$'\n' s=${1#\*} p k
    case $s in
        f) compopt -o filenames 2>/dev/null; COMPREPLY=($(compgen -f -- "$2"));;
        d) compopt -o filenames 2>/dev/null; COMPREPLY=($(compgen -d -- "$2"));;
        w:*) COMPREPLY=($(compgen -W "$(_wb_words "$s" "$2")" -- "$2"))
            # readline replaces only the text after a word's last ':' (a model id's), so each
            # name loses what comes before it, as bash-completion's __ltrim_colon_completions does
            if [[ $2 == *:* && $COMP_WORDBREAKS == *:* ]]; then
                p=${2%"${2##*:}"}
                for k in "${!COMPREPLY[@]}"; do COMPREPLY[k]=${COMPREPLY[k]#"$p"}; done
            fi;;
        *) COMPREPLY=();;
    esac
}

_wb_rejoin() {  # without bash-completion: COMP_WORDS as typed, readline's split at = and : undone
    local line=$COMP_LINE j w sp n
    words=()
    for ((j = 0; j <= COMP_CWORD && j < ${#COMP_WORDS[@]}; j++)); do
        w=${COMP_WORDS[j]} sp=
        while [[ $line == [[:space:]]* ]]; do line=${line:1}; sp=1; done
        line=${line:${#w}}
        n=${#words[@]}
        if [ "$n" -gt 0 ] && [ -z "$sp" ] && [[ $w == [=:]* || ${words[n-1]} == *[=:] ]]; then
            words[n-1]=${words[n-1]}$w
        else
            words[n]=$w
        fi
    done
    cword=$((${#words[@]} - 1)); cur=${words[cword]}
}

_wb() {
    local cur words cword
    if declare -F _get_comp_words_by_ref >/dev/null; then
        _get_comp_words_by_ref -n =: cur words cword
    else
        _wb_rejoin
    fi
    local node= pos=0 want= many= w i spec _wb_subs _wb_opts _wb_vopts _wb_pos
    _wb_node ""
    for ((i = 1; i < cword; i++)); do
        w=${words[i]}
        if [ -n "$want" ]; then  # an option's value; one that takes several, until the next option
            if [ -z "$many" ]; then want=; continue; fi
            case $w in -*) want= many=;; *) continue;; esac
        fi
        case $w in
            --*=*) continue;;
            -*) if spec=$(_wb_vspec "$w"); then
                    want=$w many=
                    case $spec in \**) many=1;; esac
                fi; continue;;
        esac
        case " $_wb_subs " in
            *" $w "*) node=${node:+$node }$w; pos=0; _wb_node "$node";;
            *) pos=$((pos + 1));;
        esac
    done
    if [ -n "$want" ] && { [ -z "$many" ] || [[ $cur != -* ]]; }; then
        _wb_value "$(_wb_vspec "$want")" "$cur"; return
    fi
    case $cur in
        --*=*) _wb_value "$(_wb_vspec "${cur%%=*}")" "${cur#*=}"; return;;
        -*) COMPREPLY=($(compgen -W "$_wb_opts" -- "$cur")); return;;
    esac
    if [ -n "$_wb_subs" ]; then
        COMPREPLY=($(compgen -W "$_wb_subs" -- "$cur")); return
    fi
    _wb_value "$(_wb_slot "$pos")" "$cur"
}

complete -F _wb wb
"""


def zsh_script() -> str:
    cases = []
    for node in tree():
        key = " ".join(node["path"])
        subs = " ".join(_sq(f"{n}:{_short(h)}") for n, h in node["subs"])
        opts = " ".join(_sq(f"{s}:{_short(h)}" if h else s) for s, h in _offered(node))
        cases.append(
            f"        {_sq(key)}) _wb_subs=({' '.join(_sq(n) for n, _ in node['subs'])})\n"
            f"            _wb_subs_d=({subs})\n"
            f"            _wb_opts_d=({opts})\n"
            f"            _wb_vopts={_sq(_vopts(node))}\n"
            f"            _wb_pos={_sq(_pos(node))};;")
    return "#compdef wb\n" + _header("zsh") + _ZSH.replace("@CASES@", "\n".join(cases))


_ZSH = r"""
_wb_node() {
    case "$1" in
@CASES@
        *) _wb_subs=() _wb_subs_d=() _wb_opts_d=() _wb_vopts= _wb_pos=;;
    esac
}

_wb_vspec() {
    case " $_wb_vopts " in
        *" $1="*) local r=" $_wb_vopts "; r=${r#* "$1"=}; print -r -- "${r%% *}";;
        *) return 1;;
    esac
}

_wb_slot() {
    local n=$1 e
    for e in ${=_wb_pos}; do
        case $e in
            [mp]=*) print -r -- "${e#?=}"; return;;
        esac
        if (( n == 0 )); then print -r -- "${e#?=}"; return; fi
        (( n-- ))
    done
}

_wb_value() {  # $1 a spec (a leading * says the option takes several); the word so far is $PREFIX
    local spec=${1#\*}
    case $spec in
        f) _files;;
        d) _files -/;;
        w:*)
            local s=${spec#w:} k=
            local -a vals
            if [[ $s == *@* ]]; then k=${s##*@}; s=${s%@*}; fi
            vals=(${(s:,:)s})
            if [[ -n $k ]]; then vals+=(${(f)"$(command wb complete $k $PREFIX 2>/dev/null)"}); fi
            compadd -a vals;;
        *) _message 'a value';;
    esac
}

_wb() {
    local node= pos=0 want= many= w i spec _wb_vopts _wb_pos
    local -a _wb_subs _wb_subs_d _wb_opts_d
    _wb_node ""
    for ((i = 2; i < CURRENT; i++)); do
        w=$words[i]
        if [[ -n $want ]]; then
            if [[ -z $many ]]; then want=; continue; fi
            if [[ $w == -* ]]; then want= many=; else continue; fi
        fi
        case $w in
            --*=*) continue;;
            -*) if spec=$(_wb_vspec "$w"); then
                    want=$w many=
                    [[ $spec == \** ]] && many=1
                fi; continue;;
        esac
        if (( ${_wb_subs[(Ie)$w]} )); then
            node=${node:+$node }$w; pos=0; _wb_node "$node"
        else
            (( pos++ ))
        fi
    done
    if [[ -n $want && ( -z $many || $PREFIX != -* ) ]]; then
        _wb_value "$(_wb_vspec "$want")"; return
    fi
    case $PREFIX in
        --*=*) local opt=${PREFIX%%=*}; compset -P '*='; _wb_value "$(_wb_vspec "$opt")"; return;;
        -*) _describe -t options 'wb option' _wb_opts_d; return;;
    esac
    if (( $#_wb_subs )); then
        _describe -t commands 'wb command' _wb_subs_d; return
    fi
    _wb_value "$(_wb_slot $pos)"
}

if [ "$funcstack[1]" = "_wb" ]; then
    _wb "$@"
else
    compdef _wb wb
fi
"""


def _fq(text: str) -> str:
    """A fish single-quoted word."""
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


def fish_script() -> str:
    cases = []
    for node in tree():
        key = " ".join(node["path"])
        subd = " ".join(f"{_fq(n)}\\t{_fq(_short(h))}" if h else _fq(n) for n, h in node["subs"])
        optd = " ".join(f"{_fq(s)}\\t{_fq(_short(h))}" if h else _fq(s) for s, h in _offered(node))
        vopts = " ".join(_fq(v) for v in _vopts(node).split())
        pos = " ".join(_fq(v) for v in _pos(node).split())
        cases.append(
            f"        case {_fq(key)}\n"
            f"            set -g __wb_subs {' '.join(_fq(n) for n, _ in node['subs'])}\n"
            f"            set -g __wb_subd {subd}\n"
            f"            set -g __wb_optd {optd}\n"
            f"            set -g __wb_vopts {vopts}\n"
            f"            set -g __wb_pos {pos}")
    return _header("fish") + _FISH.replace("@CASES@", "\n".join(cases))


_FISH = r"""
function __wb_node
    switch "$argv[1]"
@CASES@
        case '*'
            set -g __wb_subs; set -g __wb_subd; set -g __wb_optd; set -g __wb_vopts; set -g __wb_pos
    end
end

function __wb_vspec
    for e in $__wb_vopts
        if string match -q -- "$argv[1]=*" $e
            string sub -s (math (string length -- "$argv[1]") + 2) -- $e
            return 0
        end
    end
    return 1
end

function __wb_slot
    set -l n $argv[1]
    for e in $__wb_pos
        set -l c (string sub -l 1 -- $e)
        if contains -- $c m p; or test $n -eq 0
            string sub -s 3 -- $e
            return
        end
        set n (math $n - 1)
    end
end

function __wb_value  # a spec (a leading * says the option takes several), the word so far
    set -l spec (string replace -r '^\\*' '' -- "$argv[1]")
    switch "$spec"
        case f
            __fish_complete_path "$argv[2]"
        case d
            __fish_complete_directories "$argv[2]"
        case 'w:*'
            set -l s (string sub -s 3 -- $spec)
            set -l k
            if string match -q -- '*@*' $s
                set k (string replace -r '.*@' '' -- $s)
                set s (string replace -r '@.*' '' -- $s)
            end
            if test -n "$s"
                string split , -- $s
            end
            if test -n "$k"
                command wb complete $k "$argv[2]" 2>/dev/null
            end
    end
end

function __wb_complete
    set -l toks (commandline -xpc 2>/dev/null; or commandline -opc)
    set -l cur (commandline -ct)
    set -e toks[1]
    __wb_node ''
    set -l node ''
    set -l pos 0
    set -l want ''
    set -l many ''
    for w in $toks
        if test -n "$want"
            if test -z "$many"
                set want ''
                continue
            end
            if string match -q -- '-*' $w
                set want ''
                set many ''
            else
                continue
            end
        end
        switch $w
            case '--*=*'
                continue
            case '-*'
                if __wb_vspec $w >/dev/null
                    set want $w
                    set many ''
                    if string match -qr '^\\*' -- (__wb_vspec $w)
                        set many 1
                    end
                end
                continue
        end
        if contains -- $w $__wb_subs
            set node (string trim -- "$node $w")
            set pos 0
            __wb_node $node
        else
            set pos (math $pos + 1)
        end
    end
    if test -n "$want"; and begin; test -z "$many"; or not string match -q -- '-*' "$cur"; end
        set -l spec (__wb_vspec $want)
        __wb_value "$spec" "$cur"
        return
    end
    switch "$cur"
        case '--*=*'
            set -l opt (string replace -r '=.*' '' -- $cur)
            set -l spec (__wb_vspec $opt)
            for v in (__wb_value "$spec" (string replace -r '^[^=]*=' '' -- $cur))
                echo $opt=$v
            end
            return
        case '-*'
            printf '%s\n' $__wb_optd
            return
    end
    if test (count $__wb_subs) -gt 0
        printf '%s\n' $__wb_subd
        return
    end
    set -l spec (__wb_slot $pos)
    __wb_value "$spec" "$cur"
end

complete -c wb -f -a '(__wb_complete)'
"""


def script(shell: str) -> str:
    return {"bash": bash_script, "zsh": zsh_script, "fish": fish_script}[shell]()


# --- the man page -----------------------------------------------------------------------------

def _roff(text: str, opt: bool = False) -> str:
    """Text for a troff line: backslashes escaped, a non-ASCII character as \\[uXXXX], hyphens
    in an option's spelling as \\- (copied as typed), and a leading . or ' kept as text."""
    out = []
    for ch in text.replace("\\", "\\e"):
        if ord(ch) > 127:
            out.append(f"\\[u{ord(ch):04X}]")
        elif ch == "-" and opt:
            out.append("\\-")
        else:
            out.append(ch)
    s = "".join(out)
    return "\\&" + s if s[:1] in (".", "'") else s


def _usage(node) -> str:
    """A command's synopsis as argparse prints it, the words of its path in bold."""
    p = node["parser"]
    u = " ".join(p.format_usage().split())
    u = u[len("usage: "):] if u.startswith("usage: ") else u
    head = " ".join(("wb",) + node["path"])
    rest = u[len(head):] if u.startswith(head) else u
    # a choice list ({serve,url,…}) is one word to troff: past the page width it "cannot adjust line"
    # (wb chat's, once #1705 added owed, 2026-12-04), so each comma is a place it may break (\\:)
    rest = _roff(rest, True).replace(",", ",\\:")  # outside the f-string: 3.11 refuses a backslash there
    return f"\\fB{_roff(head, True)}\\fR{rest}"


def man_page() -> str:
    from . import __version__, ocplugin
    nodes = tree()
    top = nodes[0]["parser"]
    desc = (top.description or "").strip().split("\n\n")
    name = desc[0].split(":", 1)[-1].strip().rstrip(".")
    out = [f'.TH WB 1 "" "workbench {_roff(__version__)}" "User Commands"',
           ".SH NAME", f"wb \\- {_roff(name)}",
           ".SH SYNOPSIS", ".B wb", ".I command", "[\\fIoptions\\fR]",
           ".br", ".B wb", "[\\fB\\-h\\fR|\\fB\\-\\-help\\fR] [\\fB\\-\\-version\\fR]",
           ".SH DESCRIPTION", _roff(PITCH)]
    for para in desc[1:]:
        out += [".PP", _roff(" ".join(para.split()))]
    out += [".PP", "Every command takes \\fB\\-h\\fR for its own help. Shell completion: "
            "\\fBwb completion bash\\fR|\\fBzsh\\fR|\\fBfish\\fR; \\fBwb setup\\fR installs it and this page.",
            ".SH COMMANDS"]
    seen = set()
    for node in nodes[1:]:
        if id(node["parser"]) in seen:
            continue
        seen.add(id(node["parser"]))
        parent = next(n for n in nodes if n["path"] == node["path"][:-1])
        aliases = [n for n, _ in parent["subs"] if n != node["path"][-1]
                   and next(x for x in nodes if x["path"] == parent["path"] + (n,))["parser"] is node["parser"]]
        helps = dict(parent["subs"])
        # a usage line left-aligned (.na, then .ad back): justified, a long option list with few
        # break points makes troff warn "cannot adjust line" (#1711's --wait, 2026-12-04)
        out += [f'.SS "{_roff(" ".join(("wb",) + node["path"]))}"', ".na", _usage(node), ".ad"]
        h = helps.get(node["path"][-1], "")
        if h or aliases:
            out += [".PP", _roff(h + (f" (also: wb {' '.join(node['path'][:-1] + (aliases[0],))})"
                                       if aliases else ""))]
        for slot, _, pname, ph in node["pos"]:
            if ph:
                out += [".TP", f"\\fI{_roff(str(pname), True)}\\fR", _roff(ph)]
        for strings, oh, takes, _ in node["opts"]:
            if oh is None or strings[-1] == "--help":
                continue
            act = next(a for a in node["parser"]._actions if tuple(a.option_strings) == strings)
            mv = act.metavar or act.dest.upper()
            if isinstance(mv, tuple):
                mv = " ".join(mv)
            word = ", ".join(f"\\fB{_roff(s, True)}\\fR" for s in strings)
            if takes:
                word += f" \\fI{_roff(str(mv), True)}\\fR"
            out += [".TP", word] + ([_roff(oh)] if oh else [])
    out.append(".SH ENVIRONMENT")
    for var in env_vars():
        out += [".TP", f"\\fB{var}\\fR", _roff(ENV_HELP[var])]
    out.append(".SH FILES")
    for path, what in FILES:
        out += [".TP", f"\\fI{_roff(path, True)}\\fR", _roff(what)]
    out += [".SH SEE ALSO", "\\fBgit\\fR(1), \\fBman\\fR(1)", ".PP",
            _roff(f"https://github.com/{ocplugin.REPO}: README.md, and ARCHITECTURE.md for every command, "
                  "flag and file in full.")]
    return "\n".join(out) + "\n"


def env_vars() -> list[str]:
    """store.PATH_VARS's own (WB_), then the mod's: what a user sets, never the tests'."""
    from . import store
    return [v for v in store.PATH_VARS if v.startswith("WB_")] + ["WB_BIN", "WB_COMPACT_AT"]


# --- where they go ----------------------------------------------------------------------------

def _xdg(var: str, default: str) -> Path:
    """An XDG base directory: the variable when it is absolute (the spec ignores a relative
    one), else ``default`` under HOME."""
    v = os.environ.get(var, "")
    return Path(v) if os.path.isabs(v) else Path.home() / default


def bash_dir() -> Path:
    """bash-completion 2's user directory, as its loader computes it: the first of
    $BASH_COMPLETION_USER_DIR (a `:` list), else $XDG_DATA_HOME/bash-completion, then
    completions/. Under HOME alone, a user who set either got a file bash never read, and
    wb doctor called it current (2026-12-03 review)."""
    first = os.environ.get("BASH_COMPLETION_USER_DIR", "").split(":")[0]
    return (Path(first).expanduser() if first else _xdg("XDG_DATA_HOME", ".local/share") / "bash-completion") / "completions"


def zsh_dir() -> Path:
    """wb's own fpath directory (zsh has no user one): named in zsh_hint, so under HOME always."""
    return Path.home() / ".local" / "share" / "zsh" / "site-functions"


def targets() -> list[tuple[str, Path]]:
    """(what, path) where each shell and man look for a user's, on Linux and macOS alike:
    bash_dir(), zsh_dir(), fish's ($XDG_CONFIG_HOME/fish, else ~/.config/fish) and
    ~/.local/share/man, which man finds beside ~/.local/bin on PATH (XDG_DATA_HOME never moves
    it). The tests' Base clears those variables, so a temp HOME holds every write."""
    return [("bash", bash_dir() / "wb"),
            ("zsh", zsh_dir() / "_wb"),
            ("fish", _xdg("XDG_CONFIG_HOME", ".config") / "fish/completions/wb.fish"),
            ("man", Path.home() / ".local/share/man/man1/wb.1")]


def _have(shell: str) -> bool:
    return shutil.which(shell) is not None


def wanted() -> list[tuple[str, Path]]:
    """targets() but a shell's that isn't on PATH and has no file there yet: setup made
    ~/.config/fish and ~/.local/share/zsh on machines with neither (2026-12-03 review)."""
    return [(w, p) for w, p in targets() if w == "man" or _have(w) or p.exists()]


def render(what: str) -> str:
    return man_page() if what == "man" else script(what)


def _differs(path: Path, text: str) -> bool | None:
    """True when ``path`` holds other text, None when it is missing."""
    try:
        return path.read_text(encoding="utf-8") != text
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError):
        return True


def _tilde(path: Path) -> str:
    try:
        return "~/" + str(path.relative_to(Path.home()))
    except ValueError:
        return str(path)


def _shell_is(name: str) -> bool:
    return os.path.basename(os.environ.get("SHELL", "")) == name


def zsh_rc() -> Path:
    return Path(os.environ.get("ZDOTDIR") or Path.home()) / ".zshrc"


def zsh_unset() -> bool:
    """Whether zsh is the user's shell and its startup files never add zsh_dir() to fpath (nor
    FPATH has it): read, never run, as an interactive zsh's startup would be."""
    if not _shell_is("zsh"):
        return False
    d = str(zsh_dir())
    if d in os.environ.get("FPATH", "").split(":"):
        return False
    zdot = zsh_rc().parent
    for f in (".zshenv", ".zshrc", ".zprofile"):
        try:
            if ".local/share/zsh/site-functions" in (zdot / f).read_text(errors="replace"):
                return False
        except OSError:
            continue
    return True


def zsh_hint() -> str:
    return (f"--  zsh: add fpath=({_tilde(zsh_dir())} $fpath) to {_tilde(zsh_rc())}, before compinit, "
            "for wb's completion")


# bash-completion 2's loader, where the systems wb runs on put it: only it reads bash_dir(). Its
# 1.x (Homebrew's bash-completion, for macOS's bash 3.2) and a bash without it never do, and wb's
# file sat unread while setup said it was written and doctor said current (2026-12-03 review)
BASH_LOADERS = ("/usr/share/bash-completion/bash_completion", "/usr/local/share/bash-completion/bash_completion",
                "/opt/homebrew/share/bash-completion/bash_completion",
                "/opt/local/share/bash-completion/bash_completion",
                "/run/current-system/sw/share/bash-completion/bash_completion")


def bash_rc() -> str:
    return "~/.bash_profile" if sys.platform == "darwin" else "~/.bashrc"  # macOS's terminals log in


def bash_unloaded() -> bool:
    """Whether bash is the user's shell and nothing loads bash_dir()'s file: no bash-completion 2
    (or macOS's /bin/bash, 3.2, which it doesn't run on) and no startup file sourcing it."""
    if not _shell_is("bash"):
        return False
    for f in (".bashrc", ".bash_profile", ".bash_login", ".profile"):
        try:
            if "completions/wb" in (Path.home() / f).read_text(errors="replace"):
                return False
        except OSError:
            continue
    if sys.platform == "darwin" and os.path.realpath(os.environ["SHELL"]) == "/bin/bash":
        return True
    return not any(os.path.isfile(p) for p in BASH_LOADERS)


def bash_fix() -> str:
    return f"add . {_tilde(bash_dir() / 'wb')} to {bash_rc()}"


def bash_hint() -> str:
    return f"--  bash: {bash_fix()} for wb's completion (no bash-completion 2 here loads it)"


def install(refresh: bool = False) -> list[str]:
    """Write each of wanted() whose text differs, silently: one `--` line naming what was
    written, and zsh_hint() or bash_hint() when that shell's was and nothing loads it.
    ``refresh`` (wb update's, through the updated code): only the files already there. A file
    that can't be written is said, never a failure of setup.

    In the operator's log (console.py, 2026-12-06), from `completion`: a VERBOSE line for each
    file with what became of it, and a NORMAL one for a file that could not be written (wb setup
    and wb update print that among their `--` lines, and nothing kept it). The log's module is
    imported here, never at this module's top: `wb complete` (live, bin/wb's fast path at every
    TAB) loads this module and must load nothing more."""
    from . import console, store
    wrote, failed = [], []
    for what, path in wanted():
        text = render(what)
        state = _differs(path, text)
        if state is False or (refresh and state is None):
            console.detail("completion", "file unchanged" if state is False else
                           "file not there: a refresh writes only the files already there",
                           what=what, file=console.where(path))
            continue
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            store.replace_bytes(path, text.encode("utf-8"))
            wrote.append(what)
            console.detail("completion", "file written", what=what, file=console.where(path),
                           was="missing" if state is None else "other text", refresh="yes" if refresh else None)
        except OSError as e:
            failed.append(f"{path}: {e.strerror or e}")
            console.say("completion", "a file could not be written", what=what, file=console.where(path),
                        why=f"{type(e).__name__}: [Errno {e.errno}] {console.foreign(e.strerror or '')}")
    lines = []
    if wrote:
        shells = [w for w in wrote if w != "man"]
        said = " and ".join(x for x in (f"{', '.join(shells)} completion" if shells else "",
                                         "the man page wb(1)" if "man" in wrote else "") if x)
        lines.append(f"--  wrote wb's {said}")
    if failed:
        lines.append(f"--  couldn't write wb's completion: {'; '.join(failed)}")
    if "zsh" in wrote and zsh_unset():
        lines.append(zsh_hint())
    if "bash" in wrote and bash_unloaded():
        lines.append(bash_hint())
    return lines


def doctor_line() -> tuple[bool, str]:
    """(current, line) for wb doctor: ok when each of wanted() is as this wb writes it, else `--`
    with what is missing or out of date (never BAD: completion is a convenience)."""
    missing, stale = [], []
    found = wanted()
    for what, path in found:
        state = _differs(path, render(what))
        if state is None:
            missing.append(what)
        elif state:
            stale.append(what)
    if not missing and not stale:
        shells = [w for w, _ in found if w != "man"]
        notes = ([f"zsh's fpath lacks {_tilde(zsh_dir())}"] if "zsh" in shells and zsh_unset() else []) + \
                ([f"bash never loads it: {bash_fix()}"] if "bash" in shells and bash_unloaded() else [])
        what = f"shell completion ({', '.join(shells)}) and man page wb(1) are" if shells else "man page wb(1) is"
        return True, f"{what} current" + "".join(f"; {n}" for n in notes)
    said = "; ".join(x for x in (f"missing: {', '.join(missing)}" if missing else "",
                                 f"out of date: {', '.join(stale)}" if stale else "") if x)
    return False, f"shell completion and man page: {said} (wb setup writes them)"
