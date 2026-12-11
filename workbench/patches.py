"""wb patch: a user's own fixes to workbench, kept across updates and offered upstream (#1005).

Claude Code keeps the marketplace install in a clone it owns, and `claude plugin marketplace
update` never pulls it: whenever HEAD differs from the source's head it deletes the clone and
clones it again, one commit deep, so a local commit, an edit, a stash or a branch there is gone
with no backup, even with nothing new upstream (tested on Claude Code 2.1.323, 2026-11-22). So
patches live in a full clone the user owns (`wb patch init`), added to Claude Code as a directory
marketplace, which it never resets: they are commits on branch PATCH_BRANCH tracking upstream,
and `wb update` rebases them onto upstream's news in a scratch worktree, never the live tree
(mid-conflict there, every wb call from the clone died with a SyntaxError).

Every git call here runs without hooks (a hook of the user's ran from wb's own calls once:
an auditor's pre-push hook broke ship.sh, 2026-11-21) and without a terminal, so nothing prompts.
Everything this module needs is imported at the top: `wb patch init` deletes the copy wb runs
from (Claude Code removes the old marketplace clone), and nothing may be imported from it after."""
import ast
import http.client
import json
import os
import platform
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

from . import console, gitops, hardware, ocplugin, spend, store

# The operator's log (console.py, the design of 2026-12-06), from here as `patch`: every git, gh
# and install step at its choke point (_git, _gh, _run, _trial: VERBOSE its command line through
# console.argv, exit and milliseconds; NORMAL when it failed, timed out or didn't start), and each
# state change, send to GitHub and refusal where it happens. Never a commit's subject or message,
# a pull request's title or body, an author, a child's stdout or a remote's URL as git has it:
# shas, branches, owner/name, counts and paths. console is imported here, at the top, as the
# rest is: after `wb patch init`'s switch nothing can be imported from this copy.
#
# The lines' clock, bound at import as console's own are: a test that hands time.monotonic a list
# of answers never finds the log taking one.
_CLOCK = time.monotonic

PATCH_BRANCH = "local"  # the branch a clone install keeps its patches on
BEFORE = "refs/workbench/before-update"  # the tip before wb moved the branch; its reflog, the earlier ones
CARRIED = "Local changes carried over from the marketplace clone"
SLUG = re.compile(r"[a-z0-9][a-z0-9-]*")
# a diff another git applies: the user's prefixes, relative diffs or external tools broke apply
DIFF_PLAIN = ("-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false", "-c", "diff.relative=false",
              "-c", "diff.external=")
# the rebases wb runs: no other branch moved under the user (updateRefs), no fixup reordered
REBASE_PLAIN = ("-c", "rebase.updateRefs=false", "-c", "rebase.autoSquash=false",
                "-c", "rebase.autoStash=false")
NET_SECS = 600  # a full clone of workbench over a slow line
# one pull request's head fetched at the end of wb update (_carried): held to the update fetch's
# 60 s (cli.FETCH_SECS), not NET_SECS: a stalled GitHub ran wb update past the mod's budget and
# lost the lines said then or never (the #1783 review, 2026-12-04); a timeout is "kept for now"
PULL_FETCH_SECS = 60
# workbench's contact, for a patch sent without GitHub (wb patch zip, #1291): the owner's own
# address, already in the git log; README.md, CONTRIBUTING.md and ARCHITECTURE.md say the same
UPSTREAM_CONTACT = "adam.schaefers@icloud.com"


class PatchError(RuntimeError):
    """A refusal or a failure wb reports as one line (cli.main dies with it). ``said``, when set
    (open_pr's failed step): what a line of the operator's log says of it in the message's place."""
    said: str | None = None


def _refusal(msg: str, said: str) -> PatchError:
    """A PatchError whose message names a commit by its subject (the user reads it), carrying what
    a line of the operator's log says in its place (``said``: the commit by its sha). The record of
    the command takes the message unless cli.die is handed ``said``."""
    e = PatchError(msg)
    e.said = said
    return e


def log_child(src, cmd, t0, code=None, *, fail="", err=None, cwd=None, **more) -> None:
    """One line of the operator's log for a child that ended, at its choke point (patches' own, and
    upstream's, toolupdates' and the studio's, which name their ``src``): VERBOSE its command line
    through console.argv (a -m's, a title's and a field's value and all after `--` are sizes), its
    exit status and milliseconds; NORMAL when it failed (``fail``: `failed`, `timed out`, `did not
    start`). ``err``: what it said on stderr, never its stdout (a diff, a file, a body), as
    child_said gives it: one line of it, never the lines after. Nothing is built for a line that
    isn't written: git alone has 160 call sites here. Never raises."""
    try:
        if not fail and not console.verbose():
            return
        (console.say if fail else console.detail)(
            src, (f"{fail}: " if fail else "") + console.argv(cmd), cwd=None if cwd is None else console.where(cwd),
            exit=code, ms=int((_CLOCK() - t0) * 1000), err=child_said(err) or None, **more)
    except Exception:  # noqa: BLE001: a log line never changes how a call ends
        pass


# The line of a child's stderr that says why it failed: git's `fatal:` or `error:` (a rejected push
# opens with `To <url>`, a refused one with `remote: error: …`), else its first.
_WHY_LINE = re.compile(r"\s*(?:remote:\s*)?(?:fatal|error):", re.I)
# Where git names a commit by its subject: `error: could not apply ddf4435... <subject>` (a pick, a
# rebase or a revert that conflicts), `dropping <sha> <subject> -- patch contents already upstream`,
# `Patch failed at 0001 <subject>`. The sha stays (its first 12: a whole one is a run console.foreign
# takes for a key), the subject goes.
_SUBJECT = re.compile(r"(?i)\b((?:could not (?:apply|revert|pick)|dropping|patch failed at) [0-9a-f]{4,12})[0-9a-f]*\b.*")


def _no_subject(text: str) -> str:
    """``text`` of git's without the commit subjects it quotes (_SUBJECT): each such line ends at
    its sha."""
    return _SUBJECT.sub(r"\1", text)


def child_said(err, n: int = 200) -> str:
    """What a child said on stderr (bytes or text), for a line of the operator's log: ONE line of
    it (_WHY_LINE: the one that says why, else the first), a GitHub token and a URL's userinfo out
    (_unsecret), a commit's subject cut where git quotes one (_no_subject), then console.foreign.
    Never through scrub(): that joins every line into one, so the log's `err` was the first 200
    characters of ALL of stderr, and a patch that conflicted wrote its subject and git's hints at
    verbose (the review of 2026-12-06). None or nothing is "". Never raises."""
    try:
        if not err:
            return ""
        text = err.decode("utf-8", "replace") if isinstance(err, bytes) else str(err)
        lines = [ln for ln in text[:64 * 1024].splitlines() if ln.strip()]
        line = next((ln for ln in lines if _WHY_LINE.match(ln)), lines[0] if lines else "")
        return console.foreign(_no_subject(_unsecret(line)), n)
    except Exception:  # noqa: BLE001: a log line never changes how a call ends
        return ""


def ran_by() -> str:
    """Who runs this wb, for a `by=` of the operator's log: store.caller_kind(), or `web`
    (`web:<name>` for a delegate's token) for the web app's own child, the rule of the command's
    own record (cli._ran_by, which this module can't import). The four modules that log from here
    (patches, upstream, toolupdates, studio) say every `by=` through it: a Settings press and a
    delegate's change read `by=terminal`, the owner's own terminal, beside a record that said
    `by=web:<name>` (the review of 2026-12-06). A data row's `by` stays store.caller_kind()."""
    kind = store.caller_kind()
    if kind == "terminal" and store.web_child():
        return f"web:{via}" if (via := store.web_via()) else "web"
    return kind


def err_said(e) -> str:
    """An exception for a line of the operator's log: console.err(e), but one that quotes the URL
    it was given by its type alone: http.client's (InvalidURL says the `password@host` of a feed or
    a server with basic-auth userinfo, no scheme before it: `nonnumeric port: 'pw@host'`, or the
    path and query whole; BadStatusLine what a server answered) and urllib's ValueError (`unknown
    url type: '<the URL>'`). A scrubber knows none of those by shape, and the first was written at
    normal (the review of 2026-12-06)."""
    if isinstance(e, http.client.HTTPException) or isinstance(e, ValueError) and "url" in str(e).lower():
        return type(e).__name__
    return console.err(e)


def _unsecret(text: str) -> str:
    """What git or an install step said, as wb repeats it in an error (the caller's stderr), without
    a GitHub token or an https URL's user:password@: nothing else of it changes (scrub() makes one
    line of it and cuts it at 300, which an error naming several files can't take). _git raised
    git's stderr whole, and a fetch or a push that fails names its URL as the remote has it, a
    token in it too (the secrets map of the 2026-12-06 log design)."""
    return TOKEN.sub("<token>", re.sub(r"(https?://)[^@/\s]+@", r"\1", text))


def _git(cwd, *args, check=True, env=None, timeout=None, detach=False) -> subprocess.CompletedProcess:
    t0, cmd = _CLOCK(), ("git", *args)
    # #1902 (2026-12-08): never prompt on a terminal or GUI askpass/pinentry (gitops.NO_TERMINAL);
    # commit-writing calls pass detach=True + COMMIT_SECS so a stalled signer's whole session ends
    full_env = {**os.environ, **gitops.NO_TERMINAL, "GIT_TERMINAL_PROMPT": "0", **(env or {})}
    try:
        if not detach:
            r = subprocess.run(["git", "-C", str(cwd), *gitops.PLAIN, *gitops.NO_HOOKS, *args],
                               capture_output=True, stdin=subprocess.DEVNULL, start_new_session=True,
                               env=full_env, timeout=timeout)
        else:
            with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
                p = subprocess.Popen(["git", "-C", str(cwd), *gitops.PLAIN, *gitops.NO_HOOKS, *args],
                                     stdout=out, stderr=err, stdin=subprocess.DEVNULL, start_new_session=True,
                                     env=full_env)
                try:
                    p.wait(timeout=timeout)
                except BaseException:
                    gitops.end_session(p.pid, gone=lambda: p.poll() is not None)
                    p.wait()
                    raise
                out.seek(0), err.seek(0)
                r = subprocess.CompletedProcess(cmd, p.returncode, out.read(), err.read())
    except subprocess.TimeoutExpired:
        log_child("patch", cmd, t0, fail="timed out", cwd=cwd)
        raise gitops.GitError(f"git {_verb(args)}: no answer in {timeout}s") from None
    except OSError as e:
        log_child("patch", cmd, t0, fail="did not start", err=e.strerror, cwd=cwd)
        raise
    if check and r.returncode:
        err = _unsecret((r.stderr or r.stdout).decode("utf-8", "replace").strip())
        log_child("patch", cmd, t0, r.returncode, fail="failed", err=r.stderr, cwd=cwd)
        # its arguments and its answer apart, for the log's record of the command (gitops.GitError):
        # the answer without a commit's subject, which the message (the caller's stderr) keeps
        raise gitops.GitError(f"git {_verb(args)}: {err}", argv=args, err=_no_subject(err))
    # a status that is the call's answer (check=False: no such ref, a conflict) is no failure
    log_child("patch", cmd, t0, r.returncode, err=r.stderr if r.returncode else None, cwd=cwd)
    return r


def _unmerged(wt) -> bool:
    """Whether ``wt``'s index holds unmerged conflict entries (stage > 0)."""
    return bool(_git(wt, "ls-files", "-u", check=False).stdout.strip())


def _sign_error(repo, err: str) -> str | None:
    """When ``repo`` signs commits and ``err`` is a signing or commit-writing failure (not a
    merge conflict), the explanation naming ``gitops.unlock_how`` and the signer's error; else None
    (#1902, 2026-12-08)."""
    low = err.lower()
    if gitops.signs(repo) and any(w in low for w in ("no answer in", "failed to sign",
                                                       "failed to write commit", "gpg failed")):
        return f"commits here are signed and {gitops.unlock_how(repo)} ({scrub(_no_subject(err))})"
    return None


def _verb(args) -> str:
    """The git command an error names: its first word past the `-c name=value` options."""
    i = 0
    while i < len(args) and args[i] == "-c":
        i += 2
    return args[i] if i < len(args) else ""


def _out(cwd, *args, check=True) -> str:
    return _git(cwd, *args, check=check).stdout.decode("utf-8", "replace").strip()


def _net_env(repo) -> dict:
    """A fetch or clone that never prompts: the user's ssh command kept (cli._fetch_origin's rule)."""
    env = {"GIT_TERMINAL_PROMPT": "0", "SSH_ASKPASS_REQUIRE": "never"}
    if not (os.environ.get("GIT_SSH_COMMAND") or os.environ.get("GIT_SSH")
            or repo and _out(repo, "config", "core.sshCommand", check=False)):
        env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes -o ConnectTimeout=15"
    return env


def source_dir(arg=None, root=None) -> Path:
    """Where `wb patch init` puts the clone: --dir, else (given the marketplace clone ``root``)
    patches.json's `source` when it is a clone of root's origin, else WB_SOURCE, else
    ~/.local/share/workbench/source. The recorded clone first, as the mod's gate reads it: wb
    setup --opencode's clone was passed over and a second one made, the patches split between the
    two (#1321's finding 14)."""
    if not arg and root is not None and (noted := _noted_source(root)) is not None:
        return noted
    v = arg or os.environ.get("WB_SOURCE")
    return Path(os.path.abspath(os.path.expanduser(v))) if v else Path.home() / ".local/share/workbench/source"


def _noted_source(root) -> Path | None:
    """patches.json's `source`, when it is another clone (its own top level) of root's origin."""
    noted = store.read_json(noted_path(), {}) or {}
    src = noted.get("source") if isinstance(noted, dict) else None
    if not isinstance(src, str) or not os.path.isabs(src) or not os.path.isdir(src):
        return None
    d = Path(src)
    if d.resolve() == Path(root).resolve() or Path(_out(d, "rev-parse", "--show-toplevel", check=False)
                                                   or "/nonexistent").resolve() != d.resolve():
        return None
    url = _out(root, "config", "--get", "remote.origin.url", check=False)
    theirs = _out(d, "config", "--get", "remote.origin.url", check=False)
    return d if url and theirs and _same_origin(theirs, url) else None


def branch(root) -> str:
    return _out(root, "symbolic-ref", "-q", "--short", "HEAD", check=False)


def _upstream(root, ref="HEAD") -> str | None:
    """The upstream's sha of ``ref``'s branch, None without one."""
    return _out(root, "rev-parse", "-q", "--verify", f"{ref}@{{u}}^{{commit}}", check=False) or None


def remote_of(root) -> str:
    b = branch(root)
    r = b and _out(root, "config", f"branch.{b}.remote", check=False)
    return r if r and r != "." else "origin"


class Changes(NamedTuple):
    """What a clone has that its upstream hasn't: commits (sha, subject), oldest first; the
    porcelain lines of uncommitted changes (untracked files too, never ignored ones, and an edit
    to a file marked skip-worktree or assume-unchanged, said so: `_scratch_index`); the commit
    they all stand on; its stashes ("stash@{n}: <message>"); and each other local branch's
    commits no remote has ({branch: [(sha, subject)]}). Claude Code's re-clone deletes stashes
    and branches as well: a check of HEAD's commits alone let wb update wipe them (#1005).
    ``staged``: the paths whose index holds a version of its own, neither HEAD's nor the
    worktree's, which uncommitted.diff (the worktree's) can't carry (#1790). ``merges``: HEAD's
    merge commits beside ``commits`` (format-patch skips merges); a branch's rows count its
    merges too: a merge holds work of its own (a conflict resolved, a file added in it), and
    one read past erased it (#1791)."""
    commits: list
    dirty: list
    base: str
    stashes: list
    branches: dict
    staged: tuple = ()
    merges: tuple = ()

    def __bool__(self):
        return bool(self.commits or self.dirty or self.stashes or self.branches or self.merges)

    def say(self) -> str:
        parts = [f"{len(self.commits)} local commit(s)"] if self.commits else []
        if self.merges:
            parts.append(f"{len(self.merges)} local merge commit(s)")
        if self.dirty:
            parts.append(f"{len(self.dirty)} uncommitted change(s)")
        if self.stashes:
            parts.append(f"{len(self.stashes)} stash(es)")
        if self.branches:
            parts.append(f"{sum(map(len, self.branches.values()))} commit(s) on other local branches "
                         f"({', '.join(self.branches)})")
        return ", ".join(parts[:-1]) + " and " + parts[-1] if len(parts) > 1 else "".join(parts)


def _commits(root, *span, merges="--no-merges") -> list:
    """(sha, subject) of ``span``'s commits, oldest first: ``merges`` "--no-merges" (the patches
    format-patch writes), "--merges" (the merges alone) or "" (every one)."""
    rows = _out(root, "log", "--reverse", *([merges] if merges else []), "--format=%H%x00%s", *span, "--")
    return [tuple(r.split("\0", 1)) for r in rows.splitlines() if r]


def local_changes(root) -> Changes:
    up = _upstream(root)
    span = [f"{up}..HEAD"] if up else ["HEAD", "--not", "--remotes"]  # no upstream: what no remote has
    commits = _commits(root, *span)
    # a merge no remote has is work too: --no-merges alone read a merge-only branch, or HEAD, as
    # nothing, and the re-clone erased it (#1791, Astra's review, 2026-12-04)
    merges = _commits(root, *span, merges="--merges")
    if up:  # HEAD's own base: a fetch (wb update --check's) moves the upstream ahead of it
        base = _out(root, "merge-base", "HEAD", up)
    else:
        base = _out(root, "rev-parse", f"{commits[0][0]}^" if commits else "HEAD")
    dirty = _out(root, "status", "--porcelain", "--untracked-files=all").splitlines()
    stashes = [r for r in _out(root, "stash", "list", "--format=%gd: %gs", check=False).splitlines() if r]
    here, others = branch(root), {}
    for b in _out(root, "for-each-ref", "--format=%(refname:short)", "refs/heads/").splitlines():
        if b and b != here:  # HEAD's own are `commits` above
            if rows := _commits(root, f"refs/heads/{b}", "--not", "--remotes", "HEAD", merges=""):
                others[b] = rows
    # an edit staged and then undone on disk is in the index alone: the rescue's diff, the
    # worktree's, lost it (#1790, Astra's review, 2026-12-04)
    staged = _names(root, "diff", "--cached", "HEAD") & _names(root, "diff")
    with _scratch_index(root) as (env, hidden):  # edits git is told to ignore are edits too (#1790)
        hidden = sorted({os.fsdecode(p) for p in _git(root, "diff", "--name-only", "-z", "--no-renames", "--",
                                                     *hidden, env=env).stdout.split(b"\0") if p} if hidden else ())
    dirty += [f" M {p} (marked skip-worktree or assume-unchanged)" for p in hidden]
    return Changes(commits, [d for d in dirty if d], base, stashes, others, tuple(sorted(staged)), tuple(merges))


