"""Posting to GitHub (the owner, 2026-11-27): what Claude may send upstream for the user, an issue,
a comment or a pull request (`wb patch send`), and when. The host's send dialog held work for hours
while the user was away ("i walk away from the computer, so i cannot approve your requests to post
... work stalls"), so the user picks one mode, beside routes.json in upstream.json:

- `auto`: sent at once, no dialog;
- `daily` (the default): never a dialog mid-work. A post waits in the outbox ($WB_HOME/outbox/),
  and at the user's first turn of each day the host asks once (`wb upstream ask`): Send all, or
  Not today. Settings shows the outbox with the same buttons; `wb upstream send` typed by the user
  sends it;
- `never`: fixes stay local patches (`wb patch`), posts stay drafts in the outbox; nothing goes to
  GitHub for the user.

Only the user sets the mode (Settings, or `wb upstream mode` at their own terminal): a model's call
is refused (store.under_model), and both hosts deny an edit of upstream.json and of its one-shot
yes, upstream-ok.json, as they do routes.json and route-ok.json. A post is kept as data (its kind,
repo, title, number, body) and sent with fixed gh arguments: never a shell line replayed.

Pull requests to other repos (2026-12-02: a driver fixes a skill, an `<app>-lite` command or an
MCP server it uses, and offers the fix upstream): `wb upstream track DIR` records a clone of
someone else's repo in upstream-repos.json, and `wb upstream post pr --dir DIR --branch B` queues
a pull request from it as one more outbox post, under the same mode and the same yes; the send is
patches.open_pr, wb patch send's own fork, push and pull request. `wb upstream drift PATH…` says
which upstream sources a derived skill declares have changed since it was made."""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import date
from pathlib import Path

from . import console, routes, store

# The operator's log (console.py, the design of 2026-12-06), from here as `upstream`: a post queued,
# sent (its repository and its URL's host and path), failed or dropped, the mode set, a clone
# tracked or forgotten, a send refused, the daily ask, a drift check that didn't reach GitHub; at
# verbose each gh call and each request to GitHub's API (host, path without its query, status,
# milliseconds) and what a gate read. Never a post's title or body, nor a token: ids, kinds,
# owner/name, counts and sizes.
_CLOCK = time.monotonic  # bound at import, as console's own clocks are


def _by() -> str:
    """Who runs this wb, for a `by=` of the log: patches.ran_by (the web app's own child is `web`,
    a delegate's `web:<name>`, never `terminal`). A row's own `by` stays store.caller_kind()."""
    from .patches import ran_by
    return ran_by()

MODES = ("auto", "daily", "never")
# `ask`: the host's dialog per send, as before; no Settings stop, only upstream.json written by hand
READ_MODES = (*MODES, "ask")
DEFAULT = "daily"
KINDS = ("issue", "comment", "pr")
OK = "upstream-ok.json"  # the host's daily dialog's yes to one Send all: its ids and when
OK_SECS = 120
ID = re.compile(r"[0-9a-f]{8}")
TITLE_MAX = 256
BODY_MAX = 60_000  # GitHub's body limit is 65,536 characters
# Settings' three stops, and what each one says (settings.py's row, `wb upstream`)
# The driver's words, never Claude's alone: OpenCode posts too (the owner, 2026-12-02)
STOPS = [("auto", "Automatic", "Your orchestrator posts issues, comments and pull requests to GitHub without asking: "
          "Workbench, and repos you've tracked (wb upstream)."),
         ("daily", "Once a day (default)", "Posts wait in the outbox; you're asked once, at your first turn of "
          "the day, and nothing waits on you meanwhile."),
         ("never", "Never", "Fixes stay local patches and posts stay drafts in the outbox: nothing is posted "
          "for you.")]
SAID = {v: says for v, _, says in STOPS}
ONLY_USER_UNTRACK = "only the user untracks a clone, with wb upstream untrack DIR in their own terminal"
AGENT = "an agent posts nothing upstream: ask the reviewer (ask_reviewer)"
REPOS = "upstream-repos.json"  # the clones of other repos wb upstream tracks
SENT_KEEP = 20  # a clone's sent pull requests kept in its record


class UpstreamError(RuntimeError):
    """A refusal or a failure, one line (cli dies with it). ``said``, when set (a post gh refused):
    what a line of the operator's log says of it in the message's place."""
    said: str | None = None


def path() -> Path:
    """upstream.json, beside routes.json ($WB_ROUTES's directory, else ~/.config/workbench)."""
    return routes.path().parent / "upstream.json"


def mode() -> str:
    """The user's mode; missing or unreadable is the default, never auto (fail closed)."""
    doc = store.read_json(path(), None)
    m = doc.get("mode") if isinstance(doc, dict) else None
    return m if m in READ_MODES else DEFAULT


def set_mode(m: str) -> str:
    """The user's mode, written: from their terminal, the web's click, or the driver on their words
    (#1720, the nagcheck, 2026-12-03: "stop asking me about GitHub posts" was refused to it, the
    user sent to Settings); logged in settings-changes.jsonl by whom (cli.main) and undone in
    Settings. Never an agent's (WB_TASK): it never answers for the user."""
    if m not in MODES:
        raise UpstreamError(f"{m!r}: the modes are {', '.join(MODES)}")
    if store.caller_kind() == "agent":
        console.say("upstream", "mode not changed: an agent never answers for the user", mode=m)
        raise UpstreamError(f"not changed: {AGENT}")
    was = mode()
    store.write_json(path(), {"mode": m, "at": store.now()})
    console.say("upstream", "posting to GitHub", mode=m, was=was, by=_by())
    return f"Posting to GitHub: {SAID[m]}"


