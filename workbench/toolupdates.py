"""Keeping the tools the driver uses up to date (the owner, 2026-12-02: "keeping them up to date
automatically as part our basic systems including upstream PRs"): the connected (MCP) servers
and skills `wb studio` finds for both drivers, the clones `wb upstream track` records, the skills
derived from another's (their `upstream:` lines), the library's imported seeds (`Source:`), and the
apps and commands `wb studio` kept: a Flatpak's, a package manager's (pacman, the AUR, dpkg, rpm,
brew, snap), an AppImage, a macOS bundle's own feed (2026-12-03). A system package's update is
the user's own command, never the driver's (no sudo).

- `wb upstream outdated` works out each one's install kind from what is on disk (a command's
  shape: npx, uvx, a binary in a Python venv or cargo's bin, a path in a git checkout; a skill
  linked into a checkout or one naming its upstream), asks that kind's index once (git fetch
  without hooks or a prompt; npm's registry, PyPI's JSON, crates.io, `flatpak remote-ls
  --updates`, GitHub for a derived skill's or seed's path), 20 s for all of it, and keeps the
  answers a day in $WB_HOME/tool-updates.json. What is installed is read fresh each run, so an
  update the driver made shows at once without asking the index again. A release younger than
  AGE_DAYS waits (most malicious releases are pulled within days): the newest one older than that
  is the one offered.
- The driver applies them (the skill's reference/patching.md, *Other repos*): wb runs no
  installer and edits no driver's config. It records each change with `wb upstream record`, into
  the ledger $WB_HOME/tool-updates.jsonl with the command that undoes it; `wb upstream revert <id>`
  prints that command, or with --run runs it and holds the version undone. `wb upstream hold`
  is the driver's judgment that a release has a red flag, said beside it until a newer one comes.
- `wb upstream health <name>`: a stdio MCP server answers initialize and tools/list in 10 s,
  started as its driver's config starts it (its environment's values never printed); a skill's
  SKILL.md parses; a command answers --version.
- `wb studio` prints one line from the cache, at most once a day, never asking the network.

Only the driver's shell runs these (studio.may_write_found's rule): never an agent's (its lane is
not the driver's environment) nor the web server's children (its PATH is a copy and it holds no
keys). No tool, repo or model is named here: everything is read at run time; the standard library
only; nothing is sent anywhere but the indexes' own reads."""
from __future__ import annotations

import http.client
import json
import os
import plistlib
import queue
import re
import secrets
import shlex
import shutil
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path

from . import console, store

# The operator's log (console.py, the design of 2026-12-06), from here as `tools`: an update
# recorded, undone or not undone, a version held, a pin rewritten, a check's counts and each index
# it didn't reach, a refusal; at verbose each package-manager child, each index request (host, path
# without its query, status, bytes, milliseconds) and each item's kind and state. Never a server's
# command line or environment (a key is often an argument), an undo command (`how`: a shell line the
# driver wrote), a hold's reason or what a child printed: names, versions, ids, counts and sizes.
_CLOCK = time.monotonic  # bound at import, as console's own clocks are


def _by() -> str:
    """Who runs this wb, for a `by=` of the log: patches.ran_by (the web app's own child is `web`,
    a delegate's `web:<name>`, never `terminal`). The ledger's own `by` stays store.caller_kind()."""
    from .patches import ran_by
    return ran_by()

CACHE = "tool-updates.json"
LEDGER = "tool-updates.jsonl"
CACHE_SECS = 24 * 3600   # an index's answer is good for a day
BUDGET = 20.0            # seconds for every index of one `wb upstream outdated`
CALL_SECS = 8.0          # one request's own limit, inside the budget
AGE_DAYS = 7             # a release younger than this waits
HEALTH_SECS = 10.0
RELEASES_KEPT = 30       # an index's newest releases kept in the cache
READ_MAX = 8_000_000     # bytes of one index answer (npm's whole document holds every release's date)
SHOWN = 8                # names on the up-to-date and no-source lines, then "+N more"
NPM = "https://registry.npmjs.org/"
PYPI = "https://pypi.org/pypi/"
CRATES = "https://crates.io/api/v1/crates/"
OWN = Path(__file__).resolve().parents[1]  # the clone wb runs from: `wb update` updates it, never this
INTERPRETERS = {"node", "nodejs", "python", "bun", "deno", "uv", "ruby", "java"}
NOT_DRIVER = ("the driver's own shell runs this: an agent's lane and the web server's children aren't "
              "the environment its tools run in")


class ToolError(RuntimeError):
    """A refusal or a failure, one line."""


def cache_path() -> Path:
    return store.home() / CACHE


def ledger_path() -> Path:
    return store.home() / LEDGER


def _lock():
    return store.locked(store.home() / "locks" / "tool-updates.lock")


def _guard() -> None:
    from . import studio
    if not studio.may_write_found():
        console.say("tools", "refused: only the driver's own shell keeps its tools up to date", by=_by())
        raise ToolError(NOT_DRIVER)


def read_cache() -> dict:
    doc = store.read_json(cache_path(), None)
    if not isinstance(doc, dict):
        return {"checks": {}, "held": {}, "names": {}}
    for k in ("checks", "held", "names"):
        if not isinstance(doc.get(k), dict):
            doc[k] = {}
    return doc


def _update_cache(fn) -> dict:
    """tool-updates.json changed by ``fn(doc)`` under its lock, written atomically."""
    with _lock():
        doc = read_cache()
        fn(doc)
        store.write_json(cache_path(), doc)
    return doc


def _shown(p) -> str:
    p, home = str(p), str(Path.home())
    return "~" + p[len(home):] if p == home or p.startswith(home + os.sep) else p


def _many(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


# --- what is installed, and its kind ---------------------------------------------------------------

_VAR = re.compile(r"\$\{([A-Za-z_]\w*)(?::-([^}]*))?\}|\{env:([A-Za-z_]\w*)\}")


def _expand(s: str) -> str:
    """Claude Code's ${VAR} and ${VAR:-default}, OpenCode's {env:VAR}, from this environment."""
    return _VAR.sub(lambda m: os.environ.get(m.group(1) or m.group(3), m.group(2) or ""), s)


def argv_of(entry: dict) -> list[str]:
    """A server entry's command line: Claude Code's `command` and `args`, OpenCode's `command` list."""
    cmd = entry.get("command")
    if isinstance(cmd, list):
        argv = [str(x) for x in cmd if isinstance(x, (str, int, float))]
    elif isinstance(cmd, str) and cmd.strip():
        args = entry.get("args") if isinstance(entry.get("args"), list) else []
        try:
            argv = shlex.split(cmd) if not args and " " in cmd.strip() else [cmd]
        except ValueError:
            argv = [cmd]
        argv += [str(x) for x in args if isinstance(x, (str, int, float))]
    else:
        argv = []
    return [_expand(x) for x in argv]


def env_of(entry: dict) -> dict[str, str]:
    """A server entry's own environment (Claude Code's `env`, OpenCode's `environment`), expanded:
    passed to the server it starts, never printed."""
    env = entry.get("env") if isinstance(entry.get("env"), dict) else entry.get("environment")
    return {str(k): _expand(str(v)) for k, v in (env or {}).items()} if isinstance(env, dict) else {}


def _git_top(p: Path) -> Path | None:
    from . import patches
    d = p if p.is_dir() else p.parent
    if not d.is_dir():
        return None
    top = patches._out(d, "rev-parse", "--show-toplevel", check=False)
    return Path(os.path.realpath(top)) if top else None


def _holds(top: Path, p: Path, exe: bool) -> bool:
    """Whether the checkout `top` holds `p` as its own code. A path the checkout ignores is a tool
    manager's install when that manager is itself a git clone: Homebrew's prefix on Apple Silicon
    (/opt/homebrew/Cellar/node/…), nvm's versions/, pyenv's and asdf's installs. The nightly of
    2026-12-03 on macOS read `node` as a checkout of /opt/homebrew, and every server it ran was
    offered Homebrew's commits. Ignored paths stay the checkout's own only as its virtualenv (the
    command itself, a .venv's python) or its build output (a script it runs, dist/index.js), never
    under node_modules or site-packages."""
    from . import patches
    real = Path(os.path.realpath(p))
    rel = os.path.relpath(p, top)
    if rel.startswith(".."):
        rel = os.path.relpath(real, top)
    if rel.startswith("..") or rel == ".":
        return True
    try:
        ignored = patches._git(top, "check-ignore", "-q", "--", rel, check=False, timeout=10).returncode == 0
    except Exception as e:  # noqa: BLE001 — a git that can't answer keeps the old reading
        console.detail("tools", "git couldn't say whether a path is ignored: read as the checkout's own",
                       top=console.where(top), err=console.err(e))
        return True
    if not ignored:
        return True
    parts = Path(rel).parts
    if "node_modules" in parts or "site-packages" in parts:
        return False
    if exe:
        return any((top.joinpath(*parts[:i]) / "pyvenv.cfg").is_file() for i in range(1, len(parts)))
    return True


def _under(p: Path, top: Path) -> bool:
    return p == top or top in p.parents


def _npm_spec(spec: str) -> tuple[str, str | None]:
    """(package, exact version or None for one that floats) of `name`, `@scope/name@1.2.3`."""
    at = spec.rfind("@")
    name, ver = (spec[:at], spec[at + 1:]) if at > 0 else (spec, "")
    return name, ver if re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][\w.-]+)?", ver) else None


def _py_spec(spec: str) -> tuple[str, str | None]:
    """(package, exact version or None) of `name`, `name==1.2`, `name@1.2`, `name[extra]==1.2`."""
    m = re.fullmatch(r"([A-Za-z0-9][\w.-]*)(?:\[[^\]]*\])?\s*(?:(?:==|@)\s*([\w.!+-]+))?", spec.strip())
    if not m:
        return "", None
    return m.group(1), m.group(2) if m.group(2) and re.match(r"\d", m.group(2)) else None


UV_VALUED = {"--from", "--with", "--with-editable", "--with-requirements", "-w", "--python", "-p", "--index",
             "--index-url", "-i", "--default-index", "--extra-index-url", "--find-links", "-f", "--index-strategy",
             "--keyring-provider", "--exclude-newer", "--exclude-newer-package", "--link-mode", "--spec",
             "--constraint", "-c", "--constraints", "--override", "--overrides", "--build-constraint", "-b",
             "--directory", "--project", "--config-file", "--cache-dir", "--color", "--resolution",
             "--prerelease", "--refresh-package", "--reinstall-package", "--upgrade-package", "-P",
             "--no-binary-package", "--no-build-package", "--config-setting", "-C", "--env-file",
             "--python-platform", "--torch-backend", "--allow-insecure-host", "--fork-strategy",
             "--python-preference", "--index-url-strategy"}


def _flag_value(args: list[str], flag: str) -> str | None:
    """``flag``'s value anywhere in ``args`` (`--from x` or `--from=x`), before a `--`."""
    for i, x in enumerate(args):
        if x == "--":
            return None
        if x == flag and i + 1 < len(args):
            return args[i + 1]
        if x.startswith(flag + "="):
            return x.partition("=")[2]
    return None


def _after_flags(args: list[str], takes: set[str], named: set[str]) -> tuple[str | None, dict]:
    """The first argument that isn't a flag, and the values of the flags in ``named``."""
    vals: dict[str, str] = {}
    i = 0
    while i < len(args):
        x = args[i]
        if x == "--":
            return (args[i + 1] if i + 1 < len(args) else None), vals
        if x.startswith("-"):
            flag, eq, v = x.partition("=")
            if eq:
                vals[flag] = v
            elif flag in takes and i + 1 < len(args):
                vals[flag] = args[i + 1]
                i += 1
            i += 1
            continue
        return x, vals
    return None, vals


def _npm_folder(p: Path, home: Path) -> dict | None:
    """The npm package a script sits in (its nearest package.json with a name and a version, below
    the home), for a server unpacked by hand (`node <dir>/dist/index.js`, the live trial of
    2026-12-03: tiled-mcp read as "installed by hand")."""
    for d in [p, *p.parents][:6]:
        if d in (home, Path("/")) or d == d.parent:
            return None
        f = d / "package.json"
        if f.is_file():
            try:
                meta = json.loads(f.read_text())
            except (OSError, ValueError):
                return None
            name, ver = meta.get("name"), meta.get("version")
            if isinstance(name, str) and isinstance(ver, str) and not meta.get("private"):
                return {"kind": "npm", "pkg": name, "installed": ver, "dir": str(d)}
            return None
    return None


def _venv_tool(exe: Path) -> dict | None:
    """A command run from a Python tool's own venv (uv tool, pipx): the venv's folder is the
    package's name, its dist-info the installed version."""
    for d in list(exe.parents)[:3]:
        if (d / "pyvenv.cfg").is_file():
            name = d.name
            norm = re.sub(r"[-_.]+", "_", name).lower()
            for info in d.glob("lib/python*/site-packages/*.dist-info"):
                stem = info.name[:-len(".dist-info")]
                pkg, _, ver = stem.rpartition("-")
                if re.sub(r"[-_.]+", "_", pkg).lower() == norm:
                    return {"kind": "pypi", "pkg": name, "installed": ver}
            return {"kind": "pypi", "pkg": name, "installed": None}
    return None


def _cargo_tool(exe: Path) -> dict | None:
    """A binary in cargo's bin: its package and version from cargo's own record (.crates2.json)."""
    home = Path(os.environ.get("CARGO_HOME") or Path.home() / ".cargo")
    if exe.parent != home / "bin":
        return None
    doc = store.read_json(home / ".crates2.json", {}) or {}
    for key, rec in (doc.get("installs") or {}).items() if isinstance(doc, dict) else ():
        if isinstance(rec, dict) and exe.name in (rec.get("bins") or []):
            m = re.fullmatch(r"(\S+) (\S+) \((\S+)\)", key)
            if m and m.group(3).startswith("registry+"):
                return {"kind": "crates", "pkg": m.group(1), "installed": m.group(2)}
            return {"kind": "other", "why": "built from a git source by cargo: the driver reads its repo"}
    return {"kind": "other", "why": "in cargo's bin without cargo's record of it"}


