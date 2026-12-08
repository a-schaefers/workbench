"""Role cards (#1278): what makes an agent a finder, a verifier, a judge or a fixer.

A card is OpenCode agent Markdown: a frontmatter, then the role's instructions. The user's own in
`$WB_ROLES` (~/.config/workbench/roles/) come before the shipped ones in agent/roles/. A report
card's body stands in HANDBOOK.md's place (context.handbook_text), as agent/WRITING.md does for
the writing role: a judge with no tools doesn't read the 5.8 KB coding handbook. A code card's
body is appended to HANDBOOK under `## Your role`. Its `steps` go on the task's own wb-code agent
entry (runner.rules_env), so the layer's denies still come last (#1290).

A card is also a role (#1652, 2026-11-28, "one list of roles"): the shipped ones are routes.WORKFLOW's,
listed in wb route and Settings, and a task of card X runs on role X's model (role_for): X's own
row in routes.json, else the role X follows (routes.follow_of: WORKFLOW's, which took over the
shipped cards' `role` key). The card stays the role's built-in definition: its instructions,
tools, schema, skills, MCP servers and question budget.

Frontmatter keys: `description`, `tools` (read, none or code; `readonly` is read), `schema` (a
name in schema_path's places, or a file), `steps`, `skills`, `ask` (questions; 0 for reports),
`role` (no longer written, #1652: a user's card from before keeps it, read as the migration, the
role it follows while it has no model of its own; routes.all_roles), `est` ({in, out, min}: one item's tokens and minutes, the run's estimate),
`mcp` (#1463 P8: the user's MCP servers this role may use, of those commands.json gives the repo;
missing: all of them, `[]`: none; a card narrows that allow-list, never widens it: `narrow_mcp`).
`permissions` and `model` are dropped and said: a card never lifts a deny nor picks a model.

`profile` (the orchestrator's door, 2026-12-07, Phase 7 of the 2026-12-06 plan, its 4.4; door.py):
a sandbox profile's name. Such a card's task runs as a sandboxed conversation's turn does, in the
profile's empty lane with its one MCP server and the profile's role's model, never a task's lane,
and only its checked object leaves. So it is a report card with no tools of its own (`tools`
none), no `skills`, `mcp` or `steps` (none reach the empty lane) and no questions (`ask` 0); and
on a profile that holds the user's data (its model not "any", or "private": true: mail) its schema
may carry no free text (schema.free_text, `door_refusal`), refused here by the offending path and again at the
task's start and its turn. A card with a profile is no role (it runs on the profile's role).

`server_tools` (a door card's alone, 2026-12-07): which of its profile's server's tools the agent may
call, by their bare names (`[mail_list, mail_read]`); missing: all of them. The layer denies the
server's others (context.profile_rules), since a card's words are no guard: a mail-triage run on a
local model answered right and also called `<server>_mail_draft` once, writing a draft into the
owner's outbox, although the card said to use only the list and read tools.
"""
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import routes, schema

PKG_ROOT = Path(__file__).resolve().parent.parent
SHIPPED = PKG_ROOT / "agent" / "roles"
SCHEMAS = PKG_ROOT / "agent" / "schemas"
BODY_MAX = 3000  # bytes of a card's body: it is in every prompt of its role (prefill time)
TOOLS = ("read", "none", "code")
KEYS = ("description", "tools", "schema", "steps", "skills", "ask", "role", "est", "from", "mcp", "profile",
        "server_tools")
DOOR_NOT = ("skills", "mcp", "steps", "role")  # a card with a `profile` can't have these: none reach its empty lane
# a door card's `server_tools` entry: an MCP tool's bare name, as its server lists it (no `*`, no
# space: each becomes an OpenCode rule's action, `<server>_<tool>`, which a `*` would widen)
TOOL_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}\Z")
DROPPED = ("permissions", "permission", "model")  # a card's own: never the task's
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}\Z")
# The operator's log (console.py, 2026-12-06). Imported inside the functions that say something,
# never at the top: completion.live lists the cards on every TAB (names), and it imports no log.
# src `run`: a card is a deep workflow's part (#1278).
_SAID: dict = {}  # what this process said of a card or a schema last (_news)