def effective_mode() -> str:
    """How a post goes now, the mode read with Asking first's `github` (#1720): `never` as the user
    set it; else `auto` when it isn't asked about (a "never ask: github" line, which writes the mode
    through, or one written by hand); `ask` for a mode of auto that an "always ask" line overrides;
    else the mode (daily, ask)."""
    from . import studio  # it reads upstream.json through this module
    m = mode()
    if m == "never":
        return m
    if not studio.asks("github")[0]:
        return "auto"
    return "ask" if m == "auto" else m


def default_repo() -> str:
    """Where a post goes unless --repo says: patches.json's upstream (wb patch's clone tracks
    it), else workbench's own repository."""
    from . import ocplugin, patches
    noted = store.read_json(patches.noted_path(), {})
    up = noted.get("upstream") if isinstance(noted, dict) else None
    return up if isinstance(up, str) and re.fullmatch(r"[\w.-]+/[\w.-]+", up) else ocplugin.REPO


def outbox() -> Path:
    return store.home() / "outbox"


def items() -> list[dict]:
    """The posts waiting, oldest first."""
    out = []
    for f in sorted(outbox().glob("*.json")) if outbox().is_dir() else []:
        row = store.read_json(f, None)
        if isinstance(row, dict) and ID.fullmatch(str(row.get("id", ""))) and row.get("kind") in KINDS and (
                row["kind"] != "pr" or row.get("slug") or all(row.get(k) for k in ("dir", "branch", "sha"))):
            out.append(row)  # a pull request is wb patch send's (slug) or a tracked clone's
    return sorted(out, key=lambda r: (r.get("at") or 0, r["id"]))


def body_path(item_id: str) -> Path:
    return outbox() / f"{item_id}.md"


def line(row: dict) -> str:
    """One post, as the outbox lists it and the daily dialog shows it."""
    pr = f"pull request {row.get('branch')}" if row.get("dir") else f"pull request pr/{row.get('slug')}"
    what = {"issue": "issue", "comment": f"comment on #{row.get('number')}", "pr": pr}[row["kind"]]
    title = f": {row['title']}" if row.get("title") else ""
    err = f" (last try: {row['error']})" if row.get("error") else ""
    return f"{row['id']}  {what} on {row.get('repo')}{title}{err}"


def _text(body_file: str) -> str:
    try:
        text = Path(body_file).read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        raise UpstreamError(f"--body-file {body_file}: {e.strerror or e}") from None
    if not text.strip():
        raise UpstreamError(f"--body-file {body_file} is empty")
    if len(text) > BODY_MAX:
        raise UpstreamError(f"--body-file {body_file} is {len(text):,} characters: GitHub takes {BODY_MAX:,} at most")
    return text


def add(kind: str, repo: str, body_file: str, **fields) -> dict:
    """A post into the outbox, its body copied in (the file may change or go before it is sent)."""
    if kind not in KINDS:
        raise UpstreamError(f"{kind!r}: a post is one of {', '.join(KINDS)}")
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo or ""):
        raise UpstreamError(f"{repo!r} isn't owner/name")
    if store.caller_kind() == "agent":  # an agent posts nothing: its reviewer does (#1310)
        console.say("upstream", "post refused: an agent posts nothing upstream", kind=kind, repo=repo)
        raise UpstreamError(AGENT)
    title = " ".join(str(fields.get("title") or "").split())
    if kind in ("issue", "pr") and not title:
        raise UpstreamError("--title is empty")
    if len(title) > TITLE_MAX:
        raise UpstreamError(f"--title is {len(title)} characters: {TITLE_MAX} at most")
    text = _text(body_file)
    item_id = secrets.token_hex(4)
    body_path(item_id).parent.mkdir(parents=True, exist_ok=True)
    body_path(item_id).write_text(text, encoding="utf-8")
    row = {"id": item_id, "kind": kind, "repo": repo, "at": store.now(), "by": store.caller_kind(),
           **{k: v for k, v in fields.items() if v not in (None, "", False)}, "title": title or None}
    store.write_json(outbox() / f"{item_id}.json", {k: v for k, v in row.items() if v is not None})
    # never its title or its body: it isn't public until the user's yes sends it
    console.say("upstream", "queued in the outbox", id=item_id, kind=kind, repo=repo, by=_by(),
                body=console.size(text))
    return row


def drop(ids: list[str]) -> list[str]:
    gone = _remove(ids)
    if gone:
        console.say("upstream", "dropped from the outbox, unsent", ids=",".join(gone), by=_by())
    return gone


def _remove(ids: list[str]) -> list[str]:
    """The posts ``ids`` (every one when empty) out of the outbox, row and body: drop's, and a sent
    post's own leaving (which the log says as `sent`, never as a drop)."""
    gone = []
    for row in items():
        if not ids or row["id"] in ids:
            for f in (outbox() / f"{row['id']}.json", body_path(row["id"])):
                f.unlink(missing_ok=True)
            gone.append(row["id"])
    return gone


def _asked_path() -> Path:
    return store.home() / "upstream-asked.json"


def ask() -> list[dict]:
    """The posts to ask the user about now, marked asked for today: the daily dialog's, once a
    day (the local date), only in daily mode and only when something waits. Under a lock, so two
    hosts (both CLIs open) never both ask."""
    if (m := effective_mode()) != "daily":
        console.detail("upstream", "daily ask: not this mode's", mode=m)
        return []
    with store.locked(_asked_path().with_name("upstream-asked.lock")):
        waiting = items()
        today = date.today().isoformat()
        asked = (store.read_json(_asked_path(), {}) or {}).get("day") == today
        if not (waiting and not asked):
            waiting = None
        else:
            store.write_json(_asked_path(), {"day": today, "at": store.now()})
    if waiting is None:  # said past the lock: the other host's ask waits on it
        console.detail("upstream", "daily ask: nothing to ask", asked_today="yes" if asked else "no")
        return []
    console.say("upstream", "daily ask: the user is asked about the outbox", posts=len(waiting))
    return waiting


