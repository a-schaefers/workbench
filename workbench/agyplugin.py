"""The Antigravity CLI (agy) plugin (agy-plugin/): its copy, skills, install and doctor checks (#1979).

`wb setup --agy` exports committed `HEAD:agy-plugin` (excluding `test/`) plus every relative
TypeScript dependency under `mod/` and `opencode-plugin/` into an immutable directory under
`~/.local/share/workbench/agy-plugin/<key>/agy-plugin`, pins `bin/wb` and active `WB_*` path
variables into `mcp_config.json` and `wb-env.sh`, symlinks `~/.gemini/config/plugins/workbench`
to that copy (`agy --sandbox` blocks `~/.gemini/config/plugins/` inside `run_command` while
allowing `~/.local/share/workbench/agy-plugin/...`), and renders `/workbench` plus the seven
lightweight slash-command skills (`MANAGED_SKILLS`) into `~/.gemini/config/skills/` only after a
pre-flight ownership guard verifies no user-authored skill would be overwritten.
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Callable, NamedTuple

from . import console, gitops, runs, store

PKG_ROOT = Path(__file__).resolve().parent.parent
DIR = PKG_ROOT / "agy-plugin"
PACKAGE = "agy-workbench"
PLUGIN_ID = "workbench"
COPY_NOTE = "copy.json"
INSTALL_NOTE = "installed.json"
SKILL_MARKER = ".workbench-skill.json"

MANAGED_SKILLS = (
    "workbench",
    "workbench-quit",
    "workbench-quit-and-hand-back",
    "deepmode",
    "workbench-deepmode",
    "workbench-models",
    "workbench-update",
    "workbench-status",
)

_FLOW_COMMAND_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}\Z")
_SKILL_NAME_RE = re.compile(r"[\w-]+\Z")

_SKILL_NAME_RE = re.compile(r"[\w-]+\Z")
_TS_EXTS = (".ts", ".tsx", ".d.ts")
_REL_IMPORT_RE = re.compile(
    r"""(?:^|[^\w$.])(?:from\s+|import\s*\(\s*|import\s+)["'](\.\.?/[^"']+)["']""",
    re.MULTILINE,
)
_REF_PATH_RE = re.compile(r"""///\s*<reference\s+path=["'](\.\.?/[^"']+)["']""")


def copies_dir() -> Path:
    """Where `wb setup --agy` keeps immutable copies of `agy-plugin/` and its shared imports."""
    return Path.home() / ".local/share/workbench/agy-plugin"


def gemini_config_dir() -> Path:
    """Antigravity CLI's config directory (`~/.gemini/config`)."""
    return Path.home() / ".gemini/config"


def plugin_link() -> Path:
    """Symlink path `agy` loads the Workbench plugin from (`~/.gemini/config/plugins/workbench`)."""
    return gemini_config_dir() / "plugins" / PLUGIN_ID


def skills_dir() -> Path:
    """Directory where `agy` discovers top-level user skills (`~/.gemini/config/skills`)."""
    return gemini_config_dir() / "skills"


def agy_settings_path() -> Path:
    """Antigravity CLI user settings path (`~/.gemini/antigravity-cli/settings.json`)."""
    return Path.home() / ".gemini/antigravity-cli/settings.json"


def statusline_config() -> dict:
    """Workbench's `statusLine` entry for `~/.gemini/antigravity-cli/settings.json`."""
    return {
        "type": "command",
        "command": str(plugin_link() / "bin" / "statusline"),
        "stack_with_default": True,
    }


def installed_path() -> Path:
    """Manifest recording the installed `agy` plugin copy and managed skill names."""
    return copies_dir() / INSTALL_NOTE


def is_copy(d: Path) -> bool:
    """Whether directory ``d`` holds a copy of `agy-workbench` (`package.json` `name == PACKAGE`)."""
    try:
        return json.loads((d / "package.json").read_text()).get("name") == PACKAGE
    except (OSError, ValueError, AttributeError):
        return False


def copy_info(d: Path) -> dict | None:
    """The copy's `copy.json` metadata when ``d`` is a copy under `copies_dir()`, else None."""
    try:
        if d.resolve().parent.parent != copies_dir().resolve():
            return None
        note = json.loads((d.parent / COPY_NOTE).read_text())
    except (OSError, ValueError):
        return None
    return note if isinstance(note, dict) else None


def read_installed() -> dict | None:
    """Read `installed.json`, or None when absent or unreadable."""
    try:
        doc = json.loads(installed_path().read_text())
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def options(root: Path | None = None) -> dict:
    """Pinned `wb` binary, TS runtime and active `WB_*` path vars (`store.PATH_VARS`) for the installed copy."""
    root = (root or PKG_ROOT).resolve()
    env = {
        v: os.path.abspath(os.path.expanduser(os.environ[v]))
        for v in store.PATH_VARS
        if v.startswith("WB_") and os.environ.get(v) and "\n" not in os.environ[v]
    }
    wb = str((root / "bin" / "wb").resolve())
    rt = _ts_runtime()
    return {"wb": wb, **({"runtime": rt} if rt else {}), **({"env": env} if env else {})}


_TS_STRIP_RE = re.compile(
    r'"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'|`(?:\\.|[^`\\])*`|//[^\n]*|/\*[\s\S]*?\*/'
)


def _strip_ts_comments(code: str) -> str:
    """Strip `//` and `/* */` comments while preserving string literals so commented imports aren't matched."""
    return _TS_STRIP_RE.sub(lambda m: m.group(0) if m.group(0)[0] in "'\"`" else "", code)


def _relative_imports(code: str) -> list[str]:
    """Extract all relative module specifiers (`./...` or `../...`) from TypeScript source."""
    refs = _REF_PATH_RE.findall(code)
    stripped = _strip_ts_comments(code)
    return [*refs, *_REL_IMPORT_RE.findall(stripped)]


