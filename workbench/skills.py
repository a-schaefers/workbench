"""Claude's skill library for the local agents.

Claude writes skills from what review teaches (a correction that will recur, a recipe the repo
can't tell an agent) and hands each task only the ones that fit it. A handed skill reaches
OpenCode through the task's config layer (`skills`: one path per skill directory, which lists
exactly that skill); everything else in the library stays invisible, so an agent's prompt never
fills with skills it doesn't need. Between rounds the set can change: a skill is taken back by
leaving it out of the next layer.

The library is a git repository of its own (`$WB_SKILLS`, default ~/.local/share/workbench/skills),
so every skill has a history saying why it was written or changed. It never lives in
~/.claude/skills, which is the user's. Retired skills move to `retired/` and can come back.
Usage (offered to a task, loaded by the agent, the task's outcome, and the skill's version at the
time) comes from results.jsonl, which is what tells Claude a skill is clutter, needs rewriting,
or stopped helping after an edit.

Everything that enters the library, written here or imported from outside, is linted (check)
and scanned (scan.py) on the way in. A skill from outside is fetched into the state directory
first and never goes in by itself: Claude reads it, adapts it and adds it like its own.
"""
from __future__ import annotations

import codecs
import contextlib
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from . import scan, store, tuning

NAME = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
MAX_DESCRIPTION = 300   # all an agent sees before it decides to load the skill
MAX_LINES = 120         # a loaded skill spends the agent's context; most should be 20-60 lines
MAX_BYTES = 8000
MAX_FILES = 10          # supporting files (references/, scripts/, templates/): depth, not a dump
SUPPORT = re.compile(r"(?<![\w/.-])((?:references|scripts|templates|assets)/[\w./-]*\w)")
INCIDENT = re.compile(r"(?:#|\bPR\s*|\bissue\s*)\d{2,}\b|\b20\d\d-\d\d-\d\d\b", re.I)
CLUTTER = {"README.md", "CHANGELOG.md", ".env", ".gitignore", "LICENSE.txt"}


def library() -> Path:
    return Path(os.environ.get("WB_SKILLS") or Path.home() / ".local/share/workbench/skills")


# The operator's log (console.py, the 2026-12-06 design), src `skills`: the library's git children
# at their choke point (_child: verbose each, normal the one that failed), a skill added, patched,
# retired or restored, and a scan's refusal by its rules' names and counts. Never a skill's text:
# a finding quotes the line it found, which is why it is not in the line. console.py is imported
# where a line is written, never at the top: `wb complete skills` (a TAB, completion.live) imports
# this module, and that path loads no log.
_clock = time.monotonic  # as it was at import (console's own reason)


def _child(argv: list[str], r=None, t0: float | None = None, e=None, what: str = "failed",
           quiet: bool = False) -> None:
    """One git child's line: VERBOSE when it ran (``t0``: when it began), NORMAL when it failed
    (its answer as foreign text), never answered or could not start (``e``). ``quiet``: a failure
    that is its caller's answer (rev and history of a library with no commit yet), so verbose
    with its exit, as one that ran. ``argv`` begins after `git -C <library>`; a URL in it loses
    its login, its query and its fragment, and a commit's -m text is a size (console.argv)."""
    from . import console
    if e is not None:
        console.say("skills", what, cmd=console.argv(["git", *argv]), err=console.err(e))
    elif r is not None and r.returncode and not quiet:
        console.say("skills", what, cmd=console.argv(["git", *argv]), exit=r.returncode,
                    said=console.foreign(r.stderr or r.stdout) or None)
    elif r is not None and t0 is not None and console.verbose():
        console.detail("skills", console.argv(["git", *argv]), exit=r.returncode,
                       ms=int((_clock() - t0) * 1000))


def _run_git(*args: str, quiet: bool = False) -> str:
    t0 = _clock()
    r = subprocess.run(["git", "-C", str(library()), "-c", "log.showSignature=false", *args],  # its
                       capture_output=True, text=True, encoding="utf-8",  # log lines are parsed
                       errors="replace")  # (the 2026-11-16 audit); never a crash on a byte (#664)
    _child(list(args), r, t0, quiet=quiet)
    if r.returncode:
        raise RuntimeError((r.stderr or r.stdout).strip())
    return r.stdout


def _git(*args: str, quiet: bool = False) -> str:
    """git in the library, made on first use. Its branch is master, set after a plain init: git
    before 2.28 has no `init -b`, and the library was never made, every skill command ending in
    a traceback (#527). ``quiet``: _child's, for a call whose failure is its caller's answer."""
    lib = library()
    if not (lib / ".git").exists():
        lib.mkdir(parents=True, exist_ok=True)
        _run_git("init", "-q")
        _run_git("symbolic-ref", "HEAD", "refs/heads/master")
    return _run_git(*args, quiet=quiet)