def _news(what: str, said: str) -> bool:
    """Whether ``said`` is news of ``what`` in this process. A card is loaded again and again (a
    run's driver reads each stage's role every pass, Settings every listing): the log says which
    file it was, or why it couldn't be read, once, and again only when that changes."""
    if _SAID.get(what) == said:
        return False
    if len(_SAID) >= 512:
        _SAID.clear()
    _SAID[what] = said
    return True


def _say_used(kind: str, name: str, path: Path) -> None:
    """Which file a card or a schema is, VERBOSE: the user's own, or the shipped one."""
    from . import console
    if console.verbose() and _news(f"{kind}:{name}", str(path)):
        console.detail("run", f"{kind} used", name=name, file=console.where(path),
                       where="shipped" if PKG_ROOT in path.parents else "yours")


def _say_unread(kind: str, what, e) -> None:
    """A card, schema or shipped copy a caller went on without (legacy_role's None, a listing's
    `(unreadable)`, a mark left off), VERBOSE: `load` says why where the card is to run."""
    from . import console
    if console.verbose() and _news(f"unread:{kind}:{what}", said := console.err(e)):
        console.detail("run", f"{kind} can't be read: gone on without it", name=console.where(what), err=said)


@dataclass
class Card:
    name: str
    path: Path
    description: str = ""
    tools: str = "read"
    schema: str | None = None
    steps: int | None = None
    skills: list = field(default_factory=list)
    ask: int | None = None
    role: str | None = None
    est: dict = field(default_factory=dict)
    mcp: list | None = None  # None: every server commands.json gives the repo (#1463 P8)
    profile: str | None = None  # a sandbox profile's name: the orchestrator's door (door.py)
    server_tools: list | None = None  # a door card's: its server's tools the agent may call; None: all
    body: str = ""
    dropped: list = field(default_factory=list)  # the keys a card may not set, said at load

    @property
    def report(self) -> bool:
        return self.tools != "code"


def roles_dir() -> Path:
    v = os.environ.get("WB_ROLES")
    return Path(v).expanduser() if v else Path.home() / ".config" / "workbench" / "roles"


def card_path(name: str) -> Path | None:
    """Card ``name``'s file: the user's first, then the shipped one; a path ending .md as given."""
    if name.endswith(".md") or "/" in name:
        p = Path(name).expanduser()
        return p if p.is_file() else None
    if not NAME_RE.match(name):
        return None
    for d in (roles_dir(), SHIPPED):
        if (d / f"{name}.md").is_file():
            return d / f"{name}.md"
    return None


def names() -> list[str]:
    """Every card a flow or wb start can name: the user's and the shipped ones."""
    return sorted({p.stem for d in (roles_dir(), SHIPPED) if d.is_dir() for p in d.glob("*.md")
                   if NAME_RE.match(p.stem)})


def _scalar(v: str):
    v = v.strip()
    if not v:
        return ""
    if v[0] in "[{":
        try:
            return json.loads(v)
        except ValueError:
            return _flow(v)
    if (v[0] == v[-1]) and v[0] in "\"'" and len(v) > 1:
        return v[1:-1]
    if re.fullmatch(r"-?\d+", v):
        return int(v)
    if re.fullmatch(r"-?\d+\.\d*", v):
        return float(v)
    if v in ("true", "false"):
        return v == "true"
    if v in ("null", "~"):
        return None
    return v


def _flow(v: str):
    """YAML's flow style, as OpenCode's agent files write it: `{in: 60000, out: 4000}` or
    `[a, b]`, one level deep."""
    inner = v[1:-1].strip()
    parts = [p.strip() for p in inner.split(",") if p.strip()] if inner else []
    if v[0] == "[":
        return [_scalar(p) for p in parts]
    out = {}
    for p in parts:
        k, _, val = p.partition(":")
        out[k.strip().strip("\"'")] = _scalar(val)
    return out


def parse(text: str) -> tuple[dict, str]:
    """(frontmatter, body) of a card: `key: value` lines between `---` lines, a value plain, quoted,
    JSON or flow style, or a block of `  key: value` lines under a bare `key:`."""
    if not text.startswith("---"):
        return {}, text
    head, sep, body = text[3:].partition("\n---")
    if not sep:
        return {}, text
    front: dict = {}
    last = None
    for line in head.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line[:1] in " \t" and last is not None and isinstance(front.get(last), dict):
            k, _, v = line.strip().partition(":")
            if line.strip().startswith("- "):
                continue
            front[last][k.strip()] = _scalar(v)
            continue
        if line[:1] in " \t" and last is not None and line.strip().startswith("- "):
            if not isinstance(front.get(last), list):
                front[last] = []
            front[last].append(_scalar(line.strip()[2:]))
            continue
        k, _, v = line.partition(":")
        last = k.strip()
        front[last] = _scalar(v) if v.strip() else {}
    return front, body.split("\n", 1)[1] if "\n" in body else ""