def _resolve_ts_import(from_rel: str, spec: str, has_file: Callable[[str], bool]) -> list[str]:
    """Resolve relative import ``spec`` from ``from_rel`` to matching repo-relative file(s)."""
    base = posixpath.dirname(from_rel)
    cand = posixpath.normpath(posixpath.join(base, spec)) if base else posixpath.normpath(spec)
    if cand == ".." or cand.startswith("../"):
        return []
    found: list[str] = []
    if cand.endswith(".js"):
        stem = cand[:-3]
        for try_path in (f"{stem}.ts", f"{stem}.tsx", f"{stem}.d.ts", cand):
            if has_file(try_path):
                found.append(try_path)
                break
        if has_file(cand) and cand not in found:
            found.append(cand)
        if has_file(f"{stem}.d.ts") and f"{stem}.d.ts" not in found:
            found.append(f"{stem}.d.ts")
        return found
    _, ext = posixpath.splitext(cand)
    if ext in (".ts", ".tsx", ".d.ts", ".mts", ".cts", ".json"):
        return [cand] if has_file(cand) else []
    for try_path in (
        f"{cand}.ts", f"{cand}.tsx", f"{cand}.d.ts", f"{cand}.js",
        f"{cand}/index.ts", f"{cand}/index.tsx", f"{cand}/index.d.ts", f"{cand}/index.js",
    ):
        if has_file(try_path):
            found.append(try_path)
            if try_path.endswith(".js") and has_file(f"{try_path[:-3]}.d.ts"):
                found.append(f"{try_path[:-3]}.d.ts")
            break
    return found


def _collect_closure(
    start_files: list[str],
    has_file: Callable[[str], bool],
    read_text: Callable[[str], str],
) -> set[str]:
    """Transitively collect every non-`agy-plugin/` file imported from ``start_files``."""
    visited: set[str] = set()
    queue = list(sorted(start_files))
    while queue:
        rel = queue.pop(0)
        if rel in visited or not has_file(rel):
            continue
        visited.add(rel)
        for spec in _relative_imports(read_text(rel)):
            for resolved in _resolve_ts_import(rel, spec, has_file):
                if resolved not in visited:
                    queue.append(resolved)
    return {p for p in visited if not p.startswith("agy-plugin/")}


def shared_files(root: Path | None = None, rev: str = "HEAD") -> list[tuple[str, str]]:
    """`(path, blob)` at ``rev`` for every relative file outside `agy-plugin/` imported transitively by `agy-plugin/*.ts`."""
    root = (root or PKG_ROOT).resolve()
    try:
        out = gitops.git_bytes(root, "ls-tree", "--full-tree", "-r", "-z", rev, quiet=True)
    except (gitops.GitError, OSError) as e:
        console.detail("agyplugin", "shared files cannot be listed from git", why=type(e).__name__)
        return []
    tree: dict[str, str] = {}
    for row in out.split(b"\0"):
        if not row:
            continue
        meta, _, name = row.partition(b"\t")
        mode, kind, sha = (meta.split() + [b"", b"", b""])[:3]
        if kind != b"blob" or mode == b"120000" or not name:
            continue
        tree[name.decode("utf-8", "surrogateescape")] = sha.decode()
    start = [
        p for p in tree
        if p.startswith("agy-plugin/") and not p.startswith("agy-plugin/test/") and p.endswith(_TS_EXTS)
    ]
    if not start:
        return []

    def read_blob(rel: str) -> str:
        return gitops.git_bytes(root, "cat-file", "blob", tree[rel], quiet=True).decode("utf-8", "replace")

    try:
        needed = _collect_closure(start, tree.__contains__, read_blob)
    except (gitops.GitError, OSError) as e:
        console.detail("agyplugin", "shared file import closure failed", why=type(e).__name__)
        return []
    return sorted((rel, tree[rel]) for rel in needed)


def _disk_shared_files(root: Path) -> list[str]:
    """Transitive relative imports outside `agy-plugin/` resolved on disk when off-git."""
    agy = root / "agy-plugin"
    if not agy.is_dir():
        return []
    start: list[str] = []
    for p in sorted(agy.rglob("*")):
        if not p.is_file() or p.is_symlink():
            continue
        rel = p.relative_to(root).as_posix()
        if not rel.startswith("agy-plugin/test/") and rel.endswith(_TS_EXTS):
            start.append(rel)

    def has_file(rel: str) -> bool:
        p = root / rel
        return p.is_file() and not p.is_symlink()

    def read_text(rel: str) -> str:
        return (root / rel).read_text(encoding="utf-8", errors="replace")

    return sorted(_collect_closure(start, has_file, read_text))


def _head_tree_with_shared(root: Path | None = None) -> tuple[str, str, list[tuple[str, str]]] | None:
    """`(commit, key, shared)` at `HEAD` combining `HEAD:agy-plugin`, `HEAD:skill/workbench`, and `shared_files`."""
    root = (root or PKG_ROOT).resolve()
    try:
        top = Path(gitops.git(root, "rev-parse", "--show-toplevel", quiet=True).strip()).resolve()
        if top != root:
            return None
        out = gitops.git(root, "rev-parse", "HEAD", "HEAD:agy-plugin", quiet=True).split()
    except (gitops.GitError, OSError) as e:
        console.detail("agyplugin", "no commit to copy agy-plugin/ from (off git, or without it)",
                       why=type(e).__name__)
        return None
    if len(out) != 2:
        return None
    commit, agy_tree = out[0], out[1]
    try:
        skill_tree = gitops.git(root, "rev-parse", f"{commit}:skill/workbench", quiet=True).strip()
    except (gitops.GitError, OSError):
        skill_tree = ""
    shared = shared_files(root, commit)
    joined = agy_tree + (f"\0skill/workbench\0{skill_tree}" if skill_tree else "") + "".join(
        f"\0{path}\0{blob}" for path, blob in shared
    )
    return commit, hashlib.sha1(joined.encode()).hexdigest(), shared


def head_tree(root: Path | None = None) -> tuple[str, str] | None:
    """`(commit, key)` at `HEAD` combining `HEAD:agy-plugin`, `HEAD:skill/workbench` (if committed), and `shared_files` blobs; None off git."""
    got = _head_tree_with_shared(root)
    return (got[0], got[1]) if got is not None else None


def _write_pinned_files(agy_dir: Path, opts: dict) -> None:
    """Pin `WB_BIN`, the TS runtime (`WB_AGY_RUNTIME`) and active `WB_*` path vars into `mcp_config.json` and `wb-env.sh`."""
    pinned = {
        "WB_BIN": opts["wb"],
        **({"WB_AGY_RUNTIME": opts["runtime"]} if opts.get("runtime") else {}),
        **opts.get("env", {}),
    }
    mcp_path = agy_dir / "mcp_config.json"
    doc = json.loads(mcp_path.read_text())
    wb_server = doc.setdefault("mcpServers", {}).setdefault("wb", {})
    wb_server["env"] = {**(wb_server.get("env") or {}), **pinned}
    mcp_path.write_text(json.dumps(doc, indent=2) + "\n")
    mcp_path.chmod(0o644)

    env_lines = [
        "#!/bin/sh",
        "# Pinned WB_BIN, WB_AGY_RUNTIME and WB_* path defaults written by wb setup --agy.",
    ]
    for key, val in sorted(pinned.items()):
        env_lines.append(f'[ -n "${{{key}:-}}" ] || {key}={shlex.quote(val)}')
        env_lines.append(f"export {key}")
    env_path = agy_dir / "wb-env.sh"
    env_path.write_text("\n".join(env_lines) + "\n")
    env_path.chmod(0o644)