def classify(argv: list[str], own: Path | None = None) -> dict:
    """A server's install kind from its command line: {kind, …} with kind one of npm, pypi, crates,
    git (a checkout: `dir`) and other (`why` it isn't checked). ``own``: the user's project, whose
    own code is no tool to update."""
    a = list(argv)
    while a and os.path.basename(a[0]) == "env":
        a = a[1:]
        while a and (re.match(r"[A-Za-z_]\w*=", a[0]) or a[0].startswith("-")):
            a = a[1:]
    if not a:
        return {"kind": "other", "why": "no command"}
    exe, rest = os.path.basename(a[0]), a[1:]
    if exe in ("pnpm", "yarn") and rest[:1] == ["dlx"] or exe == "npm" and rest[:1] in (["exec"], ["x"]):
        exe, rest = "npx", rest[1:]
    if exe in ("npx", "bunx"):
        first, vals = _after_flags(rest, {"-p", "--package", "-c", "--call", "--registry", "--cache"},
                                   {"-p", "--package"})
        spec = vals.get("--package") or vals.get("-p") or first
        if not spec or re.match(r"[./~]|[\w+-]+:", spec):
            return {"kind": "other", "why": "npx of a path or URL: the driver reads where it points"}
        pkg, ver = _npm_spec(spec)
        return {"kind": "npm", "pkg": pkg, "installed": ver}
    if exe == "uv" and rest[:2] == ["tool", "run"]:
        exe, rest = "uvx", rest[2:]
    if exe == "pipx" and rest[:1] == ["run"]:
        exe, rest = "uvx", rest[1:]
    if exe == "uvx":
        # uv's options that take a value: an unknown one read its value as the package (a real
        # godot-ai entry's `--index-strategy first-index`, the live trial of 2026-12-03)
        first, vals = _after_flags(rest, UV_VALUED, {"--from", "--spec"})
        spec = vals.get("--from") or vals.get("--spec") or _flag_value(rest, "--from") or first
        if not spec or re.match(r"[./~]|[\w+-]+:", spec):
            return {"kind": "other", "why": "uvx from a path or URL: the driver reads where it points"}
        pkg, ver = _py_spec(spec)
        return {"kind": "pypi", "pkg": pkg, "installed": ver} if pkg else {"kind": "other", "why": f"can't read {spec}"}
    if exe in ("docker", "podman"):
        return {"kind": "other", "why": "a container image: its registry's digest, the driver's pull"}
    # the command itself in a checkout (a venv's python there: its link, before it resolves to the
    # system's), or an interpreter's script or project folder in one (node <checkout>/dist/index.js,
    # uv --directory <checkout> run …): a checkout is updated by git. Another command's path
    # arguments are its data (a folder it serves), never the tool
    found = shutil.which(os.path.expanduser(a[0]))
    exes = list(dict.fromkeys(Path(f) for f in ((os.path.abspath(found), os.path.realpath(found)) if found else ())))
    cands = list(exes)
    if exe.rstrip("0123456789.") in INTERPRETERS:
        for x in rest:
            v = x.partition("=")[2] if x.startswith("--") and "=" in x else x
            if "/" in v or v.startswith("~"):
                cands.append(Path(os.path.realpath(os.path.expanduser(v))))
    home = Path(os.path.realpath(Path.home()))
    for i, p in enumerate(cands):
        if not p.exists():
            continue
        top = _git_top(p)
        if top and top not in (home, Path("/")) and _holds(top, p, exe=i < len(exes)):
            if own and _under(p, own):
                return {"kind": "other", "why": "this project's own code"}
            return {"kind": "git", "dir": str(top)}
    for p in exes:
        if got := _venv_tool(p) or _cargo_tool(p):
            return got
    for p in cands[len(exes):]:  # an interpreter's script in an unpacked npm package, no checkout
        if got := _npm_folder(p, home):
            return got
    if found:
        return {"kind": "other", "why": f"installed by the system or by hand ({_shown(exes[-1])})"}
    return {"kind": "other", "why": f"{a[0]} isn't on PATH here"}


def _servers(cwd: Path) -> list[tuple[str, str, dict]]:
    """(driver, name, entry) of every connected server `wb studio` finds."""
    from . import studio
    out = [("Claude Code", n, e) for n, e in studio.claude_servers(cwd).items()]
    out += [("OpenCode", n, e) for n, e in studio.opencode_servers().items()]
    return out


def _followed() -> dict[str, tuple[str, float]]:
    """Each name's newest ledger row that names a commit (`wb upstream record <skill> --from <old
    sha> --to <new sha>`, or its revert): the commit a seed was followed to, and when."""
    out: dict[str, tuple[str, float]] = {}
    for r in ledger():
        to, at = str(r.get("to") or ""), r.get("at")
        if re.fullmatch(r"[0-9a-f]{7,40}", to) and isinstance(at, (int, float)):
            if r.get("name") not in out or at >= out[r["name"]][1]:
                out[str(r.get("name"))] = (to, float(at))
    return out


def _seeds() -> list[dict]:
    """The library's skills imported from outside: the newest `Source: <url>@<commit>` of each,
    skills.add's trailer or one the driver wrote in a `wb skill patch` message (its subject too: a
    one-line `-m`), or a later `wb upstream record` of the skill to a newer commit. Without those a
    seed once changed upstream was said changed every day after it was followed (the review of
    2026-12-03)."""
    from . import patches, skills
    lib = Path(os.path.expanduser(str(skills.library())))
    if not (lib / ".git").exists():
        return []
    log = patches._out(lib, "log", "--format=%s%x00%b%x00%ct%x1e", check=False)
    followed = _followed()
    out: dict[str, dict] = {}
    for rec in log.split("\x1e"):
        subject, _, rest = rec.strip().partition("\x00")
        body, _, ct = rest.rpartition("\x00")
        m = re.search(r"(?:^|\s)Source:\s*(\S+?)@([0-9a-f]{7,40})\b", f"{subject}\n{body}", re.M)
        name = subject.partition(":")[0].strip()
        if not m or not name or name in out:
            continue
        sha = m.group(2)
        f = followed.get(name)
        if f and ct.strip().isdigit() and f[1] > int(ct):
            sha = f[0]
        url = m.group(1).removeprefix("https://").removeprefix("http://").removesuffix(".git")
        g = re.fullmatch(r"github\.com/([\w-]+/[\w.-]+?)(?:/(?:tree|blob)/[^/]+(?:/(.*))?)?/?", url) or \
            re.fullmatch(r"([\w-]+/[\w.-]+)", url)
        path = (g.group(2) if g and g.re.groups >= 2 else None) or ""
        out[name] = {"name": name, "repo": g.group(1) if g else None, "sha": sha, "path": path,
                     "url": m.group(1)}
    return list(out.values())


def inventory(cwd: Path | None = None) -> list[dict]:
    """Everything to keep up to date, one item per thing to check: {name, what, kind, key, …}."""
    from . import studio, upstream
    cwd = Path(os.getcwd() if cwd is None else cwd)
    own = _git_top(cwd)
    if own == Path(os.path.realpath(Path.home())):
        own = None
    items: dict[str, dict] = {}

    def add(key: str, it: dict, also: str | None = None) -> None:
        if key in items:
            if also and also not in items[key]["also"]:
                items[key]["also"].append(also)
            return
        items[key] = {**it, "key": key, "also": [also] if also else []}

    for drv, name, entry in _servers(cwd):
        if not isinstance(entry, dict):
            continue
        url = entry.get("url") or entry.get("serverUrl")
        if isinstance(url, str) and url:
            add(f"remote:{name}:{drv}", {"name": name, "what": "MCP server", "kind": "remote", "drivers": [drv],
                                          "why": "hosted: nothing installed here"})
            continue
        c = classify(argv_of(entry), own)
        if c["kind"] in ("npm", "pypi", "crates"):
            key = f"{c['kind']}:{c['pkg']}@{c.get('installed') or ''}"
        else:
            key = f"git:{c['dir']}" if c["kind"] == "git" else f"other:{name}:{drv}"
        if key in items and drv not in items[key]["drivers"]:
            items[key]["drivers"].append(drv)
        add(key, {"name": name, "what": "MCP server", "drivers": [drv], **c})
    for name, (where, listed_in) in studio.howto_dirs(cwd).items():
        real = Path(os.path.realpath(where))
        top = _git_top(real)
        root = Path(os.path.realpath(listed_in))
        # a clone linked or put into the skills folder is the tool's; a skills folder that is
        # itself in a repo (the user's dotfiles) is theirs, not an upstream to follow
        if not top or _under(root, top) or own and _under(real, own):
            top = None
            for marker in where.glob(".installed-by-*"):  # an installer's copy naming its clone
                try:
                    text = marker.read_text(encoding="utf-8", errors="replace")[:4000]
                except OSError:
                    continue
                for tok in re.findall(r"[~/][^\s\"']+", text):
                    p = Path(os.path.realpath(os.path.expanduser(tok)))
                    if p.is_dir() and (t := _git_top(p)) and not _under(root, t):
                        top = t
                        break
        try:
            srcs = upstream.declared(upstream._head(where / "SKILL.md"))[0]
        except OSError:
            srcs = []
        if srcs:
            add(f"derived:{real}", {"name": name, "what": "skill", "kind": "derived", "dir": str(real),
                                    "sources": [list(s) for s in srcs]})
        if top and top == OWN:
            continue  # workbench itself: wb update and its weekly toast keep it (the live trial, 2026-12-03)
        if top:
            add(f"git:{top}", {"name": top.name, "what": "clone", "kind": "git", "dir": str(top), "drivers": []},
                also=name)
        elif not srcs:
            add(f"copy:{name}", {"name": name, "what": "skill", "kind": "copy"})
    for d, rec in upstream.tracked().items():
        if os.path.isdir(d) and Path(os.path.realpath(d)) != OWN:
            add(f"git:{d}", {"name": Path(d).name, "what": "clone", "kind": "git", "dir": d, "drivers": [],
                             "repo": rec.get("repo")})
    for s in _seeds():
        if s["repo"]:
            add(f"seed:{s['repo']}@{s['sha']} {s['path']}", {**s, "what": "library skill", "kind": "seed"})
        else:
            add(f"other:seed:{s['name']}", {"name": s["name"], "what": "library skill", "kind": "other",
                                             "why": f"its source isn't on GitHub ({s['url']})"})
    for key, it in _app_items():
        add(key, it, also=it.pop("_also", None))
    return list(items.values())


def _run(argv: list[str], timeout: float, env: dict[str, str] | None = None) -> subprocess.CompletedProcess | None:
    from . import patches  # its choke-point line (log_child); never the environment
    t0 = _CLOCK()
    try:
        r = subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=max(0.5, timeout),
                           stdin=subprocess.DEVNULL, start_new_session=True,
                           env={**os.environ, **env} if env else None)
    except (OSError, subprocess.TimeoutExpired) as e:
        # None for both, as before: the log tells a manager that hung from one that isn't there
        patches.log_child("tools", argv, t0, fail="timed out" if isinstance(e, subprocess.TimeoutExpired)
                          else "did not start", err=getattr(e, "strerror", None))
        return None
    # an exit status is often the answer (dnf check-update's 100, a package nobody owns): verbose
    patches.log_child("tools", argv, t0, r.returncode, err=r.stderr if r.returncode else None)
    return r


def _flatpak_apps(names: set[str]) -> list[dict]:
    """The Flatpak apps among ``names`` (casefolded: the apps `wb studio` found): {id, name, installed}."""
    if not names or not shutil.which("flatpak"):
        return []
    r = _run(["flatpak", "list", "--app", "--columns=application,name,version"], 5)
    out = []
    for line in (r.stdout if r and not r.returncode else "").splitlines():
        app_id, _, rest = line.partition("\t")
        name, _, ver = rest.partition("\t")
        if name.strip().casefold() in names:
            out.append({"id": app_id.strip(), "name": name.strip(), "installed": ver.strip() or None})
    return out


# --- apps and commands that aren't Flatpaks ---------------------------------------------------------
# The owner, 2026-12-03: "it would be nice to support non flatpak versions as well though, like if
# the apps were just found plain on the normal path, this would probably be a similar situation for
# if homebrew installed it or if pacman or apt had installed it", and "as long as things arent
# totally broken on non linux or non flatpak setups". Who installed an app or a command is read
# from its file, one call per package manager for every path (never one per app), and an app is
# never run to ask it anything (an app asked --version may open a window). A manager that isn't
# here is skipped; what none owns was installed by hand.

MANAGED = ("pacman", "aur", "dpkg", "rpm", "brew", "snap")   # one index each: their own update check
MANAGER_SECS = 15.0       # a package manager's own check (checkupdates syncs a temp copy of the databases)
SHELLS = {"sh", "bash", "dash", "zsh", "fish", "ksh"}
VCS = re.compile(r"-(?:git|svn|hg|bzr|darcs|fossil|cvs)$")   # a package built from its repo's newest commit
SNAP_ROOTS = ("/snap/", "/var/lib/snapd/snap/")
C_LOCALE = {"LC_ALL": "C", "LANG": "C"}                    # the managers' lines parsed, never translated
BREW_ENV = {"HOMEBREW_NO_AUTO_UPDATE": "1", "HOMEBREW_NO_ANALYTICS": "1", "HOMEBREW_NO_ENV_HINTS": "1"}
BY_HAND = "the driver reads the app's own site"
BY_HAND_GROUP = "installed by hand: the driver reads each app's own site"   # report's one line for them all
MACOS_ROOTS = ("/usr/bin/", "/bin/", "/usr/sbin/", "/sbin/", "/System/")
MACOS_OWN = "part of macOS: Software Update updates it"
NO_UNDO = "none"          # `wb upstream record --how none`: an update its installer can't take back (brew)
SPARKLE = "http://www.andymatuschak.org/xml-namespaces/sparkle"