def load(name: str) -> Card:
    """Card ``name`` (card_path), checked; RuntimeError with what is wrong."""
    path = card_path(name)
    if path is None:
        raise RuntimeError(f"no role card {name!r} ({roles_dir()} or {SHIPPED}; known: "
                           f"{', '.join(names()) or 'none'})")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise RuntimeError(f"{path}: {e}") from None
    front, body = parse(text)
    stem = path.stem
    if not NAME_RE.match(stem):
        raise RuntimeError(f"{path}: a card's name is lowercase letters, digits and hyphens")
    unknown = [k for k in front if k not in KEYS and k not in DROPPED]
    if unknown:
        raise RuntimeError(f"{path}: unknown key(s) {', '.join(unknown)} (a card takes {', '.join(KEYS)})")
    tools = front.get("tools", "read")
    tools = "read" if tools == "readonly" else tools
    if tools not in TOOLS:
        raise RuntimeError(f"{path}: tools is read, none or code, not {tools!r}")
    if len(body.encode()) > BODY_MAX:
        raise RuntimeError(f"{path}: the card's text is {len(body.encode()):,} bytes, over {BODY_MAX:,}: "
                           "it is in every prompt of its role; move the rest to a skill")
    role = front.get("role")
    if role is not None and role not in (roles := routes.all_roles()):  # the user's own too (#1625)
        raise RuntimeError(f"{path}: role is one of {', '.join(roles)}, not {role!r}")
    steps, ask = front.get("steps"), front.get("ask")
    for k, v in (("steps", steps), ("ask", ask)):
        if v is not None and not (isinstance(v, int) and not isinstance(v, bool) and v >= 0):
            raise RuntimeError(f"{path}: {k} is a whole number")
    est = front.get("est") or {}
    if not isinstance(est, dict) or any(k not in ("in", "out", "min") or not isinstance(v, (int, float))
                                        or isinstance(v, bool) or v < 0 for k, v in est.items()):
        raise RuntimeError(f"{path}: est is {{in, out, min}}: tokens in, out and minutes per item")
    skills = front.get("skills") or []
    if isinstance(skills, str):
        skills = [s.strip() for s in skills.split(",") if s.strip()]
    mcp = front.get("mcp")
    if isinstance(mcp, str):
        mcp = [s.strip() for s in mcp.split(",") if s.strip()]
    if mcp == {}:  # a bare `mcp:` with no list under it
        mcp = []
    if mcp is not None and not (isinstance(mcp, list) and all(isinstance(n, str) and n for n in mcp)):
        raise RuntimeError(f"{path}: mcp is a list of the MCP server names commands.json gives")
    sch = front.get("schema")
    if tools != "code" and not sch:
        raise RuntimeError(f"{path}: a report card (tools {tools}) names its schema")
    if sch is not None and schema_path(str(sch)) is None:
        raise RuntimeError(f"{path}: no schema {sch!r} ({schemas_dirs_said()})")
    profile = front.get("profile")
    server_tools = None
    if profile is None and "server_tools" in front:
        raise RuntimeError(f"{path}: server_tools names a sandbox profile's server's tools: only a card with a "
                           "profile (a door card) takes it")
    if profile is not None:
        tools = _door_keys(path, front, profile)
        server_tools = _server_tools(path, front)
        if why := door_refusal(stem, profile, load_schema(str(sch))):
            raise RuntimeError(f"{path}: {why}")
    _say_used("card", stem, path)
    return Card(name=stem, path=path, description=str(front.get("description") or ""), tools=tools,
                schema=str(sch) if sch else None, steps=steps, skills=list(skills),
                ask=ask, role=role, est=dict(est), mcp=list(mcp) if mcp is not None else None,
                profile=profile, server_tools=server_tools, body=body.strip() + "\n",
                dropped=[k for k in front if k in DROPPED])