# `wb upstream send --now` from a model with no yes for it (#1781): no host asked the user (the mod's
# and the OpenCode plugin's dialog on the call write upstream-ok.json, and their no refuses the call
# itself), so nothing is said of their answer
NOW_UNASKED = ("kept in the outbox, not posted: the user wasn't asked (the workbench mod in Claude Code or "
               "plugin in OpenCode asks at once, and no yes came from one for this call). Tell them it waits "
               "there: they send it from Settings › Posting to GitHub or with wb upstream send in their own "
               "terminal, or at the daily ask.")


def may_send(ids: list[str]) -> str:
    """'' when this caller may send the posts ``ids`` now, else why not. The user at a terminal
    (or the web app's Settings, whose child is theirs) always may, never a run nobody is at
    (store.unattended); a model's call in auto mode;
    otherwise only on the host's daily dialog's yes to exactly these posts (upstream-ok.json)."""
    kind = store.caller_kind()
    if kind == "agent":
        console.say("upstream", "send refused: an agent posts nothing upstream", posts=len(ids))
        return AGENT
    # a scheduled fire whose driver sets no mark reads as a terminal: nobody is there (#1762)
    if (kind == "terminal" and not store.unattended()) or effective_mode() == "auto":
        console.detail("upstream", "send allowed: the user's own call, or the mode is auto", by=_by(), posts=len(ids))
        return ""
    ok = store.take_approval(OK, OK_SECS)
    if ok is not None and sorted(ok.get("ids") or []) == sorted(ids):
        console.detail("upstream", "send allowed: the host's yes names these posts", by=_by(), posts=len(ids))
        return ""
    m = mode()
    console.say("upstream", "send refused: the posts wait for the user's yes", by=_by(), posts=len(ids), mode=m,
                yes="none" if ok is None else "for other posts")
    if m == "never":
        return "Posting to GitHub is Never (the user's Settings): the posts stay drafts in the outbox"
    return ("the posts wait for the user: they're asked at their first turn of the day, or send them from "
            "Settings › Posting to GitHub, or with wb upstream send in their own terminal. A post the user "
            "asked for this turn: wb upstream send <id> --now (their host asks them at once). If they say "
            'not to ask about posts again: wb studio ask github never --said "<their words>"')