def _app_items() -> list[tuple[str, dict]]:
    """(key, item) of the apps and commands the last `wb studio` look kept: the Flatpak ones by
    `flatpak list`, the rest by who installed their file (`_native`)."""
    from . import studio
    found = studio.read_found() or {}
    apps, cmds = [], []
    for it in found.get("items") or []:
        if not isinstance(it, dict) or not isinstance(it.get("name"), str):
            continue
        how = it.get("how") or []
        if "app" in how:
            apps.append(it["name"])
        elif "command" in how and not it.get("missing"):
            cmds.append(it["name"])
    flat = _flatpak_apps({n.casefold() for n in apps})
    out = [(f"flatpak:{a['id']}", {"name": a["name"], "what": "app", "kind": "flatpak", **a}) for a in flat]
    done = {a["name"].casefold() for a in flat}
    rest = [n for n in apps if n.casefold() not in done]
    srcs: dict[str, dict] = {}
    if rest:  # studio's own finders, read again for each app's desktop entry or bundle
        srcs = {str(a.get("name")).casefold(): a for a in studio.apps(studio.page()[0])}
    cands = []
    for n in rest:
        src = srcs.get(n.casefold())
        if src is None:
            continue  # gone since the look: nothing to check
        if src.get("bundle"):
            cands.append({"name": n, "what": "app", "src": src})
            continue
        exe, why = _app_exe(src.get("exec") or [], n)
        cands.append({"name": n, "what": "app", "exe": exe, "why": why})
    for n in cmds:
        if exe := shutil.which(n):
            cands.append({"name": n, "what": "command", "exe": exe})
    return out + _native(cands)


def _app_exe(argv: list[str], name: str = "") -> tuple[str | None, str | None]:
    """The file a desktop entry's command starts (studio.exec_argv's), or None and why: a shell's or
    an interpreter's script is that script; a shell line's word that is the app's own name is the
    app (Mixxx's `sh -c "pasuspender -- mixxx || mixxx"` on the owner's machine, 2026-12-03)."""
    if not argv:
        return None, "its desktop entry has no Exec"
    base = os.path.basename(argv[0])
    if base == "flatpak":
        return None, "a Flatpak that flatpak list doesn't name"
    if base in SHELLS and "-c" in argv[1:-1]:
        try:
            words = shlex.split(argv[argv.index("-c", 1) + 1])
        except ValueError:
            words = []
        own = re.sub(r"[^a-z0-9]+", "", name.casefold())
        hit = next((w for w in words if own and re.sub(r"[^a-z0-9]+", "", os.path.basename(w).casefold()) == own
                    and shutil.which(os.path.expanduser(w))), None)
        return (shutil.which(os.path.expanduser(hit)), None) if hit else \
            (None, f"its desktop entry starts it through a {base} line")
    if base.rstrip("0123456789.") in SHELLS | INTERPRETERS:
        script = next((x for x in argv[1:] if not x.startswith("-") and "/" in x and " " not in x), None)
        script = script and os.path.expanduser(script)
        if not script or not os.path.isfile(script):
            return None, f"its desktop entry starts it through {base}"
        return script, None
    found = shutil.which(os.path.expanduser(argv[0]))
    return (found, None) if found else (None, f"{argv[0]} isn't on PATH here")


def _native(cands: list[dict]) -> list[tuple[str, dict]]:
    """Each candidate's install kind: snap, brew, a macOS bundle's (sparkle, App Store), pacman (aur
    when foreign), dpkg, rpm, then an AppImage none of them owns, else by hand. One package's
    several (ffmpeg and ffprobe) are one item, the others in `also`."""
    out: list[tuple[str, dict]] = []
    pending: dict[str, list[dict]] = {}
    snaps: list[dict] = []
    casks = None
    prefix: str | None | bool = False   # not asked yet: brew is asked once a run, even when it fails
    for c in cands:
        base = {"name": c["name"], "what": c["what"]}
        if src := c.get("src"):
            if casks is None:
                casks = _brew_casks()
            out.append(_mac_item(base, src, casks))
            continue
        if not c.get("exe"):
            out.append((f"other:app:{c['name']}", {**base, "kind": "other", "why": c["why"]}))
            continue
        exe, real = c["exe"], os.path.realpath(c["exe"])
        if snap := _snap_name(exe, real):
            it = {**base, "kind": "snap", "pkg": snap, "path": exe}
            snaps.append(it)
            out.append((f"snap:{snap}", it))
            continue
        if prefix is False:
            prefix = _brew_prefix()
        if prefix and (got := _brew_owned(real, prefix)):
            out.append((f"brew:{got['pkg']}", {**base, **got, "path": real}))
            continue
        pending.setdefault(real, []).append(base)
    if snaps:
        vers = _snap_versions()
        for it in snaps:
            it["installed"] = vers.get(it["pkg"])
    owners = _owners(list(pending)) if pending else {}
    for real, bases in pending.items():
        for base in bases:
            o = owners.get(real)
            if o:
                out.append((f"{o['kind']}:{o['pkg']}", {**base, **o, "path": real}))
            elif _is_appimage(real):
                # only an AppImage no package owns is swapped in place: an AUR *-appimage
                # package's file is pacman's, and its update is yay's (the review of 2026-12-03)
                out.append((f"appimage:{real}", _appimage_item(base, real)))
            elif _macos_own(real):
                out.append((f"other:app:{base['name']}", {**base, "kind": "other", "why": MACOS_OWN}))
            else:
                out.append((f"other:app:{base['name']}", {**base, "kind": "other", "group": BY_HAND_GROUP, "path": real,
                                                         "why": f"installed by hand ({_shown(real)}): {BY_HAND}"}))
    seen: set[str] = set()
    final = []
    for key, it in out:  # a package's second file (ffprobe beside ffmpeg) joins the first's line
        if key in seen and not key.startswith("other:"):
            final.append((key, {"_also": it["name"]}))
            continue
        seen.add(key)
        final.append((key, it))
    return final


def _macos_own(real: str) -> bool:
    """A command macOS itself ships (sips, afconvert): Software Update's, not installed by hand."""
    return sys.platform == "darwin" and real.startswith(MACOS_ROOTS)


def _owners(paths: list[str]) -> dict[str, dict]:
    """{path: {kind, pkg, installed[, vcs]}} from the system's package database: `pacman -Qo` (a
    foreign package, `pacman -Qmq`, is the AUR's), else `dpkg-query -S`, else `rpm -qf`; one call
    each for every path."""
    got: dict[str, dict] = {}
    left = list(paths)
    if left and shutil.which("pacman"):
        r = _run(["pacman", "-Qo", *left], 5, C_LOCALE)
        for ln in (r.stdout if r else "").splitlines():
            if m := re.fullmatch(r"(/.+) is owned by (\S+) (\S+)", ln.strip()):
                got[m.group(1)] = {"kind": "pacman", "pkg": m.group(2), "installed": m.group(3)}
        if got:
            r = _run(["pacman", "-Qmq"], 5, C_LOCALE)
            foreign = set((r.stdout if r and not r.returncode else "").split())
            for o in got.values():
                if o["pkg"] in foreign:
                    o["kind"] = "aur"
        left = [p for p in left if p not in got]
    if left and shutil.which("dpkg-query"):
        alias = {}
        for p in left:  # merged /usr: dpkg may know /usr/bin/x as /bin/x
            alias[p] = p
            if p.startswith("/usr/"):
                alias.setdefault(p[4:], p)
        r = _run(["dpkg-query", "-S", *alias], 5, C_LOCALE)
        pkgs: dict[str, str] = {}
        for ln in (r.stdout if r else "").splitlines():
            names, sep, path = ln.partition(": ")
            if sep and not ln.startswith("diversion") and path.strip() in alias:
                pkgs.setdefault(alias[path.strip()], names.split(",")[0].strip().partition(":")[0])
        if pkgs:
            r = _run(["dpkg-query", "-W", "-f=${Package} ${Version}\\n", *sorted(set(pkgs.values()))], 5, C_LOCALE)
            vers = dict(ln.split(" ", 1) for ln in (r.stdout if r else "").splitlines() if " " in ln)
            for p, pkg in pkgs.items():
                got[p] = {"kind": "dpkg", "pkg": pkg, "installed": vers.get(pkg)}
        left = [p for p in left if p not in got]
    if left and shutil.which("rpm"):
        # the epoch as zypper and dnf print it (1:2.3-4.1): without it an epoch package's "from"
        # never matched and its update read as done (the review of 2026-12-03)
        qf = ["rpm", "-qf", "--qf", "%{NAME} %|EPOCH?{%{EPOCH}:}:{}|%{VERSION}-%{RELEASE}\\n"]
        r = _run([*qf, *left], 5, C_LOCALE)
        lines = (r.stdout if r else "").splitlines()
        # one line a path; a file two packages own (a multilib pair) makes more: only then each
        # path asked alone, so one shared file costs the batch nothing (the review of 2026-12-03)
        rows = list(zip(left, lines)) if len(lines) == len(left) else \
            [(p, ((x.stdout if x else "").splitlines() or [""])[0]) for p in left for x in [_run([*qf, p], 5, C_LOCALE)]]
        for p, ln in rows:
            bits = ln.split()
            if len(bits) == 2 and "owned" not in ln:
                got[p] = {"kind": "rpm", "pkg": bits[0], "installed": bits[1].removeprefix("0:")}  # dnf omits 0:
    for o in got.values():
        if VCS.search(o["pkg"]):
            o["vcs"] = True
    return got


def _snap_name(exe: str, real: str) -> str | None:
    """A snap's name from its command's path (/snap/bin/<snap>[.<app>], a link to snapd itself)."""
    for p in (exe, real):
        for root in SNAP_ROOTS:
            if p.startswith(root):
                rest = p[len(root):].split("/")
                name = rest[1] if rest[0] == "bin" and len(rest) > 1 else rest[0]
                return name.split(".")[0] or None
    return None


def _snap_versions() -> dict[str, str]:
    if not shutil.which("snap"):
        return {}
    r = _run(["snap", "list"], 5, C_LOCALE)
    out = {}
    for ln in (r.stdout if r and not r.returncode else "").splitlines()[1:]:
        bits = ln.split()
        if len(bits) >= 2:
            out[bits[0]] = bits[1]
    return out


def _brew_prefix() -> str | None:
    if not shutil.which("brew"):
        return None
    if p := os.environ.get("HOMEBREW_PREFIX"):
        return os.path.realpath(p)
    r = _run(["brew", "--prefix"], 5, BREW_ENV)
    p = (r.stdout.strip() if r and not r.returncode else "")
    return os.path.realpath(p) if p else None


def _brew_owned(real: str, prefix: str) -> dict | None:
    """A formula's or cask's file: <prefix>/Cellar/<formula>/<version>/…, <prefix>/Caskroom/<cask>/<version>/…."""
    for room, cask in (("Cellar", False), ("Caskroom", True)):
        head = f"{prefix}/{room}/"
        if real.startswith(head):
            bits = real[len(head):].split("/")
            if len(bits) >= 2:
                return {"kind": "brew", "pkg": bits[0], "installed": bits[1], **({"cask": True} if cask else {})}
    return None


def _brew_casks() -> dict[str, str]:
    """{cask token: installed version}: `brew list --cask --versions`, for a macOS app a cask put in
    /Applications."""
    if not shutil.which("brew"):
        return {}
    r = _run(["brew", "list", "--cask", "--versions"], 8, BREW_ENV)
    out = {}
    for ln in (r.stdout if r and not r.returncode else "").splitlines():
        bits = ln.split()
        if len(bits) >= 2:
            out[bits[0]] = bits[-1]
    return out


def _cask_token(name: str) -> str:
    """Homebrew's token for an app's name: `Visual Studio Code.app` → visual-studio-code."""
    t = name.lower().removesuffix(".app").replace("+", "-plus-").replace("@", "-at-")
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9.-]+", "-", t)).strip("-")


def _mac_item(base: dict, src: dict, casks: dict[str, str]) -> tuple[str, dict]:
    """A macOS bundle's kind (mac_apps' facts): the App Store's, a cask's (brew), its own Sparkle
    feed's, else installed by hand."""
    b = src["bundle"]
    short, build = src.get("version") or None, src.get("build") or None
    if src.get("store"):
        return f"other:app:{base['name']}", {**base, "kind": "other", "why": "from the App Store: it updates it"}
    # its own feed first, even when a cask put it there: `brew outdated` leaves out a cask that
    # updates itself (auto_updates), so its feed is the one that knows (the review of 2026-12-03)
    if src.get("feed"):
        return f"sparkle:{b}", {**base, "kind": "sparkle", "feed": src["feed"], "installed": short or build,
                                "short": short, "build": build, "path": b}
    for tok in dict.fromkeys((_cask_token(Path(b).stem), _cask_token(base["name"]))):
        if tok in casks:
            return f"brew:{tok}", {**base, "kind": "brew", "pkg": tok, "cask": True, "installed": casks[tok], "path": b}
    return f"other:app:{base['name']}", {**base, "kind": "other", "group": BY_HAND_GROUP, "path": b,
                                         "why": f"installed by hand ({_shown(b)}): {BY_HAND}"}