def _door_keys(path: Path, front: dict, profile) -> str:
    """A card with a `profile`'s other keys, checked (the module's note): its tools, `none`.
    RuntimeError with what is wrong."""
    from . import profiles
    if not profiles.valid_name(profile):
        raise RuntimeError(f"{path}: profile is a sandbox profile's name ({profiles.NAME_SAID}; wb profiles lists them)")
    if front.get("tools", "none") != "none":
        raise RuntimeError(f"{path}: a card with a profile has no tools of its own, only its profile's server's: "
                           "tools none, or no tools key")
    if given := [k for k in DOOR_NOT if k in front]:
        raise RuntimeError(f"{path}: a card with a profile can't set {', '.join(given)}: its agent runs in the "
                           "profile's empty lane, on the profile's role, with its one server's tools alone")
    if front.get("ask") not in (None, 0):
        raise RuntimeError(f"{path}: a card with a profile asks no questions (ask 0): its agent has no ask_reviewer")
    return "none"


def _server_tools(path: Path, front: dict) -> list | None:
    """A door card's `server_tools`, checked: None when it has none (every tool of its server),
    else a non-empty list of tool names (TOOL_RE), without repeats. RuntimeError naming the card."""
    if "server_tools" not in front:
        return None
    v = front["server_tools"]
    if isinstance(v, str):
        v = [s.strip() for s in v.split(",") if s.strip()]
    if not (isinstance(v, list) and v and all(isinstance(n, str) and TOOL_RE.match(n) for n in v)):
        raise RuntimeError(f"{path}: server_tools is a non-empty list of its profile's server's tool names, bare "
                           "(letters, digits, _ and -; no server prefix, no *), e.g. [mail_list, mail_read]")
    return list(dict.fromkeys(v))


def holds_data(p) -> bool:
    """Whether profile ``p`` holds the user's data: its model anything but "any" (mail's
    "local"), or "private": true (mail on an API model, owner 2026-12-07), as
    context.profile_refused reads it (context.profile_holds_data, the one rule; the plan's 4.4:
    mail through the door only with no free text). A profile that can't be read counts as one
    that does."""
    from . import context  # only here: context imports half of wb
    return context.profile_holds_data(p)


def door_refusal(card: str, profile: str, doc: dict) -> str:
    """Why card ``card`` on profile ``profile`` can't have result schema ``doc``, or "": a
    profile that holds the user's data (holds_data) takes a schema with no free text alone
    (schema.free_text), said with the first offending path. A profile with no file yet is held
    to that rule too: nothing says it holds nothing (its task's start asks again, the file there)."""
    from . import profiles
    p = profiles.load(profile)
    if p.ok and not holds_data(p):
        return ""
    if not (free := schema.free_text(doc)):
        return ""
    whose = (f"profile {profile} holds your data (its model is {p.model}"
             + (', and it is "private"' if getattr(p, "private", False) is True else "") + ")" if p.ok else
             f"profile {profile} can't be read, so it counts as one that holds your data")
    more = f" (and {len(free) - 1} more)" if len(free) > 1 else ""
    return (f"card {card}: {whose}, so its result may carry no free text, only ids, counts, dates, yes/no "
            f"and fixed choices: {free[0]}{more}")


def role_for(card: "Card") -> str:
    """The role whose model a task of ``card`` runs on (#1652): role card.name when it has a model
    of its own (a deep workflow's row, or a role of the user's own by that name), else the one it
    follows: its legacy `role` key (a user's card from before #1652), else routes.WORKFLOW's,
    else significant."""
    return routes.run_as(card.name, card.role)


def legacy_role(name: str) -> str | None:
    """Card ``name``'s `role` key, which only a user's card from before #1652 has; None when it has
    none or can't be read (load says why where it runs)."""
    try:
        return load(name).role
    except RuntimeError as e:
        from . import console
        if console.verbose() and card_path(name) is not None:  # no card by the name is no news: most roles have none
            _say_unread("card", name, e)
        return None


def said_overridden(card: "Card") -> str:
    """The line when the card's legacy `role` key no longer decides (#1652): its role has a model of
    its own now, which its tasks run on; "" otherwise."""
    if not card.role or card.role == card.name or role_for(card) != card.name:
        return ""
    return (f"note: card {card.name} names role {card.role} (from before roles held the cards' models): "
            f"{card.name} has a model of its own now (wb route {card.name}), which its tasks run on")