@contextmanager
def _scratch_index(root):
    """A copy of ``root``'s index, as (env naming it, the paths cleared in it): each file
    `git update-index --skip-worktree` or `--assume-unchanged` marks, when it is on disk, has the
    mark cleared there, so git sees its edits. status, add -A and diff read past them, and the
    re-clone wiped a local edit to one, unsaved (#1790's review, 2026-12-04). One not on disk (a
    sparse checkout's) is left marked: nothing of it to save. The user's own index is never written."""
    with tempfile.TemporaryDirectory() as scratch:
        index = Path(_out(root, "rev-parse", "--git-path", "index"))
        index = index if index.is_absolute() else Path(root) / index
        tmp = os.path.join(scratch, "index")
        if index.exists():
            shutil.copy2(index, tmp)
        env = {"GIT_INDEX_FILE": tmp}
        marked = [os.fsdecode(r[2:]) for r in _git(root, "ls-files", "-v", "-z").stdout.split(b"\0")
                  if r[:1] == b"S" or r[:1].islower()]
        marked = [m for m in marked if os.path.lexists(os.path.join(root, m))]
        for flag in ("--no-skip-worktree", "--no-assume-unchanged") if marked else ():  # one per call: the last wins
            _git(root, "update-index", "-q", flag, "--", *marked, env=env)
        yield env, marked


def _names(root, *diff) -> set:
    return {os.fsdecode(p) for p in _git(root, *diff, "--name-only", "-z", "--no-renames", "--").stdout.split(b"\0") if p}


def uncommitted_diff(root) -> bytes:
    """The worktree against HEAD, new untracked files included, and a file marked skip-worktree
    or assume-unchanged (`_scratch_index`), as a binary diff `git apply` takes: built in a scratch
    index, so the user's own index is never touched."""
    with _scratch_index(root) as (env, _):
        _git(root, "add", "-A", env=env)
        return _git(root, *DIFF_PLAIN, "diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv",
                    "HEAD", "--", env=env).stdout


def rescued_dir() -> Path:
    """A new $WB_HOME/rescued/<UTC time>/, made."""
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    parent = store.home() / "rescued"
    parent.mkdir(parents=True, exist_ok=True)
    n = 1
    while True:  # two in one second each get their own
        d = parent / (stamp if n == 1 else f"{stamp}-{n}")
        try:
            d.mkdir()
            return d
        except FileExistsError:
            n += 1


def in_the_way(root, to) -> list[str]:
    """The paths in the clone's tree, untracked or ignored, that moving HEAD to ``to`` writes over:
    a file (or a link) on a path ``to`` adds, one standing where ``to`` puts a directory, and a
    directory where it puts a file. git refuses an untracked one but overwrites an ignored one
    without a word, both `pull --ff-only` and `reset --keep`: a user's data in an ignored file
    became upstream's new template, and wb update said "updated" (#1789, 2026-12-04)."""
    added = _git(root, "diff", "--name-only", "--no-renames", "--diff-filter=A", "-z", "HEAD", to,
                 "--").stdout.decode("utf-8", "surrogateescape").split("\0")
    found = set()
    for path in filter(None, added):
        parts = path.split("/")
        for i in range(1, len(parts) + 1):
            rel = "/".join(parts[:i])
            try:
                st = os.lstat(Path(root) / rel)
            except OSError:
                break  # nothing there, nor under it
            if i == len(parts) or not stat.S_ISDIR(st.st_mode):
                found.add(rel)
                break
    dirs = {p for p in found if stat.S_ISDIR(os.lstat(Path(root) / p).st_mode)}
    out = set()
    if found - dirs:  # a file HEAD tracks that `to` makes a directory is git's, not the user's
        out = (found - dirs) - set(_git(root, "--literal-pathspecs", "ls-files", "-z", "--",
                                        *(found - dirs)).stdout.decode("utf-8", "surrogateescape").split("\0"))
    if dirs:  # a directory `to` makes a file: only what in it git doesn't track, never a directory
        # whole. ls-files names a tracked directory's files, never the directory, so `d` was said
        # to be the user's and its tracked d/x.txt copied (the #1789 fix's review, 2026-12-04).
        # --others without --exclude-standard lists the ignored too; a repo inside ends in "/"
        out |= {o.rstrip("/") for o in _git(root, "--literal-pathspecs", "ls-files", "-z", "--others",
                                            "--", *dirs).stdout.decode("utf-8", "surrogateescape").split("\0")
                if o}
    return sorted(out)


def save_in_the_way(root, to) -> tuple[Path | None, list[str]]:
    """Copy in_the_way's paths under a new rescued/ directory, at their paths in the clone, before
    the move writes over them (#1789); (that directory, the paths), or (None, []) for none. An
    OSError (a full disk) propagates: nothing has moved yet, and nothing may."""
    paths = in_the_way(root, to)
    if not paths:
        return None, []
    d = rescued_dir()
    for rel in paths:
        src, dst = Path(root) / rel, d / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if stat.S_ISDIR(os.lstat(src).st_mode):
            shutil.copytree(src, dst, symlinks=True)
        else:
            shutil.copy2(src, dst, follow_symlinks=False)
    console.say("patch", "saved the files a move would write over", dir=console.where(d), files=len(paths))
    return d, paths


def rescue(root, found: Changes) -> Path:
    """Save ``found`` under $WB_HOME/rescued/<UTC time>/: a format-patch file per commit, and
    head.bundle when HEAD has merges of its own; uncommitted.diff (the worktree's), staged.diff
    (the index's, when it holds versions of its own: `Changes.staged`), and `base` (the commit
    they apply to); stash-<n>.diff for each stash
    (its untracked files too), stash-<n>-staged.diff when its index differs from it, and branch-<name>/ with each other branch's commits (every one,
    merges too, in branch-<name>.bundle)."""
    d = rescued_dir()
    for i, (sha, _) in enumerate(found.commits, 1):
        _git(root, *DIFF_PLAIN, "format-patch", "-q", "--no-signature", "-1", f"--start-number={i}",
             "-o", str(d), sha)
    if found.dirty:
        (d / "uncommitted.diff").write_bytes(uncommitted_diff(root))
    if found.staged:  # the index against HEAD, the user's own index read, never written
        (d / "staged.diff").write_bytes(_git(root, *DIFF_PLAIN, "diff", "--cached", "--binary", "--no-ext-diff",
                                             "--no-textconv", "HEAD", "--").stdout)
    for n in range(len(found.stashes)):
        show = (*DIFF_PLAIN, "stash", "show", "-p", "--binary", "--no-ext-diff", "--no-textconv")
        r = _git(root, *show, "--include-untracked", f"stash@{{{n}}}", check=False)
        if r.returncode:  # a git before 2.32 has no --include-untracked: the tracked part at least
            r = _git(root, *show, f"stash@{{{n}}}")
        (d / f"stash-{n}.diff").write_bytes(r.stdout)
        # git stash show diffs the stash's worktree commit alone: a staged version of a file that
        # differs from its worktree one (staged, then restored on disk) was in no file, and the
        # re-clone deleted the stash (#1790, Astra's review, 2026-12-04). Its index commit (^2) too
        s = f"stash@{{{n}}}"
        if _git(root, "diff", "--quiet", "--no-ext-diff", "--no-textconv", f"{s}^2", s, "--", check=False).returncode:
            (d / f"stash-{n}-staged.diff").write_bytes(_git(
                root, *DIFF_PLAIN, "diff", "--binary", "--no-ext-diff", "--no-textconv", f"{s}^1", f"{s}^2", "--").stdout)
    # a bundle holds every commit no remote has, merges too, which format-patch skips (#1791):
    # git fetch <bundle> <sha>:refs/heads/<name> takes it back into any clone of the remote
    if found.merges:  # the span local_changes read them in, so the bundle is never empty
        up = _upstream(root)
        _git(root, "bundle", "create", "-q", str(d / "head.bundle"),
             *([f"{up}..HEAD"] if up else ["HEAD", "--not", "--remotes"]))
    for b in found.branches:
        out = d / ("branch-" + b.replace("/", "-"))
        out.mkdir(exist_ok=True)
        _git(root, *DIFF_PLAIN, "format-patch", "-q", "--no-signature", "-o", str(out),
             f"refs/heads/{b}", "--not", "--remotes", "HEAD")
        _git(root, "bundle", "create", "-q", f"{out}.bundle", f"refs/heads/{b}", "--not", "--remotes")
    (d / "base").write_text(found.base + "\n")
    console.say("patch", "rescued a clone's local changes", dir=console.where(d), clone=console.where(root),
                commits=len(found.commits), merges=len(found.merges), uncommitted=len(found.dirty),
                staged=len(found.staged), stashes=len(found.stashes), branches=len(found.branches))
    return d


def marketplace_refusal(root, runs_from=None) -> str | None:
    """wb update with local changes in Claude Code's marketplace clone ``root``: they are saved
    first, and the refusal says where. Claude Code's update re-clones, and `wb update` once printed
    "updated marketplace <patched>..<upstream>", exit 0, having wiped the patch (#1005, 2026-11-22).
    ``runs_from``: the developer clone wb runs from, when ``root`` is another copy (#1326)."""
    found = local_changes(root)
    if not found:
        return None
    saved = rescue(root, found)
    console.say("patch", "update refused: the marketplace clone has local changes its re-clone would wipe",
                clone=console.where(root), saved=console.where(saved))
    fix = ("wb patch init moves workbench to a clone of your own that keeps them as patches and still "
           "updates" if runs_from is None else
           f"git am takes its patches into {runs_from}, and claude plugin marketplace add {runs_from} "
           "makes that clone the marketplace, which Claude Code never re-clones")
    return (f"the marketplace clone {root} has {found.say()}: Claude Code's update re-clones it and "
            f"would wipe them, so nothing was updated. Saved in {saved}; {fix}")


CHECK_LINE = ("local changes in the marketplace clone: wb update would refuse (Claude Code re-clones "
              "it); wb patch init keeps them")


def _subject(root, sha) -> str:
    return _out(root, "log", "-1", "--format=%h %s", sha)


TEST_NAME = re.compile(r"(?:^|/)(?:test_[^/]*\.py|[^/]*\.test\.tsx?)$")


def is_test(path) -> bool:
    """A patch's test file: under tests/ or kernel/test/ (the kernel's props, #1356), or a
    test_*.py, *.test.ts or *.test.tsx anywhere."""
    return path.startswith(("tests/", "kernel/test/")) or bool(TEST_NAME.search(path))


# --- the tests by directory (#1328, 2026-11-25) -------------------------------------------------
# Each part has its own runner, and a patch to one can break another: the OpenCode plugin imports
# the mod's shared core (mod/hooks/core.ts, the kernel's bundle, the goldens), so a change there,
# or to the kernel it is built from, is the plugin's too. `wb patch check` once ran every
# *.test.ts as the mod's suite (an OpenCode plugin test passed "upstream" unrun), and `wb patch
# upstream` named only the mod's commands (#1321, finding 18). PLUGIN_SHARED is what
# opencode-plugin/ imports from mod/ (tests/test_workbench.py checks it against the imports).
PLUGIN_SHARED = ("mod/hooks/core.ts", "mod/hooks/kernel.js", "mod/hooks/kernel.d.ts", "mod/hooks/golden/",
                 "mod/hooks/away.ts",  # in-process away state evaluation across hosts (#1992)
                 "mod/hooks/splash.ts", "mod/hooks/apprentice.ts",  # the splash, one for both hosts (#1333)
                 "mod/hooks/tasks.ts", "mod/hooks/modeline.ts",  # the Tasks view, one for both hosts (#1312)
                 "mod/hooks/keywords.ts",  # deepcode and deepmode typed, one for both hosts (#1278)
                 "mod/hooks/waiting.ts",  # the driver's wait for the page's state line, one for both hosts (#1355)
                 "mod/hooks/flows.ts",  # a flow as a slash command, one for both hosts (#1295)
                 "mod/hooks/shell.ts",  # a command line as bash reads it, the upstream gate's, one for both hosts (#1296)
                 "mod/hooks/guarded.ts",  # guarded paths, shell targets, local_only & postingMode, all three hosts (#1992)
                 "mod/hooks/verdicts.ts",  # dry-run verdict parsing, Asking first cache & topicsOf, all three hosts (#1992)
                 "mod/hooks/deliver.ts",  # addressed delivery, one for both hosts (#1704)
                 "mod/hooks/story.ts",  # the story's host texts and skill blocks, generated, one for both hosts (#1355)
                 "mod/types/wire.d.ts")  # wb's shapes, its readers' types (#1323)
KERNEL_CHECK = "python3 scripts/kernel.py check"
MOD_TESTS = "claude plugin validate mod && claude plugin test mod"
PLUGIN_TESTS = "BUN_BE_BUN=1 opencode test opencode-plugin/test && BUN_BE_BUN=1 opencode check -p opencode-plugin"
SUITES = (  # (what a change under these paths needs beyond python3 -m unittest, its command)
    (("kernel/",), KERNEL_CHECK),
    (("mod/", "kernel/"), MOD_TESTS),
    (("opencode-plugin/", "package.json", *PLUGIN_SHARED, "kernel/"), PLUGIN_TESTS),
)


def suites(paths) -> list[str]:
    """The test commands a change to ``paths`` needs beyond `python3 -m unittest`, by directory
    (SUITES), in CI's order: the kernel, the mod, the OpenCode plugin."""
    return [cmd for dirs, cmd in SUITES if any(p == d or p.startswith(d) for p in paths for d in dirs)]


def _touched(root, sha) -> list[str]:
    out = _git(root, "diff-tree", "-r", "-z", "--no-commit-id", "--name-only", "--no-renames", "--root", sha)
    return [p for p in out.stdout.decode("utf-8", "surrogateescape").split("\0") if p]


def has_test(root, sha) -> bool:
    return any(is_test(p) for p in _touched(root, sha))


NO_TEST_SEND = ("it has no test: add one before sending (upstream asks for one, and wb patch check "
                "needs it)")


@contextmanager
def scratch(root, at):
    """A detached worktree of ``root`` at ``at``, under $WB_HOME, gone afterwards, also on a failure."""
    holder = store.home() / "patches"
    holder.mkdir(parents=True, exist_ok=True)
    holder = Path(tempfile.mkdtemp(prefix="tree-", dir=holder))
    wt = holder / "tree"
    try:
        _git(root, "worktree", "add", "-q", "--detach", str(wt), at)
        yield wt
    finally:
        _git(root, "worktree", "remove", "--force", "--force", str(wt), check=False)
        shutil.rmtree(holder, ignore_errors=True)
        _git(root, "worktree", "prune", check=False)


def _rebase(root, at, *args, env=None) -> tuple[str | None, str | None]:
    """`git rebase *args` in a scratch worktree at ``at``: (the new tip, None), or (None, the
    patch that stopped it, "<short sha> <subject>"), aborted. The live tree is never touched."""
    with scratch(root, at) as wt:
        try:
            r = _git(wt, *REBASE_PLAIN, "rebase", "-q", "--no-autosquash", *args, check=False, env=env,
                     timeout=gitops.COMMIT_SECS, detach=True)
        except gitops.GitError as e:
            _git(wt, "rebase", "--abort", check=False)
            if why := _sign_error(root, str(e)):
                console.say("patch", "failed: git rebase", cwd=console.where(root), err=console.err(e))
                raise PatchError(f"rebase stopped: {why}") from None
            raise
        if not r.returncode:
            return _out(wt, "rev-parse", "HEAD"), None
        stopped = _out(wt, "rev-parse", "-q", "--verify", "REBASE_HEAD", check=False)
        # #1902 (2026-12-08): REBASE_HEAD is set on a signing failure too; only unmerged paths are a conflict
        unmerged = _unmerged(wt)
        _git(wt, "rebase", "--abort", check=False)
        if stopped and unmerged:
            return None, _subject(root, stopped)
        err = _unsecret((r.stderr or r.stdout).decode("utf-8", "replace").strip())
        console.say("patch", "failed: git rebase", cwd=console.where(root), exit=r.returncode,
                    err=child_said(r.stderr) or None)
        if not unmerged and (why := _sign_error(root, err)):
            raise PatchError(f"rebase stopped: {why}")
        raise gitops.GitError(f"git rebase: {err[-300:]}", argv=("rebase", *args), err=_no_subject(err[-300:]))


def _ident_rows(root, span) -> list:
    return [r for r in _out(root, "log", "--reverse", "--no-merges",
                            "--format=%an%x00%ae%x00%at%x00%s", span, "--").splitlines() if r]


def _sha_rows(root, span) -> list[tuple[str, str]]:
    """(sha, its _ident_rows row) of ``span``'s commits, oldest first."""
    rows = _out(root, "log", "--reverse", "--no-merges", "--format=%H%x00%an%x00%ae%x00%at%x00%s", span, "--")
    return [tuple(r.split("\0", 1)) for r in rows.splitlines() if r]


def _ident(root, sha) -> dict:
    """A commit's ident as patches.json keeps it: what a rebase or a cherry-pick leaves as it was."""
    author, email, date, subject = _out(root, "log", "-1", "--format=%an%x00%ae%x00%at%x00%s", sha).split("\0", 3)
    return {"author": author, "email": email, "date": int(date), "subject": subject}


def _patch_id(root, sha) -> str | None:
    """``sha``'s `git patch-id --stable`: its change, line numbers and whitespace aside, which an
    amend that changes what it does moves and a rebase that replays it cleanly keeps; None when
    git gives none (an empty change)."""
    diff = _git(root, *DIFF_PLAIN, "diff-tree", "-p", "--no-ext-diff", "--no-textconv", "--no-renames", sha,
                check=False).stdout
    t0, cmd = _CLOCK(), ("git", "patch-id", "--stable")
    try:
        r = subprocess.run(["git", "-C", str(root), *gitops.PLAIN, "patch-id", "--stable"], input=diff,
                           capture_output=True, start_new_session=True)
    except OSError as e:
        log_child("patch", cmd, t0, fail="did not start", err=e.strerror, cwd=root)
        return None
    log_child("patch", cmd, t0, r.returncode, cwd=root)
    out = r.stdout.decode("utf-8", "replace").split()
    return out[0] if not r.returncode and out and re.fullmatch(r"[0-9a-f]{40,64}", out[0]) else None


def _ident_row(ident) -> str | None:
    """``ident`` (patches.json's) as an _ident_rows row; None when it isn't one."""
    try:
        return "\0".join((str(ident["author"]), str(ident["email"]), str(int(ident["date"])), str(ident["subject"])))
    except (KeyError, TypeError, ValueError):
        return None


# git runs it on the todo of the rebase that leaves out a merged pull request's patch: each
# `pick <sha>` of a skipped commit becomes `drop` (the shas come first, the todo's path last)
DROP_EDITOR = """import sys
*skip, todo = sys.argv[1:]
with open(todo, encoding="utf-8", errors="surrogateescape") as f:
    rows = f.read().split("\\n")
def gone(row):
    w = row.split()
    return len(w) > 1 and w[0] in ("pick", "p") and any(s.startswith(w[1]) for s in skip)
with open(todo, "w", encoding="utf-8", errors="surrogateescape") as f:
    f.write("\\n".join("drop " + r.split(None, 1)[1] if gone(r) else r for r in rows))
"""


class Rebased(NamedTuple):
    old: str
    upstream: str
    tip: str
    landed: list  # the subjects of the patches upstream already has, dropped
    kept: int