def _is_appimage(p: str) -> bool:
    """An AppImage: its name, or an ELF whose bytes 8 to 10 are AppImage's magic (AI, type 1 or 2)."""
    if p.lower().endswith(".appimage"):
        return True
    try:
        with open(p, "rb") as fh:
            head = fh.read(11)
    except OSError:
        return False
    return len(head) == 11 and head[:4] == b"\x7fELF" and head[8:10] == b"AI" and head[10] in (1, 2)


def _elf_section(path: str, want: str, cap: int = 8192) -> bytes | None:
    """One ELF section's bytes by name (an AppImage's .upd_info), read from the section table with
    struct: no tool run, no more than ``cap`` bytes."""
    try:
        with open(path, "rb") as fh:
            h = fh.read(64)
            if len(h) < 52 or h[:4] != b"\x7fELF" or h[4] not in (1, 2) or h[5] not in (1, 2):
                return None
            e = "<" if h[5] == 1 else ">"
            if h[4] == 2:
                shoff, = struct.unpack_from(e + "Q", h, 0x28)
                entsize, num, strndx = struct.unpack_from(e + "HHH", h, 0x3A)
                fmt = e + "IIQQQQ"   # name, type, flags, addr, offset, size
            else:
                shoff, = struct.unpack_from(e + "I", h, 0x20)
                entsize, num, strndx = struct.unpack_from(e + "HHH", h, 0x2E)
                fmt = e + "IIIIII"
            if not shoff or not 0 < num <= 4096 or strndx >= num or entsize < struct.calcsize(fmt):
                return None
            fh.seek(shoff)
            table = fh.read(entsize * num)
            if len(table) < entsize * num:
                return None
            secs = [struct.unpack_from(fmt, table, i * entsize) for i in range(num)]
            if secs[strndx][5] > 1 << 20:
                return None
            fh.seek(secs[strndx][4])
            names = fh.read(secs[strndx][5])
            for sec in secs:
                end = names.find(b"\0", sec[0])
                if names[sec[0]:end if end >= 0 else None] == want.encode():
                    if sec[5] > cap:
                        return None
                    fh.seek(sec[4])
                    return fh.read(sec[5])
    except (OSError, struct.error, ValueError):
        return None
    return None


def _appimage_item(base: dict, real: str) -> dict:
    """An AppImage: its version from its file name, or from the ledger when the driver updated it
    in place since (the file keeps its name); its GitHub release feed from .upd_info."""
    it = {**base, "kind": "appimage", "path": real}
    m = re.search(r"[-_ ]v?(\d+(?:\.\d+)+)", Path(real).name)
    it["installed"] = m.group(1) if m else None
    try:
        mtime = os.stat(real).st_mtime
    except OSError:
        mtime = None
    rows = [r for r in ledger() if r.get("name") == base["name"] and isinstance(r.get("at"), (int, float))]
    if rows and mtime is not None and rows[-1]["at"] >= mtime:
        it["installed"] = str(rows[-1]["to"])
    info = (_elf_section(real, ".upd_info") or b"").split(b"\0")[0].decode("utf-8", "replace").strip()
    bits = info.split("|")
    if bits[0] == "gh-releases-zsync" and len(bits) >= 5 and re.fullmatch(r"[\w.-]+", bits[1]) \
            and re.fullmatch(r"[\w.-]+", bits[2]):
        if bits[3] == "latest":
            it.update(gh=f"{bits[1]}/{bits[2]}", asset=bits[4].removesuffix(".zsync"))
        else:
            it["why"] = f"its update information follows the tag {bits[3]} of {bits[1]}/{bits[2]}: {BY_HAND}"
    else:
        it["why"] = (f"an AppImage whose update information isn't GitHub's ({_shown(real)}): {BY_HAND}" if info else
                     f"an AppImage with no update information ({_shown(real)}): {BY_HAND}")
        it["group"] = BY_HAND_GROUP
    return it


def ask_pacman(timeout: float) -> dict:
    """The repositories' updates: `checkupdates` (pacman-contrib) syncs a temporary copy of the
    databases as the user, never root and never `pacman -Sy` (a partial upgrade breaks Arch)."""
    if not shutil.which("checkupdates"):
        raise ToolError("checkupdates isn't installed: pacman-contrib")
    r = _run(["checkupdates"], timeout, C_LOCALE)
    if r is None:
        raise ToolError(f"checkupdates didn't answer in {timeout:.0f} s")
    if r.returncode not in (0, 2):  # 2: no updates
        err = (r.stderr or r.stdout).strip().splitlines()
        raise ToolError(f"checkupdates: {err[-1][:120] if err else f'exit {r.returncode}'}")
    return {"updates": _arrows(r.stdout)}


def _arrows(text: str) -> dict:
    """`<pkg> <old> -> <new>` lines (checkupdates, yay/paru -Qua): {pkg: {from, to}}."""
    out = {}
    for ln in text.splitlines():
        if m := re.match(r"(\S+) (\S+) -> (\S+)", ln.strip()):
            out[m.group(1)] = {"from": m.group(2), "to": m.group(3)}
    return out


def ask_aur(timeout: float) -> dict:
    helper = next((h for h in ("yay", "paru") if shutil.which(h)), None)
    if not helper:
        raise ToolError("no AUR helper (yay or paru) to ask the AUR")
    r = _run([helper, "-Qua"], timeout, C_LOCALE)
    if r is None:
        raise ToolError(f"{helper} -Qua didn't answer in {timeout:.0f} s")
    if r.returncode not in (0, 1) or r.returncode and r.stderr.strip():
        err = (r.stderr or r.stdout).strip().splitlines()
        raise ToolError(f"{helper} -Qua: {err[-1][:120] if err else f'exit {r.returncode}'}")
    return {"updates": _arrows(r.stdout), "via": helper}


def ask_apt(timeout: float) -> dict:
    """`apt list --upgradable`: the package lists as of the last `apt update`, which is root's."""
    if not shutil.which("apt"):
        raise ToolError("apt isn't here to ask")
    r = _run(["apt", "list", "--upgradable"], timeout, C_LOCALE)
    if r is None or r.returncode:
        raise ToolError("apt list --upgradable didn't answer")
    out = {}
    for ln in r.stdout.splitlines():
        if m := re.match(r"([^/\s]+)/\S+ (\S+) \S+ \[upgradable from: ([^\]]+)\]", ln.strip()):
            out[m.group(1)] = {"from": m.group(3).strip(), "to": m.group(2)}
    return {"updates": out}


def ask_rpm(timeout: float) -> dict:
    """`dnf check-update -q` (exit 100: updates), else `zypper -q list-updates`."""
    out = {}
    if shutil.which("dnf"):
        r = _run(["dnf", "check-update", "-q"], timeout, C_LOCALE)
        if r is None or r.returncode not in (0, 100):
            raise ToolError("dnf check-update didn't answer")
        # dnf4 wraps a row too wide for its columns onto an indented next line: joined back (the
        # review of 2026-12-03); the obsoletes table below its header is indented the same way
        text = re.split(r"^Obsoleting Packages", r.stdout, maxsplit=1, flags=re.M)[0]
        for ln in re.sub(r"\n[ \t]+", " ", text).splitlines():
            bits = ln.split()
            if len(bits) == 3 and "." in bits[0] and not ln.startswith(" "):
                out[bits[0].rsplit(".", 1)[0]] = {"to": bits[1]}
        return {"updates": out, "via": "dnf"}
    if shutil.which("zypper"):
        r = _run(["zypper", "-q", "--non-interactive", "list-updates"], timeout, C_LOCALE)
        if r is None or r.returncode:
            raise ToolError("zypper list-updates didn't answer")
        for ln in r.stdout.splitlines():
            cols = [c.strip() for c in ln.split("|")]
            if len(cols) >= 6 and cols[0] == "v":
                out[cols[2]] = {"from": cols[3], "to": cols[4]}
        return {"updates": out, "via": "zypper"}
    raise ToolError("neither dnf nor zypper is here to ask")


def ask_brew(timeout: float) -> dict:
    """`brew outdated --json=v2`, formulae and casks, without brew's own auto-update."""
    if not shutil.which("brew"):
        raise ToolError("brew isn't here to ask")
    r = _run(["brew", "outdated", "--json=v2"], timeout, BREW_ENV)
    if r is None or r.returncode:
        raise ToolError("brew outdated didn't answer")
    try:
        doc = json.loads(r.stdout or "{}")
    except ValueError:
        raise ToolError("brew outdated answered something else") from None
    out = {}
    for group, pre in (("formulae", ""), ("casks", "cask:")):
        for f in doc.get(group) or [] if isinstance(doc, dict) else []:
            if isinstance(f, dict) and f.get("name") and f.get("current_version"):
                had = [str(v) for v in f.get("installed_versions") or []] if isinstance(f.get("installed_versions"), list) \
                    else [str(f.get("installed_versions") or "")]
                # a tap's formula is named owner/tap/formula; its Cellar folder is the last part
                # (homebrew-ffmpeg's ffmpeg read as up to date: the review of 2026-12-03)
                out[pre + str(f["name"]).rsplit("/", 1)[-1]] = {"from": had, "to": str(f["current_version"]),
                                                               **({"pinned": True} if f.get("pinned") else {})}
    return {"updates": out}


def ask_snap(timeout: float) -> dict:
    if not shutil.which("snap"):
        raise ToolError("snap isn't here to ask")
    r = _run(["snap", "refresh", "--list"], timeout, C_LOCALE)
    if r is None or r.returncode:
        raise ToolError("snap refresh --list didn't answer")
    out = {}
    for ln in r.stdout.splitlines()[1:]:  # "All snaps up to date." alone, or a table under its header
        bits = ln.split()
        if len(bits) >= 2 and not ln.startswith("All snaps"):
            out[bits[0]] = {"to": bits[1]}
    return {"updates": out}


def ask_github_releases(repo: str, timeout: float) -> dict:
    """An AppImage's GitHub releases (its .upd_info names the repo): stable ones, their assets."""
    doc = _get_json(f"https://api.github.com/repos/{repo}/releases?per_page=20", timeout)
    if not isinstance(doc, list):
        raise ToolError("it answered something else")
    rows, assets = [], {}
    for rel in doc:
        if not isinstance(rel, dict) or rel.get("draft") or rel.get("prerelease"):
            continue
        v = str(rel.get("tag_name") or "").lstrip("vV")
        rows.append((v, _ts(rel.get("published_at"))))
        assets[v] = [[str(a.get("name")), str(a.get("browser_download_url"))] for a in rel.get("assets") or []
                     if isinstance(a, dict) and str(a.get("browser_download_url") or "").startswith("https://")][:40]
    kept = _releases(rows, "github")
    return {"releases": kept, "assets": {r[0]: assets.get(r[0], []) for r in kept}}


def ask_sparkle(feed: str, timeout: float) -> dict:
    """A macOS app's own Sparkle appcast: each item's sparkle:shortVersionString (or version)."""
    import email.utils
    import xml.etree.ElementTree as ET
    if not feed.startswith("https://"):
        raise ToolError("its update feed isn't https")
    try:
        root = ET.fromstring(_get_bytes(feed, timeout, "application/rss+xml, application/xml, text/xml"))
    except ET.ParseError:
        raise ToolError("its feed isn't XML") from None
    shorts, builds = [], []
    for item in root.iter("item"):
        if item.find(f"{{{SPARKLE}}}channel") is not None:
            continue  # a beta channel's: the app's updater offers it only to those who opted in
        enc = item.find("enclosure")
        attrs = enc.attrib if enc is not None else {}
        short = (item.findtext(f"{{{SPARKLE}}}shortVersionString") or attrs.get(f"{{{SPARKLE}}}shortVersionString")
                 or "").strip()
        build = (item.findtext(f"{{{SPARKLE}}}version") or attrs.get(f"{{{SPARKLE}}}version") or "").strip()
        try:
            t = email.utils.parsedate_to_datetime(item.findtext("pubDate") or "").timestamp()
        except (TypeError, ValueError):
            t = None
        shorts.append((short, t))
        builds.append((build, t))
    # the marketing version and the build number apart, compared like with like as Sparkle does:
    # shortVersionString is optional, and a build 1234 against 2.3.1 read as an update every day
    # (the review of 2026-12-03)
    return {"releases": _releases(shorts, "sparkle"), "builds": _releases(builds, "sparkle")}


def _system_says(it: dict, ans: dict, to: str) -> dict:
    """An update the user takes, never the driver: their system's command (root's), or snapd's or
    the app's own updater. Arch takes no partial upgrade, so pacman's is always -Syu."""
    k, pkg = it["kind"], it.get("pkg", "")
    if k == "pacman":
        how = "sudo pacman -Syu"
    elif k == "aur":
        how = f"{ans.get('via') or 'yay'} -Syu"
    elif k == "dpkg":
        how = f"sudo apt update && sudo apt install --only-upgrade {pkg}"
    elif k == "rpm":
        how = f"sudo zypper update {pkg}" if ans.get("via") == "zypper" else f"sudo dnf upgrade {pkg}"
    elif k == "snap":
        return {"state": "user", "to": to, "how": f"sudo snap refresh {pkg}",
                "says": f"snapd refreshes it itself (sudo snap refresh {pkg} now)"}
    else:  # sparkle
        return {"state": "user", "to": to, "says": "its own updater takes it (Check for Updates in the app)"}
    tail = " (as of the last apt update)" if k == "dpkg" else ""
    return {"state": "user", "to": to, "how": how, "says": f"the user runs: {how}{tail}"}