def _make_copy_with_tree(
    root: Path | None = None,
    got: tuple[str, str, list[tuple[str, str]]] | None = None,
) -> tuple[Path, str] | None:
    root = (root or PKG_ROOT).resolve()
    opts = options(root)
    opts_hash = hashlib.sha1(json.dumps(opts, sort_keys=True).encode()).hexdigest()[:8]
    if got is None:
        got = _head_tree_with_shared(root)

    if got is not None:
        commit, tree, shared = got
        key = f"{tree[:12]}-{opts_hash}"
        final = copies_dir() / key
        if (note := copy_info(final / "agy-plugin")) is not None:
            console.detail("agyplugin", "this tree's copy is there already", key=key, dir=console.where(final))
            return final / "agy-plugin", str(note.get("commit") or commit)

        def write_entries(tmp: Path) -> None:
            for row in gitops.git_bytes(root, "ls-tree", "--full-tree", "-r", "-z", f"{commit}:agy-plugin").split(b"\0"):
                if not row:
                    continue
                meta, _, name = row.partition(b"\t")
                mode, kind, sha = (meta.split() + [b"", b"", b""])[:3]
                rel = name.decode("utf-8", "surrogateescape")
                if kind != b"blob" or mode == b"120000" or not rel or rel.split("/")[0] == "test":
                    continue
                out = tmp / "agy-plugin" / rel
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(gitops.git_bytes(root, "cat-file", "blob", sha.decode()))
                out.chmod(0o755 if mode == b"100755" else 0o644)
            for rel, blob in shared:
                out = tmp / rel
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(gitops.git_bytes(root, "cat-file", "blob", blob))
                out.chmod(0o644)

        note_doc: dict = {"commit": commit, "tree": tree, "clone": str(root), **opts}
    else:
        if not (root / "agy-plugin" / "plugin.json").is_file():
            return None
        disk_files: list[tuple[str, Path]] = []
        hasher = hashlib.sha1()
        for p in sorted((root / "agy-plugin").rglob("*")):
            if not p.is_file() or p.is_symlink():
                continue
            rel = p.relative_to(root).as_posix()
            if rel.startswith("agy-plugin/test/"):
                continue
            disk_files.append((rel, p))
        for rel in _disk_shared_files(root):
            disk_files.append((rel, root / rel))
        for rel, src in sorted(disk_files):
            hasher.update(rel.encode())
            hasher.update(b"\0")
            hasher.update(src.read_bytes())
            hasher.update(b"\0")
        hasher.update(opts_hash.encode())
        key = f"disk-{hasher.hexdigest()[:12]}"
        final = copies_dir() / key
        if copy_info(final / "agy-plugin") is not None:
            return final / "agy-plugin", ""
        commit = ""

        def write_entries(tmp: Path) -> None:
            for rel, src in disk_files:
                out = tmp / rel
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(src.read_bytes())
                out.chmod(0o755 if (src.stat().st_mode & 0o111) else 0o644)

        note_doc = {"commit": None, "tree": None, "clone": str(root), **opts}

    final.parent.mkdir(parents=True, exist_ok=True)
    tmp = final.parent / f".tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    try:
        write_entries(tmp)
        _write_pinned_files(tmp / "agy-plugin", opts)
        (tmp / COPY_NOTE).write_text(json.dumps(note_doc))
        try:
            os.rename(tmp, final)
            console.say("agyplugin", "a copy of agy-plugin/ made", key=key, dir=console.where(final))
        except OSError as e:
            if copy_info(final / "agy-plugin") is None:
                raise
            console.detail("agyplugin", "another wb made this copy meanwhile", key=key, why=type(e).__name__)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return final / "agy-plugin", commit


def make_copy(root: Path | None = None) -> tuple[Path, str] | None:
    """Export `agy-plugin/` (excluding `test/`) + `shared_files` into an immutable copy under `copies_dir()`.

    Includes a hash of pinned `(wb, env)` in the copy directory key so installs with different
    `WB_HOME`/`WB_*` paths never clobber one another. Falls back cleanly to copying from disk
    when ``root`` is not a git repository.
    """
    return _make_copy_with_tree(root)


def _lsof_cwds(run_lsof: Callable[[], str] | None = None) -> list[Path]:
    """Every process's working directory on macOS, from `lsof -a -d cwd -Fn`'s `n` lines (#2016).

    `lsof` exits `1` when it could not inspect another user's PIDs, yet still prints every readable
    cwd on `stdout`: its output is read whatever the exit status. A `(deleted)` or unreadable
    (`(readlink: …)`) target is skipped, as `/proc/<pid>/cwd`'s equivalent is.
    """
    if run_lsof is None:
        def run_lsof() -> str:
            return subprocess.run(["lsof", "-a", "-d", "cwd", "-Fn"], capture_output=True,
                                  text=True, timeout=5, stdin=subprocess.DEVNULL,
                                  check=False).stdout
    try:
        out = run_lsof()
    except (OSError, subprocess.SubprocessError):
        return []
    cwds: list[Path] = []
    for line in out.splitlines():
        if not line.startswith("n"):
            continue
        raw = line[1:]
        if not os.path.isabs(raw) or raw.endswith(" (deleted)") or " (readlink:" in raw:
            continue
        cwds.append(Path(os.path.realpath(raw)))
    return cwds


def _proc_cwds(proc_root: Path = Path("/proc"),
               run_lsof: Callable[[], str] | None = None) -> list[Path]:
    """Every process's working directory: `/proc/<pid>/cwd` on Linux, `lsof` on macOS (#2016).

    Empty where neither is available or readable. A `run_lsof` given is always used, for the tests.
    """
    if run_lsof is not None or (not proc_root.is_dir() and sys.platform == "darwin"):
        return _lsof_cwds(run_lsof)
    try:
        pids = [e for e in proc_root.iterdir() if e.name.isdigit()]
    except OSError:
        return []
    cwds: list[Path] = []
    for entry in pids:
        try:
            raw = os.readlink(entry / "cwd")
        except (PermissionError, OSError):
            continue
        if raw.endswith(" (deleted)") or not os.path.isabs(raw):
            continue
        cwds.append(Path(os.path.realpath(raw)))
    return cwds