def rev(name: str) -> str:
    """The skill's version: the library commit that last changed it ("" before the first)."""
    try:  # quiet: a library with no commit yet fails here, once per skill of every wb start
        return _git("log", "-1", "--format=%h", "--", name, quiet=True).strip()
    except RuntimeError:
        return ""


def revs(names: list[str]) -> dict[str, str]:
    return {n: rev(n) for n in names}


# Two sessions acting on the lessons nudge at once: B's `git add` landed between A's add and its
# commit, A's path-less commit took both skills under A's message, and B, finding nothing to
# commit, left b's message, source and review record out of the history; or one git call met the
# other's index.lock and failed after its files were in place, a skill live but uncommitted (the
# half-there state #604 fixed) and its rev() the previous version's (#822). Each change holds
# one library-wide lock (in the state directory, which no lane reads) from its first read to its
# commit, and commits only its own skill's paths. Reentrant: patch holds it through add.
_HELD = [0]


@contextlib.contextmanager
def _library_lock():
    if _HELD[0]:
        _HELD[0] += 1
        try:
            yield
        finally:
            _HELD[0] -= 1
        return
    with store.locked(store.home() / "locks" / "skills.lock"):
        _HELD[0] = 1
        try:
            yield
        finally:
            _HELD[0] = 0