def rebase_patches(root, skip=frozenset()) -> Rebased:
    """The patches on PATCH_BRANCH (@{u}..HEAD) onto the fetched upstream, in a scratch worktree.
    A patch upstream already has (a clean cherry-pick of one, or one that comes out empty) is
    dropped by the rebase; a conflict raises PatchError naming the patch, nothing changed. The
    commits in ``skip`` (full shas: patches whose own pull request merged, `settle_sent`) are left
    out, so a squashed or reworded merge doesn't conflict with them (#1005, 2026-11-22); they
    aren't counted in `landed`, whose line is upstream's own match."""
    old = _out(root, "rev-parse", "HEAD")
    up = _upstream(root)
    if not up:
        raise PatchError(f"branch {branch(root)} of {root} has no upstream: git -C {root} branch -u origin/main")
    mine = _sha_rows(root, f"{up}..{old}")
    skip = {sha for sha, _ in mine if sha in skip}
    if skip:  # an interactive rebase whose todo drops them; nothing else differs
        editor = shlex.join([sys.executable, "-I", "-c", DROP_EDITOR, *sorted(skip)])
        tip, stopped = _rebase(root, old, "-i", "--empty=drop", up,
                               env={"GIT_SEQUENCE_EDITOR": editor, "GIT_EDITOR": "true"})
    else:
        tip, stopped = _rebase(root, old, up)
    if stopped:
        sha = stopped.split()[0]
        console.say("patch", "rebase stopped: a local patch no longer applies on upstream, nothing changed",
                    patch=sha, onto=up[:12], clone=console.where(root))
        raise _refusal(
            f"the local patch {stopped} no longer applies on upstream's {up[:7]}: nothing changed. "
            f"Either rework it by hand (rebase {PATCH_BRANCH} onto @{{u}} in a scratch worktree, never "
            f"the live tree) or drop it (wb patch drop {sha}), then wb update "
            f"(wb patch check {sha} first: if upstream fixed it another way, drop it)",
            f"the local patch {sha} no longer applies on upstream's {up[:7]}: nothing changed")
    before = [row for sha, row in mine if sha not in skip]
    after = _ident_rows(root, f"{up}..{tip}")
    landed, i = [], 0
    for row in before:  # the rebase keeps each patch's author, date, message and order
        if i < len(after) and after[i] == row:
            i += 1
        else:
            landed.append(row.split("\0")[3])
    console.detail("patch", "rebased in a scratch worktree", was=old[:12], onto=up[:12], tip=tip[:12],
                   kept=len(after), landed=len(landed), merged=len(skip))
    return Rebased(old, up, tip, landed, len(after))


def landed_lines(rb: Rebased) -> list[str]:
    return ([f"landed upstream, dropped from {PATCH_BRANCH}: {s}" for s in rb.landed]
            + [f"{rb.kept} local patch(es) on top of upstream ({PATCH_BRANCH})"])


def check_move(root, tip, onto="the rebased patches") -> None:
    """Refuse, changing nothing, when moving the live tree to ``tip`` would overwrite a file in
    it: an untracked file on a path ``tip`` adds made `reset --keep` fail only after wb update
    had stopped the tasks, saying "the pull is done" of a branch that never moved (#1005,
    2026-11-22). The dry run is the same two-tree merge `reset --keep` and a fast-forward do;
    like them it passes over an ignored file (save_in_the_way's). ``onto``: what ``tip`` is."""
    r = _git(root, "read-tree", "-m", "-u", "-n", "HEAD", tip, check=False)
    if r.returncode:
        err = " ".join((r.stderr or r.stdout).decode("utf-8", "replace").split())
        console.say("patch", "branch not moved: the move would overwrite files in the tree, nothing changed",
                    clone=console.where(root), tip=str(tip)[:12], err=child_said(r.stderr) or None)
        raise PatchError(f"moving {branch(root) or 'HEAD'} of {root} to {onto} would overwrite "
                         f"files in its tree, so nothing changed: {err[:400]} (move or remove them, then again)")


def move_branch(root, old, tip) -> None:
    """The live branch from ``old`` to ``tip``, then the old tip kept at BEFORE. --keep refuses
    rather than overwrite a change in the tree, and a failure leaves both the branch and BEFORE
    as they were (BEFORE was written first once, and named a tip HEAD never left). The ref
    keeps a reflog of its own, so every earlier tip stays listed, not only the last one."""
    if _out(root, "rev-parse", "HEAD") != old:
        console.say("patch", "branch not moved: the clone moved while wb worked", clone=console.where(root),
                    was=old[:12], tip=tip[:12])
        raise PatchError(f"{root} moved from {old[:7]} while wb worked: nothing changed (run it again)")
    try:
        _git(root, "reset", "-q", "--keep", tip)
    except gitops.GitError as e:  # said in the log by _git, where it failed
        raise PatchError(f"the patches are rebased at {tip[:7]}, but {branch(root) or 'HEAD'} is unchanged: "
                         f"{e}") from None
    keep_before(root, old)
    console.say("patch", "branch moved", clone=console.where(root), was=old[:12], tip=tip[:12], before=BEFORE)


def keep_before(root, old) -> None:
    _git(root, "update-ref", "--create-reflog", "-m", "wb: the patches before", BEFORE, old)


def _need_clone(kind):
    if kind != "clone":
        raise PatchError("the marketplace clone can't keep patches (Claude Code re-clones it on update): "
                         "wb patch init moves workbench to a clone of your own first")


def _on_patch_branch(root):
    b = branch(root)
    if b != PATCH_BRANCH:
        raise PatchError(f"{root} is on {b or 'a detached HEAD'}, not {PATCH_BRANCH}: patches are commits "
                         f"on {PATCH_BRANCH} (git -C {root} switch {PATCH_BRANCH}, or switch -c {PATCH_BRANCH} --track origin/main)")


def _patches(root) -> list:
    rows = _out(root, "log", "--reverse", "--format=%h%x00%s%x00%(trailers:key=Scope,valueonly,separator=%x2C)",
                "@{u}..HEAD", "--")
    return [tuple(r.split("\0")) for r in rows.splitlines() if r]


def track_upstream(root) -> str | None:
    """Make PATCH_BRANCH track origin's default branch when it tracks nothing; the line to print,
    else None. One made with a plain `git switch -c local`, as the texts said, had no upstream:
    wb update died "fatal: no upstream configured", wb doctor skipped its patches, and a reused
    `local` stayed so (#1327, 2026-11-24). Only a branch that exists, with that ref fetched."""
    ref = f"refs/heads/{PATCH_BRANCH}"
    if (not _out(root, "rev-parse", "-q", "--verify", ref, check=False)
            or _out(root, "config", f"branch.{PATCH_BRANCH}.merge", check=False)):
        return None
    head = _out(root, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD", check=False)
    up = head or "origin/main"
    if not _out(root, "rev-parse", "-q", "--verify", f"refs/remotes/{up}", check=False):
        return None
    _git(root, "branch", "-q", f"--set-upstream-to={up}", PATCH_BRANCH)
    console.say("patch", "branch tracked no upstream: it tracks one now", clone=console.where(root),
                branch=PATCH_BRANCH, upstream=up)
    return f"branch {PATCH_BRANCH} tracked no upstream: it tracks {up} now"


def no_upstream(root) -> str | None:
    """None when HEAD's branch tracks one, else what to run, for a refusal or wb doctor (#1327)."""
    b = branch(root)
    if not b or _out(root, "config", f"branch.{b}.merge", check=False):
        return None
    return f"branch {b} tracks no upstream: git -C {root} branch -u origin/main {b}"


def clone_note(root) -> str:
    b = branch(root) or "a detached HEAD"
    if b == PATCH_BRANCH:
        return (f"workbench already runs from a clone you own ({root}), on branch {b}: patches are its "
                "commits (wb patch list)")
    return (f"workbench already runs from a clone you own ({root}), on branch {b}: patches are commits on "
            f"branch {PATCH_BRANCH} (git -C {root} switch -c {PATCH_BRANCH} --track origin/main to start)")


def list_patches(root, kind) -> None:
    if kind != "clone":
        found = local_changes(root)
        print("the marketplace clone can't keep patches: Claude Code re-clones it on update")
        for sha, subject in found.commits:
            print(f"  local commit {sha[:7]}  {subject}")
        for sha, subject in found.merges:
            print(f"  local merge {sha[:7]}  {subject}")
        for line in found.dirty:
            print(f"  uncommitted {line}")
        for line in found.stashes:
            print(f"  {line}")
        for b, rows in found.branches.items():
            for sha, subject in rows:
                print(f"  on branch {b}: {sha[:7]}  {subject}")
        print("wb patch init moves workbench to a clone of your own" + (" and keeps these as patches" if found else ""))
        return
    b = branch(root) or "a detached HEAD"
    up = _out(root, "rev-parse", "--abbrev-ref", "@{u}", check=False)
    print(f"{root}: branch {b}" + (f", tracking {up}" if up else ", no upstream")
          + ("" if b == PATCH_BRANCH else f" (patches belong on {PATCH_BRANCH}: wb update rebases only that one)"))
    rows = _patches(root) if up else []
    for sha, subject, scope in rows:  # the nudge: wb patch check can't judge one with no test (#1005)
        print(f"{sha}  {subject}  [{scope or 'no Scope trailer'}]" + ("" if has_test(root, sha) else " (no test)"))
    if up and not rows:
        print("no patches: the branch is upstream's")
    dirty = _out(root, "status", "--porcelain", "--untracked-files=all").splitlines()
    if dirty:
        print("uncommitted: " + ", ".join(d.strip() for d in dirty))
    trees = _worktrees(root)
    for pr in _out(root, "for-each-ref", "--format=%(refname:short)", "refs/heads/pr/").splitlines():
        print(f"upstream branch {pr}  {trees.get(pr) or '(no worktree)'}")


def drop(root, kind, commit) -> None:
    _need_clone(kind)
    _on_patch_branch(root)
    if _out(root, "status", "--porcelain", "--untracked-files=no"):
        raise PatchError(f"{root} has uncommitted changes: commit or stash them first")
    sha = _out(root, "rev-parse", "-q", "--verify", f"{commit}^{{commit}}", check=False)
    if not sha or sha not in _out(root, "rev-list", "@{u}..HEAD").split():
        raise PatchError(f"{commit} isn't one of {PATCH_BRANCH}'s patches (wb patch list)")
    old, what = _out(root, "rev-parse", "HEAD"), _subject(root, sha)
    tip, stopped = _rebase(root, old, "--onto", f"{sha}^", sha)
    if stopped:
        raise _refusal(f"without {what}, the later patch {stopped} doesn't apply: nothing changed",
                       f"without {sha[:12]}, the later patch {stopped.split()[0]} doesn't apply: nothing changed")
    check_move(root, tip)  # a dropped deletion brings its file back, over an untracked one
    # and over an ignored one without a word, as wb update's move does: a patch that stopped
    # tracking the user's settings file and ignored it, dropped, put upstream's back over theirs
    # (#1789's second review, 2026-12-04). Copied first: a copy that fails refuses, nothing moved
    try:
        kept, saved = save_in_the_way(root, tip)
    except (gitops.GitError, OSError) as e:
        raise PatchError(f"couldn't save the files the drop would write over, so nothing changed: {e}") from None
    move_branch(root, old, tip)
    console.say("patch", "patch dropped", patch=sha[:12], clone=console.where(root), saved=len(saved))
    print(f"dropped {what}; the tip before is kept at {BEFORE} (git reflog {BEFORE}: the earlier ones). "
          "wb update refreshes the mod")
    if saved:
        print(f"the drop wrote over files of yours git doesn't track ({', '.join(gitops.brief(saved))}): "
              f"a copy of each is in {kept}")


# --- wb patch check: has upstream fixed it another way? (#1005, 2026-11-22) ---------------------
CHECK_SECS = 900  # a patch's own tests: the added methods alone, or the mod's suite
TEST_DEF = re.compile(r"^\+\s*(?:async\s+)?def\s+(test\w*)\s*\(")


def _added_tests(root, sha, paths) -> dict[str, list[str]]:
    """{test_*.py path: the test methods ``sha``'s diff adds there}, from its `+def test_…` lines."""
    out = {}
    for path in paths:
        if not path.endswith(".py"):
            continue
        diff = _git(root, *DIFF_PLAIN, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "-U0",
                    f"{sha}^", sha, "--", path, env={"GIT_LITERAL_PATHSPECS": "1"}).stdout.decode("utf-8", "replace")
        names = [m.group(1) for line in diff.splitlines() if (m := TEST_DEF.match(line))]
        if names:
            out[path] = list(dict.fromkeys(names))
    return out


def _test_ids(wt, added) -> tuple[list[str], list[str]]:
    """unittest's ids (module.Class.method) of the added methods, their classes read from the file
    as it stands in ``wt``, and the added names placed in no class there (a file that doesn't
    parse places none): those didn't run, so the check can't call the patch's tests passed."""
    ids, lost = [], []
    for path, names in added.items():
        try:
            tree = ast.parse((wt / path).read_text(encoding="utf-8", errors="replace"))
        except (OSError, SyntaxError, ValueError):
            lost += names
            continue
        module = path.removesuffix(".py").replace("/", ".")
        found = set()
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                defs = {f.name for f in node.body if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))}
                ids += [f"{module}.{node.name}.{n}" for n in names if n in defs]
                found |= defs
        lost += [n for n in names if n not in found]
    return ids, lost


# the added methods, run as `python -m unittest` runs them (cwd on sys.path: no -I), but told
# apart: 1 a failure or an error, 3 a skip, an expected failure, an unexpected success or no test
# at all, else 0. A skip is not a pass: a test skipped without Landlock or claude was called
# "upstream already passes" (#1005, 2026-11-22)
RUN_TESTS = """import sys, unittest
suite = unittest.defaultTestLoader.loadTestsFromNames(sys.argv[1:])
r = unittest.TextTestRunner(stream=sys.stderr, verbosity=0).run(suite)
sys.exit(1 if r.failures or r.errors else
         3 if r.skipped or r.expectedFailures or r.unexpectedSuccesses or not r.testsRun else 0)
"""


def _trial(argv, cwd, env, skipped=None) -> tuple[str, str]:
    """("pass", "fail" or "skipped", the last line it printed): ``argv``'s exit within CHECK_SECS
    (0, else ``skipped`` when it names that exit, else a failure); on the timeout, a failure, its
    whole process group gone. The line is for a pull request's body, which is public: the
    worktree's path and the home directory in it are said as `.` and `~`."""
    t0 = _CLOCK()
    with tempfile.TemporaryFile() as out:
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                stderr=subprocess.STDOUT, start_new_session=True)
        try:
            code = proc.wait(timeout=CHECK_SECS)
        except subprocess.TimeoutExpired:
            try:
                store.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.wait()
            log_child("patch", argv, t0, fail="timed out", cwd=cwd)
            return "fail", f"no end in {CHECK_SECS} s"
        out.seek(max(0, out.seek(0, os.SEEK_END) - 4096))
        tail = out.read().decode("utf-8", "replace")
    last = next((ln.strip() for ln in reversed(tail.splitlines()) if ln.strip()), f"exit {code}")
    last = scrub(last.replace(str(cwd), ".").replace(str(Path.home()), "~"))[:200]
    verdict = "pass" if code == 0 else "skipped" if skipped is not None and code == skipped else "fail"
    log_child("patch", argv, t0, code, cwd=cwd, verdict=verdict)  # never what it printed: a test's own text
    return verdict, last


def _own_runs(wt, tests, added) -> tuple[list[tuple[str, list[str], dict, int | None]], list[str]]:
    """How a patch's own test files run in ``wt``, by directory (#1328): ([(the command as said,
    argv, its environment's additions, the exit that means skipped)], what can't run and why).
    The added test methods of its test_*.py files, alone; a *.test.ts(x) under mod/, the mod's
    suite through claude; under opencode-plugin/, the plugin's through OpenCode's Bun (or bun);
    under kernel/, the kernel's props. Any other *.test.ts has no runner: said, never passed."""
    runs, why = [], []
    ids, lost = _test_ids(wt, added)
    if ids:
        runs.append((f"python3 -m unittest {' '.join(ids)}", [sys.executable, "-c", RUN_TESTS, *ids], {}, 3))
    if lost:
        why.append(f"no test class holds {', '.join(lost)}")
    other = [p for p in tests if not p.endswith(".py")]
    if any(p.startswith("mod/") for p in other):
        if shutil.which("claude") is None:
            why.append("claude isn't on PATH for the mod's tests")
        else:
            runs.append(("claude plugin test mod", ["claude", "plugin", "test", "mod"], {}, None))
    if any(p.startswith("opencode-plugin/") for p in other):
        if shutil.which("opencode"):
            runs.append(("BUN_BE_BUN=1 opencode test opencode-plugin/test",
                         ["opencode", "test", "opencode-plugin/test"], {"BUN_BE_BUN": "1"}, None))
        elif shutil.which("bun"):
            runs.append(("bun test opencode-plugin/test", ["bun", "test", "opencode-plugin/test"], {}, None))
        else:
            why.append("neither opencode nor bun is on PATH for the OpenCode plugin's tests")
    if any(p.startswith("kernel/") for p in other):
        # kernel.py props refuses with neither (exit 1): that read as upstream failing the patch
        if shutil.which("bun") or shutil.which("opencode"):
            runs.append(("python3 scripts/kernel.py props", [sys.executable, "scripts/kernel.py", "props"], {}, None))
        else:
            why.append("neither bun nor opencode is on PATH for the kernel's props")
    stray = [p for p in other if not p.startswith(("mod/", "opencode-plugin/", "kernel/"))]
    if stray:
        why.append(f"no runner for {', '.join(stray)} (only mod/, opencode-plugin/ and kernel/ have one)")
    return runs, why