def _live_copy_roots(cdir_resolved: Path) -> set[Path]:
    """The copy directories under ``cdir_resolved`` a live process's `cwd` still points into (#2016).

    `wb update` deleted the snapshot an open `agy` session and its stdio MCP server sat in, so
    their next file read failed; a copy with a process inside it is kept until that process exits.
    """
    live: set[Path] = set()
    for cwd in _proc_cwds():
        if cwd != cdir_resolved and cwd.is_relative_to(cdir_resolved):
            live.add(cdir_resolved / cwd.relative_to(cdir_resolved).parts[0])
    return live


def _prune_copies(keep: set[Path]) -> None:
    """Remove old copies under `copies_dir()` not in ``keep`` nor held open by a live process."""
    cdir_resolved = copies_dir().resolve()
    keep_resolved = {k.resolve() for k in keep} | _live_copy_roots(cdir_resolved)
    try:
        candidates = list(copies_dir().iterdir())
    except OSError:
        return
    gone, left = 0, 0
    for d in candidates:
        if not d.is_dir():
            continue
        if d.resolve() not in keep_resolved and copy_info(d / "agy-plugin") is not None:
            shutil.rmtree(d, ignore_errors=True)
            gone += 1
            left += d.exists()
    if gone:
        console.say("agyplugin", "old copies removed", n=gone - left, kept=len(keep_resolved),
                    not_removed=left or None, dir=console.where(copies_dir()))


def _ts_runtime() -> str | None:
    """First available TS runtime (`bun` or `opencode`) on PATH, matching `bin/run` (#2019).

    Absolute, but not resolved: a symlink named `opencode` or `bun` keeps its basename, which
    `bin/run` reads for `BUN_BE_BUN=1`."""
    for name in ("bun", "opencode"):
        if found := shutil.which(name):
            return os.path.abspath(found)
    return None


def _is_workbench_skill(sdir: Path) -> bool:
    """True only when ``sdir`` is a real directory holding a valid `.workbench-skill.json` marker."""
    if sdir.is_symlink() or not sdir.is_dir():
        return False
    marker = sdir / SKILL_MARKER
    if marker.is_symlink() or not marker.is_file():
        return False
    try:
        doc = json.loads(marker.read_text())
    except (OSError, ValueError):
        return False
    return isinstance(doc, dict) and doc.get("managed_by") == "workbench"


def _is_our_plugin_entry(link: Path, root: Path | None = None) -> bool:
    """True if ``link`` is a Workbench plugin install (symlink to copies_dir() / clone or package `agy-workbench`)."""
    if link.is_symlink():
        if is_copy(link) or copy_info(link) is not None:
            return True
        raw = os.readlink(link)
        target = Path(raw) if os.path.isabs(raw) else (link.parent / raw)
        abs_target = os.path.abspath(target)
        cdir = os.path.abspath(copies_dir())
        if abs_target == cdir or abs_target.startswith(cdir + os.sep):
            return True
        if root is not None and abs_target == os.path.abspath((root / "agy-plugin").resolve()):
            return True
        return False
    return link.exists() and is_copy(link)


class _TopEntry(NamedTuple):
    key: str
    key_start: int
    val_start: int
    val_end: int


def _skip_ws(s: str, i: int) -> int:
    n = len(s)
    while i < n and s[i] in " \t\r\n":
        i += 1
    return i


def _scan_value(s: str, i: int) -> int:
    n = len(s)
    c = s[i]
    if c == '"':
        _, end = json.decoder.scanstring(s, i + 1)
        return end
    if c in "{[":
        close = "}" if c == "{" else "]"
        i = _skip_ws(s, i + 1)
        if i < n and s[i] == close:
            return i + 1
        while i < n:
            if c == "{":
                if s[i] != '"':
                    raise ValueError(f"expected object key at {i}")
                _, i = json.decoder.scanstring(s, i + 1)
                i = _skip_ws(s, i)
                if i >= n or s[i] != ":":
                    raise ValueError(f"expected ':' at {i}")
                i = _skip_ws(s, i + 1)
            i = _scan_value(s, i)
            i = _skip_ws(s, i)
            if i < n and s[i] == ",":
                i = _skip_ws(s, i + 1)
                continue
            if i < n and s[i] == close:
                return i + 1
            raise ValueError(f"expected ',' or '{close}' at {i}")
        raise ValueError(f"unterminated '{c}'")
    j = i
    while j < n and s[j] not in " \t\r\n,]}":
        j += 1
    if j == i:
        raise ValueError(f"unexpected character at {i}")
    return j


def _scan_top_object(s: str) -> tuple[int, int, list[_TopEntry]]:
    """Scan top-level keys and value spans of a valid JSON object string ``s``."""
    n = len(s)
    open_brace = _skip_ws(s, 0)
    if open_brace >= n or s[open_brace] != "{":
        raise ValueError("expected top-level JSON object")
    i = _skip_ws(s, open_brace + 1)
    entries: list[_TopEntry] = []
    if i < n and s[i] == "}":
        return open_brace, i, entries
    while i < n:
        if s[i] != '"':
            raise ValueError(f"expected object key at {i}")
        key_start = i
        key, after_key = json.decoder.scanstring(s, i + 1)
        i = _skip_ws(s, after_key)
        if i >= n or s[i] != ":":
            raise ValueError(f"expected ':' at {i}")
        val_start = _skip_ws(s, i + 1)
        val_end = _scan_value(s, val_start)
        entries.append(_TopEntry(key=key, key_start=key_start, val_start=val_start, val_end=val_end))
        i = _skip_ws(s, val_end)
        if i < n and s[i] == ",":
            i = _skip_ws(s, i + 1)
            continue
        if i < n and s[i] == "}":
            return open_brace, i, entries
        raise ValueError(f"expected ',' or '}}' at {i}")
    raise ValueError("unterminated top-level JSON object")


def _detect_indent(s: str, key_start: int) -> str:
    line_start = s.rfind("\n", 0, key_start)
    if line_start >= 0:
        prefix = s[line_start + 1 : key_start]
        if prefix and all(c in " \t" for c in prefix):
            return prefix
    return "  "