def gh(*args: str, timeout: float = 120) -> subprocess.CompletedProcess:
    from . import patches  # its choke-point line (log_child) and gh's words for it
    t0 = _CLOCK()
    try:
        r = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL, start_new_session=True,
                           env={**os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"})
    except subprocess.TimeoutExpired:
        patches.log_child("upstream", patches.gh_words(args), t0, fail="timed out")
        raise
    except OSError as e:
        patches.log_child("upstream", patches.gh_words(args), t0, fail="did not start", err=e.strerror)
        raise
    # a failed post is said by send, with its id: here the call, at verbose
    patches.log_child("upstream", patches.gh_words(args), t0, r.returncode, err=r.stderr if r.returncode else None)
    return r


def send_one(row: dict, send_pr) -> str:
    """Post one; its URL or what was said. ``send_pr``: wb patch send for a pull request
    (cli's, which knows the install), called as the user's approved send."""
    body = str(body_path(row["id"]))
    if row["kind"] == "pr":
        return send_pr(row, body) or "sent"
    if row["kind"] == "issue":
        argv = ["issue", "create", "-R", row["repo"], "--title", row["title"], "--body-file", body]
    else:
        argv = ["issue", "comment", str(int(row["number"])), "-R", row["repo"], "--body-file", body]
    r = gh(*argv)
    if r.returncode:
        from .patches import child_said, scrub
        e = UpstreamError(scrub(r.stderr or r.stdout) or f"gh exit {r.returncode}")
        e.said = child_said(r.stderr or r.stdout) or f"gh exit {r.returncode}"  # the log's: one line of it
        raise e
    return (r.stdout or "").strip().splitlines()[-1] if (r.stdout or "").strip() else "sent"


def send(ids: list[str], send_pr) -> list[str]:
    """Post ``ids`` (every waiting one when empty), each removed once sent; a failure stays, its
    error noted, and the rest go on. Lines to print."""
    waiting = [r for r in items() if not ids or r["id"] in ids]
    if ids and (missing := sorted(set(ids) - {r["id"] for r in waiting})):
        raise UpstreamError(f"not in the outbox: {', '.join(missing)} (wb upstream lists it)")
    if not waiting:
        return ["the outbox is empty"]
    if why := may_send([r["id"] for r in waiting]):
        raise UpstreamError(f"not sent: {why}")
    from .patches import url_said
    out = []
    for row in waiting:
        try:
            said = send_one(row, send_pr)
        except Exception as e:  # noqa: BLE001: one post's failure leaves the rest to go
            # why, as the error itself says it for the log (`said`: gh's one line, or the step of
            # a pull request that stopped), else console.err: never str() of it, which for a gh
            # that timed out was its argv, the queued post's title in it (the review of 2026-12-06)
            console.say("upstream", "send failed: the post stays in the outbox", id=row["id"], kind=row["kind"],
                        repo=row.get("repo"), err=getattr(e, "said", None) or console.err(e))
            row["error"], row["tried"] = str(e)[:300], store.now()
            store.write_json(outbox() / f"{row['id']}.json", row)
            out.append(f"not sent {line(row)}")
            continue
        _remove([row["id"]])
        # its repository and the URL gh answered with, host and path: never the title or the body,
        # nor anything else gh printed
        console.say("upstream", "sent to GitHub", id=row["id"], kind=row["kind"], repo=row.get("repo"),
                    url=url_said(said), by=_by())
        out.append(f"sent {row['id']}: {said}")
    return out


def mode_line() -> str:
    m = mode()
    return f"Posting to GitHub: {m}. {SAID.get(m, 'Each post waits for the host’s dialog (upstream.json says ask).')}"


def summary() -> list[str]:
    """`wb upstream`: the mode, the outbox, and each tracked clone (local refs only: no network)."""
    waiting = items()
    out = [mode_line()]
    out += [f"  {line(r)}" for r in waiting] or ["  the outbox is empty"]
    if waiting:
        out.append("send: wb upstream send [id …] (the user's own terminal or Settings); drop: wb upstream drop [id …]")
    return out + clone_lines()


def queued_line(row: dict) -> str:
    """What a model is told when its post went into the outbox instead of to GitHub."""
    if mode() == "never":
        return (f"kept as a draft, not posted: {line(row)}. Posting to GitHub is Never (the user's Settings); "
                "tell the user it is in the outbox (wb upstream).")
    # a post the user asked for is asked about at once, never left for tomorrow (#1720, the nagcheck)
    return (f"queued, not posted yet: {line(row)}. The user is asked once a day, at their first turn; "
            f"keep working (wb upstream lists the outbox). If the user asked for this post: wb upstream send "
            f"{row['id']} --now (their host asks them at once).")



# --- pull requests to other repos (2026-12-02) --------------------------------------------------
# A driver that fixes a skill, an <app>-lite command or an MCP server it uses keeps the fix on
# branch `local` of that tool's clone and may offer it upstream. The clone is recorded here,
# never in patches.json (whose `upstream` is workbench's own), and its pull request goes through
# the outbox like any post: the same mode, the same yes, the same agent refusal.
def repos_path() -> Path:
    return store.home() / REPOS


def tracked() -> dict[str, dict]:
    """upstream-repos.json's clones: {real path: {repo, at, by, sent}}; unreadable is none."""
    doc = store.read_json(repos_path(), None)
    repos = doc.get("repos") if isinstance(doc, dict) else None
    return {k: v for k, v in repos.items() if os.path.isabs(k) and isinstance(v, dict)
            and isinstance(v.get("repo"), str)} if isinstance(repos, dict) else {}


@contextmanager
def _repos():
    """upstream-repos.json's clones to change, under its lock, written back atomically. A file
    that is there but unreadable is refused, never written over: read as none, the next track
    lost every clone and its sent pull requests (the 2026-12-02 review; routes.json's rule)."""
    with store.locked(repos_path().with_name("upstream-repos.lock")):
        try:
            doc = json.loads(repos_path().read_text(encoding="utf-8"))
        except FileNotFoundError:
            doc = {}
        except (OSError, ValueError) as e:
            raise UpstreamError(f"{_shown(repos_path())} is unreadable ({type(e).__name__}), so it was left as it "
                                "is: the user fixes or removes it") from None
        if not isinstance(doc, dict):
            raise UpstreamError(f"{_shown(repos_path())} isn't a JSON object, so it was left as it is: the user "
                                "fixes or removes it")
        if not isinstance(doc.get("repos"), dict):
            doc["repos"] = {}
        yield doc["repos"]
        store.write_json(repos_path(), doc)


def _shown(p) -> str:
    """A path as wb prints it: ~ for the home directory."""
    p, home = str(p), str(Path.home())
    return "~" + p[len(home):] if p == home or p.startswith(home + os.sep) else p


def _clone(d) -> Path:
    """The clone DIR is in: its top level, by its real path (a link to it is the same clone)."""
    from . import patches
    real = os.path.realpath(os.path.expanduser(str(d)))
    if not os.path.isdir(real):
        raise UpstreamError(f"{d}: no such directory")
    top = patches._out(real, "rev-parse", "--show-toplevel", check=False)
    if not top:
        raise UpstreamError(f"{d} isn't a git checkout")
    return Path(os.path.realpath(top))


def track(d) -> str:
    """Record DIR's clone and the GitHub repo its `upstream` remote (else `origin`) names. Reads
    git's config only: never a branch switched or a file of the clone written."""
    from . import patches
    if store.caller_kind() == "agent":
        console.say("upstream", "track refused: an agent posts nothing upstream")
        raise UpstreamError(AGENT)
    clone = _clone(d)
    remote, repo, url = patches.github_remote(clone)
    if not repo:
        raise UpstreamError(f"{_shown(clone)}: its {remote} remote ({patches._shown_url(url)}) isn't on GitHub, "
                            "and wb upstream sends only there; send a fix the way that project takes changes: "
                            f"git -C {_shown(clone)} format-patch -1 <commit> -o ~/Downloads")
    with _repos() as repos:
        rec = repos.get(str(clone)) if isinstance(repos.get(str(clone)), dict) else {}
        repos[str(clone)] = {**rec, "repo": repo, "at": store.now(), "by": store.caller_kind()}
    again = " (again)" if rec.get("repo") == repo else ""
    console.say("upstream", "tracked a clone" + again, repo=repo, dir=console.where(clone), by=_by())
    return (f"tracked {repo} in {_shown(clone)}{again}: wb upstream shows what its branch local holds; "
            f"a fix goes upstream by wb upstream post pr --dir {_shown(clone)} --branch <branch>")


def untrack(d) -> str:
    """Forget a clone: the user's own terminal only."""
    if store.caller_kind() != "terminal":
        console.say("upstream", "untrack refused: only the user's own terminal forgets a clone", by=_by())
        raise UpstreamError(f"not untracked: {ONLY_USER_UNTRACK}")
    real = os.path.realpath(os.path.expanduser(str(d)))
    try:
        key = str(_clone(d))
    except UpstreamError:  # the clone may be gone already
        key = real
    with _repos() as repos:
        rec = repos.pop(key, None) or repos.pop(real, None)
    if not isinstance(rec, dict):
        raise UpstreamError(f"{d} isn't tracked (wb upstream lists the tracked clones)")
    console.say("upstream", "untracked a clone", repo=rec.get("repo"), dir=console.where(key))
    return f"untracked {rec.get('repo')} in {_shown(key)}"


def _base(clone, remote) -> str:
    """The branch a pull request from ``clone`` targets: ``remote``'s HEAD branch, else the one
    `local` (or HEAD's branch) tracks there, else main or master as the remote has them."""
    from . import patches
    head = patches._out(clone, "symbolic-ref", "-q", "--short", f"refs/remotes/{remote}/HEAD", check=False)
    if head.startswith(f"{remote}/"):
        return head[len(remote) + 1:]
    for b in dict.fromkeys(("local", patches.branch(clone))):
        if b and patches._out(clone, "config", f"branch.{b}.remote", check=False) == remote:
            if merge := patches._out(clone, "config", f"branch.{b}.merge", check=False):
                return merge.removeprefix("refs/heads/")
    for b in ("main", "master"):
        if patches._out(clone, "rev-parse", "-q", "--verify", f"refs/remotes/{remote}/{b}", check=False):
            return b
    return "main"


def pr_fields(d, branch, repo=None) -> tuple[str, dict, str | None]:
    """A pull request from a tracked clone, before it goes into the outbox: (its repo, the row's
    dir, branch, sha (the branch's tip, the change the user approves) and base, the line
    tracking printed when DIR wasn't tracked yet). ``repo``, --repo, is only a check."""
    from . import patches
    if store.caller_kind() == "agent":
        console.say("upstream", "post refused: an agent posts nothing upstream", kind="pr")
        raise UpstreamError(AGENT)
    clone = _clone(d)
    said = track(clone) if str(clone) not in tracked() else None
    remote, now, _ = patches.github_remote(clone)
    if (now or "").lower() != tracked()[str(clone)]["repo"].lower():
        raise UpstreamError(f"{_shown(clone)}'s {remote} remote names {now or 'no GitHub repo'} now, not "
                            f"{tracked()[str(clone)]['repo']}: wb upstream track it again first")
    if repo and repo.lower() != now.lower():
        raise UpstreamError(f"--repo {repo}: {_shown(clone)}'s {remote} remote is {now}")
    sha = patches._out(clone, "rev-parse", "-q", "--verify", f"refs/heads/{branch}^{{commit}}", check=False)
    if not sha:
        raise UpstreamError(f"no branch {branch} in {_shown(clone)}")
    base = _base(clone, remote)
    if why := patches.branch_refusal(clone, remote, branch, base, sha):  # never upstream's own branch
        raise UpstreamError(f"nothing was posted: {why}")
    up = f"refs/remotes/{remote}/{base}"
    if patches._out(clone, "rev-parse", "-q", "--verify", up, check=False) and \
            patches._out(clone, "rev-list", "--count", f"{up}..{sha}", check=False) == "0":
        raise UpstreamError(f"{branch} has no commits over {remote}/{base}: nothing to send")
    return now, {"dir": str(clone), "branch": branch, "sha": sha, "base": base}, said


def note_sent(d, row: dict, url: str) -> None:
    """A tracked clone's sent pull request, newest last: {branch, sha, number, url, at}. Called
    once the pull request is open, so a record it can't write is said, never raised: a raise kept
    the row in the outbox, and the next send opened it twice."""
    from .patches import url_said
    m = re.search(r"/pull/(\d+)", url or "")
    try:
        with _repos() as repos:
            rec = repos.get(str(d))
            if isinstance(rec, dict):
                sent = rec.get("sent") if isinstance(rec.get("sent"), list) else []
                rec["sent"] = [*sent, {"branch": row.get("branch"), "sha": row.get("sha"),
                                       "number": int(m.group(1)) if m else None, "url": url or None,
                                       "at": store.now()}][-SENT_KEEP:]
    except (UpstreamError, OSError) as e:
        # the next send of the branch could open it twice: said in the log too
        console.say("upstream", "a pull request was sent, but not recorded on its clone", dir=console.where(d),
                    url=url_said(url), err=console.err(e))
        print(f"sent, but not recorded on the clone: {e}")


def _held(clone) -> str:
    """Branch local against what it tracks, from local refs (no fetch): its commits, how many
    upstream already has by patch (git cherry's `-`: its rebase drops them), how far behind."""
    from . import patches
    if not patches._out(clone, "rev-parse", "-q", "--verify", "refs/heads/local", check=False):
        return "no branch local"
    up = patches._upstream(clone, "local")
    if not up:
        remote = patches.github_remote(clone)[0]
        up = patches._out(clone, "rev-parse", "-q", "--verify", f"refs/remotes/{remote}/{_base(clone, remote)}",
                          check=False)
    if not up:
        return "local: no upstream branch to compare with"
    cherry = patches._out(clone, "cherry", up, "refs/heads/local", check=False).splitlines()
    landed = sum(1 for c in cherry if c.startswith("-"))
    behind = patches._out(clone, "rev-list", "--count", f"refs/heads/local..{up}", check=False) or "0"
    return f"local: {len(cherry)} held ({landed} landed), {behind} behind"


def clone_lines() -> list[str]:
    """`wb upstream`'s line per tracked clone, e.g. `tracked o/r ~/repos/r local: 1 held (0
    landed), 3 behind, PR #42 sent`, and the upstream sources the last drift checks found changed
    (the cache only: no network)."""
    changed = _drift_cached()
    out = []
    for key, rec in sorted(tracked().items()):
        head = f"tracked {rec['repo']} {_shown(key)}"
        if not os.path.isdir(key):
            out.append(f"{head}: gone (the user forgets it: wb upstream untrack {_shown(key)})")
            continue
        parts = [_held(key)]
        sent = [s for s in rec.get("sent") or [] if isinstance(s, dict) and s.get("number")]
        if sent:
            parts.append(("PR " if len(sent) == 1 else "PRs ") + ", ".join(f"#{s['number']}" for s in sent[-3:])
                         + " sent")
        mine = [c for c in changed if any(f.startswith(key + os.sep) for f in c[2])]
        if mine:
            parts.append(f"{len(mine)} upstream source{'' if len(mine) == 1 else 's'} changed "
                         f"(wb upstream drift {_shown(key)})")
        out.append(f"{head} {', '.join(parts)}")
    keys = tuple(k + os.sep for k in tracked())
    for (repo, sha, path), n, files in changed:
        if not any(f.startswith(keys) for f in files):
            out.append(f"drift: {_shown(files[0])}: {repo} {path}: {n} commit{'' if n == 1 else 's'} since "
                       f"{sha[:7]} at the last check (wb upstream drift)")
    return out


# --- upstream drift (2026-12-02) ----------------------------------------------------------------
# The owner: a skill derived from another ("<app>-lite") notes the upstream revision it was made
# from; before relying on it, the driver checks whether upstream changed that path since, and
# follows it. It informs and never blocks a job: offline or rate-limited is "not checked".
DRIFT = "upstream-drift.json"
DRIFT_SECS = 24 * 3600  # a source's check is good for a day
DRIFT_KEEP_SECS = 30 * 24 * 3600
DRIFT_BUDGET = 5.0  # seconds for every network call of one wb upstream drift
DRIFT_FILES = 2000  # files read in one folder, at most
DRIFT_SAID = 3  # reasons, and repositories, on the log's one line of a check that didn't reach GitHub
HEADER_LINES = 15
HEAD_BYTES = 65536
API = "https://api.github.com/"
_KEY = re.compile(r"^\s*(?:#|//|--|;|<!--|/\*|\*)?\s*(upstream|app):(?:\s+(.*))?$")
_ITEM = re.compile(r"^\s*(?:#|//|--|;|\*)?\s*-\s+(.+)$")
_SOURCE = re.compile(r"(\S+)@([0-9a-f]{40})\s+(\S+)")


def declared(text: str) -> tuple[list[tuple[str, str, str]], list[str]]:
    """The upstream sources a derived file declares, (repo, sha, path) each, and its app lines.

    The format (as the first derived skill set committed it, 2026-12-02; it may still change, so
    it is read here and nowhere else):
    - SKILL.md: in the frontmatter, under `metadata:`, `  upstream: <owner>/<repo>@<40-hex sha> <path>`
      and `  app: <App> <version> (<build>)`; or a YAML list, `upstream:` alone, then
      `- <owner>/<repo>@<sha> <path>` items;
    - any other file: such a line among its first 15, in any comment syntax (`# upstream: …`,
      `<!-- upstream: … -->`).
    The path is usually a folder, ending in `/`. An app line counts only in a file that declares
    an upstream source too (the format pairs them: a YAML config's or prose's own `app:` line was
    reported as an app, the 2026-12-02 review), and only `upstream:` takes the list form. It is
    reported, never checked here: the driver compares it with the app's own version."""
    lines = text.splitlines()
    end = HEADER_LINES
    if lines and lines[0].strip() == "---":  # the whole frontmatter, however long
        end = max(end, next((i + 1 for i in range(1, len(lines)) if lines[i].strip() == "---"), 0))
    sources, apps, key = [], [], None

    def take(k, val):
        val = val.strip().strip("'\"").strip()
        if k == "app" and val:
            apps.append(val)
        elif k == "upstream" and (m := _SOURCE.fullmatch(val)):
            sources.append(m.groups())
    for raw in lines[:end]:
        line = re.sub(r"\s*(?:-->|\*/)\s*$", "", raw.rstrip())
        if m := _KEY.match(line):
            key = "upstream" if not m.group(2) and m.group(1) == "upstream" else None  # its list follows
            if m.group(2):
                take(m.group(1), m.group(2))
        elif key and (item := _ITEM.match(line)):
            take(key, item.group(1))
        else:
            key = None
    return list(dict.fromkeys(sources)), list(dict.fromkeys(apps)) if sources else []


def _head(f: Path) -> str:
    """A file's first HEAD_BYTES as text; '' for one unreadable or binary."""
    try:
        with open(f, "rb") as fh:
            raw = fh.read(HEAD_BYTES)
    except OSError:
        return ""
    return "" if b"\0" in raw else raw.decode("utf-8", "replace")


def _files(arg) -> list[Path]:
    p = Path(os.path.expanduser(str(arg)))
    if p.is_file():
        return [p]
    if not p.is_dir():
        raise UpstreamError(f"{arg}: no such file or folder")
    out = []
    for root, dirs, files in os.walk(p):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in ("node_modules", "__pycache__"))
        out += [Path(root) / f for f in sorted(files)]
        if len(out) >= DRIFT_FILES:
            break
    return out[:DRIFT_FILES]