def check(root, kind, commit) -> None:
    """wb patch check: ``commit``'s own tests, and only them, on plain upstream (the one wb update
    last fetched), in a scratch worktree removed afterwards. A pull request upstream merged after
    rewording or editing it, or a fix of upstream's own, left the local patch to conflict or
    double up (#1005, 2026-11-22): its tests passing there say upstream likely fixed the same
    thing. It only says so: dropping it is Asking first's `delete` (#1720: asked at the default
    level, as Claude Code's auto mode asks before destroying work; dropped and said below it)."""
    _need_clone(kind)
    sha = _out(root, "rev-parse", "-q", "--verify", f"{commit}^{{commit}}", check=False)
    if not sha:
        raise PatchError(f"{commit}: no such commit")
    up = _upstream(root, PATCH_BRANCH)
    if not up or sha not in _out(root, "rev-list", f"{up}..refs/heads/{PATCH_BRANCH}").split():
        raise PatchError(f"{commit} isn't one of {PATCH_BRANCH}'s patches (wb patch list)")
    subject, short = _out(root, "log", "-1", "--format=%s", sha), _out(root, "rev-parse", "--short", sha)
    no_test = (f"{subject} has no test of its own, so wb patch check can't tell: write one (upstream asks "
               "for one in a pull request too)")
    tests = [p for p in _touched(root, sha) if is_test(p)]
    if not tests:
        print(no_test)
        return
    diff = _git(root, *DIFF_PLAIN, "diff", "--binary", "--no-ext-diff", "--no-textconv", "--no-renames",
                f"{sha}^", sha, "--", *tests, env={"GIT_LITERAL_PATHSPECS": "1"}).stdout
    added = _added_tests(root, sha, tests)
    with scratch(root, up) as wt:
        (wt.parent / "tests.diff").write_bytes(diff)
        if _git(wt, "apply", "--3way", "--whitespace=nowarn", str(wt.parent / "tests.diff"),
                check=False).returncode:
            print(f"{subject}'s tests don't apply to upstream any more: compare by hand")
            return
        env = {**os.environ, "WB_HOME": str(wt.parent / "home")}  # never the user's state
        # why: what didn't run, so a pass can't be told (#1005, 2026-11-22); each by its own
        # directory's runner (#1328)
        runs, why = _own_runs(wt, tests, added)
        verdicts = []
        for _, argv, extra, skipped in runs:
            verdicts.append(_trial(argv, wt, {**env, **extra}, skipped)[0])
            if verdicts[-1] == "skipped":
                why.append("a test was skipped")
    console.detail("patch", "checked a patch's own tests on plain upstream", patch=short, onto=up[:12],
                   runs=len(verdicts), failed=verdicts.count("fail"), unrun=len(why))
    if "fail" in verdicts:
        print(f"upstream fails this patch's tests ({subject}): keep it")
    elif why:
        print(f"{subject}'s tests didn't all run here ({'; '.join(why)}), so wb patch check can't tell: "
              "run them where they can (a skip is not a pass)")
    elif not verdicts:
        print(no_test)
    else:
        print(f"upstream already passes this patch's tests ({subject}): it likely fixed the same thing. "
              + _drop_said(short))


def _owner_repo(url) -> str | None:
    m = re.match(r"(?:[a-z+]+://(?:[^@/]+@)?github\.com/|[^@/]+@github\.com:)([^/]+/[^/]+?)(?:\.git)?/?$", url)
    return m.group(1) if m else None


def _tracked(root) -> tuple[str, str]:
    """(remote, branch) of the upstream branch PATCH_BRANCH tracks, else HEAD's, else the
    remote's default: the branch `wb patch upstream` cuts from and a pull request targets."""
    for b in dict.fromkeys((PATCH_BRANCH, branch(root))):
        merge = b and _out(root, "config", f"branch.{b}.merge", check=False)
        remote = b and _out(root, "config", f"branch.{b}.remote", check=False)
        if merge and remote and remote != ".":
            return remote, merge.removeprefix("refs/heads/")
    head = _out(root, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD", check=False)
    return "origin", head.removeprefix("origin/") or "main"


def noted_path() -> Path:
    return store.home() / "patches.json"


@contextmanager
def _noting():
    """patches.json to change, under its lock, written back atomically when the block ends
    without an error. Each writer changes only its own keys: note_install's `source` and
    `upstream` (the mod's), `prepared` (wb patch upstream), `sent` (wb patch send, wb update)."""
    path = noted_path()
    with store.locked(path.with_name(path.name + ".lock")):
        noted = store.read_json(path, {})
        noted = noted if isinstance(noted, dict) else {}
        yield noted
        store.write_json(path, noted)


def _table(noted, key) -> dict:
    """patches.json's ``key``, a dict made when missing or not one."""
    if not isinstance(noted.get(key), dict):
        noted[key] = {}
    return noted[key]


def note_install(root) -> None:
    """$WB_HOME/patches.json: the clone install and its upstream on GitHub, for the mod (#1005)."""
    url = _out(root, "config", "--get", f"remote.{_tracked(root)[0]}.url", check=False)
    with _noting() as noted:
        noted.update(source=str(root), upstream=_owner_repo(url))
    console.detail("patch", "noted the clone install", source=console.where(root), upstream=_owner_repo(url))


def _forget(slug) -> None:
    """A retired pr/<slug>'s rows in patches.json: what wb patch upstream picked and its pull request."""
    with _noting() as noted:
        for key in ("prepared", "sent"):
            if isinstance(noted.get(key), dict):
                noted[key].pop(slug, None)


# --- gh, GitHub's CLI: the one way wb sends a patch upstream (#1005) ---------------------------
# wb reads gh's state and runs its fork and pr create; it never reads, prints or stores a token
# (no --show-token, no `gh auth token`, never plain `gh auth status`, which prints a masked one),
# and every message from gh or git passes scrub() first: a pushed URL or an error may carry one.
TOKEN = re.compile(r"\b(?:gh[oprsu]_\w+|github_pat_\w+)")  # ghr_: a refresh token
NET_ERR = re.compile(r"dial tcp|proxy|timeout|timed out|unreachable|no such host|connection (?:refused|reset)"
                     r"|network|TLS handshake|could not resolve", re.I)
GH_SECS = 20  # gh auth status asks the API once per account
GH_DOCS = "https://github.com/cli/cli/blob/trunk/docs/install_linux.md"
GH_RELEASES = "https://github.com/cli/cli/releases"
OS_RELEASE = ("/etc/os-release", "/usr/lib/os-release")
# a new fork shows up asynchronously: the first push to it can find no repository there
PUSH_WAITS = (2, 4, 8, 16)


def _shown_url(url) -> str:
    """A remote's URL fit to print: its user:password@ part gone, then scrubbed. A remote off
    GitHub was printed whole, a GitLab token in it too (#1005, 2026-11-22)."""
    return scrub(re.sub(r"(?<=//)[^@/\s]+@", "", url or "")) or "no URL"


def scrub(text) -> str:
    """One line of gh's or git's output, anything token-shaped cut out."""
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    return TOKEN.sub("<token>", " ".join((text or "").split()))[:300]


def _os_release() -> dict:
    for p in OS_RELEASE:
        try:
            text = Path(p).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rows = (line.split("=", 1) for line in text.splitlines() if "=" in line)
        return {k.strip(): v.strip().strip("'\"") for k, v in rows}
    return {}


# Where the user types a command that asks them something, from an OpenCode driver: OpenCode's `!`
# runs it with no terminal (2.4.1, as 2.3.2: a pipe, stdin closed, under a daemon in a session of
# its own, process-daemon's service/pipe/unix.rs and client.rs), so sudo, pamac and gh's login
# can't ask; its terminal pane (`terminal.toggle`, <leader>t, the leader ctrl+x by default) is a
# real terminal, and wb there is the user's, with no OPENCODE_SESSION_ID (#1321, finding 17). The
# OpenCode skill says the same (opencode-plugin/skill.ts PANE_OR_TERMINAL).
PANE_OR_TERMINAL = "in OpenCode's terminal pane (ctrl+x t) or a terminal of their own"


def _user_runs(cmd, how="the user runs", sep=": ") -> str:
    """How the user runs ``cmd``, which asks them something (a password, a login): under Claude
    Code its `! ` prefix; from an OpenCode driver, PANE_OR_TERMINAL, as its `!` has no terminal to
    prompt on (and a pasted `! …` went to the model in 2.3.2); else the bare command in a terminal.
    `! ` is Claude Code's alone, and a user at their own terminal (`wb doctor`) or another driver
    was told `! gh auth login` too (2026-12-02: "we assume its claude a lot")."""
    kind = store.caller_kind()
    if kind == "opencode":
        return f"{how}, {PANE_OR_TERMINAL}: {cmd}"
    if kind == "claude":
        return f"{how}{sep}! {cmd}"
    return f"{how}, in a terminal{' of their own' if kind in ('other', 'agy') else ''}: {cmd}"


def driver_name() -> str:
    """The model driving wb, as a hint names it (it asks the user first, never handles a token,
    fixes a crash as a patch): Claude under Claude Code, OpenCode's from an OpenCode driver
    (#1321, finding 27), Antigravity from an agy driver (#1974), else the orchestrator agent:
    a terminal's caller or another driver was told "Claude" (2026-12-02)."""
    return {"claude": "Claude", "opencode": "OpenCode's model",
            "agy": "Antigravity"}.get(store.caller_kind(), "the orchestrator agent")


def install_hint() -> list[str]:
    """The one line that installs gh on this machine, labelled official or community as GitHub's
    docs label it. Never snap: GitHub's docs say never to install gh as one. A line with no sudo
    the driver runs itself and says so (#1720, the nagcheck, 2026-12-03: it asked first even for
    a no-sudo install), unless Asking first asks about installs; a sudo, root or polkit line is the
    user's to run, as Claude's Bash can't answer its password."""
    if platform.system() == "Darwin":
        if shutil.which("brew"):
            cmd, label = "brew install gh", "official"
        else:
            cmd, label = f"the macOS .pkg from {GH_RELEASES}/latest", "official"
        docs, notes = "https://github.com/cli/cli#macos", []
    else:
        rel = _os_release()
        ids = [rel.get("ID", "").lower(), *rel.get("ID_LIKE", "").lower().split()]
        docs, notes, label = GH_DOCS, [], "community"
        if ids[0] == "amzn":
            cmd, label = ("(type -p yum-config-manager >/dev/null || sudo yum install yum-utils) && sudo "
                          "yum-config-manager --add-repo https://cli.github.com/packages/rpm/gh-cli.repo && "
                          "sudo yum install gh"), "official"
        elif ids[0] == "manjaro":
            cmd = "pamac install github-cli"
        elif ids[0] == "nixos":
            # nix-shell -p gh leaves gh off PATH once that shell exits (review of #1005, 2026-11-22)
            cmd = "nix-env -iA nixos.gh"
            notes.append("or add gh to environment.systemPackages")
        elif any(i in ("debian", "ubuntu", "raspbian") for i in ids):
            cmd, label = (
                "(type -p wget >/dev/null || (sudo apt update && sudo apt install wget -y)) && sudo mkdir -p "
                "-m 755 /etc/apt/keyrings && out=$(mktemp) && wget -nv -O$out "
                "https://cli.github.com/packages/githubcli-archive-keyring.gpg && cat $out | sudo tee "
                "/etc/apt/keyrings/githubcli-archive-keyring.gpg > /dev/null && sudo chmod go+r "
                "/etc/apt/keyrings/githubcli-archive-keyring.gpg && sudo mkdir -p -m 755 "
                "/etc/apt/sources.list.d && echo \"deb [arch=$(dpkg --print-architecture) "
                "signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages "
                "stable main\" | sudo tee /etc/apt/sources.list.d/github-cli.list > /dev/null && sudo apt "
                "update && sudo apt install gh -y"), "official, GitHub's apt repository"
            notes.append("not the distro's own `apt install gh`: it is older, and its 2.45/2.46 builds are "
                         "broken")
        elif any(i.startswith("opensuse") or i in ("suse", "sles") for i in ids):
            cmd, label = ("sudo zypper addrepo https://cli.github.com/packages/rpm/gh-cli.repo && sudo "
                          "zypper ref && sudo zypper install gh"), "official"
        elif any(i in ("fedora", "rhel", "centos") for i in ids):
            label = "official"
            cmd = ("sudo dnf install dnf5-plugins && sudo dnf config-manager addrepo "
                   "--from-repofile=https://cli.github.com/packages/rpm/gh-cli.repo && sudo dnf install gh"
                   if shutil.which("dnf5") else
                   "sudo dnf install 'dnf-command(config-manager)' && sudo dnf config-manager --add-repo "
                   "https://cli.github.com/packages/rpm/gh-cli.repo && sudo dnf install gh")
        elif "arch" in ids:
            cmd = "sudo pacman -S github-cli"
        elif "alpine" in ids:
            cmd = "apk add github-cli"
        elif shutil.which("nix"):
            cmd = "nix-env -iA nixpkgs.gh"
        elif shutil.which("brew"):
            cmd, label = "brew install gh", "official"
        else:
            cmd, label, docs = f"a precompiled binary from {GH_RELEASES}/latest", "official", GH_RELEASES
        if hardware.system() == "wsl":
            notes.append(f"GitHub's docs don't cover WSL: this is {rel.get('ID') or 'the distro'}'s line, "
                         "run inside WSL")
    # sudo, root and polkit (pamac) lines ask for a password Claude's Bash can't answer: the
    # user's to run; apk and pamac once got "runs:" because only sudo was looked for (#1005)
    from . import studio  # it imports more than patches needs at its import
    theirs = cmd.startswith("apk ") or "sudo " in cmd or cmd.startswith("pamac ")
    if theirs:
        said = f"{driver_name()} can't answer its password, so " + (
            "the user runs, as root: " + cmd if cmd.startswith("apk ") else _user_runs(cmd))
    elif studio.asks("installs")[0]:
        said = (f"{driver_name()} asks first (to stop being asked: wb studio ask installs never --said "
                f'"<their words>"), then runs: {cmd}')
    else:
        said = f"{driver_name()} installs it and says so in one line: {cmd}"
    lines = [f"gh (GitHub's CLI) isn't installed: {said}",
             f"  ({label}; {docs}" + "".join(f"; {n}" for n in notes) + ")"]
    if platform.system() != "Darwin" and shutil.which("brew") and cmd != "brew install gh":
        lines.append("  or, with no sudo: brew install gh (official)")
    return lines


GH_SSH = re.compile(r"^(?:git@github\.com:|ssh://(?:[^@/]+@)?github\.com)", re.I)
GH_HTTPS = re.compile(r"^https://(?:[^@/]+@)?github\.com/", re.I)


def _guess_protocol(root=None) -> str:
    """ssh when the user has a key or git already reaches GitHub over ssh, else https. An
    insteadOf rule says it by its target, the url.<base> key: a rule rewriting git@github.com:
    to https forces https, and was once read as ssh because its value names git@ (#1005,
    2026-11-22: such a user, no ssh key, was told to log gh in over ssh)."""
    rules = _out(root or Path.home(), "config", "--get-regexp", r"^url\..*\.(push)?insteadof$", check=False)
    targets = []
    for line in rules.splitlines():
        key, _, value = line.partition(" ")
        base = re.sub(r"\.(?:push)?insteadof$", "", key[len("url."):], flags=re.I)
        if GH_SSH.match(value.strip()) or GH_HTTPS.match(value.strip()):  # a rule about GitHub's URLs
            targets.append(base)
    if any(GH_HTTPS.match(t) for t in targets) and not any(GH_SSH.match(t) for t in targets):
        return "https"
    if any(GH_SSH.match(t) for t in targets):
        return "ssh"
    ssh = Path.home() / ".ssh"
    try:
        if any(p.is_file() and p.suffix != ".pub" for p in ssh.glob("id_*")):
            return "ssh"
    except OSError:
        pass
    url = _out(root, "config", "--get", f"remote.{_tracked(root)[0]}.url", check=False) if root else ""
    return "ssh" if GH_SSH.match(url) else "https"


def gh_words(args) -> list[str]:
    """A gh call's words for the log: `gh api`'s endpoint without its query (a line never holds
    one); console.argv then hides a title's and a field's value."""
    api = bool(args) and args[0] == "api"
    return ["gh", *(str(a).split("?", 1)[0] if api and not str(a).startswith("-") else str(a) for a in args)]


def _gh(*args, timeout=120, cwd=None) -> subprocess.CompletedProcess:
    """gh with no terminal and no prompt: a question it would ask fails the call instead."""
    t0 = _CLOCK()
    try:
        r = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=timeout, cwd=cwd,
                           stdin=subprocess.DEVNULL, start_new_session=True,
                           env={**os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"})
    except subprocess.TimeoutExpired:
        log_child("patch", gh_words(args), t0, fail="timed out", cwd=cwd)
        raise
    except OSError as e:
        log_child("patch", gh_words(args), t0, fail="did not start", err=e.strerror, cwd=cwd)
        raise
    # its exit status is often its answer (not logged in, no such fork): the caller says a failure
    log_child("patch", gh_words(args), t0, r.returncode, err=r.stderr if r.returncode else None, cwd=cwd)
    return r


def _login_hint(protocol, expired=False) -> list[str]:
    lines = ["gh's github.com login has expired or was revoked (HTTP 401)"] if expired else []
    lines.append(_user_runs(f"gh auth login --hostname github.com --git-protocol {protocol}")
                 + f" (a browser or one-time code; {driver_name()} never handles the token)")
    if protocol == "https":
        lines.append(_setup_git("then", ": ") + ", so git pushes over https with that login" + _setup_git_tail())
    return lines


def _setup_git(how: str, sep: str) -> str:
    """Who runs `gh auth setup-git` (#1720): the user, asked first, where Asking first asks about
    `github` (the default); else the driver itself, as it needs no password or browser (the
    nagcheck's review, 2026-12-03: "the user runs: ! gh auth setup-git (… run it and say so)"
    told both to run it)."""
    from . import studio  # it imports more than patches needs at its import
    if studio.asks("github")[0]:
        return _user_runs("gh auth setup-git", how, sep)
    return ("then " if how == "then" else "") + f"{driver_name()} runs gh auth setup-git itself"


def _setup_git_tail() -> str:
    """SETUP_GIT_ASK in brackets, or with `github` not asked about, the edit said in one line."""
    from . import studio  # it imports more than patches needs at its import
    return (f" ({SETUP_GIT_ASK})" if studio.asks("github")[0]
            else " (it edits the user's global git config: say so in one line)")


def _drop_said(short: str) -> str:
    """wb patch check's next step for a patch upstream covers (#1720): asked when Asking first asks
    about `delete` (the default), with the way to stop being asked; else dropped and said."""
    from . import studio  # it imports more than patches needs at its import
    if studio.asks("delete")[0]:
        return (f"Ask the user before dropping it (wb patch drop {short}); if they say not to ask about "
                'deleting again: wb studio ask delete never --said "<their words>"')
    return f"Drop it and say so in one line: wb patch drop {short}"


# `gh auth setup-git` edits the user's global git config: asked once on the GitHub path, which
# their "never ask: github" line ends (#1720, the nagcheck's keep-asked)
SETUP_GIT_ASK = ('it edits the user\'s global git config: ask first; if they say not to ask about GitHub again: '
                 'wb studio ask github never --said "<their words>"')


def gh_state(root=None) -> dict:
    """gh's state for github.com: 'missing', 'logged-out', 'error' or 'ready', with the login,
    its git protocol, the token's scopes and source (never the token), and `hint`: what the
    user does next, one line each."""
    st = _gh_state(root)
    # the log's line, verbose: wb doctor asks on every run. Never the hint (an install line, a path)
    console.detail("patch", "gh's state", state=st.get("state"), protocol=st.get("protocol"),
                   scopes=len(st.get("scopes") or ()), login_from=st.get("source"),
                   err=console.foreign(st.get("error")) or None)
    return st


def _gh_state(root=None) -> dict:
    st = {"state": "missing", "login": None, "protocol": None, "scopes": [], "source": None,
          "hint": "", "error": None}
    if shutil.which("gh") is None:
        return {**st, "hint": "\n".join(install_hint())}

    def failed(state, err, hint):
        return {**st, "state": state, "error": err, "hint": "\n".join(hint)}
    try:
        r = _gh("auth", "status", "--hostname", "github.com", "--json", "hosts", timeout=GH_SECS)
    except subprocess.TimeoutExpired:
        return failed("error", f"gh auth status: no answer in {GH_SECS}s", ["GitHub unreachable, try again"])
    except OSError as e:
        return failed("error", scrub(str(e)), [f"gh didn't run: {scrub(str(e))}"])
    try:
        hosts = json.loads(r.stdout).get("hosts") or {}
    except (ValueError, AttributeError):
        hosts = None
    if hosts is None:  # no JSON: an old gh, or a fatal error before any
        err = scrub(r.stderr or r.stdout) or f"exit {r.returncode}"
        if "not logged in" in err.lower():
            return failed("logged-out", err, _login_hint(_guess_protocol(root)))
        if "unknown flag" in err:
            return failed("error", err, ["this gh is too old for gh auth status --json: the user updates it "
                                         f"the way it was installed (GitHub's ways: {GH_DOCS})"])
        return failed("error", err, ["GitHub unreachable, try again"] if NET_ERR.search(err) else
                      [f"gh auth status failed: {err}"])
    rows = [row for row in (hosts.get("github.com") or []) if isinstance(row, dict)]
    if not rows:
        return failed("logged-out", None, _login_hint(_guess_protocol(root)))
    row = next((row for row in rows if row.get("active")), rows[0])
    if row.get("state") != "success":
        err = scrub(row.get("error") or row.get("state") or "")
        if re.search(r"\b401\b|bad credentials", err, re.I):
            return failed("logged-out", err, _login_hint(_guess_protocol(root), expired=True))
        if row.get("state") == "timeout" or NET_ERR.search(err):
            return failed("error", err, ["GitHub unreachable, try again"])
        return failed("error", err, [f"gh can't use its github.com login ({err})",
                                     *_login_hint(_guess_protocol(root))])
    scopes = row.get("scopes") or []
    scopes = [s.strip() for s in (scopes.split(",") if isinstance(scopes, str) else scopes) if s.strip()]
    source, login = row.get("tokenSource") or None, row.get("login") or None
    hint = [f"an environment token ({source}) overrides the stored login: gh acts as {login} with it "
            f"(unset {source} to use the stored one)"] if source in ("GH_TOKEN", "GITHUB_TOKEN") else []
    return {**st, "state": "ready", "login": login, "protocol": row.get("gitProtocol") or "https",
            "scopes": scopes, "source": source, "hint": "\n".join(hint)}


def gh_line(st) -> str:
    """gh's state as wb prints it: "gh: ready as <login> over <protocol>", or the state and its hint."""
    hint = st["hint"].splitlines()
    if st["state"] == "ready":
        head = f"gh: ready as {st['login']} over {st['protocol']}"
    else:
        head = f"gh: {st['state']}" + (f": {hint.pop(0).strip()}" if hint else "")
    return "\n".join([head, *("  " + h.strip() for h in hint)])


# --- a patch's evidence (#1329, 2026-11-25) -----------------------------------------------------
# A weak driver's patch went upstream with no Scope trailer, a near-empty body and no test run,
# and upstream couldn't tell which driver prepared it (#1321, findings 20-21). So wb patch
# upstream says what's missing, runs the patch's own tests in its worktree and writes what they
# printed into the body, and stamps the pr/ commit with its driver: prints and facts, never a
# refusal (the user decides at the send).
EVIDENCE = "Tests run by wb:"
DRIVER_TRAILER = "Workbench-Driver"
TOOL_NAMES = {"claude": "claude-code", "opencode": "opencode", "agy": "agy", "agent": "agent", "terminal": "terminal"}


def _claude_model(session) -> str:
    """The model of the newest reply in Claude Code session ``session``'s transcript, "" for none."""
    path = spend.transcript_paths(session)[0]
    if path is None:
        return ""
    try:
        with open(path, "rb") as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - 262144))
            rows = f.read().decode("utf-8", "replace").splitlines()
    except OSError as e:  # never a line of it: the conversation is in there
        console.detail("patch", "the driver's transcript wasn't read for its model", err=console.err(e))
        return ""
    for line in reversed(rows):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        msg = row.get("message") if isinstance(row, dict) and row.get("type") == "assistant" else None
        model = msg.get("model") if isinstance(msg, dict) else None
        if isinstance(model, str) and model and not model.startswith("<"):  # <synthetic>
            return model
    return ""