def _native_line(it: dict, ans: dict, now: float) -> dict:
    k = it["kind"]
    if k in MANAGED:
        if it.get("vcs"):  # its version is a git snapshot: an update count would say nothing
            helper = next((h for h in ("yay", "paru") if shutil.which(h)), "an AUR helper") if k == "aur" else None
            again = f"{helper} -Syu --devel rebuilds it" if helper else "its package manager rebuilds it"
            follows = f"built from its repo's newest commit: it follows the repo ({again})"
            return {"state": "skip", "why": f"{it['pkg']} is {follows}", "group": follows}
        up = (ans.get("updates") or {}).get(("cask:" if it.get("cask") else "") + str(it.get("pkg")))
        if not isinstance(up, dict) or not up.get("to"):
            return {"state": "ok"}
        to, had, inst = str(up["to"]), up.get("from"), it.get("installed")
        had = had if isinstance(had, list) else [had] if had else []
        # the answer is a day old at most: one taken since (installed moved) is no longer due
        if inst and (inst == to or had and inst not in had):
            return {"state": "ok"}
        if k == "brew":
            if up.get("pinned"):  # brew upgrade refuses it: the user's pin, not an update to take
                return {"state": "skip", "why": f"pinned by the user (brew pin {it['pkg']}): {to} is out",
                        "group": "pinned by the user (brew pin)"}
            flag = " --cask" if it.get("cask") else ""
            return {"state": "update", "to": to, "says": "no undo: brew keeps no older version",
                    "how": f"HOMEBREW_NO_INSTALL_CLEANUP=1 brew upgrade{flag} {it['pkg']}"}
        return _system_says(it, ans, to)
    if k == "appimage":
        rel = ans.get("releases") or []
        if not it.get("installed"):
            newest = f"; {it['gh']}'s newest is {rel[0][0]}" if rel else ""
            return {"state": "skip", "why": f"its version isn't in its file name{newest}"}
        st = _pick(it["installed"], rel, now)
        if st["state"] == "update":
            import fnmatch
            url = next((u for n, u in (ans.get("assets") or {}).get(st["to"], []) if fnmatch.fnmatch(n, it["asset"])), None)
            if not url:
                return {"state": "skip", "why": f"{it['gh']} {st['to']} has no file like {it['asset']}"}
            f = shlex.quote(it["path"])
            st.update(how=f"curl -fsSL --proto =https -o {f}.new {shlex.quote(url)} && chmod +x {f}.new && "
                          f"mv -f {f} {f}.previous && mv {f}.new {f}", undo=f"mv -f {f}.previous {f}")
        return st
    if k == "sparkle":
        shorts, builds = ans.get("releases") or [], ans.get("builds") or []
        if not shorts and not builds:
            return {"state": "skip", "why": "its feed lists no release"}
        # like with like: the bundle's short version against the feed's, else build against build
        if it.get("short") and shorts:
            mine, rel = it["short"], shorts
        elif it.get("build") and builds:
            mine, rel = it["build"], builds
        else:
            return {"state": "skip", "why": "its feed and the app name no version of the same kind"}
        if vkey(rel[0][0]) <= vkey(mine):
            return {"state": "ok"}
        return {**_system_says(it, ans, rel[0][0]), "installed": mine}
    return {"state": "skip", "why": "not checked"}


# --- asking the indexes --------------------------------------------------------------------------------

def _get_json(url: str, timeout: float) -> object:
    """One index's JSON answer (GET, no credentials, READ_MAX bytes at most). Raises ToolError."""
    data = _get_bytes(url, timeout, "application/json")
    try:
        return json.loads(data)
    except ValueError:
        raise ToolError("it answered something else") from None


def _get_bytes(url: str, timeout: float, accept: str) -> bytes:
    """One index's answer (GET, no credentials, READ_MAX bytes at most, whole within ``timeout``)."""
    from .patches import scrub
    req = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": "workbench (tool updates)"})
    end = time.monotonic() + max(0.5, timeout)
    t0 = _CLOCK()

    def asked(**how):  # the request's line, verbose, once it ended: never its query or what came back
        if console.verbose():
            host, path = _host_path(url)
            console.detail("tools", "GET", host=host, path=path, ms=int((_CLOCK() - t0) * 1000), **how)
    try:
        with urllib.request.urlopen(req, timeout=max(0.5, timeout)) as resp:
            # urlopen's timeout is each read's: an answer dribbled in reads on past it, so the
            # whole answer is held to ``timeout`` here
            parts, n = [], 0
            while n <= READ_MAX:
                if time.monotonic() > end:
                    asked(status=getattr(resp, "status", None), bytes=n, err="no whole answer in time")
                    raise ToolError(f"no whole answer in {timeout:.0f} s")
                chunk = resp.read(min(65536, READ_MAX + 1 - n))
                if not chunk:
                    break
                parts.append(chunk)
                n += len(chunk)
            data = b"".join(parts)
            asked(status=getattr(resp, "status", None), bytes=n)
    except urllib.error.HTTPError as e:
        asked(status=e.code)
        raise ToolError("not found there" if e.code == 404 else "rate-limited" if e.code == 429 else
                        f"HTTP {e.code}") from None
    except (urllib.error.URLError, OSError) as e:
        asked(err=console.err(e))
        raise ToolError(f"offline: {scrub(str(getattr(e, 'reason', None) or e))[:100]}") from None
    except (http.client.HTTPException, ValueError) as e:
        # never its words, in the log or in the error (the item's line, and the index's `why`):
        # http.client's InvalidURL quotes the URL it was given, and an app's own feed can hold a
        # basic-auth password, which it says back with no scheme before it (`nonnumeric port:
        # 'pw@host'`); a ValueError of urllib's quotes the URL whole. InvalidURL was not caught
        # here, so outdated wrote it at normal, and the request had no line (the review of 2026-12-06)
        asked(err=type(e).__name__)
        raise ToolError("its URL or its answer couldn't be read") from None
    if len(data) > READ_MAX:
        raise ToolError("its answer is too large to read")
    return data


def _host_path(url) -> tuple[str, str]:
    """(host, path) of a URL for a log line: no scheme, user:password@, query or fragment. An
    app's own update feed is read from its bundle, so nothing of it is taken on trust."""
    try:
        u = urllib.parse.urlsplit(str(url))
        return u.hostname or "", u.path or "/"
    except ValueError:
        return "", ""