def _format_json_value(entry: dict, indent: str, multiline: bool) -> str:
    if not multiline:
        return json.dumps(entry)
    return ("\n" + indent).join(json.dumps(entry, indent=2).splitlines())


def _json_set_statusline(raw_text: str, entry: dict) -> str:
    """Surgically set top-level `"statusLine"` in ``raw_text`` while preserving all other bytes verbatim."""
    old_doc = json.loads(raw_text)
    open_brace, close_brace, entries = _scan_top_object(raw_text)
    multiline = "\n" in raw_text[open_brace:close_brace]
    matches = [i for i, e in enumerate(entries) if e.key == "statusLine"]
    if matches:
        target = entries[matches[-1]]
        indent = _detect_indent(raw_text, target.key_start)
        val_str = _format_json_value(entry, indent, multiline)
        new_text = raw_text[:target.val_start] + val_str + raw_text[target.val_end:]
    elif not entries:
        val_str = _format_json_value(entry, "  ", True)
        new_text = raw_text[:open_brace + 1] + f'\n  "statusLine": {val_str}\n' + raw_text[close_brace:]
    else:
        last = entries[-1]
        indent = _detect_indent(raw_text, last.key_start)
        if multiline:
            val_str = _format_json_value(entry, indent, True)
            insertion = f',\n{indent}"statusLine": {val_str}'
        else:
            insertion = f', "statusLine": {_format_json_value(entry, indent, False)}'
        new_text = raw_text[:last.val_end] + insertion + raw_text[last.val_end:]
    if json.loads(new_text) != {**old_doc, "statusLine": entry}:
        raise RuntimeError("internal error verifying updated Antigravity settings JSON")
    return new_text


def _json_remove_statusline(raw_text: str) -> str:
    """Surgically remove top-level `"statusLine"` in ``raw_text`` while preserving all other bytes verbatim."""
    old_doc = json.loads(raw_text)
    if "statusLine" not in old_doc:
        return raw_text
    open_brace, close_brace, entries = _scan_top_object(raw_text)
    matches = [i for i, e in enumerate(entries) if e.key == "statusLine"]
    if not matches:
        return raw_text
    idx = matches[-1]
    if len(entries) == 1:
        new_text = raw_text[:open_brace + 1] + raw_text[close_brace:]
    elif idx == len(entries) - 1:
        prev = entries[idx - 1]
        new_text = raw_text[:prev.val_end] + raw_text[entries[idx].val_end:]
    elif idx > 0:
        prev = entries[idx - 1]
        comma = raw_text.index(",", entries[idx].val_end)
        new_text = raw_text[:prev.val_end] + raw_text[comma:]
    else:
        new_text = raw_text[:entries[0].key_start] + raw_text[entries[1].key_start:]
    expected = {k: v for k, v in old_doc.items() if k != "statusLine"}
    if json.loads(new_text) != expected:
        raise RuntimeError("internal error verifying updated Antigravity settings JSON")
    return new_text


def _write_settings_bytes(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Atomically write ``data`` to ``path`` with exact file mode ``mode`` (never loosened by umask)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode & 0o777)
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _read_settings_raw(path: Path) -> tuple[bytes, str, dict, int] | None:
    """Read and validate Antigravity settings JSON, refusing malformed files by name."""
    if path.is_symlink():
        raise RuntimeError(f"malformed Antigravity settings at {path}: symlink is not supported; refusing to overwrite")
    if path.parent.exists() and not path.parent.is_dir():
        raise RuntimeError(f"malformed Antigravity settings at {path}: parent is not a directory; refusing to overwrite")
    if not path.exists():
        return None
    if not path.is_file():
        raise RuntimeError(f"malformed Antigravity settings at {path}: not a regular file; refusing to overwrite")
    try:
        file_mode = path.lstat().st_mode & 0o777
        raw_bytes = path.read_bytes()
        raw_text = raw_bytes.decode("utf-8")
        doc = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, ValueError) as e:
        raise RuntimeError(f"malformed Antigravity settings at {path}: {e}; refusing to overwrite") from e
    if not isinstance(doc, dict):
        raise RuntimeError(
            f"malformed Antigravity settings at {path}: expected JSON object, got {type(doc).__name__}; refusing to overwrite"
        )
    _, _, entries = _scan_top_object(raw_text)
    if sum(1 for e in entries if e.key == "statusLine") > 1:
        raise RuntimeError(
            f"malformed Antigravity settings at {path}: duplicate statusLine key; refusing to overwrite"
        )
    return raw_bytes, raw_text, doc, file_mode


def _is_our_statusline(val: object, inst: dict | None = None) -> bool:
    """True when ``val`` is Workbench's own `statusLine` command entry."""
    if not isinstance(val, dict) or val.get("type") != "command":
        return False
    cmd = val.get("command")
    if not isinstance(cmd, str) or not cmd:
        return False
    if cmd == str(plugin_link() / "bin" / "statusline"):
        return True
    if isinstance(inst, dict) and isinstance(sl := inst.get("status_line"), dict) and sl.get("command") == cmd:
        return True
    if os.path.isabs(cmd) and cmd.endswith("/agy-plugin/bin/statusline"):
        cdir = os.path.abspath(copies_dir())
        if os.path.abspath(cmd).startswith(cdir + os.sep):
            return True
    return False


def preflight(root: Path | None = None) -> None:
    """Fail closed before touching any file if a user skill, plugin dir, malformed settings, or missing TS runtime blocks install."""
    root = (root or PKG_ROOT).resolve()
    if _ts_runtime() is None:
        raise RuntimeError(
            "no TypeScript runtime (bun or opencode) found on PATH: install one before running wb setup --agy"
        )
    _read_settings_raw(agy_settings_path())
    link = plugin_link()
    if (link.exists() or link.is_symlink()) and not _is_our_plugin_entry(link, root):
        raise RuntimeError(
            f"conflicting agy plugin at {link} (not {PACKAGE}): move or remove it before running wb setup --agy"
        )
    for name in MANAGED_SKILLS:
        sdir = skills_dir() / name
        if (sdir.exists() or sdir.is_symlink()) and not _is_workbench_skill(sdir):
            raise RuntimeError(
                f"conflicting user skill at {sdir} (missing {SKILL_MARKER} with managed_by=workbench): "
                "refusing to overwrite existing skills"
            )