def driver_line() -> str:
    """`<tool> <model>` for the Workbench-Driver trailer: who runs this wb (store.caller_kind:
    claude-code, opencode, agent or terminal) and, when wb can read it, the model: Claude Code's
    from its session's transcript, an OpenCode driver's from its server's heartbeat, an agent's
    from its task."""
    kind = store.caller_kind()
    model = ""
    try:
        if kind == "claude":
            model = _claude_model(os.environ.get("CLAUDE_CODE_SESSION_ID", ""))
        elif kind == "opencode" and (sid := store.opencode_session()):
            model = str(store.driver_record(sid).get("model") or "")
        elif kind == "agent" and store.SESSION_RE.fullmatch(name := os.environ.get("WB_TASK", "")):
            model = str(store.Task(name).spec.get("model") or "")
    except (OSError, ValueError, TypeError, AttributeError) as e:
        console.detail("patch", "the driver's model wasn't read: its trailer names the tool alone", driver=kind,
                       err=console.err(e))
        model = ""
    model = re.sub(r"\s+", "", model)[:120]
    return f"{TOOL_NAMES.get(kind, kind)} {model}".strip()


def stamp_driver(wt) -> str:
    """Amend ``wt``'s HEAD (the pr/ commit) with `Workbench-Driver: <driver_line>`, replacing one
    there: only the message changes, so its author, date, subject and `git patch-id --stable`
    stay, and _landed_pr and wb update's drop still match it. Returns what it says of it: the
    trailer's value, or why it isn't there (a fact for upstream, so a failure stops nothing)."""
    value = driver_line()
    try:
        msg = _git(wt, "log", "-1", "--format=%B", "HEAD").stdout
        t0 = _CLOCK()
        new = subprocess.run(["git", *gitops.PLAIN, "interpret-trailers", "--if-exists", "replace",
                              "--trailer", f"{DRIVER_TRAILER}: {value}"], input=msg, capture_output=True,
                             check=True, cwd=wt).stdout
        log_child("patch", ("git", "interpret-trailers", "--if-exists", "replace", "--trailer", DRIVER_TRAILER), t0, 0,
                  cwd=wt)
        with tempfile.NamedTemporaryFile(dir=wt.parent, prefix=".msg-", delete=False) as f:
            f.write(new)
        try:
            _git(wt, "-c", "commit.cleanup=verbatim", "commit", "-q", "--amend", "--no-verify",
                 "--allow-empty", "-F", f.name, timeout=gitops.COMMIT_SECS, detach=True)
        finally:
            Path(f.name).unlink(missing_ok=True)
    except (gitops.GitError, subprocess.CalledProcessError, OSError) as e:
        if not isinstance(e, gitops.GitError):  # a git call's failure is in the log already (_git)
            console.say("patch", "the driver's trailer wasn't added to the branch's commit", cwd=console.where(wt),
                        err=console.err(e))
        return f"not added ({str(e).strip()[:200] or type(e).__name__})"
    return f"{value} (a trailer on {branch(wt)}'s commit, not the local one)"


def evidence(root, sha, wt) -> list[str]:
    """The `Tests run by wb:` lines of pr/<slug>: ``sha``'s own tests (as wb patch check picks
    them, each by its directory's runner) run in its worktree ``wt``, each `<command>` → the
    last line it printed; or `not run`, and why."""
    tests = [p for p in _touched(root, sha) if is_test(p)]
    if not tests:
        return [f"{EVIDENCE} not run (the patch has no test of its own)"]
    runs, why = _own_runs(wt, tests, _added_tests(root, sha, tests))
    lines = []
    with tempfile.TemporaryDirectory(prefix="wb-patch-home-") as home:
        env = {**os.environ, "WB_HOME": home, "PYTHONDONTWRITEBYTECODE": "1"}  # never the user's state
        for shown, argv, extra, skipped in runs:
            verdict, last = _trial(argv, wt, {**env, **extra}, skipped)
            lines.append(f"{EVIDENCE} `{shown}` → {last}" + ("" if verdict == "pass" else f" ({verdict})"))
    if runs:  # what they left (not ignored) is no change of the patch's, and send refuses a tree with any
        _git(wt, "clean", "-fdq", check=False)
    lines += [f"{EVIDENCE} not run: {w}" for w in why]
    return lines or [f"{EVIDENCE} not run (no test method found in {', '.join(tests)})"]


def with_evidence(text: str, lines) -> str:
    """The body ``text`` with ``lines`` in place of any `Tests run by wb:` lines it had: under its
    `## Tests run` heading (the template's), else at the end."""
    kept = [ln for ln in text.splitlines() if not ln.startswith(EVIDENCE)]
    block = ["", *lines]
    at = next((i for i, ln in enumerate(kept) if ln.strip().lower() == "## tests run"), None)
    if at is None:
        while kept and not kept[-1].strip():
            kept.pop()
        return "\n".join([*kept, *block]) + "\n"
    rest = kept[at + 1:]
    while rest and not rest[0].strip():
        rest.pop(0)
    return "\n".join([*kept[:at + 1], *block, "", *rest]) + "\n"


def _plain(text: str) -> str:
    """``text`` with its comments, the evidence lines and all whitespace gone: what was written."""
    text = re.sub(r"(?s)<!--.*?-->", "", text)
    return "".join(ln for ln in text.splitlines() if not ln.startswith(EVIDENCE)).replace(" ", "").replace("\t", "")


def _bare(text: str) -> list[str]:
    """``text``'s words but the evidence lines'."""
    return "\n".join(ln for ln in text.splitlines() if not ln.startswith(EVIDENCE)).split()


def _sections(text: str) -> dict[str, str]:
    """{a `## ` heading: what's under it, _plain}, in order."""
    out, head, rows = {}, None, []
    for ln in text.splitlines():
        if ln.startswith("## "):
            if head is not None:
                out[head] = _plain("\n".join(rows))
            head, rows = ln[3:].strip(), []
        elif head is not None:
            rows.append(ln)
    if head is not None:
        out[head] = _plain("\n".join(rows))
    return out


def unfilled(body: str, template: str) -> list[str]:
    """The template's sections that ``body`` lacks, leaves empty or leaves as the template has them."""
    mine = _sections(body)
    return [h for h, t in _sections(template).items() if not mine.get(h) or mine[h] == t]


def upstream(root, kind, commit, slug) -> None:
    """A branch pr/<slug> from fresh upstream with only ``commit``, in its own worktree, gh's
    state, and the one command that sends it (wb patch send, the user's yes): nothing is pushed
    or opened here."""
    _need_clone(kind)
    if not SLUG.fullmatch(slug):
        raise PatchError(f"--name {slug!r}: lowercase letters, digits and hyphens")
    sha = _out(root, "rev-parse", "-q", "--verify", f"{commit}^{{commit}}", check=False)
    if not sha:
        raise PatchError(f"{commit}: no such commit")
    pr, wt = f"pr/{slug}", store.home() / "upstream" / slug
    if _out(root, "rev-parse", "-q", "--verify", f"refs/heads/{pr}", check=False) or wt.exists():
        raise PatchError(f"{pr} is already prepared ({wt}): finish or remove it first "
                         f"(git -C {root} worktree remove {wt} && git -C {root} branch -D {pr})")
    remote = remote_of(root)
    try:
        _git(root, "fetch", "-q", "--", remote, env=_net_env(root), timeout=NET_SECS)
    except gitops.GitError as e:
        raise PatchError(f"couldn't fetch {remote}: {e}") from None
    up = _upstream(root, PATCH_BRANCH) or _upstream(root) or _out(
        root, "rev-parse", "-q", "--verify", f"refs/remotes/{remote}/HEAD", check=False)
    if not up:
        raise PatchError(f"no upstream to branch from: git -C {root} branch -u {remote}/main {PATCH_BRANCH}")
    wt.parent.mkdir(parents=True, exist_ok=True)
    _git(root, "worktree", "add", "-q", "-b", pr, str(wt), up)

    def cleanup_wt():
        _git(wt, "cherry-pick", "--abort", check=False)
        _git(root, "worktree", "remove", "--force", "--force", str(wt), check=False)
        _git(root, "worktree", "prune", check=False)
        _git(root, "branch", "-q", "-D", pr, check=False)

    try:
        picked = _git(wt, "cherry-pick", sha, check=False, timeout=gitops.COMMIT_SECS, detach=True)
    except gitops.GitError as e:
        cleanup_wt()
        if why := _sign_error(root, str(e)):
            console.say("patch", "failed: git cherry-pick", branch=pr, patch=sha[:12], err=console.err(e))
            raise PatchError(f"{pr} was not prepared: {why}") from None
        raise
    if picked.returncode and not _unmerged(wt):
        # #1902 (2026-12-08): a signing or commit failure leaves no unmerged paths; abort and report it
        err = _unsecret((picked.stderr or picked.stdout).decode("utf-8", "replace").strip())
        cleanup_wt()
        console.say("patch", "failed: git cherry-pick", branch=pr, patch=sha[:12], exit=picked.returncode,
                    err=child_said(picked.stderr) or None)
        if why := _sign_error(root, err):
            raise PatchError(f"{pr} was not prepared: {why}")
        raise gitops.GitError(f"git cherry-pick: {err[-300:]}", argv=("cherry-pick", sha),
                              err=_no_subject(err[-300:]))
    what = _subject(root, sha)
    url = _out(root, "config", "--get", f"remote.{remote}.url", check=False)
    repo = _owner_repo(url)  # gh takes owner/repo, never a URL (gh repo fork <url> was printed)
    scope = _out(root, "log", "-1", "--format=%(trailers:key=Scope,valueonly,separator=%x2C)", sha).lower()
    tag = " (Scope: me)" if scope == "me" else ""  # a fact; the dialog says it at the send (#1322)
    # what a rerun can't redo, recorded before the tests run: they can take minutes, and a run
    # killed there (Claude's Bash stops at 2) left pr/<slug>, which a rerun refuses, with no
    # prepared row for wb update and no body file (the #1329 review, 2026-11-25)
    note_install(root)
    with _noting() as noted:  # the local commit wb update later drops when its pull request merges
        # and the commit itself, by sha and patch id: a send that needed a conflict resolved carries
        # a hunk of its own, held by no ref, so only this tells the merged patch from an amend (#1788)
        _table(noted, "prepared")[slug] = {**_ident(root, sha), "local": sha,
                                           **({"patch_id": pid} if (pid := _patch_id(root, sha)) else {})}
    console.say("patch", "prepared a branch for upstream: nothing pushed or opened", branch=pr, patch=sha[:12],
                onto=up[:12], repo=repo or "not on GitHub", conflict="yes" if picked.returncode else None,
                worktree=console.where(wt))
    # the body outside the worktree: a file left in it is an uncommitted change send refuses
    body, template = body_path(slug), wt / ".github/pull_request_template.md"
    had = body.exists()
    if repo and not had and template.is_file():
        try:
            shutil.copyfile(template, body)
        except OSError as e:
            raise PatchError(f"{body}: {e.strerror or e}") from None
    if picked.returncode:
        print(f"{pr} from {remote}'s {up[:7]} in {wt}: {what}{tag} conflicts there. Resolve it in that "
              "worktree, then git cherry-pick --continue, and go on below")
        proof = [f"{EVIDENCE} not run (the patch conflicted on upstream: run its tests once it's resolved)"]
    else:
        # who prepared it, for upstream (#1329): a trailer on the pr/ commit only
        print(f"{pr} from {remote}'s {up[:7]} in {wt}, with {what}{tag}")
        print(f"{DRIVER_TRAILER}: {stamp_driver(wt)}")
        proof = evidence(root, sha, wt)
    if not scope:
        print("no Scope trailer: decide first whether it is for everybody (Scope: everybody) or a preference "
              "that stays a local patch (Scope: me), CONTRIBUTING.md section 1")
    if not has_test(root, sha):
        print(NO_TEST_SEND)
    print("\n".join(proof))
    # each directory's own suite (#1328): the kernel's check when the patch touches kernel/ (#1356:
    # the suite holds the committed bundle offline, but only kernel.py check rebuilds it and runs
    # its props), the mod's, and the OpenCode plugin's (it imports the mod's shared core)
    print("next (wb ran only the patch's own tests, above):" if proof[0].startswith(f"{EVIDENCE} `")
          else "next (none of this has run):")
    print(f"  cd {wt} && " + " && ".join(["python3 -m unittest", *suites(_touched(root, sha))]))
    if not repo:
        print(f"{remote} ({_shown_url(url)}) isn't on GitHub, and wb patch send sends only there: send it "
              "the way that project takes changes")
    else:
        try:  # the evidence in the body, under its Tests run (#1329): the driver fills in the rest
            text = body.read_text(encoding="utf-8", errors="replace") if body.exists() else ""
            body.write_text(with_evidence(text, proof), encoding="utf-8")
            empty = unfilled(text, template.read_text(encoding="utf-8", errors="replace")) \
                if template.is_file() else []
        except OSError as e:
            raise PatchError(f"{body}: {e.strerror or e}") from None
        print(f"  fill in {body} (" + ("a copy of .github/pull_request_template.md" if template.is_file()
                                       else "the pull request's body")
              + (f"; {'still ' if had else ''}unfilled: {', '.join(empty)}" if empty else "") + ")")
        print(f"  wb patch send {slug} --title {_quote(what.split(' ', 1)[-1])} --body-file {body}")
        print(gh_line(gh_state(root)))  # the user's yes is the mod's dialog (#1322: no line for it)
    print(f"once it merges, the next wb update drops the local patch ({what.split()[0]})")


ZIP_HINT = ("no GitHub account, or rather not? wb patch zip makes a .zip of the patch to email upstream "
            "yourself (it sends nothing)")
ZIP_README = """A patch to workbench, made by wb patch zip on {when} (UTC).

{count} commit(s), oldest first, a .patch file each:
{rows}

They apply to upstream's commit {base}.
To apply them, in a clone of workbench:
  git switch -c patch-{name} {base}
  git am <this folder>/*.patch

To send it upstream: email this .zip to {contact}, workbench's contact,
or send it any way you like. wb sent nothing.

The .patch files name each commit's author as git had them, in their From: lines
({authors}): edit them before sending if you'd rather not.
"""


def zip_out() -> Path:
    """Where wb patch zip writes: ~/Downloads when it exists, else $WB_HOME/patches/out/."""
    downloads = Path.home() / "Downloads"
    return downloads if downloads.is_dir() else store.home() / "patches" / "out"