def _github(repo: str) -> str | None:
    """owner/name on GitHub, else None (a host named in it, as forge.example.org/x/y)."""
    r = repo.removeprefix("https://").removeprefix("github.com/").removesuffix(".git")
    return r if re.fullmatch(r"[\w-]+/[\w.-]+", r) else None


def drift_path() -> Path:
    return store.home() / DRIFT


def _drift_checks() -> dict:
    doc = store.read_json(drift_path(), None)
    checks = doc.get("checks") if isinstance(doc, dict) else None
    return checks if isinstance(checks, dict) else {}


def _api(endpoint: str, deadline: float):
    """(GitHub's JSON for a GET of ``endpoint``, None) or (None, why not). Through gh when it
    answers (its login lifts the rate limit), else urllib unauthenticated; within ``deadline``.
    No token is read or printed: gh holds its own, and urllib sends none."""
    from .patches import err_said, gh_words, log_child, scrub

    def left():
        return deadline - time.monotonic()
    late = f"out of time: {DRIFT_BUDGET:g} s for every check"
    if left() < 0.3:
        return None, late
    route = "/" + endpoint.split("?", 1)[0]  # the log's: a line never holds a query
    if shutil.which("gh"):
        t0, cmd = _CLOCK(), gh_words(("api", "-H", "Accept: application/vnd.github+json", endpoint))
        try:
            r = subprocess.run(["gh", "api", "-H", "Accept: application/vnd.github+json", endpoint],
                               capture_output=True, text=True, timeout=left(), stdin=subprocess.DEVNULL,
                               start_new_session=True,
                               env={**os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"})
        except subprocess.TimeoutExpired:
            log_child("upstream", cmd, t0, fail="timed out")
            return None, f"offline or slow: no answer in {DRIFT_BUDGET:g} s"
        except OSError as e:  # gh is there and didn't run: GitHub is asked without its login, said so
            log_child("upstream", cmd, t0, fail="did not start", err=e.strerror, then="asking GitHub without a login")
            r = None
        if r is not None:
            log_child("upstream", cmd, t0, r.returncode, err=r.stderr if r.returncode else None)
        if r is not None and not r.returncode:
            try:
                return json.loads(r.stdout), None
            except ValueError:
                return None, "GitHub answered something else"
        err = scrub(r.stderr or r.stdout) if r is not None else ""
        if re.search(r"\b404\b|not found", err, re.I):
            return None, "GitHub: not found"
        if re.search(r"rate limit", err, re.I):
            return None, "GitHub's rate limit"
        if left() < 0.3:  # gh not logged in, or failing: urllib, while time is left
            return None, late
    req = urllib.request.Request(API + endpoint, headers={
        "Accept": "application/vnd.github+json", "User-Agent": "workbench", "X-GitHub-Api-Version": "2022-11-28"})
    t0 = _CLOCK()

    def asked(**how):  # the request's own line, verbose: its host and path, never its query or what came back
        console.detail("upstream", "GET", host="api.github.com", path=route, ms=int((_CLOCK() - t0) * 1000), **how)
    try:
        with urllib.request.urlopen(req, timeout=left()) as resp:
            data = resp.read(4_000_000)
            got = json.loads(data)
            asked(status=getattr(resp, "status", None), bytes=len(data))
            return got, None
    except urllib.error.HTTPError as e:
        asked(status=e.code)
        if e.code == 404:
            return None, "GitHub: not found"
        if e.code == 429 or e.code == 403 and e.headers.get("X-RateLimit-Remaining") == "0":
            return None, "GitHub's rate limit"
        return None, f"GitHub: HTTP {e.code}"
    except (urllib.error.URLError, OSError, ValueError) as e:
        asked(err=err_said(e))
        why = getattr(e, "reason", None) or e
        return None, f"offline: {scrub(str(why))}"


def _ask_github(repo, sha, path, deadline) -> dict | str:
    """What upstream committed to ``path`` since ``sha``: {commits, more, head, date, subject},
    or why it wasn't checked. One call for the path's newest 10 commits; a second for sha's own
    date when sha isn't among them (a skill notes the repo's head, which seldom touched the path)."""
    q = urllib.parse.quote(path.rstrip("/") or path, safe="/")
    got, why = _api(f"repos/{repo}/commits?path={q}&per_page=10", deadline)
    if why:
        return why
    rows = [c for c in got if isinstance(c, dict) and c.get("sha")] if isinstance(got, list) else None
    if not rows:
        return "GitHub lists no commit to that path" if rows == [] else "GitHub answered something else"

    def when(c):
        return str(((c.get("commit") or {}).get("committer") or {}).get("date") or "")
    shas = [c["sha"] for c in rows]
    if sha in shas:
        n = shas.index(sha)
    else:
        own, why = _api(f"repos/{repo}/commits/{sha}", deadline)
        if why:
            return why
        since = when(own) if isinstance(own, dict) else ""
        if not since:
            return "GitHub answered something else"
        n = sum(1 for c in rows if when(c) > since)
    top = rows[0]
    return {"commits": n, "more": n == len(rows) == 10 and sha not in shas, "head": top["sha"],
            "date": when(top)[:10], "subject": str((top.get("commit") or {}).get("message") or "").split("\n")[0][:100]}


def _some(words, sep: str = ", ") -> str:
    """The first DRIFT_SAID of ``words`` for a line of the log, and how many more there are."""
    words = list(words)
    return sep.join(words[:DRIFT_SAID]) + (f" (+{len(words) - DRIFT_SAID} more)" if len(words) > DRIFT_SAID else "")


def _said(repo, sha, path, res: dict) -> str:
    n = res["commits"]
    if not n:
        return f"up to date since {sha[:7]}"
    head = res["head"]
    return (f"{n}{'+' if res.get('more') else ''} commit{'' if n == 1 else 's'} since {sha[:7]} (newest "
            f"{res['date']}: {res['subject']}); diff: gh api repos/{repo}/compare/{sha[:12]}...{head[:12]} "
            f"(or git diff {sha[:12]} {head[:12]} -- {path} in a clone)")


def drift(paths) -> list[str]:
    """`wb upstream drift PATH…`: each distinct upstream source the files declare (declared()),
    checked once, and each app line, one line each. A source's check is cached a day per
    repo, sha and path; the network gets DRIFT_BUDGET seconds in all, and a source it couldn't
    reach is `not checked (<why>)`: it informs, never fails (only a bad PATH is an error)."""
    if not paths:
        raise UpstreamError("wb upstream drift PATH…: a skill's folder, its SKILL.md, or any file")
    found, apps, out = {}, {}, []
    for arg, files in [(arg, _files(arg)) for arg in paths]:  # every PATH checked before any work
        any_line = False
        for f in files:
            srcs, aps = declared(_head(f))
            for s in srcs:
                found.setdefault(s, {})[str(f.resolve())] = None
            for a in aps:
                apps.setdefault(a, {})[str(f.resolve())] = None
            any_line = any_line or bool(srcs or aps)
        if not any_line:
            out.append(f"{_shown(Path(os.path.expanduser(str(arg))).resolve())}: declares no upstream: line")
    checks, now = _drift_checks(), store.now()
    deadline = time.monotonic() + DRIFT_BUDGET

    def who(files):
        files = list(files)
        return _shown(files[0]) + (f" (+{len(files) - 1} more)" if len(files) > 1 else "")
    dirty = False
    missed: dict[str, list[str]] = {}  # the log's: why a source wasn't checked, and whose
    for (repo, sha, path), files in found.items():
        gh_repo = _github(repo)
        if not gh_repo:
            console.detail("upstream", "drift: a source off GitHub isn't checked", files=len(files))
            out.append(f"{who(files)}: {repo} {path}: not checked (not on GitHub)")
            continue
        key = f"{gh_repo}@{sha} {path}"
        hit = checks.get(key) if isinstance(checks.get(key), dict) else None
        cached = not (hit is None or not isinstance(hit.get("commits"), int)
                      or now - float(hit.get("at") or 0) > DRIFT_SECS)
        if not cached:
            crash = None
            try:
                res = _ask_github(gh_repo, sha, path, deadline)
            except Exception as e:  # noqa: BLE001: a check informs, and never fails the command
                from .patches import err_said
                crash = err_said(e)
                res = f"failed: {str(e)[:120]}"
            if isinstance(res, str):
                # GitHub not reached, or it had no answer: the line says "not checked", the log why.
                # Each source at verbose; at normal the check's one line, past the loop
                why = crash or console.foreign(res, 120)
                missed.setdefault(why, []).append(gh_repo)
                console.detail("upstream", "drift: a source wasn't checked", repo=gh_repo, since=sha[:12], why=why)
                out.append(f"{who(files)}: {gh_repo} {path}: not checked ({res})")
                continue
            hit = {**res, "at": now}
        console.detail("upstream", "drift: a source checked", repo=gh_repo, since=sha[:12],
                       answer="cached" if cached else "asked", commits=hit.get("commits"), files=len(files))
        hit["files"] = sorted(set(files) | {f for f in hit.get("files") or [] if isinstance(f, str)})
        checks[key], dirty = hit, True
        out.append(f"{who(files)}: {gh_repo} {path}: {_said(gh_repo, sha, path, hit)}")
    if missed:
        # ONE normal line a check, however many sources it didn't reach: a failed answer is never
        # cached, so GitHub down wrote a line a derived skill at every `wb upstream outdated` (the
        # review of 2026-12-06). The distinct reasons, and the first repositories
        console.say("upstream", "drift: sources weren't checked", not_checked=sum(len(rs) for rs in missed.values()),
                    of=len(found), why=_some(missed, "; "),
                    repos=_some(dict.fromkeys(r for rs in missed.values() for r in rs)))
    for app, files in apps.items():
        out.append(f"{who(files)}: app {app} (compare with the installed app's own version)")
    keep = {k: v for k, v in checks.items() if isinstance(v, dict) and now - float(v.get("at") or 0) < DRIFT_KEEP_SECS}
    if dirty:  # a check that failed is never cached: the next run asks again
        try:
            store.write_json(drift_path(), {"checks": keep})
        except OSError as e:  # a cache: the next run asks again
            console.detail("upstream", "drift: its cache wasn't written, so the next run asks again", err=console.err(e))
    return out


def _drift_cached() -> list[tuple[tuple[str, str, str], int, list[str]]]:
    """The sources the last drift checks found changed upstream that a file still declares at
    that sha (a bumped sha is followed already): ((repo, sha, path), commits, files)."""
    out = []
    for key, c in _drift_checks().items():
        m = _SOURCE.fullmatch(key)
        if not m or not isinstance(c, dict) or not isinstance(c.get("commits"), int) or c["commits"] < 1:
            continue
        files = [f for f in c.get("files") or [] if isinstance(f, str) and any(
            (_github(r), s, p) == m.groups() for r, s, p in declared(_head(Path(f)))[0])]
        if files:
            out.append((m.groups(), c["commits"], files))
    return out