def _render_workbench_skill(root: Path, stage_dir: Path, final_dir: Path) -> None:
    """Render `skill/workbench/` via `agy-plugin/bin/run render-skill`, rewriting paths to ``final_dir``."""
    run_bin = root / "agy-plugin" / "bin" / "run"
    r = subprocess.run(
        [str(run_bin), "render-skill", str(stage_dir)],
        capture_output=True,
        text=True,
        timeout=60,
        stdin=subprocess.DEVNULL,
    )
    if r.returncode != 0:
        detail = (r.stderr or r.stdout or f"exit {r.returncode}").strip()
        raise RuntimeError(f"render-skill failed: {detail}")
    stage_str = str(stage_dir).rstrip("/")
    final_str = str(final_dir).rstrip("/")
    for md in stage_dir.rglob("*.md"):
        text = md.read_text(encoding="utf-8")
        if stage_str in text:
            md.write_text(text.replace(stage_str, final_str), encoding="utf-8")


def _flow_command_rows() -> list[dict]:
    """Valid non-repo flows with a slash `command` not colliding with `MANAGED_SKILLS`."""
    seen: set[str] = set()
    out: list[dict] = []
    for row in runs.flow_rows():
        if not isinstance(row, dict) or row.get("where") == "repo":
            continue
        cmd = row.get("command")
        name = row.get("name")
        if not (isinstance(cmd, str) and isinstance(name, str)):
            continue
        if not _FLOW_COMMAND_RE.fullmatch(cmd) or cmd in MANAGED_SKILLS or cmd in seen:
            continue
        seen.add(cmd)
        out.append(row)
    return out


def _render_command_skills(root: Path, stage_root: Path, flow_rows: list[dict]) -> None:
    """Render top-level slash-command and flow skills via `agy-plugin/bin/run render-commands`."""
    run_bin = root / "agy-plugin" / "bin" / "run"
    flows_file = stage_root / ".flows.json"
    flows_file.write_text(json.dumps(flow_rows), encoding="utf-8")
    try:
        r = subprocess.run(
            [str(run_bin), "render-commands", str(stage_root), "--flows", str(flows_file)],
            capture_output=True,
            text=True,
            timeout=60,
            stdin=subprocess.DEVNULL,
        )
        if r.returncode != 0:
            detail = (r.stderr or r.stdout or f"exit {r.returncode}").strip()
            raise RuntimeError(f"render-commands failed: {detail}")
    finally:
        if flows_file.exists():
            flows_file.unlink()