def _ts(s) -> float | None:
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def vkey(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", re.split(r"[-+]", str(v), maxsplit=1)[0])[:4])


def _prerelease(v: str, kind: str) -> bool:
    if kind == "pypi":
        return bool(re.search(r"(a|b|rc|c|dev|alpha|beta|pre|preview)\d*", v.lower()))
    return "-" in v


def _releases(rows: list[tuple[str, float | None]], kind: str) -> list[list]:
    """Stable releases, newest version first, RELEASES_KEPT of them: [[version, released at]]."""
    ok = [[v, t] for v, t in rows if v and not _prerelease(v, kind) and vkey(v)]
    return sorted(ok, key=lambda r: vkey(r[0]), reverse=True)[:RELEASES_KEPT]


def ask_npm(pkg: str, timeout: float) -> dict:
    doc = _get_json(NPM + urllib.parse.quote(pkg, safe="@"), timeout)
    if not isinstance(doc, dict):
        raise ToolError("it answered something else")
    times = doc.get("time") if isinstance(doc.get("time"), dict) else {}
    latest = (doc.get("dist-tags") or {}).get("latest")
    rows = [(v, _ts(times.get(v))) for v in (doc.get("versions") or {})] if isinstance(doc.get("versions"), dict) else []
    rel = [r for r in _releases(rows, "npm") if not latest or vkey(r[0]) <= vkey(latest)]
    return {"releases": rel}


def ask_pypi(pkg: str, timeout: float) -> dict:
    doc = _get_json(PYPI + urllib.parse.quote(pkg) + "/json", timeout)
    if not isinstance(doc, dict) or not isinstance(doc.get("releases"), dict):
        raise ToolError("it answered something else")
    rows = []
    for v, files in doc["releases"].items():
        files = [f for f in files or [] if isinstance(f, dict) and not f.get("yanked")]
        if files:
            rows.append((v, min((t for f in files if (t := _ts(f.get("upload_time_iso_8601"))) is not None),
                                default=None)))
    return {"releases": _releases(rows, "pypi")}


def ask_crates(pkg: str, timeout: float) -> dict:
    doc = _get_json(CRATES + urllib.parse.quote(pkg), timeout)
    if not isinstance(doc, dict) or not isinstance(doc.get("versions"), list):
        raise ToolError("it answered something else")
    rows = [(str(v.get("num")), _ts(v.get("created_at"))) for v in doc["versions"]
            if isinstance(v, dict) and not v.get("yanked")]
    return {"releases": _releases(rows, "crates")}


def ask_git(d: str, timeout: float) -> dict:
    """A fetch of the checkout's remote: its remote-tracking refs move, never its branches or files
    (no hooks, no prompt)."""
    from . import gitops, patches
    remote = _remote(d)
    if not remote:
        raise ToolError("it has no remote")
    try:
        r = patches._git(d, "fetch", "--no-tags", "--quiet", remote, check=False, env=patches._net_env(d),
                         timeout=max(1.0, timeout))
    except gitops.GitError:
        raise ToolError(f"no answer from {remote} in {timeout:.0f} s") from None
    if r.returncode:
        err = (r.stderr or r.stdout).decode("utf-8", "replace").strip().splitlines()
        raise ToolError(f"git fetch: {patches.scrub(err[-1] if err else 'failed')[:120]}")
    return {"fetched": True}


def ask_seed(it: dict, deadline: float) -> dict:
    from . import upstream
    res = upstream._ask_github(it["repo"], it["sha"], it.get("path") or "", deadline)
    if isinstance(res, str):
        raise ToolError(res)
    return {k: res.get(k) for k in ("commits", "more", "head", "date", "subject")}


def ask_flatpak(timeout: float) -> dict:
    r = _run(["flatpak", "remote-ls", "--updates", "--app", "--columns=application,version"], timeout)
    if r is None or r.returncode:
        raise ToolError("flatpak remote-ls didn't answer")
    ups = {}
    for line in r.stdout.splitlines():
        app_id, _, ver = line.partition("\t")
        if app_id.strip():
            ups[app_id.strip()] = ver.strip() or "a newer build"
    return {"updates": ups}


def _remote(d: str) -> str | None:
    from . import patches
    b = patches._out(d, "symbolic-ref", "-q", "--short", "HEAD", check=False)
    r = b and patches._out(d, "config", f"branch.{b}.remote", check=False)
    if r and r != ".":
        return r
    names = patches._out(d, "remote", check=False).split()
    return "upstream" if "upstream" in names else "origin" if "origin" in names else (names[0] if names else None)


def _check_key(it: dict) -> str | None:
    """The cache's key for the index answer an item needs, None for one that asks none."""
    k = it["kind"]
    if k in ("npm", "pypi", "crates"):
        return f"{k}:{it['pkg']}"
    if k in ("git", "seed"):
        return it["key"]
    if k == "flatpak":
        return "flatpak"
    if k in MANAGED:  # one answer for all of a manager's packages; dpkg's is apt's
        return None if it.get("vcs") else {"dpkg": "apt"}.get(k, k)
    if k == "appimage":
        return f"appimage:{it['gh']}" if it.get("gh") else None
    if k == "sparkle":
        return f"sparkle:{it['feed']}"
    if k == "derived":
        return it["key"]  # asked through drift, whose own cache holds the answers
    return None


def _ask(it: dict, deadline: float) -> dict:
    left = min(CALL_SECS, deadline - time.monotonic())
    if left < 0.3:
        raise ToolError(f"out of time: {BUDGET:g} s for every check")
    k = it["kind"]
    if k == "npm":
        return ask_npm(it["pkg"], left)
    if k == "pypi":
        return ask_pypi(it["pkg"], left)
    if k == "crates":
        return ask_crates(it["pkg"], left)
    if k == "git":
        return ask_git(it["dir"], left)
    if k == "seed":
        return ask_seed(it, deadline)
    if k == "flatpak":
        return ask_flatpak(left)
    if k in MANAGED:
        asks = {"pacman": ask_pacman, "aur": ask_aur, "dpkg": ask_apt, "rpm": ask_rpm, "brew": ask_brew,
                "snap": ask_snap}
        return asks[k](min(MANAGER_SECS, deadline - time.monotonic()))
    if k == "appimage":
        return ask_github_releases(it["gh"], left)
    if k == "sparkle":
        return ask_sparkle(it["feed"], left)
    raise ToolError("nothing to ask")


# --- what each item's line says ----------------------------------------------------------------------

def _day(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


def _pick(installed: str | None, releases: list[list], now: float) -> dict:
    """The release to take: the newest stable one AGE_DAYS old, past ``installed``."""
    if not releases:
        return {"state": "skip", "why": "the index lists no stable release"}
    newest = releases[0]
    if installed and vkey(newest[0]) <= vkey(installed):
        return {"state": "ok"}
    cutoff = now - AGE_DAYS * 86400
    target = next((r for r in releases if (r[1] is None or r[1] <= cutoff)
                   and (not installed or vkey(r[0]) > vkey(installed))), None)
    young = f"{newest[0]} waits until {_day(newest[1] + AGE_DAYS * 86400)}" if newest[1] else ""
    if target is None:
        return {"state": "waiting", "to": newest[0], "says": young}
    return {"state": "update", "to": target[0], "says": young if target is not newest else ""}


def _git_line(it: dict, now: float) -> dict:
    from . import patches
    d = it["dir"]
    head = patches._out(d, "rev-parse", "-q", "--verify", "HEAD^{commit}", check=False)
    if not head:
        return {"state": "skip", "why": "no commit checked out"}
    up = patches._upstream(d, "HEAD")
    remote = _remote(d)
    if not up and remote:
        for ref in (f"refs/remotes/{remote}/HEAD", f"refs/remotes/{remote}/main", f"refs/remotes/{remote}/master"):
            if up := patches._out(d, "rev-parse", "-q", "--verify", f"{ref}^{{commit}}", check=False):
                break
    if not up:
        return {"state": "skip", "why": "no upstream branch to compare with"}
    behind = int(patches._out(d, "rev-list", "--count", f"{head}..{up}", check=False) or 0)
    cherry = patches._out(d, "cherry", up, head, check=False).splitlines()
    held = len(cherry)
    landed = sum(1 for c in cherry if c.startswith("-"))
    mine = f" (local: {held} held, {landed} landed)" if held else ""
    if not behind:
        return {"state": "ok", "installed": head[:7], "tail": mine}
    cutoff = datetime.fromtimestamp(now - AGE_DAYS * 86400, timezone.utc).strftime("%Y-%m-%d %H:%M:%S +0000")
    target = patches._out(d, "rev-list", "-1", f"--before={cutoff}", up, check=False)
    take = int(patches._out(d, "rev-list", "--count", f"{head}..{target}", check=False) or 0) if target else 0
    tip_at = patches._out(d, "log", "-1", "--format=%ct", up, check=False)
    wait_until = _day(int(tip_at) + AGE_DAYS * 86400) if tip_at.isdigit() else "?"
    if not take:
        return {"state": "waiting", "installed": head[:7], "to": up[:7], "tail": mine,
                "says": f"{_many(behind, 'commit')}, newest waits until {wait_until}"}
    more = behind - take
    return {"state": "update", "installed": head[:7], "to": target[:7], "tail": mine,
            "says": f"{_many(take, 'commit')}" + (f"; {more} newer wait until {wait_until}" if more else "")}


def _derived_line(it: dict) -> dict:
    from . import upstream
    checks = upstream._drift_checks()
    changed, unchecked = [], []
    for repo, sha, path in (tuple(s) for s in it["sources"]):
        gh = upstream._github(repo)
        hit = checks.get(f"{gh}@{sha} {path}") if gh else None
        if not isinstance(hit, dict) or not isinstance(hit.get("commits"), int):
            unchecked.append(f"{repo} {path}")
        elif hit["commits"]:
            changed.append(f"{gh} {path}: {hit['commits']}{'+' if hit.get('more') else ''} since {sha[:7]}")
    if changed:
        return {"state": "read", "says": "; ".join(changed) + f" (re-apply by hand: wb upstream drift {_shown(it['dir'])})"}
    if unchecked:
        return {"state": "skip", "why": f"its upstream wasn't reached ({', '.join(unchecked[:2])})"}
    return {"state": "ok"}


def _seed_line(it: dict, ans: dict) -> dict:
    n = ans.get("commits")
    if not isinstance(n, int):
        return {"state": "skip", "why": "GitHub answered something else"}
    if not n:
        return {"state": "ok"}
    where = f"{it['repo']} {it.get('path') or '/'}"
    return {"state": "read", "says": f"{where}: {n}{'+' if ans.get('more') else ''} commits since {it['sha'][:7]} "
                                     f"(newest {ans.get('date')}: {ans.get('subject')}); re-apply what matters by hand "
                                     f"(wb skill patch)"}


def judge(it: dict, ans: dict | None, why: str | None, now: float) -> dict:
    """An item's state: ok, update, user (the user's or the app's own to take: a system package,
    a snap, a Sparkle app), waiting, read (an upstream changed: the driver re-applies by hand), skip
    (not checked) or none (nothing to check), with what its line says."""
    k = it["kind"]
    if k == "copy":
        return {"state": "none"}
    if k == "remote":
        return {"state": "hosted"}
    if k == "other" or k == "appimage" and not it.get("gh"):
        return {"state": "skip", "why": it.get("why") or "not checked"}
    if k in MANAGED and it.get("vcs"):  # asks nothing: a snapshot of its repo
        return _native_line(it, {}, now)
    if k == "git":  # a fetch that failed: the last one's refs still say what they knew
        got = _git_line(it, now)
        if why and got["state"] in ("ok", "skip"):
            return {"state": "skip", "why": why}
        return got
    if k == "derived":
        return _derived_line(it)
    if why:
        return {"state": "skip", "why": why}
    if ans is None:
        return {"state": "skip", "why": "not asked"}
    if k == "seed":
        return _seed_line(it, ans)
    if k == "flatpak":
        to = (ans.get("updates") or {}).get(it["id"])
        if to and to == it.get("installed"):  # the same version, rebuilt: "0.3.0 → 0.3.0" read as nothing
            to = f"{to} (a new build)"
        return {"state": "update", "to": to} if to else {"state": "ok"}
    if k in (*MANAGED, "appimage", "sparkle"):
        return _native_line(it, ans, now)
    return _pick(it.get("installed"), ans.get("releases") or [], now)


def _label(it: dict) -> str:
    bits = [it["what"]] + ([it["kind"]] if it["kind"] not in ("other", "copy", "remote") else [])
    if it.get("drivers"):
        bits.append(" and ".join(it["drivers"]))
    return f"{it['name']} ({', '.join(bits)})"


def line(it: dict, st: dict) -> str:
    s = st["state"]
    head = _label(it)
    if it.get("also"):
        head += f" [{'skills' if it['what'] == 'clone' else 'also'}: {', '.join(it['also'][:SHOWN])}]"
    if s == "skip":
        return f"{head}: not checked ({st.get('why')})"
    if s == "held":
        return f"{head}: held: {st['why']} ({st.get('to')})"
    if s == "read":
        return f"{head}: {st['says']}"
    installed = st.get("installed") or it.get("installed")
    # "unpinned" is a floating npm, pypi or crates spec; a package whose version couldn't be read is "?"
    frm = installed or ("unpinned" if it["kind"] in ("npm", "pypi", "crates") else "?")
    tail = st.get("tail", "")
    if s == "waiting":
        return f"{head}: {frm}{tail}, waiting: {st.get('says') or st.get('to')}"
    if s == "user":
        return f"{head}: {frm} → {st.get('to')}, {st['says']}"
    says = f" ({st['says']})" if st.get("says") else ""
    pin = ", pin it" if not installed and it["kind"] in ("npm", "pypi", "crates") else ""
    how = f": {st['how']}" + (f"; undo: {st['undo']}" if st.get("undo") else "") if st.get("how") else ""
    return f"{head}: {frm} → {st.get('to')}{tail}{says}{pin}{how}"


def _same_release(kind: str, to: str, version: str) -> bool:
    """The release offered is the one held: the same version, or for a checkout the same commit
    however short either sha is written. Only a checkout's shas match by prefix: a hold on 10.11.12
    isn't 10.11.13's (the review of 2026-12-03: `to[:7]` held every later patch release)."""
    if to == version:
        return True
    a, b = to.casefold(), version.casefold()
    sha = re.compile(r"[0-9a-f]{7,40}")
    return kind == "git" and bool(sha.fullmatch(a) and sha.fullmatch(b)) and (a.startswith(b) or b.startswith(a))


def _held(it: dict, st: dict, held: dict) -> dict:
    """A hold of the driver's (`wb upstream hold`, or a revert) applies while the release offered
    is the one held: a newer one is read afresh."""
    h = held.get(it["name"])
    to = str(st.get("to") or "")
    if st["state"] in ("update", "waiting") and isinstance(h, dict) and h.get("version") and to \
            and _same_release(it["kind"], to, str(h["version"])):
        return {"state": "held", "why": h.get("why") or "held", "to": to}
    return st


def _run_all(jobs: list[tuple], within: float, workers: int = 8) -> dict:
    """{key: fn(*args), or the exception it raised} of each job done ``within`` seconds, on daemon
    threads: one still asking at the deadline is left behind and never holds the exit (a pool's
    threads are joined at exit, so an index that dribbled its answer kept `wb upstream outdated`
    past its budget: the review of 2026-12-03)."""
    todo: queue.Queue = queue.Queue()
    for job in jobs:
        todo.put(job)
    got: dict = {}
    done = threading.Condition()

    def work():
        while True:
            try:
                key, fn, args = todo.get_nowait()
            except queue.Empty:
                return
            try:
                res = fn(*args)
            except Exception as e:  # noqa: BLE001: handed back as that job's answer
                res = e
            with done:
                got[key] = res
                done.notify_all()

    for _ in range(min(workers, len(jobs))):
        threading.Thread(target=work, daemon=True).start()
    end = time.monotonic() + within
    with done:
        while len(got) < len(jobs) and (left := end - time.monotonic()) > 0:
            done.wait(left)
        out = dict(got)
    # past the condition: a worker's answer waits on it
    console.detail("tools", "the indexes asked", jobs=len(jobs), answered=len(out), left_behind=len(jobs) - len(out),
                   within=f"{within:.1f}")
    return out


def outdated(cwd: Path | None = None, fresh: bool = False) -> dict:
    """`wb upstream outdated`: {mode, at, items: [{…, state, line}], counts}."""
    from . import studio
    _guard()
    items = inventory(cwd)
    cache = read_cache()
    now = store.now()
    deadline = time.monotonic() + BUDGET
    todo = {}
    for it in items:
        key = _check_key(it)
        if key is None:
            continue
        hit = cache["checks"].get(key)
        if it["kind"] == "derived":
            if fresh or any(_drift_stale(s, now) for s in it["sources"]):
                todo.setdefault(key, it)
        elif fresh or not isinstance(hit, dict) or now - float(hit.get("at") or 0) > CACHE_SECS:
            todo.setdefault(key, it)
    answers: dict[str, dict] = {}
    whys: dict[str, str] = {}
    said: dict[str, list[str]] = {}  # the log's: each reason an index gave no answer, and the indexes it was of
    if todo:
        # the derived skills in one drift call: its cache file is written whole, so two at once
        # would each drop the other's answers
        derived = [it for it in todo.values() if it["kind"] == "derived"]
        jobs = [(key, _ask, (it, deadline)) for key, it in todo.items() if it["kind"] != "derived"]
        if derived:
            jobs.append(("drift", _ask_drift, ([it["dir"] for it in derived],)))
        got = _run_all(jobs, max(0.0, deadline - time.monotonic()) + 1)
        for key, _, _ in jobs:
            if key not in got:
                whys[key] = why = f"out of time: {BUDGET:g} s for every check"
            elif isinstance(res := got[key], ToolError):
                whys[key] = str(res)
                why = console.foreign(str(res), 120)  # wb's own words, with what urllib said after them
            elif isinstance(res, Exception):  # one index's failure is that item's "not checked"
                whys[key] = f"failed: {str(res)[:100]}"
                # the log names it by its type alone: its words are whatever was asked (a URL, a
                # path) and whatever answered, and no scrubber knows those by shape
                why = f"failed: {type(res).__name__}"
            else:
                answers[key] = {**res, "at": now}
                continue
            if key != "drift":  # a derived skill's line reads drift's own cache: unreached is said there
                said.setdefault(why, []).append(_key_said(key))
                # each index at verbose; at normal the check's one line counts them and says why
                console.detail("tools", "an index wasn't reached", key=_key_said(key), why=why)
        answers.pop("drift", None)
        whys.pop("drift", None)
    rows, names, apps, clones, commands = [], {}, {}, {}, []
    held = cache["held"]
    wordy = console.verbose()  # a line an item, only when one is read
    for it in items:
        key = _check_key(it)
        ans = answers.get(key) if key else None
        if key and ans is None and key not in whys:
            ans = cache["checks"].get(key)
        try:
            st = judge(it, ans, whys.get(key) if key else None, now)
        except Exception as e:  # noqa: BLE001: a checkout that git can't read is that item's alone
            console.say("tools", "an item couldn't be judged: its line says not checked", name=it.get("name"),
                        kind=it.get("kind"), err=console.err(e))
            st = {"state": "skip", "why": f"failed: {str(e)[:100]}"}
        st = _held(it, st, held)
        if wordy:
            console.detail("tools", "item", name=it.get("name"), what=it.get("what"), kind=it.get("kind"),
                           state=st.get("state"), index="none" if not key else "asked" if key in answers else
                           "not reached" if key in whys else "cached")
        names[it["name"]] = key
        if it.get("what") == "app":
            apps[it["name"]] = {k: it[k] for k in ("kind", "path", "id") if it.get(k)}
        elif it.get("what") == "clone":
            # a list per name: two clones share a folder name (many skill repos are `skills`), and
            # one kept alone left the other's broken update reading healthy (the review of #1759)
            clones.setdefault(it["name"], []).append({"dir": it["dir"], "also": list(it.get("also") or [])})
        elif it.get("what") == "command":
            commands += [it["name"], *(it.get("also") or [])]
        rows.append({**{k: v for k, v in it.items() if not k.startswith("_")}, **st, "line": line(it, st)})
    counts = {s: sum(1 for r in rows if r["state"] == s)
              for s in ("update", "user", "waiting", "held", "read", "skip", "ok")}

    def keep(doc):
        doc["checks"].update(answers)
        doc["checks"] = {k: v for k, v in doc["checks"].items()
                         if isinstance(v, dict) and now - float(v.get("at") or 0) < 30 * 86400}
        doc["names"] = names
        doc["apps"] = apps   # `wb upstream health` checks an app without running it
        doc["clones"] = clones   # and each clone, named for its folder (#1759)
        doc["commands"] = commands   # and a command beside a skill or server of its name
        doc["at"] = now
        doc["counts"] = counts
    _update_cache(keep)
    # ONE normal line a check: what it found, and of the indexes that gave no answer how many, why
    # (the distinct reasons) and the first few. A failed answer is never cached, so the registry down
    # wrote a line an index at every check (the review of 2026-12-06)
    unreached = [k for keys in said.values() for k in keys]
    console.say("tools", "update check", items=len(rows), asked=len(todo), not_reached=len(whys),
                why=_some(said, "; ") or None, indexes=_some(unreached) or None, by=_by(),
                **{k: v for k, v in counts.items() if v})
    return {"mode": studio.updates_mode(), "at": now, "items": rows, "counts": counts}


CHECK_SAID = 3  # reasons, and indexes, on the log's one line of a check


def _some(words, sep: str = ", ") -> str:
    """The first CHECK_SAID of ``words`` for a line of the log, and how many more there are."""
    words = list(words)
    return sep.join(words[:CHECK_SAID]) + (f" (+{len(words) - CHECK_SAID} more)" if len(words) > CHECK_SAID else "")


def _key_said(key) -> str:
    """An index's cache key as a log line names it: a checkout's path with ~, an app's feed as its
    host and path (a feed's URL is the bundle's own: never its query), the rest as it is."""
    kind, _, rest = str(key).partition(":")
    if kind == "sparkle":
        return "sparkle:" + "".join(_host_path(rest))
    return f"git:{console.where(rest)}" if kind == "git" else str(key)


def _drift_stale(src, now: float) -> bool:
    from . import upstream
    repo, sha, path = src
    gh = upstream._github(repo)
    hit = upstream._drift_checks().get(f"{gh}@{sha} {path}") if gh else None
    return bool(gh) and (not isinstance(hit, dict) or now - float(hit.get("at") or 0) > CACHE_SECS)


def _ask_drift(dirs: list[str]) -> dict:
    from . import upstream
    upstream.drift(dirs)  # its own cache and budget: each derived skill's line reads them back
    return {}


def report(doc: dict) -> list[str]:
    """outdated's lines: a head, one line per item with something to do or say, and the rest in two."""
    from . import studio
    c = doc["counts"]
    parts = [_many(c["update"], "update")] + [f"{c[k]} {said}" for k, said in (
        ("user", "for the user"), ("read", "upstream changed (to read)"), ("waiting", "waiting"), ("held", "held"),
        ("skip", "not checked")) if c.get(k)]
    out = [f"Tools (keep up to date: {studio.UPDATES_WORDS[doc['mode']]}): {', '.join(parts)}"]
    order = {"update": 0, "user": 1, "read": 2, "held": 3, "waiting": 4, "skip": 5}
    # the apps and commands not checked for one reason share a line (15 apps a Mac user installed
    # by hand made 15 lines a day: the review of 2026-12-03); one alone keeps its own, path and all
    alike: dict[str, list[dict]] = {}
    for r in doc["items"]:
        if r["state"] == "skip" and r.get("what") in ("app", "command"):
            alike.setdefault(str(r.get("group") or r.get("why")), []).append(r)
    shared = {id(r) for rs in alike.values() if len(rs) > 1 for r in rs}
    for r in sorted((r for r in doc["items"] if r["state"] in order and id(r) not in shared),
                    key=lambda r: order[r["state"]]):
        out.append(f"  {r['line']}")

    def listed(got):
        got = list(dict.fromkeys(got))  # both drivers' once
        return ", ".join(got[:SHOWN]) + (f", +{len(got) - SHOWN} more" if len(got) > SHOWN else "")
    for why, rs in alike.items():
        if len(rs) > 1:
            out.append(f"  not checked ({why}): {listed(r['name'] for r in rs)}")

    def names(state):
        return listed(r["name"] for r in doc["items"] if r["state"] == state)
    if c["ok"]:
        out.append(f"  up to date: {names('ok')}")
    if any(r["state"] == "hosted" for r in doc["items"]):
        out.append(f"  hosted, nothing to update here: {names('hosted')}")
    if any(r["state"] == "none" for r in doc["items"]):
        out.append(f"  no upstream known (copies): {names('none')}")
    return out


# --- wb studio's line -------------------------------------------------------------------------------

def studio_line(mark: bool = True) -> str | None:
    """`wb studio`'s Tools line from the cache alone, at most once a day: the updates the last
    `wb upstream outdated` found, or that it hasn't run today. ``mark``: this shell may note that
    it was said (the driver's)."""
    try:
        doc = read_cache()
    except OSError as e:
        console.detail("tools", "the update cache wasn't read: no Tools line", err=console.err(e))
        return None
    today = date.today().isoformat()
    if doc.get("said_day") == today:
        return None
    at = doc.get("at")
    counts = doc.get("counts") if isinstance(doc.get("counts"), dict) else {}
    if not isinstance(at, (int, float)) or store.now() - at > CACHE_SECS:
        said = "Tools: not checked today (wb upstream outdated)"
    else:
        n = int(counts.get("update") or 0) + int(counts.get("read") or 0)
        if not n:
            return None
        said = f"Tools: {_many(n, 'update')} (wb upstream outdated)"
    if mark:
        try:
            _update_cache(lambda d: d.__setitem__("said_day", today))
        except OSError as e:
            console.detail("tools", "the Tools line's day wasn't noted: it is said again today", err=console.err(e))
    return said


# --- the ledger: what the driver changed, and its undo ----------------------------------------------

def ledger() -> list[dict]:
    rows, _ = store.read_jsonl(ledger_path())
    return [r for r in rows if isinstance(r, dict) and isinstance(r.get("id"), str)]


def record(name: str, frm: str, to: str, how: str) -> dict:
    """The driver's update of ``name`` from ``frm`` to ``to``, ``how`` the command that undoes it.
    A hold on the tool ends (the driver took it), and its cached index answer is dropped so the
    next outdated reads it afresh."""
    _guard()
    for k, v in (("name", name), ("--from", frm), ("--to", to), ("--how", how)):
        if not (v or "").strip():
            raise ToolError(f"{k} is empty: wb upstream record <name> --from X --to Y --how \"<undo command>\"")
    if "\n" in how:
        raise ToolError("--how is one command line")
    new = {"id": secrets.token_hex(3), "name": name.strip(), "from": frm.strip(), "to": to.strip(),
           "how": how.strip(), "at": store.now(), "by": store.caller_kind()}
    row = store.append_jsonl(ledger_path(), new)

    def forget(doc):
        doc["held"].pop(name, None)
        key = doc["names"].get(name)
        if isinstance(key, str):
            doc["checks"].pop(key, None)
    _update_cache(forget)
    # the undo command as its size: a shell line the driver wrote, a path or a key in it
    console.say("tools", "update recorded", id=new["id"], name=new["name"], was=new["from"], to=new["to"],
                undo=console.elide(new["how"]), by=_by())
    return row


def hold(name: str, version: str, why: str) -> str:
    """The driver's judgment that ``version`` of ``name`` isn't taken: said beside it until a newer one."""
    _guard()
    if not (name.strip() and version.strip() and (why or "").strip()):
        raise ToolError('wb upstream hold <name> <version> --why "<the red flag, in a few words>"')
    _update_cache(lambda d: d["held"].__setitem__(name.strip(), {"version": version.strip(), "why": " ".join(why.split())[:160],
                                                                  "at": store.now()}))
    console.say("tools", "version held", name=name.strip(), version=version.strip(), why=console.elide(why),
                by=_by())
    return f"held {name} {version}: {' '.join(why.split())[:160]}"


def recent(n: int = 10) -> list[str]:
    rows = ledger()
    undone = {r.get("reverts") for r in rows if r.get("reverts")}
    out = []
    for r in rows[-n:][::-1]:
        if r.get("reverts"):
            out.append(f"{r['id']}  {_day(r['at'])} undid {r['reverts']}: {r.get('name')} back to {r.get('to')}")
        else:
            gone = " (undone)" if r["id"] in undone else ""
            out.append(f"{r['id']}  {_day(r['at'])} {r.get('name')} {r.get('from')} → {r.get('to')}{gone}")
    return out or ["no updates recorded"]


def revert(item_id: str, run: bool = False, why: str | None = None) -> tuple[list[str], int]:
    """`wb upstream revert <id>`: the undo command it recorded; with ``run``, run it (the driver's
    shell only) and hold the version undone."""
    from .patches import scrub
    rows = ledger()
    row = next((r for r in rows if r["id"] == item_id and not r.get("reverts")), None)
    if row is None:
        raise ToolError(f"no update {item_id} in the ledger (wb upstream revert lists them)")
    undone = next((r for r in rows if r.get("reverts") == item_id), None)
    if row["how"].strip().casefold() == NO_UNDO:  # brew keeps no older version: no fake undo
        said = (f"no undo for {item_id}: {row['name']} {row['to']} can't be put back to {row['from']} "
                f"(its installer keeps no older version)")
        if run:
            console.say("tools", "not undone: the update was recorded with no undo", id=item_id, name=row.get("name"))
        return [said], 1 if run else 0
    said = f"{row['name']} {row['to']} → {row['from']}: {row['how']}"
    # an AppImage keeps one .previous: a later update of the same app replaced it, so this undo
    # would put back that one's old file and record the wrong version (the review of 2026-12-03)
    later = next((r for r in rows[rows.index(row) + 1:] if r.get("name") == row["name"] and not r.get("reverts")), None)
    if later and ".previous" in row["how"]:
        msg = (f"not undone: {row['name']} was updated again since ({later['id']}, {later.get('from')} → "
               f"{later.get('to')}), whose update replaced the .previous file this undo puts back; undo {later['id']} first")
        if run:
            console.say("tools", "not undone: the tool was updated again since, and that update replaced the file "
                        "this undo puts back", id=item_id, name=row.get("name"), later=later.get("id"))
            return [msg], 1
        said += f"; {msg.removeprefix('not undone: ')}"
    if not run:
        return [f"undo {item_id} ({said})" + (f"; already undone by {undone['id']}" if undone else "")], 0
    _guard()
    if undone:
        raise ToolError(f"{item_id} was undone already ({undone['id']})")
    # the undo command in the log as its size, with its exit and time: it is a shell line the driver
    # wrote (a path or a key in it), and what it prints is its own
    t0 = _CLOCK()
    try:
        r = subprocess.run(row["how"], shell=True, capture_output=True, text=True, timeout=600,
                           stdin=subprocess.DEVNULL, start_new_session=True, cwd=str(Path.home()))
    except subprocess.TimeoutExpired:
        console.say("tools", "not undone: the undo command took over 10 minutes", id=item_id, name=row.get("name"),
                    undo=console.elide(row["how"]))
        return [f"not undone: {row['how']} took over 10 minutes"], 1
    tail = [scrub(x)[:200] for x in (r.stdout + r.stderr).strip().splitlines()[-3:]]
    if r.returncode:
        console.say("tools", "not undone: the undo command failed", id=item_id, name=row.get("name"),
                    undo=console.elide(row["how"]), exit=r.returncode, ms=int((_CLOCK() - t0) * 1000))
        return [f"not undone: exit {r.returncode} from {row['how']}", *tail], 1
    new = {"id": secrets.token_hex(3), "name": row["name"], "from": row["to"], "to": row["from"],
           "reverts": item_id, "at": store.now(), "by": store.caller_kind()}
    back = store.append_jsonl(ledger_path(), new)
    console.say("tools", "update undone", id=item_id, as_id=new["id"], name=new["name"], was=new["from"], to=new["to"],
                undo=console.elide(row["how"]), ms=int((_CLOCK() - t0) * 1000), by=_by())
    hold(row["name"], row["to"], why or "undone")
    return [f"undone {item_id} as {back['id']}: {row['name']} back to {row['from']}, {row['to']} held", *tail], 0


# --- an OpenCode server's pin ------------------------------------------------------------------------

def pin(name: str, old: str, new: str) -> str:
    """`wb upstream pin <name> --from OLD --to NEW`: the one word OLD of OpenCode's server ``name``'s
    `command` list made NEW (`pkg@1.0.0` → `pkg@1.1.0`), through models.own_config, the one writer
    of OpenCode's config: never a raw rewrite (Claude Code's entries change by `claude mcp`)."""
    from . import models
    _guard()
    if not (name.strip() and old.strip() and new.strip()):
        raise ToolError("wb upstream pin <name> --from <the word in its command now> --to <the new word>")
    change = f'in OpenCode\'s MCP server "{name}", the command word "{old}" made "{new}"'
    try:
        with models.own_config(change) as (target, own):
            mcp = own.get("mcp") if isinstance(own.get("mcp"), dict) else {}
            servers = mcp.get("servers") if isinstance(mcp.get("servers"), dict) else {}
            entry = servers.get(name) if isinstance(servers.get(name), dict) else \
                mcp.get(name) if name != "servers" and isinstance(mcp.get(name), dict) else None
            cmd = entry.get("command") if isinstance(entry, dict) else None
            if not isinstance(cmd, list):
                raise ToolError(f"{_shown(target)} has no OpenCode server {name} with a command list: {change} by hand")
            hits = [i for i, x in enumerate(cmd) if x == old]
            if len(hits) != 1:
                raise ToolError(f"{name}'s command has {len(hits)} words {old!r}, not one: {change} by hand")
            cmd[hits[0]] = new
    except RuntimeError as e:
        if isinstance(e, ToolError):
            raise
        raise ToolError(str(e)) from None
    # the server's name and the file: a word of its command line may be a key, so neither is said
    console.say("tools", "an OpenCode server's pin rewritten", name=name, file=console.where(target),
                by=_by())
    return (f"pinned {name} (OpenCode): {old} → {new} in {_shown(target)}; its undo: "
            f"wb upstream pin {name} --from {new} --to {old}")


# --- health -------------------------------------------------------------------------------------------

def _mcp_probe(argv: list[str], env: dict[str, str], timeout: float | None = None) -> tuple[bool, str]:
    """A stdio MCP server's initialize and tools/list, newline-delimited JSON-RPC, within ``timeout``
    (HEALTH_SECS)."""
    t0 = _CLOCK()
    ok, said = _mcp_asked(argv, env, timeout)
    # the log's line: the program's name and how many words follow it, never the words (a key is
    # often one) nor its environment; a server that didn't answer is a failure, at normal
    how = {"prog": os.path.basename(str(argv[0])) if argv else "", "args": max(0, len(argv) - 1),
           "ms": int((_CLOCK() - t0) * 1000)}
    if ok:
        console.detail("tools", "an MCP server answered its probe", said=console.foreign(said, 60), **how)
    else:
        console.say("tools", "an MCP server failed its probe", why=console.foreign(said, 120), **how)
    return ok, said


def _mcp_asked(argv: list[str], env: dict[str, str], timeout: float | None = None) -> tuple[bool, str]:
    timeout = HEALTH_SECS if timeout is None else timeout
    t0 = time.monotonic()
    deadline = t0 + timeout
    try:
        p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             env={**os.environ, **env}, start_new_session=True)
    except OSError as e:
        return False, f"didn't start: {e.strerror or e}"
    lines: queue.Queue = queue.Queue()

    def pump():
        try:
            for raw in p.stdout:
                lines.put(raw)
        except (OSError, ValueError):
            pass
        lines.put(None)
    threading.Thread(target=pump, daemon=True).start()

    def send(msg):
        p.stdin.write((json.dumps(msg) + "\n").encode())
        p.stdin.flush()

    def code():
        # its stdout's end comes before the kernel reaps it: polled at once, an exit of 2 read
        # "exited (None)" (CI, 2026-12-07, a test pinned to the code flaked); waited for briefly
        try:
            return p.wait(max(0.1, min(2.0, deadline - time.monotonic())))
        except subprocess.TimeoutExpired:
            return None

    def answer(i):
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return None, f"no answer in {timeout:g} s"
            try:
                raw = lines.get(timeout=left)
            except queue.Empty:
                return None, f"no answer in {timeout:g} s"
            if raw is None:
                return None, f"it exited ({code()}) before answering"
            try:
                msg = json.loads(raw)
            except ValueError:
                continue  # a log line on stdout: skipped, as the drivers do
            if isinstance(msg, dict) and msg.get("id") == i:
                if "error" in msg:
                    return None, f"it answered an error: {str((msg['error'] or {}).get('message'))[:100]}"
                return msg.get("result") or {}, None
    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "workbench", "version": "1"}}})
        init, why = answer(1)
        if why:
            return False, f"initialize: {why}"
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        got, why = answer(2)
        if why:
            return False, f"tools/list: {why}"
        tools = got.get("tools") if isinstance(got, dict) else None
        if not isinstance(tools, list):
            return False, "tools/list: no list of tools"
        return True, f"{_many(len(tools), 'tool')} in {time.monotonic() - t0:.1f} s"
    except (BrokenPipeError, OSError):
        return False, f"it exited ({code()}) before answering"
    finally:
        try:
            store.killpg(p.pid, 9)
        except OSError:
            pass
        try:
            p.wait(2)
        except subprocess.TimeoutExpired:  # killed, and still there: it may outlive the check
            console.say("tools", "a probed MCP server hadn't exited 2 s after its kill", pid=p.pid)