def _commit(message: str, *paths: str) -> None:
    """Commit as the user; a machine without a git identity still gets its history. Unsigned and
    without hooks: the library is workbench's own record, not one of the user's projects, and a
    signing prompt or a global hook made `wb skill add` fail from Claude's Bash (the 2026-11-16
    audit). gitops' commits land in the user's projects: they stay signed but run no hooks
    either (gitops.NO_HOOKS)."""
    from . import console
    t0 = _clock()
    asked = subprocess.run(["git", "-C", str(library()), "config", "user.email"], capture_output=True)
    if console.verbose():  # its exit is its answer (1: no identity set), its output never in a line
        console.detail("skills", "git config user.email", exit=asked.returncode,
                       ms=int((_clock() - t0) * 1000))
    who = [] if asked.stdout.strip() else \
        ["-c", "user.name=workbench", "-c", "user.email=workbench@localhost"]
    t0 = _clock()
    r = subprocess.run(["git", "-C", str(library()), *who, "-c", "commit.gpgsign=false",
                        "-c", f"core.hooksPath={os.devnull}", "commit", "-q", "--no-verify", "-m", message,
                        *(["--", *paths] if paths else [])],  # its own skill's paths alone (#822)
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    _child(["commit", "-q", "--no-verify", "-m", message, *(["--", *paths] if paths else [])], r, t0,
           what="the library's commit failed")
    if r.returncode:
        raise RuntimeError((r.stderr or r.stdout).strip())


def parse(skill_md: Path) -> dict:
    """{name, description, license, body} from a SKILL.md: YAML-ish front matter, top-level keys,
    a value folded from its indented lines (`description: >` as public skills often write it).
    A leading UTF-8 BOM (a Windows editor's) is dropped: before the `---` it hid the front matter,
    and the skill was refused for its name and description (#479, the audit of 1.8)."""
    text = skill_md.read_text(encoding="utf-8-sig")
    meta, body, key = {}, text, None
    m = re.match(r"^---\n(.*?)\n---\n?(.*)$", text, re.S)
    if m:
        body = m.group(2)
        for line in m.group(1).splitlines():
            if line[:1] in (" ", "\t"):
                if key:
                    meta[key] = f"{meta[key]} {line.strip()}".strip()
                continue
            k, sep, v = line.partition(":")
            key = k.strip() if sep else None
            if key:
                v = v.strip()
                meta[key] = "" if v in ("|", ">", "|-", ">-", "|+", ">+") else v.strip("\"'")
    return {"name": meta.get("name", ""), "description": meta.get("description", ""),
            "license": meta.get("license", ""), "paths": globs(meta.get("paths", "")),
            "body": body, "text": text}


def globs(value: str) -> list[str]:
    """`paths:` as a skill writes it, one line (`"src/**/*.ts, *.sql"`, `[a, b]`) or a YAML list
    (`- a` lines, which parse folds into one): the globs, quotes and brackets dropped."""
    value = value.strip().removeprefix("[").removesuffix("]")
    parts = re.split(r",|(?:^|\s)-\s+", value)
    return [g for g in (x.strip().strip("\"'") for x in parts) if g]


def glob_re(pattern: str) -> re.Pattern:
    """A repo-relative glob as git and Claude Code's `paths:` read it: `*` and `?` within one
    directory, `**` across any; a glob without a `/` matches a file's name in any directory."""
    pat = pattern.removeprefix("./")
    if "/" not in pat.rstrip("/"):
        pat = "**/" + pat
    out, i = "", 0
    while i < len(pat):
        if pat.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pat.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pat[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pat[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(pat[i]), i + 1
    if pat.endswith("/"):  # a directory: everything under it
        out += ".*"
    return re.compile(out + r"\Z")


# a path a spec names: `src/app.ts`, workbench/cli.py, docs/ (a word with a `/` or an extension);
# URLs and absolute paths are no project's files
SPEC_PATH = re.compile(r"(?<![\w./:-])((?:[\w.-]+/)+[\w.-]*|[\w-]+(?:\.[\w-]+)*\.[A-Za-z][\w]{0,7})(?![\w/:])")


def spec_paths(text: str) -> set[str]:
    """The repo-relative paths a spec names."""
    return {m.rstrip(".") for m in SPEC_PATH.findall(text) if not m.startswith(("/", "."))}


def path_hits(paths: list[str], named: set[str]) -> bool:
    """Whether any of a skill's `paths:` globs matches a path the spec names."""
    res = [glob_re(g) for g in paths]
    return any(r.match(n) for r in res for n in named)


def check(skill_md: Path, name: str, alone: bool = False,
          kept: Path | None = None) -> tuple[list[str], list[str]]:
    """(problems that refuse it, warnings worth fixing) for a skill about to enter the library.
    ``alone``: the file is copied by itself (`wb skill add --from <file>`), so what sits beside
    it isn't the skill's: its parent (a scratch directory, /tmp) once passed a references/ path
    the library's copy lacked, warned of its clutter and walked its whole tree (#907, the third
    audit of 2026-11-21). ``kept``: then, the library's copy it updates, whose other files stay."""
    problems, warnings = [], []
    if not skill_md.is_file():
        return [f"no {skill_md}"], []
    s = parse(skill_md)
    if not NAME.match(name):
        problems.append(f"name {name!r}: lowercase words joined by hyphens")
    elif name == "retired":
        problems.append("`retired` is where the library keeps retired skills; pick another name")
    if s["name"] != name:
        problems.append(f"front matter name is {s['name']!r}, the directory is {name!r}")
    if not s["description"]:
        problems.append("no description: it is all the agent sees before deciding to load it")
    elif len(s["description"]) > MAX_DESCRIPTION:
        problems.append(f"description is {len(s['description'])} chars (max {MAX_DESCRIPTION})")
    if len(s["text"].encode()) > MAX_BYTES:
        problems.append(f"{len(s['text'].encode())} bytes (max {MAX_BYTES}): split it or cut it")
    lines = s["body"].count("\n") + 1
    if lines > MAX_LINES:
        warnings.append(f"{lines} lines: a loaded skill spends the agent's context; aim for 20-60")
    if re.search(r"(?<![\w.])(/home/|/Users/|/root/|/var/home/|~/)", s["text"]):  # Linux, macOS, Silverblue
        warnings.append("names a path outside the repo: agents go looking for such paths; "
                        "describe the thing instead")
    for g in s["paths"]:  # repo-relative, as a task's files are: anything else never matches
        if g.startswith(("/", "~")) or ".." in g.split("/"):
            problems.append(f"paths: {g!r} isn't a path in the repo: globs are relative to its root")
    if s["description"] and not re.search(r"\b(when|for|before|after|if)\b", s["description"], re.I):
        warnings.append("the description should say when to use it (\"Use when ...\")")
    # what a directory skill ships beside its SKILL.md
    root = kept if alone else skill_md.parent
    for ref in sorted(set(SUPPORT.findall(s["body"]))):
        if root is not None and (root / ref).exists():
            continue
        # scripts/, templates/ and assets/ are ordinary project directories too: "put the page in
        # templates/polls/detail.html, run scripts/test.sh" was refused with no way in but
        # rewording (#738, the 2026-11-21 audit). Refused only where it must be the skill's own:
        # references/ (a skill's word), or a directory of that name the skill has.
        top = ref.split("/", 1)[0]
        if top == "references" or root is not None and (alone or skill_md.name == "SKILL.md") \
                and (root / top).is_dir():
            problems.append(f"names {ref}, which the skill doesn't have: the agent would go looking")
        else:
            warnings.append(f"names {ref}, which the skill doesn't have: if it is the skill's own "
                            "file, add it; if it is a path in the project, ignore this")
    if not alone and skill_md.name == "SKILL.md" and root.is_dir():
        extra = [p for p in root.rglob("*") if p.is_file() and p != skill_md
                 and ".git" not in p.relative_to(root).parts]
        clutter = sorted(p.name for p in extra if p.name in CLUTTER)
        if clutter:
            warnings.append(f"{', '.join(clutter)}: a skill's directory is for the agent; leave these out")
        if len(extra) > MAX_FILES:
            warnings.append(f"{len(extra)} supporting files (aim for at most {MAX_FILES}): keep "
                            "the depth an agent needs, by topic")
    if len(INCIDENT.findall(s["body"])) >= 3:
        warnings.append("reads like an incident log (issue numbers, dates): state the rule and why, "
                        "not the story")
    return problems, warnings


def available() -> dict[str, dict]:
    """The library's live skills: name -> {path, description, paths}."""
    lib = library()
    out = {}
    if lib.is_dir():
        for md in sorted(lib.glob("*/SKILL.md")):
            s = parse(md)
            out[md.parent.name] = {"path": md.parent, "description": s["description"], "paths": s["paths"]}
    return out


def resolve(names: list[str]) -> list[Path]:
    """The skill directories for a task's config layer; unknown names are an error."""
    have = available()
    missing = [n for n in names if n not in have]
    if missing:
        raise KeyError(", ".join(missing))
    return [have[n]["path"] for n in names]


def add(src: Path, name: str, message: str, source: str = "",
        reviewed: tuple[str, ...] = ()) -> tuple[str, list[str]]:
    with _library_lock():  # from reading the old copy to the commit (#822)
        verb, warnings = _add(src, name, message, source, reviewed)
    from . import console  # the lock let go first (a patch holds its own through this)
    console.say("skills", "skill " + verb, name=name, warnings=len(warnings) or None,
                reviewed=", ".join(sorted(set(reviewed))) or None, imported=1 if source else None)
    return verb, warnings


def _add(src: Path, name: str, message: str, source: str,
         reviewed: tuple[str, ...]) -> tuple[str, list[str]]:
    """Copy a skill (a SKILL.md, or a directory holding one and its files) into the library and
    commit it. Returns ("added"|"updated", warnings); raises ValueError with the problems. The
    scan refuses a critical finding; on an update only what the change brought in counts.
    `source` (where an imported skill came from: url@commit, license) goes in the commit.
    `reviewed`: the scan's rules Claude has read the findings of and judged safe (`--reviewed`):
    those pass as warnings, recorded in the commit; a legitimate skill (rustup's install line,
    a Dockerfile) once had no way in (#455). Never one in scan.UNREVIEWABLE."""
    src_md = src / "SKILL.md" if src.is_dir() else src
    if src.resolve().is_relative_to(library().resolve()):  # it would be scanned against itself
        raise ValueError(f"{src} is in the library: edit a copy elsewhere and add that, or use "
                         "wb skill patch")
    dest = library() / name
    problems, warnings = check(src_md, name, alone=not src.is_dir(),
                               kept=dest if dest.is_dir() else None)  # #907
    found = scan.scan(src)
    if dest.exists():
        found = scan.new_findings(found, scan.scan(dest))
    bad = set(reviewed) & scan.UNREVIEWABLE
    from . import console
    if bad:
        console.say("skills", "skill refused: --reviewed names a rule no reading can pass", name=name,
                    rules=", ".join(sorted(bad)))
        raise ValueError(f"--reviewed can't pass {', '.join(sorted(bad))}: what it finds can't "
                         "be judged by reading the skill")
    passed = lambda f: f["severity"] == "critical" and f["rule"] in reviewed  # noqa: E731
    stopped = [(x, f) for x, f in zip(scan.lines(found), found)
               if f["severity"] == "critical" and not passed(f)]
    problems += [f"scan: {x}" for x, _ in stopped]
    warnings += [f"scan: {x}" for x, f in zip(scan.lines(found), found)
                 if f["severity"] != "critical"]
    passes = [x for x, f in zip(scan.lines(found), found) if passed(f)]
    warnings += [f"scan, reviewed: {x}" for x in passes]
    warnings += [f"--reviewed {r}: no such finding" for r in sorted(set(reviewed))
                 if not any(f["rule"] == r for f in found)]
    if problems:
        # the rules' names and how many: a finding's line quotes the skill's text
        console.say("skills", "skill refused", name=name, problems=len(problems) - len(stopped) or None,
                    scan=len(stopped) or None,
                    rules=", ".join(sorted({str(f["rule"]) for _, f in stopped})) or None)
        if any(f["rule"] not in scan.UNREVIEWABLE for _, f in stopped):
            problems.append("read each; if it is safe as written, --reviewed <rule> lets it in "
                            "and records that in the library")
        raise ValueError("; ".join(problems))
    if passes:
        message += "\n\nReviewed (the scan's critical findings, judged safe):\n" + \
            "\n".join(f"- {x}" for x in passes)
    verb = "updated" if dest.exists() else "added"
    _git("status")  # makes the repository on first use
    _put(src, dest)
    try:
        md = dest / "SKILL.md"
        if (raw := md.read_bytes()).startswith(codecs.BOM_UTF8):  # the library's copy without it (#479)
            md.write_bytes(raw[len(codecs.BOM_UTF8):])
        _git("add", "-A", "--", name)
        if _git("status", "--porcelain", "--", name).strip():
            _commit(f"{name}: {message}" + (f"\n\nSource: {source}" if source else ""), name)
    except (OSError, RuntimeError) as e:  # a failed git child is _child's line: this is its effect
        console.say("skills", "skill not " + verb + ": the library's copy is put back", name=name,
                    err=console.err(e) if isinstance(e, OSError) else "the library's git failed")
        _undo_put(name, dest, verb == "updated")  # never live but uncommitted (#604, #822)
        raise
    return verb, warnings


def _undo_put(name: str, dest: Path, had: bool) -> None:
    """Put the library's committed copy of ``name`` back after a failed commit: the old one, or
    none for a skill that was new."""
    try:
        _git("reset", "-q", "--", name)
    except RuntimeError:
        pass
    if not had:
        shutil.rmtree(dest, ignore_errors=True)
        return
    try:
        _git("checkout", "-q", "HEAD", "--", name)
        _git("clean", "-fdq", "--", name)  # the new copy's files the old one hadn't
    except RuntimeError:
        pass


def _put(src: Path, dest: Path) -> None:
    """The skill's files at ``dest``, all or none: a directory is copied into a scratch directory
    in the library (`.adding-<name>-…`: on dest's file system, and no `*/SKILL.md` a skill is
    listed by) and renamed into place, a SKILL.md written beside its old one and renamed over
    it. Copied straight into the library, a link the copy couldn't follow left the skill half
    there, live but uncommitted, and an update's committed copy replaced by the partial one (#604,
    Claude's audit of 1.90). A failure raises OSError (shutil.Error), the old copy as it was."""
    lib = library()
    if not src.is_dir():
        dest.mkdir(parents=True, exist_ok=True)
        tmp = dest / f".SKILL.md.{os.getpid()}.tmp"
        try:
            shutil.copyfile(src, tmp)
            os.replace(tmp, dest / "SKILL.md")
        finally:
            tmp.unlink(missing_ok=True)
        return
    staged = Path(tempfile.mkdtemp(prefix=f".adding-{dest.name}-", dir=lib))
    try:
        shutil.copytree(src, staged / "new", ignore=shutil.ignore_patterns(".git"))
        if dest.exists():
            os.rename(dest, staged / "old")
        try:
            os.rename(staged / "new", dest)
        except OSError:
            if (staged / "old").exists():
                os.rename(staged / "old", dest)
            raise
    finally:
        shutil.rmtree(staged, ignore_errors=True)


def patch(name: str, old: str, new: str, message: str) -> list[str]:
    """Fix one passage of a skill in place (the sentence that misled, not an appended
    correction): `old` must occur exactly once in its SKILL.md. Checked, scanned and committed
    like add; returns the warnings."""
    with _library_lock():  # the text read is the one replaced (#822)
        return _patch(name, old, new, message)


def _patch(name: str, old: str, new: str, message: str) -> list[str]:
    have = available()
    if name not in have:
        raise KeyError(name)
    text = (have[name]["path"] / "SKILL.md").read_text()
    n = text.count(old)
    if n != 1:
        raise ValueError(f"the text to replace occurs {n} times in {name}'s SKILL.md; "
                         "quote exactly one passage (wb skill show " + name + ")")
    with tempfile.TemporaryDirectory() as tmp:
        draft = Path(tmp) / name
        shutil.copytree(have[name]["path"], draft)
        (draft / "SKILL.md").write_text(text.replace(old, new))
        return add(draft, name, message)[1]


def fetch(src: str, subdir: str | None = None) -> tuple[Path, dict, list[Path]]:
    """A skill from outside, for Claude to read: clone a git URL (owner/repo means GitHub) into
    the state directory's imports/, or take a local path as it is. Returns (the copy's root, its
    provenance {source, rev}, the skill directories in it, or just `subdir`)."""
    local = Path(src).expanduser()
    if local.exists():
        root, url = local.resolve(), str(local.resolve())
    else:
        url = src if "://" in src or src.startswith("git@") else f"https://github.com/{src}"
        # named from the URL without its login or its query: named from it whole, a short URL's
        # password or token was the directory's name, which the log's clone line, `wb skill
        # import`'s "read it all: <dir>" and $WB_HOME/imports all showed (the 2026-12-06 review)
        slug = re.sub(r"[^\w.-]+", "-", _place(url).split("://")[-1]).strip("-")[-60:]
        root = store.home() / "imports" / slug
        shutil.rmtree(root, ignore_errors=True)
        root.parent.mkdir(parents=True, exist_ok=True)
        # the URL before `--`, where the log's line keeps it (without its login or its query):
        # after it, console.argv shows a size, since what follows `--` is a prompt elsewhere
        from . import console
        shown, t0 = ["clone", "-q", "--depth", "1", url, console.where(root)], _clock()
        try:
            r = subprocess.run(["git", "clone", "-q", "--depth", "1", "--", url, str(root)],
                               capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=300, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        except (OSError, subprocess.TimeoutExpired) as e:
            _child(shown, e=e, what="a skill's clone could not run or never answered")
            raise
        _child(shown, r, t0, what="a skill's clone failed")
        if r.returncode:
            # the URL as a line may show it: one with a login in it (https://<token>@host, the
            # owner's private repository) went whole into this error, and from it to the caller's
            # terminal, the driver's transcript and the import's recorded source (2026-12-06)
            raise RuntimeError(f"git clone {no_login(url)}: {no_login((r.stderr or r.stdout).strip())}")
        url = no_login(url)
    t0 = _clock()
    head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    if not head.returncode:  # a local path that is no repository has no rev: its answer, not a failure
        _child(["rev-parse", "HEAD"], head, t0)
    meta = {"source": url, "rev": head.stdout.strip() if head.returncode == 0 else ""}
    if subdir:
        found = [root / subdir] if (root / subdir / "SKILL.md").is_file() else []
    else:
        found = sorted(md.parent for md in root.rglob("SKILL.md")
                       if ".git" not in md.relative_to(root).parts)
    return root, meta, found


# A URL's login, whole: everything before the last @ of its host part. ACCOUNT: the one kind
# that stays where a URL is shown or recorded, a short plain account name with no password
# (ssh://git@host, https://<org>@dev.azure.com). Anything else is a credential or can't be told
# from one: a password, a token by its prefix, a long name, one with a dot or an underscore (a
# JWT, `oauth2-<token>`); the first rule here, by token shapes alone, let those through (the
# 2026-12-06 review). URL_QUERY: a URL's query or fragment (`?private_token=…`), dropped too.
URL_LOGIN = re.compile(r"(?<=://)[^\s/?#'\"]*@")
ACCOUNT = re.compile(r"(?!glpat-)[A-Za-z][A-Za-z0-9-]{0,18}", re.A)
URL_QUERY = re.compile(r"(\w+://[^\s?#'\"]*)[?#][^\s'\"]*")


def no_login(text: str) -> str:
    """``text`` with each URL's login taken out, unless it is a plain account name (ACCOUNT), and
    each URL's query and fragment: what fetch says and records of a clone's URL, in git's own
    quoted words too."""
    text = URL_LOGIN.sub(lambda m: m.group() if ACCOUNT.fullmatch(m.group()[:-1]) else "", text or "")
    return URL_QUERY.sub(r"\1", text)


def _place(url: str) -> str:
    """A clone URL as the place it names: no login at all (an account name neither), no query,
    no fragment. What its directory under imports/ is named from."""
    return URL_QUERY.sub(r"\1", URL_LOGIN.sub("", url))


def license_of(skill: Path, root: Path) -> str:
    """What the skill says it may be used under: its front matter, else the nearest LICENSE file."""
    said = parse(skill / "SKILL.md")["license"]
    named = next((f for f in sorted(skill.glob("LICEN[CS]E*")) if f.name in said), None)
    if said and not named:
        return said
    for d in [skill, *skill.parents]:
        for f in [named] if named and d == skill else sorted(d.glob("LICEN[CS]E*")):
            heads = [l.strip() for l in f.read_text(errors="replace").splitlines() if l.strip()][:2]
            first = " ".join(heads) if heads and len(heads[0]) < 20 else (heads or [""])[0]
            return f"{first} ({f.relative_to(root)})" if first else str(f.relative_to(root))
        if d == root:
            break
    return "none found"


def retire(name: str, message: str) -> None:
    with _library_lock():  # (#822)
        if name not in available():
            raise KeyError(name)
        (library() / "retired").mkdir(exist_ok=True)
        shutil.rmtree(library() / "retired" / name, ignore_errors=True)  # an older retired copy
        _git("rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", f"retired/{name}")  # only that
        _git("mv", name, f"retired/{name}")
        _commit(f"{name}: retired: {message}", name, f"retired/{name}")
    from . import console
    console.say("skills", "skill retired", name=name)


def restore(name: str) -> None:
    with _library_lock():  # (#822)
        if not (library() / "retired" / name / "SKILL.md").is_file():
            raise KeyError(name)
        if (library() / name).exists():
            raise ValueError(f"{name} is in the library already: retire it first")
        _git("mv", f"retired/{name}", name)
        _commit(f"{name}: restored", name, f"retired/{name}")
    from . import console
    console.say("skills", "skill restored", name=name)


def history(name: str, n: int = 5) -> list[str]:
    try:  # quiet: no commit yet is no history, its answer
        return [l for l in _git("log", f"-{n}", "--format=%ad %s", "--date=short", "--",
                                 name, f"retired/{name}", quiet=True).splitlines() if l]
    except RuntimeError:
        return []


def loaded(task: store.Task) -> list[str]:
    """The skills the agent actually loaded during the task, from its events."""
    rows, _ = store.read_jsonl(task.dir / "events.jsonl")
    seen = []
    for r in rows:
        if r.get("kind") == "tool" and r.get("tool") == "skill" and r.get("ok") and r.get("brief"):
            if r["brief"] not in seen:
                seen.append(r["brief"])
    return seen


def _tally() -> dict:
    return {"n": 0, "accepted": 0, "first_try": 0, "reviews": 0}


def _count(t: dict, r: dict) -> None:
    t["n"] += 1
    t["accepted"] += tuning.credit(r)  # the agent's kept share: no takeover's (#647), landed steps (#722)
    t["first_try"] += tuning.agent_landed(r) and not tuning.agent_reviews(r)
    t["reviews"] += tuning.agent_reviews(r)  # a round the spec cost isn't the skill's


def usage(current: dict[str, str] | None = None) -> dict[str, dict]:
    """Per skill, over finished real tasks: how often it was offered and loaded, and how the
    tasks that loaded it went (`with`: accepted, accepted with no review round, review rounds)
    against tasks in the same repos that didn't load it (`without`). `since` counts the loads of
    its current version (`current`: name -> rev), so an edit can be judged on its own."""
    rows = [r for r in store.results() if tuning.judged(r)]
    out: dict[str, dict] = {}
    for r in rows:
        for n in r.get("skills_offered") or []:
            u = out.setdefault(n, {"offered": 0, "loaded": 0, "accepted": 0, "last": 0, "repos": set(),
                                   "with": _tally(), "without": _tally(), "since": _tally()})
            u["offered"] += 1
            u["last"] = max(u["last"], r.get("ts", 0))
            if n in (r.get("skills_loaded") or []):
                u["loaded"] += 1
                u["accepted"] += tuning.credit(r)
                u["repos"].add(r.get("repo"))
                _count(u["with"], r)
                if current and current.get(n) and (r.get("skills_rev") or {}).get(n) == current[n]:
                    _count(u["since"], r)
    for n, u in out.items():
        for r in rows:
            if r.get("repo") in u["repos"] and n not in (r.get("skills_loaded") or []):
                _count(u["without"], r)
    return out


def record_line(u: dict | None) -> str:
    """offered · loaded · how those went, against the same repos without it."""
    if not u:
        return "offered 0 · loaded 0"
    w, wo, s = u["with"], u["without"], u["since"]
    out = f"offered {u['offered']} · loaded {u['loaded']}"
    if w["n"]:
        out += (f" · {round(w['accepted'], 1):g} accepted, {w['first_try']} with no review round, "
                f"{w['reviews'] / w['n']:.1f} review rounds a task")
    if wo["n"]:
        out += (f" · same repos without it: {wo['accepted'] / wo['n']:.0%} accepted, "
                f"{wo['reviews'] / wo['n']:.1f} review rounds ({wo['n']} tasks)")
    if s["n"] and s["n"] < w["n"]:
        out += f" · since its last edit: {round(s['accepted'], 1):g} of {s['n']} accepted"
    if u["repos"]:
        out += f" · loaded in {len(u['repos'])} repo{'s' if len(u['repos']) > 1 else ''}"
    return out


def advice(u: dict | None, now: float) -> str:
    """One line for Claude: is the skill pulling its weight, and what to do if not? Too few
    tasks is not evidence either way (a skill nobody needed yet is not a bad skill)."""
    if not u or not u["offered"]:
        return "never offered yet"
    w, wo, s = u["with"], u["without"], u["since"]
    if u["offered"] >= 3 and not u["loaded"]:
        return "offered but never loaded: rewrite the description, or retire it"
    if s["n"] >= 2 and not s["accepted"] and s["n"] < w["n"]:
        return "its last edit hasn't helped: no task since was accepted; read wb lessons, patch it again"
    if w["n"] >= 3 and w["accepted"] / w["n"] < 0.5:
        return "loaded, yet most of those tasks failed: patch it with what review taught (wb lessons)"
    if w["n"] >= 3 and wo["n"] >= 3 and w["reviews"] / w["n"] >= wo["reviews"] / wo["n"] \
            and w["accepted"] / w["n"] <= wo["accepted"] / wo["n"]:
        return "tasks that load it go no better than those without: sharpen it, or retire it"
    if now - u["last"] > 60 * 86400:
        return "not offered in 60 days: retire it if it's no longer useful"
    return ""


WORD = re.compile(r"[a-z][a-z0-9]{3,}")
STOP = {"when", "with", "that", "this", "from", "into", "your", "what", "them", "then", "they",
        "have", "uses", "using", "used", "each", "only", "file", "files", "code", "make", "should",
        "must", "write", "task", "tasks", "agent", "skill", "test", "tests", "before", "after",
        # words any spec or skill says, whatever it is about (seen matching a pathfinding spec to
        # a parsing skill on "rows", "keep", "step", "passes")
        "check", "keep", "step", "steps", "rule", "rules", "never", "like", "stop", "need",
        "also", "same", "still", "where", "which", "work", "change", "first", "exactly", "every",
        "pass", "passes", "there", "other", "than", "more", "less", "does", "just"}
SUFFIXES = ("ing", "ers", "er", "es", "ed", "s", "e")


def _stem(w: str) -> str:
    """Crude, but enough that "parse", "parser" and "parsing" meet."""
    for suf in SUFFIXES:
        if w.endswith(suf) and len(w) - len(suf) >= 4:
            return w[:-len(suf)]
    return w


def words(text: str) -> set[str]:
    return {_stem(w) for w in WORD.findall(text.lower()) if w not in STOP} - STOP


def trigger(description: str) -> str:
    """A description's "Use when ..." part, before what the skill gives: what it is for."""
    return description.split(":", 1)[0]


SUGGEST_MIN = 3  # distinct shared words: one ("charts" in a spec that only says it draws none) is chance
# A word only the role's Used for shares with a skill counts half a spec's (#1652, 2026-11-28): the
# Used for is the same for every task of the role, so it tips a near match ("sound effects" in a
# Sound effects role's spec that says "a jump sound"), and alone (SUGGEST_MIN / USED_FOR_WEIGHT words
# of it, a skill all but named for the role) suggests no skill for a spec that shares nothing
USED_FOR_WEIGHT = 0.5


def suggest(text: str, held: list[str] | None = None, n: int = 3, used_for: str = "") -> list[str]:
    """Library skills a spec seems to need: first those whose `paths:` globs match a path the spec
    names (#1463, as Claude Code's, Cline's and OpenHands' path-scoped rules do), then at least
    SUGGEST_MIN distinct words it shares with a skill's name and trigger, ranked by them (a name
    word counts double), each word that only the task's role's ``used_for`` shares counting
    USED_FOR_WEIGHT (#1652). A hint for Claude, who decides."""
    spec, named = words(text), spec_paths(text)
    role = words(used_for) - spec
    scored = []
    for name, info in available().items():
        if name in (held or []):
            continue
        if info.get("paths") and path_hits(info["paths"], named):
            scored.append((-1000, name))
            continue
        # the skill's name words: `named` once held them too, so every skill after the first
        # matched its `paths:` against them, not the spec's paths (found in #1652, 2026-11-28)
        own, about = words(name.replace("-", " ")), words(trigger(info["description"]))
        in_name = spec & own
        shared = in_name | (spec & about)
        by_role = (role & own) | (role & about)
        weight = len(shared) + USED_FOR_WEIGHT * len(by_role)
        if weight >= SUGGEST_MIN:
            scored.append((-(weight + len(in_name) + USED_FOR_WEIGHT * len(role & own)), name))
    return [name for _, name in sorted(scored)[:n]]