def narrow_mcp(card: "Card | None", allowed: list[str]) -> tuple[list[str], list[str]]:
    """The servers a task of ``card`` gets of ``allowed`` (commands.json's for its repo,
    context.mcp_names), and the card's names that list doesn't give, left out (#1463 P8): a card
    narrows the user's allow-list, never widens it. No card, or one with no `mcp`: all of them."""
    if card is None or card.mcp is None:
        return list(allowed), []
    return [n for n in allowed if n in card.mcp], [n for n in card.mcp if n not in allowed]


def schema_dirs() -> list[Path]:
    """Where a schema named by a card or flow is looked for: the user's, then the shipped ones."""
    return [roles_dir() / "schemas", SCHEMAS]


def schemas_dirs_said() -> str:
    return " or ".join(str(d) for d in schema_dirs())


def schema_path(name: str) -> Path | None:
    """A schema's file: a name (findings) in schema_dirs, or a path to a .json file."""
    if name.endswith(".json") or "/" in name:
        p = Path(name).expanduser()
        return p if p.is_file() else None
    if not NAME_RE.match(name):
        return None
    return next((d / f"{name}.json" for d in schema_dirs() if (d / f"{name}.json").is_file()), None)


def load_schema(name: str) -> dict:
    """Schema ``name`` (schema_path), checked (schema.valid); RuntimeError with what is wrong."""
    path = schema_path(name)
    if path is None:
        raise RuntimeError(f"no schema {name!r} ({schemas_dirs_said()})")
    _say_used("schema", name, path)
    return schema.load(path)


# --- shipped ones shadowed (#1295): copy to customize, reset, and the drift said -----------------

def blob_sha(data: bytes) -> str:
    """git's blob id of ``data`` (`git hash-object`), with no git: a copy's `from`."""
    import hashlib
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def shadow_mark(mine: Path, shipped: Path, recorded: str | None) -> str:
    """How the user's ``mine`` stands to the shipped file of its name: "" when nothing is shipped
    by it, else `shadows shipped`, and `shipped changed since` when the shipped file's blob is no
    longer the one its copy recorded (``recorded``, its `from`); a copy by hand records none."""
    if not shipped.is_file():
        return ""
    try:
        now = blob_sha(shipped.read_bytes())
    except OSError as e:
        _say_unread("shipped copy", shipped, e)
        return "shadows shipped"
    return "shadows shipped" + ("; shipped changed since" if recorded and recorded != now else "")


def recorded_from(path: Path) -> str | None:
    """A user's card's or schema's or flow's `from`, or None."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        _say_unread("copy", path, e)
        return None
    if path.suffix == ".json":
        try:
            v = json.loads(text).get("from")
        except (ValueError, AttributeError) as e:
            _say_unread("copy", path, e)
            return None
    else:
        v = parse(text)[0].get("from")
    return v if isinstance(v, str) else None


def copy_shipped(shipped: Path, dest: Path, force: bool = False) -> str:
    """Copy a shipped card, schema or flow to the user's place to customize it, its `from` the
    shipped blob's sha; the line to print. RuntimeError when there is none or a copy is there."""
    if not shipped.is_file():
        raise RuntimeError(f"nothing shipped is named {shipped.stem!r} ({shipped.parent})")
    if dest.exists() and not force:
        raise RuntimeError(f"{dest} is there already: yours (--force replaces it; reset puts the shipped one back)")
    data = shipped.read_bytes()
    sha = blob_sha(data)
    if shipped.suffix == ".json":
        doc = json.loads(data)
        out = json.dumps({**doc, "from": sha}, indent=2, ensure_ascii=False) + "\n"
    else:
        text = data.decode("utf-8")
        out = (f'---\nfrom: "{sha}"\n' + text[3:].lstrip("\n")) if text.startswith("---") \
            else f'---\nfrom: "{sha}"\n---\n{text}'
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.tmp")
    replaced = dest.exists()
    tmp.write_text(out, encoding="utf-8")
    os.replace(tmp, dest)
    from . import console
    console.say("run", "shipped copy made yours", name=shipped.stem, file=console.where(dest), sha=sha[:12],
                replaced=replaced or None)
    return f"copied the shipped {shipped.stem} to {dest}: yours now, edit it there (from {sha[:12]})"