def zip_patches(root, kind, commits=(), name=None) -> Path:
    """wb patch zip (#1291): ``commits`` (else every commit on PATCH_BRANCH its upstream lacks,
    what wb patch upstream would send) as one format-patch file each in a .zip, with README.txt
    (the subjects, the upstream commit they apply to, git am, UPSTREAM_CONTACT), for a user with
    no GitHub account to email upstream themselves. The owner, 2026-11-24: "a lot of people dont
    have a github account and dont want to bother". Local only: no fetch, no gh, nothing sent,
    so the mod's consent gate doesn't ask about it."""
    _need_clone(kind)
    if name is not None and not SLUG.fullmatch(name):
        raise PatchError(f"--name {name!r}: lowercase letters, digits and hyphens")
    ref = f"refs/heads/{PATCH_BRANCH}"
    if not _out(root, "rev-parse", "-q", "--verify", ref, check=False):
        raise PatchError(f"{root} has no branch {PATCH_BRANCH}: patches are commits on it "
                         f"(git -C {root} switch -c {PATCH_BRANCH} --track origin/main)")
    if line := track_upstream(root):
        print(line)
    up = _upstream(root, PATCH_BRANCH)
    if not up:
        raise PatchError(f"{PATCH_BRANCH} tracks no upstream: git -C {root} branch -u origin/main {PATCH_BRANCH}")
    mine = _commits(root, f"{up}..{ref}")  # no fetch: the upstream wb update last fetched
    if not mine:
        raise PatchError(f"no patches on {PATCH_BRANCH}: it is upstream's (wb patch list)")
    if commits:
        order = {sha: i for i, (sha, _) in enumerate(mine)}
        picked = set()
        for c in commits:
            sha = _out(root, "rev-parse", "-q", "--verify", f"{c}^{{commit}}", check=False)
            if not sha:
                raise PatchError(f"{c}: no such commit")
            if sha not in order:
                raise PatchError(f"{c} isn't one of {PATCH_BRANCH}'s patches (wb patch list)")
            picked.add(sha)
        mine = [row for row in mine if row[0] in picked]  # in local's order, as git am applies them
    base = _out(root, "merge-base", ref, up)
    authors = list(dict.fromkeys(_out(root, "log", "-1", "--format=%an <%ae>", sha) for sha, _ in mine))
    stamp = time.gmtime()
    stem = f"workbench-patch-{name or mine[-1][0][:7]}-{time.strftime('%Y%m%d', stamp)}"
    out = zip_out()
    out.mkdir(parents=True, exist_ok=True)
    readme = ZIP_README.format(
        when=time.strftime("%Y-%m-%d %H:%M", stamp), count=len(mine), base=base, name=name or mine[-1][0][:7],
        rows="\n".join(f"  {sha[:7]} {subject}" for sha, subject in mine), contact=UPSTREAM_CONTACT,
        authors=", ".join(authors))
    with tempfile.TemporaryDirectory() as made:
        for i, (sha, _) in enumerate(mine, 1):
            _git(root, *DIFF_PLAIN, "format-patch", "-q", "--no-signature", "-1", f"--start-number={i}",
                 "-o", made, sha)
        fd, part = tempfile.mkstemp(prefix=".wb-patch-", suffix=".part", dir=out)
        try:
            with os.fdopen(fd, "wb") as f, zipfile.ZipFile(f, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr(f"{stem}/README.txt", readme)
                for patch in sorted(Path(made).iterdir()):
                    z.write(patch, f"{stem}/{patch.name}")
            n, dest = 1, out / f"{stem}.zip"
            while dest.exists():  # a second zip the same day keeps the first
                n += 1
                dest = out / f"{stem}-{n}.zip"
            os.replace(part, dest)
        finally:
            Path(part).unlink(missing_ok=True)
    # the file and its counts, never an author or the address it names: nothing was sent
    console.say("patch", "wrote a .zip of patches: nothing sent", file=console.where(dest), patches=len(mine),
                base=base[:12])
    print(f"wrote {dest}: {len(mine)} patch(es) on upstream's {base[:7]}")
    print(f"email it to {UPSTREAM_CONTACT}, or send it any way you like; nothing was sent")
    print(f"the patch files name the commit author ({', '.join(authors)}); edit them before sending if "
          "you'd rather not")
    return dest


def body_path(slug) -> Path:
    return store.home() / "upstream" / f"{slug}.md"


def _quote(text) -> str:
    """``text`` as one shell word: in double quotes when that needs no escaping, else shlex's."""
    return f'"{text}"' if not re.search(r'["$`\\!]', text) else shlex.quote(text)


def _refuse_send(root, wt, pr, base, body_file) -> None:
    """Every refusal of wb patch send that needs no network, before any is asked (#1005). A
    `Scope: me` commit is none: the mod's dialog says it, one yes (#1322: --anyway was a second)."""
    if not (_out(root, "rev-parse", "-q", "--verify", f"refs/heads/{pr}", check=False) and wt.is_dir()
            and branch(wt) == pr):
        raise PatchError(f"no {pr} in {wt}: wb patch upstream <commit> --name {pr.removeprefix('pr/')} "
                         "prepares it")
    if _out(wt, "rev-parse", "-q", "--verify", "CHERRY_PICK_HEAD", check=False):
        raise PatchError(f"a cherry-pick is in progress in {wt}: resolve it, then git cherry-pick --continue")
    if dirty := _out(wt, "status", "--porcelain", "--untracked-files=normal").splitlines():
        raise PatchError(f"{wt} has uncommitted changes ({', '.join(d.strip() for d in dirty[:5])}): "
                         "commit them on the branch, or remove them")
    if not _out(wt, "log", "--format=%h", f"{base}..HEAD", "--"):
        raise PatchError(f"{pr} has no commits over {base.removeprefix('refs/remotes/')}: nothing to send")
    body = Path(body_file)
    try:
        text = body.read_bytes()
    except OSError as e:
        raise PatchError(f"--body-file {body}: {e.strerror or e}") from None
    template = wt / ".github/pull_request_template.md"
    if not text.strip():
        raise PatchError(f"--body-file {body} is empty: fill it in from {template}")
    # the evidence wb patch upstream wrote in is no filling-in (#1329)
    if template.is_file() and _bare(text.decode("utf-8", "replace")) == _bare(
            template.read_text(encoding="utf-8", errors="replace")):
        raise PatchError(f"--body-file {body} is the template as it came: fill in every section first")


SEND_OK = "send-ok.json"  # $WB_HOME/send-ok.json: the mod's dialog approved this one send
SEND_OK_SECS = 120  # the dialog's yes is for the call it let through, run at once


def _approved(slug, title, body_file, draft, anyway) -> bool:
    """Whether the mod's dialog approved exactly this send just now. Under Claude Code (its Bash
    sets CLAUDECODE=1) the dialog is the user's yes; with the mod missing, disabled or its hooks
    failing to load, nothing asked them, and Claude's Bash ran the fork, push and pull request
    regardless (#1005, 2026-11-22). The gate writes $WB_HOME/send-ok.json on "Send it": the
    slug, title, body file and its text, the flags and when. One send consumes it, matching or
    not: renamed away first, so two sends can't both read it."""
    ok = store.take_approval(SEND_OK, SEND_OK_SECS)
    if ok is None:
        console.detail("patch", "send approval: none, or one too old", slug=slug)
        return False
    try:
        text = Path(body_file).read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError) as e:
        console.detail("patch", "send approval: the body file can't be read", slug=slug, err=console.err(e))
        return False
    same = (ok.get("slug"), ok.get("title"), ok.get("body_file"), ok.get("body"),
            bool(ok.get("draft")), bool(ok.get("anyway"))) == (
        slug, title, os.path.abspath(body_file), text, draft, anyway)
    console.detail("patch", "send approval: " + ("it names this send" if same else "it names another send"), slug=slug)
    return same


def _json(text):
    try:
        return json.loads(text or "null")
    except ValueError:
        return None


def _fork_of(repo, login, said) -> str:
    """The user's fork of ``repo``, owner/name. gh repo fork names it only when it was there
    already ("<owner/name> already exists"; nothing for a new one without a terminal), and a
    fork the user renamed, or one GitHub named <name>-1 beside an unrelated repository of
    theirs, isn't <login>/<name>: wb retried for 30 s, or pushed into that other repository
    (#1005, 2026-11-22). So it asks GitHub which it is; PatchError when it can't tell."""
    if m := re.search(r"([\w.-]+/[\w.-]+) already exists", said):
        return m.group(1)
    guess = f"{login}/{repo.split('/', 1)[1]}"
    r = _gh("api", f"repos/{guess}", timeout=GH_SECS)
    info = _json(r.stdout) if not r.returncode else None
    if isinstance(info, dict):
        if str((info.get("parent") or {}).get("full_name", "")).lower() == repo.lower():
            return str(info.get("full_name") or guess)
    elif not re.search(r"\b404\b|not found", r.stderr or r.stdout or "", re.I):
        raise PatchError(f"gh api repos/{guess}: {scrub(r.stderr or r.stdout) or f'exit {r.returncode}'}")
    r = _gh("api", f"repos/{repo}/forks?sort=newest&per_page=100", timeout=GH_SECS)
    rows = _json(r.stdout) if not r.returncode else None
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and str((row.get("owner") or {}).get("login", "")).lower() == login.lower():
            return str(row.get("full_name"))
    if isinstance(info, dict):  # never a push into a repository that isn't the fork
        raise PatchError(f"{guess} isn't a fork of {repo}, and GitHub lists no fork of {login}'s")
    return guess  # not listed yet: a new fork appears asynchronously, and the push waits for it


def send(root, kind, slug, title, body_file, draft=False, anyway=False, approved=False) -> None:
    """The turnkey send of a branch wb patch upstream prepared: the refusals first, then gh's
    state, then a fork (unless the user owns upstream), the push and the pull request. It is
    the command the mod's consent gate asks the user about (under Claude Code it refuses what
    the gate didn't approve: `_approved`), and outside Claude Code the user typing it is the
    consent: nothing else in wb forks, pushes or opens anything (#1005)."""
    _need_clone(kind)
    if not SLUG.fullmatch(slug):
        raise PatchError(f"{slug!r}: a slug is lowercase letters, digits and hyphens")
    if not title.strip():
        raise PatchError("--title is empty")
    pr, wt = f"pr/{slug}", store.home() / "upstream" / slug
    remote, target = _tracked(root)
    base = f"refs/remotes/{remote}/{target}"
    _refuse_send(root, wt, pr, base, body_file)
    template = wt / ".github/pull_request_template.md"
    if template.is_file() and (empty := unfilled(Path(body_file).read_text(encoding="utf-8", errors="replace"),
                                                 template.read_text(encoding="utf-8", errors="replace"))):
        print(f"note: the body leaves {', '.join(empty)} unfilled")  # a print, never a refusal (#1329)
    url = _out(root, "config", "--get", f"remote.{remote}.url", check=False)
    repo = _owner_repo(url)
    if not repo:
        raise PatchError(f"{remote} ({_shown_url(url)}) isn't on GitHub: wb patch send sends only there")
    st = gh_state(root)
    if st["state"] != "ready":
        console.say("patch", "send refused: gh isn't ready, nothing was sent", branch=pr, repo=repo, gh=st["state"])
        # no gh, or no login: the zip is the way without GitHub (#1291)
        raise PatchError("gh can't send it yet, nothing was sent:\n" + gh_line(st)
                         + (f"\n{ZIP_HINT}" if st["state"] in ("missing", "logged-out") else ""))
    _workflow_scope(st, pr, _out(wt, "diff", "--name-only", f"{base}...HEAD", "--", ".github/workflows/"))
    # Posting to GitHub (upstream.py, the owner, 2026-11-27): a model's send in daily mode goes
    # into the outbox, never a dialog mid-work; in never mode it stays a local patch; in auto it
    # goes. ``approved``: the outbox's own send of it, on the user's yes (upstream.send)
    if store.under_model() and not approved and store.caller_kind() != "agent":
        from . import upstream
        m = upstream.effective_mode()  # Asking first's `github` read in (#1720)
        if m == "never":
            console.say("patch", "send refused: Posting to GitHub is Never, nothing was sent", branch=pr, repo=repo,
                        by=ran_by())
            raise PatchError(f"not sent: Posting to GitHub is Never (the user's Settings), so pr/{slug} stays "
                             "a branch here; tell the user it is ready (wb patch list)")
        if m == "daily":
            row = upstream.add("pr", repo, body_file, title=title, slug=slug, draft=draft, anyway=anyway)
            print(upstream.queued_line(row))
            return
        approved = m == "auto"  # auto: no one asked, by the user's own choice; ask: the dialog's yes
    # an OpenCode driver's shell too (#1309), and an agent's (#1310): store.under_model. Each
    # sent with no one asked
    if store.under_model() and not approved and not _approved(slug, title, body_file, draft, anyway):
        again = " ".join(["wb patch send", slug, "--title", _quote(title), "--body-file",
                          shlex.quote(os.path.abspath(body_file)), *(["--draft"] if draft else []),
                          *(["--anyway"] if anyway else [])])
        console.say("patch", "send refused: a model's call with no yes of the user's for this send, nothing was sent",
                    branch=pr, repo=repo, by=ran_by())
        if store.caller_kind() == "agent":  # its reviewer or the user decides (#1310)
            raise PatchError("in an agent's shell wb patch send goes only on the user's yes in the driver's "
                             "dialog, and the user approved none for this send, so nothing was sent. Ask "
                             "the reviewer (ask_reviewer); or the user runs it in a terminal of their own: "
                             f"{again}")
        if store.caller_kind() == "opencode":  # its terminal pane is the user's (PANE_OR_TERMINAL)
            raise PatchError("in OpenCode wb patch send goes only through the workbench plugin's form, "
                             "and the user approved none for this send, so nothing was sent (the plugin's "
                             "workbench_patch_send tool asks them; is the plugin installed and loaded?). Or the "
                             f"user runs it {PANE_OR_TERMINAL}: {again}")
        if store.caller_kind() == "agy":
            raise PatchError("in Antigravity CLI wb patch send goes only through the workbench plugin's "
                             "prompt, and the user approved none for this send, so nothing was sent "
                             "(the plugin's mcp_workbench_wb_patch_send tool asks them; is the plugin "
                             "installed and loaded?). Or the user runs it in a terminal of their own: "
                             f"{again}")
        if store.caller_kind() == "other":  # a driver wb has no dialog in (2026-12-03, the any-driver audit)
            raise PatchError("from a model's shell wb patch send goes only on the user's yes, and no dialog "
                             "asks for it here, so nothing was sent: the user runs it in a terminal of their "
                             f"own: {again}")
        raise PatchError("in Claude Code wb patch send goes only through the workbench mod's dialog, and "
                         "the user approved none for this send, so nothing was sent (is the mod installed "
                         "and loaded? wb doctor says). Or the user runs it in a terminal of their own, "
                         f"outside Claude Code: {again}")
    note_install(root)
    # an agent's send got here only on the dialog's yes (_approved, #1310): open_pr's own agent
    # refusal is for the outbox's sends, which never take one
    sha = _out(root, "rev-parse", f"refs/heads/{pr}")
    link = open_pr(root, repo, target, pr, sha, title, body_file, draft,
                   remote=remote, st=st, cwd=wt, rerun=f"wb patch send {slug}", agent_ok=True, ask_push=False,
                   branch_guard=False)
    if link:
        note_sent(root, slug, repo, link, pushed=sha)
    print("once it merges, the next wb update drops the local patch")


def _workflow_scope(st, what, workflows: str) -> None:
    """GitHub refuses a push that changes .github/workflows/ over https unless the token has the
    workflow scope (#1005): refused here, before anything is sent. ``workflows``: the files under
    it that the change touches, as the caller's git found them (a failed git raises there)."""
    if workflows and st["protocol"] == "https" and "workflow" not in st["scopes"]:
        console.say("patch", "send refused: the change touches .github/workflows/ and gh's login lacks the "
                    "workflow scope, nothing was sent", branch=what)
        raise PatchError(f"{what} changes .github/workflows/, and GitHub refuses that push over https without "
                         "the token's workflow scope, so nothing was sent: "
                         + _user_runs("gh auth refresh -h github.com -s workflow", sep=" "))


def github_remote(root) -> tuple[str, str | None, str]:
    """(remote, owner/name or None off GitHub, its URL) of a clone that isn't workbench's: its
    `upstream` remote when it has one (a fork's clone names the original so), else `origin`.
    wb upstream track records the clone by it, and open_pr checks it again at the send."""
    for remote in ("upstream", "origin"):
        if url := _out(root, "config", "--get", f"remote.{remote}.url", check=False):
            return remote, _owner_repo(url), url
    return "origin", None, ""


def branch_refusal(root, remote, branch, base, sha) -> str:
    """Why ``branch`` can't carry a pull request from a tracked clone into ``base``, or ''. The push
    goes to upstream itself when the login may push there, so a branch named as upstream's base or
    HEAD branch, or as one the remote already has at another commit, would move that branch with
    nobody's review (the 2026-12-02 review: `--branch main` fast-forwarded upstream's main); and
    `local` holds every fix, not the one approved. The remote's own copy at ``sha`` is a rerun's."""
    head = _out(root, "symbolic-ref", "-q", "--short", f"refs/remotes/{remote}/HEAD", check=False)
    there = _out(root, "rev-parse", "-q", "--verify", f"refs/remotes/{remote}/{branch}^{{commit}}", check=False)
    if branch == "local":
        why = "branch local holds every fix, not one pull request's"
    elif branch == base or head == f"{remote}/{branch}" or there and there != sha:
        why = f"{remote} has a {branch} of its own, which a push there would move unreviewed"
    else:
        return ""
    return (f"{why}; build a branch of the pull request's own, e.g. pr/<slug> from {remote}/{base} with the "
            "fix cherry-picked, and post that")