def _app_health(name: str, app: dict) -> tuple[list[str], bool]:
    """An app the last `wb upstream outdated` named, checked from its files and never run (an app
    may open a window): an AppImage in place, executable and still one; a bundle whose Info.plist
    parses; a Flatpak flatpak still lists; a package's file in place. Its name matched no server,
    skill or command, so the driver's check after an update was exit 1 and undid a good one (the
    review of 2026-12-03)."""
    kind, path = str(app.get("kind") or "other"), str(app.get("path") or "")
    head = f"{name} (app{', ' + kind if kind != 'other' else ''})"
    if kind == "flatpak" and app.get("id"):
        r = _run(["flatpak", "info", str(app["id"])], HEALTH_SECS) if shutil.which("flatpak") else None
        if r is None:
            return [f"healthy: {head}: nothing here to check it with (it isn't run)"], True
        good = not r.returncode
        return [f"{'healthy' if good else 'unhealthy'}: {head}: "
                f"{'flatpak lists it' if good else 'flatpak no longer lists it'}"], good
    if not path:
        return [f"healthy: {head}: nothing here to check without running it"], True
    if path.endswith(".app"):
        try:
            with open(Path(path) / "Contents" / "Info.plist", "rb") as fh:
                info = plistlib.load(fh)
        except (OSError, plistlib.InvalidFileException, ValueError) as e:
            return [f"unhealthy: {head}: its Info.plist can't be read ({type(e).__name__})"], False
        ver = info.get("CFBundleShortVersionString") or info.get("CFBundleVersion") if isinstance(info, dict) else None
        return [f"healthy: {head}: its Info.plist parses" + (f", version {ver}" if ver else "")], True
    if not os.path.isfile(path) or not os.access(path, os.X_OK):
        return [f"unhealthy: {head}: {_shown(path)} is gone or not executable"], False
    if kind == "appimage":
        try:
            with open(path, "rb") as fh:
                elf = fh.read(4) == b"\x7fELF"
        except OSError:
            elf = False
        if not elf:  # a download that saved an error page, or a cut-off file
            return [f"unhealthy: {head}: {_shown(path)} is no longer a program (no ELF header)"], False
    return [f"healthy: {head}: {_shown(path)} is in place and executable (an app isn't run)"], True