DIFF_CHARS = 16_000  # a diff past this is cut, as a run's Summary is (settings.RUN_DETAIL_CHARS)


def _without_from(path: Path) -> list[str]:
    """A card's, schema's or flow's lines as compared: its `from` left out, a JSON file as
    copy_shipped writes it (indent 2), so a copy untouched has no diff."""
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".json":
        try:
            doc = json.loads(text)
        except ValueError:
            return text.splitlines(keepends=True)
        if isinstance(doc, dict):
            doc.pop("from", None)
        return (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").splitlines(keepends=True)
    return [ln for ln in text.splitlines(keepends=True) if not ln.startswith("from: ")]


def diff_shipped(shipped: Path, mine: Path) -> str:
    """What the user's copy changed from the shipped one (#1463 P6): a unified diff, shipped then
    yours, `from` left out; "" for none. RuntimeError when either is missing."""
    import difflib
    if not mine.is_file():
        raise RuntimeError(f"no {mine.stem} of yours ({mine.parent}): the shipped one is used")
    if not shipped.is_file():
        raise RuntimeError(f"{mine} is your own, with nothing shipped by its name to compare")
    return "".join(difflib.unified_diff(_without_from(shipped), _without_from(mine),
                                        f"shipped/{shipped.name}", f"yours/{mine.name}"))


def reset_shipped(shipped: Path, mine: Path) -> str:
    """Put the shipped one back: the user's copy moved aside to <file>.bak (.bak.2, .bak.3, … when
    taken), never deleted."""
    if not mine.is_file():
        raise RuntimeError(f"no {mine.stem} of yours ({mine.parent}): the shipped one is used already")
    if not shipped.is_file():
        raise RuntimeError(f"{mine} is your own, with nothing shipped by its name to go back to")
    # a free name: a second reset replaced the first's .bak, so a copy edited, reset, copied and
    # edited again lost the first edit (#1520, 2026-11-26)
    bak, n = mine.with_name(mine.name + ".bak"), 1
    while bak.exists():
        n += 1
        bak = mine.with_name(f"{mine.name}.bak.{n}")
    os.replace(mine, bak)
    from . import console
    console.say("run", "reset to the shipped one", name=mine.stem, kept=console.where(bak))
    return f"reset {mine.stem}: the shipped one is used again; yours is kept as {bak}"


def rows() -> list[dict]:
    """Every card: {name, where (yours|shipped), mark, description}, the user's shadowing."""
    out = []
    for name in names():
        mine, shipped = roles_dir() / f"{name}.md", SHIPPED / f"{name}.md"
        p = mine if mine.is_file() else shipped
        try:
            desc = str(parse(p.read_text(encoding="utf-8"))[0].get("description") or "")
        except (OSError, UnicodeDecodeError) as e:
            desc = "(unreadable)"
            _say_unread("card", p, e)
        out.append({"name": name, "where": "yours" if p == mine else "shipped",
                    "mark": shadow_mark(mine, shipped, recorded_from(mine)) if p == mine else "",
                    "description": desc})
    return out


def doors() -> list[dict]:
    """Every door card (a card with a `profile`, 2026-12-07): {card, profile, server_tools}, read
    from its frontmatter as rows() reads a card's description (the user's shadowing the shipped
    one), for `wb profiles --json` and Settings' Sandboxes. `server_tools` None: every tool of its
    profile's server. A card that can't be read, or whose `server_tools` load() would refuse, is
    left out: no task starts on it, and `wb card check` says why."""
    out = []
    for name in names():
        path = card_path(name)
        try:
            front = parse(path.read_text(encoding="utf-8"))[0] if path else {}
            tools = _server_tools(path, front) if path else None
        except (OSError, UnicodeDecodeError, RuntimeError):
            continue
        prof = front.get("profile")
        if isinstance(prof, str) and prof:
            out.append({"card": name, "profile": prof, "server_tools": tools})
    return out


def check_said(name: str) -> str:
    """`wb card check <name>`'s line: the card loaded as a task's start loads it (its keys, its
    schema, a door card's profile and free-text rule); RuntimeError with what is wrong."""
    c = load(name)
    if c.profile:
        from . import profiles
        p = profiles.load(c.profile)
        rule = ("no free text: ids, counts, dates, yes/no and fixed choices" if holds_data(p) else
                "free text allowed: what you put in a question for it is published (it has the web)")
        return (f"{c.name}: ok, a door card on profile {c.profile} ({rule}); result {c.schema}"
                + (f"; its server's tools {', '.join(c.server_tools)} alone" if c.server_tools is not None else "")
                + ("" if p.ok else f"; profile {c.profile}: {p.why}"))
    return f"{c.name}: ok, a {'report' if c.report else 'code'} card" + (f"; result {c.schema}" if c.schema else "")


def schema_said(name: str) -> str:
    """`wb card check --schema <name>`'s line: whether it can be used, and whether it is closed
    (schema.free_text), which a door card on a profile that holds the user's data needs."""
    free = schema.free_text(load_schema(name))
    return (f"{name}: ok, a schema with no free text: any door card may name it" if not free else
            f"{name}: ok, a schema with free text ({free[0]}): a door card on a profile that holds "
            "your data may not name it")


def cmd_card(a) -> None:
    """wb card list | check | copy | diff | reset [--schema]."""
    from .cli import die
    schema_ = getattr(a, "schema", False)
    shipped_dir, mine_dir, ext = (SCHEMAS, roles_dir() / "schemas", ".json") if schema_ else (SHIPPED, roles_dir(), ".md")
    if a.card_cmd == "list":
        if schema_:
            for name in sorted({p.stem for d in (mine_dir, shipped_dir) if d.is_dir() for p in d.glob("*.json")}):
                mine = mine_dir / f"{name}.json"
                mark = shadow_mark(mine, shipped_dir / f"{name}.json", recorded_from(mine)) if mine.is_file() else ""
                print(f"{name} ({'yours' if mine.is_file() else 'shipped'}{f', {mark}' if mark else ''})")
            return
        for r in rows():
            print(f"{r['name']} ({r['where']}{', ' + r['mark'] if r['mark'] else ''}): {r['description']}")
        return
    if not NAME_RE.match(a.name or ""):
        die(f"{a.name!r}: a {'schema' if schema_ else 'card'} name is lowercase letters, digits and hyphens")
    try:
        if a.card_cmd == "check":
            print(schema_said(a.name) if schema_ else check_said(a.name))
        elif a.card_cmd == "copy":
            print(copy_shipped(shipped_dir / f"{a.name}{ext}", mine_dir / f"{a.name}{ext}", a.force))
        elif a.card_cmd == "diff":
            print(diff_said(diff_shipped(shipped_dir / f"{a.name}{ext}", mine_dir / f"{a.name}{ext}"), a.name))
        else:
            print(reset_shipped(shipped_dir / f"{a.name}{ext}", mine_dir / f"{a.name}{ext}"))
    except (RuntimeError, OSError, ValueError) as e:
        die(str(e))


def diff_said(diff: str, name: str) -> str:
    """wb card|flow diff's output: a first line (the web's toast), then the diff, cut at DIFF_CHARS."""
    if not diff:
        return f"{name}: yours is the shipped one, unchanged"
    n = sum(1 for ln in diff.splitlines() if ln[:1] in "+-" and not ln.startswith(("+++", "---")))
    body = diff if len(diff) <= DIFF_CHARS else diff[:DIFF_CHARS] + "\n… (cut)\n"
    return f"{name}: {n} line(s) changed from the shipped one\n{body.rstrip()}"


def handbook(card: dict, base: str) -> str:
    """The handbook text a card task's agent gets: a report card's body alone, a code card's after
    ``base`` (HANDBOOK.md) under `## Your role`. ``card``: task.json's `card` ({name, tools, body})."""
    if card.get("tools") == "code":
        return base.rstrip("\n") + "\n\n## Your role\n" + str(card.get("body") or "")
    return str(card.get("body") or "")


def said_dropped(card: Card) -> str:
    """The line for a card's dropped keys, or ""."""
    return (f"note: card {card.name} sets {', '.join(card.dropped)}, which a card can't: dropped "
            "(the task's rules and the user's roles decide)") if card.dropped else ""


def dumps(card: Card) -> dict:
    """task.json's `card`: fixed at wb start, so an edited card never changes a running task."""
    return {"name": card.name, "tools": card.tools, "body": card.body,
            **({"steps": card.steps} if card.steps is not None else {}),
            **({"profile": card.profile} if card.profile else {}),
            **({"server_tools": card.server_tools} if card.server_tools is not None else {})}