def open_pr(root, repo, base, branch, sha, title, body_file, draft=False, *, remote=None, st=None, cwd=None,
            rerun="", agent_ok=False, ask_push=True, branch_guard=True) -> str:
    """The fork (none when the user can push to ``repo``), the push of ``sha`` to ``branch`` there
    and the pull request into ``base`` on ``repo``: wb patch send's tail, and the outbox's send of a
    pull request from a clone wb upstream tracks (upstream.py, 2026-12-02: fixes to the skills and
    MCP servers a driver uses). Refuses, before any network, an agent's call (unless ``agent_ok``:
    wb patch send's own rule, #1310), a branch whose tip is no longer ``sha`` (the user approved
    that change, not what the branch holds now) and a remote that no longer names ``repo``; then
    gh's state, unless ``st`` is it already. ``ask_push``: GitHub is asked whether the login may
    push to ``repo`` (wb patch send forks unless the login owns it). ``branch_guard``: a branch
    branch_refusal() names is refused (wb patch send's own pr/<slug> needs none). Every message
    passes scrub().
    The pull request's URL, '' when gh printed none."""
    if store.caller_kind() == "agent" and not agent_ok:
        raise PatchError("an agent posts nothing upstream: ask the reviewer (ask_reviewer)")
    tip = _out(root, "rev-parse", "-q", "--verify", f"refs/heads/{branch}^{{commit}}", check=False)
    if not tip:
        raise PatchError(f"no branch {branch} in {root}, so nothing was sent")
    if tip != sha:
        raise PatchError(f"{branch} moved since it was queued ({sha[:7]} -> {tip[:7]}): the user approved "
                         f"{sha[:7]}, so nothing was sent; post the branch again (wb upstream post pr)")
    remote = remote or github_remote(root)[0]
    url = _out(root, "config", "--get", f"remote.{remote}.url", check=False)
    if str(_owner_repo(url)).lower() != repo.lower():
        raise PatchError(f"{remote} ({_shown_url(url)}) no longer names {repo}, so nothing was sent")
    if branch_guard and (why := branch_refusal(root, remote, branch, base, sha)):
        raise PatchError(f"nothing was sent: {why}")
    cwd = cwd or root
    if st is None:
        st = gh_state(root)
        if st["state"] != "ready":
            raise PatchError("gh can't send it yet, nothing was sent:\n" + gh_line(st))
        # against upstream's base when it is fetched, else every commit the remote has none of: a
        # failed check skipped silently let GitHub refuse only after the fork (the 2026-12-02 review)
        up = f"refs/remotes/{remote}/{base}"
        span = [f"{up}...{sha}"] if _out(root, "rev-parse", "-q", "--verify", up, check=False) else []
        _workflow_scope(st, branch, _out(root, "diff", "--name-only", *span, "--", ".github/workflows/") if span
                        else _out(root, "log", "--format=", "--name-only", sha, "--not", f"--remotes={remote}",
                                  "--", ".github/workflows/"))
    login, protocol = st["login"], st["protocol"]
    owner = repo.split("/", 1)[0]
    done = []

    def failed(step, err, e=None, raw=None):
        """The PatchError of a step that stopped the send, and its line in the log: the step, what
        was done before it, and why. ``err``: what the child said, or str(e) of the exception ``e``;
        ``raw``: the child's stderr as it came, where ``err`` is no longer that."""
        said = f"; done already: {', '.join(done)}" if done else "; nothing was sent"
        if isinstance(e, (subprocess.TimeoutExpired, subprocess.CalledProcessError)):
            # str() of a timed-out child is its whole argv, for gh pr create the pull request's
            # title: it went into this error, so to the caller's stderr, the outbox row's `error`,
            # its `last try` and, through upstream.send, the log at normal (the review of
            # 2026-12-06). How it ended and which program, never the argv
            err = console.err(e)
        why = (console.err(e) if e is not None else child_said(raw if raw is not None else err)) or "no message"
        console.say("patch", "send failed", step=step, repo=repo, branch=branch, done="; ".join(done) or "nothing",
                    err=why)
        out = PatchError(f"{step} failed: {scrub(err) or 'no message'}{said}" +
                         (f" ({rerun} again goes on from there)" if done and rerun else ""))
        out.said = f"{step} failed: {why}"  # the outbox's own line of the log says this, never str() of it
        return out
    if login and login.lower() == owner.lower() or ask_push and _can_push(repo):
        dest, where = remote, repo  # the user's own repository, or one they may push to: no fork
    else:
        try:
            r = _gh("repo", "fork", repo, "--clone=false", "--remote=false", cwd=cwd)  # --remote renames origin
        except (OSError, subprocess.TimeoutExpired) as e:
            raise failed("gh repo fork", str(e), e) from None
        if r.returncode:
            raise failed("gh repo fork", r.stderr or r.stdout)
        done.append(f"forked {repo}")
        try:
            where = _fork_of(repo, login, f"{r.stderr}\n{r.stdout}")
        except (OSError, subprocess.TimeoutExpired, PatchError) as e:
            raise failed("finding the fork", str(e), e) from None
        done[-1] = f"forked {repo} to {where}"
        console.say("patch", "forked on GitHub", repo=repo, url=f"github.com/{where}")
        dest = f"git@github.com:{where}.git" if protocol == "ssh" else f"https://github.com/{where}.git"
    for wait in (*PUSH_WAITS, None):
        try:
            r = _git(root, "push", "-q", "--", dest, f"{sha}:refs/heads/{branch}", check=False,
                     env=_net_env(root), timeout=NET_SECS)
        except gitops.GitError as e:  # no answer in NET_SECS: still a failed step, said as one
            raise failed(f"git push to {where}", str(e), e) from None
        err = scrub(r.stderr or r.stdout)
        # only a fork not there yet is waited for: a refused login or a rejected push fails now
        if not r.returncode or wait is None or dest == remote or not re.search(
                r"not found|does not exist|does not appear to be a git repository", err, re.I):
            break
        console.detail("patch", "the push found no repository yet: waiting for the new fork", repo=where, wait=wait)
        time.sleep(wait)
    if r.returncode:
        if protocol == "https":
            err += ("; if git has no login for github.com over https: " + _setup_git("the user runs", " ")
                    + _setup_git_tail())
        raise failed(f"git push to {where}", err, raw=r.stderr or r.stdout)
    done.append(f"pushed {branch} to {where}")
    console.say("patch", "pushed to GitHub", repo=where, branch=branch, sha=sha[:12], url=f"github.com/{where}",
                forked_from=repo if where != repo else None)
    print(f"pushed {branch} to {where}" + (f" (forked from {repo})" if where != repo else ""))
    args = ["pr", "create", "-R", repo, "--base", base, "--head", f"{where.split('/')[0]}:{branch}",
            "--title", title, "--body-file", os.path.abspath(body_file)] + (["--draft"] if draft else [])
    try:
        r = _gh(*args, cwd=cwd)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise failed("gh pr create", str(e), e) from None
    links = re.findall(r"https://github\.com/\S+/pull/\d+", f"{r.stdout}\n{r.stderr}")
    if r.returncode and links and "already exists" in f"{r.stdout}{r.stderr}":
        # opened by an earlier send whose answer was lost (a timeout): a rerun was promised to
        # go on from there, and failed on it forever (#1005, 2026-11-22)
        console.say("patch", "pull request open already", repo=repo, base=base, head=branch, url=url_said(links[-1]))
        print(f"opened {links[-1]} (already open)")
    elif r.returncode:
        raise failed("gh pr create", r.stderr or r.stdout)
    else:
        # its repository and its URL's host and path: never the title, never the body
        console.say("patch", "pull request opened", repo=repo, base=base, head=branch,
                    url=url_said(links[-1]) if links else None, draft="yes" if draft else None)
        print(f"opened {links[-1] if links else scrub(r.stdout) or 'the pull request'}"
              + (" (a draft)" if draft else ""))
    return links[-1] if links else ""


def url_said(url) -> str | None:
    """A URL as a log line names what a send made: its host and path, without the scheme, a
    user:password@, a query or a fragment. None for what isn't one."""
    m = re.match(r"\w+://(?:[^@/\s]*@)?([^\s?#]+)", url if isinstance(url, str) else "")
    return m.group(1) if m else None


def _can_push(repo) -> bool:
    """Whether gh's login may push to ``repo`` (a collaborator, an org's member): a pull request
    from a branch there, no fork (2026-12-02). False when GitHub can't say: a fork then, as before."""
    try:
        r = _gh("api", f"repos/{repo}", timeout=GH_SECS)
    except (OSError, subprocess.TimeoutExpired):  # said in the log by _gh
        return False
    info = _json(r.stdout) if not r.returncode else None
    may = isinstance(info, dict) and (info.get("permissions") or {}).get("push") is True
    if r.returncode:  # GitHub didn't say: the send forks, where the login might have pushed
        console.say("patch", "GitHub didn't say whether the login may push: a fork instead", repo=repo,
                    exit=r.returncode, err=child_said(r.stderr) or None)
    else:
        console.detail("patch", "whether the login may push", repo=repo, may="yes" if may else "no")
    return may


def note_sent(root, slug, repo, url, pushed=None) -> None:
    """patches.json's `sent` row for pr/<slug>'s pull request: its repository, number and URL,
    and the ident of the local commit it carries, which wb update drops once it merged (a
    squashed, reworded or edited merge left the patch to conflict or double up: #1005,
    2026-11-22). The ident is wb patch upstream's `prepared` row; a branch prepared before it
    kept one, the first commit pr/<slug> got after its cut. ``pushed``: the commit this send
    pushed, which retire_sent counts as carried (`_carried`, #1783)."""
    number = int(url.rsplit("/", 1)[-1])
    with _noting() as noted:
        ident = (noted.get("prepared") or {}).get(slug) if isinstance(noted.get("prepared"), dict) else None
        if _ident_row(ident) is None:
            log = _out(root, "log", "-g", "--format=%H", f"refs/heads/pr/{slug}", "--", check=False).splitlines()
            first = _out(root, "rev-list", "--reverse", f"{log[-1]}..refs/heads/pr/{slug}", check=False).split() if log else []
            ident = _ident(root, first[0]) if first else None
        if ident is not None:
            _table(noted, "sent")[slug] = {"repo": repo, "pr": number, "url": url,
                                           **{k: ident[k] for k in ("author", "email", "date", "subject")},
                                           **{k: ident[k] for k in ("local", "patch_id") if isinstance(ident.get(k), str)},
                                           **({"pushed": pushed} if pushed else {})}
    console.detail("patch", "noted the sent pull request" if ident is not None else
                   "the sent pull request isn't noted: no commit of the branch's own to tell it by",
                   slug=slug, repo=repo, pr=number)


# --- what became of a sent pull request (#1005, 2026-11-22) -------------------------------------
class Settled(NamedTuple):
    skip: set      # the local commits whose pull request merged: rebase_patches leaves them out
    lines: list    # said at once: GitHub not asked
    dropped: list  # said once the branch moved: "your pull request #<n> merged: dropped …"
    closed: list   # (slug, number, subject, ident row): closed unmerged, said by `closed_lines`


def _pr_state(repo, number, up, root) -> tuple[str | None, str, str | None]:
    """gh pr view's state of ``repo``'s pull request ``number``: MERGED, CLOSED, OPEN, PENDING (merged,
    but its merge commit isn't in the fetched upstream ``up`` yet: dropping the patch then left the
    user without the fix until the next fetch), or None with why GitHub wasn't asked, scrubbed; and
    the pull request's head commit (gh's headRefOid), what it carried, when gh names one."""
    if shutil.which("gh") is None:
        return None, "gh isn't installed", None
    try:
        r = _gh("pr", "view", str(number), "-R", repo, "--json", "state,mergeCommit,headRefOid", timeout=GH_SECS)
    except subprocess.TimeoutExpired:
        return None, f"no answer in {GH_SECS}s", None
    except OSError as e:
        return None, scrub(str(e))[:120], None
    info = _json(r.stdout) if not r.returncode else None
    state = info.get("state") if isinstance(info, dict) else None
    if state not in ("MERGED", "CLOSED", "OPEN"):
        return None, (scrub(r.stderr or r.stdout) or f"exit {r.returncode}")[:120], None
    head = info.get("headRefOid")
    head = head if isinstance(head, str) and re.fullmatch(r"[0-9a-f]{40,64}", head) else None
    merge = info.get("mergeCommit")
    oid = merge.get("oid") if isinstance(merge, dict) else None
    if state == "MERGED" and isinstance(oid, str) and oid and not (up and _git(
            root, "merge-base", "--is-ancestor", oid, up, check=False).returncode == 0):
        return "PENDING", "", head
    return state, "", head


def settle_sent(root) -> Settled:
    """wb update, on PATCH_BRANCH, before the rebase (never --check: the mod runs that on a timer,
    and it never asks GitHub): each pull request wb patch send opened, asked of gh once,
    GH_SECS at most. Merged: its local commit (by ident; the one picked, `_as_sent`, or one whose
    change the merge holds, `_holds`) goes in ``skip``, and the row is marked
    merged so a later run needn't ask again; `retire_sent` removes it once the commit is gone.
    Closed: said once, after the move (`closed_lines`). Open: nothing. Not asked: one line, the
    patch kept."""
    sent = store.read_json(noted_path(), {})
    sent = sent.get("sent") if isinstance(sent, dict) else None
    if not isinstance(sent, dict) or not sent:
        return Settled(set(), [], [], [])
    up = _upstream(root)
    mine = _sha_rows(root, f"{up}..HEAD") if up else []
    skip, lines, dropped, closed, marks = set(), [], [], [], {}
    for slug, row in sent.items():
        ident = _ident_row(row) if isinstance(row, dict) else None
        if ident is None or not isinstance(row.get("pr"), int) or not isinstance(row.get("repo"), str):
            continue
        n, subject = row["pr"], row["subject"]
        sha, head = next((s for s, r in mine if r == ident), None), row.get("head")
        if not row.get("merged"):
            state, why, head = _pr_state(row["repo"], n, up, root)
            console.detail("patch", "a sent pull request's state", repo=row["repo"], pr=n, state=state or "not asked")
            if state is None:
                console.say("patch", "couldn't ask GitHub about a sent pull request: kept the local patch",
                            repo=row["repo"], pr=n, why=console.foreign(why, 120))
                lines.append(f"couldn't ask GitHub about pull request #{n} ({why}): kept the local patch")
                continue
            if state in ("OPEN", "PENDING"):
                if row.get("closed_said"):  # reopened: a later close is said again
                    marks[slug] = {"closed_said": False}
                continue
            if state == "CLOSED":
                if not sha:  # no local patch left to keep: nothing to say, nothing to watch
                    marks[slug] = None
                elif not row.get("closed_said"):
                    closed.append((slug, n, subject, ident))
                continue
            marks[slug] = {"merged": True, **({"head": head} if head else {})}  # retire_sent's measure
        if sha and not _as_sent(root, sha, row) and not any(
                _holds(root, sha, x) for x in (f"refs/heads/pr/{slug}", row.get("pushed"), head, up)):
            # author, date and subject alone prove nothing: an amend after the merge (a review fix
            # with --amend --no-edit) keeps all three, and the drop took what it added (#1788,
            # Astra's review, 2026-12-04): kept, and the rebase replays it; what upstream has
            # already merges away, the new part stays a patch, and only a real conflict stops it
            if not row.get("kept_said"):
                console.say("patch", "a sent pull request merged, but its local patch holds changes it didn't "
                            "carry: kept", repo=row["repo"], pr=n, patch=sha[:12])
                lines.append(f"your pull request #{n} merged, but the local patch {subject} holds changes it "
                             "didn't carry (amended since?): kept it; wb patch list shows it")
                marks[slug] = {**(marks.get(slug) or {}), "kept_said": True}
        elif sha:
            skip.add(sha)
            console.say("patch", "a sent pull request merged: its local patch leaves the rebase", repo=row["repo"],
                        pr=n, patch=sha[:12])
            dropped.append(f"your pull request #{n} merged: dropped the local patch {subject}")
    if marks:
        with _noting() as noted:
            table = _table(noted, "sent")
            for slug, change in marks.items():
                if change is None:
                    table.pop(slug, None)
                elif isinstance(table.get(slug), dict):
                    table[slug].update(change)
    return Settled(skip, lines, dropped, closed)


def _as_sent(root, sha, row) -> bool:
    """Whether local commit ``sha`` is still the one wb patch upstream picked for the sent pull
    request (its `sent` ``row``'s `local` sha, or the same `patch_id`): an amend that changes what
    it does moves both. A send whose cherry-pick needed a conflict resolved carries a hunk of its
    own, which neither pr/<slug>, the pushed commit, gh's head nor upstream holds as the local
    patch has it, so _holds alone kept it after the merge and every wb update then refused on its
    conflict (#1788's second review, 2026-12-04)."""
    if sha == row.get("local"):
        return True
    pid = row.get("patch_id")
    return isinstance(pid, str) and bool(pid) and _patch_id(root, sha) == pid


def _holds(root, sha, x) -> bool:
    """Whether commit ``x`` holds local commit ``sha``'s change: every path ``sha`` changed reads in
    ``x`` as at ``sha``, or its diff reverse-applies to ``x``'s tree (its hunks' new lines are there,
    beside other changes); ``x`` missing (None, or a commit this clone hasn't got) holds nothing."""
    if not isinstance(x, str) or not x or _git(root, "cat-file", "-e", f"{x}^{{commit}}", check=False).returncode:
        return False
    paths = _names(root, "diff", f"{sha}^", sha)
    if not paths:  # an empty commit: nothing in it to lose
        return True
    if _git(root, "--literal-pathspecs", "diff", "--quiet", "--no-ext-diff", "--no-textconv", "--no-renames",
            x, sha, "--", *sorted(paths), check=False).returncode == 0:
        return True
    with tempfile.TemporaryDirectory() as scratch:
        patch, env = os.path.join(scratch, "patch"), {"GIT_INDEX_FILE": os.path.join(scratch, "index")}
        Path(patch).write_bytes(_git(root, *DIFF_PLAIN, "diff", "--binary", "--no-ext-diff", "--no-textconv",
                                     "--no-renames", f"{sha}^", sha, "--").stdout)
        _git(root, "read-tree", x, env=env)
        return _git(root, "apply", "--cached", "--reverse", "--check", patch, env=env, check=False).returncode == 0


def closed_lines(root, settled) -> list[str]:
    """wb update's end: each pull request closed unmerged, said once (`closed_said`), naming its
    patch's sha as it is now: the one settle_sent saw was gone after the rebase, and wb patch
    check refused it (#1005, 2026-11-22)."""
    up = _upstream(root)
    mine = _sha_rows(root, f"{up}..HEAD") if up and settled.closed else []
    lines, said = [], []
    for slug, n, subject, ident in settled.closed:
        sha = next((s for s, r in mine if r == ident), None)
        if sha:
            console.say("patch", "a sent pull request was closed without merging: kept the local patch", pr=n,
                        patch=sha[:12])
            lines.append(f"your pull request #{n} was closed without merging: kept the local patch {subject} "
                         f"(wb patch check {_out(root, 'rev-parse', '--short', sha)} tells whether upstream "
                         "fixed it another way)")
            said.append(slug)
    if said:
        with _noting() as noted:
            table = _table(noted, "sent")
            for slug in said:
                if isinstance(table.get(slug), dict):
                    table[slug]["closed_said"] = True
    return lines


def retire_sent(root) -> list[str]:
    """wb update's end: each merged pull request (`settle_sent` marked it) whose local commit is
    gone from PATCH_BRANCH forgotten, its pr/<slug> retired as retire_landed does. Only after the
    branch moved: a run that died before (another patch's conflict) left the row to drop the
    commit next time, where forgetting it first would have left it to conflict for good.
    A pr/<slug> with commits the merged pull request didn't carry (a review fix committed but not
    pushed, its send waiting in the outbox, or one added after the merge) is kept, its worktree
    too, and said: branch -D took them with its reflog, in no ref anymore (#1783, 2026-12-04)."""
    sent = store.read_json(noted_path(), {})
    sent = sent.get("sent") if isinstance(sent, dict) else None
    if not isinstance(sent, dict):
        return []
    up = _upstream(root, PATCH_BRANCH)
    mine = {r for _, r in _sha_rows(root, f"{up}..refs/heads/{PATCH_BRANCH}")} if up else set()
    remote, target = _tracked(root)
    tracked = f"refs/remotes/{remote}/{target}"
    held_here, lines = dict(held(root)), []
    for slug, row in list(sent.items()):
        if not (isinstance(row, dict) and row.get("merged")) or _ident_row(row) in mine:
            continue
        if slug not in held_here:
            body_path(slug).unlink(missing_ok=True)
            _forget(slug)
            console.detail("patch", "a merged pull request forgotten: its branch was gone already", slug=slug,
                           pr=row.get("pr"))
            continue
        why, wt = f"pull request #{row.get('pr')} merged", held_here[slug]
        carried = _landed_pr(root, slug, tracked) or _carried(root, slug, row, remote)
        if carried:
            lines.append(_retire(root, slug, wt, why))
        elif carried is None:  # its head not fetched: the row kept, asked again at the next wb update
            console.say("patch", "a merged pull request's head couldn't be fetched to check its branch against: "
                        "kept for now", branch=f"pr/{slug}", pr=row.get("pr"), remote=remote)
            lines.append(f"{why}; couldn't fetch its head from {remote} to check pr/{slug} against it, "
                         "so it is kept for now")
        else:
            with _noting() as noted:  # said once; retire_landed takes the branch once it lands
                _table(noted, "sent").pop(slug, None)
            console.say("patch", "a merged pull request's branch holds commits it didn't carry: kept",
                        branch=f"pr/{slug}", pr=row.get("pr"))
            lines.append(f"{why}; pr/{slug} has commits it didn't carry, so it is kept"
                         + (f", with {wt}" if wt and wt.is_dir() else ""))
    return lines