def _skill_problem(md: Path) -> str | None:
    """What keeps a SKILL.md from loading (unreadable, no name or description), else None."""
    from . import skills
    try:
        meta = skills.parse(md)
    except (OSError, UnicodeDecodeError) as e:
        return f"SKILL.md can't be read ({type(e).__name__})"
    missing = [k for k in ("name", "description") if not str(meta.get(k) or "").strip()]
    return f"SKILL.md has no {' or '.join(missing)} in its front matter" if missing else None


def _clone_health(name: str, clone: dict, cwd: Path, where: bool = False) -> tuple[list[str], bool]:
    """A clone the last outdated named (or `wb upstream track` keeps), checked with git alone,
    nothing of the clone's run (no hook, filter or fsmonitor): a commit checked out, nothing left
    unmerged and no merge, rebase or cherry-pick half done; then each skill it holds parses. Its
    folder's name matched no server, skill or command, so the check after a good update was exit 1
    and the driver reverted and held it (#1759). `where` names its folder too: another clone has
    its folder's name."""
    from glob import escape

    from . import gitops, studio
    d = str(clone.get("dir") or "")
    head = f"{name} (clone, git, {_shown(d)})" if where else f"{name} (clone, git)"
    if not os.path.isdir(d):
        return [f"unhealthy: {head}: {_shown(d)} is gone"], False
    git = ["git", "-C", d, *gitops.PLAIN, *gitops.NO_HOOKS, "-c", "core.fsmonitor=false"]
    r = _run([*git, "rev-parse", "-q", "--verify", "HEAD^{commit}"], HEALTH_SECS)
    if r is None or r.returncode or not r.stdout.strip():
        return [f"unhealthy: {head}: no commit checked out"], False
    sha = r.stdout.strip()[:7]
    r = _run([*git, "ls-files", "-u", "-z"], HEALTH_SECS)
    if r is None or r.returncode:
        return [f"unhealthy: {head}: git can't read its index"], False
    unmerged = {x.partition("\t")[2] for x in r.stdout.split("\0") if "\t" in x}
    if unmerged:
        return [f"unhealthy: {head}: {_many(len(unmerged), 'unmerged file')} "
                f"({', '.join(sorted(unmerged)[:3])}): a merge or rebase left half done"], False
    ops = ("MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD", "REVERT_HEAD")
    r = _run([*git, "rev-parse", *(x for op in ops for x in ("--git-path", op))], HEALTH_SECS)
    for op, p in zip(ops, (r.stdout.splitlines() if r and not r.returncode else [])):
        if os.path.lexists(os.path.join(d, p)):
            return [f"unhealthy: {head}: {op} is there: a merge, rebase or cherry-pick is half done"], False
    found = studio.howto_dirs(cwd)
    for s in clone.get("also") or []:
        # where it is linked now, else in the clone by its folder's name: a project's skill is
        # found from that project only, and health may be run from another folder
        g = escape(s)
        mds = [found[s][0] / "SKILL.md"] if s in found else \
            [Path(d) / "SKILL.md"] * (Path(d).name == s) + sorted(Path(d).glob(f"{g}/SKILL.md")) \
            + sorted(Path(d).glob(f"*/{g}/SKILL.md")) + sorted(Path(d).glob(f"*/*/{g}/SKILL.md"))
        mds = [md for md in mds if md.is_file()]
        why = _skill_problem(mds[0]) if mds else "no longer found where it was linked or in the clone"
        if why:
            return [f"unhealthy: {head}: skill {s}: {why}"], False
    also = clone.get("also") or []
    said = f"; {'skill' if len(also) == 1 else 'skills'} {', '.join(also)} " \
           f"{'parses' if len(also) == 1 else 'parse'}" if also else ""
    return [f"healthy: {head}: {sha} checked out, nothing unmerged{said}"], True


def _server_health(name: str, servers: list[tuple[str, dict]]) -> tuple[list[str], bool]:
    """Each connected server of that name, both drivers': started and asked for its tools."""
    out, ok = [], True
    for drv, entry in servers:
        if entry.get("url") or entry.get("serverUrl"):
            out.append(f"{name} (MCP server, {drv}): hosted, nothing here to check")
            continue
        argv = argv_of(entry)
        if not argv:
            good, said = False, "its entry has no command"
        else:
            good, said = _mcp_probe(argv, env_of(entry))
        ok &= good
        out.append(f"{'healthy' if good else 'unhealthy'}: {name} (MCP server, {drv}): {said}")
    return out, ok


def _inside(exe: str, d) -> bool:
    """The command's real file is in that folder (a link from ~/bin into a clone counts)."""
    real, top = os.path.realpath(exe), os.path.realpath(str(d))
    return real == top or real.startswith(top.rstrip(os.sep) + os.sep)


def _command_health(name: str, exe: str) -> tuple[list[str], bool]:
    for flag in ("--version", "--help"):
        r = _run([exe, flag], HEALTH_SECS)
        if r is not None and not r.returncode:
            first = next((x.strip() for x in (r.stdout or r.stderr).splitlines() if x.strip()), "")
            return [f"healthy: {name} (command): answers {flag}" + (f": {first[:80]}" if first else "")], True
    return [f"unhealthy: {name} (command): no answer to --version or --help in {HEALTH_SECS:g} s"], False


def health(name: str, cwd: Path | None = None) -> tuple[list[str], bool]:
    """`wb upstream health <name>`: every thing of that name here is checked, and one unhealthy
    makes it unhealthy: each connected server (both drivers'), the skill, each clone of that
    folder name the last outdated named or `wb upstream track` keeps, a library skill, an app the last outdated named
    (from its files, never run), and the command on PATH: alone, when its file is in a clone of
    that name, or when the last outdated listed it as a command; never beside an app (an app is never run). Every name
    outdated lists is one of these (#1759). The first that matched used to return alone, so a
    broken command named like a tracked clone read healthy and kept a bad update (the review of
    #1759, 2026-12-04)."""
    from . import skills, studio, upstream
    _guard()
    cwd = Path(os.getcwd() if cwd is None else cwd)
    checks = []
    servers = [(drv, entry) for drv, n, entry in _servers(cwd) if n == name and isinstance(entry, dict)]
    if servers:
        checks.append(lambda: _server_health(name, servers))
    if hit := studio.howto_dirs(cwd).get(name):
        def skill_check(md=hit[0] / "SKILL.md"):
            why = _skill_problem(md)
            return [f"unhealthy: {name} (skill): {why}" if why else f"healthy: {name} (skill): SKILL.md parses"], not why
        checks.append(skill_check)
    cache = read_cache()
    # every clone of that folder name: the ones the last outdated named, then any tracked one it
    # didn't (outdated not run since it was tracked); one kept per name let a broken update to
    # another clone of the name read healthy (the review of #1759, 2026-12-04)
    got = (cache.get("clones") or {}).get(name) if isinstance(cache.get("clones"), dict) else None
    clones = [c for c in ([got] if isinstance(got, dict) else got if isinstance(got, list) else [])
              if isinstance(c, dict) and c.get("dir")]
    seen = {os.path.realpath(str(c["dir"])) for c in clones}
    clones += [{"dir": d, "also": []} for d in upstream.tracked()
               if Path(d).name == name and os.path.isdir(d) and os.path.realpath(d) not in seen]
    for c in clones:
        checks.append(lambda c=c: _clone_health(name, c, cwd, where=len(clones) > 1))
    if name and "/" not in name and (md := Path(os.path.expanduser(str(skills.library()))) / name / "SKILL.md").is_file():
        def library_check(md=md):
            why = _skill_problem(md)
            return [f"unhealthy: {name} (library skill): {why}" if why
                    else f"healthy: {name} (library skill): SKILL.md parses"], not why
        checks.append(library_check)
    app = (cache.get("apps") or {}).get(name) if isinstance(cache.get("apps"), dict) else None
    if isinstance(app, dict):
        checks.append(lambda: _app_health(name, app))
    # the command beside another thing of its name only when it is one of the tools too, or it
    # resolves into a clone of that name (the clone is its source): a skill named cut never runs
    # coreutils', and a skill cloned into ~/clones/tmux never runs /usr/bin/tmux, which answers
    # neither --version nor --help with 0 and read the name unhealthy (the second review of #1759)
    elif (exe := shutil.which(name)) and (not checks or name in (cache.get("commands") or [])
                                          or any(_inside(exe, c["dir"]) for c in clones)):
        checks.append(lambda: _command_health(name, exe))
    if not checks:
        raise ToolError(f"{name}: no connected server, skill, clone, app or command by that name here")
    out, ok = [], True
    for check in checks:
        lines, good = check()
        out += lines
        ok &= good
    # what was found is the command's answer (its lines); the log keeps the verdict
    (console.detail if ok else console.say)("tools", "health: " + ("healthy" if ok else "unhealthy"), name=name,
                                            checks=len(checks))
    return out, ok