def _replace_skill_dir(src: Path, dest: Path) -> None:
    """Replace ``dest`` (already verified Workbench-managed or absent) atomically via same-filesystem stage."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    local_tmp = dest.parent / f".tmp-{dest.name}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    backup = dest.parent / f".old-{dest.name}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    try:
        shutil.copytree(src, local_tmp)
        had_old = dest.exists() or dest.is_symlink()
        if had_old:
            os.rename(dest, backup)
        try:
            os.rename(local_tmp, dest)
        except Exception:
            if had_old and backup.exists() and not dest.exists():
                os.rename(backup, dest)
            raise
        if had_old and backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
    finally:
        shutil.rmtree(local_tmp, ignore_errors=True)


def install(root: Path | None = None) -> list[str]:
    """`wb setup --agy`: copy plugin, symlink `~/.gemini/config/plugins/workbench`, and install managed skills."""
    root = (root or PKG_ROOT).resolve()
    preflight(root)

    got = _head_tree_with_shared(root)
    tree = got[1] if got is not None else ""
    made = _make_copy_with_tree(root, got)
    if made is None:
        raise RuntimeError(f"{root / 'agy-plugin'} does not hold plugin.json")
    copy_dir, commit = made

    link = plugin_link()
    prev_copy: set[Path] = set()
    if link.is_symlink():
        try:
            resolved_prev = link.resolve()
            if copy_info(resolved_prev) is not None:
                prev_copy.add(resolved_prev.parent)
        except OSError:
            pass

    prev_installed = read_installed()
    flow_rows = _flow_command_rows()
    installed_skills = list(MANAGED_SKILLS)

    copies_dir().mkdir(parents=True, exist_ok=True)
    stage_root = copies_dir() / f".tmp-skills-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    try:
        stage_root.mkdir(parents=True, exist_ok=True)
        wb_stage = stage_root / "workbench"
        _render_workbench_skill(root, wb_stage, skills_dir() / "workbench")
        (wb_stage / SKILL_MARKER).write_text(json.dumps({
            "managed_by": "workbench",
            "skill": "workbench",
            "clone": str(root),
            "tree": tree,
        }) + "\n")

        _render_command_skills(root, stage_root, flow_rows)
        for name in MANAGED_SKILLS:
            if name == "workbench":
                continue
            (stage_root / name / SKILL_MARKER).write_text(json.dumps({
                "managed_by": "workbench",
                "skill": name,
                "clone": str(root),
                "tree": tree,
            }) + "\n")

        for row in flow_rows:
            cmd = str(row["command"])
            if not (stage_root / cmd / "SKILL.md").is_file():
                continue
            sdir = skills_dir() / cmd
            # Respect user skill ownership: never overwrite an unmarked user skill for a flow command.
            if (sdir.exists() or sdir.is_symlink()) and not _is_workbench_skill(sdir):
                console.detail("agyplugin", "preserved conflicting user skill for flow command", skill=cmd)
                continue
            (stage_root / cmd / SKILL_MARKER).write_text(json.dumps({
                "managed_by": "workbench",
                "skill": cmd,
                "flow": row.get("name"),
                "clone": str(root),
                "tree": tree,
            }) + "\n")
            installed_skills.append(cmd)

        # Re-check preflight right before writing into ~/.gemini/config
        preflight(root)
        for name in installed_skills:
            _replace_skill_dir(stage_root / name, skills_dir() / name)
        prev_skills = prev_installed.get("skills") if isinstance(prev_installed, dict) and isinstance(prev_installed.get("skills"), list) else []
        for old_name in prev_skills:
            if (isinstance(old_name, str) and _SKILL_NAME_RE.fullmatch(old_name)
                    and old_name not in installed_skills and old_name not in MANAGED_SKILLS):
                old_dir = skills_dir() / old_name
                if _is_workbench_skill(old_dir):
                    shutil.rmtree(old_dir)
    finally:
        shutil.rmtree(stage_root, ignore_errors=True)

    link.parent.mkdir(parents=True, exist_ok=True)
    if link.is_symlink():
        link.unlink()
    elif link.exists():
        shutil.rmtree(link)
    link.symlink_to(copy_dir)

    settings_path = agy_settings_path()
    bak_path = settings_path.with_name("settings.json.bak")
    sl_entry = statusline_config()
    raw_settings = _read_settings_raw(settings_path)
    recorded_sl: dict | None
    if raw_settings is None:
        _write_settings_bytes(settings_path, (json.dumps({"statusLine": sl_entry}, indent=2) + "\n").encode("utf-8"), 0o600)
        recorded_sl = sl_entry
        sl_line = f"ok  statusLine configured in {settings_path} (stack_with_default)"
    else:
        raw_bytes, raw_text, doc, file_mode = raw_settings
        if "statusLine" not in doc:
            new_text = _json_set_statusline(raw_text, sl_entry)
            if not bak_path.exists() and not bak_path.is_symlink():
                _write_settings_bytes(bak_path, raw_bytes, file_mode)
            _write_settings_bytes(settings_path, new_text.encode("utf-8"), file_mode)
            recorded_sl = sl_entry
            sl_line = f"ok  statusLine configured in {settings_path} (stack_with_default)"
        elif _is_our_statusline(doc["statusLine"], prev_installed):
            if doc["statusLine"] != sl_entry:
                new_text = _json_set_statusline(raw_text, sl_entry)
                if not bak_path.exists() and not bak_path.is_symlink():
                    _write_settings_bytes(bak_path, raw_bytes, file_mode)
                _write_settings_bytes(settings_path, new_text.encode("utf-8"), file_mode)
            recorded_sl = sl_entry
            sl_line = f"ok  statusLine configured in {settings_path} (stack_with_default)"
        else:
            recorded_sl = None
            sl_line = (
                f"--  kept existing statusLine in {settings_path}; Workbench's was not added "
                f"— to stack {sl_entry['command']} with yours, see docs/agy.md"
            )

    opts = options(root)
    store.write_json(installed_path(), {
        "clone": str(root),
        "commit": commit or None,
        "tree": tree or None,
        "plugin": str(copy_dir),
        "wb": opts["wb"],
        "runtime": opts.get("runtime"),
        "skills": installed_skills,
        "status_line": recorded_sl,
    })
    _prune_copies({copy_dir.parent, *prev_copy})
    console.say("agyplugin", "agy plugin installed", copy=console.where(copy_dir),
                commit=commit[:12] if commit else None, skills=len(installed_skills))

    lines = [
        f"ok  agy plugin {link} → {copy_dir}" + (f" (as committed at {commit[:7]})" if commit else ""),
        f"ok  managed skills in {skills_dir()}: {', '.join(installed_skills)}",
        sl_line,
    ]
    if commit and gitops.git(root, "status", "--porcelain", "--", "agy-plugin", check=False).strip():
        lines.append("--  agy-plugin/ has uncommitted changes, which the copy leaves out: commit them, then wb setup --agy")
    lines.append(
        "--  optional: add \"mcp(workbench_wb/*)\" to permissions.allow in ~/.gemini/antigravity-cli/settings.json "
        "to allow Workbench MCP tools without repeated prompts"
    )
    return lines


def uninstall() -> list[str]:
    """`wb setup --agy --uninstall`: remove Workbench's plugin link, marked skills, and its `statusLine` key."""
    inst = read_installed()
    settings_path = agy_settings_path()
    raw_settings = _read_settings_raw(settings_path)
    extra = inst.get("skills") if isinstance(inst, dict) and isinstance(inst.get("skills"), list) else []
    clone_hint = Path(inst["clone"]) if isinstance(inst, dict) and isinstance(inst.get("clone"), str) else PKG_ROOT
    lines: list[str] = []

    if raw_settings is not None:
        _, raw_text, doc, file_mode = raw_settings
        if "statusLine" in doc:
            if _is_our_statusline(doc["statusLine"], inst):
                new_text = _json_remove_statusline(raw_text)
                _write_settings_bytes(settings_path, new_text.encode("utf-8"), file_mode)
                lines.append(f"ok  removed statusLine from {settings_path}")
            else:
                lines.append(f"--  preserved existing statusLine in {settings_path} (not Workbench's)")

    link = plugin_link()
    if link.is_symlink() or link.exists():
        if _is_our_plugin_entry(link, clone_hint):
            if link.is_symlink():
                link.unlink()
            else:
                shutil.rmtree(link)
            lines.append(f"ok  removed agy plugin {link}")
        else:
            lines.append(f"--  left {link} untouched (not a Workbench install)")

    candidates = list(dict.fromkeys([
        *MANAGED_SKILLS,
        *(s for s in extra if isinstance(s, str) and _SKILL_NAME_RE.fullmatch(s)),
    ]))
    for name in candidates:
        sdir = skills_dir() / name
        if not (sdir.exists() or sdir.is_symlink()):
            continue
        if _is_workbench_skill(sdir):
            shutil.rmtree(sdir)
            lines.append(f"ok  removed managed skill {sdir}")
        else:
            lines.append(f"--  preserved user skill {sdir} (not Workbench-managed)")

    if installed_path().exists():
        installed_path().unlink()
    _prune_copies(set())
    console.say("agyplugin", "agy plugin uninstalled", removed=len(lines))
    return lines or ["--  agy plugin is not installed"]


def loaded_from(root: Path | None = None) -> bool:
    """Whether the installed `agy` plugin loads from (or pins `bin/wb` in) ``root``."""
    root = (root or PKG_ROOT).resolve()
    link = plugin_link()
    if link.is_symlink():
        try:
            resolved = link.resolve()
        except OSError:
            resolved = None
        if resolved is not None:
            if resolved == (root / "agy-plugin").resolve():
                return True
            if note := copy_info(resolved):
                if Path(str(note.get("clone") or "")).resolve() == root:
                    return True
                wb = note.get("wb")
                if isinstance(wb, str) and os.path.isabs(wb) and Path(wb).resolve() == root / "bin" / "wb":
                    return True
    if inst := read_installed():
        if isinstance(inst.get("clone"), str) and Path(inst["clone"]).resolve() == root:
            return True
        if isinstance(inst.get("wb"), str) and os.path.isabs(inst["wb"]) and Path(inst["wb"]).resolve() == root / "bin" / "wb":
            return True
    return False