def doctor_lines(root, kind) -> list[str]:
    """wb doctor's install line, its local patches, and gh's state (#1005). Local git only: gh,
    which asks GitHub, only when there are patches or a branch prepared for upstream."""
    b = branch(root) or "a detached HEAD"
    if kind == "marketplace":
        lines = [f"ok  install: marketplace at {root}"]
        found = local_changes(root)
        if found:
            lines.append(f"--  local patches: the marketplace clone has {found.say()}, which Claude Code's "
                         "update re-clones away: wb patch init keeps them")
        patched = bool(found)
    else:
        noted = store.read_json(store.home() / "patches.json", {}) or {}
        own = b == PATCH_BRANCH or (isinstance(noted, dict) and bool(noted.get("source"))
                                    and Path(str(noted["source"])).resolve() == Path(root).resolve())
        lines = [f"ok  install: your own clone at {root}, branch {b} (wb patch init)" if own
                 else f"ok  install: developer clone at {root}, branch {b}"]
        rows = _patches(root) if b == PATCH_BRANCH and _upstream(root) else []
        if b == PATCH_BRANCH and (fix := no_upstream(root)):  # its patches unseen, wb update failing (#1327)
            lines.append(f"--  local patches: {fix} (wb update sets it)")
        if rows:
            lines.append(f"--  local patches: {len(rows)} ("
                         + ", ".join(scope or "no Scope" for _, _, scope in rows) + ")")
        patched = bool(rows)
    # a branch that landed upstream sends nothing more: doctor asked GitHub on every run for
    # one, up to 20 s offline, until wb update cleared them (#1005, 2026-11-22)
    up = f"refs/remotes/{'/'.join(_tracked(root))}" if kind == "clone" else None
    if patched or any(not _landed_pr(root, slug, up) for slug, _ in held(root)):
        st = gh_state(root)
        lines.append(("ok  " if st["state"] == "ready" else "--  ") + gh_line(st).replace("\n", "\n    "))
    return lines


def held(root) -> list[tuple[str, Path | None]]:
    """wb patch upstream's branches: (slug, its worktree or None), only a pr/<slug> whose worktree
    is $WB_HOME/upstream/<slug> or whose body file is there; a developer's own pr/ branches
    aren't wb's to touch."""
    trees, home, out = _worktrees(root), (store.home() / "upstream").resolve(), []
    for pr in _out(root, "for-each-ref", "--format=%(refname:short)", "refs/heads/pr/").splitlines():
        slug, wt = pr.removeprefix("pr/"), trees.get(pr)
        if (wt and Path(wt).resolve() == home / slug) or body_path(slug).exists():
            out.append((slug, Path(wt) if wt else None))
    return out


def _worktrees(root) -> dict:
    """{branch: worktree path} of root's worktrees."""
    trees = {}
    for block in _out(root, "worktree", "list", "--porcelain").split("\n\n"):
        fields = dict(line.split(" ", 1) for line in block.splitlines() if " " in line)
        if fields.get("branch", "").startswith("refs/heads/"):
            trees[fields["branch"].removeprefix("refs/heads/")] = fields.get("worktree")
    return trees


def _landed_pr(root, slug, up) -> bool:
    """Whether every commit pr/<slug> added since wb patch upstream cut it is upstream's (``up``):
    merged as it was, cherry-picked or rebased cleanly (the same patch id, `git cherry`), or its
    contents there however they got there (squashed, a conflict resolved): every path the
    branch changed reads in ``up`` as at its tip. Author, date and subject alone prove nothing:
    an amend keeps all three, and a review fix amended after the merge was taken as landed and
    its branch deleted with it (#1788, 2026-12-04). The cut is the branch's first reflog entry;
    with no reflog, or nothing committed yet (a cherry-pick still in conflict), it hasn't landed."""
    pr = f"refs/heads/pr/{slug}"
    if not up or not _out(root, "rev-parse", "-q", "--verify", up, check=False):
        return False
    log = _out(root, "log", "-g", "--format=%H", pr, "--", check=False).splitlines()
    if not log:
        return False
    cut = log[-1]
    mine = _ident_rows(root, f"{cut}..{pr}")
    if not mine:
        return False
    if _git(root, "merge-base", "--is-ancestor", pr, up, check=False).returncode == 0:
        return True
    cherry = _out(root, "cherry", up, pr, cut, check=False).splitlines()
    if cherry and all(r.startswith("-") for r in cherry):
        return True
    paths = [os.fsdecode(p) for p in _git(root, "diff", "--name-only", "-z", "--no-renames", cut, pr,
                                          check=False).stdout.split(b"\0") if p]
    return bool(paths) and _git(root, "--literal-pathspecs", "diff", "--quiet", "--no-ext-diff", "--no-textconv",
                                "--no-renames", up, pr, "--", *paths, check=False).returncode == 0


def _carried(root, slug, row, remote) -> bool | None:
    """Whether pr/<slug> holds nothing its merged pull request (its `sent` ``row``) didn't carry:
    its tip is the commit wb patch send pushed (`pushed`) or gh's headRefOid (`head`), or behind
    one of them (#1783). A head this clone has never seen (a maintainer's commit pushed onto the
    pull request's branch, then squash-merged) is fetched first from ``remote`` as
    refs/pull/<n>/head: unknown, it read as uncarried and the branch was kept, said falsely to
    hold commits the pull request didn't carry (the #1783 review, 2026-12-04). None: that fetch
    failed, so it can't tell yet."""
    pr = _out(root, "rev-parse", "-q", "--verify", f"refs/heads/pr/{slug}^{{commit}}", check=False)
    oids = [c for c in (row.get("pushed"), row.get("head")) if isinstance(c, str) and re.fullmatch(r"[0-9a-f]{40,64}", c)]

    def behind(c):
        return pr == c or _git(root, "merge-base", "--is-ancestor", pr, c, check=False).returncode == 0
    if not pr or any(behind(c) for c in oids):
        return bool(pr)
    head, n = row.get("head"), row.get("pr")
    if (head not in oids or not isinstance(n, int)
            or _git(root, "cat-file", "-e", f"{head}^{{commit}}", check=False).returncode == 0):
        return False
    try:
        r = _git(root, "fetch", "-q", "--no-tags", "--no-write-fetch-head", "--", remote, f"refs/pull/{n}/head",
                 check=False, env=_net_env(root), timeout=PULL_FETCH_SECS)
    except gitops.GitError:  # no answer in PULL_FETCH_SECS
        return None
    return behind(head) if not r.returncode else None


def retire_landed(root) -> list[str]:
    """wb update: each pr/<slug> that landed upstream removed, its worktree and body file too;
    they stayed for good, wb patch list showing them and doctor asking gh for them, and the slug
    refused (#1005, 2026-11-22). A worktree with changes of its own is kept, and said."""
    up = f"refs/remotes/{'/'.join(_tracked(root))}"
    return [_retire(root, slug, wt, "landed upstream") for slug, wt in held(root) if _landed_pr(root, slug, up)]


def _retire(root, slug, wt, why) -> str:
    """pr/<slug>'s worktree, branch and body file removed, and its patches.json rows; a worktree
    with changes of its own (or one git won't remove) is kept, and said."""
    if wt and wt.is_dir():
        if _out(wt, "status", "--porcelain", check=False) or _out(
                wt, "rev-parse", "-q", "--verify", "CHERRY_PICK_HEAD", check=False):
            _forget(slug)
            console.say("patch", "a sent branch is done with, but its worktree has changes of its own: kept",
                        branch=f"pr/{slug}", why=why, worktree=console.where(wt))
            return f"pr/{slug} {why}; {wt} has changes of its own, so it is kept"
        if _git(root, "worktree", "remove", str(wt), check=False).returncode:
            _forget(slug)
            console.say("patch", "a sent branch is done with, but git couldn't remove its worktree: kept",
                        branch=f"pr/{slug}", why=why, worktree=console.where(wt))
            return f"pr/{slug} {why}; git couldn't remove {wt}, so it is kept"
    _git(root, "worktree", "prune", check=False)
    _git(root, "branch", "-q", "-D", f"pr/{slug}", check=False)
    body_path(slug).unlink(missing_ok=True)
    _forget(slug)
    console.say("patch", "a sent branch removed, its worktree and body file too", branch=f"pr/{slug}", why=why)
    return f"{why}, removed pr/{slug}, its worktree and its body file"


def _same_origin(a: str, b: str) -> bool:
    norm = lambda u: u.strip().rstrip("/").removesuffix(".git").lower()  # noqa: E731
    return norm(a) == norm(b)


def _run(step, cwd) -> str | None:
    """A step after the switch: its error, or None. ``cwd`` is the new clone: the old one is gone."""
    t0 = _CLOCK()
    try:
        r = subprocess.run(step, capture_output=True, text=True, timeout=300, cwd=cwd,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        log_child("patch", step, t0, fail="timed out" if isinstance(e, subprocess.TimeoutExpired) else "did not start",
                  err=getattr(e, "strerror", None), cwd=cwd)
        return str(e)
    log_child("patch", step, t0, r.returncode, fail="failed" if r.returncode else "",
              err=r.stderr if r.returncode else None, cwd=cwd)
    # what the step said goes into init's refusal, the caller's stderr: without a token (_unsecret)
    return _unsecret(r.stderr or r.stdout).strip()[-300:] or f"exit {r.returncode}" if r.returncode else None


def init(root: Path, dest: Path) -> None:
    """Move a marketplace install to a full clone the user owns, on PATCH_BRANCH, the marketplace
    clone's own changes carried over as its first patches; then switch Claude Code's marketplace
    to it, repoint wb and the skill, and refresh the mod. Every refusal comes before any change.
    Claude Code deletes ``root`` at the switch: after it only the new clone's programs run."""
    dest = Path(os.path.abspath(dest))
    if dest.resolve().is_relative_to(root.resolve().parent):
        raise PatchError(f"{dest} is inside Claude Code's marketplaces directory, which it re-clones: "
                         "choose another --dir")
    url = _out(root, "config", "--get", "remote.origin.url", check=False)
    if not url:
        raise PatchError(f"the marketplace clone {root} has no origin to clone")
    found = local_changes(root)
    if (found.commits or found.dirty) and not all(_out(root, "var", v, check=False) for v in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT")):
        raise PatchError("git has no user.name/user.email: the carried-over patches are committed as you "
                         "(git config --global user.name/user.email)")
    b = branch(root)
    track = (_out(root, "config", f"branch.{b}.merge", check=False) if b else "").removeprefix("refs/heads/") or b
    reuse = dest.exists() and (not dest.is_dir() or any(dest.iterdir()))
    if reuse:
        top = _out(dest, "rev-parse", "--show-toplevel", check=False) if dest.is_dir() else ""
        theirs = _out(dest, "config", "--get", "remote.origin.url", check=False) if top else ""
        if not top or Path(top).resolve() != dest.resolve() or not _same_origin(theirs, url):
            raise PatchError(f"{dest} isn't empty and isn't a clone of {url}: choose another --dir (or WB_SOURCE)")
    saved = rescue(root, found) if found else None
    keep = f" (saved in {saved})" if saved else ""
    made, carried, was = False, 0, None
    try:
        if reuse:
            _git(dest, "fetch", "-q", "origin", env=_net_env(dest), timeout=NET_SECS)
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            made = True
            _git(dest.parent, "clone", "-q", "--", url, str(dest), env=_net_env(None), timeout=NET_SECS)
        track = track or _out(dest, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD",
                              check=False).removeprefix("origin/") or "main"
        if _out(dest, "rev-parse", "-q", "--verify", f"refs/heads/{PATCH_BRANCH}", check=False):
            if branch(dest) != PATCH_BRANCH:
                _git(dest, "switch", "-q", PATCH_BRANCH)  # git refuses it over changes of the user's
            print(f"{dest} already has branch {PATCH_BRANCH}: kept as it is, nothing carried over{keep}")
            if line := track_upstream(dest):
                print(line)
        else:
            if reuse and _out(dest, "status", "--porcelain", "--untracked-files=all"):
                raise PatchError(f"{dest} has uncommitted changes: commit or stash them, then wb patch init")
            have = _out(dest, "rev-parse", "-q", "--verify", f"{found.base}^{{commit}}", check=False)
            if reuse:  # where DIR was, to go back to if the carry-over fails
                was = (branch(dest), _out(dest, "rev-parse", "HEAD"))
            _git(dest, "switch", "-q", "--no-track", "-c", PATCH_BRANCH, have or f"origin/{track}")
            _git(dest, "branch", "-q", f"--set-upstream-to=origin/{track}", PATCH_BRANCH)
            files = sorted(str(p) for p in saved.glob("*.patch")) if saved else []
            if files:
                try:
                    r = _git(dest, "am", "-q", "--3way", *files, check=False,
                             timeout=gitops.COMMIT_SECS, detach=True)
                except gitops.GitError as e:
                    _git(dest, "am", "--abort", check=False)
                    if why := _sign_error(dest, str(e)):
                        raise PatchError(why) from None
                    raise
                if r.returncode:
                    unmerged = _unmerged(dest)
                    err = _unsecret((r.stderr or r.stdout).decode("utf-8", "replace").strip())
                    _git(dest, "am", "--abort", check=False)
                    if not unmerged and (why := _sign_error(dest, err)):
                        raise PatchError(why)
                    raise PatchError(f"the marketplace clone's commits don't apply in {dest}")
            carried = len(files)
            diff = saved / "uncommitted.diff" if saved else None
            if diff and diff.exists() and diff.stat().st_size:
                if _git(dest, "apply", "--index", str(diff), check=False).returncode:
                    raise PatchError(f"the marketplace clone's uncommitted changes don't apply in {dest}")
                try:
                    r = _git(dest, "commit", "-q", "-m", CARRIED, check=False,
                             timeout=gitops.COMMIT_SECS, detach=True)
                except gitops.GitError as e:
                    if why := _sign_error(dest, str(e)):
                        raise PatchError(why) from None
                    raise
                if r.returncode:
                    err = _unsecret((r.stderr or r.stdout).decode("utf-8", "replace").strip())
                    if why := _sign_error(dest, err):
                        raise PatchError(why)
                    console.say("patch", "failed: git commit", cwd=console.where(dest), exit=r.returncode,
                                err=child_said(r.stderr) or None)
                    raise gitops.GitError(f"git commit: {err[-300:]}", argv=("commit", "-q", "-m", CARRIED),
                                          err=_no_subject(err[-300:]))
                carried += 1
    except (PatchError, gitops.GitError) as e:
        if made:
            shutil.rmtree(dest, ignore_errors=True)
        elif was:  # a reused DIR: the branch this run made goes, or the rerun found `local`
            # there, carried nothing, and switched Claude Code over with the changes only in
            # rescued/ (#1005, 2026-11-22). DIR was clean before: what the reset drops is ours
            _git(dest, "reset", "-q", "--hard", check=False)
            _git(dest, "checkout", "-q", *([was[0]] if was[0] else ["--detach", was[1]]), check=False)
            if branch(dest) != PATCH_BRANCH:
                _git(dest, "branch", "-q", "-D", PATCH_BRANCH, check=False)
        console.say("patch", "init failed before the switch: the marketplace install is as it was",
                    dest=console.where(dest), undone="the new clone removed" if made else
                    "the reused clone put back" if was else "nothing to undo",
                    saved=console.where(saved) or None, err=console.err(e))
        raise PatchError(f"{e}; nothing else changed: the marketplace install is as it was{keep}") from None
    # the log's line before the switch, which deletes the copy this runs from: what a later line
    # needs (its directory, its patterns) is in memory from here on
    console.say("patch", "init: the clone is ready, switching the install to it", dest=console.where(dest),
                clone="reused" if reuse else "made", branch=PATCH_BRANCH, carried=carried,
                saved=console.where(saved) or None)
    # OpenCode's plugin, when it loads from (or runs the wb of) the clone Claude Code deletes at
    # the switch, moves to the new one too: init re-linked Claude Code's side alone (#1321, N2)
    opencode = ocplugin.loaded_from(root)
    for step in (["claude", "plugin", "marketplace", "add", str(dest)], [str(dest / "bin/wb"), "setup", "--force"],
                 ["claude", "plugin", "update", "workbench@workbench"],
                 *([[str(dest / "bin/wb"), "setup", "--opencode", "--no-service"]] if opencode else [])):
        err = _run(step, dest)
        if err is not None:
            done = (f"; {dest} is ready and nothing else changed: wb patch init --dir {dest} again goes on "
                    "from there" if step[0] == "claude" and step[3] == "add" else
                    f"; Claude Code runs from {dest} now, so finish OpenCode's side by hand: {dest}/bin/wb "
                    "setup --opencode" if "--opencode" in step else
                    f"; Claude Code's marketplace is {dest} already, so finish by hand: "
                    f"{dest}/bin/wb setup --force && claude plugin update workbench@workbench")
            raise PatchError(f"{' '.join(Path(step[0]).name if i == 0 else s for i, s in enumerate(step[:4]))} "
                             f"failed: {err}{done}{keep}")
    note_install(dest)
    console.say("patch", "init done: workbench runs from the clone", dest=console.where(dest), branch=PATCH_BRANCH,
                carried=carried, opencode="moved too" if opencode else None)
    print(f"workbench runs from {dest} now, branch {PATCH_BRANCH} tracking origin/{track}; "
          f"{carried} patch(es) carried over from the marketplace clone{keep}")
    if found.stashes or found.branches or found.staged or found.merges:  # the marketplace clone is gone: rescued/ is their only copy
        what = [f"{len(found.merges)} merge commit(s) (head.bundle)"] if found.merges else []
        what += [f"the index's own version of {len(found.staged)} file(s) (staged.diff)"] if found.staged else []
        what += [f"{len(found.stashes)} stash(es) (stash-<n>.diff"
                 + (", stash-<n>-staged.diff" if any(saved.glob("stash-*-staged.diff")) else "") + ")"
                 ] if found.stashes else []
        what += [f"branch {b} (branch-{(n := b.replace('/', '-'))}/, branch-{n}.bundle)" for b in found.branches]
        print(f"not carried over, kept only in {saved}: {', '.join(what)}")
    print("patches are commits on it (wb patch list); wb update rebases them onto upstream's news. "
          "/reload-plugins (or a restart) loads the mod from it"
          + ("; OpenCode loads its plugin from it too" if opencode else ""))