def refresh(root: Path | None = None) -> list[str]:
    """`wb update`'s: re-install the `agy` copy & rendered skills when this clone is loaded and HEAD moved."""
    root = (root or PKG_ROOT).resolve()
    if not loaded_from(root):
        return []
    link = plugin_link()
    try:
        resolved = link.resolve()
    except OSError:
        return []
    note = copy_info(resolved)
    if note is None:
        return []
    now = head_tree(root)
    if now is not None and note.get("tree") == now[1]:
        return []
    return install(root)


def _env_sh_runtime(env_path: Path) -> str | None:
    """`WB_AGY_RUNTIME` as `wb-env.sh` pins it (`[ -n "${WB_AGY_RUNTIME:-}" ] || WB_AGY_RUNTIME=…`), if it does."""
    try:
        text = env_path.read_text()
    except OSError:
        return None
    for line in text.splitlines():
        if not line.startswith("[ -n ") or "WB_AGY_RUNTIME" not in line:
            continue
        try:
            words = shlex.split(line)
        except ValueError:
            return None
        for i, word in enumerate(words):
            if word == "||" and i + 1 < len(words):
                key, sep, val = words[i + 1].partition("=")
                if sep and key == "WB_AGY_RUNTIME":
                    return val
    return None


def _pinned_runtime(resolved: Path, note: dict, inst: dict | None) -> str | None:
    """The TS runtime the installed copy runs: `wb-env.sh`'s `WB_AGY_RUNTIME`, else its records (older copies)."""
    if (pinned := _env_sh_runtime(resolved / "wb-env.sh")) is not None:
        return pinned
    if isinstance(note.get("runtime"), str):
        return note["runtime"]
    if isinstance(inst, dict) and isinstance(inst.get("runtime"), str):
        return inst["runtime"]
    return None


def doctor_lines() -> list[tuple[bool | None, str]]:
    """`wb doctor`'s lines for the `agy` plugin: `(True ok, False BAD, None informs)`."""
    link = plugin_link()
    inst = read_installed()
    has_markers = any(_is_workbench_skill(skills_dir() / n) for n in MANAGED_SKILLS)
    if not (link.exists() or link.is_symlink()) and inst is None and not has_markers:
        return [(None, "the agy plugin (Workbench inside Antigravity CLI) isn't installed (optional): "
                       "wb setup --agy from this clone")]

    if link.is_symlink() and not link.exists():
        return [(False, f"agy plugin: {link} is a broken symlink -> {os.readlink(link)}; run wb setup --agy")]
    if not (link.exists() or link.is_symlink()):
        return [(False, f"agy plugin: {link} is missing (partial install); run wb setup --agy")]
    if not link.is_symlink():
        return [(False, f"agy plugin: {link} is not a symlink into {copies_dir()} "
                        "(agy --sandbox blocks ~/.gemini/config/plugins/); run wb setup --agy")]

    resolved = link.resolve()
    if not is_copy(resolved):
        return [(False, f"agy plugin: {link} points to {resolved}, which holds no copy of {PACKAGE}; "
                        "run wb setup --agy")]
    note = copy_info(resolved)
    if note is None:
        return [(False, f"agy plugin: {link} points to {resolved}, not an installed copy under {copies_dir()}; "
                        "run wb setup --agy")]

    out: list[tuple[bool | None, str]] = []
    bad = False

    wb = note.get("wb") if isinstance(note.get("wb"), str) else (
        inst.get("wb") if isinstance(inst, dict) and isinstance(inst.get("wb"), str) else None
    )
    if not (isinstance(wb, str) and os.path.isabs(wb) and os.path.isfile(wb) and os.access(wb, os.X_OK)):
        out.append((False, f"agy plugin: pinned wb binary {wb!r} is missing or not executable; run wb setup --agy"))
        bad = True

    runtime = _pinned_runtime(resolved, note, inst)
    if isinstance(runtime, str) and runtime:
        # The pinned runtime is the copy's own: `wb doctor`'s PATH says nothing about it (#2019).
        if not (os.path.isabs(runtime) and os.path.isfile(runtime) and os.access(runtime, os.X_OK)):
            out.append((False, f"agy plugin: pinned TS runtime {runtime!r} is missing or not executable; "
                               "run wb setup --agy"))
            bad = True
    elif _ts_runtime() is None:
        out.append((False, "agy plugin: no TS runtime (bun or opencode) found on PATH; "
                           "install one or add it to PATH, then run wb setup --agy"))
        bad = True

    sl_bin = resolved / "bin" / "statusline"
    if not (sl_bin.is_file() and os.access(sl_bin, os.X_OK)):
        out.append((False, f"agy plugin: statusline wrapper {sl_bin} is missing or not executable; run wb setup --agy"))
        bad = True

    for name in MANAGED_SKILLS:
        sdir = skills_dir() / name
        if not (sdir.exists() or sdir.is_symlink()):
            out.append((False, f"agy plugin: managed skill {sdir} is missing; run wb setup --agy"))
            bad = True
        elif not _is_workbench_skill(sdir):
            out.append((False, f"agy plugin: {sdir} conflicts with a user skill (missing {SKILL_MARKER}); "
                               "move or remove it, then run wb setup --agy"))
            bad = True

    if agy_bin := shutil.which("agy"):
        try:
            r = subprocess.run(
                [agy_bin, "plugin", "validate", "--strict", str(resolved)],
                capture_output=True,
                text=True,
                timeout=30,
                stdin=subprocess.DEVNULL,
            )
            if r.returncode != 0:
                msg = (r.stderr or r.stdout or f"exit {r.returncode}").strip().splitlines()[-1]
                out.append((False, f"agy plugin: agy plugin validate --strict failed ({msg}); run wb setup --agy"))
                bad = True
        except (OSError, subprocess.TimeoutExpired) as e:
            out.append((False, f"agy plugin: agy plugin validate --strict failed ({e}); run wb setup --agy"))
            bad = True

    commit = note.get("commit") if isinstance(note.get("commit"), str) else None
    clone = Path(str(note.get("clone"))) if isinstance(note.get("clone"), str) else None
    if not bad:
        desc = (
            f"agy plugin: {link} -> {resolved} (as committed at {commit[:7]})"
            if commit else f"agy plugin: {link} -> {resolved}"
        )
        out.append((True, f"{desc}, runs {wb}"))

    if note.get("tree") and clone and (now := head_tree(clone)) and now[1] != note.get("tree"):
        out.append((None, f"agy plugin: copy is as of {str(commit)[:7]}, older than {clone}'s agy-plugin/ at "
                          f"{now[0][:7]} (behind this clone's HEAD: wb update or wb setup --agy updates it)"))
    return out
